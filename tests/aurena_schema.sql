-- Kopie aus aurena_scraper.py (aurena-bot v03), nur für Tests

PRAGMA foreign_keys = ON;
CREATE TABLE IF NOT EXISTS plz     (id INTEGER PRIMARY KEY, plz  TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS ort     (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS strasse (id INTEGER PRIMARY KEY, name TEXT NOT NULL UNIQUE);
CREATE TABLE IF NOT EXISTS auktion (
    id INTEGER PRIMARY KEY,              -- Aurena-Auktions-ID
    name TEXT NOT NULL,                  -- Titel (meist Firmenname/Thema)
    firma TEXT,                          -- Kurzbeschreibung (z.B. Insolvenz)
    kategorien TEXT,
    anzahl_posten INTEGER,
    endzeit TEXT,                        -- ISO 8601 UTC
    strasse_id INTEGER REFERENCES strasse(id),
    ort_id     INTEGER REFERENCES ort(id),
    plz_id     INTEGER REFERENCES plz(id)
);
CREATE TABLE IF NOT EXISTS posten (
    id INTEGER PRIMARY KEY,              -- Aurena-Posten-ID (lid)
    auktion_id INTEGER NOT NULL REFERENCES auktion(id),
    losnummer INTEGER,                   -- Reihenfolge in der Auktion (seq)
    titel TEXT,
    beschreibung TEXT,                   -- Klartext (aus HTML der Liste)
    url TEXT,
    bild_url TEXT,                       -- erstes Bild (Adresse, nach dem Ende wertlos -> NULL)
    startgebot REAL,
    endzeit TEXT,                        -- ISO 8601 UTC
    anzahl_gebote INTEGER,               -- bc aus der Posten-Liste
    hoechstgebot REAL,                   -- hib.val aus der Posten-Liste, ggf. vom letzten Gebot
    letztes_gebot_zeit TEXT,             -- Zeit des letzten Gebots (ISO 8601 UTC)
    gebote_abgerufen INTEGER,            -- anzahl_gebote beim letzten Gebote-Abruf
    kategorie_id INTEGER,                -- cat aus der Posten-Liste
    aktualisiert TEXT                    -- Zeitpunkt des letzten Abrufs der Posten-Liste
);
CREATE INDEX IF NOT EXISTS idx_posten_auktion ON posten(auktion_id);
CREATE INDEX IF NOT EXISTS idx_posten_endzeit ON posten(endzeit);
-- Bild-ADRESSEN (nur solange der Posten läuft; der Head löscht sie nach dem Ende)
CREATE TABLE IF NOT EXISTS bild (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    posten_id INTEGER NOT NULL REFERENCES posten(id),
    pos INTEGER NOT NULL,
    url TEXT NOT NULL,
    UNIQUE (posten_id, url)
);
-- heruntergeladene Bild-DATEIEN (Head); ohne Fremdschlüssel, damit sie das Löschen des Postens
-- überleben und erst nach der Aufbewahrungszeit entfernt werden
CREATE TABLE IF NOT EXISTS bild_datei (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    posten_id INTEGER NOT NULL,
    auktion_id INTEGER,
    pos INTEGER NOT NULL,
    datei TEXT NOT NULL,                 -- relativ zu bilder_dir
    groesse INTEGER,
    sha256 TEXT,
    content_type TEXT,
    heruntergeladen_am TEXT NOT NULL,
    loeschen_nach TEXT NOT NULL,         -- Ende der Aufbewahrung
    UNIQUE (posten_id, pos)
);
CREATE INDEX IF NOT EXISTS idx_bild_datei_loeschen ON bild_datei(loeschen_nach);
-- rohe Detail-Antwort (Auftrag `detail`), wird mit dem Posten gelöscht
CREATE TABLE IF NOT EXISTS posten_detail (
    posten_id INTEGER PRIMARY KEY,
    daten TEXT NOT NULL,                 -- JSON
    abgerufen TEXT NOT NULL
);
-- Warteschlange des Heads. Der Entscheider legt Aufträge einfach per INSERT an.
CREATE TABLE IF NOT EXISTS enrichment_tasks (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    posten_id INTEGER NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('images','detail','refresh')),
    priority INTEGER NOT NULL DEFAULT 5, -- kleiner = zuerst
    status TEXT NOT NULL DEFAULT 'pending'
        CHECK (status IN ('pending','running','done','gone','failed')),
    attempts INTEGER NOT NULL DEFAULT 0,
    next_try_at TEXT,
    started_at TEXT,
    finished_at TEXT,
    error TEXT,
    ergebnis TEXT,
    created_at TEXT NOT NULL DEFAULT (strftime('%Y-%m-%dT%H:%M:%f','now') || '+00:00'),
    UNIQUE (posten_id, kind)
);
CREATE INDEX IF NOT EXISTS idx_tasks_offen ON enrichment_tasks(status, priority, id);
CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT);
