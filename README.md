# Smart Climate Scheduler (v4.0.6)

**English** | [Deutsch](README_DE.md)

<p align="center">
  <img src="custom_components/smart_climate_scheduler/brand/logo.png" alt="Smart Climate Scheduler logo" width="88" />
</p>

[![GitHub Release](https://img.shields.io/github/v/release/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=amber)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/default)
[![Hassfest Validation](https://img.shields.io/github/actions/workflow/status/IvoryBalboa/smart_climate_scheduler/validate.yml?branch=main&label=Hassfest&style=for-the-badge)](https://github.com/IvoryBalboa/smart_climate_scheduler/actions)
[![GitHub Downloads](https://img.shields.io/github/downloads/IvoryBalboa/smart_climate_scheduler/total?style=for-the-badge&color=success)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![GitHub Stars](https://img.shields.io/github/stars/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=blue)](https://github.com/IvoryBalboa/smart_climate_scheduler/stargazers)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

[![Open your Home Assistant instance and open a repository inside the Home Assistant Community Store.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=IvoryBalboa&repository=smart_climate_scheduler&category=integration)

**Smart Climate Scheduler** is a local, adaptive heating scheduler and thermostat controller for **Home Assistant (2026.11+)**. It controls any `climate.*` thermostat directly — individually or as a synchronized multi-TRV group — with self-learning preheat/cooldown timing, window detection, presence control, burner-aware heating optimization, and built-in Lovelace timeline cards. No wrapper integrations, helper switches, or YAML schedules required.

**Works with:** Zigbee2MQTT, ZHA, Matter, Homematic / HomematicIP, Z-Wave, Shelly TRV, ESPHome, FRITZ!Smart, Tado, and any other Home Assistant `climate` entity.

---

## Why Smart Climate Scheduler?

* **Precision Preheat & Cooldown (Dual Thermal Matrix):** Learns your room's actual heating (`K/h`) and cooling (`K/h`) rates per outdoor-temperature bucket (with ±10% outlier clamping and optional hourly weather forecast). Rooms reach their target temperature right on schedule and coast on residual heat before night setbacks — configurable per individual time slot.
* **Self-Learning Per-Valve Idle Correction:** If a sluggish radiator valve (TRV) fails to open or close on small temperature deltas, Smart Climate Scheduler nudges that physical valve's setpoint step by step (`±0.1 K`), learns individual open, close, and hold offsets, and gently re-tests them downward over time.
* **Opportunistic Heating While the Burner Runs:** When your central boiler/burner is already active and a room sits between `target − tolerance` and `target`, it efficiently joins the heating cycle — reducing unnecessary burner short-cycling.
* **Synchronized Thermostat Groups & Custom Presets:** Link multiple thermostats per room with automatic failover if one goes unavailable. Every room manages its own presets in `0.1 °C` steps with custom colors.
* **GPS Proximity & Away Control:** Separate target presets for approaching/nearby (`zone` or GPS distance across all `person` entities) and fully away — optionally with preheating before you get home.
* **Burner-Aware Anomaly Watchdog & Restart Persistence:** Detects missing heating response only when both the valve and burner are actually active, and safely preserves active heating sessions, window countdowns, and overrides across Home Assistant restarts.
* **Plug-and-Play Lovelace Cards (Non-Admin Friendly):** Built-in single-room and multi-room overview cards featuring an interactive 24h timeline, live thermal preview, 7 languages (`en`, `de`, `es`, `fr`, `it`, `nl`, `pl`), light/dark mode, and automatic `°C`/`°F` conversion. All household members can edit schedules, profiles, and presets without admin rights.

---

## Feature Overview

| Area | How it works |
| :--- | :--- |
| **Room Thermostat (`climate.<room>`)** | 3 operating modes (`auto`, `heat`, `off`). Manual temperature or preset changes in `auto` mode automatically start a temporary override until the next schedule transition. New rooms start safely in `off`. |
| **External Room Sensor & TRV Sync** | Optional external `sensor` (`device_class=temperature`) for internal thermal logic with configurable EMA smoothing; optional continuous calibration sync (`°C`/`°F`) to TRV `number.*` entities including a 45-min heartbeat. |
| **Hysteresis** | Always-on central room hysteresis (`0.3 K` default) without unnecessarily turning physical thermostats completely off. |
| **Windows & Doors** | Monitors `window`/`door` binary sensors and native TRV open-window attributes with separate open (`1 min`) and close (`2 min`) delays and live countdowns. |
| **Schedules & Overrides** | Unlimited profiles and weekday slots (`5`/`15`/`30`-min snap grid), plus multiple parallel overrides with duration or fixed start/end windows. |
| **Startup Safety** | Comprehensive `after_dependencies`, deferred first actuation until Home Assistant has fully started, and a `90 s` boot grace period to prevent false alarms. |

---

## Installation

### Option 1: HACS (Recommended)
Click the button above, or:
1. Open **HACS** → **Integrations**.
2. Search for **Smart Climate Scheduler**.
3. Click **Download**, install it, and restart Home Assistant.

### Option 2: Manual
1. Download `smart_climate_scheduler.zip` from the [GitHub Releases](https://github.com/IvoryBalboa/smart_climate_scheduler/releases).
2. Extract the contents directly into `/config/custom_components/smart_climate_scheduler/` (no extra nested subfolder).
3. Restart Home Assistant.

---

## Setup (4 Guided Steps)

Go to **Settings → Devices & Services → Add Integration → Smart Climate Scheduler** (all options remain editable later under **Configure**):

1. **Room & Devices:** Name, thermostats (`climate.*`), optional room temperature sensor (with EMA smoothing & TRV sync), central burner sensor, default preset.
2. **Windows & Doors:** Optional contact sensors, heating pause on/off, open/close delays (`0–60 min`).
3. **Thermals & Control:** Outdoor sensor/weather entity, preheat/cooldown, adaptive learning, fallback rates, hysteresis, opportunistic heating, idle correction.
4. **Presence & Diagnostics:** Home/near zones, distance threshold (`0.5 km`), away presets, anomaly threshold, optional diagnostics sensor.

---

## Lovelace Cards

Both cards are automatically registered when the integration starts and can be configured visually via **Edit Dashboard → Add Card**:

```yaml
# Single-Room Timeline Card
type: custom:smart-climate-scheduler-card
config_entry: <CONFIG_ENTRY_ID>
snap_minutes: 15              # 5 | 15 | 30
show_override_bar: true
show_thermal_preview: true
compact: false
```

```yaml
# Multi-Room Overview Card
type: custom:smart-climate-scheduler-overview-card
rooms: []                     # empty = all rooms
room_order: []
room_names: {}                # optional: { "<entry_id>": "Living Room" }
show_mini_timeline: true
show_thermal_preview: true
show_override_bar: true
show_bulk_actions: true
default_filter: all           # all | auto_on | heating | override | anomaly
default_sort: name            # name | phase | delta | custom
```

---

## Entities per Room

Only `climate.<room>` is required; optional sensors and switches can be disabled as needed.

| Entity (EN / DE Suffix) | Type | Purpose | Default |
| :--- | :--- | :--- | :--- |
| `climate.<room>` | Climate | Room control (`auto` / `heat` / `off`), presets, overrides | Required |
| `sensor.<room>_schedule` (`_zeitplan`) | Sensor | Active preset with `profile`, `active_slot`, `next_slot` | Enabled |
| `select.<room>_schedule_profile` (`_zeitplan_profil`) | Select | Switch active schedule profile | Enabled |
| `sensor.<room>_next_action` (`_naechste_aktion`) | Sensor | Next scheduled action including `time` | Enabled |
| `sensor.<room>_heating_rate` (`_aufheizrate`) | Sensor | Live heating rate, matrix (`averages`) & average | Learning on |
| `sensor.<room>_cooling_rate` (`_abkuehlrate`) | Sensor | Live cooling rate, matrix (`averages`) & average | Learning on |
| `binary_sensor.<room>_preheat` (`_vorheizen`) | Binary Sensor | `on` during preheating (`start_time`, `duration_minutes`) | Preheat on |
| `binary_sensor.<room>_cooldown` (`_abkuehlen`) | Binary Sensor | `on` during cooldown (`start_time`, `duration_minutes`) | Cooldown on |
| `binary_sensor.<room>_anomaly` (`_anomalie`) | Binary Sensor | Problem sensor (`thermostat_unavailable`, `no_heating_response`, `sensor_frozen`) | Enabled |
| `sensor.<room>_diagnostics` (`_diagnose`) | Sensor | Internal thermal, zone, and idle-correction state | Disabled |
| `switch.<room>_self_learning` (`_adaptives_lernen`) | Switch | Adaptive learning on/off | Enabled |
| `switch.<room>_preheat` (`_vorheizen`) | Switch | Preheating on/off | Enabled |
| `switch.<room>_cooldown` (`_auskuehlen`) | Switch | Early cooldown on/off | Enabled |
| `switch.<room>_opportunistic_heating` (`_opportunistisches_mitheizen`) | Switch | Opportunistic heating when burner is active | Enabled |
| `switch.<room>_weather_forecast_preheat` (`_wettervorhersage_vorheizen`) | Switch | Hourly weather forecast for preheating | Enabled |
| `switch.<room>_preheat_ignores_away` (`_vorheizen_bei_abwesenheit`) | Switch | Allow preheating while away | Enabled |

---

## Actions (Services)

All actions target a room via `device_id` (or `area_id` / `entry_id`):

| Action (`smart_climate_scheduler.*`) | Parameters | Effect |
| :--- | :--- | :--- |
| `set_override` | `preset` / `temperature`, `duration` or `start`/`end`, `override_id` | Activate a temporary override |
| `remove_override` | optional `override_id` | Remove a specific override or all overrides for the room |
| `set_schedule_profile` | `profile` | Switch active schedule profile |
| `set_manual_heating_rate` | `rate` (`0.001–5.0`) | Set overall average heating rate |
| `set_matrix_heating_rate` | `temperature` (e.g. `"-5"`, `"default"`), `rate` | Set heating-matrix bucket |
| `delete_matrix_heating_rate` | `temperature` | Delete heating-matrix bucket |
| `set_matrix_cooling_rate` | `temperature`, `rate` (`0.001–2.0`) | Set cooling-matrix bucket |
| `delete_matrix_cooling_rate` | `temperature` | Delete cooling-matrix bucket |
| `reset_heating_rates` | – | Reset learned heating rates |
| `reset_idle_correction_learning` | – | Reset learned per-valve idle correction offsets |

Example:
```yaml
action: smart_climate_scheduler.set_override
data:
  device_id: <ROOM_DEVICE_ID>
  override_id: guests
  preset: boost
  duration:
    hours: 2
```

---

## FAQ

* **Do I need Better Thermostat or helper entities?**
  No. Smart Climate Scheduler controls your thermostats directly via standard `climate.set_temperature` and `climate.set_hvac_mode` calls.
* **Does it work with Fahrenheit (`°F`)?**
  Yes. Room sensors, TRVs, weather forecasts, TRV sync, anomaly detection, and both Lovelace cards automatically convert between your Home Assistant display unit and internal `°C` calculations.
* **Can non-admin household members change schedules?**
  Yes. Schedules, profiles, and custom presets are stored in the integration's dedicated `Store` rather than the `ConfigEntry`, so anyone in your household can edit them right from the dashboard.
* **Which languages are supported?**
  English, German, Spanish, French, Italian, Dutch, and Polish.

---

## Support & Contributing

* Found a bug or have an idea? Open an [Issue](https://github.com/IvoryBalboa/smart_climate_scheduler/issues) (bug & feature templates are included).
* If Smart Climate Scheduler helps save energy in your home, consider leaving a **star** on GitHub — it helps other Home Assistant users discover the project!

---

## License

MIT License — see [LICENSE](LICENSE). Built by **@IvoryBalboa**.
