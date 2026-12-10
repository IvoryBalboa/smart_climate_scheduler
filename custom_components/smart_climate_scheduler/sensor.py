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
from .coupled_preheat import (
    COUPLED_PIGGYBACK_BURNER_GRACE_SECONDS,
    async_notify_coupled_group_peers,
    publish_room_group_profile,
)
from .debug import SmartClimateSchedulerDebugSensor
from .evaluation import evaluate_state, invalidate_eval_cache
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
    calculate_overall_average,
    can_schedule_background_task,
    clear_event_coalescing_timer,
    clear_kickstart_timer,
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
    get_room_temp_sensor,
    get_sync_external_temp_config,
    get_target_hvac_mode,
    get_trv_kickstart_profile,
    get_window_delays,
    get_window_sensors,
    invalidate_external_temp_targets_cache,
    is_hass_starting,
    is_in_startup_grace,
    normalize_kickstart_trv_profiles,
    normalize_matrix,
    parse_time,
    register_entry_entities,
    register_startup_grace_callback,
    reset_opportunistic_kickstart,
    resolve_entry_entity_id,
    resolve_external_temp_number_targets,
    round_temp_half_up,
    safe_float as _safe_float,
    unregister_startup_grace_callback,
    write_entity_state_if_changed,
)
from .const import (
    CONF_CLIMATE_ENTITY,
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
    CONF_KICKSTART_BOOST,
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
    DEFAULT_KICKSTART_BOOST,
    DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
    DOMAIN,
    EVENT_COALESCING_MAX_WAIT_SECONDS,
    EVENT_COALESCING_SECONDS,
    KICKSTART_DOWNWARD_PROBE_CYCLES,
    KICKSTART_ESCALATION_SECONDS,
    KICKSTART_HOLD_OBSERVE_SECONDS,
    KICKSTART_MAX_BOOST,
    KICKSTART_SETTLE_SECONDS,
    KICKSTART_STEP_INCREMENT,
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
    serialize_preheat_state,
)

_LOGGER = logging.getLogger(__name__)
ANOMALY_ACTIVE_WRITE_INTERVAL_TICKS = 5


def _resolve_storage_save_fn(storage_obj: Any, *, prefer_delayed: bool) -> Any:
    """Wählt für Zwischenstände verzögertes Speichern (falls verfügbar), sonst direktes async_save_data."""
    if not storage_obj:
        return None
    if prefer_delayed:
        delay_fn = getattr(storage_obj, "async_delay_save_data", None)
        if callable(delay_fn) and (
            not hasattr(delay_fn, "assert_called")
            or "async_delay_save_data" in getattr(storage_obj, "__dict__", {})
        ):
            return delay_fn
    save_fn = getattr(storage_obj, "async_save_data", None)
    return save_fn if callable(save_fn) else None


def _check_heating_active_sensor_status(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any],
    heating_active_sensor: str | None,
) -> None:
    """Prüft den konfigurierten Brenner-/Heizungs-Sensor und loggt Startup-Karenz-gerecht."""
    if not heating_active_sensor or not hass:
        return
    entry_name = getattr(config_entry, "title", None) or getattr(config_entry, "entry_id", "")
    in_grace = is_in_startup_grace(hass)
    states_mgr = getattr(hass, "states", None)
    st = states_mgr.get(heating_active_sensor) if states_mgr else None
    if not st:
        if in_grace:
            if domain_data.get("_last_burner_debug_missing") != heating_active_sensor:
                domain_data["_last_burner_debug_missing"] = heating_active_sensor
                _LOGGER.debug(
                    "Smart Climate Scheduler [%s]: Heizungs-Sensor '%s' während Start-Karenzzeit noch nicht vorhanden",
                    entry_name,
                    heating_active_sensor,
                )
        else:
            domain_data.pop("_last_burner_debug_missing", None)
            if domain_data.get("_last_burner_missing") != heating_active_sensor:
                domain_data["_last_burner_missing"] = heating_active_sensor
                _LOGGER.warning(
                    "Smart Climate Scheduler [%s]: Konfigurierter Heizungs-Sensor '%s' existiert nicht in Home Assistant",
                    entry_name,
                    heating_active_sensor,
                )
    elif st.state in ("unavailable", "unknown"):
        if in_grace:
            if domain_data.get("_last_burner_debug_state") != st.state:
                domain_data["_last_burner_debug_state"] = st.state
                _LOGGER.debug(
                    "Smart Climate Scheduler [%s]: Heizungs-Sensor '%s' während Start-Karenzzeit noch nicht verfügbar (Status: '%s')",
                    entry_name,
                    heating_active_sensor,
                    st.state,
                )
        else:
            domain_data.pop("_last_burner_debug_state", None)
            if domain_data.get("_last_burner_state") != st.state:
                domain_data["_last_burner_state"] = st.state
                _LOGGER.warning(
                    "Smart Climate Scheduler [%s]: Heizungs-Sensor '%s' ist nicht verfügbar (Status: '%s')",
                    entry_name,
                    heating_active_sensor,
                    st.state,
                )
    else:
        domain_data.pop("_last_burner_state", None)
        domain_data.pop("_last_burner_missing", None)
        domain_data.pop("_last_burner_debug_state", None)
        domain_data.pop("_last_burner_debug_missing", None)


def _get_ext_temp_sync_lock(domain_data: dict[str, Any]) -> asyncio.Lock:
    """Liefert ein entkoppeltes Pro-Raum asyncio.Lock exklusiv für den externen Temperatur-Sync."""
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None
    entry = domain_data.get("_ext_temp_sync_lock_entry")
    if isinstance(entry, tuple) and len(entry) == 2:
        saved_loop, lock_obj = entry
        if saved_loop is cur_loop and isinstance(lock_obj, asyncio.Lock):
            return lock_obj
    lock_obj = asyncio.Lock()
    domain_data["_ext_temp_sync_lock_entry"] = (cur_loop, lock_obj)
    return lock_obj


async def async_sync_external_temperature_to_trvs(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any] | None = None,
    *,
    schedule_ext_temp_fn: Any = None,
) -> None:
    """Synchronisiert den externen Raumsensor auf 0,1 °C genau (inkl. 45-Min-Heartbeat) parallel an TRV-Number-Entitäten."""
    if not hass or not config_entry:
        return
    if domain_data is None:
        domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    if is_hass_starting(hass):
        return

    sync_lock = _get_ext_temp_sync_lock(domain_data)
    async with sync_lock:
        enabled, _ = get_sync_external_temp_config(config_entry)
        if not enabled:
            clear_trv_ext_temp_timer(domain_data)
            return

        room_temp_sensor = get_room_temp_sensor(config_entry)
        if not room_temp_sensor:
            clear_trv_ext_temp_timer(domain_data)
            return

        states_mgr = getattr(hass, "states", None)
        sensor_st = states_mgr.get(room_temp_sensor) if states_mgr else None
        raw_sensor = getattr(sensor_st, "state", None) if sensor_st else None
        if not sensor_st or str(raw_sensor or "").strip().lower() in ("unavailable", "unknown", "none", ""):
            clear_trv_ext_temp_timer(domain_data)
            return

        try:
            room_temp_val = float(raw_sensor)
        except (ValueError, TypeError):
            return
        if math.isnan(room_temp_val) or math.isinf(room_temp_val):
            return
        if room_temp_val < TRV_EXTERNAL_TEMP_MIN_VALUE or room_temp_val > TRV_EXTERNAL_TEMP_MAX_VALUE:
            return

        climate_entities = get_climate_entities(config_entry)
        if not climate_entities:
            legacy_single = (
                config_entry.options.get(CONF_CLIMATE_ENTITY)
                or config_entry.data.get(CONF_CLIMATE_ENTITY, "")
            )
            if isinstance(legacy_single, str) and legacy_single.strip():
                climate_entities = [legacy_single.strip()]

        targets = resolve_external_temp_number_targets(hass, config_entry, climate_entities)
        if not targets:
            clear_trv_ext_temp_timer(domain_data)
            return

        entry_name = getattr(config_entry, "title", None) or config_entry.entry_id
        now_mono = time_mod.monotonic()
        now_dt = dt_util.utcnow()
        if len(targets) > 1:
            await asyncio.gather(
                *(
                    async_dispatch_trv_external_temperature(
                        hass,
                        entry_name,
                        domain_data,
                        target["lock_id"],
                        target["number_entity"],
                        room_temp_val,
                        climate_id=target.get("climate_entity"),
                        now_mono=now_mono,
                        now_dt=now_dt,
                        logger=_LOGGER,
                    )
                    for target in targets
                ),
                return_exceptions=True,
            )
        else:
            target = targets[0]
            await async_dispatch_trv_external_temperature(
                hass,
                entry_name,
                domain_data,
                target["lock_id"],
                target["number_entity"],
                room_temp_val,
                climate_id=target.get("climate_entity"),
                now_mono=now_mono,
                now_dt=now_dt,
                logger=_LOGGER,
            )

        delay_sec = get_next_ext_temp_wakeup_delay(
            domain_data,
            [t["number_entity"] for t in targets],
            now_mono=now_mono,
        )
        if delay_sec is not None and callable(schedule_ext_temp_fn):
            schedule_ext_temp_fn(max(1.0, delay_sec))
        else:
            clear_trv_ext_temp_timer(domain_data)


def _can_skip_ext_temp_sync_task(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any],
    *,
    schedule_ext_temp_fn: Any = None,
) -> bool:
    """Vorab-Filter: Vermeidet unnötige Hintergrund-Tasks wenn Temperatur, Ziel & Heartbeat unverändert sind."""
    if is_hass_starting(hass):
        return True

    room_temp_sensor = get_room_temp_sensor(config_entry)
    if not room_temp_sensor:
        clear_trv_ext_temp_timer(domain_data)
        return True

    states_mgr = getattr(hass, "states", None)
    sensor_st = states_mgr.get(room_temp_sensor) if states_mgr else None
    raw_sensor = getattr(sensor_st, "state", None) if sensor_st else None
    if not sensor_st or str(raw_sensor or "").strip().lower() in ("unavailable", "unknown", "none", ""):
        clear_trv_ext_temp_timer(domain_data)
        return True

    try:
        room_temp_val = float(raw_sensor)
    except (ValueError, TypeError):
        return True
    if math.isnan(room_temp_val) or math.isinf(room_temp_val):
        return True
    if room_temp_val < TRV_EXTERNAL_TEMP_MIN_VALUE or room_temp_val > TRV_EXTERNAL_TEMP_MAX_VALUE:
        return True

    climate_entities = get_climate_entities(config_entry)
    if not climate_entities:
        legacy_single = (
            config_entry.options.get(CONF_CLIMATE_ENTITY)
            or config_entry.data.get(CONF_CLIMATE_ENTITY, "")
        )
        if isinstance(legacy_single, str) and legacy_single.strip():
            climate_entities = [legacy_single.strip()]

    targets = resolve_external_temp_number_targets(hass, config_entry, climate_entities)
    if not targets:
        clear_trv_ext_temp_timer(domain_data)
        return True

    dispatch_store = domain_data.get("_trv_ext_temp_dispatch")
    if not isinstance(dispatch_store, dict) or not dispatch_store:
        return False

    now_mono = time_mod.monotonic()
    raw_round = round_temp_half_up(room_temp_val)

    for target in targets:
        nid = target["number_entity"]
        st = dispatch_store.get(nid)
        if not isinstance(st, dict) or not st.get("last_seen_available", True):
            return False
        if (
            st.get("awaiting_confirm")
            or int(st.get("retry_count", 0) or 0) > 0
            or st.get("max_retries_reached")
            or st.get("next_retry_at") is not None
        ):
            return False

        last_success_ts = st.get("last_success_ts")
        if last_success_ts is None or (now_mono - float(last_success_ts)) >= float(TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS):
            return False

        num_state = states_mgr.get(nid) if states_mgr else None
        raw_num_st = str(getattr(num_state, "state", "") or "").strip().lower() if num_state else ""
        if not num_state or raw_num_st in ("unavailable", "unknown", "none", ""):
            return False

        cid = target.get("climate_entity")
        climate_state = states_mgr.get(cid) if (states_mgr and cid) else None
        if cid is not None:
            raw_clim_st = str(getattr(climate_state, "state", "") or "").strip().lower() if climate_state else ""
            if not climate_state or raw_clim_st in ("unavailable", "unknown", "none", ""):
                return False

        desired_val = raw_round
        num_attrs = getattr(num_state, "attributes", None) or {}
        try:
            if num_attrs.get("min") is not None:
                f_min = float(num_attrs["min"])
                if not math.isnan(f_min) and not math.isinf(f_min):
                    desired_val = max(f_min, desired_val)
        except (ValueError, TypeError):
            pass
        try:
            if num_attrs.get("max") is not None:
                f_max = float(num_attrs["max"])
                if not math.isnan(f_max) and not math.isinf(f_max):
                    desired_val = min(f_max, desired_val)
        except (ValueError, TypeError):
            pass
        desired_round = round_temp_half_up(desired_val)

        prev_target = st.get("target_temp")
        if prev_target is None or abs(float(prev_target) - desired_round) >= 0.05:
            return False

        raw_cur = (
            (getattr(climate_state, "attributes", None) or {}).get("current_temperature")
            if cid is not None
            else getattr(num_state, "state", None)
        )
        if raw_cur is None:
            return False
        try:
            f_cur = float(raw_cur)
            if math.isnan(f_cur) or math.isinf(f_cur):
                return False
            cur_round = round_temp_half_up(f_cur)
        except (ValueError, TypeError):
            return False
        if cur_round != desired_round:
            confirmed_t = st.get("confirmed_target_temp")
            raw_num_val = getattr(num_state, "state", None) if cid is not None else raw_cur
            num_round = None
            if raw_num_val is not None:
                try:
                    f_num = float(raw_num_val)
                    if not math.isnan(f_num) and not math.isinf(f_num):
                        num_round = round_temp_half_up(f_num)
                except (ValueError, TypeError):
                    num_round = None
            soft_confirmed = (
                cid is not None
                and confirmed_t is not None
                and abs(float(confirmed_t) - desired_round) < 0.05
                and num_round is not None
                and num_round == desired_round
                and abs(cur_round - desired_round) <= 0.1 + 1e-6
            )
            if not soft_confirmed:
                return False

    if domain_data.get("_trv_ext_temp_timer_handle") is None and callable(schedule_ext_temp_fn):
        delay_sec = get_next_ext_temp_wakeup_delay(
            domain_data,
            [t["number_entity"] for t in targets],
            now_mono=now_mono,
        )
        if delay_sec is not None:
            schedule_ext_temp_fn(max(1.0, delay_sec))

    return True


def _schedule_decoupled_ext_temp_sync(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any],
    *,
    schedule_ext_temp_fn: Any = None,
) -> None:
    """Startet den externen Temperatur-Sync entkoppelt im Hintergrund ohne das Raum-Lock zu blockieren."""
    enabled, _ = get_sync_external_temp_config(config_entry)
    if not enabled:
        clear_trv_ext_temp_timer(domain_data)
        return

    if _can_skip_ext_temp_sync_task(
        hass,
        config_entry,
        domain_data,
        schedule_ext_temp_fn=schedule_ext_temp_fn,
    ):
        return

    if domain_data.get("_ext_temp_sync_running"):
        domain_data["_ext_temp_sync_pending"] = True
        return

    domain_data["_ext_temp_sync_running"] = True

    async def _run_decoupled_ext_temp_sync() -> None:
        try:
            while True:
                domain_data["_ext_temp_sync_pending"] = False
                await async_sync_external_temperature_to_trvs(
                    hass,
                    config_entry,
                    domain_data,
                    schedule_ext_temp_fn=schedule_ext_temp_fn,
                )
                if not domain_data.get("_ext_temp_sync_pending"):
                    break
        except asyncio.CancelledError:
            raise
        except Exception as err:
            _LOGGER.debug(
                "Fehler bei entkoppeltem externem Temperatur-Sync [%s]: %s",
                config_entry.entry_id,
                err,
            )
        finally:
            domain_data["_ext_temp_sync_running"] = False
            domain_data.pop("_ext_temp_sync_pending", None)
            domain_data.pop("_ext_temp_sync_task", None)

    domain_data["_ext_temp_sync_task"] = hass.async_create_task(_run_decoupled_ext_temp_sync())


async def async_apply_schedule_to_climate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any] | None = None,
    event: Any = None,
    *,
    schedule_window_fn: Any = None,
    schedule_kickstart_fn: Any = None,
    schedule_retry_fn: Any = None,
    schedule_ext_temp_fn: Any = None,
) -> None:
    """Universelle Direkttemperatur-Steuerung, Gruppensteuerung, Fenster-Entprellung, Hysterese & Kickstarter."""
    if not hass or not config_entry:
        return
    if domain_data is None:
        domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})

    entry_name = getattr(config_entry, "title", None) or config_entry.entry_id
    if is_hass_starting(hass):
        if not domain_data.get("_startup_apply_deferred_logged"):
            domain_data["_startup_apply_deferred_logged"] = True
            _LOGGER.debug(
                "Smart Climate Scheduler [%s]: Erste aktive Thermostat-Schaltung wartet auf Abschluss des Home-Assistant-Starts",
                entry_name,
            )
        return
    domain_data.pop("_startup_apply_deferred_logged", None)

    try:
        await _async_apply_schedule_climate_actions(
            hass,
            config_entry,
            domain_data,
            event=event,
            entry_name=entry_name,
            schedule_window_fn=schedule_window_fn,
            schedule_kickstart_fn=schedule_kickstart_fn,
            schedule_retry_fn=schedule_retry_fn,
        )
    finally:
        if can_schedule_background_task(hass):
            _schedule_decoupled_ext_temp_sync(
                hass,
                config_entry,
                domain_data,
                schedule_ext_temp_fn=schedule_ext_temp_fn,
            )
        else:
            await async_sync_external_temperature_to_trvs(
                hass,
                config_entry,
                domain_data,
                schedule_ext_temp_fn=schedule_ext_temp_fn,
            )


async def _async_apply_schedule_climate_actions(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any],
    *,
    event: Any = None,
    entry_name: str = "",
    schedule_window_fn: Any = None,
    schedule_kickstart_fn: Any = None,
    schedule_retry_fn: Any = None,
) -> None:
    """Führt Thermostat-Modus-, Sollwert-, Fenster- und Kickstarter-Steuerung aus."""
    is_auto = bool(domain_data.get("automation_enabled", False))
    is_manual_heat = (
        not is_auto
        and str(domain_data.get("climate_mode") or "").strip().lower() == "heat"
    )

    if not is_auto and not is_manual_heat:
        domain_data["_two_point_heating_cycle"] = False
        reset_opportunistic_kickstart(domain_data, reset_done=True, clear_target=True)
        clear_window_debounce_timer(domain_data)
        return

    heating_active_sensor = (
        config_entry.options.get(CONF_HEATING_ACTIVE_SENSOR)
        or config_entry.data.get(CONF_HEATING_ACTIVE_SENSOR)
    )
    _check_heating_active_sensor_status(hass, config_entry, domain_data, heating_active_sensor)

    climate_entities = get_climate_entities(config_entry)
    if not climate_entities:
        legacy_single = (
            config_entry.options.get(CONF_CLIMATE_ENTITY)
            or config_entry.data.get(CONF_CLIMATE_ENTITY, "")
        )
        if isinstance(legacy_single, str) and legacy_single.strip():
            climate_entities = [legacy_single.strip()]

    available_devices: list[tuple[str, Any]] = []
    unavailable_now: dict[str, str] = {}
    for cl_id in climate_entities:
        st_obj = hass.states.get(cl_id)
        if not st_obj or st_obj.state in ("unavailable", "unknown", "None", None):
            unavailable_now[cl_id] = str(st_obj.state) if st_obj else "nicht gefunden"
            mark_trv_availability(domain_data, cl_id, available=False)
        else:
            mark_trv_availability(domain_data, cl_id, available=True)
            available_devices.append((cl_id, st_obj))

    prev_warn_map = domain_data.setdefault("_last_unavail_warn_map", {})
    prev_debug_map = domain_data.setdefault("_last_unavail_debug_map", {})
    for cl_id in list(prev_warn_map.keys()):
        if cl_id not in unavailable_now:
            prev_warn_map.pop(cl_id, None)
    for cl_id in list(prev_debug_map.keys()):
        if cl_id not in unavailable_now:
            prev_debug_map.pop(cl_id, None)

    in_grace = is_in_startup_grace(hass)
    for cl_id, cur_state in unavailable_now.items():
        if in_grace:
            if prev_debug_map.get(cl_id) != cur_state:
                prev_debug_map[cl_id] = cur_state
                _LOGGER.debug(
                    "Smart Climate Scheduler [%s]: Thermostat '%s' während Start-Karenzzeit noch nicht verfügbar (Status: '%s')",
                    entry_name,
                    cl_id,
                    cur_state,
                )
        else:
            prev_debug_map.pop(cl_id, None)
            if prev_warn_map.get(cl_id) != cur_state:
                prev_warn_map[cl_id] = cur_state
                _LOGGER.warning(
                    "Smart Climate Scheduler [%s]: Thermostat '%s' ist nicht verfügbar (Status: '%s')",
                    entry_name,
                    cl_id,
                    cur_state,
                )

    if not available_devices:
        domain_data["_last_state_snap"] = None
        clear_trv_retry_timer(domain_data)
        return

    raw_win_open, _ = get_raw_window_open(hass, config_entry, climate_entities)
    open_delay_min, close_delay_min, win_pause_enabled = get_window_delays(config_entry)
    win_debounce = evaluate_window_debounce(
        domain_data,
        raw_open=raw_win_open,
        open_delay_seconds=open_delay_min * 60,
        close_delay_seconds=close_delay_min * 60,
        now_dt=dt_util.now(),
        schedule_fn=schedule_window_fn,
    )
    effective_win_open = bool(win_debounce.get("effective_open", False))
    window_or_door_open = effective_win_open
    if win_debounce.get("transition") is not None:
        invalidate_eval_cache(domain_data)
        reset_trv_dispatch_state(domain_data)

    state_snap = compute_room_desired_heating_state(
        hass, config_entry, domain_data, eval_fn=evaluate_state
    )
    domain_data["_last_state_snap"] = state_snap
    base_target_temp = float(state_snap["target_temp"])
    current_temp = state_snap["current_temp"]
    target_preset = state_snap["preset"]
    desired_hvac_action = state_snap["desired_hvac_action"]
    is_opp_deadband = bool(state_snap["is_opp_deadband"])
    tolerance = float(state_snap["tolerance"])
    preheat_snap = state_snap.get("preheat")
    is_coupled_piggyback = bool(
        isinstance(preheat_snap, dict)
        and preheat_snap.get("is_preheating")
        and preheat_snap.get("coupled_mode") == "piggyback"
    )
    domain_data["_two_point_heating_cycle"] = bool(state_snap["heating_cycle"])

    # Aktive Fenster-Pause (wenn effektiver Zustand nach open_delay_min offen ist & window_pause_enabled)
    if effective_win_open and win_pause_enabled:
        dev_states_pre = domain_data.get("opportunistic_kickstart_devices")
        was_kickstart = bool(
            domain_data.get("opportunistic_kickstart", False)
            or (
                isinstance(dev_states_pre, dict)
                and any(isinstance(v, dict) and v.get("active") for v in dev_states_pre.values())
            )
        )
        active_kick_ids = {
            cid
            for cid, v in (dev_states_pre or {}).items()
            if isinstance(v, dict) and v.get("active")
        } if isinstance(dev_states_pre, dict) else set()
        reset_opportunistic_kickstart(domain_data, reset_done=True, clear_target=False)

        now_m_win = time_mod.monotonic()
        w_state = domain_data.setdefault("window_state", {})
        saved_modes = w_state.setdefault("saved_hvac_modes", {})

        async def _handle_window_pause_trv(cl_id: str, st_obj: Any) -> None:
            if was_kickstart and (not active_kick_ids or cl_id in active_kick_ids):
                attrs = st_obj.attributes or {}
                cur_set = attrs.get("temperature")
                needs_restore = True
                if cur_set is not None:
                    try:
                        if abs(float(cur_set) - base_target_temp) < 0.05:
                            needs_restore = False
                    except (ValueError, TypeError):
                        pass
                if needs_restore:
                    await async_dispatch_trv_temperature(
                        hass,
                        entry_name,
                        domain_data,
                        cl_id,
                        base_target_temp,
                        cur_set=cur_set,
                        target_preset=target_preset,
                        log_context="Fenster-Pause: Kickstart zurücksetzen",
                        now_mono=now_m_win,
                        logger=_LOGGER,
                    )
                else:
                    confirm_trv_temp_synced(domain_data, cl_id, base_target_temp)
            cur_mode = str(st_obj.state or "").strip().lower()
            if cur_mode != "off":
                if cl_id not in saved_modes:
                    saved_modes[cl_id] = cur_mode
                await async_dispatch_trv_hvac_mode(
                    hass,
                    entry_name,
                    domain_data,
                    cl_id,
                    "off",
                    reason_text=f"Fenster offen (nach {open_delay_min} Min Verzögerung, vorher '{cur_mode}')",
                    now_mono=now_m_win,
                    logger=_LOGGER,
                )
            else:
                confirm_trv_mode_synced(domain_data, cl_id, "off")

        if len(available_devices) > 1:
            await asyncio.gather(
                *(_handle_window_pause_trv(cl_id, st_obj) for cl_id, st_obj in available_devices),
                return_exceptions=True,
            )
        else:
            cl_id, st_obj = available_devices[0]
            await _handle_window_pause_trv(cl_id, st_obj)
        next_trv_retry = get_next_trv_retry_at(domain_data, now_m_win)
        if next_trv_retry is not None and callable(schedule_retry_fn):
            schedule_retry_fn(max(1.0, next_trv_retry - now_m_win))
        else:
            clear_trv_retry_timer(domain_data)
        return

    ev_data = getattr(event, "data", None) if event is not None else None
    ev_entity = ev_data.get("entity_id") if isinstance(ev_data, dict) else None
    if ev_entity and ev_entity in climate_entities and domain_data.get("is_setting_hvac", False):
        return

    w_state = domain_data.get("window_state")
    saved_hvac_modes: dict[str, str] = (
        w_state.get("saved_hvac_modes", {}) if isinstance(w_state, dict) else {}
    )

    kickstart_boost_cfg = max(
        0.0,
        _safe_float(
            config_entry.options.get(
                CONF_KICKSTART_BOOST,
                config_entry.data.get(CONF_KICKSTART_BOOST),
            ),
            DEFAULT_KICKSTART_BOOST,
            allow_zero_or_negative=True,
        ),
    )
    unlearned_initial_boost = round(max(0.1, tolerance, kickstart_boost_cfg), 1)
    max_boost = max(KICKSTART_MAX_BOOST, unlearned_initial_boost)

    now_mono = time_mod.monotonic()
    dev_states = domain_data.setdefault("opportunistic_kickstart_devices", {})
    if not isinstance(dev_states, dict):
        dev_states = {}
        domain_data["opportunistic_kickstart_devices"] = dev_states

    trv_profiles = domain_data.setdefault("kickstart_trv_profiles", {})
    if not isinstance(trv_profiles, dict):
        trv_profiles = {}
        domain_data["kickstart_trv_profiles"] = trv_profiles
    profiles_dirty = False

    def _default_valve_state() -> dict[str, Any]:
        return {
            "phase": "idle",
            "active": False,
            "done": False,
            "step": 0,
            "start_offset": None,
            "current_offset": 0.0,
            "last_working_offset": 0.0,
            "probe_target_offset": 0.0,
            "hold_offset": 0.0,
            "downward_probing": None,
            "fallback_locked": False,
            "fallback_occurred": False,
            "had_heating": False,
            "next_escalate_at": None,
            "settle_until": None,
            "hold_settle_until": None,
        }

    def _ensure_valve_state(cid: str) -> dict[str, Any]:
        st = dev_states.get(cid)
        if not isinstance(st, dict):
            st = _default_valve_state()
            dev_states[cid] = st
        else:
            for k, dv in _default_valve_state().items():
                st.setdefault(k, dv)
        return st

    def _boost_temp(offset_val: float) -> float:
        clamped_off = min(max_boost, max(0.0, round(float(offset_val), 1)))
        return round(min(MAX_TARGET_TEMP, base_target_temp + clamped_off), 1)

    def _peek_trv_profile(cid: str) -> dict[str, Any]:
        existing = trv_profiles.get(cid)
        if isinstance(existing, dict):
            return existing
        return {"open_offset": 0.0, "hold_offset": 0.0, "stable_cycles": 0, "last_updated": None}

    def _compute_start_offset(cid: str, v_st: dict[str, Any]) -> float:
        prof = _peek_trv_profile(cid)
        learned_open = round(float(prof.get("open_offset", 0.0) or 0.0), 1)
        learned_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
        stable_cycles = int(prof.get("stable_cycles", 0) or 0)
        if learned_open > 0.0 or learned_hold > 0.0:
            if (
                learned_hold <= 0.0
                and learned_open > unlearned_initial_boost
                and stable_cycles >= KICKSTART_DOWNWARD_PROBE_CYCLES
                and not v_st.get("fallback_locked")
            ):
                v_st["downward_probing"] = "open"
                base_start = round(max(0.0, learned_open - KICKSTART_STEP_INCREMENT), 1)
            else:
                base_start = round(max(learned_open, learned_hold, kickstart_boost_cfg), 1)
        else:
            base_start = unlearned_initial_boost
        return min(max_boost, max(0.1, base_start))

    def _finalize_cycle_learning() -> None:
        nonlocal profiles_dirty
        now_iso = dt_util.now().isoformat()
        for cid, v_st in list(dev_states.items()):
            if not isinstance(v_st, dict) or not v_st.get("had_heating"):
                continue
            if v_st.get("downward_probing") == "hold" and not v_st.get("fallback_occurred"):
                prof = get_trv_kickstart_profile(domain_data, cid)
                confirmed_hold = round(
                    max(0.0, min(max_boost, float(v_st.get("probe_target_offset", 0.0) or 0.0))), 1
                )
                prof["hold_offset"] = confirmed_hold
                prof["stable_cycles"] = 0
                prof["last_updated"] = now_iso
                profiles_dirty = True
            elif not v_st.get("downward_probing") and not v_st.get("fallback_occurred"):
                peek_prof = _peek_trv_profile(cid)
                if float(peek_prof.get("open_offset", 0.0) or 0.0) > 0.0 or float(peek_prof.get("hold_offset", 0.0) or 0.0) > 0.0:
                    prof = get_trv_kickstart_profile(domain_data, cid)
                    prof["stable_cycles"] = int(prof.get("stable_cycles", 0) or 0) + 1
                    prof["last_updated"] = now_iso
                    profiles_dirty = True

    # Abwärtskompatibilität für Aufrufer/Tests, die nur globale Kickstart-Flags setzen
    if domain_data.get("opportunistic_kickstart") and not any(
        isinstance(st, dict) and st.get("active") for st in dev_states.values()
    ):
        for cl_id, _ in available_devices:
            st = _default_valve_state()
            st.update({
                "phase": "probing_open",
                "active": True,
                "done": False,
                "step": 0,
                "start_offset": None,
                "current_offset": unlearned_initial_boost,
                "next_escalate_at": now_mono + KICKSTART_ESCALATION_SECONDS,
            })
            dev_states[cl_id] = st
    elif domain_data.get("opportunistic_kickstart_done") and not dev_states:
        for cl_id, _ in available_devices:
            st = _default_valve_state()
            st.update({
                "phase": "done",
                "active": False,
                "done": True,
                "step": 0,
                "next_escalate_at": None,
            })
            dev_states[cl_id] = st

    active_cl_ids = {cl_id for cl_id, _ in available_devices}
    for old_cid in list(dev_states.keys()):
        if old_cid not in active_cl_ids:
            dev_states.pop(old_cid, None)

    # Zyklus-Schutzmerker zurücksetzen bei Sollwerterhöhung oder wenn kein Heizbedarf besteht
    prev_kick_target = domain_data.get("opportunistic_kickstart_target")
    if prev_kick_target is not None and base_target_temp > prev_kick_target:
        for cid, v_state in dev_states.items():
            if isinstance(v_state, dict):
                v_state["done"] = False
                v_state["fallback_locked"] = False
                v_state["settle_until"] = None
                v_state["hold_settle_until"] = None
                if v_state.get("active"):
                    v_state["step"] = 0
                    v_state["next_escalate_at"] = now_mono + KICKSTART_ESCALATION_SECONDS
                elif v_state.get("phase") in ("done", "holding"):
                    v_state["phase"] = "idle"
        domain_data["opportunistic_kickstart_done"] = False
        domain_data["opportunistic_kickstart_target"] = base_target_temp

    if window_or_door_open or desired_hvac_action != "heating" or is_coupled_piggyback:
        if not window_or_door_open and not is_coupled_piggyback:
            _finalize_cycle_learning()
        reset_opportunistic_kickstart(
            domain_data,
            reset_done=True,
            clear_target=True,
        )
        dev_states = domain_data.setdefault("opportunistic_kickstart_devices", {})

    if not window_or_door_open and desired_hvac_action == "heating" and not is_coupled_piggyback:
        now_iso = dt_util.now().isoformat()
        for cl_id, st_obj in available_devices:
            v_state = _ensure_valve_state(cl_id)
            prof = _peek_trv_profile(cl_id)
            cur_act = str((st_obj.attributes or {}).get("hvac_action") or "").strip().lower()
            trv_blocked, _ = is_trv_in_error_or_backoff(domain_data, cl_id, now_mono)

            if v_state.get("active"):
                if cur_act == "heating":
                    raw_start = v_state.get("start_offset")
                    base_off = float(raw_start) if raw_start is not None else unlearned_initial_boost
                    opened_off = min(
                        max_boost,
                        round(base_off + int(v_state.get("step", 0)) * KICKSTART_STEP_INCREMENT, 1),
                    )
                    v_state["had_heating"] = True
                    v_state["last_working_offset"] = opened_off
                    v_state["active"] = False
                    v_state["done"] = True
                    v_state["step"] = 0
                    v_state["settle_until"] = None
                    v_state["hold_settle_until"] = None
                    domain_data["opportunistic_kickstart_target"] = base_target_temp

                    if raw_start is not None:
                        if v_state.get("downward_probing") == "open":
                            prof = get_trv_kickstart_profile(domain_data, cl_id)
                            if int(v_state.get("step", 0)) == 0:
                                prof["open_offset"] = opened_off
                            else:
                                prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), opened_off)
                            prof["stable_cycles"] = 0
                            prof["last_updated"] = now_iso
                            profiles_dirty = True
                            v_state["downward_probing"] = None
                        elif float(prof.get("open_offset", 0.0) or 0.0) != opened_off:
                            prof = get_trv_kickstart_profile(domain_data, cl_id)
                            prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), opened_off) if v_state.get("fallback_locked") else opened_off
                            prof["last_updated"] = now_iso
                            profiles_dirty = True

                    learned_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
                    if v_state.get("fallback_locked"):
                        prof = get_trv_kickstart_profile(domain_data, cl_id)
                        new_hold = max(learned_hold, opened_off)
                        prof["hold_offset"] = new_hold
                        prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), new_hold)
                        prof["stable_cycles"] = 0
                        prof["last_updated"] = now_iso
                        profiles_dirty = True
                        v_state["phase"] = "holding"
                        v_state["hold_offset"] = new_hold
                        v_state["current_offset"] = new_hold
                        v_state["next_escalate_at"] = None
                    elif learned_hold > 0.0:
                        if int(prof.get("stable_cycles", 0) or 0) >= KICKSTART_DOWNWARD_PROBE_CYCLES:
                            probe_t = round(max(0.0, learned_hold - KICKSTART_STEP_INCREMENT), 1)
                            v_state["phase"] = "probing_hold"
                            v_state["downward_probing"] = "hold"
                            v_state["probe_target_offset"] = probe_t
                            v_state["hold_offset"] = probe_t
                            v_state["current_offset"] = probe_t
                            v_state["next_escalate_at"] = now_mono + KICKSTART_HOLD_OBSERVE_SECONDS
                        elif opened_off > learned_hold:
                            v_state["phase"] = "probing_hold"
                            v_state["probe_target_offset"] = learned_hold
                            v_state["hold_offset"] = learned_hold
                            v_state["current_offset"] = learned_hold
                            v_state["next_escalate_at"] = now_mono + KICKSTART_HOLD_OBSERVE_SECONDS
                        else:
                            v_state["phase"] = "holding"
                            v_state["hold_offset"] = learned_hold
                            v_state["current_offset"] = learned_hold
                            v_state["next_escalate_at"] = None
                    else:
                        v_state["phase"] = "probing_hold"
                        v_state["probe_target_offset"] = 0.0
                        v_state["hold_offset"] = 0.0
                        v_state["current_offset"] = 0.0
                        v_state["next_escalate_at"] = now_mono + KICKSTART_HOLD_OBSERVE_SECONDS
                elif not trv_blocked:
                    next_esc = v_state.get("next_escalate_at")
                    if next_esc is not None and now_mono >= float(next_esc):
                        cur_step = int(v_state.get("step", 0))
                        raw_start = v_state.get("start_offset")
                        base_off = float(raw_start) if raw_start is not None else unlearned_initial_boost
                        cur_boost_t = _boost_temp(base_off + cur_step * KICKSTART_STEP_INCREMENT)
                        next_off = min(max_boost, round(base_off + (cur_step + 1) * KICKSTART_STEP_INCREMENT, 1))
                        next_boost_t = _boost_temp(next_off)
                        if next_boost_t > cur_boost_t:
                            v_state["step"] = cur_step + 1
                            v_state["current_offset"] = next_off
                            v_state["next_escalate_at"] = now_mono + KICKSTART_ESCALATION_SECONDS
                            _LOGGER.info(
                                "Kickstart [%s]: Ventil noch '%s' nach %ds -> Erhöhe Anhebung (Stufe %d, +%.1f K) auf %.1f °C",
                                cl_id,
                                cur_act or "idle",
                                KICKSTART_ESCALATION_SECONDS,
                                v_state["step"],
                                next_off,
                                next_boost_t,
                            )
                        else:
                            v_state["active"] = False
                            v_state["done"] = True
                            v_state["phase"] = "done"
                            v_state["step"] = 0
                            v_state["next_escalate_at"] = None

            elif v_state.get("phase") == "probing_hold":
                if (
                    not trv_blocked
                    and cur_act in ("idle", "off")
                    and (current_temp is None or current_temp < base_target_temp)
                ):
                    cur_set_probe = (st_obj.attributes or {}).get("temperature")
                    expected_probe_t = _boost_temp(float(v_state.get("probe_target_offset", 0.0) or 0.0))
                    probe_set_matches = True
                    if cur_set_probe is not None:
                        try:
                            probe_set_matches = abs(float(cur_set_probe) - expected_probe_t) < 0.05
                        except (ValueError, TypeError):
                            probe_set_matches = False
                    if probe_set_matches:
                        prior_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
                        if v_state.get("downward_probing") == "hold" and prior_hold > 0.0:
                            fallback_candidate = prior_hold
                        else:
                            fallback_candidate = float(
                                v_state.get("last_working_offset")
                                or (float(v_state.get("probe_target_offset", 0.0) or 0.0) + KICKSTART_STEP_INCREMENT)
                            )
                        restored_off = round(
                            max(KICKSTART_STEP_INCREMENT, min(max_boost, fallback_candidate)),
                            1,
                        )
                        prof = get_trv_kickstart_profile(domain_data, cl_id)
                        prof["hold_offset"] = restored_off
                        prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), restored_off)
                        prof["stable_cycles"] = 0
                        prof["last_updated"] = now_iso
                        profiles_dirty = True
                        v_state["phase"] = "holding"
                        v_state["hold_offset"] = restored_off
                        v_state["current_offset"] = restored_off
                        v_state["fallback_locked"] = True
                        v_state["fallback_occurred"] = True
                        v_state["downward_probing"] = None
                        v_state["next_escalate_at"] = None
                        v_state["hold_settle_until"] = now_mono + KICKSTART_SETTLE_SECONDS
                        _LOGGER.info(
                            "Kickstart-Lerner [%s]: Rückfall auf '%s' bei +%.1f K erkannt -> Halte-Offset +%.1f K (%.1f °C) gelernt",
                            cl_id,
                            cur_act,
                            float(v_state.get("probe_target_offset", 0.0) or 0.0),
                            restored_off,
                            _boost_temp(restored_off),
                        )
                elif cur_act == "heating":
                    v_state["had_heating"] = True
                    v_state["last_working_offset"] = round(float(v_state.get("probe_target_offset", 0.0) or 0.0), 1)
                    next_obs = v_state.get("next_escalate_at")
                    if next_obs is not None and now_mono >= float(next_obs):
                        confirmed_hold = round(float(v_state.get("probe_target_offset", 0.0) or 0.0), 1)
                        if v_state.get("downward_probing") == "hold" or float(prof.get("hold_offset", 0.0) or 0.0) != confirmed_hold:
                            prof = get_trv_kickstart_profile(domain_data, cl_id)
                            prof["hold_offset"] = confirmed_hold
                            if v_state.get("downward_probing") == "hold":
                                prof["stable_cycles"] = 0
                            prof["last_updated"] = now_iso
                            profiles_dirty = True
                        v_state["phase"] = "holding"
                        v_state["hold_offset"] = confirmed_hold
                        v_state["current_offset"] = confirmed_hold
                        v_state["downward_probing"] = None
                        v_state["next_escalate_at"] = None
                        v_state["hold_settle_until"] = None

            elif v_state.get("phase") == "holding":
                if cur_act == "heating":
                    v_state["had_heating"] = True
                    v_state["last_working_offset"] = round(float(v_state.get("hold_offset", 0.0) or 0.0), 1)
                    v_state["hold_settle_until"] = None
                elif (
                    not trv_blocked
                    and cur_act in ("idle", "off")
                    and (current_temp is None or current_temp < base_target_temp)
                ):
                    cur_set = (st_obj.attributes or {}).get("temperature")
                    expected_t = _boost_temp(float(v_state.get("hold_offset", 0.0) or 0.0))
                    set_matches = False
                    if cur_set is not None:
                        try:
                            set_matches = abs(float(cur_set) - expected_t) < 0.05
                        except (ValueError, TypeError):
                            pass
                    if set_matches:
                        hold_settle = v_state.get("hold_settle_until")
                        if hold_settle is None:
                            v_state["hold_settle_until"] = now_mono + KICKSTART_SETTLE_SECONDS
                        elif now_mono >= float(hold_settle):
                            next_start = min(
                                max_boost,
                                round(float(v_state.get("hold_offset", 0.0) or 0.0) + KICKSTART_STEP_INCREMENT, 1),
                            )
                            if next_start > float(v_state.get("hold_offset", 0.0) or 0.0):
                                v_state["phase"] = "probing_open"
                                v_state["active"] = True
                                v_state["done"] = False
                                v_state["step"] = 0
                                v_state["start_offset"] = next_start
                                v_state["current_offset"] = next_start
                                v_state["fallback_locked"] = True
                                v_state["fallback_occurred"] = True
                                v_state["hold_settle_until"] = None
                                v_state["next_escalate_at"] = now_mono + KICKSTART_ESCALATION_SECONDS

    async def _async_sync_direct_temp(
        cl_id: str,
        st_obj: Any,
        desired_t: float,
        *,
        log_context: str | None = None,
    ) -> dict[str, Any]:
        attrs = st_obj.attributes or {}
        cur_set = attrs.get("temperature")
        needs_set = True
        if cur_set is not None:
            try:
                if abs(float(cur_set) - desired_t) < 0.05:
                    needs_set = False
            except (ValueError, TypeError):
                pass
        if not needs_set:
            confirm_trv_temp_synced(domain_data, cl_id, desired_t)
            return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}
        return await async_dispatch_trv_temperature(
            hass,
            entry_name,
            domain_data,
            cl_id,
            desired_t,
            cur_set=cur_set,
            target_preset=target_preset,
            log_context=log_context,
            now_mono=now_mono,
            logger=_LOGGER,
        )

    async def _async_set_direct_hvac(cl_id: str, mode_str: str, reason_text: str) -> dict[str, Any]:
        return await async_dispatch_trv_hvac_mode(
            hass,
            entry_name,
            domain_data,
            cl_id,
            mode_str,
            reason_text=reason_text,
            now_mono=now_mono,
            logger=_LOGGER,
        )

    def _clear_hvac_reset_timer() -> None:
        h = domain_data.pop("_is_setting_hvac_timer_handle", None)
        if h is not None and hasattr(h, "cancel"):
            try:
                h.cancel()
            except Exception:
                pass

    def _schedule_hvac_reset() -> None:
        _clear_hvac_reset_timer()
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if callable(call_later):
            done_sync = False

            def _on_hvac_reset() -> None:
                nonlocal done_sync
                done_sync = True
                domain_data.pop("_is_setting_hvac_timer_handle", None)
                domain_data["is_setting_hvac"] = False

            handle = call_later(2, _on_hvac_reset)
            if not done_sync:
                domain_data["_is_setting_hvac_timer_handle"] = handle
        else:
            domain_data["is_setting_hvac"] = False

    if desired_hvac_action == "heating":
        if window_or_door_open:
            domain_data["is_setting_hvac"] = True
            try:
                win_open_coros = [
                    _async_sync_direct_temp(cl_id, st_obj, base_target_temp)
                    for cl_id, st_obj in available_devices
                    if st_obj.state != "off"
                ]
                if len(win_open_coros) > 1:
                    await asyncio.gather(*win_open_coros, return_exceptions=True)
                elif win_open_coros:
                    await win_open_coros[0]
            finally:
                _schedule_hvac_reset()
        else:
            domain_data["is_setting_hvac"] = True

            async def _apply_active_heating_trv(cl_id: str, st_obj: Any) -> None:
                attrs = st_obj.attributes or {}
                cur_act = str(attrs.get("hvac_action") or "").strip().lower()
                cur_set = attrs.get("temperature")
                cur_set_matches_base = False
                if cur_set is not None:
                    try:
                        if abs(float(cur_set) - base_target_temp) < 0.05:
                            cur_set_matches_base = True
                    except (ValueError, TypeError):
                        pass
                saved_mode = saved_hvac_modes.pop(cl_id, None)
                target_mode = saved_mode or get_target_hvac_mode(st_obj)
                was_off = str(st_obj.state or "").strip().lower() == "off"
                mode_dispatch_ok = True
                if was_off:
                    m_res = await _async_set_direct_hvac(
                        cl_id,
                        target_mode,
                        "Heizbedarf aktiv (Soll-Zustand: heating)",
                    )
                    mode_dispatch_ok = bool(m_res.get("ok", True))
                else:
                    confirm_trv_mode_synced(domain_data, cl_id, str(st_obj.state or "").strip().lower())

                v_state = _ensure_valve_state(cl_id)
                if cur_act == "heating":
                    v_state["settle_until"] = None
                prof = _peek_trv_profile(cl_id)
                learned_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
                learned_open = round(float(prof.get("open_offset", 0.0) or 0.0), 1)
                has_learned_offset = learned_hold > 0.0 or learned_open > 0.0
                trv_blocked, _ = is_trv_in_error_or_backoff(domain_data, cl_id, now_mono)
                settle_until = v_state.get("settle_until")
                settle_elapsed = settle_until is None or now_mono >= float(settle_until)
                desired_temp = base_target_temp
                temp_log_ctx: str | None = None

                if is_coupled_piggyback:
                    # Gekoppeltes Huckepack-Vorheizen: direkter Zielwert ohne Kickstart-Boost / Eskalation
                    desired_temp = base_target_temp
                    temp_log_ctx = None
                elif v_state.get("active"):
                    desired_temp = _boost_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                    temp_log_ctx = (
                        f"Kickstart-Phase: probing_open (Stufe {int(v_state.get('step', 0))}, "
                        f"+{float(v_state.get('current_offset', 0.0) or 0.0):.1f} K)"
                    )
                elif v_state.get("phase") in ("probing_hold", "holding"):
                    desired_temp = _boost_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                    temp_log_ctx = (
                        f"Kickstart-Phase: {v_state.get('phase')} "
                        f"(+{float(v_state.get('current_offset', 0.0) or 0.0):.1f} K)"
                    )
                elif (
                    mode_dispatch_ok
                    and not trv_blocked
                    and not v_state.get("done", False)
                    and (current_temp is None or current_temp < base_target_temp)
                    and (
                        (is_opp_deadband and (was_off or cur_act in ("idle", "off")))
                        or (not was_off and cur_set_matches_base and cur_act in ("idle", "off") and settle_elapsed)
                        or (was_off and has_learned_offset)
                    )
                ):
                    s_off = _compute_start_offset(cl_id, v_state)
                    v_state["phase"] = "probing_open"
                    v_state["active"] = True
                    v_state["done"] = False
                    v_state["step"] = 0
                    v_state["start_offset"] = s_off
                    v_state["current_offset"] = s_off
                    v_state["settle_until"] = None
                    v_state["next_escalate_at"] = now_mono + KICKSTART_ESCALATION_SECONDS
                    desired_temp = _boost_temp(s_off)
                    temp_log_ctx = f"Kickstart-Phase: probing_open (Stufe 0, +{s_off:.1f} K)"
                    domain_data["opportunistic_kickstart_target"] = base_target_temp
                elif (
                    v_state.get("phase") == "idle"
                    and cur_act == "heating"
                    and learned_hold > 0.0
                ):
                    v_state["had_heating"] = True
                    v_state["done"] = True
                    v_state["settle_until"] = None
                    v_state["last_working_offset"] = learned_hold
                    if int(prof.get("stable_cycles", 0) or 0) >= KICKSTART_DOWNWARD_PROBE_CYCLES:
                        probe_t = round(max(0.0, learned_hold - KICKSTART_STEP_INCREMENT), 1)
                        v_state["phase"] = "probing_hold"
                        v_state["downward_probing"] = "hold"
                        v_state["probe_target_offset"] = probe_t
                        v_state["hold_offset"] = probe_t
                        v_state["current_offset"] = probe_t
                        v_state["next_escalate_at"] = now_mono + KICKSTART_HOLD_OBSERVE_SECONDS
                        desired_temp = _boost_temp(probe_t)
                        temp_log_ctx = f"Kickstart-Phase: probing_hold (+{probe_t:.1f} K)"
                    else:
                        v_state["phase"] = "holding"
                        v_state["hold_offset"] = learned_hold
                        v_state["current_offset"] = learned_hold
                        desired_temp = _boost_temp(learned_hold)
                        temp_log_ctx = f"Kickstart-Phase: holding (+{learned_hold:.1f} K)"
                elif (
                    mode_dispatch_ok
                    and not trv_blocked
                    and desired_temp == base_target_temp
                    and not is_opp_deadband
                    and not has_learned_offset
                    and not cur_set_matches_base
                    and v_state.get("settle_until") is None
                ):
                    v_state["settle_until"] = now_mono + KICKSTART_SETTLE_SECONDS

                t_res = await _async_sync_direct_temp(
                    cl_id,
                    st_obj,
                    desired_temp,
                    log_context=temp_log_ctx,
                )
                if not t_res.get("ok", True) and v_state.get("active") and not v_state.get("had_heating"):
                    # Fehlgeschlagener Boost-Befehl bricht Kickstart-Eskalation vorläufig zurück, bis TRV wieder erreichbar ist
                    v_state["next_escalate_at"] = now_mono + KICKSTART_ESCALATION_SECONDS

            try:
                if len(available_devices) > 1:
                    await asyncio.gather(
                        *(_apply_active_heating_trv(cl_id, st_obj) for cl_id, st_obj in available_devices),
                        return_exceptions=True,
                    )
                else:
                    cl_id, st_obj = available_devices[0]
                    await _apply_active_heating_trv(cl_id, st_obj)
            finally:
                _schedule_hvac_reset()
    else:
        domain_data["is_setting_hvac"] = True

        async def _apply_idle_trv(cl_id: str, st_obj: Any) -> None:
            saved_mode = saved_hvac_modes.pop(cl_id, None)
            cur_trv_mode = str(getattr(st_obj, "state", "") or "").strip().lower()
            if cur_trv_mode == "off" and not window_or_door_open:
                target_mode = saved_mode or get_target_hvac_mode(st_obj)
                reason = (
                    "Fenster wieder geschlossen"
                    if saved_mode
                    else "Im Heizmodus halten (Hysterese: idle)"
                )
                await _async_set_direct_hvac(cl_id, target_mode, reason)
            else:
                confirm_trv_mode_synced(domain_data, cl_id, cur_trv_mode)
            if cur_trv_mode != "off" or not window_or_door_open:
                await _async_sync_direct_temp(cl_id, st_obj, base_target_temp)

        try:
            if len(available_devices) > 1:
                await asyncio.gather(
                    *(_apply_idle_trv(cl_id, st_obj) for cl_id, st_obj in available_devices),
                    return_exceptions=True,
                )
            else:
                cl_id, st_obj = available_devices[0]
                await _apply_idle_trv(cl_id, st_obj)
        finally:
            _schedule_hvac_reset()

    if profiles_dirty:
        storage_obj = domain_data.get("storage")
        save_fn = _resolve_storage_save_fn(storage_obj, prefer_delayed=True)
        if callable(save_fn):
            try:
                save_res = save_fn(
                    {"kickstart_trv_profiles": normalize_kickstart_trv_profiles(trv_profiles)}
                )
                if inspect.isawaitable(save_res):
                    await save_res
            except Exception as err:
                _LOGGER.debug("Fehler beim Speichern der TRV-Kickstarter-Profile: %s", err)

    # Raumweite Zusammenfassung & Eskalations-/Beobachtungs-Timer synchronisieren
    any_active = any(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("active", False)
        for cid, _ in available_devices
    )
    all_done = bool(available_devices) and all(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("done", False)
        for cid, _ in available_devices
    )
    domain_data["opportunistic_kickstart"] = any_active
    domain_data["opportunistic_kickstart_done"] = (not any_active) and all_done
    if any_active or any(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("done", False)
        for cid, _ in available_devices
    ):
        domain_data["opportunistic_kickstart_target"] = base_target_temp

    next_deadlines: list[float] = []
    for cid, _ in available_devices:
        vst = dev_states.get(cid)
        if not isinstance(vst, dict):
            continue
        if (vst.get("active") or vst.get("phase") == "probing_hold") and vst.get("next_escalate_at") is not None:
            next_deadlines.append(float(vst["next_escalate_at"]))
        if vst.get("phase") == "idle" and vst.get("settle_until") is not None and float(vst["settle_until"]) > now_mono:
            next_deadlines.append(float(vst["settle_until"]))
        if vst.get("phase") == "holding" and vst.get("hold_settle_until") is not None and float(vst["hold_settle_until"]) > now_mono:
            next_deadlines.append(float(vst["hold_settle_until"]))
    if next_deadlines and callable(schedule_kickstart_fn):
        schedule_kickstart_fn(max(1.0, min(next_deadlines) - now_mono))
    else:
        clear_kickstart_timer(domain_data)

    next_trv_retry = get_next_trv_retry_at(domain_data, now_mono)
    if next_trv_retry is not None and callable(schedule_retry_fn):
        schedule_retry_fn(max(1.0, next_trv_retry - now_mono))
    else:
        clear_trv_retry_timer(domain_data)


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Richtet die Sensor-Plattform über einen Config Entry ein."""
    storage = ClimateSchedulerStorage(hass, config_entry.entry_id)
    stored_data = await storage.async_get_data()

    hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    domain_data = hass.data[DOMAIN][config_entry.entry_id]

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
    if "opportunistic_kickstart" not in domain_data:
        domain_data["opportunistic_kickstart"] = False
    if "opportunistic_kickstart_done" not in domain_data:
        domain_data["opportunistic_kickstart_done"] = False
    if "opportunistic_kickstart_target" not in domain_data:
        domain_data["opportunistic_kickstart_target"] = None
    if "kickstart_trv_profiles" not in domain_data:
        domain_data["kickstart_trv_profiles"] = normalize_kickstart_trv_profiles(
            stored_data.get("kickstart_trv_profiles")
        )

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
        True,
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

        # 2. Brenner-Entität muss 'on' sein (falls konfiguriert)
        if heating_active_sensor:
            act_state = hass.states.get(heating_active_sensor)
            return bool(act_state and act_state.state == "on")

        # Falls kein separater Brenner-Sensor konfiguriert ist, gilt der Thermostat-Zustand
        return thermostat_heating

    def _get_current_temp() -> float:
        """Liest die aktuelle Raumtemperatur (externer Sensor vor Mittelwert der Thermostate)."""
        temp, _ = get_room_current_temperature(hass, config_entry, climate_entities)
        return float(temp) if temp is not None else 20.0

    def _get_outside_temp() -> float | None:
        """Liest die Außentemperatur (Sensor hat Vorrang vor Wetter-Entität)."""
        return get_outside_temperature(hass, outside_sensor, outside_weather)

    def _get_preheat_eval_info() -> tuple[bool, float | None, bool]:
        """Prüft, ob Vorheizen aktiv ist und liefert ggf. Zieltemperatur sowie Huckepack-Status."""
        try:
            _, preheat, _, _, _, _, dbg = evaluate_state(hass, config_entry)
            is_ph = bool(preheat and preheat.get("is_preheating", False))
            is_piggy = bool(is_ph and isinstance(preheat, dict) and preheat.get("coupled_mode") == "piggyback")
            next_t = None
            if isinstance(dbg, dict):
                temps = dbg.get("temperatures")
                if isinstance(temps, dict) and temps.get("next_target") is not None:
                    next_t = _safe_float(temps.get("next_target"), None, allow_zero_or_negative=True)
            return is_ph, next_t, is_piggy
        except Exception:
            return False, None, False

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
        is_preheating, eval_preheat_target_t, is_piggyback = _get_preheat_eval_info()
        climate_mode = get_target_hvac_mode(domain_data)
        win_open = get_effective_window_open(domain_data, hass, config_entry)
        is_heating = is_burner_on and is_preheating
        can_preheat_session = is_preheating and (not is_piggyback) and (climate_mode != "off") and (not win_open)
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
                            curr_temp >= round(target_f - 0.1, 2) - 1e-4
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
                if target_reached_idle:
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
    config_entry.async_on_unload(lambda: clear_kickstart_timer(domain_data))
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

    async def _async_kickstart_timer_fired() -> None:
        invalidate_eval_cache(domain_data)
        await _async_apply_schedule_wrapper()
        evaluate_and_update_anomaly(hass, config_entry, domain_data)
        _async_update_all_entities(invalidate_cache=False)

    def _schedule_kickstart_escalation_timer(delay_sec: float) -> None:
        clear_kickstart_timer(domain_data)
        if delay_sec <= 0:
            return
        loop = getattr(hass, "loop", None)
        call_later = getattr(loop, "call_later", None) if loop else None
        if not callable(call_later):
            return

        @ha_callback
        def _on_kickstart_timer() -> None:
            domain_data["opportunistic_kickstart_timer_handle"] = None
            if hasattr(hass, "async_create_task"):
                hass.async_create_task(_async_kickstart_timer_fired())

        domain_data["opportunistic_kickstart_timer_handle"] = call_later(delay_sec, _on_kickstart_timer)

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
        notify_burner: str | None = None
        notify_old_burner: str | None = None
        should_notify_peers = False
        async with _get_room_apply_lock():
            old_sig = domain_data.get("_coupled_last_notified_sig", domain_data.get("_coupled_group_sig"))
            old_profile = domain_data.get("coupled_group_profile")
            old_burner = old_profile.get("burner_sensor") if isinstance(old_profile, dict) else None
            domain_data["_suppress_coupled_eval_notify"] = True
            try:
                await async_apply_schedule_to_climate(
                    hass,
                    config_entry,
                    domain_data,
                    event=event,
                    schedule_window_fn=_schedule_window_debounce_timer,
                    schedule_kickstart_fn=_schedule_kickstart_escalation_timer,
                    schedule_retry_fn=_schedule_trv_retry_timer,
                    schedule_ext_temp_fn=_schedule_trv_ext_temp_timer,
                )
            finally:
                domain_data.pop("_suppress_coupled_eval_notify", None)
            await _async_sync_preheat_state()

            last_snap = domain_data.get("_last_state_snap")
            cur_profile = domain_data.get("coupled_group_profile")
            if isinstance(last_snap, dict) and isinstance(cur_profile, dict):
                snap_ph = last_snap.get("preheat")
                is_piggy = bool(
                    isinstance(snap_ph, dict)
                    and snap_ph.get("is_preheating")
                    and snap_ph.get("coupled_mode") == "piggyback"
                )
                cm_snap = str(last_snap.get("climate_mode") or "auto").strip().lower()
                if is_piggy:
                    refined_role = "coupled_only"
                elif (
                    last_snap.get("window_paused")
                    or cm_snap == "off"
                    or last_snap.get("desired_hvac_action") != "heating"
                    or last_snap.get("is_opp_deadband")
                ):
                    refined_role = "idle"
                else:
                    refined_role = "independent"
                if cur_profile.get("heating_role") != refined_role:
                    updated_prof = dict(cur_profile)
                    updated_prof["heating_role"] = refined_role
                    publish_room_group_profile(hass, config_entry.entry_id, updated_prof)

            new_sig = domain_data.get("_coupled_group_sig")
            final_profile = domain_data.get("coupled_group_profile")
            new_burner = final_profile.get("burner_sensor") if isinstance(final_profile, dict) else None
            if (old_sig != new_sig or old_burner != new_burner) and (new_burner or old_burner):
                domain_data["_coupled_last_notified_sig"] = new_sig
                notify_burner = new_burner
                notify_old_burner = old_burner
                should_notify_peers = True

        if should_notify_peers:
            await async_notify_coupled_group_peers(
                hass,
                config_entry.entry_id,
                notify_burner,
                extra_burner_sensor=notify_old_burner,
            )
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

        # 1. Nächster regulärer Slot-Start
        if next_slot and next_slot.get("from") and next_slot.get("date"):
            p_time = parse_time(next_slot.get("from"))
            if p_time:
                try:
                    slot_dt = datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                        hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0, tzinfo=now_dt.tzinfo
                    )
                    if slot_dt > now_dt:
                        candidates.append(slot_dt)
                except Exception:
                    pass

        # 2. Ende des aktuellen aktiven Slots
        if active_slot and active_slot.get("to") and active_slot.get("date"):
            p_time = parse_time(active_slot.get("to"))
            if p_time:
                try:
                    slot_end_dt = datetime.strptime(active_slot.get("date"), "%Y-%m-%d").replace(
                        hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0, tzinfo=now_dt.tzinfo
                    )
                    from_time = parse_time(active_slot.get("from"))
                    if from_time and p_time < from_time:
                        slot_end_dt += timedelta(days=1)
                    if slot_end_dt > now_dt:
                        candidates.append(slot_end_dt)
                except Exception:
                    pass

        # 3. Vorgezogenes / gekoppeltes Vorheizen (inkl. regulärer Startpunkt zur Lock-Prüfung & Treffpunkt-Start)
        if preheat and not preheat.get("is_preheating"):
            added_iso_preheat = False
            for iso_key in ("start_dt_iso", "regular_start_dt_iso"):
                iso_val = preheat.get(iso_key)
                if isinstance(iso_val, str) and iso_val:
                    try:
                        parsed_dt = datetime.fromisoformat(iso_val)
                        if parsed_dt.tzinfo is None and now_dt.tzinfo is not None:
                            parsed_dt = parsed_dt.replace(tzinfo=now_dt.tzinfo)
                        if parsed_dt > now_dt:
                            candidates.append(parsed_dt)
                        if iso_key == "start_dt_iso":
                            added_iso_preheat = True
                    except Exception:
                        pass
            if not added_iso_preheat and preheat.get("start_time") and next_slot and next_slot.get("date"):
                p_time = parse_time(preheat.get("start_time"))
                if p_time:
                    try:
                        preheat_dt = datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                            hour=p_time.hour, minute=p_time.minute, second=0, microsecond=0, tzinfo=now_dt.tzinfo
                        )
                        if preheat_dt > now_dt:
                            candidates.append(preheat_dt)
                    except Exception:
                        pass

        # 4. Vorgezogene Nachtabsenkung (Cooldown-Start)
        if cooldown and cooldown.get("start_time") and next_slot and next_slot.get("date"):
            c_time = parse_time(cooldown.get("start_time"))
            if c_time:
                try:
                    cooldown_dt = datetime.strptime(next_slot.get("date"), "%Y-%m-%d").replace(
                        hour=c_time.hour, minute=c_time.minute, second=0, microsecond=0, tzinfo=now_dt.tzinfo
                    )
                    if cooldown_dt > now_dt and not cooldown.get("is_cooling_down"):
                        candidates.append(cooldown_dt)
                except Exception:
                    pass

        # 5. Ablauf der Kurz-Pausen-Kulanz beim gekoppelten Mitheiz-Vorheizen
        piggy_off_since = domain_data.get("coupled_piggyback_burner_off_since")
        if isinstance(piggy_off_since, datetime):
            grace_end_dt = piggy_off_since + timedelta(seconds=COUPLED_PIGGYBACK_BURNER_GRACE_SECONDS)
            if grace_end_dt > now_dt:
                candidates.append(grace_end_dt)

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
        if ext_sync_enabled and hasattr(hass, "async_create_task"):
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

        piggy_off_since = domain_data.get("coupled_piggyback_burner_off_since")
        if isinstance(piggy_off_since, datetime):
            check_dt = now_dt if isinstance(now_dt, datetime) else dt_util.now()
            try:
                if (check_dt - piggy_off_since).total_seconds() >= COUPLED_PIGGYBACK_BURNER_GRACE_SECONDS:
                    invalidate_eval_cache(domain_data)
                    await _async_apply_schedule_wrapper()
                    _async_update_all_entities(invalidate_cache=False)
                    _reschedule_target_timer()
            except Exception:
                pass

    domain_data["anomaly_tick"] = _async_anomaly_tick
    config_entry.async_on_unload(
        async_track_time_interval(hass, _async_anomaly_tick, timedelta(minutes=1))
    )
    evaluate_and_update_anomaly(hass, config_entry, domain_data)

    # Initialen Ziel-Timer scharfschalten
    _reschedule_target_timer()


class SmartClimateSchedulerSensor(RestoreEntity, SensorEntity):
    """Haupt-Zeitplan-Sensor mit Zustands-Wiederherstellung nach Neustarts."""

    _attr_icon = "mdi:calendar-clock"
    _attr_has_entity_name = True
    _attr_translation_key = "schedule"
    _attr_device_class = SensorDeviceClass.ENUM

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
        for cp in get_custom_presets(self.config_entry):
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

        preset, _, _, _, _, _, _ = evaluate_state(hass_obj, self.config_entry)
        if preset and preset not in ("unavailable", "unknown"):
            self._last_known_state = str(preset).strip().lower()
        val = preset or self._last_known_state or "eco"
        return str(val).strip().lower()

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt das aktive Profil sowie die aktiven und nachfolgenden Slots des Zeitplans zurück."""
        hass_obj = getattr(self, "hass", None)
        _, _, _, active_slot, next_slot, _, _ = evaluate_state(
            hass_obj, self.config_entry
        )
        _, active_profile = get_profiles_and_active(self.config_entry)

        return {
            "profile": active_profile,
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


class SmartClimateSchedulerHeatingRateSensor(SensorEntity):
    """Live-Sensor für die gemessene und gelernte Aufheizrate in K/h (Version 2.0)."""

    _attr_icon = "mdi:thermometer-chevron-up"
    _attr_native_unit_of_measurement = "K/h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_has_entity_name = True
    _attr_translation_key = "heating_rate"

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_heating_rate"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("heating_rate", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Sensor ist standardmäßig nur aktiv wenn Lernen aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                self.config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

    @property
    def available(self) -> bool:
        """Sensor ist deaktiviert, wenn das Lernen ausgeschaltet ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                self.config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

    @property
    def native_value(self) -> float:
        """Gibt solange der Brenner 'on' ist die geglättete Schritt-Aufheizrate zurück, sonst 0.0."""
        domain_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        session = domain_data.get("active_session")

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
        """Gibt ausschließlich active_session, averages und average zurück."""
        domain_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        session = domain_data.get("active_session")

        session_dict = None
        if session:
            start_t = session.get("start_time")
            last_st = session.get("last_step_time")
            session_dict = {
                "start_time": start_t.isoformat() if start_t else None,
                "start_temp": session.get("start_temp"),
                "last_step_time": last_st.isoformat() if last_st else None,
                "last_step_temp": session.get("last_step_temp"),
                "outside_start": session.get("outside_start"),
                "live_rate": session.get("live_rate"),
            }

        fallback_rate = _safe_float(
            self.config_entry.options.get(
                CONF_FALLBACK_HEATING_RATE,
                self.config_entry.data.get(CONF_FALLBACK_HEATING_RATE),
            ),
            DEFAULT_FALLBACK_HEATING_RATE,
        )

        avg_val = domain_data.get("average")
        clean_avg = _safe_float(avg_val, fallback_rate)

        return {
            "active_session": session_dict,
            "averages": domain_data.get("averages", {}),
            "average": clean_avg,
        }

    def _state_write_signature(self) -> Any:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Heizraten-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerCoolingRateSensor(SensorEntity):
    """Live-Sensor für die gemessene und gelernte Abkühlrate in K/h (Version 2.3.2)."""

    _attr_icon = "mdi:thermometer-chevron-down"
    _attr_native_unit_of_measurement = "K/h"
    _attr_state_class = SensorStateClass.MEASUREMENT
    _attr_has_entity_name = True
    _attr_translation_key = "cooling_rate"

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_cooling_rate"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("cooling_rate", lang)
        self.entity_id = f"sensor.{slug}_{suffix}"

    async def async_update(self) -> None:
        """Manuelle Aktualisierung des Sensors."""
        pass

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    @property
    def entity_registry_enabled_default(self) -> bool:
        """Sensor ist standardmäßig nur aktiv wenn Lernen aktiviert ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                self.config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

    @property
    def available(self) -> bool:
        """Sensor ist deaktiviert, wenn das Lernen ausgeschaltet ist."""
        return bool(
            self.config_entry.options.get(
                CONF_ENABLE_SELF_LEARNING,
                self.config_entry.data.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING),
            )
        )

    @property
    def native_value(self) -> float:
        """Gibt während einer aktiven Abkühlphase die geglättete Schritt-Abkühlrate zurück, sonst 0.0."""
        domain_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        session = domain_data.get("active_cooling_session")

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
        """Gibt active_session, averages und average für die Abkühlrate zurück."""
        domain_data = self.hass.data.get(DOMAIN, {}).get(self.config_entry.entry_id, {})
        session = domain_data.get("active_cooling_session")

        session_dict = None
        if session:
            start_t = session.get("start_time")
            last_st = session.get("last_step_time")
            session_dict = {
                "start_time": start_t.isoformat() if start_t else None,
                "start_temp": session.get("start_temp"),
                "last_step_time": last_st.isoformat() if last_st else None,
                "last_step_temp": session.get("last_step_temp"),
                "outside_start": session.get("outside_start"),
                "live_rate": session.get("live_rate"),
            }

        fallback_rate = _safe_float(
            self.config_entry.options.get(
                CONF_FALLBACK_COOLING_RATE,
                self.config_entry.data.get(CONF_FALLBACK_COOLING_RATE),
            ),
            DEFAULT_FALLBACK_COOLING_RATE,
        )

        avg_val = domain_data.get("cooling_average")
        clean_avg = _safe_float(avg_val, fallback_rate)

        return {
            "active_session": session_dict,
            "averages": domain_data.get("cooling_averages", {}),
            "average": clean_avg,
        }

    def _state_write_signature(self) -> Any:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Abkühlraten-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)


class SmartClimateSchedulerNextActionSensor(SensorEntity):
    """Sensor für die nächste geplante Aktion des Zeitplans (Version 2.3.2)."""

    _attr_icon = "mdi:calendar-arrow-right"
    _attr_has_entity_name = True
    _attr_translation_key = "next_action"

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

    @property
    def native_value(self) -> str:
        """Gibt die nächste geplante Aktion als Zustand zurück."""
        if not self.hass:
            return "none"
        _, _, _, _, _, next_action, _ = evaluate_state(self.hass, self.config_entry)
        if isinstance(next_action, dict):
            return next_action.get("action") or "none"
        return str(next_action or "none")

    @property
    def extra_state_attributes(self) -> dict:
        """Gibt den Zeitpunkt der nächsten Aktion als Attribut zurück."""
        if not self.hass:
            return {"time": None}
        _, _, _, _, _, next_action, _ = evaluate_state(self.hass, self.config_entry)
        if isinstance(next_action, dict):
            return {"time": next_action.get("time")}
        return {"time": None}

    def _state_write_signature(self) -> Any:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Nächste-Aktion-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)

