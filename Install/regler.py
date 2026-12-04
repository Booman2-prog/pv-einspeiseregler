"""PV-Einspeiseregler - Hauptprogramm.

Threads:
  * ZIEHL-Poller (Schutztakt, Standard 200 ms) - ruft bei jedem Messwert den Schnellschutz auf
  * je Wechselrichter ein Poller (Standard 1 s) - AC-Leistung, Batterie, Smart Meter, Steuerregister
  * Regelthread (Regeltakt, Standard 1 s) - Regelung, Schreiben, Verlauf, systemd-Watchdog
  * Weboberflaeche (Flask)
"""
import copy
import json
import os
import socket
import threading
import time

from geraete import AM_NETZ, Wechselrichter, Ziehl
from konfig import GERAETE_SCHLUESSEL, Konfig
from logziel import LOGZIEL, log
from regelung import Eingang, Regelung
from verlauf import Verlauf

ORDNER = os.path.dirname(os.path.abspath(__file__))
ZUSTAND_DATEI = os.path.join(ORDNER, "zustand.json")
BETRIEBSARTEN = ("automatik", "halbautomatik", "simulation", "aus")
ROLLEN = ("volleinspeiser", "ueberschuss")


def sd_notify(nachricht):
    adr = os.environ.get("NOTIFY_SOCKET")
    if not adr:
        return
    if adr.startswith("@"):
        adr = "\0" + adr[1:]
    try:
        with socket.socket(socket.AF_UNIX, socket.SOCK_DGRAM) as s:
            s.connect(adr)
            s.sendall(nachricht.encode())
    except (OSError, AttributeError):
        pass


class Messung:
    def __init__(self):
        self.werte = {}
        self.zeit = 0.0
        self.fehler = None
        self.fehler_seit = None

    def ok(self, werte):
        self.werte, self.zeit, self.fehler, self.fehler_seit = werte, time.time(), None, None

    def fehlgeschlagen(self, fehler):
        if self.fehler_seit is None:
            self.fehler_seit = time.time()
        self.fehler = str(fehler)

    def aktuell(self, max_alter):
        return self.fehler is None and time.time() - self.zeit <= max_alter

    def alsdict(self):
        return {"werte": self.werte, "alter_s": round(time.time() - self.zeit, 1) if self.zeit else None,
                "fehler": self.fehler}


class Steuerbox:
    def __init__(self):
        self.geraet = None
        self.fehler = None
        self.pin = None

    def aktiv(self, cfg):
        if not cfg.get("aktiv"):
            return False
        try:
            if self.geraet is None or self.pin != cfg["gpio"]:
                from gpiozero import DigitalInputDevice  # nur auf dem Pi vorhanden
                self.geraet = DigitalInputDevice(int(cfg["gpio"]), pull_up=None, active_state=True)
                self.pin = cfg["gpio"]
            wert = bool(self.geraet.value)
            self.fehler = None
            return wert if cfg.get("aktiv_bei", "high") == "high" else not wert
        except Exception as e:  # gpiozero fehlt oder GPIO nicht verfuegbar
            self.fehler = str(e)
            return False


class Regler:
    def __init__(self, konfig=None, geraete_fabrik=None):
        self.konfig = konfig or Konfig()
        self.fabrik = geraete_fabrik or {"ziehl": Ziehl, "wr": Wechselrichter}
        self.lock = threading.RLock()
        self.stop = threading.Event()
        self.verlauf = Verlauf()
        self.regelung = Regelung(self.konfig.regel_parameter())
        self.mess = {"ziehl": Messung(), "volleinspeiser": Messung(), "ueberschuss": Messung(),
                     "smartmeter": Messung()}
        self.steuer = {r: {} for r in ROLLEN}          # zurueckgelesene Steuerregister
        self.scan = {r: None for r in ("ziehl",) + ROLLEN}
        self.geschrieben = {r: None for r in ROLLEN}    # {"w", "pct", "zeit", "dauer_ms"}
        self.fremd = {r: None for r in ROLLEN}
        self.schreibfehler = {r: None for r in ROLLEN}
        self.ziehl_info = {"pave": None, "k3": None, "null_seit": None, "unplausibel": False}
        self.steuerbox = Steuerbox()
        self.steuerbox_aktiv = False
        self.letztes_ergebnis = None
        self.letzter_takt = 0.0
        self.test_aktiv = None          # Name des laufenden Schreibtests (Regler pausiert)
        self.probelauf = None           # {"pave_w", "bis", "quelle", ...}
        self.threads = []
        z = self._lade_zustand()
        self.betriebsart = z.get("betriebsart", "simulation")
        self.eigene_begrenzung = z.get("eigene_begrenzung", {r: False for r in ROLLEN})
        self.regelung.hand_ue = z.get("hand_ue")
        self.regelung.hand_voll = z.get("hand_voll")
        self.geraete = {}
        self._geraete_erzeugen(("ziehl",) + ROLLEN)
        self.konfig.beobachter.append(self._konfig_geaendert)

    # -- Zustand -----------------------------------------------------------
    def _lade_zustand(self):
        try:
            with open(ZUSTAND_DATEI, encoding="utf-8") as fh:
                return json.load(fh)
        except (OSError, ValueError):
            return {}

    def _speichere_zustand(self):
        daten = {"betriebsart": self.betriebsart, "eigene_begrenzung": self.eigene_begrenzung,
                 "hand_ue": self.regelung.hand_ue, "hand_voll": self.regelung.hand_voll}
        try:
            tmp = ZUSTAND_DATEI + ".tmp"
            with open(tmp, "w", encoding="utf-8") as fh:
                json.dump(daten, fh)
            os.replace(tmp, ZUSTAND_DATEI)
        except OSError as e:
            log.warning("Zustand nicht gespeichert: %s", e)

    # -- Geraete -----------------------------------------------------------
    def _geraete_erzeugen(self, rollen):
        for rolle in rollen:
            alt = self.geraete.get(rolle)
            if alt is not None:
                alt.schliessen()
            cfg = self.konfig[rolle]
            if rolle == "ziehl":
                self.geraete[rolle] = self.fabrik["ziehl"](cfg)
            else:
                self.geraete[rolle] = self.fabrik["wr"](cfg, rolle)
            self.scan[rolle] = None

    def _konfig_geaendert(self, aenderungen):
        neu_erzeugen = set()
        for g, k, alt, neu in aenderungen:
            if g == "web" and k == "passwort":
                log.info("Konfiguration: Web-Passwort geaendert")
            else:
                log.info("Konfiguration: %s.%s %s -> %s", g, k, alt, neu)
            if g in self.geraete and k in GERAETE_SCHLUESSEL:
                neu_erzeugen.add(g)
            elif g in self.geraete:
                self.geraete[g].cfg = self.konfig[g]
        with self.lock:
            self.regelung.parameter(self.konfig.regel_parameter())
            if neu_erzeugen:
                log.info("Verbindung wird neu aufgebaut: %s", ", ".join(sorted(neu_erzeugen)))
                self._geraete_erzeugen(neu_erzeugen)
        if any(g == "logging" for g, *_ in aenderungen):
            self.logging_einrichten()

    def logging_einrichten(self):
        LOGZIEL.einrichten(self.konfig["logging"])
        self.verlauf.csv_ordner = LOGZIEL.verzeichnis() if (self.konfig["logging"]["csv"]
                                                           and LOGZIEL.zustand == "aktiv") else None

    # -- Poller ------------------------------------------------------------
    def _schleife(self, name, takt_fn, arbeit):
        def lauf():
            while not self.stop.is_set():
                start = time.monotonic()
                try:
                    arbeit()
                except Exception as e:  # nie den Thread verlieren
                    log.exception("Fehler in %s: %s", name, e)
                    self.stop.wait(1)
                self.stop.wait(max(0.0, takt_fn() - (time.monotonic() - start)))
        t = threading.Thread(target=lauf, name=name, daemon=True)
        self.threads.append(t)
        return t

    def _ziehl_arbeit(self):
        geraet = self.geraete["ziehl"]
        m = self.mess["ziehl"]
        try:
            if self.scan["ziehl"] is None:
                vz = geraet.lese_vorzeichen()
                self.scan["ziehl"] = {"vorzeichen": vz, "zeit": time.time()}
                self._ziehl_parameter(geraet)
            e = geraet.lese_einspeisung()
        except Exception as ex:
            if m.fehler is None:
                log.warning("ZIEHL nicht erreichbar: %s", ex)
            m.fehlgeschlagen(ex)
            self.scan["ziehl"] = None
            self.stop.wait(1.0)
            return
        if m.fehler_seit is not None or m.zeit == 0:
            log.info("ZIEHL liefert Messwerte (%.0f W)", e)
        m.ok({"einspeisung": e, "antwortzeit_ms": geraet.client.letzte_antwortzeit_ms})
        if time.time() - self.scan["ziehl"]["zeit"] > 10:
            self.scan["ziehl"]["zeit"] = time.time()
            try:
                self._ziehl_parameter(geraet)
            except Exception as ex:
                log.debug("ZIEHL-Parameter: %s", ex)
        self._plausibilitaet(e)
        self._schnellschutz(e)

    def _ziehl_parameter(self, geraet):
        if self.konfig["netz"]["pave_aus_ziehl"]:
            pave = geraet.lese_pave()
            if pave != self.ziehl_info["pave"]:
                log.info("Pav,e laut ZIEHL: %s W", None if pave is None else round(pave))
            self.ziehl_info["pave"] = pave
        else:
            self.ziehl_info["pave"] = None
        k3 = geraet.lese_k3()
        if k3 is not None and k3 != self.ziehl_info["k3"]:
            log.warning("ZIEHL K3: %s", "frei" if k3 else "ABGESCHALTET")
        self.ziehl_info["k3"] = k3

    def _plausibilitaet(self, e):
        """Exakt 0 W am ZIEHL, obwohl die WR einspeisen -> misst nichts (Wandler fehlen/defekt)."""
        p = sum((self.mess[r].werte.get("p_ac") or 0) for r in ROLLEN if self.mess[r].aktuell(10))
        info = self.ziehl_info
        if e == 0 and p > 500:
            if info["null_seit"] is None:
                info["null_seit"] = time.time()
            elif (not info["unplausibel"]
                  and time.time() - info["null_seit"] > self.konfig["ziehl"]["null_warnung_s"]):
                info["unplausibel"] = True
                log.warning("ZIEHL misst 0 W, die Wechselrichter liefern %.0f W - Wandler? -> Ersatzmessung", p)
                self.verlauf.ereignis("warnung", "ZIEHL misst nichts - Ersatzmessung")
        elif e != 0:
            if info["unplausibel"]:
                log.info("ZIEHL misst wieder")
            info["null_seit"], info["unplausibel"] = None, False

    def _wr_arbeit(self, rolle):
        geraet = self.geraete[rolle]
        m = self.mess[rolle]
        try:
            if not geraet.gescannt:
                self.scan[rolle] = geraet.scan()
                log.info("%s erkannt: %s", rolle, self.scan[rolle])
            werte = geraet.lese()
            werte["antwortzeit_ms"] = geraet.client.letzte_antwortzeit_ms
        except Exception as ex:
            if m.fehler is None:
                log.warning("%s nicht erreichbar: %s", rolle, ex)
            m.fehlgeschlagen(ex)
            geraet.gescannt = False
            self.stop.wait(2.0)
            return
        if m.fehler_seit is not None:
            log.info("%s wieder erreichbar", rolle)
        m.ok(werte)
        if geraet.meter_unit:
            sm = self.mess["smartmeter"]
            try:
                sm.ok({"einspeisung": geraet.lese_meter_einspeisung(), "unit": geraet.meter_unit})
            except Exception as ex:
                sm.fehlgeschlagen(ex)
        if time.time() - self.steuer[rolle].get("zeit", 0) > 5:
            try:
                st = geraet.lese_steuerung()
                st["zeit"] = time.time()
                self.steuer[rolle] = st
                self._fremd_pruefen(rolle, st)
            except Exception as ex:
                self.steuer[rolle] = {"fehler": str(ex), "zeit": time.time()}

    def _fremd_pruefen(self, rolle, st):
        g = self.geschrieben[rolle]
        if self.test_aktiv:
            return
        meldung = None
        if g and self.eigene_begrenzung.get(rolle):
            if time.time() - g["zeit"] > 3 and (st["ena"] != 1 or abs(st["pct"] - g["pct"]) > 1.0):
                meldung = (f"Steuerwert wurde von anderer Stelle geaendert (geschrieben {g['pct']:.1f} %, "
                           f"gelesen {st['pct']:.1f} %, aktiv={st['ena']})")
        elif st.get("ena") == 1 and not self.eigene_begrenzung.get(rolle):
            meldung = (f"Modbus-Begrenzung aktiv ({st['pct']:.1f} %, Timeout {st['rvrttms']} s), "
                       "nicht von diesem Programm - wird von einem anderen Geraet gesteuert?")
        if meldung != self.fremd[rolle]:
            if meldung:
                log.warning("%s: %s", rolle, meldung)
            self.fremd[rolle] = meldung

    # -- Messwerte zusammenfassen ----------------------------------------------
    def eingang(self):
        cfg = self.konfig
        jetzt = time.time()
        mz, mv, mu, ms = (self.mess[k] for k in ("ziehl", "volleinspeiser", "ueberschuss", "smartmeter"))
        e_ziehl = mz.werte.get("einspeisung") if mz.aktuell(cfg["ziehl"]["max_alter_s"]) else None
        if self.ziehl_info["unplausibel"]:
            e_ziehl = None
        if self.probelauf and self.probelauf.get("quelle") == "smartmeter":
            e_ziehl = None
        e_sm = ms.werte.get("einspeisung") if ms.aktuell(cfg["ausfall"]["sm_max_alter_s"]) else None
        voll_ok = mv.aktuell(cfg["volleinspeiser"]["max_alter_s"])
        ue_ok = mu.aktuell(cfg["ueberschuss"]["max_alter_s"])
        return Eingang(
            zeit=jetzt, e_ziehl=e_ziehl, e_sm=e_sm,
            p_voll=mv.werte.get("p_ac") if voll_ok else None,
            p_ue=mu.werte.get("p_ac") if ue_ok else None,
            st_voll=mv.werte.get("st") if voll_ok else None,
            st_ue=mu.werte.get("st") if ue_ok else None,
            pave_ziehl=self.ziehl_info["pave"], k3=self.ziehl_info["k3"],
            steuerbox_aktiv=self.steuerbox_aktiv)

    def modus(self):
        """Wirksamer Modus fuer die Regelung."""
        if self.probelauf:
            return "automatik"
        return self.betriebsart

    def darf_schreiben(self):
        return self.modus() in ("automatik", "halbautomatik") and not self.test_aktiv

    # -- Schnellschutz -------------------------------------------------------
    def _schnellschutz(self, e):
        if self.modus() not in ("automatik", "halbautomatik", "simulation"):
            return
        if self.ziehl_info["unplausibel"] or (self.probelauf and self.probelauf.get("quelle") == "smartmeter"):
            return
        if self.modus() == "halbautomatik" and not self.konfig["ausfall"]["halbauto_schutz"]:
            return
        with self.lock:
            neu = self.regelung.schutz(e, time.time(), self.modus(), self.ziehl_info["pave"])
            if neu is None:
                return
            log.warning("Schnellschutz: Einspeisung %.0f W -> Ueberschuss-WR sofort auf %.0f W", e, neu)
            if self.darf_schreiben():
                self._schreibe("ueberschuss", neu, sofort=True)

    # -- Regeltakt -----------------------------------------------------------
    def _regel_arbeit(self):
        self.steuerbox_aktiv = self.steuerbox.aktiv(self.konfig["steuerbox"])
        LOGZIEL.pruefen()
        if self.probelauf and time.time() >= self.probelauf["bis"]:
            self.probelauf_beenden("Zeit abgelaufen")
        ein = self.eingang()
        with self.lock:
            if self.probelauf:
                self._probelauf_sprung()
            modus = self.modus()
            if modus == "aus":
                erg = self.regelung.takt(ein, "simulation")
                erg.begruendung.insert(0, "Betriebsart Aus: es wird nichts geschrieben")
            else:
                erg = self.regelung.takt(ein, modus)
            self.letztes_ergebnis = erg
            for art, text in erg.ereignisse:
                log.warning(text)
                self.verlauf.ereignis(art, text)
            if self.darf_schreiben():
                self._schreibe("ueberschuss", erg.grenze_ue)
                self._schreibe("volleinspeiser", erg.grenze_voll)
        mu = self.mess["ueberschuss"].werte
        self.verlauf.punkt({
            "e_ziehl": ein.e_ziehl, "e_sm": ein.e_sm, "p_voll": ein.p_voll, "p_ue": ein.p_ue,
            "batterie_w": mu.get("batterie_w") if ein.p_ue is not None else None, "haus": erg.haus,
            "grenze_ue": self._grenze_anzeige("ueberschuss", erg.grenze_ue),
            "grenze_voll": self._grenze_anzeige("volleinspeiser", erg.grenze_voll),
            "pave": erg.pave, "ziel": erg.ziel,
            "hand_ue": self.regelung.hand_ue if self.betriebsart == "halbautomatik" else None,
            "hand_voll": self.regelung.hand_voll if self.betriebsart == "halbautomatik" else None,
        }, ein.zeit)
        self.letzter_takt = time.time()
        if all(t.is_alive() for t in self.threads if t.name != "regelung"):
            sd_notify("WATCHDOG=1")

    def _grenze_anzeige(self, rolle, wert):
        if self.darf_schreiben():
            g = self.geschrieben[rolle]
            return g["w"] if (g and self.eigene_begrenzung.get(rolle)) else None
        return wert

    def _schreibe(self, rolle, soll, sofort=False):
        """Schreibt eine Grenze (W) bzw. hebt sie auf (None), wenn noetig."""
        geraet = self.geraete[rolle]
        cfg = self.konfig[rolle]
        if not cfg["schreiben_erlaubt"] or not geraet.gescannt:
            return
        g = self.geschrieben[rolle]
        jetzt = time.time()
        try:
            if soll is None:
                if self.eigene_begrenzung.get(rolle):
                    geraet.aufheben()
                    log.info("%s: Begrenzung aufgehoben", rolle)
                    self.eigene_begrenzung[rolle] = False
                    self.geschrieben[rolle] = None
                    self._speichere_zustand()
                return
            r = self.konfig["regelung"]
            noetig = (g is None or not self.eigene_begrenzung.get(rolle)
                      or abs(soll - g["w"]) >= r["schreib_min_aenderung_w"]
                      or (sofort and soll < g["w"] - 50)
                      or jetzt - g["zeit"] >= r["lebenszeichen_s"])
            if not noetig:
                return
            pct, dauer = geraet.schreibe_grenze_w(soll)
            if g is None or abs(soll - g["w"]) >= r["schreib_min_aenderung_w"]:
                log.info("%s: Grenze %.0f W (%.1f %%) geschrieben in %.0f ms", rolle, soll, pct, dauer)
            self.geschrieben[rolle] = {"w": soll, "pct": pct, "zeit": jetzt, "dauer_ms": dauer}
            if self.schreibfehler[rolle]:
                log.info("%s: Schreiben funktioniert wieder", rolle)
            self.schreibfehler[rolle] = None
            if not self.eigene_begrenzung.get(rolle):
                self.eigene_begrenzung[rolle] = True
                self.fremd[rolle] = None
                self._speichere_zustand()
        except Exception as e:
            if self.schreibfehler[rolle] is None:
                log.error("%s: Schreiben fehlgeschlagen: %s", rolle, e)
            self.schreibfehler[rolle] = str(e)

    def alle_aufheben(self):
        for rolle in ROLLEN:
            if self.eigene_begrenzung.get(rolle):
                self._schreibe(rolle, None)

    # -- Bedienung -----------------------------------------------------------
    def setze_betriebsart(self, neu, testfunktionen=None):
        if neu not in BETRIEBSARTEN:
            raise ValueError("unbekannte Betriebsart")
        if testfunktionen is not None and neu != "aus":
            testfunktionen.abbrechen("Betriebsart gewechselt", warten=True)
        with self.lock:
            alt = self.betriebsart
            if alt == neu:
                return
            self.betriebsart = neu
            # frischer Regelzustand: in Simulation/Aus berechnete Stufen duerfen nicht nachwirken
            self.regelung = self._frische_regelung()
            if neu == "halbautomatik":
                g_ue, g_voll = self.geschrieben["ueberschuss"], self.geschrieben["volleinspeiser"]
                erg = self.letztes_ergebnis
                self.regelung.setze_hand(
                    g_ue["w"] if g_ue else (erg.grenze_ue if erg else None),
                    g_voll["w"] if g_voll else (erg.grenze_voll if erg else None))
            if neu == "aus":
                self.alle_aufheben()
            self._speichere_zustand()
        log.warning("Betriebsart: %s -> %s", alt, neu)
        self.verlauf.ereignis("betrieb", f"Betriebsart {neu}")

    def setze_hand(self, ue_w, voll_w):
        """Halbautomatik: Vorgaben setzen und sofort senden. None = Begrenzung aufheben."""
        if self.betriebsart != "halbautomatik":
            raise ValueError("nur in Halbautomatik moeglich")
        with self.lock:
            self.regelung.setze_hand(ue_w, voll_w)
            self._speichere_zustand()
            erg = self.regelung.takt(self.eingang(), "halbautomatik")
            self.letztes_ergebnis = erg
            ergebnis = {}
            for rolle, soll in (("ueberschuss", erg.grenze_ue), ("volleinspeiser", erg.grenze_voll)):
                self.geschrieben[rolle] = None if soll is not None else self.geschrieben[rolle]
                self._schreibe(rolle, soll, sofort=True)
                try:
                    st = self.geraete[rolle].lese_steuerung()
                    self.steuer[rolle] = {**st, "zeit": time.time()}
                except Exception as e:
                    st = {"fehler": str(e)}
                ergebnis[rolle] = {"soll_w": soll, "gelesen": st, "fehler": self.schreibfehler[rolle]}
        log.info("Halbautomatik: Vorgaben Ueberschuss=%s W, Volleinspeiser=%s W", ue_w, voll_w)
        self.verlauf.ereignis("hand", f"Handvorgabe Ue={_w(ue_w)} Voll={_w(voll_w)}")
        return ergebnis

    # -- Probelauf (von testfunktionen) -------------------------------------------
    def probelauf_starten(self, pave_w, dauer_s, quelle="ziehl", sprung_nach_s=None, sprung_auf_w=None):
        with self.lock:
            self.regelung = self._frische_regelung()
            self.regelung.P["pave_w"] = pave_w
            self.probelauf = {"pave_w": pave_w, "start": time.time(), "bis": time.time() + dauer_s,
                              "quelle": quelle, "sprung_nach_s": sprung_nach_s, "sprung_auf_w": sprung_auf_w,
                              "sprung_erfolgt": False}
        log.warning("Probelauf gestartet: virtuelle Grenze %.0f W fuer %.0f s (Messung: %s)", pave_w, dauer_s, quelle)
        self.verlauf.ereignis("test", f"Probelauf {pave_w:.0f} W")

    def _probelauf_sprung(self):
        p = self.probelauf
        if p["sprung_nach_s"] and not p["sprung_erfolgt"] and time.time() - p["start"] >= p["sprung_nach_s"]:
            p["sprung_erfolgt"] = True
            p["sprung_zeit"] = time.time()
            self.regelung.P["pave_w"] = p["sprung_auf_w"]
            log.warning("Probelauf: Grenze springt auf %.0f W (Lastabwurf-Test)", p["sprung_auf_w"])
            self.verlauf.ereignis("test", f"Sprung auf {p['sprung_auf_w']:.0f} W")

    def probelauf_beenden(self, grund):
        with self.lock:
            if not self.probelauf:
                return
            self.probelauf = None
            self.regelung = self._frische_regelung()
            self.betriebsart = "aus"
            self.alle_aufheben()
            self._speichere_zustand()
        log.warning("Probelauf beendet (%s) - Betriebsart Aus, Begrenzungen aufgehoben", grund)
        self.verlauf.ereignis("test", f"Probelauf beendet: {grund}")

    def _frische_regelung(self):
        r = Regelung(self.konfig.regel_parameter())
        r.hand_ue, r.hand_voll = self.regelung.hand_ue, self.regelung.hand_voll
        return r

    def ausfall_szenario(self, szenario, sekunden=5):
        """Rechnet (ohne zu schreiben) durch, was die Regelung bei einem Ausfall tun wuerde."""
        with self.lock:
            kopie = copy.deepcopy(self.regelung)
            ein = self.eingang()
        if szenario == "ziehl":
            ein.e_ziehl = None
        elif szenario == "smartmeter":
            ein.e_sm = None
        elif szenario == "ziehl_und_smartmeter":
            ein.e_ziehl, ein.e_sm = None, None
        elif szenario == "ueberschuss":
            ein.p_ue, ein.st_ue = None, None
        elif szenario == "alles":
            ein.e_ziehl, ein.e_sm, ein.p_ue, ein.st_ue = None, None, None, None
        else:
            raise ValueError("unbekanntes Szenario")
        verlauf = []
        erg = None
        for i in range(int(sekunden)):
            ein.zeit += 1.0
            erg = kopie.takt(ein, "automatik")
            verlauf.append({"s": i + 1, "grenze_ue": _r(erg.grenze_ue), "grenze_voll": _r(erg.grenze_voll)})
        return {"szenario": szenario, "verlauf": verlauf, "messquelle": erg.messquelle,
                "begruendung": erg.begruendung, "grenze_ue": _r(erg.grenze_ue), "grenze_voll": _r(erg.grenze_voll)}

    # -- Status --------------------------------------------------------------
    def status(self):
        erg = self.letztes_ergebnis
        ein = self.regelung.letzte_eingabe
        mu = self.mess["ueberschuss"].werte
        cfg = self.konfig
        warnungen = []
        if self.ziehl_info["unplausibel"]:
            warnungen.append("ZIEHL misst 0 W, obwohl eingespeist wird - Ersatzmessung aktiv")
        if erg and erg.pave < cfg["netz"]["pave_w"] - 1:
            warnungen.append(f"Pav,e im ZIEHL ({erg.pave:.0f} W) ist kleiner als die Einstellung "
                             f"({cfg['netz']['pave_w']:.0f} W) - der kleinere Wert gilt")
        for r in ROLLEN:
            if self.fremd[r]:
                warnungen.append(f"{cfg[r]['name']}: {self.fremd[r]}")
            if self.schreibfehler[r]:
                warnungen.append(f"{cfg[r]['name']}: Schreiben fehlgeschlagen: {self.schreibfehler[r]}")
        if LOGZIEL.verworfen:
            warnungen.append(f"{LOGZIEL.verworfen} Log-Meldungen verworfen (Konsole/Logdatei blockiert) - "
                             "die Regelung laeuft unabhaengig davon weiter")
        if self.steuerbox_aktiv:
            warnungen.append("Steuerbox des Netzbetreibers aktiv - keine Erhoehung")
        if self.steuerbox.fehler and cfg["steuerbox"]["aktiv"]:
            warnungen.append(f"Steuerbox-Eingang: {self.steuerbox.fehler}")
        if self.betriebsart in ("simulation", "aus") and not self.probelauf:
            warnungen.append("Es wird nicht geregelt - Schutz nur durch ZIEHL K3")
        if erg and erg.k3_aus:
            warnungen.append("K3 hat die Anlage abgeschaltet")
        if self.regelung.hand_schutz and self.betriebsart == "halbautomatik":
            warnungen.append("Halbautomatik: Schutz hat eingegriffen (neue Vorgabe senden zum Zuruecksetzen)")
        return {
            "zeit": time.time(), "betriebsart": self.betriebsart, "modus": self.modus(),
            "test_aktiv": self.test_aktiv, "probelauf": self.probelauf,
            "e_ziehl": ein.e_ziehl if ein else None, "e_sm": ein.e_sm if ein else None,
            "p_voll": ein.p_voll if ein else None, "p_ue": ein.p_ue if ein else None,
            "batterie_w": mu.get("batterie_w"), "soc": mu.get("soc"),
            "e": erg.e if erg else None, "messquelle": erg.messquelle if erg else "",
            "haus": erg.haus if erg else None, "pave": erg.pave if erg else cfg["netz"]["pave_w"],
            "ziel": erg.ziel if erg else None, "stufe": erg.stufe if erg else 0,
            "grenze_ue": erg.grenze_ue if erg else None, "grenze_voll": erg.grenze_voll if erg else None,
            "begruendung": erg.begruendung if erg else [],
            "geschrieben": self.geschrieben, "eigene_begrenzung": self.eigene_begrenzung,
            "steuer": self.steuer, "fremd": self.fremd,
            "hand_ue": self.regelung.hand_ue, "hand_voll": self.regelung.hand_voll,
            "hand_schutz": self.regelung.hand_schutz,
            "geraete": {k: m.alsdict() for k, m in self.mess.items()},
            "namen": {r: cfg[r]["name"] for r in ROLLEN},
            "st": {r: self.mess[r].werte.get("st_text") for r in ROLLEN},
            "ziehl_info": self.ziehl_info, "steuerbox_aktiv": self.steuerbox_aktiv,
            "warnungen": warnungen, "logziel": LOGZIEL.zustand,
            "regeltakt_alter_s": round(time.time() - self.letzter_takt, 1) if self.letzter_takt else None,
        }

    # -- Start ---------------------------------------------------------------
    def starten(self):
        cfg = self.konfig
        self._schleife("ziehl", lambda: cfg["ziehl"]["takt_s"], self._ziehl_arbeit).start()
        for rolle in ROLLEN:
            self._schleife(rolle, lambda r=rolle: cfg[r]["takt_s"], lambda r=rolle: self._wr_arbeit(r)).start()
        self._schleife("regelung", lambda: cfg["regelung"]["takt_s"], self._regel_arbeit).start()
        log.info("Regler gestartet, Betriebsart %s", self.betriebsart)

    def beenden(self):
        self.stop.set()
        for t in self.threads:
            t.join(timeout=3)
        for g in self.geraete.values():
            g.schliessen()


def _r(v):
    return None if v is None else round(v)


def _w(v):
    return "frei" if v is None else f"{v:.0f}"


def port_frei(port):
    s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        s.bind(("0.0.0.0", int(port)))
        return True
    except OSError:
        return False
    finally:
        s.close()


def webserver(app, port):
    try:
        from waitress import serve  # optional, robuster als der Flask-Entwicklungsserver
    except ImportError:
        app.run(host="0.0.0.0", port=port, threaded=True, use_reloader=False)
    else:
        serve(app, host="0.0.0.0", port=port, threads=8)


def weboberflaeche_betreiben(app, konfig, stop):
    """Startet die Weboberflaeche. Ist der Port belegt (z. B. anderer Webserver), laeuft die
    Regelung trotzdem weiter - die Weboberflaeche wird alle 30 s erneut versucht."""
    gemeldet = None
    while not stop.is_set():
        port = int(konfig["web"]["port"])
        if not port_frei(port):
            if gemeldet != port:
                log.error("Port %d ist belegt (anderes Programm/Webserver) - Weboberflaeche nicht verfuegbar. "
                          "Die Regelung laeuft weiter. Abhilfe: 'web.port' in config.json aendern und "
                          "neu starten. Neuer Versuch alle 30 s.", port)
                gemeldet = port
            stop.wait(30)
            continue
        log.info("Weboberflaeche: http://<ip>:%d", port)
        try:
            webserver(app, port)
            return  # regulaer beendet
        except (OSError, SystemExit) as e:
            log.error("Weboberflaeche beendet (%s) - Regelung laeuft weiter, neuer Versuch in 30 s", e)
            stop.wait(30)


def main():
    import webui
    from testfunktionen import Testfunktionen
    konfig = Konfig()
    regler = Regler(konfig)
    regler.logging_einrichten()
    log.info("PV-Einspeiseregler startet (Logziel: %s)", LOGZIEL.zustand)
    tests = Testfunktionen(regler)
    regler.starten()
    sd_notify("READY=1")
    app = webui.erstelle_app(regler, tests)
    try:
        weboberflaeche_betreiben(app, konfig, regler.stop)
    except KeyboardInterrupt:
        pass
    finally:
        regler.beenden()
        LOGZIEL.stoppen()


if __name__ == "__main__":
    main()
