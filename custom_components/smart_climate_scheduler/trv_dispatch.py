"""Geschützter, sequenzieller Per-Thermostat-Dispatcher für Smart Climate Scheduler."""
from __future__ import annotations

import asyncio
import inspect
import logging
import time as time_mod
from typing import Any

from .const import (
    TRV_BACKOFF_SCHEDULE_SECONDS,
    TRV_MAX_CONSECUTIVE_FAILURES,
    TRV_SAME_COMMAND_COOLDOWN_SECONDS,
    TRV_SERVICE_CALL_TIMEOUT_SECONDS,
)

_LOGGER = logging.getLogger(__name__)


def _default_trv_dispatch_state() -> dict[str, Any]:
    return {
        "last_seen_available": True,
        "mode_target": None,
        "mode_sent_ts": None,
        "mode_retry_count": 0,
        "mode_next_retry_at": None,
        "mode_max_retries_reached": False,
        "temp_target": None,
        "temp_sent_ts": None,
        "temp_retry_count": 0,
        "temp_next_retry_at": None,
        "temp_max_retries_reached": False,
        "last_error": None,
        "last_error_ts": None,
    }


def get_trv_dispatch_state(domain_data: dict[str, Any], cl_id: str) -> dict[str, Any]:
    """Liefert (oder initialisiert) den Dispatch-Zustand für ein einzelnes physisches Thermostat."""
    store = domain_data.setdefault("_trv_dispatch", {})
    if not isinstance(store, dict):
        store = {}
        domain_data["_trv_dispatch"] = store
    st = store.get(cl_id)
    if not isinstance(st, dict):
        st = _default_trv_dispatch_state()
        store[cl_id] = st
    else:
        for k, dv in _default_trv_dispatch_state().items():
            st.setdefault(k, dv)
    return st


def _get_trv_lock(domain_data: dict[str, Any], cl_id: str) -> asyncio.Lock:
    """Liefert ein Pro-TRV asyncio.Lock passend zum aktuellen Event-Loop."""
    locks = domain_data.setdefault("_trv_dispatch_locks", {})
    if not isinstance(locks, dict):
        locks = {}
        domain_data["_trv_dispatch_locks"] = locks
    try:
        cur_loop = asyncio.get_running_loop()
    except RuntimeError:
        cur_loop = None

    entry = locks.get(cl_id)
    if isinstance(entry, tuple) and len(entry) == 2:
        saved_loop, lock_obj = entry
        if saved_loop is cur_loop and isinstance(lock_obj, asyncio.Lock):
            return lock_obj
    lock_obj = asyncio.Lock()
    locks[cl_id] = (cur_loop, lock_obj)
    return lock_obj


def _reset_mode_tracking(st: dict[str, Any], target_mode: str | None = None) -> None:
    st["mode_target"] = target_mode
    st["mode_sent_ts"] = None
    st["mode_retry_count"] = 0
    st["mode_next_retry_at"] = None
    st["mode_max_retries_reached"] = False


def _reset_temp_tracking(st: dict[str, Any], target_temp: float | None = None) -> None:
    st["temp_target"] = target_temp
    st["temp_sent_ts"] = None
    st["temp_retry_count"] = 0
    st["temp_next_retry_at"] = None
    st["temp_max_retries_reached"] = False


def reset_trv_dispatch_state(domain_data: dict[str, Any] | None, cl_id: str | None = None) -> None:
    """Setzt Cooldown & Backoff für ein einzelnes TRV oder alle TRVs eines Raums zurück."""
    if not isinstance(domain_data, dict):
        return
    store = domain_data.get("_trv_dispatch")
    if not isinstance(store, dict):
        return
    targets = [cl_id] if cl_id else list(store.keys())
    for cid in targets:
        st = store.get(cid)
        if isinstance(st, dict):
            _reset_mode_tracking(st, None)
            _reset_temp_tracking(st, None)
            st["last_error"] = None
            st["last_error_ts"] = None


def clear_trv_retry_timer(domain_data: dict[str, Any] | None) -> None:
    """Bricht einen geplanten TRV-Backoff-Wiederholungstimer sauber ab."""
    if not isinstance(domain_data, dict):
        return
    handle = domain_data.pop("_trv_retry_timer_handle", None)
    if handle is not None:
        if callable(handle):
            try:
                handle()
            except Exception:
                pass
        elif hasattr(handle, "cancel"):
            try:
                handle.cancel()
            except Exception:
                pass


def mark_trv_availability(
    domain_data: dict[str, Any] | None,
    cl_id: str,
    *,
    available: bool,
) -> bool:
    """Aktualisiert die Verfügbarkeit; Rückkehr aus unavailable setzt Cooldown/Backoff zurück."""
    if not isinstance(domain_data, dict):
        return False
    st = get_trv_dispatch_state(domain_data, cl_id)
    prev = bool(st.get("last_seen_available", True))
    st["last_seen_available"] = bool(available)
    if available and not prev:
        _reset_mode_tracking(st, None)
        _reset_temp_tracking(st, None)
        st["last_error"] = None
        st["last_error_ts"] = None
        return True
    return False


def confirm_trv_temp_synced(domain_data: dict[str, Any] | None, cl_id: str, confirmed_temp: float) -> None:
    """Löscht aktive Fehler-/Retry-Zähler wenn das TRV den Zielwert bestätigt (behält aber Cooldown-Timestamp)."""
    if not isinstance(domain_data, dict):
        return
    st = get_trv_dispatch_state(domain_data, cl_id)
    cur_target = st.get("temp_target")
    if cur_target is not None and abs(float(cur_target) - float(confirmed_temp)) < 0.05:
        st["temp_retry_count"] = 0
        st["temp_next_retry_at"] = None
        st["temp_max_retries_reached"] = False


def confirm_trv_mode_synced(domain_data: dict[str, Any] | None, cl_id: str, confirmed_mode: str) -> None:
    """Löscht aktive Modus-Fehlerzähler wenn das TRV den Zielmodus bestätigt."""
    if not isinstance(domain_data, dict):
        return
    st = get_trv_dispatch_state(domain_data, cl_id)
    if st.get("mode_target") == str(confirmed_mode or "").strip().lower():
        st["mode_retry_count"] = 0
        st["mode_next_retry_at"] = None
        st["mode_max_retries_reached"] = False


def is_trv_in_error_or_backoff(
    domain_data: dict[str, Any] | None,
    cl_id: str,
    now_mono: float | None = None,
) -> tuple[bool, float | None]:
    """Prüft, ob für ein TRV aktuell ein Fehler-Backoff oder Max-Retry-Stopp greift."""
    if not isinstance(domain_data, dict):
        return False, None
    store = domain_data.get("_trv_dispatch")
    if not isinstance(store, dict):
        return False, None
    st = store.get(cl_id)
    if not isinstance(st, dict):
        return False, None
    now_m = time_mod.monotonic() if now_mono is None else float(now_mono)

    if st.get("mode_max_retries_reached") or st.get("temp_max_retries_reached"):
        return True, None

    deadlines: list[float] = []
    for retry_cnt_key, next_key in (
        ("mode_retry_count", "mode_next_retry_at"),
        ("temp_retry_count", "temp_next_retry_at"),
    ):
        if int(st.get(retry_cnt_key, 0) or 0) > 0:
            nxt = st.get(next_key)
            if nxt is not None and float(nxt) > now_m:
                deadlines.append(float(nxt))
    if deadlines:
        return True, min(deadlines)
    return False, None


def get_next_trv_retry_at(domain_data: dict[str, Any] | None, now_mono: float | None = None) -> float | None:
    """Liefert den nächsten anstehenden Backoff-Retry-Zeitpunkt über alle TRVs eines Raums."""
    if not isinstance(domain_data, dict):
        return None
    store = domain_data.get("_trv_dispatch")
    if not isinstance(store, dict):
        return None
    now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
    candidates: list[float] = []
    for st in store.values():
        if not isinstance(st, dict):
            continue
        if not st.get("mode_max_retries_reached") and int(st.get("mode_retry_count", 0) or 0) > 0:
            m_nxt = st.get("mode_next_retry_at")
            if m_nxt is not None and float(m_nxt) > now_m:
                candidates.append(float(m_nxt))
        if not st.get("temp_max_retries_reached") and int(st.get("temp_retry_count", 0) or 0) > 0:
            t_nxt = st.get("temp_next_retry_at")
            if t_nxt is not None and float(t_nxt) > now_m:
                candidates.append(float(t_nxt))
    return min(candidates) if candidates else None


def _compute_backoff_delay(failure_count: int) -> float:
    idx = min(max(0, int(failure_count) - 1), len(TRV_BACKOFF_SCHEDULE_SECONDS) - 1)
    return float(TRV_BACKOFF_SCHEDULE_SECONDS[idx])


async def _async_execute_climate_service(
    hass: Any,
    cl_id: str,
    service_name: str,
    service_data: dict[str, Any],
) -> None:
    services = getattr(hass, "services", None)
    if not services or not hasattr(services, "async_call"):
        return
    res = services.async_call(
        "climate",
        service_name,
        service_data=service_data,
        target={"entity_id": cl_id},
        blocking=True,
    )
    if inspect.isawaitable(res):
        await asyncio.wait_for(res, timeout=TRV_SERVICE_CALL_TIMEOUT_SECONDS)


async def async_dispatch_trv_hvac_mode(
    hass: Any,
    entry_name: str,
    domain_data: dict[str, Any],
    cl_id: str,
    mode_str: str,
    *,
    reason_text: str | None = None,
    now_mono: float | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Sendet einen HVAC-Modus sequenziell pro TRV mit 60s-Cooldown und begrenztem Backoff."""
    clean_mode = str(mode_str or "").strip().lower()
    if not clean_mode:
        return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}

    lock = _get_trv_lock(domain_data, cl_id)
    async with lock:
        now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
        st = get_trv_dispatch_state(domain_data, cl_id)

        if st.get("mode_target") != clean_mode:
            _reset_mode_tracking(st, clean_mode)

        if st.get("mode_max_retries_reached"):
            return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": None}

        next_retry = st.get("mode_next_retry_at")
        if next_retry is not None and now_m < float(next_retry):
            return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": float(next_retry)}

        last_ts = st.get("mode_sent_ts")
        if last_ts is not None and (now_m - float(last_ts)) < TRV_SAME_COMMAND_COOLDOWN_SECONDS:
            return {
                "sent": False,
                "ok": True,
                "error": False,
                "throttled": True,
                "retry_at": float(last_ts) + TRV_SAME_COMMAND_COOLDOWN_SECONDS,
            }

        is_retry_unconfirmed = last_ts is not None
        if reason_text:
            _LOGGER.info("Automatik [%s]: %s -> Schalte Thermostat auf '%s'", cl_id, reason_text, clean_mode)

        try:
            await _async_execute_climate_service(hass, cl_id, "set_hvac_mode", {"hvac_mode": clean_mode})
        except Exception as err:
            fail_count = int(st.get("mode_retry_count", 0) or 0) + 1
            st["mode_retry_count"] = fail_count
            st["mode_sent_ts"] = now_m
            st["last_error"] = str(err)
            st["last_error_ts"] = now_m
            delay = _compute_backoff_delay(fail_count)
            next_at = now_m + delay
            st["mode_next_retry_at"] = next_at
            log = logger or _LOGGER
            if fail_count >= TRV_MAX_CONSECUTIVE_FAILURES:
                st["mode_max_retries_reached"] = True
                log.error(
                    "Fehler beim Schalten ('%s') von '%s' [%s]: nach %d Fehlversuchen pausiert (%s)",
                    clean_mode,
                    cl_id,
                    entry_name,
                    fail_count,
                    err,
                )
            else:
                log.error(
                    "Fehler beim Schalten ('%s') von '%s' [%s] (Versuch %d/%d, nächster in %ds): %s",
                    clean_mode,
                    cl_id,
                    entry_name,
                    fail_count,
                    TRV_MAX_CONSECUTIVE_FAILURES,
                    int(delay),
                    err,
                )
            return {"sent": False, "ok": False, "error": True, "throttled": False, "retry_at": next_at}

        st["mode_sent_ts"] = now_m
        st["last_error"] = None
        if is_retry_unconfirmed:
            next_cnt = int(st.get("mode_retry_count", 0) or 0) + 1
            st["mode_retry_count"] = next_cnt
            delay = _compute_backoff_delay(next_cnt)
            next_at = now_m + delay
            st["mode_next_retry_at"] = next_at
            if next_cnt >= TRV_MAX_CONSECUTIVE_FAILURES - 1:
                # 1 initial + 3 retries = 4 attempts total
                st["mode_max_retries_reached"] = True
            return {"sent": True, "ok": True, "error": False, "throttled": False, "retry_at": next_at}

        st["mode_next_retry_at"] = now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS
        return {
            "sent": True,
            "ok": True,
            "error": False,
            "throttled": False,
            "retry_at": now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS,
        }


async def async_dispatch_trv_temperature(
    hass: Any,
    entry_name: str,
    domain_data: dict[str, Any],
    cl_id: str,
    desired_t: float,
    *,
    cur_set: Any = None,
    target_preset: str | None = None,
    log_context: str | None = None,
    now_mono: float | None = None,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Sendet eine Zieltemperatur sequenziell pro TRV mit 60s-Cooldown und begrenztem Backoff."""
    desired_round = round(float(desired_t), 1)
    lock = _get_trv_lock(domain_data, cl_id)
    async with lock:
        now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
        st = get_trv_dispatch_state(domain_data, cl_id)

        prev_target = st.get("temp_target")
        if prev_target is None or abs(float(prev_target) - desired_round) >= 0.05:
            _reset_temp_tracking(st, desired_round)

        if st.get("temp_max_retries_reached"):
            return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": None}

        next_retry = st.get("temp_next_retry_at")
        if next_retry is not None and now_m < float(next_retry):
            return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": float(next_retry)}

        last_ts = st.get("temp_sent_ts")
        if last_ts is not None and (now_m - float(last_ts)) < TRV_SAME_COMMAND_COOLDOWN_SECONDS:
            return {
                "sent": False,
                "ok": True,
                "error": False,
                "throttled": True,
                "retry_at": float(last_ts) + TRV_SAME_COMMAND_COOLDOWN_SECONDS,
            }

        is_retry_unconfirmed = last_ts is not None
        if log_context:
            _LOGGER.info(
                "Automatik [%s]: Setze Zieltemperatur %.1f °C (bisher: %s °C, Preset: '%s', %s)",
                cl_id,
                desired_round,
                cur_set,
                target_preset or "-",
                log_context,
            )
        else:
            _LOGGER.info(
                "Automatik [%s]: Setze Zieltemperatur %.1f °C (bisher: %s °C, Preset: '%s')",
                cl_id,
                desired_round,
                cur_set,
                target_preset or "-",
            )

        try:
            await _async_execute_climate_service(hass, cl_id, "set_temperature", {"temperature": desired_round})
        except Exception as err:
            fail_count = int(st.get("temp_retry_count", 0) or 0) + 1
            st["temp_retry_count"] = fail_count
            st["temp_sent_ts"] = now_m
            st["last_error"] = str(err)
            st["last_error_ts"] = now_m
            delay = _compute_backoff_delay(fail_count)
            next_at = now_m + delay
            st["temp_next_retry_at"] = next_at
            log = logger or _LOGGER
            if fail_count >= TRV_MAX_CONSECUTIVE_FAILURES:
                st["temp_max_retries_reached"] = True
                log.error(
                    "Fehler beim Setzen der Zieltemperatur %.1f °C auf '%s' [%s]: nach %d Fehlversuchen pausiert (%s)",
                    desired_round,
                    cl_id,
                    entry_name,
                    fail_count,
                    err,
                )
            else:
                log.error(
                    "Fehler beim Setzen der Zieltemperatur %.1f °C auf '%s' [%s] (Versuch %d/%d, nächster in %ds): %s",
                    desired_round,
                    cl_id,
                    entry_name,
                    fail_count,
                    TRV_MAX_CONSECUTIVE_FAILURES,
                    int(delay),
                    err,
                )
            return {"sent": False, "ok": False, "error": True, "throttled": False, "retry_at": next_at}

        st["temp_sent_ts"] = now_m
        st["last_error"] = None
        if is_retry_unconfirmed:
            next_cnt = int(st.get("temp_retry_count", 0) or 0) + 1
            st["temp_retry_count"] = next_cnt
            delay = _compute_backoff_delay(next_cnt)
            next_at = now_m + delay
            st["temp_next_retry_at"] = next_at
            if next_cnt >= TRV_MAX_CONSECUTIVE_FAILURES - 1:
                st["temp_max_retries_reached"] = True
            return {"sent": True, "ok": True, "error": False, "throttled": False, "retry_at": next_at}

        st["temp_next_retry_at"] = now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS
        return {
            "sent": True,
            "ok": True,
            "error": False,
            "throttled": False,
            "retry_at": now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS,
        }
