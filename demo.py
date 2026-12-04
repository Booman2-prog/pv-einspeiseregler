"""Demo auf dem PC - ohne echte Geraete.

Startet simulierte Geraete (ZIEHL, Verto als Volleinspeiser, Verto Plus mit Batterie und Smart
Meter) als echte Modbus-TCP-Server auf 127.0.0.1 und das Programm dagegen. Die Anlage reagiert
physikalisch auf die geschriebenen Grenzen: Sonne mit Wolken, wechselnder Hausverbrauch mit
Lastspruengen, Hybrid-Energiemanagement mit Batterie.

    python demo.py              -> http://localhost:5050
    python demo.py --port 8080 --schnell

Die eigene config.json wird nicht benutzt oder veraendert (Demo-Daten liegen im Temp-Ordner).
"""
import argparse
import math
import os
import random
import sys
import tempfile
import threading
import time
import webbrowser

HIER = os.path.dirname(os.path.abspath(__file__))
sys.path[:0] = [os.path.join(HIER, "Install"), os.path.join(HIER, "tests")]

import regler as regler_modul  # noqa: E402
import webui  # noqa: E402
from konfig import Konfig  # noqa: E402
from logziel import LOGZIEL, log  # noqa: E402
from sim_geraete import FroniusSim, ZiehlSim  # noqa: E402
from testfunktionen import Testfunktionen  # noqa: E402

PAVE = 40000


class DemoAnlage:
    """Physik der Anlage. pv-Leistungen folgen einer Sonnenkurve mit Wolken."""

    def __init__(self, ziehl, voll, ue, zeitraffer):
        self.ziehl, self.voll, self.ue = ziehl, voll, ue
        self.zeitraffer = zeitraffer
        self.haus = 2500.0
        self.soc = 45.0
        self.p_voll = self.p_ue = 0.0
        self.wolke = 1.0
        self.laeuft = True
        self.rnd = random.Random()
        self.manuell = None    # vom Benutzer gesetzte Ereignisse (Konsole)

    def sonne(self, t):
        # ein "Tag" dauert im Zeitraffer 20 min / 20 * zeitraffer
        phase = (t * self.zeitraffer / 1200.0) % 1.0
        return max(0.0, math.sin(math.pi * (0.15 + 0.7 * phase))) ** 1.3

    def lauf(self):
        t0 = time.time()
        dt = 0.1
        while self.laeuft:
            t = time.time() - t0
            # Wolken: langsamer Zufallsprozess
            self.wolke = min(1.0, max(0.35, self.wolke + self.rnd.gauss(0, 0.02)))
            if self.rnd.random() < 0.002:
                self.wolke = self.rnd.uniform(0.4, 1.0)
            s = self.sonne(t) * self.wolke
            pv_voll = 36000 * s          # 34 kWp, WR max. 33,3 kW
            pv_ue = 35000 * s
            # Hausverbrauch: Grundlast + gelegentliche grosse Verbraucher (Lastabwurf!)
            if self.rnd.random() < 0.004:
                self.haus = self.rnd.choice([800, 1500, 3000, 6000, 9000, 12000])
            self.haus = max(300.0, self.haus + self.rnd.gauss(0, 30))

            # Volleinspeiser folgt seiner Grenze mit endlicher Steilheit
            g = self.voll.grenze_w()
            ziel = min(pv_voll, 33300, g if g is not None else 1e9)
            self.p_voll += max(-20000 * dt, min(20000 * dt, ziel - self.p_voll))

            # Verto Plus: Energiemanagement regelt Smart Meter auf 0, Batterie 10 kW
            g = self.ue.grenze_w()
            grenze = min(33300, g if g is not None else 1e9)
            lade_max = 10000 if self.soc < 100 else 0
            entlade_max = 10000 if self.soc > 5 else 0
            if pv_ue >= self.haus:
                laden = min(lade_max, pv_ue - self.haus)
                ac = pv_ue - laden
                if ac > grenze:
                    laden = min(lade_max, laden + ac - grenze)
                    ac = min(grenze, pv_ue - laden)
            else:
                ac = min(grenze, pv_ue + min(entlade_max, self.haus - pv_ue))
            self.p_ue += max(-20000 * dt, min(20000 * dt, ac - self.p_ue))
            bat = max(-10000, min(10000, pv_ue - self.p_ue))
            self.soc = max(0.0, min(100.0, self.soc + bat * dt * self.zeitraffer / 3600 / 20000 * 100))

            self.voll.set_p_ac(self.p_voll)
            self.voll.set_st(4 if self.p_voll > 10 else 2)
            self.ue.set_p_ac(self.p_ue)
            self.ue.set_st(4 if self.p_ue > 10 else 2)
            self.ue.set_batterie(bat, self.soc)
            self.ue.set_meter_bezug(self.haus - self.p_ue)
            self.ziehl.set_einspeisung(self.p_voll + self.p_ue - self.haus)
            time.sleep(dt)


def quickedit_aus():
    """Windows: Klick ins Konsolenfenster ("Markieren") haelt sonst jede Ausgabe an."""
    if os.name != "nt":
        return
    try:
        import ctypes
        k = ctypes.windll.kernel32
        h = k.GetStdHandle(-10)
        modus = ctypes.c_uint32()
        if k.GetConsoleMode(h, ctypes.byref(modus)):
            k.SetConsoleMode(h, (modus.value & ~0x0040) | 0x0080)  # QUICK_EDIT aus, EXTENDED_FLAGS an
    except Exception:
        pass


def main():
    quickedit_aus()
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--port", type=int, default=5050)
    ap.add_argument("--schnell", action="store_true", help="Zeitraffer: ein Tag in 2 Minuten")
    ap.add_argument("--kein-browser", action="store_true")
    args = ap.parse_args()

    if not regler_modul.port_frei(args.port):
        print(f"Port {args.port} ist belegt - anderen Port waehlen: python demo.py --port 5051")
        sys.exit(1)

    ordner = tempfile.mkdtemp(prefix="einspeiseregler_demo_")
    regler_modul.ZUSTAND_DATEI = os.path.join(ordner, "zustand.json")

    ziehl = ZiehlSim(pave_w=PAVE)
    voll = FroniusSim(modell="Verto 33.3 (Demo)", fmt="float", wrtg=33300, batterie=False, meter_unit=None)
    ue = FroniusSim(modell="Verto Plus 33.3 (Demo)", fmt="int", wrtg=33300, batterie=True,
                    meter_unit=200, meter_fmt="int")

    k = Konfig(os.path.join(ordner, "config.json"))
    k.daten["netz"]["pave_w"] = PAVE
    k.daten["ziehl"].update(ip="127.0.0.1", port=ziehl.port)
    k.daten["volleinspeiser"].update(name="Verto (Demo-Volleinspeiser)", ip="127.0.0.1", port=voll.port,
                                     meter_unit=-1)
    k.daten["ueberschuss"].update(name="Verto Plus (Demo-Ueberschuss)", ip="127.0.0.1", port=ue.port)
    k.daten["logging"].update(ziel="pi", pi_pfad=os.path.join(ordner, "logs"))
    k.daten["web"]["port"] = args.port
    k.speichern(k.daten)

    anlage = DemoAnlage(ziehl, voll, ue, zeitraffer=10 if args.schnell else 1)
    threading.Thread(target=anlage.lauf, daemon=True).start()

    regler = regler_modul.Regler(k)
    regler.logging_einrichten()
    tests = Testfunktionen(regler)
    regler.starten()
    app = webui.erstelle_app(regler, tests)

    url = f"http://localhost:{args.port}"
    print("=" * 70)
    print(f" DEMO laeuft: {url}")
    print(" Simulierte Geraete - es wird NICHTS an echte Wechselrichter gesendet.")
    print(" Start in 'Simulation'. Unter 'Steuerung' auf Automatik oder Halbautomatik")
    print(" schalten und im Status den Energiefluss / Verlauf beobachten.")
    print(f" Demo-Daten und Log: {ordner}")
    print(" Beenden mit Strg+C")
    print("=" * 70)
    log.info("Demo gestartet")
    if not args.kein_browser:
        threading.Timer(1.5, lambda: webbrowser.open(url)).start()
    try:
        regler_modul.webserver(app, args.port)
    except KeyboardInterrupt:
        pass
    finally:
        anlage.laeuft = False
        regler.beenden()
        LOGZIEL.stoppen()
        for s in (ziehl, voll, ue):
            s.stop()


if __name__ == "__main__":
    main()
