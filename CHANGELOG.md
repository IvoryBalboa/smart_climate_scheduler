# Changelog

Jede veröffentlichte Versionsnummer besitzt hier einen eigenen, eigenständigen Changelog-Eintrag. Dieser wird beim Build automatisch für HACS (`README.md`) und das GitHub Release übernommen.

## v4.4.0 – Attribute vereinheitlicht, Code entschlackt & Migrations-Brücken entfernt

- **Climate-Attribute gruppiert & Redundanzen entfernt (Breaking Change)**: `active_profile`, `preheat_active` und `cooldown_active` entfallen (jeweils als eigene Entität vorhanden). Die übrigen Attribute sind kompakt in `override` (bereits seit v4.3.0), `window` (`open`, `paused`), `sensor` (`source`, `raw`, `ema_minutes`, `tolerance`) und `heating` (`demand`, `thermostats`, `entities`) gebündelt.
- **Preheat- & Cooldown-Binärsensoren vereinheitlicht**: Beide liefern nun durchgängig das identische Schema `start_time`, `duration_minutes`, `rate_k_h` und `target_preset` (aktiv wie inaktiv).
- **Anomalie-Binärsensor strukturiert & Karten-Leser synchronisiert**: Kerndaten (`primary_type`, `anomalies`, `detected_since`) bleiben oben; Schwellen-/Messwerte liegen unter `checks`, Raum-/Brenner-Status unter `context`. Die internen Attributleser und Live-Signaturen in `smart-climate-scheduler-card.js` wurden ohne visuelle Änderungen entsprechend angepasst.
- **Sensoren & Profil-Auswahl bereinigt**: Das redundante `profile`-Attribut entfällt auf dem Zeitplan-Sensor; Heiz- und Abkühlraten-Sensor teilen sich nun eine gemeinsame Basisklasse; ungenutzter Cache-Code in `select.py` sowie veraltete Versionsangaben in Modul-Docstrings wurden entfernt.
- **Sämtliche Migrations-Brücken ersatzlos entfernt**: Altes Einzel-Thermostat-Feld (`climate_entity`), veraltete Optionen (`kickstart_boost`, `enable_debug_sensor`), alte Speicher-Bereinigung (`kickstart_trv_profiles`, `burner_cycle_stats`), einmalige Zeitplan-/Profil-Migrationslogik (`entry_schedules_migrated`, flacher `schedule`-Fallback), Alt-Schalter-Registry-Cleanup (`hvac_off_on_target`) sowie der Legacy-`options.device_id`-Filter in `trigger.py` wurden vollständig entfernt.

## v4.3.0 – Override-Attribute der Climate-Entität gebündelt

- **Ein gebündeltes `override`-Attribut statt 4 Einzelfeldern (Breaking Change)**: Die bisherigen Attribute `is_override`, `override_id`, `override_end` und `override_temperature` der `climate`-Entität wurden durch ein einzelnes Attribut `override` ersetzt. Ohne aktiven Override ist der Wert `null`; bei aktivem Override enthält es ein Dict mit `id`, `end` und `temperature`.

## v4.2.3 – Raumsensor-Anzeige vollständig von beiden Karten entfernt

- **Kein Raumsensor-Hinweis mehr auf den Lovelace-Karten**: Die Anzeige `Raumsensor` (Einzelraumkarte) bzw. `Raumsensor: <entity_id>` (Übersichtskarten-Drawer) sowie die zugehörigen `roomSensorLabel`-Übersetzungen in allen 7 Sprachen wurden vollständig entfernt. Der Hinweis `Gruppen-Ø` erscheint weiterhin nur dann, wenn mehrere Thermostate ohne externen Raumsensor genutzt werden.

## v4.2.2 – Hinweis „(nur SCS-Thermik)“ in der Raumkarte entfernt

- **Aufgeräumtere Raumsensor-Anzeige in der Lovelace-Karte**: Der Zusatz **„(nur SCS-Thermik)“** (`scsInternalOnlyHint`) wurde aus allen 7 Sprachen und der Anzeige in `smart-climate-scheduler-card.js` entfernt; bei konfiguriertem externem Sensor wird nun schlicht **„Raumsensor“** angezeigt.

## v4.2.1 – Target-basierte Trigger für die HA-2026-Geräteansicht

- **Umstellung von `triggers.yaml` auf `target:` (`device` + `climate`-Entität)**: Damit alle 12 Trigger im neuen Home-Assistant-2026-Automationseditor nicht nur im globalen Integrationsmenü, sondern auch direkt in der Raum-/Geräteansicht erscheinen (analog zu `Auswahl → Dropdown-Auswahl geändert`), nutzen alle Einträge nun `target:` für `smart_climate_scheduler`-Geräte und deren `climate`-Entität.
- **Vollständige Target-Auflösung & sicherere Imports in `trigger.py`**: Unterstützt neben `device_id` nun auch `entity_id`, `area_id`, `floor_id` und `label_id` (sowie `options.device_id` abwärtskompatibel); reine Typing-Aliase (`TriggerActionRunner`, `TriggerConfig`, `TriggerNotTriggeredReporter`) wurden unter `TYPE_CHECKING` verschoben, damit der Import unter jeder HA-2026-Version robust lädt.
- **Übersetzungen bereinigt**: Veraltete `fields.device_id`-Einträge unter `triggers` wurden aus `strings.json` und allen 7 Sprachen entfernt (Hassfest-Konformität).

## v4.2.0 – Moderne Home-Assistant-Trigger (trigger.py & triggers.yaml)

- **12 moderne Integrationstrigger für den neuen HA-2026-Automationseditor (`trigger.py` & `triggers.yaml`)**: Alle 12 Ereignisse (`preheat_started`, `preheat_ended`, `cooldown_started`, `cooldown_ended`, `override_started`, `override_ended`, `preset_changed`, `window_pause_started`, `window_pause_ended`, `anomaly_detected`, `anomaly_cleared`, `profile_changed`) stehen nun als eigenständige Home-Assistant-Trigger (`smart_climate_scheduler.<trigger>`) mit optionalem Raum-/Gerätefilter (`device_id`, einzeln, mehrfach oder leer für alle Räume) bereit.
- **Eigene Trigger-Icons (`icons.json`) & vollständige Übersetzungen**: Sämtliche Trigger besitzen passende Material-Design-Icons in `icons.json` sowie vollständige Namen, Beschreibungen und Feldtexte unter `triggers` in `strings.json` und allen 7 Sprachen (`de`, `en`, `es`, `fr`, `it`, `nl`, `pl`).
- **Bestehende Device-Trigger & Event-Bus bleiben erhalten**: `device_trigger.py` bleibt kompatibel bestehen und markiert Einträge nun explizit als primär (`metadata.secondary: false`) mit `CONF_PLATFORM` aus `homeassistant.const`; `smart_climate_scheduler_event` bleibt unverändert.

## v4.1.1 – Brenner-Takte & Debug-Sensor vollständig entfernt

- **Rückstandsfreie Entfernung von Brenner-Takte & Debug-Sensor**: Die beiden Diagnose-Sensoren `sensor.<raum>_brenner_takte` (`burner_cycles.py`) und `sensor.<raum>_diagnose` (`debug.py`) sowie die zugehörige Option `enable_debug_sensor`, ungenutzte `burner_group_info`-Diagnosefelder, Entity-Slug-Einträge und sämtliche Übersetzungsschlüssel in `strings.json` und allen 7 Sprachen (`de`, `en`, `es`, `fr`, `it`, `nl`, `pl`) wurden vollständig entfernt.
- **Automatische Migration beim Start & Reload**: Bereits angelegte Entitäten (`sensor.*_debug`, `sensor.*_burner_cycles`) werden beim Start automatisch aus der Home-Assistant-Entity-Registry entfernt; veraltete `burner_cycle_stats`-Einträge im Speicher (`ClimateSchedulerStorage`) sowie `enable_debug_sensor`-Schlüssel in `entry.data`/`entry.options` werden nahtlos bereinigt.
- **Anomalie-Wächter bleibt unverändert erhalten**: `binary_sensor.<raum>_anomalie`, sämtliche Anomalie-Einstellungen, die Logik in `anomaly.py` sowie die Anomalie-Device-Trigger (`anomaly_detected` / `anomaly_cleared`) bleiben vollständig bestehen.

## v4.1.0 – Device Trigger für Automationen

- **12 native Device Trigger (`device_trigger.py`)**: Alle Raum-Geräte bieten in der Home-Assistant-Automations-UI direkt unter **„Wenn → Gerät“** Event-basierte Auslöser für Vorheizen (`preheat_started`/`preheat_ended`), Abkühlen (`cooldown_started`/`cooldown_ended`), Overrides (`override_started`/`override_ended`, inkl. Quelle `climate_manual` vs. `schedule_or_service`), Preset-Wechsel (`preset_changed`), Fensterpause (`window_pause_started`/`window_pause_ended`), Anomalien (`anomaly_detected`/`anomaly_cleared`) sowie Zeitplanprofil-Wechsel (`profile_changed`).
- **Einheitlicher Event-Bus (`smart_climate_scheduler_event`)**: Zentrales `events.py`-Modul überwacht Zustandsübergänge über eine ruhige Start-Baseline (keine Fehl-Events bei HA-Start/Reload) und liefert strukturierte Nutzdaten (`device_id`, `type`, `entry_id`, `room_name` sowie kontextspezifische Felder wie `preset`, `target_temp`, `override_id`, `reason` oder `primary_type`).
- **Vollständige Übersetzungen & Manifest-Compliance**: `device_automation` in `manifest.json` (`after_dependencies`) ergänzt sowie sämtliche Trigger-Bezeichnungen in `strings.json` und allen 7 Sprachen (`de`, `en`, `es`, `fr`, `it`, `nl`, `pl`) gepflegt.

## v4.0.6 – ±10 %-Ausreißerbegrenzung in der Ratenmatrix & kompaktere Dokumentation

- **Strengere Ausreißerbegrenzung (`MAX_MATRIX_ADJUSTMENT_RATIO = 0.10`)**: Pro Lernschritt darf ein neuer Aufheiz- oder Abkühlmesswert den gespeicherten Außentemperatur-Cluster in der Thermik-Matrix maximal um **±10 %** (zuvor ±15 %) verschieben.
- **Verschlankte & bereinigte `README.md`**: Entfernt doppelte Beschreibungen, fasst Kernfunktionen, Entitäten und Aktionen in kompakten Tabellen zusammen und gleicht die Matrix-Begrenzung (`±10 %`) sowie aktuelle Bezeichnungen ab.

## v4.0.5 – Eigener Store für Zeitpläne & Presets, Fahrenheit-Unterstützung & HACS-Compliance

- **Eigener Speicher (`Store`) für Zeitpläne, Profile & Presets (Haushaltsmitglieder)**: `profiles`, `active_profile`, `schedule` und `custom_presets` werden nicht mehr im `ConfigEntry`, sondern im eigenen Integrations-Store (`ClimateSchedulerStorage`) verwaltet und beim Start automatisch (inkl. `MappingProxyType`-sicherer Übernahme sowie Wiederherstellung aus noch vorhandenen `ConfigEntry`-Einträgen) migriert. Damit können auch nicht-administrative Haushaltsmitglieder Zeitpläne, Profile und eigene Presets direkt über die Lovelace-Karten sowie die zugehörigen WebSocket-Kommandos (`save_day_slots`, `copy_day_slots`, `manage_profile`, `save_custom_presets`) ohne Integrations-Reload bearbeiten.
- **Vollständige Unterstützung für Fahrenheit-Installationen (`°F`)**: Raumtemperatursensoren, physische TRVs (`current_temperature`, `temperature`, `climate.set_temperature` inkl. ganzzahliger Schrittweiten-Erkennung), Außensensoren, stündliche Wettervorhersagen, der externe TRV-Sync (`number.set_value` inkl. `°C`/`°F`-Attributerkennung), der Anomalie-Wächter und beide Lovelace-Karten konvertieren automatisch zwischen Home-Assistant-Anzeigeeinheit und interner `°C`-Logik.
- **Bereinigung von Config-Entry-Update-Flags, HACS-Metadaten & Dokumentation**: Verhindert hängende `_updating_from_*`/`_skip_next_update_listener_sync`-Flags bei unverändertem `async_update_entry` (`False`), hebt `hacs.json` auf Home Assistant `2026.11.0` an und aktualisiert `README.md` auf aktuelle Action-Namen (`reset_idle_correction_learning`), den optionalen TRV-Temperatur-Sync sowie `smart_climate_scheduler.zip`.

## v4.0.4 – Zeitbasierte EMA-Glättung für Raumtemperatur und TRV-Sync

- **Konfigurierbare zeitbasierte EMA-Raumtemperaturglättung (`room_temp_ema_minutes`)**: Im Einrichtungsassistenten und unter *Geräte & Sensoren* lässt sich pro Raum eine Zeitkonstante von `0–60` Minuten (`0` = deaktiviert) für einen kontinuierlichen zeitbasierten Tiefpassfilter (`α = 1 - exp(-Δt / (τ · 60))`) festlegen – übersetzt in allen 7 Sprachen.
- **Beruhigte Hysterese & externer TRV-Abgleich**: Regelung, Hysterese-Schaltung, Vorheiz-/Abkühlbewertung, virtuelles Raumthermostat sowie der externe TRV-Temperatur-Sync (`number.*` inkl. Vorab-Filter) nutzen den EMA-geglätteten Wert; der minütliche Hintergrund-Tick führt die Konvergenz auch ohne neue Sensor-Events nahtlos weiter.
- **Transparente Diagnose-Attribute & unverfälschte Lernwerte**: Der ungemittelte Rohwert bleibt als Diagnoseattribut (`raw_current_temperature` bzw. im Debug-Sensor) erhalten; Aufheiz-/Abkühlraten-Messung sowie der Anomalie-Wächter arbeiten weiterhin direkt auf den Rohdaten.

## v4.0.3 – Zuverlässige Fenstererkennung während Home-Assistant-Neustarts

- **Fenster-Entprellung unabhängig von TRV-Verfügbarkeit beim Start**: Fensteröffnungen während eines Neustarts werden jetzt auch dann sofort erfasst und der Öffnungs-Timer gestartet, wenn die Thermostate (`climate.*`) beim Booten kurzzeitig noch `unavailable` sind.
- **Toleranter Debounce-Timer & Auto-Nachführung**: Kleine Taktabweichungen zwischen Event-Loop-Timer und Monoton-Uhr (`call_later`) können ablaufende Fenster-Timer nicht mehr verschlucken; abgelaufene oder verpasste Fensterwechsel werden zusätzlich automatisch beim minütlichen Tick nachgeholt.
- **Saubere Initialisierung bei verzögerten Sensoren & Reloads**: Sind alle Fenstersensoren beim allerersten Start noch `unavailable`, bleibt der Entpreller bis zur ersten gültigen Meldung uninitialisiert, und bereits laufende HA-Instanzen starten die Raum-Synchronisation nach einem Reload sofort.

## v4.0.2 – Persistenter Fensterstatus über Home-Assistant-Neustarts

- **Fenster-Offen-Zustand überlebt Neustarts (`window_open` & Verzögerungstimer)**: Der wirksame Fensterstatus (`window_state` inkl. `effective_open`, `saved_hvac_modes` sowie laufender Öffnungs-/Schließverzögerung samt Ablaufzeitpunkt) wird nun im Raum-Speicher persistiert und beim Start von Home Assistant direkt wiederhergestellt.
- **Schutz vor Start-Fehlzuständen**: Temporär noch nicht verfügbare Fenstersensoren (`unavailable`/`unknown`) während des Home-Assistant-Starts setzen einen aktiven Fenster-Offen-Zustand nicht mehr zurück. War ein Fenster ohne gespeicherten Zustand bereits länger als die eingestellte Öffnungsverzögerung geöffnet (`last_changed`), greift `window_open = true` ebenfalls sofort ohne erneute Wartezeit.

## v4.0.1 – Bidirektionale Idle-Korrektur (Heiz- & Idle-Richtung)

- **Bidirektionale Idle-Korrektur (Umbenennung von Kickstart → Idle-Korrektur)**: Die bisherige Ventil-Kickstart-Logik heißt nun überall einheitlich **Idle-Korrektur** (`idle_correction_*`) und korrigiert jetzt beide Richtungen automatisch:
  - **Heiz-Richtung (`heating`)**: Bleibt ein physisches TRV bei Heizbedarf im Leerlauf, wird der Sollwert schrittweise in `+0,1 K`-Schritten angehoben, bis das Ventil öffnet, und der nötige Halte-Offset (`hold_offset`) selbstlernend ermittelt.
  - **Idle-Richtung (`idle`)**: Wechselt das Raumthermostat auf `idle`, sendet der Scheduler zunächst den regulären Sollwert (`base_target_temp`), wartet 60 Sekunden und senkt den TRV-Sollwert danach bei Bedarf in `-0,1 K`-Schritten ab, bis das physische Ventil ebenfalls auf `idle` wechselt – inklusive Selbstlernen von `close_offset`, `close_hold_offset` und sanftem Abwärtstest nach 3 stabilen Zyklen.
- **Einheitliche Benennung & nahtlose Migration**: Konfigurationsfeld (`idle_correction_boost`), Service (`smart_climate_scheduler.reset_idle_correction_learning`), Diagnose-Attribute (`idle_correction_trv_profiles`, `idle_correction_heating_devices`, `idle_correction_devices`) und API-Felder wurden vollständig auf `idle_correction_*` umgestellt. Bestehende Einstellungen (`kickstart_boost`) und gelernte Ventilprofile (`kickstart_trv_profiles`) werden beim Start automatisch migriert.

## v4.0.0 – Universelle Thermostat-Steuerung ohne Better Thermostat, strikte Entity-Picker & Minuten-Verzögerungen

- **Vollständig universelle Direkttemperatur-Steuerung (ohne Better Thermostat)**: Sämtliche Abhängigkeiten und Bezüge zu *Better Thermostat* (`better_thermostat` in `manifest.json`, `control_mode`, `climate.set_preset_mode`, `tolerance_entity`, `bt_preset_*_temperatures`, `external_temp_ema`) wurden entfernt. Smart Climate Scheduler steuert nun universell beliebige Home-Assistant-Thermostate (z. B. Zigbee2MQTT, ZHA, Matter, Homematic, Z-Wave, Shelly TRV) direkt über `climate.set_temperature` und `climate.set_hvac_mode` (`heat` / `off`).
- **Eigene Raum-Presets & synchronisierte Thermostat-Gruppen**: Jeder Raum verwaltet seine komplett eigene Preset-Liste (`custom_presets` mit Name, Zieltemperatur und Farbe) im Options-Flow oder direkt inline in der Lovelace-Karte und regelt beliebig viele verknüpfte `climate.*`-Entitäten synchron als Gruppe.
- **Rein interne SCS-Hysterese & opportunistisches Mitheizen per Pro-Ventil-Kickstart**: Hysterese (`fallback_tolerance`) und opportunistisches Mitheizen arbeiten komplett autark innerhalb des Smart Climate Scheduler – ohne externe Toleranz-Entität. Bei laufendem Brenner hebt SCS den Sollwert pro Ventil individuell an (`kickstart_boost` oder Raum-Hysterese, mit automatischer stufenweiser Eskalation um `+0,5 K` bei trägen TRVs bis max. `+3,0 K`) und stellt den regulären Zielwert für jedes Ventil direkt nach eigener Ventilöffnung (`hvac_action=heating`), Brenner-Aus oder Fensteröffnung wieder her.
- **Strikte Entity-Picker im Config- & Options-Flow**: Raum- und Außentemperatursensoren filtern nun strikt auf `sensor` mit `device_class=temperature`; Fenster- und Türkontakte filtern strikt auf `binary_sensor` mit `device_class=window` oder `device_class=door`.
- **Fenster-/Tür-Verzögerungen in ganzen Minuten**: Die getrennten Reaktionszeiten für Öffnen und Schließen werden nun übersichtlich in ganzen Minuten konfiguriert (`window_open_delay_minutes`, Standard **1 Min**, und `window_close_delay_minutes`, Standard **2 Min**; Bereich `0–60 Min`).
- **Automatische Migration von v3 auf v4.0.0**: Bestehende Config-Entries (`VERSION < 4`) werden beim Upgrade automatisch migriert (`climate_entity` → `climate_entities`, Standard-`custom_presets` anlegen, Sekunden-Verzögerungen in Minuten umrechnen, entfernte `control_mode`- und `tolerance_entity`-Felder sowie veraltete Storage-Reste bereinigen).
- **Übersichtskarte & Beschriftungen verbessert**: Schnell-Override in der Multi-Raum-Übersichtskarte übernimmt zuverlässig das angezeigte Preset (z. B. *Komfort* statt *Boost*), die Einstellung *„Vorheizen trotz Abwesenheit“* wurde präzisiert und alle Karten sowie Übersetzungen auf v4.0.0 bereinigt.
- **Verpflichtende Raum-Climate-Entität (`climate.<raum>_thermostat`) ersetzt Automatik-Schalter & Heizbedarf-Sensor**: Pro Raum wird ab v4.0.0 standardmäßig eine native Home-Assistant-Thermostat-Entität (mit moderner `native_*`-API ohne HA-2027.11-Deprecations) als reiner Raum-Wrapper angelegt – der frühere `switch.<raum>_automatik` sowie `binary_sensor.<raum>_heizbedarf` entfallen vollständig und werden beim Upgrade automatisch aus der Home-Assistant-Entity-Registry entfernt. Neu angelegte Räume starten sicher im Modus `off` (ausgeschaltet).
- **Soll-Zustand `hvac_action` & aktive Kickstarter-Absicherung für alle Raum-TRVs**: Die Raum-Climate-Entität meldet über `hvac_action` exakt den Soll-Zustand des Raums (`off` bei Raummodus `off` oder aktiver Fensterpause, `heating` bei aktivem Heizbedarf bzw. innerhalb des Hysterese-Heizzyklus, `idle` bei erreichter Zieltemperatur). Solange `hvac_action = heating` ist, stellt Smart Climate Scheduler in `auto` und `heat` sicher, dass alle physischen Thermostate des Raums aus `off` geholt und auf Heizbetrieb gebracht werden – bleiben einzelne Ventile trotz Bedarf im Leerlauf (`idle`/`off`), greift automatisch die stufenweise Kickstarter-Eskalation (`+0,5 K` Schritte bis `+3,0 K`), bis das Ventil öffnet.
- **Manueller Temperatur-/Preset-Override im `auto`-Modus**: Eine manuelle Zieltemperatur- oder Preset-Änderung an `climate.<raum>_thermostat` im Modus `auto` legt automatisch einen temporären Override bis zum nächsten regulären Zeitplan-Wechsel an; im Modus `heat` wird dauerhaft manuell geheizt (inkl. Fensterpause und Zwei-Punkt-Hysterese).
- **3-Wege-Moduswahl (`Auto` | `Heizen` | `Aus`) & 3-Zustands-Heizanzeige in beiden Lovelace-Karten**: Einzelraum-Timeline-Karte und Multi-Raum-Übersichtskarte steuern jeden Raum sowie Sammelaktionen nun direkt über die drei Modi `Auto`, `Heizen` und `Aus` (`smart_climate_scheduler/set_climate_mode`) und zeigen den Live-Soll-Zustand (`Heizt`, `Heizt nicht`, `Aus`) an.
- **Bereinigte ENUM-Optionen am Zeitplan-Sensor**: `sensor.<raum>_zeitplan` listet unter `options` nur noch `none` sowie die tatsächlich konfigurierten eigenen Raum-Presets (keine doppelten/ungenutzten Alt-Presets wie `home` neben `zuhause` oder `activity`).
- **Overrides: Vorheizen immer aktiv, Auskühlen immer inaktiv**: Geplante Overrides erlauben grundsätzlich Vorheizen (sofern global aktiviert), während aktive Overrides niemals vorzeitig vor ihrem Ende auskühlen.
- **Aufgeteilter 4-Schritte-Einrichtungsassistent & Kategorie-Menü im Options-Flow**: Config-Flow (4 geführte Schritte) und Options-Flow (Einstellungen-Untermenü mit direktem Speichern) gliedern alle Optionen übersichtlich in *Raum & Geräte*, *Fenster & Türen*, *Thermik, Wetter & Regelung* sowie *Anwesenheit & Diagnose* (in allen 7 Sprachen).
- **Service `remove_override` löscht ohne `override_id` alle Overrides des gewählten Raums**: Das Feld `override_id` ist nun optional – wird es leer gelassen, werden sämtliche aktiven und geplanten Overrides genau für den ausgewählten Raum (`config_entry`) gelöscht.

## v3.4.0 – Direkttemperatur-Modus, eigene 0,1 °C-Presets, Thermostat-Gruppen & Fenster-Verzögerung

- **Optionaler Direkttemperatur-Modus (unabhängig von Better Thermostat)**: Pro Raum lässt sich nun zwischen dem klassischen **Preset-Modus (`preset`)** und dem neuen **Direkttemperatur-Modus (`direct_temperature`)** wählen. Im Direkttemperatur-Modus steuert der Scheduler Thermostate direkt über `climate.set_temperature` und `climate.set_hvac_mode` (`heat` / `off`), ohne `climate.set_preset_mode` aufzurufen.
- **Komplett freie eigene Preset-Liste in 0,1 °C-Schritten (`custom_presets`)**: Im Direkttemperatur-Modus definiert jeder Raum eine eigene Preset-Liste (`Name`, `Temperatur` in **0,1 °C-Schritten** von `5,0` bis `30,0 °C`, `Farbe`), verwaltbar sowohl über die Options-Flow-Schritte als auch direkt inline über das Einstellungs-Popover der Lovelace-Karte (`smart_climate_scheduler/save_custom_presets`) – inklusive sicherem Fallback-Remapping gelöschter Presets.
- **Synchronisierte Thermostat-Gruppen (`climate_entities`)**: Pro Config-Entry können beliebig viele `climate.*`-Entitäten konfiguriert und synchron gesteuert werden (Delta-Synchronisation pro Gerät; fällt ein einzelnes Thermostat aus, werden die übrigen Thermostate der Gruppe nahtlos weiter geregelt).
- **Optionaler externer Raumtemperatursensor (`room_temp_sensor`)**: Ein gewählter externer `sensor.*` speist ausschließlich die interne SCS-Thermik (Vorheizen, Auskühlen, Hysterese-Abschaltung, opportunistisches Mitheizen und Anomalie-Wächter), ohne Kalibrierungswerte an die Thermostate zu senden; ist kein Sensor gesetzt, nutzt SCS den Mittelwert der verfügbaren Gruppenthermostate.
- **Optionale Fenstersensoren mit separater Auf-/Zu-Verzögerung**: Zusätzliche `binary_sensor.*`-Fensterkontakte (kombiniert mit nativen TRV-Attributen `window_open`/`door_open`) nutzen getrennt konfigurierbare Reaktionszeiten für **Öffnen (`window_open_delay_seconds`)** und **Schließen (`window_close_delay_seconds`)** von `0–600 s`, sichern den vorherigen `hvac_mode` pro Thermostat beim Pausieren auf `off` und stellen ihn nach dem Schließen sauber wieder her.
- **Lovelace-Karten & Live-Simulator erweitert**: Beide eingebetteten Karten zeigen Modus, Gruppenstatus (inkl. Einzelthermostat-Drawer), Temperatursensor-Quelle, laufende Fenster-Countdowns und eigene `0,1 °C`-Presets mit ihren individuellen Farben in allen 7 Sprachen.

## v3.3.1 – Deterministische Start-Reihenfolge & sicherer HA-Boot-Sync

- **Umfassende Start-Reihenfolge via `after_dependencies`**: In `manifest.json` sind nun alle gängigen Thermostat-, Funk-/Geräte-, Wetter- sowie Präsenz- und Kalender-Integrationen (`better_thermostat`, `versatile_thermostat`, `climate`, `mqtt`, `zha`, `zwave_js`, `homematicip_local`, `matter`, `esphome`, `shelly`, `weather`, `person`, `zone`, `workday`, `calendar` u. v. m.) als optionale `after_dependencies` hinterlegt – Home Assistant lädt diese beim Start zuerst und ignoriert nicht installierte Integrationen automatisch.
- **Erste aktive Schaltung erst nach vollständigem Home-Assistant-Start (`EVENT_HOMEASSISTANT_STARTED`)**: Während der laufenden Boot-Phase (`starting`) werden aktive Thermostat-Schaltbefehle, Toleranz-Wiederherstellung und der initiale Wettervorhersage-Abruf zurückgehalten und unmittelbar nach Abschluss des HA-Starts sauber ausgeführt (im laufenden Betrieb/Reload greifen Änderungen weiterhin sofort; die 90-Sekunden-Karenzzeit für verzögerte Funkgeräte bleibt erhalten).
- **Anomalie-Wächter & Stabilitäts-Feinschliff**: Der Anomalie-Wächter wartet bei nicht verfügbaren Entitäten (`unavailable`/`unknown`) nun erst **5 Minuten** ab, bevor ein Ausfall-Alarm ausgelöst wird (kurze Funk- oder Reload-Aussetzer erzeugen keinen Fehlalarm mehr). Zudem wurde der minimale Temperaturanstieg für „Keine Erwärmung“ auf **+0,05 °C** verfeinert, der `EVENT_HOMEASSISTANT_STARTED`-Listener threadsicher mit `@callback` dekoriert und sauber ohne `ValueError` bereinigt sowie in der Übersichtskarte **„Manuelle Reihenfolge“** inklusive fokusstabilem Karten-Editor ergänzt.

## v3.3.0 – Anomalie- & Hardware-Wächter (brenner-sensitiv)

- **Brenner-sensitive Heizüberwachung („Keine Erwärmung“)**: Erkennt automatisch, wenn ein Thermostat über den konfigurierbaren Schwellwert (Standard: **45 Minuten**, 0–240 Min. im Config- & Options-Flow anpassbar) aktiv heizt, die Temperatur jedoch nicht um mindestens `+0,05 °C` steigt – bei konfiguriertem zentralem Brenner-Sensor (`heating_active_sensor`) strikt erst dann, wenn auch der Brenner tatsächlich aktiv ist (bei Nachtabsenkung/Brenner-Aus erfolgt kein Fehlalarm, ebenso bei geöffnetem Fenster).
- **Thermostat-Ausfall & eingefrorener Temperatursensor**: Meldet `unavailable`/`unknown` am Thermostat (nach Ablauf der 90s-Start-Karenzzeit) sowie eingefrorene Sensoren (`>= 180 Min.` unveränderte Temperatur bei Heizbedarf bzw. `last_updated`, oder `>= 360 Min.` im Leerlauf).
- **Neuer Diagnose-Problem-Sensor (`BinarySensorDeviceClass.PROBLEM`)**: Stellt pro Raum eine lokalisierte Diagnose-Entität (`_anomaly` / `_anomalie`) inklusive Brenner-Kontext, Heizdauer ohne Anstieg, `ΔT` und Entity-Registry-Synchronisation bereit.
- **Lovelace-Warnbadge & Übersichtskarten-Filter**: Beide eingebetteten Karten (`smart-climate-scheduler-card` & `smart-climate-scheduler-overview-card`) zeigen Live-Warnbadges (`⚠️`), Detailbanner und einen eigenen `Warnungen`-Filter inklusive Prioritäts-Sortierung in allen 7 Sprachen.
- **Manuelle Raum-Sortierung & stabiler Karten-Editor**: In der Multi-Raum-Übersichtskarte steht nun zusätzlich die Sortieroption **„Manuelle Reihenfolge“** (`default_sort: custom` + `room_order`) bereit – die gewünschte Reihenfolge lässt sich im Karten-Editor direkt per **▲ / ▼** oder **Drag-&-Drop (⋮⋮)** festlegen. Zudem wurde ein Fokus-Verlust beim Tippen von Karten- und Raumnamen in beiden Karten-Editoren behoben (keine unnötigen Re-Renders bei laufenden Home-Assistant-Zustandsupdates) sowie ein Fehler beim Entladen des bereits ausgelösten `EVENT_HOMEASSISTANT_STARTED`-One-Time-Listeners (`Unable to remove unknown job listener`) beseitigt.

## v3.2.0 – Multi-Raum Sammelaktionen, Filter & Sortierung

- **Filter- & Sortierleiste in der Multi-Raum-Übersichtskarte (`custom:smart-climate-scheduler-overview-card`)**: Räume lassen sich direkt über Schnellfilter mit Live-Zählern (**Alle**, **Automatik An**, **Heizt / Thermik**, **Override**) eingrenzen sowie nach **Name (A–Z)**, **Aktive Phase zuerst** oder **Größte Abweichung (ΔT)** sortieren (Standard-Filter und -Sortierung auch im Karten-Editor konfigurierbar).
- **Sammelaktionen für gefilterte Räume**: Direkt aus dem Kartenkopf lassen sich **Alle Automatik An/Aus**, **Sammel-Override** (Preset + Dauer), **Aktive Overrides stoppen** sowie **gemeinsame Zeitplan-Profile** auf alle aktuell angezeigten Räume gleichzeitig anwenden.
- **Robuste Entity-Registry-Auflösung & `entry_id`-Steuerung**: Automatik-Schalter, Zeitplan-Sensor und Profil-Auswahl werden per `unique_id` aus der Home-Assistant-Entity-Registry aufgelöst und Einzel- sowie Sammel-Schaltungen der Automatik laufen direkt über `entry_id` (`smart_climate_scheduler/set_automation`), sodass auch umbenannte Entitäten jederzeit zuverlässig funktionieren.
- **7-Sprachen-Lokalisierung & Live-Simulator**: Vollständige Übersetzungen aller Filter-, Sortier- und Sammelaktions-Texte sowie interaktive Live-Vorschau beider Lovelace-Karten im Web-Tab.

## v3.1.0 – Konfigurierbare Abwesenheits-Presets, Live-Thermik-Vorschau & Multi-Raum-Übersicht

- **Konfigurierbares `away`- und `away_near`-Preset pro Raum**: Im Config- und Options-Flow lassen sich nun getrennte Ziel-Presets für „Unterwegs (nah)“ (`away_near_preset`, Standard `eco`) und „Abwesend“ (`away_preset`, Standard `away`) je Raum festlegen und live über `debug_info.settings` einsehen.
- **Live-Vorschau für Vorheizen & Auskühlen auf der 24h-Zeitleiste**: Für den heutigen Tag stellt die Timeline-Karte berechnete Vorheiz- und Auskühl-Fenster direkt als gestreifte Vorschau-Segmente inklusive Tooltip auf der Zeitleiste dar (über den Karten-Editor ein-/ausschaltbar).
- **Neue Multi-Raum-Übersichtskarte (`custom:smart-climate-scheduler-overview-card`)**: Eigenständige Lovelace-Karte mit Raumauswahl (leer = alle Räume), Ist-/Soll-Temperatur, aktivem Preset, Phasen-Badge, kompakter 24h-Mini-Zeitleiste, direktem Automatik-Schalter sowie per Klick aufklappbarer Mini-Steuerung (nächste Aktion, Profilwechsel & Schnell-Override).

## v3.0.1 – Home Assistant 2026.12 Kompatibilität & OptionsFlow-Fix

- **Kompatibilität mit Home Assistant 2026.10–2026.12 (`DeviceEntry.config_entry_id`)**: Bei der Auflösung von `device_id`- und `area_id`-Service-Zielen wird ausschließlich `device.config_entry_id` genutzt, sobald das Attribut existiert (auch wenn es `None` ist) – das abgekündigte Property `DeviceEntry.config_entries` wird nicht mehr berührt.
- **Kein Doppel-Reload im Options-Flow**: Beim Speichern über den Options-Flow wird `entry.data` nur noch bei tatsächlichen Änderungen aktualisiert und ein verfrühter Zwischen-Reload im `update_listener` unterdrückt, sodass genau ein sauberer Integrations-Reload erfolgt.
- **Bereinigung für Home Assistant 2025.1+**: Die Mindestversion in `hacs.json` wurde auf `2025.1.0` angehoben und der entfernte `hass.http.register_static_path`-Fallback zugunsten von `async_register_static_paths` entfernt.

## v3.0.0 – Eingebettete 24h-Timeline Lovelace-Karte & Toleranz-Steuerung

### 🎨 Neue interaktive 24h-Timeline Lovelace-Karte (`custom:smart-climate-scheduler-card`)
Die Integration bringt nun eine **direkt eingebettete Custom Lovelace Card** mit, die beim Start von Home Assistant automatisch als Frontend-Modul (`/smart_climate_scheduler_files/smart-climate-scheduler-card.js`) registriert wird – eine manuelle Einrichtung von Dashboard-Ressourcen ist nicht erforderlich.

- **Einfache Auswahl per `config_entry`**: Im visuellen Karten-Editor (und per `getStubConfig`) wird direkt das gewünschte **Raum-Config-Entry** ausgewählt – stabil auch bei umbenannten Entitäten.
- **24h-Zeitleiste & Wochentag-Tabs (Mo–So)**: Farblich nach Preset (`comfort`, `eco`, `home`, `sleep`, `boost`, `away`) abgesetzte Zeitblöcke inklusive Live-Zeitmarker.
- **Klick & Drag-&-Drop Bearbeitung**: Auf freie Fläche klicken, um neue Slots anzulegen; linke/rechte Ränder ziehen oder Blöcke verschieben (konfigurierbares 5-, 15- oder 30-Minuten-Raster).
- **Inline-Slot-Inspektor**: Startzeit, Endzeit, Preset sowie **„Vor Start vorheizen“** und **„Vor Ende auskühlen“** direkt pro Slot umschalten und speichern.
- **Tag kopieren**: Tagespläne mit einem Klick auf Mo–Fr, Sa–So oder einzelne Wochentage übertragen.
- **Profile, Automatik & Schnell-Override direkt auf dem Dashboard**: Zeitplan-Profile wechseln, anlegen, umbenennen oder löschen, Raum-Automatik schalten sowie temporäre Overrides (Preset + Dauer) starten oder vorzeitig beenden.
- **Nahtlose WebSocket-Synchronisation**: Änderungen aus der Lovelace-Karte werden sofort gespeichert und aktiv angewendet, ohne die Integration neu zu laden (`smart_climate_scheduler/list_entries`, `get_schedule`, `save_day_slots`, `copy_day_slots`, `manage_profile`).

### 🔥 Better Thermostat Toleranz-Steuerung & Zwei-Punkt-Fix
- **Toleranz-Entität (`number.*`)**: Automatische Erkennung über das verknüpfte Thermostat-Gerät (oder optionale manuelle Auswahl im Config-/Options-Flow).
- **Opportunistisches Mitheizen mit 0 K Toleranz**: Bei aktivem Brenner, aktiver Automatik & Mitheizen sowie geschlossenen Fenstern wird der Originalwert der Toleranz persistent gesichert, auf `0` gesetzt und sofort wiederhergestellt, sobald `hvac_action` auf `heating` springt (inkl. Sicherheits-Wiederherstellung bei Brenner-Aus, Fenster-Offen oder Neustart).
- **Zweipunkt-Regelung**: `tolerance = 0` wird korrekt ausgewertet und Änderungen an der verknüpften Toleranz-Entität lösen unmittelbar eine Neubewertung (inkl. Umschalten auf `heat`) aus.
- **Vorheiz-Haltephase bei früher Zielerreichung**: Wird während des aktiven Vorheizens die Zieltemperatur bereits vor Slot-Start erreicht, schaltet der Vorheizen-Sensor auf `Aus` und das Lernen endet, das Ziel-Preset wird jedoch sauber bis zum Slot-Beginn gehalten statt auf das vorherige Preset zurückzufallen (inkl. Beachtung von `Vorheizen ignoriert Abwesenheit`).
- **90s-Start-Karenzzeit für verzögerte Thermostate & Brenner-Sensoren**: Während des Hochfahrens von Home Assistant und für 90 Sekunden nach `EVENT_HOMEASSISTANT_STARTED` werden noch nicht bereite Thermostate (z. B. Better Thermostat) und Heizungs-Sensoren nur auf `DEBUG` protokolliert; sobald die Entität bereit ist, greift der Zeitplan sofort, und erst nach Ablauf der 90 Sekunden werden dauerhaft fehlende/nicht verfügbare Entitäten als `WARNING` gemeldet.

## v2.5.0 – Better Thermostat Toleranz-Entität & 0-K-Mitheizen

- Automatische Geräteerkennung der `number.*`-Toleranz-Entität von Better Thermostat (mit optionaler manueller Auswahl im Config-/Options-Flow).
- Persistentes Sichern und temporäres Setzen der Toleranz auf `0` K bei aktivem Brenner und geschlossenen Fenstern, mit Wiederherstellung beim Wechsel auf `heating`.
- Korrektur der Zwei-Punkt-Regelung bei `tolerance = 0` sowie direkte Überwachung von Toleranzänderungen.

## v2.4.9 – Vorheizen & Auskühlen separat pro Slot steuerbar

- Jeder Zeitplan-Slot erhält eigene Checkboxen für **„Vor Slot-Start vorheizen“** und **„Vor Slot-Ende auskühlen“** (globale Raum-Schalter bleiben Hauptschalter).
- Eigenes Top-Level-Attribut `profile` am Haupt- und Diagnose-Sensor inklusive Übersetzungen in allen 7 Sprachen.
- Fenster- & Tür-Erkennung (`window_open` / `door_open`) pausiert opportunistisches Mitheizen und bricht aktive Kickstarts sofort ab.
