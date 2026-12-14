"""Select platform for Smart Climate Scheduler (schedule profiles)."""
from __future__ import annotations

import logging

from homeassistant.components.select import SelectEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .const import DOMAIN
from .evaluation import invalidate_eval_cache
from .helpers import (
    async_save_entry_store_data,
    bind_entry_runtime,
    get_config_entry_slug,
    get_device_info,
    get_ha_language,
    get_localized_slug_suffix,
    get_profiles_and_active,
)
from .timeline import clear_day_slots_cache

_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the select platform from a config entry."""
    domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    bind_entry_runtime(hass, config_entry, domain_data)

    entity = SmartClimateSchedulerProfileSelect(hass, config_entry)
    async_add_entities([entity], False)

    domain_data["profile_select"] = entity


class SmartClimateSchedulerProfileSelect(SelectEntity):
    """Select entity for choosing and switching the active schedule profile."""

    _attr_has_entity_name = True
    _attr_icon = "mdi:calendar-account"
    _attr_translation_key = "schedule_profile"
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        """Initialize the schedule profile selector."""
        self.hass = hass
        self.config_entry = config_entry
        self._slug = get_config_entry_slug(config_entry)
        self._attr_unique_id = f"{config_entry.entry_id}_schedule_profile"
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("schedule_profile", lang)
        self.entity_id = f"select.{self._slug}_{suffix}"
        self._attr_device_info = get_device_info(config_entry)
        self._update_from_entry()

    def _update_from_entry(self) -> None:
        """Load available profiles and the active profile from the Store/entry."""
        profiles, active_profile = get_profiles_and_active(self.config_entry, hass=self.hass)
        self._attr_options = list(profiles.keys())
        self._attr_current_option = active_profile

    @property
    def options(self) -> list[str]:
        """Return the list of available schedule profiles."""
        profiles, _ = get_profiles_and_active(self.config_entry, hass=self.hass)
        return list(profiles.keys())

    @property
    def current_option(self) -> str | None:
        """Return the currently active schedule profile."""
        _, active_profile = get_profiles_and_active(self.config_entry, hass=self.hass)
        return active_profile

    async def async_select_option(self, option: str) -> None:
        """Switch the active schedule profile in Store without modifying ConfigEntry."""
        profiles, current_profile = get_profiles_and_active(self.config_entry, hass=self.hass)
        if option not in profiles:
            _LOGGER.warning("Invalid schedule profile '%s' selected. Available: %s", option, list(profiles.keys()))
            return

        if option == current_profile:
            return

        _LOGGER.info("Schedule profile for '%s' switched: %s -> %s", self.entity_id, current_profile, option)

        # 1. Update runtime Store state without touching ConfigEntry or triggering reload
        domain_data = self.hass.data.setdefault(DOMAIN, {}).setdefault(self.config_entry.entry_id, {})
        domain_data["active_profile"] = option
        bind_entry_runtime(self.hass, self.config_entry, domain_data)
        await async_save_entry_store_data(domain_data, {"active_profile": option})

        # 2. Clear day slot & evaluation caches so subsequent calls use the new profile immediately
        clear_day_slots_cache(self.config_entry.entry_id)
        invalidate_eval_cache(domain_data)

        # 3. Write state of select entity
        self._attr_current_option = option
        self.async_write_ha_state()

        # 4. Trigger scheduler evaluation, climate preset and two-point control
        apply_fn = domain_data.get("async_apply_schedule")
        if callable(apply_fn):
            res = apply_fn()
            if hasattr(res, "__await__"):
                await res

        update_fn = domain_data.get("update_all_entities")
        if callable(update_fn):
            update_fn()

        timer_fn = domain_data.get("reschedule_target_timer")
        if callable(timer_fn):
            timer_fn()
