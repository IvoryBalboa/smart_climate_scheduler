"""Runtime event dispatcher and state transition tracker for device triggers."""
from __future__ import annotations

import logging
from typing import Any

from .const import (
    CLIMATE_MANUAL_OVERRIDE_ID,
    DEVICE_TRIGGER_TYPES,
    DOMAIN,
    EVENT_SCHEDULER_EVENT,
)
from .evaluation import evaluate_state
from .helpers import (
    get_effective_window_open,
    get_profiles_and_active,
    get_window_delays,
    is_hass_starting,
)

_LOGGER = logging.getLogger(__name__)
_VALID_TRIGGER_TYPES = frozenset(DEVICE_TRIGGER_TYPES)


def resolve_device_id(hass: Any, config_entry: Any) -> str | None:
    """Resolve the Home Assistant device_registry ID for a config entry."""
    if not hass or not config_entry:
        return None
    entry_id = getattr(config_entry, "entry_id", None)
    if not entry_id:
        return None
    try:
        from homeassistant.helpers import device_registry as dr

        dev_reg = dr.async_get(hass)
        if not dev_reg:
            return None
        target_ident = (DOMAIN, entry_id)
        if hasattr(dr, "async_entries_for_config_entry"):
            entries = dr.async_entries_for_config_entry(dev_reg, entry_id)
            if isinstance(entries, (list, tuple, set)):
                for device in entries:
                    idents = getattr(device, "identifiers", None) or set()
                    if not idents or target_ident in idents:
                        dev_id = getattr(device, "id", None)
                        if isinstance(dev_id, str) and dev_id:
                            return dev_id
        if hasattr(dev_reg, "async_get_device_by_identifier"):
            device = dev_reg.async_get_device_by_identifier(target_ident)
            dev_id = getattr(device, "id", None) if device is not None else None
            if isinstance(dev_id, str) and dev_id:
                return dev_id
    except Exception as err:
        _LOGGER.debug("Could not resolve device_id for %s: %s", entry_id, err)
    return None


def _get_room_name(config_entry: Any) -> str:
    """Return a clean human-readable room name for event payloads."""
    if not config_entry:
        return ""
    title = getattr(config_entry, "title", None)
    if isinstance(title, str) and title.strip():
        return title.strip()
    data = getattr(config_entry, "data", None) or {}
    if isinstance(data, dict):
        name = data.get("name")
        if isinstance(name, str) and name.strip():
            return name.strip()
    return str(getattr(config_entry, "entry_id", "") or "")


def fire_scheduler_event(
    hass: Any,
    config_entry: Any,
    trigger_type: str,
    extra_data: dict[str, Any] | None = None,
    *,
    device_id: str | None = None,
) -> dict[str, Any] | None:
    """Fire a Smart Climate Scheduler event on the Home Assistant event bus."""
    if trigger_type not in _VALID_TRIGGER_TYPES or not hass or not config_entry:
        return None
    resolved_device_id = device_id or resolve_device_id(hass, config_entry)
    if not resolved_device_id:
        return None
    bus = getattr(hass, "bus", None)
    async_fire = getattr(bus, "async_fire", None)
    if not callable(async_fire):
        return None

    payload: dict[str, Any] = {
        "device_id": resolved_device_id,
        "type": trigger_type,
        "entry_id": str(getattr(config_entry, "entry_id", "") or ""),
        "room_name": _get_room_name(config_entry),
    }
    if isinstance(extra_data, dict):
        for key, value in extra_data.items():
            if key not in ("device_id", "type", "entry_id", "room_name"):
                payload[key] = value

    try:
        async_fire(EVENT_SCHEDULER_EVENT, payload)
    except Exception as err:
        _LOGGER.debug("Failed to fire event %s (%s): %s", EVENT_SCHEDULER_EVENT, trigger_type, err)
        return None
    return payload


def _override_source(override_id: str | None) -> str:
    """Classify the origin of an active override."""
    if override_id == CLIMATE_MANUAL_OVERRIDE_ID:
        return "climate_manual"
    return "schedule_or_service"


def _resolve_snapshot_target_temp(
    debug_info: dict[str, Any],
    *,
    is_override: bool,
    is_preheating: bool,
    is_preheat_holding: bool,
) -> float | None:
    temps = debug_info.get("temperatures") if isinstance(debug_info, dict) else None
    if not isinstance(temps, dict):
        return None
    if is_override and temps.get("override_temperature") is not None:
        return temps.get("override_temperature")
    if (is_preheating or is_preheat_holding) and temps.get("next_target") is not None:
        return temps.get("next_target")
    return temps.get("active_target")


def _build_anomaly_fields(domain_data: dict[str, Any]) -> dict[str, Any]:
    anomaly_state = domain_data.get("anomaly_state") if isinstance(domain_data, dict) else None
    snap = anomaly_state.get("snapshot") if isinstance(anomaly_state, dict) else None
    if not isinstance(snap, dict):
        return {
            "anomaly_active": False,
            "anomaly_primary_type": None,
            "anomaly_list": (),
        }
    raw_anomalies = snap.get("anomalies")
    anomaly_list = tuple(str(a) for a in raw_anomalies) if isinstance(raw_anomalies, (list, tuple)) else ()
    return {
        "anomaly_active": bool(snap.get("active", False)),
        "anomaly_primary_type": snap.get("primary_type"),
        "anomaly_list": anomaly_list,
    }


def _build_trigger_snapshot(
    hass: Any,
    config_entry: Any,
    domain_data: dict[str, Any],
) -> dict[str, Any]:
    preset, preheat, cooldown, active_slot, next_slot, _, debug_info = evaluate_state(
        hass, config_entry
    )
    preheat_dict = preheat if isinstance(preheat, dict) else {}
    cooldown_dict = cooldown if isinstance(cooldown, dict) else {}
    eval_meta = debug_info.get("evaluation") if isinstance(debug_info, dict) else {}
    if not isinstance(eval_meta, dict):
        eval_meta = {}

    is_preheating = bool(preheat_dict.get("is_preheating", False))
    is_preheat_holding = bool(eval_meta.get("is_preheat_holding", False))
    is_cooling_down = bool(cooldown_dict.get("is_cooling_down", False))

    is_override = bool(isinstance(active_slot, dict) and active_slot.get("is_override", False))
    override_id = (
        str(active_slot.get("override_id"))
        if is_override and active_slot.get("override_id") is not None
        else None
    )
    next_preset = (
        str(next_slot.get("preset"))
        if isinstance(next_slot, dict) and next_slot.get("preset") not in (None, "", "none")
        else None
    )

    open_delay_min, close_delay_min, win_pause_enabled = get_window_delays(config_entry)
    window_paused = bool(
        win_pause_enabled and get_effective_window_open(domain_data, hass, config_entry)
    )

    _, active_profile = get_profiles_and_active(config_entry, hass=hass)
    target_temp = _resolve_snapshot_target_temp(
        debug_info if isinstance(debug_info, dict) else {},
        is_override=is_override,
        is_preheating=is_preheating,
        is_preheat_holding=is_preheat_holding,
    )

    snapshot: dict[str, Any] = {
        "preset": str(preset) if preset is not None else "none",
        "target_temp": target_temp,
        "is_preheating": is_preheating,
        "is_preheat_holding": is_preheat_holding,
        "preheat_duration": int(preheat_dict.get("duration_minutes") or 0),
        "preheat_start_time": preheat_dict.get("start_time"),
        "preheat_rate": preheat_dict.get("effective_rate_k_h"),
        "preheat_target_preset": next_preset,
        "is_cooling_down": is_cooling_down,
        "cooldown_duration": int(cooldown_dict.get("duration_minutes") or 0),
        "cooldown_start_time": cooldown_dict.get("start_time"),
        "cooldown_rate": cooldown_dict.get("effective_loss_rate_k_h"),
        "cooldown_target_preset": cooldown_dict.get("target_preset"),
        "is_override": is_override,
        "override_id": override_id,
        "override_source": _override_source(override_id) if is_override else None,
        "window_paused": window_paused,
        "window_open_delay_minutes": open_delay_min,
        "window_close_delay_minutes": close_delay_min,
        "profile": str(active_profile) if active_profile is not None else "",
    }
    snapshot.update(_build_anomaly_fields(domain_data))
    return snapshot


def evaluate_and_fire_device_triggers(
    hass: Any,
    config_entry: Any,
    domain_data: dict[str, Any] | None,
    *,
    anomaly_only: bool = False,
) -> list[dict[str, Any]]:
    """Compare the current room state against the previous baseline and fire transition events.

    The first call after setup only establishes the baseline without firing any events.
    """
    if not hass or not config_entry or not isinstance(domain_data, dict):
        return []
    if is_hass_starting(hass):
        return []

    device_id = resolve_device_id(hass, config_entry)
    if not device_id:
        return []

    prev = domain_data.get("_device_trigger_state")
    if not isinstance(prev, dict):
        # First baseline capture: never emit spurious events on startup/reload
        domain_data["_device_trigger_state"] = _build_trigger_snapshot(
            hass, config_entry, domain_data
        )
        return []

    fired: list[dict[str, Any]] = []
    if anomaly_only:
        cur_anom = _build_anomaly_fields(domain_data)
        updated = dict(prev)
        updated.update(cur_anom)
        domain_data["_device_trigger_state"] = updated

        if not prev.get("anomaly_active") and cur_anom["anomaly_active"]:
            ev = fire_scheduler_event(
                hass,
                config_entry,
                "anomaly_detected",
                {
                    "primary_type": cur_anom["anomaly_primary_type"],
                    "anomalies": list(cur_anom["anomaly_list"]),
                },
                device_id=device_id,
            )
            if ev is not None:
                fired.append(ev)
        elif prev.get("anomaly_active") and not cur_anom["anomaly_active"]:
            ev = fire_scheduler_event(
                hass,
                config_entry,
                "anomaly_cleared",
                {
                    "previous_primary_type": prev.get("anomaly_primary_type"),
                    "previous_anomalies": list(prev.get("anomaly_list") or ()),
                },
                device_id=device_id,
            )
            if ev is not None:
                fired.append(ev)
        return fired

    cur = _build_trigger_snapshot(hass, config_entry, domain_data)
    # Persist baseline before firing to prevent re-entrant duplicate events
    domain_data["_device_trigger_state"] = cur

    def _emit(trigger_type: str, extra: dict[str, Any]) -> None:
        ev = fire_scheduler_event(
            hass,
            config_entry,
            trigger_type,
            extra,
            device_id=device_id,
        )
        if ev is not None:
            fired.append(ev)

    # 1. Window pause
    if not prev.get("window_paused") and cur["window_paused"]:
        _emit(
            "window_pause_started",
            {"open_delay_minutes": cur["window_open_delay_minutes"]},
        )
    elif prev.get("window_paused") and not cur["window_paused"]:
        _emit(
            "window_pause_ended",
            {"close_delay_minutes": cur["window_close_delay_minutes"]},
        )

    # 2. Schedule profile
    if prev.get("profile") != cur["profile"]:
        _emit(
            "profile_changed",
            {
                "previous_profile": prev.get("profile"),
                "profile": cur["profile"],
            },
        )

    # 3. Override lifecycle (also emits end + start if override_id switches directly)
    prev_ov = bool(prev.get("is_override"))
    cur_ov = bool(cur["is_override"])
    prev_ov_id = prev.get("override_id")
    cur_ov_id = cur["override_id"]
    if prev_ov and (not cur_ov or prev_ov_id != cur_ov_id):
        _emit(
            "override_ended",
            {
                "override_id": prev_ov_id,
                "previous_source": prev.get("override_source"),
                "previous_preset": prev.get("preset"),
                "preset": cur["preset"],
                "target_temp": cur["target_temp"],
            },
        )
    if cur_ov and (not prev_ov or prev_ov_id != cur_ov_id):
        _emit(
            "override_started",
            {
                "override_id": cur_ov_id,
                "source": cur["override_source"],
                "preset": cur["preset"],
                "target_temp": cur["target_temp"],
            },
        )

    # 4. Preheat lifecycle
    if not prev.get("is_preheating") and cur["is_preheating"]:
        _emit(
            "preheat_started",
            {
                "target_preset": cur["preheat_target_preset"] or cur["preset"],
                "target_temp": cur["target_temp"],
                "duration_minutes": cur["preheat_duration"],
                "start_time": cur["preheat_start_time"],
                "effective_rate_k_h": cur["preheat_rate"],
            },
        )
    elif prev.get("is_preheating") and not cur["is_preheating"]:
        _emit(
            "preheat_ended",
            {
                "target_preset": prev.get("preheat_target_preset") or cur["preset"],
                "target_temp": cur["target_temp"],
                "effective_rate_k_h": cur["preheat_rate"],
                "reason": "target_reached" if cur["is_preheat_holding"] else "completed_or_stopped",
            },
        )

    # 5. Cooldown lifecycle
    if not prev.get("is_cooling_down") and cur["is_cooling_down"]:
        _emit(
            "cooldown_started",
            {
                "target_preset": cur["cooldown_target_preset"] or cur["preset"],
                "duration_minutes": cur["cooldown_duration"],
                "start_time": cur["cooldown_start_time"],
                "effective_loss_rate_k_h": cur["cooldown_rate"],
            },
        )
    elif prev.get("is_cooling_down") and not cur["is_cooling_down"]:
        _emit(
            "cooldown_ended",
            {
                "target_preset": prev.get("cooldown_target_preset") or cur["preset"],
                "effective_loss_rate_k_h": cur["cooldown_rate"],
            },
        )

    # 6. Preset changes
    if prev.get("preset") != cur["preset"]:
        _emit(
            "preset_changed",
            {
                "previous_preset": prev.get("preset"),
                "preset": cur["preset"],
                "target_temp": cur["target_temp"],
                "is_override": cur["is_override"],
                "is_preheating": cur["is_preheating"],
                "is_cooling_down": cur["is_cooling_down"],
            },
        )

    # 7. Anomaly lifecycle
    if not prev.get("anomaly_active") and cur["anomaly_active"]:
        _emit(
            "anomaly_detected",
            {
                "primary_type": cur["anomaly_primary_type"],
                "anomalies": list(cur["anomaly_list"]),
            },
        )
    elif prev.get("anomaly_active") and not cur["anomaly_active"]:
        _emit(
            "anomaly_cleared",
            {
                "previous_primary_type": prev.get("anomaly_primary_type"),
                "previous_anomalies": list(prev.get("anomaly_list") or ()),
            },
        )

    return fired
