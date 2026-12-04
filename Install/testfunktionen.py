"""Test- und Diagnosefunktionen fuer die Weboberflaeche.

Lesetests sind jederzeit moeglich. Schreibtests (Leistungsbegrenzung, Probelauf) nur in der
Betriebsart "Aus"; waehrend eines Begrenzungstests schreibt der Regler nicht dazwischen.
Jeder Begrenzungstest sichert vorher den Zustand von Model 123, setzt als Sicherheitsnetz
einen Rueckfall-Timer (Testdauer + 60 s) und stellt den Ausgangszustand danach wieder her.
"""
import collections
import json
import threading
import time

from geraete import Wechselrichter, Ziehl, sunspec_scan
from logziel import log
from modbus import ModbusClient

ROLLEN = ("volleinspeiser", "ueberschuss")


class TestFehler(Exception):
    __test__ = False


class Testfunktionen:
    __test__ = False  # kein pytest-Test

    def __init__(self, regler):
        self.regler = regler
        self.ergebnisse = collections.deque(maxlen=20)
        self.laufend = None
        self._abbruch = threading.Event()
        self._thread = None
        self._lock = threading.Lock()

    # ====================================================================
    # Lesetests
    # ====================================================================
    def verbindung(self, rolle, ip=None, port=None, unit=None):
        """TCP + Modbus-Lesetest, auch mit noch nicht gespeicherten Werten."""
        cfg = dict(self.regler.konfig[rolle])
        if ip:
            cfg["ip"] = ip
        if port:
            cfg["port"] = int(port)
        if unit:
            cfg["unit"] = int(unit)
        client = ModbusClient(cfg["ip"], cfg["port"], max(1.0, cfg.get("timeout_s", 1)), 1)
        erg = {"test": "Verbindung", "rolle": rolle, "ip": cfg["ip"], "port": cfg["port"], "unit": cfg["unit"]}
        t0 = time.monotonic()
        try:
            if rolle == "ziehl":
                client.lese(int(cfg["unit"]), 0x0200, 1)
                erg["antwort"] = "ZIEHL-Register lesbar"
            else:
                _, models, _ = sunspec_scan(client, int(cfg["unit"]))
                erg["antwort"] = f"SunSpec gefunden, Models {list(models)}"
            erg["ok"] = True
            erg["antwortzeit_ms"] = round(client.letzte_antwortzeit_ms or 0, 1)
        except Exception as e:
            erg["ok"] = False
            erg["fehler"] = str(e)
        finally:
            client.schliessen()
        erg["dauer_ms"] = round((time.monotonic() - t0) * 1000)
        return self._merke(erg)

    def sunspec_scan(self, rolle):
        geraet = Wechselrichter(self.regler.konfig[rolle], rolle)
        try:
            erg = {"test": "SunSpec-Scan", "rolle": rolle, "ok": True, **geraet.scan()}
            try:
                erg["steuerung"] = geraet.lese_steuerung()
            except Exception as e:
                erg["steuerung"] = {"fehler": str(e)}
            erg["messwerte"] = geraet.lese()
            if geraet.meter_unit:
                erg["smartmeter_einspeisung_w"] = geraet.lese_meter_einspeisung()
            erg["fremdsteuerung"] = self.regler.fremd.get(rolle)
            if not erg.get("model_704"):
                erg["hinweis_704"] = ("Model 704 nicht vorhanden: Begrenzung ueber Model 123 ohne Rueckfall-Timer "
                                      "(Wechselrichter behaelt bei Absturz des Pi den letzten Wert)")
            else:
                erg["hinweis_704"] = ("Model 704 vorhanden - wird erkannt, die Steuerung laeuft derzeit "
                                      "weiterhin ueber Model 123")
        except Exception as e:
            erg = {"test": "SunSpec-Scan", "rolle": rolle, "ok": False, "fehler": str(e)}
        finally:
            geraet.schliessen()
        return self._merke(erg)

    def steuerregister(self, rolle):
        geraet = self.regler.geraete[rolle]
        try:
            if not geraet.gescannt:
                geraet.scan()
            erg = {"test": "Steuerregister", "rolle": rolle, "ok": True, **geraet.lese_steuerung(),
                   "eigene_begrenzung": self.regler.eigene_begrenzung.get(rolle),
                   "fremdsteuerung": self.regler.fremd.get(rolle)}
        except Exception as e:
            erg = {"test": "Steuerregister", "rolle": rolle, "ok": False, "fehler": str(e)}
        return self._merke(erg)

    def ziehl(self):
        geraet = Ziehl(self.regler.konfig["ziehl"])
        try:
            erg = {"test": "ZIEHL-Vergleich", "ok": True, **geraet.diagnose()}
        except Exception as e:
            erg = {"test": "ZIEHL-Vergleich", "ok": False, "fehler": str(e)}
        finally:
            geraet.schliessen()
        return self._merke(erg)

    def smartmeter(self):
        geraet = Wechselrichter(self.regler.konfig["ueberschuss"], "ueberschuss")
        try:
            geraet.cfg = dict(geraet.cfg, meter_unit=0)
            geraet.scan()
            if not geraet.meter_unit:
                erg = {"test": "Smart Meter", "ok": False, "fehler": "kein Zaehler unter Unit 200-209/240 gefunden"}
            else:
                erg = {"test": "Smart Meter", "ok": True, "unit": geraet.meter_unit,
                       "model": geraet.meter_model[1], "einspeisung_w": geraet.lese_meter_einspeisung(),
                       "hinweis": "positiv = Einspeisung, negativ = Bezug"}
        except Exception as e:
            erg = {"test": "Smart Meter", "ok": False, "fehler": str(e)}
        finally:
            geraet.schliessen()
        return self._merke(erg)

    def plausibilitaet(self):
        ein = self.regler.eingang()
        erg = {"test": "Plausibilitaet", "e_ziehl": ein.e_ziehl, "p_voll": ein.p_voll, "e_sm": ein.e_sm}
        if ein.e_ziehl is not None and ein.p_voll is not None and ein.e_sm is not None:
            ersatz = ein.p_voll + ein.e_sm
            erg.update(ersatz=ersatz, abweichung_w=ein.e_ziehl - ersatz, ok=abs(ein.e_ziehl - ersatz) < 1000)
        else:
            erg.update(ok=False, fehler="nicht alle Messwerte verfuegbar")
        return self._merke(erg)

    def ausfall(self, szenario):
        try:
            erg = {"test": "Ausfall simulieren", "ok": True, **self.regler.ausfall_szenario(szenario)}
        except Exception as e:
            erg = {"test": "Ausfall simulieren", "ok": False, "fehler": str(e)}
        return self._merke(erg)

    # ====================================================================
    # Schreibtests
    # ====================================================================
    def _voraussetzung(self):
        if self.regler.betriebsart != "aus":
            raise TestFehler("Schreibtests nur in der Betriebsart 'Aus'")
        if self.laufend:
            raise TestFehler(f"Es laeuft bereits ein Test: {self.laufend['name']}")

    def begrenzung_starten(self, rolle, pct, dauer_s):
        pct = float(pct)
        dauer_s = float(dauer_s)
        if not 0 <= pct <= 100:
            raise TestFehler("Grenze muss zwischen 0 und 100 % liegen")
        if not 5 <= dauer_s <= 600:
            raise TestFehler("Dauer 5 bis 600 s")
        with self._lock:
            self._voraussetzung()
            cfg = self.regler.konfig[rolle]
            if not cfg["schreiben_erlaubt"]:
                raise TestFehler(f"{cfg['name']}: Schreiben ist in der Konfiguration gesperrt")
            geraet = self.regler.geraete[rolle]
            if not geraet.gescannt:
                geraet.scan()
            sicherung = geraet.lese_steuerung()
            if sicherung["ena"] == 1 and not self.regler.eigene_begrenzung.get(rolle):
                raise TestFehler(f"{cfg['name']}: Modbus-Begrenzung ist bereits aktiv ({sicherung['pct']:.1f} %, "
                                 f"Timeout {sicherung['rvrttms']} s) - wird vermutlich von einem anderen Geraet "
                                 "gesteuert. Test gesperrt.")
            self._abbruch.clear()
            self.laufend = {"name": f"Begrenzung {cfg['name']} {pct:.0f} %", "art": "begrenzung", "rolle": rolle,
                            "start": time.time(), "dauer_s": dauer_s, "pct": pct, "punkte": [], "meldung": "startet"}
            self.regler.test_aktiv = self.laufend["name"]
            self._thread = threading.Thread(target=self._begrenzung, args=(geraet, rolle, pct, dauer_s, sicherung),
                                            daemon=True, name="test")
            self._thread.start()
        return self.laufend

    def _begrenzung(self, geraet, rolle, pct, dauer_s, sicherung):
        lauf = self.laufend
        bezug = geraet.bezugsleistung()
        grenze_w = pct / 100 * bezug
        toleranz = max(100.0, 0.02 * bezug)
        erg = {"test": "Leistungsbegrenzung", "rolle": rolle, "geraet": self.regler.konfig[rolle]["name"],
               "pct": pct, "grenze_w": round(grenze_w), "dauer_s": dauer_s, "vorher_steuerung": sicherung,
               "zeit": time.time()}
        log.warning("TEST: %s auf %.1f %% (%.0f W) fuer %.0f s", rolle, pct, grenze_w, dauer_s)
        try:
            vorher = geraet.lese()
            erg["p_vorher_w"] = round(vorher["p_ac"])
            if vorher["p_ac"] <= grenze_w + toleranz:
                erg["hinweis"] = (f"Leistung vorher ({vorher['p_ac']:.0f} W) liegt schon unter der Grenze - "
                                  "die Wirkung ist kaum sichtbar, Test bei mehr PV wiederholen")
            t_schreib = time.monotonic()
            try:
                erg["schreibdauer_ms"] = round(geraet.schreibe_pct(pct, rvrt_s=int(dauer_s + 60)))
            except Exception as e:
                erg.update(ok=False, angenommen=False, fehler=f"Schreibbefehl abgelehnt: {e}",
                           ursache="Am Wechselrichter 'Steuerung erlauben' (Modbus) aktivieren und ggf. die IP "
                                   "des Pi unter 'Steuerung einschraenken' eintragen")
                return
            rueck = geraet.lese_steuerung()
            erg["zurueckgelesen"] = rueck
            erg["angenommen"] = rueck["ena"] == 1 and abs(rueck["pct"] - pct) < 0.5
            try:
                time.sleep(0.5)
                erg["wr_meldet_begrenzung"] = (geraet.lese_status_122() or {}).get("begrenzung_aktiv")
            except Exception as e:
                erg["wr_meldet_begrenzung"] = f"nicht lesbar: {e}"
            lauf["meldung"] = "laeuft"
            reaktion = None
            p_min = vorher["p_ac"]
            bat = []
            while time.monotonic() - t_schreib < dauer_s and not self._abbruch.is_set():
                w = geraet.lese()
                t = time.monotonic() - t_schreib
                lauf["punkte"].append({"t": round(t, 1), "p": round(w["p_ac"]), "grenze": round(grenze_w),
                                       "bat": None if w.get("batterie_w") is None else round(w["batterie_w"]),
                                       "soc": w.get("soc")})
                p_min = min(p_min, w["p_ac"])
                if w.get("batterie_w") is not None:
                    bat.append(w["batterie_w"])
                if reaktion is None and w["p_ac"] <= grenze_w + toleranz:
                    reaktion = t
                time.sleep(0.5)
            erg["abgebrochen"] = self._abbruch.is_set()
            erg["reaktionszeit_s"] = None if reaktion is None else round(reaktion, 1)
            erg["p_min_w"] = round(p_min)
            nach_reaktion = [p["p"] for p in lauf["punkte"] if reaction_nach(p, reaktion)]
            erg["ueberschwingen_w"] = round(max(nach_reaktion) - grenze_w) if nach_reaktion else None
            if bat:
                erg["batterie_mittel_w"] = round(sum(bat) / len(bat))
                erg["batterie_geladen"] = max(bat) > 50
            k3 = self.regler.konfig["k3"]["kuerzeste_zeit_s"]
            if reaktion is not None:
                gesamt = reaktion + self.regler.konfig["ziehl"]["takt_s"]
                erg["gesamt_reaktion_s"] = round(gesamt, 1)
                erg["k3_kuerzeste_s"] = k3
                erg["schneller_als_k3"] = gesamt < k3
            sichtbar = erg["p_vorher_w"] > grenze_w + toleranz
            erg["wirkung"] = (reaktion is not None) if sichtbar else None
            if not erg["angenommen"]:
                erg["ok"] = False
                erg["fehler"] = "Wert nicht uebernommen (Rueckgelesen weicht ab)"
            elif sichtbar and reaktion is None:
                erg["ok"] = False
                erg["fehler"] = ("Befehl angenommen" + (" und vom WR als aktiv gemeldet (StActCtl)"
                                 if erg.get("wr_meldet_begrenzung") is True else "")
                                 + ", aber KEINE Wirkung auf die AC-Leistung")
                erg["ursache"] = ("Moegliche Ursachen: Steuerungsprioritaeten am WR, eine andere Regelung "
                                  "(z. B. 'Steuerung weiterer Wechselrichter' / dynamische Einspeisebegrenzung) "
                                  "uebersteuert, Firmware wendet die Modbus-Grenze nicht auf die eigene "
                                  "AC-Leistung an. Test bei mehr PV wiederholen.")
            else:
                erg["ok"] = True
        except Exception as e:
            erg.update(ok=False, fehler=str(e))
        finally:
            try:
                geraet.stelle_wieder_her(sicherung)
                nachher = geraet.lese_steuerung()
                erg["nachher_steuerung"] = nachher
                erg["zurueckgesetzt"] = (nachher["ena"] == sicherung["ena"]
                                         and abs(nachher["pct"] - sicherung["pct"]) < 0.5
                                         and nachher["rvrttms"] == sicherung["rvrttms"])
            except Exception as e:
                erg["zurueckgesetzt"] = False
                erg["fehler_zuruecksetzen"] = (f"{e} - Rueckfall-Timer hebt die Grenze nach "
                                               f"{int(dauer_s + 60)} s auf")
            erg["punkte"] = lauf["punkte"]
            self._ende(erg)

    def probelauf_starten(self, pave_w, dauer_s, quelle="ziehl", sprung_nach_s=None, sprung_auf_w=None):
        pave_w, dauer_s = float(pave_w), float(dauer_s)
        if not 60 <= dauer_s <= 3600:
            raise TestFehler("Dauer 60 bis 3600 s")
        if pave_w <= 0 or pave_w > self.regler.konfig["netz"]["pave_w"]:
            raise TestFehler("Virtuelle Grenze muss zwischen 0 und der erlaubten Einspeisung liegen")
        if sprung_nach_s:
            sprung_nach_s, sprung_auf_w = float(sprung_nach_s), float(sprung_auf_w)
            if not 0 < sprung_nach_s < dauer_s or not 0 <= sprung_auf_w < pave_w:
                raise TestFehler("Sprung: Zeitpunkt innerhalb der Dauer, Zielwert unter der virtuellen Grenze")
        else:
            sprung_nach_s = sprung_auf_w = None
        with self._lock:
            self._voraussetzung()
            self._abbruch.clear()
            self.laufend = {"name": f"Probelauf {pave_w:.0f} W", "art": "probelauf", "start": time.time(),
                            "dauer_s": dauer_s, "punkte": [], "meldung": "laeuft"}
            self.regler.probelauf_starten(pave_w, dauer_s, quelle, sprung_nach_s, sprung_auf_w)
            self._thread = threading.Thread(target=self._probelauf, args=(pave_w, dauer_s, quelle),
                                            daemon=True, name="test")
            self._thread.start()
        return self.laufend

    def _probelauf(self, pave_w, dauer_s, quelle):
        lauf = self.laufend
        regler = self.regler
        erg = {"test": "Probelauf", "pave_w": pave_w, "dauer_s": dauer_s, "quelle": quelle, "zeit": time.time()}
        ueber_s = 0.0
        max_ueber = 0.0
        laengste = aktuell = 0.0
        sprung = None
        try:
            while regler.probelauf and not self._abbruch.is_set():
                s = regler.status()
                p = regler.probelauf or {}
                grenze = regler.regelung.P["pave_w"]
                e = s["e"]
                t = time.time() - lauf["start"]
                lauf["punkte"].append({"t": round(t, 1), "e": None if e is None else round(e), "grenze": grenze,
                                       "grenze_ue": None if s["grenze_ue"] is None else round(s["grenze_ue"]),
                                       "p_ue": None if s["p_ue"] is None else round(s["p_ue"])})
                if p.get("sprung_erfolgt") and sprung is None:
                    sprung = {"zeit": p["sprung_zeit"], "auf_w": p["sprung_auf_w"], "zurueck_s": None}
                if e is not None and e > grenze:
                    ueber_s += 0.5
                    aktuell += 0.5
                    laengste = max(laengste, aktuell)
                    max_ueber = max(max_ueber, e - grenze)
                else:
                    aktuell = 0.0
                    if sprung and sprung["zurueck_s"] is None and e is not None:
                        sprung["zurueck_s"] = round(time.time() - sprung["zeit"], 1)
                time.sleep(0.5)
            erg.update(ok=True, abgebrochen=self._abbruch.is_set(), zeit_ueber_grenze_s=ueber_s,
                       laengste_ueberschreitung_s=laengste, max_ueberschreitung_w=round(max_ueber))
            if sprung:
                erg["sprung"] = sprung
                k3 = regler.konfig["k3"]["kuerzeste_zeit_s"]
                if sprung["zurueck_s"] is not None:
                    erg["schneller_als_k3"] = sprung["zurueck_s"] < k3
                    erg["k3_kuerzeste_s"] = k3
        except Exception as e:
            erg.update(ok=False, fehler=str(e))
        finally:
            regler.probelauf_beenden("Test abgebrochen" if self._abbruch.is_set() else "Test beendet")
            erg["punkte"] = lauf["punkte"]
            self._ende(erg)

    def abbrechen(self, grund="Abbruch durch Benutzer", warten=False):
        if not self.laufend:
            return False
        log.warning("TEST abgebrochen: %s", grund)
        self._abbruch.set()
        if warten and self._thread is not None:
            self._thread.join(timeout=15)
        return True

    def _ende(self, erg):
        self.regler.test_aktiv = None
        self.laufend = None
        self._merke(erg)
        kurz = {k: v for k, v in erg.items() if k != "punkte"}
        log.warning("TEST-Ergebnis: %s", json.dumps(kurz, default=str, ensure_ascii=False))
        self.regler.verlauf.ereignis("test", f"{erg['test']}: {'ok' if erg.get('ok') else 'Fehler'}")

    def _merke(self, erg):
        erg.setdefault("zeit", time.time())
        self.ergebnisse.appendleft(erg)
        return erg


def reaction_nach(punkt, reaktion):
    return reaktion is not None and punkt["t"] >= reaktion + 2
