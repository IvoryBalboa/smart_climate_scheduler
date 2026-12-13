"""External temperature sync and burner-sensor health helpers for Smart Climate Scheduler."""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant

from .const import (
    CONF_CLIMATE_ENTITY,
    DOMAIN,
    TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS,
    TRV_EXTERNAL_TEMP_MAX_VALUE,
    TRV_EXTERNAL_TEMP_MIN_VALUE,
)
from .helpers import (
    get_climate_entities,
    get_room_temp_ema_minutes,
    get_room_temp_sensor,
    get_sync_external_temp_config,
    is_hass_starting,
    is_in_startup_grace,
    resolve_external_temp_number_targets,
    round_temp_half_up,
    update_room_temp_ema_state,
)
from .trv_dispatch import (
    async_dispatch_trv_external_temperature,
    clear_trv_ext_temp_timer,
    get_next_ext_temp_wakeup_delay,
)

_LOGGER = logging.getLogger("custom_components.smart_climate_scheduler.sensor")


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
    from . import sensor as _sensor_mod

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
        now_mono = _sensor_mod.time_mod.monotonic()
        now_dt = _sensor_mod.dt_util.utcnow()
        ema_minutes = get_room_temp_ema_minutes(config_entry)
        temp_info = update_room_temp_ema_state(
            domain_data,
            room_temp_val,
            room_temp_sensor,
            ema_minutes,
            now_mono=now_mono,
            advance_ema=True,
        )
        sync_temp_val = float(temp_info["effective_temp"])
        domain_data["_last_ext_temp_sync_diag"] = {
            "raw_temp": temp_info["raw_temp"],
            "synced_temp": round_temp_half_up(sync_temp_val),
            "ema_active": temp_info["ema_active"],
            "ema_minutes": ema_minutes,
        }
        if len(targets) > 1:
            await asyncio.gather(
                *(
                    async_dispatch_trv_external_temperature(
                        hass,
                        entry_name,
                        domain_data,
                        target["lock_id"],
                        target["number_entity"],
                        sync_temp_val,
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
                sync_temp_val,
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
    from . import sensor as _sensor_mod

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

    now_mono = _sensor_mod.time_mod.monotonic()
    ema_minutes = get_room_temp_ema_minutes(config_entry)
    temp_info = update_room_temp_ema_state(
        domain_data,
        room_temp_val,
        room_temp_sensor,
        ema_minutes,
        now_mono=now_mono,
        advance_ema=False,
    )
    raw_round = round_temp_half_up(float(temp_info["effective_temp"]))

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
    from . import sensor as _sensor_mod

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
                await _sensor_mod.async_sync_external_temperature_to_trvs(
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
