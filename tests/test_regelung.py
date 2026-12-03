"""Regelkreistests mit simulierter Anlage: 40 kW duerfen nicht so lange ueberschritten werden,
dass K3 ausloest; das Haus bleibt versorgt; die Batterie laedt; Ausfaelle werden beherrscht."""
import pytest

from anlage import Anlage, laengste_zeit_ueber, simuliere
from regelung import Eingang, Regelung

PAVE = 40000
RESERVE = 1500
K3_ZEIT = 3.0


def regelung(**kw):
    p = {"pave_w": PAVE, "reserve_w": RESERVE, "nenn_voll_w": 33300, "nenn_ue_w": 33300}
    p.update(kw)
    return Regelung(p)


def einschwingen(anlage, r, s=60, **kw):
    return simuliere(anlage, r, s, **kw)


def test_sonniger_tag_volleinspeiser_hat_vorrang():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=3000, soc=100)
    r = regelung()
    prot = einschwingen(a, r, 120)
    assert a.k3_ausloesungen == 0
    assert a.voll.p == pytest.approx(33000, abs=50), "Volleinspeiser muss voll einspeisen"
    ziel = PAVE - RESERVE
    assert ziel - 600 <= a.e <= ziel + 300, f"Einspeisung {a.e:.0f} soll am Ziel {ziel} liegen"
    assert a.ue.p >= a.haus, "Haus muss versorgt sein"
    assert laengste_zeit_ueber(prot, PAVE) < K3_ZEIT
    assert a.voll.grenze is None


def test_lastabwurf_wird_vor_k3_ausgeregelt():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=9000, soc=100)
    r = regelung()
    einschwingen(a, r, 90)

    def abwurf(t, anl):
        if t >= 95:
            anl.haus = 500     # 8,5 kW Verbraucher schaltet ab
    prot = simuliere(a, r, 40, ereignis=abwurf)
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT
    assert a.e <= PAVE - RESERVE + 300
    assert a.voll.grenze is None, "Volleinspeiser darf beim Lastabwurf nicht gedrosselt werden"


def test_grosser_lastabwurf_ueber_haus_max():
    """15 kW Verbrauch faellt weg - nur 10 kW sind als Spielraum eingerechnet."""
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=15000, soc=100)
    r = regelung(haus_max_w=10000)
    einschwingen(a, r, 90)
    assert a.e <= PAVE - RESERVE - 4000, "5 kW Hausverbrauch ueber haus_max duerfen nicht eingespeist werden"

    def abwurf(t, anl):
        if t >= 95:
            anl.haus = 0
    prot = simuliere(a, r, 40, ereignis=abwurf)
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT


def test_batterie_laedt_bei_begrenzung():
    a = Anlage(pv_voll=33000, pv_ue=25000, haus=2000, soc=40, bat_lade_max=10000)
    r = regelung()
    prot = einschwingen(a, r, 120)
    assert a.k3_ausloesungen == 0
    assert a.bat == pytest.approx(10000, abs=200), "Batterie soll mit voller Leistung laden"
    assert a.ue.p >= a.haus
    assert laengste_zeit_ueber(prot, PAVE) < K3_ZEIT


def test_haus_bleibt_versorgt_auch_bei_viel_volleinspeisung():
    a = Anlage(pv_voll=33300, pv_ue=20000, haus=8000, soc=100)
    r = regelung()
    prot = einschwingen(a, r, 120)
    assert min(p - h for p, h in zip(prot["p_ue"][-200:], prot["haus"][-200:])) >= -50
    assert a.e_sm > -100, "kein Netzbezug im Ueberschuss-Zweig"


def test_wolken_und_sonne_wechsel():
    a = Anlage(pv_voll=10000, pv_ue=10000, haus=2000, soc=100)
    r = regelung()

    def wetter(t, anl):
        if int(t) % 20 < 10:
            anl.pv_voll, anl.pv_ue = 33000, 33000
        else:
            anl.pv_voll, anl.pv_ue = 12000, 12000
    prot = simuliere(a, r, 200, ereignis=wetter)
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT


def test_ziehl_ausfall_ersatzmessung():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=3000, soc=100)
    r = regelung()
    prot = simuliere(a, r, 120, messung=lambda an, t: {"e_ziehl": None, "e_sm": an.e_sm})
    assert r.letztes_ergebnis.messquelle.startswith("Ersatz")
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, PAVE) < K3_ZEIT
    assert a.e <= PAVE - RESERVE + 300


def test_keine_messung_rueckfallwert():
    a = Anlage(pv_voll=33300, pv_ue=33000, haus=0, soc=100)
    r = regelung(rueckfall_ue_w=6700)
    prot = simuliere(a, r, 60, messung=lambda an, t: {"e_ziehl": None, "e_sm": None})
    assert r.grenze_ue == pytest.approx(6700)
    assert max(prot["e"][-100:]) <= PAVE, "auch ohne Messung und ohne Verbrauch keine Ueberschreitung"


def test_ueberschuss_wr_nicht_erreichbar_volleinspeiser_wird_geregelt():
    """Ueberschuss-WR behaelt seine letzte Grenze; faellt dann Hausverbrauch weg, muss der
    Volleinspeiser geregelt werden."""
    a = Anlage(pv_voll=33000, pv_ue=20000, haus=6000, soc=100)
    r = regelung()
    einschwingen(a, r, 60)
    prot = simuliere(a, r, 60, ue_erreichbar=lambda t: False,
                     ereignis=lambda t, an: setattr(an, "haus", 500))
    assert a.voll.grenze is not None, "Volleinspeiser muss im Notfall gedrosselt werden"
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT


def test_stufe3_volleinspeiser_wenn_er_allein_zu_viel_liefert():
    """Testnetz: Pav,e 10 kW, Symo 8,2 kW + GEN24 6 kW."""
    a = Anlage(pave=7000, nenn_voll=8200, nenn_ue=6000, pv_voll=1000, pv_ue=1000, haus=500, soc=100)
    r = regelung(pave_w=7000, reserve_w=500, nenn_voll_w=8200, nenn_ue_w=6000)
    simuliere(a, r, 20)

    def sonne(t, anl):   # Sonne kommt innerhalb von 20 s heraus
        anl.pv_voll = min(8200, anl.pv_voll + 360 * 0.1)
        anl.pv_ue = min(6000, anl.pv_ue + 250 * 0.1)
    prot = simuliere(a, r, 60, ereignis=sonne)
    assert a.voll.grenze is not None and a.voll.grenze < 8200
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * 7000) < K3_ZEIT
    assert a.ue.p >= a.haus - 50


def test_volleinspeiser_wird_wieder_freigegeben():
    a = Anlage(pave=7000, nenn_voll=8200, nenn_ue=6000, pv_voll=8200, pv_ue=6000, haus=500, soc=100)
    r = regelung(pave_w=7000, reserve_w=500, nenn_voll_w=8200, nenn_ue_w=6000)
    simuliere(a, r, 60)
    assert r.grenze_voll is not None
    a.pv_voll = 5000          # Wolke: Volleinspeiser allein bleibt unter dem Ziel
    prot = simuliere(a, r, 60)
    assert r.grenze_voll is None, "nach Ende der Ueberschreitung muss der Volleinspeiser wieder frei sein"
    assert a.ue.p >= a.haus - 50
    assert laengste_zeit_ueber(prot, 1.02 * 7000) < K3_ZEIT


def test_k3_abschaltung_wird_erkannt_und_kein_wiederholtes_ausloesen():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=3000, soc=100, k3_zeit=0.5)
    r = regelung(eskalation_stufe2_s=5, eskalation_stufe3_s=8)  # absichtlich zu langsam
    einschwingen(a, r, 60)
    a.haus = 0
    a.pave = 36000           # simuliert: K3 loest aus
    simuliere(a, r, 10)
    assert a.k3_ausloesungen >= 1
    assert r.k3_aus
    a.pave = PAVE
    vorher = a.k3_ausloesungen
    simuliere(a, r, 120)
    assert not r.k3_aus
    assert a.k3_ausloesungen == vorher, "nach dem Wiederzuschalten darf K3 nicht erneut ausloesen"


def test_k3_status_aus_ziehl():
    r = regelung()
    ein = Eingang(zeit=0, e_ziehl=-500, p_voll=0, p_ue=0, st_voll=2, st_ue=2, k3=False)
    erg = r.takt(ein)
    assert erg.k3_aus and any(a == "k3" for a, _ in erg.ereignisse)


def test_pave_aus_ziehl_kleiner_gilt():
    r = regelung()
    erg = r.takt(Eingang(zeit=0, e_ziehl=0, e_sm=0, p_voll=0, p_ue=0, pave_ziehl=10000))
    assert erg.pave == 10000 and erg.ziel == 10000 - RESERVE


def test_steuerbox_verhindert_erhoehung():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=3000, soc=100)
    r = regelung()
    einschwingen(a, r, 60)
    g = r.grenze_ue
    a.haus = 8000
    simuliere(a, r, 30, messung=lambda an, t: {"e_ziehl": an.e, "e_sm": an.e_sm, "steuerbox": True})
    assert r.grenze_ue <= g + 1


def test_schnellschutz_reagiert_sofort():
    r = regelung()
    r.takt(Eingang(zeit=0, e_ziehl=38000, e_sm=5000, p_voll=33000, p_ue=8000))
    alt = r.grenze_ue
    neu = r.schutz(41000, 0.2)
    assert neu is not None and neu < alt
    assert r.schutz(38000, 0.4) is None


def test_halbautomatik_handwerte_und_schutz():
    r = regelung()
    r.setze_hand(20000, None)
    erg = r.takt(Eingang(zeit=0, e_ziehl=30000, e_sm=10000, p_voll=20000, p_ue=12000), "halbautomatik")
    assert erg.grenze_ue == 20000 and erg.grenze_voll is None
    # Ueberschreitung der erlaubten Einspeisung -> Schutz greift
    assert r.schutz(41000, 1.0, "halbautomatik") is not None
    assert r.hand_schutz
    erg = r.takt(Eingang(zeit=1.2, e_ziehl=41000, e_sm=10000, p_voll=31000, p_ue=12000), "halbautomatik")
    assert erg.grenze_ue < 20000
    r.setze_hand(15000, None)
    assert not r.hand_schutz


def test_halbautomatik_im_regelkreis_haelt_grenze():
    a = Anlage(pv_voll=33000, pv_ue=33000, haus=1000, soc=100)
    r = regelung()
    r.setze_hand(33000, None)           # Handwert viel zu hoch
    prot = simuliere(a, r, 60, modus="halbautomatik")
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT
    assert a.e <= PAVE


@pytest.mark.parametrize("seed", range(8))
@pytest.mark.parametrize("totzeit", [0.8, 2.0])
def test_zufaellige_last_und_wolken(seed, totzeit):
    import random
    rnd = random.Random(seed)
    a = Anlage(pv_voll=20000, pv_ue=20000, haus=3000, soc=rnd.uniform(20, 100), totzeit=totzeit)
    r = regelung()
    plan = sorted((rnd.uniform(0, 600), rnd.choice(["haus", "pv"]), rnd.random()) for _ in range(80))

    def ereignis(t, anl):
        while plan and plan[0][0] <= t:
            _, art, x = plan.pop(0)
            if art == "haus":
                anl.haus = x * 12000
            else:
                anl.pv_voll, anl.pv_ue = 33300 * (0.3 + 0.7 * x), 33300 * (0.3 + 0.7 * rnd.random())
    prot = simuliere(a, r, 600, ereignis=ereignis)
    assert a.k3_ausloesungen == 0
    assert laengste_zeit_ueber(prot, 1.02 * PAVE) < K3_ZEIT
    # Haus: im eingeschwungenen Zustand kein Netzbezug im Ueberschuss-Zweig, wenn PV reicht
    assert r.grenze_voll is None or a.e > PAVE - RESERVE - 2000


def test_messung_im_testnetz_10kw_mit_ziehl_ohne_wandler():
    """ZIEHL misst 0 (keine Wandler): der Regler bekommt e_ziehl=None und nutzt die Ersatzmessung."""
    r = regelung(pave_w=10000, nenn_voll_w=8200, nenn_ue_w=6000)
    erg = r.takt(Eingang(zeit=0, e_ziehl=None, e_sm=-499, p_voll=0, p_ue=0))
    assert erg.messquelle.startswith("Ersatz") and erg.e == pytest.approx(-499)
