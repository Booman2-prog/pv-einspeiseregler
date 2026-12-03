"""Konfiguration: Standardwerte, Schema (fuer Weboberflaeche und Pruefung), Laden/Speichern."""
import copy
import ipaddress
import json
import os
import threading

ORDNER = os.path.dirname(os.path.abspath(__file__))
DATEI = os.path.join(ORDNER, "config.json")

# Schema: Gruppe -> (Titel, [(schluessel, typ, standard, min, max, bezeichnung, hilfe)])
# typen: int, float, bool, ip, text, passwort, register, auswahl:<a|b|c>
_WR_FELDER = lambda name, meter: [  # noqa: E731
    ("name", "text", name, None, None, "Bezeichnung", ""),
    ("ip", "ip", "", None, None, "IP-Adresse", ""),
    ("port", "int", 502, 1, 65535, "Modbus-Port", "Fronius: 502 (oder 1502)"),
    ("unit", "int", 1, 1, 247, "Unit-ID Wechselrichter", "Fronius: 1"),
    ("meter_unit", "int", meter, -1, 247,
     "Unit-ID Smart Meter", "0 = automatisch suchen (200-209, 240), -1 = kein Zaehler"),
    ("nennleistung_w", "float", 33300, 0, 1000000, "Max. moegliche AC-Leistung [W]",
     "Obergrenze fuer die Rechnung, z. B. heute 60 % der Nennleistung, spaeter 100 %"),
    ("bezugsleistung_w", "float", 0, 0, 1000000, "Bezug fuer % [W]",
     "Leistung, auf die sich WMaxLimPct bezieht. 0 = automatisch aus SunSpec Model 120"),
    ("schreiben_erlaubt", "bool", True, None, None, "Darf beschrieben werden",
     "Aus = nur lesen (z. B. wenn ein anderes Geraet diesen WR steuert)"),
    ("timeout_s", "float", 1.0, 0.1, 10, "Modbus-Timeout [s]", ""),
    ("versuche", "int", 2, 1, 5, "Versuche pro Anfrage", ""),
    ("takt_s", "float", 1.0, 0.2, 10, "Abfrageintervall [s]", "Symo/Datamanager: eher 2 s"),
    ("max_alter_s", "float", 3.0, 0.5, 60, "Messwert veraltet nach [s]", ""),
]

SCHEMA = {
    "netz": ("Netzanschluss", [
        ("pave_w", "float", 40000, 1000, 10000000, "Erlaubte Einspeisung Pav,e [W]", "Vereinbarte Einspeiseleistung"),
        ("reserve_w", "float", 1500, 0, 1000000, "Reserve [W]", "Ziel = Pav,e - Reserve"),
        ("pave_aus_ziehl", "bool", True, None, None, "Pav,e auch aus dem ZIEHL lesen",
         "Wirksam ist der kleinere Wert aus Einstellung und ZIEHL"),
    ]),
    "ziehl": ("ZIEHL EFR4002IP (Netzanschlusspunkt)", [
        ("ip", "ip", "", None, None, "IP-Adresse", ""),
        ("port", "int", 502, 1, 65535, "Modbus-Port", ""),
        ("unit", "int", 1, 1, 247, "Unit-ID", ""),
        ("quelle", "auswahl:eigen|sunspec", "eigen", None, None, "Register",
         "eigen = ZIEHL-Registertabelle, sunspec = SunSpec Model 213"),
        ("register_p", "register", 0x00C2, 0, 65535, "Register P L123", "ZIEHL-eigen, 32 Bit"),
        ("wortfolge", "auswahl:low_zuerst|high_zuerst", "low_zuerst", None, None, "Wortreihenfolge", ""),
        ("vorzeichen", "auswahl:auto|einspeisung_negativ|einspeisung_positiv", "auto", None, None,
         "Vorzeichen", "auto = aus Register 0x018B lesen"),
        ("sunspec_einspeisung_positiv", "bool", True, None, None, "SunSpec: Einspeisung positiv", ""),
        ("pave_register", "register", 0x022B, 0, 65535, "Register 'K3 ein'",
         "Pav,e wird daraus abgeleitet (K3 ein = 0,98 x Pav,e). 0 = nicht lesen"),
        ("pave_k3_ein_faktor", "float", 0.98, 0.5, 1.5, "Faktor K3 ein / Pav,e", ""),
        ("k3_register", "register", 0, 0, 65535, "Register Relaisstatus K3", "0 = nicht auswerten"),
        ("k3_wert_abgeschaltet", "int", 0, -32768, 65535, "Wert bei K3 abgeschaltet", ""),
        ("timeout_s", "float", 0.5, 0.05, 10, "Modbus-Timeout [s]", ""),
        ("versuche", "int", 2, 1, 5, "Versuche pro Anfrage", ""),
        ("takt_s", "float", 0.2, 0.1, 5, "Schutztakt [s]", "So oft wird die Einspeisung geprueft"),
        ("max_alter_s", "float", 1.0, 0.2, 30, "Messwert veraltet nach [s]", ""),
        ("null_warnung_s", "float", 30, 5, 3600, "Warnung 'misst nichts' nach [s]",
         "Exakt 0 W, obwohl die WR einspeisen -> Wandler fehlen? Dann Ersatzmessung"),
    ]),
    "volleinspeiser": ("Volleinspeiser (Vorrang)", _WR_FELDER("Volleinspeiser", -1)),
    "ueberschuss": ("Ueberschuss-Anlage (wird geregelt)", _WR_FELDER("Ueberschuss", 0)),
    "regelung": ("Regelung", [
        ("takt_s", "float", 1.0, 0.2, 10, "Regeltakt [s]", ""),
        ("rampe_hoch_w_s", "float", 2000, 50, 100000, "Hochregeln max. [W/s]", "Runter geht sofort"),
        ("schreib_min_aenderung_w", "float", 300, 0, 100000, "Schreiben ab Aenderung [W]", ""),
        ("lebenszeichen_s", "float", 30, 5, 3600, "Erneut schreiben nach [s]", "auch ohne Aenderung"),
        ("haus_max_w", "float", 10000, 0, 1000000, "Hausverbrauch max. einrechnen [W]",
         "Schutz gegen Lastabwurf: groesserer Verbrauch zaehlt nicht als Spielraum"),
        ("haus_immer_decken", "bool", True, None, None, "Hausverbrauch immer decken",
         "Ueberschuss-WR wird nie unter den Hausverbrauch begrenzt"),
        ("schutz_toleranz_w", "float", 200, 0, 100000, "Schutz greift ab Ziel + [W]", ""),
        ("schutz_reserve_w", "float", 500, 0, 100000, "Zusatzabzug beim Schutzeingriff [W]", ""),
        ("eskalation_stufe2_s", "float", 1.0, 0.2, 60, "Stufe 2 nach [s]", "Ueberschuss-WR nur Hausverbrauch"),
        ("eskalation_stufe3_s", "float", 2.0, 0.4, 120, "Stufe 3 nach [s]", "Volleinspeiser drosseln"),
        ("voll_freigabe_abstand_w", "float", 500, 0, 100000, "Volleinspeiser freigeben unter Ziel - [W]", ""),
    ]),
    "ausfall": ("Timeouts & Ausfaelle", [
        ("rueckfall_ue_w", "float", 6700, 0, 10000000, "Rueckfallwert Ueberschuss-WR [W]",
         "Ohne jede Messung. Sicher: Pav,e - max. Leistung Volleinspeiser"),
        ("rueckfall_voll_w", "float", 20000, 0, 10000000, "Rueckfallwert Volleinspeiser [W]",
         "Wenn weder Messung noch Ueberschuss-WR verfuegbar sind"),
        ("sm_max_alter_s", "float", 3.0, 0.5, 60, "Smart Meter veraltet nach [s]", ""),
        ("halbauto_schutz", "bool", True, None, None, "Schutz in Halbautomatik", "immer an empfohlen"),
    ]),
    "k3": ("ZIEHL K3 (Abschaltung beider WR)", [
        ("kuerzeste_zeit_s", "float", 3.0, 0.1, 600, "Kuerzeste relevante K3-Ausloesezeit [s]",
         "Aus der ZIEHL-Einstellung; die Schutzkette muss schneller sein"),
        ("erkennung_min_w", "float", 2000, 0, 1000000, "Erkennung: vorher mind. [W]", ""),
        ("fenster_s", "float", 5, 1, 60, "Erkennung: Abfall innerhalb [s]", ""),
        ("nachlauf_s", "float", 600, 0, 86400, "Erhoehte Reserve nach K3 fuer [s]", ""),
        ("extra_reserve_w", "float", 2000, 0, 1000000, "Zusaetzliche Reserve [W]", ""),
    ]),
    "steuerbox": ("Netzbetreiber / Steuerbox", [
        ("aktiv", "bool", False, None, None, "GPIO-Eingang auswerten", "Bei aktivem Signal keine Erhoehung"),
        ("gpio", "int", 17, 0, 40, "GPIO (BCM)", ""),
        ("aktiv_bei", "auswahl:high|low", "high", None, None, "Signal aktiv bei", ""),
    ]),
    "logging": ("Logging", [
        ("ziel", "auswahl:pi|usb|aus", "pi", None, None, "Logziel", "aus = nur journalctl"),
        ("pi_pfad", "text", "logs", None, None, "Ordner auf dem Pi", "relativ zum Programmordner"),
        ("usb_pfad", "text", "/media/usb", None, None, "Mount-Pfad USB-Stick",
         "Muss ein Mountpoint sein - sonst wird nicht geschrieben"),
        ("level", "auswahl:DEBUG|INFO|WARNING", "INFO", None, None, "Log-Level", ""),
        ("max_mb", "float", 2, 0.1, 1000, "Max. Dateigroesse [MB]", ""),
        ("anzahl", "int", 3, 1, 50, "Anzahl alte Dateien", ""),
        ("csv", "bool", False, None, None, "Verlauf als Tages-CSV (10-s-Werte)", ""),
    ]),
    "web": ("Zugang Weboberflaeche", [
        ("port", "int", 5050, 1, 65535, "Port", "Aenderung wirkt nach Neustart. Nicht 5000 (Heizstab-Steuerung) oder 80 (andere Webserver)"),
        ("benutzer", "text", "admin", None, None, "Benutzer", ""),
        ("passwort", "passwort", "", None, None, "Passwort", "leer lassen = unveraendert"),
    ]),
}

NEUSTART_NOETIG = {("web", "port")}
GERAETE_SCHLUESSEL = {"ip", "port", "unit", "meter_unit", "timeout_s", "versuche", "quelle", "bezugsleistung_w"}


def standard():
    return {g: {f[0]: f[2] for f in felder} for g, (_, felder) in SCHEMA.items()}


def _mische(basis, neu):
    for g, werte in (neu or {}).items():
        if g in basis and isinstance(werte, dict):
            basis[g].update({k: v for k, v in werte.items() if k in basis[g]})
    return basis


def _feld(gruppe, schluessel):
    for f in SCHEMA[gruppe][1]:
        if f[0] == schluessel:
            return f
    raise KeyError(schluessel)


def wandle(typ, roh, mini=None, maxi=None):
    """Wandelt einen Formularwert. Wirft ValueError mit lesbarer Meldung."""
    if typ == "bool":
        return roh in (True, "on", "1", "true", "ja", 1)
    roh = "" if roh is None else str(roh).strip()
    if typ in ("int", "register"):
        try:
            wert = int(roh, 0) if typ == "register" else int(float(roh.replace(",", ".")))
        except ValueError:
            raise ValueError("ganze Zahl erwartet" + (" (dezimal oder 0x...)" if typ == "register" else ""))
    elif typ == "float":
        try:
            wert = float(roh.replace(",", "."))
        except ValueError:
            raise ValueError("Zahl erwartet")
    elif typ == "ip":
        if roh == "":
            return ""
        try:
            ipaddress.ip_address(roh)
        except ValueError:
            if not all(c.isalnum() or c in ".-" for c in roh):
                raise ValueError("ungueltige IP-Adresse / Hostname")
        return roh
    elif typ.startswith("auswahl:"):
        if roh not in typ[8:].split("|"):
            raise ValueError("ungueltige Auswahl")
        return roh
    else:
        return roh
    if mini is not None and wert < mini:
        raise ValueError(f"mindestens {mini}")
    if maxi is not None and wert > maxi:
        raise ValueError(f"hoechstens {maxi}")
    return wert


def pruefe_gesamt(cfg):
    """Querpruefungen. Rueckgabe: {(gruppe, schluessel): meldung}"""
    f = {}
    n, r, a = cfg["netz"], cfg["regelung"], cfg["ausfall"]
    if n["reserve_w"] >= n["pave_w"]:
        f[("netz", "reserve_w")] = "Reserve muss kleiner als die erlaubte Einspeisung sein"
    if a["rueckfall_ue_w"] > n["pave_w"]:
        f[("ausfall", "rueckfall_ue_w")] = "darf nicht ueber der erlaubten Einspeisung liegen"
    if r["eskalation_stufe3_s"] <= r["eskalation_stufe2_s"]:
        f[("regelung", "eskalation_stufe3_s")] = "muss groesser als Stufe 2 sein"
    if r["eskalation_stufe3_s"] >= cfg["k3"]["kuerzeste_zeit_s"]:
        f[("regelung", "eskalation_stufe3_s")] = "muss kuerzer als die kuerzeste K3-Ausloesezeit sein"
    if cfg["ziehl"]["takt_s"] >= cfg["ziehl"]["max_alter_s"]:
        f[("ziehl", "max_alter_s")] = "muss groesser als der Schutztakt sein"
    for g in ("volleinspeiser", "ueberschuss"):
        if cfg[g]["takt_s"] >= cfg[g]["max_alter_s"]:
            f[(g, "max_alter_s")] = "muss groesser als das Abfrageintervall sein"
    return f


class Konfig:
    def __init__(self, datei=DATEI):
        self.datei = datei
        self.lock = threading.Lock()
        self.daten = standard()
        self.beobachter = []
        if os.path.exists(datei):
            with open(datei, encoding="utf-8") as fh:
                _mische(self.daten, json.load(fh))

    def __getitem__(self, gruppe):
        return self.daten[gruppe]

    def kopie(self):
        with self.lock:
            return copy.deepcopy(self.daten)

    def aus_formular(self, formular):
        """Formular (flach: 'gruppe.schluessel') -> (neue_cfg, fehler)."""
        neu = self.kopie()
        fehler = {}
        for g, (_, felder) in SCHEMA.items():
            for schluessel, typ, _std, mini, maxi, _b, _h in felder:
                name = f"{g}.{schluessel}"
                if typ == "bool":
                    neu[g][schluessel] = name in formular
                    continue
                if name not in formular:
                    continue
                if typ == "passwort":
                    if formular[name]:
                        from werkzeug.security import generate_password_hash
                        neu[g][schluessel] = generate_password_hash(formular[name])
                    continue
                try:
                    neu[g][schluessel] = wandle(typ, formular[name], mini, maxi)
                except ValueError as e:
                    fehler[(g, schluessel)] = str(e)
        if not fehler:
            fehler = pruefe_gesamt(neu)
        return neu, fehler

    def speichern(self, neu):
        """Speichert atomar, alte Datei als .bak. Rueckgabe: Liste geaenderter (gruppe, schluessel, alt, neu)."""
        with self.lock:
            aenderungen = []
            for g in neu:
                for k, v in neu[g].items():
                    if self.daten.get(g, {}).get(k) != v:
                        aenderungen.append((g, k, self.daten[g].get(k), v))
            if os.path.exists(self.datei):
                try:
                    os.replace(self.datei, self.datei + ".bak")
                except OSError:
                    pass
            tmp = self.datei + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(neu, fh, indent=2, ensure_ascii=False)
            os.replace(tmp, self.datei)
            self.daten = neu
        for b in self.beobachter:
            b(aenderungen)
        return aenderungen

    def regel_parameter(self):
        """Parameter fuer regelung.Regelung."""
        d = self.daten
        r, a, k = d["regelung"], d["ausfall"], d["k3"]
        return {
            "pave_w": d["netz"]["pave_w"], "reserve_w": d["netz"]["reserve_w"],
            "schutz_toleranz_w": r["schutz_toleranz_w"], "schutz_reserve_w": r["schutz_reserve_w"],
            "haus_max_w": r["haus_max_w"], "haus_immer_decken": r["haus_immer_decken"],
            "nenn_voll_w": d["volleinspeiser"]["nennleistung_w"], "nenn_ue_w": d["ueberschuss"]["nennleistung_w"],
            "rampe_hoch_w_s": r["rampe_hoch_w_s"], "eskalation_stufe2_s": r["eskalation_stufe2_s"],
            "eskalation_stufe3_s": r["eskalation_stufe3_s"], "rueckfall_ue_w": a["rueckfall_ue_w"],
            "rueckfall_voll_w": a["rueckfall_voll_w"], "voll_freigabe_abstand_w": r["voll_freigabe_abstand_w"],
            "voll_steuerbar": d["volleinspeiser"]["schreiben_erlaubt"],
            "k3_erkennung_min_w": k["erkennung_min_w"], "k3_erkennung_fenster_s": k["fenster_s"],
            "k3_nachlauf_s": k["nachlauf_s"], "k3_extra_reserve_w": k["extra_reserve_w"],
        }


def anzeige_wert(gruppe, schluessel, wert):
    typ = _feld(gruppe, schluessel)[1]
    if typ == "register":
        return f"0x{int(wert):04X}"
    if typ == "passwort":
        return ""
    if typ == "float" and float(wert).is_integer():
        return str(int(wert))
    return wert
