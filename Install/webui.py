"""Weboberflaeche: Status mit Energiefluss und Verlauf, Steuerung, Konfiguration, Diagnose/Tests."""
import json
import time
from functools import wraps
from urllib.parse import urlparse

from flask import Flask, Response, jsonify, redirect, render_template, request, url_for
from werkzeug.security import check_password_hash

from konfig import SCHEMA, anzeige_wert
from testfunktionen import TestFehler

BEREICHE = {"15m": 900, "1h": 3600, "6h": 21600, "24h": 86400}


def erstelle_app(regler, tests):
    app = Flask(__name__)
    app.config["JSON_SORT_KEYS"] = False
    konfig = regler.konfig

    # -- Zugang -------------------------------------------------------------
    def passwort_ok(benutzer, passwort):
        web = konfig["web"]
        if benutzer != web["benutzer"]:
            return False
        gespeichert = web["passwort"]
        if gespeichert.startswith(("pbkdf2:", "scrypt:")):
            return check_password_hash(gespeichert, passwort)
        return passwort == gespeichert

    @app.before_request
    def schutz():
        if konfig["web"]["passwort"]:
            a = request.authorization
            if not a or not passwort_ok(a.username, a.password):
                return Response("Anmeldung erforderlich", 401,
                                {"WWW-Authenticate": 'Basic realm="PV-Einspeiseregler"'})
        if request.method == "POST":
            # einfacher CSRF-Schutz: Anfragen von fremden Seiten ablehnen
            herkunft = request.headers.get("Origin") or request.headers.get("Referer")
            if herkunft and urlparse(herkunft).netloc != request.host:
                return Response("Fremde Herkunft abgelehnt", 403)

    @app.context_processor
    def gemeinsam():
        lokal = ("127.0.0.1", "localhost")
        demo = any(konfig[g]["ip"] in lokal for g in ("ziehl", "volleinspeiser", "ueberschuss"))
        return {"ohne_passwort": not konfig["web"]["passwort"] and not demo, "betriebsart": regler.betriebsart,
                "demo": demo}

    def json_aktion(fn):
        @wraps(fn)
        def inner(*a, **kw):
            try:
                return jsonify({"ok": True, **(fn(*a, **kw) or {})})
            except (TestFehler, ValueError) as e:
                return jsonify({"ok": False, "fehler": str(e)}), 400
        return inner

    # -- Seiten -------------------------------------------------------------
    @app.route("/")
    def status_seite():
        return render_template("status.html", seite="status")

    @app.route("/steuerung")
    def steuerung_seite():
        return render_template("steuerung.html", seite="steuerung", cfg=konfig.kopie())

    @app.route("/config", methods=["GET", "POST"])
    def konfig_seite():
        fehler, meldung, werte = {}, None, None
        if request.method == "POST":
            neu, fehler = konfig.aus_formular(request.form)
            if fehler:
                meldung = "Nicht gespeichert - bitte die markierten Felder korrigieren."
                werte = {g: {k: request.form.get(f"{g}.{k}", neu[g][k]) for k in neu[g]} for g in neu}
                for g in neu:
                    for f in SCHEMA[g][1]:
                        if f[1] == "bool":
                            werte[g][f[0]] = f"{g}.{f[0]}" in request.form
            else:
                aenderungen = konfig.speichern(neu)
                return redirect(url_for("konfig_seite", gespeichert=len(aenderungen)))
        if werte is None:
            d = konfig.kopie()
            werte = {g: {k: anzeige_wert(g, k, v) for k, v in d[g].items()} for g in d}
        if request.args.get("gespeichert") is not None:
            meldung = f"Gespeichert ({request.args['gespeichert']} Aenderungen) - wirkt sofort."
        return render_template("konfig.html", seite="config", schema=SCHEMA, werte=werte,
                               fehler={f"{g}.{k}": m for (g, k), m in fehler.items()}, meldung=meldung)

    @app.route("/diagnose")
    def diagnose_seite():
        return render_template("diagnose.html", seite="diagnose", cfg=konfig.kopie())

    # -- API: Status / Verlauf ------------------------------------------------
    @app.route("/api/live")
    def api_live():
        s = regler.status()
        s["test"] = _test_kurz(tests.laufend)
        return Response(json.dumps(s, default=str), mimetype="application/json")

    @app.route("/api/verlauf")
    def api_verlauf():
        sek = BEREICHE.get(request.args.get("bereich", "1h"), 3600)
        return jsonify(regler.verlauf.daten(sek))

    @app.route("/api/verlauf.csv")
    def api_verlauf_csv():
        sek = BEREICHE.get(request.args.get("bereich", "24h"), 86400)
        d = regler.verlauf.daten(sek)
        zeilen = [";".join(["zeit"] + d["felder"])]
        for p in d["punkte"]:
            zeilen.append(";".join([time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(p["t"]))]
                                   + ["" if p[f] is None else str(p[f]) for f in d["felder"]]))
        return Response("\n".join(zeilen), mimetype="text/csv",
                        headers={"Content-Disposition": "attachment; filename=verlauf.csv"})

    # -- API: Steuerung ----------------------------------------------------------
    @app.route("/api/betriebsart", methods=["POST"])
    @json_aktion
    def api_betriebsart():
        regler.setze_betriebsart(request.get_json(force=True).get("betriebsart"), tests)
        return {"betriebsart": regler.betriebsart}

    @app.route("/api/hand", methods=["POST"])
    @json_aktion
    def api_hand():
        d = request.get_json(force=True)
        return {"ergebnis": regler.setze_hand(_kw(d.get("ueberschuss")), _kw(d.get("volleinspeiser")))}

    # -- API: Diagnose -------------------------------------------------------------
    @app.route("/api/diagnose/<art>", methods=["POST"])
    @json_aktion
    def api_diagnose(art):
        d = request.get_json(force=True) or {}
        rolle = d.get("rolle", "ueberschuss")
        if rolle not in ("ziehl", "volleinspeiser", "ueberschuss"):
            raise ValueError("unbekannte Rolle")
        if art == "verbindung":
            erg = tests.verbindung(rolle, d.get("ip"), d.get("port"), d.get("unit"))
        elif art == "scan":
            erg = tests.sunspec_scan(rolle)
        elif art == "steuerregister":
            erg = tests.steuerregister(rolle)
        elif art == "ziehl":
            erg = tests.ziehl()
        elif art == "smartmeter":
            erg = tests.smartmeter()
        elif art == "plausibilitaet":
            erg = tests.plausibilitaet()
        elif art == "ausfall":
            erg = tests.ausfall(d.get("szenario", "ziehl"))
        else:
            raise ValueError("unbekannter Test")
        return {"ergebnis": erg}

    @app.route("/api/test/begrenzung", methods=["POST"])
    @json_aktion
    def api_test_begrenzung():
        d = request.get_json(force=True)
        return {"laufend": _test_kurz(tests.begrenzung_starten(d["rolle"], d["pct"], d["dauer_s"]))}

    @app.route("/api/test/probelauf", methods=["POST"])
    @json_aktion
    def api_test_probelauf():
        d = request.get_json(force=True)
        lauf = tests.probelauf_starten(_kw(d["pave_kw"]), d["dauer_s"], d.get("quelle", "ziehl"),
                                       d.get("sprung_nach_s") or None, _kw(d.get("sprung_auf_kw")))
        return {"laufend": _test_kurz(lauf)}

    @app.route("/api/test/abbrechen", methods=["POST"])
    @json_aktion
    def api_test_abbrechen():
        return {"abgebrochen": tests.abbrechen()}

    @app.route("/api/test/laufend")
    def api_test_laufend():
        lauf = tests.laufend
        return Response(json.dumps({"laufend": lauf}, default=str), mimetype="application/json")

    @app.route("/api/test/ergebnisse")
    def api_test_ergebnisse():
        daten = json.dumps(list(tests.ergebnisse), default=str, ensure_ascii=False, indent=1)
        if request.args.get("download"):
            return Response(daten, mimetype="application/json",
                            headers={"Content-Disposition": "attachment; filename=testergebnisse.json"})
        return Response(daten, mimetype="application/json")

    return app


def _kw(wert):
    """kW-Eingabe -> W. Leer/None = keine Begrenzung."""
    if wert is None or str(wert).strip() == "":
        return None
    w = float(str(wert).replace(",", ".")) * 1000
    if w < 0:
        raise ValueError("negative Leistung")
    return w


def _test_kurz(lauf):
    if not lauf:
        return None
    return {k: v for k, v in lauf.items() if k != "punkte"}
