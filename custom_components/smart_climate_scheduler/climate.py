"""Climate-Plattform (verpflichtender Raum-Wrapper) für Smart Climate Scheduler."""
from __future__ import annotations

import asyncio
import logging
import math
from typing import Any

from homeassistant.components.climate import (
    ClimateEntity,
    ClimateEntityFeature,
    HVACAction,
    HVACMode,
)
from homeassistant.config_entries import ConfigEntry
from homeassistant.const import ATTR_TEMPERATURE, UnitOfTemperature
from homeassistant.core import HomeAssistant
from homeassistant.helpers.device_registry import DeviceInfo
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

from .const import (
    CLIMATE_MANUAL_OVERRIDE_ID,
    DOMAIN,
    MAX_TARGET_TEMP,
    MIN_TARGET_TEMP,
)
from .evaluation import evaluate_state, invalidate_eval_cache
from .helpers import (
    async_write_ha_state_if_enabled,
    bind_entry_runtime,
    can_schedule_background_task,
    compute_room_desired_heating_state,
    convert_to_celsius,
    freeze_state_signature,
    get_climate_entities,
    get_config_entry_slug,
    get_custom_presets,
    get_device_info,
    get_entry_entities,
    get_preset_temperature,
    get_target_hvac_mode,
    register_entry_entities,
    reset_idle_correction,
    resolve_preset_key,
    write_entity_state_if_changed,
)
from .timeline import get_next_regular_slot_start
from .trv_dispatch import (
    async_dispatch_trv_hvac_mode,
    async_dispatch_trv_temperature,
    reset_trv_dispatch_state,
)

_LOGGER = logging.getLogger(__name__)


def _normalize_mode_value(raw: Any) -> str:
    """Normalisiert HVACMode-Enums oder Strings auf Kleinbuchstaben ('auto', 'heat', 'off')."""
    if hasattr(raw, "value"):
        raw = raw.value
    return str(raw or "").strip().lower()


def _clamp_target_temp(raw_temp: Any) -> float | None:
    """Klemmt eine Zieltemperatur auf [MIN_TARGET_TEMP, MAX_TARGET_TEMP] mit 0,1 °C Präzision."""
    if raw_temp is None:
        return None
    try:
        val = float(raw_temp)
        if math.isnan(val) or math.isinf(val):
            return None
        return round(max(MIN_TARGET_TEMP, min(MAX_TARGET_TEMP, val)), 1)
    except (ValueError, TypeError):
        return None


def _build_supported_features() -> Any:
    """Ermittelt ClimateEntityFeature-Flags kompatibel mit verschiedenen HA-Versionen."""
    features = ClimateEntityFeature.TARGET_TEMPERATURE | ClimateEntityFeature.PRESET_MODE
    for attr_name in ("TURN_ON", "TURN_OFF"):
        flag = getattr(ClimateEntityFeature, attr_name, None)
        if flag is not None:
            try:
                features = features | flag
            except TypeError:
                pass
    return features


async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Richtet die verpflichtende Raum-Climate-Plattform über einen Config Entry ein."""
    domain_data = hass.data.setdefault(DOMAIN, {}).setdefault(config_entry.entry_id, {})
    bind_entry_runtime(hass, config_entry, domain_data)

    entity = SmartClimateSchedulerClimate(hass, config_entry)
    domain_data["climate_entity"] = entity

    register_entry_entities(
        hass,
        config_entry.entry_id,
        [entity],
        replace_by_unique_id=True,
    )

    async_add_entities([entity], False)


class SmartClimateSchedulerClimate(ClimateEntity):
    """Raum-Thermostat-Entität (verpflichtender Wrapper ohne PID-/Offset-Regelung)."""

    _attr_has_entity_name = True
    _attr_name = None
    _attr_translation_key = "room"
    _attr_native_temperature_unit = getattr(UnitOfTemperature, "CELSIUS", "°C")
    _attr_min_temp = MIN_TARGET_TEMP
    _attr_max_temp = MAX_TARGET_TEMP
    _attr_target_temperature_step = 0.1
    _attr_hvac_modes = [HVACMode.AUTO, HVACMode.HEAT, HVACMode.OFF]
    _attr_supported_features = _build_supported_features()
    _enable_turn_on_off_backwards_compatibility = False
    _attr_should_poll = False

    def __init__(self, hass: HomeAssistant, config_entry: ConfigEntry) -> None:
        self.hass = hass
        self.config_entry = config_entry
        self._attr_unique_id = f"{config_entry.entry_id}_climate"
        slug = get_config_entry_slug(config_entry)
        self.entity_id = f"climate.{slug}"

    @property
    def device_info(self) -> DeviceInfo:
        """Ordnet die Entität dem Raum-Device des Config Entrys zu."""
        return get_device_info(self.config_entry)

    def _get_domain_data(self) -> dict[str, Any]:
        if not self.hass or not isinstance(getattr(self.hass, "data", None), dict):
            return {}
        return self.hass.data.setdefault(DOMAIN, {}).setdefault(self.config_entry.entry_id, {})

    async def _async_persist_storage(self, updates: dict[str, Any]) -> None:
        domain_data = self._get_domain_data()
        storage = domain_data.get("storage")
        if storage and hasattr(storage, "async_save_data"):
            try:
                await storage.async_save_data(updates)
            except Exception as err:
                _LOGGER.debug(
                    "Smart Climate Scheduler Climate [%s]: Storage-Speichern fehlgeschlagen: %s",
                    self.config_entry.entry_id,
                    err,
                )

    def _apply_room_mode_state(self, climate_mode: str, enabled: bool) -> None:
        domain_data = self._get_domain_data()
        domain_data["automation_enabled"] = bool(enabled)
        domain_data["climate_mode"] = climate_mode
        if climate_mode == "off":
            domain_data["_two_point_heating_cycle"] = False
            reset_idle_correction(domain_data, reset_done=True, clear_target=True)
        else:
            domain_data["is_setting_preset"] = False
            domain_data["is_setting_hvac"] = False

    def _refresh_room_entities(self) -> None:
        domain_data = self._get_domain_data()
        invalidate_eval_cache(domain_data)
        update_all = domain_data.get("update_all_entities")
        if callable(update_all):
            update_all()
        else:
            for ent in get_entry_entities(self.hass, self.config_entry.entry_id):
                async_write_ha_state_if_enabled(ent)
            async_write_ha_state_if_enabled(self)

        resched = domain_data.get("reschedule_target_timer")
        if callable(resched):
            resched()

    async def _async_dispatch_trv_and_refresh(self, coro_fn: Any) -> None:
        """Aktualisiert die UI sofort und führt physische TRV-Befehle im Hintergrund aus."""
        self._refresh_room_entities()
        if not callable(coro_fn):
            return
        if can_schedule_background_task(self.hass):
            async def _bg() -> None:
                try:
                    await coro_fn()
                except Exception as err:
                    _LOGGER.debug("Hintergrund-TRV-Abgleich [%s] fehlgeschlagen: %s", self.entity_id, err)
                self._refresh_room_entities()

            self.hass.async_create_task(_bg())
            return
        await coro_fn()
        self._refresh_room_entities()

    def _compute_room_snapshot(self) -> dict[str, Any]:
        """Berechnet Raum-Snapshot und Soll-Zustand über compute_room_desired_heating_state."""
        cycle_snap = getattr(self, "_cycle_snapshot", None)
        if cycle_snap is not None:
            return cycle_snap
        return compute_room_desired_heating_state(
            self.hass,
            self.config_entry,
            self._get_domain_data(),
            eval_fn=evaluate_state,
        )

    def _resolve_evaluated_target_temp(self, primary_state: Any) -> tuple[float, str, dict | None, dict | None, dict | None]:
        """Liefert effektive Solltemperatur, Preset, Preheat, Cooldown und active_slot aus evaluate_state."""
        cycle_eval_target = getattr(self, "_cycle_eval_target", None)
        if cycle_eval_target is not None:
            return cycle_eval_target
        preset, preheat, cooldown, active_slot, next_slot, _, debug_info = evaluate_state(self.hass, self.config_entry)
        preheat_took_over_override = bool(
            isinstance(debug_info, dict)
            and isinstance(debug_info.get("evaluation"), dict)
            and debug_info["evaluation"].get("preheat_takes_over_override")
        )
        override_temp = None
        if not preheat_took_over_override and isinstance(active_slot, dict) and active_slot.get("is_override"):
            override_temp = _clamp_target_temp(active_slot.get("temperature"))
        elif preheat_took_over_override and isinstance(next_slot, dict) and next_slot.get("is_override"):
            override_temp = _clamp_target_temp(next_slot.get("temperature"))
        if override_temp is not None:
            return override_temp, preset, preheat, cooldown, active_slot

        custom_presets = get_custom_presets(self.config_entry, hass=self.hass)
        preset_temp = get_preset_temperature(
            primary_state,
            preset,
            config_entry=self.config_entry,
            custom_presets=custom_presets,
            hass=self.hass,
        )
        clamped = _clamp_target_temp(preset_temp)
        return (clamped if clamped is not None else 20.0), preset, preheat, cooldown, active_slot

    @property
    def native_current_temperature(self) -> float | None:
        """Aktuelle Raumtemperatur (externe Raumsensoren gemittelt vor TRV-Durchschnitt)."""
        return self._compute_room_snapshot()["current_temp"]

    @property
    def state_attributes(self) -> dict[str, Any]:
        """Bewahrt zwei Nachkommastellen für current_temperature trotz HA-Standardrundung."""
        base_attrs = getattr(super(), "state_attributes", None)
        attrs = dict(base_attrs) if isinstance(base_attrs, dict) else {}
        cur_temp = self.native_current_temperature
        if cur_temp is not None:
            attrs["current_temperature"] = round(float(cur_temp), 2)
        return attrs

    @property
    def hvac_mode(self) -> HVACMode:
        """Aktueller Betriebsmodus: AUTO (Zeitplan), HEAT (Manuell) oder OFF (Aus)."""
        domain_data = self._get_domain_data()
        if domain_data.get("automation_enabled", False):
            return HVACMode.AUTO

        stored_mode = _normalize_mode_value(domain_data.get("climate_mode"))
        if stored_mode == "heat":
            return HVACMode.HEAT
        return HVACMode.OFF

    @property
    def native_target_temperature(self) -> float | None:
        """Effektive Solltemperatur (im AUTO-Modus aus Zeitplan/Override, sonst manuelle Solltemperatur)."""
        snap = self._compute_room_snapshot()
        cur_mode = self.hvac_mode
        if cur_mode == HVACMode.AUTO:
            tgt, _, _, _, _ = self._resolve_evaluated_target_temp(snap["primary_state"])
            return tgt

        domain_data = self._get_domain_data()
        manual_t = _clamp_target_temp(domain_data.get("manual_temperature"))
        if manual_t is not None:
            return manual_t

        primary_state = snap["primary_state"]
        if primary_state is not None:
            raw_trv_t = (getattr(primary_state, "attributes", None) or {}).get("temperature")
            trv_t_c = None
            if raw_trv_t is not None:
                try:
                    f_trv = float(raw_trv_t)
                    if not math.isnan(f_trv) and not math.isinf(f_trv):
                        trv_t_c = convert_to_celsius(self.hass, f_trv, primary_state)
                except (ValueError, TypeError):
                    trv_t_c = None
            trv_t = _clamp_target_temp(trv_t_c)
            if trv_t is not None:
                return trv_t

        tgt, _, _, _, _ = self._resolve_evaluated_target_temp(primary_state)
        return tgt

    @property
    def hvac_action(self) -> HVACAction:
        """Soll-Zustand des Raums: OFF (Aus/Fensterpause), HEATING (Heizbedarf) oder IDLE (Erreicht/Wartend)."""
        snap = self._compute_room_snapshot()
        desired = snap.get("desired_hvac_action", "off")
        if desired == "heating":
            return HVACAction.HEATING
        if desired == "idle":
            return HVACAction.IDLE
        return HVACAction.OFF

    @property
    def preset_modes(self) -> list[str]:
        """Verfügbare Raum-Presets plus 'none' zum Beenden eines manuellen Overrides."""
        custom_presets = get_custom_presets(self.config_entry, hass=self.hass)
        modes = ["none"]
        for p in custom_presets:
            pid = str(p.get("id") or "").strip().lower()
            if pid and pid not in modes:
                modes.append(pid)
        return modes

    @property
    def preset_mode(self) -> str:
        """Aktives Preset im AUTO-Modus; 'none' bei manuellem Dauerbetrieb, Aus oder freiem Temp-Override."""
        if self.hvac_mode != HVACMode.AUTO:
            return "none"
        snap = self._compute_room_snapshot()
        _, preset, _, _, active_slot = self._resolve_evaluated_target_temp(snap["primary_state"])
        debug_info = snap.get("debug_info") if isinstance(snap, dict) else None
        preheat_took_over_override = bool(
            isinstance(debug_info, dict)
            and isinstance(debug_info.get("evaluation"), dict)
            and debug_info["evaluation"].get("preheat_takes_over_override")
        )
        if (
            not preheat_took_over_override
            and isinstance(active_slot, dict)
            and active_slot.get("is_override")
            and active_slot.get("temperature") is not None
            and str(active_slot.get("preset") or "none").strip().lower() == "none"
        ):
            return "none"
        valid = self.preset_modes
        return preset if preset in valid else "none"

    @property
    def extra_state_attributes(self) -> dict[str, Any]:
        """Transparente, gruppierte Raum-Diagnoseattribute (ohne eigene Regelungs-Parameter)."""
        snap = self._compute_room_snapshot()
        _, _, _, _, active_slot = self._resolve_evaluated_target_temp(snap["primary_state"])
        domain_data = self._get_domain_data()
        override_info: dict[str, Any] | None = None
        if isinstance(active_slot, dict) and active_slot.get("is_override"):
            override_id = active_slot.get("override_id")
            override_end = None
            if override_id:
                ov_entry = domain_data.get("overrides", {}).get(override_id)
                if isinstance(ov_entry, dict):
                    override_end = ov_entry.get("end")
            override_info = {
                "id": override_id,
                "end": override_end,
                "temperature": _clamp_target_temp(active_slot.get("temperature")),
            }

        return {
            "tolerance": round(float(snap.get("tolerance", 0.0)), 2),
            "override": override_info,
            "window": {
                "open": bool(snap["window_open"]),
                "paused": bool(snap["window_paused"]),
            },
            "sensor": {
                "source": snap["room_temp_source"],
                "raw": snap.get("raw_current_temp"),
                "ema_minutes": snap.get("room_temp_ema_minutes", 0),
            },
            "heating": {
                "demand": snap.get("desired_hvac_action") == "heating",
                "thermostats": snap["heating_thermostats"],
                "entities": snap["climate_entities"],
            },
        }

    async def _async_push_trvs_manual_heat(self, target_temp: float) -> None:
        """Fallback-Direktsteuerung der physischen TRVs im manuellen HEAT-Modus (mit Fensterpause)."""
        climate_entities = get_climate_entities(self.config_entry)
        if not climate_entities:
            return
        domain_data = self._get_domain_data()
        entry_name = getattr(self.config_entry, "title", None) or self.config_entry.entry_id
        snap = self._compute_room_snapshot()
        states_mgr = getattr(self.hass, "states", None)
        for cl_id in climate_entities:
            st_obj = states_mgr.get(cl_id) if states_mgr else None
            if not st_obj or st_obj.state in ("unavailable", "unknown", "None", None):
                continue
            if snap["window_paused"]:
                if str(st_obj.state).lower() != "off":
                    await async_dispatch_trv_hvac_mode(
                        self.hass,
                        entry_name,
                        domain_data,
                        cl_id,
                        "off",
                        reason_text="Fensterpause im manuellen Modus",
                    )
                continue
            if str(st_obj.state).lower() == "off":
                await async_dispatch_trv_hvac_mode(
                    self.hass,
                    entry_name,
                    domain_data,
                    cl_id,
                    get_target_hvac_mode(st_obj),
                    reason_text="Manueller Heizbetrieb",
                )
            cur_set = (getattr(st_obj, "attributes", None) or {}).get("temperature")
            await async_dispatch_trv_temperature(
                self.hass,
                entry_name,
                domain_data,
                cl_id,
                target_temp,
                cur_set=cur_set,
                target_preset="-",
                log_context="Manueller Heizbetrieb",
            )

    async def _async_turn_off_physical_trvs(self) -> None:
        """Schaltet alle erreichbaren physischen Thermostate des Raums parallel auf 'off'."""
        climate_entities = get_climate_entities(self.config_entry)
        domain_data = self._get_domain_data()
        entry_name = getattr(self.config_entry, "title", None) or self.config_entry.entry_id
        states_mgr = getattr(self.hass, "states", None)
        trvs_to_turn_off: list[str] = []
        for cl_id in climate_entities:
            st_obj = states_mgr.get(cl_id) if states_mgr else None
            if not st_obj or st_obj.state in ("unavailable", "unknown", "None", None):
                continue
            if str(st_obj.state).lower() != "off":
                trvs_to_turn_off.append(cl_id)

        if not trvs_to_turn_off:
            return
        if len(trvs_to_turn_off) > 1:
            await asyncio.gather(
                *(
                    async_dispatch_trv_hvac_mode(
                        self.hass,
                        entry_name,
                        domain_data,
                        cl_id,
                        "off",
                        reason_text="Raumthermostat ausgeschaltet",
                    )
                    for cl_id in trvs_to_turn_off
                ),
                return_exceptions=True,
            )
        else:
            await async_dispatch_trv_hvac_mode(
                self.hass,
                entry_name,
                domain_data,
                trvs_to_turn_off[0],
                "off",
                reason_text="Raumthermostat ausgeschaltet",
            )

    def _state_write_signature(self) -> Any:
        snap = self._compute_room_snapshot()
        self._cycle_snapshot = snap
        self._cycle_eval_target = self._resolve_evaluated_target_temp(snap["primary_state"])
        try:
            return freeze_state_signature(
                (
                    self.available,
                    self.hvac_mode,
                    self.hvac_action,
                    self.native_current_temperature,
                    self.native_target_temperature,
                    self.preset_mode,
                    self.extra_state_attributes,
                )
            )
        finally:
            self._cycle_snapshot = None
            self._cycle_eval_target = None

    def async_write_ha_state_if_changed(self) -> bool:
        """Schreibt den Climate-Zustand nur bei tatsächlicher Änderung."""
        return write_entity_state_if_changed(self, self._state_write_signature)

    async def async_set_hvac_mode(self, hvac_mode: HVACMode | str) -> None:
        """Wechselt zwischen AUTO (Zeitplan), HEAT (Manuell) und OFF (Aus)."""
        mode_str = _normalize_mode_value(hvac_mode)
        if mode_str not in ("auto", "heat", "off"):
            _LOGGER.warning("Nicht unterstützter HVAC-Modus '%s' für %s", hvac_mode, self.entity_id)
            return

        domain_data = self._get_domain_data()
        reset_trv_dispatch_state(domain_data)
        apply_fn = domain_data.get("async_apply_schedule")

        if mode_str == "auto":
            domain_data["_last_active_climate_mode"] = "auto"
            self._apply_room_mode_state("auto", True)
            await self._async_persist_storage({"automation_enabled": True, "climate_mode": "auto"})
            await self._async_dispatch_trv_and_refresh(apply_fn if callable(apply_fn) else None)
            return

        if mode_str == "heat":
            current_target = self.native_target_temperature
            manual_temp = _clamp_target_temp(domain_data.get("manual_temperature"))
            if manual_temp is None:
                manual_temp = current_target if current_target is not None else 20.0
            domain_data["manual_temperature"] = manual_temp
            domain_data["_last_active_climate_mode"] = "heat"
            self._apply_room_mode_state("heat", False)
            cur_t = self.native_current_temperature
            domain_data["_two_point_heating_cycle"] = bool(cur_t is None or cur_t < manual_temp)
            reset_idle_correction(domain_data, reset_done=True, clear_target=False)
            await self._async_persist_storage(
                {
                    "automation_enabled": False,
                    "climate_mode": "heat",
                    "manual_temperature": manual_temp,
                }
            )
            await self._async_dispatch_trv_and_refresh(
                apply_fn if callable(apply_fn) else (lambda: self._async_push_trvs_manual_heat(manual_temp))
            )
            return

        # mode_str == "off"
        if self.hvac_mode in (HVACMode.AUTO, HVACMode.HEAT):
            domain_data["_last_active_climate_mode"] = _normalize_mode_value(self.hvac_mode)
        self._apply_room_mode_state("off", False)
        await self._async_persist_storage({"automation_enabled": False, "climate_mode": "off"})

        async def _apply_and_turn_off() -> None:
            if callable(apply_fn):
                await apply_fn()
            await self._async_turn_off_physical_trvs()

        await self._async_dispatch_trv_and_refresh(_apply_and_turn_off)

    async def async_turn_on(self) -> None:
        """Schaltet den Raum wieder ein (Standard: letzter aktiver Modus bzw. AUTO)."""
        domain_data = self._get_domain_data()
        last_mode = _normalize_mode_value(domain_data.get("_last_active_climate_mode"))
        await self.async_set_hvac_mode(HVACMode.HEAT if last_mode == "heat" else HVACMode.AUTO)

    async def async_turn_off(self) -> None:
        """Schaltet den Raum aus (HVACMode.OFF)."""
        await self.async_set_hvac_mode(HVACMode.OFF)

    async def async_set_temperature(self, **kwargs: Any) -> None:
        """Setzt die Zieltemperatur, ohne den aktuellen HVAC-Modus unerwünscht zu ändern."""
        temp_key = ATTR_TEMPERATURE if isinstance(ATTR_TEMPERATURE, str) else "temperature"
        raw_temp = kwargs.get(temp_key, kwargs.get("temperature"))
        clamped_temp = _clamp_target_temp(raw_temp)
        requested_mode_raw = kwargs.get("hvac_mode")
        requested_mode = _normalize_mode_value(requested_mode_raw) if requested_mode_raw is not None else ""

        domain_data = self._get_domain_data()
        reset_trv_dispatch_state(domain_data)
        apply_fn = domain_data.get("async_apply_schedule")

        if clamped_temp is None:
            if requested_mode in ("auto", "heat", "off"):
                await self.async_set_hvac_mode(requested_mode)
            return

        if requested_mode == "off":
            domain_data["manual_temperature"] = clamped_temp
            await self._async_persist_storage({"manual_temperature": clamped_temp})
            await self.async_set_hvac_mode(HVACMode.OFF)
            return

        if requested_mode == "heat":
            domain_data["manual_temperature"] = clamped_temp
            await self.async_set_hvac_mode(HVACMode.HEAT)
            return

        if requested_mode == "auto" and self.hvac_mode != HVACMode.AUTO:
            domain_data["_last_active_climate_mode"] = "auto"
            self._apply_room_mode_state("auto", True)
            await self._async_persist_storage({"automation_enabled": True, "climate_mode": "auto"})

        cur_mode = self.hvac_mode

        if cur_mode == HVACMode.OFF:
            # Im OFF-Modus nur Solltemperatur merken/persistieren, Modus und physische TRVs bleiben OFF
            domain_data["manual_temperature"] = clamped_temp
            await self._async_persist_storage({"manual_temperature": clamped_temp})
            self._refresh_room_entities()
            return

        cur_t = self.native_current_temperature
        domain_data["_two_point_heating_cycle"] = bool(cur_t is None or cur_t < clamped_temp)

        if cur_mode == HVACMode.AUTO:
            snap = self._compute_room_snapshot()
            primary_state = snap.get("primary_state")
            current_preset = self.preset_mode
            base_preset, base_temp = self._peek_base_schedule_state(primary_state)
            overrides = domain_data.setdefault("overrides", {})

            is_preheating_now = bool(domain_data.get("was_preheating"))
            if not is_preheating_now and base_temp is not None and abs(clamped_temp - base_temp) < 0.05:
                removed = overrides.pop(CLIMATE_MANUAL_OVERRIDE_ID, None) is not None
                _LOGGER.info(
                    "Climate-Override [%s] %s: Zieltemperatur %.1f °C entspricht Basis-Preset '%s'",
                    self.entity_id,
                    "gelöscht" if removed else "nicht nötig",
                    clamped_temp,
                    base_preset,
                )
                invalidate_eval_cache(domain_data)
                if removed:
                    await self._async_persist_storage({"overrides": overrides})
                await self._async_dispatch_trv_and_refresh(
                    apply_fn if callable(apply_fn) else (lambda: self._async_push_trvs_manual_heat(clamped_temp))
                )
                return

            matched_preset = self._match_room_preset_for_temperature(
                clamped_temp,
                primary_state,
                preferred_preset=current_preset,
            )
            now_dt = dt_util.now()
            end_dt = get_next_regular_slot_start(self.config_entry, now_dt, hass=self.hass)
            if matched_preset is not None:
                overrides[CLIMATE_MANUAL_OVERRIDE_ID] = {
                    "start": now_dt.isoformat(),
                    "end": end_dt.isoformat(),
                    "preset": matched_preset,
                    "created_at": now_dt.isoformat(),
                }
                _LOGGER.info(
                    "Climate-Override [%s]: Temperatur %.1f °C als Preset '%s' bis %s erkannt",
                    self.entity_id,
                    clamped_temp,
                    matched_preset,
                    end_dt.isoformat(),
                )
            else:
                overrides[CLIMATE_MANUAL_OVERRIDE_ID] = {
                    "start": now_dt.isoformat(),
                    "end": end_dt.isoformat(),
                    "preset": "none",
                    "temperature": clamped_temp,
                    "created_at": now_dt.isoformat(),
                }
                _LOGGER.info(
                    "Climate-Override [%s]: %.1f °C bis %s (nächster Zeitplan-Wechsel)",
                    self.entity_id,
                    clamped_temp,
                    end_dt.isoformat(),
                )
            invalidate_eval_cache(domain_data)
            await self._async_persist_storage({"overrides": overrides})
            await self._async_dispatch_trv_and_refresh(
                apply_fn if callable(apply_fn) else (lambda: self._async_push_trvs_manual_heat(clamped_temp))
            )
            return

        # In HEAT: manuelle Zieltemperatur dauerhaft übernehmen
        domain_data["manual_temperature"] = clamped_temp
        domain_data["_last_active_climate_mode"] = "heat"
        self._apply_room_mode_state("heat", False)
        await self._async_persist_storage(
            {
                "automation_enabled": False,
                "climate_mode": "heat",
                "manual_temperature": clamped_temp,
            }
        )
        await self._async_dispatch_trv_and_refresh(
            apply_fn if callable(apply_fn) else (lambda: self._async_push_trvs_manual_heat(clamped_temp))
        )

    def _peek_base_schedule_state(self, primary_state: Any) -> tuple[str, float | None]:
        """Ermittelt Basis-Preset und Zieltemperatur ohne manuellen Climate-Override (ohne Side-Effects)."""
        domain_data = self._get_domain_data()
        overrides = domain_data.get("overrides")
        had_manual_ov = isinstance(overrides, dict) and CLIMATE_MANUAL_OVERRIDE_ID in overrides
        saved_ov = overrides.pop(CLIMATE_MANUAL_OVERRIDE_ID, None) if had_manual_ov else None
        state_keys = (
            "locked_slot_key",
            "locked_preheat_duration",
            "preheat_latched",
            "preheat_target_reached",
            "was_preheating",
            "preheat_target_temp",
            "locked_cooldown_slot_key",
            "locked_cooldown_duration",
            "cooldown_latched",
            "_eval_cache",
        )
        saved_state = {k: domain_data.get(k) for k in state_keys if k in domain_data}
        try:
            invalidate_eval_cache(domain_data)
            preset, _, _, active_slot, _, _, _ = evaluate_state(self.hass, self.config_entry)
            resolved_preset = (
                resolve_preset_key(preset, self.config_entry, hass=self.hass)
                if preset and str(preset).strip().lower() != "none"
                else "none"
            )
            if isinstance(active_slot, dict) and active_slot.get("is_override"):
                ov_temp = _clamp_target_temp(active_slot.get("temperature"))
                if ov_temp is not None:
                    return resolved_preset, ov_temp
            base_temp = _clamp_target_temp(
                get_preset_temperature(
                    primary_state,
                    resolved_preset,
                    config_entry=self.config_entry,
                    custom_presets=get_custom_presets(self.config_entry, hass=self.hass),
                    hass=self.hass,
                )
            )
            return resolved_preset, base_temp
        finally:
            if had_manual_ov and isinstance(overrides, dict):
                overrides[CLIMATE_MANUAL_OVERRIDE_ID] = saved_ov
            for k in state_keys:
                if k in saved_state:
                    domain_data[k] = saved_state[k]
                else:
                    domain_data.pop(k, None)
            invalidate_eval_cache(domain_data)

    def _match_room_preset_for_temperature(
        self,
        target_temp: float,
        primary_state: Any,
        *,
        preferred_preset: str | None = None,
    ) -> str | None:
        """Findet das konfigurierte Raum-Preset mit passender Zieltemperatur."""
        custom_presets = get_custom_presets(self.config_entry, hass=self.hass)
        candidates = [p for p in self.preset_modes if p != "none"]
        if preferred_preset and preferred_preset in candidates:
            candidates = [preferred_preset] + [p for p in candidates if p != preferred_preset]
        for pid in candidates:
            p_temp = _clamp_target_temp(
                get_preset_temperature(
                    primary_state,
                    pid,
                    config_entry=self.config_entry,
                    custom_presets=custom_presets,
                    hass=self.hass,
                )
            )
            if p_temp is not None and abs(p_temp - target_temp) < 0.05:
                return pid
        return None

    async def async_set_preset_mode(self, preset_mode: str) -> None:
        """Aktiviert ein Raum-Preset als temporären Override bis zum nächsten Zeitplan-Wechsel ('none' oder aktuelles Basis-Preset hebt ihn auf)."""
        raw_p = str(preset_mode or "").strip().lower()
        domain_data = self._get_domain_data()
        reset_trv_dispatch_state(domain_data)
        overrides = domain_data.setdefault("overrides", {})
        apply_fn = domain_data.get("async_apply_schedule")

        if raw_p in ("", "none"):
            if CLIMATE_MANUAL_OVERRIDE_ID in overrides:
                overrides.pop(CLIMATE_MANUAL_OVERRIDE_ID, None)
                invalidate_eval_cache(domain_data)
                await self._async_persist_storage({"overrides": overrides})
            await self._async_dispatch_trv_and_refresh(
                apply_fn if (self.hvac_mode == HVACMode.AUTO and callable(apply_fn)) else None
            )
            return

        resolved = resolve_preset_key(raw_p, self.config_entry, hass=self.hass)
        if resolved not in self.preset_modes:
            _LOGGER.warning("Unbekanntes Preset '%s' für %s", preset_mode, self.entity_id)
            return

        was_not_auto = self.hvac_mode != HVACMode.AUTO
        if was_not_auto:
            domain_data["_last_active_climate_mode"] = "auto"
            self._apply_room_mode_state("auto", True)

        primary_state = self._compute_room_snapshot().get("primary_state")
        base_preset, _ = self._peek_base_schedule_state(primary_state)
        if base_preset != "none" and resolved == base_preset:
            removed = overrides.pop(CLIMATE_MANUAL_OVERRIDE_ID, None) is not None
            if removed or was_not_auto:
                invalidate_eval_cache(domain_data)
                patch: dict[str, Any] = {"overrides": overrides} if removed else {}
                if was_not_auto:
                    patch["automation_enabled"] = True
                    patch["climate_mode"] = "auto"
                await self._async_persist_storage(patch)
            if removed:
                _LOGGER.info(
                    "Climate-Override [%s] gelöscht: aktuelles Zeitplan-Preset '%s' wieder angewählt",
                    self.entity_id,
                    resolved,
                )
            await self._async_dispatch_trv_and_refresh(apply_fn if callable(apply_fn) else None)
            return

        now_dt = dt_util.now()
        end_dt = get_next_regular_slot_start(self.config_entry, now_dt, hass=self.hass)
        overrides[CLIMATE_MANUAL_OVERRIDE_ID] = {
            "start": now_dt.isoformat(),
            "end": end_dt.isoformat(),
            "preset": resolved,
            "created_at": now_dt.isoformat(),
        }
        _LOGGER.info(
            "Climate-Preset-Override [%s]: Preset '%s' bis %s (nächster Zeitplan-Wechsel)",
            self.entity_id,
            resolved,
            end_dt.isoformat(),
        )
        invalidate_eval_cache(domain_data)
        await self._async_persist_storage(
            {
                "automation_enabled": True,
                "climate_mode": "auto",
                "overrides": overrides,
            }
        )
        await self._async_dispatch_trv_and_refresh(apply_fn if callable(apply_fn) else None)
