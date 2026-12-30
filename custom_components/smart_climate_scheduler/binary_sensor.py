"""Binary-Sensor Plattform für Smart Climate Scheduler."""
from __future__ import annotations

import logging
import time as time_mod
from homeassistant.components.binary_sensor import (
    BinarySensorDeviceClass,
    BinarySensorEntity,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .anomaly import evaluate_and_update_anomaly
from .const import (
    CONF_ANOMALY_DETECTION_ENABLED,
    CONF_COOLDOWN_ENABLED,
    CONF_PREHEAT_ENABLED,
    DEFAULT_ANOMALY_DETECTION_ENABLED,
    DEFAULT_COOLDOWN_ENABLED,
    DEFAULT_PREHEAT_ENABLED,
    DOMAIN,
)
from .evaluation import evaluate_state
from .helpers import (
    async_sync_entity_registry_disabled,
    freeze_state_signature,
    get_config_entry_slug,
    get_device_info,
    get_ha_language,
    get_localized_slug_suffix,
    register_entry_entities,
    write_entity_state_if_changed,
)

_LOGGER = logging.getLogger(__name__)


def _format_transition_attributes(data: dict | None, rate_key: str) -> dict:
    """Return a unified attribute schema for Preheat and Cooldown binary sensors."""
    if not data or not isinstance(data, dict):
        return {
            "start_time": None,
            "duration_minutes": 0,
            "rate_k_h": None,
            "target_preset": None,
        }
    return {
        "start_time": data.get("start_time"),
        "duration_minutes": data.get("duration_minutes", 0),
        "rate_k_h": data.get(rate_key),
        "target_preset": data.get("target_preset"),
    }


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Richtet die Binary-Sensor Plattform über einen Config Entry ein."""
    preheat_binary = SmartClimateSchedulerPreheatBinarySensor(config_entry, hass=hass)
    cooldown_binary = SmartClimateSchedulerCooldownBinarySensor(config_entry, hass=hass)
    anomaly_binary = SmartClimateSchedulerAnomalyBinarySensor(config_entry, hass=hass)

    domain_data = hass.data.get(DOMAIN, {}).get(config_entry.entry_id) if hasattr(hass, "data") else None
    if isinstance(domain_data, dict):
        domain_data["preheat_binary_sensor"] = preheat_binary
        domain_data["cooldown_binary_sensor"] = cooldown_binary
        domain_data["anomaly_binary_sensor"] = anomaly_binary

    register_entry_entities(
        hass,
        config_entry.entry_id,
        [preheat_binary, cooldown_binary, anomaly_binary],
    )

    async_add_entities([preheat_binary, cooldown_binary, anomaly_binary], False)
    if not (isinstance(domain_data, dict) and domain_data.get("_defer_registry_sync")):
        await async_sync_entity_registry_disabled(hass, config_entry)


class SmartClimateSchedulerPreheatBinarySensor(BinarySensorEntity):
    """Binary-Sensor für den aktiven Zustand des Vorheizens (Preheat)."""

    _attr_icon = "mdi:radiator"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_has_entity_name = True
    _attr_translation_key = "preheat"
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_preheat"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("binary_preheat", lang)
        self.entity_id = f"binary_sensor.{slug}_{suffix}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Legt fest, ob der Sensor standardmäßig aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_PREHEAT_ENABLED,
                self.config_entry.data.get(CONF_PREHEAT_ENABLED, DEFAULT_PREHEAT_ENABLED),
            )
        )

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _evaluate_cached(self) -> tuple | None:
        cycle_eval = getattr(self, "_cycle_eval", None)
        if cycle_eval is not None:
            return cycle_eval
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return None
        return evaluate_state(hass_obj, self.config_entry)

    @property
    def is_on(self) -> bool:
        """Gibt an, ob aktuell die vorgezogene Aufheizphase (Preheat) aktiv ist."""
        result = self._evaluate_cached()
        if not result:
            return False
        _, preheat, _, _, _, _, _ = result
        return bool(preheat and preheat.get("is_preheating", False))

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt alle Detailattribute des Preheat-Vorgangs in einheitlichem Schema zurück."""
        result = self._evaluate_cached()
        if not result:
            return _format_transition_attributes(None, "effective_rate_k_h")
        _, preheat, _, _, _, _, _ = result
        return _format_transition_attributes(preheat, "effective_rate_k_h")

    def _state_write_signature(self) -> object:
        hass_obj = getattr(self, "hass", None)
        self._cycle_eval = evaluate_state(hass_obj, self.config_entry) if hass_obj else None
        try:
            return freeze_state_signature((self.available, self.is_on, self.extra_state_attributes))
        finally:
            self._cycle_eval = None

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Preheat-Binary-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerCooldownBinarySensor(BinarySensorEntity):
    """Binary-Sensor für den aktiven Zustand des vorzeitigen Abkühlens (Cooldown)."""

    _attr_icon = "mdi:snowflake-thermometer"
    _attr_device_class = BinarySensorDeviceClass.RUNNING
    _attr_has_entity_name = True
    _attr_translation_key = "cooldown"
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_cooldown"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("binary_cooldown", lang)
        self.entity_id = f"binary_sensor.{slug}_{suffix}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Legt fest, ob der Sensor standardmäßig aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_COOLDOWN_ENABLED,
                self.config_entry.data.get(CONF_COOLDOWN_ENABLED, DEFAULT_COOLDOWN_ENABLED),
            )
        )

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _evaluate_cached(self) -> tuple | None:
        cycle_eval = getattr(self, "_cycle_eval", None)
        if cycle_eval is not None:
            return cycle_eval
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return None
        return evaluate_state(hass_obj, self.config_entry)

    @property
    def is_on(self) -> bool:
        """Gibt an, ob aktuell die vorgezogene Abkühlphase (Cooldown) aktiv ist."""
        result = self._evaluate_cached()
        if not result:
            return False
        _, _, cooldown, _, _, _, _ = result
        return bool(cooldown and cooldown.get("is_cooling_down", False))

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt alle Detailattribute des Cooldown-Vorgangs in einheitlichem Schema zurück."""
        result = self._evaluate_cached()
        if not result:
            return _format_transition_attributes(None, "effective_loss_rate_k_h")
        _, _, cooldown, _, _, _, _ = result
        return _format_transition_attributes(cooldown, "effective_loss_rate_k_h")

    def _state_write_signature(self) -> object:
        hass_obj = getattr(self, "hass", None)
        self._cycle_eval = evaluate_state(hass_obj, self.config_entry) if hass_obj else None
        try:
            return freeze_state_signature((self.available, self.is_on, self.extra_state_attributes))
        finally:
            self._cycle_eval = None

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Cooldown-Binary-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerAnomalyBinarySensor(BinarySensorEntity):
    """Binary-Sensor (Problem) für brenner-sensitive Heiz- und Hardware-Anomalien."""

    _attr_icon = "mdi:thermometer-alert"
    _attr_device_class = BinarySensorDeviceClass.PROBLEM
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_has_entity_name = True
    _attr_translation_key = "anomaly"
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        if hass is not None:
            self.hass = hass
        self._attr_unique_id = f"{config_entry.entry_id}_anomaly"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("binary_anomaly", lang)
        self.entity_id = f"binary_sensor.{slug}_{suffix}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Legt fest, ob der Problem-Sensor standardmäßig aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ANOMALY_DETECTION_ENABLED,
                self.config_entry.data.get(CONF_ANOMALY_DETECTION_ENABLED, DEFAULT_ANOMALY_DETECTION_ENABLED),
            )
        )

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Anomalie-Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _evaluate_snapshot(self, *, allow_recent_cached: bool = False) -> dict:
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return {"active": False, "primary_type": None, "anomalies": []}
        domain_data = (
            hass_obj.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if isinstance(getattr(hass_obj, "data", None), dict)
            else None
        )
        now_mono = time_mod.monotonic()
        if allow_recent_cached and isinstance(domain_data, dict):
            last_mono = getattr(self, "_last_eval_mono", None)
            snap = domain_data.get("anomaly_state", {}).get("snapshot")
            if last_mono is not None and (now_mono - last_mono) < 0.25 and isinstance(snap, dict):
                return snap
        snap = evaluate_and_update_anomaly(hass_obj, self.config_entry, domain_data)
        self._last_eval_mono = now_mono
        return snap

    @property
    def is_on(self) -> bool:
        """Gibt True zurück, sobald eine Heiz- oder Hardware-Anomalie erkannt wurde."""
        snap = self._evaluate_snapshot(allow_recent_cached=False)
        return bool(snap.get("active", False))

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt gruppierte Diagnose- und Kontext-Attribute zur Anomalie-Erkennung zurück."""
        snap = self._evaluate_snapshot(allow_recent_cached=True)
        return {
            "primary_type": snap.get("primary_type"),
            "anomalies": snap.get("anomalies", []),
            "detected_since": snap.get("detected_since"),
            "checks": {
                "no_heat_threshold_minutes": snap.get("no_heat_threshold_minutes"),
                "heating_watch_minutes": snap.get("heating_watch_minutes", 0.0),
                "temp_delta": snap.get("temp_delta"),
                "unchanged_minutes": snap.get("unchanged_minutes", 0.0),
                "unavailable_threshold_minutes": snap.get("unavailable_threshold_minutes"),
                "unavailable_minutes": snap.get("unavailable_minutes", 0.0),
            },
            "context": {
                "burner_configured": bool(snap.get("burner_configured", False)),
                "burner_active": bool(snap.get("burner_active", False)),
                "thermostat_heating": bool(snap.get("thermostat_heating", False)),
                "window_open": bool(snap.get("window_open", False)),
            },
        }

    def _state_write_signature(self) -> object:
        return freeze_state_signature((self.available, self.is_on, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Anomalie-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)

