"""Persistenter Speicher für gelernte Aufheizraten und Scheduler-Zustände (Version 4.0.0)."""
from __future__ import annotations

import asyncio
import copy
import logging
import math
from collections.abc import Mapping
from datetime import datetime
from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .const import (
    CONF_CUSTOM_PRESETS,
    DOMAIN,
    DEFAULT_FALLBACK_HEATING_RATE,
    DEFAULT_FALLBACK_COOLING_RATE,
    STORAGE_DELAY_SAVE_SECONDS,
)
from .burner_cycles import serialize_burner_cycle_stats
from .helpers import (
    calculate_overall_average,
    normalize_custom_presets,
    normalize_idle_correction_trv_profiles,
    normalize_matrix,
    normalize_profiles_dict,
)

_LOGGER = logging.getLogger(__name__)

STORAGE_VERSION = 2
ACTIVE_SESSION_MAX_AGE_SECONDS = 43200  # 12 Stunden (entspricht max. Vorheizfenster)


def _clean_rate(val: Any, default: float = DEFAULT_FALLBACK_HEATING_RATE) -> float:
    """Bereinigt Raten von NaN, None und ungültigen Werten."""
    if val is None or val == "":
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f) or f <= 0:
            return default
        return round(f, 3)
    except (ValueError, TypeError):
        return default


def _parse_session_dt(val: Any) -> datetime | None:
    """Parst ein datetime oder ISO-String sicher mit lokaler Zeitzone."""
    dt_obj: datetime | None = None
    if isinstance(val, datetime):
        dt_obj = val
    elif isinstance(val, str) and val.strip():
        raw_str = val.strip()
        parse_dt = getattr(dt_util, "parse_datetime", None)
        if callable(parse_dt):
            parsed = parse_dt(raw_str)
            if isinstance(parsed, datetime):
                dt_obj = parsed
        if dt_obj is None:
            try:
                dt_obj = datetime.fromisoformat(raw_str)
            except ValueError:
                return None
    else:
        return None

    now_ref = dt_util.now()
    if getattr(now_ref, "tzinfo", None) is not None and getattr(dt_obj, "tzinfo", None) is None:
        dt_obj = dt_obj.replace(tzinfo=now_ref.tzinfo)
    return dt_obj


def _clean_finite_float(val: Any, default: float | None = None) -> float | None:
    if val is None or val == "":
        return default
    try:
        f = float(val)
        if math.isnan(f) or math.isinf(f):
            return default
        return f
    except (ValueError, TypeError):
        return default


def serialize_active_session(session: Any) -> dict[str, Any] | None:
    """Serialisiert eine aktive Vorheiz-Session in ein JSON-speicherbares Dict."""
    if not isinstance(session, dict):
        return None
    start_dt = _parse_session_dt(session.get("start_time"))
    start_temp = _clean_finite_float(session.get("start_temp"))
    if start_dt is None or start_temp is None:
        return None

    last_step_dt = _parse_session_dt(session.get("last_step_time")) or start_dt
    last_step_temp = _clean_finite_float(session.get("last_step_temp"), start_temp)
    outside_start = _clean_finite_float(session.get("outside_start"), None)
    outside_sum = _clean_finite_float(session.get("outside_sum"), 0.0) or 0.0
    try:
        outside_count = max(0, int(session.get("outside_count", 0) or 0))
    except (ValueError, TypeError):
        outside_count = 0
    live_rate = _clean_finite_float(session.get("live_rate"), 0.0) or 0.0
    burner_off_dt = _parse_session_dt(session.get("burner_off_since"))
    burner_off_temp = (
        _clean_finite_float(session.get("burner_off_temp"), None)
        if burner_off_dt is not None
        else None
    )

    return {
        "start_time": start_dt.isoformat(),
        "start_temp": round(float(start_temp), 2),
        "last_step_time": last_step_dt.isoformat(),
        "last_step_temp": round(float(last_step_temp), 2),
        "outside_start": round(float(outside_start), 2) if outside_start is not None else None,
        "outside_sum": round(float(outside_sum), 3),
        "outside_count": outside_count,
        "live_rate": round(float(live_rate), 3),
        "burner_off_since": burner_off_dt.isoformat() if burner_off_dt is not None else None,
        "burner_off_temp": round(float(burner_off_temp), 2) if burner_off_temp is not None else None,
    }


def deserialize_active_session(
    raw: Any,
    *,
    now_dt: datetime | None = None,
    max_age_seconds: int = ACTIVE_SESSION_MAX_AGE_SECONDS,
) -> dict[str, Any] | None:
    """Stellt eine gespeicherte aktive Vorheiz-Session inkl. datetime-Objekten wieder her."""
    if not isinstance(raw, dict):
        return None
    start_dt = _parse_session_dt(raw.get("start_time"))
    start_temp = _clean_finite_float(raw.get("start_temp"))
    if start_dt is None or start_temp is None:
        return None

    ref_now = now_dt or dt_util.now()
    if getattr(ref_now, "tzinfo", None) is not None and getattr(start_dt, "tzinfo", None) is None:
        start_dt = start_dt.replace(tzinfo=ref_now.tzinfo)

    age_sec = (ref_now - start_dt).total_seconds()
    if max_age_seconds > 0 and (age_sec > max_age_seconds or age_sec < -300):
        return None

    last_step_dt = _parse_session_dt(raw.get("last_step_time")) or start_dt
    last_step_temp = _clean_finite_float(raw.get("last_step_temp"), start_temp)
    outside_start = _clean_finite_float(raw.get("outside_start"), None)
    outside_sum = _clean_finite_float(raw.get("outside_sum"), 0.0) or 0.0
    try:
        outside_count = max(0, int(raw.get("outside_count", 0) or 0))
    except (ValueError, TypeError):
        outside_count = 0
    live_rate = _clean_finite_float(raw.get("live_rate"), 0.0) or 0.0
    burner_off_dt = _parse_session_dt(raw.get("burner_off_since"))
    burner_off_temp = (
        _clean_finite_float(raw.get("burner_off_temp"), None)
        if burner_off_dt is not None
        else None
    )

    return {
        "start_time": start_dt,
        "start_temp": float(start_temp),
        "last_step_time": last_step_dt,
        "last_step_temp": float(last_step_temp),
        "outside_start": outside_start,
        "outside_sum": float(outside_sum),
        "outside_count": outside_count,
        "live_rate": round(float(live_rate), 3),
        "burner_off_since": burner_off_dt,
        "burner_off_temp": float(burner_off_temp) if burner_off_temp is not None else None,
        "_restored_from_storage": True,
    }


def serialize_preheat_state(raw: Any) -> dict[str, Any] | None:
    """Normalisiert den persistierten Preheat-Latch-Zustand für JSON-Speicherung."""
    if not isinstance(raw, dict):
        return None
    if not raw.get("preheat_latched"):
        return None
    slot_key = str(raw.get("locked_slot_key") or "").strip()
    if not slot_key:
        return None
    try:
        dur_raw = raw.get("locked_preheat_duration")
        locked_dur = int(round(float(dur_raw))) if dur_raw is not None else None
    except (ValueError, TypeError):
        locked_dur = None
    if locked_dur is None or locked_dur <= 0:
        return None
    return {
        "locked_slot_key": slot_key,
        "locked_preheat_duration": locked_dur,
        "preheat_latched": True,
        "preheat_target_reached": bool(raw.get("preheat_target_reached", False)),
    }


def deserialize_preheat_state(raw: Any) -> dict[str, Any] | None:
    """Lädt einen gespeicherten Preheat-Latch-Zustand sicher zurück."""
    return serialize_preheat_state(raw)


def serialize_window_state(raw: Any) -> dict[str, Any] | None:
    """Normalisiert den Fenster-Entprellungszustand für persistente Speicherung über HA-Neustarts."""
    if not isinstance(raw, dict) or not raw.get("initialized"):
        return None
    eff_open = bool(raw.get("effective_open", False))
    p_action = raw.get("pending_action")
    if p_action not in ("pause", "resume"):
        p_action = None
    raw_until = raw.get("pending_until")
    p_until = str(raw_until).strip() if isinstance(raw_until, str) and raw_until.strip() else None
    if p_action is None:
        p_until = None
    raw_modes = raw.get("saved_hvac_modes")
    saved_modes = (
        {
            str(k).strip(): str(v).strip().lower()
            for k, v in raw_modes.items()
            if isinstance(k, str) and k.strip() and isinstance(v, str) and v.strip()
        }
        if isinstance(raw_modes, dict)
        else {}
    )
    if not eff_open and p_action is None and not saved_modes:
        return None
    return {
        "effective_open": eff_open,
        "pending_action": p_action,
        "pending_until": p_until,
        "saved_hvac_modes": saved_modes,
        "initialized": True,
    }


def deserialize_window_state(raw: Any) -> dict[str, Any] | None:
    """Stellt einen gespeicherten Fenster-Entprellungszustand nach HA-Neustart wieder her."""
    ser = serialize_window_state(raw)
    if not ser:
        return None
    eff_open = bool(ser["effective_open"])
    return {
        "raw_open": eff_open,
        "effective_open": eff_open,
        "pending_action": ser["pending_action"],
        "pending_until": ser["pending_until"],
        "pending_until_mono": None,
        "timer_handle": None,
        "saved_hvac_modes": dict(ser["saved_hvac_modes"]),
        "initialized": True,
    }


def _normalize_patch(patch: dict) -> dict:
    cleaned_patch: dict = {}
    for k, v in patch.items():
        if k == "average":
            cleaned_patch[k] = _clean_rate(v, DEFAULT_FALLBACK_HEATING_RATE)
        elif k == "cooling_average":
            cleaned_patch[k] = _clean_rate(v, DEFAULT_FALLBACK_COOLING_RATE)
        elif k == "averages" and isinstance(v, Mapping):
            cleaned_patch[k] = normalize_matrix(dict(v))
        elif k == "cooling_averages" and isinstance(v, Mapping):
            cleaned_patch[k] = normalize_matrix(dict(v))
        elif k == "overrides" and isinstance(v, Mapping):
            cleaned_patch[k] = dict(v)
        elif k == "idle_correction_trv_profiles":
            cleaned_patch[k] = normalize_idle_correction_trv_profiles(v)
        elif k == "active_session":
            cleaned_patch[k] = serialize_active_session(v)
        elif k == "preheat_state":
            cleaned_patch[k] = serialize_preheat_state(v)
        elif k == "burner_cycle_stats":
            cleaned_patch[k] = serialize_burner_cycle_stats(v)
        elif k == "window_state":
            cleaned_patch[k] = serialize_window_state(v)
        elif k == "profiles" and isinstance(v, Mapping):
            cleaned_patch[k] = normalize_profiles_dict(v)
        elif k == "active_profile":
            cleaned_patch[k] = str(v or "").strip() or "Standard"
        elif k == CONF_CUSTOM_PRESETS:
            cleaned_patch[k] = normalize_custom_presets(v, fallback_to_default=False)
        else:
            cleaned_patch[k] = v
    return cleaned_patch


class ClimateSchedulerStorage:
    """Verwaltet das Laden und Speichern der gelernten Aufheiz- und Abkühlraten-Matrix und Einstellungen."""

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        self.hass = hass
        self.entry_id = entry_id
        self._store = Store(hass, STORAGE_VERSION, f"{DOMAIN}_{entry_id}_v2.storage")
        self._cached_data: dict | None = None
        self._save_lock = asyncio.Lock()
        self._pending_delayed_save: bool = False

    async def _async_get_data_unlocked(self) -> dict:
        """Lädt die gespeicherten Daten ohne Lock (für interne Aufrufer innerhalb von _save_lock)."""
        if self._cached_data is not None:
            return self._cached_data

        data = await self._store.async_load()

        if data is None:
            data = {
                "automation_enabled": False,
                "averages": {},
                "average": DEFAULT_FALLBACK_HEATING_RATE,
                "cooling_averages": {},
                "cooling_average": DEFAULT_FALLBACK_COOLING_RATE,
                "overrides": {},
                "idle_correction_trv_profiles": {},
                "active_session": None,
                "preheat_state": None,
                "burner_cycle_stats": None,
                "window_state": None,
            }
            await self._store.async_save(data)
        else:
            norm_averages = normalize_matrix(data.get("averages", {}))
            raw_avg = data.get("average")
            data["averages"] = norm_averages
            data["average"] = calculate_overall_average(
                norm_averages, _clean_rate(raw_avg, DEFAULT_FALLBACK_HEATING_RATE)
            )

            norm_cooling = normalize_matrix(data.get("cooling_averages", {}))
            raw_cooling_avg = data.get("cooling_average")
            data["cooling_averages"] = norm_cooling
            data["cooling_average"] = calculate_overall_average(
                norm_cooling, _clean_rate(raw_cooling_avg, DEFAULT_FALLBACK_COOLING_RATE)
            )

            data["automation_enabled"] = bool(data.get("automation_enabled", False))
            raw_ov = data.get("overrides")
            data["overrides"] = dict(raw_ov) if isinstance(raw_ov, dict) else {}
            migrated_legacy_profiles = "kickstart_trv_profiles" in data
            raw_profiles = data.get("idle_correction_trv_profiles")
            if not raw_profiles:
                raw_profiles = data.get("kickstart_trv_profiles")
            data["idle_correction_trv_profiles"] = normalize_idle_correction_trv_profiles(raw_profiles)
            if migrated_legacy_profiles:
                data.pop("kickstart_trv_profiles", None)
            data["active_session"] = serialize_active_session(data.get("active_session"))
            data["preheat_state"] = serialize_preheat_state(data.get("preheat_state"))
            data["burner_cycle_stats"] = serialize_burner_cycle_stats(data.get("burner_cycle_stats"))
            data["window_state"] = serialize_window_state(data.get("window_state"))
            if "profiles" in data:
                if isinstance(data.get("profiles"), Mapping) and data["profiles"]:
                    data["profiles"] = normalize_profiles_dict(data["profiles"])
                else:
                    data.pop("profiles", None)
            if "active_profile" in data:
                raw_ap = str(data.get("active_profile") or "").strip()
                if raw_ap:
                    data["active_profile"] = raw_ap
                else:
                    data.pop("active_profile", None)
            if CONF_CUSTOM_PRESETS in data:
                norm_cp = normalize_custom_presets(
                    data.get(CONF_CUSTOM_PRESETS), fallback_to_default=False
                )
                if norm_cp:
                    data[CONF_CUSTOM_PRESETS] = norm_cp
                else:
                    data.pop(CONF_CUSTOM_PRESETS, None)
            if migrated_legacy_profiles:
                await self._store.async_save(data)

        self._cached_data = data
        return data

    async def async_get_data(self) -> dict:
        """Lädt die gespeicherten Daten (inkl. automatischer Normalisierung der Matrizen)."""
        if self._cached_data is not None:
            return self._cached_data
        async with self._save_lock:
            return await self._async_get_data_unlocked()

    async def async_save_data(self, patch: dict) -> None:
        """Speichert Daten partiell ab und verhindert parallele Überschreib-Konflikte."""
        async with self._save_lock:
            current = await self._async_get_data_unlocked()
            current.update(_normalize_patch(patch))
            self._cached_data = current
            self._pending_delayed_save = False
            await self._store.async_save(current)

    async def async_delay_save_data(
        self,
        patch: dict,
        delay: float = STORAGE_DELAY_SAVE_SECONDS,
    ) -> None:
        """Bündelt häufige Zwischen-Updates per verzögertem Store-Write (mit sofortigem Fallback)."""
        async with self._save_lock:
            current = await self._async_get_data_unlocked()
            current.update(_normalize_patch(patch))
            self._cached_data = current
            delay_save_fn = getattr(self._store, "async_delay_save", None)
            can_delay = (
                delay > 0
                and callable(delay_save_fn)
                and (
                    not hasattr(delay_save_fn, "assert_called")
                    or "async_delay_save" in getattr(self._store, "__dict__", {})
                )
            )
            if can_delay:
                self._pending_delayed_save = True
                delay_save_fn(lambda: copy.deepcopy(self._cached_data), float(delay))
            else:
                self._pending_delayed_save = False
                await self._store.async_save(current)

    async def async_flush(self) -> None:
        """Schreibt ausstehende verzögerte Speicheränderungen sofort auf Disk (z. B. bei Unload)."""
        async with self._save_lock:
            if self._pending_delayed_save and self._cached_data is not None:
                self._pending_delayed_save = False
                await self._store.async_save(self._cached_data)
