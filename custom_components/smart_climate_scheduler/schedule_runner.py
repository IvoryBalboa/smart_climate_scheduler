"""Schedule application, TRV climate control, window pause, and idle correction state machine."""
from __future__ import annotations

import asyncio
import inspect
import logging
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CLIMATE_ENTITY,
    CONF_HEATING_ACTIVE_SENSOR,
    DOMAIN,
    IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES,
    IDLE_CORRECTION_ESCALATION_SECONDS,
    IDLE_CORRECTION_HOLD_OBSERVE_SECONDS,
    IDLE_CORRECTION_MAX_BOOST,
    IDLE_CORRECTION_SETTLE_SECONDS,
    IDLE_CORRECTION_STEP_INCREMENT,
    MAX_TARGET_TEMP,
    MIN_TARGET_TEMP,
)
from .evaluation import invalidate_eval_cache
from .helpers import (
    can_schedule_background_task,
    clear_idle_correction_timer,
    clear_window_debounce_timer,
    compute_room_desired_heating_state,
    evaluate_window_debounce,
    get_climate_entities,
    get_idle_correction_boost,
    get_target_hvac_mode,
    get_trv_idle_correction_profile,
    get_window_delays,
    get_window_sensors_status,
    is_hass_starting,
    is_in_startup_grace,
    normalize_idle_correction_trv_profiles,
    reset_idle_correction,
    reset_idle_correction_direction,
    safe_float as _safe_float,
)
from .storage import serialize_window_state
from .trv_dispatch import (
    async_dispatch_trv_hvac_mode,
    async_dispatch_trv_temperature,
    clear_trv_retry_timer,
    confirm_trv_mode_synced,
    confirm_trv_temp_synced,
    get_next_trv_retry_at,
    is_trv_in_error_or_backoff,
    mark_trv_availability,
    reset_trv_dispatch_state,
)

_LOGGER = logging.getLogger("custom_components.smart_climate_scheduler.sensor")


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


async def async_apply_schedule_to_climate(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    domain_data: dict[str, Any] | None = None,
    event: Any = None,
    *,
    schedule_window_fn: Any = None,
    schedule_idle_correction_fn: Any = None,
    schedule_retry_fn: Any = None,
    schedule_ext_temp_fn: Any = None,
) -> None:
    """Universelle Direkttemperatur-Steuerung, Gruppensteuerung, Fenster-Entprellung, Hysterese & Idle-Korrektur."""
    from . import sensor as _sensor_mod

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
            schedule_idle_correction_fn=schedule_idle_correction_fn,
            schedule_retry_fn=schedule_retry_fn,
        )
    finally:
        if can_schedule_background_task(hass):
            _sensor_mod._schedule_decoupled_ext_temp_sync(
                hass,
                config_entry,
                domain_data,
                schedule_ext_temp_fn=schedule_ext_temp_fn,
            )
        else:
            await _sensor_mod.async_sync_external_temperature_to_trvs(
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
    schedule_idle_correction_fn: Any = None,
    schedule_retry_fn: Any = None,
) -> None:
    """Führt Thermostat-Modus-, Sollwert-, Fenster- und Idle-Korrektur-Steuerung aus."""
    from . import sensor as _sensor_mod

    is_auto = bool(domain_data.get("automation_enabled", False))
    is_manual_heat = (
        not is_auto
        and str(domain_data.get("climate_mode") or "").strip().lower() == "heat"
    )

    if not is_auto and not is_manual_heat:
        domain_data["_two_point_heating_cycle"] = False
        reset_idle_correction(domain_data, reset_done=True, clear_target=True)
        clear_window_debounce_timer(domain_data)
        return

    heating_active_sensor = (
        config_entry.options.get(CONF_HEATING_ACTIVE_SENSOR)
        or config_entry.data.get(CONF_HEATING_ACTIVE_SENSOR)
    )
    _sensor_mod._check_heating_active_sensor_status(
        hass, config_entry, domain_data, heating_active_sensor
    )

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

    prev_win_persisted = serialize_window_state(domain_data.get("window_state"))
    raw_win_open, _, win_sensors_unavail, win_open_since_dt = get_window_sensors_status(hass, config_entry)
    open_delay_min, close_delay_min, win_pause_enabled = get_window_delays(config_entry)
    win_debounce = evaluate_window_debounce(
        domain_data,
        raw_open=raw_win_open,
        open_delay_seconds=open_delay_min * 60,
        close_delay_seconds=close_delay_min * 60,
        now_dt=_sensor_mod.dt_util.now(),
        schedule_fn=schedule_window_fn,
        sensors_unavailable=win_sensors_unavail,
        open_since_dt=win_open_since_dt,
    )
    effective_win_open = bool(win_debounce.get("effective_open", False))
    window_or_door_open = effective_win_open
    if win_debounce.get("transition") is not None:
        invalidate_eval_cache(domain_data)
        reset_trv_dispatch_state(domain_data)

    async def _async_persist_window_state_if_changed() -> None:
        new_win_persisted = serialize_window_state(domain_data.get("window_state"))
        if new_win_persisted == prev_win_persisted:
            return
        storage_obj = domain_data.get("storage")
        save_fn = getattr(storage_obj, "async_save_data", None) if storage_obj else None
        if callable(save_fn):
            try:
                save_res = save_fn({"window_state": new_win_persisted})
                if inspect.isawaitable(save_res):
                    await save_res
            except Exception as err:
                _LOGGER.debug("Fehler beim Speichern des Fensterstatus: %s", err)

    if not available_devices:
        domain_data["_last_state_snap"] = None
        clear_trv_retry_timer(domain_data)
        await _async_persist_window_state_if_changed()
        return

    state_snap = compute_room_desired_heating_state(
        hass, config_entry, domain_data, eval_fn=_sensor_mod.evaluate_state
    )
    domain_data["_last_state_snap"] = state_snap
    base_target_temp = float(state_snap["target_temp"])
    current_temp = state_snap["current_temp"]
    target_preset = state_snap["preset"]
    desired_hvac_action = state_snap["desired_hvac_action"]
    is_opp_deadband = bool(state_snap["is_opp_deadband"])
    tolerance = float(state_snap["tolerance"])
    domain_data["_two_point_heating_cycle"] = bool(state_snap["heating_cycle"])

    if effective_win_open and win_pause_enabled:
        dev_states_pre = domain_data.get("idle_correction_heating_devices")
        was_heating_corr = bool(
            domain_data.get("idle_correction_heating", False)
            or (
                isinstance(dev_states_pre, dict)
                and any(isinstance(v, dict) and v.get("active") for v in dev_states_pre.values())
            )
        )
        active_heating_ids = {
            cid
            for cid, v in (dev_states_pre or {}).items()
            if isinstance(v, dict) and v.get("active")
        } if isinstance(dev_states_pre, dict) else set()
        idle_states_pre = domain_data.get("idle_correction_devices")
        was_idle_corr = bool(
            domain_data.get("idle_correction_active", False)
            or (
                isinstance(idle_states_pre, dict)
                and any(
                    isinstance(v, dict)
                    and (v.get("active") or v.get("phase") in ("probing_close_hold", "close_holding"))
                    for v in idle_states_pre.values()
                )
            )
        )
        active_idle_ids = {
            cid
            for cid, v in (idle_states_pre or {}).items()
            if isinstance(v, dict)
            and (v.get("active") or v.get("phase") in ("probing_close_hold", "close_holding"))
        } if isinstance(idle_states_pre, dict) else set()
        reset_idle_correction(domain_data, reset_done=True, clear_target=False)

        now_m_win = _sensor_mod.time_mod.monotonic()
        w_state = domain_data.setdefault("window_state", {})
        saved_modes = w_state.setdefault("saved_hvac_modes", {})

        async def _handle_window_pause_trv(cl_id: str, st_obj: Any) -> None:
            needs_heat_restore = was_heating_corr and (not active_heating_ids or cl_id in active_heating_ids)
            needs_idle_restore = was_idle_corr and (not active_idle_ids or cl_id in active_idle_ids)
            if needs_heat_restore or needs_idle_restore:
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
                        log_context="Fenster-Pause: Idle-Korrektur zurücksetzen",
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
        await _async_persist_window_state_if_changed()
        return

    ev_data = getattr(event, "data", None) if event is not None else None
    ev_entity = ev_data.get("entity_id") if isinstance(ev_data, dict) else None
    if ev_entity and ev_entity in climate_entities and domain_data.get("is_setting_hvac", False):
        await _async_persist_window_state_if_changed()
        return

    w_state = domain_data.get("window_state")
    saved_hvac_modes: dict[str, str] = (
        w_state.get("saved_hvac_modes", {}) if isinstance(w_state, dict) else {}
    )

    idle_correction_boost_cfg = get_idle_correction_boost(config_entry)
    unlearned_initial_boost = round(max(0.1, tolerance, idle_correction_boost_cfg), 1)
    max_boost = max(IDLE_CORRECTION_MAX_BOOST, unlearned_initial_boost)

    now_mono = _sensor_mod.time_mod.monotonic()
    dev_states = domain_data.setdefault("idle_correction_heating_devices", {})
    if not isinstance(dev_states, dict):
        dev_states = {}
        domain_data["idle_correction_heating_devices"] = dev_states

    idle_dev_states = domain_data.setdefault("idle_correction_devices", {})
    if not isinstance(idle_dev_states, dict):
        idle_dev_states = {}
        domain_data["idle_correction_devices"] = idle_dev_states

    trv_profiles = domain_data.setdefault("idle_correction_trv_profiles", {})
    if not isinstance(trv_profiles, dict):
        trv_profiles = {}
        domain_data["idle_correction_trv_profiles"] = trv_profiles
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
            "had_idle": False,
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

    def _ensure_idle_valve_state(cid: str) -> dict[str, Any]:
        st = idle_dev_states.get(cid)
        if not isinstance(st, dict):
            st = _default_valve_state()
            idle_dev_states[cid] = st
        else:
            for k, dv in _default_valve_state().items():
                st.setdefault(k, dv)
        return st

    def _boost_temp(offset_val: float) -> float:
        clamped_off = min(max_boost, max(0.0, round(float(offset_val), 1)))
        return round(min(MAX_TARGET_TEMP, base_target_temp + clamped_off), 1)

    def _cool_offset_temp(offset_val: float) -> float:
        clamped_off = min(max_boost, max(0.0, round(float(offset_val), 1)))
        return round(max(MIN_TARGET_TEMP, base_target_temp - clamped_off), 1)

    def _peek_trv_profile(cid: str) -> dict[str, Any]:
        existing = trv_profiles.get(cid)
        if isinstance(existing, dict):
            return existing
        return {
            "open_offset": 0.0,
            "hold_offset": 0.0,
            "stable_cycles": 0,
            "close_offset": 0.0,
            "close_hold_offset": 0.0,
            "close_stable_cycles": 0,
            "last_updated": None,
        }

    def _compute_start_offset(cid: str, v_st: dict[str, Any]) -> float:
        prof = _peek_trv_profile(cid)
        learned_open = round(float(prof.get("open_offset", 0.0) or 0.0), 1)
        learned_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
        stable_cycles = int(prof.get("stable_cycles", 0) or 0)
        if learned_open > 0.0 or learned_hold > 0.0:
            if (
                learned_hold <= 0.0
                and learned_open > unlearned_initial_boost
                and stable_cycles >= IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES
                and not v_st.get("fallback_locked")
            ):
                v_st["downward_probing"] = "open"
                base_start = round(max(0.0, learned_open - IDLE_CORRECTION_STEP_INCREMENT), 1)
            else:
                base_start = round(max(learned_open, learned_hold, idle_correction_boost_cfg), 1)
        else:
            base_start = unlearned_initial_boost
        return min(max_boost, max(0.1, base_start))

    def _compute_close_start_offset(cid: str, v_st: dict[str, Any]) -> float:
        prof = _peek_trv_profile(cid)
        learned_close = round(float(prof.get("close_offset", 0.0) or 0.0), 1)
        learned_close_hold = round(float(prof.get("close_hold_offset", 0.0) or 0.0), 1)
        close_stable_cycles = int(prof.get("close_stable_cycles", 0) or 0)
        if learned_close > 0.0 or learned_close_hold > 0.0:
            if (
                learned_close_hold <= 0.0
                and learned_close > unlearned_initial_boost
                and close_stable_cycles >= IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES
                and not v_st.get("fallback_locked")
            ):
                v_st["downward_probing"] = "close"
                base_start = round(max(0.0, learned_close - IDLE_CORRECTION_STEP_INCREMENT), 1)
            else:
                base_start = round(max(learned_close, learned_close_hold, idle_correction_boost_cfg), 1)
        else:
            base_start = unlearned_initial_boost
        return min(max_boost, max(0.1, base_start))

    def _finalize_cycle_learning() -> None:
        nonlocal profiles_dirty
        now_iso = _sensor_mod.dt_util.now().isoformat()
        for cid, v_st in list(dev_states.items()):
            if not isinstance(v_st, dict) or not v_st.get("had_heating"):
                continue
            if v_st.get("downward_probing") == "hold" and not v_st.get("fallback_occurred"):
                prof = get_trv_idle_correction_profile(domain_data, cid)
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
                    prof = get_trv_idle_correction_profile(domain_data, cid)
                    prof["stable_cycles"] = int(prof.get("stable_cycles", 0) or 0) + 1
                    prof["last_updated"] = now_iso
                    profiles_dirty = True

    def _finalize_idle_cycle_learning() -> None:
        nonlocal profiles_dirty
        now_iso = _sensor_mod.dt_util.now().isoformat()
        for cid, v_st in list(idle_dev_states.items()):
            if not isinstance(v_st, dict) or not v_st.get("had_idle"):
                continue
            if v_st.get("downward_probing") == "close_hold" and not v_st.get("fallback_occurred"):
                prof = get_trv_idle_correction_profile(domain_data, cid)
                confirmed_hold = round(
                    max(0.0, min(max_boost, float(v_st.get("probe_target_offset", 0.0) or 0.0))), 1
                )
                prof["close_hold_offset"] = confirmed_hold
                prof["close_stable_cycles"] = 0
                prof["last_updated"] = now_iso
                profiles_dirty = True
            elif not v_st.get("downward_probing") and not v_st.get("fallback_occurred"):
                peek_prof = _peek_trv_profile(cid)
                if float(peek_prof.get("close_offset", 0.0) or 0.0) > 0.0 or float(peek_prof.get("close_hold_offset", 0.0) or 0.0) > 0.0:
                    prof = get_trv_idle_correction_profile(domain_data, cid)
                    prof["close_stable_cycles"] = int(prof.get("close_stable_cycles", 0) or 0) + 1
                    prof["last_updated"] = now_iso
                    profiles_dirty = True

    if domain_data.get("idle_correction_heating") and not any(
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
                "next_escalate_at": now_mono + IDLE_CORRECTION_ESCALATION_SECONDS,
            })
            dev_states[cl_id] = st
    elif domain_data.get("idle_correction_heating_done") and not dev_states:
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
    for old_cid in list(idle_dev_states.keys()):
        if old_cid not in active_cl_ids:
            idle_dev_states.pop(old_cid, None)

    prev_heat_target = domain_data.get("idle_correction_heating_target")
    if prev_heat_target is not None and base_target_temp > prev_heat_target:
        for cid, v_state in dev_states.items():
            if isinstance(v_state, dict):
                v_state["done"] = False
                v_state["fallback_locked"] = False
                v_state["settle_until"] = None
                v_state["hold_settle_until"] = None
                if v_state.get("active"):
                    v_state["step"] = 0
                    v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS
                elif v_state.get("phase") in ("done", "holding"):
                    v_state["phase"] = "idle"
        domain_data["idle_correction_heating_done"] = False
        domain_data["idle_correction_heating_target"] = base_target_temp

    prev_idle_target = domain_data.get("idle_correction_target")
    if prev_idle_target is not None and abs(base_target_temp - float(prev_idle_target)) >= 0.05:
        for cid, v_state in idle_dev_states.items():
            if isinstance(v_state, dict):
                v_state["active"] = False
                v_state["done"] = False
                v_state["step"] = 0
                v_state["current_offset"] = 0.0
                v_state["fallback_locked"] = False
                v_state["settle_until"] = None
                v_state["hold_settle_until"] = None
                v_state["next_escalate_at"] = None
                v_state["phase"] = "idle"
        domain_data["idle_correction_active"] = False
        domain_data["idle_correction_done"] = False
        domain_data["idle_correction_target"] = base_target_temp

    if window_or_door_open or desired_hvac_action != "heating":
        if not window_or_door_open:
            _finalize_cycle_learning()
        reset_idle_correction(
            domain_data,
            reset_done=True,
            clear_target=True,
            reset_heating=True,
            reset_idle=False,
            clear_timer=False,
        )
        dev_states = domain_data.setdefault("idle_correction_heating_devices", {})

    if window_or_door_open or desired_hvac_action != "idle":
        if not window_or_door_open:
            _finalize_idle_cycle_learning()
        reset_idle_correction_direction(
            domain_data,
            reset_done=True,
            clear_target=True,
        )
        idle_dev_states = domain_data.setdefault("idle_correction_devices", {})

    if not window_or_door_open and desired_hvac_action == "heating":
        now_iso = _sensor_mod.dt_util.now().isoformat()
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
                        round(base_off + int(v_state.get("step", 0)) * IDLE_CORRECTION_STEP_INCREMENT, 1),
                    )
                    v_state["had_heating"] = True
                    v_state["last_working_offset"] = opened_off
                    v_state["active"] = False
                    v_state["done"] = True
                    v_state["step"] = 0
                    v_state["settle_until"] = None
                    v_state["hold_settle_until"] = None
                    domain_data["idle_correction_heating_target"] = base_target_temp

                    if raw_start is not None:
                        if v_state.get("downward_probing") == "open":
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
                            if int(v_state.get("step", 0)) == 0:
                                prof["open_offset"] = opened_off
                            else:
                                prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), opened_off)
                            prof["stable_cycles"] = 0
                            prof["last_updated"] = now_iso
                            profiles_dirty = True
                            v_state["downward_probing"] = None
                        elif float(prof.get("open_offset", 0.0) or 0.0) != opened_off:
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
                            prof["open_offset"] = max(float(prof.get("open_offset", 0.0) or 0.0), opened_off) if v_state.get("fallback_locked") else opened_off
                            prof["last_updated"] = now_iso
                            profiles_dirty = True

                    learned_hold = round(float(prof.get("hold_offset", 0.0) or 0.0), 1)
                    if v_state.get("fallback_locked"):
                        prof = get_trv_idle_correction_profile(domain_data, cl_id)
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
                        if int(prof.get("stable_cycles", 0) or 0) >= IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES:
                            probe_t = round(max(0.0, learned_hold - IDLE_CORRECTION_STEP_INCREMENT), 1)
                            v_state["phase"] = "probing_hold"
                            v_state["downward_probing"] = "hold"
                            v_state["probe_target_offset"] = probe_t
                            v_state["hold_offset"] = probe_t
                            v_state["current_offset"] = probe_t
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                        elif opened_off > learned_hold:
                            v_state["phase"] = "probing_hold"
                            v_state["probe_target_offset"] = learned_hold
                            v_state["hold_offset"] = learned_hold
                            v_state["current_offset"] = learned_hold
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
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
                        v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                elif not trv_blocked:
                    next_esc = v_state.get("next_escalate_at")
                    if next_esc is not None and now_mono >= float(next_esc):
                        cur_step = int(v_state.get("step", 0))
                        raw_start = v_state.get("start_offset")
                        base_off = float(raw_start) if raw_start is not None else unlearned_initial_boost
                        cur_boost_t = _boost_temp(base_off + cur_step * IDLE_CORRECTION_STEP_INCREMENT)
                        next_off = min(max_boost, round(base_off + (cur_step + 1) * IDLE_CORRECTION_STEP_INCREMENT, 1))
                        next_boost_t = _boost_temp(next_off)
                        if next_boost_t > cur_boost_t:
                            v_state["step"] = cur_step + 1
                            v_state["current_offset"] = next_off
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS
                            _LOGGER.info(
                                "Idle-Korrektur [%s]: Ventil noch '%s' nach %ds -> Erhöhe Anhebung (Stufe %d, +%.1f K) auf %.1f °C",
                                cl_id,
                                cur_act or "idle",
                                IDLE_CORRECTION_ESCALATION_SECONDS,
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
                                or (float(v_state.get("probe_target_offset", 0.0) or 0.0) + IDLE_CORRECTION_STEP_INCREMENT)
                            )
                        restored_off = round(
                            max(IDLE_CORRECTION_STEP_INCREMENT, min(max_boost, fallback_candidate)),
                            1,
                        )
                        prof = get_trv_idle_correction_profile(domain_data, cl_id)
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
                        v_state["hold_settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS
                        _LOGGER.info(
                            "Idle-Korrektur-Lerner [%s]: Rückfall auf '%s' bei +%.1f K erkannt -> Halte-Offset +%.1f K (%.1f °C) gelernt",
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
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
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
                            v_state["hold_settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS
                        elif now_mono >= float(hold_settle):
                            next_start = min(
                                max_boost,
                                round(float(v_state.get("hold_offset", 0.0) or 0.0) + IDLE_CORRECTION_STEP_INCREMENT, 1),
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
                                v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS

    elif not window_or_door_open and desired_hvac_action == "idle":
        now_iso = _sensor_mod.dt_util.now().isoformat()
        for cl_id, st_obj in available_devices:
            v_state = _ensure_idle_valve_state(cl_id)
            prof = _peek_trv_profile(cl_id)
            cur_act = str((st_obj.attributes or {}).get("hvac_action") or "").strip().lower()
            trv_blocked, _ = is_trv_in_error_or_backoff(domain_data, cl_id, now_mono)

            if v_state.get("active"):
                if cur_act in ("idle", "off"):
                    raw_start = v_state.get("start_offset")
                    base_off = float(raw_start) if raw_start is not None else unlearned_initial_boost
                    closed_off = min(
                        max_boost,
                        round(base_off + int(v_state.get("step", 0)) * IDLE_CORRECTION_STEP_INCREMENT, 1),
                    )
                    v_state["had_idle"] = True
                    v_state["last_working_offset"] = closed_off
                    v_state["active"] = False
                    v_state["done"] = True
                    v_state["step"] = 0
                    v_state["settle_until"] = None
                    v_state["hold_settle_until"] = None
                    domain_data["idle_correction_target"] = base_target_temp

                    if raw_start is not None:
                        if v_state.get("downward_probing") == "close":
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
                            if int(v_state.get("step", 0)) == 0:
                                prof["close_offset"] = closed_off
                            else:
                                prof["close_offset"] = max(float(prof.get("close_offset", 0.0) or 0.0), closed_off)
                            prof["close_stable_cycles"] = 0
                            prof["last_updated"] = now_iso
                            profiles_dirty = True
                            v_state["downward_probing"] = None
                        elif float(prof.get("close_offset", 0.0) or 0.0) != closed_off:
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
                            prof["close_offset"] = (
                                max(float(prof.get("close_offset", 0.0) or 0.0), closed_off)
                                if v_state.get("fallback_locked")
                                else closed_off
                            )
                            prof["last_updated"] = now_iso
                            profiles_dirty = True

                    learned_close_hold = round(float(prof.get("close_hold_offset", 0.0) or 0.0), 1)
                    if v_state.get("fallback_locked"):
                        prof = get_trv_idle_correction_profile(domain_data, cl_id)
                        new_hold = max(learned_close_hold, closed_off)
                        prof["close_hold_offset"] = new_hold
                        prof["close_offset"] = max(float(prof.get("close_offset", 0.0) or 0.0), new_hold)
                        prof["close_stable_cycles"] = 0
                        prof["last_updated"] = now_iso
                        profiles_dirty = True
                        v_state["phase"] = "close_holding"
                        v_state["hold_offset"] = new_hold
                        v_state["current_offset"] = new_hold
                        v_state["next_escalate_at"] = None
                    elif learned_close_hold > 0.0:
                        if int(prof.get("close_stable_cycles", 0) or 0) >= IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES:
                            probe_t = round(max(0.0, learned_close_hold - IDLE_CORRECTION_STEP_INCREMENT), 1)
                            v_state["phase"] = "probing_close_hold"
                            v_state["downward_probing"] = "close_hold"
                            v_state["probe_target_offset"] = probe_t
                            v_state["hold_offset"] = probe_t
                            v_state["current_offset"] = probe_t
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                        elif closed_off > learned_close_hold:
                            v_state["phase"] = "probing_close_hold"
                            v_state["probe_target_offset"] = learned_close_hold
                            v_state["hold_offset"] = learned_close_hold
                            v_state["current_offset"] = learned_close_hold
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                        else:
                            v_state["phase"] = "close_holding"
                            v_state["hold_offset"] = learned_close_hold
                            v_state["current_offset"] = learned_close_hold
                            v_state["next_escalate_at"] = None
                    else:
                        v_state["phase"] = "probing_close_hold"
                        v_state["probe_target_offset"] = 0.0
                        v_state["hold_offset"] = 0.0
                        v_state["current_offset"] = 0.0
                        v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                elif not trv_blocked:
                    next_esc = v_state.get("next_escalate_at")
                    if next_esc is not None and now_mono >= float(next_esc):
                        cur_step = int(v_state.get("step", 0))
                        raw_start = v_state.get("start_offset")
                        base_off = float(raw_start) if raw_start is not None else unlearned_initial_boost
                        cur_cool_t = _cool_offset_temp(base_off + cur_step * IDLE_CORRECTION_STEP_INCREMENT)
                        next_off = min(max_boost, round(base_off + (cur_step + 1) * IDLE_CORRECTION_STEP_INCREMENT, 1))
                        next_cool_t = _cool_offset_temp(next_off)
                        if next_cool_t < cur_cool_t:
                            v_state["step"] = cur_step + 1
                            v_state["current_offset"] = next_off
                            v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS
                            _LOGGER.info(
                                "Idle-Korrektur [%s]: Ventil noch '%s' nach %ds -> Erhöhe Absenkung (Stufe %d, -%.1f K) auf %.1f °C",
                                cl_id,
                                cur_act or "heating",
                                IDLE_CORRECTION_ESCALATION_SECONDS,
                                v_state["step"],
                                next_off,
                                next_cool_t,
                            )
                        else:
                            v_state["active"] = False
                            v_state["done"] = True
                            v_state["phase"] = "done"
                            v_state["step"] = 0
                            v_state["next_escalate_at"] = None

            elif v_state.get("phase") == "probing_close_hold":
                if not trv_blocked and cur_act == "heating":
                    cur_set_probe = (st_obj.attributes or {}).get("temperature")
                    expected_probe_t = _cool_offset_temp(float(v_state.get("probe_target_offset", 0.0) or 0.0))
                    probe_set_matches = True
                    if cur_set_probe is not None:
                        try:
                            probe_set_matches = abs(float(cur_set_probe) - expected_probe_t) < 0.05
                        except (ValueError, TypeError):
                            probe_set_matches = False
                    if probe_set_matches:
                        prior_hold = round(float(prof.get("close_hold_offset", 0.0) or 0.0), 1)
                        if v_state.get("downward_probing") == "close_hold" and prior_hold > 0.0:
                            fallback_candidate = prior_hold
                        else:
                            fallback_candidate = float(
                                v_state.get("last_working_offset")
                                or (float(v_state.get("probe_target_offset", 0.0) or 0.0) + IDLE_CORRECTION_STEP_INCREMENT)
                            )
                        restored_off = round(
                            max(IDLE_CORRECTION_STEP_INCREMENT, min(max_boost, fallback_candidate)),
                            1,
                        )
                        prof = get_trv_idle_correction_profile(domain_data, cl_id)
                        prof["close_hold_offset"] = restored_off
                        prof["close_offset"] = max(float(prof.get("close_offset", 0.0) or 0.0), restored_off)
                        prof["close_stable_cycles"] = 0
                        prof["last_updated"] = now_iso
                        profiles_dirty = True
                        v_state["phase"] = "close_holding"
                        v_state["hold_offset"] = restored_off
                        v_state["current_offset"] = restored_off
                        v_state["fallback_locked"] = True
                        v_state["fallback_occurred"] = True
                        v_state["downward_probing"] = None
                        v_state["next_escalate_at"] = None
                        v_state["hold_settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS
                        _LOGGER.info(
                            "Idle-Korrektur-Lerner [%s]: Rückfall auf '%s' bei -%.1f K erkannt -> Halte-Offset -%.1f K (%.1f °C) gelernt",
                            cl_id,
                            cur_act,
                            float(v_state.get("probe_target_offset", 0.0) or 0.0),
                            restored_off,
                            _cool_offset_temp(restored_off),
                        )
                elif cur_act in ("idle", "off"):
                    v_state["had_idle"] = True
                    v_state["last_working_offset"] = round(float(v_state.get("probe_target_offset", 0.0) or 0.0), 1)
                    next_obs = v_state.get("next_escalate_at")
                    if next_obs is not None and now_mono >= float(next_obs):
                        confirmed_hold = round(float(v_state.get("probe_target_offset", 0.0) or 0.0), 1)
                        if v_state.get("downward_probing") == "close_hold" or float(prof.get("close_hold_offset", 0.0) or 0.0) != confirmed_hold:
                            prof = get_trv_idle_correction_profile(domain_data, cl_id)
                            prof["close_hold_offset"] = confirmed_hold
                            if v_state.get("downward_probing") == "close_hold":
                                prof["close_stable_cycles"] = 0
                            prof["last_updated"] = now_iso
                            profiles_dirty = True
                        v_state["phase"] = "close_holding"
                        v_state["hold_offset"] = confirmed_hold
                        v_state["current_offset"] = confirmed_hold
                        v_state["downward_probing"] = None
                        v_state["next_escalate_at"] = None
                        v_state["hold_settle_until"] = None

            elif v_state.get("phase") == "close_holding":
                if cur_act in ("idle", "off"):
                    v_state["had_idle"] = True
                    v_state["last_working_offset"] = round(float(v_state.get("hold_offset", 0.0) or 0.0), 1)
                    v_state["hold_settle_until"] = None
                elif not trv_blocked and cur_act == "heating":
                    cur_set = (st_obj.attributes or {}).get("temperature")
                    expected_t = _cool_offset_temp(float(v_state.get("hold_offset", 0.0) or 0.0))
                    set_matches = False
                    if cur_set is not None:
                        try:
                            set_matches = abs(float(cur_set) - expected_t) < 0.05
                        except (ValueError, TypeError):
                            pass
                    if set_matches:
                        hold_settle = v_state.get("hold_settle_until")
                        if hold_settle is None:
                            v_state["hold_settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS
                        elif now_mono >= float(hold_settle):
                            next_start = min(
                                max_boost,
                                round(float(v_state.get("hold_offset", 0.0) or 0.0) + IDLE_CORRECTION_STEP_INCREMENT, 1),
                            )
                            if next_start > float(v_state.get("hold_offset", 0.0) or 0.0):
                                v_state["phase"] = "probing_close"
                                v_state["active"] = True
                                v_state["done"] = False
                                v_state["step"] = 0
                                v_state["start_offset"] = next_start
                                v_state["current_offset"] = next_start
                                v_state["fallback_locked"] = True
                                v_state["fallback_occurred"] = True
                                v_state["hold_settle_until"] = None
                                v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS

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

                if v_state.get("active"):
                    desired_temp = _boost_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                    temp_log_ctx = (
                        f"Idle-Korrektur-Phase: probing_open (Stufe {int(v_state.get('step', 0))}, "
                        f"+{float(v_state.get('current_offset', 0.0) or 0.0):.1f} K)"
                    )
                elif v_state.get("phase") in ("probing_hold", "holding"):
                    desired_temp = _boost_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                    temp_log_ctx = (
                        f"Idle-Korrektur-Phase: {v_state.get('phase')} "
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
                    v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS
                    desired_temp = _boost_temp(s_off)
                    temp_log_ctx = f"Idle-Korrektur-Phase: probing_open (Stufe 0, +{s_off:.1f} K)"
                    domain_data["idle_correction_heating_target"] = base_target_temp
                elif (
                    v_state.get("phase") == "idle"
                    and cur_act == "heating"
                    and learned_hold > 0.0
                ):
                    v_state["had_heating"] = True
                    v_state["done"] = True
                    v_state["settle_until"] = None
                    v_state["last_working_offset"] = learned_hold
                    if int(prof.get("stable_cycles", 0) or 0) >= IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES:
                        probe_t = round(max(0.0, learned_hold - IDLE_CORRECTION_STEP_INCREMENT), 1)
                        v_state["phase"] = "probing_hold"
                        v_state["downward_probing"] = "hold"
                        v_state["probe_target_offset"] = probe_t
                        v_state["hold_offset"] = probe_t
                        v_state["current_offset"] = probe_t
                        v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_HOLD_OBSERVE_SECONDS
                        desired_temp = _boost_temp(probe_t)
                        temp_log_ctx = f"Idle-Korrektur-Phase: probing_hold (+{probe_t:.1f} K)"
                    else:
                        v_state["phase"] = "holding"
                        v_state["hold_offset"] = learned_hold
                        v_state["current_offset"] = learned_hold
                        desired_temp = _boost_temp(learned_hold)
                        temp_log_ctx = f"Idle-Korrektur-Phase: holding (+{learned_hold:.1f} K)"
                elif (
                    mode_dispatch_ok
                    and not trv_blocked
                    and desired_temp == base_target_temp
                    and not is_opp_deadband
                    and not has_learned_offset
                    and not cur_set_matches_base
                    and v_state.get("settle_until") is None
                ):
                    v_state["settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS

                t_res = await _async_sync_direct_temp(
                    cl_id,
                    st_obj,
                    desired_temp,
                    log_context=temp_log_ctx,
                )
                if not t_res.get("ok", True) and v_state.get("active") and not v_state.get("had_heating"):
                    v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS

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
            mode_dispatch_ok = True
            if cur_trv_mode == "off" and not window_or_door_open:
                target_mode = saved_mode or get_target_hvac_mode(st_obj)
                reason = (
                    "Fenster wieder geschlossen"
                    if saved_mode
                    else "Im Heizmodus halten (Hysterese: idle)"
                )
                m_res = await _async_set_direct_hvac(cl_id, target_mode, reason)
                mode_dispatch_ok = bool(m_res.get("ok", True))
            else:
                confirm_trv_mode_synced(domain_data, cl_id, cur_trv_mode)

            if cur_trv_mode == "off" and window_or_door_open:
                return

            if window_or_door_open or desired_hvac_action != "idle":
                await _async_sync_direct_temp(cl_id, st_obj, base_target_temp)
                return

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

            v_state = _ensure_idle_valve_state(cl_id)
            if cur_act in ("idle", "off"):
                v_state["settle_until"] = None
            trv_blocked, _ = is_trv_in_error_or_backoff(domain_data, cl_id, now_mono)
            settle_until = v_state.get("settle_until")
            settle_elapsed = settle_until is not None and now_mono >= float(settle_until)
            desired_temp = base_target_temp
            temp_log_ctx: str | None = None

            if v_state.get("active"):
                desired_temp = _cool_offset_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                temp_log_ctx = (
                    f"Idle-Korrektur-Phase: probing_close (Stufe {int(v_state.get('step', 0))}, "
                    f"-{float(v_state.get('current_offset', 0.0) or 0.0):.1f} K)"
                )
            elif v_state.get("phase") in ("probing_close_hold", "close_holding"):
                desired_temp = _cool_offset_temp(float(v_state.get("current_offset", 0.0) or 0.0))
                temp_log_ctx = (
                    f"Idle-Korrektur-Phase: {v_state.get('phase')} "
                    f"(-{float(v_state.get('current_offset', 0.0) or 0.0):.1f} K)"
                )
            elif (
                mode_dispatch_ok
                and not trv_blocked
                and not v_state.get("done", False)
                and cur_act == "heating"
            ):
                if cur_set_matches_base and settle_elapsed:
                    s_off = _compute_close_start_offset(cl_id, v_state)
                    v_state["phase"] = "probing_close"
                    v_state["active"] = True
                    v_state["done"] = False
                    v_state["step"] = 0
                    v_state["start_offset"] = s_off
                    v_state["current_offset"] = s_off
                    v_state["settle_until"] = None
                    v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS
                    desired_temp = _cool_offset_temp(s_off)
                    temp_log_ctx = f"Idle-Korrektur-Phase: probing_close (Stufe 0, -{s_off:.1f} K)"
                    domain_data["idle_correction_target"] = base_target_temp
                elif v_state.get("settle_until") is None:
                    v_state["settle_until"] = now_mono + IDLE_CORRECTION_SETTLE_SECONDS

            t_res = await _async_sync_direct_temp(
                cl_id,
                st_obj,
                desired_temp,
                log_context=temp_log_ctx,
            )
            if not t_res.get("ok", True) and v_state.get("active") and not v_state.get("had_idle"):
                v_state["next_escalate_at"] = now_mono + IDLE_CORRECTION_ESCALATION_SECONDS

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
                    {"idle_correction_trv_profiles": normalize_idle_correction_trv_profiles(trv_profiles)}
                )
                if inspect.isawaitable(save_res):
                    await save_res
            except Exception as err:
                _LOGGER.debug("Fehler beim Speichern der TRV-Idle-Korrektur-Profile: %s", err)

    await _async_persist_window_state_if_changed()

    any_active = any(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("active", False)
        for cid, _ in available_devices
    )
    all_done = bool(available_devices) and all(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("done", False)
        for cid, _ in available_devices
    )
    domain_data["idle_correction_heating"] = any_active
    domain_data["idle_correction_heating_done"] = (not any_active) and all_done
    if any_active or any(
        isinstance(dev_states.get(cid), dict) and dev_states[cid].get("done", False)
        for cid, _ in available_devices
    ):
        domain_data["idle_correction_heating_target"] = base_target_temp

    any_idle_active = any(
        isinstance(idle_dev_states.get(cid), dict) and idle_dev_states[cid].get("active", False)
        for cid, _ in available_devices
    )
    all_idle_done = bool(available_devices) and all(
        isinstance(idle_dev_states.get(cid), dict) and idle_dev_states[cid].get("done", False)
        for cid, _ in available_devices
    )
    domain_data["idle_correction_active"] = any_idle_active
    domain_data["idle_correction_done"] = (not any_idle_active) and all_idle_done
    if any_idle_active or any(
        isinstance(idle_dev_states.get(cid), dict) and idle_dev_states[cid].get("done", False)
        for cid, _ in available_devices
    ):
        domain_data["idle_correction_target"] = base_target_temp

    next_deadlines: list[float] = []
    for cid, _ in available_devices:
        vst = dev_states.get(cid)
        if isinstance(vst, dict):
            if (vst.get("active") or vst.get("phase") == "probing_hold") and vst.get("next_escalate_at") is not None:
                next_deadlines.append(float(vst["next_escalate_at"]))
            if vst.get("phase") == "idle" and vst.get("settle_until") is not None and float(vst["settle_until"]) > now_mono:
                next_deadlines.append(float(vst["settle_until"]))
            if vst.get("phase") == "holding" and vst.get("hold_settle_until") is not None and float(vst["hold_settle_until"]) > now_mono:
                next_deadlines.append(float(vst["hold_settle_until"]))

        ivst = idle_dev_states.get(cid)
        if isinstance(ivst, dict):
            if (ivst.get("active") or ivst.get("phase") == "probing_close_hold") and ivst.get("next_escalate_at") is not None:
                next_deadlines.append(float(ivst["next_escalate_at"]))
            if ivst.get("phase") == "idle" and ivst.get("settle_until") is not None and float(ivst["settle_until"]) > now_mono:
                next_deadlines.append(float(ivst["settle_until"]))
            if ivst.get("phase") == "close_holding" and ivst.get("hold_settle_until") is not None and float(ivst["hold_settle_until"]) > now_mono:
                next_deadlines.append(float(ivst["hold_settle_until"]))

    if next_deadlines and callable(schedule_idle_correction_fn):
        schedule_idle_correction_fn(max(1.0, min(next_deadlines) - now_mono))
    else:
        clear_idle_correction_timer(domain_data)

    next_trv_retry = get_next_trv_retry_at(domain_data, now_mono)
    if next_trv_retry is not None and callable(schedule_retry_fn):
        schedule_retry_fn(max(1.0, next_trv_retry - now_mono))
    else:
        clear_trv_retry_timer(domain_data)
