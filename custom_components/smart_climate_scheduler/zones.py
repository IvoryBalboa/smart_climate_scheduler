"""Zonen- und Anwesenheits-Logik für Smart Climate Scheduler."""
from __future__ import annotations

from typing import Any

from homeassistant.core import HomeAssistant
from homeassistant.util.location import distance

from .const import DOMAIN

_MAX_ZONE_CACHE_ENTRIES = 32


def _get_zone_count(hass: HomeAssistant | None, entity_id: str | None) -> int:
    """Liest die Personenanzahl einer Zone sicher aus."""
    if not entity_id or not hass:
        return 0
    state = hass.states.get(entity_id)
    if state and state.state is not None:
        try:
            return int(state.state)
        except (ValueError, TypeError):
            return 0
    return 0


def clear_shared_zone_cache(hass: HomeAssistant | None) -> None:
    """Bereinigt den gemeinsamen Zonen- & GPS-Distanz-Cache beim vollständigen Entladen."""
    hass_data = getattr(hass, "data", None) if hass else None
    if isinstance(hass_data, dict):
        domain_root = hass_data.get(DOMAIN)
        if isinstance(domain_root, dict):
            domain_root.pop("_shared_zone_cache", None)


def _get_shared_zone_cache(hass: HomeAssistant | None) -> dict[Any, dict] | None:
    hass_data = getattr(hass, "data", None) if hass else None
    if not isinstance(hass_data, dict):
        return None
    domain_root = hass_data.setdefault(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return None
    cache = domain_root.setdefault("_shared_zone_cache", {})
    return cache if isinstance(cache, dict) else None


def evaluate_zones(
    hass: HomeAssistant | None,
    zone_home_entity: str,
    zone_away_near_entity: str | None,
    near_distance: float = 0.25,
) -> dict:
    """Ermittelt den Anwesenheitsstatus und berechnet die GPS-Distanzen aller Personen zur Home-Zone."""
    home_state = hass.states.get(zone_home_entity) if (hass and zone_home_entity) else None
    away_state = hass.states.get(zone_away_near_entity) if (hass and zone_away_near_entity) else None

    raw_persons = []
    if hass and hasattr(hass, "states") and hasattr(hass.states, "async_all"):
        try:
            all_p = hass.states.async_all("person")
            if isinstance(all_p, (list, tuple, set)):
                raw_persons = list(all_p)
        except Exception:
            raw_persons = []

    home_attrs = getattr(home_state, "attributes", None)
    home_lat = home_attrs.get("latitude") if isinstance(home_attrs, dict) else None
    home_lon = home_attrs.get("longitude") if isinstance(home_attrs, dict) else None

    persons_fingerprint = tuple(
        (
            getattr(p, "entity_id", None),
            p.attributes.get("latitude"),
            p.attributes.get("longitude"),
        )
        for p in raw_persons
        if isinstance(getattr(p, "attributes", None), dict)
        and p.attributes.get("latitude") is not None
        and p.attributes.get("longitude") is not None
    )

    cache = _get_shared_zone_cache(hass)
    cache_key: Any = None
    if cache is not None:
        try:
            cache_key = (
                zone_home_entity,
                getattr(home_state, "state", None) if home_state else None,
                home_lat,
                home_lon,
                zone_away_near_entity,
                getattr(away_state, "state", None) if away_state else None,
                float(near_distance),
                persons_fingerprint,
            )
            cached = cache.get(cache_key)
            if isinstance(cached, dict):
                return {
                    **cached,
                    "distances": dict(cached.get("distances", {})),
                }
        except TypeError:
            cache_key = None

    home_count = _get_zone_count(hass, zone_home_entity)
    away_near_count = _get_zone_count(hass, zone_away_near_entity) if zone_away_near_entity else 0

    near = False
    person_distances: dict[str, float] = {}
    min_dist = None

    if hass and persons_fingerprint and home_lat is not None and home_lon is not None:
        for p_id, lat, lon in persons_fingerprint:
            try:
                dist_m = distance(float(home_lat), float(home_lon), float(lat), float(lon))
            except (TypeError, ValueError):
                continue
            if dist_m is not None and p_id:
                person_distances[p_id] = round(dist_m / 1000.0, 3)

        if person_distances:
            min_dist = min(person_distances.values())
            if min_dist < near_distance:
                near = True

    is_home = (home_count > 0) or near
    is_away_near = (not is_home) and (away_near_count > 0)
    is_away = (not is_home) and (not is_away_near)

    result = {
        "home_count": home_count,
        "away_near_count": away_near_count,
        "is_home": is_home,
        "is_away_near": is_away_near,
        "is_away": is_away,
        "distances": person_distances,
        "min_distance_km": min_dist,
    }

    if cache is not None and cache_key is not None:
        if len(cache) >= _MAX_ZONE_CACHE_ENTRIES:
            cache.clear()
        cache[cache_key] = {
            **result,
            "distances": dict(person_distances),
        }

    return result

