"""Geschützter, sequenzieller Per-Thermostat-Dispatcher für Smart Climate Scheduler."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
import inspect
import logging
import math
import time as time_mod
from typing import Any

try:
    from homeassistant.const import UnitOfTemperature
except Exception:  # pragma: no cover - Test-Umgebung ohne HA
    class UnitOfTemperature:  # type: ignore[no-redef]
        CELSIUS = "°C"
        FAHRENHEIT = "°F"
        KELVIN = "K"

try:
    from homeassistant.util import dt as dt_util
except Exception:  # pragma: no cover - Test-Umgebung ohne HA
    dt_util = None  # type: ignore[assignment]

from .const import (
    TRV_BACKOFF_SCHEDULE_SECONDS,
    TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS,
    TRV_EXTERNAL_TEMP_MAX_VALUE,
    TRV_EXTERNAL_TEMP_MIN_VALUE,
    TRV_HALF_OPEN_RETRY_SECONDS,
    TRV_MAX_CONSECUTIVE_FAILURES,
    TRV_SAME_COMMAND_COOLDOWN_SECONDS,
    TRV_SERVICE_CALL_TIMEOUT_SECONDS,
)
from .helpers import (
    convert_from_celsius,
    convert_temperature,
    convert_to_celsius,
    get_ha_temperature_unit,
    normalize_temp_unit,
    round_temp_half_up,
)

_LOGGER = logging.getLogger(__name__)


def _default_trv_dispatch_state() -> dict[str, Any]:
    return {
        "last_seen_available": True,
        "mode_target": None,
        "mode_sent_ts": None,
        "mode_awaiting_confirm": False,
        "mode_retry_count": 0,
        "mode_next_retry_at": None,
        "mode_max_retries_reached": False,
        "mode_paused_at": None,
        "temp_target": None,
        "temp_sent_ts": None,
        "temp_awaiting_confirm": False,
        "temp_retry_count": 0,
        "temp_next_retry_at": None,
        "temp_max_retries_reached": False,
        "temp_paused_at": None,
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
    st["mode_awaiting_confirm"] = False
    st["mode_retry_count"] = 0
    st["mode_next_retry_at"] = None
    st["mode_max_retries_reached"] = False
    st["mode_paused_at"] = None


def _reset_temp_tracking(st: dict[str, Any], target_temp: float | None = None) -> None:
    st["temp_target"] = target_temp
    st["temp_sent_ts"] = None
    st["temp_awaiting_confirm"] = False
    st["temp_retry_count"] = 0
    st["temp_next_retry_at"] = None
    st["temp_max_retries_reached"] = False
    st["temp_paused_at"] = None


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
        st["temp_awaiting_confirm"] = False
        st["temp_retry_count"] = 0
        st["temp_next_retry_at"] = None
        st["temp_max_retries_reached"] = False
        st["temp_paused_at"] = None
        if not st.get("mode_max_retries_reached") and int(st.get("mode_retry_count", 0) or 0) == 0:
            st["last_error"] = None
            st["last_error_ts"] = None


def confirm_trv_mode_synced(domain_data: dict[str, Any] | None, cl_id: str, confirmed_mode: str) -> None:
    """Löscht aktive Modus-Fehlerzähler wenn das TRV den Zielmodus bestätigt."""
    if not isinstance(domain_data, dict):
        return
    st = get_trv_dispatch_state(domain_data, cl_id)
    if st.get("mode_target") == str(confirmed_mode or "").strip().lower():
        st["mode_awaiting_confirm"] = False
        st["mode_retry_count"] = 0
        st["mode_next_retry_at"] = None
        st["mode_max_retries_reached"] = False
        st["mode_paused_at"] = None
        if not st.get("temp_max_retries_reached") and int(st.get("temp_retry_count", 0) or 0) == 0:
            st["last_error"] = None
            st["last_error_ts"] = None


def is_trv_in_error_or_backoff(
    domain_data: dict[str, Any] | None,
    cl_id: str,
    now_mono: float | None = None,
) -> tuple[bool, float | None]:
    """Prüft, ob für ein TRV aktuell ein Fehler-Backoff oder eine 30-Min-Pause greift."""
    if not isinstance(domain_data, dict):
        return False, None
    store = domain_data.get("_trv_dispatch")
    if not isinstance(store, dict):
        return False, None
    st = store.get(cl_id)
    if not isinstance(st, dict):
        return False, None
    now_m = time_mod.monotonic() if now_mono is None else float(now_mono)

    deadlines: list[float] = []
    for max_key, paused_key, retry_cnt_key, next_key in (
        ("mode_max_retries_reached", "mode_paused_at", "mode_retry_count", "mode_next_retry_at"),
        ("temp_max_retries_reached", "temp_paused_at", "temp_retry_count", "temp_next_retry_at"),
    ):
        if st.get(max_key):
            paused_at = st.get(paused_key)
            if paused_at is None:
                return True, None
            half_open_at = float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
            if now_m < half_open_at:
                deadlines.append(half_open_at)
        elif int(st.get(retry_cnt_key, 0) or 0) > 0:
            nxt = st.get(next_key)
            if nxt is not None and float(nxt) > now_m:
                deadlines.append(float(nxt))
    if deadlines:
        return True, min(deadlines)
    return False, None


def get_next_trv_retry_at(domain_data: dict[str, Any] | None, now_mono: float | None = None) -> float | None:
    """Liefert den nächsten anstehenden Backoff- oder 30-Min-Half-Open-Zeitpunkt über alle TRVs eines Raums."""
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
        for max_key, paused_key, retry_cnt_key, next_key in (
            ("mode_max_retries_reached", "mode_paused_at", "mode_retry_count", "mode_next_retry_at"),
            ("temp_max_retries_reached", "temp_paused_at", "temp_retry_count", "temp_next_retry_at"),
        ):
            if st.get(max_key):
                paused_at = st.get(paused_key)
                if paused_at is not None:
                    half_open_at = float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
                    if half_open_at > now_m:
                        candidates.append(half_open_at)
            elif int(st.get(retry_cnt_key, 0) or 0) > 0:
                nxt = st.get(next_key)
                if nxt is not None and float(nxt) > now_m:
                    candidates.append(float(nxt))
    return min(candidates) if candidates else None


def _compute_backoff_delay(failure_count: int) -> float:
    idx = min(max(0, int(failure_count) - 1), len(TRV_BACKOFF_SCHEDULE_SECONDS) - 1)
    return float(TRV_BACKOFF_SCHEDULE_SECONDS[idx])


_EXT_TEMP_TRANSIENT_TIMEOUT_MARKERS = (
    "did not respond",
    "timed out",
    "timeout",
    "time out",
    "no response",
    "failed to send request",
    "deliveryerror",
    "delivery error",
)


def _is_timeout_error(err: Exception) -> bool:
    return isinstance(err, (TimeoutError, asyncio.TimeoutError))


def _is_ext_temp_timeout_error(err: Exception) -> bool:
    if _is_timeout_error(err):
        return True
    err_str = str(err or "").strip().lower()
    err_type = type(err).__name__.lower()
    return any(
        marker in err_str or marker in err_type
        for marker in _EXT_TEMP_TRANSIENT_TIMEOUT_MARKERS
    )


def _format_dispatch_error(err: Exception) -> str:
    msg = str(err).strip()
    if msg:
        return msg
    if _is_timeout_error(err):
        return (
            f"Zeitüberschreitung nach {int(TRV_SERVICE_CALL_TIMEOUT_SECONDS)}s "
            "(keine rechtzeitige Rückmeldung vom Gerät)"
        )
    return type(err).__name__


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

        is_half_open_probe = False
        if st.get("mode_max_retries_reached"):
            paused_at = st.get("mode_paused_at")
            half_open_at = (
                float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
                if paused_at is not None
                else None
            )
            if half_open_at is None or now_m < half_open_at:
                return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": half_open_at}
            is_half_open_probe = True
            st["mode_max_retries_reached"] = False
            st["mode_paused_at"] = None
            st["mode_next_retry_at"] = None
            st["mode_sent_ts"] = None
            st["mode_retry_count"] = max(0, TRV_MAX_CONSECUTIVE_FAILURES - 1)
            (logger or _LOGGER).info(
                "TRV-Selbstheilung [%s]: Starte Half-Open-Probe ('%s') nach %d-Min-Pause",
                cl_id,
                clean_mode,
                int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
            )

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

        is_retry_unconfirmed = bool(st.get("mode_awaiting_confirm"))
        if reason_text:
            _LOGGER.info("Automatik [%s]: %s -> Schalte Thermostat auf '%s'", cl_id, reason_text, clean_mode)

        try:
            await _async_execute_climate_service(hass, cl_id, "set_hvac_mode", {"hvac_mode": clean_mode})
        except Exception as err:
            fail_count = int(st.get("mode_retry_count", 0) or 0) + 1
            err_text = _format_dispatch_error(err)
            st["mode_retry_count"] = fail_count
            st["mode_awaiting_confirm"] = False
            st["last_error"] = err_text
            st["last_error_ts"] = now_m
            log = logger or _LOGGER
            if fail_count >= TRV_MAX_CONSECUTIVE_FAILURES:
                st["mode_max_retries_reached"] = True
                st["mode_paused_at"] = now_m
                next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
                st["mode_next_retry_at"] = next_at
                log.error(
                    "Fehler beim Schalten ('%s') von '%s' [%s]: nach %d Fehlversuchen pausiert (nächster Selbstheilungs-Versuch in %d Min: %s)",
                    clean_mode,
                    cl_id,
                    entry_name,
                    fail_count,
                    int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
                    err_text,
                )
            else:
                delay = _compute_backoff_delay(fail_count)
                next_at = now_m + delay
                st["mode_next_retry_at"] = next_at
                log_fn = log.debug if (fail_count == 1 and _is_timeout_error(err)) else log.error
                log_fn(
                    "Fehler beim Schalten ('%s') von '%s' [%s] (Versuch %d/%d, nächster in %ds): %s",
                    clean_mode,
                    cl_id,
                    entry_name,
                    fail_count,
                    TRV_MAX_CONSECUTIVE_FAILURES,
                    int(delay),
                    err_text,
                )
            return {"sent": False, "ok": False, "error": True, "throttled": False, "retry_at": next_at}

        st["mode_sent_ts"] = now_m
        st["last_error"] = None
        st["last_error_ts"] = None
        if is_half_open_probe:
            st["mode_retry_count"] = 0
            st["mode_max_retries_reached"] = False
            st["mode_paused_at"] = None
            st["mode_awaiting_confirm"] = True
            (logger or _LOGGER).info(
                "TRV-Selbstheilung [%s]: Half-Open-Probe ('%s') erfolgreich – Regelung reaktiviert",
                cl_id,
                clean_mode,
            )
        elif is_retry_unconfirmed:
            st["mode_awaiting_confirm"] = True
            next_cnt = int(st.get("mode_retry_count", 0) or 0) + 1
            st["mode_retry_count"] = next_cnt
            if next_cnt >= TRV_MAX_CONSECUTIVE_FAILURES - 1:
                # 1 initial + 3 retries = 4 attempts total
                st["mode_max_retries_reached"] = True
                st["mode_paused_at"] = now_m
                next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
            else:
                delay = _compute_backoff_delay(next_cnt)
                next_at = now_m + delay
            st["mode_next_retry_at"] = next_at
            return {"sent": True, "ok": True, "error": False, "throttled": False, "retry_at": next_at}
        else:
            st["mode_retry_count"] = 0
            st["mode_max_retries_reached"] = False
            st["mode_paused_at"] = None
            st["mode_awaiting_confirm"] = True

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
    desired_round = round_temp_half_up(float(desired_t))
    lock = _get_trv_lock(domain_data, cl_id)
    async with lock:
        now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
        st = get_trv_dispatch_state(domain_data, cl_id)

        prev_target = st.get("temp_target")
        if prev_target is None or abs(float(prev_target) - desired_round) >= 0.05:
            has_transport_error = bool(st.get("last_error")) and (
                bool(st.get("temp_max_retries_reached"))
                or int(st.get("temp_retry_count", 0) or 0) > 0
            )
            if has_transport_error:
                st["temp_target"] = desired_round
            else:
                _reset_temp_tracking(st, desired_round)

        is_half_open_probe = False
        if st.get("temp_max_retries_reached"):
            paused_at = st.get("temp_paused_at")
            half_open_at = (
                float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
                if paused_at is not None
                else None
            )
            if half_open_at is None or now_m < half_open_at:
                return {"sent": False, "ok": False, "error": False, "throttled": True, "retry_at": half_open_at}
            is_half_open_probe = True
            st["temp_max_retries_reached"] = False
            st["temp_paused_at"] = None
            st["temp_next_retry_at"] = None
            st["temp_sent_ts"] = None
            st["temp_retry_count"] = max(0, TRV_MAX_CONSECUTIVE_FAILURES - 1)
            (logger or _LOGGER).info(
                "TRV-Selbstheilung [%s]: Starte Half-Open-Probe (%.1f °C) nach %d-Min-Pause",
                cl_id,
                desired_round,
                int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
            )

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

        dispatch_unit = get_ha_temperature_unit(hass)
        dispatch_temp = round_temp_half_up(convert_from_celsius(hass, desired_round, dispatch_unit))
        is_retry_unconfirmed = bool(st.get("temp_awaiting_confirm"))
        if log_context:
            _LOGGER.info(
                "Automatik [%s]: Setze Zieltemperatur %.1f °C (Dispatch: %.1f %s, bisher: %s, Preset: '%s', %s)",
                cl_id,
                desired_round,
                dispatch_temp,
                dispatch_unit,
                cur_set,
                target_preset or "-",
                log_context,
            )
        else:
            _LOGGER.info(
                "Automatik [%s]: Setze Zieltemperatur %.1f °C (Dispatch: %.1f %s, bisher: %s, Preset: '%s')",
                cl_id,
                desired_round,
                dispatch_temp,
                dispatch_unit,
                cur_set,
                target_preset or "-",
            )

        try:
            await _async_execute_climate_service(hass, cl_id, "set_temperature", {"temperature": dispatch_temp})
        except Exception as err:
            fail_count = int(st.get("temp_retry_count", 0) or 0) + 1
            err_text = _format_dispatch_error(err)
            st["temp_retry_count"] = fail_count
            st["temp_awaiting_confirm"] = False
            st["last_error"] = err_text
            st["last_error_ts"] = now_m
            log = logger or _LOGGER
            if fail_count >= TRV_MAX_CONSECUTIVE_FAILURES:
                st["temp_max_retries_reached"] = True
                st["temp_paused_at"] = now_m
                next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
                st["temp_next_retry_at"] = next_at
                log.error(
                    "Fehler beim Setzen der Zieltemperatur %.1f °C auf '%s' [%s]: nach %d Fehlversuchen pausiert (nächster Selbstheilungs-Versuch in %d Min: %s)",
                    desired_round,
                    cl_id,
                    entry_name,
                    fail_count,
                    int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
                    err_text,
                )
            else:
                delay = _compute_backoff_delay(fail_count)
                next_at = now_m + delay
                st["temp_next_retry_at"] = next_at
                log_fn = log.debug if (fail_count == 1 and _is_timeout_error(err)) else log.error
                log_fn(
                    "Fehler beim Setzen der Zieltemperatur %.1f °C auf '%s' [%s] (Versuch %d/%d, nächster in %ds): %s",
                    desired_round,
                    cl_id,
                    entry_name,
                    fail_count,
                    TRV_MAX_CONSECUTIVE_FAILURES,
                    int(delay),
                    err_text,
                )
            return {"sent": False, "ok": False, "error": True, "throttled": False, "retry_at": next_at}

        st["temp_sent_ts"] = now_m
        st["last_error"] = None
        st["last_error_ts"] = None
        if is_half_open_probe:
            st["temp_retry_count"] = 0
            st["temp_max_retries_reached"] = False
            st["temp_paused_at"] = None
            st["temp_awaiting_confirm"] = True
            (logger or _LOGGER).info(
                "TRV-Selbstheilung [%s]: Half-Open-Probe (%.1f °C) erfolgreich – Regelung reaktiviert",
                cl_id,
                desired_round,
            )
        elif is_retry_unconfirmed:
            st["temp_awaiting_confirm"] = True
            next_cnt = int(st.get("temp_retry_count", 0) or 0) + 1
            st["temp_retry_count"] = next_cnt
            if next_cnt >= TRV_MAX_CONSECUTIVE_FAILURES - 1:
                st["temp_max_retries_reached"] = True
                st["temp_paused_at"] = now_m
                next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
            else:
                delay = _compute_backoff_delay(next_cnt)
                next_at = now_m + delay
            st["temp_next_retry_at"] = next_at
            return {"sent": True, "ok": True, "error": False, "throttled": False, "retry_at": next_at}
        else:
            st["temp_retry_count"] = 0
            st["temp_max_retries_reached"] = False
            st["temp_paused_at"] = None
            st["temp_awaiting_confirm"] = True

        st["temp_next_retry_at"] = now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS
        return {
            "sent": True,
            "ok": True,
            "error": False,
            "throttled": False,
            "retry_at": now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS,
        }


def _default_ext_temp_dispatch_state() -> dict[str, Any]:
    return {
        "last_seen_available": True,
        "climate_entity": None,
        "target_temp": None,
        "confirmed_target_temp": None,
        "awaiting_confirm": False,
        "last_sent_ts": None,
        "last_success_ts": None,
        "last_success_iso": None,
        "next_heartbeat_at": None,
        "retry_count": 0,
        "next_retry_at": None,
        "max_retries_reached": False,
        "paused_at": None,
        "last_error": None,
        "last_error_ts": None,
    }


def get_trv_ext_temp_dispatch_state(domain_data: dict[str, Any], number_id: str) -> dict[str, Any]:
    """Liefert (oder initialisiert) den Dispatch-Zustand für eine externe Temperatur-Number-Entität."""
    store = domain_data.setdefault("_trv_ext_temp_dispatch", {})
    if not isinstance(store, dict):
        store = {}
        domain_data["_trv_ext_temp_dispatch"] = store
    st = store.get(number_id)
    if not isinstance(st, dict):
        st = _default_ext_temp_dispatch_state()
        store[number_id] = st
    else:
        for k, dv in _default_ext_temp_dispatch_state().items():
            st.setdefault(k, dv)
    return st


def _reset_ext_temp_tracking(st: dict[str, Any], target_temp: float | None = None) -> None:
    st["target_temp"] = target_temp
    st["confirmed_target_temp"] = None
    st["awaiting_confirm"] = False
    st["last_sent_ts"] = None
    st["retry_count"] = 0
    st["next_retry_at"] = None
    st["max_retries_reached"] = False
    st["paused_at"] = None


def reset_trv_ext_temp_dispatch_state(domain_data: dict[str, Any] | None, number_id: str | None = None) -> None:
    """Setzt Cooldown & Backoff für externe Temperatur-Entitäten zurück."""
    if not isinstance(domain_data, dict):
        return
    store = domain_data.get("_trv_ext_temp_dispatch")
    if not isinstance(store, dict):
        return
    targets = [number_id] if number_id else list(store.keys())
    for nid in targets:
        st = store.get(nid)
        if isinstance(st, dict):
            _reset_ext_temp_tracking(st, None)
            st["last_error"] = None
            st["last_error_ts"] = None


def clear_trv_ext_temp_timer(domain_data: dict[str, Any] | None) -> None:
    """Bricht einen geplanten Timer für externe Temperatur-Synchronisation (Retry/Heartbeat) ab."""
    if not isinstance(domain_data, dict):
        return
    handle = domain_data.pop("_trv_ext_temp_timer_handle", None)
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


def mark_ext_temp_availability(
    domain_data: dict[str, Any] | None,
    number_id: str,
    *,
    available: bool,
) -> bool:
    """Aktualisiert die Verfügbarkeit der Number-Entität; Rückkehr online setzt Backoff zurück."""
    if not isinstance(domain_data, dict):
        return False
    st = get_trv_ext_temp_dispatch_state(domain_data, number_id)
    prev = bool(st.get("last_seen_available", True))
    st["last_seen_available"] = bool(available)
    if available and not prev:
        _reset_ext_temp_tracking(st, None)
        st["last_success_ts"] = None
        st["next_heartbeat_at"] = None
        st["last_error"] = None
        st["last_error_ts"] = None
        return True
    return False


def get_next_ext_temp_wakeup_delay(
    domain_data: dict[str, Any] | None,
    number_ids: list[str] | set[str] | tuple[str, ...] | None = None,
    now_mono: float | None = None,
    heartbeat_seconds: float = TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS,
) -> float | None:
    """Berechnet die Sekunden bis zum nächsten Retry oder 45-Minuten-Heartbeat."""
    if not isinstance(domain_data, dict):
        return None
    store = domain_data.get("_trv_ext_temp_dispatch")
    if not isinstance(store, dict) or not store:
        return None

    now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
    allowed_ids = set(number_ids) if number_ids is not None else None
    candidates: list[float] = []
    for nid, st in store.items():
        if allowed_ids is not None and nid not in allowed_ids:
            continue
        if not isinstance(st, dict) or not st.get("last_seen_available", True):
            continue
        if st.get("max_retries_reached"):
            paused_at = st.get("paused_at")
            if paused_at is not None:
                half_open_at = float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
                candidates.append(max(1.0, half_open_at - now_m))
            continue
        if int(st.get("retry_count", 0) or 0) > 0 or st.get("awaiting_confirm"):
            nxt_r = st.get("next_retry_at")
            if nxt_r is not None:
                candidates.append(max(1.0, float(nxt_r) - now_m))
                continue
        nxt_hb = st.get("next_heartbeat_at")
        if nxt_hb is not None:
            candidates.append(max(1.0, float(nxt_hb) - now_m))
        elif st.get("last_success_ts") is not None:
            candidates.append(max(1.0, float(st["last_success_ts"]) + float(heartbeat_seconds) - now_m))
    return min(candidates) if candidates else None


def _current_utc_now(now_dt: datetime | None = None) -> datetime:
    if now_dt is not None:
        return now_dt
    if dt_util is not None and hasattr(dt_util, "utcnow"):
        return dt_util.utcnow()
    return datetime.now(timezone.utc)


def _compute_state_age_seconds(num_state: Any, cur_dt: datetime) -> float | None:
    last_rep = getattr(num_state, "last_reported", None) or getattr(num_state, "last_updated", None)
    if not isinstance(last_rep, datetime):
        return None
    ref_cur = cur_dt
    ref_last = last_rep
    if ref_cur.tzinfo is not None and ref_last.tzinfo is None:
        ref_last = ref_last.replace(tzinfo=ref_cur.tzinfo)
    elif ref_cur.tzinfo is None and ref_last.tzinfo is not None:
        ref_cur = ref_cur.replace(tzinfo=ref_last.tzinfo)
    try:
        return max(0.0, (ref_cur - ref_last).total_seconds())
    except Exception:
        return None


def resolve_ext_temp_dispatch_values(
    hass: Any,
    room_temp_c: float,
    num_state: Any,
) -> tuple[float, float, str]:
    """Berechnet (Zielwert in Number-Einheit, Zielwert in °C, Number-Einheit) inkl. min/max-Clamping."""
    attrs = getattr(num_state, "attributes", None) or {}
    raw_unit_attr = attrs.get("unit_of_measurement") or attrs.get("temperature_unit")
    num_unit = (
        normalize_temp_unit(raw_unit_attr)
        if isinstance(raw_unit_attr, str) and raw_unit_attr.strip()
        else get_ha_temperature_unit(hass)
    )
    desired_val = round_temp_half_up(convert_from_celsius(hass, float(room_temp_c), num_unit))
    try:
        min_attr = attrs.get("min")
        if min_attr is not None:
            f_min = float(min_attr)
            if not math.isnan(f_min) and not math.isinf(f_min):
                desired_val = max(f_min, desired_val)
    except (ValueError, TypeError):
        pass
    try:
        max_attr = attrs.get("max")
        if max_attr is not None:
            f_max = float(max_attr)
            if not math.isnan(f_max) and not math.isinf(f_max):
                desired_val = min(f_max, desired_val)
    except (ValueError, TypeError):
        pass
    desired_num_round = round_temp_half_up(desired_val)
    desired_c_round = round_temp_half_up(
        convert_temperature(desired_num_round, num_unit, UnitOfTemperature.CELSIUS)
    )
    return desired_num_round, desired_c_round, num_unit


def _read_ext_temp_current_round(
    climate_state: Any,
    num_state: Any,
    *,
    use_climate: bool,
    hass: Any = None,
) -> float | None:
    """Liest die aktuelle TRV-Temperatur (0,1 °C gerundet in °C) aus climate.current_temperature (Fallback: number.state)."""
    raw_val: Any = None
    src_state: Any = None
    if use_climate:
        if climate_state is not None:
            attrs_c = getattr(climate_state, "attributes", None) or {}
            raw_val = attrs_c.get("current_temperature")
            src_state = climate_state
    else:
        if num_state is not None:
            raw_val = getattr(num_state, "state", None)
            src_state = num_state
    if raw_val is None:
        return None
    try:
        f_cur = float(raw_val)
        if not math.isnan(f_cur) and not math.isinf(f_cur):
            return round_temp_half_up(convert_to_celsius(hass, f_cur, src_state))
    except (ValueError, TypeError):
        pass
    return None


async def _async_execute_number_service(
    hass: Any,
    number_id: str,
    value: float,
) -> None:
    services = getattr(hass, "services", None)
    if not services or not hasattr(services, "async_call"):
        return
    res = services.async_call(
        "number",
        "set_value",
        service_data={"value": float(value)},
        target={"entity_id": number_id},
        blocking=True,
    )
    if inspect.isawaitable(res):
        await asyncio.wait_for(res, timeout=TRV_SERVICE_CALL_TIMEOUT_SECONDS)


async def async_dispatch_trv_external_temperature(
    hass: Any,
    entry_name: str,
    domain_data: dict[str, Any],
    lock_id: str,
    number_id: str,
    room_temp: float,
    *,
    climate_id: str | None = None,
    now_mono: float | None = None,
    now_dt: datetime | None = None,
    heartbeat_seconds: float = TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS,
    logger: logging.Logger | None = None,
) -> dict[str, Any]:
    """Sendet die externe Raumtemperatur sequenziell über den Per-TRV-Lock und prüft den Erfolg gegen current_temperature des Thermostats."""
    log = logger or _LOGGER
    try:
        raw_val = float(room_temp)
    except (ValueError, TypeError):
        return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}

    if math.isnan(raw_val) or math.isinf(raw_val):
        return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}
    if raw_val < TRV_EXTERNAL_TEMP_MIN_VALUE or raw_val > TRV_EXTERNAL_TEMP_MAX_VALUE:
        return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}

    target_climate_id = climate_id.strip() if isinstance(climate_id, str) and climate_id.strip() else None
    if target_climate_id is None and isinstance(lock_id, str) and lock_id.strip().startswith("climate."):
        target_climate_id = lock_id.strip()

    states_mgr = getattr(hass, "states", None)
    num_state = states_mgr.get(number_id) if states_mgr else None
    raw_state_str = str(getattr(num_state, "state", "") or "").strip().lower() if num_state else ""
    if not num_state or raw_state_str in ("unavailable", "unknown", "none", ""):
        mark_ext_temp_availability(domain_data, number_id, available=False)
        return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}

    climate_state = states_mgr.get(target_climate_id) if (states_mgr and target_climate_id) else None
    if target_climate_id is not None:
        raw_clim_str = str(getattr(climate_state, "state", "") or "").strip().lower() if climate_state else ""
        if not climate_state or raw_clim_str in ("unavailable", "unknown", "none", ""):
            mark_ext_temp_availability(domain_data, number_id, available=False)
            return {"sent": False, "ok": True, "error": False, "throttled": False, "retry_at": None}

    desired_num_round, desired_round, _ = resolve_ext_temp_dispatch_values(hass, raw_val, num_state)

    lock = _get_trv_lock(domain_data, lock_id)
    async with lock:
        mark_ext_temp_availability(domain_data, number_id, available=True)
        now_m = time_mod.monotonic() if now_mono is None else float(now_mono)
        cur_dt = _current_utc_now(now_dt)
        st = get_trv_ext_temp_dispatch_state(domain_data, number_id)
        st["climate_entity"] = target_climate_id

        prev_target = st.get("target_temp")
        if prev_target is not None and abs(float(prev_target) - desired_round) >= 0.05:
            has_transport_error = bool(st.get("last_error")) and (
                bool(st.get("max_retries_reached"))
                or int(st.get("retry_count", 0) or 0) > 0
            )
            if has_transport_error:
                st["target_temp"] = desired_round
                st["confirmed_target_temp"] = None
            else:
                _reset_ext_temp_tracking(st, desired_round)
        else:
            st["target_temp"] = desired_round

        use_climate_check = target_climate_id is not None
        cur_round = _read_ext_temp_current_round(
            climate_state,
            num_state,
            use_climate=use_climate_check,
            hass=hass,
        )
        num_round = (
            _read_ext_temp_current_round(climate_state, num_state, use_climate=False, hass=hass)
            if use_climate_check
            else cur_round
        )
        raw_value_differs = (cur_round is None) or (cur_round != desired_round)
        within_quant_deadband = (
            use_climate_check
            and num_round is not None
            and num_round == desired_round
            and cur_round is not None
            and abs(cur_round - desired_round) <= 0.1 + 1e-6
        )
        confirmed_t = st.get("confirmed_target_temp")
        soft_confirmed = (
            within_quant_deadband
            and confirmed_t is not None
            and abs(float(confirmed_t) - desired_round) < 0.05
        )
        value_differs = raw_value_differs and not soft_confirmed

        if not value_differs and (
            st.get("awaiting_confirm")
            or int(st.get("retry_count", 0) or 0) > 0
            or st.get("max_retries_reached")
        ):
            st["awaiting_confirm"] = False
            st["last_success_ts"] = now_m
            st["last_success_iso"] = cur_dt.isoformat() if isinstance(cur_dt, datetime) else None
            st["retry_count"] = 0
            st["next_retry_at"] = None
            st["max_retries_reached"] = False
            st["paused_at"] = None
            st["last_error"] = None
            st["last_error_ts"] = None
            next_hb_at = now_m + float(heartbeat_seconds)
            st["next_heartbeat_at"] = next_hb_at
            if target_climate_id:
                log.debug(
                    "Externe Temperatur [%s]: Thermostat '%s' bestätigt %.1f °C (current_temperature=%.1f °C)",
                    entry_name,
                    target_climate_id,
                    desired_round,
                    cur_round,
                )
            return {
                "sent": False,
                "ok": True,
                "error": False,
                "throttled": False,
                "confirmed": True,
                "retry_at": None,
                "next_heartbeat_at": next_hb_at,
            }

        last_success_ts = st.get("last_success_ts")
        if last_success_ts is not None:
            age_sec = max(0.0, now_m - float(last_success_ts))
            needs_heartbeat = age_sec >= float(heartbeat_seconds)
            next_hb_at = now_m if needs_heartbeat else (float(last_success_ts) + float(heartbeat_seconds))
        else:
            state_age = _compute_state_age_seconds(num_state, cur_dt)
            if state_age is not None:
                needs_heartbeat = state_age >= float(heartbeat_seconds)
                next_hb_at = (
                    now_m
                    if needs_heartbeat
                    else (now_m + max(1.0, float(heartbeat_seconds) - state_age))
                )
            else:
                needs_heartbeat = False
                if not value_differs:
                    st["last_success_ts"] = now_m
                    st["last_success_iso"] = cur_dt.isoformat() if isinstance(cur_dt, datetime) else None
                next_hb_at = now_m + float(heartbeat_seconds)
        st["next_heartbeat_at"] = next_hb_at

        if not value_differs and not needs_heartbeat:
            st["awaiting_confirm"] = False
            st["retry_count"] = 0
            st["next_retry_at"] = None
            st["max_retries_reached"] = False
            st["paused_at"] = None
            st["last_error"] = None
            st["last_error_ts"] = None
            return {
                "sent": False,
                "ok": True,
                "error": False,
                "throttled": False,
                "confirmed": True,
                "retry_at": None,
                "next_heartbeat_at": next_hb_at,
            }

        is_half_open_probe = False
        if st.get("max_retries_reached"):
            paused_at = st.get("paused_at")
            half_open_at = (
                float(paused_at) + float(TRV_HALF_OPEN_RETRY_SECONDS)
                if paused_at is not None
                else None
            )
            if half_open_at is None or now_m < half_open_at:
                return {
                    "sent": False,
                    "ok": False,
                    "error": False,
                    "throttled": True,
                    "retry_at": half_open_at,
                    "next_heartbeat_at": next_hb_at,
                }
            is_half_open_probe = True
            st["max_retries_reached"] = False
            st["paused_at"] = None
            st["next_retry_at"] = None
            st["last_sent_ts"] = None
            st["retry_count"] = max(0, TRV_MAX_CONSECUTIVE_FAILURES - 1)
            log.info(
                "Externe Temperatur [%s]: Starte Half-Open-Probe (%.1f °C) an '%s' nach %d-Min-Pause",
                entry_name,
                desired_round,
                number_id,
                int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
            )

        next_retry = st.get("next_retry_at")
        if next_retry is not None and now_m < float(next_retry):
            return {
                "sent": False,
                "ok": False,
                "error": False,
                "throttled": True,
                "retry_at": float(next_retry),
                "next_heartbeat_at": next_hb_at,
            }

        last_ts = st.get("last_sent_ts")
        if last_ts is not None and (now_m - float(last_ts)) < TRV_SAME_COMMAND_COOLDOWN_SECONDS:
            retry_at = float(last_ts) + TRV_SAME_COMMAND_COOLDOWN_SECONDS
            return {
                "sent": False,
                "ok": not value_differs,
                "error": False,
                "throttled": True,
                "retry_at": retry_at,
                "next_heartbeat_at": next_hb_at,
            }

        is_retry_unconfirmed = bool(st.get("awaiting_confirm")) and value_differs
        if value_differs:
            if target_climate_id:
                log.info(
                    "Externe Temperatur [%s]: Sende %.1f °C an '%s' (Thermostat '%s' current_temperature: %s °C)",
                    entry_name,
                    desired_round,
                    number_id,
                    target_climate_id,
                    f"{cur_round:.1f}" if cur_round is not None else "unbekannt",
                )
            else:
                log.info(
                    "Externe Temperatur [%s]: Sende %.1f °C an '%s' (bisher: %s °C)",
                    entry_name,
                    desired_round,
                    number_id,
                    f"{cur_round:.1f}" if cur_round is not None else getattr(num_state, "state", None),
                )
        else:
            log.info(
                "Externe Temperatur [%s]: Sende 45-Min-Heartbeat %.1f °C an '%s'",
                entry_name,
                desired_round,
                number_id,
            )

        try:
            await _async_execute_number_service(hass, number_id, desired_num_round)
        except Exception as err:
            fail_count = int(st.get("retry_count", 0) or 0) + 1
            err_text = _format_dispatch_error(err)
            st["retry_count"] = fail_count
            st["awaiting_confirm"] = False
            st["last_error"] = err_text
            st["last_error_ts"] = now_m
            log = logger or _LOGGER
            if fail_count >= TRV_MAX_CONSECUTIVE_FAILURES:
                st["max_retries_reached"] = True
                st["paused_at"] = now_m
                next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
                st["next_retry_at"] = next_at
                log.error(
                    "Fehler beim Senden der externen Temperatur %.1f °C an '%s' [%s]: nach %d Fehlversuchen pausiert (nächster Selbstheilungs-Versuch in %d Min: %s)",
                    desired_round,
                    number_id,
                    entry_name,
                    fail_count,
                    int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
                    err_text,
                )
            else:
                delay = _compute_backoff_delay(fail_count)
                next_at = now_m + delay
                st["next_retry_at"] = next_at
                log_fn = log.debug if (fail_count == 1 and _is_ext_temp_timeout_error(err)) else log.warning
                log_fn(
                    "Fehler beim Senden der externen Temperatur %.1f °C an '%s' [%s] (Versuch %d/%d, nächster in %ds): %s",
                    desired_round,
                    number_id,
                    entry_name,
                    fail_count,
                    TRV_MAX_CONSECUTIVE_FAILURES,
                    int(delay),
                    err_text,
                )
            return {
                "sent": False,
                "ok": False,
                "error": True,
                "throttled": False,
                "retry_at": next_at,
                "next_heartbeat_at": next_hb_at,
            }

        st["last_sent_ts"] = now_m
        st["last_error"] = None
        st["last_error_ts"] = None
        new_hb_at = now_m + float(heartbeat_seconds)
        st["next_heartbeat_at"] = new_hb_at

        post_climate_state = states_mgr.get(target_climate_id) if (states_mgr and target_climate_id) else climate_state
        post_num_state = states_mgr.get(number_id) if states_mgr else num_state
        post_cur_round = _read_ext_temp_current_round(
            post_climate_state,
            post_num_state,
            use_climate=use_climate_check,
            hass=hass,
        )
        confirmed_now = (post_cur_round is not None and post_cur_round == desired_round) or (not value_differs)

        if not confirmed_now:
            st["awaiting_confirm"] = True
            if is_half_open_probe:
                st["retry_count"] = 0
                st["max_retries_reached"] = False
                st["paused_at"] = None
                next_at = now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS
                st["next_retry_at"] = next_at
                return {
                    "sent": True,
                    "ok": True,
                    "error": False,
                    "throttled": False,
                    "confirmed": False,
                    "retry_at": next_at,
                    "next_heartbeat_at": new_hb_at,
                }
            if is_retry_unconfirmed:
                next_cnt = int(st.get("retry_count", 0) or 0) + 1
                st["retry_count"] = next_cnt
                if next_cnt >= TRV_MAX_CONSECUTIVE_FAILURES - 1:
                    post_num_round = (
                        _read_ext_temp_current_round(post_climate_state, post_num_state, use_climate=False, hass=hass)
                        if use_climate_check
                        else post_cur_round
                    )
                    if (
                        use_climate_check
                        and post_num_round is not None
                        and post_num_round == desired_round
                        and post_cur_round is not None
                        and abs(post_cur_round - desired_round) <= 0.1 + 1e-6
                    ):
                        st["confirmed_target_temp"] = desired_round
                        st["awaiting_confirm"] = False
                        st["last_success_ts"] = now_m
                        st["last_success_iso"] = cur_dt.isoformat() if isinstance(cur_dt, datetime) else None
                        st["retry_count"] = 0
                        st["next_retry_at"] = None
                        st["max_retries_reached"] = False
                        st["paused_at"] = None
                        st["last_error"] = None
                        st["last_error_ts"] = None
                        log.debug(
                            "Externe Temperatur [%s]: '%s' hält %.1f °C (Thermostat '%s' current_temperature=%.1f °C, Δ <= 0.1 °C nach %d Versuchen) – ohne Sperre weiter",
                            entry_name,
                            number_id,
                            desired_round,
                            target_climate_id,
                            post_cur_round,
                            next_cnt + 1,
                        )
                        return {
                            "sent": True,
                            "ok": True,
                            "error": False,
                            "throttled": False,
                            "confirmed": True,
                            "retry_at": None,
                            "next_heartbeat_at": new_hb_at,
                        }
                    st["max_retries_reached"] = True
                    st["paused_at"] = now_m
                    next_at = now_m + float(TRV_HALF_OPEN_RETRY_SECONDS)
                    if target_climate_id:
                        log.warning(
                            "Externe Temperatur [%s]: Thermostat '%s' hat %.1f °C nach %d Versuchen nicht in current_temperature übernommen (aktuell: %s °C) – pausiert (nächster Versuch in %d Min)",
                            entry_name,
                            target_climate_id,
                            desired_round,
                            next_cnt + 1,
                            f"{post_cur_round:.1f}" if post_cur_round is not None else "unbekannt",
                            int(TRV_HALF_OPEN_RETRY_SECONDS // 60),
                        )
                else:
                    delay = _compute_backoff_delay(next_cnt)
                    next_at = now_m + delay
                st["next_retry_at"] = next_at
                return {
                    "sent": True,
                    "ok": True,
                    "error": False,
                    "throttled": False,
                    "confirmed": False,
                    "retry_at": next_at,
                    "next_heartbeat_at": new_hb_at,
                }
            st["retry_count"] = 0
            st["max_retries_reached"] = False
            st["paused_at"] = None
            next_at = now_m + TRV_SAME_COMMAND_COOLDOWN_SECONDS
            st["next_retry_at"] = next_at
            return {
                "sent": True,
                "ok": True,
                "error": False,
                "throttled": False,
                "confirmed": False,
                "retry_at": next_at,
                "next_heartbeat_at": new_hb_at,
            }

        st["awaiting_confirm"] = False
        st["last_success_ts"] = now_m
        st["last_success_iso"] = cur_dt.isoformat() if isinstance(cur_dt, datetime) else None
        st["retry_count"] = 0
        st["max_retries_reached"] = False
        st["paused_at"] = None
        st["next_retry_at"] = None
        return {
            "sent": True,
            "ok": True,
            "error": False,
            "throttled": False,
            "confirmed": True,
            "retry_at": None,
            "next_heartbeat_at": new_hb_at,
        }


