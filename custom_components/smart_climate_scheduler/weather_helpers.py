"""Weather forecast fetching and caching helpers for Smart Climate Scheduler."""
from __future__ import annotations

import asyncio
import logging
import time as time_mod
from datetime import datetime
from typing import Any

from .const import DOMAIN, WEATHER_FORECAST_CACHE_SECONDS

_LOGGER = logging.getLogger(__name__)


def parse_datetime(dt_val: Any) -> datetime | None:
    """Parst einen ISO-8601 Zeitstempel oder datetime-Objekt."""
    if not dt_val:
        return None
    if isinstance(dt_val, datetime):
        return dt_val
    try:
        dt_str = str(dt_val)
        if dt_str.endswith("Z"):
            dt_str = dt_str[:-1] + "+00:00"
        return datetime.fromisoformat(dt_str)
    except Exception:
        return None


def _get_shared_weather_forecast_stores(
    hass: Any,
) -> tuple[dict[str, tuple[float, list[dict]]] | None, dict[str, asyncio.Lock] | None]:
    """Liefert den zentralen Vorhersage-Cache und per-Entität-Locks unter hass.data[DOMAIN]."""
    hass_data = getattr(hass, "data", None) if hass else None
    if not isinstance(hass_data, dict):
        return None, None
    domain_root = hass_data.setdefault(DOMAIN, {})
    if not isinstance(domain_root, dict):
        return None, None
    cache = domain_root.setdefault("_shared_weather_forecast_cache", {})
    locks = domain_root.setdefault("_shared_weather_forecast_locks", {})
    if not isinstance(cache, dict) or not isinstance(locks, dict):
        return None, None
    return cache, locks


def invalidate_weather_forecast_cache(hass: Any, weather_entity: str | None = None) -> None:
    """Invalidiert den gemeinsamen Wettervorhersage-Cache (einzeln oder komplett)."""
    hass_data = getattr(hass, "data", None) if hass else None
    if not isinstance(hass_data, dict):
        return
    domain_root = hass_data.get(DOMAIN)
    if not isinstance(domain_root, dict):
        return
    cache = domain_root.get("_shared_weather_forecast_cache")
    if isinstance(cache, dict):
        if weather_entity:
            cache.pop(weather_entity, None)
        else:
            cache.clear()
    if not weather_entity:
        domain_root.pop("_shared_weather_forecast_cache", None)
        domain_root.pop("_shared_weather_forecast_locks", None)


async def async_get_hourly_forecast(
    hass,
    weather_entity: str | None,
    *,
    force_refresh: bool = False,
    now_mono: float | None = None,
) -> list[dict]:
    """Ermittelt die stündliche Wettervorhersage (modern per weather.get_forecasts oder Attribut) mit zentralem Cache."""
    if not hass or not weather_entity:
        return []

    if hasattr(hass, "states"):
        st = hass.states.get(weather_entity)
        if not st or st.state in ("unavailable", "unknown", "None", None):
            _LOGGER.debug(
                "Wetter-Entität '%s' nicht verfügbar (Status: %s) - überspringe weather.get_forecasts",
                weather_entity,
                st.state if st else "None",
            )
            return []

    cache, locks = _get_shared_weather_forecast_stores(hass)
    cur_mono = time_mod.monotonic() if now_mono is None else float(now_mono)

    if cache is not None and not force_refresh:
        cached_entry = cache.get(weather_entity)
        if isinstance(cached_entry, tuple) and len(cached_entry) == 2:
            cached_mono, cached_list = cached_entry
            if (cur_mono - float(cached_mono)) < WEATHER_FORECAST_CACHE_SECONDS:
                return list(cached_list)

    async def _fetch_once() -> list[dict]:
        forecast_items = []

        try:
            if hasattr(hass, "services") and hass.services.has_service("weather", "get_forecasts"):
                res = await hass.services.async_call(
                    "weather",
                    "get_forecasts",
                    {"entity_id": weather_entity, "type": "hourly"},
                    blocking=True,
                    return_response=True,
                )
                if isinstance(res, dict) and weather_entity in res:
                    raw_fc = res[weather_entity].get("forecast")
                    if isinstance(raw_fc, list):
                        forecast_items = raw_fc
        except Exception as e:
            _LOGGER.debug("weather.get_forecasts Service Call fehlgeschlagen für %s: %s", weather_entity, e)

        weather_st = hass.states.get(weather_entity) if hasattr(hass, "states") else None
        if not forecast_items and weather_st is not None:
            if isinstance(weather_st.attributes.get("forecast"), list):
                forecast_items = weather_st.attributes.get("forecast", [])

        from .helpers import convert_to_celsius

        parsed_forecast = []
        for item in forecast_items:
            if not isinstance(item, dict):
                continue
            dt = parse_datetime(item.get("datetime"))
            temp = item.get("temperature")
            if dt is not None and temp is not None:
                try:
                    temp_c = convert_to_celsius(hass, float(temp), weather_st)
                    parsed_forecast.append({
                        "datetime": dt,
                        "temperature": round(temp_c, 2),
                    })
                except (ValueError, TypeError):
                    continue

        if cache is not None and parsed_forecast:
            store_mono = time_mod.monotonic() if now_mono is None else float(now_mono)
            cache[weather_entity] = (store_mono, list(parsed_forecast))

        return parsed_forecast

    if locks is not None:
        lock = locks.get(weather_entity)
        if lock is None:
            lock = asyncio.Lock()
            locks[weather_entity] = lock
        async with lock:
            if cache is not None and not force_refresh:
                check_mono = time_mod.monotonic() if now_mono is None else float(now_mono)
                cached_entry = cache.get(weather_entity)
                if isinstance(cached_entry, tuple) and len(cached_entry) == 2:
                    cached_mono, cached_list = cached_entry
                    if (check_mono - float(cached_mono)) < WEATHER_FORECAST_CACHE_SECONDS:
                        return list(cached_list)
            return await _fetch_once()

    return await _fetch_once()


def get_forecast_temperature_for_window(
    forecast_list: list[dict] | None,
    window_start: datetime,
    window_end: datetime,
) -> float | None:
    """Berechnet das arithmetische Mittel der prognostizierten Außentemperaturen im Vorheiz-Zeitfenster."""
    if not forecast_list or window_start >= window_end:
        return None

    matching_temps = []
    for item in forecast_list:
        raw_dt = item.get("datetime")
        temp = item.get("temperature")
        if not raw_dt or temp is None:
            continue

        dt = parse_datetime(raw_dt) if isinstance(raw_dt, str) else raw_dt
        if not isinstance(dt, datetime):
            continue

        if window_start.tzinfo and not dt.tzinfo:
            dt = dt.replace(tzinfo=window_start.tzinfo)
        elif not window_start.tzinfo and dt.tzinfo:
            dt = dt.replace(tzinfo=None)

        if window_start <= dt <= window_end:
            matching_temps.append(float(temp))

    if not matching_temps:
        mid_time = window_start + (window_end - window_start) / 2
        closest_diff = None
        closest_temp = None
        for item in forecast_list:
            raw_dt = item.get("datetime")
            temp = item.get("temperature")
            if not raw_dt or temp is None:
                continue
            dt = parse_datetime(raw_dt) if isinstance(raw_dt, str) else raw_dt
            if not isinstance(dt, datetime):
                continue
            if mid_time.tzinfo and not dt.tzinfo:
                dt = dt.replace(tzinfo=mid_time.tzinfo)
            elif not mid_time.tzinfo and dt.tzinfo:
                dt = dt.replace(tzinfo=None)
            diff = abs((dt - mid_time).total_seconds())
            if diff <= 7200:
                if closest_diff is None or diff < closest_diff:
                    closest_diff = diff
                    closest_temp = float(temp)
        if closest_temp is not None:
            return round(closest_temp, 2)
        return None

    return round(sum(matching_temps) / len(matching_temps), 2)
