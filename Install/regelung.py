"""Regelalgorithmus - ohne Ein-/Ausgabe, damit vollstaendig testbar.

Begriffe (alle Leistungen in W):
  e        Einspeisung am Netzanschlusspunkt (positiv = ins Netz)
  p_voll   AC-Leistung Volleinspeiser
  p_ue     AC-Leistung Ueberschuss-Wechselrichter (z. B. Verto Plus)
  e_sm     Einspeisung des Ueberschuss-Zweigs am Smart Meter
  haus     Hausverbrauch im Ueberschuss-Zweig = p_ue - e_sm
  T        Ziel = wirksame Einspeisegrenze - Reserve

Grundregel (Vorrang Volleinspeiser): nur der Ueberschuss-WR wird geregelt:
  grenze_ue = p_ue + (T - e) - max(0, haus - haus_max)
            = min(haus, haus_max) + (T - p_voll)           (gleichwertig)
Untergrenze ist der Hausverbrauch (das Haus bleibt aus PV/Batterie versorgt).

Schutzkette, wenn e trotzdem ueber dem Ziel liegt (schneller als K3 im ZIEHL):
  Stufe 1 sofort (Schutztakt 200 ms): Ueberschuss-WR um die Ueberschreitung senken
  Stufe 2 nach t2: Ueberschuss-WR auf den Hausverbrauch (keine Einspeisung aus diesem Zweig)
  Stufe 3 nach t3: Volleinspeiser drosseln (Notfall)
"""
from dataclasses import dataclass, field
from typing import Optional

AM_NETZ = (4, 5)

STANDARD = {
    "pave_w": 40000.0,
    "reserve_w": 1500.0,
    "schutz_toleranz_w": 200.0,
    "schutz_reserve_w": 500.0,
    "haus_max_w": 10000.0,
    "haus_immer_decken": True,
    "nenn_voll_w": 33300.0,
    "nenn_ue_w": 33300.0,
    "rampe_hoch_w_s": 2000.0,
    "eskalation_stufe2_s": 1.0,
    "eskalation_stufe3_s": 2.0,
    "rueckfall_ue_w": 6700.0,
    "rueckfall_voll_w": 20000.0,
    "voll_freigabe_abstand_w": 500.0,
    "voll_steuerbar": True,
    "k3_erkennung_min_w": 2000.0,
    "k3_erkennung_fenster_s": 5.0,
    "k3_nachlauf_s": 600.0,
    "k3_extra_reserve_w": 2000.0,
}


@dataclass
class Eingang:
    zeit: float
    e_ziehl: Optional[float] = None
    e_sm: Optional[float] = None
    p_voll: Optional[float] = None
    p_ue: Optional[float] = None
    st_voll: Optional[int] = None
    st_ue: Optional[int] = None
    pave_ziehl: Optional[float] = None
    k3: Optional[bool] = None           # True = K3 zu (frei), False = abgeschaltet, None = unbekannt
    steuerbox_aktiv: bool = False


@dataclass
class Ergebnis:
    grenze_ue: Optional[float]          # None = keine Begrenzung (bzw. nicht steuerbar)
    grenze_voll: Optional[float]        # None = keine Begrenzung (Normalfall)
    e: Optional[float] = None
    messquelle: str = ""
    haus: Optional[float] = None
    pave: float = 0.0
    ziel: float = 0.0
    stufe: int = 0
    k3_aus: bool = False
    k3_nachlauf: bool = False
    begruendung: list = field(default_factory=list)
    ereignisse: list = field(default_factory=list)


class Regelung:
    def __init__(self, parameter=None):
        self.P = dict(STANDARD)
        if parameter:
            self.P.update(parameter)
        self.grenze_ue = None
        self.grenze_voll = None
        self.letzte_zeit = None
        self.ueber_seit = None
        self.stufe = 0
        self.k3_aus = False
        self.k3_nachlauf_bis = 0.0
        self.letzte_produktion = None      # Zeitpunkt, an dem zuletzt p_voll + p_ue > k3_erkennung_min_w
        self.letzte_eingabe = None
        self.letztes_ergebnis = None
        self.p_ue_zuletzt = None
        # Halbautomatik
        self.hand_ue = None
        self.hand_voll = None
        self.hand_schutz = False

    def parameter(self, neu):
        self.P.update(neu)

    # -- Hilfen --------------------------------------------------------------
    def wirksame_pave(self, pave_ziehl):
        pave = float(self.P["pave_w"])
        if pave_ziehl and pave_ziehl > 0:
            pave = min(pave, pave_ziehl)
        return pave

    def ziel(self, pave, jetzt):
        t = pave - self.P["reserve_w"]
        if jetzt < self.k3_nachlauf_bis:
            t -= self.P["k3_extra_reserve_w"]
        return t

    @staticmethod
    def messung(ein):
        if ein.e_ziehl is not None:
            return ein.e_ziehl, "ZIEHL"
        if ein.e_sm is not None and ein.p_voll is not None:
            return ein.p_voll + ein.e_sm, "Ersatz: Volleinspeiser + Smart Meter"
        return None, "keine Messung"

    @staticmethod
    def hausverbrauch(ein, e):
        if ein.e_sm is not None and ein.p_ue is not None:
            return max(0.0, ein.p_ue - ein.e_sm)
        if e is not None and ein.p_ue is not None and ein.p_voll is not None:
            return max(0.0, ein.p_voll + ein.p_ue - e)
        return None

    # -- K3-Erkennung ----------------------------------------------------------
    def _k3(self, ein, jetzt, erg):
        summe = (ein.p_voll or 0) + (ein.p_ue or 0)
        if summe > self.P["k3_erkennung_min_w"]:
            self.letzte_produktion = jetzt
        beide_aus = (ein.p_voll is not None and ein.p_ue is not None and ein.p_voll < 50 and ein.p_ue < 50
                     and ein.st_voll not in AM_NETZ and ein.st_ue not in AM_NETZ)
        if not self.k3_aus:
            ploetzlich = (beide_aus and self.letzte_produktion is not None
                          and jetzt - self.letzte_produktion <= self.P["k3_erkennung_fenster_s"])
            if ein.k3 is False or ploetzlich:
                self.k3_aus = True
                erg.ereignisse.append(("k3", "K3-Abschaltung erkannt" + (" (ZIEHL-Relaisstatus)" if ein.k3 is False
                                                                          else " (beide WR gleichzeitig vom Netz)")))
        else:
            wieder_da = ein.k3 is True or (ein.k3 is None and summe > 200)
            if wieder_da and ein.k3 is not False:
                self.k3_aus = False
                self.k3_nachlauf_bis = jetzt + self.P["k3_nachlauf_s"]
                erg.ereignisse.append(("k3", "Anlage nach K3-Abschaltung wieder am Netz - erhoehte Reserve"))

    # -- Automatik (Regeltakt) ---------------------------------------------------
    def takt(self, ein, modus="automatik"):
        """Ein Regeltakt (typisch 1 s). modus: automatik | simulation | halbautomatik."""
        jetzt = ein.zeit
        dt = 1.0 if self.letzte_zeit is None else max(0.05, min(10.0, jetzt - self.letzte_zeit))
        self.letzte_zeit = jetzt
        self.letzte_eingabe = ein
        if ein.p_ue is not None:
            self.p_ue_zuletzt = ein.p_ue
        P = self.P
        e, quelle = self.messung(ein)
        haus = self.hausverbrauch(ein, e)
        pave = self.wirksame_pave(ein.pave_ziehl)
        erg = Ergebnis(None, None, e=e, messquelle=quelle, haus=haus, pave=pave)
        self._k3(ein, jetzt, erg)
        T = self.ziel(pave, jetzt)
        erg.ziel = T
        erg.k3_aus = self.k3_aus
        erg.k3_nachlauf = jetzt < self.k3_nachlauf_bis
        b = erg.begruendung
        haus_boden = haus if (haus is not None and P["haus_immer_decken"]) else 0.0

        # --- Eskalationszeit messen
        if e is not None and e > T + P["schutz_toleranz_w"]:
            if self.ueber_seit is None:
                self.ueber_seit = jetzt
        else:
            self.ueber_seit = None
            self.stufe = 0
        ueber_dauer = 0.0 if self.ueber_seit is None else jetzt - self.ueber_seit

        # --- Sollwert Ueberschuss-WR
        alt_ue = self.grenze_ue
        if self.k3_aus:
            soll_ue = min(alt_ue if alt_ue is not None else haus_boden, haus_boden)
            b.append("K3 hat abgeschaltet: Grenzen eingefroren, Ueberschuss-WR nur Hausverbrauch")
        elif ein.p_ue is None:
            soll_ue = alt_ue
            b.append("Ueberschuss-WR nicht erreichbar")
        elif e is None:
            soll_ue = P["rueckfall_ue_w"]
            b.append(f"Keine Messung (ZIEHL und Smart Meter) -> Rueckfallwert {soll_ue:.0f} W")
        else:
            abzug = max(0.0, haus - P["haus_max_w"]) if haus is not None else 0.0
            soll_ue = ein.p_ue + (T - e) - abzug
            b.append(f"Ziel {T:.0f} W, Einspeisung {e:.0f} W ({quelle}) -> Spielraum {T - e:+.0f} W")
            if abzug > 0:
                b.append(f"Hausverbrauch ueber {P['haus_max_w']:.0f} W wird nicht eingerechnet (Lastabwurf-Schutz)")
            if ueber_dauer >= P["eskalation_stufe2_s"]:
                self.stufe = max(self.stufe, 2)
                soll_ue = min(soll_ue, haus_boden)
                b.append(f"Stufe 2: seit {ueber_dauer:.1f} s ueber Ziel -> Ueberschuss-WR nur Hausverbrauch")
            if soll_ue < haus_boden:
                soll_ue = haus_boden
                b.append(f"Untergrenze Hausverbrauch {haus_boden:.0f} W")

        if soll_ue is not None:
            soll_ue = max(0.0, min(float(P["nenn_ue_w"]), soll_ue))
            if alt_ue is not None and soll_ue > alt_ue:
                if self.k3_aus or ein.steuerbox_aktiv or self.grenze_voll is not None:
                    # keine Erhoehung - ausser bis zum Hausverbrauch (Haus bleibt versorgt)
                    soll_ue = max(alt_ue, min(soll_ue, haus_boden)) if not self.k3_aus else alt_ue
                    if ein.steuerbox_aktiv:
                        b.append("Steuerbox des Netzbetreibers aktiv: keine Erhoehung")
                    elif self.grenze_voll is not None:
                        b.append("Volleinspeiser ist gedrosselt: er bekommt freie Leistung zuerst")
                else:
                    soll_ue = min(soll_ue, alt_ue + P["rampe_hoch_w_s"] * dt)
        self.grenze_ue = soll_ue

        # --- Volleinspeiser (nur Notfall)
        alt_voll = self.grenze_voll
        soll_voll = alt_voll
        if self.k3_aus:
            pass
        elif not P["voll_steuerbar"]:
            soll_voll = None
            if ueber_dauer >= P["eskalation_stufe3_s"] or (ein.p_ue is None and e is not None and e > T):
                b.append("Volleinspeiser muesste gedrosselt werden, ist aber nicht beschreibbar")
        elif ein.p_ue is None and e is not None and ein.p_voll is not None:
            # Ueberschuss-WR nicht steuerbar -> notfalls Volleinspeiser regeln
            if e > T:
                soll_voll = max(0.0, ein.p_voll - (e - T))
                b.append("Notfall: Ueberschuss-WR nicht erreichbar -> Volleinspeiser geregelt")
        elif ein.p_ue is None and e is None:
            soll_voll = P["rueckfall_voll_w"] if alt_voll is None else min(alt_voll, P["rueckfall_voll_w"])
            b.append("Notfall: weder Messung noch Ueberschuss-WR -> Volleinspeiser auf Rueckfallwert")
        elif e is not None and ein.p_voll is not None and (
                ueber_dauer >= P["eskalation_stufe3_s"]
                or (ueber_dauer >= P["eskalation_stufe2_s"] and soll_ue is not None and soll_ue <= haus_boden + 100)):
            # Stufe 3 sofort, wenn Stufe 2 nichts mehr bringt (Ueberschuss-WR schon auf Hausverbrauch)
            self.stufe = 3
            neu = max(0.0, ein.p_voll - (e - T) - P["schutz_reserve_w"])
            soll_voll = neu if alt_voll is None else min(alt_voll, neu)
            b.append(f"Stufe 3 (Notfall): seit {ueber_dauer:.1f} s ueber Ziel -> Volleinspeiser auf {soll_voll:.0f} W")
        abstand = P["voll_freigabe_abstand_w"]
        if (alt_voll is not None and soll_voll is not None and soll_voll >= alt_voll and not self.k3_aus
                and not ein.steuerbox_aktiv and e is not None and e < T - abstand):
            # freie Leistung geht zuerst an den Volleinspeiser (geschlossener Regelkreis, Rampe)
            soll_voll = alt_voll + min(P["rampe_hoch_w_s"] * dt, (T - e) - abstand / 2)
            if soll_voll >= P["nenn_voll_w"]:
                soll_voll = None
                b.append("Volleinspeiser wieder frei")
        self.grenze_voll = soll_voll
        if self.stufe == 3 and alt_voll is None:
            erg.ereignisse.append(("notfall", "Notfall-Drosselung Volleinspeiser"))

        erg.grenze_ue, erg.grenze_voll, erg.stufe = self.grenze_ue, self.grenze_voll, self.stufe

        if modus == "halbautomatik":
            erg = self._halbautomatik(erg, e, pave)
        self.letztes_ergebnis = erg
        return erg

    # -- Halbautomatik -----------------------------------------------------------
    def setze_hand(self, ue, voll):
        self.hand_ue, self.hand_voll = ue, voll
        self.hand_schutz = False

    def _halbautomatik(self, erg, e, pave):
        if e is not None and e > pave:
            if not self.hand_schutz:
                erg.ereignisse.append(("schutz", "Halbautomatik: erlaubte Einspeisung ueberschritten - Schutz greift"))
            self.hand_schutz = True
        if self.hand_schutz:
            ue = _min(self.hand_ue, erg.grenze_ue)
            voll = _min(self.hand_voll, erg.grenze_voll)
            erg.begruendung.insert(0, "Halbautomatik mit aktivem Schutz (Handwert nur, wenn kleiner als Automatik)")
        else:
            ue, voll = self.hand_ue, self.hand_voll
            erg.begruendung.insert(0, "Halbautomatik: Handvorgaben")
        erg.grenze_ue, erg.grenze_voll = ue, voll
        return erg

    # -- Schnellschutz (200 ms) --------------------------------------------------
    def schutz(self, e_ziehl, jetzt, modus="automatik", pave_ziehl=None):
        """Wird mit jedem neuen ZIEHL-Messwert aufgerufen. Liefert eine neue (kleinere) Grenze
        fuer den Ueberschuss-WR oder None, wenn nichts zu tun ist."""
        if e_ziehl is None or self.k3_aus:
            return None
        P = self.P
        pave = self.wirksame_pave(pave_ziehl)
        if modus == "halbautomatik":
            if e_ziehl <= pave:
                return None
            self.hand_schutz = True
            grenze = _min(self.hand_ue, self.grenze_ue)
            T = self.ziel(pave, jetzt)
        else:
            T = self.ziel(pave, jetzt)
            if e_ziehl <= T + P["schutz_toleranz_w"]:
                return None
            grenze = self.grenze_ue
        if self.ueber_seit is None:
            self.ueber_seit = jetzt
        basis = self.p_ue_zuletzt if self.p_ue_zuletzt is not None else grenze
        if basis is None:
            return None
        if grenze is not None:
            basis = min(basis, grenze)
        neu = max(0.0, basis - (e_ziehl - T) - P["schutz_reserve_w"])
        letzte = self.letzte_eingabe
        if letzte is not None and P["haus_immer_decken"]:
            haus = self.hausverbrauch(letzte, self.messung(letzte)[0])
            if haus is not None:
                neu = max(neu, min(haus, basis))
        if grenze is not None and neu >= grenze - 100:
            return None
        self.grenze_ue = neu
        self.stufe = max(self.stufe, 1)
        if modus == "halbautomatik":
            self.hand_ue = _min(self.hand_ue, neu)
        return neu


def _min(a, b):
    if a is None:
        return b
    if b is None:
        return a
    return min(a, b)
