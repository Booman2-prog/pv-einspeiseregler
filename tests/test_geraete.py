import pytest

from geraete import Wechselrichter, Ziehl
from modbus import ModbusClient, ModbusException, ModbusFehler, s32
from sim_geraete import FroniusSim, ZiehlSim


def wr_cfg(sim, **kw):
    cfg = {"ip": "127.0.0.1", "port": sim.port, "unit": 1, "meter_unit": 0, "schreiben_erlaubt": True,
           "timeout_s": 1.0, "versuche": 1, "nennleistung_w": sim.wrtg, "bezugsleistung_w": 0}
    cfg.update(kw)
    return cfg


@pytest.fixture
def gen24():
    s = FroniusSim()
    yield s
    s.stop()


@pytest.fixture
def symo():
    s = FroniusSim(modell="Symo 8.2-3-M", wrtg=8200, batterie=False, meter_unit=None, ena=1, pct=100, rvrt=11)
    yield s
    s.stop()


@pytest.fixture
def verto_int():
    s = FroniusSim(modell="Verto Plus 33.3", fmt="int", wrtg=33300, meter_unit=200, meter_fmt="int")
    yield s
    s.stop()


def test_modbus_lesen_schreiben_und_exceptions(gen24):
    c = ModbusClient("127.0.0.1", gen24.port, timeout=1, versuche=1)
    assert c.lese(1, 40000, 2) == [0x5375, 0x6E53]
    with pytest.raises(ModbusException) as e:
        c.lese(77, 40000, 2)
    assert e.value.code == 11
    with pytest.raises(ModbusException) as e:
        c.lese(1, 1000, 2)
    assert e.value.code == 2
    # nach Exceptions bleibt die Verbindung nutzbar
    assert c.lese(1, 40000, 1) == [0x5375]
    c.schliessen()


def test_modbus_verbindungsfehler():
    c = ModbusClient("127.0.0.1", 1, timeout=0.3, versuche=1)
    with pytest.raises(ModbusFehler):
        c.lese(1, 0, 1)


def test_gen24_scan_float_batterie_meter(gen24):
    gen24.set_p_ac(4321)
    gen24.set_batterie(1500, soc=64)
    gen24.set_meter_bezug(499)
    wr = Wechselrichter(wr_cfg(gen24), "ueberschuss")
    s = wr.scan()
    assert s["format"] == "float" and s["model_123"] and not s["model_704"] and s["batterie"]
    assert s["modell"] == "Symo GEN24 6.0" and s["typ"] == "GEN24/Verto/Tauro"
    assert s["nennleistung_geraet_w"] == 6000 and s["sf_wmaxlimpct"] == -2
    assert s["meter_unit"] == 201 and s["meter_model"] == 213
    w = wr.lese()
    assert w["p_ac"] == pytest.approx(4321) and w["st"] == 4
    assert w["batterie_w"] == pytest.approx(1500) and w["soc"] == pytest.approx(64)
    assert wr.lese_meter_einspeisung() == pytest.approx(-499)   # Bezug -> negative Einspeisung
    wr.schliessen()


def test_symo_ohne_batterie_und_fremdsteuerung_sichtbar(symo):
    wr = Wechselrichter(wr_cfg(symo, meter_unit=0), "volleinspeiser")
    s = wr.scan()
    assert s["typ"] == "Symo/Datamanager" and not s["batterie"] and s["meter_unit"] is None
    st = wr.lese_steuerung()
    assert st["ena"] == 1 and st["rvrttms"] == 11 and st["pct"] == pytest.approx(100)
    wr.schliessen()


def test_verto_int_sf(verto_int):
    verto_int.set_p_ac(25000)
    verto_int.set_meter_bezug(-12000)      # 12 kW Einspeisung
    wr = Wechselrichter(wr_cfg(verto_int), "ueberschuss")
    s = wr.scan()
    assert s["format"] == "int+SF" and s["nennleistung_geraet_w"] == 33300 and s["meter_unit"] == 200
    assert wr.lese()["p_ac"] == pytest.approx(25000)
    assert wr.lese_meter_einspeisung() == pytest.approx(12000)
    wr.schliessen()


def test_grenze_schreiben_und_aufheben(gen24):
    wr = Wechselrichter(wr_cfg(gen24), "ueberschuss")
    wr.scan()
    pct, dauer = wr.schreibe_grenze_w(3000)
    assert pct == pytest.approx(50)
    assert gen24.steuerung() == {"pct": 50, "ena": 1, "rvrt": 0}
    assert wr.lese_steuerung()["grenze_w"] == pytest.approx(3000)
    wr.aufheben()
    assert gen24.steuerung()["ena"] == 0 and gen24.steuerung()["pct"] == 100
    wr.schliessen()


def test_schreiben_gesperrt_und_abgelehnt(gen24):
    wr = Wechselrichter(wr_cfg(gen24, schreiben_erlaubt=False), "volleinspeiser")
    wr.scan()
    with pytest.raises(ModbusFehler, match="gesperrt"):
        wr.schreibe_grenze_w(1000)
    wr.cfg["schreiben_erlaubt"] = True
    gen24.steuerung_erlaubt = False
    with pytest.raises(ModbusException):
        wr.schreibe_grenze_w(1000)
    assert gen24.steuerung()["ena"] == 0
    wr.schliessen()


@pytest.mark.parametrize("vorzeichen", [-1, -2])
def test_ziehl_vorzeichen_und_pave(vorzeichen):
    sim = ZiehlSim(pave_w=10000, vorzeichen=vorzeichen)
    z = Ziehl({"ip": "127.0.0.1", "port": sim.port, "unit": 1})
    sim.set_einspeisung(7300)
    assert z.lese_einspeisung() == 7300
    sim.set_einspeisung(-2500)
    assert z.lese_einspeisung() == -2500
    assert z.lese_pave() == pytest.approx(10000)
    z.cfg["quelle"] = "sunspec"
    assert z.lese_einspeisung() == pytest.approx(-2500)
    d = z.diagnose()
    assert d["programm"] == 7 and d["sunspec_models"] == [1, 213]
    z.schliessen()
    sim.stop()


def test_s32_low_word_first():
    assert s32(0xFFFF, 0xD9B8) == -9800
