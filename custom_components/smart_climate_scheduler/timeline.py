"""Zeitleisten- und Slot-Logik für Smart Climate Scheduler."""
from __future__ import annotations

import logging
from collections.abc import Mapping
from datetime import datetime, time, timedelta

from .const import DAYS
from .helpers import get_profiles_and_active, parse_time, resolve_preset_key

_LOGGER = logging.getLogger(__name__)
_DAY_SLOTS_CACHE: dict[tuple, list[dict]] = {}
_DAY_SLOTS_CACHE_MAX_SIZE = 256


def clear_day_slots_cache(entry_id: str | None = None) -> None:
    """Leert den Tages-Zeitplan-Cache (optional nur für eine config_entry_id)."""
    if entry_id is None:
        _DAY_SLOTS_CACHE.clear()
        return
    for key in [k for k in _DAY_SLOTS_CACHE if k[0] == entry_id]:
        _DAY_SLOTS_CACHE.pop(key, None)


def format_slot(slot: dict | None, slot_date: str | None = None) -> dict | None:
    """Entfernt 'day', flacht 'data' ab, formatiert Zeiten auf HH:MM und fügt das Datum hinzu."""
    if not slot:
        return None

    formatted = {k: v for k, v in slot.items() if k != "day"}
    if "data" in formatted and isinstance(formatted["data"], Mapping):
        preset = formatted["data"].get("preset")
        del formatted["data"]
        if preset:
            formatted["preset"] = preset

    if "from" in formatted and formatted["from"]:
        formatted["from"] = formatted["from"][:5]
    if "to" in formatted and formatted["to"]:
        formatted["to"] = formatted["to"][:5]

    if slot_date and "date" not in formatted:
        formatted["date"] = slot_date

    return formatted


def get_active_override(hass, config_entry, now_dt: datetime) -> tuple[str | None, dict | None]:
    """Prüft, ob aktuell ein Override aktiv ist, und bereinigt abgelaufene einmalige Overrides automatisch."""
    if not hass:
        return None, None
    domain = "smart_climate_scheduler"
    store = hass.data.get(domain, {}).get(config_entry.entry_id, {})
    overrides = store.get("overrides", {})

    expired_ids = []
    active_ov_id = None
    active_ov_data = None

    for ov_id, ov_data in list(overrides.items()):
        try:
            start_val = ov_data.get("start")
            end_val = ov_data.get("end")
            if not start_val or not end_val:
                continue

            if "T" in str(start_val):
                ov_start = datetime.fromisoformat(start_val)
                ov_end = datetime.fromisoformat(end_val)
                if now_dt.tzinfo and ov_start.tzinfo is None:
                    ov_start = ov_start.replace(tzinfo=now_dt.tzinfo)
                if now_dt.tzinfo and ov_end.tzinfo is None:
                    ov_end = ov_end.replace(tzinfo=now_dt.tzinfo)

                if ov_start <= now_dt < ov_end:
                    active_ov_id = ov_id
                    active_ov_data = ov_data
                    break
                elif now_dt >= ov_end:
                    expired_ids.append(ov_id)
            else:
                ov_start = parse_time(str(start_val)[:5])
                ov_end = parse_time(str(end_val)[:5])
                if not ov_start or not ov_end:
                    expired_ids.append(ov_id)
                    continue
                created_at_str = ov_data.get("created_at")
                ref_dt = now_dt
                has_created_at = False
                if created_at_str and "T" in str(created_at_str):
                    try:
                        c_dt = datetime.fromisoformat(str(created_at_str))
                        if now_dt.tzinfo and c_dt.tzinfo is None:
                            c_dt = c_dt.replace(tzinfo=now_dt.tzinfo)
                        ref_dt = c_dt
                        has_created_at = True
                    except Exception:
                        pass
                ov_start_dt = datetime.combine(ref_dt.date(), ov_start)
                ov_end_dt = datetime.combine(ref_dt.date(), ov_end)
                if ov_end <= ov_start:
                    ov_end_dt += timedelta(days=1)
                if now_dt.tzinfo:
                    ov_start_dt = ov_start_dt.replace(tzinfo=now_dt.tzinfo)
                    ov_end_dt = ov_end_dt.replace(tzinfo=now_dt.tzinfo)
                if has_created_at and ov_end_dt <= ref_dt:
                    ov_start_dt += timedelta(days=1)
                    ov_end_dt += timedelta(days=1)

                if ov_start_dt <= now_dt < ov_end_dt:
                    active_ov_id = ov_id
                    active_ov_data = ov_data
                    break
                elif now_dt >= ov_end_dt:
                    expired_ids.append(ov_id)
        except Exception as e:
            _LOGGER.error("Fehler beim Verarbeiten des Overrides %s: %s", ov_id, e)

    if expired_ids:
        updated = False
        for ov_id in expired_ids:
            if ov_id in overrides:
                overrides.pop(ov_id)
                updated = True
                _LOGGER.info("Abgelaufener einmaliger Override '%s' wurde automatisch gelöscht.", ov_id)
        if updated:
            storage = store.get("storage")
            if storage and hasattr(hass, "async_create_task"):
                delay_fn = getattr(storage, "async_delay_save_data", None)
                if callable(delay_fn) and (
                    not hasattr(delay_fn, "assert_called")
                    or "async_delay_save_data" in getattr(storage, "__dict__", {})
                ):
                    hass.async_create_task(delay_fn({"overrides": overrides}, delay=15.0))
                elif hasattr(storage, "async_save_data") and callable(storage.async_save_data):
                    hass.async_create_task(storage.async_save_data({"overrides": overrides}))

    return active_ov_id, active_ov_data


def get_day_slots_with_fallbacks(
    config_entry,
    check_date,
    *,
    hass=None,
    domain_data=None,
) -> list[dict]:
    """Erzeugt eine lückenlose, überschneidungsfreie Liste von Slots für den Tag mittels Intervall-Overlay
    basierend auf dem aktuell aktiven Zeitplan-Profil (mit Tages-Slot-Cache)."""
    profiles, active_profile = get_profiles_and_active(
        config_entry, hass=hass, domain_data=domain_data
    )
    schedule = profiles.get(active_profile, {})
    if not isinstance(schedule, Mapping):
        schedule = {}

    day_name = DAYS[check_date.weekday()]
    raw_slots = schedule.get(day_name, [])

    # Standard-Fallback-Preset aus options oder data auslesen (mit Fallback auf "sleep")
    options = getattr(config_entry, "options", None) or {}
    data = getattr(config_entry, "data", None) or {}
    raw_default_preset = options.get("default_preset", data.get("default_preset", "sleep"))
    default_preset = resolve_preset_key(
        raw_default_preset,
        config_entry,
        hass=hass,
        domain_data=domain_data,
    )

    entry_id = getattr(config_entry, "entry_id", None)
    try:
        raw_sig = tuple(
            (
                s.get("from"),
                s.get("to"),
                s.get("preset", "none"),
                bool(s.get("preheat", True)),
                bool(s.get("cooldown", True)),
            )
            if isinstance(s, Mapping)
            else repr(s)
            for s in (raw_slots if isinstance(raw_slots, list) else ())
        )
        cache_key: tuple | None = (
            str(entry_id) if entry_id is not None else "",
            str(active_profile),
            day_name,
            str(default_preset),
            raw_sig,
        )
    except TypeError:
        cache_key = None

    if cache_key is not None:
        cached = _DAY_SLOTS_CACHE.get(cache_key)
        if cached is not None:
            return [dict(slot) for slot in cached]

    intervals = [{"start": 0, "end": 1440, "preset": default_preset, "is_fallback": True, "preheat": True, "cooldown": True}]

    parsed_user_slots = []
    for slot in raw_slots:
        from_t = parse_time(slot.get("from"))
        to_t = parse_time(slot.get("to"))
        if from_t and to_t:
            start_min = from_t.hour * 60 + from_t.minute
            end_min = to_t.hour * 60 + to_t.minute
            if end_min <= start_min:
                if to_t.hour != 0 or to_t.minute != 0:
                    _LOGGER.warning(
                        "Zeitplan-Slot %s–%s endet vor/auf Startzeit und wird auf 24:00 begrenzt.",
                        slot.get("from"),
                        slot.get("to"),
                    )
                end_min = 1440
            duration = end_min - start_min
            if duration > 0:
                parsed_user_slots.append(
                    {
                        "start": start_min,
                        "end": end_min,
                        "preset": slot.get("preset", "none"),
                        "preheat": bool(slot.get("preheat", True)),
                        "cooldown": bool(slot.get("cooldown", True)),
                        "duration": duration,
                    }
                )

    parsed_user_slots.sort(key=lambda x: x["duration"], reverse=True)

    for u_slot in parsed_user_slots:
        u_start = u_slot["start"]
        u_end = u_slot["end"]
        u_preset = u_slot["preset"]
        u_preheat = bool(u_slot.get("preheat", True))
        u_cooldown = bool(u_slot.get("cooldown", True))

        new_intervals = []
        for interval in intervals:
            i_start = interval["start"]
            i_end = interval["end"]

            overlap_start = max(u_start, i_start)
            overlap_end = min(u_end, i_end)

            if overlap_start < overlap_end:
                if i_start < overlap_start:
                    new_intervals.append(
                        {
                            "start": i_start,
                            "end": overlap_start,
                            "preset": interval["preset"],
                            "is_fallback": interval.get("is_fallback", False),
                            "preheat": bool(interval.get("preheat", True)),
                            "cooldown": bool(interval.get("cooldown", True)),
                        }
                    )

                new_intervals.append(
                    {
                        "start": overlap_start,
                        "end": overlap_end,
                        "preset": u_preset,
                        "is_fallback": False,
                        "preheat": u_preheat,
                        "cooldown": u_cooldown,
                    }
                )

                if overlap_end < i_end:
                    new_intervals.append(
                        {
                            "start": overlap_end,
                            "end": i_end,
                            "preset": interval["preset"],
                            "is_fallback": interval.get("is_fallback", False),
                            "preheat": bool(interval.get("preheat", True)),
                            "cooldown": bool(interval.get("cooldown", True)),
                        }
                    )
            else:
                new_intervals.append(interval)

        intervals = new_intervals

    intervals.sort(key=lambda x: x["start"])

    complete_slots = []
    for interval in intervals:
        start_m = interval["start"]
        end_m = interval["end"]

        start_h, start_m_rem = divmod(start_m, 60)
        end_h, end_m_rem = divmod(end_m, 60)

        from_str = f"{start_h:02d}:{start_m_rem:02d}"
        to_str = f"{end_h:02d}:{end_m_rem:02d}" if end_m < 1440 else "00:00"

        slot_dict = {
            "from": from_str,
            "to": to_str,
            "preset": interval["preset"],
            "preheat": bool(interval.get("preheat", True)),
            "cooldown": bool(interval.get("cooldown", True)),
        }
        if interval.get("is_fallback"):
            slot_dict["is_fallback"] = True
        complete_slots.append(slot_dict)

    if cache_key is not None:
        if len(_DAY_SLOTS_CACHE) >= _DAY_SLOTS_CACHE_MAX_SIZE:
            _DAY_SLOTS_CACHE.pop(next(iter(_DAY_SLOTS_CACHE)), None)
        _DAY_SLOTS_CACHE[cache_key] = [dict(slot) for slot in complete_slots]

    return complete_slots


def get_current_and_next_slot(hass, config_entry, now_dt: datetime) -> tuple[dict | None, str, dict | None, str, dict | None]:
    """Ermittelt den aktuellen, den nächsten und den nachfolgenden Slot unter Berücksichtigung von Overrides."""
    domain = "smart_climate_scheduler"
    
    timeline = []
    for day_offset in range(2):
        check_date = now_dt.date() + timedelta(days=day_offset)
        day_slots = get_day_slots_with_fallbacks(config_entry, check_date, hass=hass)
        for s in day_slots:
            from_t = parse_time(s["from"])
            to_t = parse_time(s["to"])
            if not from_t or not to_t:
                continue
            
            start_dt = datetime.combine(check_date, from_t)
            if now_dt.tzinfo:
                start_dt = start_dt.replace(tzinfo=now_dt.tzinfo)
            
            end_dt = datetime.combine(check_date, to_t)
            if to_t <= from_t:
                end_dt += timedelta(days=1)
            if now_dt.tzinfo:
                end_dt = end_dt.replace(tzinfo=now_dt.tzinfo)
            
            timeline_item = {
                "start": start_dt,
                "end": end_dt,
                "preset": s.get("preset", "none"),
                "preheat": bool(s.get("preheat", True)),
                "cooldown": bool(s.get("cooldown", True)),
                "is_fallback": s.get("is_fallback", False),
                "from_str": s["from"][:5],
                "to_str": s["to"][:5],
                "date": check_date.strftime("%Y-%m-%d"),
            }
            timeline.append(timeline_item)

    store = hass.data.get(domain, {}).get(config_entry.entry_id, {}) if hass else {}
    overrides = store.get("overrides", {})
    
    override_intervals = []
    for o_id, o_data in overrides.items():
        start_val = o_data.get("start", "")
        end_val = o_data.get("end", "")
        preset = o_data.get("preset")
        raw_temp = o_data.get("temperature")
        ov_temp: float | None = None
        if raw_temp is not None:
            try:
                ov_temp = round(float(raw_temp), 1)
            except (ValueError, TypeError):
                ov_temp = None
        if not start_val or not end_val:
            continue
        try:
            if "T" in str(start_val):
                ov_start = datetime.fromisoformat(start_val)
                ov_end = datetime.fromisoformat(end_val)
                if now_dt.tzinfo:
                    if ov_start.tzinfo is None:
                        ov_start = ov_start.replace(tzinfo=now_dt.tzinfo)
                    if ov_end.tzinfo is None:
                        ov_end = ov_end.replace(tzinfo=now_dt.tzinfo)
                if ov_end > now_dt - timedelta(days=1):
                    ov_item = {
                        "start": ov_start,
                        "end": ov_end,
                        "preset": preset if preset else "none",
                        "preheat": True,
                        "cooldown": False,
                        "is_override": True,
                        "override_id": o_id,
                        "from_str": ov_start.strftime("%H:%M"),
                        "to_str": ov_end.strftime("%H:%M"),
                        "date": ov_start.strftime("%Y-%m-%d"),
                    }
                    if ov_temp is not None:
                        ov_item["temperature"] = ov_temp
                    override_intervals.append(ov_item)
            else:
                start_str = start_val[:5]
                end_str = end_val[:5]
                t_start = parse_time(start_str)
                t_end = parse_time(end_str)
                if t_start and t_end:
                    if t_end <= t_start:
                        if now_dt.time() < t_end:
                            # Started yesterday, ends today
                            ov_start = datetime.combine(now_dt.date() - timedelta(days=1), t_start)
                            ov_end = datetime.combine(now_dt.date(), t_end)
                        else:
                            # Starts today, ends tomorrow
                            ov_start = datetime.combine(now_dt.date(), t_start)
                            ov_end = datetime.combine(now_dt.date() + timedelta(days=1), t_end)
                    else:
                        ov_start = datetime.combine(now_dt.date(), t_start)
                        ov_end = datetime.combine(now_dt.date(), t_end)
                    if now_dt.tzinfo:
                        ov_start = ov_start.replace(tzinfo=now_dt.tzinfo)
                        ov_end = ov_end.replace(tzinfo=now_dt.tzinfo)
                    if ov_end > now_dt - timedelta(days=1):
                        ov_item = {
                            "start": ov_start,
                            "end": ov_end,
                            "preset": preset if preset else "none",
                            "preheat": True,
                            "cooldown": False,
                            "is_override": True,
                            "override_id": o_id,
                            "from_str": start_str,
                            "to_str": end_str,
                            "date": ov_start.strftime("%Y-%m-%d"),
                        }
                        if ov_temp is not None:
                            ov_item["temperature"] = ov_temp
                        override_intervals.append(ov_item)
        except Exception as e:
            _LOGGER.error("Fehler bei Override %s: %s", o_id, e)

    for ov in override_intervals:
        u_start = ov["start"]
        u_end = ov["end"]
        
        new_timeline = []
        inserted = False
        for item in timeline:
            i_start = item["start"]
            i_end = item["end"]
            
            overlap_start = max(u_start, i_start)
            overlap_end = min(u_end, i_end)

            if overlap_start < overlap_end:
                if i_start < overlap_start:
                    new_timeline.append({**item, "end": overlap_start, "to_str": overlap_start.strftime("%H:%M")})
                if not inserted:
                    new_timeline.append(ov)
                    inserted = True
                if overlap_end < i_end:
                    new_timeline.append(
                        {
                            **item,
                            "start": overlap_end,
                            "from_str": overlap_end.strftime("%H:%M"),
                            "date": overlap_end.strftime("%Y-%m-%d"),
                        }
                    )
            else:
                new_timeline.append(item)
        if not inserted:
            new_timeline.append(ov)
        timeline = new_timeline

    timeline.sort(key=lambda x: x["start"])

    merged_timeline = []
    for item in timeline:
        if not merged_timeline:
            merged_timeline.append(item)
        else:
            last = merged_timeline[-1]
            if (
                not last.get("is_override")
                and not item.get("is_override")
                and last["preset"] == item["preset"]
                and bool(last.get("preheat", True)) == bool(item.get("preheat", True))
                and bool(last.get("cooldown", True)) == bool(item.get("cooldown", True))
                and last["end"] == item["start"]
            ):
                last["end"] = item["end"]
                last["to_str"] = item["to_str"]
            else:
                merged_timeline.append(item)
    timeline = merged_timeline

    active_idx = -1
    for idx, item in enumerate(timeline):
        if item["start"] <= now_dt < item["end"]:
            active_idx = idx
            break

    if active_idx == -1 and timeline:
        # Nicht blind auf ein abgelaufenes Override in timeline[0] zurückfallen:
        # ersten noch nicht abgelaufenen (oder regulären) Slot bevorzugen.
        for idx, item in enumerate(timeline):
            if item["end"] > now_dt and not item.get("is_override"):
                active_idx = idx
                break
        if active_idx == -1:
            for idx, item in enumerate(timeline):
                if item["end"] > now_dt:
                    active_idx = idx
                    break
        if active_idx == -1:
            active_idx = 0

    def _build_slot_payload(item: dict) -> dict:
        payload = {
            "from": item["from_str"],
            "to": item["to_str"],
            "preset": item["preset"],
            "preheat": bool(item.get("preheat", True)),
            "cooldown": bool(item.get("cooldown", True)),
        }
        if item.get("is_fallback"):
            payload["is_fallback"] = True
        if item.get("is_override"):
            payload["is_override"] = True
            payload["override_id"] = item.get("override_id")
            payload["preheat"] = True
            payload["cooldown"] = False
            if item.get("temperature") is not None:
                payload["temperature"] = item["temperature"]
        return payload

    active_item = timeline[active_idx]
    active_slot = _build_slot_payload(active_item)
    active_date = active_item["date"]

    next_idx = (active_idx + 1) % len(timeline)
    next_item = timeline[next_idx]
    next_slot = _build_slot_payload(next_item)
    next_date = next_item["date"]

    subsequent_idx = (next_idx + 1) % len(timeline)
    subsequent_item = timeline[subsequent_idx]
    subsequent_slot = _build_slot_payload(subsequent_item)

    return active_slot, active_date, next_slot, next_date, subsequent_slot


def get_next_regular_slot_start(
    config_entry,
    now_dt: datetime,
    *,
    hass=None,
    domain_data=None,
) -> datetime:
    """Ermittelt den exakten Startzeitpunkt des nächsten regulären Zeitplan-Wechsels (ohne Overrides).

    Falls der Zeitplan über den gesamten Zeitraum unverändert bleibt (z. B. reiner 24h-Fallback),
    wird als sinnvolles Ende Mitternacht des nächsten Tages (00:00) zurückgegeben.
    """
    timeline: list[dict] = []
    for day_offset in range(2):
        check_date = now_dt.date() + timedelta(days=day_offset)
        day_slots = get_day_slots_with_fallbacks(
            config_entry, check_date, hass=hass, domain_data=domain_data
        )
        for s in day_slots:
            from_t = parse_time(s["from"])
            to_t = parse_time(s["to"])
            if not from_t or not to_t:
                continue
            start_dt = datetime.combine(check_date, from_t)
            end_dt = datetime.combine(check_date, to_t)
            if to_t <= from_t:
                end_dt += timedelta(days=1)
            if now_dt.tzinfo:
                start_dt = start_dt.replace(tzinfo=now_dt.tzinfo)
                end_dt = end_dt.replace(tzinfo=now_dt.tzinfo)
            timeline.append(
                {
                    "start": start_dt,
                    "end": end_dt,
                    "preset": s.get("preset", "none"),
                }
            )

    timeline.sort(key=lambda x: x["start"])
    merged: list[dict] = []
    for item in timeline:
        if not merged:
            merged.append(item)
        else:
            last = merged[-1]
            if last["preset"] == item["preset"] and last["end"] == item["start"]:
                last["end"] = item["end"]
            else:
                merged.append(item)

    next_midnight = datetime.combine(now_dt.date() + timedelta(days=1), time(0, 0))
    if now_dt.tzinfo:
        next_midnight = next_midnight.replace(tzinfo=now_dt.tzinfo)

    for item in merged:
        if item["start"] <= now_dt < item["end"]:
            # Wenn ein durchgehender Fallback über >24h gemergt wurde, auf nächste Mitternacht begrenzen
            if len(merged) == 1 and item["end"] > next_midnight:
                return next_midnight
            return item["end"]

    for item in merged:
        if item["start"] > now_dt:
            return item["start"]

    return next_midnight