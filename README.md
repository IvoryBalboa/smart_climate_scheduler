# Smart Climate Scheduler (v4.0.5)

[![GitHub Release](https://img.shields.io/github/v/release/IvoryBalboa/smart_climate_scheduler?style=for-the-badge&color=amber)](https://github.com/IvoryBalboa/smart_climate_scheduler/releases)
[![hacs_badge](https://img.shields.io/badge/HACS-Custom-41BDF5.svg?style=for-the-badge)](https://github.com/hacs/integration)
[![Hassfest Validation](https://img.shields.io/github/actions/workflow/status/IvoryBalboa/smart_climate_scheduler/validate.yml?branch=main&label=Hassfest&style=for-the-badge)](https://github.com/IvoryBalboa/smart_climate_scheduler/actions)
[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg?style=for-the-badge)](LICENSE)

**Smart Climate Scheduler** ist eine vollständige, adaptive Heizungs- und Raumklima-Automatisierung für Home Assistant. Sie vereint eine native Raum-Thermostat-Entität, synchronisierte Thermostat-Gruppen, eigene Raum-Presets, Fenster-/Tür-Verzögerungen, eine selbstlernende Dual-Matrix-Thermik, einen brenner-sensitiven Anomalie-Wächter sowie zwei eingebettete interaktive Lovelace-Karten – komplett lokal und ohne externe Wrapper-Integrationen.

> ### Universelle Steuerung ohne Drittanbieter-Wrapper (v4.0.0)
> **Smart Climate Scheduler arbeitet vollständig autark mit jeder Standard-`climate.*`-Entität in Home Assistant.**
>
> * Kompatibel mit **Zigbee2MQTT**, **ZHA**, **Matter**, **Homematic / HomematicIP**, **Z-Wave**, **Shelly TRV**, **ESPHome**, **FRITZ!Smart**, **Tado** und allen weiteren `climate`-Geräten.
> * Steuert Zieltemperaturen (`climate.set_temperature`) und Betriebsmodi (`heat` / `heat_cool` / `off`) direkt für einzelne Thermostate oder synchronisierte Raumgruppen.
> * Keine YAML-Konfigurationen, Hilfsschalter oder zusätzliche Scheduler-Add-ons nötig.

---

## Das 2-Phasen-Prinzip: Warum adaptives Heizen?

Herkömmliche Zeitpläne schalten starr zu einer festen Uhrzeit um – zum Beispiel um **07:00 Uhr** auf 21,0 °C Komforttemperatur. Bei -10 °C Außentemperatur ist der Raum um 07:00 Uhr noch kalt; im milden Frühjahr startet die Heizung dagegen unnötig früh oder heizt bis zum letzten Moment vor der Nachtabsenkung durch.

Smart Climate Scheduler lernt fortlaufend die reale **Aufheizrate (K/h)** und **Abkühlrate (K/h)** jedes Raums in Abhängigkeit von der Außentemperatur:

1. **Intelligentes Vorheizen (Preheat)**: Ist für 07:00 Uhr 21,0 °C geplant, berechnet die Integration anhand von aktueller Raumtemperatur, Zieltemperatur und gelernter Aufheizrate (optional inklusive stündlicher Wettervorhersage) den exakten Startzeitpunkt (auf 5 Minuten gerundet). Der Raum ist **punktgenau um 07:00 Uhr** warm; wird das Ziel früher erreicht, hält eine Latch-Logik das Ziel-Preset sauber bis zum Slot-Beginn.
2. **Vorzeitiges Auskühlen (Cooldown)**: Steht ab 22:00 Uhr ein kühleres Preset an, senkt Smart Climate Scheduler die Zieltemperatur frühzeitig so ab, dass der Raum bis zum Übergang langsam auf den Zielwert abkühlt und Restwärme optimal genutzt wird.

---

## Alle Features im Überblick

### 1. Native Raum-Thermostat-Entität (`climate.<raum>`) & 3-Wege-Betriebsmodus
* **Zentrale Raum-Entität**: Für jeden Raum wird eine native `climate`-Entität mit moderner `native_*`-API (voll kompatibel mit Home Assistant 2026.11+) angelegt.
* **3 Betriebsmodi**:
  * **Auto (`auto`)**: Vollautomatische Regelung nach aktivem Zeitplan-Profil, Vorheizen, Auskühlen, Anwesenheit und Overrides.
  * **Heizen (`heat`)**: Dauerhafter manueller Heizbetrieb mit frei wählbarer Solltemperatur (inklusive Fensterpause und dauerhafter Hysterese).
  * **Aus (`off`)**: Schaltet alle physischen Thermostate des Raums sicher aus und merkt sich die letzte manuelle Solltemperatur. Neu angelegte Räume starten sicherheitshalber im Modus `off`.
* **Live-Bedarfsstatus (`hvac_action`)**: Zeigt jederzeit exakt den berechneten Soll-Zustand des Raums (`heating`, `idle` oder `off`).
* **Intelligente manuelle Override-Automatik**: Wird am Raum-Thermostat im Modus `auto` die Temperatur oder das Preset geändert, entsteht automatisch ein temporärer Override bis zum nächsten regulären Zeitplan-Wechsel. Passende Zieltemperaturen werden automatisch einem vorhandenen Raum-Preset zugeordnet; beim Zurückstellen auf die reguläre Zeitplan-Temperatur (oder Preset `none`) endet der manuelle Override automatisch.

### 2. Thermostat-Gruppen, eigene Raum-Presets & externer Raumsensor
* **Synchronisierte Thermostat-Gruppen**: Verknüpfe beliebig viele physische `climate.*`-Entitäten pro Raum. Alle Geräte werden per Delta-Synchronisation gemeinsam geregelt; fällt ein Thermostat kurzzeitig aus (`unavailable`), arbeiten die übrigen Geräte nahtlos weiter. Eine versehentliche Selbstreferenz auf eigene SCS-Thermostate wird automatisch blockiert.
* **Freie Raum-Presets (`custom_presets`)**: Jeder Raum definiert seine eigene Preset-Liste mit individuellem Namen, Zieltemperatur in **0,1 °C-Schritten (`5,0–30,0 °C`)** und eigener Farbe – bearbeitbar sowohl im Options-Flow als auch direkt inline in der Lovelace-Karte. Gelöschte Presets werden sicher auf ein gültiges Fallback-Preset umgeleitet.
* **Optionaler externer Raumtemperatursensor (`room_temp_sensor`) & TRV-Sync**: Ein separater Temperatursensor (`sensor` mit `device_class=temperature`) speist standardmäßig ausschließlich die interne SCS-Thermik (Vorheizen, Auskühlen, Hysterese, Mitheizen und Anomalie-Wächter). Optional lässt sich per `sync_external_temp_to_trv` zusätzlich der kontinuierliche Abgleich über `number.set_value` an verknüpfte TRV-`number.*`-Entitäten (`external_temp_number_entities`, inklusive EMA-Glättung und 45-Minuten-Heartbeat) aktivieren. Ohne externen Sensor nutzt SCS automatisch den Mittelwert aller verfügbaren Gruppenthermostate.

### 3. Selbstlernende Dual-Matrix-Thermik (K/h) & Wettervorhersage
* **Außentemperatur-Matrix für Aufheizen & Abkühlen**:
  * Misst schrittweise und EMA-geglättet reale **Aufheizraten (`0,10–3,0 K/h`)** während aktiver Heizphasen sowie **Abkühlraten (`0,02–1,5 K/h`)** im abgesenkten Betrieb – zu schnelle Temperaturstürze durch Stoßlüften werden automatisch verworfen.
  * Speichert Raten nach gerundeten Außentemperatur-Clustern mit ±5%-Ausreißerfilter und `default`-Fallback.
* **Wetter- & Vorhersage-Integration**: Nutzt wahlweise einen dedizierten Außentemperatursensor (Vorrang) oder eine `weather.*`-Entität. Optional (`use_weather_forecast_for_preheat`) wird der stündliche Durchschnitt aus der Wettervorhersage für bevorstehende Vorheiz-Fenster herangezogen.
* **Persistente Lern- & Thermik-Zustände**: Laufende Heizsessions, Vorheiz-Latches und aktive Overrides überstehen Home-Assistant-Neustarts.

### 4. Raum-Hysterese, opportunistisches Mitheizen & lernende Idle-Korrektur
* **Immer aktive Raum-Hysterese (`fallback_tolerance`, Standard `0,3 K`)**: Im Zeitplanmodus bleibt das Raumthermostat (`climate.<raum>`) beim Abkühlen auf `idle`, bis `Ist <= Soll − Toleranz` erreicht ist, und schaltet dann auf `heating`, bis `Ist >= Soll` erreicht ist (`idle`). Die physischen Thermostate bleiben dabei durchgängig im Heizmodus und werden nur bei offener Fensterpause oder manuellem Raummodus `off` ausgeschaltet.
* **Opportunistisches Mitheizen (`opportunistic_heating`)**: Ist ein optionaler zentraler Brenner-/Heizung-Aktiv-Sensor (`heating_active_sensor`) aktiv und liegt die Raumtemperatur im Zwischenbereich `(Soll − Toleranz, Soll)`, springt das Raumthermostat direkt auf `heating` und nutzt systembereite Wärme effizient mit.
* **Bidirektionale Pro-Ventil-Idle-Korrektur (`idle_correction_boost`)**:
  * Korrigiert träge oder abweichende Thermostatventile sowohl in **Heiz-Richtung (`heating`)** als auch in **Idle-Richtung (`idle`)** durch gezielte temporäre Sollwert-Offsets je physischem Thermostat.
  * Bei Einstellung **`0,0 K`** startet das **automatische Lernen**: Bleibt ein Ventil trotz Heizbedarf im Leerlauf (oder schließt trotz Erreichen des Ziels nicht), passt SCS den Offset alle `60 s` schrittweise um **`±0,1 K`** an (bis maximal **`±3,0 K`**), speichert erfolgreiche Öffnungs-/Schließ- und Halte-Offsets dauerhaft pro Thermostat und prüft nach **`3` stabilen Zyklen** behutsam kleinere Offsets (Downward Probe).
  * Alternativ kann ein fester manueller Start-Offset (`> 0,0 K`) konfiguriert werden. Sobald das Ziel erreicht ist oder ein Fenster geöffnet wird, stellt SCS sofort den regulären Sollwert wieder her.

### 5. Fenster- & Tür-Erkennung mit getrennten Minuten-Verzögerungen
* **Kontakte & native TRV-Meldungen**: Überwacht optionale `binary_sensor`-Kontakte (`device_class=window` oder `door`) sowie native `window_open`-/`door_open`-Attribute der Thermostate.
* **Getrennte Entprell-Zeiten (`0–60 Min`)**:
  * **Öffnen-Verzögerung** (Standard: **`1 Min`**) bis zum Pausieren der Heizung (`hvac_mode: off`).
  * **Schließen-Verzögerung** (Standard: **`2 Min`**) bis zur Wiederherstellung des vorherigen Betriebszustands pro Thermostat.
* Zeigt laufende Öffnungs- und Schließ-Countdowns live in den Lovelace-Karten an.

### 6. Zeitpläne, Profile, Slot-Steuerung & Overrides
* **Unbegrenzte Zeitplan-Profile**: Mehrere Profile je Raum (z. B. *Standard*, *Homeoffice*, *Urlaub*) anlegen, umbenennen, duplizieren, löschen und per Entität, Aktion oder Karte umschalten.
* **Wochentags-Slots (Mo–So)**: Beliebig viele Zeitfenster pro Wochentag inklusive konfigurierbarem **Standard-Preset für Zeitplan-Lücken** sowie Kopierfunktion (einzelne Tage, Mo–Fr, Sa–So, Alle).
* **Pro Slot schaltbare Thermik**: Für jeden einzelnen Slot lässt sich separat festlegen, ob vor Slot-Beginn **vorgeheizt** und vor Slot-Ende **ausgekühlt** werden darf.
* **Flexible Overrides**: Mehrere benannte temporäre Overrides gleichzeitig möglich (mit Dauer oder Start-/Endzeit). Geplante Overrides nutzen das Vorheizen; laufende Overrides werden niemals vorzeitig vor ihrem Ende abgekühlt.

### 7. Zonen-, Distanz- & Anwesenheitserkennung
* Auswertung von `zone.home` (und optionaler Nahbereich-/Anfahrtszone `zone_away_near_entity`) inklusive GPS-Distanzmessung aller Home-Assistant-`person`-Entitäten (`near_distance`, Standard `0,5 km`).
* Getrennt konfigurierbare Ziel-Presets für **Nahbereich-Abwesenheit (`away_near_preset`)** und **vollständige Abwesenheit (`away_preset`)**.
* Option **„Vorheizen trotz Abwesenheit“ (`preheat_ignores_away`)**, um Räume rechtzeitig vor der Rückkehr oder unabhängig von Abwesenheits-Presets vorzuwärmen.

### 8. Anomalie- & Hardware-Wächter & Start-Sicherheit
* **Brenner-sensitiver Problem-Sensor (`binary_sensor.<raum>_anomalie`)**:
  1. **Thermostat offline (`thermostat_unavailable`)**: Meldet ausgefallene TRVs nach **5 Minuten** Unverfügbarkeit (erst nach Ablauf der Boot-Karenzzeit).
  2. **Keine Erwärmung (`no_heating_response`)**: Warnt nach konfigurierbarer Schwelle (Standard **45 Min**, `0–240 Min`), wenn trotz heizendem Ventil, aktivem Brenner (falls konfiguriert) und geschlossenem Fenster kein Temperaturanstieg von mindestens `+0,05 °C` erfolgt.
  3. **Sensor eingefroren (`sensor_frozen`)**: Erkennt überfällige/eingefrorene Temperaturwerte (`≥ 180 Min` bei Heizbedarf oder veraltetem Zeitstempel, `≥ 360 Min` im Leerlauf).
* **Boot-Sicherheit**: Umfassende `after_dependencies`, zurückgehaltene Erstschaltungen bis `EVENT_HOMEASSISTANT_STARTED` sowie eine **`90 s` Start-Karenzzeit**, damit verzögerte Funk-Thermostate ohne Fehlalarme initialisieren können.

### 9. Eingebettete Lovelace-Karten (7 Sprachen + Light & Dark Mode)
Beide Karten werden automatisch unter `/smart_climate_scheduler_files/smart-climate-scheduler-card.js` mit Content-Hash-Cache-Busting im Home-Assistant-Frontend registriert (ohne Event-Loop-Blocking, keine manuelle Ressource nötig) und unterstützen automatisch **Dark Mode & Light Mode** sowie **7 Sprachen** (`de`, `en`, `fr`, `es`, `it`, `nl`, `pl`):

* **Einzelraum-Karte (`custom:smart-climate-scheduler-card`)**:
  * Header mit Raumtitel, 3-Wege-Moduswahl (`Auto` | `Heizen` | `Aus`), Live-Heizindikator (`Heizt` / `Heizt nicht` / `Aus`), Ist-/Soll-Temperatur, Preset-Status, Temperaturquelle, aufklappbarem TRV-Gruppen-Drawer, Fenster-Countdown und Anomalie-Banner.
  * Interaktive **24h-Zeitleiste** mit Wochentags-Tabs (Mo–So), Live-Zeitmarker, Klick-Erstellung neuer Slots, Drag-&-Drop-Verschieben und Ränder-Ziehen im konfigurierbaren Zeitraster (`5` / `15` / `30` Min) sowie gestreifter **Live-Vorheiz-/Auskühl-Vorschau**.
  * Inline-Popovers für **Slot-Inspektor**, **Tag kopieren**, **Profilverwaltung**, **Schnell-Override** und **Eigene Raum-Presets** (Name, Temperatur in `0,1 °C`, freie Farbe).
* **Multi-Raum-Übersichtskarte (`custom:smart-climate-scheduler-overview-card`)**:
  * Zeigt gewählte Räume oder automatisch alle Räume mit 3-Wege-Moduswahl je Raum, Soll/Ist-Temperatur, Preset-Badge, TRV-Online-Status und voller Breite der **24h-Mini-Zeitleiste** inklusive Thermik-Vorschau.
  * **Filterleiste mit Live-Zählern**: *Alle*, *Auto*, *Heizt / Thermik*, *Override*, *Warnungen*.
  * **4 Sortiermodi**: *Name (A–Z)*, *Aktive Phase zuerst*, *Größte Abweichung*, *Manuelle Reihenfolge* (`▲`/`▼` oder Drag-&-Drop `⋮⋮` im Karten-Editor).
  * **Individuelle Raumnamen pro Karte (`room_names`)**: Im visuellen Editor lassen sich Anzeigenamen pro Raum unabhängig vom Integrationsnamen überschreiben.
  * **Sammelaktionen**: *Alle Auto*, *Alle Heizen*, *Alle Aus*, *Sammel-Override*, *Overrides aus* und *Profil für alle angezeigten Räume*.
  * Aufklappbarer Raum-Drawer mit nächster geplanter Aktion, schnellem Profilwechsel, Schnell-Override, Einzel-Thermostat-Status und Anomalie-Details.

---

## Installation

### Methode 1: Über HACS (Empfohlen)
1. Öffne in Home Assistant **HACS** → **Integrationen**.
2. Wähle oben rechts im Menü (**⋮**) **Benutzerdefinierte Repositories**.
3. Füge die Repository-URL hinzu:
   ```text
   https://github.com/IvoryBalboa/smart_climate_scheduler
   ```
4. Kategorie: **Integration** → **Hinzufügen**.
5. Suche nach **Smart Climate Scheduler**, installiere die Integration und starte Home Assistant neu.

### Methode 2: Manuelle Installation
1. Lade das Release-Archiv `smart_climate_scheduler.zip` von den GitHub Releases herunter.
2. Entpacke den Inhalt des Archivs direkt nach:
   ```text
   /config/custom_components/smart_climate_scheduler/
   ```
   *(Hinweis: Das Release-Archiv enthält direkt die Integrationsdateien ohne zusätzlichen Überordner.)*
3. Starte Home Assistant unter **Entwicklerwerkzeuge → Neu starten** neu.

---

## Einrichtung (Config Flow & Options Flow)

Gehe zu **Einstellungen → Geräte & Dienste → Integration hinzufügen → Smart Climate Scheduler**. Der geführte Einrichtungsassistent gliedert sich in 4 übersichtliche Schritte:

1. **Raum & Geräte (1/4)**: Raumname, ein oder mehrere Thermostate (`climate.*`), optionaler externer Raumtemperatursensor (`sensor` mit `device_class=temperature`), optionaler TRV-Temperatur-Sync (`sync_external_temp_to_trv` inkl. EMA-Glättung & `external_temp_number_entities`), optionaler Brenner-/Heizung-Aktiv-Sensor sowie Standard-Preset für Zeitplan-Lücken.
2. **Fenster & Türen (2/4)**: Optionale Fenster-/Türkontakte (`binary_sensor` mit `device_class=window` oder `door`), Heizpause an/aus sowie getrennte Minuten-Verzögerungen beim Öffnen (Standard `1 Min`) und Schließen (Standard `2 Min`).
3. **Thermik, Wetter & Regelung (3/4)**: Außentemperatursensor / Wetter-Entität, Wettervorhersage für Vorheizen, Vorheiz-/Auskühl-Parameter & Maximalzeiten, adaptives Lernen, Fallback-Raten, Hysterese (`0,3 K`), opportunistisches Mitheizen und Idle-Korrektur-Offset (`0,0 K` = Auto-Lernen).
4. **Anwesenheit & Diagnose (4/4)**: Home-Zone, optionale Anfahrts-/Nahzone, GPS-Distanzschwelle (`0,5 km`), Presets für Nahbereich & Abwesenheit, *Vorheizen trotz Abwesenheit*, Anomalie-Wächter inkl. Warnschwelle (Standard `45 Min`) sowie optionaler Diagnose-Sensor.

Alle Geräteeinstellungen lassen sich jederzeit über **Konfigurieren** (Options-Flow) anpassen – Zeitpläne, Profile und eigene Presets werden separat im Integrations-Store gespeichert und lassen sich auch von Haushaltsmitgliedern direkt über die Lovelace-Karten ohne Integrations-Reload bearbeiten.

---

## Lovelace-Karten konfigurieren

Beide Karten stehen direkt unter **Dashboard bearbeiten → Karte hinzufügen** zur Verfügung und besitzen einen vollständigen visuellen Editor.

### Einzelraum-Karte (`custom:smart-climate-scheduler-card`)
```yaml
type: custom:smart-climate-scheduler-card
config_entry: <DEINE_CONFIG_ENTRY_ID>
name: Wohnzimmer              # optionaler Anzeigename
snap_minutes: 15              # 5 | 15 | 30
show_override_bar: true       # Schnell-Override-Symbol anzeigen
show_thermal_preview: true    # Vorheiz-/Auskühl-Vorschau auf der Zeitleiste
compact: false                # optional kompaktere Darstellung
```

### Multi-Raum-Übersichtskarte (`custom:smart-climate-scheduler-overview-card`)
```yaml
type: custom:smart-climate-scheduler-overview-card
title: Heizungs-Übersicht     # optionale Überschrift
rooms: []                     # leer = alle Räume, sonst Liste von Config-Entry-IDs
room_order: []                # Reihenfolge der Config-Entry-IDs (für sort: custom)
room_names: {}                # optionale Umbenennung: { "<entry_id>": "Mein Raum" }
show_mini_timeline: true      # 24h-Mini-Zeitleiste pro Raum anzeigen
show_thermal_preview: true    # Thermik-Vorschau in der Mini-Zeitleiste
show_override_bar: true       # Schnell-Override im Raum-Drawer & Sammelaktion
show_bulk_actions: true       # Filter-, Sortier- & Sammelaktions-Leiste
default_filter: all           # all | auto_on | heating | override | anomaly
default_sort: name            # name | phase | delta | custom
```

---

## Entitäten je Raum

Die Entity-IDs werden automatisch anhand der eingestellten Home-Assistant-Sprache lokalisiert (unten mit deutschen/englischen Suffixen dargestellt). **Nur die Raum-Thermostat-Entität (`climate.<raum>`) ist für den Betrieb zwingend erforderlich** – nicht benötigte optionale Sensoren oder Konfigurations-Schalter können bei Bedarf deaktiviert werden (und Vorheiz-/Auskühl-/Lern-Entitäten synchronisieren sich automatisch mit den jeweiligen Schaltern).

| Entität (DE / EN Suffix) | Typ | Funktion & Details | Status / Kategorie |
| :--- | :--- | :--- | :--- |
| `climate.<raum>` | Climate | Zentrale Raum-Entität (`auto` / `heat` / `off`, eigene Presets, `hvac_action`, manuelle Overrides) | **Pflicht-Entität** |
| `sensor.<raum>_zeitplan` (`_schedule`) | Sensor (ENUM) | Aktives Preset (`none` + konfigurierte Raum-Presets) inkl. `profile`, `active_slot`, `next_slot` | Standardmäßig aktiv |
| `select.<raum>_zeitplan_profil` (`_schedule_profile`) | Select | Aktives Zeitplan-Profil des Raums umschalten | Standardmäßig aktiv |
| `sensor.<raum>_naechste_aktion` (`_next_action`) | Sensor | Nächste geplante Aktion (inkl. Preheat/Cooldown) mit Attribut `time` | Standardmäßig aktiv |
| `sensor.<raum>_aufheizrate` (`_heating_rate`) | Sensor (`K/h`) | Live-Aufheizrate sowie gelernte Matrix (`averages`) & Gesamtschnitt (`average`) | Aktiv bei *Lernen = An* |
| `sensor.<raum>_abkuehlrate` (`_cooling_rate`) | Sensor (`K/h`) | Live-Abkühlrate sowie gelernte Matrix (`averages`) & Gesamtschnitt (`average`) | Aktiv bei *Lernen = An* |
| `binary_sensor.<raum>_vorheizen` (`_preheat`) | Binary Sensor | `on` während aktivem Vorheizen (`start_time`, `duration_minutes`, `effective_rate_k_h`) | Aktiv bei *Vorheizen = An* |
| `binary_sensor.<raum>_abkuehlen` (`_cooldown`) | Binary Sensor | `on` während vorzeitigem Auskühlen (`start_time`, `duration_minutes`, `target_preset`, Rate) | Aktiv bei *Abkühlen = An* |
| `binary_sensor.<raum>_anomalie` (`_anomaly`) | Binary Sensor | Problem-Sensor (`thermostat_unavailable`, `no_heating_response`, `sensor_frozen`) | Diagnose (Standard aktiv) |
| `sensor.<raum>_diagnose` (`_diagnostics`) | Sensor | Vollständiger interner Berechnungs-, Thermik-, Zonen- & Kickstarter-Status | Diagnose (Standard aus*) |
| `switch.<raum>_adaptives_lernen` (`_self_learning`) | Switch | Schaltet das adaptive Lernen ein/aus | Konfiguration |
| `switch.<raum>_vorheizen` (`_preheat`) | Switch | Schaltet das Vorheizen global für den Raum ein/aus | Konfiguration |
| `switch.<raum>_auskuehlen` (`_cooldown`) | Switch | Schaltet das vorzeitige Auskühlen global für den Raum ein/aus | Konfiguration |
| `switch.<raum>_opportunistisches_mitheizen` (`_opportunistic_heating`) | Switch | Schaltet opportunistisches Mitheizen im Zwischenbereich bei aktivem Brenner ein/aus | Konfiguration |
| `switch.<raum>_wettervorhersage_vorheizen` (`_weather_forecast_preheat`) | Switch | Nutzt stündliche Wettervorhersage statt aktuellem Einzelwert fürs Vorheizen | Konfiguration |
| `switch.<raum>_vorheizen_bei_abwesenheit` (`_preheat_ignores_away`) | Switch | Erlaubt Vorheizen auf geplante Slots auch während Abwesenheit | Konfiguration |

*\* Der Diagnose-Sensor wird automatisch aktiviert, sobald „Diagnose- / Debug-Sensor aktivieren“ im Einrichtungs- oder Options-Flow eingeschaltet wird.*

---

## Verfügbare Aktionen (Services)

Alle 10 Aktionen adressieren einen Raum über `device_id` (oder alternativ `area_id` / `entry_id`):

### 1. `smart_climate_scheduler.set_override`
Aktiviert einen temporären Override für einen Raum (ab sofort per `duration` oder über feste Zeiten `start`/`end`, optional mit eigener `override_id`).
```yaml
action: smart_climate_scheduler.set_override
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  override_id: gaeste
  preset: boost
  duration:
    hours: 2
```

### 2. `smart_climate_scheduler.remove_override`
Beendet einen gezielten Override über `override_id`. Wird `override_id` weggelassen, werden **alle aktiven und geplanten Overrides des Raums** entfernt.
```yaml
action: smart_climate_scheduler.remove_override
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  override_id: gaeste
```

### 3. `smart_climate_scheduler.set_schedule_profile`
Wechselt das aktive Zeitplan-Profil eines Raums (z. B. *Standard*, *Urlaub*, *Homeoffice*).
```yaml
action: smart_climate_scheduler.set_schedule_profile
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  profile: Urlaub
```

### 4. `smart_climate_scheduler.set_manual_heating_rate`
Setzt den Gesamt-Durchschnitt der Aufheizrate (`0,001–5,0 K/h`) manuell (z. B. `0,7` für träge Fußbodenheizungen).
```yaml
action: smart_climate_scheduler.set_manual_heating_rate
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  rate: 0.8
```

### 5. `smart_climate_scheduler.set_matrix_heating_rate`
Fügt einen Eintrag zur Außentemperatur-Matrix der **Aufheizrate** hinzu oder überschreibt ihn (`temperature` als Zahl wie `"-5"` / `"5"` oder `"default"`, `rate`: `0,001–5,0 K/h`).
```yaml
action: smart_climate_scheduler.set_matrix_heating_rate
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  temperature: "-5"
  rate: 0.75
```

### 6. `smart_climate_scheduler.delete_matrix_heating_rate`
Entfernt einen bestimmten Außentemperatur-Eintrag (oder `"default"`) aus der Aufheizraten-Matrix.
```yaml
action: smart_climate_scheduler.delete_matrix_heating_rate
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  temperature: "-5"
```

### 7. `smart_climate_scheduler.set_matrix_cooling_rate`
Fügt einen Eintrag zur Außentemperatur-Matrix der **Abkühlrate** hinzu oder überschreibt ihn (`temperature` als Zahl oder `"default"`, `rate`: `0,001–2,0 K/h`).
```yaml
action: smart_climate_scheduler.set_matrix_cooling_rate
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  temperature: "0"
  rate: 0.25
```

### 8. `smart_climate_scheduler.delete_matrix_cooling_rate`
Entfernt einen bestimmten Außentemperatur-Eintrag (oder `"default"`) aus der Abkühlraten-Matrix.
```yaml
action: smart_climate_scheduler.delete_matrix_cooling_rate
data:
  device_id: <DEVICE_ID_DES_RAUMS>
  temperature: "0"
```

### 9. `smart_climate_scheduler.reset_heating_rates`
Löscht alle gelernten Aufheizraten (Matrix & Gesamt-Durchschnitt) und setzt den Raum auf die konfigurierte Standard-Aufheizrate zurück.
```yaml
action: smart_climate_scheduler.reset_heating_rates
data:
  device_id: <DEVICE_ID_DES_RAUMS>
```

### 10. `smart_climate_scheduler.reset_idle_correction_learning`
Setzt alle gelernten Pro-Ventil-Idle-Korrektur-Offsets (`heating`-Öffnungs-/Halte-Offsets sowie `idle`-Schließ-/Halte-Offsets) des Raums zurück.
```yaml
action: smart_climate_scheduler.reset_idle_correction_learning
data:
  device_id: <DEVICE_ID_DES_RAUMS>
```

---

## Changelog

<!-- CURRENT_CHANGELOG_START -->
Alle Änderungen findest du im [CHANGELOG.md](CHANGELOG.md). Highlights in **v4.0.5** (*Eigener Store für Zeitpläne & Presets, Fahrenheit-Unterstützung & HACS-Compliance*):
* **Eigener Speicher (`Store`) für Zeitpläne, Profile & Presets (Haushaltsmitglieder)**: `profiles`, `active_profile`, `schedule` und `custom_presets` werden nicht mehr im `ConfigEntry`, sondern im eigenen Integrations-Store (`ClimateSchedulerStorage`) verwaltet und beim Start automatisch (inkl. `MappingProxyType`-sicherer Übernahme sowie Wiederherstellung aus noch vorhandenen `ConfigEntry`-Einträgen) migriert. Damit können auch nicht-administrative Haushaltsmitglieder Zeitpläne, Profile und eigene Presets direkt über die Lovelace-Karten sowie die zugehörigen WebSocket-Kommandos (`save_day_slots`, `copy_day_slots`, `manage_profile`, `save_custom_presets`) ohne Integrations-Reload bearbeiten.
* **Vollständige Unterstützung für Fahrenheit-Installationen (`°F`)**: Raumtemperatursensoren, physische TRVs (`current_temperature`, `temperature`, `climate.set_temperature` inkl. ganzzahliger Schrittweiten-Erkennung), Außensensoren, stündliche Wettervorhersagen, der externe TRV-Sync (`number.set_value` inkl. `°C`/`°F`-Attributerkennung), der Anomalie-Wächter und beide Lovelace-Karten konvertieren automatisch zwischen Home-Assistant-Anzeigeeinheit und interner `°C`-Logik.
* **Bereinigung von Config-Entry-Update-Flags, HACS-Metadaten & Dokumentation**: Verhindert hängende `_updating_from_*`/`_skip_next_update_listener_sync`-Flags bei unverändertem `async_update_entry` (`False`), hebt `hacs.json` auf Home Assistant `2026.11.0` an und aktualisiert `README.md` auf aktuelle Action-Namen (`reset_idle_correction_learning`), den optionalen TRV-Temperatur-Sync sowie `smart_climate_scheduler.zip`.
<!-- CURRENT_CHANGELOG_END -->

---

## Lizenz

Dieses Projekt ist unter der **MIT-Lizenz** lizenziert – siehe [LICENSE](LICENSE) für Details.

Entwickelt für die Home Assistant Community von **@IvoryBalboa**.
