"""Schlanker Modbus-TCP-Client (Funktionscodes 03 und 16).

Bewusst ohne pymodbus: dessen API aendert sich zwischen den Versionen
(Raspberry Pi OS liefert eine andere als pip), und wir brauchen nur Lesen von
Holding-Registern und Schreiben mehrerer Register. Die Verbindung bleibt offen
(der ZIEHL erlaubt nur 3 gleichzeitige Verbindungen, staendiges Neuverbinden
kostet ausserdem Zeit) und wird bei Fehlern automatisch neu aufgebaut.
"""
import socket
import struct
import threading
import time

EXCEPTION_TEXTE = {
    1: "Funktion nicht unterstuetzt",
    2: "Registeradresse ungueltig",
    3: "Wert ungueltig",
    4: "Geraetefehler",
    6: "Geraet beschaeftigt",
    10: "Gateway-Pfad nicht verfuegbar",
    11: "Zielgeraet antwortet nicht (Unit-ID nicht vorhanden)",
}


class ModbusFehler(Exception):
    """Verbindungs- oder Protokollfehler."""


class ModbusException(ModbusFehler):
    """Das Geraet hat mit einer Modbus-Exception geantwortet."""

    def __init__(self, code, funktion):
        self.code = code
        text = EXCEPTION_TEXTE.get(code, "unbekannt")
        super().__init__(f"Modbus-Exception {code} ({text}) bei FC{funktion}")


class ModbusClient:
    def __init__(self, host, port=502, timeout=1.0, versuche=2):
        self.host = host
        self.port = int(port)
        self.timeout = float(timeout)
        self.versuche = max(1, int(versuche))
        self._sock = None
        self._tid = 0
        self._lock = threading.RLock()
        self.letzte_antwortzeit_ms = None

    # -- Verbindung --------------------------------------------------------
    def _verbinden(self):
        self.schliessen()
        s = socket.create_connection((self.host, self.port), timeout=self.timeout)
        s.settimeout(self.timeout)
        s.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._sock = s

    def schliessen(self):
        with self._lock:
            if self._sock is not None:
                try:
                    self._sock.close()
                except OSError:
                    pass
                self._sock = None

    def _empfange(self, n):
        daten = b""
        while len(daten) < n:
            teil = self._sock.recv(n - len(daten))
            if not teil:
                raise ModbusFehler("Verbindung vom Geraet geschlossen")
            daten += teil
        return daten

    def _anfrage(self, unit, pdu):
        """Sendet eine PDU und liefert die Antwort-PDU. Wiederholt bei Verbindungsfehlern."""
        letzter_fehler = None
        with self._lock:
            for _ in range(self.versuche):
                try:
                    if self._sock is None:
                        self._verbinden()
                    self._tid = (self._tid + 1) & 0xFFFF
                    mbap = struct.pack(">HHHB", self._tid, 0, len(pdu) + 1, unit)
                    start = time.monotonic()
                    self._sock.sendall(mbap + pdu)
                    while True:
                        kopf = self._empfange(7)
                        tid, _proto, laenge, _unit = struct.unpack(">HHHB", kopf)
                        antwort = self._empfange(laenge - 1)
                        if tid == self._tid:
                            break  # alte, verspaetete Antworten verwerfen
                    self.letzte_antwortzeit_ms = (time.monotonic() - start) * 1000
                    if antwort[0] & 0x80:
                        raise ModbusException(antwort[1], antwort[0] & 0x7F)
                    return antwort
                except ModbusException:
                    raise
                except (OSError, ModbusFehler, struct.error) as e:
                    letzter_fehler = e
                    self.schliessen()
            raise ModbusFehler(f"{self.host}:{self.port} Unit {unit}: {letzter_fehler}")

    # -- Funktionen --------------------------------------------------------
    def lese(self, unit, adresse, anzahl):
        """FC03 Read Holding Registers -> Liste von uint16. Mehr als 125 Register werden aufgeteilt."""
        werte = []
        while anzahl > 0:
            n = min(anzahl, 125)
            antwort = self._anfrage(unit, struct.pack(">BHH", 3, adresse, n))
            if antwort[0] != 3 or antwort[1] != 2 * n:
                raise ModbusFehler("unerwartete Antwortlaenge")
            werte.extend(struct.unpack(f">{n}H", antwort[2:2 + 2 * n]))
            adresse += n
            anzahl -= n
        return werte

    def schreibe(self, unit, adresse, werte):
        """FC16 Write Multiple Registers."""
        werte = [int(w) & 0xFFFF for w in werte]
        n = len(werte)
        pdu = struct.pack(f">BHHB{n}H", 16, adresse, n, 2 * n, *werte)
        antwort = self._anfrage(unit, pdu)
        if antwort[0] != 16:
            raise ModbusFehler("unerwartete Antwort auf Schreibbefehl")


# -- Dekodierung ----------------------------------------------------------
def s16(v):
    return v - 0x10000 if v >= 0x8000 else v


def u32(hi, lo):
    return (hi << 16) | lo


def s32(hi, lo):
    v = u32(hi, lo)
    return v - 0x100000000 if v >= 0x80000000 else v


def f32(hi, lo):
    return struct.unpack(">f", struct.pack(">HH", hi, lo))[0]


def text(regs):
    roh = b"".join(struct.pack(">H", r) for r in regs)
    return roh.split(b"\x00")[0].decode("utf-8", "replace").strip()


def zu_regs_s32(wert, low_zuerst=False):
    v = int(wert) & 0xFFFFFFFF
    hi, lo = v >> 16, v & 0xFFFF
    return [lo, hi] if low_zuerst else [hi, lo]


def zu_regs_f32(wert):
    return list(struct.unpack(">HH", struct.pack(">f", float(wert))))
