"""Frontend static hosting, JS resource registration, and WebSocket API for the Timeline Lovelace Card."""
from __future__ import annotations

import asyncio
import copy
import hashlib
import inspect
import logging
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from .actions import PRESET_TRANSLATIONS
from .anomaly import evaluate_and_update_anomaly
from .const import (
    CONF_AWAY_NEAR_PRESET,
    CONF_AWAY_PRESET,
    CONF_CUSTOM_PRESETS,
    CONF_DEFAULT_PRESET,
    DAYS,
    DEFAULT_FALLBACK_PRESET,
    DOMAIN,
    VERSION,
)
from .evaluation import evaluate_state, invalidate_eval_cache
from .helpers import (
    async_save_entry_store_data,
    async_write_ha_state_if_enabled,
    bind_entry_runtime,
    compute_room_desired_heating_state,
    convert_to_celsius,
    get_climate_entities,
    get_custom_presets,
    get_effective_window_open,
    get_ha_language,
    get_profiles_and_active,
    get_raw_window_open,
    get_room_temp_sensors,
    get_window_delays,
    get_window_sensors,
    normalize_custom_presets,
    normalize_profiles_dict,
    parse_time,
    reset_idle_correction,
    resolve_entry_entity_id,
    resolve_preset_key,
    safe_float as _safe_float,
)
from .timeline import clear_day_slots_cache
from .trv_dispatch import async_dispatch_trv_hvac_mode, reset_trv_dispatch_state

_LOGGER = logging.getLogger(__name__)

FRONTEND_URL_BASE = "/smart_climate_scheduler_files"
CARD_JS_FILENAME = "smart-climate-scheduler-card.js"
DEFAULT_PRESETS = ["none", "home", "away", "boost", "comfort", "eco", "sleep", "activity"]


def _compute_card_js_digest(card_path: Path) -> str | None:
    """Read the Lovelace card JS bytes in an executor thread and return a short SHA-256 hash."""
    try:
        return hashlib.sha256(card_path.read_bytes()).hexdigest()[:8]
    except OSError:
        return None


def get_card_js_url(version: str = VERSION, digest: str | None = None) -> str:
    """Return the static URL path (with version + optional content-hash cache buster) for the Lovelace card JS."""
    if digest:
        return f"{FRONTEND_URL_BASE}/{CARD_JS_FILENAME}?v={version}-{digest}"
    return f"{FRONTEND_URL_BASE}/{CARD_JS_FILENAME}?v={version}"


def _normalize_time_str(raw_val: Any) -> str | None:
    """Normalize HH:MM or HH:MM:SS into HH:MM:SS (mapping 24:00 to 23:59:00 for parse_time compatibility)."""
    if raw_val is None:
        return None
    s = str(raw_val).strip()
    if s.startswith("24:00"):
        return "23:59:00"
    parsed = parse_time(s)
    if not parsed:
        return None
    return f"{parsed.hour:02d}:{parsed.minute:02d}:00"


def _normalize_schedule_dict(raw_schedule: Mapping | None) -> dict[str, list[dict[str, Any]]]:
    """Return a clean 7-day normalized schedule dict."""
    result: dict[str, list[dict[str, Any]]] = {day: [] for day in DAYS}
    if not isinstance(raw_schedule, Mapping):
        return result
    for day in DAYS:
        day_slots = raw_schedule.get(day, [])
        cleaned: list[dict[str, Any]] = []
        if isinstance(day_slots, list):
            for slot in day_slots:
                if not isinstance(slot, Mapping):
                    continue
                from_norm = _normalize_time_str(slot.get("from"))
                to_norm = _normalize_time_str(slot.get("to"))
                if not from_norm or not to_norm or from_norm >= to_norm:
                    continue
                preset = slot.get("preset")
                if not preset and isinstance(slot.get("data"), Mapping):
                    preset = slot["data"].get("preset")
                cleaned.append(
                    {
                        "from": from_norm,
                        "to": to_norm,
                        "preset": str(preset or "none").strip() or "none",
                        "preheat": bool(slot.get("preheat", True)),
                        "cooldown": bool(slot.get("cooldown", True)),
                    }
                )
        cleaned.sort(key=lambda item: item["from"])
        result[day] = cleaned
    return result


def _normalize_all_profiles(
    config_entry: Any,
    hass: Any = None,
    domain_data: dict | None = None,
) -> tuple[dict[str, dict[str, list[dict[str, Any]]]], str]:
    """Read and normalize all schedule profiles + active profile name from Store/runtime or entry fallback."""
    raw_profiles, active_profile = get_profiles_and_active(
        config_entry, hass=hass, domain_data=domain_data
    )
    normalized = {
        str(name): _normalize_schedule_dict(sched)
        for name, sched in raw_profiles.items()
    }
    if not normalized:
        normalized = {"Standard": _normalize_schedule_dict({})}
    if active_profile not in normalized:
        active_profile = list(normalized.keys())[0]
    return normalized, active_profile


def _resolve_target_entry(hass: Any, entry_id: str | None = None, entity_id: str | None = None):
    """Resolve the matching ConfigEntry and domain_data from entry_id or entity_id."""
    if not hass:
        return None, None

    domain_entries = hass.data.get(DOMAIN, {})
    target_eid = entry_id

    if not target_eid and entity_id:
        for sensor in hass.data.get(f"{DOMAIN}_sensors", []):
            if getattr(sensor, "entity_id", None) == entity_id and getattr(sensor, "config_entry", None):
                target_eid = sensor.config_entry.entry_id
                break

        if not target_eid:
            try:
                from homeassistant.helpers import entity_registry as er

                ent_reg = er.async_get(hass)
                reg_entry = ent_reg.async_get(entity_id) if ent_reg else None
                if reg_entry and reg_entry.config_entry_id in domain_entries:
                    target_eid = reg_entry.config_entry_id
            except Exception:
                pass

        if not target_eid:
            for eid, store in domain_entries.items():
                if not isinstance(store, dict) or eid.startswith("_"):
                    continue
                ce = hass.config_entries.async_get_entry(eid)
                if ce:
                    if entity_id in get_climate_entities(ce):
                        target_eid = eid
                        break

    if not target_eid and not entry_id and not entity_id:
        real_eids = [k for k, v in domain_entries.items() if isinstance(v, dict) and not k.startswith("_")]
        if len(real_eids) == 1:
            target_eid = real_eids[0]

    if not target_eid:
        return None, None

    entry_obj = hass.config_entries.async_get_entry(target_eid)
    domain_data = domain_entries.get(target_eid)
    if entry_obj is not None and isinstance(domain_data, dict):
        bind_entry_runtime(hass, entry_obj, domain_data)
    return entry_obj, domain_data


def _build_schedule_payload(
    hass: Any,
    entry_obj: Any,
    domain_data: dict | None,
    *,
    include_available_rooms: bool = True,
) -> dict[str, Any]:
    """Assemble full schedule, live status, and linked entity metadata for the Lovelace card."""
    lang = get_ha_language(hass)
    schedule_entity_id = resolve_entry_entity_id(
        hass,
        entry_obj,
        "sensor",
        "schedule",
        runtime_key="main_sensor",
    )
    profile_select_entity_id = resolve_entry_entity_id(
        hass,
        entry_obj,
        "select",
        "schedule_profile",
        runtime_key="profile_select",
    )
    anomaly_entity_id = resolve_entry_entity_id(
        hass,
        entry_obj,
        "binary_sensor",
        "anomaly",
        fallback_suffix="binary_anomaly",
        runtime_key="anomaly_binary_sensor",
    )
    virtual_climate_entity_id = resolve_entry_entity_id(
        hass,
        entry_obj,
        "climate",
        "climate",
        fallback_suffix="room_thermostat",
        runtime_key="climate_entity",
    )

    profiles, active_profile = _normalize_all_profiles(
        entry_obj, hass=hass, domain_data=domain_data
    )

    climate_entities = get_climate_entities(entry_obj)
    climate_entity = climate_entities[0] if climate_entities else ""
    custom_presets = get_custom_presets(entry_obj, hass=hass, domain_data=domain_data)
    room_temp_sensors = get_room_temp_sensors(entry_obj)
    room_temp_sensor = room_temp_sensors[0] if room_temp_sensors else None
    window_sensors = get_window_sensors(entry_obj)
    open_delay_min, close_delay_min, win_pause_enabled = get_window_delays(entry_obj)

    raw_default_preset = entry_obj.options.get(
        CONF_DEFAULT_PRESET,
        entry_obj.data.get(CONF_DEFAULT_PRESET, DEFAULT_FALLBACK_PRESET),
    )
    default_preset = resolve_preset_key(
        raw_default_preset, entry_obj, hass=hass, domain_data=domain_data
    )

    states_mgr = getattr(hass, "states", None)
    climate_state = states_mgr.get(climate_entity) if climate_entity and states_mgr else None
    thermostat_states: list[dict[str, Any]] = []
    for cl_id in climate_entities:
        st = states_mgr.get(cl_id) if states_mgr else None
        attrs = (getattr(st, "attributes", None) or {}) if st else {}
        st_val = getattr(st, "state", None) if st else None
        available = bool(
            st is not None
            and str(st_val or "").strip().lower() not in ("unavailable", "unknown", "none", "")
        )
        raw_t = attrs.get("current_temperature")
        cur_t_raw = _safe_float(raw_t, None, allow_zero_or_negative=True) if raw_t is not None else None
        cur_t = round(convert_to_celsius(hass, cur_t_raw, st), 2) if cur_t_raw is not None else None
        tgt_t_raw = (
            _safe_float(attrs.get("temperature"), None, allow_zero_or_negative=True)
            if attrs.get("temperature") is not None
            else None
        )
        tgt_t = round(convert_to_celsius(hass, tgt_t_raw, st), 2) if tgt_t_raw is not None else None
        ic_profiles = (
            domain_data.get("idle_correction_trv_profiles", {})
            if isinstance(domain_data, dict)
            else {}
        )
        ic_heating_devices = (
            domain_data.get("idle_correction_heating_devices", {})
            if isinstance(domain_data, dict)
            else {}
        )
        ic_idle_devices = (
            domain_data.get("idle_correction_devices", {})
            if isinstance(domain_data, dict)
            else {}
        )
        ic_prof = ic_profiles.get(cl_id) if isinstance(ic_profiles, dict) else None
        h_dev = ic_heating_devices.get(cl_id) if isinstance(ic_heating_devices, dict) else None
        i_dev = ic_idle_devices.get(cl_id) if isinstance(ic_idle_devices, dict) else None
        thermostat_states.append(
            {
                "entity_id": cl_id,
                "state": st_val,
                "hvac_action": attrs.get("hvac_action"),
                "current_temperature": cur_t,
                "target_temperature": tgt_t,
                "available": available,
                "idle_correction_open_offset": float(ic_prof.get("open_offset", 0.0)) if isinstance(ic_prof, dict) else 0.0,
                "idle_correction_hold_offset": float(ic_prof.get("hold_offset", 0.0)) if isinstance(ic_prof, dict) else 0.0,
                "idle_correction_stable_cycles": int(ic_prof.get("stable_cycles", 0)) if isinstance(ic_prof, dict) else 0,
                "idle_correction_heating_phase": str(h_dev.get("phase", "idle")) if isinstance(h_dev, dict) else "idle",
                "idle_correction_heating_active_offset": float(h_dev.get("current_offset", 0.0)) if isinstance(h_dev, dict) else 0.0,
                "idle_correction_close_offset": float(ic_prof.get("close_offset", 0.0)) if isinstance(ic_prof, dict) else 0.0,
                "idle_correction_close_hold_offset": float(ic_prof.get("close_hold_offset", 0.0)) if isinstance(ic_prof, dict) else 0.0,
                "idle_correction_close_stable_cycles": int(ic_prof.get("close_stable_cycles", 0)) if isinstance(ic_prof, dict) else 0,
                "idle_correction_phase": str(i_dev.get("phase", "idle")) if isinstance(i_dev, dict) else "idle",
                "idle_correction_active_offset": float(i_dev.get("current_offset", 0.0)) if isinstance(i_dev, dict) else 0.0,
            }
        )

    state_snap = compute_room_desired_heating_state(
        hass, entry_obj, domain_data, eval_fn=evaluate_state
    )
    current_temp = state_snap["current_temp"]
    room_temp_source = state_snap["room_temp_source"]
    target_temp = state_snap["target_temp"]
    climate_mode = state_snap["climate_mode"]
    automation_enabled = climate_mode == "auto"
    hvac_mode = climate_mode
    hvac_action = state_snap["desired_hvac_action"]

    preset_temperatures: dict[str, float] = {}
    preset_labels: dict[str, str] = {}
    preset_colors: dict[str, str] = {}
    supported_presets = [p["id"] for p in custom_presets]
    for p in custom_presets:
        p_id = p["id"]
        preset_temperatures[p_id] = round(float(p["temperature"]), 1)
        preset_labels[p_id] = p["name"]
        preset_colors[p_id] = p["color"]
    preset_labels.setdefault(
        "none",
        PRESET_TRANSLATIONS["none"].get(lang, PRESET_TRANSLATIONS["none"]["en"]),
    )

    eval_preset = state_snap["preset"]
    preheat = state_snap["preheat"]
    cooldown = state_snap["cooldown"]
    active_slot = state_snap["active_slot"]
    next_slot = state_snap["next_slot"]
    next_action = state_snap["next_action"]
    debug_info = state_snap["debug_info"]

    overrides = copy.deepcopy(domain_data.get("overrides", {})) if isinstance(domain_data, dict) else {}

    raw_win_open, _ = get_raw_window_open(hass, entry_obj, climate_entities)
    eff_win_open = get_effective_window_open(domain_data, hass, entry_obj)
    w_state = domain_data.get("window_state") if isinstance(domain_data, dict) else None
    win_pending_action = w_state.get("pending_action") if isinstance(w_state, dict) else None
    win_pending_until = w_state.get("pending_until") if isinstance(w_state, dict) else None

    # List all configured rooms only when requested (avoid N*N fan-out in overview/bulk calls)
    available_rooms: list[dict[str, Any]] = _list_available_rooms(hass) if include_available_rooms else []

    anomaly_snap = evaluate_and_update_anomaly(hass, entry_obj, domain_data)

    payload: dict[str, Any] = {
        "entry_id": entry_obj.entry_id,
        "room_name": entry_obj.title or entry_obj.data.get("name") or entry_obj.entry_id,
        "language": lang,
        "version": VERSION,
        "profiles": profiles,
        "active_profile": active_profile,
        "default_preset": default_preset,
        "custom_presets": custom_presets,
        "supported_presets": supported_presets,
        "preset_temperatures": preset_temperatures,
        "preset_labels": preset_labels,
        "preset_colors": preset_colors,
        "climate_entity": climate_entity,
        "climate_entities": climate_entities,
        "thermostat_states": thermostat_states,
        "room_temp_sensor": room_temp_sensor,
        "room_temp_sensors": room_temp_sensors,
        "room_temp_source": room_temp_source,
        "window_sensors": window_sensors,
        "window_open": eff_win_open,
        "window_raw_open": raw_win_open,
        "window_pending_action": win_pending_action,
        "window_pending_until": win_pending_until,
        "window_open_delay_minutes": open_delay_min,
        "window_close_delay_minutes": close_delay_min,
        "window_pause_enabled": win_pause_enabled,
        "schedule_entity_id": schedule_entity_id,
        "profile_select_entity_id": profile_select_entity_id,
        "anomaly_entity_id": anomaly_entity_id,
        "virtual_climate_entity_id": virtual_climate_entity_id,
        "climate_mode": climate_mode,
        "is_heating": hvac_action == "heating",
        "anomaly": anomaly_snap,
        "automation_enabled": automation_enabled,
        "current_temperature": current_temp,
        "raw_current_temperature": state_snap.get("raw_current_temp"),
        "room_temp_ema_minutes": state_snap.get("room_temp_ema_minutes", 0),
        "target_temperature": target_temp,
        "active_preset": eval_preset,
        "hvac_mode": hvac_mode,
        "hvac_action": hvac_action,
        "preheat": preheat,
        "cooldown": cooldown,
        "active_slot": active_slot,
        "next_slot": next_slot,
        "next_action": next_action,
        "overrides": overrides,
        "heating_rate": debug_info.get("heating_rate") if isinstance(debug_info, dict) else None,
        "cooling_rate": debug_info.get("cooling_rate") if isinstance(debug_info, dict) else None,
    }
    if include_available_rooms:
        payload["available_rooms"] = available_rooms
    return payload


async def _async_persist_profiles_and_apply(
    hass: Any,
    entry_obj: Any,
    domain_data: dict | None,
    profiles: dict[str, dict[str, list[dict[str, Any]]]],
    active_profile: str,
) -> None:
    """Persist updated profiles & active schedule in the integration Store without touching ConfigEntry."""
    if not isinstance(domain_data, dict):
        domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_obj.entry_id, {})

    clean_profiles = normalize_profiles_dict(profiles)
    clean_active = (
        active_profile
        if active_profile in clean_profiles
        else list(clean_profiles.keys())[0]
    )

    domain_data["profiles"] = copy.deepcopy(clean_profiles)
    domain_data["active_profile"] = clean_active
    bind_entry_runtime(hass, entry_obj, domain_data)
    clear_day_slots_cache(entry_obj.entry_id)
    invalidate_eval_cache(domain_data)

    await async_save_entry_store_data(
        domain_data,
        {
            "profiles": clean_profiles,
            "active_profile": clean_active,
        },
    )

    update_all = domain_data.get("update_all_entities")
    if not callable(update_all):
        async_write_ha_state_if_enabled(domain_data.get("profile_select"))

    reset_trv_dispatch_state(domain_data)
    apply_fn = domain_data.get("async_apply_schedule")
    if callable(apply_fn):
        await apply_fn()

    if callable(update_all):
        update_all()

    resched = domain_data.get("reschedule_target_timer")
    if callable(resched):
        resched()


def _list_available_rooms(hass: Any) -> list[dict[str, Any]]:
    """Return all configured Smart Climate Scheduler rooms with config_entry id and climate entities."""
    rooms: list[dict[str, Any]] = []
    if not hass:
        return rooms
    for eid, ddata in hass.data.get(DOMAIN, {}).items():
        if not isinstance(ddata, dict) or eid.startswith("_"):
            continue
        ce = hass.config_entries.async_get_entry(eid)
        if not ce:
            continue
        r_sched = resolve_entry_entity_id(
            hass,
            ce,
            "sensor",
            "schedule",
            runtime_key="main_sensor",
        )
        climate_entities = get_climate_entities(ce)
        cl_ent = climate_entities[0] if climate_entities else ""
        rooms.append(
            {
                "entry_id": eid,
                "config_entry": eid,
                "name": ce.title or ce.data.get("name") or eid,
                "entity_id": r_sched,
                "climate_entity": cl_ent,
                "climate_entities": climate_entities,
            }
        )
    rooms.sort(key=lambda item: item["name"].lower())
    return rooms


async def async_ws_list_entries(hass: Any, msg: dict[str, Any] | None = None) -> tuple[dict[str, Any], None]:
    """Return all configured Smart Climate Scheduler config entries for card & editor selection."""
    return {"entries": _list_available_rooms(hass)}, None


async def async_ws_get_schedule(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Handle get_schedule WebSocket request."""
    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")
    include_rooms = bool(msg.get("include_available_rooms", True))
    return _build_schedule_payload(
        hass,
        entry_obj,
        domain_data,
        include_available_rooms=include_rooms,
    ), None


async def async_ws_get_overview(hass: Any, msg: dict[str, Any] | None = None) -> tuple[dict[str, Any], None]:
    """Return overview payloads for multiple (or all) rooms in a single WebSocket roundtrip."""
    if not hass:
        return {"rooms": []}, None
    msg = msg or {}
    domain_entries = hass.data.get(DOMAIN, {}) if isinstance(getattr(hass, "data", None), dict) else {}

    raw_entry_ids = msg.get("entry_ids")
    target_entries: list[tuple[Any, dict | None]] = []
    if isinstance(raw_entry_ids, list) and raw_entry_ids:
        for raw_eid in raw_entry_ids:
            eid = str(raw_eid or "").strip()
            if not eid or eid.startswith("_"):
                continue
            ce, ddata = _resolve_target_entry(hass, entry_id=eid)
            if ce:
                target_entries.append((ce, ddata))
    else:
        for eid, ddata in domain_entries.items():
            if not isinstance(ddata, dict) or str(eid).startswith("_"):
                continue
            ce = hass.config_entries.async_get_entry(eid)
            if ce:
                target_entries.append((ce, ddata))
        target_entries.sort(key=lambda item: str(item[0].title or item[0].data.get("name") or item[0].entry_id).lower())

    rooms = [
        _build_schedule_payload(hass, ce, ddata, include_available_rooms=False)
        for ce, ddata in target_entries
    ]
    return {"rooms": rooms}, None


async def async_ws_save_day_slots(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Validate and save slots for a single weekday in the selected or active profile."""
    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")

    day = str(msg.get("day", "")).strip().lower()
    if day not in DAYS:
        return None, ("invalid_day", f"Unsupported weekday: {day}")

    raw_slots = msg.get("slots", [])
    if not isinstance(raw_slots, list):
        return None, ("invalid_slots", "slots must be a list")

    cleaned_slots: list[dict[str, Any]] = []
    for idx, slot in enumerate(raw_slots):
        if not isinstance(slot, dict):
            return None, ("invalid_slot", f"Slot {idx} must be an object")
        from_norm = _normalize_time_str(slot.get("from"))
        to_norm = _normalize_time_str(slot.get("to"))
        if not from_norm or not to_norm or from_norm >= to_norm:
            return None, ("invalid_time_range", f"Slot {idx + 1} has invalid start/end times")
        preset = str(slot.get("preset") or "none").strip() or "none"
        cleaned_slots.append(
            {
                "from": from_norm,
                "to": to_norm,
                "preset": preset,
                "preheat": bool(slot.get("preheat", True)),
                "cooldown": bool(slot.get("cooldown", True)),
            }
        )
    cleaned_slots.sort(key=lambda item: item["from"])

    profiles, active_profile = _normalize_all_profiles(
        entry_obj, hass=hass, domain_data=domain_data
    )
    target_profile = str(msg.get("profile") or active_profile).strip() or active_profile
    if target_profile not in profiles:
        return None, ("profile_not_found", f"Profile '{target_profile}' does not exist")

    profiles[target_profile][day] = cleaned_slots
    await _async_persist_profiles_and_apply(hass, entry_obj, domain_data, profiles, active_profile)
    return _build_schedule_payload(hass, entry_obj, domain_data), None


async def async_ws_copy_day_slots(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Copy slots from one weekday to one or more target weekdays."""
    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")

    source_day = str(msg.get("source_day", "")).strip().lower()
    if source_day not in DAYS:
        return None, ("invalid_day", f"Unsupported source_day: {source_day}")

    raw_targets = msg.get("target_days", [])
    if not isinstance(raw_targets, list) or not raw_targets:
        return None, ("invalid_targets", "target_days must be a non-empty list")

    target_days = [str(d).strip().lower() for d in raw_targets if str(d).strip().lower() in DAYS and str(d).strip().lower() != source_day]
    if not target_days:
        return None, ("invalid_targets", "No valid target weekdays provided")

    profiles, active_profile = _normalize_all_profiles(
        entry_obj, hass=hass, domain_data=domain_data
    )
    target_profile = str(msg.get("profile") or active_profile).strip() or active_profile
    if target_profile not in profiles:
        return None, ("profile_not_found", f"Profile '{target_profile}' does not exist")

    source_slots = copy.deepcopy(profiles[target_profile].get(source_day, []))
    for t_day in target_days:
        profiles[target_profile][t_day] = copy.deepcopy(source_slots)

    await _async_persist_profiles_and_apply(hass, entry_obj, domain_data, profiles, active_profile)
    return _build_schedule_payload(hass, entry_obj, domain_data), None


async def async_ws_manage_profile(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Switch, create, rename, or delete a schedule profile from the Lovelace card."""
    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")

    action = str(msg.get("action", "")).strip().lower()
    profiles, active_profile = _normalize_all_profiles(
        entry_obj, hass=hass, domain_data=domain_data
    )

    if action == "switch":
        target = str(msg.get("profile", "")).strip()
        if target not in profiles:
            return None, ("profile_not_found", f"Profile '{target}' does not exist")
        active_profile = target
    elif action == "create":
        new_name = str(msg.get("new_name", "")).strip()
        if not new_name:
            return None, ("profile_name_empty", "Profile name must not be empty")
        if new_name in profiles:
            return None, ("profile_name_exists", f"Profile '{new_name}' already exists")
        source_profile = msg.get("source_profile")
        if source_profile and source_profile in profiles:
            profiles[new_name] = copy.deepcopy(profiles[source_profile])
        else:
            profiles[new_name] = _normalize_schedule_dict({})
        active_profile = new_name
    elif action == "rename":
        old_name = str(msg.get("profile", "")).strip()
        new_name = str(msg.get("new_name", "")).strip()
        if old_name not in profiles:
            return None, ("profile_not_found", f"Profile '{old_name}' does not exist")
        if not new_name:
            return None, ("profile_name_empty", "Profile name must not be empty")
        if new_name in profiles and new_name != old_name:
            return None, ("profile_name_exists", f"Profile '{new_name}' already exists")
        rebuilt: dict[str, dict[str, list[dict[str, Any]]]] = {}
        for k, v in profiles.items():
            rebuilt[new_name if k == old_name else k] = v
        profiles = rebuilt
        if active_profile == old_name:
            active_profile = new_name
    elif action == "delete":
        target = str(msg.get("profile", "")).strip()
        if target not in profiles:
            return None, ("profile_not_found", f"Profile '{target}' does not exist")
        if len(profiles) <= 1:
            return None, ("cannot_delete_last", "Cannot delete the last remaining profile")
        profiles.pop(target)
        if active_profile == target:
            active_profile = list(profiles.keys())[0]
    else:
        return None, ("invalid_action", f"Unsupported profile action: {action}")

    await _async_persist_profiles_and_apply(hass, entry_obj, domain_data, profiles, active_profile)
    return _build_schedule_payload(hass, entry_obj, domain_data), None


async def _async_apply_mode_for_entry(
    hass: Any,
    entry_obj: Any,
    domain_data: dict | None,
    hvac_mode: str,
    *,
    include_available_rooms: bool = True,
) -> dict[str, Any]:
    """Set HVAC mode ('auto', 'heat', 'off') for a single ConfigEntry."""
    if not isinstance(domain_data, dict):
        domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_obj.entry_id, {})

    mode_str = str(hvac_mode or "").strip().lower()
    if mode_str not in ("auto", "heat", "off"):
        mode_str = "off"

    climate_ent = domain_data.get("climate_entity")
    if climate_ent is not None and hasattr(climate_ent, "async_set_hvac_mode"):
        await climate_ent.async_set_hvac_mode(mode_str)
    else:
        enabled = mode_str == "auto"
        domain_data["automation_enabled"] = enabled
        domain_data["climate_mode"] = mode_str
        if mode_str in ("auto", "heat"):
            domain_data["_last_active_climate_mode"] = mode_str
        if mode_str == "heat" and domain_data.get("manual_temperature") is None:
            snap = compute_room_desired_heating_state(hass, entry_obj, domain_data)
            domain_data["manual_temperature"] = snap.get("target_temp", 20.0)
        if enabled:
            domain_data["is_setting_preset"] = False
            domain_data["is_setting_hvac"] = False
        if mode_str == "off":
            domain_data["_two_point_heating_cycle"] = False
            reset_idle_correction(domain_data, reset_done=True, clear_target=True)

        storage = domain_data.get("storage")
        if storage and hasattr(storage, "async_save_data"):
            updates: dict[str, Any] = {
                "automation_enabled": enabled,
                "climate_mode": mode_str,
            }
            if mode_str == "heat" and domain_data.get("manual_temperature") is not None:
                updates["manual_temperature"] = domain_data["manual_temperature"]
            await storage.async_save_data(updates)

        reset_trv_dispatch_state(domain_data)
        apply_fn = domain_data.get("async_apply_schedule")
        if callable(apply_fn):
            res = apply_fn()
            if hasattr(res, "__await__"):
                await res

        if mode_str == "off":
            states_mgr = getattr(hass, "states", None)
            entry_name = getattr(entry_obj, "title", None) or entry_obj.entry_id
            trvs_to_turn_off: list[str] = []
            for cl_id in get_climate_entities(entry_obj):
                st_obj = states_mgr.get(cl_id) if states_mgr else None
                if st_obj and str(getattr(st_obj, "state", "") or "").lower() not in (
                    "off",
                    "unavailable",
                    "unknown",
                    "none",
                    "",
                ):
                    trvs_to_turn_off.append(cl_id)
            if len(trvs_to_turn_off) > 1:
                await asyncio.gather(
                    *(
                        async_dispatch_trv_hvac_mode(
                            hass,
                            entry_name,
                            domain_data,
                            cl_id,
                            "off",
                            reason_text="UI-Modus auf 'off' gesetzt",
                        )
                        for cl_id in trvs_to_turn_off
                    ),
                    return_exceptions=True,
                )
            elif len(trvs_to_turn_off) == 1:
                await async_dispatch_trv_hvac_mode(
                    hass,
                    entry_name,
                    domain_data,
                    trvs_to_turn_off[0],
                    "off",
                    reason_text="UI-Modus auf 'off' gesetzt",
                )

        update_all = domain_data.get("update_all_entities")
        if callable(update_all):
            update_all()

    return _build_schedule_payload(
        hass,
        entry_obj,
        domain_data,
        include_available_rooms=include_available_rooms,
    )


async def async_ws_set_climate_mode(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Set room climate mode ('auto', 'heat', 'off') by config_entry/entry_id (single or bulk entry_ids)."""
    hvac_mode = str(msg.get("hvac_mode") or "").strip().lower()
    if hvac_mode not in ("auto", "heat", "off"):
        return None, ("invalid_mode", f"Unsupported hvac_mode: {hvac_mode}")

    raw_entry_ids = msg.get("entry_ids")
    if isinstance(raw_entry_ids, list):
        target_ids = [str(eid).strip() for eid in raw_entry_ids if str(eid).strip()]
        if not target_ids:
            return None, ("invalid_targets", "entry_ids must be a non-empty list")

        resolved_targets: list[tuple[Any, dict | None]] = []
        for eid in target_ids:
            entry_obj, domain_data = _resolve_target_entry(hass, entry_id=eid)
            if entry_obj:
                resolved_targets.append((entry_obj, domain_data))

        if not resolved_targets:
            return None, ("not_found", "No matching Smart Climate Scheduler room entries found")

        if len(resolved_targets) > 1:
            payloads = list(
                await asyncio.gather(
                    *(
                        _async_apply_mode_for_entry(
                            hass,
                            entry_obj,
                            domain_data,
                            hvac_mode,
                            include_available_rooms=False,
                        )
                        for entry_obj, domain_data in resolved_targets
                    )
                )
            )
        else:
            entry_obj, domain_data = resolved_targets[0]
            payloads = [
                await _async_apply_mode_for_entry(
                    hass,
                    entry_obj,
                    domain_data,
                    hvac_mode,
                    include_available_rooms=False,
                )
            ]
        return {"rooms": payloads, "updated_count": len(payloads)}, None

    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")

    include_rooms = bool(msg.get("include_available_rooms", True))
    payload = await _async_apply_mode_for_entry(
        hass,
        entry_obj,
        domain_data,
        hvac_mode,
        include_available_rooms=include_rooms,
    )
    return payload, None


async def async_ws_set_automation(hass: Any, msg: dict[str, Any]) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Backwards-compatible automation toggle delegating to set_climate_mode ('auto' or 'off')."""
    mode_msg = dict(msg)
    mode_msg["hvac_mode"] = "auto" if bool(msg.get("enabled")) else "off"
    return await async_ws_set_climate_mode(hass, mode_msg)


async def async_ws_save_custom_presets(
    hass: Any, msg: dict[str, Any]
) -> tuple[dict[str, Any] | None, tuple[str, str] | None]:
    """Validate and persist custom_presets in the integration Store without touching ConfigEntry."""
    entry_obj, domain_data = _resolve_target_entry(
        hass,
        entry_id=msg.get("config_entry") or msg.get("entry_id"),
        entity_id=msg.get("entity_id"),
    )
    if not entry_obj:
        return None, ("not_found", "Smart Climate Scheduler room entry not found")

    raw_presets = msg.get("custom_presets")
    normalized = normalize_custom_presets(raw_presets, fallback_to_default=False)
    if not normalized:
        return None, ("invalid_presets", "At least one valid custom preset is required")

    if not isinstance(domain_data, dict):
        domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(entry_obj.entry_id, {})

    profiles, active_profile = _normalize_all_profiles(
        entry_obj, hass=hass, domain_data=domain_data
    )
    valid_ids = {p["id"] for p in normalized}
    first_id = normalized[0]["id"]
    options = getattr(entry_obj, "options", None) or {}
    data = getattr(entry_obj, "data", None) or {}
    raw_def = str(
        options.get(CONF_DEFAULT_PRESET, data.get(CONF_DEFAULT_PRESET, DEFAULT_FALLBACK_PRESET)) or ""
    ).strip().lower()
    replacement_preset = raw_def if raw_def in valid_ids else ("eco" if "eco" in valid_ids else first_id)

    for p_sched in profiles.values():
        for d_slots in p_sched.values():
            for slot in d_slots:
                sp = str(slot.get("preset") or "none").strip().lower()
                if sp != "none" and sp not in valid_ids:
                    slot["preset"] = replacement_preset

    clean_profiles = normalize_profiles_dict(profiles)
    domain_data[CONF_CUSTOM_PRESETS] = copy.deepcopy(normalized)
    domain_data["profiles"] = copy.deepcopy(clean_profiles)
    domain_data["active_profile"] = active_profile
    bind_entry_runtime(hass, entry_obj, domain_data)
    clear_day_slots_cache(entry_obj.entry_id)
    invalidate_eval_cache(domain_data)

    await async_save_entry_store_data(
        domain_data,
        {
            CONF_CUSTOM_PRESETS: normalized,
            "profiles": clean_profiles,
            "active_profile": active_profile,
        },
    )

    update_all = domain_data.get("update_all_entities")
    if not callable(update_all):
        async_write_ha_state_if_enabled(domain_data.get("main_sensor"))
        async_write_ha_state_if_enabled(domain_data.get("profile_select"))

    reset_trv_dispatch_state(domain_data)
    apply_fn = domain_data.get("async_apply_schedule")
    if callable(apply_fn):
        await apply_fn()

    if callable(update_all):
        update_all()

    resched = domain_data.get("reschedule_target_timer")
    if callable(resched):
        resched()

    return _build_schedule_payload(hass, entry_obj, domain_data), None


async def _async_ensure_lovelace_resource(hass: Any, card_url: str) -> bool:
    """Register or update the card URL in Lovelace Storage resources (Issue #165767 safe).

    Returns True when the card URL is guaranteed to be registered as a Storage resource.
    Returns False when Lovelace is unavailable, still starting, or uses YAML resource mode.
    """
    hass_data = getattr(hass, "data", None)
    if not isinstance(hass_data, dict):
        return False
    lovelace = hass_data.get("lovelace")
    resources = getattr(lovelace, "resources", None) if lovelace is not None else None
    if resources is None:
        return False
    # Read-only ResourceYAMLCollection exposes neither async_create_item nor async_update_item
    create_item = getattr(resources, "async_create_item", None)
    if not callable(create_item):
        return False

    # HA Core Issue #165767 guard: ensure ResourceStorageCollection is loaded before querying/mutating
    try:
        if getattr(resources, "loaded", True) is False:
            load_fn = getattr(resources, "async_load", None)
            if callable(load_fn):
                res = load_fn()
                if inspect.isawaitable(res):
                    await res
            if getattr(resources, "loaded", True) is False:
                return False

        async_items_fn = getattr(resources, "async_items", None)
        if not callable(async_items_fn):
            return False
        raw_items = async_items_fn()
        if inspect.isawaitable(raw_items):
            raw_items = await raw_items
        items = list(raw_items or [])

        card_base = f"{FRONTEND_URL_BASE}/{CARD_JS_FILENAME}"
        for item in items:
            if not isinstance(item, dict):
                continue
            existing_url = str(item.get("url") or "")
            if existing_url.split("?", 1)[0] != card_base:
                continue
            if existing_url == card_url:
                return True
            item_id = item.get("id")
            update_item = getattr(resources, "async_update_item", None)
            if item_id is not None and callable(update_item):
                upd = update_item(item_id, {"res_type": "module", "url": card_url})
                if inspect.isawaitable(upd):
                    await upd
                return True

        created = create_item({"res_type": "module", "url": card_url})
        if inspect.isawaitable(created):
            await created
        return True
    except Exception as err:
        _LOGGER.debug("Lovelace-Storage-Ressource konnte nicht synchronisiert werden (%s) - Fallback aktiv.", err)
        return False


async def async_register_frontend_and_ws(hass: Any) -> None:
    """Register static frontend asset route, Lovelace resource (with extra JS fallback), and WS commands once."""
    if not hass:
        return

    reg_key = f"{DOMAIN}_frontend_registered"
    if hass.data.get(reg_key):
        return
    hass.data[reg_key] = True

    frontend_dir = Path(__file__).parent / "frontend"
    card_path = frontend_dir / CARD_JS_FILENAME
    digest: str | None = None
    executor_job = getattr(hass, "async_add_executor_job", None)
    if callable(executor_job):
        maybe_awaitable = executor_job(_compute_card_js_digest, card_path)
        if inspect.isawaitable(maybe_awaitable):
            digest = await maybe_awaitable
    else:
        digest = _compute_card_js_digest(card_path)
    card_url = get_card_js_url(VERSION, digest=digest)

    # 1. Serve embedded Lovelace card directory over Home Assistant HTTP (HA 2025.1+)
    try:
        if hasattr(hass, "http") and hass.http is not None:
            from homeassistant.components.http import StaticPathConfig

            await hass.http.async_register_static_paths(
                [StaticPathConfig(FRONTEND_URL_BASE, str(frontend_dir), False)]
            )
    except Exception as err:
        _LOGGER.warning("Konnte statischen Frontend-Pfad '%s' nicht registrieren: %s", FRONTEND_URL_BASE, err)

    # 2. Prefer Storage Lovelace resource (awaited before dashboard paint), fall back to add_extra_js_url
    storage_registered = await _async_ensure_lovelace_resource(hass, card_url)
    if not storage_registered:
        # Retry promoting to Storage resource once HA startup finishes (handles lazy lovelace init)
        if getattr(hass, "is_running", True) is False:
            bus = getattr(hass, "bus", None)
            listen_once = getattr(bus, "async_listen_once", None) if bus is not None else None
            if callable(listen_once):
                def _deferred_lovelace_sync(_event: Any) -> None:
                    coro = _async_ensure_lovelace_resource(hass, card_url)
                    create_task = getattr(hass, "async_create_task", None)
                    if callable(create_task):
                        create_task(coro)
                    else:
                        coro.close()

                try:
                    from homeassistant.const import EVENT_HOMEASSISTANT_STARTED

                    listen_once(EVENT_HOMEASSISTANT_STARTED, _deferred_lovelace_sync)
                except Exception:
                    pass
        try:
            from homeassistant.components.frontend import add_extra_js_url

            add_extra_js_url(hass, card_url)
        except Exception as err:
            _LOGGER.debug("add_extra_js_url nicht verfügbar (%s) - manuelle Lovelace-Ressource '%s' nutzen.", err, card_url)

    # 3. Register WebSocket API commands
    try:
        import voluptuous as vol
        from homeassistant.components import websocket_api

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/list_entries",
            }
        )
        @websocket_api.async_response
        async def _ws_list_entries(hass_obj, connection, msg):
            res, _ = await async_ws_list_entries(hass_obj, msg)
            connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/get_schedule",
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Optional("include_available_rooms"): bool,
            }
        )
        @websocket_api.async_response
        async def _ws_get_schedule(hass_obj, connection, msg):
            res, err = await async_ws_get_schedule(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/get_overview",
                vol.Optional("entry_ids"): list,
            }
        )
        @websocket_api.async_response
        async def _ws_get_overview(hass_obj, connection, msg):
            res, _ = await async_ws_get_overview(hass_obj, msg)
            connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/save_day_slots",
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Optional("profile"): str,
                vol.Required("day"): str,
                vol.Required("slots"): list,
            }
        )
        @websocket_api.async_response
        async def _ws_save_day_slots(hass_obj, connection, msg):
            res, err = await async_ws_save_day_slots(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/copy_day_slots",
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Optional("profile"): str,
                vol.Required("source_day"): str,
                vol.Required("target_days"): list,
            }
        )
        @websocket_api.async_response
        async def _ws_copy_day_slots(hass_obj, connection, msg):
            res, err = await async_ws_copy_day_slots(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/manage_profile",
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Required("action"): str,
                vol.Optional("profile"): str,
                vol.Optional("new_name"): str,
                vol.Optional("source_profile"): str,
            }
        )
        @websocket_api.async_response
        async def _ws_manage_profile(hass_obj, connection, msg):
            res, err = await async_ws_manage_profile(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/set_automation",
                vol.Required("enabled"): bool,
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Optional("entry_ids"): list,
            }
        )
        @websocket_api.async_response
        async def _ws_set_automation(hass_obj, connection, msg):
            res, err = await async_ws_set_automation(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/set_climate_mode",
                vol.Required("hvac_mode"): str,
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Optional("entry_ids"): list,
                vol.Optional("include_available_rooms"): bool,
            }
        )
        @websocket_api.async_response
        async def _ws_set_climate_mode(hass_obj, connection, msg):
            res, err = await async_ws_set_climate_mode(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        @websocket_api.websocket_command(
            {
                vol.Required("type"): f"{DOMAIN}/save_custom_presets",
                vol.Optional("config_entry"): str,
                vol.Optional("entry_id"): str,
                vol.Optional("entity_id"): str,
                vol.Required("custom_presets"): list,
            }
        )
        @websocket_api.async_response
        async def _ws_save_custom_presets(hass_obj, connection, msg):
            res, err = await async_ws_save_custom_presets(hass_obj, msg)
            if err:
                connection.send_error(msg["id"], err[0], err[1])
            else:
                connection.send_result(msg["id"], res)

        websocket_api.async_register_command(hass, _ws_list_entries)
        websocket_api.async_register_command(hass, _ws_get_schedule)
        websocket_api.async_register_command(hass, _ws_get_overview)
        websocket_api.async_register_command(hass, _ws_save_day_slots)
        websocket_api.async_register_command(hass, _ws_copy_day_slots)
        websocket_api.async_register_command(hass, _ws_manage_profile)
        websocket_api.async_register_command(hass, _ws_set_automation)
        websocket_api.async_register_command(hass, _ws_set_climate_mode)
        websocket_api.async_register_command(hass, _ws_save_custom_presets)
    except Exception as err:
        _LOGGER.debug("WebSocket-Registrierung übersprungen (%s)", err)
