-- Kopie aus aurena_scraper.py (aurena-bot v03), nur für Tests

CREATE TABLE IF NOT EXISTS verkauf (
    posten_id INTEGER PRIMARY KEY,       -- Aurena-Posten-ID
    auktion_id INTEGER NOT NULL,
    auktion_name TEXT,
    auktion_kategorien TEXT,
    kategorie_id INTEGER,
    titel TEXT,
    beschreibung TEXT,
    url TEXT,
    bild_url TEXT,
    startgebot REAL,
    zuschlag REAL NOT NULL,              -- letztes Höchstgebot, ohne Auktionsgebühr und MwSt
    anzahl_gebote INTEGER,
    letztes_gebot_zeit TEXT,
    endzeit TEXT NOT NULL,
    endpreis_final INTEGER NOT NULL,     -- 1 = nach Postenende abgerufen, 0 = Stand vor dem Ende
    archiviert_am TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_verkauf_endzeit ON verkauf(endzeit);
