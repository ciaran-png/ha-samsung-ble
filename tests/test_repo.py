"""Static consistency tests for the repository.

Nothing here starts Home Assistant. The tests read the integration's JSON
files, its source code and the repository metadata, and check that they agree
with each other and with what hassfest, HACS and Home Assistant expect.
"""

import ast
from importlib import metadata
import json
from pathlib import Path
import re
import struct
import sys
import tomllib
from typing import Any

from awesomeversion import AwesomeVersion, AwesomeVersionStrategy
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
import pytest
import yaml

from custom_components.samsung_ble.binary_sensor import BINARY_SENSOR_DESCRIPTIONS
from custom_components.samsung_ble.config_flow import (
    VERIFY_ACTIONS,
    VERIFY_REFRIGERATOR_SETTINGS,
)
from custom_components.samsung_ble.const import DEVICE_TYPE_NAMES, DOMAIN
from custom_components.samsung_ble.protocol import (
    DaDeviceType,
    ProductGroup,
    parse_421f,
)
from custom_components.samsung_ble.protocol.const import DEVICE_TYPE_TO_GROUP
from custom_components.samsung_ble.sensor import SENSOR_DESCRIPTIONS
import homeassistant
from homeassistant.components.binary_sensor import BinarySensorEntityDescription
from homeassistant.components.brands.const import ALLOWED_IMAGES
from homeassistant.components.sensor import SensorDeviceClass, SensorEntityDescription
from homeassistant.const import CONF_ADDRESS, __version__ as HA_VERSION

REPO = Path(__file__).parent.parent
INTEGRATION = REPO / "custom_components" / DOMAIN
WORKFLOWS = REPO / ".github" / "workflows"
BRAND = INTEGRATION / "brand"
README = REPO / "README.md"


def _load_json(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


MANIFEST = _load_json(INTEGRATION / "manifest.json")
STRINGS = _load_json(INTEGRATION / "strings.json")
ICONS = _load_json(INTEGRATION / "icons.json")
HACS = _load_json(REPO / "hacs.json")

type EntityDescription = SensorEntityDescription | BinarySensorEntityDescription

DESCRIPTIONS: dict[str, dict[str, EntityDescription]] = {
    "binary_sensor": dict(BINARY_SENSOR_DESCRIPTIONS),
    "sensor": dict(SENSOR_DESCRIPTIONS),
}
# (platform, description) of every entity that is named through a translation.
TRANSLATED = [
    (platform, description)
    for platform, descriptions in DESCRIPTIONS.items()
    for description in descriptions.values()
    if description.translation_key is not None
]
# (platform, description) of every entity that is named by its device class.
UNTRANSLATED = [
    (platform, description)
    for platform, descriptions in DESCRIPTIONS.items()
    for description in descriptions.values()
    if description.translation_key is None
]
ENUM_SENSORS = [
    description
    for description in SENSOR_DESCRIPTIONS.values()
    if description.device_class is SensorDeviceClass.ENUM
]
# (platform, translation key, translation) of every entity in strings.json.
ENTITY_STRINGS = [
    (platform, key, translation)
    for platform, entities in STRINGS["entity"].items()
    for key, translation in entities.items()
]
# (platform, translation key, icons) of every entity in icons.json.
ENTITY_ICONS = [
    (platform, key, icons)
    for platform, entities in ICONS["entity"].items()
    for key, icons in entities.items()
]

# What hassfest accepts as a translation key or state key is looser (it allows
# hyphens); this integration sticks to lower snake_case.
SNAKE_CASE = re.compile(r"^[a-z0-9]+(?:_[a-z0-9]+)*$")

SOURCE_FILES = sorted(INTEGRATION.rglob("*.py"))
PROTOCOL_FILES = sorted((INTEGRATION / "protocol").glob("*.py"))

# Modules a passive integration has no business importing.
FORBIDDEN_MODULES = {"bleak", "bleak_retry_connector", "bleak_esphome", "__future__"}
# Names that only exist to open a connection to a Bluetooth device.
FORBIDDEN_NAMES = {
    "BleakClient",
    "BleakClientWithServiceCache",
    "establish_connection",
    "close_stale_connections",
}

# Appliance types the protocol specification lists as "Positional" without
# naming a schema class. Their frames are recognised, but the status bytes are
# deliberately left undecoded.
UNDECODED_DEVICE_TYPES = {
    DaDeviceType.SHOE_MANAGEMENT_DEVICE,
    DaDeviceType.MICROPLASTIC_FILTER,
    DaDeviceType.AIR_SENSOR,
    DaDeviceType.HOOD,
    DaDeviceType.WATER_PURIFIER,
}

# Keys HACS accepts in hacs.json (HACS_MANIFEST_JSON_SCHEMA).
HACS_KEYS = {
    "name",
    "content_in_root",
    "country",
    "filename",
    "hacs",
    "hide_default_branch",
    "homeassistant",
    "persistent_directory",
    "render_readme",
    "zip_release",
}
# Home Assistant release that started serving a custom integration's brand folder.
BRAND_FOLDER_MIN_HA = "2026.3.0"

PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
PNG_COLOR_TYPE_RGBA = 6
BRAND_ICON_SIZES = {"icon.png": 256, "icon@2x.png": 512}

WORKFLOW_FILES = ["ci.yml", "validate.yml"]

# The two environments the tests run in, each with the package that provides
# the Home Assistant test helpers and, through them, the Home Assistant release:
# the current release first, then the oldest supported one.
HELPER_PACKAGES = {
    "requirements_test.txt": "pytest-homeassistant",
    "requirements_test_min.txt": "pytest-homeassistant-custom-component",
}
REQUIREMENTS_FILES = list(HELPER_PACKAGES)
MINIMUM_REQUIREMENTS_FILE = "requirements_test_min.txt"
# The modules of those packages. Only tests/helpers.py may import them.
HELPER_MODULES = {"pytest_homeassistant", "pytest_homeassistant_custom_component"}
HELPERS_FILE = REPO / "tests" / "helpers.py"
TEST_FILES = sorted(set((REPO / "tests").glob("*.py")) - {HELPERS_FILE})


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations() -> None:
    """Replace the conftest fixture: these tests need no Home Assistant."""


@pytest.fixture(autouse=True)
def auto_enable_bluetooth() -> None:
    """Replace the conftest fixture: these tests need no Bluetooth stack."""


def _description_id(value: object) -> str | None:
    """Return a readable parametrize id for an entity description."""
    if isinstance(value, (SensorEntityDescription, BinarySensorEntityDescription)):
        return value.key
    return None


def _relative_id(path: Path) -> str:
    """Return a readable parametrize id for a source file."""
    return path.relative_to(INTEGRATION).as_posix()


def _state_translations(platform: str, key: str) -> dict[str, str]:
    """Return the state translations of an entity, or an empty mapping."""
    return STRINGS["entity"].get(platform, {}).get(key, {}).get("state", {})


def _sensor_options(key: str) -> set[str]:
    """Return the options of an ENUM sensor, or an empty set."""
    description = SENSOR_DESCRIPTIONS.get(key)
    return set(description.options or ()) if description is not None else set()


def _png_header(path: Path) -> tuple[int, int, int]:
    """Return width, height and colour type from the IHDR chunk of a PNG."""
    header = path.read_bytes()[:33]
    assert header[:8] == PNG_SIGNATURE, f"{path.name} is not a PNG image"
    assert header[12:16] == b"IHDR", f"{path.name} does not start with IHDR"
    width, height, _bit_depth, color_type = struct.unpack(">IIBB", header[16:26])
    return width, height, color_type


def _load_workflow(name: str) -> dict[str, Any]:
    """Load a GitHub Actions workflow."""
    workflow = yaml.safe_load((WORKFLOWS / name).read_text(encoding="utf-8"))
    # YAML 1.1 reads the bare key "on" as the boolean True.
    if True in workflow:
        workflow["on"] = workflow.pop(True)
    return workflow


def _workflow_steps(workflow: dict[str, Any]) -> list[dict[str, Any]]:
    """Return every step of every job of a workflow."""
    return [step for job in workflow["jobs"].values() for step in job["steps"]]


def _ci_matrix() -> list[dict[str, str]]:
    """Return the environments the CI workflow runs the tests in."""
    strategy = _load_workflow("ci.yml")["jobs"]["tests"]["strategy"]
    return strategy["matrix"]["include"]


def _tested_release(file: str) -> str:
    """Return the Home Assistant release the CI workflow names for an environment."""
    (entry,) = [entry for entry in _ci_matrix() if entry["requirements"] == file]
    return entry["ha"].split()[0]


def _readme_section(heading: str) -> str:
    """Return one section of the README, without the sections below it."""
    section = README.read_text(encoding="utf-8").split(f"\n{heading}\n", 1)[1]
    return " ".join(section.split("\n## ", 1)[0].split())


def _requirements(file: str) -> dict[str, Requirement]:
    """Return the requirements of a requirements file, by normalized name."""
    requirements: dict[str, Requirement] = {}
    for raw_line in (REPO / file).read_text(encoding="utf-8").splitlines():
        line = raw_line.split("#", 1)[0].strip()
        if not line:
            continue
        requirement = Requirement(line)
        name = canonicalize_name(requirement.name)
        assert name not in requirements, f"{name} is listed twice in {file}"
        requirements[name] = requirement
    return requirements


def _pin(requirement: Requirement) -> str | None:
    """Return the version a requirement is pinned to with ``==``, or None."""
    specifiers = list(requirement.specifier)
    if len(specifiers) != 1 or specifiers[0].operator != "==":
        return None
    version = specifiers[0].version
    return None if version.endswith("*") else version


def _installed_version(name: str) -> str | None:
    """Return the installed version of a package, or None."""
    try:
        return metadata.version(name)
    except metadata.PackageNotFoundError:
        return None


def _environment_file() -> str:
    """Return the requirements file the running environment was installed from."""
    (file,) = [
        file
        for file, package in HELPER_PACKAGES.items()
        if _installed_version(package) is not None
    ]
    return file


def _helper_pins(file: str) -> dict[str, str]:
    """Return the versions the helper package of a requirements file pins.

    These are its own requirements and those of the extras the file asks for.
    Only meaningful for the helper package that is installed.
    """
    helper = _requirements(file)[HELPER_PACKAGES[file]]
    pins: dict[str, str] = {}
    for line in metadata.requires(helper.name) or []:
        requirement = Requirement(line)
        marker = requirement.marker
        wanted = marker is None or any(
            marker.evaluate({"extra": extra}) for extra in ("", *helper.extras)
        )
        if wanted and (version := _pin(requirement)) is not None:
            pins[canonicalize_name(requirement.name)] = version
    return pins


def _environment_pins() -> dict[str, str | None]:
    """Return every version the running environment's requirements file fixes."""
    file = _environment_file()
    own = {name: _pin(requirement) for name, requirement in _requirements(file).items()}
    return {**_helper_pins(file), **own}


def _core_requirements(component: str) -> dict[str, str]:
    """Return the pinned requirements of a Home Assistant core integration."""
    manifest = _load_json(
        Path(homeassistant.__file__).parent / "components" / component / "manifest.json"
    )
    return {
        canonicalize_name(name): version
        for name, _, version in (
            requirement.partition("==") for requirement in manifest["requirements"]
        )
    }


# --- Translations ------------------------------------------------------------


def test_strings_match_english_translation() -> None:
    """strings.json and translations/en.json have exactly the same content."""
    assert _load_json(INTEGRATION / "translations" / "en.json") == STRINGS


@pytest.mark.parametrize(("platform", "description"), TRANSLATED, ids=_description_id)
def test_translation_key_has_name(
    platform: str, description: EntityDescription
) -> None:
    """Every translation key used by an entity description has a name."""
    entities = STRINGS["entity"][platform]
    assert description.translation_key in entities
    assert entities[description.translation_key]["name"]


@pytest.mark.parametrize(("platform", "description"), UNTRANSLATED, ids=_description_id)
def test_untranslated_entity_is_named_by_device_class(
    platform: str, description: EntityDescription
) -> None:
    """An entity without a translation key gets its name from its device class."""
    assert description.device_class is not None
    assert description.device_class != SensorDeviceClass.ENUM
    assert description.key not in STRINGS["entity"][platform]


@pytest.mark.parametrize(
    ("platform", "key"),
    [(platform, key) for platform, key, _ in ENTITY_STRINGS],
)
def test_translated_entity_is_described(platform: str, key: str) -> None:
    """Every entity in strings.json belongs to an entity description."""
    assert SNAKE_CASE.fullmatch(key)
    translation_keys = {
        description.translation_key for description in DESCRIPTIONS[platform].values()
    }
    assert key in translation_keys


@pytest.mark.parametrize("description", ENUM_SENSORS, ids=_description_id)
def test_enum_options_match_state_translations(
    description: SensorEntityDescription,
) -> None:
    """Each option of an ENUM sensor has a state translation and vice versa."""
    assert description.translation_key is not None
    assert description.options
    assert len(set(description.options)) == len(description.options)
    states = _state_translations("sensor", description.translation_key)
    assert set(states) == set(description.options)
    assert all(states.values())


@pytest.mark.parametrize(
    ("platform", "key"),
    [
        (platform, key)
        for platform, key, translation in ENTITY_STRINGS
        if "state" in translation
    ],
)
def test_state_translations_belong_to_enum_sensor(platform: str, key: str) -> None:
    """Only ENUM sensors have state translations."""
    assert platform == "sensor"
    assert key in {description.translation_key for description in ENUM_SENSORS}


@pytest.mark.parametrize("description", ENUM_SENSORS, ids=_description_id)
def test_state_keys_are_snake_case(description: SensorEntityDescription) -> None:
    """Every option and state translation key is lower snake_case."""
    assert description.translation_key is not None
    keys = set(description.options or ()) | set(
        _state_translations("sensor", description.translation_key)
    )
    assert not {key for key in keys if not SNAKE_CASE.fullmatch(key)}


# --- Icons -------------------------------------------------------------------


@pytest.mark.parametrize(
    ("platform", "key"), [(platform, key) for platform, key, _ in ENTITY_ICONS]
)
def test_icon_entity_is_known(platform: str, key: str) -> None:
    """Every entity in icons.json exists in strings.json or in the descriptions."""
    assert platform in DESCRIPTIONS
    assert key in STRINGS["entity"][platform] or key in DESCRIPTIONS[platform]


@pytest.mark.parametrize(
    ("platform", "key", "icons"),
    ENTITY_ICONS,
    ids=[f"{platform}-{key}" for platform, key, _ in ENTITY_ICONS],
)
def test_icons_are_material_design_icons(
    platform: str, key: str, icons: dict[str, Any]
) -> None:
    """Every icon is an mdi: icon, and state icons differ from the default."""
    assert set(icons) <= {"default", "state"}
    default = icons["default"]
    assert default.startswith("mdi:")
    state_icons: dict[str, str] = icons.get("state", {})
    assert all(icon.startswith("mdi:") for icon in state_icons.values())
    # hassfest rejects a state icon that merely repeats the default.
    assert default not in state_icons.values()


@pytest.mark.parametrize(
    ("platform", "key", "icons"),
    [entry for entry in ENTITY_ICONS if "state" in entry[2]],
    ids=[
        f"{platform}-{key}" for platform, key, icons in ENTITY_ICONS if "state" in icons
    ],
)
def test_state_icons_match_enum_options(
    platform: str, key: str, icons: dict[str, Any]
) -> None:
    """A state icon is only defined for a state the sensor can report."""
    assert platform == "sensor"
    assert set(icons["state"]) <= _sensor_options(key)


# --- Config flow -------------------------------------------------------------


def _config_flow_calls() -> list[ast.Call]:
    """Return every method call in config_flow.py."""
    tree = ast.parse((INTEGRATION / "config_flow.py").read_text(encoding="utf-8"))
    return [
        node
        for node in ast.walk(tree)
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
    ]


def _keyword(call: ast.Call, name: str) -> Any:
    """Return the constant value of a keyword argument, or None."""
    for keyword in call.keywords:
        if keyword.arg == name and isinstance(keyword.value, ast.Constant):
            return keyword.value.value
    return None


def _calls(method: str) -> list[ast.Call]:
    """Return the config flow's calls of one method."""
    return [
        call
        for call in _config_flow_calls()
        if isinstance(call.func, ast.Attribute) and call.func.attr == method
    ]


def _abort_reasons() -> set[str]:
    """Return every reason the config flow can abort with.

    Besides the explicit ``async_abort`` calls, two helpers abort on their own:
    ``_abort_if_unique_id_configured`` and, unless it is told not to,
    ``async_set_unique_id``.
    """
    reasons = {_keyword(call, "reason") for call in _calls("async_abort")}
    if _calls("_abort_if_unique_id_configured"):
        reasons.add("already_configured")
    if any(
        _keyword(call, "raise_on_progress") is not False
        for call in _calls("async_set_unique_id")
    ):
        reasons.add("already_in_progress")
    return reasons


def test_abort_reasons_are_literal() -> None:
    """Every async_abort call passes a literal reason, so it can be checked."""
    aborts = _calls("async_abort")
    assert aborts
    assert all(isinstance(_keyword(call, "reason"), str) for call in aborts)


def test_abort_reasons_match_translations() -> None:
    """Every abort reason is translated, and no translation is left unused."""
    assert _abort_reasons() == set(STRINGS["config"]["abort"])


def test_form_steps_match_translations() -> None:
    """The steps that show a form or a menu are exactly those in strings.json."""
    forms = _calls("async_show_form")
    menus = _calls("async_show_menu")
    assert forms
    assert menus
    step_ids = {_keyword(call, "step_id") for call in (*forms, *menus)}
    assert step_ids == set(STRINGS["config"]["step"])

    source = (INTEGRATION / "config_flow.py").read_text(encoding="utf-8")
    methods = {
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef)
    }
    assert {f"async_step_{step_id}" for step_id in step_ids} <= methods


def _menu_options(call: ast.Call) -> list[str]:
    """Return the options an async_show_menu call offers, in their order."""
    return next(
        ast.literal_eval(keyword.value)
        for keyword in call.keywords
        if keyword.arg == "menu_options"
    )


@pytest.mark.parametrize(
    "menu",
    _calls("async_show_menu"),
    ids=lambda call: str(_keyword(call, "step_id")),
)
def test_menu_options_match_translations(menu: ast.Call) -> None:
    """A menu offers exactly its translated options, and each one is a step."""
    step = STRINGS["config"]["step"][_keyword(menu, "step_id")]
    options = _menu_options(menu)
    assert options
    assert options == list(step["menu_options"])
    assert set(step.get("menu_option_descriptions", {})) <= set(options)

    source = (INTEGRATION / "config_flow.py").read_text(encoding="utf-8")
    methods = {
        node.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.AsyncFunctionDef)
    }
    assert {f"async_step_{option}" for option in options} <= methods


def test_progress_actions_match_translations() -> None:
    """Every instruction of the ownership check is translated, and no other."""
    assert _calls("async_show_progress")
    assert {*VERIFY_ACTIONS.values(), VERIFY_REFRIGERATOR_SETTINGS} == set(
        STRINGS["config"]["progress"]
    )


def test_user_step_fields_are_translated() -> None:
    """The field of the user step has a label, and descriptions match fields."""
    step = STRINGS["config"]["step"]["user"]
    assert set(step["data"]) == {CONF_ADDRESS}
    assert set(step.get("data_description", {})) <= set(step["data"])


# --- manifest.json -----------------------------------------------------------


def test_manifest_identity() -> None:
    """The manifest names this integration and the people responsible for it."""
    assert MANIFEST["domain"] == DOMAIN
    assert MANIFEST["domain"] == INTEGRATION.name
    assert MANIFEST["name"]
    assert MANIFEST["codeowners"]
    assert all(owner.startswith("@") for owner in MANIFEST["codeowners"])


def test_manifest_version_is_semver() -> None:
    """The manifest has a version, which custom integrations need to load."""
    version = AwesomeVersion(
        MANIFEST["version"], ensure_strategy=AwesomeVersionStrategy.SEMVER
    )
    assert version.strategy is AwesomeVersionStrategy.SEMVER


def test_manifest_links() -> None:
    """The documentation and issue tracker links point at one GitHub repository."""
    repository = re.compile(r"https://github\.com/[\w.-]+/[\w.-]+")
    documentation = repository.match(MANIFEST["documentation"])
    issue_tracker = repository.match(MANIFEST["issue_tracker"])
    assert documentation is not None
    assert issue_tracker is not None
    assert documentation.group() == issue_tracker.group()
    # HACS wants the tracker of the repository the integration is installed from.
    assert MANIFEST["issue_tracker"] == f"{issue_tracker.group()}/issues"


def test_manifest_describes_passive_local_device() -> None:
    """The manifest describes a config flow integration for one local device."""
    assert MANIFEST["config_flow"] is True
    assert MANIFEST["integration_type"] == "device"
    assert MANIFEST["iot_class"] == "local_push"
    assert "bluetooth_adapters" in MANIFEST["dependencies"]
    # The decoder is pure Python: nothing has to be installed.
    assert MANIFEST.get("requirements", []) == []
    # The loader forces "custom"; hassfest rejects the key for custom integrations.
    assert "quality_scale" not in MANIFEST


def test_manifest_bluetooth_matchers() -> None:
    """The matchers are the status and identity frames, matched passively."""
    matchers = MANIFEST["bluetooth"]
    assert sorted(matchers, key=lambda matcher: matcher["manufacturer_data_start"]) == [
        {
            "connectable": False,
            "manufacturer_id": 117,
            "manufacturer_data_start": [66, 12],
        },
        {
            "connectable": False,
            "manufacturer_id": 117,
            "manufacturer_data_start": [66, 31],
        },
    ]
    # Without this flag a matcher never matches a non-connectable advertisement.
    assert all(matcher["connectable"] is False for matcher in matchers)


def test_manifest_key_order() -> None:
    """Manifest keys are sorted the way hassfest wants: domain, name, the rest."""
    keys = list(MANIFEST)
    assert keys == ["domain", "name", *sorted(set(keys) - {"domain", "name"})]


# --- HACS and repository layout ----------------------------------------------


def test_hacs_manifest() -> None:
    """hacs.json only uses keys HACS knows and names the integration."""
    assert set(HACS) <= HACS_KEYS
    assert HACS["name"] == MANIFEST["name"]
    # Deprecated: HACS always renders the README.
    assert "render_readme" not in HACS
    # A zip release needs a file name.
    assert "filename" in HACS or not HACS.get("zip_release")


def test_hacs_minimum_home_assistant_version() -> None:
    """The minimum Home Assistant version is one the tests actually cover."""
    minimum = AwesomeVersion(HACS["homeassistant"])
    assert minimum <= AwesomeVersion(HA_VERSION)
    # The brand folder is only served from this release on.
    assert minimum >= AwesomeVersion(BRAND_FOLDER_MIN_HA)
    # The oldest release the tests run on belongs to the series that is
    # declared as the minimum: same year, same month.
    oldest = AwesomeVersion(_tested_release(MINIMUM_REQUIREMENTS_FILE))
    assert oldest >= minimum
    assert (oldest.section(0), oldest.section(1)) == (
        minimum.section(0),
        minimum.section(1),
    )


def test_single_integration_directory() -> None:
    """HACS requires exactly one integration directory in custom_components."""
    directories = [
        path.name
        for path in (REPO / "custom_components").iterdir()
        if path.is_dir() and path.name != "__pycache__"
    ]
    assert directories == [DOMAIN]


def test_license_is_mit() -> None:
    """The repository is released under the MIT license."""
    text = (REPO / "LICENSE").read_text(encoding="utf-8")
    assert text.startswith("MIT License\n")
    assert "Copyright (c) 2026 ha-samsung-ble contributors" in text


@pytest.mark.parametrize(
    "pattern",
    [
        "__pycache__/",
        ".venv/",
        ".pytest_cache/",
        ".ruff_cache/",
        ".coverage",
        "htmlcov/",
        ".DS_Store",
        ".idea/",
        ".vscode/",
    ],
)
def test_gitignore_covers_local_files(pattern: str) -> None:
    """Caches, virtual environments and editor files are never committed."""
    patterns = (REPO / ".gitignore").read_text(encoding="utf-8").splitlines()
    assert pattern in patterns


# --- Brand images ------------------------------------------------------------


def test_brand_folder_contents() -> None:
    """The brand folder holds only images that Home Assistant serves."""
    names = {path.name for path in BRAND.iterdir()}
    assert names <= ALLOWED_IMAGES
    assert set(BRAND_ICON_SIZES) <= names
    assert all(path.is_file() for path in BRAND.iterdir())


@pytest.mark.parametrize(("name", "size"), BRAND_ICON_SIZES.items())
def test_brand_icon(name: str, size: int) -> None:
    """Each brand icon is a square RGBA PNG of the size hassfest requires."""
    width, height, color_type = _png_header(BRAND / name)
    assert (width, height) == (size, size)
    # An alpha channel is needed for the transparent background.
    assert color_type == PNG_COLOR_TYPE_RGBA


def test_brand_icons_differ() -> None:
    """The @2x icon is a real high-resolution image, not a copy of the icon."""
    assert (BRAND / "icon.png").read_bytes() != (BRAND / "icon@2x.png").read_bytes()


# --- GitHub configuration ----------------------------------------------------


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_workflow_is_least_privilege(name: str) -> None:
    """Each workflow only reads the repository and cancels superseded runs."""
    workflow = _load_workflow(name)
    assert workflow["permissions"] == {"contents": "read"}
    assert all("permissions" not in job for job in workflow["jobs"].values())
    assert workflow["concurrency"]["group"]
    assert workflow["concurrency"]["cancel-in-progress"] is True
    assert all(job.get("timeout-minutes") for job in workflow["jobs"].values())


@pytest.mark.parametrize("name", WORKFLOW_FILES)
def test_workflow_actions_have_a_ref(name: str) -> None:
    """Every action is referenced with an explicit version, branch or commit."""
    uses = [
        step["uses"] for step in _workflow_steps(_load_workflow(name)) if "uses" in step
    ]
    assert uses
    assert all(re.fullmatch(r"[\w./-]+@[\w.-]+", action) for action in uses)


def test_validate_workflow() -> None:
    """The validation workflow runs hassfest and the HACS action on a schedule."""
    workflow = _load_workflow("validate.yml")
    assert set(workflow["on"]) == {
        "push",
        "pull_request",
        "schedule",
        "workflow_dispatch",
    }
    assert workflow["on"]["schedule"][0]["cron"]

    hassfest = [step.get("uses", "") for step in workflow["jobs"]["hassfest"]["steps"]]
    # hassfest validates the files in the workspace, so it needs a checkout.
    assert hassfest[0].startswith("actions/checkout@")
    assert any(
        action.startswith("home-assistant/actions/hassfest@") for action in hassfest
    )

    hacs = [
        step
        for step in workflow["jobs"]["hacs"]["steps"]
        if step.get("uses", "").startswith("hacs/action@")
    ]
    assert len(hacs) == 1
    assert hacs[0]["with"] == {"category": "integration"}


def test_ci_workflow() -> None:
    """The CI workflow lints, checks formatting and tests on both environments."""
    workflow = _load_workflow("ci.yml")
    assert {"push", "pull_request"} <= set(workflow["on"])

    ruff = [
        step
        for step in workflow["jobs"]["ruff"]["steps"]
        if step.get("uses", "").startswith("astral-sh/ruff-action@")
    ]
    assert [step["with"].get("args", "check") for step in ruff] == [
        "check",
        "format --check",
    ]
    # Lint with the same ruff version as the local environment.
    assert all(step["with"]["version-file"] == "requirements_test.txt" for step in ruff)

    tests = workflow["jobs"]["tests"]
    # A failure on one Home Assistant release does not hide the other result.
    assert tests["strategy"]["fail-fast"] is False
    # Only "include" entries: each one is a job of its own.
    assert set(tests["strategy"]["matrix"]) == {"include"}
    assert "${{ matrix.ha }}" in tests["name"]
    (python,) = [
        step
        for step in tests["steps"]
        if step.get("uses", "").startswith("actions/setup-python@")
    ]
    assert python["with"] == {
        "python-version": "3.14",
        "cache": "pip",
        # The cache of one environment is not reused for the other.
        "cache-dependency-path": "${{ matrix.requirements }}",
    }
    commands = [step["run"] for step in tests["steps"] if "run" in step]
    assert commands[0] == "python -m pip install -r ${{ matrix.requirements }}"
    assert commands[1].startswith("python -m pytest")
    assert len(commands) == 2


def test_ci_tests_both_environments() -> None:
    """The tests run on the current release and on the oldest supported one."""
    matrix = _ci_matrix()
    assert [entry["requirements"] for entry in matrix] == REQUIREMENTS_FILES
    assert all(set(entry) == {"ha", "requirements"} for entry in matrix)
    current, oldest = (entry["ha"] for entry in matrix)
    assert AwesomeVersion(current) > AwesomeVersion(oldest.split()[0])
    assert oldest.split()[1:] == ["(minimum)"]


def test_ci_names_installed_home_assistant_release() -> None:
    """The workflow names the release that the running environment installs."""
    assert _tested_release(_environment_file()) == HA_VERSION


@pytest.mark.parametrize("file", REQUIREMENTS_FILES)
def test_readme_names_tested_release(file: str) -> None:
    """The README names each Home Assistant release the tests run on."""
    assert _tested_release(file) in _readme_section("## Requirements")


def test_readme_names_minimum_home_assistant_version() -> None:
    """The README asks for the release series that hacs.json declares."""
    minimum = AwesomeVersion(HACS["homeassistant"])
    series = f"{minimum.section(0)}.{minimum.section(1)}"
    assert f"Home Assistant {series} or newer" in _readme_section("## Requirements")


@pytest.mark.parametrize("file", REQUIREMENTS_FILES)
def test_readme_explains_environment(file: str) -> None:
    """The README tells how to set up each of the two environments."""
    assert f"pip install -r {file}" in _readme_section("## Development")


def test_dependabot_configuration() -> None:
    """Dependabot checks the GitHub Actions and the Python pins every week."""
    config = yaml.safe_load(
        (REPO / ".github" / "dependabot.yml").read_text(encoding="utf-8")
    )
    assert config["version"] == 2
    updates = {update["package-ecosystem"]: update for update in config["updates"]}
    assert set(updates) == {"github-actions", "pip"}
    assert all(update["directory"] == "/" for update in updates.values())
    assert all(
        update["schedule"]["interval"] == "weekly" for update in updates.values()
    )
    # Both helper packages and ruff are tracked. The other pins belong to a
    # Home Assistant release and are not raised one by one.
    assert sorted(rule["dependency-name"] for rule in updates["pip"]["allow"]) == (
        sorted([*HELPER_PACKAGES.values(), "ruff"])
    )


# --- Test requirements -------------------------------------------------------


@pytest.mark.parametrize("file", REQUIREMENTS_FILES)
def test_requirements_are_pinned(file: str) -> None:
    """Each requirements file pins everything, starting with its helper package."""
    requirements = _requirements(file)
    assert {HELPER_PACKAGES[file], "pytest-cov", "ruff"} <= set(requirements)
    # One environment, one helper package: they provide the same fixtures.
    assert not (set(HELPER_PACKAGES.values()) - {HELPER_PACKAGES[file]}) & set(
        requirements
    )
    assert not [name for name, item in requirements.items() if _pin(item) is None]


def test_requirements_files_share_lint_version() -> None:
    """Both environments lint with the ruff version the CI workflow uses."""
    ruff = {_pin(_requirements(file)["ruff"]) for file in REQUIREMENTS_FILES}
    assert len(ruff) == 1


def test_one_helper_package_is_installed() -> None:
    """The environment has one of the two helper packages, never both."""
    installed = [
        package
        for package in HELPER_PACKAGES.values()
        if _installed_version(package) is not None
    ]
    assert len(installed) == 1


def test_requirements_match_environment() -> None:
    """Every pin of the environment's requirements file is what is installed."""
    pins = _environment_pins()
    assert {name: _installed_version(name) for name in pins} == pins
    # The config flow tests are stopped by the timeout marker of this plugin.
    assert "pytest-timeout" in pins


def test_helper_package_selects_home_assistant() -> None:
    """The helper package is the one made for the installed Home Assistant."""
    assert _helper_pins(_environment_file())["homeassistant"] == HA_VERSION


@pytest.mark.parametrize("component", ["bluetooth", "usb"])
def test_requirements_include_core_bluetooth_stack(component: str) -> None:
    """The Bluetooth libraries are pinned exactly as Home Assistant pins them.

    The pin is either in the requirements file or comes with the helper
    package and the extras the file asks for. Nothing is left to the resolver.
    """
    pins = _environment_pins()
    required = _core_requirements(component)
    assert required
    assert {name: pins.get(name) for name in required} == required
    assert {name: _installed_version(name) for name in required} == required


# --- Source code -------------------------------------------------------------


def _imports(path: Path) -> list[tuple[int, str, list[str]]]:
    """Return (relative level, module, imported names) of every import of a file."""
    imports: list[tuple[int, str, list[str]]] = []
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            imports.extend((0, alias.name, []) for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            imports.append(
                (node.level, node.module or "", [alias.name for alias in node.names])
            )
    return imports


def test_source_files_found() -> None:
    """The source checks below run on the integration and its decoder."""
    assert INTEGRATION / "__init__.py" in SOURCE_FILES
    assert INTEGRATION / "protocol" / "parser.py" in PROTOCOL_FILES
    assert set(PROTOCOL_FILES) < set(SOURCE_FILES)


@pytest.mark.parametrize("path", SOURCE_FILES, ids=_relative_id)
def test_no_forbidden_imports(path: Path) -> None:
    """No file imports a Bluetooth client library or ``__future__``."""
    absolute = [
        (module, names) for level, module, names in _imports(path) if level == 0
    ]
    assert not [
        module for module, _ in absolute if module.split(".")[0] in FORBIDDEN_MODULES
    ]
    assert not [
        name for _, names in absolute for name in names if name in FORBIDDEN_NAMES
    ]


@pytest.mark.parametrize("path", SOURCE_FILES, ids=_relative_id)
def test_never_connects(path: Path) -> None:
    """No file refers to a connection helper, an active scan or a connectable device."""
    tree = ast.parse(path.read_text(encoding="utf-8"))
    names = {node.id for node in ast.walk(tree) if isinstance(node, ast.Name)}
    attributes = {
        node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)
    }
    assert not (names | attributes) & FORBIDDEN_NAMES
    # BluetoothScanningMode.ACTIVE would make adapters send scan requests.
    assert "ACTIVE" not in attributes
    connectable = [
        keyword.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Call)
        for keyword in node.keywords
        if keyword.arg == "connectable"
    ]
    assert all(
        isinstance(value, ast.Constant) and value.value is False
        for value in connectable
    )


@pytest.mark.parametrize("path", PROTOCOL_FILES, ids=_relative_id)
def test_protocol_package_is_standalone(path: Path) -> None:
    """The decoder only imports the standard library and its own modules."""
    for level, module, _ in _imports(path):
        if level:
            # A relative import that stays inside the protocol package.
            assert level == 1
        else:
            assert module.split(".")[0] in sys.stdlib_module_names


# --- Test helpers ------------------------------------------------------------


def test_pytest_configuration() -> None:
    """pytest is set up the way the Home Assistant test helpers need it."""
    pyproject = tomllib.loads((REPO / "pyproject.toml").read_text(encoding="utf-8"))
    config = pyproject["tool"]["pytest"]["ini_options"]
    assert config["asyncio_mode"] == "auto"
    # Current Home Assistant releases must be imported before httpx is, and
    # the pytest plugin of respx would import httpx.
    assert "-p no:respx" in config["addopts"]
    # Deprecation warnings raised for the integration's code fail the tests.
    assert (
        "error::DeprecationWarning:custom_components\\.samsung_ble"
        in config["filterwarnings"]
    )


@pytest.mark.parametrize("path", TEST_FILES, ids=lambda path: path.name)
def test_helpers_are_imported_from_one_place(path: Path) -> None:
    """No test module imports a helper package itself: tests/helpers.py does."""
    assert not [
        module
        for level, module, _ in _imports(path)
        if level == 0 and module.split(".")[0] in HELPER_MODULES
    ]


def test_helpers_module_knows_both_packages() -> None:
    """tests/helpers.py imports the helpers from either package."""
    assert HELPERS_FILE not in TEST_FILES
    assert len(TEST_FILES) > 10
    imported = {
        module.split(".")[0]
        for level, module, _ in _imports(HELPERS_FILE)
        if level == 0
    }
    assert imported >= HELPER_MODULES


# --- Appliance types ---------------------------------------------------------


def test_device_type_tables_are_complete() -> None:
    """All 24 appliance types are named, and no table has a stray entry."""
    assert len(DaDeviceType) == 24
    assert set(DEVICE_TYPE_NAMES) == set(DaDeviceType)
    assert set(DEVICE_TYPE_TO_GROUP) <= set(DaDeviceType)
    assert set(_state_translations("sensor", "device_type")) == {
        device_type.name.lower() for device_type in DaDeviceType
    }


@pytest.mark.parametrize("device_type", DaDeviceType, ids=lambda member: member.name)
def test_device_type_is_named(device_type: DaDeviceType) -> None:
    """Each appliance type has a title name and a matching state translation."""
    name = DEVICE_TYPE_NAMES[device_type]
    assert name
    translation = _state_translations("sensor", "device_type")[device_type.name.lower()]
    # Titles use title case and states sentence case; the words are the same.
    assert translation.casefold() == name.casefold()


@pytest.mark.parametrize("device_type", DaDeviceType, ids=lambda member: member.name)
def test_device_type_has_product_group(device_type: DaDeviceType) -> None:
    """Each appliance type maps to a schema family, or is deliberately undecoded."""
    group = DEVICE_TYPE_TO_GROUP.get(device_type)
    if device_type in UNDECODED_DEVICE_TYPES:
        assert group is None
        expected = ProductGroup.OTHER
    else:
        assert group is not None
        assert group is not ProductGroup.OTHER
        expected = group

    status = parse_421f(bytes([0x42, 0x1F, device_type, 0x00]) + b"\xff" * 20)
    assert status is not None
    assert status.product_group is expected


def test_every_product_group_is_used() -> None:
    """Every schema family except OTHER decodes at least one appliance type."""
    assert set(DEVICE_TYPE_TO_GROUP.values()) == set(ProductGroup) - {
        ProductGroup.OTHER
    }
