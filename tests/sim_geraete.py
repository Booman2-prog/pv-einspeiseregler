"""Simulierte Modbus-Geraete fuer die Tests (keine Hardware noetig).

Die Registerbelegungen entsprechen dem, was an den echten Geraeten ausgelesen wurde:
  * Symo GEN24 6.0 (float, Models 1,113,120,121,122,123,160(L88),124) + Smart Meter TS 65A-3 Unit 201 (213)
  * Symo 8.2-3-M / Datamanager (float, Models 1,113,120,121,122,123,160(L48))
  * Verto Plus als int+SF-Variante (Models 1,103,120,121,122,123,160,124) + Meter Unit 200 (203)
  * ZIEHL EFR4002IP (eigene Register ab 0x00B0, Vorzeichen 0x018B, Parameter 0x0200, SunSpec 1 + 213)
"""
import socketserver
import struct
import threading


class SimServer:
    """Modbus-TCP-Server mit mehreren Unit-IDs. regs[unit][adresse] = uint16"""

    def __init__(self):
        self.regs = {}
        self.schreib_hook = None     # fn(unit, adr, werte) -> None oder Exception-Code
        self.schreibvorgaenge = []
        self.verzoegerung_s = 0.0
        self.lock = threading.Lock()
        server = self

        class Handler(socketserver.BaseRequestHandler):
            def handle(self):
                sock = self.request
                while True:
                    try:
                        kopf = _empfange(sock, 7)
                    except (ConnectionError, OSError):
                        return
                    tid, _p, laenge, unit = struct.unpack(">HHHB", kopf)
                    pdu = _empfange(sock, laenge - 1)
                    antwort = server.bearbeite(unit, pdu)
                    if server.verzoegerung_s:
                        import time
                        time.sleep(server.verzoegerung_s)
                    try:
                        sock.sendall(struct.pack(">HHHB", tid, 0, len(antwort) + 1, unit) + antwort)
                    except OSError:
                        return

        class Server(socketserver.ThreadingMixIn, socketserver.TCPServer):
            allow_reuse_address = True
            daemon_threads = True

        self._server = Server(("127.0.0.1", 0), Handler)
        self.port = self._server.server_address[1]
        threading.Thread(target=self._server.serve_forever, daemon=True).start()

    def stop(self):
        self._server.shutdown()
        self._server.server_close()

    def bearbeite(self, unit, pdu):
        fc = pdu[0]
        with self.lock:
            if unit not in self.regs:
                return bytes([fc | 0x80, 11])
            r = self.regs[unit]
            if fc == 3:
                adr, n = struct.unpack(">HH", pdu[1:5])
                if any(a not in r for a in range(adr, adr + n)):
                    return bytes([0x83, 2])
                return bytes([3, 2 * n]) + struct.pack(f">{n}H", *(r[a] for a in range(adr, adr + n)))
            if fc == 16:
                adr, n, _b = struct.unpack(">HHB", pdu[1:6])
                werte = list(struct.unpack(f">{n}H", pdu[6:6 + 2 * n]))
                if any(a not in r for a in range(adr, adr + n)):
                    return bytes([0x90, 2])
                if self.schreib_hook:
                    code = self.schreib_hook(unit, adr, werte)
                    if code:
                        return bytes([0x90, code])
                for i, w in enumerate(werte):
                    r[adr + i] = w
                self.schreibvorgaenge.append((unit, adr, werte))
                return struct.pack(">BHH", 16, adr, n)
            return bytes([fc | 0x80, 1])


def _empfange(sock, n):
    d = b""
    while len(d) < n:
        t = sock.recv(n - len(d))
        if not t:
            raise ConnectionError
        d += t
    return d


# -- Hilfen ------------------------------------------------------------------
def setze_text(r, adr, text, laenge):
    b = text.encode().ljust(laenge * 2, b"\0")
    for i in range(laenge):
        r[adr + i] = (b[2 * i] << 8) | b[2 * i + 1]


def setze_f32(r, adr, wert):
    r[adr], r[adr + 1] = struct.unpack(">HH", struct.pack(">f", float(wert)))


def s16(v):
    return int(v) & 0xFFFF


def kette(r, basis, models):
    """models: [(id, laenge, fuell_fn)] -> {id: startadresse}"""
    r[basis], r[basis + 1] = 0x5375, 0x6E53
    adr = basis + 2
    starts = {}
    for mid, laenge, fn in models:
        r[adr], r[adr + 1] = mid, laenge
        for a in range(adr + 2, adr + 2 + laenge):
            r[a] = 0
        starts[mid] = adr
        if fn:
            fn(r, adr)
        adr += 2 + laenge
    r[adr], r[adr + 1] = 0xFFFF, 0
    return starts


def _common(hersteller, modell, version="1.0", sn="123"):
    def fn(r, s):
        setze_text(r, s + 2, hersteller, 16)
        setze_text(r, s + 18, modell, 16)
        setze_text(r, s + 42, version, 8)
        setze_text(r, s + 50, sn, 16)
    return fn


# -- Fronius-Wechselrichter ------------------------------------------------------
class FroniusSim:
    def __init__(self, modell="Symo GEN24 6.0", fmt="float", wrtg=6000, batterie=True, meter_unit=201,
                 meter_fmt="float", m160_module=None, ena=0, pct=100.0, rvrt=0):
        self.server = SimServer()
        self.fmt = fmt
        self.wrtg = wrtg
        self.steuerung_erlaubt = True
        r = {}
        self.server.regs[1] = r
        inv = (113, 60, None) if fmt == "float" else (103, 50, None)
        module = m160_module or (["MPPT 1", "MPPT 2", "StCha 3", "StDisCha 4"] if batterie else ["MPPT 1", "MPPT 2"])

        def m120(r, s):
            r[s + 2] = 4
            r[s + 3] = wrtg // 10 if fmt == "float" else wrtg
            r[s + 4] = 1 if fmt == "float" else 0

        def m123(r, s):
            r[s + 4] = 1
            r[s + 5] = int(round(pct * 100))
            r[s + 7] = rvrt
            r[s + 9] = ena
            r[s + 23] = s16(-2)

        def m160(r, s):
            r[s + 4] = s16(0)
            r[s + 8] = len(module)
            for i, name in enumerate(module):
                b = s + 10 + i * 20
                r[b] = i + 1
                setze_text(r, b + 1, name, 8)

        def m124(r, s):
            r[s + 2] = 7680
            r[s + 8] = 5000
            r[s + 22] = s16(-2)

        models = [(1, 65, _common("Fronius", modell)), inv, (120, 26, m120), (121, 30, None), (122, 44, None),
                  (123, 24, m123), (160, 8 + 20 * len(module), m160)]
        if batterie:
            models.append((124, 24, m124))
        self.starts = kette(r, 40000, models)
        self.meter_unit = meter_unit
        if meter_unit:
            mr = {}
            self.server.regs[meter_unit] = mr
            mm = (213, 124, None) if meter_fmt == "float" else (203, 105, None)
            self.meter_starts = kette(mr, 40000, [(1, 65, _common("Fronius", "Smart Meter TS 65A-3")), mm])
            self.meter_fmt = meter_fmt
        self.server.schreib_hook = self._hook
        self.set_p_ac(0)
        self.set_st(4)

    @property
    def port(self):
        return self.server.port

    def stop(self):
        self.server.stop()

    def _hook(self, unit, adr, werte):
        if unit == 1 and self.starts[123] <= adr < self.starts[123] + 26 and not self.steuerung_erlaubt:
            return 1  # Fronius ohne "Steuerung erlauben": Illegal Function
        return None

    @property
    def r(self):
        return self.server.regs[1]

    def set_p_ac(self, w):
        with self.server.lock:
            if self.fmt == "float":
                setze_f32(self.r, self.starts[113] + 22, w)
            else:
                self.r[self.starts[103] + 14] = s16(round(w / 10))   # W_SF = 1 wie bei grossen Geraeten
                self.r[self.starts[103] + 15] = 1

    def set_st(self, st):
        with self.server.lock:
            if self.fmt == "float":
                self.r[self.starts[113] + 48] = st
            else:
                self.r[self.starts[103] + 38] = st

    def set_batterie(self, laden_w, soc=50.0):
        with self.server.lock:
            s = self.starts[160]
            self.r[s + 10 + 2 * 20 + 11] = int(max(0, laden_w))
            self.r[s + 10 + 3 * 20 + 11] = int(max(0, -laden_w))
            if 124 in self.starts:
                self.r[self.starts[124] + 8] = int(soc * 100)

    def set_meter_bezug(self, w):
        """SunSpec-Zaehler: positiv = Bezug."""
        with self.server.lock:
            mr = self.server.regs[self.meter_unit]
            if self.meter_fmt == "float":
                setze_f32(mr, self.meter_starts[213] + 28, w)
            else:
                mr[self.meter_starts[203] + 18] = s16(round(w))
                mr[self.meter_starts[203] + 22] = 0

    def steuerung(self):
        s = self.starts[123]
        with self.server.lock:
            return {"pct": self.r[s + 5] / 100, "ena": self.r[s + 9], "rvrt": self.r[s + 7]}

    def grenze_w(self):
        st = self.steuerung()
        return st["pct"] / 100 * self.wrtg if st["ena"] == 1 else None


# -- ZIEHL --------------------------------------------------------------------
class ZiehlSim:
    def __init__(self, pave_w=10000, vorzeichen=-1):
        self.server = SimServer()
        r = {}
        self.server.regs[1] = r
        for a in range(0x00B0, 0x00F0):
            r[a] = 0
        for a in range(0x0180, 0x018C):
            r[a] = 0
        r[0x018B] = s16(vorzeichen)
        for a in range(0x0200, 0x0240):
            r[a] = 0
        r[0x0200], r[0x0201], r[0x0202] = 7, 60, 10
        k3 = int(-0.98 * pave_w) & 0xFFFFFFFF
        r[0x022B], r[0x022C] = k3 & 0xFFFF, k3 >> 16
        self.vorzeichen = vorzeichen
        self.starts = kette(r, 40000, [(1, 65, _common("ZIEHL industrie-elektronik", "EFR4002IP")), (213, 124, None)])
        self.set_einspeisung(0)

    @property
    def port(self):
        return self.server.port

    def stop(self):
        self.server.stop()

    def set_einspeisung(self, w):
        roh = int(round(-w if self.vorzeichen == -1 else w)) & 0xFFFFFFFF
        with self.server.lock:
            r = self.server.regs[1]
            r[0x00C2], r[0x00C3] = roh & 0xFFFF, roh >> 16
            setze_f32(r, self.starts[213] + 28, w)
