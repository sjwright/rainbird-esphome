from pathlib import Path
import re
import shutil
import subprocess

import pytest

REPO = Path(__file__).resolve().parents[2]
COMPONENTS = REPO / "components"
ESPHOME = shutil.which("esphome")

pytestmark = pytest.mark.skipif(ESPHOME is None, reason="esphome is not installed")


def _esphome_version() -> tuple[int, int]:
    if ESPHOME is None:
        return (0, 0)
    result = subprocess.run([ESPHOME, "version"], capture_output=True, text=True, check=False)
    match = re.search(r"(\d+)\.(\d+)", result.stdout + result.stderr)
    return (int(match.group(1)), int(match.group(2))) if match else (0, 0)


ESPHOME_VERSION = _esphome_version()

COMMITTED = [
    REPO / "examples/minimal.yaml",
    REPO / "examples/sniffer.yaml",
    REPO / "tests/components/rainbird/test.esp32-idf.yaml",
    REPO / "tests/components/rainbird/test.esp32-ard.yaml",
    REPO / "tests/components/rainbird/test.esp32-c3-idf.yaml",
    REPO / "tests/components/rainbird/test.ends-at-only.yaml",
    REPO / "tests/components/rainbird/validate.esp32-idf.yaml",
]


def _run(
    path: Path, cwd: Path, command: str = "config", *options: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [ESPHOME, command, *options, str(path)],
        cwd=cwd,
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )


def _yaml(
    *,
    variant: str = "esp32",
    model: str = "ESP-TM2",
    transmitter: bool = True,
    listen_only: bool = False,
    duty: str = "100%",
    non_blocking: bool | None = True,
    receive_symbols: int | None = 448,
    rx_rmt: int | None = 448,
    tx_rmt: int | None = None,
    idle: str = "4ms",
    filter_us: str = "50us",
    zones: str = "    - zone: 1\n      name: Front",
    programs: str = "",
    rainbird_extra: str = "",
    extra: str = "",
) -> str:
    # C2 and C61 reject RMT keys in the receiver schema, before our check.
    receiver = ["  pin: GPIO4", f"  idle: {idle}", f"  filter: {filter_us}"]
    if receive_symbols is not None:
        receiver.append(f"  receive_symbols: {receive_symbols}")
    if rx_rmt is not None:
        receiver.append(f"  rmt_symbols: {rx_rmt}")
    tx_lines = ["  pin: GPIO5", f"  carrier_duty_percent: {duty}"]
    if non_blocking is not None:
        tx_lines.append(f"  non_blocking: {'true' if non_blocking else 'false'}")
    if tx_rmt is not None:
        tx_lines.append(f"  rmt_symbols: {tx_rmt}")
    transmitter_yaml = ""
    if transmitter:
        transmitter_yaml = "remote_transmitter:\n" + "\n".join(tx_lines) + "\n"
    listen = "  listen_only: true\n" if listen_only else ""
    program_yaml = f"  programs:\n{programs}\n" if programs else ""
    return f"""\
esphome:
  name: rainbird-config-test
  min_version: 2026.9.0

esp32:
  variant: {variant}

logger:

wifi:
  ssid: test-ssid
  password: test-password

ota:
  - platform: esphome

external_components:
  - source:
      type: local
      path: {COMPONENTS}
    components:
      - rainbird

{transmitter_yaml}remote_receiver:
{chr(10).join(receiver)}

rainbird:
  model: {model}
{listen}{rainbird_extra}  zones:
{zones}
{program_yaml}{extra}"""


def _expect_fail(tmp_path: Path, needle: str, **kwargs) -> None:
    path = tmp_path / "fail.yaml"
    path.write_text(_yaml(**kwargs))
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode != 0, blob
    assert needle in blob, blob


@pytest.mark.parametrize("path", COMMITTED, ids=lambda path: path.name)
def test_committed_configs(path: Path):
    result = _run(path, REPO)
    assert result.returncode == 0, result.stdout + result.stderr


def test_omitted_hub_id_does_not_clash_with_the_namespace(tmp_path: Path):
    """A hub variable called `rainbird` validates and then does not compile."""
    path = tmp_path / "auto-id.yaml"
    path.write_text(_yaml())
    result = _run(path, tmp_path, "compile", "--only-generate")
    assert result.returncode == 0, result.stdout + result.stderr
    (main,) = tmp_path.glob(".esphome/build/*/src/main.cpp")
    code = main.read_text()
    assert re.search(r"\brainbird_hub->set_model_name\(", code)
    assert not re.search(r"\brainbird->", code)


def test_omitted_hub_id_keeps_the_generated_id_prefix(tmp_path: Path):
    """Those ids are config API, so they do not follow the hub's own default."""
    config = _config(tmp_path)
    assert "id: rainbird_zone1_valve_switch" in config
    assert "id: rainbird_program_a_start_button" in config
    assert "id: rainbird_stop_button" in config
    assert "rainbird_hub_" not in config
    assert "rainbirdcomponent" not in config


def test_second_hub_id_is_rainbird_2(tmp_path: Path):
    path = tmp_path / "two-hubs.yaml"
    path.write_text(
        f"""\
esphome:
  name: rainbird-two
  min_version: 2026.9.0

esp32:
  variant: esp32c3

logger:

wifi:
  ssid: test-ssid
  password: test-password

ota:
  - platform: esphome

external_components:
  - source:
      type: local
      path: {COMPONENTS}
    components:
      - rainbird

# The C3 has two 48-symbol receive blocks. Two receivers get one each.
remote_receiver:
  - id: rx_a
    pin: GPIO4
    idle: 4ms
    filter: 50us
    receive_symbols: 448
    rmt_symbols: 48
  - id: rx_b
    pin: GPIO5
    idle: 4ms
    filter: 50us
    receive_symbols: 448
    rmt_symbols: 48

rainbird:
  - model: ESP-TM2
    listen_only: true
    receiver_id: rx_a
    zones:
      - zone: 1
        name: Front
    programs: []
  - model: ESP-TM2
    listen_only: true
    receiver_id: rx_b
    zones:
      - zone: 1
        name: Back
    programs: []
"""
    )
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode == 0, blob
    assert "rainbird_zone1_valve_switch" in blob
    assert "rainbird_2_zone1_valve_switch" in blob
    assert "rainbirdcomponent" not in blob


def test_listen_only_without_transmitter(tmp_path: Path):
    path = tmp_path / "listen.yaml"
    path.write_text(_yaml(transmitter=False, listen_only=True))
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_carrier_must_be_baseband(tmp_path: Path):
    _expect_fail(tmp_path, "carrier_duty_percent: 100%", duty="50%")


def test_transmitter_must_be_non_blocking(tmp_path: Path):
    _expect_fail(tmp_path, "non_blocking: true", non_blocking=False)


def test_receive_symbols_omitted(tmp_path: Path):
    _expect_fail(tmp_path, "receive_symbols: 448", receive_symbols=None)


def test_receive_symbols_too_small(tmp_path: Path):
    _expect_fail(tmp_path, "receive_symbols: 448", receive_symbols=384)


def test_original_esp32_rmt_symbols(tmp_path: Path):
    _expect_fail(tmp_path, "rmt_symbols: 448", rx_rmt=384)


def test_idle_too_long_and_too_short(tmp_path: Path):
    _expect_fail(tmp_path, "1ms", idle="50ms")
    _expect_fail(tmp_path, "1ms", idle="100us")


def test_filter_eats_half_bits(tmp_path: Path):
    _expect_fail(tmp_path, "filter: 50us", filter_us="150us")


def test_rmt_symbol_sum(tmp_path: Path):
    _expect_fail(tmp_path, "RMT symbol memory", tx_rmt=256)


@pytest.mark.parametrize(
    ("variant", "needle"),
    [("esp32s2", "ESP32-S2"), ("esp32c2", "ESP32-C2"), ("esp32c61", "ESP32-C61")],
)
def test_unsupported_variants(tmp_path: Path, variant: str, needle: str):
    kwargs: dict = {}
    if variant == "esp32s2":
        # Legal per-channel RMT size for S2 so our unsupported-chip check runs on 2026.11+.
        kwargs = {"rx_rmt": 256}
    elif variant in ("esp32c2", "esp32c61"):
        kwargs = {
            "receive_symbols": None,
            "rx_rmt": None,
            "non_blocking": None,
        }
    _expect_fail(tmp_path, needle, variant=variant, **kwargs)


SEND_RAW = """
interval:
  - interval: 60s
    then:
      - rainbird.send_raw: [0x02]
"""


def test_send_raw_needs_experimental(tmp_path: Path):
    _expect_fail(tmp_path, "experimental: true", extra=SEND_RAW)
    path = tmp_path / "raw.yaml"
    path.write_text(_yaml(rainbird_extra="  experimental: true\n", extra=SEND_RAW))
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    path.write_text(
        _yaml(
            transmitter=False,
            listen_only=True,
            rainbird_extra="  experimental: true\n",
            extra=SEND_RAW,
        )
    )
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode != 0, blob
    assert "listen_only" in blob, blob


def test_unknown_model(tmp_path: Path):
    _expect_fail(tmp_path, "Unknown model", model="ESP-ME")
    _expect_fail(tmp_path, "Unknown model", model="ESP-NOPE")


def test_zone_and_program_limits(tmp_path: Path):
    _expect_fail(
        tmp_path,
        "Zone 13",
        zones="    - zone: 13\n      name: Too many",
    )
    _expect_fail(
        tmp_path,
        "listed more than once",
        zones="    - zone: 1\n      name: Front\n    - zone: 1\n      name: Again",
    )
    _expect_fail(
        tmp_path,
        "Program D",
        programs="    - program: D\n      name: Missing",
    )


@pytest.mark.parametrize("letter", ["AB", "BC", '""'])
def test_platform_program_must_be_one_letter(tmp_path: Path, letter: str):
    extra = f"""
button:
  - platform: rainbird
    program: {letter}
    start:
      name: Run it
"""
    _expect_fail(tmp_path, "program letter", programs="    []", extra=extra)


def test_hand_written_entity_cannot_repeat_the_hubs(tmp_path: Path):
    extra = """
switch:
  - platform: rainbird
    zone: 1
    valve:
      name: Front again
"""
    _expect_fail(tmp_path, "already creates this switch valve for zone 1", extra=extra)


def test_hand_written_entities_cannot_repeat_each_other(tmp_path: Path):
    extra = """
switch:
  - platform: rainbird
    zone: 3
    valve:
      name: Side
  - platform: rainbird
    zone: 3
    valve:
      name: Side again
number:
  - platform: rainbird
    zone: 3
    run_duration:
      name: Side duration
"""
    _expect_fail(tmp_path, "defined more than once", extra=extra)


def test_number_platform_rejects_keys_it_would_ignore(tmp_path: Path):
    extra = """
number:
  - platform: rainbird
    zone: 3
    program: A
    run_duration:
      name: Side duration
"""
    _expect_fail(tmp_path, "Remove program", programs="    []", extra=extra)


def test_controller_numbers_have_no_initial_or_restored_value(tmp_path: Path):
    programs = "    - program: A\n      seasonal_adjust_number:\n        restore_value: true"
    _expect_fail(tmp_path, "restore_value", programs=programs)


def test_switches_reject_restore_mode(tmp_path: Path):
    zones = "    - zone: 1\n      name: Front\n      valve_switch:\n        restore_mode: ALWAYS_ON"
    _expect_fail(tmp_path, "restore_mode does nothing", zones=zones)
    extra = """
switch:
  - platform: rainbird
    rain_sensor_bypass:
      name: Ignore rain sensor
      restore_mode: RESTORE_DEFAULT_OFF
"""
    _expect_fail(tmp_path, "restore_mode does nothing", extra=extra)


def test_accept_model_ids_are_16_bit(tmp_path: Path):
    _expect_fail(tmp_path, "accept_model_ids", rainbird_extra="  accept_model_ids: [0x10000]\n")


def test_clock_sync_is_off_unless_configured(tmp_path: Path):
    path = tmp_path / "clock.yaml"
    time = "time:\n  - platform: sntp\n    id: ha_time\n"
    path.write_text(_yaml(rainbird_extra="  time_id: ha_time\n", extra=time))
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode == 0, blob
    assert "clock_sync:" not in blob, blob
    # A bare `clock_sync:` and `schedule:` mean "use the defaults".
    path.write_text(
        _yaml(rainbird_extra="  time_id: ha_time\n  clock_sync:\n  schedule:\n", extra=time)
    )
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode == 0, blob
    assert "max_drift: 30s" in blob, blob


def test_rmt_blocks_round_up(tmp_path: Path):
    # S3 has 8 blocks of 48 (384 symbols). 146 + 194 = 340 <= 384, both valid per channel,
    # but rounding up to whole blocks needs 4 + 5 = 9 blocks.
    path = tmp_path / "fail.yaml"
    path.write_text(_yaml(variant="esp32s3", rx_rmt=146, tx_rmt=194))
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode != 0, blob
    assert "RMT" in blob and "memory" in blob.lower(), blob


def test_c3_receiver_fits_the_receive_blocks(tmp_path: Path):
    # 128 symbols is 3 blocks. A C3 receiver can use only its 2 (96 symbols).
    # Caught by wire.py on 2026.9/10 and by ESPHome's esp32_rmt validator from 2026.11.
    _expect_fail(tmp_path, "96", variant="esp32c3", rx_rmt=128)
    path = tmp_path / "c3.yaml"
    path.write_text(_yaml(variant="esp32c3", rx_rmt=96))
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_zone_device_id(tmp_path: Path):
    # ESPHome 2026.11 made `relation` required on `esphome.devices`.
    relation = "      relation: child\n" if ESPHOME_VERSION >= (2026, 11) else ""
    text = _yaml(zones="    - zone: 1\n      name: Front\n      device_id: front_device")
    text = text.replace(
        "  min_version: 2026.9.0\n",
        f"  min_version: 2026.9.0\n  devices:\n    - id: front_device\n      name: Front lawn\n{relation}",
    )
    path = tmp_path / "device.yaml"
    path.write_text(text)
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode == 0, blob
    assert "device_id: front_device" in blob, blob


def test_max_drift_has_a_floor(tmp_path: Path):
    time = "time:\n  - platform: sntp\n    id: ha_time\n"
    _expect_fail(
        tmp_path,
        "max_drift",
        rainbird_extra="  time_id: ha_time\n  clock_sync:\n    max_drift: 2s\n",
        extra=time,
    )


def test_sync_clock_needs_time_id(tmp_path: Path):
    extra = """
button:
  - platform: rainbird
    sync_clock:
      name: Sync controller clock
"""
    _expect_fail(tmp_path, "sync_clock needs time_id", extra=extra)


def test_test_all_zones_needs_a_test_duration(tmp_path: Path):
    extra = """
button:
  - platform: rainbird
    test_all_zones:
      name: Test all zones
"""
    _expect_fail(
        tmp_path,
        "needs a test_duration number",
        rainbird_extra="  experimental: true\n",
        extra=extra,
    )
    passing = tmp_path / "pass.yaml"
    passing.write_text(
        _yaml(
            rainbird_extra="  experimental: true\n",
            extra=extra
            + "\nnumber:\n  - platform: rainbird\n    test_duration:\n      name: Test minutes\n",
        )
    )
    result = _run(passing, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_start_slot_switch_needs_its_time(tmp_path: Path):
    programs = "    - program: A\n      start_time_switches: true"
    _expect_fail(
        tmp_path,
        "program A start 1 enabled switch needs that slot's start_time",
        programs=programs,
        rainbird_extra="  schedule:\n    allow_writes: true\n",
    )
    passing = tmp_path / "pass.yaml"
    passing.write_text(
        _yaml(
            programs=programs + "\n      start_time_datetimes: true",
            rainbird_extra="  schedule:\n    allow_writes: true\n",
        )
    )
    result = _run(passing, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_ha_actions_package_validates(tmp_path: Path):
    path = tmp_path / "actions.yaml"
    extra = f"""
api:

packages:
  actions: !include {REPO / "packages/ha-actions.yaml"}

number:
  - platform: rainbird
    rain_delay:
      id: rain_delay
      name: Rain delay

button:
  - platform: rainbird
    stop:
      id: stop_watering
      name: Stop watering
"""
    path.write_text(_yaml(extra=extra))
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_valve_needs_its_run_duration(tmp_path: Path):
    zones = "    - zone: 1\n      name: Front\n      run_duration_number: false"
    _expect_fail(tmp_path, "zone 1 valve switch needs that zone's run_duration", zones=zones)
    extra = """
button:
  - platform: rainbird
    zone: 2
    queue:
      name: Queue side
"""
    _expect_fail(tmp_path, "zone 2 queue button needs that zone's run_duration", extra=extra)


def test_settings_are_config_and_maintenance_is_diagnostic(tmp_path: Path):
    # The kind table's categories, icons and number mode reach every domain's schema.
    time = "time:\n  - platform: sntp\n    id: ha_time\n"
    extra = """
number:
  - platform: rainbird
    station_delay:
      name: Delay between zones
button:
  - platform: rainbird
    refresh:
      name: Refresh from controller
datetime:
  - platform: rainbird
    controller_clock:
      name: Controller clock
"""
    path = tmp_path / "categories.yaml"
    path.write_text(_yaml(rainbird_extra="  time_id: ha_time\n", extra=time + extra))
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode == 0, blob

    def block(name: str) -> str:
        start = blob.index(f"name: {name}")
        return blob[start : start + 400]

    assert "entity_category: config" in block("Delay between zones")
    assert "mode: SLIDER" in block("Delay between zones")
    assert "entity_category: diagnostic" in block("Refresh from controller")
    assert "entity_category: config" in block("Controller clock")


def test_refresh_interval_has_a_floor(tmp_path: Path):
    _expect_fail(
        tmp_path, "refresh_interval", rainbird_extra="  schedule:\n    refresh_interval: 10s\n"
    )


def test_full_example_validates(tmp_path: Path):
    # examples/full.yaml pulls the component and the actions package from GitHub. Point both at
    # this checkout, so the example is checked against the code it ships with.
    text = (REPO / "examples/full.yaml").read_text()
    remote_package = "github://sjwright/rainbird-esphome/packages/ha-actions.yaml@main"
    remote_source = "- source: github://sjwright/rainbird-esphome@main"
    assert remote_package in text and remote_source in text
    text = text.replace(remote_package, f"!include {REPO / 'packages/ha-actions.yaml'}")
    text = text.replace(remote_source, f"- source: {{type: local, path: {COMPONENTS}}}")
    text = text.replace("    refresh: 1d\n", "")
    (tmp_path / "full.yaml").write_text(text)
    (tmp_path / "secrets.yaml").write_text(
        'api_encryption_key: "MDEyMzQ1Njc4OWFiY2RlZjAxMjM0NTY3ODlhYmNkZWY="\n'
        "ota_password: example\nwifi_ssid: example\nwifi_password: example-password\n"
    )
    result = _run(tmp_path / "full.yaml", tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr


def test_zone_action_refuses_a_zone_the_model_lacks(tmp_path: Path):
    extra = """
button:
  - platform: template
    name: Run zone 15
    on_press:
      - rainbird.zone.start:
          zone: 15
          duration: 1min
"""
    _expect_fail(tmp_path, "at most 12", extra=extra)


def test_duplicate_controller_control_label(tmp_path: Path):
    extra = """
number:
  - platform: rainbird
    rain_delay:
      name: Rain delay
  - platform: rainbird
    rain_delay:
      name: Rain delay again
"""
    path = tmp_path / "dup.yaml"
    path.write_text(_yaml(extra=extra))
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode != 0, blob
    assert "number rain_delay is defined more than once" in blob, blob
    assert "program None" not in blob, blob


def test_monitor_receiver_must_differ_from_receiver(tmp_path: Path):
    path = tmp_path / "same-rx.yaml"
    text = _yaml(rainbird_extra="  receiver_id: rx\n  monitor_receiver_id: rx\n")
    text = text.replace("remote_receiver:\n  pin:", "remote_receiver:\n  id: rx\n  pin:")
    path.write_text(text)
    result = _run(path, tmp_path)
    blob = result.stdout + result.stderr
    assert result.returncode != 0, blob
    assert "monitor_receiver_id must be a different remote_receiver" in blob, blob


def _config(tmp_path: Path, **kwargs) -> str:
    path = tmp_path / "ok.yaml"
    path.write_text(_yaml(**kwargs))
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


OWN_STOP = """
button:
  - platform: rainbird
    stop:
      name: Halt
"""


def test_a_hub_that_can_water_has_a_stop_button(tmp_path: Path):
    assert "rainbird_stop_button" in _config(tmp_path)
    assert "rainbird_stop_button" not in _config(tmp_path, rainbird_extra="  stop_button: false\n")
    listening = _config(tmp_path, listen_only=True, transmitter=False)
    assert "rainbird_stop_button" not in listening


def _with_button_first(tmp_path: Path, **kwargs) -> str:
    """ESPHome validates `button:` before `rainbird:` when the file has it first."""
    text = _yaml(**kwargs)
    path = tmp_path / "button-first.yaml"
    path.write_text(OWN_STOP.lstrip() + text)
    result = _run(path, tmp_path)
    assert result.returncode == 0, result.stdout + result.stderr
    return result.stdout


def test_a_hand_written_stop_button_counts_wherever_it_is(tmp_path: Path):
    first = _with_button_first(tmp_path)
    assert "rainbird_stop_button" not in first
    assert "name: Halt" in first

    (tmp_path / "stop.yaml").write_text(OWN_STOP)
    packaged = _config(tmp_path, extra="\npackages:\n  stop: !include stop.yaml\n")
    assert "rainbird_stop_button" not in packaged
    assert "name: Halt" in packaged


def test_a_hand_written_stop_button_replaces_the_hubs(tmp_path: Path):
    config = _config(tmp_path, extra=OWN_STOP)
    assert "rainbird_stop_button" not in config
    assert "name: Halt" in config
    _expect_fail(
        tmp_path,
        "stop_button already creates this button stop",
        extra=OWN_STOP,
        rainbird_extra="  stop_button: Stop\n",
    )
