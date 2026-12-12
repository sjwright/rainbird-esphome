"""Final validation for the wire layer (PLAN.md 6.1): the transmitter, the receivers and RMT memory.

The entity checks that run alongside are in entity_checks.py.
"""

from esphome.components import esp32
from esphome.components.remote_base import CONF_RECEIVER_ID, CONF_TRANSMITTER_ID
import esphome.config_validation as cv
from esphome.const import CONF_ID, CONF_PLATFORM, CONF_RMT_SYMBOLS
from esphome.core import CORE
import esphome.final_validate as fv

from .const import (
    ACTION_SEND_RAW,
    CONF_EXPERIMENTAL,
    CONF_LISTEN_ONLY,
    CONF_MONITOR_RECEIVER_ID,
)
from .entity_checks import check_dependencies, declaring
from .models import ESP_TM2

CONF_RECEIVE_SYMBOLS = "receive_symbols"
CONF_NON_BLOCKING = "non_blocking"
CONF_CARRIER_DUTY_PERCENT = "carrier_duty_percent"
CONF_IDLE = "idle"
CONF_FILTER = "filter"

# A queue reply has 35 payload bytes, and escaping can grow its 42-byte frame.
# test_frame.cpp bounds the encoded pulse count, including phase and idle, below 448 symbols.
MIN_RECEIVE_SYMBOLS = ESP_TM2.receive_symbols
# Original ESP32 cannot refill the receiver mid-frame, so the hardware block
# itself has to hold the reply. Ping-pong chips keep a smaller block.
ORIGINAL_RX_SYMBOLS = MIN_RECEIVE_SYMBOLS
MIN_IDLE_US = 1_000
MAX_IDLE_US = 20_000
MAX_FILTER_US = 100

# (memory blocks, blocks a receiver can use, symbols per block), from ESP-IDF
# soc_caps.h. ESP-IDF rounds rmt_symbols up to whole blocks per channel. A
# receiver's blocks must come from the receive channels, which are the last
# ones in the group. A transmitter can use any free block. receive_symbols is
# the RAM buffer, not this.
_RMT_LAYOUT = {
    esp32.VARIANT_ESP32: (8, 8, 64),
    esp32.VARIANT_ESP32S3: (8, 4, 48),
    esp32.VARIANT_ESP32C3: (4, 2, 48),
    esp32.VARIANT_ESP32C5: (4, 2, 48),
    esp32.VARIANT_ESP32C6: (4, 2, 48),
    esp32.VARIANT_ESP32H2: (4, 2, 48),
    esp32.VARIANT_ESP32P4: (8, 4, 48),
}
CONF_USE_DMA = "use_dma"

_SUPPORTED = "ESP32, S3, C3, C5, C6, H2 or P4"
_UNSUPPORTED = {
    esp32.VARIANT_ESP32S2: (
        "ESP32-S2 has 256 RMT symbols, which cannot hold the longest escaped queue reply. "
        f"Use an {_SUPPORTED}."
    ),
    esp32.VARIANT_ESP32C2: (f"ESP32-C2 has no RMT peripheral. Use an {_SUPPORTED}."),
    esp32.VARIANT_ESP32C61: (f"ESP32-C61 has no RMT peripheral. Use an {_SUPPORTED}."),
    esp32.VARIANT_ESP32H4: (
        f"ESP32-H4 has no usable RMT in the current ESP-IDF. Use an {_SUPPORTED}."
    ),
    esp32.VARIANT_ESP32H21: (
        f"ESP32-H21 has no usable RMT in the current ESP-IDF. Use an {_SUPPORTED}."
    ),
}


def _label(config: dict, fallback: str) -> str:
    ident = config.get(CONF_ID)
    name = getattr(ident, "id", None)
    return name or fallback


def _check_receiver(rx: dict, variant: str | None) -> None:
    name = _label(rx, "remote_receiver")
    if CORE.is_esp32:
        symbols = rx.get(CONF_RECEIVE_SYMBOLS)
        if symbols is None or symbols < MIN_RECEIVE_SYMBOLS:
            raise cv.Invalid(
                f"remote_receiver '{name}' has receive_symbols {symbols}. "
                f"Set receive_symbols: {MIN_RECEIVE_SYMBOLS} so escaped queue replies fit."
            )
        if variant == esp32.VARIANT_ESP32:
            block = rx.get(CONF_RMT_SYMBOLS, 0)
            if block < ORIGINAL_RX_SYMBOLS:
                raise cv.Invalid(
                    f"remote_receiver '{name}' has rmt_symbols {block}. The original "
                    "ESP32 does not refill RMT memory mid-frame, so set "
                    f"rmt_symbols: {ORIGINAL_RX_SYMBOLS}. Leave the transmitter at 64."
                )
    idle = rx.get(CONF_IDLE)
    if idle is not None:
        idle_us = idle.total_microseconds
        if idle_us < MIN_IDLE_US or idle_us > MAX_IDLE_US:
            raise cv.Invalid(
                f"remote_receiver '{name}' has idle {idle}. Set idle between 1ms and "
                "20ms (4ms is a good value): longer than a 416µs bit and shorter than "
                "the controller's ~30ms turnaround."
            )
    filt = rx.get(CONF_FILTER)
    if filt is not None and filt.total_microseconds > MAX_FILTER_US:
        raise cv.Invalid(
            f"remote_receiver '{name}' has filter {filt}. Set filter: 50us. "
            "A filter above 100us eats the 208µs half-bits."
        )


def _check_transmitter(tx: dict) -> None:
    name = _label(tx, "remote_transmitter")
    duty = tx.get(CONF_CARRIER_DUTY_PERCENT)
    if duty is not None and int(duty) != 100:
        raise cv.Invalid(
            f"remote_transmitter '{name}' has carrier_duty_percent {duty}%. "
            "Set carrier_duty_percent: 100% (Rain Bird is baseband, no carrier)."
        )
    if tx.get(CONF_NON_BLOCKING) is False:
        raise cv.Invalid(
            f"remote_transmitter '{name}' has non_blocking: false. "
            "Set non_blocking: true so transmitting does not block the main loop."
        )


def _rmt_users(full) -> list[tuple[str, int, bool, bool]]:
    """(name, rmt_symbols, is_receiver, uses_dma) for every RMT channel in the config."""
    users: list[tuple[str, int, bool, bool]] = []
    for domain in ("remote_transmitter", "remote_receiver"):
        entries = full.get(domain) or []
        if isinstance(entries, dict):
            entries = [entries]
        for entry in entries:
            if isinstance(entry, dict) and CONF_RMT_SYMBOLS in entry:
                users.append(
                    (
                        f"{domain} {_label(entry, domain)}",
                        entry[CONF_RMT_SYMBOLS],
                        domain == "remote_receiver",
                        bool(entry.get(CONF_USE_DMA)),
                    )
                )
    lights = full.get("light") or []
    if isinstance(lights, dict):
        lights = [lights]
    for entry in lights:
        if not isinstance(entry, dict):
            continue
        if entry.get(CONF_PLATFORM) != "esp32_rmt_led_strip":
            continue
        if CONF_RMT_SYMBOLS not in entry:
            continue
        users.append(
            (
                f"light {_label(entry, 'light')}",
                entry[CONF_RMT_SYMBOLS],
                False,
                bool(entry.get(CONF_USE_DMA)),
            )
        )
    return users


def _check_rmt_memory(variant: str) -> None:
    """Count whole blocks the way ESP-IDF allocates them, not raw symbols."""
    blocks, rx_blocks, per_block = _RMT_LAYOUT[variant]
    users = _rmt_users(fv.full_config.get())

    def need(symbols: int, dma: bool) -> int:
        # A DMA channel always takes one block; otherwise rmt_symbols rounds up.
        return 1 if dma else -(-symbols // per_block)

    for name, symbols, is_rx, dma in users:
        if is_rx and need(symbols, dma) > rx_blocks:
            raise cv.Invalid(
                f"RMT symbol memory: {name} has rmt_symbols {symbols}, which needs "
                f"{need(symbols, dma)} blocks of {per_block}. A receiver on this chip can use at "
                f"most {rx_blocks} blocks ({rx_blocks * per_block} symbols). Lower rmt_symbols; "
                f"receive_symbols is the RAM buffer and can stay at {MIN_RECEIVE_SYMBOLS}."
            )
    used_rx = sum(need(s, d) for _, s, rx, d in users if rx)
    used = sum(need(s, d) for _, s, _, d in users)
    parts = ", ".join(f"{name} {need(s, d)}" for name, s, _, d in users)
    if used_rx > rx_blocks:
        raise cv.Invalid(
            f"RMT symbol memory: receivers need {used_rx} blocks of {per_block} symbols, "
            f"and this chip has {rx_blocks} for receiving ({parts}). Lower rmt_symbols "
            f"(each {per_block} symbols is one block) or remove a receiver."
        )
    if used > blocks:
        raise cv.Invalid(
            f"RMT symbol memory on this chip is {blocks} blocks of {per_block} symbols. "
            f"This config needs {used} ({parts}). ESP-IDF rounds rmt_symbols up to whole "
            f"blocks, so lower rmt_symbols. On the original ESP32, receive {ORIGINAL_RX_SYMBOLS} plus "
            "transmit 64 fits."
        )


def _collect_send_raw(node, found: list) -> None:
    if isinstance(node, dict):
        action = node.get(ACTION_SEND_RAW)
        if isinstance(action, dict):
            found.append(action)
        for value in node.values():
            _collect_send_raw(value, found)
    elif isinstance(node, list):
        for item in node:
            _collect_send_raw(item, found)


def _check_send_raw(config: dict) -> None:
    """send_raw skips the model gate, so the config has to opt in."""
    hub_id = config.get(CONF_ID)
    found: list = []
    _collect_send_raw(fv.full_config.get(), found)
    for action in found:
        if action.get(CONF_ID) != hub_id:
            continue
        if config.get(CONF_LISTEN_ONLY):
            raise cv.Invalid(
                "rainbird.send_raw needs a transmitter. listen_only does not have one."
            )
        if not config.get(CONF_EXPERIMENTAL):
            raise cv.Invalid("rainbird.send_raw needs experimental: true on the rainbird hub.")


def validate_hub(config: dict) -> None:
    """Check the referenced transmitter and receiver against the wire rules."""
    variant = None
    if CORE.is_esp32:
        variant = esp32.get_esp32_variant()
        if variant in _UNSUPPORTED:
            raise cv.Invalid(_UNSUPPORTED[variant])
        if variant not in _RMT_LAYOUT:
            raise cv.Invalid(
                f"{variant} is not supported. Rain Bird needs an ESP32 with RMT "
                f"and room for escaped queue replies. Use an {_SUPPORTED}."
            )

    if (
        CONF_MONITOR_RECEIVER_ID in config
        and config[CONF_MONITOR_RECEIVER_ID] == config[CONF_RECEIVER_ID]
    ):
        raise cv.Invalid(
            "monitor_receiver_id must be a different remote_receiver from receiver_id."
        )

    for key in (CONF_RECEIVER_ID, CONF_MONITOR_RECEIVER_ID):
        if key not in config:
            continue
        _check_receiver(declaring(config[key]), variant)

    if not config.get(CONF_LISTEN_ONLY) and CONF_TRANSMITTER_ID in config:
        _check_transmitter(declaring(config[CONF_TRANSMITTER_ID]))
    _check_send_raw(config)
    check_dependencies(config)

    if variant is None:
        return
    _check_rmt_memory(variant)
