"""Modern Home Assistant integration triggers for Smart Climate Scheduler."""
from __future__ import annotations

from typing import Any

import voluptuous as vol

from homeassistant.const import CONF_DEVICE_ID, CONF_OPTIONS, CONF_TARGET
from homeassistant.core import CALLBACK_TYPE, Event, HomeAssistant, callback
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers.trigger import (
    Trigger,
    TriggerActionRunner,
    TriggerConfig,
    TriggerNotTriggeredReporter,
)
from homeassistant.helpers.typing import ConfigType

from .const import DEVICE_TRIGGER_TYPES, EVENT_SCHEDULER_EVENT

_DEVICE_ID_LIST_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_DEVICE_ID): vol.All(cv.ensure_list, [cv.string]),
    },
    extra=vol.ALLOW_EXTRA,
)

TRIGGER_CONFIG_SCHEMA = vol.Schema(
    {
        vol.Optional(CONF_OPTIONS): _DEVICE_ID_LIST_SCHEMA,
        vol.Optional(CONF_TARGET): _DEVICE_ID_LIST_SCHEMA,
    },
    extra=vol.ALLOW_EXTRA,
)


def _normalize_device_ids(raw: Any) -> frozenset[str]:
    """Normalize an optional device_id config value into a frozenset of strings."""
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


def _extract_device_ids(config: TriggerConfig) -> frozenset[str]:
    """Extract configured device IDs from trigger options or target."""
    ids: set[str] = set()
    options = getattr(config, "options", None)
    if isinstance(options, dict):
        ids.update(_normalize_device_ids(options.get(CONF_DEVICE_ID)))
    target = getattr(config, "target", None)
    if isinstance(target, dict):
        ids.update(_normalize_device_ids(target.get(CONF_DEVICE_ID)))
    return frozenset(ids)


class _SchedulerEventTrigger(Trigger):
    """Base trigger listening to Smart Climate Scheduler event bus transitions."""

    _trigger_type: str = ""

    def __init__(self, hass: HomeAssistant, config: TriggerConfig) -> None:
        """Initialize the trigger instance."""
        super().__init__(hass, config)
        self._hass = hass
        self._device_ids = _extract_device_ids(config)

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
            if self._device_ids and data.get("device_id") not in self._device_ids:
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
