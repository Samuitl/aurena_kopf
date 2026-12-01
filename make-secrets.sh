#!/usr/bin/env bash
# Legt secrets/ an. Vorhandene Dateien bleiben unverändert.
#   ors_api_key.txt  Schlüssel von https://openrouteservice.org (kostenloses Konto, "Standard"-Plan)
#   ntfy_token.txt   Zugriffstoken des ntfy-Benutzers mit Schreibrecht (leer = ohne Anmeldung)
# Die Preis-API-Secrets (api_token, callback_secret) und das willhaben-Lesepasswort werden direkt aus
# ../preis-api/secrets und ../willhaben/secrets eingebunden (siehe docker-compose.yml).
set -euo pipefail
cd "$(dirname "$0")"
mkdir -p secrets
for f in ors_api_key ntfy_token; do
  if [ ! -f "secrets/$f.txt" ]; then
    : > "secrets/$f.txt"
    echo "secrets/$f.txt angelegt (leer) – bitte eintragen"
  fi
done
chmod 644 secrets/*.txt          # Container läuft als uid 10001 und muss die Dateien lesen können
for f in "${PREIS_DIR:-../preis-api}/secrets/api_token.txt" "${PREIS_DIR:-../preis-api}/secrets/callback_secret.txt" \
         "${WILLHABEN_DIR:-../willhaben}/secrets/db_api_password.txt"; do
  [ -f "$f" ] || echo "WARNUNG: $f fehlt (Pfad mit PREIS_DIR / WILLHABEN_DIR anpassen)"
done
