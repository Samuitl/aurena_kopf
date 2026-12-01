# Kopf (Entscheider) des Aurena-Bots

Liest die Posten aus der Aurena-DB, filtert sie je **Profil**, lässt sie von der **Preis-API** bewerten, rechnet Höchstgebot und
Zielgebot (mit Aufgeld, MwSt, Spritkosten, Verkaufsgebühren, Risiko) und meldet sich per **ntfy** 2,5 h vor Ende.
Alles Fachliche stellst du im **Dashboard** ein (Port 8090). Der Kopf bietet nie selbst.
Bauplan: `KOPF-PLAN.md` im Projekt.

## Ablauf eines Postens

| Zeitpunkt | Was passiert |
|---|---|
| Scan (alle 5 min) | neue Posten aus der Aurena-DB → Vorfilter je Profil → Schnellbewertung → Vollbewertung. Ergebnis im Dashboard, **kein Push** |
| 3 h vor Ende | Auftrag `refresh` an den Aurena-Head (frisches Gebot); Bewertung älter als 24 h → neu |
| **2,5 h vor Ende** | **Push „Los-Info“** mit Höchstgebot, Zielgebot, Gewinn, Kosten, Fahrt |
| danach | Gebot alle 15 min, ab 30 min vor Ende alle 3 min, ab 10 min jede Minute. Überboten → **„Aussteigen“** |
| 15 min vor Ende | **„Endspurt“**, wenn das Gebot noch unter dem Höchstgebot liegt |
| nach Ende | Zuschlag aus dem Aurena-Archiv → Übersicht „Ergebnisse“ |

Ruhezeit (Standard 23–7 Uhr): Die Info kommt dann am Abend vorher kurz vor 23 Uhr; „Aussteigen“ und „Endspurt“ entfallen.
Posten, die noch länger als 14 Tage laufen, werden alle 6 h erneut geprüft.

## Einrichtung (Server A)

Ordner nebeneinander, z. B. `~/aurena/willhaben`, `~/aurena/aurena-bot`, `~/aurena/preis-api`, `~/aurena/kopf`.

```bash
cd ~/aurena/kopf
bash make-secrets.sh                 # secrets/ors_api_key.txt und secrets/ntfy_token.txt (leer) anlegen
nano secrets/ors_api_key.txt         # Schlüssel von openrouteservice.org eintragen (siehe unten)
docker volume ls | grep aurena-data  # Name des Aurena-Volumes; weicht er von aurena-bot_aurena-data ab:
                                     #   echo "AURENA_VOLUME=<name>" >> .env
docker compose up -d --build         # mit eigenem ntfy: docker compose --profile ntfy up -d --build
docker compose logs -f kopf
docker compose exec kopf python -m pytest -q          # Tests im Container (ohne Netz)
```

Dashboard: `http://<server-ip>:8090`. Beim ersten Start gibt es das Profil „Standard“ ohne Adresse.

**Erste Schritte im Dashboard**
1. *Profile*: Adresse, Spritart, Verbrauch eintragen, Kanal wählen; weitere Profile anlegen (z. B. „Elektronik Wien“, „Mode Steiermark“).
2. *Kategorien*: den Aurena-Kategorienummern Namen geben (Beispiel-Titel stehen daneben).
3. *Einstellungen*: Filter, Margen, Verkaufsgebühren (bis du sie kennst: 0), Zeitplan, Ruhezeit.
4. *Übersicht*: „Test-Push senden“.

`config.json` steht auf **`"dry_run": true`**: Pushes gehen nur an die Kanäle mit der Endung `-test`
(z. B. `aurena-deals-test`). Ein paar Tage so laufen lassen, dann auf `false` stellen und `docker compose restart kopf`.

Voraussetzungen aus den anderen Teilen: Netz `aurena` (von der Preis-API), `willhaben_backend`, laufender `aurena-head`
(arbeitet die Aufträge `refresh` und `detail` ab), `api_token.txt`/`callback_secret.txt` der Preis-API.

## Dashboard

| Tab | Inhalt |
|---|---|
| Kandidaten | lohnende / bewertete / gemerkte / alle laufenden / beendete Posten, je Profil. Hinweis „Sammelabholung“, wenn mehrere lohnende Posten in derselben Auktion liegen |
| Posten (Klick) | Kostenaufstellung je Profil, Bewertung, Vergleiche, Verlauf. **Merken** (trotz Filter/Marge verfolgen), **Merken mit eigenem Wert**, **Ignorieren**, **Gebot jetzt holen**, **Neu bewerten** |
| Auktionen | Ort, Route je Profil, **Aufgeld/MwSt je Auktion überschreiben** (z. B. 22 % / 0 %) |
| Profile | Adresse, Auto, Region (km, Fahrzeit, Bundesländer), Kanal (Haupt- oder eigener), Filter/Marge/Verkauf global oder eigen |
| Einstellungen | globale Filter, Margen, Verkauf, Aufgeld-Standard (18 % / 20 %), Risiko, Zeitplan, Sprit, Route, Pushes, Gebotsschritte |
| Kategorien | Kategorienummer → Name |
| Übersicht | Zahlen je Datenbank (Aurena, willhaben, Preis-API, später eBay/Vinted), Zustand, Pushes, Zähler für ORS/E-Control, Jobs |

Ohne Login, nur im LAN. Bis Pangolin davor ist, kannst du ein Passwort setzen: `"dashboard_password_file": "/run/secrets/dashboard_password"`
in `config.json` und das Secret im Compose ergänzen. `/callbacks/` und `/health` bleiben ohne Passwort (der Callback ist mit HMAC signiert).

## Kosten und Rechnung

`Kosten(b) = b · (1 + Aufgeld) · (1 + MwSt) + Sprit + Sonstiges`. **Höchstgebot** = höchstes Gebot, bei dem Mindestmarge (%) **und**
Mindestgewinn (€) erreicht werden, gerechnet mit dem erwarteten Wert. **Zielgebot** = mit unterem Wert und Zielmarge (vorsichtig).
Vom Erlös gehen Verkaufsgebühr, Versand und ein Risiko-Abschlag ab (Grundabschlag + fehlende Sicherheit + Bündel + geringe Nachfrage).

- **Aufgeld/MwSt**: 1. Wert der Auktion aus dem Dashboard, 2. Detailantwort des Postens, 3. Standard. Die Feldnamen in der
  Detailantwort sind noch ungeprüft: `docker compose exec kopf python kopf.py probe-detail <posten>` zeigt alle Zahlen mit Pfad;
  die richtigen Pfade in `fee_paths` eintragen. Bis dahin sucht der Kopf nach typischen Feldnamen und schreibt die Herkunft dazu.
- **Sprit**: nur Sprit, hin und zurück. Preis von E-Control (billigste Tankstelle bei der Profil-Adresse, oder Mittel der 3 billigsten),
  60 min zwischengespeichert; ohne Verbindung der letzte Preis bzw. der Ersatzpreis aus den Einstellungen.

## Route: OpenRouteService oder eigenes OSRM

Standard ist **OpenRouteService** (`"routing_provider": "ors"`, Adressen `api.heigit.org/...`): kostenloses Konto auf openrouteservice.org, Schlüssel nach
`secrets/ors_api_key.txt`. Limit 2000 Routen und 1000 Adresssuchen am Tag. Der Kopf rechnet jede Strecke (Profil → Auktionsort) nur
einmal und hört kurz vor dem Limit auf; die Zähler stehen in der Übersicht. Bei ein paar Dutzend neuen Auktionen am Tag reicht das weit.

**Eigenes OSRM** (kein Limit, ca. 1–2 GB RAM für Österreich):

```bash
mkdir -p ~/aurena/osrm && cd ~/aurena/osrm
wget https://download.geofabrik.de/europe/austria-latest.osm.pbf
IMG=ghcr.io/project-osrm/osrm-backend
docker run --rm -t -v "$PWD:/data" $IMG osrm-extract -p /opt/car.lua /data/austria-latest.osm.pbf
docker run --rm -t -v "$PWD:/data" $IMG osrm-partition /data/austria-latest.osrm
docker run --rm -t -v "$PWD:/data" $IMG osrm-customize /data/austria-latest.osrm
```

Dann im `docker-compose.yml` des Kopfs ergänzen und `config.json` auf `"routing_provider": "osrm"` stellen:

```yaml
  osrm:
    image: ghcr.io/project-osrm/osrm-backend
    command: ["osrm-routed", "--algorithm", "mld", "/data/austria-latest.osrm"]
    volumes: ["../osrm:/data:ro"]
    restart: unless-stopped
    networks: [internet]
```

OSRM kann keine Adressen suchen; dafür nimmt der Kopf dann Nominatim (`"geocoder": "nominatim"`, höchstens 1 Anfrage/s, zwischengespeichert).
Mit ORS-Schlüssel geht auch `"geocoder": "ors"` zusammen mit OSRM.

Prüfen: `docker compose exec kopf python kopf.py route-test "Stephansplatz 1, Wien" "Herrengasse 1, Graz"` und
`docker compose exec kopf python kopf.py fuel-test "Stephansplatz 1, Wien" DIE` (Spritart: `DIE`, `SUP` oder `GAS`).

## ntfy

Läuft schon ein ntfy-Server: `ntfy_url` in `config.json` setzen und den Token des Schreib-Benutzers nach `secrets/ntfy_token.txt`.
Sonst den mitgelieferten starten (`docker compose --profile ntfy up -d`, vorher `base-url` in `ntfy/server.yml` anpassen) und Benutzer anlegen:

```bash
docker compose exec ntfy ntfy user add kopf                      # Passwort eingeben
docker compose exec ntfy ntfy access kopf 'aurena*' write-only
docker compose exec ntfy ntfy token add kopf                     # Ausgabe → secrets/ntfy_token.txt
docker compose exec ntfy ntfy user add handy
docker compose exec ntfy ntfy access handy 'aurena*' read-only
docker compose restart kopf
```

In der ntfy-App den Server und die Kanäle abonnieren: `aurena-deals` (Hauptkanal), `aurena-admin` (Ausfälle) und die eigenen Kanäle
der Profile; im Testbetrieb dieselben mit `-test`. Fürs Handy unterwegs braucht ntfy einen Reverse-Proxy mit TLS (z. B. Pangolin).

## Weitere Datenbanken anschließen (eBay, Vinted …)

Für die Übersicht reicht ein Eintrag in `sources` in `config.json`, ohne Code:

```json
{ "type": "sqlite_counts", "name": "vinted", "label": "Vinted", "file": "/vinted/vinted.db",
  "queries": { "Artikel": "SELECT count(*) FROM items", "neu in 24 h": "SELECT count(*) FROM items WHERE first_seen > datetime('now','-1 day')" } }
{ "type": "postgres_counts", "name": "ebay", "label": "eBay", "host": "db", "dbname": "ebay", "user": "ebay_read",
  "password_file": "/run/secrets/db_ebay_password", "queries": { "Artikel": "SELECT count(*) FROM items" } }
```

Die Beispiele stehen schon in `config.json` mit `"enabled": false`. Datei bzw. Netz und Secret im Compose einbinden, `enabled` auf `true`,
`docker compose restart kopf`. Braucht eine Quelle mehr als Zählabfragen: Datei in `kopfbot/sources/` mit einer Klasse, die von
`Source` erbt (`health()`, `stats()`), und Eintrag in `TYPES` in `kopfbot/sources/__init__.py`.
Die Bewertung selbst kommt immer von der Preis-API; neue Vergleichsquellen werden dort angeschlossen.

## Befehle

Alle im Ordner `kopf`, z. B. `docker compose exec kopf python kopf.py status`.

| Befehl | Zweck |
|---|---|
| `kopf.py status` | Posten je Zustand, offene Bewertungen, letzte Pushes |
| `kopf.py explain <posten>` | Filter je Profil, Entscheidung mit Kostenaufstellung, Verlauf |
| `kopf.py evaluate <posten> [--dry-run]` | einen Posten sofort komplett durchrechnen |
| `kopf.py scan` | Posten jetzt übernehmen und filtern |
| `kopf.py notify-test` | Test-Push an den Hauptkanal |
| `kopf.py probe-detail <posten>` | Zahlen der Aurena-Detailantwort mit Pfad (für `fee_paths`) |
| `kopf.py route-test "<Start>" "<Ziel>"` | Adresssuche + Route prüfen |
| `kopf.py fuel-test "<Adresse>" DIE` | Spritpreise von E-Control (statt `DIE` auch `SUP` oder `GAS`) |
| `kopf.py sold <posten> <preis>` | tatsächlichen Wiederverkaufspreis festhalten (zum späteren Kalibrieren) |

## Konfiguration

`config.json` enthält nur Infrastruktur (Pfade, Adressen, Anbieter, Takt der Jobs); jeder Schlüssel lässt sich auch mit
`KOPF_<SCHLÜSSEL>` setzen. Alle Schlüssel mit Erklärung: `kopfbot/config.py`. Fachliche Werte stehen in `/data/kopf.db` und
werden im Dashboard geändert; Startwerte: `kopfbot/settings.py`.

Daten liegen im Volume `kopf_kopf-data`. **Nie** `docker compose down -v` ausführen.

## Offen

- Feldnamen für Aufgeld/MwSt in der Aurena-Detailantwort (`probe-detail`).
- Gebotsschritte von Aurena prüfen (Einstellungen → Gebotsschritte).
- Echte Verkaufsgebühren eintragen.
