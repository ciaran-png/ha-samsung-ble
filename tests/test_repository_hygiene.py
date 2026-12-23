"""The privacy audit must pass on the repository and must catch real leaks."""

import importlib.util
from pathlib import Path
import subprocess
import sys
from types import ModuleType

import pytest

ROOT = Path(__file__).resolve().parent.parent
AUDIT = ROOT / "scripts" / "audit_no_secrets.py"

# Built at run time so that this file itself stays clean.
REAL_LOOKING_ADDRESS = ["BC", "10", "2F", "12", "34", "56"]
IDENTITY_FRAME_START = "420c83075d30414a54524530060401"
IDENTITY_FRAME_END = "0a0204"


def _load_audit(root: Path) -> ModuleType:
    """Import the audit script and point it at a directory."""
    spec = importlib.util.spec_from_file_location("audit_no_secrets", AUDIT)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    module.ROOT = root
    return module


def test_repository_passes_the_audit() -> None:
    """Nothing in the repository identifies a real device, person or network."""
    result = subprocess.run(
        [sys.executable, str(AUDIT)], capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, result.stderr
    assert "AUDIT PASSED" in result.stdout


@pytest.mark.parametrize(
    ("line", "label"),
    [
        pytest.param(
            ":".join(REAL_LOOKING_ADDRESS), "Hardware address", id="colon_address"
        ),
        pytest.param(
            "-".join(REAL_LOOKING_ADDRESS).lower(),
            "Hardware address",
            id="hyphen_address",
        ),
        pytest.param(
            IDENTITY_FRAME_START
            + "".join(REAL_LOOKING_ADDRESS).lower()
            + IDENTITY_FRAME_END,
            "inside an identity frame",
            id="address_inside_identity_frame",
        ),
        pytest.param(
            "0201041bff7500"
            + IDENTITY_FRAME_START
            + "".join(REAL_LOOKING_ADDRESS)
            + IDENTITY_FRAME_END,
            "inside an identity frame",
            id="address_inside_raw_advertisement",
        ),
        pytest.param(
            " ".join(
                (
                    IDENTITY_FRAME_START
                    + "".join(REAL_LOOKING_ADDRESS)
                    + IDENTITY_FRAME_END
                )[i : i + 2]
                for i in range(0, 48, 2)
            ),
            "inside an identity frame",
            id="address_inside_spaced_frame",
        ),
        pytest.param(
            "peripheral "
            + "-".join(["1b2c3d4e", "5f60", "4a7b", "8c9d", "0e1f2a3b4c5d"]),  # noqa: FLY002
            "Device identifier",
            id="core_bluetooth_identifier",
        ),
        pytest.param(
            "/" + "Users" + "/someone/captures", "Local user home path", id="home_path"
        ),
        pytest.param("host 192." + "168.1.20", "Private LAN", id="lan_address"),
        pytest.param("proxy at kitchen-proxy." + "local", "Local mDNS", id="mdns_name"),
        pytest.param("at 40.7128" + ", -74.0060", "Latitude/longitude", id="location"),
    ],
)
def test_audit_flags_leaks(tmp_path: Path, line: str, label: str) -> None:
    """Each kind of identifier is reported."""
    audit = _load_audit(tmp_path)
    leaked = tmp_path / "notes.md"
    leaked.write_text(f"harmless\n{line}\n")
    issues = audit.check_text_file(leaked)
    assert any(label in issue for issue in issues), issues


def test_audit_allows_placeholders(tmp_path: Path) -> None:
    """Placeholder addresses, Bluetooth base UUIDs and fixture frames pass."""
    audit = _load_audit(tmp_path)
    clean = tmp_path / "notes.md"
    clean.write_text(
        "AA:BB:CC:DD:EE:FF aa:bb:cc:00:23:1a C0:FF:EE:00:00:01 00:00:00:00:00:01\n"
        f"{IDENTITY_FRAME_START}aabbcc00231a{IDENTITY_FRAME_END}\n"
        f"{IDENTITY_FRAME_START}000000000000{IDENTITY_FRAME_END}\n"
        "0000fd44-0000-1000-8000-00805f9b34fb\n"
        "421f0000040103014d2201030028220301f00401f0ffffff\n"
        "Home Assistant 2026.10.4, Samsung Refrigerator (231A)\n"
    )
    assert audit.check_text_file(clean) == []


@pytest.mark.parametrize(
    "value",
    [
        pytest.param(":".join(REAL_LOOKING_ADDRESS), id="colons"),
        pytest.param("".join(REAL_LOOKING_ADDRESS).lower(), id="hex_run"),
        pytest.param(" ".join(REAL_LOOKING_ADDRESS).lower(), id="spaced"),
        pytest.param("0ABC1DEFG234567", id="serial_number"),
    ],
)
def test_audit_matches_private_values(tmp_path: Path, value: str) -> None:
    """A value from the private list is found in any common notation."""
    audit = _load_audit(tmp_path)
    audit.PRIVATE_VALUES.update(
        {"".join(REAL_LOOKING_ADDRESS).lower(), "0abc1defg234567"}
    )
    leaked = tmp_path / "notes.md"
    leaked.write_text(f"payload {value} end\n")
    issues = audit.check_text_file(leaked, check_generic=False)
    assert any("private value" in issue for issue in issues), issues


@pytest.mark.parametrize("name", ["capture.jsonl", "dump.pcap", "trace.pklg", "x.pem"])
def test_audit_rejects_capture_and_key_files(tmp_path: Path, name: str) -> None:
    """Raw captures and key material may not be committed."""
    audit = _load_audit(tmp_path)
    (tmp_path / name).write_text("{}\n")
    failures, checked = audit.audit()
    assert checked == 1
    assert any("forbidden file extension" in failure for failure in failures)


@pytest.mark.parametrize("folder", [".venv", ".venv-min", "venv", "env", "__pycache__"])
def test_audit_skips_environments_and_caches(tmp_path: Path, folder: str) -> None:
    """Virtual environments and caches hold local paths and are not audited."""
    audit = _load_audit(tmp_path)
    (tmp_path / folder / "bin").mkdir(parents=True)
    (tmp_path / folder / "bin" / "activate").write_text(
        "VIRTUAL_ENV=/" + "Users" + "/someone/project\n"
    )
    (tmp_path / "notes.md").write_text("harmless\n")
    failures, checked = audit.audit()
    assert failures == []
    assert checked == 1


def test_audit_checks_other_hidden_folders(tmp_path: Path) -> None:
    """A folder is not skipped merely because its name starts with a dot."""
    audit = _load_audit(tmp_path)
    (tmp_path / ".notes").mkdir()
    (tmp_path / ".notes" / "todo.md").write_text("/" + "Users" + "/someone/x\n")
    failures, checked = audit.audit()
    assert checked == 1
    assert any("Local user home path" in failure for failure in failures)


def test_audit_flags_png_metadata(tmp_path: Path) -> None:
    """Images with text metadata are reported and the brand icons are clean."""
    pytest.importorskip("PIL")
    from PIL import Image  # noqa: PLC0415
    from PIL.PngImagePlugin import PngInfo  # noqa: PLC0415

    audit = _load_audit(tmp_path)
    info = PngInfo()
    info.add_text("Author", "someone")
    tagged = tmp_path / "tagged.png"
    Image.new("RGBA", (4, 4)).save(tagged, pnginfo=info)
    clean = tmp_path / "clean.png"
    Image.new("RGBA", (4, 4)).save(clean)

    assert any("tEXt" in issue for issue in audit.check_png_clean(tagged))
    assert audit.check_png_clean(clean) == []


@pytest.mark.parametrize(
    "path",
    sorted(
        str(image.relative_to(ROOT))
        for folder in ("custom_components", "docs")
        for image in (ROOT / folder).rglob("*.png")
    ),
)
def test_repository_images_carry_no_metadata(path: str) -> None:
    """The brand icons and screenshots have no text, time or EXIF chunks."""
    audit = _load_audit(ROOT)
    assert audit.check_png_clean(ROOT / path) == []
