"""Verlauf fuer die Grafik: Sekundenwerte (1 h) und 10-s-Mittelwerte (24 h) im Arbeitsspeicher,
Ereignisse, optional Tages-CSV im Logordner."""
import collections
import csv
import os
import threading
import time

FELDER = ["e_ziehl", "e_sm", "p_voll", "p_ue", "batterie_w", "haus", "grenze_ue", "grenze_voll",
          "pave", "ziel", "hand_ue", "hand_voll"]


class Verlauf:
    def __init__(self):
        self.sek = collections.deque(maxlen=3600)
        self.zehn = collections.deque(maxlen=8640)
        self.ereignisse = collections.deque(maxlen=500)
        self._puffer = []
        self._lock = threading.Lock()
        self.csv_ordner = None

    def punkt(self, werte, zeit=None):
        zeit = zeit or time.time()
        eintrag = {"t": round(zeit, 1), **{f: _rund(werte.get(f)) for f in FELDER}}
        with self._lock:
            self.sek.append(eintrag)
            self._puffer.append(eintrag)
            if len(self._puffer) >= 10 or (self._puffer and zeit - self._puffer[0]["t"] >= 10):
                mittel = {"t": self._puffer[-1]["t"]}
                for f in FELDER:
                    vals = [p[f] for p in self._puffer if p[f] is not None]
                    if f in ("grenze_ue", "grenze_voll", "pave", "ziel", "hand_ue", "hand_voll"):
                        mittel[f] = self._puffer[-1][f]
                    elif f == "e_ziehl":
                        mittel[f] = max(vals) if vals else None   # Spitzen der Einspeisung nicht wegmitteln
                    else:
                        mittel[f] = _rund(sum(vals) / len(vals)) if vals else None
                self.zehn.append(mittel)
                self._puffer = []
                self._csv(mittel)

    def ereignis(self, art, text, zeit=None):
        with self._lock:
            self.ereignisse.append({"t": round(zeit or time.time(), 1), "art": art, "text": text})

    def daten(self, sekunden):
        grenze = time.time() - sekunden
        with self._lock:
            quelle = self.sek if sekunden <= 3600 else self.zehn
            punkte = [p for p in quelle if p["t"] >= grenze]
            ereignisse = [e for e in self.ereignisse if e["t"] >= grenze]
        return {"felder": FELDER, "punkte": punkte, "ereignisse": ereignisse}

    def _csv(self, mittel):
        if not self.csv_ordner:
            return
        try:
            pfad = os.path.join(self.csv_ordner, time.strftime("verlauf_%Y-%m-%d.csv", time.localtime(mittel["t"])))
            neu = not os.path.exists(pfad)
            with open(pfad, "a", newline="", encoding="utf-8") as fh:
                w = csv.writer(fh, delimiter=";")
                if neu:
                    w.writerow(["zeit"] + FELDER)
                w.writerow([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(mittel["t"]))]
                           + ["" if mittel[f] is None else mittel[f] for f in FELDER])
        except OSError:
            pass


def _rund(v):
    return None if v is None else round(float(v))
