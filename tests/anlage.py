"""Physikalisches Modell der Anlage fuer Regelkreistests (zeitdiskret, ohne Netzwerk).

  * Wechselrichter folgen einer neuen Grenze erst nach einer Totzeit und mit begrenzter Steilheit
  * Verto Plus (Hybrid): eigenes Energiemanagement regelt den Smart Meter auf 0 (Batterie laden /
    entladen); was ueber der AC-Grenze liegt, geht zusaetzlich in die Batterie (bis zur max. Ladeleistung)
  * ZIEHL K3: schaltet beide WR ab, wenn die Einspeisung laenger als k3_zeit ueber 1,02 x Pav,e liegt
"""
from regelung import Eingang


class WR:
    def __init__(self, nenn, totzeit=0.8, steilheit_w_s=20000):
        self.nenn = nenn
        self.p = 0.0
        self.grenze = None
        self.auftraege = []          # (wirksam_ab, grenze)
        self.totzeit = totzeit
        self.steilheit = steilheit_w_s
        self.schreibvorgaenge = 0

    def schreibe(self, t, grenze):
        self.auftraege.append((t + self.totzeit, grenze))
        self.schreibvorgaenge += 1

    def wirksame_grenze(self, t):
        while self.auftraege and self.auftraege[0][0] <= t:
            self.grenze = self.auftraege.pop(0)[1]
        return self.nenn if self.grenze is None else min(self.nenn, self.grenze)

    def folge(self, ziel, dt):
        schritt = self.steilheit * dt
        self.p += max(-schritt, min(schritt, ziel - self.p))


class Anlage:
    def __init__(self, pave=40000, nenn_voll=33300, nenn_ue=33300, pv_voll=0, pv_ue=0, haus=1000,
                 soc=100.0, bat_kap_wh=20000, bat_lade_max=10000, bat_entlade_max=10000, k3_zeit=3.0,
                 totzeit=0.8):
        self.pave = pave
        self.voll = WR(nenn_voll, totzeit)
        self.ue = WR(nenn_ue, totzeit)
        self.pv_voll, self.pv_ue, self.haus = pv_voll, pv_ue, haus
        self.soc, self.kap = soc, bat_kap_wh
        self.lade_max, self.entlade_max = bat_lade_max, bat_entlade_max
        self.bat = 0.0                # + laedt
        self.k3_zeit = k3_zeit
        self.k3_ueber_seit = None
        self.k3_aus_bis = None
        self.k3_ausloesungen = 0
        self.t = 0.0

    @property
    def e(self):
        return self.voll.p + self.ue.p - self.haus

    @property
    def e_sm(self):
        return self.ue.p - self.haus

    def schritt(self, dt):
        t = self.t
        k3_aus = self.k3_aus_bis is not None and t < self.k3_aus_bis
        if self.k3_aus_bis is not None and t >= self.k3_aus_bis:
            self.k3_aus_bis = None
        g_voll = self.voll.wirksame_grenze(t)
        g_ue = self.ue.wirksame_grenze(t)
        if k3_aus:
            self.voll.p = self.ue.p = 0.0
            self.bat = 0.0
        else:
            self.voll.folge(min(self.pv_voll, g_voll), dt)
            # Hybrid-Energiemanagement: Ziel Smart Meter = 0
            kann_laden = self.soc < 100
            kann_entladen = self.soc > 5
            if self.pv_ue >= self.haus:
                laden = min(self.lade_max, self.pv_ue - self.haus) if kann_laden else 0.0
                ac = self.pv_ue - laden
                if ac > g_ue:  # AC-Grenze: Rest in die Batterie, sonst PV abregeln
                    zusatz = min(self.lade_max - laden, ac - g_ue) if kann_laden else 0.0
                    laden += zusatz
                    ac = min(g_ue, self.pv_ue - laden)
            else:
                entladen = min(self.entlade_max, self.haus - self.pv_ue) if kann_entladen else 0.0
                ac = min(g_ue, self.pv_ue + entladen)
                laden = -(ac - self.pv_ue)
            self.ue.folge(ac, dt)
            self.bat = self.pv_ue - self.ue.p
            self.bat = max(-self.entlade_max, min(self.lade_max, self.bat))
            self.soc = max(0.0, min(100.0, self.soc + self.bat * dt / 3600 / self.kap * 100))
        # ZIEHL K3
        if not k3_aus and self.e > 1.02 * self.pave:
            if self.k3_ueber_seit is None:
                self.k3_ueber_seit = t
            elif t - self.k3_ueber_seit >= self.k3_zeit:
                self.k3_ausloesungen += 1
                self.k3_aus_bis = t + 30
                self.k3_ueber_seit = None
        else:
            self.k3_ueber_seit = None
        self.t += dt

    def am_netz(self):
        return not (self.k3_aus_bis is not None and self.t < self.k3_aus_bis)


def simuliere(anlage, regelung, dauer, ereignis=None, modus="automatik", schutz_takt=0.2, regel_takt=1.0,
              schreib_min=300, dt=0.1, messung=None, ue_erreichbar=lambda t: True):
    """Regelkreis: Schnellschutz alle schutz_takt, Regelung alle regel_takt. Rueckgabe: Protokoll."""
    prot = {"e": [], "p_ue": [], "haus": [], "bat": [], "t": []}
    geschrieben = {"ue": None, "voll": None}
    naechster_schutz = naechster_takt = 0.0
    ende = anlage.t + dauer
    messung = messung or (lambda a, t: {"e_ziehl": a.e, "e_sm": a.e_sm})

    def schreibe(rolle, wert, sofort=False):
        wr = anlage.ue if rolle == "ue" else anlage.voll
        alt = geschrieben[rolle]
        if wert is None:
            if alt is not None:
                wr.schreibe(anlage.t, None)
                geschrieben[rolle] = None
            return
        if alt is None or abs(wert - alt) >= schreib_min or (sofort and wert < alt - 50):
            wr.schreibe(anlage.t, wert)
            geschrieben[rolle] = wert

    while anlage.t < ende - 1e-9:
        t = anlage.t
        if ereignis:
            ereignis(t, anlage)
        m = messung(anlage, t)
        if t >= naechster_schutz - 1e-9:
            naechster_schutz += schutz_takt
            if modus != "simulation" and m.get("e_ziehl") is not None:
                neu = regelung.schutz(m["e_ziehl"], t, modus)
                if neu is not None and ue_erreichbar(t):
                    schreibe("ue", neu, sofort=True)
        if t >= naechster_takt - 1e-9:
            naechster_takt += regel_takt
            am_netz = anlage.am_netz()
            ein = Eingang(zeit=t, e_ziehl=m.get("e_ziehl"), e_sm=m.get("e_sm"), p_voll=anlage.voll.p,
                          p_ue=anlage.ue.p if ue_erreichbar(t) else None,
                          st_voll=4 if am_netz else 2, st_ue=(4 if am_netz else 2) if ue_erreichbar(t) else None,
                          pave_ziehl=m.get("pave_ziehl"), k3=m.get("k3"), steuerbox_aktiv=m.get("steuerbox", False))
            erg = regelung.takt(ein, modus)
            if modus != "simulation":
                if ue_erreichbar(t):
                    schreibe("ue", erg.grenze_ue)
                schreibe("voll", erg.grenze_voll)
        anlage.schritt(dt)
        prot["t"].append(anlage.t)
        prot["e"].append(anlage.e)
        prot["p_ue"].append(anlage.ue.p)
        prot["haus"].append(anlage.haus)
        prot["bat"].append(anlage.bat)
    return prot


def laengste_zeit_ueber(prot, grenze, dt=0.1):
    laengste = aktuell = 0.0
    for e in prot["e"]:
        aktuell = aktuell + dt if e > grenze else 0.0
        laengste = max(laengste, aktuell)
    return laengste
