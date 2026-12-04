#!/bin/bash
# Installation / Update des PV-Einspeisereglers auf dem Raspberry Pi.
#   bash install.sh
# Kann beliebig oft ausgefuehrt werden (auch nach "git pull").
set -e

ORDNER="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
BENUTZER="${SUDO_USER:-$USER}"
DIENST=einspeiseregler

if [ "$BENUTZER" = "root" ]; then
  echo "Bitte als normaler Benutzer starten: bash install.sh (nicht mit sudo)"
  exit 1
fi

echo "== Pakete installieren"
sudo apt-get update -qq
sudo apt-get install -y -qq python3-flask python3-waitress python3-gpiozero >/dev/null || \
  sudo apt-get install -y -qq python3-flask python3-waitress

echo "== Konfiguration"
if [ ! -f "$ORDNER/Install/config.json" ]; then
  cp "$ORDNER/Install/config.example.json" "$ORDNER/Install/config.json"
  echo "   config.json aus der Vorlage angelegt (Betriebsart beim Start: Simulation)"
else
  echo "   vorhandene config.json bleibt unveraendert"
fi

# GPIO-Zugriff (Steuerbox-Eingang)
if getent group gpio >/dev/null; then
  sudo usermod -aG gpio "$BENUTZER"
fi

echo "== Dienst einrichten (Benutzer $BENUTZER, Ordner $ORDNER)"
sed -e "s|^User=.*|User=$BENUTZER|" \
    -e "s|/home/homeserver/pv-einspeiseregler|$ORDNER|g" \
    "$ORDNER/Install/einspeiseregler.service" | sudo tee /etc/systemd/system/$DIENST.service >/dev/null
sudo systemctl daemon-reload
sudo systemctl enable $DIENST >/dev/null 2>&1
sudo systemctl restart $DIENST
sleep 3

PORT=$(python3 -c "import json;print(json.load(open('$ORDNER/Install/config.json')).get('web',{}).get('port',5050))" 2>/dev/null || echo 5050)
IP=$(hostname -I | awk '{print $1}')
echo
if systemctl is-active --quiet $DIENST; then
  echo "== Fertig: Dienst laeuft."
  echo "   Weboberflaeche: http://$IP:$PORT   (zuerst ein Passwort setzen!)"
else
  echo "== Dienst laeuft NICHT. Fehler anzeigen mit:"
  echo "   journalctl -u $DIENST -n 50 --no-pager"
fi
echo "   Live-Log:  journalctl -u $DIENST -f"
echo "   Update:    cd $ORDNER && git pull && bash install.sh"
