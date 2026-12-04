"""Logging: Konsole (journalctl) immer, Datei wahlweise auf dem Pi, auf einem USB-Stick oder aus.

Die Datei wird in einem eigenen Thread geschrieben (QueueListener) - ein langsamer USB-Stick
bremst die Regelung nie. Beim USB-Stick wird geprueft, dass der Pfad wirklich ein Mountpoint
ist; fehlt der Stick, wird NICHT auf die SD-Karte ausgewichen.
"""
import logging
import logging.handlers
import os
import queue
import threading
import time

ORDNER = os.path.dirname(os.path.abspath(__file__))
FORMAT = logging.Formatter("%(asctime)s %(levelname)-7s %(message)s", "%Y-%m-%d %H:%M:%S")
log = logging.getLogger("regler")


class _UmschaltHandler(logging.Handler):
    """Leitet an den aktuell gueltigen Datei-Handler weiter (oder verwirft)."""

    def __init__(self):
        super().__init__()
        self.ziel = None

    def emit(self, record):
        ziel = self.ziel
        if ziel is not None:
            try:
                ziel.emit(record)
            except Exception:
                pass


class _NichtBlockierend(logging.handlers.QueueHandler):
    """Legt Meldungen nur in die Warteschlange. Ist sie voll (Konsole/Datei haengt), wird die
    Meldung verworfen - die Regelung darf durch Logging NIE blockiert werden."""

    verworfen = 0

    def enqueue(self, record):
        try:
            self.queue.put_nowait(record)
        except queue.Full:
            _NichtBlockierend.verworfen += 1

    def handleError(self, record):  # nie auf stderr schreiben (koennte selbst blockieren)
        pass


class LogZiel:
    def __init__(self):
        self.cfg = None
        self.zustand = "nicht eingerichtet"
        self.pfad = None
        self._umschalter = _UmschaltHandler()
        self._queue = queue.Queue(10000)
        konsole = logging.StreamHandler()
        konsole.setFormatter(FORMAT)
        self._konsole = konsole
        # Konsole (journalctl) UND Datei werden im Listener-Thread geschrieben, nicht im Aufrufer
        self._listener = logging.handlers.QueueListener(self._queue, konsole, self._umschalter,
                                                        respect_handler_level=True)
        self._lock = threading.Lock()
        self._letzte_pruefung = 0

        handler = _NichtBlockierend(self._queue)
        log.setLevel(logging.DEBUG)
        log.propagate = False
        log.handlers[:] = [handler]
        # Zugriffslog des Webservers: nur Warnungen, ebenfalls ueber die Warteschlange
        for name in ("werkzeug", "waitress"):
            fremd = logging.getLogger(name)
            fremd.setLevel(logging.WARNING)
            fremd.propagate = False
            fremd.handlers[:] = [handler]
        self._listener.start()

    @property
    def verworfen(self):
        return _NichtBlockierend.verworfen

    def stoppen(self):
        self._listener.stop()
        self._setze(None)

    def _setze(self, handler):
        alt = self._umschalter.ziel
        self._umschalter.ziel = handler
        if alt is not None:
            alt.close()

    def verzeichnis(self):
        cfg = self.cfg or {}
        if cfg.get("ziel") == "pi":
            p = cfg.get("pi_pfad") or "logs"
            return p if os.path.isabs(p) else os.path.join(ORDNER, p)
        if cfg.get("ziel") == "usb":
            return os.path.join(cfg.get("usb_pfad", "/media/usb"), "einspeiseregler")
        return None

    def einrichten(self, cfg):
        with self._lock:
            self.cfg = dict(cfg)
            level = getattr(logging, cfg.get("level", "INFO"), logging.INFO)
            self._konsole.setLevel(level)
            self._umschalter.setLevel(level)
            self._oeffnen()

    def _oeffnen(self):
        cfg = self.cfg
        self._letzte_pruefung = time.time()
        if cfg.get("ziel") == "aus":
            self._setze(None)
            self.zustand, self.pfad = "aus (nur journalctl)", None
            return
        if cfg.get("ziel") == "usb":
            mount = cfg.get("usb_pfad", "/media/usb")
            if not os.path.ismount(mount):
                self._setze(None)
                self.zustand, self.pfad = f"USB-Stick nicht gemountet ({mount}) - keine Logdatei", None
                return
        ordner = self.verzeichnis()
        try:
            os.makedirs(ordner, exist_ok=True)
            pfad = os.path.join(ordner, "einspeiseregler.log")
            h = logging.handlers.RotatingFileHandler(
                pfad, maxBytes=int(float(cfg.get("max_mb", 2)) * 1024 * 1024),
                backupCount=int(cfg.get("anzahl", 3)), encoding="utf-8")
            h.setFormatter(FORMAT)
            self._setze(h)
            self.zustand, self.pfad = "aktiv", pfad
        except OSError as e:
            self._setze(None)
            self.zustand, self.pfad = f"Fehler: {e}", None

    def pruefen(self):
        """Regelmaessig aufrufen: erkennt abgezogenen/eingesteckten USB-Stick."""
        if not self.cfg or self.cfg.get("ziel") != "usb" or time.time() - self._letzte_pruefung < 30:
            return
        with self._lock:
            gemountet = os.path.ismount(self.cfg.get("usb_pfad", "/media/usb"))
            if gemountet != (self.zustand == "aktiv"):
                self._oeffnen()
                log.warning("Logziel USB: %s", self.zustand)
            self._letzte_pruefung = time.time()


LOGZIEL = LogZiel()
