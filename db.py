import json
import sqlite3
import time

SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
    chat_id    INTEGER PRIMARY KEY,
    lb_user    TEXT,
    source     TEXT DEFAULT 'lb',        -- 'lb' (scraping) o 'csv' (export importado)
    region     TEXT,
    providers  TEXT DEFAULT '[]',        -- nombres normalizados, JSON
    notify     INTEGER DEFAULT 1,
    snap_init  INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS films (
    key        TEXT PRIMARY KEY,         -- slug de Letterboxd o 'csv:<uri>'
    url        TEXT,
    tmdb_kind  TEXT,                     -- 'movie' o 'tv'
    tmdb_id    INTEGER,                  -- NULL = sin resolver, -1 = no encontrado
    title      TEXT,
    year       TEXT
);
CREATE TABLE IF NOT EXISTS availability (
    tmdb_kind  TEXT,
    tmdb_id    INTEGER,
    region     TEXT,
    flatrate   TEXT,
    free       TEXT,
    link       TEXT,
    updated    REAL,
    PRIMARY KEY (tmdb_kind, tmdb_id, region)
);
CREATE TABLE IF NOT EXISTS watchlist (
    chat_id    INTEGER,
    key        TEXT,
    pos        INTEGER,
    PRIMARY KEY (chat_id, key)
);
CREATE TABLE IF NOT EXISTS rtve_check (
    tmdb_id    INTEGER PRIMARY KEY,
    ok         INTEGER,
    updated    REAL
);
CREATE TABLE IF NOT EXISTS snapshot (
    chat_id    INTEGER,
    key        TEXT,
    provider   TEXT,
    PRIMARY KEY (chat_id, key, provider)
);
"""


class DB:
    def __init__(self, path: str):
        self.c = sqlite3.connect(path, check_same_thread=False)
        self.c.row_factory = sqlite3.Row
        self.c.executescript(SCHEMA)
        # migraciones de columnas añadidas después
        for col in ("clean INTEGER DEFAULT 1", "notify_time TEXT"):
            try:
                self.c.execute(f"ALTER TABLE users ADD COLUMN {col}")
            except sqlite3.OperationalError:
                pass
        self.c.commit()

    # --- usuarios ---
    def user(self, chat_id: int, default_region: str = "ES") -> dict:
        row = self.c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        if not row:
            self.c.execute("INSERT INTO users(chat_id, region) VALUES (?,?)", (chat_id, default_region))
            self.c.commit()
            row = self.c.execute("SELECT * FROM users WHERE chat_id=?", (chat_id,)).fetchone()
        d = dict(row)
        d["providers"] = json.loads(d["providers"] or "[]")
        return d

    def update_user(self, chat_id: int, **kw):
        if "providers" in kw:
            kw["providers"] = json.dumps(sorted(kw["providers"]))
        cols = ", ".join(f"{k}=?" for k in kw)
        self.c.execute(f"UPDATE users SET {cols} WHERE chat_id=?", (*kw.values(), chat_id))
        self.c.commit()

    def all_users(self) -> list[int]:
        return [r[0] for r in self.c.execute("SELECT chat_id FROM users")]

    # --- watchlist ---
    def set_watchlist(self, chat_id: int, keys: list[str]):
        self.c.execute("DELETE FROM watchlist WHERE chat_id=?", (chat_id,))
        self.c.executemany(
            "INSERT OR IGNORE INTO watchlist(chat_id, key, pos) VALUES (?,?,?)",
            [(chat_id, k, i) for i, k in enumerate(keys)],
        )
        self.c.commit()

    def watchlist(self, chat_id: int) -> list[str]:
        return [r[0] for r in self.c.execute(
            "SELECT key FROM watchlist WHERE chat_id=? ORDER BY pos", (chat_id,))]

    # --- películas ---
    def film(self, key: str) -> dict | None:
        row = self.c.execute("SELECT * FROM films WHERE key=?", (key,)).fetchone()
        return dict(row) if row else None

    def upsert_film(self, key: str, **kw):
        if not self.film(key):
            self.c.execute("INSERT INTO films(key) VALUES (?)", (key,))
        if kw:
            cols = ", ".join(f"{k}=?" for k in kw)
            self.c.execute(f"UPDATE films SET {cols} WHERE key=?", (*kw.values(), key))
        self.c.commit()

    # --- disponibilidad ---
    def availability(self, kind: str, tmdb_id: int, region: str) -> dict | None:
        row = self.c.execute(
            "SELECT * FROM availability WHERE tmdb_kind=? AND tmdb_id=? AND region=?",
            (kind, tmdb_id, region)).fetchone()
        if not row:
            return None
        d = dict(row)
        d["flatrate"] = json.loads(d["flatrate"])
        d["free"] = json.loads(d["free"])
        return d

    def set_availability(self, kind, tmdb_id, region, flatrate, free, link):
        self.c.execute(
            "INSERT OR REPLACE INTO availability VALUES (?,?,?,?,?,?,?)",
            (kind, tmdb_id, region, json.dumps(flatrate), json.dumps(free), link, time.time()))
        self.c.commit()

    # --- comprobación de RTVE Play ---
    def rtve_check(self, tmdb_id: int, max_age: float) -> bool | None:
        row = self.c.execute("SELECT ok, updated FROM rtve_check WHERE tmdb_id=?",
                             (tmdb_id,)).fetchone()
        if row and time.time() - row[1] < max_age:
            return bool(row[0])
        return None

    def set_rtve_check(self, tmdb_id: int, ok: bool):
        self.c.execute("INSERT OR REPLACE INTO rtve_check VALUES (?,?,?)",
                       (tmdb_id, int(ok), time.time()))
        self.c.commit()

    # --- snapshot para detectar cambios ---
    def snapshot(self, chat_id: int) -> set[tuple[str, str]]:
        return {(r[0], r[1]) for r in self.c.execute(
            "SELECT key, provider FROM snapshot WHERE chat_id=?", (chat_id,))}

    def set_snapshot(self, chat_id: int, pairs: set[tuple[str, str]]):
        self.c.execute("DELETE FROM snapshot WHERE chat_id=?", (chat_id,))
        self.c.executemany("INSERT INTO snapshot VALUES (?,?,?)",
                           [(chat_id, k, p) for k, p in pairs])
        self.c.commit()
