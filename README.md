# Smart Climate Scheduler (v4.0.6)

[![GitHub Release](https://img.shields.io/github/v/release/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=amber)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![Hassfest Validation](https://img.shields.io/github/actions/workflow/status/IvoryBalboa/smart_climate_scheduler/validate.yml?branch=main&label=Hassfest&style=for-the-badge)](https://github.com/IvoryBalboa/smart_climate_scheduler/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

**Smart Climate Scheduler** ist eine lokale, adaptive Heizungssteuerung für Home Assistant (kompatibel mit **2026.11+**). Sie steuert beliebige `climate.*`-Thermostate direkt – einzeln oder als synchronisierte Gruppe – ohne Wrapper-Integrationen, Hilfsschalter oder YAML-Zeitpläne.

**Unterstützte Geräte:** Zigbee2MQTT, ZHA, Matter, Homematic / HomematicIP, Z-Wave, Shelly TRV, ESPHome, FRITZ!Smart, Tado und alle weiteren Home-Assistant-`climate`-Entitäten.

---

## Funktionsweise im Überblick

| Bereich | Kernfunktion |
| :--- | :--- |
| **Raumthermostat (`climate.<raum>`)** | 3 Betriebsmodi (`auto`, `heat`, `off`), manuelle Änderungen im Auto-Modus erzeugen automatisch einen temporären Override bis zum nächsten Slot-Wechsel. Neue Räume starten sicher im Modus `off`. |
| **Thermostat-Gruppen & Presets** | Regelt beliebig viele `climate.*`-Geräte synchron; freie Raum-Presets in `0,1 °C`-Schritten (`5,0–30,0 °C`) mit eigener Farbe. |
| **Raumsensor & TRV-Sync** | Optionaler externer `sensor` (`device_class=temperature`) für interne Thermik; auf Wunsch kontinuierlicher Abgleich (`°C`/`°F`) an TRV-`number.*`-Entitäten inkl. EMA-Glättung & 45-Min-Heartbeat. |
| **Vorheizen & Auskühlen** | Berechnet anhand gelernter Aufheiz- (`0,10–3,0 K/h`) und Abkühlraten (`0,02–1,5 K/h`) den Startzeitpunkt (auf 5 Min gerundet), damit der Raum punktgenau warm ist bzw. Restwärme vor Absenkungen nutzt. |
| **Lernende Dual-Matrix** | Speichert Raten je gerundetem Außentemperatur-Cluster (plus `default`-Fallback) und begrenzt Ausreißer auf maximal **±10 % Änderung pro Lernschritt**. Optionale `weather.*`-Vorhersage und steuerbare EMA-Glättung der Raumtemperatur. |
| **Hysterese & Idle-Korrektur** | Immer aktive Hysterese (`0,3 K` Standard), optionales opportunistisches Mitheizen bei aktivem Brenner sowie selbstlernende Pro-Ventil-Idle-Korrektur (`±0,1 K` alle `60 s` bis `±3,0 K` bei Einstellung `0,0 K`). |
| **Fenster & Türen** | Überwacht Kontakte (`window`/`door`) und TRV-Attribute mit getrennter Öffnungs- (`1 Min`) und Schließverzögerung (`2 Min`) inkl. Neustart-Persistenz und Live-Countdown. |
| **Zeitpläne & Anwesenheit** | Beliebig viele Profile & Wochentags-Slots, pro Slot schaltbares Vorheizen/Auskühlen, parallele Overrides sowie Zonen-/GPS-Erkennung für Nahbereich und Abwesenheit. |
| **Anomalie-Wächter & Boot-Schutz** | Erkennt offline TRVs (`5 Min`), fehlende Erwärmung (`45 Min` bei aktivem Ventil/Brenner) und eingefrorene Sensoren (`180`/`360 Min`) nach `90 s` Start-Karenzzeit. |
| **Lovelace-Karten (7 Sprachen)** | Automatisch registrierte Einzelraum- und Multi-Raum-Übersichtskarte (`de`, `en`, `fr`, `es`, `it`, `nl`, `pl`, Dark/Light Mode, `°C`/`°F`, editierbar ohne Admin-Rechte). |

---

## Installation

### Über HACS (Empfohlen)
1. **HACS** → **Integrationen** öffnen und **Smart Climate Scheduler** suchen.
2. **Herunterladen**, installieren und Home Assistant neu starten.

### Manuell
1. `smart_climate_scheduler.zip` aus den GitHub Releases laden.
2. Inhalt direkt nach `/config/custom_components/smart_climate_scheduler/` entpacken (ohne zusätzlichen Unterordner).
3. Home Assistant neu starten.

---

## Einrichtung (4 Schritte)

Unter **Einstellungen → Geräte & Dienste → Integration hinzufügen → Smart Climate Scheduler** (jederzeit anpassbar über **Konfigurieren**):

1. **Raum & Geräte:** Name, Thermostate, optionaler Raumsensor (inkl. EMA & TRV-Sync), Brenner-Sensor, Standard-Preset.
2. **Fenster & Türen:** Optionale Kontakte, Heizpause an/aus, Öffnungs-/Schließverzögerung (`0–60 Min`).
3. **Thermik & Regelung:** Außensensor/Wetter, Vorheizen/Auskühlen, Lernmodus, Fallback-Raten, Hysterese, Mitheizen, Idle-Korrektur.
4. **Anwesenheit & Diagnose:** Home-/Nahzone, Distanzschwelle (`0,5 km`), Abwesenheits-Presets, Anomalie-Schwelle, Diagnose-Sensor.

---

## Lovelace-Karten konfigurieren

Beide Karten sind unter **Dashboard bearbeiten → Karte hinzufügen** per visuellem Editor konfigurierbar:

```yaml
# Einzelraum-Karte
type: custom:smart-climate-scheduler-card
config_entry: <CONFIG_ENTRY_ID>
snap_minutes: 15              # 5 | 15 | 30
show_override_bar: true
show_thermal_preview: true
compact: false
```

```yaml
# Multi-Raum-Übersichtskarte
type: custom:smart-climate-scheduler-overview-card
rooms: []                     # leer = alle Räume
room_order: []
room_names: {}                # optional: { "<entry_id>": "Mein Raum" }
show_mini_timeline: true
show_thermal_preview: true
show_override_bar: true
show_bulk_actions: true
default_filter: all           # all | auto_on | heating | override | anomaly
default_sort: name            # name | phase | delta | custom
```

---

## Entitäten je Raum

Nur `climate.<raum>` ist zwingend erforderlich; optionale Sensoren/Schalter können deaktiviert werden.

| Entität (DE / EN Suffix) | Typ | Aufgabe | Standard |
| :--- | :--- | :--- | :--- |
| `climate.<raum>` | Climate | Raumsteuerung (`auto` / `heat` / `off`), Presets, Overrides | Pflicht |
| `sensor.<raum>_zeitplan` (`_schedule`) | Sensor | Aktives Preset inkl. `profile`, `active_slot`, `next_slot` | Aktiv |
| `select.<raum>_zeitplan_profil` (`_schedule_profile`) | Select | Zeitplan-Profil umschalten | Aktiv |
| `sensor.<raum>_naechste_aktion` (`_next_action`) | Sensor | Nächste geplante Aktion inkl. `time` | Aktiv |
| `sensor.<raum>_aufheizrate` (`_heating_rate`) | Sensor | Live-Aufheizrate, Matrix (`averages`) & Schnitt | Bei Lernen = An |
| `sensor.<raum>_abkuehlrate` (`_cooling_rate`) | Sensor | Live-Abkühlrate, Matrix (`averages`) & Schnitt | Bei Lernen = An |
| `binary_sensor.<raum>_vorheizen` (`_preheat`) | Binary Sensor | `on` während Vorheizen (`start_time`, `duration_minutes`) | Bei Vorheizen = An |
| `binary_sensor.<raum>_abkuehlen` (`_cooldown`) | Binary Sensor | `on` während Auskühlen (`start_time`, `duration_minutes`) | Bei Abkühlen = An |
| `binary_sensor.<raum>_anomalie` (`_anomaly`) | Binary Sensor | Problem-Sensor (`thermostat_unavailable`, `no_heating_response`, `sensor_frozen`) | Aktiv |
| `sensor.<raum>_diagnose` (`_diagnostics`) | Sensor | Interner Thermik-, Zonen- & Idle-Korrektur-Status | Aus |
| `switch.<raum>_adaptives_lernen` (`_self_learning`) | Switch | Adaptives Lernen ein/aus | Aktiv |
| `switch.<raum>_vorheizen` (`_preheat`) | Switch | Vorheizen ein/aus | Aktiv |
| `switch.<raum>_auskuehlen` (`_cooldown`) | Switch | Vorzeitiges Auskühlen ein/aus | Aktiv |
| `switch.<raum>_opportunistisches_mitheizen` (`_opportunistic_heating`) | Switch | Mitheizen bei aktivem Brenner ein/aus | Aktiv |
| `switch.<raum>_wettervorhersage_vorheizen` (`_weather_forecast_preheat`) | Switch | Stündliche Wettervorhersage fürs Vorheizen ein/aus | Aktiv |
| `switch.<raum>_vorheizen_bei_abwesenheit` (`_preheat_ignores_away`) | Switch | Vorheizen bei Abwesenheit erlauben | Aktiv |

---

## Aktionen (Services)

Alle Aktionen adressieren einen Raum über `device_id` (oder `area_id` / `entry_id`):

| Aktion (`smart_climate_scheduler.*`) | Parameter | Wirkung |
| :--- | :--- | :--- |
| `set_override` | `preset` / `temperature`, `duration` oder `start`/`end`, `override_id` | Temporären Override aktivieren |
| `remove_override` | optional `override_id` | Gezielten oder alle Overrides entfernen |
| `set_schedule_profile` | `profile` | Aktives Zeitplan-Profil wechseln |
| `set_manual_heating_rate` | `rate` (`0,001–5,0`) | Gesamtschnitt der Aufheizrate setzen |
| `set_matrix_heating_rate` | `temperature` (z. B. `"-5"`, `"default"`), `rate` | Aufheiz-Matrix-Eintrag setzen |
| `delete_matrix_heating_rate` | `temperature` | Aufheiz-Matrix-Eintrag löschen |
| `set_matrix_cooling_rate` | `temperature`, `rate` (`0,001–2,0`) | Abkühl-Matrix-Eintrag setzen |
| `delete_matrix_cooling_rate` | `temperature` | Abkühl-Matrix-Eintrag löschen |
| `reset_heating_rates` | – | Gelernte Aufheizraten zurücksetzen |
| `reset_idle_correction_learning` | – | Gelernte Pro-Ventil-Idle-Korrektur zurücksetzen |

Beispiel:
```yaml
action: smart_climate_scheduler.set_override
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  override_id: gaeste
  preset: boost
  duration:
    hours: 2
```

---

## Changelog

<!-- CURRENT_CHANGELOG_START -->
Alle Änderungen findest du im [CHANGELOG.md](CHANGELOG.md). Highlights in **v4.0.6** (*±10 %-Ausreißerbegrenzung in der Ratenmatrix & kompaktere Dokumentation*):
* **Strengere Ausreißerbegrenzung (`MAX_MATRIX_ADJUSTMENT_RATIO = 0.10`)**: Pro Lernschritt darf ein neuer Aufheiz- oder Abkühlmesswert den gespeicherten Außentemperatur-Cluster in der Thermik-Matrix maximal um **±10 %** (zuvor ±15 %) verschieben.
* **Verschlankte & bereinigte `README.md`**: Entfernt doppelte Beschreibungen, fasst Kernfunktionen, Entitäten und Aktionen in kompakten Tabellen zusammen und gleicht die Matrix-Begrenzung (`±10 %`) sowie aktuelle Bezeichnungen ab.
<!-- CURRENT_CHANGELOG_END -->

---

## Lizenz

MIT-Lizenz – siehe [LICENSE](LICENSE). Entwickelt von **@IvoryBalboa**.
