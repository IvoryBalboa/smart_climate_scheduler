"""Sensor-Plattform für Smart Climate Scheduler (v4.0.0)."""
from __future__ import annotations

import asyncio
import inspect
import logging
import math
import time as time_mod
from datetime import datetime, timedelta
from typing import Any
from homeassistant.components.sensor import SensorDeviceClass, SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback as ha_callback
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.helpers.event import (
    async_track_point_in_time,
    async_track_state_change_event,
    async_track_time_interval,
)
from homeassistant.helpers.restore_state import RestoreEntity
from homeassistant.util import dt as dt_util

from .anomaly import evaluate_and_update_anomaly
from .burner_cycles import (
    SmartClimateSchedulerBurnerCyclesSensor,
    refresh_group_burner_cycle_sensors,
    restore_burner_cycle_stats,
    serialize_burner_cycle_stats,
    update_burner_cycle_tracker,
)
from .debug import SmartClimateSchedulerDebugSensor
from .evaluation import evaluate_state, invalidate_eval_cache
from .events import evaluate_and_fire_device_triggers
from .cooling_rate import (
    apply_cooling_ema,
    async_record_cooling_rate,
    calculate_step_cooling_rate,
)
from .heating_rate import (
    MAX_PLAUSIBLE_RATE,
    MIN_PLAUSIBLE_RATE,
    async_record_live_heating_rate,
)
from .helpers import (
    async_get_hourly_forecast,
    async_sync_entity_registry_disabled,
    async_write_ha_state_if_enabled,
    bind_entry_runtime,
    calculate_overall_average,
    can_schedule_background_task,
    clear_event_coalescing_timer,
    clear_idle_correction_timer,
    clear_window_debounce_timer,
    compute_room_desired_heating_state,
    evaluate_window_debounce,
    freeze_state_signature,
    get_climate_entities,
    get_config_entry_slug,
    get_custom_presets,
    get_device_info,
    get_effective_window_open,
    get_entry_entities,
    get_group_hvac_heating,
    get_ha_language,
    get_localized_slug_suffix,
    get_outside_temperature,
    get_preset_temperature,
    get_profiles_and_active,
    get_raw_window_open,
    get_room_current_temperature,
    get_room_temp_ema_minutes,
    get_room_temp_sensor,
    get_sync_external_temp_config,
    get_target_hvac_mode,
    get_window_delays,
    get_window_sensors,
    get_window_sensors_status,
    invalidate_external_temp_targets_cache,
    is_burner_entity_active,
    is_hass_starting,
    is_in_startup_grace,
    normalize_custom_presets,
    normalize_idle_correction_trv_profiles,
    normalize_matrix,
    normalize_profiles_dict,
    parse_time,
    register_entry_entities,
    register_startup_grace_callback,
    resolve_entry_entity_id,
    resolve_external_temp_number_targets,
    resolve_room_temperatures,
    round_temp_half_up,
    safe_float as _safe_float,
    unregister_startup_grace_callback,
    write_entity_state_if_changed,
)
from .const import (
    CONF_CLIMATE_ENTITY,
    CONF_CUSTOM_PRESETS,
    CONF_ENABLE_DEBUG_SENSOR,
    CONF_OUTSIDE_TEMP_SENSOR,
    CONF_OUTSIDE_WEATHER_ENTITY,
    CONF_HEATING_ACTIVE_SENSOR,
    CONF_ENABLE_SELF_LEARNING,
    CONF_FALLBACK_HEATING_RATE,
    CONF_FALLBACK_COOLING_RATE,
    CONF_FALLBACK_TOLERANCE,
    CONF_NEAR_DISTANCE,
    CONF_OPPORTUNISTIC_HEATING,
    CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
    CONF_ZONE_HOME_ENTITY,
    CONF_ZONE_AWAY_NEAR_ENTITY,
    DEFAULT_ENABLE_DEBUG_SENSOR,
    DEFAULT_ENABLE_SELF_LEARNING,
    DEFAULT_FALLBACK_HEATING_RATE,
    DEFAULT_FALLBACK_COOLING_RATE,
    DEFAULT_FALLBACK_TOLERANCE,
    DEFAULT_NEAR_DISTANCE,
    DEFAULT_OPPORTUNISTIC_HEATING,
    DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
    DOMAIN,
    EVENT_COALESCING_MAX_WAIT_SECONDS,
    EVENT_COALESCING_SECONDS,
    MAX_TARGET_TEMP,
    MIN_TARGET_TEMP,
    TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS,
    TRV_EXTERNAL_TEMP_MAX_VALUE,
    TRV_EXTERNAL_TEMP_MIN_VALUE,
)
from .trv_dispatch import (
    async_dispatch_trv_external_temperature,
    async_dispatch_trv_hvac_mode,
    async_dispatch_trv_temperature,
    clear_trv_ext_temp_timer,
    clear_trv_retry_timer,
    confirm_trv_mode_synced,
    confirm_trv_temp_synced,
    get_next_ext_temp_wakeup_delay,
    get_next_trv_retry_at,
    is_trv_in_error_or_backoff,
    mark_trv_availability,
    reset_trv_dispatch_state,
)
from .storage import (
    ClimateSchedulerStorage,
    deserialize_active_session,
    deserialize_preheat_state,
    deserialize_window_state,
    serialize_preheat_state,
)
from .external_temp_sync import (
    _can_skip_ext_temp_sync_task,
    _check_heating_active_sensor_status,
    _get_ext_temp_sync_lock,
    _schedule_decoupled_ext_temp_sync,
    async_sync_external_temperature_to_trvs,
)
from .schedule_runner import (
    _async_apply_schedule_climate_actions,
    _resolve_storage_save_fn,
    async_apply_schedule_to_climate,
)
from .sensor_entities import (
    SmartClimateSchedulerCoolingRateSensor,
    SmartClimateSchedulerHeatingRateSensor,
    SmartClimateSchedulerNextActionSensor,
    SmartClimateSchedulerSensor,
)

_LOGGER = logging.getLogger(__name__)
ANOMALY_ACTIVE_WRITE_INTERVAL_TICKS = 5


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Richtet die Sensor-Plattform über einen Config Entry ein."""
    hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    domain_data = hass.data[DOMAIN][config_entry.entry_id]
    storage = domain_data.get("storage")
    if storage is None or not hasattr(storage, "async_get_data"):
        storage = ClimateSchedulerStorage(hass, config_entry.entry_id)
    stored_data = await storage.async_get_data()

    fallback_rate = _safe_float(
        config_entry.options.get(
            CONF_FALLBACK_HEATING_RATE,
            config_entry.data.get(CONF_FALLBACK_HEATING_RATE),
        ),
        DEFAULT_FALLBACK_HEATING_RATE,
    )

    norm_averages = normalize_matrix(stored_data.get("averages", {}))
    domain_data["storage"] = storage
    domain_data["averages"] = norm_averages
    domain_data["average"] = calculate_overall_average(
        norm_averages, _safe_float(stored_data.get("average"), fallback_rate)
    )

    fallback_cooling_rate = _safe_float(
        config_entry.options.get(
            CONF_FALLBACK_COOLING_RATE,
            config_entry.data.get(CONF_FALLBACK_COOLING_RATE),
        ),
        DEFAULT_FALLBACK_COOLING_RATE,
    )
    norm_cooling = normalize_matrix(stored_data.get("cooling_averages", {}))
    domain_data["cooling_averages"] = norm_cooling
    domain_data["cooling_average"] = calculate_overall_average(
        norm_cooling,
        _safe_float(stored_data.get("cooling_average"), fallback_cooling_rate),
        already_normalized=True,
    )

    if "automation_enabled" not in domain_data:
        domain_data["automation_enabled"] = bool(stored_data.get("automation_enabled", False))
    if "climate_mode" not in domain_data:
        raw_cm = str(stored_data.get("climate_mode") or "").strip().lower()
        domain_data["climate_mode"] = (
            "auto" if domain_data["automation_enabled"] else (raw_cm if raw_cm in ("heat", "off") else "off")
        )
    if "manual_temperature" not in domain_data:
        raw_mt = stored_data.get("manual_temperature")
        parsed_mt = _safe_float(raw_mt, None, allow_zero_or_negative=True) if raw_mt is not None else None
        domain_data["manual_temperature"] = round(parsed_mt, 1) if parsed_mt is not None else None
    if "active_session" not in domain_data:
        domain_data["active_session"] = deserialize_active_session(stored_data.get("active_session"))
    if "preheat_latched" not in domain_data:
        restored_preheat = deserialize_preheat_state(stored_data.get("preheat_state"))
        if restored_preheat:
            domain_data["locked_slot_key"] = restored_preheat["locked_slot_key"]
            domain_data["locked_preheat_duration"] = restored_preheat["locked_preheat_duration"]
            domain_data["preheat_latched"] = True
            domain_data["preheat_target_reached"] = restored_preheat["preheat_target_reached"]
            domain_data["_saved_preheat_state"] = restored_preheat
        else:
            domain_data["_saved_preheat_state"] = None
    if "active_cooling_session" not in domain_data:
        domain_data["active_cooling_session"] = None
    if "last_heating_off_time" not in domain_data:
        domain_data["last_heating_off_time"] = None
    if "idle_correction_heating" not in domain_data:
        domain_data["idle_correction_heating"] = False
    if "idle_correction_heating_done" not in domain_data:
        domain_data["idle_correction_heating_done"] = False
    if "idle_correction_heating_target" not in domain_data:
        domain_data["idle_correction_heating_target"] = None
    if "idle_correction_heating_devices" not in domain_data:
        domain_data["idle_correction_heating_devices"] = {}
    if "idle_correction_active" not in domain_data:
        domain_data["idle_correction_active"] = False
    if "idle_correction_done" not in domain_data:
        domain_data["idle_correction_done"] = False
    if "idle_correction_target" not in domain_data:
        domain_data["idle_correction_target"] = None
    if "idle_correction_devices" not in domain_data:
        domain_data["idle_correction_devices"] = {}
    if "idle_correction_trv_profiles" not in domain_data:
        domain_data["idle_correction_trv_profiles"] = normalize_idle_correction_trv_profiles(
            stored_data.get("idle_correction_trv_profiles")
            if stored_data.get("idle_correction_trv_profiles") is not None
            else stored_data.get("kickstart_trv_profiles")
        )
    if "window_state" not in domain_data:
        restored_win = deserialize_window_state(stored_data.get("window_state"))
        if restored_win is not None:
            domain_data["window_state"] = restored_win
    if "profiles" not in domain_data:
        sp = stored_data.get("profiles")
        if isinstance(sp, dict) and sp:
            domain_data["profiles"] = normalize_profiles_dict(sp)
        else:
            fallback_profs, fallback_ap = get_profiles_and_active(
                config_entry, hass=hass, domain_data=domain_data
            )
            domain_data["profiles"] = normalize_profiles_dict(fallback_profs)
            if "active_profile" not in domain_data:
                domain_data["active_profile"] = fallback_ap
    if "active_profile" not in domain_data:
        sap = str(stored_data.get("active_profile") or "").strip()
        profs = domain_data.get("profiles") or {}
        if sap and sap in profs:
            domain_data["active_profile"] = sap
        else:
            _, fallback_ap = get_profiles_and_active(
                config_entry, hass=hass, domain_data=domain_data
            )
            domain_data["active_profile"] = fallback_ap
    if CONF_CUSTOM_PRESETS not in domain_data:
        scp = stored_data.get(CONF_CUSTOM_PRESETS)
        if isinstance(scp, list) and scp:
            domain_data[CONF_CUSTOM_PRESETS] = normalize_custom_presets(scp, fallback_to_default=True)
        else:
            domain_data[CONF_CUSTOM_PRESETS] = get_custom_presets(
                config_entry, hass=hass, domain_data=domain_data
            )
    bind_entry_runtime(hass, config_entry, domain_data)

    raw_burner_cfg = (
        config_entry.options.get(CONF_HEATING_ACTIVE_SENSOR)
        or config_entry.data.get(CONF_HEATING_ACTIVE_SENSOR)
    )
    if isinstance(raw_burner_cfg, str) and raw_burner_cfg.strip() and stored_data.get("burner_cycle_stats"):
        restore_burner_cycle_stats(hass, raw_burner_cfg, stored_data.get("burner_cycle_stats"))

    main_sensor = SmartClimateSchedulerSensor(config_entry, hass=hass)
    heating_rate_sensor = SmartClimateSchedulerHeatingRateSensor(config_entry, hass=hass)
    cooling_rate_sensor = SmartClimateSchedulerCoolingRateSensor(config_entry, hass=hass)
    next_action_sensor = SmartClimateSchedulerNextActionSensor(config_entry, hass=hass)
    debug_sensor = SmartClimateSchedulerDebugSensor(config_entry, main_sensor, hass=hass)
    burner_cycles_sensor = SmartClimateSchedulerBurnerCyclesSensor(config_entry, hass=hass)

    domain_data["main_sensor"] = main_sensor
    domain_data["burner_cycles_sensor"] = burner_cycles_sensor
    register_entry_entities(
        hass,
        config_entry.entry_id,
        [
            main_sensor,
            heating_rate_sensor,
            cooling_rate_sensor,
            next_action_sensor,
            debug_sensor,
            burner_cycles_sensor,
        ],
    )

    async_add_entities(
        [
            main_sensor,
            heating_rate_sensor,
            cooling_rate_sensor,
            next_action_sensor,
            debug_sensor,
            burner_cycles_sensor,
        ],
        False,
    )

    # Entity-Registry Deaktivierung/Aktivierung synchronisieren (entfällt hier, wenn __init__ am Ende einmal zentral synchronisiert)
    if not domain_data.get("_defer_registry_sync"):
        await async_sync_entity_registry_disabled(hass, config_entry)

    climate_entities = get_climate_entities(config_entry)
    climate_entity = climate_entities[0] if climate_entities else (
        config_entry.options.get(CONF_CLIMATE_ENTITY)
        or config_entry.data.get(CONF_CLIMATE_ENTITY, "")
    ).strip()
    if not climate_entities and climate_entity:
        climate_entities = [climate_entity]

    room_temp_sensor = get_room_temp_sensor(config_entry)
    window_sensors = get_window_sensors(config_entry)

    outside_sensor = (
        config_entry.options.get(CONF_OUTSIDE_TEMP_SENSOR)
        or config_entry.data.get(CONF_OUTSIDE_TEMP_SENSOR)
    )

    outside_weather = (
        config_entry.options.get(CONF_OUTSIDE_WEATHER_ENTITY)
        or config_entry.data.get(CONF_OUTSIDE_WEATHER_ENTITY)
    )

    heating_active_sensor = (
        config_entry.options.get(CONF_HEATING_ACTIVE_SENSOR)
        or config_entry.data.get(CONF_HEATING_ACTIVE_SENSOR)
    )

    raw_zone_home = (
        config_entry.options.get(CONF_ZONE_HOME_ENTITY)
        or config_entry.data.get(CONF_ZONE_HOME_ENTITY, "zone.home")
    )
    zone_home_entity = (str(raw_zone_home).strip() if isinstance(raw_zone_home, str) else "") or "zone.home"

    raw_zone_away_near = (
        config_entry.options.get(CONF_ZONE_AWAY_NEAR_ENTITY)
        or config_entry.data.get(CONF_ZONE_AWAY_NEAR_ENTITY)
    )
    zone_away_near_entity = (
        str(raw_zone_away_near).strip()
        if isinstance(raw_zone_away_near, str) and raw_zone_away_near.strip()
        else None
    )

    schedule_entity = config_entry.data.get("schedule_entity")

    def _is_burner_active() -> bool:
        """Prüft, ob Heizen aktiv ist: Brenner 'on' UND mindestens ein Thermostat hvac_action == 'heating'."""
        if not hass:
            return False

        # 1. Mindestens ein Thermostat der Gruppe muss aktiv heizen
        _, thermostat_heating, _ = get_group_hvac_heating(hass, climate_entities)
        if not thermostat_heating:
            return False

        # 2. Brenner-Entität muss aktiv sein (falls konfiguriert)
        if heating_active_sensor:
            return is_burner_entity_active(hass, heating_active_sensor)

        # Falls kein separater Brenner-Sensor konfiguriert ist, gilt der Thermostat-Zustand
        return thermostat_heating

    def _get_current_temp() -> float:
        """Liest die aktuelle Raumtemperatur (externer Sensor vor Mittelwert der Thermostate)."""
        temp, _ = get_room_current_temperature(hass, config_entry, climate_entities)
        return float(temp) if temp is not None else 20.0

    def _get_outside_temp() -> float | None:
        """Liest die Außentemperatur (Sensor hat Vorrang vor Wetter-Entität)."""
        return get_outside_temperature(hass, outside_sensor, outside_weather)

    def _get_preheat_eval_info() -> tuple[bool, float | None]:
        """Prüft, ob Vorheizen aktiv ist und liefert ggf. die nächste Zieltemperatur."""
        try:
            _, preheat, _, _, _, _, dbg = evaluate_state(hass, config_entry)
            is_ph = bool(preheat and preheat.get("is_preheating", False))
            next_t = None
            if isinstance(dbg, dict):
                temps = dbg.get("temperatures")
                if isinstance(temps, dict) and temps.get("next_target") is not None:
                    next_t = _safe_float(temps.get("next_target"), None, allow_zero_or_negative=True)
            return is_ph, next_t
        except Exception:
            return False, None

    async def _async_sync_preheat_state() -> None:
        """Persistiert den Preheat-Latch-Zustand bei Änderung, damit ein laufendes Vorheizen nach Neustarts aktiv bleibt."""
        cur_ps = serialize_preheat_state(domain_data)
        save_fn = _resolve_storage_save_fn(storage, prefer_delayed=(cur_ps is not None))
        if not callable(save_fn):
            return
        if cur_ps != domain_data.get("_saved_preheat_state"):
            domain_data["_saved_preheat_state"] = cur_ps
            await save_fn({"preheat_state": cur_ps})

    async def _async_save_active_session(
        sess: dict | None,
        *,
        save_ts: datetime | None = None,
        force: bool = True,
    ) -> None:
        if sess is None:
            domain_data.pop("_last_session_save_dt", None)
            save_fn = _resolve_storage_save_fn(storage, prefer_delayed=False)
            if callable(save_fn):
                await save_fn({"active_session": None})
            return
        save_fn = _resolve_storage_save_fn(storage, prefer_delayed=True)
        if not callable(save_fn):
            return
        if not force and save_ts is not None:
            last_save_dt = domain_data.get("_last_session_save_dt")
            if last_save_dt is not None and (save_ts - last_save_dt).total_seconds() < 300:
                return
        if save_ts is not None:
            domain_data["_last_session_save_dt"] = save_ts
        await save_fn({"active_session": sess})

    # Echte Gesamtraten-Bewertung der Aufheizrate & Lernen in die Außentemperatur-Matrix (ausschließlich beim eigenständigen Vorheizen)
    async def _async_update_burner_cycle_stats(now_ref: datetime | None = None) -> None:
        if not heating_active_sensor:
            return
        tracker_snap, completed_cycle = update_burner_cycle_tracker(
            hass,
            heating_active_sensor,
            now_dt=now_ref or dt_util.now(),
        )
        if completed_cycle is not None and tracker_snap is not None:
            serialized = serialize_burner_cycle_stats(
                tracker_snap,
                burner_sensor=heating_active_sensor,
            )
            if serialized is not None:
                save_fn = _resolve_storage_save_fn(storage, prefer_delayed=False)
                if callable(save_fn):
                    await save_fn({"burner_cycle_stats": serialized})
        refresh_group_burner_cycle_sensors(hass, heating_active_sensor)

    async def async_check_heating_session(event=None):
        now_dt = dt_util.now()
        await _async_update_burner_cycle_stats(now_dt)
        is_burner_on = _is_burner_active()
        is_preheating, eval_preheat_target_t = _get_preheat_eval_info()
        climate_mode = get_target_hvac_mode(domain_data)
        win_open = get_effective_window_open(domain_data, hass, config_entry)
        is_heating = is_burner_on and is_preheating
        can_preheat_session = is_preheating and (climate_mode != "off") and (not win_open)
        session = domain_data.get("active_session")

        # Falls nach einem langen HA-Ausfall (> 30 Min seit letztem Schritt) beim Start kein Vorheizen mehr aktiv ist,
        # veraltete Session sauber verwerfen statt die Downtime in die Rate einzurechnen
        if session is not None and session.get("_restored_from_storage"):
            if can_preheat_session:
                session.pop("_restored_from_storage", None)
            else:
                ref_dt = session.get("last_step_time") or session.get("start_time")
                if ref_dt is not None and (now_dt - ref_dt).total_seconds() > 1800:
                    domain_data["active_session"] = None
                    await _async_save_active_session(None)
                    await _async_sync_preheat_state()
                    async_write_ha_state_if_enabled(heating_rate_sensor)
                    async_write_ha_state_if_enabled(main_sensor)
                    session = None
                else:
                    session.pop("_restored_from_storage", None)

        fallback_r = _safe_float(
            config_entry.options.get(
                CONF_FALLBACK_HEATING_RATE,
                config_entry.data.get(CONF_FALLBACK_HEATING_RATE),
            ),
            DEFAULT_FALLBACK_HEATING_RATE,
        )
        learning_enabled = bool(
            config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

        if is_burner_on or (can_preheat_session and session is not None):
            domain_data["last_heating_off_time"] = None
            if domain_data.get("active_cooling_session") is not None:
                domain_data["active_cooling_session"] = None

        async def _start_new_heating_session(start_dt: datetime) -> None:
            start_t = _get_current_temp()
            out_start = _get_outside_temp()
            new_session = {
                "start_time": start_dt,
                "start_temp": start_t,
                "last_step_time": start_dt,
                "last_step_temp": start_t,
                "outside_start": out_start,
                "outside_sum": float(out_start) if out_start is not None else 0.0,
                "outside_count": 1 if out_start is not None else 0,
                "live_rate": 0.0,
                "burner_off_since": None,
                "burner_off_temp": None,
            }
            domain_data["active_session"] = new_session
            _LOGGER.debug(
                "Smart Climate Scheduler [%s]: Vorheizen + Brenner 'on' -> Gesamtraten-Messung gestartet (Temp: %.2f°C)",
                config_entry.entry_id,
                start_t,
            )
            await _async_save_active_session(new_session, save_ts=start_dt, force=True)
            await _async_sync_preheat_state()
            async_write_ha_state_if_enabled(heating_rate_sensor)

        if win_open and session is not None:
            # Fensteröffnung bricht laufende Vorheiz-Session sofort ohne Matrix-Eintrag ab
            domain_data["active_session"] = None
            if not is_burner_on:
                domain_data["last_heating_off_time"] = now_dt
            await _async_save_active_session(None)
            await _async_sync_preheat_state()
            async_write_ha_state_if_enabled(heating_rate_sensor)
            async_write_ha_state_if_enabled(main_sensor)
        elif can_preheat_session and is_burner_on and session is None:
            # Vorheiz-Session mit aktivem Brenner starten -> Referenz für Gesamtrate merken & persistieren
            await _start_new_heating_session(now_dt)
        elif session is not None:
            out_temp = _get_outside_temp()
            if out_temp is not None:
                session["outside_sum"] = float(session.get("outside_sum", 0.0) or 0.0) + float(out_temp)
                session["outside_count"] = int(session.get("outside_count", 0) or 0) + 1

            curr_temp = _get_current_temp()
            burner_timed_out = False
            target_reached_idle = False
            session_dirty = False
            burner_pause_changed = False
            if can_preheat_session:
                prev_off_since = session.get("burner_off_since")
                if is_burner_on:
                    if prev_off_since is not None:
                        if (now_dt - prev_off_since).total_seconds() >= 900:
                            # Pause dauerte >= 15 Min (ohne Zwischen-Event) -> alte Session sauber beenden,
                            # danach neue Session für den aktuellen Heizzyklus starten
                            burner_timed_out = True
                        else:
                            session["burner_off_since"] = None
                            session["burner_off_temp"] = None
                            session_dirty = True
                            burner_pause_changed = True
                else:
                    # Wenn alle Thermostate auf 'idle' wechseln und die Raumtemperatur bereits im Zielband
                    # des Vorheizens liegt, ist das Vorheizen fertig -> Session sofort abschließen & Ziel halten.
                    _, thermostat_heating, _ = get_group_hvac_heating(hass, climate_entities)
                    preheat_target_t = domain_data.get("preheat_target_temp")
                    if preheat_target_t is None:
                        preheat_target_t = eval_preheat_target_t
                    if not thermostat_heating and preheat_target_t is not None:
                        tol_val = _safe_float(
                            config_entry.options.get(
                                CONF_FALLBACK_TOLERANCE,
                                config_entry.data.get(CONF_FALLBACK_TOLERANCE),
                            ),
                            DEFAULT_FALLBACK_TOLERANCE,
                            allow_zero_or_negative=True,
                        )
                        idle_margin = max(0.1, min(float(tol_val), 0.5))
                        start_val_chk = session.get("start_temp")
                        target_f = float(preheat_target_t)
                        in_target_band = (
                            round_temp_half_up(curr_temp) >= round_temp_half_up(target_f)
                            or curr_temp >= round(target_f - 0.1, 2) - 1e-4
                            or curr_temp > (target_f - idle_margin) - 1e-4
                        )
                        rose_above_start = start_val_chk is None or curr_temp > float(start_val_chk)
                        if in_target_band and rose_above_start:
                            target_reached_idle = True

                    if not target_reached_idle:
                        if prev_off_since is None:
                            session["burner_off_since"] = now_dt
                            session["burner_off_temp"] = curr_temp
                            session_dirty = True
                            burner_pause_changed = True
                        elif (now_dt - prev_off_since).total_seconds() >= 900:
                            burner_timed_out = True

            if can_preheat_session and not burner_timed_out and not target_reached_idle:
                # Laufende Vorheizphase: Nur Live-Gesamtrate ab Session-Start für Sensor-Anzeige berechnen
                # (kein Zwischenschritt-Schreiben in die Außentemperatur-Matrix!)
                start_t = session.get("start_time")
                start_val = session.get("start_temp")
                if start_t is not None and start_val is not None:
                    elapsed_sec = (now_dt - start_t).total_seconds()
                    tot_delta = curr_temp - start_val
                    if elapsed_sec >= 300 and tot_delta >= 0.01:
                        live_overall = round(
                            max(MIN_PLAUSIBLE_RATE, min(MAX_PLAUSIBLE_RATE, tot_delta / (elapsed_sec / 3600.0))),
                            3,
                        )
                        if live_overall != session.get("live_rate") or curr_temp != session.get("last_step_temp"):
                            session["live_rate"] = live_overall
                            session["last_step_time"] = now_dt
                            session["last_step_temp"] = curr_temp
                            session_dirty = True
                            async_write_ha_state_if_enabled(heating_rate_sensor)
                            async_write_ha_state_if_enabled(main_sensor)
                if session_dirty:
                    await _async_save_active_session(
                        session,
                        save_ts=now_dt,
                        force=burner_pause_changed,
                    )
                await _async_sync_preheat_state()
            else:
                # Session-Ende (Ziel erreicht, TRV-Idle im Zielband, Zielzeitpunkt erreicht, Modus 'off' oder Pause >= 15 Min):
                # Einmalige echte Gesamtraten-Bewertung über komplette Session (inkl. Anlauf-Totzeit & Ziel-Abflachung)
                start_t = session.get("start_time")
                start_val = session.get("start_temp")
                if burner_timed_out and session.get("burner_off_since"):
                    end_dt = session["burner_off_since"]
                    saved_off_temp = session.get("burner_off_temp")
                    end_temp = float(saved_off_temp) if saved_off_temp is not None else curr_temp
                else:
                    end_dt = now_dt
                    end_temp = curr_temp

                if target_reached_idle and domain_data.get("preheat_latched"):
                    domain_data["preheat_target_reached"] = True
                    invalidate_eval_cache(domain_data)

                out_count = int(session.get("outside_count", 0) or 0)
                if out_count > 0:
                    session_outside_temp = round(float(session.get("outside_sum", 0.0) or 0.0) / out_count, 2)
                else:
                    session_outside_temp = out_temp if out_temp is not None else session.get("outside_start")

                if start_t is not None and start_val is not None:
                    tot_seconds = (end_dt - start_t).total_seconds()
                    tot_delta = end_temp - start_val
                    if (tot_seconds >= 900 and tot_delta >= 0.10) or (tot_seconds >= 1800 and tot_delta >= 0.05):
                        raw_overall = tot_delta / (tot_seconds / 3600.0)
                        if raw_overall <= MAX_PLAUSIBLE_RATE:
                            overall_session_rate = round(
                                max(MIN_PLAUSIBLE_RATE, min(MAX_PLAUSIBLE_RATE, raw_overall)),
                                3,
                            )
                            await async_record_live_heating_rate(
                                hass=hass,
                                entry_id=config_entry.entry_id,
                                live_rate=overall_session_rate,
                                outside_temp=session_outside_temp,
                                entry_data=domain_data,
                                storage=storage,
                                fallback_rate=fallback_r,
                                learning_enabled=learning_enabled,
                            )

                domain_data["active_session"] = None
                if not is_burner_on:
                    domain_data["last_heating_off_time"] = now_dt
                await _async_save_active_session(None)
                await _async_sync_preheat_state()
                async_write_ha_state_if_enabled(heating_rate_sensor)
                async_write_ha_state_if_enabled(main_sensor)
                if target_reached_idle or not can_preheat_session:
                    async_write_ha_state_if_enabled(domain_data.get("preheat_binary_sensor"))

                # Falls die alte Session wegen Pause >= 15 Min beendet wurde, aber genau jetzt
                # wieder geheizt wird und Vorheizen weiter aktiv ist, sauber eine neue Session starten
                if burner_timed_out and can_preheat_session and is_burner_on and not target_reached_idle:
                    await _start_new_heating_session(now_dt)
        elif not is_burner_on and not is_preheating:
            # Brenner ist aus und keine Heiz-Session aktiv (kein unnötiger State-Write)
            if domain_data.get("last_heating_off_time") is None:
                domain_data["last_heating_off_time"] = now_dt
            await _async_sync_preheat_state()

        # Abkühlraten-Messung: Nur wenn Heizung seit >= 30 Minuten aus ist (Schutz vor Restwärme)
        if not is_heating and not is_burner_on and learning_enabled:
            last_off = domain_data.get("last_heating_off_time")
            if last_off is not None and (now_dt - last_off).total_seconds() >= 1800:
                cooling_session = domain_data.get("active_cooling_session")
                curr_temp = _get_current_temp()
                out_temp = _get_outside_temp()

                if cooling_session is None:
                    # Neue Abkühl-Phase starten
                    domain_data["active_cooling_session"] = {
                        "start_time": now_dt,
                        "start_temp": curr_temp,
                        "last_step_time": now_dt,
                        "last_step_temp": curr_temp,
                        "outside_start": out_temp,
                        "live_rate": 0.0,
                    }
                    _LOGGER.debug(
                        "Smart Climate Scheduler [%s]: Heizung >= 30 Min aus -> Abkühl-Messung gestartet (Temp: %.2f°C)",
                        config_entry.entry_id,
                        curr_temp,
                    )
                    async_write_ha_state_if_enabled(cooling_rate_sensor)
                else:
                    last_step_time = cooling_session.get("last_step_time") or cooling_session.get("start_time")
                    last_step_temp = cooling_session.get("last_step_temp", cooling_session.get("start_temp", curr_temp))
                    if out_temp is None:
                        out_temp = cooling_session.get("outside_start")

                    if curr_temp > last_step_temp:
                        # Raum erwärmt sich (Sonne/Kochen etc.) -> Live-Rate sofort auf 0.0 K/h und Referenz nachziehen
                        cooling_session["live_rate"] = 0.0
                        cooling_session["last_step_temp"] = curr_temp
                        cooling_session["last_step_time"] = now_dt
                        async_write_ha_state_if_enabled(cooling_rate_sensor)
                    else:
                        step_rate, is_valid_step = calculate_step_cooling_rate(
                            last_time=last_step_time,
                            last_temp=last_step_temp,
                            curr_time=now_dt,
                            curr_temp=curr_temp,
                            min_seconds=900,
                            min_temp_drop=0.01,
                            max_plausible_rate=1.5,
                        )
                        if is_valid_step and step_rate is not None:
                            prev_live = cooling_session.get("live_rate")
                            smoothed_rate = apply_cooling_ema(
                                step_rate,
                                prev_live if (prev_live and prev_live > 0) else None,
                            )
                            cooling_session["live_rate"] = smoothed_rate
                            cooling_session["last_step_time"] = now_dt
                            cooling_session["last_step_temp"] = curr_temp

                            fallback_c = _safe_float(
                                config_entry.options.get(
                                    CONF_FALLBACK_COOLING_RATE,
                                    config_entry.data.get(CONF_FALLBACK_COOLING_RATE),
                                ),
                                DEFAULT_FALLBACK_COOLING_RATE,
                            )
                            await async_record_cooling_rate(
                                hass=hass,
                                entry_id=config_entry.entry_id,
                                rate=smoothed_rate,
                                outside_temp=out_temp,
                                entry_data=domain_data,
                                storage=storage,
                                fallback_rate=fallback_c,
                                learning_enabled=learning_enabled,
                            )
                            async_write_ha_state_if_enabled(cooling_rate_sensor)
                            async_write_ha_state_if_enabled(main_sensor)

    def _async_update_all_entities(*, invalidate_cache: bool = True):
        """Triggert ein sofortiges Update aller registrierten Entitäten dieses Entrys in O(1)."""
        if invalidate_cache:
            invalidate_eval_cache(domain_data)
        for ent in get_entry_entities(hass, config_entry.entry_id):
            async_write_ha_state_if_enabled(ent)
        evaluate_and_fire_device_triggers(hass, config_entry, domain_data)

    async def _async_window_debounce_fired() -> None:
        invalidate_eval_cache(domain_data)
        await _async_apply_schedule_wrapper()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)

    def _schedule_window_debounce_timer(delay_sec: float):
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None)
        if not callable(call_later):
            return None

        @ha_callback
        def _on_window_timer() -> None:
            w_st = domain_data.get("window_state")
            if isinstance(w_st, dict):
                w_st["timer_handle"] = None
            if hasattr(hass, "async_create_task"):
                hass.async_create_task(_async_window_debounce_fired())

        return call_later(delay_sec, _on_window_timer)

    config_entry.async_on_unload(lambda: clear_window_debounce_timer(domain_data))
    config_entry.async_on_unload(lambda: clear_idle_correction_timer(domain_data))
    config_entry.async_on_unload(lambda: clear_trv_retry_timer(domain_data))
    config_entry.async_on_unload(lambda: clear_trv_ext_temp_timer(domain_data))
    config_entry.async_on_unload(lambda: clear_event_coalescing_timer(domain_data))

    def _clear_hvac_reset_on_unload() -> None:
        h = domain_data.pop("_is_setting_hvac_timer_handle", None)
        if h is not None and hasattr(h, "cancel"):
            try:
                h.cancel()
            except Exception:
                pass

    config_entry.async_on_unload(_clear_hvac_reset_on_unload)

    async def _async_idle_correction_timer_fired() -> None:
        invalidate_eval_cache(domain_data)
        await _async_apply_schedule_wrapper()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)

    def _schedule_idle_correction_timer(delay_sec: float) -> None:
        clear_idle_correction_timer(domain_data)
        if delay_sec <= 0:
            return
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if not callable(call_later):
            return

        @ha_callback
        def _on_idle_correction_timer() -> None:
            domain_data["idle_correction_timer_handle"] = None
            if hasattr(hass, "async_create_task"):
                hass.async_create_task(_async_idle_correction_timer_fired())

        domain_data["idle_correction_timer_handle"] = call_later(delay_sec, _on_idle_correction_timer)

    async def _async_trv_retry_timer_fired() -> None:
        invalidate_eval_cache(domain_data)
        await _async_apply_schedule_wrapper()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)

    def _schedule_trv_retry_timer(delay_sec: float) -> None:
        clear_trv_retry_timer(domain_data)
        if delay_sec <= 0:
            return
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if not callable(call_later):
            return

        @ha_callback
        def _on_trv_retry_timer() -> None:
            domain_data["_trv_retry_timer_handle"] = None
            if hasattr(hass, "async_create_task"):
                hass.async_create_task(_async_trv_retry_timer_fired())

        domain_data["_trv_retry_timer_handle"] = call_later(delay_sec, _on_trv_retry_timer)

    def _get_room_apply_lock() -> asyncio.Lock:
        try:
            cur_loop = asyncio.get_running_loop()
        except RuntimeError:
            cur_loop = None
        entry = domain_data.get("_apply_room_lock_entry")
        if isinstance(entry, tuple) and len(entry) == 2:
            saved_loop, lock_obj = entry
            if saved_loop is cur_loop and isinstance(lock_obj, asyncio.Lock):
                return lock_obj
        lock_obj = asyncio.Lock()
        domain_data["_apply_room_lock_entry"] = (cur_loop, lock_obj)
        return lock_obj

    async def _async_ext_temp_timer_fired() -> None:
        await async_sync_external_temperature_to_trvs(
            hass,
            config_entry,
            domain_data,
            schedule_ext_temp_fn=_schedule_trv_ext_temp_timer,
        )
        async_write_ha_state_if_enabled(debug_sensor)

    def _schedule_trv_ext_temp_timer(delay_sec: float) -> None:
        clear_trv_ext_temp_timer(domain_data)
        if delay_sec <= 0:
            return
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if not callable(call_later):
            return

        @ha_callback
        def _on_ext_temp_timer() -> None:
            domain_data["_trv_ext_temp_timer_handle"] = None
            if hasattr(hass, "async_create_task"):
                hass.async_create_task(_async_ext_temp_timer_fired())

        domain_data["_trv_ext_temp_timer_handle"] = call_later(delay_sec, _on_ext_temp_timer)

    def _consume_coalesced_burst() -> tuple[bool, Any]:
        c_state = domain_data.get("_event_coalescing")
        if not isinstance(c_state, dict):
            return False, None
        weather_pending = bool(c_state.pop("pending_weather_refresh", False))
        pending_ev = c_state.pop("pending_event", None)
        clear_event_coalescing_timer(domain_data)
        return weather_pending, pending_ev

    async def _async_apply_schedule_wrapper(event=None):
        weather_pending, _ = _consume_coalesced_burst()
        if weather_pending and outside_weather:
            await async_refresh_forecast(event)
        async with _get_room_apply_lock():
            await async_apply_schedule_to_climate(
                hass,
                config_entry,
                domain_data,
                event=event,
                schedule_window_fn=_schedule_window_debounce_timer,
                schedule_idle_correction_fn=_schedule_idle_correction_timer,
                schedule_retry_fn=_schedule_trv_retry_timer,
                schedule_ext_temp_fn=_schedule_trv_ext_temp_timer,
            )
            await _async_sync_preheat_state()
        await _async_update_burner_cycle_stats()

    async_apply_schedule_to_climate_local = _async_apply_schedule_wrapper
    # Alias lokal behalten für Listener/Timer innerhalb async_setup_entry
    async def async_apply_schedule_to_climate_entry(event=None):
        await async_apply_schedule_to_climate_local(event)

    _apply_local_ref = async_apply_schedule_to_climate_entry
    async def async_apply_schedule_inner(event=None):
        await _apply_local_ref(event)

    # Für nachfolgende Listener im Setup-Block
    async_apply_schedule_cb = async_apply_schedule_inner
    del async_apply_schedule_cb

    # 3. Gezieltes, punktgenaues Schalten via async_track_point_in_time (kein minütliches Polling)
    _unsub_timer = None

    def _get_next_target_datetime(now_dt: datetime) -> datetime | None:
        """Ermittelt den nächsten exakten Schaltzeitpunkt (Cooldown, Preheat, Slot-Wechsel)."""
        _, preheat, cooldown, active_slot, next_slot, _, _ = evaluate_state(hass, config_entry)
        candidates: list[datetime] = []

        def _attach_tz(naive_dt: datetime) -> datetime:
            tz = now_dt.tzinfo
            if tz is None:
                return naive_dt
            localize = getattr(tz, "localize", None)
            if callable(localize):
                return localize(naive_dt)
            if type(tz).__name__ == "timezone":
                try:
                    default_tz = dt_util.get_default_time_zone()
                    if default_tz is not None and type(default_tz).__name__ != "timezone":
                        def_loc = getattr(default_tz, "localize", None)
                        return def_loc(naive_dt) if callable(def_loc) else naive_dt.replace(tzinfo=default_tz)
                except Exception:
                    pass
            return naive_dt.replace(tzinfo=tz)

        next_slot_dt: datetime | None = None
        # 1. Nächster regulärer Slot-Start
        if next_slot and next_slot.get("from") and next_slot.get("date"):
            p_time = parse_time(next_slot.get("from"))
            if p_time:
                try:
                    slot_dt = _attach_tz(
                        datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                            hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0
                        )
                    )
                    next_slot_dt = slot_dt
                    if slot_dt > now_dt:
                        candidates.append(slot_dt)
                except Exception:
                    pass

        # 2. Ende des aktuellen aktiven Slots
        if active_slot and active_slot.get("to") and active_slot.get("date"):
            p_time = parse_time(active_slot.get("to"))
            if p_time:
                try:
                    slot_end_naive = datetime.strptime(active_slot.get("date"), "%Y-%m-%d").replace(
                        hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0
                    )
                    from_time = parse_time(active_slot.get("from"))
                    if from_time and p_time < from_time:
                        slot_end_naive += timedelta(days=1)
                    slot_end_dt = _attach_tz(slot_end_naive)
                    if slot_end_dt > now_dt:
                        candidates.append(slot_end_dt)
                except Exception:
                    pass

        # 3. Vorgezogenes Vorheizen
        if preheat and preheat.get("start_time") and not preheat.get("is_preheating") and next_slot and next_slot.get("date"):
            p_time = parse_time(preheat.get("start_time"))
            if p_time:
                try:
                    preheat_dt = _attach_tz(
                        datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                            hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0
                        )
                    )
                    if next_slot_dt is not None and preheat_dt > next_slot_dt:
                        preheat_dt -= timedelta(days=1)
                    if preheat_dt > now_dt:
                        candidates.append(preheat_dt)
                except Exception:
                    pass

        # 4. Vorgezogene Nachtabsenkung (Cooldown-Start)
        if cooldown and cooldown.get("start_time") and next_slot and next_slot.get("date"):
            c_time = parse_time(cooldown.get("start_time"))
            if c_time:
                try:
                    cooldown_dt = _attach_tz(
                        datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                            hour=c_time.hour, minute=c_time.minute, second=0, microsecond=0
                        )
                    )
                    if next_slot_dt is not None and cooldown_dt > next_slot_dt:
                        cooldown_dt -= timedelta(days=1)
                    if cooldown_dt > now_dt and not cooldown.get("is_cooling_down"):
                        candidates.append(cooldown_dt)
                except Exception:
                    pass

        valid_future = [c for c in candidates if c > now_dt]
        if valid_future:
            return min(valid_future)
        return now_dt + timedelta(hours=1)

    def _reschedule_target_timer():
        """Plant den Timer exakt auf die nächste anstehende Schaltsekunde."""
        nonlocal _unsub_timer
        if _unsub_timer is not None:
            _unsub_timer()
            _unsub_timer = None

        now_dt = dt_util.now()
        target_dt = _get_next_target_datetime(now_dt)
        if target_dt is None:
            return

        _LOGGER.debug(
            "Smart Climate Scheduler [%s]: Nächster Ziel-Schaltzeitpunkt geplant für %s",
            config_entry.entry_id,
            target_dt.isoformat(),
        )

        async def _async_target_time_reached(fired_dt):
            nonlocal _unsub_timer
            _unsub_timer = None
            _LOGGER.debug(
                "Smart Climate Scheduler [%s]: Ziel-Schaltzeitpunkt erreicht (%s)",
                config_entry.entry_id,
                fired_dt.isoformat(),
            )
            invalidate_eval_cache(domain_data)
            await _async_apply_schedule_wrapper()
            await async_check_heating_session()
            _async_update_all_entities(invalidate_cache=False)
            _reschedule_target_timer()

        _unsub_timer = async_track_point_in_time(hass, _async_target_time_reached, target_dt)

    def _cancel_timer():
        nonlocal _unsub_timer
        if _unsub_timer is not None:
            _unsub_timer()
            _unsub_timer = None
        ext_task = domain_data.pop("_ext_temp_sync_task", None)
        if ext_task is not None and hasattr(ext_task, "done") and not ext_task.done():
            ext_task.cancel()

    config_entry.async_on_unload(_cancel_timer)

    async def async_refresh_forecast(event=None):
        if outside_weather:
            try:
                fc = await async_get_hourly_forecast(hass, outside_weather)
                if fc:
                    domain_data["hourly_forecast_cache"] = fc
                    invalidate_eval_cache(domain_data)
            except Exception as e:
                _LOGGER.debug("Fehler beim Abruf der stündlichen Vorhersage: %s", e)

    if outside_weather:
        if not is_hass_starting(hass):
            hass.async_create_task(async_refresh_forecast())
        config_entry.async_on_unload(
            async_track_time_interval(hass, async_refresh_forecast, timedelta(minutes=30))
        )

    ext_sync_enabled, _ = get_sync_external_temp_config(config_entry)

    def _is_relevant_state_event(event: Any) -> bool:
        """Filtert reine Attribut-Rausch-Events (z. B. LQI/Batterie), die keine Heizlogik beeinflussen."""
        if event is None:
            return True
        data = getattr(event, "data", None)
        if not isinstance(data, dict):
            return True
        old_state = data.get("old_state")
        new_state = data.get("new_state")
        if old_state is None or new_state is None:
            return True

        ent_id = str(data.get("entity_id") or "")
        old_val = getattr(old_state, "state", None)
        new_val = getattr(new_state, "state", None)

        if ent_id in climate_entities:
            if old_val != new_val:
                return True
            old_attrs = getattr(old_state, "attributes", None) or {}
            new_attrs = getattr(new_state, "attributes", None) or {}
            if old_attrs.get("hvac_action") != new_attrs.get("hvac_action"):
                return True
            old_t = _safe_float(old_attrs.get("temperature"), None, allow_zero_or_negative=True) if old_attrs.get("temperature") is not None else None
            new_t = _safe_float(new_attrs.get("temperature"), None, allow_zero_or_negative=True) if new_attrs.get("temperature") is not None else None
            if old_t != new_t:
                if old_t is None or new_t is None or abs(old_t - new_t) >= 0.05:
                    return True
            if not room_temp_sensor or ext_sync_enabled:
                old_ct = _safe_float(old_attrs.get("current_temperature"), None, allow_zero_or_negative=True) if old_attrs.get("current_temperature") is not None else None
                new_ct = _safe_float(new_attrs.get("current_temperature"), None, allow_zero_or_negative=True) if new_attrs.get("current_temperature") is not None else None
                if old_ct != new_ct:
                    if old_ct is None or new_ct is None:
                        return True
                    if round_temp_half_up(old_ct) != round_temp_half_up(new_ct):
                        return True
                    if not room_temp_sensor and abs(old_ct - new_ct) >= 0.05:
                        return True
            return False

        if outside_weather and ent_id == outside_weather:
            if old_val != new_val:
                return True
            old_attrs = getattr(old_state, "attributes", None) or {}
            new_attrs = getattr(new_state, "attributes", None) or {}
            return old_attrs.get("temperature") != new_attrs.get("temperature")

        if ent_id in tracked_zones:
            if old_val != new_val:
                return True
            old_attrs = getattr(old_state, "attributes", None) or {}
            new_attrs = getattr(new_state, "attributes", None) or {}
            return old_attrs.get("persons") != new_attrs.get("persons")

        if ent_id.startswith("person."):
            if old_val != new_val:
                return True
            debug_enabled = bool(
                config_entry.options.get(
                    CONF_ENABLE_DEBUG_SENSOR,
                    config_entry.data.get(CONF_ENABLE_DEBUG_SENSOR, DEFAULT_ENABLE_DEBUG_SENSOR),
                )
            )
            if not debug_enabled:
                near_dist = _safe_float(
                    config_entry.options.get(CONF_NEAR_DISTANCE, config_entry.data.get(CONF_NEAR_DISTANCE)),
                    DEFAULT_NEAR_DISTANCE,
                    allow_zero_or_negative=True,
                )
                if near_dist is None or near_dist <= 0.0:
                    return False
                states_mgr = getattr(hass, "states", None)
                home_st = states_mgr.get(zone_home_entity) if (states_mgr and zone_home_entity) else None
                if home_st is not None and getattr(home_st, "state", None) is not None:
                    try:
                        if int(home_st.state) > 0:
                            return False
                    except (ValueError, TypeError):
                        pass
            old_attrs = getattr(old_state, "attributes", None) or {}
            new_attrs = getattr(new_state, "attributes", None) or {}
            for coord_key in ("latitude", "longitude"):
                old_c = _safe_float(old_attrs.get(coord_key), None, allow_zero_or_negative=True) if old_attrs.get(coord_key) is not None else None
                new_c = _safe_float(new_attrs.get(coord_key), None, allow_zero_or_negative=True) if new_attrs.get(coord_key) is not None else None
                if (old_c is None) != (new_c is None):
                    return True
                if old_c is not None and new_c is not None and abs(old_c - new_c) >= 1e-4:
                    return True
            return False

        return old_val != new_val

    async def _async_flush_coalesced_events() -> None:
        weather_pending, pending_ev = _consume_coalesced_burst()
        invalidate_eval_cache(domain_data)
        if weather_pending and outside_weather:
            await async_refresh_forecast(pending_ev)
        await _async_apply_schedule_wrapper(pending_ev)
        await async_check_heating_session(pending_ev)
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)
        _reschedule_target_timer()

    # Listener für Climate- und Sensor-Änderungen (mit 2s-Coalescing für Sensor-/Wetter-/TRV-Bursts)
    async def async_climate_changed(event):
        if not _is_relevant_state_event(event):
            return

        ev_data = getattr(event, "data", None) if event is not None else None
        ent_id = str(ev_data.get("entity_id") or "").strip() if isinstance(ev_data, dict) else ""
        is_immediate_event = (
            event is None
            or not ent_id
            or ent_id in window_sensors
            or ent_id in tracked_zones
            or ent_id in tracked_persons
            or ent_id.startswith("person.")
        )

        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if not is_immediate_event and can_schedule_background_task(hass) and callable(call_later):
            c_state = domain_data.setdefault("_event_coalescing", {})
            prev_handle = c_state.pop("timer_handle", None)
            if prev_handle is not None:
                if callable(prev_handle):
                    try:
                        prev_handle()
                    except Exception:
                        pass
                elif hasattr(prev_handle, "cancel"):
                    try:
                        prev_handle.cancel()
                    except Exception:
                        pass

            if outside_weather and ent_id == outside_weather:
                c_state["pending_weather_refresh"] = True
            if "pending_event" not in c_state:
                c_state["pending_event"] = event
            elif ent_id not in climate_entities:
                c_state["pending_event"] = event

            now_m = time_mod.monotonic()
            burst_start = c_state.get("burst_started_at")
            if burst_start is None:
                burst_start = now_m
                c_state["burst_started_at"] = burst_start
            remaining_cap = max(0.0, EVENT_COALESCING_MAX_WAIT_SECONDS - (now_m - float(burst_start)))
            delay_sec = min(EVENT_COALESCING_SECONDS, remaining_cap)
            if delay_sec <= 0.0:
                await _async_flush_coalesced_events()
                return

            @ha_callback
            def _on_coalesce_timer() -> None:
                cur_state = domain_data.get("_event_coalescing")
                if isinstance(cur_state, dict):
                    cur_state["timer_handle"] = None
                if hasattr(hass, "async_create_task"):
                    hass.async_create_task(_async_flush_coalesced_events())

            c_state["timer_handle"] = call_later(delay_sec, _on_coalesce_timer)
            return

        weather_pending, _ = _consume_coalesced_burst()
        invalidate_eval_cache(domain_data)
        if outside_weather and (weather_pending or ent_id == outside_weather):
            await async_refresh_forecast(event)
        await _async_apply_schedule_wrapper(event)
        await async_check_heating_session(event)
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)
        _reschedule_target_timer()

    tracked_entities: list[str] = list(climate_entities)
    if room_temp_sensor and room_temp_sensor not in tracked_entities:
        tracked_entities.append(room_temp_sensor)
    for ws_id in window_sensors:
        if ws_id and ws_id not in tracked_entities:
            tracked_entities.append(ws_id)
    if heating_active_sensor and heating_active_sensor not in tracked_entities:
        tracked_entities.append(heating_active_sensor)
    if outside_sensor and outside_sensor not in tracked_entities:
        tracked_entities.append(outside_sensor)
    if outside_weather and outside_weather not in tracked_entities:
        tracked_entities.append(outside_weather)

    tracked_zones: set[str] = set()
    for z_ent in (zone_home_entity, zone_away_near_entity):
        if z_ent:
            tracked_zones.add(z_ent)
            if z_ent not in tracked_entities:
                tracked_entities.append(z_ent)

    def _collect_person_entity_ids() -> list[str]:
        states_mgr = getattr(hass, "states", None)
        if not states_mgr or not hasattr(states_mgr, "async_all"):
            return []
        try:
            all_persons = states_mgr.async_all("person")
            if isinstance(all_persons, (list, tuple, set)):
                return [
                    str(st.entity_id).strip()
                    for st in all_persons
                    if getattr(st, "entity_id", None)
                ]
        except Exception:
            pass
        return []

    tracked_persons: set[str] = set()
    for p_ent in _collect_person_entity_ids():
        tracked_persons.add(p_ent)
        if p_ent not in tracked_entities:
            tracked_entities.append(p_ent)

    def _ensure_presence_listeners() -> None:
        missing_persons = [
            p_ent
            for p_ent in _collect_person_entity_ids()
            if p_ent and p_ent not in tracked_persons and p_ent not in tracked_entities
        ]
        if missing_persons:
            tracked_persons.update(missing_persons)
            config_entry.async_on_unload(
                async_track_state_change_event(hass, missing_persons, async_climate_changed)
            )

    tracked_ext_numbers: set[str] = set()
    if ext_sync_enabled:
        for t in resolve_external_temp_number_targets(hass, config_entry, climate_entities):
            num_id = t["number_entity"]
            if num_id and num_id not in tracked_entities:
                tracked_entities.append(num_id)
            if num_id:
                tracked_ext_numbers.add(num_id)

    def _ensure_ext_temp_number_listeners() -> None:
        if not ext_sync_enabled:
            return
        missing_nums = [
            t["number_entity"]
            for t in resolve_external_temp_number_targets(hass, config_entry, climate_entities)
            if t["number_entity"] and t["number_entity"] not in tracked_ext_numbers and t["number_entity"] not in tracked_entities
        ]
        if missing_nums:
            tracked_ext_numbers.update(missing_nums)
            config_entry.async_on_unload(
                async_track_state_change_event(hass, missing_nums, async_climate_changed)
            )

    config_entry.async_on_unload(
        async_track_state_change_event(hass, tracked_entities, async_climate_changed)
    )

    async def _async_schedule_changed(event):
        invalidate_eval_cache(domain_data)
        await _async_apply_schedule_wrapper(event)
        _async_update_all_entities(invalidate_cache=False)
        _reschedule_target_timer()

    if schedule_entity:
        config_entry.async_on_unload(
            async_track_state_change_event(hass, [schedule_entity], _async_schedule_changed)
        )

    domain_data["async_apply_schedule"] = _async_apply_schedule_wrapper
    domain_data["check_heating_session"] = async_check_heating_session
    domain_data["reschedule_target_timer"] = _reschedule_target_timer
    domain_data["update_all_entities"] = _async_update_all_entities

    # Sofort-Abgleich unmittelbar nach vollständigem Home-Assistant-Start (EVENT_HOMEASSISTANT_STARTED)
    async def _async_on_ha_started():
        invalidate_eval_cache(domain_data)
        invalidate_external_temp_targets_cache(domain_data)
        _ensure_presence_listeners()
        _ensure_ext_temp_number_listeners()
        if outside_weather:
            await async_refresh_forecast()
        await _async_apply_schedule_wrapper()
        await async_check_heating_session()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)
        _reschedule_target_timer()

    # Nach Ablauf der 90s-Start-Karenzzeit ggf. noch ausstehende Warnungen / Schaltvorgänge prüfen
    async def _async_post_startup_check():
        invalidate_eval_cache(domain_data)
        invalidate_external_temp_targets_cache(domain_data)
        _ensure_presence_listeners()
        _ensure_ext_temp_number_listeners()
        await _async_apply_schedule_wrapper()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)
        _reschedule_target_timer()

    if is_hass_starting(hass):
        register_startup_grace_callback(
            hass,
            config_entry.entry_id,
            _async_post_startup_check,
            on_started_callback=_async_on_ha_started,
        )
    else:
        register_startup_grace_callback(hass, config_entry.entry_id, _async_post_startup_check)
        if can_schedule_background_task(hass):
            hass.async_create_task(_async_on_ha_started())
        elif ext_sync_enabled and hasattr(hass, "async_create_task"):
            hass.async_create_task(_async_ext_temp_timer_fired())

    config_entry.async_on_unload(
        lambda: unregister_startup_grace_callback(hass, config_entry.entry_id)
    )

    # Minütliche Überwachung des Anomalie- & Hardware-Wächters (erkennt Zeitüberschreitungen ohne neue Events)
    async def _async_anomaly_tick(now_dt=None):
        prev_snap = domain_data.get("anomaly_state", {}).get("snapshot") or {}
        prev_key = (
            bool(prev_snap.get("active", False)),
            prev_snap.get("primary_type"),
            tuple(prev_snap.get("anomalies", [])),
            bool(prev_snap.get("burner_active", False)),
            bool(prev_snap.get("thermostat_heating", False)),
            bool(prev_snap.get("window_open", False)),
            tuple(prev_snap.get("unavailable_entities", [])),
        )
        prev_unavail = prev_snap.get("unavailable_minutes", 0.0)
        new_snap = evaluate_and_update_anomaly(hass, config_entry, domain_data)
        new_key = (
            bool(new_snap.get("active", False)),
            new_snap.get("primary_type"),
            tuple(new_snap.get("anomalies", [])),
            bool(new_snap.get("burner_active", False)),
            bool(new_snap.get("thermostat_heating", False)),
            bool(new_snap.get("window_open", False)),
            tuple(new_snap.get("unavailable_entities", [])),
        )
        new_unavail = new_snap.get("unavailable_minutes", 0.0)
        anomaly_ent = domain_data.get("anomaly_binary_sensor")

        if new_key != prev_key:
            domain_data["_anomaly_unchanged_ticks"] = 0
            if anomaly_ent is not None:
                async_write_ha_state_if_enabled(anomaly_ent)
            async_write_ha_state_if_enabled(debug_sensor)
            evaluate_and_fire_device_triggers(
                hass, config_entry, domain_data, anomaly_only=True
            )
        elif new_snap.get("active"):
            ticks = int(domain_data.get("_anomaly_unchanged_ticks", 0) or 0) + 1
            if ticks >= ANOMALY_ACTIVE_WRITE_INTERVAL_TICKS:
                domain_data["_anomaly_unchanged_ticks"] = 0
                if anomaly_ent is not None:
                    async_write_ha_state_if_enabled(anomaly_ent)
                async_write_ha_state_if_enabled(debug_sensor)
            else:
                domain_data["_anomaly_unchanged_ticks"] = ticks
        else:
            domain_data["_anomaly_unchanged_ticks"] = 0
            if new_unavail != prev_unavail:
                async_write_ha_state_if_enabled(debug_sensor)

        if heating_active_sensor:
            await _async_update_burner_cycle_stats(now_dt if isinstance(now_dt, datetime) else None)

        # Pausierte Vorheiz-Session (>= 15 Min idle oder fehlendes Idle-Event) zeitnah abschließen
        active_sess = domain_data.get("active_session")
        if isinstance(active_sess, dict):
            off_since = active_sess.get("burner_off_since")
            if off_since is not None:
                check_dt = now_dt if isinstance(now_dt, datetime) else dt_util.now()
                try:
                    if (check_dt - off_since).total_seconds() >= 900:
                        await async_check_heating_session()
                except Exception:
                    pass
            elif not _is_burner_active():
                try:
                    await async_check_heating_session()
                except Exception:
                    pass

        # Sicherheitsnetz: verpasste Fenster-Events oder abgelaufene/verlorene Entprell-Timer spätestens im Minutentakt nachziehen
        if window_sensors:
            raw_win_open, _, win_unavail, _ = get_window_sensors_status(hass, config_entry)
            if not win_unavail:
                w_st = domain_data.get("window_state")
                needs_window_sync = False
                if not isinstance(w_st, dict) or not w_st.get("initialized"):
                    if raw_win_open:
                        needs_window_sync = True
                else:
                    if bool(w_st.get("raw_open", False)) != bool(raw_win_open):
                        needs_window_sync = True
                    elif w_st.get("pending_action") in ("pause", "resume"):
                        p_mono = w_st.get("pending_until_mono")
                        if w_st.get("timer_handle") is None or (
                            p_mono is not None and time_mod.monotonic() + 0.05 >= float(p_mono)
                        ):
                            needs_window_sync = True
                if needs_window_sync:
                    invalidate_eval_cache(domain_data)
                    await _async_apply_schedule_wrapper()
                    evaluate_and_update_anomaly(hass, config_entry, domain_data)
                    _async_update_all_entities(invalidate_cache=False)

        # Zeitbasierte EMA-Raumtemperatur im Minutentakt weiterführen, falls noch nicht konvergiert
        if get_room_temp_ema_minutes(config_entry) > 0:
            prev_ema_state = domain_data.get("_room_temp_ema_state")
            prev_ema_val = (
                prev_ema_state.get("value")
                if isinstance(prev_ema_state, dict)
                else None
            )
            temp_info = resolve_room_temperatures(
                hass,
                config_entry,
                domain_data,
                climate_entities=climate_entities,
                now_mono=time_mod.monotonic(),
                advance_ema=True,
            )
            new_ema_val = temp_info.get("effective_temp")
            if temp_info.get("ema_active") and new_ema_val is not None:
                if prev_ema_val is None or round_temp_half_up(float(prev_ema_val)) != round_temp_half_up(float(new_ema_val)):
                    invalidate_eval_cache(domain_data)
                    await _async_apply_schedule_wrapper()
                    evaluate_and_update_anomaly(hass, config_entry, domain_data)
                    _async_update_all_entities(invalidate_cache=False)

    domain_data["anomaly_tick"] = _async_anomaly_tick
    config_entry.async_on_unload(
        async_track_time_interval(hass, _async_anomaly_tick, timedelta(minutes=1))
    )
    evaluate_and_update_anomaly(hass, config_entry, domain_data)

    # Initialen Ziel-Timer scharfschalten
    _reschedule_target_timer()


