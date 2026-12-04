"""Geraetezugriff: ZIEHL EFR4002IP, Fronius-Wechselrichter (SunSpec) und Smart Meter.

Alle Leistungen werden intern einheitlich behandelt:
  * Einspeisung (Netzanschlusspunkt, Smart Meter): positiv = Einspeisung ins Netz
  * Wechselrichter AC: positiv = Erzeugung
  * Batterie: positiv = laedt, negativ = entlaedt
"""
import math
import time

from modbus import ModbusClient, ModbusException, ModbusFehler, f32, s16, s32, text, u32

SUNSPEC_BASIS = (40000, 0, 50000)
ST_TEXTE = {1: "Aus", 2: "Schlaeft (Nacht)", 3: "Startet", 4: "Einspeisung (MPPT)",
            5: "Gedrosselt", 6: "Faehrt herunter", 7: "Fehler", 8: "Standby"}
AM_NETZ = (4, 5)

# Offsets ab Model-Beginn (Register mit der Model-ID = Offset 0)
M123 = {"Conn": 4, "WMaxLimPct": 5, "WinTms": 6, "RvrtTms": 7, "RmpTms": 8, "Ena": 9, "SF": 23}


def _gueltig_f(v):
    return None if (v is None or math.isnan(v) or math.isinf(v)) else v


def _skaliert(roh, sf, signed=True):
    if roh in (0x8000, 0xFFFF) or sf in (0x8000,):
        return None
    wert = s16(roh) if signed else roh
    return wert * (10 ** s16(sf))


def sunspec_scan(client, unit):
    """Liest die SunSpec-Model-Kette. Rueckgabe: (basis, {model_id: (start, laenge)}, [ids in Reihenfolge])."""
    letzter_fehler = None
    for basis in SUNSPEC_BASIS:
        try:
            kennung = client.lese(unit, basis, 2)
        except ModbusException as e:
            letzter_fehler = e
            if e.code == 11:
                raise
            continue
        if kennung != [0x5375, 0x6E53]:
            continue
        models, reihenfolge = {}, []
        adr = basis + 2
        for _ in range(60):
            mid, laenge = client.lese(unit, adr, 2)
            if mid == 0xFFFF:
                break
            models.setdefault(mid, (adr, laenge))
            reihenfolge.append(mid)
            adr += 2 + laenge
        return basis, models, reihenfolge
    raise ModbusFehler(f"keine SunSpec-Kennung 'SunS' gefunden ({letzter_fehler or 'Basis 40000/0/50000'})")


def lese_common(client, unit, start):
    r = client.lese(unit, start + 2, 64)
    return {"hersteller": text(r[0:16]), "modell": text(r[16:32]), "version": text(r[40:48]),
            "seriennr": text(r[48:64])}


# ===========================================================================
class Ziehl:
    """ZIEHL EFR4002IP am Netzanschlusspunkt."""

    def __init__(self, cfg):
        self.cfg = cfg
        self.client = ModbusClient(cfg["ip"], cfg.get("port", 502), cfg.get("timeout_s", 0.5),
                                   cfg.get("versuche", 2))
        self.vorzeichen_geraet = None   # -1 = Einspeisung negativ, -2 = Einspeisung positiv
        self.sunspec_meter = None        # (start, model_id)

    def schliessen(self):
        self.client.schliessen()

    @property
    def unit(self):
        return int(self.cfg.get("unit", 1))

    def _lese_s32(self, adr):
        a, b = self.client.lese(self.unit, adr, 2)
        if self.cfg.get("wortfolge", "low_zuerst") == "low_zuerst":
            return s32(b, a)
        return s32(a, b)

    def lese_vorzeichen(self):
        """Register 0x018B: -1 = Verbraucherzaehlpfeil (Einspeisung negativ), -2 = Erzeuger (Einspeisung positiv)."""
        self.vorzeichen_geraet = s16(self.client.lese(self.unit, 0x018B, 1)[0])
        return self.vorzeichen_geraet

    def _faktor(self):
        einstellung = self.cfg.get("vorzeichen", "auto")
        if einstellung == "einspeisung_negativ":
            return -1
        if einstellung == "einspeisung_positiv":
            return 1
        if self.vorzeichen_geraet is None:
            self.lese_vorzeichen()
        return 1 if self.vorzeichen_geraet == -2 else -1

    def lese_einspeisung(self):
        """Einspeisung am Netzanschlusspunkt in W (positiv = Einspeisung)."""
        if self.cfg.get("quelle", "eigen") == "sunspec":
            return self.lese_sunspec_einspeisung()
        roh = self._lese_s32(int(self.cfg.get("register_p", 0x00C2)))
        return roh * self._faktor()

    def lese_sunspec_einspeisung(self):
        if self.sunspec_meter is None:
            _, models, _ = sunspec_scan(self.client, self.unit)
            for mid in (213, 203, 212, 202, 211, 201):
                if mid in models:
                    self.sunspec_meter = (models[mid][0], mid)
                    break
            else:
                raise ModbusFehler("kein SunSpec-Zaehlermodell im ZIEHL gefunden")
        start, mid = self.sunspec_meter
        w = lese_meter_w(self.client, self.unit, start, mid)
        faktor = 1 if self.cfg.get("sunspec_einspeisung_positiv", True) else -1
        return w * faktor

    def lese_pave(self):
        """Pav,e aus dem Parameter 'K3 ein' (= 0,98 x Pav,e) abgeleitet. None, wenn nicht plausibel."""
        adr = int(self.cfg.get("pave_register", 0x022B))
        if adr <= 0:
            return None
        lo, hi = self.client.lese(self.unit, adr, 2)
        k3_ein = abs(s32(hi, lo))
        if k3_ein <= 0:
            return None
        return k3_ein / float(self.cfg.get("pave_k3_ein_faktor", 0.98))

    def lese_k3(self):
        """True = K3 angezogen (Anlage frei), False = abgeschaltet, None = nicht konfiguriert."""
        adr = int(self.cfg.get("k3_register", 0))
        if adr <= 0:
            return None
        wert = self.client.lese(self.unit, adr, 1)[0]
        return wert != int(self.cfg.get("k3_wert_abgeschaltet", 0))

    def diagnose(self):
        u = self.unit
        erg = {}
        mess = self.client.lese(u, 0x00B0, 64)
        lo_zuerst = self.cfg.get("wortfolge", "low_zuerst") == "low_zuerst"
        namen = ["U L1 [0,1 V]", "U L2 [0,1 V]", "U L3 [0,1 V]", "I L1 [mA]", "I L2 [mA]", "I L3 [mA]",
                 "P L1 [W]", "P L2 [W]", "P L3 [W]", "P L123 ? [W]"]
        bloecke = []
        for i in range(0, 64, 2):
            a, b = mess[i], mess[i + 1]
            wert = s32(b, a) if lo_zuerst else s32(a, b)
            idx = i // 2
            bloecke.append({"adresse": f"0x{0x00B0 + i:04X}", "wert": wert,
                            "name": namen[idx] if idx < len(namen) else ""})
        erg["messregister"] = bloecke
        status = self.client.lese(u, 0x0180, 12)
        erg["statusregister"] = [{"adresse": f"0x{0x0180 + i:04X}", "wert": s16(v)} for i, v in enumerate(status)]
        param = self.client.lese(u, 0x0200, 3)
        erg["programm"] = param[0]
        erg["wandler"] = f"{param[1]} A / {param[2] / 10:.1f} A"
        erg["vorzeichen_register"] = self.lese_vorzeichen()
        erg["vorzeichen_text"] = {-1: "Einspeisung negativ (Verbraucherzaehlpfeil)",
                                  -2: "Einspeisung positiv (Erzeugerzaehlpfeil)"}.get(self.vorzeichen_geraet, "?")
        try:
            erg["pave_w"] = self.lese_pave()
        except ModbusFehler as e:
            erg["pave_w"] = f"Fehler: {e}"
        try:
            erg["einspeisung_eigen_w"] = self._lese_s32(int(self.cfg.get("register_p", 0x00C2))) * self._faktor()
        except ModbusFehler as e:
            erg["einspeisung_eigen_w"] = f"Fehler: {e}"
        try:
            erg["einspeisung_sunspec_w"] = self.lese_sunspec_einspeisung()
        except ModbusFehler as e:
            erg["einspeisung_sunspec_w"] = f"Fehler: {e}"
        try:
            _, models, _ = sunspec_scan(self.client, u)
            erg["sunspec_models"] = list(models)
            erg["common"] = lese_common(self.client, u, models[1][0]) if 1 in models else {}
        except ModbusFehler as e:
            erg["sunspec_models"] = f"Fehler: {e}"
        erg["antwortzeit_ms"] = self.client.letzte_antwortzeit_ms
        return erg


def lese_meter_w(client, unit, start, mid):
    """Wirkleistung eines SunSpec-Zaehlers (SunSpec: positiv = Bezug)."""
    if mid in (211, 212, 213):
        r = client.lese(unit, start + 28, 2)
        w = _gueltig_f(f32(*r))
        if w is None:
            raise ModbusFehler("Zaehler liefert keinen gueltigen Wert")
        return w
    r = client.lese(unit, start + 18, 5)
    w = _skaliert(r[0], r[4])
    if w is None:
        raise ModbusFehler("Zaehler liefert keinen gueltigen Wert")
    return w


# ===========================================================================
class Wechselrichter:
    """Fronius-Wechselrichter (GEN24, Tauro, Verto, Symo/Datamanager) ueber SunSpec."""

    def __init__(self, cfg, rolle):
        self.cfg = cfg
        self.rolle = rolle
        self.client = ModbusClient(cfg["ip"], cfg.get("port", 502), cfg.get("timeout_s", 1.0),
                                   cfg.get("versuche", 2))
        self.models = {}
        self.reihenfolge = []
        self.info = {}
        self.format = None          # "float" oder "int+SF"
        self.wrtg = None            # Nennleistung aus Model 120
        self.sf123 = None
        self.meter_unit = None
        self.meter_model = None
        self.batterie_module = None  # (lade_idx, entlade_idx) in Model 160
        self.gescannt = False

    def schliessen(self):
        self.client.schliessen()

    @property
    def unit(self):
        return int(self.cfg.get("unit", 1))

    # -- Erkennung ---------------------------------------------------------
    def scan(self):
        _, self.models, self.reihenfolge = sunspec_scan(self.client, self.unit)
        if 1 in self.models:
            self.info = lese_common(self.client, self.unit, self.models[1][0])
        if any(m in self.models for m in (111, 112, 113)):
            self.format = "float"
        elif any(m in self.models for m in (101, 102, 103)):
            self.format = "int+SF"
        else:
            raise ModbusFehler("kein SunSpec-Wechselrichtermodell (101-103 / 111-113) gefunden")
        if 120 in self.models:
            r = self.client.lese(self.unit, self.models[120][0] + 3, 2)
            self.wrtg = _skaliert(r[0], r[1], signed=False)
        if 123 in self.models:
            self.sf123 = s16(self.client.lese(self.unit, self.models[123][0] + M123["SF"], 1)[0])
        self.batterie_module = self._finde_batterie_module()
        self.typ = self._typ()
        self._finde_meter()
        self.gescannt = True
        return self.scan_ergebnis()

    def _typ(self):
        modell = (self.info.get("modell") or "").lower()
        if any(k in modell for k in ("gen24", "verto", "tauro")):
            return "GEN24/Verto/Tauro"
        if "symo" in modell or "primo" in modell or "eco" in modell or "galvo" in modell:
            return "Symo/Datamanager"
        return "unbekannt"

    def _finde_batterie_module(self):
        if 160 not in self.models:
            return None
        start, laenge = self.models[160]
        r = self.client.lese(self.unit, start, laenge + 2)
        n = r[8]
        lade = entlade = None
        for i in range(n):
            basis = 10 + i * 20
            if basis + 20 > len(r):
                break
            name = text(r[basis + 1:basis + 9]).lower()
            if "stdischa" in name or "discha" in name:
                entlade = i
            elif "stcha" in name or "cha" in name:
                lade = i
        if lade is None and entlade is None:
            return None
        return (lade, entlade)

    def _finde_meter(self):
        self.meter_unit = None
        self.meter_model = None
        einstellung = int(self.cfg.get("meter_unit", 0))
        if einstellung < 0:
            return
        kandidaten = [einstellung] if einstellung > 0 else list(range(200, 210)) + [240]
        alter_timeout = self.client.timeout
        self.client.timeout = min(alter_timeout, 1.0)
        try:
            for u in kandidaten:
                try:
                    _, models, _ = sunspec_scan(self.client, u)
                except ModbusFehler:
                    continue
                for mid in (213, 203, 212, 202, 211, 201):
                    if mid in models:
                        self.meter_unit, self.meter_model = u, (models[mid][0], mid)
                        return
        finally:
            self.client.timeout = alter_timeout
            self.client.schliessen()

    def scan_ergebnis(self):
        return {
            "rolle": self.rolle, **self.info, "typ": getattr(self, "typ", None), "format": self.format,
            "models": self.reihenfolge, "model_123": 123 in self.models, "model_704": 704 in self.models,
            "model_124": 124 in self.models, "batterie": self.batterie_module is not None,
            "nennleistung_geraet_w": self.wrtg, "sf_wmaxlimpct": self.sf123,
            "meter_unit": self.meter_unit, "meter_model": self.meter_model[1] if self.meter_model else None,
        }

    # -- Messwerte ---------------------------------------------------------
    def bezugsleistung(self):
        """Leistung, auf die sich WMaxLimPct bezieht (Geraete-Nennleistung)."""
        wert = float(self.cfg.get("bezugsleistung_w", 0) or 0)
        return wert if wert > 0 else (self.wrtg or float(self.cfg.get("nennleistung_w", 0)))

    def lese(self):
        if not self.gescannt:
            self.scan()
        erg = {"zeit": time.time()}
        if self.format == "float":
            mid = next(m for m in (113, 112, 111) if m in self.models)
            start = self.models[mid][0]
            r = self.client.lese(self.unit, start + 22, 28)
            erg["p_ac"] = _gueltig_f(f32(r[0], r[1]))
            erg["st"] = r[26]
        else:
            mid = next(m for m in (103, 102, 101) if m in self.models)
            start = self.models[mid][0]
            r = self.client.lese(self.unit, start + 14, 25)
            erg["p_ac"] = _skaliert(r[0], r[1])
            erg["st"] = r[24]
        erg["st_text"] = ST_TEXTE.get(erg["st"], f"Fronius {erg['st']}")
        if erg["p_ac"] is None:
            erg["p_ac"] = 0.0
        if self.batterie_module:
            erg.update(self._lese_batterie())
        return erg

    def _lese_batterie(self):
        start, laenge = self.models[160]
        r = self.client.lese(self.unit, start, laenge + 2)
        sf = r[4]
        lade_idx, entlade_idx = self.batterie_module

        def dcw(idx):
            if idx is None:
                return 0.0
            v = _skaliert(r[10 + idx * 20 + 11], sf, signed=False)
            return v or 0.0

        erg = {"batterie_w": dcw(lade_idx) - dcw(entlade_idx)}
        if 124 in self.models:
            s = self.client.lese(self.unit, self.models[124][0], 26)
            erg["soc"] = _skaliert(s[8], s[22], signed=False)
        return erg

    def lese_meter_einspeisung(self):
        """Smart Meter an diesem Wechselrichter: Einspeisung positiv."""
        if not self.meter_unit:
            return None
        start, mid = self.meter_model
        return -lese_meter_w(self.client, self.meter_unit, start, mid)

    # -- Steuerung (Model 123) ----------------------------------------------
    def lese_steuerung(self):
        if 123 not in self.models:
            raise ModbusFehler("Model 123 nicht vorhanden")
        start = self.models[123][0]
        r = self.client.lese(self.unit, start + 4, 6)
        sf = self.sf123 if self.sf123 is not None else -2
        pct = r[1] * (10 ** sf)
        return {"conn": r[0], "pct": pct, "wintms": r[2], "rvrttms": r[3], "rmptms": r[4], "ena": r[5],
                "grenze_w": pct / 100 * self.bezugsleistung() if r[5] == 1 else None}

    def lese_status_122(self):
        """Model 122: StActCtl (Bit 0 = Leistungsbegrenzung FixedW im WR aktiv). None, wenn nicht vorhanden."""
        if 122 not in self.models:
            return None
        r = self.client.lese(self.unit, self.models[122][0], 37)
        akt = u32(r[35], r[36])
        return {"StActCtl": akt, "begrenzung_aktiv": bool(akt & 0x1), "PVConn": r[2], "StorConn": r[3]}

    def schreibe_pct(self, pct, rvrt_s=0):
        """Schreibt die Begrenzung (Zeitfenster und Rampe 0 = sofort). Rueckgabe: Dauer in ms."""
        if not self.cfg.get("schreiben_erlaubt", False):
            raise ModbusFehler(f"Schreiben fuer {self.rolle} ist in der Konfiguration gesperrt")
        if 123 not in self.models:
            raise ModbusFehler("Model 123 nicht vorhanden")
        pct = max(0.0, min(100.0, float(pct)))
        sf = self.sf123 if self.sf123 is not None else -2
        roh = int(round(pct / (10 ** sf)))
        start = self.models[123][0]
        t0 = time.monotonic()
        try:
            self.client.schreibe(self.unit, start + M123["WMaxLimPct"], [roh, 0, int(rvrt_s), 0, 1])
        except ModbusException:
            # manche Firmware lehnt das Schreiben von WinTms/RmpTms ab -> einzeln
            self.client.schreibe(self.unit, start + M123["WMaxLimPct"], [roh])
            self.client.schreibe(self.unit, start + M123["RvrtTms"], [int(rvrt_s)])
            self.client.schreibe(self.unit, start + M123["Ena"], [1])
        return (time.monotonic() - t0) * 1000

    def schreibe_grenze_w(self, watt, rvrt_s=0):
        bezug = self.bezugsleistung()
        if not bezug:
            raise ModbusFehler("Nennleistung unbekannt")
        pct = max(0.0, min(100.0, watt / bezug * 100))
        return pct, self.schreibe_pct(pct, rvrt_s)

    def aufheben(self):
        if not self.cfg.get("schreiben_erlaubt", False):
            raise ModbusFehler(f"Schreiben fuer {self.rolle} ist in der Konfiguration gesperrt")
        start = self.models[123][0]
        self.client.schreibe(self.unit, start + M123["Ena"], [0])
        sf = self.sf123 if self.sf123 is not None else -2
        self.client.schreibe(self.unit, start + M123["WMaxLimPct"], [int(round(100 / (10 ** sf)))])
        self.client.schreibe(self.unit, start + M123["RvrtTms"], [0])

    def stelle_wieder_her(self, sicherung):
        """Setzt Model 123 auf einen mit lese_steuerung() gesicherten Stand zurueck."""
        start = self.models[123][0]
        sf = self.sf123 if self.sf123 is not None else -2
        self.client.schreibe(self.unit, start + M123["WMaxLimPct"],
                             [int(round(sicherung["pct"] / (10 ** sf))), sicherung["wintms"],
                              sicherung["rvrttms"], sicherung["rmptms"]])
        self.client.schreibe(self.unit, start + M123["Ena"], [sicherung["ena"]])
