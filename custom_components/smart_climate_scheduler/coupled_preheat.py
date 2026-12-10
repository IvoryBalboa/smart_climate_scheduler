"""Koordinator für beidseitig gekoppeltes Mitheiz-Vorheizen in einer Zentralheizungsgruppe."""
from __future__ import annotations

import asyncio
from datetime import datetime, timedelta
import logging
import math
from typing import Any

from .const import (
    CONF_COUPLED_PREHEAT_ENABLED,
    CONF_COUPLED_PREHEAT_MAX_DELAY_MINUTES,
    CONF_COUPLED_PREHEAT_WINDOW_MINUTES,
    CONF_HEATING_ACTIVE_SENSOR,
    DEFAULT_COUPLED_PREHEAT_ENABLED,
    DEFAULT_COUPLED_PREHEAT_MAX_DELAY_MINUTES,
    DEFAULT_COUPLED_PREHEAT_WINDOW_MINUTES,
    DOMAIN,
)

_LOGGER = logging.getLogger(__name__)

_ACTIVE_BURNER_STATES = frozenset({"on", "true", "active", "heat", "heating"})

# Schwellenwerte für den Kühlraten-Rentabilitätsfilter (nur mitheizen, wenn es Energie spart)
COUPLED_MAX_EXTRA_LOSS_K = 0.25
COUPLED_MAX_LOSS_RATIO = 0.40
COUPLED_MIN_TEMP_DELTA_K = 0.30
COUPLED_PIGGYBACK_BURNER_GRACE_SECONDS = 900


def _safe_int_option(
    config_entry: Any,
    key: str,
    default: int,
    min_val: int,
    max_val: int,
) -> int:
    options = getattr(config_entry, "options", {}) or {}
    data = getattr(config_entry, "data", {}) or {}
    raw = options.get(key, data.get(key, default))
    try:
        val = int(round(float(raw)))
    except (TypeError, ValueError):
        val = default
    return max(min_val, min(max_val, val))


def is_coupled_preheat_enabled(config_entry: Any) -> bool:
    """Gibt zurück, ob gekoppeltes Vorheizen für diesen Raum aktiviert ist."""
    if not config_entry:
        return DEFAULT_COUPLED_PREHEAT_ENABLED
    options = getattr(config_entry, "options", {}) or {}
    data = getattr(config_entry, "data", {}) or {}
    return bool(
        options.get(
            CONF_COUPLED_PREHEAT_ENABLED,
            data.get(CONF_COUPLED_PREHEAT_ENABLED, DEFAULT_COUPLED_PREHEAT_ENABLED),
        )
    )


def get_coupled_preheat_window_minutes(config_entry: Any) -> int:
    """Maximales Vorzieh-Fenster (Huckepack) in Minuten (10–90, Standard 30)."""
    if not config_entry:
        return DEFAULT_COUPLED_PREHEAT_WINDOW_MINUTES
    return _safe_int_option(
        config_entry,
        CONF_COUPLED_PREHEAT_WINDOW_MINUTES,
        DEFAULT_COUPLED_PREHEAT_WINDOW_MINUTES,
        10,
        90,
    )


def get_coupled_preheat_max_delay_minutes(config_entry: Any) -> int:
    """Maximale Vorheiz-Verzögerung für den Treffpunkt-Kompromiss (0–30, Standard 15)."""
    if not config_entry:
        return DEFAULT_COUPLED_PREHEAT_MAX_DELAY_MINUTES
    return _safe_int_option(
        config_entry,
        CONF_COUPLED_PREHEAT_MAX_DELAY_MINUTES,
        DEFAULT_COUPLED_PREHEAT_MAX_DELAY_MINUTES,
        0,
        30,
    )


def get_coupled_burner_sensor(config_entry: Any) -> str | None:
    """Normalisierte Entitäts-ID des gemeinsamen Brenner-Sensors (oder None)."""
    if not config_entry:
        return None
    options = getattr(config_entry, "options", {}) or {}
    data = getattr(config_entry, "data", {}) or {}
    raw = options.get(
        CONF_HEATING_ACTIVE_SENSOR,
        data.get(CONF_HEATING_ACTIVE_SENSOR),
    )
    if isinstance(raw, str):
        cleaned = raw.strip().lower()
        return cleaned if cleaned else None
    return None


def is_burner_entity_active(hass: Any, burner_sensor: str | None) -> bool:
    """Prüft, ob der konfigurierte Brenner-/Zentralheizungssensor aktiv meldet."""
    if not hass or not burner_sensor:
        return False
    states = getattr(hass, "states", None)
    if not states or not hasattr(states, "get"):
        return False
    state_obj = states.get(burner_sensor)
    if not state_obj:
        return False
    state_val = str(getattr(state_obj, "state", "") or "").strip().lower()
    return state_val in _ACTIVE_BURNER_STATES


def get_room_display_name(config_entry: Any) -> str:
    """Gibt einen lesbaren Raumnamen für UI-Anzeigen zurück."""
    if not config_entry:
        return ""
    title = getattr(config_entry, "title", None)
    if isinstance(title, str) and title.strip():
        return title.strip()
    data = getattr(config_entry, "data", {}) or {}
    name = data.get("name")
    if isinstance(name, str) and name.strip():
        return name.strip()
    return str(getattr(config_entry, "entry_id", "") or "")


def calculate_expected_loss_k(cooling_rate_k_h: float, lead_minutes: float) -> float:
    """Berechnet den erwarteten zusätzlichen Temperaturverlust (in K) beim Vorziehen."""
    try:
        rate = float(cooling_rate_k_h)
        lead = float(lead_minutes)
    except (TypeError, ValueError):
        return 0.0
    if not math.isfinite(rate) or not math.isfinite(lead):
        return 0.0
    if rate <= 0.0 or lead <= 0.0:
        return 0.0
    return rate * (lead / 60.0)


def is_coupled_preheat_profitable(
    cooling_rate_k_h: float,
    lead_minutes: float,
    temp_delta: float,
) -> tuple[bool, float]:
    """Kühlraten-Rentabilitätsfilter: lohnt sich das Vorziehen gegenüber einem neuen Brennerstart?

    Bedingungen:
    1. Sinnvoller Temperaturhub (`temp_delta > 0.3 K`)
    2. Erwarteter Mehrverlust `expected_loss <= 0.25 K`
    3. Erwarteter Mehrverlust `< 40%` des gesamten Aufheizhubs `temp_delta`
    """
    try:
        delta = float(temp_delta)
        lead = float(lead_minutes)
        rate = float(cooling_rate_k_h)
    except (TypeError, ValueError):
        return False, 0.0
    if not (math.isfinite(delta) and math.isfinite(lead) and math.isfinite(rate)):
        return False, 0.0
    if delta <= COUPLED_MIN_TEMP_DELTA_K:
        return False, 0.0
    if lead <= 0.0:
        return True, 0.0
    expected_loss = calculate_expected_loss_k(rate, lead)
    profitable = (
        expected_loss <= COUPLED_MAX_EXTRA_LOSS_K
        and expected_loss < (COUPLED_MAX_LOSS_RATIO * delta)
    )
    return profitable, round(expected_loss, 3)


def _profile_signature(profile: dict[str, Any]) -> tuple[Any, ...]:
    planned_preheat = profile.get("planned_preheat_start")
    planned_iso = planned_preheat.isoformat() if isinstance(planned_preheat, datetime) else None
    planned_slot = profile.get("planned_slot_start")
    slot_iso = planned_slot.isoformat() if isinstance(planned_slot, datetime) else None
    return (
        profile.get("burner_sensor"),
        bool(profile.get("enabled")),
        bool(profile.get("automation_enabled")),
        bool(profile.get("preheat_enabled")),
        bool(profile.get("climate_auto", True)),
        int(profile.get("max_lead_minutes") or 0),
        int(profile.get("max_delay_minutes") or 0),
        profile.get("heating_role"),
        bool(profile.get("burner_active")),
        bool(profile.get("window_open")),
        bool(profile.get("away_blocked")),
        planned_iso,
        slot_iso,
        profile.get("planned_slot_key"),
        round(float(profile.get("temp_delta") or 0.0), 2),
        round(float(profile.get("effective_loss_rate_k_h") or 0.0), 3),
    )


def publish_room_group_profile(
    hass: Any,
    entry_id: str,
    profile: dict[str, Any],
) -> tuple[bool, str | None]:
    """Speichert das aktuelle Gruppenprofil im Domain-Store und meldet signifikante Änderungen."""
    if not hass or not entry_id:
        return False, None
    domain_root = hass.data.setdefault(DOMAIN, {})
    entry_data = domain_root.setdefault(entry_id, {})
    old_profile = entry_data.get("coupled_group_profile")
    old_sig = entry_data.get("_coupled_group_sig")
    old_burner = old_profile.get("burner_sensor") if isinstance(old_profile, dict) else None
    new_sig = _profile_signature(profile)
    entry_data["coupled_group_profile"] = dict(profile)
    entry_data["_coupled_group_sig"] = new_sig
    changed = old_sig is None or old_sig != new_sig
    return changed, old_burner


def get_group_peers(
    hass: Any,
    entry_id: str,
    burner_sensor: str | None,
) -> list[dict[str, Any]]:
    """Liefert alle anderen Räume, die exakt denselben Brenner-Sensor teilen."""
    if not hass or not burner_sensor:
        return []
    target_sensor = str(burner_sensor).strip().lower()
    if not target_sensor:
        return []
    domain_root = getattr(hass, "data", {}).get(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return []
    peers: list[dict[str, Any]] = []
    for peer_id, peer_data in list(domain_root.items()):
        if peer_id == entry_id or not isinstance(peer_data, dict):
            continue
        profile = peer_data.get("coupled_group_profile")
        if not isinstance(profile, dict):
            continue
        peer_sensor = profile.get("burner_sensor")
        if peer_sensor == target_sensor:
            peers.append(profile)
    return peers


def has_independent_heating_peer(
    hass: Any,
    entry_id: str,
    burner_sensor: str | None,
) -> bool:
    """Prüft, ob mindestens ein anderer Raum eigenständig heizt / vorheizt."""
    for peer in get_group_peers(hass, entry_id, burner_sensor):
        if peer.get("heating_role") == "independent" and not peer.get("window_open"):
            return True
    return False


def _compute_sync_time(
    start_a: datetime,
    start_b: datetime,
    max_delay_a: int,
    max_lead_b: int,
) -> datetime:
    """Berechnet den Treffpunkt zwischen frühem Raum A und spätem Raum B."""
    gap = start_b - start_a
    midpoint = start_a + gap / 2
    midpoint = midpoint.replace(microsecond=0)
    max_delay_dt = start_a + timedelta(minutes=max_delay_a)
    earliest_for_b = start_b - timedelta(minutes=max_lead_b)
    sync_time = min(max_delay_dt, midpoint)
    if sync_time < earliest_for_b and earliest_for_b <= max_delay_dt:
        sync_time = earliest_for_b
    return sync_time


def is_delay_partner_eligible(
    peer: dict[str, Any],
    now_dt: datetime,
    regular_start_a: datetime,
    slot_start_a: datetime,
    max_delay_a: int,
    fixed_sync_dt: datetime | None = None,
) -> dict[str, Any] | None:
    """Prüft, ob Partner-Raum B für ein Treffpunkt-Kompromiss-Vorheizen mit Raum A geeignet ist."""
    if not peer.get("enabled") or not peer.get("automation_enabled") or not peer.get("preheat_enabled"):
        return None
    if peer.get("window_open") or peer.get("away_blocked"):
        return None
    if peer.get("heating_role") != "idle":
        return None

    start_b = peer.get("planned_preheat_start")
    if not isinstance(start_b, datetime):
        return None

    # Falls Partner B zeitlich bereits fällig oder in der Vergangenheit liegt, braucht A nicht warten
    if start_b <= regular_start_a or start_b <= now_dt:
        return None

    max_lead_b = max(0, int(peer.get("max_lead_minutes") or DEFAULT_COUPLED_PREHEAT_WINDOW_MINUTES))
    gap_minutes = (start_b - regular_start_a).total_seconds() / 60.0
    if gap_minutes <= 0.0 or gap_minutes > float(max_delay_a + max_lead_b):
        return None

    if fixed_sync_dt is not None:
        sync_dt = fixed_sync_dt
    else:
        sync_dt = _compute_sync_time(regular_start_a, start_b, max_delay_a, max_lead_b)

    # Pünktlichkeits-Schutz: niemals bis zum oder hinter den Slot-Start von A verzögern
    if sync_dt >= slot_start_a:
        return None

    shift_a_min = (sync_dt - regular_start_a).total_seconds() / 60.0
    lead_b_min = (start_b - sync_dt).total_seconds() / 60.0
    if shift_a_min < 0.0 or shift_a_min > float(max_delay_a) + 0.01:
        return None
    if lead_b_min < 0.0 or lead_b_min > float(max_lead_b) + 0.01:
        return None

    profitable, loss_b = is_coupled_preheat_profitable(
        float(peer.get("effective_loss_rate_k_h") or 0.0),
        lead_b_min,
        float(peer.get("temp_delta") or 0.0),
    )
    if not profitable:
        return None

    return {
        "partner_entry_id": peer.get("entry_id"),
        "partner_room_name": peer.get("room_name") or peer.get("entry_id"),
        "sync_time_dt": sync_dt,
        "shift_minutes": max(0, int(round(shift_a_min))),
        "lead_b_minutes": max(0, int(round(lead_b_min))),
        "loss_estimate_k": loss_b,
        "gap_minutes": gap_minutes,
    }


def find_best_delay_partner(
    hass: Any,
    entry_id: str,
    burner_sensor: str | None,
    now_dt: datetime,
    regular_start_a: datetime,
    slot_start_a: datetime,
    max_delay_a: int,
    *,
    max_lead_a: int | None = None,
    effective_loss_rate_a: float | None = None,
    temp_delta_a: float | None = None,
) -> dict[str, Any] | None:
    """Sucht den besten Partner-Raum für das Verzögern von Raum A auf einen gemeinsamen Treffpunkt."""
    if not hass or not burner_sensor or max_delay_a <= 0:
        return None
    if has_independent_heating_peer(hass, entry_id, burner_sensor):
        return None

    peers = get_group_peers(hass, entry_id, burner_sensor)
    self_profile: dict[str, Any] = {
        "entry_id": entry_id,
        "room_name": entry_id,
        "burner_sensor": str(burner_sensor).strip().lower(),
        "enabled": True,
        "automation_enabled": True,
        "preheat_enabled": True,
        "climate_auto": True,
        "max_lead_minutes": (
            int(max_lead_a)
            if max_lead_a is not None
            else DEFAULT_COUPLED_PREHEAT_WINDOW_MINUTES
        ),
        "max_delay_minutes": int(max_delay_a),
        "heating_role": "idle",
        "window_open": False,
        "away_blocked": False,
        "planned_preheat_start": regular_start_a,
        "planned_slot_start": slot_start_a,
        "temp_delta": float(temp_delta_a) if temp_delta_a is not None else 1.0,
        "effective_loss_rate_k_h": (
            float(effective_loss_rate_a) if effective_loss_rate_a is not None else 0.0
        ),
    }

    scheduled: list[dict[str, Any]] = [self_profile]
    for peer in peers:
        if not isinstance(peer, dict):
            continue
        if not peer.get("automation_enabled") or not peer.get("preheat_enabled"):
            continue
        if not peer.get("climate_auto", True):
            continue
        if peer.get("window_open") or peer.get("away_blocked"):
            continue
        if not isinstance(peer.get("planned_preheat_start"), datetime):
            continue
        scheduled.append(peer)

    def _sort_key(room: dict[str, Any]) -> tuple[datetime, int, int, str]:
        r_start: datetime = room["planned_preheat_start"]
        can_delay = (
            bool(room.get("enabled"))
            and int(room.get("max_delay_minutes") or 0) > 0
            and room.get("heating_role", "idle") == "idle"
        )
        eff_delay = int(room.get("max_delay_minutes") or 0) if can_delay else 0
        return (
            r_start,
            0 if not can_delay else 1,
            eff_delay,
            str(room.get("entry_id") or ""),
        )

    scheduled.sort(key=_sort_key)

    heating_spans: list[tuple[datetime, datetime]] = []
    pulled_by_earlier: set[str] = set()

    for room in scheduled:
        r_id = str(room.get("entry_id") or "")
        r_start: datetime = room["planned_preheat_start"]
        r_slot = room.get("planned_slot_start")
        r_max_delay = max(0, int(room.get("max_delay_minutes") or 0))
        r_can_delay = (
            bool(room.get("enabled"))
            and r_max_delay > 0
            and room.get("heating_role", "idle") == "idle"
        )

        is_covered = any(
            span_start <= r_start < span_end for span_start, span_end in heating_spans
        )
        is_pulled = r_id in pulled_by_earlier

        best_for_room: dict[str, Any] | None = None
        if r_can_delay and not is_covered and not is_pulled and isinstance(r_slot, datetime):
            for candidate_peer in scheduled:
                cand_id = str(candidate_peer.get("entry_id") or "")
                if cand_id == r_id:
                    continue
                cand = is_delay_partner_eligible(
                    candidate_peer,
                    now_dt,
                    r_start,
                    r_slot,
                    r_max_delay,
                )
                if not cand:
                    continue
                if best_for_room is None or cand["sync_time_dt"] < best_for_room["sync_time_dt"]:
                    best_for_room = cand

        if r_id == entry_id:
            return best_for_room

        effective_start = (
            best_for_room["sync_time_dt"] if best_for_room is not None else r_start
        )
        if best_for_room is not None and best_for_room.get("partner_entry_id"):
            pulled_by_earlier.add(str(best_for_room["partner_entry_id"]))
        if isinstance(r_slot, datetime) and r_slot > effective_start:
            heating_spans.append((effective_start, r_slot))

    return None


def find_active_piggyback_trigger(
    hass: Any,
    entry_id: str,
    burner_sensor: str | None,
    burner_active: bool,
    now_dt: datetime,
    planned_preheat_start: datetime | None,
    max_lead_minutes: int,
    effective_loss_rate_k_h: float,
    temp_delta: float,
    *,
    already_active: bool = False,
    anchor_preheat_start: datetime | None = None,
    allow_burner_grace: bool = False,
) -> dict[str, Any] | None:
    """Prüft, ob dieser Raum beim laufenden Brenner eines unabhängigen Raums mitheizen soll."""
    if not hass or not burner_sensor:
        return None

    trigger_peer: dict[str, Any] | None = None
    for peer in get_group_peers(hass, entry_id, burner_sensor):
        # Anti-Ping-Pong: nur eigenständig heizende Räume ("independent") dürfen triggern
        if peer.get("heating_role") != "independent":
            continue
        if peer.get("window_open"):
            continue
        trigger_peer = peer
        break
    if trigger_peer is None:
        return None

    if not burner_active and not (already_active and allow_burner_grace):
        return None

    if already_active:
        if isinstance(anchor_preheat_start, datetime) and isinstance(planned_preheat_start, datetime):
            eff_start = min(planned_preheat_start, anchor_preheat_start)
        else:
            eff_start = anchor_preheat_start or planned_preheat_start
        if not isinstance(eff_start, datetime):
            return None
        lead_minutes = max(0.0, (eff_start - now_dt).total_seconds() / 60.0)
        if lead_minutes > float(max_lead_minutes):
            return None
        loss_estimate_k = round(calculate_expected_loss_k(effective_loss_rate_k_h, lead_minutes), 3)
    else:
        if not isinstance(planned_preheat_start, datetime):
            return None
        if now_dt >= planned_preheat_start:
            return None
        lead_minutes = (planned_preheat_start - now_dt).total_seconds() / 60.0
        if lead_minutes <= 0.0 or lead_minutes > float(max_lead_minutes):
            return None
        profitable, loss_estimate_k = is_coupled_preheat_profitable(
            effective_loss_rate_k_h,
            lead_minutes,
            temp_delta,
        )
        if not profitable:
            return None

    return {
        "trigger_entry_id": trigger_peer.get("entry_id"),
        "trigger_room_name": trigger_peer.get("room_name") or trigger_peer.get("entry_id"),
        "lead_minutes": max(0, int(round(lead_minutes))),
        "loss_estimate_k": loss_estimate_k,
    }


async def async_notify_coupled_group_peers(
    hass: Any,
    source_entry_id: str,
    burner_sensor: str | None,
    *,
    extra_burner_sensor: str | None = None,
) -> None:
    """Benachrichtigt alle Geschwister-Räume derselben Heizungsgruppe über Zustandsänderungen."""
    if not hass:
        return
    sensors: set[str] = set()
    for raw in (burner_sensor, extra_burner_sensor):
        if isinstance(raw, str) and raw.strip():
            sensors.add(raw.strip().lower())
    if not sensors:
        return

    domain_root = hass.data.setdefault(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return

    notifying_set = domain_root.setdefault("_coupled_notifying_entries", set())
    if not isinstance(notifying_set, set):
        notifying_set = set()
        domain_root["_coupled_notifying_entries"] = notifying_set

    if source_entry_id in notifying_set:
        return

    peer_ids: list[str] = []
    for peer_id, peer_data in list(domain_root.items()):
        if peer_id == source_entry_id or not isinstance(peer_data, dict):
            continue
        profile = peer_data.get("coupled_group_profile")
        if not isinstance(profile, dict):
            continue
        if profile.get("burner_sensor") in sensors:
            peer_ids.append(peer_id)

    if not peer_ids:
        return

    from .evaluation import invalidate_eval_cache
    from .helpers import async_write_ha_state_if_enabled, get_entry_entities

    notifying_set.add(source_entry_id)
    try:
        for peer_id in peer_ids:
            if peer_id in notifying_set:
                continue
            peer_data = domain_root.get(peer_id)
            if not isinstance(peer_data, dict):
                continue
            notifying_set.add(peer_id)
            try:
                invalidate_eval_cache(peer_data)

                apply_fn = peer_data.get("async_apply_schedule")
                if callable(apply_fn):
                    await apply_fn()

                for entity in get_entry_entities(hass, peer_id):
                    async_write_ha_state_if_enabled(entity)

                async_write_ha_state_if_enabled(peer_data.get("climate_entity"))

                resched = peer_data.get("reschedule_target_timer")
                if callable(resched):
                    resched()
            except Exception as err:  # pragma: no cover - defensive guard
                _LOGGER.debug("Fehler bei Gruppen-Benachrichtigung an %s: %s", peer_id, err)
            finally:
                notifying_set.discard(peer_id)
    finally:
        notifying_set.discard(source_entry_id)


def schedule_coupled_group_notification(
    hass: Any,
    source_entry_id: str,
    burner_sensor: str | None,
    *,
    extra_burner_sensor: str | None = None,
) -> None:
    """Plant die asynchrone Gruppen-Benachrichtigung debounced im Event-Loop."""
    if not hass:
        return
    from .helpers import can_schedule_background_task

    if not can_schedule_background_task(hass):
        return
    sensors = [s for s in (burner_sensor, extra_burner_sensor) if isinstance(s, str) and s.strip()]
    if not sensors:
        return

    domain_root = hass.data.setdefault(DOMAIN, {})
    notifying_set = domain_root.get("_coupled_notifying_entries")
    if isinstance(notifying_set, set) and source_entry_id in notifying_set:
        return
    pending = domain_root.setdefault("_coupled_pending_tasks", {})
    existing = pending.get(source_entry_id)
    if existing is not None and hasattr(existing, "done") and not existing.done():
        return

    async def _runner() -> None:
        try:
            await asyncio.sleep(0)
            await async_notify_coupled_group_peers(
                hass,
                source_entry_id,
                burner_sensor,
                extra_burner_sensor=extra_burner_sensor,
            )
        finally:
            pending.pop(source_entry_id, None)

    create_task = getattr(hass, "async_create_task", None)
    if callable(create_task):
        try:
            task = create_task(_runner())
            if task is not None:
                pending[source_entry_id] = task
        except Exception:
            pending.pop(source_entry_id, None)
