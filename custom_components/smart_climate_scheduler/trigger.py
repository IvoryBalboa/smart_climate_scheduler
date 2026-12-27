"""Modern Home Assistant integration triggers for Smart Climate Scheduler."""
from __future__ import annotations

from typing import TYPE_CHECKING, Any

import voluptuous as vol

from homeassistant.const import CONF_DEVICE_ID, CONF_OPTIONS, CONF_TARGET
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import (
    area_registry as ar,
    config_validation as cv,
    device_registry as dr,
    entity_registry as er,
)
from homeassistant.helpers.trigger import Trigger
from homeassistant.helpers.typing import ConfigType

from .const import DEVICE_TRIGGER_TYPES, EVENT_SCHEDULER_EVENT

if TYPE_CHECKING:
    from homeassistant.helpers.trigger import (
        TriggerActionRunner,
        TriggerConfig,
        TriggerNotTriggeredReporter,
    )

_TARGET_KEYS = ("device_id", "entity_id", "area_id", "floor_id", "label_id")

_OPTIONS_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    },
    extra=vol.ALLOW_EXTRA,
)

_TARGET_SCHEMA = vol.Schema(
    {
        vol.Optional(key): vol.All(cv.ensure_list, [cv.string])
        for key in _TARGET_KEYS
    },
    extra=vol.ALLOW_EXTRA,
)

TRIGGER_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_OPTIONS): _OPTIONS_SCHEMA,
        vol.Optional(CONF_TARGET): _TARGET_SCHEMA,
    },
    extra=vol.ALLOW_EXTRA,
)


def _normalize_id_set(raw: Any) -> frozenset[str]:
    """Normalize a string or collection of strings into a frozenset."""
    if not raw:
        return frozenset()
    if isinstance(raw, str):
        stripped = raw.strip()
        return frozenset({stripped}) if stripped else frozenset()
    if isinstance(raw, (list, tuple, set, frozenset)):
        return frozenset(
            item.strip() for item in raw if isinstance(item, str) and item.strip()
        )
    return frozenset()


def _extract_options_device_ids(config: Any) -> frozenset[str]:
    """Extract legacy optional options.device_id filter."""
    options = getattr(config, "options", None)
    if isinstance(options, dict):
        return _normalize_id_set(options.get(CONF_DEVICE_ID))
    return frozenset()


def _extract_target_filters(config: Any) -> dict[str, frozenset[str]]:
    """Extract all target selector ID sets (device/entity/area/floor/label)."""
    target = getattr(config, "target", None)
    if not isinstance(target, dict):
        return {}
    filters: dict[str, frozenset[str]] = {}
    for key in _TARGET_KEYS:
        normalized = _normalize_id_set(target.get(key))
        if normalized:
            filters[key] = normalized
    return filters


def _matches_target(
    hass: HomeAssistant,
    event_device_id: Any,
    options_device_ids: frozenset[str],
    target_filters: dict[str, frozenset[str]],
) -> bool:
    """Return True if the event device matches the configured target/options."""
    if not options_device_ids and not target_filters:
        return True
    if not isinstance(event_device_id, str) or not event_device_id:
        return False

    if options_device_ids and event_device_id in options_device_ids:
        return True

    if event_device_id in target_filters.get("device_id", ()):
        return True

    entity_ids = target_filters.get("entity_id")
    area_ids = target_filters.get("area_id")
    floor_ids = target_filters.get("floor_id")
    label_ids = target_filters.get("label_id")

    if not (entity_ids or area_ids or floor_ids or label_ids):
        return False

    dev_reg = dr.async_get(hass)
    ent_reg = er.async_get(hass)
    area_reg = ar.async_get(hass) if floor_ids else None

    if entity_ids and ent_reg is not None:
        for ent_id in entity_ids:
            ent_entry = ent_reg.async_get(ent_id)
            if ent_entry is not None and getattr(ent_entry, "device_id", None) == event_device_id:
                return True

    device = dev_reg.async_get(event_device_id) if dev_reg is not None else None
    if device is None:
        return False

    device_area_id = getattr(device, "area_id", None)
    device_labels = set(getattr(device, "labels", None) or ())

    if area_ids and device_area_id in area_ids:
        return True

    if label_ids and device_labels.intersection(label_ids):
        return True

    if floor_ids and area_reg is not None and device_area_id:
        area = area_reg.async_get_area(device_area_id)
        if area is not None and getattr(area, "floor_id", None) in floor_ids:
            return True

    if (area_ids or floor_ids or label_ids) and ent_reg is not None:
        for ent_entry in er.async_entries_for_device(ent_reg, event_device_id):
            ent_area_id = getattr(ent_entry, "area_id", None)
            if area_ids and ent_area_id in area_ids:
                return True
            if label_ids and set(getattr(ent_entry, "labels", None) or ()).intersection(label_ids):
                return True
            if floor_ids and area_reg is not None and ent_area_id:
                area = area_reg.async_get_area(ent_area_id)
                if area is not None and getattr(area, "floor_id", None) in floor_ids:
                    return True

    return False


class _SchedulerEventTrigger(Trigger):
    """Base trigger listening to Smart Climate Scheduler event bus transitions."""

    _trigger_type: str = ""

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Initialize the trigger instance."""
        super().__init__(hass, config)
        self._hass = hass
        self._options_device_ids = _extract_options_device_ids(config)
        self._target_filters = _extract_target_filters(config)

    @classmethod
    async def async_validate_config(
        cls, hass: HomeAssistant, config: ConfigType
    ) -> ConfigType:
        """Validate the trigger configuration."""
        return TRIGGER_CONFIG_SCHEMA(config)

    async def async_attach_runner(
        self,
        run_action: TriggerActionRunner,
        did_not_trigger: TriggerNotTriggeredReporter | None = None,
    ) -> CALLBACK_TYPE:
        """Attach an event bus listener for this trigger type."""

        @callback
        def _handle_event(event: Event) -> None:
            data = event.data
            if not isinstance(data, dict):
                return
            if data.get("type") != self._trigger_type:
                return
            if not _matches_target(
                self._hass,
                data.get("device_id"),
                self._options_device_ids,
                self._target_filters,
            ):
                return
            payload = dict(data)
            room_name = payload.get("room_name")
            description = (
                f"{room_name}: {self._trigger_type}"
                if isinstance(room_name, str) and room_name
                else f"smart_climate_scheduler.{self._trigger_type}"
            )
            run_action(payload, description)

        return self._hass.bus.async_listen(EVENT_SCHEDULER_EVENT, _handle_event)


def _make_trigger_class(trigger_type: str) -> type[Trigger]:
    """Create a dedicated Trigger subclass bound to a specific event type."""
    class_name = "".join(part.capitalize() for part in trigger_type.split("_")) + "Trigger"
    return type(
        class_name,
        (_SchedulerEventTrigger,),
        {
            "__doc__": f"Trigger fired on '{trigger_type}' scheduler events.",
            "__module__": __name__,
            "_trigger_type": trigger_type,
        },
    )


TRIGGERS: dict[str, type[Trigger]] = {
    trigger_type: _make_trigger_class(trigger_type)
    for trigger_type in DEVICE_TRIGGER_TYPES
}


async def async_get_triggers(hass: HomeAssistant) -> dict[str, type[Trigger]]:
    """Return modern integration triggers for Smart Climate Scheduler."""
    return TRIGGERS
