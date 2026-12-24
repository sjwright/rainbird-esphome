"""The hub's configuration schema, and the entities its zones and programs generate.

ESPHome validates each domain as soon as that domain is loaded, so generated
entities cannot be appended to ``switch:`` and still be checked. They are
validated here with the same schema the platform modules use, then built from
the hub. Hand-written ``platform: rainbird`` blocks are what ``packages``,
``!extend`` and ``!remove`` edit.
"""

import esphome.automation as automation
from esphome.components import time as time_comp
from esphome.components.remote_base import (
    CONF_RECEIVER_ID,
    CONF_TRANSMITTER_ID,
    RemoteReceiverBase,
    RemoteTransmitterBase,
)
import esphome.config_validation as cv
from esphome.const import (
    CONF_ID,
    CONF_MODEL,
    CONF_NAME,
    CONF_PLATFORM,
    CONF_TIME_ID,
    CONF_TRIGGER_ID,
)
from esphome.core import CORE

from .classes import (
    FrameTrigger,
    NakTrigger,
    NoReplyTrigger,
    RainbirdComponent,
    RainbirdProgram,
    RainbirdZone,
)
from .const import (
    CONF_ACCEPT_MODEL_IDS,
    CONF_ALLOW_WRITES,
    CONF_CLOCK_SYNC,
    CONF_DISABLED,
    CONF_EXPERIMENTAL,
    CONF_GENERATED,
    CONF_HANDSHAKE,
    CONF_LISTEN_ONLY,
    CONF_MAX_DRIFT,
    CONF_MONITOR_RECEIVER_ID,
    CONF_ON_FRAME,
    CONF_ON_NAK,
    CONF_ON_NO_REPLY,
    CONF_PROGRAM,
    CONF_PROGRAM_DEFAULTS,
    CONF_PROGRAMS,
    CONF_RAINBIRD_ID,
    CONF_REFRESH_INTERVAL,
    CONF_SCHEDULE,
    CONF_STOP_BUTTON,
    CONF_VALVE_SWITCH_MODE,
    CONF_ZONE,
    CONF_ZONE_DEFAULTS,
    CONF_ZONES,
    GENERATED_CONFIG,
    GENERATED_INDEX,
    GENERATED_KIND,
)
from .entity_kinds import KINDS_BY_ID, KindId
from .entity_schema import entity_schema
from .errors import ConfigError
from .expand import expand, stop_button
from .models import ESP_TM2, resolve_model


def program_letter(value):
    text = cv.string(value).upper()
    # Exact match: `in` on a string is a substring test, so "AB" or "" would pass.
    if len(text) != 1 or text not in ESP_TM2.letters:
        raise cv.Invalid(
            f"Program {text} is not a program letter for {ESP_TM2.name} ({', '.join(ESP_TM2.letters)})"
        )
    return text


def _mapping_or_list(value):
    if isinstance(value, (dict, list)):
        return value
    raise cv.Invalid("Expected a list or a mapping")


def _optional_mapping(value):
    # `zone_defaults:` with no value arrives as None. That is an empty mapping:
    # no implicit entities, only keys a zone sets itself.
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise cv.Invalid("Expected a mapping")
    return value


def _bare_mapping(schema):
    """Accept `key:` with no value as an empty mapping, like zone_defaults."""

    def validator(value):
        return schema({} if value is None else value)

    return validator


# Both clocks read in whole seconds, and a set lands a fraction of a second late, so a
# limit under a few seconds would set the clock on every reading.
MIN_MAX_DRIFT = cv.TimePeriod(seconds=5)

CLOCK_SCHEMA = cv.Schema(
    {
        cv.Optional(CONF_MAX_DRIFT, default="30s"): cv.All(
            cv.positive_time_period_milliseconds, cv.Range(min=MIN_MAX_DRIFT)
        ),
    }
)
# Each refresh reads every schedule page in use, up to 14, ahead of status polls.
# More often than this would crowd the status polls out.
MIN_REFRESH_INTERVAL = cv.TimePeriod(minutes=1)

SCHEDULE_SCHEMA = cv.Schema(
    {
        cv.Optional(CONF_REFRESH_INTERVAL, default="1h"): cv.All(
            cv.positive_time_period_milliseconds, cv.Range(min=MIN_REFRESH_INTERVAL)
        ),
        cv.Optional(CONF_ALLOW_WRITES, default=False): cv.boolean,
    }
)
ZONE_DECL_SCHEMA = cv.Schema(
    {
        cv.GenerateID(CONF_ID): cv.declare_id(RainbirdZone),
        cv.Required(CONF_ZONE): cv.int_,
        cv.Required(CONF_NAME): cv.string,
        cv.Optional(CONF_DISABLED, default=False): cv.boolean,
    }
)
PROGRAM_DECL_SCHEMA = cv.Schema(
    {
        cv.GenerateID(CONF_ID): cv.declare_id(RainbirdProgram),
        cv.Required(CONF_PROGRAM): cv.string,
        cv.Required(CONF_NAME): cv.string,
    }
)


def _assign_hub_id(config) -> tuple[str, str]:
    """The hub's id, and the prefix of the ids generated for it.

    They are the same, except for a first hub with no id: ``rainbird_hub`` and ``rainbird``.
    An id becomes a global C++ variable, and one named ``rainbird`` clashes with this
    component's namespace, so the firmware does not compile. Generated ids like
    ``rainbird_zone1`` are config API, so they keep the shorter prefix.
    """
    ident = config[CONF_ID]
    if ident.id is not None:
        return ident.id, ident.id
    from esphome.config import path_context

    path = path_context.get()
    index = path[-1] if path and isinstance(path[-1], int) else 0
    if index == 0:
        ident.id = "rainbird_hub"
        return ident.id, "rainbird"
    ident.id = f"rainbird_{index + 1}"
    return ident.id, ident.id


def _has_own_stop(hub_id: str) -> bool:
    """Whether the config has a hand-written stop button for this hub.

    Read from the raw config, because platforms are validated in the order the file has them:
    ``button:`` may come later. If it came first, which a package makes it do, validation has
    already put an ID in each entry, without a name where the entry has none. An entry that
    names no hub may be this one's, so it counts.
    """

    def names_this_hub(entry) -> bool:
        ref = entry.get(CONF_RAINBIRD_ID)
        ref = getattr(ref, "id", ref)
        return ref is None or str(ref) == hub_id

    entries = (CORE.raw_config or {}).get("button") or []
    if isinstance(entries, dict):
        entries = [entries]
    return any(
        isinstance(entry, dict)
        and entry.get(CONF_PLATFORM) == "rainbird"
        and KINDS_BY_ID[int(KindId.STOP)].key in entry
        and names_this_hub(entry)
        for entry in entries
    )


def _stop_button(config, hub_id: str, id_prefix: str, entities):
    value = config.pop(CONF_STOP_BUTTON, None)
    if value is None and (config[CONF_LISTEN_ONLY] or _has_own_stop(hub_id)):
        return None
    # Two hubs on one device cannot both have a "Stop watering".
    hubs = (CORE.raw_config or {}).get("rainbird")
    several = isinstance(hubs, list) and len(hubs) > 1
    name = f"{KINDS_BY_ID[int(KindId.STOP)].default_name} ({hub_id})" if several else None
    return stop_button(id_prefix, value, entities, name=name)


def _apply_wire_ids(config):
    # GenerateID auto-picks the only transmitter. listen_only must not require one.
    extra = {}
    if not config.get(CONF_LISTEN_ONLY) and CONF_TRANSMITTER_ID not in config:
        extra[cv.GenerateID(CONF_TRANSMITTER_ID)] = cv.use_id(RemoteTransmitterBase)
    if CONF_RECEIVER_ID not in config:
        extra[cv.GenerateID(CONF_RECEIVER_ID)] = cv.use_id(RemoteReceiverBase)
    if not extra:
        return config
    return cv.Schema(extra, extra=cv.ALLOW_EXTRA)(config)


def _validate(config):
    # Clock sync writes the controller's clock, so it runs only when the block is
    # present. time_id alone is also used to convert schedule timestamps.
    if CONF_CLOCK_SYNC in config and CONF_TIME_ID not in config:
        raise cv.Invalid("clock_sync needs time_id")
    if CONF_SCHEDULE not in config:
        config[CONF_SCHEDULE] = SCHEDULE_SCHEMA({})

    hub_id, id_prefix = _assign_hub_id(config)
    try:
        model = resolve_model(config[CONF_MODEL])
        expansion = expand(
            model,
            id_prefix,
            zones=config.get(CONF_ZONES),
            programs=config.get(CONF_PROGRAMS),
            zone_defaults=config.get(CONF_ZONE_DEFAULTS),
            program_defaults=config.get(CONF_PROGRAM_DEFAULTS),
            zone_defaults_set=CONF_ZONE_DEFAULTS in config,
            program_defaults_set=CONF_PROGRAM_DEFAULTS in config,
        )
        stop = _stop_button(config, hub_id, id_prefix, expansion.entities)
    except ConfigError as err:
        raise cv.Invalid(err.message) from err

    config[CONF_MODEL] = model.name
    config.pop(CONF_ZONE_DEFAULTS, None)
    config.pop(CONF_PROGRAM_DEFAULTS, None)
    config[CONF_ZONES] = [
        ZONE_DECL_SCHEMA(
            {
                CONF_ID: zone.id,
                CONF_ZONE: zone.number,
                CONF_NAME: zone.name,
                CONF_DISABLED: zone.disabled,
            }
        )
        for zone in expansion.zones
    ]
    config[CONF_PROGRAMS] = [
        PROGRAM_DECL_SCHEMA(
            {
                CONF_ID: program.id,
                CONF_PROGRAM: program.letter,
                CONF_NAME: program.name,
            }
        )
        for program in expansion.programs
    ]

    generated = []
    for entity in (*expansion.entities, *([stop] if stop else [])):
        try:
            validated = entity_schema(entity.kind)(entity.options)
        except cv.Invalid as err:
            raise cv.Invalid(f"{entity.id}: {err}") from err
        generated.append(
            {
                GENERATED_KIND: int(entity.kind.kind_id),
                CONF_ZONE: entity.zone,
                CONF_PROGRAM: entity.program,
                GENERATED_INDEX: entity.index,
                GENERATED_CONFIG: validated,
            }
        )
    # Kept in the config, not CORE.data: ESPHome's ID pass walks the config, and it is what
    # names each generated entity's id and lets automations refer to it.
    config[CONF_GENERATED] = generated
    return config


CONFIG_SCHEMA = cv.All(
    cv.Schema(
        {
            cv.GenerateID(): cv.declare_id(RainbirdComponent),
            cv.Required(CONF_MODEL): cv.string,
            cv.Optional(CONF_LISTEN_ONLY, default=False): cv.boolean,
            cv.Optional(CONF_TRANSMITTER_ID): cv.use_id(RemoteTransmitterBase),
            cv.Optional(CONF_RECEIVER_ID): cv.use_id(RemoteReceiverBase),
            cv.Optional(CONF_MONITOR_RECEIVER_ID): cv.use_id(RemoteReceiverBase),
            cv.Optional(CONF_ACCEPT_MODEL_IDS): cv.ensure_list(cv.hex_uint16_t),
            cv.Optional(CONF_VALVE_SWITCH_MODE, default="start"): cv.one_of(
                "start", "queue", lower=True
            ),
            cv.Optional(CONF_TIME_ID): cv.use_id(time_comp.RealTimeClock),
            cv.Optional(CONF_CLOCK_SYNC): _bare_mapping(CLOCK_SCHEMA),
            cv.Optional(CONF_SCHEDULE): _bare_mapping(SCHEDULE_SCHEMA),
            cv.Optional(CONF_EXPERIMENTAL, default=False): cv.boolean,
            # 06/07 challenge exchange before 02. A controller that refuses 06 skips it.
            cv.Optional(CONF_HANDSHAKE, default=True): cv.boolean,
            cv.Optional(CONF_ZONE_DEFAULTS): _optional_mapping,
            cv.Optional(CONF_ZONES): _mapping_or_list,
            cv.Optional(CONF_PROGRAM_DEFAULTS): _optional_mapping,
            cv.Optional(CONF_PROGRAMS): _mapping_or_list,
            cv.Optional(CONF_STOP_BUTTON): cv.Any(cv.boolean, cv.string_strict, dict),
            cv.Optional(CONF_ON_NAK): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(NakTrigger)}
            ),
            cv.Optional(CONF_ON_NO_REPLY): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(NoReplyTrigger)}
            ),
            cv.Optional(CONF_ON_FRAME): automation.validate_automation(
                {cv.GenerateID(CONF_TRIGGER_ID): cv.declare_id(FrameTrigger)}
            ),
        }
    ).extend(cv.polling_component_schema("15s")),
    _apply_wire_ids,
    _validate,
)
