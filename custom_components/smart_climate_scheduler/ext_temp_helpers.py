"""External temperature number entity discovery and caching helpers for Smart Climate Scheduler."""
from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from .const import (
    CONF_EXTERNAL_TEMP_NUMBER_ENTITIES,
    CONF_SYNC_EXTERNAL_TEMP_TO_TRV,
    DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV,
    DOMAIN,
    EXT_TEMP_TARGETS_CACHE_SECONDS,
)

_EXT_TEMP_MATCH_RE = re.compile(
    r"(external.*temp|externe.*temp|ext.*temp|remote.*temp)",
    re.IGNORECASE,
)
_EXT_TEMP_EXCLUDE_RE = re.compile(r"(calibrat|offset)", re.IGNORECASE)


def get_sync_external_temp_config(config_entry: Any) -> tuple[bool, list[str]]:
    """Liest Aktivierung und optionale manuelle Number-Entitäten für die externe Temperatur-Synchronisation."""
    if not config_entry:
        return DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV, []
    options = getattr(config_entry, "options", None) or {}
    data = getattr(config_entry, "data", None) or {}

    raw_enabled = options.get(CONF_SYNC_EXTERNAL_TEMP_TO_TRV)
    if raw_enabled is None:
        raw_enabled = data.get(CONF_SYNC_EXTERNAL_TEMP_TO_TRV, DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV)
    enabled = bool(raw_enabled)

    raw_manual = options.get(CONF_EXTERNAL_TEMP_NUMBER_ENTITIES)
    if raw_manual is None:
        raw_manual = data.get(CONF_EXTERNAL_TEMP_NUMBER_ENTITIES)

    manual_list: list[str] = []
    seen: set[str] = set()
    if isinstance(raw_manual, (list, tuple, set)):
        items = raw_manual
    elif isinstance(raw_manual, str) and raw_manual.strip():
        items = [p.strip() for p in raw_manual.split(",")]
    else:
        items = []
    for item in items:
        if isinstance(item, str):
            ent_id = item.strip()
            if ent_id and ent_id not in seen:
                seen.add(ent_id)
                manual_list.append(ent_id)

    return enabled, manual_list


def _score_external_temp_number_candidate(hass: Any, reg_entry: Any) -> int | None:
    """Bewertet einen Entity-Registry-Eintrag als externe Temperatur-Number-Entität (höher = besser)."""
    ent_id = str(getattr(reg_entry, "entity_id", "") or "").strip()
    if not ent_id:
        return None
    domain = str(getattr(reg_entry, "domain", "") or "").strip().lower()
    if not domain and "." in ent_id:
        domain = ent_id.split(".", 1)[0].lower()
    if domain != "number":
        return None
    if getattr(reg_entry, "disabled_by", None) is not None:
        return None

    tkey = str(getattr(reg_entry, "translation_key", "") or "")
    orig_name = str(getattr(reg_entry, "original_name", "") or "")
    custom_name = str(getattr(reg_entry, "name", "") or "")
    device_name = ""
    dev_id = getattr(reg_entry, "device_id", None)
    if dev_id and hass is not None:
        try:
            from homeassistant.helpers import device_registry as dr

            dev_reg = dr.async_get(hass)
            dev_entry = dev_reg.async_get(dev_id) if dev_reg and hasattr(dev_reg, "async_get") else None
            if dev_entry is not None:
                device_name = str(getattr(dev_entry, "name_by_user", None) or getattr(dev_entry, "name", "") or "")
        except Exception:
            device_name = ""
    id_and_key = f"{ent_id} {tkey}"
    registry_text = f"{ent_id} {tkey} {orig_name} {custom_name} {device_name}"
    if _EXT_TEMP_EXCLUDE_RE.search(id_and_key) or _EXT_TEMP_EXCLUDE_RE.search(orig_name):
        return None
    friendly_name = ""
    if not _EXT_TEMP_MATCH_RE.search(registry_text):
        states_mgr = getattr(hass, "states", None) if hass else None
        if states_mgr:
            st_obj = states_mgr.get(ent_id)
            if st_obj:
                friendly_name = str((getattr(st_obj, "attributes", None) or {}).get("friendly_name") or "")
    full_text = f"{registry_text} {friendly_name}"
    if not _EXT_TEMP_MATCH_RE.search(full_text):
        return None

    low_id = ent_id.lower()
    low_key = tkey.lower()
    if "external_temperature" in low_id or "external_temperature" in low_key:
        return 100
    if re.search(r"external.*temp|externe.*temp", id_and_key, re.IGNORECASE):
        return 80
    if re.search(r"external.*temp|externe.*temp", full_text, re.IGNORECASE):
        return 60
    return 40


def _get_entry_domain_data_for_cache(hass: Any, config_entry: Any) -> dict[str, Any] | None:
    if not hass or not config_entry:
        return None
    hass_data = getattr(hass, "data", None)
    if not isinstance(hass_data, dict):
        return None
    domain_map = hass_data.get(DOMAIN)
    if not isinstance(domain_map, dict):
        return None
    entry_id = getattr(config_entry, "entry_id", None)
    if not isinstance(entry_id, str) or not entry_id:
        return None
    entry_data = domain_map.get(entry_id)
    return entry_data if isinstance(entry_data, dict) else None


def invalidate_external_temp_targets_cache(domain_data: dict[str, Any] | None) -> None:
    """Invalidiert den Cache für aufgelöste externe Temperatur-Number-Ziele."""
    if isinstance(domain_data, dict):
        domain_data.pop("_ext_temp_targets_cache", None)


def resolve_external_temp_number_targets(
    hass: Any,
    config_entry: Any,
    climate_entities: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Löst pro Thermostat die Ziel-Number-Entität auf (manuelle Überschreibung vor Auto-Erkennung)."""
    from . import helpers as _helpers_mod

    enabled, manual_entities = get_sync_external_temp_config(config_entry)
    if not enabled:
        return []

    climates = climate_entities if climate_entities is not None else _helpers_mod.get_climate_entities(config_entry)
    entry_store = _get_entry_domain_data_for_cache(hass, config_entry)
    cache_key = (tuple(climates), bool(enabled), tuple(manual_entities))
    now_mono = _helpers_mod.time_mod.monotonic()
    if entry_store is not None:
        cached = entry_store.get("_ext_temp_targets_cache")
        if isinstance(cached, tuple) and len(cached) == 3:
            cached_ts, cached_key, cached_targets = cached
            if (
                cached_key == cache_key
                and (now_mono - float(cached_ts)) < float(EXT_TEMP_TARGETS_CACHE_SECONDS)
            ):
                return [dict(t) for t in cached_targets]

    ent_reg = None
    if hass:
        try:
            from homeassistant.helpers import entity_registry as er

            ent_reg = er.async_get(hass)
        except Exception:
            ent_reg = None

    def _get_device_id(entity_id: str) -> str | None:
        if not ent_reg or not entity_id:
            return None
        try:
            if hasattr(ent_reg, "async_get"):
                reg_e = ent_reg.async_get(entity_id)
                if reg_e is not None:
                    dev_id = getattr(reg_e, "device_id", None)
                    if isinstance(dev_id, str) and dev_id:
                        return dev_id
        except Exception:
            pass
        return None

    def _get_device_entries(device_id: str) -> list[Any]:
        if not ent_reg or not device_id:
            return []
        try:
            from homeassistant.helpers import entity_registry as er

            if hasattr(er, "async_entries_for_device"):
                res = er.async_entries_for_device(ent_reg, device_id, include_disabled_entities=False)
                if isinstance(res, (list, tuple, set)):
                    return list(res)
        except Exception:
            pass
        try:
            entities_map = getattr(ent_reg, "entities", None)
            if isinstance(entities_map, Mapping):
                return [
                    entry
                    for entry in entities_map.values()
                    if getattr(entry, "device_id", None) == device_id
                ]
        except Exception:
            pass
        return []

    manual_by_device: dict[str, list[str]] = {}
    for m_id in manual_entities:
        m_dev = _get_device_id(m_id)
        if m_dev:
            manual_by_device.setdefault(m_dev, []).append(m_id)

    targets: list[dict[str, Any]] = []
    seen_numbers: set[str] = set()
    used_manual: set[str] = set()

    def _add_target(number_id: str, lock_id: str, climate_id: str | None, source: str) -> None:
        if not number_id or number_id in seen_numbers:
            return
        seen_numbers.add(number_id)
        targets.append(
            {
                "number_entity": number_id,
                "lock_id": lock_id,
                "climate_entity": climate_id,
                "source": source,
            }
        )

    def _find_prefix_fallback(cl_id: str) -> str | None:
        cl_obj = cl_id.split(".", 1)[1].strip().lower() if "." in cl_id else str(cl_id).strip().lower()
        if not cl_obj:
            return None
        prefix = f"{cl_obj}_"
        best_fb: tuple[int, str] | None = None
        seen_cands: set[str] = set()

        def _consider(reg_or_stub: Any) -> None:
            nonlocal best_fb
            cand_id = str(getattr(reg_or_stub, "entity_id", "") or "").strip()
            if not cand_id or cand_id in seen_cands:
                return
            seen_cands.add(cand_id)
            if not cand_id.lower().startswith("number."):
                return
            cand_obj = cand_id.split(".", 1)[1].lower()
            if not cand_obj.startswith(prefix):
                return
            remainder = cand_obj[len(prefix):]
            if not re.match(r"^(external|externe|ext|remote)", remainder, re.IGNORECASE):
                return
            score = _score_external_temp_number_candidate(hass, reg_or_stub)
            if score is None:
                return
            if best_fb is None or score > best_fb[0]:
                best_fb = (score, cand_id)

        if ent_reg is not None:
            try:
                entities_map = getattr(ent_reg, "entities", None)
                if isinstance(entities_map, Mapping):
                    for reg_entry in entities_map.values():
                        _consider(reg_entry)
            except Exception:
                pass

        states_mgr = getattr(hass, "states", None) if hass else None
        if states_mgr is not None and hasattr(states_mgr, "async_all"):
            try:
                from types import SimpleNamespace

                all_nums = states_mgr.async_all("number")
                if isinstance(all_nums, (list, tuple, set)):
                    for st_obj in all_nums:
                        st_eid = str(getattr(st_obj, "entity_id", "") or "").strip()
                        if not st_eid or st_eid in seen_cands:
                            continue
                        _consider(
                            SimpleNamespace(
                                entity_id=st_eid,
                                domain="number",
                                disabled_by=None,
                                translation_key="",
                                original_name="",
                                name=None,
                            )
                        )
            except Exception:
                pass

        return best_fb[1] if best_fb is not None else None

    for cl_id in climates:
        cl_dev = _get_device_id(cl_id)
        dev_manuals = manual_by_device.get(cl_dev, []) if cl_dev else []
        if dev_manuals:
            for m_id in dev_manuals:
                _add_target(m_id, cl_id, cl_id, "manual")
                used_manual.add(m_id)
            continue

        if len(climates) == 1 and manual_entities:
            for m_id in manual_entities:
                _add_target(m_id, cl_id, cl_id, "manual")
                used_manual.add(m_id)
            continue

        best_candidate: tuple[int, str] | None = None
        if cl_dev:
            for reg_entry in _get_device_entries(cl_dev):
                score = _score_external_temp_number_candidate(hass, reg_entry)
                if score is None:
                    continue
                cand_id = str(getattr(reg_entry, "entity_id", "") or "").strip()
                if not cand_id:
                    continue
                if best_candidate is None or score > best_candidate[0]:
                    best_candidate = (score, cand_id)
        if best_candidate is not None:
            _add_target(best_candidate[1], cl_id, cl_id, "auto")
        else:
            fb_id = _find_prefix_fallback(cl_id)
            if fb_id:
                _add_target(fb_id, cl_id, cl_id, "auto")

    dev_to_climate: dict[str, str] = {}
    for cl_id in climates:
        cl_dev = _get_device_id(cl_id)
        if cl_dev and cl_dev not in dev_to_climate:
            dev_to_climate[cl_dev] = cl_id

    for m_id in manual_entities:
        if m_id in used_manual:
            continue
        m_dev = _get_device_id(m_id)
        matched_cl = dev_to_climate.get(m_dev) if m_dev else (climates[0] if len(climates) == 1 else None)
        lock_key = matched_cl or f"number:{m_id}"
        _add_target(m_id, lock_key, matched_cl, "manual")

    if entry_store is not None:
        entry_store["_ext_temp_targets_cache"] = (
            now_mono,
            cache_key,
            [dict(t) for t in targets],
        )

    return targets
