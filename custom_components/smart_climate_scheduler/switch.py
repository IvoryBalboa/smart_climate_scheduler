"""Switch-Plattform für Smart Climate Scheduler."""
from __future__ import annotations

import logging

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import (
    CONF_COOLDOWN_ENABLED,
    CONF_COUPLED_PREHEAT_ENABLED,
    CONF_ENABLE_SELF_LEARNING,
    CONF_OPPORTUNISTIC_HEATING,
    CONF_PREHEAT_ENABLED,
    CONF_PREHEAT_IGNORES_AWAY,
    CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
    DEFAULT_COOLDOWN_ENABLED,
    DEFAULT_COUPLED_PREHEAT_ENABLED,
    DEFAULT_ENABLE_SELF_LEARNING,
    DEFAULT_OPPORTUNISTIC_HEATING,
    DEFAULT_PREHEAT_ENABLED,
    DEFAULT_PREHEAT_IGNORES_AWAY,
    DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
    DOMAIN,
)
from .coupled_preheat import async_notify_coupled_group_peers, get_coupled_burner_sensor
from .evaluation import invalidate_eval_cache
from .helpers import (
    async_sync_entity_registry_disabled,
    async_write_ha_state_if_enabled,
    get_config_entry_slug,
    get_device_info,
    get_entry_entities,
    get_ha_language,
    get_localized_slug_suffix,
    reset_opportunistic_kickstart,
)

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Richtet die Switch-Plattform über einen Config Entry ein."""
    hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})

    entities: list[SwitchEntity] = [
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_ENABLE_SELF_LEARNING,
            translation_key="self_learning",
            slug_suffix="self_learning",
            default_value=DEFAULT_ENABLE_SELF_LEARNING,
            icon="mdi:school",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_PREHEAT_ENABLED,
            translation_key="preheat",
            slug_suffix="preheat",
            default_value=DEFAULT_PREHEAT_ENABLED,
            icon="mdi:fire",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_COOLDOWN_ENABLED,
            translation_key="cooldown",
            slug_suffix="cooldown",
            default_value=DEFAULT_COOLDOWN_ENABLED,
            icon="mdi:snowflake",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_OPPORTUNISTIC_HEATING,
            translation_key="opportunistic_heating",
            slug_suffix="opportunistic_heating",
            default_value=DEFAULT_OPPORTUNISTIC_HEATING,
            icon="mdi:heat-wave",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
            translation_key="use_weather_forecast_for_preheat",
            slug_suffix="weather_forecast_preheat",
            default_value=DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
            icon="mdi:weather-partly-cloudy",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_PREHEAT_IGNORES_AWAY,
            translation_key="preheat_ignores_away",
            slug_suffix="preheat_ignores_away",
            default_value=DEFAULT_PREHEAT_IGNORES_AWAY,
            icon="mdi:home-clock",
        ),
        SmartClimateSchedulerOptionSwitch(
            hass,
            config_entry,
            option_key=CONF_COUPLED_PREHEAT_ENABLED,
            translation_key="coupled_preheat",
            slug_suffix="coupled_preheat",
            default_value=DEFAULT_COUPLED_PREHEAT_ENABLED,
            icon="mdi:link-variant",
        ),
    ]
    async_add_entities(entities, True)


class SmartClimateSchedulerOptionSwitch(SwitchEntity):
    """Schalter für eine einzelne Konfigurations-Option (z. B. Vorheizen, Lernen etc.)."""

    _attr_has_entity_name = True
    _attr_entity_category = EntityCategory.CONFIG

    def __init__(
        self,
        hass: HomeAssistant,
        config_entry: ConfigEntry,
        option_key: str,
        translation_key: str,
        slug_suffix: str,
        default_value: bool,
        icon: str,
    ) -> None:
        """Initialisiert den Options-Schalter."""
        self.hass = hass
        self.config_entry = config_entry
        self._option_key = option_key
        self._default_value = default_value
        self._attr_translation_key = translation_key
        self._attr_icon = icon

        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass)
        suffix = get_localized_slug_suffix(slug_suffix, lang)
        self.entity_id = f"switch.{slug}_{suffix}"
        self._attr_unique_id = f"{config_entry.entry_id}_{translation_key}"

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    @property
    def is_on(self) -> bool:
        """Gibt zurück, ob die Option eingeschaltet ist."""
        return bool(
            self.config_entry.options.get(
                self._option_key,
                self.config_entry.data.get(self._option_key, self._default_value),
            )
        )

    async def async_turn_on(self, **kwargs) -> None:
        """Schaltet die Option ein und speichert sie dauerhaft in den Optionen."""
        await self._async_set_state(True)

    async def async_turn_off(self, **kwargs) -> None:
        """Schaltet die Option aus und speichert sie dauerhaft in den Optionen."""
        await self._async_set_state(False)

    async def _async_set_state(self, target_state: bool) -> None:
        """Speichert den neuen Zustand dauerhaft in den Config-Optionen."""
        domain_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(self.config_entry.entry_id, {})
        new_options = dict(self.config_entry.options)
        new_options[self._option_key] = target_state

        # Markieren, damit der update_listener keinen Reload oder doppelten Sensor-Sync ausführt
        domain_data["_updating_from_switch"] = True
        domain_data["_skip_next_update_listener_sync"] = True

        if hasattr(self.hass, "config_entries") and hasattr(self.hass.config_entries, "async_update_entry"):
            self.hass.config_entries.async_update_entry(self.config_entry, options=new_options)

        self.async_write_ha_state()

        # Entity-Registry Deaktivierung / Reaktivierung synchronisieren VOR State-Writes
        if self._option_key in (
            CONF_PREHEAT_ENABLED,
            CONF_COOLDOWN_ENABLED,
            CONF_ENABLE_SELF_LEARNING,
        ):
            await async_sync_entity_registry_disabled(self.hass, self.config_entry)

        # Evaluierungs-Cache invalidieren
        invalidate_eval_cache(domain_data)

        # Alle zugehörigen Sensoren in O(1) aktualisieren (nur wenn nicht in Entity Registry deaktiviert)
        for sensor in get_entry_entities(self.hass, self.config_entry.entry_id):
            async_write_ha_state_if_enabled(sensor)

        resched = domain_data.get("reschedule_target_timer")
        if callable(resched):
            resched()

        if self._option_key == CONF_OPPORTUNISTIC_HEATING and not target_state:
            reset_opportunistic_kickstart(domain_data)

        # Bei Opportunistischem Mitheizen oder gekoppeltem Vorheizen direkt Zeitplan anwenden falls Automatik aktiv
        if self._option_key in (CONF_OPPORTUNISTIC_HEATING, CONF_COUPLED_PREHEAT_ENABLED, CONF_PREHEAT_ENABLED):
            apply_fn = domain_data.get("async_apply_schedule")
            if callable(apply_fn):
                await apply_fn()
            async_write_ha_state_if_enabled(domain_data.get("climate_entity"))

        if self._option_key in (CONF_COUPLED_PREHEAT_ENABLED, CONF_PREHEAT_ENABLED):
            burner_sensor = get_coupled_burner_sensor(self.config_entry)
            if burner_sensor:
                await async_notify_coupled_group_peers(
                    self.hass,
                    self.config_entry.entry_id,
                    burner_sensor,
                )
