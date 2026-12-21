# Smart Climate Scheduler (v4.1.0)

[English](README.md) | **Deutsch**

<p align="center">
  <img src="custom_components/smart_climate_scheduler/brand/logo.png" alt="Smart Climate Scheduler Logo" width="88" />
</p>

[![GitHub Release](https://img.shields.io/github/v/release/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=amber)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![HACS Default](https://img.shields.io/badge/HACS-Default-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/default)
[![Hassfest Validation](https://img.shields.io/github/actions/workflow/status/IvoryBalboa/smart_climate_scheduler/validate.yml?branch=main&label=Hassfest&style=for-the-badge)](https://github.com/IvoryBalboa/smart_climate_scheduler/actions)
[![GitHub Downloads](https://img.shields.io/github/downloads/IvoryBalboa/smart_climate_scheduler/total?style=for-the-badge&color=success)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![GitHub Stars](https://img.shields.io/github/stars/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=blue)](https://github.com/IvoryBalboa/smart_climate_scheduler/stargazers)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

[![In Home Assistant öffnen und im HACS Store anzeigen.](https://my.home-assistant.io/badges/hacs_repository.svg)](https://my.home-assistant.io/redirect/hacs_repository/?owner=IvoryBalboa&repository=smart_climate_scheduler&category=integration)

**Smart Climate Scheduler** ist eine lokale, adaptive Heizungssteuerung für Home Assistant (kompatibel mit **2026.11+**). Sie steuert beliebige `climate.*`-Thermostate direkt – einzeln oder als synchronisierte Gruppe – ohne Wrapper-Integrationen, Hilfsschalter oder YAML-Zeitpläne.

**Unterstützte Geräte:** Zigbee2MQTT, ZHA, Matter, Homematic / HomematicIP, Z-Wave, Shelly TRV, ESPHome, FRITZ!Smart, Tado und alle weiteren Home-Assistant-`climate`-Entitäten.

---

## Was Smart Climate Scheduler besonders macht

* **Punktgenaues Vorheizen & Auskühlen per Dual-Matrix:** Lernt reale Aufheiz- (`K/h`) und Abkühlraten (`K/h`) getrennt nach Außentemperatur-Clustern (mit ±10 %-Begrenzung und optionaler stündlicher Wettervorhersage). Der Raum ist genau zur Zielzeit warm und nutzt vor Nachtabsenkungen gezielt Restwärme – pro einzelnem Zeitplan-Slot steuerbar.
* **Selbstlernende Pro-Ventil-Idle-Korrektur:** Öffnet oder schließt ein träges Thermostatventil bei kleinem Temperaturunterschied nicht zuverlässig, passt SCS den Sollwert je physischem Ventil schrittweise (`±0,1 K`) an, merkt sich die individuellen Öffnungs-, Schließ- und Halte-Offsets und testet sie regelmäßig sanft nach unten.
* **Opportunistisches Mitheizen bei aktivem Brenner:** Läuft die zentrale Heizung ohnehin und ein Raum liegt zwischen `Soll − Toleranz` und `Soll`, heizt er automatisch effizient mit – ohne unnötige zusätzliche Brennerstarts.
* **Synchronisierte Thermostat-Gruppen & eigene Presets:** Verknüpft mehrere Thermostate pro Raum mit automatischem Ausfallschutz; jeder Raum verwaltet eigene Presets in `0,1 °C`-Schritten inkl. Farbe.
* **Nahbereichs- & GPS-Anwesenheit:** Unterschiedliche Ziel-Presets für Nahbereich/Anfahrt (Zone oder GPS-Distanz aller `person`-Entitäten) und vollständige Abwesenheit – auf Wunsch inklusive Vorheizen vor der Rückkehr.
* **Brenner-sensitiver Anomalie-Wächter & Neustart-Persistenz:** Warnt bei fehlender Erwärmung erst nach aktivem Ventil plus aktivem Brenner und bewahrt laufende Heizsessions, Fenster-Countdowns und Overrides sicher über Home-Assistant-Neustarts.
* **Sofort nutzbare Lovelace-Karten (auch ohne Admin-Rechte):** Plug-&-Play-Einzelraum- und Übersichtskarte mit interaktiver 24h-Zeitleiste, Live-Thermik-Vorschau, 7 Sprachen, Light/Dark Mode sowie `°C`/`°F`-Umrechnung – Zeitpläne, Profile und Presets sind von allen Haushaltsmitgliedern editierbar.

---

## Weitere Details im Überblick

| Bereich | Funktionsweise |
| :--- | :--- |
| **Raumthermostat (`climate.<raum>`)** | 3 Betriebsmodi (`auto`, `heat`, `off`); manuelle Änderungen im Auto-Modus starten automatisch einen temporären Override bis zum nächsten Slot-Wechsel. Neue Räume starten sicher im Modus `off`. |
| **Raumsensor & TRV-Sync** | Optionaler externer `sensor` (`device_class=temperature`) für die interne Thermik (mit einstellbarer EMA-Glättung); optional kontinuierlicher Abgleich (`°C`/`°F`) an TRV-`number.*`-Entitäten inkl. 45-Min-Heartbeat. |
| **Hysterese** | Immer aktive zentrale Raum-Hysterese (`0,3 K` Standard), ohne physische Thermostate unnötig komplett auszuschalten. |
| **Fenster & Türen** | Überwacht Kontakte (`window`/`door`) und TRV-Attribute mit getrennter Öffnungs- (`1 Min`) und Schließverzögerung (`2 Min`) inkl. Live-Countdown. |
| **Zeitpläne & Overrides** | Beliebig viele Profile & Wochentags-Slots (`5`/`15`/`30`-Min-Raster) sowie mehrere parallele Overrides mit Dauer oder festem Zeitfenster. |
| **Start-Sicherheit** | Umfassende `after_dependencies`, zurückgehaltene Erstschaltungen bis zum vollständigen HA-Start und `90 s` Boot-Karenzzeit gegen Fehlalarme. |

---

## Installation

### Über HACS (Empfohlen)
Klicke oben auf den Button oder:
1. **HACS** → **Integrationen** öffnen und **Smart Climate Scheduler** suchen.
2. **Herunterladen**, installieren und Home Assistant neu starten.

### Manuell
1. `smart_climate_scheduler.zip` aus den [GitHub Releases](https://github.com/IvoryBalboa/smart_climate_scheduler/releases) laden.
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

## Häufige Fragen (FAQ)

* **Brauche ich Better Thermostat oder zusätzliche Helfer-Entitäten?**
  Nein. Smart Climate Scheduler steuert deine Thermostate direkt über `climate.set_temperature` und `climate.set_hvac_mode`.
* **Funktioniert die Integration auch mit Fahrenheit (`°F`)?**
  Ja. Raumsensoren, TRVs, Wettervorhersagen, TRV-Sync, Anomalie-Wächter und beide Lovelace-Karten rechnen automatisch zwischen deiner Home-Assistant-Einheit und `°C` um.
* **Können Haushaltsmitglieder ohne Admin-Rechte Zeitpläne ändern?**
  Ja. Zeitpläne, Profile und eigene Presets liegen im eigenen Integrations-Store statt im `ConfigEntry` und können von allen Nutzern direkt im Dashboard bearbeitet werden.
* **Welche Sprachen werden unterstützt?**
  Deutsch, Englisch, Spanisch, Französisch, Italienisch, Niederländisch und Polnisch.

---

## Support & Mitwirken

* Fehler gefunden oder Idee? Öffne gerne ein [Issue](https://github.com/IvoryBalboa/smart_climate_scheduler/issues) (Vorlagen sind vorhanden).
* Wenn dir Smart Climate Scheduler Energie spart, freue ich mich über einen **Star** auf GitHub – das hilft anderen Home-Assistant-Nutzern, die Integration zu finden!

---

## Lizenz

MIT-Lizenz – siehe [LICENSE](LICENSE). Entwickelt von **@IvoryBalboa**.
