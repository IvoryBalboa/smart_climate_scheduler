"""Config Flow and Options Flow for Smart Climate Scheduler."""
from __future__ import annotations

import copy
from typing import Any
import voluptuous as vol

from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers.selector import (
    BooleanSelector,
    EntitySelector,
    EntitySelectorConfig,
    NumberSelector,
    NumberSelectorConfig,
    NumberSelectorMode,
    SelectSelector,
    SelectSelectorConfig,
    TimeSelector,
    TextSelector,
    TextSelectorConfig,
)

from .actions import _format_preset, get_localized_ui_text
from .const import (
    CONF_CLIMATE_ENTITIES,
    CONF_CLIMATE_ENTITY,
    CONF_COOLDOWN_ENABLED,
    CONF_CUSTOM_PRESETS,
    CONF_DEFAULT_PRESET,
    CONF_MAX_MINUTES_COOLDOWN,
    CONF_MAX_MINUTES_PREHEAT,
    CONF_NEAR_DISTANCE,
    CONF_PREHEAT_ENABLED,
    CONF_ROOM_TEMP_SENSOR,
    CONF_WINDOW_CLOSE_DELAY_MINUTES,
    CONF_WINDOW_OPEN_DELAY_MINUTES,
    CONF_WINDOW_PAUSE_ENABLED,
    CONF_WINDOW_SENSORS,
    CONF_ZONE_AWAY_NEAR_ENTITY,
    CONF_ZONE_HOME_ENTITY,
    CONF_ENABLE_SELF_LEARNING,
    CONF_OUTSIDE_TEMP_SENSOR,
    CONF_OUTSIDE_WEATHER_ENTITY,
    CONF_HEATING_ACTIVE_SENSOR,
    CONF_FALLBACK_HEATING_RATE,
    CONF_FALLBACK_COOLING_RATE,
    CONF_FALLBACK_TOLERANCE,
    CONF_OPPORTUNISTIC_HEATING,
    CONF_IDLE_CORRECTION_BOOST,
    CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
    CONF_PREHEAT_IGNORES_AWAY,
    CONF_AWAY_PRESET,
    CONF_AWAY_NEAR_PRESET,
    CONF_ANOMALY_DETECTION_ENABLED,
    CONF_ANOMALY_NO_HEAT_MINUTES,
    CONF_ENABLE_DEBUG_SENSOR,
    CONF_ROOM_TEMP_EMA_MINUTES,
    CONF_SYNC_EXTERNAL_TEMP_TO_TRV,
    CONF_EXTERNAL_TEMP_NUMBER_ENTITIES,
    CUSTOM_PRESET_COLOR_OPTIONS,
    CUSTOM_PRESET_HEX_TO_KEY,
    CUSTOM_PRESET_PALETTE,
    DAYS,
    DEFAULT_COOLDOWN_ENABLED,
    DEFAULT_CUSTOM_PRESETS,
    DEFAULT_ENABLE_DEBUG_SENSOR,
    DEFAULT_FALLBACK_PRESET,
    DEFAULT_AWAY_PRESET,
    DEFAULT_AWAY_NEAR_PRESET,
    DEFAULT_ANOMALY_DETECTION_ENABLED,
    DEFAULT_ANOMALY_NO_HEAT_MINUTES,
    DEFAULT_MAX_MINUTES_PREHEAT,
    DEFAULT_MAX_MINUTES_COOLDOWN,
    DEFAULT_NEAR_DISTANCE,
    DEFAULT_PREHEAT_ENABLED,
    DEFAULT_ENABLE_SELF_LEARNING,
    DEFAULT_FALLBACK_HEATING_RATE,
    DEFAULT_FALLBACK_COOLING_RATE,
    DEFAULT_FALLBACK_TOLERANCE,
    DEFAULT_OPPORTUNISTIC_HEATING,
    DEFAULT_IDLE_CORRECTION_BOOST,
    DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
    DEFAULT_PREHEAT_IGNORES_AWAY,
    DEFAULT_ROOM_TEMP_EMA_MINUTES,
    DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV,
    DEFAULT_WINDOW_CLOSE_DELAY_MINUTES,
    DEFAULT_WINDOW_OPEN_DELAY_MINUTES,
    DEFAULT_WINDOW_PAUSE_ENABLED,
    DOMAIN,
    MAX_ROOM_TEMP_EMA_MINUTES,
    MAX_TARGET_TEMP,
    MIN_TARGET_TEMP,
)
from .helpers import (
    get_climate_entities,
    get_custom_presets,
    get_ha_language,
    get_own_climate_entity_ids,
    get_profiles_and_active,
    get_sync_external_temp_config,
    get_window_delays,
    get_window_sensors,
    normalize_custom_presets,
    parse_time,
    safe_float as _safe_float,
    slugify_preset_id,
)

from .options_flow import (
    DEFAULT_PRESETS,
    SmartClimateSchedulerOptionsFlowHandler,
    _clamp_window_delay,
    _format_slot_item_with_flags,
    _get_slot_preset,
    _normalize_entity_list,
    _normalize_schedule,
)


class SmartClimateSchedulerConfigFlow(config_entries.ConfigFlow, domain=DOMAIN):
    """Handles the initial 4-step configuration wizard for the integration."""

    VERSION = 4

    def __init__(self) -> None:
        super().__init__()
        self._config_data: dict[str, Any] = {}

    async def async_step_user(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 1/4: Room name, thermostats, room sensor, burner sensor and default preset."""
        errors: dict[str, str] = {}

        if user_input is not None:
            name = str(user_input.get("name", "")).strip()
            climate_entities = _normalize_entity_list(
                user_input.get(CONF_CLIMATE_ENTITIES) or user_input.get(CONF_CLIMATE_ENTITY)
            )
            own_climate_ids = get_own_climate_entity_ids(
                getattr(self, "hass", None), candidate_name=name
            )
            if not name:
                errors["base"] = "name_required"
            elif not climate_entities:
                errors["base"] = "climate_required"
            elif any(cid.lower() in own_climate_ids for cid in climate_entities):
                errors["base"] = "climate_self_reference"
            else:
                unique_id = name.lower().replace(" ", "_")
                await self.async_set_unique_id(unique_id)
                self._abort_if_unique_id_configured()

                raw_room_sensor = user_input.get(CONF_ROOM_TEMP_SENSOR)
                raw_heating_sensor = user_input.get(CONF_HEATING_ACTIVE_SENSOR)
                raw_ema_mins = user_input.get(CONF_ROOM_TEMP_EMA_MINUTES)
                if raw_ema_mins is None:
                    ema_mins = DEFAULT_ROOM_TEMP_EMA_MINUTES
                else:
                    ema_mins = max(
                        0,
                        min(
                            MAX_ROOM_TEMP_EMA_MINUTES,
                            int(
                                round(
                                    _safe_float(
                                        raw_ema_mins,
                                        DEFAULT_ROOM_TEMP_EMA_MINUTES,
                                        allow_zero_or_negative=True,
                                    )
                                )
                            ),
                        ),
                    )
                self._config_data = {
                    "name": name,
                    CONF_CLIMATE_ENTITIES: climate_entities,
                    CONF_CLIMATE_ENTITY: climate_entities[0],
                    CONF_CUSTOM_PRESETS: normalize_custom_presets(
                        user_input.get(CONF_CUSTOM_PRESETS), fallback_to_default=True
                    ),
                    CONF_ROOM_TEMP_SENSOR: (
                        raw_room_sensor.strip()
                        if isinstance(raw_room_sensor, str) and raw_room_sensor.strip()
                        else None
                    ),
                    CONF_ROOM_TEMP_EMA_MINUTES: ema_mins,
                    CONF_SYNC_EXTERNAL_TEMP_TO_TRV: bool(
                        user_input.get(CONF_SYNC_EXTERNAL_TEMP_TO_TRV, DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV)
                    ),
                    CONF_EXTERNAL_TEMP_NUMBER_ENTITIES: _normalize_entity_list(
                        user_input.get(CONF_EXTERNAL_TEMP_NUMBER_ENTITIES)
                    ),
                    CONF_HEATING_ACTIVE_SENSOR: (
                        raw_heating_sensor.strip()
                        if isinstance(raw_heating_sensor, str) and raw_heating_sensor.strip()
                        else None
                    ),
                    CONF_DEFAULT_PRESET: user_input.get(CONF_DEFAULT_PRESET, DEFAULT_FALLBACK_PRESET),
                }
                return await self.async_step_windows()

        own_climate_exclude = sorted(get_own_climate_entity_ids(getattr(self, "hass", None)))
        climate_selector_cfg = (
            EntitySelectorConfig(domain="climate", multiple=True, exclude_entities=own_climate_exclude)
            if own_climate_exclude
            else EntitySelectorConfig(domain="climate", multiple=True)
        )
        schema = vol.Schema(
            {
                vol.Required("name"): TextSelector(TextSelectorConfig()),
                vol.Required(CONF_CLIMATE_ENTITIES): EntitySelector(climate_selector_cfg),
                vol.Optional(CONF_ROOM_TEMP_SENSOR): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
                vol.Optional(
                    CONF_ROOM_TEMP_EMA_MINUTES, default=DEFAULT_ROOM_TEMP_EMA_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0,
                        max=MAX_ROOM_TEMP_EMA_MINUTES,
                        step=1,
                        unit_of_measurement="min",
                        mode=NumberSelectorMode.BOX,
                    )
                ),
                vol.Optional(
                    CONF_SYNC_EXTERNAL_TEMP_TO_TRV, default=DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV
                ): BooleanSelector(),
                vol.Optional(CONF_EXTERNAL_TEMP_NUMBER_ENTITIES): EntitySelector(
                    EntitySelectorConfig(domain="number", multiple=True)
                ),
                vol.Optional(CONF_HEATING_ACTIVE_SENSOR): EntitySelector(
                    EntitySelectorConfig(domain=["binary_sensor", "switch", "input_boolean"])
                ),
                vol.Optional(
                    CONF_DEFAULT_PRESET, default=DEFAULT_FALLBACK_PRESET
                ): SelectSelector(
                    SelectSelectorConfig(
                        translation_key="preset",
                        options=DEFAULT_PRESETS,
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="user",
            data_schema=schema,
            errors=errors,
            last_step=False,
        )

    async def async_step_windows(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 2/4: Window/door contacts and pause delays."""
        if user_input is not None:
            self._config_data[CONF_WINDOW_SENSORS] = _normalize_entity_list(
                user_input.get(CONF_WINDOW_SENSORS)
            )
            self._config_data[CONF_WINDOW_PAUSE_ENABLED] = bool(
                user_input.get(CONF_WINDOW_PAUSE_ENABLED, DEFAULT_WINDOW_PAUSE_ENABLED)
            )
            self._config_data[CONF_WINDOW_OPEN_DELAY_MINUTES] = _clamp_window_delay(
                user_input.get(CONF_WINDOW_OPEN_DELAY_MINUTES),
                DEFAULT_WINDOW_OPEN_DELAY_MINUTES,
            )
            self._config_data[CONF_WINDOW_CLOSE_DELAY_MINUTES] = _clamp_window_delay(
                user_input.get(CONF_WINDOW_CLOSE_DELAY_MINUTES),
                DEFAULT_WINDOW_CLOSE_DELAY_MINUTES,
            )
            return await self.async_step_thermal()

        schema = vol.Schema(
            {
                vol.Optional(CONF_WINDOW_SENSORS): EntitySelector(
                    EntitySelectorConfig(
                        domain="binary_sensor",
                        device_class=["window", "door"],
                        multiple=True,
                    )
                ),
                vol.Optional(
                    CONF_WINDOW_PAUSE_ENABLED, default=DEFAULT_WINDOW_PAUSE_ENABLED
                ): BooleanSelector(),
                vol.Optional(
                    CONF_WINDOW_OPEN_DELAY_MINUTES, default=DEFAULT_WINDOW_OPEN_DELAY_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=60, step=1, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_WINDOW_CLOSE_DELAY_MINUTES, default=DEFAULT_WINDOW_CLOSE_DELAY_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=60, step=1, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="windows",
            data_schema=schema,
            last_step=False,
        )

    async def async_step_thermal(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 3/4: Outdoor weather, preheat/cooldown, adaptive learning & control hysteresis."""
        if user_input is not None:
            self._config_data[CONF_OUTSIDE_TEMP_SENSOR] = user_input.get(CONF_OUTSIDE_TEMP_SENSOR)
            self._config_data[CONF_OUTSIDE_WEATHER_ENTITY] = user_input.get(CONF_OUTSIDE_WEATHER_ENTITY)
            self._config_data[CONF_USE_WEATHER_FORECAST_FOR_PREHEAT] = bool(
                user_input.get(
                    CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
                    DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
                )
            )
            self._config_data[CONF_PREHEAT_ENABLED] = bool(
                user_input.get(CONF_PREHEAT_ENABLED, DEFAULT_PREHEAT_ENABLED)
            )
            self._config_data[CONF_MAX_MINUTES_PREHEAT] = max(
                0,
                min(
                    720,
                    int(
                        round(
                            _safe_float(
                                user_input.get(CONF_MAX_MINUTES_PREHEAT),
                                DEFAULT_MAX_MINUTES_PREHEAT,
                                allow_zero_or_negative=True,
                            )
                        )
                    ),
                ),
            )
            self._config_data[CONF_COOLDOWN_ENABLED] = bool(
                user_input.get(CONF_COOLDOWN_ENABLED, DEFAULT_COOLDOWN_ENABLED)
            )
            self._config_data[CONF_MAX_MINUTES_COOLDOWN] = max(
                0,
                min(
                    720,
                    int(
                        round(
                            _safe_float(
                                user_input.get(CONF_MAX_MINUTES_COOLDOWN),
                                DEFAULT_MAX_MINUTES_COOLDOWN,
                                allow_zero_or_negative=True,
                            )
                        )
                    ),
                ),
            )
            self._config_data[CONF_ENABLE_SELF_LEARNING] = bool(
                user_input.get(CONF_ENABLE_SELF_LEARNING, DEFAULT_ENABLE_SELF_LEARNING)
            )
            self._config_data[CONF_FALLBACK_HEATING_RATE] = _safe_float(
                user_input.get(CONF_FALLBACK_HEATING_RATE), DEFAULT_FALLBACK_HEATING_RATE
            )
            self._config_data[CONF_FALLBACK_COOLING_RATE] = _safe_float(
                user_input.get(CONF_FALLBACK_COOLING_RATE), DEFAULT_FALLBACK_COOLING_RATE
            )
            self._config_data[CONF_FALLBACK_TOLERANCE] = max(
                0.0,
                _safe_float(
                    user_input.get(CONF_FALLBACK_TOLERANCE),
                    DEFAULT_FALLBACK_TOLERANCE,
                    allow_zero_or_negative=True,
                ),
            )
            self._config_data[CONF_OPPORTUNISTIC_HEATING] = bool(
                user_input.get(CONF_OPPORTUNISTIC_HEATING, DEFAULT_OPPORTUNISTIC_HEATING)
            )
            self._config_data[CONF_IDLE_CORRECTION_BOOST] = round(
                max(
                    0.0,
                    min(
                        3.0,
                        _safe_float(
                            user_input.get(CONF_IDLE_CORRECTION_BOOST),
                            DEFAULT_IDLE_CORRECTION_BOOST,
                            allow_zero_or_negative=True,
                        ),
                    ),
                ),
                1,
            )
            return await self.async_step_presence()

        schema = vol.Schema(
            {
                vol.Optional(CONF_OUTSIDE_TEMP_SENSOR): EntitySelector(
                    EntitySelectorConfig(domain="sensor", device_class="temperature")
                ),
                vol.Optional(CONF_OUTSIDE_WEATHER_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="weather")
                ),
                vol.Optional(
                    CONF_USE_WEATHER_FORECAST_FOR_PREHEAT,
                    default=DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT,
                ): BooleanSelector(),
                vol.Optional(CONF_PREHEAT_ENABLED, default=DEFAULT_PREHEAT_ENABLED): BooleanSelector(),
                vol.Optional(
                    CONF_MAX_MINUTES_PREHEAT, default=DEFAULT_MAX_MINUTES_PREHEAT
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=720, step=5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(CONF_COOLDOWN_ENABLED, default=DEFAULT_COOLDOWN_ENABLED): BooleanSelector(),
                vol.Optional(
                    CONF_MAX_MINUTES_COOLDOWN, default=DEFAULT_MAX_MINUTES_COOLDOWN
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=720, step=5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_ENABLE_SELF_LEARNING, default=DEFAULT_ENABLE_SELF_LEARNING
                ): BooleanSelector(),
                vol.Optional(
                    CONF_FALLBACK_HEATING_RATE, default=DEFAULT_FALLBACK_HEATING_RATE
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.05, max=5.0, step=0.05, unit_of_measurement="K/h", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_FALLBACK_COOLING_RATE, default=DEFAULT_FALLBACK_COOLING_RATE
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.01, max=3.0, step=0.01, unit_of_measurement="K/h", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_FALLBACK_TOLERANCE, default=DEFAULT_FALLBACK_TOLERANCE
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=2.0, step=0.05, unit_of_measurement="K", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_OPPORTUNISTIC_HEATING, default=DEFAULT_OPPORTUNISTIC_HEATING
                ): BooleanSelector(),
                vol.Optional(
                    CONF_IDLE_CORRECTION_BOOST, default=DEFAULT_IDLE_CORRECTION_BOOST
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=3.0, step=0.1, unit_of_measurement="K", mode=NumberSelectorMode.BOX
                    )
                ),
            }
        )

        return self.async_show_form(
            step_id="thermal",
            data_schema=schema,
            last_step=False,
        )

    async def async_step_presence(
        self, user_input: dict[str, Any] | None = None
    ) -> config_entries.ConfigFlowResult:
        """Step 4/4: Presence zones, away presets & anomaly guard."""
        if user_input is not None:
            self._config_data[CONF_ZONE_HOME_ENTITY] = user_input.get(
                CONF_ZONE_HOME_ENTITY, "zone.home"
            )
            self._config_data[CONF_ZONE_AWAY_NEAR_ENTITY] = user_input.get(CONF_ZONE_AWAY_NEAR_ENTITY)
            self._config_data[CONF_NEAR_DISTANCE] = max(
                0.0,
                _safe_float(
                    user_input.get(CONF_NEAR_DISTANCE),
                    DEFAULT_NEAR_DISTANCE,
                    allow_zero_or_negative=True,
                ),
            )
            self._config_data[CONF_AWAY_NEAR_PRESET] = user_input.get(
                CONF_AWAY_NEAR_PRESET, DEFAULT_AWAY_NEAR_PRESET
            )
            self._config_data[CONF_AWAY_PRESET] = user_input.get(
                CONF_AWAY_PRESET, DEFAULT_AWAY_PRESET
            )
            self._config_data[CONF_PREHEAT_IGNORES_AWAY] = bool(
                user_input.get(CONF_PREHEAT_IGNORES_AWAY, DEFAULT_PREHEAT_IGNORES_AWAY)
            )
            self._config_data[CONF_ANOMALY_DETECTION_ENABLED] = bool(
                user_input.get(CONF_ANOMALY_DETECTION_ENABLED, DEFAULT_ANOMALY_DETECTION_ENABLED)
            )
            self._config_data[CONF_ANOMALY_NO_HEAT_MINUTES] = max(
                0,
                min(
                    240,
                    int(
                        round(
                            _safe_float(
                                user_input.get(CONF_ANOMALY_NO_HEAT_MINUTES),
                                DEFAULT_ANOMALY_NO_HEAT_MINUTES,
                                allow_zero_or_negative=True,
                            )
                        )
                    ),
                ),
            )
            self._config_data[CONF_ENABLE_DEBUG_SENSOR] = bool(
                user_input.get(CONF_ENABLE_DEBUG_SENSOR, DEFAULT_ENABLE_DEBUG_SENSOR)
            )

            default_schedule = {day: [] for day in DAYS}
            return self.async_create_entry(
                title=self._config_data.get("name", "Room"),
                data=dict(self._config_data),
                options={"schedule": default_schedule},
            )

        schema = vol.Schema(
            {
                vol.Optional(CONF_ZONE_HOME_ENTITY, default="zone.home"): EntitySelector(
                    EntitySelectorConfig(domain="zone")
                ),
                vol.Optional(CONF_ZONE_AWAY_NEAR_ENTITY): EntitySelector(
                    EntitySelectorConfig(domain="zone")
                ),
                vol.Optional(
                    CONF_NEAR_DISTANCE, default=DEFAULT_NEAR_DISTANCE
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0.0, max=5.0, step=0.05, unit_of_measurement="km", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_AWAY_NEAR_PRESET, default=DEFAULT_AWAY_NEAR_PRESET
                ): SelectSelector(
                    SelectSelectorConfig(
                        translation_key="preset",
                        options=DEFAULT_PRESETS,
                    )
                ),
                vol.Optional(
                    CONF_AWAY_PRESET, default=DEFAULT_AWAY_PRESET
                ): SelectSelector(
                    SelectSelectorConfig(
                        translation_key="preset",
                        options=DEFAULT_PRESETS,
                    )
                ),
                vol.Optional(
                    CONF_PREHEAT_IGNORES_AWAY, default=DEFAULT_PREHEAT_IGNORES_AWAY
                ): BooleanSelector(),
                vol.Optional(
                    CONF_ANOMALY_DETECTION_ENABLED, default=DEFAULT_ANOMALY_DETECTION_ENABLED
                ): BooleanSelector(),
                vol.Optional(
                    CONF_ANOMALY_NO_HEAT_MINUTES, default=DEFAULT_ANOMALY_NO_HEAT_MINUTES
                ): NumberSelector(
                    NumberSelectorConfig(
                        min=0, max=240, step=5, unit_of_measurement="min", mode=NumberSelectorMode.BOX
                    )
                ),
                vol.Optional(
                    CONF_ENABLE_DEBUG_SENSOR, default=DEFAULT_ENABLE_DEBUG_SENSOR
                ): BooleanSelector(),
            }
        )

        return self.async_show_form(
            step_id="presence",
            data_schema=schema,
            last_step=True,
        )

    @staticmethod
    @callback
    def async_get_options_flow(
        config_entry: config_entries.ConfigEntry,
    ) -> config_entries.OptionsFlow:
        """Creates the Options Flow handler."""
        return SmartClimateSchedulerOptionsFlowHandler()


