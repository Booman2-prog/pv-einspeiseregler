"""Regler, Testfunktionen und Weboberflaeche gegen simulierte Geraete (echte Modbus-TCP-Verbindungen).

Aufbau wie im Testnetz: ZIEHL (Pav,e 10 kW), Symo als Volleinspeiser (wird von anderem Geraet
gesteuert, nur lesen), GEN24 mit Batterie und Smart Meter (Unit 201) als Ueberschuss-Anlage.
"""
import base64
import threading
import time

import pytest

import regler as regler_modul
from konfig import Konfig
from sim_geraete import FroniusSim, ZiehlSim
from testfunktionen import TestFehler, Testfunktionen


def warte(bedingung, timeout=5.0):
    ende = time.time() + timeout
    while time.time() < ende:
        if bedingung():
            return True
        time.sleep(0.05)
    return False


class Umgebung:
    def __init__(self, tmp_path, monkeypatch):
        monkeypatch.setattr(regler_modul, "ZUSTAND_DATEI", str(tmp_path / "zustand.json"))
        self.ziehl = ZiehlSim(pave_w=10000)
        self.symo = FroniusSim(modell="Symo 8.2-3-M", wrtg=8200, batterie=False, meter_unit=None, ena=1, rvrt=11)
        self.gen24 = FroniusSim()
        k = Konfig(str(tmp_path / "config.json"))
        k.daten["netz"]["pave_w"] = 10000
        k.daten["ziehl"].update(ip="127.0.0.1", port=self.ziehl.port, takt_s=0.1, max_alter_s=1.0)
        k.daten["volleinspeiser"].update(name="Symo", ip="127.0.0.1", port=self.symo.port, schreiben_erlaubt=False,
                                         nennleistung_w=8200, takt_s=0.2, max_alter_s=2.0)
        k.daten["ueberschuss"].update(name="GEN24", ip="127.0.0.1", port=self.gen24.port, nennleistung_w=6000,
                                      takt_s=0.2, max_alter_s=2.0)
        k.daten["regelung"]["takt_s"] = 0.3
        k.daten["logging"]["ziel"] = "aus"
        self.konfig = k
        self.regler = regler_modul.Regler(k)
        self.tests = Testfunktionen(self.regler)
        self.anlage_laeuft = True
        self.pv_ue = 5000
        self.haus = 1000
        threading.Thread(target=self._anlage, daemon=True).start()
        self.regler.starten()

    def _anlage(self):
        """GEN24 folgt seiner Grenze, Smart Meter und ZIEHL rechnen mit."""
        while self.anlage_laeuft:
            g = None if getattr(self, "ignoriert_grenze", False) else self.gen24.grenze_w()
            p_ue = self.pv_ue if g is None else min(self.pv_ue, g)
            self.gen24.set_p_ac(p_ue)
            self.gen24.set_meter_bezug(self.haus - p_ue)
            self.symo.set_p_ac(8000)
            self.ziehl.set_einspeisung(8000 + p_ue - self.haus)
            time.sleep(0.05)

    def stop(self):
        self.anlage_laeuft = False
        self.tests.abbrechen(warten=True)
        self.regler.beenden()
        for s in (self.ziehl, self.symo, self.gen24):
            s.stop()


@pytest.fixture
def umg(tmp_path, monkeypatch):
    u = Umgebung(tmp_path, monkeypatch)
    assert warte(lambda: u.regler.geraete["ueberschuss"].gescannt and u.regler.mess["ziehl"].zeit > 0)
    yield u
    u.stop()


def test_erkennung_und_fremdsteuerung(umg):
    r = umg.regler
    assert warte(lambda: r.fremd["volleinspeiser"] is not None)
    assert "anderen Geraet" in r.fremd["volleinspeiser"]
    assert r.scan["ueberschuss"]["meter_unit"] == 201
    assert warte(lambda: r.eingang().e_sm is not None)
    s = r.status()
    assert s["betriebsart"] == "simulation"
    assert any("nicht geregelt" in w for w in s["warnungen"])


def test_simulation_schreibt_nicht(umg):
    time.sleep(1.0)
    assert umg.gen24.steuerung()["ena"] == 0
    assert umg.regler.letztes_ergebnis.grenze_ue is not None


def test_automatik_regelt_und_schnellschutz(umg):
    r = umg.regler
    r.setze_betriebsart("automatik", umg.tests)
    # Ziel 8500 W, Symo 8000 W -> GEN24 darf Haus (1000) + 500 W
    assert warte(lambda: umg.gen24.steuerung()["ena"] == 1)
    assert warte(lambda: abs(umg.gen24.grenze_w() - 1500) < 350, 8)
    assert umg.symo.steuerung()["rvrt"] == 11, "Symo (Schreiben gesperrt) darf nie beschrieben werden"
    # Lastabwurf: Haus 1000 -> 0, Einspeisung steigt -> Schnellschutz
    umg.haus = 0
    assert warte(lambda: umg.gen24.grenze_w() <= 600, 3)
    # Aus hebt die eigene Begrenzung auf
    r.setze_betriebsart("aus", umg.tests)
    assert umg.gen24.steuerung()["ena"] == 0


def test_halbautomatik_senden_und_schutz(umg):
    r = umg.regler
    umg.pv_ue = 2500           # vorher unter Pav,e: 8000 + 2500 - 1000 = 9500 W
    assert warte(lambda: (r.eingang().e_ziehl or 0) == pytest.approx(9500, abs=50))
    r.setze_betriebsart("halbautomatik", umg.tests)
    umg.pv_ue = 5000
    erg = r.setze_hand(3000, None)
    assert erg["ueberschuss"]["gelesen"]["ena"] == 1
    assert erg["ueberschuss"]["gelesen"]["pct"] == pytest.approx(50)
    # 3 kW + 8 kW Symo - 1 kW Haus = 10 kW = Pav,e; Haus faellt weg -> ueber Pav,e -> Schutz
    umg.haus = 0
    assert warte(lambda: r.regelung.hand_schutz, 3)
    assert warte(lambda: umg.gen24.grenze_w() < 3000, 3)


def test_ausfall_szenario(umg):
    time.sleep(0.6)
    erg = umg.tests.ausfall("ziehl_und_smartmeter")
    # Rueckfallwert 6700 W, begrenzt auf die max. Leistung des GEN24 (6000 W)
    assert erg["ok"] and erg["grenze_ue"] == pytest.approx(min(umg.konfig["ausfall"]["rueckfall_ue_w"], 6000))
    assert "Rueckfallwert" in " ".join(erg["begruendung"])


def test_schreibtest_nur_in_aus(umg):
    with pytest.raises(TestFehler, match="Aus"):
        umg.tests.begrenzung_starten("ueberschuss", 50, 5)


def test_schreibtest_symo_gesperrt(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    with pytest.raises(TestFehler, match="gesperrt"):
        umg.tests.begrenzung_starten("volleinspeiser", 50, 5)


def test_schreibtest_fremdgesteuert_gesperrt(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.konfig["volleinspeiser"]["schreiben_erlaubt"] = True
    with pytest.raises(TestFehler, match="anderen Geraet"):
        umg.tests.begrenzung_starten("volleinspeiser", 50, 5)


def test_schreibtest_begrenzung_gen24(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.tests.begrenzung_starten("ueberschuss", 50, 5)
    assert umg.regler.test_aktiv
    assert warte(lambda: umg.gen24.steuerung()["ena"] == 1, 2)
    assert umg.gen24.steuerung()["rvrt"] == 65, "Sicherheitsnetz Rueckfall-Timer = Dauer + 60 s"
    assert warte(lambda: umg.tests.laufend is None, 10)
    e = umg.tests.ergebnisse[0]
    assert e["ok"] and e["angenommen"] and e["zurueckgesetzt"]
    assert e["reaktionszeit_s"] is not None and e["p_min_w"] <= 3000 + 120
    assert umg.gen24.steuerung() == {"pct": 100, "ena": 0, "rvrt": 0}
    assert umg.regler.test_aktiv is None


def test_schreibtest_angenommen_aber_ohne_wirkung(umg):
    """Wie am echten GEN24 beobachtet: Wert wird uebernommen, die Leistung aendert sich nicht."""
    umg.ignoriert_grenze = True
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.tests.begrenzung_starten("ueberschuss", 0, 5)
    assert warte(lambda: umg.tests.laufend is None, 10)
    e = umg.tests.ergebnisse[0]
    assert e["angenommen"] and e["wirkung"] is False and not e["ok"]
    assert "KEINE Wirkung" in e["fehler"] and e["zurueckgesetzt"]


def test_schreibtest_abbruch_stellt_wieder_her(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.tests.begrenzung_starten("ueberschuss", 30, 60)
    assert warte(lambda: umg.gen24.steuerung()["ena"] == 1, 2)
    umg.tests.abbrechen(warten=True)
    e = umg.tests.ergebnisse[0]
    assert e["abgebrochen"] and e["zurueckgesetzt"]
    assert umg.gen24.steuerung()["ena"] == 0


def test_schreibtest_abgelehnt(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.gen24.steuerung_erlaubt = False
    umg.tests.begrenzung_starten("ueberschuss", 50, 5)
    assert warte(lambda: umg.tests.laufend is None, 5)
    e = umg.tests.ergebnisse[0]
    assert not e["ok"] and e["angenommen"] is False and "Steuerung erlauben" in e["ursache"]


def test_betriebsartwechsel_bricht_test_ab(umg):
    umg.regler.setze_betriebsart("aus", umg.tests)
    umg.tests.begrenzung_starten("ueberschuss", 30, 60)
    assert warte(lambda: umg.gen24.steuerung()["ena"] == 1, 2)
    umg.regler.setze_betriebsart("simulation", umg.tests)
    assert umg.tests.laufend is None
    assert umg.gen24.steuerung()["ena"] == 0


def test_probelauf_mit_lastabwurf(umg):
    r = umg.regler
    r.setze_betriebsart("aus", umg.tests)
    umg.tests.probelauf_starten(9500, 60, "ziehl", sprung_nach_s=2, sprung_auf_w=9000)
    assert r.probelauf and r.modus() == "automatik"
    assert warte(lambda: umg.gen24.steuerung()["ena"] == 1, 3)
    time.sleep(3)
    umg.tests.abbrechen(warten=True)
    assert r.probelauf is None and r.betriebsart == "aus"
    assert umg.gen24.steuerung()["ena"] == 0
    e = umg.tests.ergebnisse[0]
    assert e["test"] == "Probelauf" and e["sprung"]["auf_w"] == 9000


def test_konfig_aenderung_baut_verbindung_neu_auf(umg):
    r = umg.regler
    neu = umg.konfig.kopie()
    neu["ziehl"]["port"] = 1          # falscher Port -> ZIEHL faellt aus
    umg.konfig.speichern(neu)
    assert warte(lambda: r.mess["ziehl"].fehler is not None, 5)
    assert warte(lambda: r.eingang().e_ziehl is None, 3)
    time.sleep(0.5)
    assert r.letztes_ergebnis.messquelle.startswith("Ersatz")


# -- Weboberflaeche ---------------------------------------------------------
@pytest.fixture
def web(umg):
    import webui
    app = webui.erstelle_app(umg.regler, umg.tests)
    app.testing = True
    return app.test_client(), umg


def test_web_seiten(web):
    c, _ = web
    for pfad in ("/", "/steuerung", "/config", "/diagnose", "/static/chart.umd.min.js"):
        assert c.get(pfad).status_code == 200, pfad
    j = c.get("/api/live").get_json()
    assert j["betriebsart"] == "simulation" and "warnungen" in j
    assert "punkte" in c.get("/api/verlauf?bereich=15m").get_json()


def test_web_konfig_pruefung_und_speichern(web, tmp_path):
    c, umg = web
    formular = {f"{g}.{k}": str(v) for g, d in umg.konfig.kopie().items() for k, v in d.items()
                if not isinstance(v, bool)}
    formular.update({f"{g}.{k}": "on" for g, d in umg.konfig.kopie().items() for k, v in d.items() if v is True})
    formular["web.passwort"] = ""
    falsch = dict(formular, **{"netz.reserve_w": "20000", "ziehl.ip": "kein host!"})
    r = c.post("/config", data=falsch)
    assert "Nicht gespeichert" in r.get_data(as_text=True)
    assert umg.konfig["netz"]["reserve_w"] == 1500
    gut = dict(formular, **{"netz.pave_w": "9000"})
    r = c.post("/config", data=gut)
    assert r.status_code == 302
    assert umg.konfig["netz"]["pave_w"] == 9000
    assert umg.regler.regelung.P["pave_w"] == 9000, "Aenderung muss sofort wirken"
    assert (tmp_path / "config.json").exists()


def test_web_passwort(web):
    c, umg = web
    neu = umg.konfig.kopie()
    from werkzeug.security import generate_password_hash
    neu["web"]["passwort"] = generate_password_hash("geheim")
    umg.konfig.speichern(neu)
    assert c.get("/").status_code == 401
    auth = {"Authorization": "Basic " + base64.b64encode(b"admin:geheim").decode()}
    assert c.get("/", headers=auth).status_code == 200
    assert c.post("/api/betriebsart", json={"betriebsart": "aus"}, headers={
        **auth, "Origin": "http://boese.example"}).status_code == 403


def test_web_api(web):
    c, umg = web
    assert c.post("/api/betriebsart", json={"betriebsart": "aus"}).get_json()["ok"]
    j = c.post("/api/test/begrenzung", json={"rolle": "volleinspeiser", "pct": 50, "dauer_s": 5}).get_json()
    assert not j["ok"] and "gesperrt" in j["fehler"]
    j = c.post("/api/diagnose/scan", json={"rolle": "ueberschuss"}).get_json()
    assert j["ok"] and j["ergebnis"]["format"] == "float" and j["ergebnis"]["meter_unit"] == 201
    j = c.post("/api/diagnose/ziehl", json={}).get_json()
    assert j["ergebnis"]["pave_w"] == pytest.approx(10000)
    assert c.get("/api/test/ergebnisse?download=1").status_code == 200
    j = c.post("/api/hand", json={"ueberschuss": 3}).get_json()
    assert not j["ok"] and "Halbautomatik" in j["fehler"]
