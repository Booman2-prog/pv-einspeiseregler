# PV-Einspeiseregler – Vorrang für den Volleinspeiser

Regelt zwei Fronius-Wechselrichter so, dass am Netzanschlusspunkt die vereinbarte Einspeise-
leistung (Pav,e, z. B. 40 kW) eingehalten wird – **schneller als die Pav,e-Abschaltung (K3) des
ZIEHL EFR4002IP**. Der Volleinspeiser hat Vorrang, geregelt wird die Überschuss-Anlage.
Hausverbrauch und Batterieladung des Überschuss-Wechselrichters bleiben erhalten.

Läuft auf einem Raspberry Pi, Konfiguration und Bedienung über eine Weboberfläche.

> **Sicherheit:** Dieses Programm ist **keine** zertifizierte Pav,e-Überwachung. Das Relais K3
> des ZIEHL muss als Schutz verdrahtet und eingestellt bleiben – das Programm regelt nur vorher
> ab, damit K3 nicht auslösen muss. Die Abregelung des Netzbetreibers hat immer Vorrang
> (siehe unten).

## Aufbau

```
Netz ── ZIEHL EFR4002IP (Netzanschlusspunkt, Summe beider Anlagen)   ← Hauptmessung (Modbus TCP)
          ├── Zähler Volleinspeisung ── Verto (Volleinspeiser)       ← SunSpec: lesen, nur im Notfall begrenzen
          └── EVU-Zähler Überschuss ── Smart Meter IP ── Haus + Verto Plus + Batterie
                                         ↑ Ersatzmessung              ← SunSpec: wird geregelt
Raspberry Pi: regler.py ──Modbus TCP──> ZIEHL, beide Wechselrichter (+ Smart Meter über den Verto Plus)
              └─> Weboberfläche http://<pi>:5050
```

Funktioniert mit Fronius **Verto / Verto Plus, GEN24 / GEN24 Plus, Tauro** und **Symo / Primo /
Eco mit Datamanager** (SunSpec float oder int+SF, wird automatisch erkannt).

## Regelung

| Begriff | Bedeutung |
|---|---|
| `e` | Einspeisung am Netzanschlusspunkt (ZIEHL) |
| `T` | Ziel = wirksame Pav,e − Reserve (Standard 1,5 kW) |
| wirksame Pav,e | kleinerer Wert aus Einstellung und dem im ZIEHL eingestellten Pav,e |

- **Volleinspeiser:** bleibt frei (keine Begrenzung).
- **Überschuss-WR:** `Grenze = p_ue + (T − e)` = Hausverbrauch + (T − Volleinspeiser).
  - Untergrenze ist der Hausverbrauch → das Haus wird immer aus PV/Batterie versorgt.
  - Hausverbrauch zählt nur bis `haus_max_w` (Standard 10 kW) als Spielraum → ein Lastabwurf
    eines großen Verbrauchers kann die Einspeisung nicht über die K3-Grenze treiben.
  - Runterregeln sofort, Hochregeln mit Rampe (2 kW/s). Geschrieben wird ab 300 W Änderung und
    alle 30 s als Lebenszeichen.
- **Batterie:** Das Energiemanagement des Verto Plus regelt seinen Smart Meter auf 0 und lädt
  zuerst die Batterie. Die AC-Grenze bremst nur die Abgabe ins Netz; PV über der Grenze geht in
  die Batterie (bis zu deren max. Ladeleistung).

### Schutzkette (schneller als K3)

| wann | Aktion |
|---|---|
| sofort (Schutztakt 200 ms, nur ZIEHL lesen) | Überschuss-WR um die Überschreitung + 500 W senken |
| nach 1 s weiter über dem Ziel | Überschuss-WR nur noch Hausverbrauch (Stufe 2) |
| nach 2 s, oder sofort wenn Stufe 2 nichts mehr bringt | Volleinspeiser drosseln (Stufe 3, Notfall) |
| danach | freie Leistung geht zuerst wieder an den Volleinspeiser |

Am Wechselrichter werden Zeitfenster und Rampe (`WinTms`, `RmpTms`) auf 0 gesetzt, damit er
sofort reagiert. Die Konfiguration prüft, dass Stufe 3 vor der kürzesten K3-Auslösezeit greift.

### Ausfälle

| Ausfall | Verhalten |
|---|---|
| ZIEHL (oder misst exakt 0 W, obwohl eingespeist wird – z. B. Wandler fehlen) | Ersatzmessung: Volleinspeiser + Smart Meter |
| ZIEHL und Smart Meter | Überschuss-WR auf festen Rückfallwert (Standard: Pav,e − max. Volleinspeiser ≈ 6,7 kW → auch ohne Verbrauch keine Überschreitung) |
| Überschuss-WR nicht erreichbar | er behält seine letzte Grenze; steigt die Einspeisung, wird der Volleinspeiser geregelt |
| alles außer Volleinspeiser | Volleinspeiser auf Rückfallwert |
| K3 hat abgeschaltet (Relaisstatus oder beide WR gleichzeitig vom Netz) | Grenzen einfrieren, Überschuss-WR nur Hausverbrauch; nach Wiederzuschaltung langsam hoch mit +2 kW Reserve für 10 min (kein erneutes Auslösen) |
| Pi abgestürzt / Programm hängt | Wechselrichter behalten die letzte Grenze (Model 123 ohne Timer – ein Timer würde die Begrenzung nach Ablauf **aufheben**). systemd-Watchdog startet das Programm nach 10 s neu. Schutz: K3. |

Fronius Model 704 (mit Rückfallwert im Wechselrichter) wird erkannt und auf der Diagnoseseite
angezeigt. An den bisher getesteten Geräten (GEN24 FW 1.42.9, Symo) ist es nicht vorhanden; die
Steuerung läuft über Model 123.

### Vorrang des Netzbetreibers

Das Programm schreibt **ausschließlich** die Modbus-Leistungsbegrenzung (SunSpec Model 123).
Fronius verrechnet alle Begrenzungen und nimmt die kleinste – die 60 %-Begrenzung, eine
Steuerbox/EVU-Vorgabe und die dynamische Einspeisebegrenzung können vom Programm nicht
aufgehoben werden. Optional wird ein GPIO-Eingang für das Steuerbox-Signal ausgewertet: ist er
aktiv, werden keine Grenzen erhöht.

## Betriebsarten

| Betriebsart | Regelung | schreibt an WR | Schreibtests |
|---|---|---|---|
| **Automatik** | Regler berechnet Grenzen | ja | gesperrt |
| **Halbautomatik** | Grenzen werden in der Weboberfläche vorgegeben und sofort gesendet (zurückgelesen und bestätigt). Schutz aktiv: Überschreitet die Einspeisung die erlaubte Einspeisung, wird automatisch abgeregelt | ja | gesperrt |
| **Simulation** (Standard beim ersten Start) | Regler rechnet nur und zeigt an | nein | gesperrt |
| **Aus** | keine; vom Programm gesetzte Begrenzungen werden aufgehoben | nein | **nur hier** |

In Simulation und Aus schützt nur noch K3 – die Weboberfläche zeigt das als Warnung.

## Weboberfläche `http://<pi>:5050`

- **Status:** Energiefluss (Netz/ZIEHL, Volleinspeiser, Smart Meter, Überschuss-WR, Haus,
  Batterie mit SoC), Regelzustand mit Begründung („Warum?“), Warnungen und Verlaufsgrafik
  (15 min / 1 h / 6 h / 24 h; ZIEHL, Smart Meter, beide WR, Batterie, Hausverbrauch, Grenzen,
  Pav,e, Ziel, Ereignisse wie K3/Notfall/Tests). Linien per Klick ein-/ausblendbar, CSV-Download.
  Chart.js ist lokal eingebunden – kein Internet nötig.
- **Steuerung:** Betriebsart, Halbautomatik-Vorgaben mit Schieberegler.
- **Konfiguration:** alle Einstellungen (Pav,e, Reserve, IPs/Ports/Unit-IDs, Register, Timeouts,
  Takte, Schutzkette, Rückfallwerte, K3, Steuerbox, Logging, Zugang). Prüfung vor dem
  Speichern, Änderungen wirken sofort, bei IP/Port/Unit-Änderung wird neu verbunden, die vorige
  Version bleibt als `config.json.bak`. „Verbindung testen“ mit noch nicht gespeicherten Werten.
- **Diagnose & Tests:** siehe unten.
- Zugang per Benutzer/Passwort (Passwort wird als Hash gespeichert). **Beim ersten Aufruf ein
  Passwort setzen.**

## Diagnose & Tests

**Lesetests (jederzeit):** Verbindung, SunSpec-Scan (Hersteller, Modell, Firmware, Format, Models,
123/704, Nennleistung, Skalierfaktor, Batterie, Smart Meter), Steuerregister inkl. Erkennung
fremder Steuerung, ZIEHL-Register (eigene Tabelle und SunSpec nebeneinander, Vorzeichen,
Wandler, Pav,e, Programm), Smart-Meter-Suche, Plausibilität (ZIEHL gegen Volleinspeiser + Smart
Meter), Ausfall durchrechnen (ohne zu schreiben).

**Schreibtests (nur in „Aus“):**
- **Leistungsbegrenzung:** WR für eine Dauer auf x % begrenzen. Vorher wird Model 123 gesichert,
  als Sicherheitsnetz der Rückfall-Timer auf Dauer + 60 s gesetzt, danach wiederhergestellt und
  zurückgelesen. Ergebnis: Befehl angenommen (sonst Ursache, z. B. „Steuerung erlauben“ fehlt),
  Reaktionszeit, Überschwingen, Batterie geladen?, Vergleich mit der K3-Zeit. Gesperrt, wenn das
  Gerät von einem anderen Gerät gesteuert wird oder „Schreiben erlaubt“ aus ist. „Abbrechen“ stellt
  sofort wieder her, ebenso ein Wechsel der Betriebsart.
- **Probelauf:** Automatik mit einer virtuellen, kleinen Grenze (z. B. 3 kW) – prüft die ganze
  Regelkette mit echten Geräten. Optional **Lastabwurf-Test**: Grenze springt nach x s auf einen
  kleineren Wert, gemessen wird, wie lange die Einspeisung darüber liegt. Danach automatisch „Aus“.

Die letzten 20 Ergebnisse stehen auf der Seite und als JSON-Download (Inbetriebnahme-Doku).

## Ausprobieren auf dem PC (ohne Geräte)

```bash
pip install flask
python demo.py              # öffnet http://localhost:5050
python demo.py --schnell    # Zeitraffer: ein "Tag" in 2 Minuten
python demo.py --port 5051  # falls 5050 belegt ist
```

Die Demo startet simulierte Geräte (ZIEHL, Verto, Verto Plus mit Batterie und Smart Meter) als
Modbus-Server auf dem PC und das Programm dagegen. Sonne, Wolken und wechselnder Hausverbrauch
mit Lastsprüngen werden simuliert, die Anlage reagiert auf die geschriebenen Grenzen. Alle
Seiten und Tests der Weboberfläche funktionieren; an echte Wechselrichter wird nichts gesendet.
Die eigene `config.json` wird nicht verwendet.

## Webserver-Port

Standard ist Port **5050** (5000 nutzt die Heizstab-Steuerung, 80 typischerweise ein anderer
Webserver). Ist der Port belegt, **läuft die Regelung trotzdem weiter**; im Log steht eine
Fehlermeldung und die Weboberfläche wird alle 30 s erneut gestartet. Abhilfe: `web.port` in
`config.json` ändern und neu starten. Belegte Ports prüfen: `sudo ss -tlnp`.

## Installation (Raspberry Pi)

```bash
sudo apt install git python3-flask python3-waitress
cd ~
git clone https://github.com/Booman2-prog/pv-einspeiseregler.git
cd ~/pv-einspeiseregler/Install
cp config.example.json config.json      # oder später über die Weboberfläche
sudo cp einspeiseregler.service /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now einspeiseregler
systemctl status einspeiseregler        # "active (running)"
```

Der Dienst geht von Benutzer `homeserver` und `/home/homeserver/pv-einspeiseregler` aus – bei
Bedarf in `einspeiseregler.service` anpassen. Für den Steuerbox-Eingang muss der Benutzer in der
Gruppe `gpio` sein.

**Update:** `cd ~/pv-einspeiseregler && git pull && sudo systemctl restart einspeiseregler`

| Aufgabe | Befehl |
|---|---|
| Live-Ausgabe | `journalctl -u einspeiseregler -f` |
| Neustart / Stopp | `sudo systemctl restart einspeiseregler` / `stop` |

## Inbetriebnahme – Checkliste

**Wechselrichter (beide)**
1. Kommunikation → Modbus: **Modbus TCP aktiv**, Port 502, SunSpec Model Type egal (float und
   int+SF werden erkannt).
2. **„Steuerung erlauben“** aktivieren, unter **„Steuerung einschränken“** die IP des Pi eintragen.
3. **Steuerungsprioritäten:** EVU/IO-Steuerung (Steuerbox) auf Priorität 1, Modbus dahinter.
4. **Keine „Steuerung weiterer Wechselrichter“** zwischen den beiden Verto – sonst steuern zwei
   Systeme dieselbe Grenze und der Vorrang geht verloren. (Das Programm erkennt fremde
   Steuerung und meldet sie.)
5. Die 60 %-Begrenzung bleibt bis zum iMSys im Wechselrichter. Im Programm unter „Max. mögliche
   AC-Leistung“ den heute wirksamen Wert eintragen (60 % ≈ 20 kW), später 100 %.

**ZIEHL EFR4002IP**
1. Modbus TCP aktiv (Menü Netzwerk). Max. 3 Verbindungen – das Programm nutzt eine dauerhaft.
2. **Pav,e auf den vereinbarten Wert** (aktuell 10 kW zum Test!). Das Programm liest Pav,e aus
   dem Parameter „K3 ein“ (Register 0x022B = 0,98 × Pav,e) und nimmt den kleineren Wert.
3. Wandlerverhältnis prüfen (eingestellt 60/1 A; 40 kW Einspeisung ≈ 58 A).
4. Kürzeste K3-Auslösezeit aus der ZIEHL-Einstellung im Programm eintragen (Gruppe „K3“).

**Programm**
1. Start in **Simulation**. Diagnose: SunSpec-Scan beider WR, ZIEHL-Vergleich. Sobald die Wandler
   angeschlossen sind: prüfen, dass `einspeisung_eigen_w` (Register 0x00C2) und
   `einspeisung_sunspec_w` übereinstimmen und das Vorzeichen stimmt (Einspeisung positiv).
2. Plausibilität: ZIEHL ≈ Volleinspeiser + Smart Meter.
3. „Aus“ → Schreibtest am Überschuss-WR (50 %, 60 s) bei genug PV: Befehl angenommen,
   Reaktionszeit < K3-Zeit, **Batterie lädt während der Begrenzung weiter**.
4. Probelauf mit kleiner Grenze und Lastabwurf-Test.
5. Automatik. Passwort für die Weboberfläche setzen.

## Getestete Geräte (Testnetz)

| Gerät | Ergebnis |
|---|---|
| Symo GEN24 6.0, FW 1.42.9-1 | SunSpec float, Models 1/113/120/121/122/123/160/124, kein 704, WRtg 6000 W, SF −2, Batterie (Model 160 StCha/StDisCha, SoC aus 124) |
| Fronius Smart Meter TS 65A-3 am GEN24 | Unit **201** (nicht 200), Model 213, positiv = Bezug |
| Symo 8.2-3-M, Datamanager 0.3.30.2 | SunSpec float, kein 704, Antwortzeit ≈ 300 ms (Takt 2 s empfohlen) |
| ZIEHL EFR4002IP, FW 12720-1410-22 | Programm 7, Vorzeichen −1 (Einspeisung negativ), SunSpec 1 + 213, Antwort ≈ 5–7 ms |

## Konfiguration (`config.json`)

Alle Werte sind in der Weboberfläche mit Erklärung editierbar; `config.example.json` enthält die
Standardwerte. Wichtige Gruppen: `netz` (Pav,e, Reserve), `ziehl` (IP, Register `register_p`
= 0x00C2, Wortfolge, Vorzeichen, `pave_register`, `k3_register`), `volleinspeiser` /
`ueberschuss` (IP, Unit, `meter_unit` 0 = suchen / −1 = keiner, max. Leistung, `schreiben_erlaubt`,
Timeouts, Takt), `regelung`, `ausfall`, `k3`, `steuerbox`, `logging`, `web`.

`zustand.json` speichert Betriebsart, Handvorgaben und welche Begrenzungen das Programm selbst
gesetzt hat (nur diese hebt es bei „Aus“ wieder auf).

## Logging

Konsole/`journalctl` immer, zusätzlich wählbar:
- **pi:** rotierende Logdatei im Programmordner (`logs/`), Größe begrenzt (SD-Karte schonen).
- **usb:** auf einen USB-Stick (`usb_pfad`). Es wird geprüft, dass der Pfad ein Mountpoint ist –
  fehlt der Stick, wird **nicht** auf die SD-Karte ausgewichen; Ein-/Ausstecken wird erkannt.
- **aus.**

Geschrieben wird in einem eigenen Thread. Optional Tages-CSV mit 10-s-Werten im Logordner.

## Tests

```bash
pip install -r requirements.txt
python -m pytest tests
```

Ohne Hardware: simulierte Geräte mit den im Testnetz ausgelesenen Registerbelegungen (GEN24,
Symo, Verto int+SF, ZIEHL) über echte Modbus-TCP-Verbindungen, dazu ein physikalisches
Anlagenmodell (Wechselrichter mit Totzeit, Hybrid-Energiemanagement mit Batterie, ZIEHL-K3).
Geprüft werden u. a.: K3 löst bei Lastabwurf, Wolken und zufälligen Lastwechseln (auch bei 2 s
Totzeit) nicht aus; Haus versorgt; Batterie lädt; Ausfälle; K3-Wiederzuschaltung; Halbautomatik-
Schutz; Schreibtests inkl. Abbruch und abgelehntem Befehl; Weboberfläche.

## Fehlersuche

| Symptom | Ursache / Lösung |
|---|---|
| Schreibtest „abgelehnt“ / Modbus-Exception 1 | „Steuerung erlauben“ am WR aktivieren, IP des Pi freigeben |
| „wird von einem anderen Gerät gesteuert“ | „Steuerung weiterer Wechselrichter“ oder anderes EMS steuert diesen WR |
| Smart Meter nicht gefunden | Diagnose → Smart Meter (sucht 200–209, 240); `meter_unit` fest eintragen |
| „ZIEHL misst nichts“ | Wandler fehlen/falsch – Ersatzmessung aktiv |
| Pav,e-Warnung | Pav,e im ZIEHL kleiner als die Einstellung – der kleinere Wert gilt |
| Port belegt | Programm läuft schon als Dienst |

## Lizenz und Haftung

[MIT-Lizenz](LICENSE). Die Software wird ohne Gewähr bereitgestellt. Sie greift in die Regelung
einer Erzeugungsanlage ein; die Einhaltung der Netzanschlussbedingungen liegt beim Betreiber. Die
zertifizierte Pav,e-Überwachung (ZIEHL K3) darf durch diese Software nicht ersetzt werden.
Nutzung auf eigene Verantwortung.
