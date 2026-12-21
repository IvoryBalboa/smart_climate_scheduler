"""Konstanten für den Smart Climate Scheduler (Version 4.0.4)."""
from __future__ import annotations

DOMAIN = "smart_climate_scheduler"
VERSION = "4.1.0"

CONF_CLIMATE_ENTITY = "climate_entity"
CONF_CLIMATE_ENTITIES = "climate_entities"
CONF_CUSTOM_PRESETS = "custom_presets"
CONF_ROOM_TEMP_SENSOR = "room_temp_sensor"
CONF_WINDOW_SENSORS = "window_sensors"
CONF_WINDOW_OPEN_DELAY_MINUTES = "window_open_delay_minutes"
CONF_WINDOW_CLOSE_DELAY_MINUTES = "window_close_delay_minutes"
CONF_WINDOW_PAUSE_ENABLED = "window_pause_enabled"
CONF_ZONE_HOME_ENTITY = "zone_home_entity"
CONF_ZONE_AWAY_NEAR_ENTITY = "zone_away_near_entity"
CONF_NEAR_DISTANCE = "near_distance"
CONF_DEFAULT_PRESET = "default_preset"
CONF_MAX_MINUTES_PREHEAT = "max_minutes_preheat"
CONF_MAX_MINUTES_COOLDOWN = "max_minutes_cooldown"
CONF_PREHEAT_ENABLED = "preheat_enabled"
CONF_COOLDOWN_ENABLED = "cooldown_enabled"
CONF_ENABLE_SELF_LEARNING = "enable_self_learning"

# Außentemperatur-Quellen, Brenner-Sensor & Standard-Raten
CONF_OUTSIDE_TEMP_SENSOR = "outside_temp_sensor"
CONF_OUTSIDE_WEATHER_ENTITY = "outside_weather_entity"
CONF_HEATING_ACTIVE_SENSOR = "heating_active_sensor"
CONF_FALLBACK_HEATING_RATE = "fallback_heating_rate"
CONF_FALLBACK_COOLING_RATE = "fallback_cooling_rate"
CONF_FALLBACK_TOLERANCE = "fallback_tolerance"
CONF_OPPORTUNISTIC_HEATING = "opportunistic_heating"
CONF_IDLE_CORRECTION_BOOST = "idle_correction_boost"
CONF_LEGACY_KICKSTART_BOOST = "kickstart_boost"
CONF_USE_WEATHER_FORECAST_FOR_PREHEAT = "use_weather_forecast_for_preheat"
CONF_PREHEAT_IGNORES_AWAY = "preheat_ignores_away"
CONF_AWAY_PRESET = "away_preset"
CONF_AWAY_NEAR_PRESET = "away_near_preset"
CONF_ANOMALY_DETECTION_ENABLED = "anomaly_detection_enabled"
CONF_ANOMALY_NO_HEAT_MINUTES = "anomaly_no_heat_minutes"
CONF_ENABLE_DEBUG_SENSOR = "enable_debug_sensor"
CONF_ROOM_TEMP_EMA_MINUTES = "room_temp_ema_minutes"
CONF_SYNC_EXTERNAL_TEMP_TO_TRV = "sync_external_temp_to_trv"
CONF_EXTERNAL_TEMP_NUMBER_ENTITIES = "external_temp_number_entities"

CLIMATE_MANUAL_OVERRIDE_ID = "climate_manual"
DEFAULT_ROOM_TEMP_EMA_MINUTES = 0
MAX_ROOM_TEMP_EMA_MINUTES = 60
DEFAULT_SYNC_EXTERNAL_TEMP_TO_TRV = False
TRV_EXTERNAL_TEMP_HEARTBEAT_SECONDS = 45 * 60
TRV_EXTERNAL_TEMP_MIN_VALUE = 0.0
TRV_EXTERNAL_TEMP_MAX_VALUE = 45.0
EXT_TEMP_TARGETS_CACHE_SECONDS = 60.0
WEATHER_FORECAST_CACHE_SECONDS = 900.0
STORAGE_DELAY_SAVE_SECONDS = 15.0

DEFAULT_WINDOW_OPEN_DELAY_MINUTES = 1
DEFAULT_WINDOW_CLOSE_DELAY_MINUTES = 2
DEFAULT_WINDOW_PAUSE_ENABLED = True
MIN_TARGET_TEMP = 5.0
MAX_TARGET_TEMP = 30.0
DEFAULT_CUSTOM_PRESETS = [
    {"id": "comfort", "name": "Komfort", "temperature": 21.0, "color": "#f59e0b"},
    {"id": "home", "name": "Zuhause", "temperature": 20.5, "color": "#0ea5e9"},
    {"id": "eco", "name": "Eco", "temperature": 18.0, "color": "#10b981"},
    {"id": "sleep", "name": "Schlafen", "temperature": 17.0, "color": "#6366f1"},
    {"id": "boost", "name": "Boost", "temperature": 23.0, "color": "#ef4444"},
    {"id": "away", "name": "Abwesend", "temperature": 15.5, "color": "#64748b"},
]
CUSTOM_PRESET_COLOR_MAP = {
    "amber": "#f59e0b",
    "emerald": "#10b981",
    "indigo": "#6366f1",
    "red": "#ef4444",
    "sky": "#0ea5e9",
    "pink": "#ec4899",
    "violet": "#8b5cf6",
    "slate": "#64748b",
}
CUSTOM_PRESET_COLOR_OPTIONS = list(CUSTOM_PRESET_COLOR_MAP.keys())
CUSTOM_PRESET_HEX_TO_KEY = {v: k for k, v in CUSTOM_PRESET_COLOR_MAP.items()}
CUSTOM_PRESET_PALETTE = list(CUSTOM_PRESET_COLOR_MAP.values())

DEFAULT_FALLBACK_PRESET = "eco"
DEFAULT_AWAY_PRESET = "away"
DEFAULT_AWAY_NEAR_PRESET = "eco"
DEFAULT_MAX_MINUTES_PREHEAT = 240
DEFAULT_MAX_MINUTES_COOLDOWN = 120
DEFAULT_NEAR_DISTANCE = 0.5
DEFAULT_PREHEAT_ENABLED = True
DEFAULT_COOLDOWN_ENABLED = True
DEFAULT_ENABLE_SELF_LEARNING = True
DEFAULT_FALLBACK_TOLERANCE = 0.3
DEFAULT_OPPORTUNISTIC_HEATING = False
DEFAULT_IDLE_CORRECTION_BOOST = 0.0
IDLE_CORRECTION_STEP_INCREMENT = 0.1
IDLE_CORRECTION_MAX_BOOST = 3.0
IDLE_CORRECTION_ESCALATION_SECONDS = 60
IDLE_CORRECTION_HOLD_OBSERVE_SECONDS = 60
IDLE_CORRECTION_SETTLE_SECONDS = 60
IDLE_CORRECTION_DOWNWARD_PROBE_CYCLES = 3
TRV_SAME_COMMAND_COOLDOWN_SECONDS = 60
TRV_BACKOFF_SCHEDULE_SECONDS = (60, 120, 300, 600)
TRV_MAX_CONSECUTIVE_FAILURES = 4
TRV_HALF_OPEN_RETRY_SECONDS = 30 * 60
TRV_SERVICE_CALL_TIMEOUT_SECONDS = 60.0
EVENT_COALESCING_SECONDS = 2.0
EVENT_COALESCING_MAX_WAIT_SECONDS = 6.0
DEFAULT_USE_WEATHER_FORECAST_FOR_PREHEAT = False
DEFAULT_PREHEAT_IGNORES_AWAY = True
DEFAULT_ANOMALY_DETECTION_ENABLED = True
DEFAULT_ANOMALY_NO_HEAT_MINUTES = 45
DEFAULT_ENABLE_DEBUG_SENSOR = False

ANOMALY_MIN_TEMP_RISE = 0.05
ANOMALY_UNAVAILABLE_MINUTES = 5
ANOMALY_FROZEN_DEMAND_MINUTES = 180
ANOMALY_FROZEN_IDLE_MINUTES = 360
BURNER_SHORT_CYCLE_MINUTES = 5.0

# Standard-Defaults für Aufheizrate und Verlustrate in K/h (°C/h)
DEFAULT_FALLBACK_HEATING_RATE = 1.0
DEFAULT_FALLBACK_COOLING_RATE = 0.2

# Karenzzeit nach dem Start von Home Assistant, in der verzögerte Integrationen (z. B. Zigbee-, Matter- oder Z-Wave-Thermostate)
# noch initialisieren dürfen, ohne Unverfügbarkeits-Warnungen auszulösen
STARTUP_GRACE_SECONDS = 90

DAYS = [
    "monday",
    "tuesday",
    "wednesday",
    "thursday",
    "friday",
    "saturday",
    "sunday",
]

EVENT_SCHEDULER_EVENT = f"{DOMAIN}_event"

DEVICE_TRIGGER_TYPES: tuple[str, ...] = (
    "preheat_started",
    "preheat_ended",
    "cooldown_started",
    "cooldown_ended",
    "override_started",
    "override_ended",
    "preset_changed",
    "window_pause_started",
    "window_pause_ended",
    "anomaly_detected",
    "anomaly_cleared",
    "profile_changed",
)

