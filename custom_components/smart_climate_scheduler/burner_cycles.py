"""Brenner-Takt-Analyse & Kessel-Effizienz Diagnose-Sensor für Smart Climate Scheduler."""
from __future__ import annotations

from datetime import datetime
import logging
import math
from typing import Any

from homeassistant.components.sensor import SensorEntity, SensorStateClass
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import EntityCategory
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.util import dt as dt_util

from .const import BURNER_SHORT_CYCLE_MINUTES, DOMAIN
from .coupled_preheat import get_coupled_burner_sensor, is_burner_entity_active
from .helpers import (
    async_write_ha_state_if_enabled,
    freeze_state_signature,
    get_config_entry_slug,
    get_device_info,
    get_entry_entities,
    get_ha_language,
    get_localized_slug_suffix,
    write_entity_state_if_changed,
)

_LOGGER = logging.getLogger(__name__)

_ACTIVE_CYCLE_MAX_AGE_SECONDS = 43200  # 12 Stunden


def _parse_iso_dt(val: Any, ref_now: datetime | None = None) -> datetime | None:
    """Parst ein datetime oder einen ISO-String sicher mit passender Zeitzone."""
    dt_obj: datetime | None = None
    if isinstance(val, datetime):
        dt_obj = val
    elif isinstance(val, str) and val.strip():
        raw_str = val.strip()
        parse_dt = getattr(dt_util, "parse_datetime", None)
        if callable(parse_dt):
            try:
                parsed = parse_dt(raw_str)
                if isinstance(parsed, datetime):
                    dt_obj = parsed
            except Exception:
                pass
        if dt_obj is None:
            try:
                dt_obj = datetime.fromisoformat(raw_str)
            except ValueError:
                return None
    else:
        return None

    ref = ref_now or dt_util.now()
    if getattr(ref, "tzinfo", None) is not None and getattr(dt_obj, "tzinfo", None) is None:
        dt_obj = dt_obj.replace(tzinfo=ref.tzinfo)
    elif getattr(ref, "tzinfo", None) is None and getattr(dt_obj, "tzinfo", None) is not None:
        dt_obj = dt_obj.replace(tzinfo=None)
    return dt_obj


def _align_dt(dt_val: datetime, ref_dt: datetime) -> datetime:
    """Gleicht Zeitzonen-Awareness zweier datetime-Objekte vor Subtraktion an."""
    if getattr(ref_dt, "tzinfo", None) is not None and getattr(dt_val, "tzinfo", None) is None:
        return dt_val.replace(tzinfo=ref_dt.tzinfo)
    if getattr(ref_dt, "tzinfo", None) is None and getattr(dt_val, "tzinfo", None) is not None:
        return dt_val.replace(tzinfo=None)
    return dt_val


def _clean_non_neg_float(val: Any, default: float = 0.0) -> float:
    try:
        f = float(val)
        if not math.isfinite(f) or f < 0.0:
            return default
        return f
    except (TypeError, ValueError):
        return default


def _clean_non_neg_int(val: Any, default: int = 0) -> int:
    try:
        i = int(val)
        return max(0, i)
    except (TypeError, ValueError):
        return default


def _empty_day_tracker(date_str: str) -> dict[str, Any]:
    return {
        "date": date_str,
        "cycles_today": 0,
        "short_cycles_today": 0,
        "total_runtime_minutes_today": 0.0,
        "total_pause_minutes_today": 0.0,
        "pause_count_today": 0,
        "bundled_cycles_today": 0,
        "per_room_today": {},
        "last_off_at": None,
        "last_cycle": None,
        "active_cycle": None,
    }


def _reset_daily_counters(tracker: dict[str, Any], new_date_str: str) -> None:
    """Setzt die Tageszähler bei Tageswechsel zurück, behält aber last_off_at & last_cycle."""
    tracker["date"] = new_date_str
    tracker["cycles_today"] = 0
    tracker["short_cycles_today"] = 0
    tracker["total_runtime_minutes_today"] = 0.0
    tracker["total_pause_minutes_today"] = 0.0
    tracker["pause_count_today"] = 0
    tracker["bundled_cycles_today"] = 0
    tracker["per_room_today"] = {}


def _get_tracker_store(hass: Any) -> dict[str, dict[str, Any]]:
    domain_root = hass.data.setdefault(DOMAIN, {})
    trackers = domain_root.setdefault("_burner_cycle_trackers", {})
    if not isinstance(trackers, dict):
        trackers = {}
        domain_root["_burner_cycle_trackers"] = trackers
    return trackers


def clear_burner_cycle_trackers(hass: Any) -> None:
    """Bereinigt alle laufenden Brenner-Takt-Tracker beim vollständigen Entladen."""
    if not hass or not isinstance(getattr(hass, "data", None), dict):
        return
    domain_root = hass.data.get(DOMAIN)
    if isinstance(domain_root, dict):
        domain_root.pop("_burner_cycle_trackers", None)


def _normalize_room_map(raw: Any) -> dict[str, str]:
    if not isinstance(raw, dict):
        return {}
    out: dict[str, str] = {}
    for eid, rname in raw.items():
        if isinstance(eid, str) and eid.strip():
            out[eid.strip()] = str(rname or eid).strip()
    return out


def serialize_burner_cycle_stats(
    tracker: Any,
    *,
    burner_sensor: str | None = None,
) -> dict[str, Any] | None:
    """Serialisiert den Brenner-Takt-Zustand JSON-sicher für persistente Speicherung."""
    if not isinstance(tracker, dict):
        return None
    date_str = str(tracker.get("date") or "").strip()
    if not date_str:
        return None

    norm_sensor = str(burner_sensor or tracker.get("burner_sensor") or "").strip().lower() or None

    per_room_clean: dict[str, dict[str, Any]] = {}
    raw_per_room = tracker.get("per_room_today")
    if isinstance(raw_per_room, dict):
        for eid, stats in raw_per_room.items():
            if not isinstance(eid, str) or not eid.strip() or not isinstance(stats, dict):
                continue
            per_room_clean[eid.strip()] = {
                "room_name": str(stats.get("room_name") or eid).strip(),
                "participated_cycles": _clean_non_neg_int(stats.get("participated_cycles")),
                "solo_cycles": _clean_non_neg_int(stats.get("solo_cycles")),
                "solo_short_cycles": _clean_non_neg_int(stats.get("solo_short_cycles")),
                "coupled_cycles": _clean_non_neg_int(stats.get("coupled_cycles")),
                "runtime_minutes": round(_clean_non_neg_float(stats.get("runtime_minutes")), 2),
            }

    last_off_dt = _parse_iso_dt(tracker.get("last_off_at"))
    raw_last_cycle = tracker.get("last_cycle")
    last_cycle_clean: dict[str, Any] | None = None
    if isinstance(raw_last_cycle, dict):
        st_dt = _parse_iso_dt(raw_last_cycle.get("started_at"))
        en_dt = _parse_iso_dt(raw_last_cycle.get("ended_at"))
        pause_raw = raw_last_cycle.get("pause_before_minutes")
        pause_val = (
            round(_clean_non_neg_float(pause_raw), 2)
            if pause_raw is not None
            else None
        )
        last_cycle_clean = {
            "started_at": st_dt.isoformat() if st_dt else None,
            "ended_at": en_dt.isoformat() if en_dt else None,
            "duration_minutes": round(_clean_non_neg_float(raw_last_cycle.get("duration_minutes")), 2),
            "pause_before_minutes": pause_val,
            "is_short_cycle": bool(raw_last_cycle.get("is_short_cycle", False)),
            "bundled": bool(raw_last_cycle.get("bundled", False)),
            "independent_rooms": [
                str(x) for x in (raw_last_cycle.get("independent_rooms") or []) if x
            ],
            "coupled_rooms": [
                str(x) for x in (raw_last_cycle.get("coupled_rooms") or []) if x
            ],
            "solo_room": str(raw_last_cycle["solo_room"]) if raw_last_cycle.get("solo_room") else None,
        }

    active_clean: dict[str, Any] | None = None
    raw_active = tracker.get("active_cycle")
    if isinstance(raw_active, dict):
        a_start = _parse_iso_dt(raw_active.get("started_at"))
        if a_start is not None:
            active_clean = {
                "started_at": a_start.isoformat(),
                "independent_rooms": _normalize_room_map(raw_active.get("independent_rooms")),
                "coupled_rooms": _normalize_room_map(raw_active.get("coupled_rooms")),
            }

    return {
        "burner_sensor": norm_sensor,
        "date": date_str,
        "cycles_today": _clean_non_neg_int(tracker.get("cycles_today")),
        "short_cycles_today": _clean_non_neg_int(tracker.get("short_cycles_today")),
        "total_runtime_minutes_today": round(_clean_non_neg_float(tracker.get("total_runtime_minutes_today")), 2),
        "total_pause_minutes_today": round(_clean_non_neg_float(tracker.get("total_pause_minutes_today")), 2),
        "pause_count_today": _clean_non_neg_int(tracker.get("pause_count_today")),
        "bundled_cycles_today": _clean_non_neg_int(tracker.get("bundled_cycles_today")),
        "per_room_today": per_room_clean,
        "last_off_at": last_off_dt.isoformat() if last_off_dt else None,
        "last_cycle": last_cycle_clean,
        "active_cycle": active_clean,
    }


def deserialize_burner_cycle_stats(
    raw: Any,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any] | None:
    """Stellt gespeicherte Brenner-Takt-Statistiken inkl. Datums- & Altersprüfung wieder her."""
    if not isinstance(raw, dict):
        return None
    ref_now = now_dt or dt_util.now()
    today_str = ref_now.date().isoformat()
    date_str = str(raw.get("date") or "").strip()
    if not date_str:
        return None

    last_off_dt = _parse_iso_dt(raw.get("last_off_at"), ref_now=ref_now)
    raw_last_cycle = raw.get("last_cycle") if isinstance(raw.get("last_cycle"), dict) else None

    active_cycle: dict[str, Any] | None = None
    raw_active = raw.get("active_cycle")
    if isinstance(raw_active, dict):
        a_start = _parse_iso_dt(raw_active.get("started_at"), ref_now=ref_now)
        if a_start is not None:
            age_sec = (ref_now - a_start).total_seconds()
            if -300 <= age_sec <= _ACTIVE_CYCLE_MAX_AGE_SECONDS:
                active_cycle = {
                    "started_at": a_start,
                    "independent_rooms": _normalize_room_map(raw_active.get("independent_rooms")),
                    "coupled_rooms": _normalize_room_map(raw_active.get("coupled_rooms")),
                }

    if date_str != today_str:
        restored = _empty_day_tracker(today_str)
        restored["burner_sensor"] = str(raw.get("burner_sensor") or "").strip().lower() or None
        restored["last_off_at"] = last_off_dt
        restored["last_cycle"] = raw_last_cycle
        restored["active_cycle"] = active_cycle
        return restored

    serialized = serialize_burner_cycle_stats(raw, burner_sensor=raw.get("burner_sensor"))
    if not serialized:
        return None
    serialized["last_off_at"] = last_off_dt
    serialized["active_cycle"] = active_cycle
    return serialized


def restore_burner_cycle_stats(
    hass: Any,
    burner_sensor: str | None,
    raw_stats: Any,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any] | None:
    """Stellt persistierte Brenner-Takt-Statistiken in den gemeinsamen Gruppen-Tracker her."""
    if not hass or not burner_sensor:
        return None
    norm_sensor = str(burner_sensor).strip().lower()
    if not norm_sensor:
        return None
    restored = deserialize_burner_cycle_stats(raw_stats, now_dt=now_dt)
    if not restored:
        return None
    stored_sensor = restored.get("burner_sensor")
    if stored_sensor and stored_sensor != norm_sensor:
        return None
    restored["burner_sensor"] = norm_sensor

    trackers = _get_tracker_store(hass)
    existing = trackers.get(norm_sensor)
    if existing is None or (
        int(restored.get("cycles_today") or 0) > int(existing.get("cycles_today") or 0)
        and existing.get("active_cycle") is None
    ):
        trackers[norm_sensor] = restored
        return restored
    return existing


def _collect_group_room_roles(
    hass: Any,
    norm_burner: str,
) -> tuple[dict[str, str], dict[str, str]]:
    """Ermittelt unabhängig heizende vs. nur gekoppelt/opportunistisch mitheizende Räume."""
    independent: dict[str, str] = {}
    coupled: dict[str, str] = {}
    if not hass or not isinstance(getattr(hass, "data", None), dict):
        return independent, coupled

    domain_root = hass.data.get(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return independent, coupled

    for entry_id, entry_data in list(domain_root.items()):
        if str(entry_id).startswith("_") or not isinstance(entry_data, dict):
            continue
        profile = entry_data.get("coupled_group_profile")
        if not isinstance(profile, dict):
            continue
        if profile.get("burner_sensor") != norm_burner:
            continue

        room_name = str(profile.get("room_name") or entry_id).strip()
        role = str(profile.get("heating_role") or "idle").strip().lower()
        snap = entry_data.get("_last_state_snap")

        if role == "coupled_only":
            coupled[entry_id] = room_name
            continue

        if isinstance(snap, dict):
            snap_ph = snap.get("preheat")
            if isinstance(snap_ph, dict) and snap_ph.get("is_preheating") and snap_ph.get("coupled_mode") == "piggyback":
                coupled[entry_id] = room_name
                continue
            if snap.get("is_opp_deadband") and snap.get("desired_hvac_action") == "heating":
                coupled[entry_id] = room_name
                continue
            if role == "independent" or (
                not snap.get("window_paused")
                and str(snap.get("climate_mode") or "auto").strip().lower() != "off"
                and (snap.get("desired_hvac_action") == "heating" or bool(snap.get("heating_thermostats")))
            ):
                independent[entry_id] = room_name
                continue

        if role == "independent" and not profile.get("window_open"):
            independent[entry_id] = room_name

    return independent, coupled


def _merge_cycle_rooms(
    active_cycle: dict[str, Any],
    independent: dict[str, str],
    coupled: dict[str, str],
) -> None:
    ind_map = active_cycle.setdefault("independent_rooms", {})
    coup_map = active_cycle.setdefault("coupled_rooms", {})
    for eid, name in independent.items():
        ind_map[eid] = name
        coup_map.pop(eid, None)
    for eid, name in coupled.items():
        if eid not in ind_map:
            coup_map[eid] = name


def update_burner_cycle_tracker(
    hass: Any,
    burner_sensor: str | None,
    *,
    now_dt: datetime | None = None,
) -> tuple[dict[str, Any] | None, dict[str, Any] | None]:
    """Aktualisiert den Brenner-Takt-Tracker und liefert (tracker, completed_cycle)."""
    if not hass or not burner_sensor:
        return None, None
    norm_burner = str(burner_sensor).strip().lower()
    if not norm_burner:
        return None, None

    ref_now = now_dt or dt_util.now()
    today_str = ref_now.date().isoformat()
    trackers = _get_tracker_store(hass)
    tracker = trackers.get(norm_burner)
    if not isinstance(tracker, dict):
        tracker = _empty_day_tracker(today_str)
        tracker["burner_sensor"] = norm_burner
        trackers[norm_burner] = tracker

    if tracker.get("date") != today_str and tracker.get("active_cycle") is None:
        _reset_daily_counters(tracker, today_str)

    burner_on = is_burner_entity_active(hass, norm_burner)
    independent, coupled = _collect_group_room_roles(hass, norm_burner)
    active_cycle = tracker.get("active_cycle")
    completed_cycle: dict[str, Any] | None = None

    if burner_on:
        if not isinstance(active_cycle, dict):
            if tracker.get("date") != today_str:
                _reset_daily_counters(tracker, today_str)
            active_cycle = {
                "started_at": ref_now,
                "independent_rooms": {},
                "coupled_rooms": {},
            }
            tracker["active_cycle"] = active_cycle
        _merge_cycle_rooms(active_cycle, independent, coupled)
    elif isinstance(active_cycle, dict):
        _merge_cycle_rooms(active_cycle, independent, coupled)
        raw_start = active_cycle.get("started_at")
        started_at = _align_dt(raw_start, ref_now) if isinstance(raw_start, datetime) else ref_now
        duration_sec = max(0.0, (ref_now - started_at).total_seconds())
        duration_min = round(duration_sec / 60.0, 2)
        is_short = duration_min < BURNER_SHORT_CYCLE_MINUTES

        if tracker.get("date") != today_str:
            _reset_daily_counters(tracker, today_str)

        pause_min: float | None = None
        last_off_at = tracker.get("last_off_at")
        if isinstance(last_off_at, datetime):
            aligned_off = _align_dt(last_off_at, started_at)
            pause_sec = (started_at - aligned_off).total_seconds()
            if pause_sec >= 0.0:
                pause_min = round(pause_sec / 60.0, 2)
                if aligned_off.date() == ref_now.date():
                    tracker["total_pause_minutes_today"] = round(
                        float(tracker.get("total_pause_minutes_today") or 0.0) + pause_min,
                        2,
                    )
                    tracker["pause_count_today"] = int(tracker.get("pause_count_today") or 0) + 1

        ind_map = dict(active_cycle.get("independent_rooms") or {})
        coup_map = {
            eid: rname
            for eid, rname in (active_cycle.get("coupled_rooms") or {}).items()
            if eid not in ind_map
        }
        all_eids = list(ind_map.keys()) + list(coup_map.keys())
        bundled = len(all_eids) >= 2
        solo_eid = list(ind_map.keys())[0] if (len(ind_map) == 1 and not coup_map) else None
        solo_name = ind_map.get(solo_eid) if solo_eid else None

        tracker["cycles_today"] = int(tracker.get("cycles_today") or 0) + 1
        if is_short:
            tracker["short_cycles_today"] = int(tracker.get("short_cycles_today") or 0) + 1
        tracker["total_runtime_minutes_today"] = round(
            float(tracker.get("total_runtime_minutes_today") or 0.0) + duration_min,
            2,
        )
        if bundled:
            tracker["bundled_cycles_today"] = int(tracker.get("bundled_cycles_today") or 0) + 1

        per_room = tracker.setdefault("per_room_today", {})
        for eid in all_eids:
            rname = ind_map.get(eid) or coup_map.get(eid) or eid
            r_stats = per_room.setdefault(
                eid,
                {
                    "room_name": rname,
                    "participated_cycles": 0,
                    "solo_cycles": 0,
                    "solo_short_cycles": 0,
                    "coupled_cycles": 0,
                    "runtime_minutes": 0.0,
                },
            )
            r_stats["room_name"] = rname
            r_stats["participated_cycles"] = int(r_stats.get("participated_cycles") or 0) + 1
            r_stats["runtime_minutes"] = round(
                float(r_stats.get("runtime_minutes") or 0.0) + duration_min,
                2,
            )
            if eid == solo_eid:
                r_stats["solo_cycles"] = int(r_stats.get("solo_cycles") or 0) + 1
                if is_short:
                    r_stats["solo_short_cycles"] = int(r_stats.get("solo_short_cycles") or 0) + 1
            if eid in coup_map:
                r_stats["coupled_cycles"] = int(r_stats.get("coupled_cycles") or 0) + 1

        completed_cycle = {
            "started_at": started_at.isoformat(),
            "ended_at": ref_now.isoformat(),
            "duration_minutes": duration_min,
            "pause_before_minutes": pause_min,
            "is_short_cycle": is_short,
            "bundled": bundled,
            "independent_rooms": list(ind_map.values()),
            "coupled_rooms": list(coup_map.values()),
            "solo_room": solo_name,
        }
        tracker["last_cycle"] = completed_cycle
        tracker["last_off_at"] = ref_now
        tracker["active_cycle"] = None

    return tracker, completed_cycle


def refresh_group_burner_cycle_sensors(hass: Any, burner_sensor: str | None) -> None:
    """Aktualisiert alle Brenner-Takt-Sensoren einer Heizungsgruppe sofort."""
    if not hass or not burner_sensor or not isinstance(getattr(hass, "data", None), dict):
        return
    norm_burner = str(burner_sensor).strip().lower()
    if not norm_burner:
        return
    domain_root = hass.data.get(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return
    for eid, edata in list(domain_root.items()):
        if str(eid).startswith("_") or not isinstance(edata, dict):
            continue
        profile = edata.get("coupled_group_profile")
        prof_burner = profile.get("burner_sensor") if isinstance(profile, dict) else None
        if prof_burner == norm_burner:
            for ent in get_entry_entities(hass, eid):
                if getattr(ent, "_attr_translation_key", None) == "burner_cycles":
                    async_write_ha_state_if_enabled(ent)


def get_burner_cycle_snapshot(
    hass: Any,
    config_entry: ConfigEntry,
    *,
    now_dt: datetime | None = None,
) -> dict[str, Any]:
    """Liefert den formatierten Diagnose-Snapshot für den Brenner-Takt-Sensor eines Raums."""
    burner_sensor = get_coupled_burner_sensor(config_entry)
    entry_id = getattr(config_entry, "entry_id", "") or ""
    threshold_min = int(BURNER_SHORT_CYCLE_MINUTES)

    base: dict[str, Any] = {
        "burner_sensor": burner_sensor,
        "burner_active": False,
        "current_cycle_minutes": None,
        "short_cycle_threshold_minutes": threshold_min,
        "cycles_today": 0,
        "short_cycles_today": 0,
        "avg_runtime_minutes": 0.0,
        "avg_pause_minutes": None,
        "bundled_cycles_today": 0,
        "bundling_rate_percent": 0.0,
        "top_short_cycle_room": None,
        "room_cycles_today": 0,
        "room_solo_cycles_today": 0,
        "room_solo_short_cycles_today": 0,
        "room_coupled_cycles_today": 0,
        "last_cycle": None,
    }
    if not hass or not burner_sensor:
        return base

    ref_now = now_dt or dt_util.now()
    today_str = ref_now.date().isoformat()
    trackers = _get_tracker_store(hass)
    tracker = trackers.get(burner_sensor)
    if isinstance(tracker, dict) and tracker.get("date") != today_str and tracker.get("active_cycle") is None:
        _reset_daily_counters(tracker, today_str)

    burner_active = is_burner_entity_active(hass, burner_sensor)
    base["burner_active"] = burner_active

    if not isinstance(tracker, dict):
        return base

    active_cycle = tracker.get("active_cycle")
    if burner_active and isinstance(active_cycle, dict):
        raw_start = active_cycle.get("started_at")
        if isinstance(raw_start, datetime):
            aligned_start = _align_dt(raw_start, ref_now)
            cur_min = max(0.0, (ref_now - aligned_start).total_seconds() / 60.0)
            base["current_cycle_minutes"] = round(cur_min, 1)

    cycles_today = int(tracker.get("cycles_today") or 0)
    short_today = int(tracker.get("short_cycles_today") or 0)
    total_runtime = float(tracker.get("total_runtime_minutes_today") or 0.0)
    total_pause = float(tracker.get("total_pause_minutes_today") or 0.0)
    pause_count = int(tracker.get("pause_count_today") or 0)
    bundled_today = int(tracker.get("bundled_cycles_today") or 0)

    base["cycles_today"] = cycles_today
    base["short_cycles_today"] = short_today
    base["avg_runtime_minutes"] = round(total_runtime / cycles_today, 1) if cycles_today > 0 else 0.0
    base["avg_pause_minutes"] = round(total_pause / pause_count, 1) if pause_count > 0 else None
    base["bundled_cycles_today"] = bundled_today
    base["bundling_rate_percent"] = (
        round((bundled_today / cycles_today) * 100.0, 1) if cycles_today > 0 else 0.0
    )
    base["last_cycle"] = tracker.get("last_cycle")

    per_room = tracker.get("per_room_today") or {}
    if isinstance(per_room, dict):
        room_stats = per_room.get(entry_id)
        if isinstance(room_stats, dict):
            base["room_cycles_today"] = int(room_stats.get("participated_cycles") or 0)
            base["room_solo_cycles_today"] = int(room_stats.get("solo_cycles") or 0)
            base["room_solo_short_cycles_today"] = int(room_stats.get("solo_short_cycles") or 0)
            base["room_coupled_cycles_today"] = int(room_stats.get("coupled_cycles") or 0)

        top_room_name: str | None = None
        top_short_count = 0
        for r_stats in per_room.values():
            if not isinstance(r_stats, dict):
                continue
            sc = int(r_stats.get("solo_short_cycles") or 0)
            if sc > top_short_count:
                top_short_count = sc
                top_room_name = str(r_stats.get("room_name") or "").strip() or None
        if top_room_name and top_short_count > 0:
            base["top_short_cycle_room"] = f"{top_room_name} ({top_short_count}x)"

    return base


class SmartClimateSchedulerBurnerCyclesSensor(SensorEntity):
    """Diagnose-Sensor für Brenner-Takte, Kurz-Takte (< 5 Min) und Bündelungs-Effizienz."""

    _attr_icon = "mdi:fire-circle"
    _attr_has_entity_name = True
    _attr_translation_key = "burner_cycles"
    _attr_entity_category = EntityCategory.DIAGNOSTIC
    _attr_state_class = SensorStateClass.MEASUREMENT

    def __init__(self, config_entry: ConfigEntry, hass: HomeAssistant | None = None) -> None:
        self.config_entry = config_entry
        self._hass_ref = hass
        self._attr_unique_id = f"{config_entry.entry_id}_burner_cycles"
        slug = get_config_entry_slug(config_entry)
        lang = get_ha_language(hass or getattr(config_entry, "hass", None))
        suffix = get_localized_slug_suffix("burner_cycles", lang)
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
        """Standardmäßig nur aktiviert, wenn ein Zentralheizungs-/Brenner-Sensor konfiguriert ist."""
        return bool(get_coupled_burner_sensor(self.config_entry))

    @property
    def available(self) -> bool:
        """Nur verfügbar, wenn ein Zentralheizungs-/Brenner-Sensor konfiguriert ist."""
        return bool(get_coupled_burner_sensor(self.config_entry))

    def _get_snapshot(self) -> dict[str, Any]:
        hass_obj = getattr(self, "hass", None) or getattr(self, "_hass_ref", None)
        return get_burner_cycle_snapshot(hass_obj, self.config_entry)

    @property
    def native_value(self) -> int:
        """Anzahl der abgeschlossenen Brenner-Takte heute."""
        return int(self._get_snapshot().get("cycles_today") or 0)

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Detaillierte Takt-, Kurz-Takt- (< 5 Min) und Bündelungs-Kennzahlen."""
        snap = self._get_snapshot()
        return {
            "burner_sensor": snap["burner_sensor"],
            "burner_active": snap["burner_active"],
            "current_cycle_minutes": snap["current_cycle_minutes"],
            "short_cycle_threshold_minutes": snap["short_cycle_threshold_minutes"],
            "short_cycles_today": snap["short_cycles_today"],
            "avg_runtime_minutes": snap["avg_runtime_minutes"],
            "avg_pause_minutes": snap["avg_pause_minutes"],
            "bundled_cycles_today": snap["bundled_cycles_today"],
            "bundling_rate_percent": snap["bundling_rate_percent"],
            "top_short_cycle_room": snap["top_short_cycle_room"],
            "room_cycles_today": snap["room_cycles_today"],
            "room_solo_cycles_today": snap["room_solo_cycles_today"],
            "room_solo_short_cycles_today": snap["room_solo_short_cycles_today"],
            "room_coupled_cycles_today": snap["room_coupled_cycles_today"],
            "last_cycle": snap["last_cycle"],
        }

    def _state_write_signature(self) -> Any:
        return freeze_state_signature((self.available, self.native_value, self.extra_state_attributes))

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Brenner-Takt-Sensor nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)
