import threading
import time

from logziel import LOGZIEL, log


class HaengendeKonsole:
    """Wie ein Windows-Konsolenfenster im Modus 'Markieren': write() blockiert."""

    def __init__(self):
        self.frei = threading.Event()

    def write(self, text):
        self.frei.wait(10)

    def flush(self):
        pass


def test_blockierte_konsole_haelt_aufrufer_nicht_an():
    konsole = LOGZIEL._konsole
    alt = konsole.stream
    haenger = HaengendeKonsole()
    konsole.setStream(haenger)
    try:
        t0 = time.monotonic()
        for i in range(20000):          # mehr als die Warteschlange fasst
            log.warning("Meldung %d", i)
        dauer = time.monotonic() - t0
        assert dauer < 5, f"Logging hat den Aufrufer {dauer:.1f} s blockiert"
        assert LOGZIEL.verworfen > 0
    finally:
        haenger.frei.set()
        konsole.setStream(alt)


def test_webserver_zugriffslog_laeuft_ueber_warteschlange():
    import logging
    w = logging.getLogger("werkzeug")
    assert not w.propagate and w.level == logging.WARNING
    namen = [type(h).__name__ for h in w.handlers]
    assert "_NichtBlockierend" in namen and "StreamHandler" not in namen
