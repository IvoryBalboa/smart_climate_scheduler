"""Sensor entities for Smart Climate Scheduler."""
from __future__ import annotations

import math
from datetime import datetime
from typing import Any

from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.restore_state import RestoreEntity

from .const import (
    CONF_ENABLE_SELF_LEARNING,
    CONF_FALLBACK_COOLING_RATE,
    CONF_FALLBACK_HEATING_RATE,
    DEFAULT_ENABLE_SELF_LEARNING,
    DEFAULT_FALLBACK_COOLING_RATE,
    DEFAULT_FALLBACK_HEATING_RATE,
    DOMAIN,
)
from .helpers import (
    freeze_state_signature,
    get_climate_entities,
    get_config_entry_slug,
    get_custom_presets,
    get_device_info,
    get_ha_language,
    get_localized_slug_suffix,
    get_room_temp_sensors,
    resolve_room_temperatures,
    safe_float as _safe_float,
    write_entity_state_if_changed,
)


def _serialize_thermal_session(session: dict | None) -> dict[str, Any] | None:
    """Serialize an active heating or cooling session for entity attributes."""
    if not session:
        return None
    start_t = session.get("start_time")
    last_st = session.get("last_step_time")
    return {
        "start_time": start_t.isoformat() if isinstance(start_t, datetime) else (str(start_t) if start_t else None),
        "start_temp": session.get("start_temp"),
        "last_step_time": last_st.isoformat() if isinstance(last_st, datetime) else (str(last_st) if last_st else None),
        "last_step_temp": session.get("last_step_temp"),
        "outside_start": session.get("outside_start"),
        "live_rate": session.get("live_rate"),
    }


class SmartClimateSchedulerSensor(RestoreEntity, SensorEntity):
    """Haupt-Zeitplan-Sensor mit Zustands-Wiederherstellung nach Neustarts."""

    _attr_icon = "mdi:calendar-clock"
    _attr_has_entity_name = True
    _attr_translation_key = "schedule"
    _attr_device_class = SensorDeviceClass.ENUM
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        if hass is not None:
            self.hass = hass
        self._last_known_state = None
        self._attr_unique_id = f"{config_entry.entry_id}_schedule"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("schedule", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_added_to_hass(self) -> None:
        await super().async_added_to_hass()
        last_state = await self.async_get_last_state()
        if last_state and last_state.state not in (None, "unavailable", "unknown"):
            self._last_known_state = str(last_state.state).strip().lower()

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    @property
    def options(self) -> list[str]:
        """Gibt ausschließlich 'none' sowie die tatsächlich konfigurierten Raum-Presets als ENUM-Optionen zurück."""
        opts: list[str] = ["none"]
        for cp in get_custom_presets(self.config_entry, hass=getattr(self, "hass", None)):
            cid = str(cp.get("id", "")).strip().lower()
            if cid and cid not in opts:
                opts.append(cid)
        cur_val = self.native_value
        if cur_val:
            cur_clean = str(cur_val).strip().lower()
            if cur_clean and cur_clean not in opts:
                opts.append(cur_clean)
        return opts

    @property
    def native_value(self) -> str:
        from . import sensor as _sensor_mod

        hass_obj = getattr(self, "hass", None)
        climate_entities = get_climate_entities(self.config_entry)
        any_available = False
        if climate_entities and hass_obj:
            for cl_id in climate_entities:
                cl_st = hass_obj.states.get(cl_id)
                if cl_st and cl_st.state not in ("unavailable", "unknown"):
                    any_available = True
                    break

        if not any_available:
            if self._last_known_state:
                return str(self._last_known_state).strip().lower()

        preset, _, _, _, _, _, _ = _sensor_mod.evaluate_state(hass_obj, self.config_entry)
        if preset and preset not in ("unavailable", "unknown"):
            self._last_known_state = str(preset).strip().lower()
        val = preset or self._last_known_state or "eco"
        return str(val).strip().lower()

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt die aktiven und nachfolgenden Slots des Zeitplans zurück."""
        from . import sensor as _sensor_mod

        hass_obj = getattr(self, "hass", None)
        _, _, _, active_slot, next_slot, _, _ = _sensor_mod.evaluate_state(
            hass_obj, self.config_entry
        )

        return {
            "active_slot": active_slot,
            "next_slot": next_slot,
        }

    def _state_write_signature(self) -> Any:
        return freeze_state_signature(
            (self.available, self.native_value, self.extra_state_attributes, tuple(self.options))
        )

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Sensorzustand nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class _BaseThermalRateSensor(SensorEntity):
    """Gemeinsame Basis für live gemessene und gelernte Heiz-/Abkühlraten-Sensoren in K/h."""

    _attr_native_unit_of_measurement = "K/h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_has_entity_name = True
    _attr_should_poll = False

    _unique_suffix: str
    _slug_key: str
    _session_key: str
    _average_key: str
    _averages_key: str
    _fallback_conf_key: str
    _fallback_default: float

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_{self._unique_suffix}"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix(self._slug_key, lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _is_learning_enabled(self) -> bool:
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                self.config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Sensor ist standardmäßig nur aktiv wenn Lernen aktiviert ist."""
        return self._is_learning_enabled()

    @property
    def available(self) -> bool:
        """Sensor ist deaktiviert, wenn das Lernen ausgeschaltet ist."""
        return self._is_learning_enabled()

    @property
    def native_value(self) -> float:
        """Gibt während einer aktiven Phase die geglättete Schritt-Rate zurück, sonst 0.0."""
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return 0.0
        domain_data = hass_obj.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        session = domain_data.get(self._session_key)
        if not session:
            return 0.0

        live_val = session.get("live_rate")
        if live_val is not None:
            try:
                f_live = float(live_val)
                if not math.isnan(f_live) and not math.isinf(f_live) and f_live > 0:
                    return round(f_live, 3)
            except (ValueError, TypeError):
                pass
        return 0.0

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt active_session, averages und average zurück."""
        hass_obj = getattr(self, "hass", None)
        domain_data = hass_obj.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {}) if hass_obj else {}
        fallback_rate = _safe_float(
            self.config_entry.options.get(
                self._fallback_conf_key,
                self.config_entry.data.get(self._fallback_conf_key),
            ),
            self._fallback_default,
        )
        avg_val = domain_data.get(self._average_key)
        return {
            "active_session": _serialize_thermal_session(domain_data.get(self._session_key)),
            "averages": domain_data.get(self._averages_key, {}),
            "average": _safe_float(avg_val, fallback_rate),
        }

    def _state_write_signature(self) -> Any:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Raten-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerHeatingRateSensor(_BaseThermalRateSensor):
    """Live-Sensor für die gemessene und gelernte Aufheizrate in K/h."""

    _attr_icon = "mdi:thermometer-chevron-up"
    _attr_translation_key = "heating_rate"
    _unique_suffix = "heating_rate"
    _slug_key = "heating_rate"
    _session_key = "active_session"
    _average_key = "average"
    _averages_key = "averages"
    _fallback_conf_key = CONF_FALLBACK_HEATING_RATE
    _fallback_default = DEFAULT_FALLBACK_HEATING_RATE


class SmartClimateSchedulerCoolingRateSensor(_BaseThermalRateSensor):
    """Live-Sensor für die gemessene und gelernte Abkühlrate in K/h."""

    _attr_icon = "mdi:thermometer-chevron-down"
    _attr_translation_key = "cooling_rate"
    _unique_suffix = "cooling_rate"
    _slug_key = "cooling_rate"
    _session_key = "active_cooling_session"
    _average_key = "cooling_average"
    _averages_key = "cooling_averages"
    _fallback_conf_key = CONF_FALLBACK_COOLING_RATE
    _fallback_default = DEFAULT_FALLBACK_COOLING_RATE


class SmartClimateSchedulerNextActionSensor(SensorEntity):
    """Sensor für die nächste geplante Aktion des Zeitplans."""

    _attr_icon = "mdi:calendar-arrow-right"
    _attr_has_entity_name = True
    _attr_translation_key = "next_action"
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_next_action"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("next_action", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _evaluate_cached(self) -> tuple | None:
        from . import sensor as _sensor_mod

        cycle_eval = getattr(self, "_cycle_eval", None)
        if cycle_eval is not None:
            return cycle_eval
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return None
        return _sensor_mod.evaluate_state(hass_obj, self.config_entry)

    @property
    def native_value(self) -> str:
        """Gibt die nächste geplante Aktion als Zustand zurück."""
        result = self._evaluate_cached()
        if not result:
            return "none"
        _, _, _, _, _, next_action, _ = result
        if isinstance(next_action, dict):
            return next_action.get("action") or "none"
        return str(next_action or "none")

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt den Zeitpunkt der nächsten Aktion als Attribut zurück."""
        result = self._evaluate_cached()
        if not result:
            return {"time": None}
        _, _, _, _, _, next_action, _ = result
        if isinstance(next_action, dict):
            return {"time": next_action.get("time")}
        return {"time": None}

    def _state_write_signature(self) -> Any:
        from . import sensor as _sensor_mod

        hass_obj = getattr(self, "hass", None)
        self._cycle_eval = _sensor_mod.evaluate_state(hass_obj, self.config_entry) if hass_obj else None
        try:
            return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))
        finally:
            self._cycle_eval = None

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Nächste-Aktion-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerRoomTemperatureSensor(SensorEntity):
    """Sensor für die geglättete (EMA) Raumtemperatur mit zwei Nachkommastellen."""

    _attr_icon = "mdi:thermometer"
    _attr_has_entity_name = True
    _attr_translation_key = "room_temperature"
    _attr_device_class = SensorDeviceClass.TEMPERATURE
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_native_unit_of_measurement = getattr(UnitOfTemperature, "CELSIUS", "°C")
    _attr_suggested_display_precision = 2
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        if hass is not None:
            self.hass = hass
        self._attr_unique_id = f"{config_entry.entry_id}_room_temperature"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("room_temperature", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _read_room_temps(self) -> dict[str, Any]:
        cycle_info = getattr(self, "_cycle_room_temps", None)
        if cycle_info is not None:
            return cycle_info
        hass_obj = getattr(self, "hass", None)
        if not hass_obj:
            return {}
        domain_data = hass_obj.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        return resolve_room_temperatures(
            hass_obj,
            self.config_entry,
            domain_data,
            climate_entities=get_climate_entities(self.config_entry),
            advance_ema=False,
        )

    @property
    def native_value(self) -> float | None:
        """Gibt die geglättete Raumtemperatur in °C auf zwei Nachkommastellen gerundet zurück."""
        info = self._read_room_temps()
        val = info.get("effective_temp")
        return round(float(val), 2) if val is not None else None

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Gibt den ungeglätteten Rohwert, EMA-Konfiguration und beteiligte Sensoren zurück."""
        info = self._read_room_temps()
        raw_val = info.get("raw_temp")
        return {
            "raw": round(float(raw_val), 2) if raw_val is not None else None,
            "ema_minutes": info.get("ema_minutes", 0),
            "ema_active": bool(info.get("ema_active", False)),
            "source": info.get("source"),
            "sources": get_room_temp_sensors(self.config_entry),
        }

    def _state_write_signature(self) -> Any:
        self._cycle_room_temps = self._read_room_temps()
        try:
            avail = getattr(self, "available", True)
            return freeze_state_signature((avail, self.native_value, self.extra_state_attributes))
        finally:
            self._cycle_room_temps = None

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Raumtemperatur-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)

