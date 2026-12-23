"""Replay real captures of a Samsung RF25C5551SR/AA through Home Assistant.

Every frame of the capture fixtures is handed to the Bluetooth manager exactly
as a scanner would report it, so the whole chain is exercised: manager,
passive coordinator, decoder, entities, config entry and device registry. The
captures come from CoreBluetooth on macOS, from a radio on advertising channel
37, and from an ESPHome Bluetooth proxy.
"""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass, field
from typing import Any
from unittest.mock import patch

from bluetooth_data_tools import parse_advertisement_data_bytes
import pytest

from custom_components.samsung_ble import const
from custom_components.samsung_ble.const import (
    CONF_DEVICE_TYPE,
    CONF_SERIAL_TAIL,
    DOMAIN,
)
from custom_components.samsung_ble.protocol import (
    SAMSUNG_COMPANY_ID,
    is_supported_frame,
    parse_samsung_manufacturer_data,
)
from custom_components.samsung_ble.protocol.parser import iter_raw_manufacturer_payloads
from homeassistant.components.binary_sensor import DOMAIN as BINARY_SENSOR_DOMAIN
from homeassistant.components.sensor import DOMAIN as SENSOR_DOMAIN
from homeassistant.config_entries import SOURCE_BLUETOOTH, SOURCE_USER
from homeassistant.const import (
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_OFF,
    STATE_ON,
    STATE_UNKNOWN,
    UnitOfTemperature,
)
from homeassistant.core import Event, EventStateChangedData, HomeAssistant, callback
from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import device_registry as dr, entity_registry as er
from homeassistant.helpers.event import async_track_state_change_event
from homeassistant.util.unit_system import US_CUSTOMARY_SYSTEM

from . import (
    FRIDGE_420C,
    FRIDGE_ADDRESS,
    FRIDGE_IDLE,
    FRIDGE_POWER_COOL,
    FRIDGE_POWER_FREEZE,
    FRIDGE_SETPOINT_36F,
    SCAN_RSP,
    load_fixture,
)
from .common import inject_service_info, make_service_info, setup_entry

KEY_DOOR = "door"
KEY_POWER_COOL = "power_cool"
KEY_POWER_FREEZE = "power_freeze"
KEY_FRIDGE_TEMPERATURE = "fridge_temperature"
KEY_FREEZER_TEMPERATURE = "freezer_temperature"

# Entity id of every tracked key, for a device named ``{slug}``.
TRACKED_ENTITY_IDS = {
    KEY_DOOR: "binary_sensor.{slug}_door",
    KEY_POWER_COOL: "binary_sensor.{slug}_power_cool",
    KEY_POWER_FREEZE: "binary_sensor.{slug}_power_freeze",
    KEY_FRIDGE_TEMPERATURE: "sensor.{slug}_fridge_temperature",
    KEY_FREEZER_TEMPERATURE: "sensor.{slug}_freezer_temperature",
}

# Signal strength reported for frames of a log that did not record it.
LOGGED_WITHOUT_RSSI = -60

PDU_ADV_IND = 0
PDU_SCAN_RSP = 4
AD_TYPE_COMPLETE_LOCAL_NAME = 0x09
AD_TYPE_MANUFACTURER_DATA = 0xFF


@dataclass
class StateRecorder:
    """Every state the tracked entities went through, in order.

    ``unknown`` and ``unavailable`` are states like any other and are recorded
    too. Writes that only change an attribute are not.
    """

    entity_ids: dict[str, str]
    # Capture time of the frame that is being replayed.
    now: float = 0.0
    changes: dict[str, list[tuple[float, str]]] = field(default_factory=dict)

    def states(self, key: str) -> list[str]:
        """Return the states an entity went through."""
        return [state for _, state in self.changes[self.entity_ids[key]]]

    def times(self, key: str) -> list[float]:
        """Return the capture time of each state change of an entity."""
        return [changed_at for changed_at, _ in self.changes[self.entity_ids[key]]]


def record_states(hass: HomeAssistant, slug: str) -> StateRecorder:
    """Record the state changes of the refrigerator entities of one device."""
    recorder = StateRecorder(
        {
            key: entity_id.format(slug=slug)
            for key, entity_id in TRACKED_ENTITY_IDS.items()
        }
    )
    recorder.changes = {entity_id: [] for entity_id in recorder.entity_ids.values()}

    @callback
    def state_changed(event: Event[EventStateChangedData]) -> None:
        old_state = event.data["old_state"]
        new_state = event.data["new_state"]
        state = "removed" if new_state is None else new_state.state
        if old_state is not None and old_state.state == state:
            return  # only an attribute changed, such as the device name
        recorder.changes[event.data["entity_id"]].append((recorder.now, state))

    async_track_state_change_event(
        hass, list(recorder.entity_ids.values()), state_changed
    )
    return recorder


def assert_recorded_entities_are_registered(
    hass: HomeAssistant, recorder: StateRecorder, address: str = FRIDGE_ADDRESS
) -> None:
    """Check that the recorded entity ids are the appliance's real entities."""
    registry = er.async_get(hass)
    for key, entity_id in recorder.entity_ids.items():
        domain = entity_id.partition(".")[0]
        assert domain in (BINARY_SENSOR_DOMAIN, SENSOR_DOMAIN)
        assert (
            registry.async_get_entity_id(domain, DOMAIN, f"{address}-{key}")
            == entity_id
        )


async def replay_events(
    hass: HomeAssistant, capture: dict[str, Any], recorder: StateRecorder
) -> None:
    """Feed every frame of a CoreBluetooth capture to Home Assistant, in order."""
    for event in capture["events"]:
        recorder.now = event["t"]
        if "hex" not in event:
            continue  # operator mark, cue or action
        inject_service_info(
            hass,
            make_service_info(
                bytes.fromhex(event["hex"]),
                name=capture["local_name"],
                # The Power Cool and Power Freeze logs hold no signal strength.
                rssi=event.get("rssi", LOGGED_WITHOUT_RSSI),
            ),
        )
        await hass.async_block_till_done()


def ad_structures(raw: bytes) -> list[tuple[int, bytes]]:
    """Split raw advertising data into ``(AD type, data)`` structures."""
    structures: list[tuple[int, bytes]] = []
    position = 0
    while position < len(raw) and (length := raw[position]):
        structures.append(
            (raw[position + 1], raw[position + 2 : position + 1 + length])
        )
        position += 1 + length
    return structures


@dataclass(frozen=True)
class Delivery:
    """One advertisement as a scanner reports it to Home Assistant."""

    payload: bytes | None
    name: str | None
    raw: bytes


def deliver(raw: bytes, known_name: str | None = None) -> Delivery:
    """Build what a scanner reports for raw advertising data.

    Scanners keep one manufacturer payload per company id, so when the data
    holds several (an ADV_IND followed by its SCAN_RSP) the last one wins.
    """
    payload: bytes | None = None
    name = known_name
    for ad_type, data in ad_structures(raw):
        if (
            ad_type == AD_TYPE_MANUFACTURER_DATA
            and int.from_bytes(data[:2], "little") == SAMSUNG_COMPANY_ID
        ):
            payload = data[2:]
        elif ad_type == AD_TYPE_COMPLETE_LOCAL_NAME:
            name = data.decode()
    return Delivery(payload, name, raw)


def scanner_deliveries(pdus: list[dict[str, Any]], *, active: bool) -> list[Delivery]:
    """Model how a scanner reports the PDUs captured on the air.

    A passive scanner never requests scan responses: it reports each ADV_IND
    on its own. An active scanner reports an ADV_IND together with the
    SCAN_RSP that answered it, and remembers the local name it learned.
    """
    deliveries: list[Delivery] = []
    name: str | None = None
    for index, pdu in enumerate(pdus):
        raw = bytes.fromhex(pdu["ad_hex"])
        if pdu["pdu_type"] == PDU_SCAN_RSP:
            # Always answers the ADV_IND right before it, handled below.
            assert index > 0
            assert pdus[index - 1]["pdu_type"] == PDU_ADV_IND
            continue
        assert pdu["pdu_type"] == PDU_ADV_IND
        if (
            active
            and index + 1 < len(pdus)
            and pdus[index + 1]["pdu_type"] == PDU_SCAN_RSP
        ):
            raw += bytes.fromhex(pdus[index + 1]["ad_hex"])
        delivery = deliver(raw, name)
        if active:
            name = delivery.name
        deliveries.append(delivery)
    return deliveries


async def replay_deliveries(
    hass: HomeAssistant,
    deliveries: Iterable[Delivery],
    *,
    with_raw: bool,
    address: str = FRIDGE_ADDRESS,
) -> None:
    """Feed modelled scanner reports to Home Assistant, in order."""
    for delivery in deliveries:
        inject_service_info(
            hass,
            make_service_info(
                delivery.payload,
                address=address,
                name=delivery.name,
                raw=delivery.raw if with_raw else None,
            ),
        )
        await hass.async_block_till_done()


def refrigerator_device(hass: HomeAssistant, entry_id: str) -> dr.DeviceEntry:
    """Return the only device of a config entry."""
    devices = dr.async_entries_for_config_entry(dr.async_get(hass), entry_id)
    assert len(devices) == 1
    return devices[0]


@pytest.fixture
def us_customary(hass: HomeAssistant) -> None:
    """Show temperatures in Fahrenheit, the unit the refrigerator broadcasts."""
    hass.config.units = US_CUSTOMARY_SYSTEM


@pytest.mark.usefixtures("us_customary")
async def test_replay_door_capture(hass: HomeAssistant) -> None:
    """Both fridge doors are opened and closed: the door sensor follows."""
    capture = load_fixture("rf25c5551sr_door_test.json")
    marks = [event["t"] for event in capture["events"] if "mark" in event]
    frames = [event for event in capture["events"] if "hex" in event]
    # The operator pressed a button once per door action: three open/close
    # pairs, starting from closed doors.
    cycles, unpaired = divmod(len(marks), 2)
    assert (cycles, unpaired) == (3, 0)
    assert len(frames) > 400
    entry = await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")

    await replay_events(hass, capture, recorder)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_DOOR) == [STATE_OFF] + [STATE_ON, STATE_OFF] * cycles
    door_times = recorder.times(KEY_DOOR)
    assert door_times == sorted(door_times)
    # The doors were closed when the capture began, and the last one was shut
    # again before the operator's last mark.
    assert frames[0]["t"] < door_times[0] < door_times[1]
    assert door_times[-1] < marks[-1]
    # Nothing else moved: one state each, written when the entity was created.
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_POWER_COOL) == [STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF]
    for key in (KEY_FRIDGE_TEMPERATURE, KEY_FREEZER_TEMPERATURE):
        state = hass.states.get(recorder.entity_ids[key])
        assert state is not None
        assert (
            state.attributes[ATTR_UNIT_OF_MEASUREMENT] == UnitOfTemperature.FAHRENHEIT
        )

    assert entry.title == "Samsung Refrigerator (231A)"
    assert entry.data == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    device = refrigerator_device(hass, entry.entry_id)
    assert device.name == "Samsung Refrigerator (231A)"
    assert device.model == "Refrigerator"
    assert hass.config_entries.flow.async_progress() == []


@pytest.mark.usefixtures("us_customary")
async def test_replay_freezer_drawer_capture(hass: HomeAssistant) -> None:
    """The freezer drawer is pulled open and pushed shut around the cues."""
    capture = load_fixture("rf25c5551sr_freezer_drawer.json")
    cues = {event["cue"]: event["t"] for event in capture["events"] if "cue" in event}
    assert list(cues) == ["OPEN_CUE", "CLOSE_CUE", "DONE"]
    await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")

    await replay_events(hass, capture, recorder)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_DOOR) == [STATE_OFF, STATE_ON, STATE_OFF]
    seen_at, opened_at, closed_at = recorder.times(KEY_DOOR)
    # The operator reacts to a cue, so each action follows its cue.
    assert seen_at < cues["OPEN_CUE"] < opened_at < cues["CLOSE_CUE"] < closed_at
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_POWER_COOL) == [STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF]


@pytest.mark.usefixtures("us_customary")
@pytest.mark.parametrize(
    "already_listening",
    [True, False],
    ids=["listening-before-the-capture", "capture-only"],
)
async def test_replay_setpoint_capture(
    hass: HomeAssistant, already_listening: bool
) -> None:
    """The fridge setpoint is lowered to 36 F in the app and restored to 37 F."""
    capture = load_fixture("rf25c5551sr_setpoint.json")
    # "tap_fridge_temp_down_37_to_36" and "tap_fridge_temp_up_restore_37".
    taps = [
        (event["t"], event["action"].rsplit("_", 1)[1])
        for event in capture["events"]
        if event.get("action", "").startswith("tap_fridge_temp_")
    ]
    assert [target for _, target in taps] == ["36", "37"]
    await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")
    expected = [target for _, target in taps]
    if already_listening:
        # The capture starts seconds before the first tap and holds no status
        # frame from before it. Home Assistant normally already knows the
        # refrigerator by then: 37 F, as the idle frame says.
        recorder.now = -1.0
        inject_service_info(hass, make_service_info(FRIDGE_IDLE, name="Fridge"))
        await hass.async_block_till_done()
        expected = ["37", *expected]

    await replay_events(hass, capture, recorder)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == expected
    # Each new setpoint shows up after its tap, and before the next tap.
    changed_at = recorder.times(KEY_FRIDGE_TEMPERATURE)[-len(taps) :]
    (lowered_at, _), (restored_at, _) = taps
    assert lowered_at < changed_at[0] < restored_at < changed_at[1]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]
    assert recorder.states(KEY_POWER_COOL) == [STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF]


RAPID_MODE_CAPTURES = [
    pytest.param(
        "rf25c5551sr_power_cool.json",
        KEY_POWER_COOL,
        KEY_POWER_FREEZE,
        FRIDGE_POWER_COOL,
        "Fridge, Power cool",
        id="power-cool",
    ),
    pytest.param(
        "rf25c5551sr_power_freeze.json",
        KEY_POWER_FREEZE,
        KEY_POWER_COOL,
        FRIDGE_POWER_FREEZE,
        "Freezer, Power freeze",
        id="power-freeze",
    ),
]


@pytest.mark.usefixtures("us_customary")
@pytest.mark.parametrize(
    ("fixture", "mode", "other_mode", "mode_frame", "shown_by_app"),
    RAPID_MODE_CAPTURES,
)
async def test_replay_rapid_mode_capture(
    hass: HomeAssistant,
    fixture: str,
    mode: str,
    other_mode: str,
    mode_frame: bytes,
    shown_by_app: str,
) -> None:
    """Power Cool or Power Freeze is switched on and off: temperatures stay."""
    capture = load_fixture(fixture)
    frames = [
        bytes.fromhex(event["hex"]) for event in capture["events"] if "hex" in event
    ]
    # The probe logged every change once: the mode frame, then the idle frame.
    assert frames[-2:] == [mode_frame, FRIDGE_IDLE]
    switched_on, switched_off = (
        event["t"] for event in capture["events"] if "action" in event
    )
    before, during, after = (
        event["display"] for event in capture["events"] if "display" in event
    )
    # While the mode ran, the app showed its name in place of the temperature.
    assert before == after == ["Fridge, 37°F", "Freezer, 0°F"]
    assert shown_by_app in during
    await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")
    # Home Assistant normally knows the refrigerator before a mode is switched
    # on, and the Power Cool log holds no status frame from before the tap.
    recorder.now = -1.0
    inject_service_info(hass, make_service_info(FRIDGE_IDLE, name="Fridge"))
    await hass.async_block_till_done()

    await replay_events(hass, capture, recorder)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(mode) == [STATE_OFF, STATE_ON, STATE_OFF]
    _, on_at, off_at = recorder.times(mode)
    # Log times are whole seconds; the probe noted the Power Freeze frame in
    # the second of the tap that ended the mode.
    assert switched_on < on_at <= switched_off < off_at
    # The hidden temperature kept its value: no state was written for it.
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(other_mode) == [STATE_OFF]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]


@pytest.mark.usefixtures("us_customary")
async def test_replay_power_cool_capture_from_cold_start(hass: HomeAssistant) -> None:
    """A refrigerator first heard during Power Cool shows 37 F once it ends."""
    capture = load_fixture("rf25c5551sr_power_cool.json")
    await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")

    await replay_events(hass, capture, recorder)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_POWER_COOL) == [STATE_ON, STATE_OFF]
    # Nothing was known about the fridge compartment until the mode ended.
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == [STATE_UNKNOWN, "37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]


@pytest.mark.parametrize("active", [False, True], ids=["passive", "active"])
def test_scanner_model_matches_home_assistant_parser(active: bool) -> None:
    """The delivery model agrees with Home Assistant's advertisement parser."""
    pdus = load_fixture("hackrf_ch37.json")["fridge"]

    deliveries = scanner_deliveries(pdus, active=active)

    assert len(deliveries) == sum(pdu["pdu_type"] == PDU_ADV_IND for pdu in pdus)
    for delivery in deliveries:
        name, _, _, manufacturer_data, _ = parse_advertisement_data_bytes(delivery.raw)
        assert manufacturer_data == {SAMSUNG_COMPANY_ID: delivery.payload}
        # Only the name can differ: the model also remembers an earlier one.
        assert name in (delivery.name, None)


def test_scanner_model_deliveries() -> None:
    """Active scanning hides identity frames behind the bare serial tail."""
    pdus = load_fixture("hackrf_ch37.json")["fridge"]

    passive = {delivery.payload for delivery in scanner_deliveries(pdus, active=False)}
    assert passive == {FRIDGE_420C, FRIDGE_IDLE, FRIDGE_SETPOINT_36F}
    assert {delivery.name for delivery in scanner_deliveries(pdus, active=False)} == {
        None
    }
    # An identity frame that was answered is reported as the scan response.
    active_deliveries = scanner_deliveries(pdus, active=True)
    assert {delivery.payload for delivery in active_deliveries} == passive | {SCAN_RSP}
    merged = [delivery for delivery in active_deliveries if len(delivery.raw) == 62]
    assert len(merged) == sum(pdu["pdu_type"] == PDU_SCAN_RSP for pdu in pdus)
    assert {delivery.payload for delivery in merged} == {SCAN_RSP}
    assert {delivery.name for delivery in merged} == {"Fridge"}


@pytest.mark.usefixtures("us_customary")
@pytest.mark.parametrize(
    ("active", "with_raw"),
    [(False, True), (False, False), (True, True), (True, False)],
    ids=["passive", "passive-without-raw", "active", "active-without-raw"],
)
async def test_replay_hackrf_capture(
    hass: HomeAssistant, active: bool, with_raw: bool
) -> None:
    """Raw PDUs from the air decode the same under passive and active scanning."""
    capture = load_fixture("hackrf_ch37.json")
    assert capture["fridge_address"] == FRIDGE_ADDRESS
    deliveries = scanner_deliveries(capture["fridge"], active=active)
    assert len(deliveries) > 300
    # The first scan response, if the scanner asks for any.
    first_tail = next(
        (
            index
            for index, delivery in enumerate(deliveries)
            if delivery.payload == SCAN_RSP
        ),
        len(deliveries),
    )
    assert (first_tail < len(deliveries)) is active
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    recorder = record_states(hass, "samsung_refrigerator")

    # Until a scan response is heard the appliance has no serial number tail.
    await replay_deliveries(hass, deliveries[:first_tail], with_raw=with_raw)
    assert entry.title == "Samsung Refrigerator"
    assert entry.data == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    assert refrigerator_device(hass, entry.entry_id).name == "Samsung Refrigerator"

    await replay_deliveries(hass, deliveries[first_tail:], with_raw=with_raw)

    # The same run as the setpoint capture: 37 F -> 36 F -> 37 F.
    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37", "36", "37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]
    assert recorder.states(KEY_POWER_COOL) == [STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF]
    # The identity frame was decoded in every mode.
    registry = er.async_get(hass)
    for key in ("setup_id", "wifi_mac"):
        assert registry.async_get_entity_id(
            SENSOR_DOMAIN, DOMAIN, f"{FRIDGE_ADDRESS}-{key}"
        )
    assert registry.async_get_entity_id(
        BINARY_SENSOR_DOMAIN, DOMAIN, f"{FRIDGE_ADDRESS}-smartthings_onboarded"
    )

    # The serial number tail is only sent in the scan response.
    serial_tail = "231A" if active else None
    title = "Samsung Refrigerator (231A)" if active else "Samsung Refrigerator"
    assert entry.runtime_data.appliance.serial_tail == serial_tail
    assert entry.data == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: serial_tail}
    assert entry.title == title
    device = refrigerator_device(hass, entry.entry_id)
    assert device.name == title
    assert device.name_by_user is None
    assert device.manufacturer == "Samsung"
    assert device.model == "Refrigerator"
    door = hass.states.get(recorder.entity_ids[KEY_DOOR])
    assert door is not None
    assert door.attributes[ATTR_FRIENDLY_NAME] == f"{title} Door"
    assert hass.config_entries.flow.async_progress() == []
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1


async def test_replay_other_samsung_products(hass: HomeAssistant) -> None:
    """Nearby Samsung TVs and the like start no flow and create no entities."""
    capture = load_fixture("hackrf_ch37.json")
    others = capture["other_samsung"]
    assert {other["prefix"] for other in others} >= {"4204"}
    assert all(other["address"] != FRIDGE_ADDRESS for other in others)
    entry = await setup_entry(hass, title="Samsung Refrigerator", serial_tail=None)
    inject_service_info(hass, make_service_info(FRIDGE_IDLE))
    await hass.async_block_till_done(wait_background_tasks=True)
    registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    entity_ids = {
        entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    }
    entity_count = len(registry.entities)
    device_ids = {device.id for device in device_registry.devices}
    states = {state.entity_id: state.state for state in hass.states.async_all()}
    assert entity_ids
    assert states
    assert refrigerator_device(hass, entry.entry_id).id in device_ids

    for other in others:
        inject_service_info(
            hass,
            make_service_info(
                bytes.fromhex(other["manufacturer_hex"]), address=other["address"]
            ),
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    assert hass.config_entries.flow.async_progress() == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]
    assert {
        entity.entity_id
        for entity in er.async_entries_for_config_entry(registry, entry.entry_id)
    } == entity_ids
    assert len(registry.entities) == entity_count
    assert {state.entity_id: state.state for state in hass.states.async_all()} == states
    assert {device.id for device in device_registry.devices} == device_ids

    # Setting up manually does not offer them either.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT
    assert result["reason"] == "no_devices_found"


@pytest.mark.usefixtures("us_customary")
async def test_replay_hackrf_capture_from_discovery(hass: HomeAssistant) -> None:
    """Of everything on the air only the refrigerator is discovered and set up."""
    capture = load_fixture("hackrf_ch37.json")
    for other in capture["other_samsung"]:
        inject_service_info(
            hass,
            make_service_info(
                bytes.fromhex(other["manufacturer_hex"]), address=other["address"]
            ),
        )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.config_entries.flow.async_progress() == []
    assert hass.config_entries.async_entries(DOMAIN) == []
    assert len(er.async_get(hass).entities) == 0

    # The first two PDUs of the refrigerator: its identity, then its status.
    identity, status, *later = scanner_deliveries(capture["fridge"], active=False)
    assert identity.payload == FRIDGE_420C
    assert status.payload == FRIDGE_IDLE
    # The identity frame starts the flow, which then waits for the status
    # frame to learn what kind of appliance it found. Give it the time it has
    # in production; the status frame is already there, so nothing is waited.
    with patch(
        "custom_components.samsung_ble.config_flow.ADVERTISEMENT_WAIT_TIMEOUT",
        const.ADVERTISEMENT_WAIT_TIMEOUT,
    ):
        for delivery in (identity, status):
            inject_service_info(
                hass, make_service_info(delivery.payload, raw=delivery.raw)
            )
        await hass.async_block_till_done(wait_background_tasks=True)

    flows = hass.config_entries.flow.async_progress()
    assert len(flows) == 1
    assert flows[0]["handler"] == DOMAIN
    assert flows[0]["step_id"] == "bluetooth_confirm"
    assert flows[0]["context"]["source"] == SOURCE_BLUETOOTH
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {"name": "Samsung Refrigerator"}
    assert hass.config_entries.async_entries(DOMAIN) == []

    recorder = record_states(hass, "samsung_refrigerator")
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], user_input={"next_step_id": "add"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Samsung Refrigerator"
    assert result["data"] == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: None}
    entry = result["result"]
    assert entry.unique_id == FRIDGE_ADDRESS

    await replay_deliveries(hass, later, with_raw=True)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37", "36", "37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]
    assert entry.title == "Samsung Refrigerator"
    assert refrigerator_device(hass, entry.entry_id).name == "Samsung Refrigerator"
    assert hass.config_entries.flow.async_progress() == []
    assert hass.config_entries.async_entries(DOMAIN) == [entry]


PROXY_TAPS = [
    "tap_power_cool_on",
    "tap_power_cool_off_restore",
    "tap_power_freeze_on",
    "tap_power_freeze_off_restore",
    "tap_fridge_temp_down_37_to_36",
    "tap_fridge_temp_up_restore_37",
]


async def replay_proxy_reports(
    hass: HomeAssistant,
    capture: dict[str, Any],
    recorder: StateRecorder | None = None,
    *,
    with_raw: bool,
    settle: bool = True,
) -> None:
    """Feed every report of an ESPHome proxy capture to Home Assistant, in order."""
    name: str | None = None
    for event in capture["events"]:
        if recorder is not None:
            recorder.now = event["t"]
        if "raw" not in event:
            continue  # a tap in the app, or what the app displayed
        delivery = deliver(bytes.fromhex(event["raw"]), name)
        name = delivery.name
        inject_service_info(
            hass,
            make_service_info(
                delivery.payload,
                name=delivery.name,
                rssi=event["rssi"],
                raw=delivery.raw if with_raw else None,
            ),
        )
        if settle:
            await hass.async_block_till_done()
        else:
            # A flow that is listening takes each report in as it arrives.
            for _ in range(5):
                await asyncio.sleep(0)


def test_proxy_reports_are_31_or_62_bytes_with_zero_fill() -> None:
    """The proxy reports 31 bytes, or 62 with the unused bytes zeroed."""
    reports = [
        bytes.fromhex(event["raw"])
        for event in load_fixture("esphome_proxy.json")["events"]
        if "raw" in event
    ]
    assert {len(raw) for raw in reports} == {31, 62}
    payloads = {tuple(iter_raw_manufacturer_payloads(raw)) for raw in reports}
    # A zero length byte ends the advertising data: the fill adds no payload.
    assert payloads == {
        (FRIDGE_420C,),
        (FRIDGE_420C, SCAN_RSP),
        (FRIDGE_IDLE,),
        (FRIDGE_POWER_COOL,),
        (FRIDGE_POWER_FREEZE,),
        (FRIDGE_SETPOINT_36F,),
    }
    padded = [raw for raw in reports if len(raw) == 62]
    assert all(raw.rstrip(b"\x00") != raw for raw in padded)
    for raw in reports:
        name, _, _, manufacturer_data, _ = parse_advertisement_data_bytes(raw)
        delivery = deliver(raw)
        # Home Assistant keeps one payload per company: the scan response's.
        assert manufacturer_data == {SAMSUNG_COMPANY_ID: delivery.payload}
        assert name == delivery.name
        assert delivery.payload == iter_raw_manufacturer_payloads(raw)[-1]


@pytest.mark.usefixtures("us_customary")
@pytest.mark.parametrize(
    "with_raw", [True, False], ids=["with-raw-advertisement", "parsed-fields-only"]
)
async def test_replay_esphome_proxy_capture(
    hass: HomeAssistant, with_raw: bool
) -> None:
    """Both modes and the setpoint are switched while a proxy is listening."""
    capture = load_fixture("esphome_proxy.json")
    assert capture["fridge_address"] == FRIDGE_ADDRESS
    taps = {e["action"]: e["t"] for e in capture["events"] if "action" in e}
    assert list(taps) == PROXY_TAPS
    cool_on, cool_off, freeze_on, freeze_off, lowered, restored = taps.values()
    displays = [e["display"] for e in capture["events"] if "display" in e]
    # The app named the mode in place of the temperature while a mode ran.
    assert displays == [
        ["Fridge, 37°F", "Freezer, 0°F"],
        ["Fridge, Power cool", "Freezer, 0°F"],
        ["Fridge, 37°F", "Freezer, 0°F"],
        ["Fridge, 37°F", "Freezer, Power freeze"],
        ["Fridge, 37°F", "Freezer, 0°F"],
        ["Fridge, 36°F", "Freezer, 0°F"],
        ["Fridge, 37°F", "Freezer, 0°F"],
    ]
    entry = await setup_entry(hass)
    recorder = record_states(hass, "samsung_refrigerator_231a")

    await replay_proxy_reports(hass, capture, recorder, with_raw=with_raw)

    assert_recorded_entities_are_registered(hass, recorder)
    assert recorder.states(KEY_POWER_COOL) == [STATE_OFF, STATE_ON, STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_OFF, STATE_ON, STATE_OFF]
    # Each temperature kept its value while its compartment showed a mode.
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["37", "36", "37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == ["0"]
    assert recorder.states(KEY_DOOR) == [STATE_OFF]
    # Every change follows its tap and precedes the next one.
    _, cool_seen, cool_gone = recorder.times(KEY_POWER_COOL)
    _, freeze_seen, freeze_gone = recorder.times(KEY_POWER_FREEZE)
    _, lowered_seen, restored_seen = recorder.times(KEY_FRIDGE_TEMPERATURE)
    assert cool_on < cool_seen < cool_off < cool_gone < freeze_on
    assert freeze_on < freeze_seen < freeze_off < freeze_gone < lowered
    assert lowered < lowered_seen < restored < restored_seen
    assert entry.title == "Samsung Refrigerator (231A)"
    assert entry.runtime_data.appliance.serial_tail == "231A"
    assert hass.config_entries.flow.async_progress() == []


@pytest.mark.usefixtures("us_customary")
@pytest.mark.parametrize(
    "with_raw", [True, False], ids=["with-raw-advertisement", "parsed-fields-only"]
)
async def test_replay_esphome_proxy_capture_from_discovery(
    hass: HomeAssistant, with_raw: bool
) -> None:
    """The refrigerator is discovered through the proxy; its neighbors are not."""
    capture = load_fixture("esphome_proxy.json")
    others = capture["other_samsung"]
    assert len(others) >= 4
    for other in others:
        raw = bytes.fromhex(other["raw"])
        assert other["address"] != FRIDGE_ADDRESS
        for payload in iter_raw_manufacturer_payloads(raw):
            assert not is_supported_frame(parse_samsung_manufacturer_data(payload))
        delivery = deliver(raw)
        inject_service_info(
            hass,
            make_service_info(
                delivery.payload,
                address=other["address"],
                rssi=other["rssi"],
                raw=raw if with_raw else None,
            ),
        )
    await hass.async_block_till_done(wait_background_tasks=True)
    assert hass.config_entries.flow.async_progress() == []

    # Load the flow once, so that the discovery below never waits on an import.
    result = await hass.config_entries.flow.async_init(
        DOMAIN, context={"source": SOURCE_USER}
    )
    assert result["type"] is FlowResultType.ABORT

    reports = [event for event in capture["events"] if "raw" in event]
    reported = [deliver(bytes.fromhex(event["raw"])).payload for event in reports]
    # Home Assistant reports one payload per company. For an identity frame
    # that arrives with its scan response that is the serial tail, which the
    # discovery matchers do not look for: the bare identity frame after it is
    # the first report that starts a flow.
    assert reported[:2] == [SCAN_RSP, FRIDGE_420C]
    first_status = reported.index(FRIDGE_IDLE)
    # Identity frames were all the proxy reported for the first eight seconds.
    # The flow waits that long to learn what kind of appliance it found.
    assert first_status == 10
    assert 8 < reports[first_status]["t"] < const.ADVERTISEMENT_WAIT_TIMEOUT
    with patch(
        "custom_components.samsung_ble.config_flow.ADVERTISEMENT_WAIT_TIMEOUT",
        const.ADVERTISEMENT_WAIT_TIMEOUT,
    ):
        await replay_proxy_reports(
            hass,
            {"events": reports[: first_status + 1]},
            with_raw=with_raw,
            settle=False,
        )
        await hass.async_block_till_done(wait_background_tasks=True)

    flows = hass.config_entries.flow.async_progress()
    assert [flow["context"]["source"] for flow in flows] == [SOURCE_BLUETOOTH]
    assert flows[0]["context"]["unique_id"] == FRIDGE_ADDRESS
    assert flows[0]["context"]["title_placeholders"] == {
        "name": "Samsung Refrigerator (231A)"
    }
    result = await hass.config_entries.flow.async_configure(
        flows[0]["flow_id"], {"next_step_id": "add"}
    )
    await hass.async_block_till_done()
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Samsung Refrigerator (231A)"
    assert result["data"] == {CONF_DEVICE_TYPE: 0x00, CONF_SERIAL_TAIL: "231A"}
    entry = result["result"]
    recorder = record_states(hass, "samsung_refrigerator_231a")

    await replay_proxy_reports(
        hass, {"events": capture["events"]}, recorder, with_raw=with_raw
    )

    assert_recorded_entities_are_registered(hass, recorder)
    # The entities existed before the recording began: only changes follow.
    assert recorder.states(KEY_POWER_COOL) == [STATE_ON, STATE_OFF]
    assert recorder.states(KEY_POWER_FREEZE) == [STATE_ON, STATE_OFF]
    assert recorder.states(KEY_FRIDGE_TEMPERATURE) == ["36", "37"]
    assert recorder.states(KEY_FREEZER_TEMPERATURE) == []
    assert recorder.states(KEY_DOOR) == []
    assert entry.title == "Samsung Refrigerator (231A)"
    assert refrigerator_device(hass, entry.entry_id).name == entry.title
    assert hass.config_entries.flow.async_progress() == []
    assert len(hass.config_entries.async_entries(DOMAIN)) == 1
