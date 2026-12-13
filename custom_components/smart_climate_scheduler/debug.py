"""Debug-Sensor für Smart Climate Scheduler (Version 2.3.2)."""
from __future__ import annotations

from homeassistant.components.sensor import SensorEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from .anomaly import get_anomaly_snapshot
from .const import (
    CONF_ENABLE_DEBUG_SENSOR,
    DEFAULT_ENABLE_DEBUG_SENSOR,
    DOMAIN,
)
from .evaluation import evaluate_state
from .helpers import (
    freeze_state_signature,
    get_config_entry_slug,
    get_device_info,
    get_ha_language,
    get_localized_slug_suffix,
    get_profiles_and_active,
    get_room_temp_sensor,
    get_sync_external_temp_config,
    resolve_external_temp_number_targets,
    write_entity_state_if_changed,
)


class SmartClimateSchedulerDebugSensor(SensorEntity):
    """Debug-Sensor zur Überwachung aller internen Berechnungen und Thermik-Werte (V2.3.2)."""

    _attr_icon = "mdi:bug"
    _attr_has_entity_name = True
    _attr_translation_key = "debug"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_should_poll = False

    def __init__(self, config_entry: ConfigEntry, main_sensor, hass: HomeAssistant | None = None) -> None:
        """Initialisiert den Debug-Sensor."""
        self.config_entry = config_entry
        self.main_sensor = main_sensor
        self._hass_ref = hass
        self._attr_unique_id = f"{config_entry.entry_id}_debug"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(main_sensor, "hass", None) or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("diagnostics", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Legt fest, ob der Diagnose-Sensor standardmäßig aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_DEBUG_SENSOR,
                self.config_entry.data.get(CONF_ENABLE_DEBUG_SENSOR, DEFAULT_ENABLE_DEBUG_SENSOR),
            )
        )

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Debug-Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    @property
    def native_value(self) -> str:
        return "OK"

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt alle Detail- und Debug-Informationen sowie die vollständigen Preheat/Cooldown-Dicts zurück."""
        hass_obj = (
            getattr(self, "hass", None)
            or (getattr(self.main_sensor, "hass", None) if self.main_sensor is not None else None)
            or getattr(self, "_hass_ref", None)
        )
        preset, preheat, cooldown, active_slot, next_slot, next_action, debug_info = evaluate_state(
            hass_obj, self.config_entry
        )

        if not isinstance(debug_info, dict):
            debug_info = {}

        _, active_profile = get_profiles_and_active(self.config_entry)
        domain_data = (
            hass_obj.data.get(DOMAIN, {}).get(self.config_entry.entry_id)
            if (hass_obj and isinstance(getattr(hass_obj, "data", None), dict))
            else None
        )
        anomaly_snap = get_anomaly_snapshot(hass_obj, self.config_entry, domain_data)
        idle_correction_profiles = (
            dict(domain_data.get("idle_correction_trv_profiles", {}))
            if isinstance(domain_data, dict)
            else {}
        )
        idle_correction_heating_devices = (
            dict(domain_data.get("idle_correction_heating_devices", {}))
            if isinstance(domain_data, dict)
            else {}
        )
        idle_correction_devices = (
            dict(domain_data.get("idle_correction_devices", {}))
            if isinstance(domain_data, dict)
            else {}
        )

        ext_enabled, ext_manual = get_sync_external_temp_config(self.config_entry)
        ext_targets = (
            resolve_external_temp_number_targets(hass_obj, self.config_entry)
            if ext_enabled
            else []
        )
        ext_dispatch_raw = (
            domain_data.get("_trv_ext_temp_dispatch", {})
            if isinstance(domain_data, dict)
            else {}
        )
        ext_sync_diag_meta = (
            domain_data.get("_last_ext_temp_sync_diag", {})
            if isinstance(domain_data, dict)
            else {}
        )
        ext_sync_diag = {
            "enabled": ext_enabled,
            "room_temp_sensor": get_room_temp_sensor(self.config_entry),
            "raw_temp": ext_sync_diag_meta.get("raw_temp"),
            "synced_temp": ext_sync_diag_meta.get("synced_temp"),
            "ema_active": bool(ext_sync_diag_meta.get("ema_active", False)),
            "ema_minutes": int(ext_sync_diag_meta.get("ema_minutes", 0) or 0),
            "manual_entities": ext_manual,
            "resolved_targets": ext_targets,
            "entities": {
                nid: {
                    "climate_entity": st.get("climate_entity"),
                    "target_temp": st.get("target_temp"),
                    "awaiting_confirm": bool(st.get("awaiting_confirm", False)),
                    "last_success_iso": st.get("last_success_iso"),
                    "retry_count": st.get("retry_count", 0),
                    "max_retries_reached": bool(st.get("max_retries_reached", False)),
                    "last_error": st.get("last_error"),
                    "available": bool(st.get("last_seen_available", True)),
                }
                for nid, st in (ext_dispatch_raw or {}).items()
                if isinstance(st, dict)
            },
        }

        return {
            "profile": active_profile,
            "preset": preset,
            "active_slot": active_slot,
            "next_slot": next_slot,
            "next_action": next_action,
            "preheat": preheat,
            "cooldown": cooldown,
            "anomaly": anomaly_snap,
            "idle_correction_trv_profiles": idle_correction_profiles,
            "idle_correction_heating_devices": idle_correction_heating_devices,
            "idle_correction_devices": idle_correction_devices,
            "external_temp_sync": ext_sync_diag,
            **debug_info,
        }

    def _state_write_signature(self) -> object:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Diagnose-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)
