"""Lógica: sincronizar watchlist, cruzar con plataformas y detectar cambios."""
import asyncio
import csv
import io
import logging
import time
import zipfile
from collections import Counter, defaultdict
from dataclasses import dataclass, field

from db import DB
from letterboxd import BASE, Letterboxd
from providers import keep
from rtve import RTVEChecker, is_rtve
from tmdb import TMDB

log = logging.getLogger(__name__)


FREE = " (gratis)"


class NeedUser(Exception):
    pass


@dataclass
class Item:
    key: str
    title: str
    year: str
    url: str
    flatrate: list[str] = field(default_factory=list)
    free: list[str] = field(default_factory=list)

    @property
    def label(self) -> str:
        return f"{self.title} ({self.year})" if self.year else self.title


async def run_limited(items, fn, limit, progress=None, stage=""):
    sem = asyncio.Semaphore(limit)
    done = 0

    async def one(x):
        nonlocal done
        async with sem:
            try:
                return await fn(x)
            except Exception:
                log.exception("Error procesando %s", x)
            finally:
                done += 1
                if progress:
                    await progress(done, len(items), stage)

    return await asyncio.gather(*(one(x) for x in items))


class Service:
    def __init__(self, db: DB, lb: Letterboxd, tmdb: TMDB, region: str, ttl_hours: float = 6,
                 rtve: RTVEChecker | None = None):
        self.db, self.lb, self.tmdb, self.rtve = db, lb, tmdb, rtve
        self.region = region
        self.ttl = ttl_hours * 3600
        self._locks: dict[int, asyncio.Lock] = defaultdict(asyncio.Lock)

    def user(self, chat_id: int) -> dict:
        return self.db.user(chat_id, self.region)

    # ---------- sincronización ----------
    async def sync(self, chat_id: int, force=False, progress=None) -> list[Item]:
        async with self._locks[chat_id]:
            u = self.user(chat_id)
            region = u["region"] or self.region

            if u["source"] == "lb":
                if not u["lb_user"]:
                    raise NeedUser()
                keys = await self.lb.watchlist(u["lb_user"])
                self.db.set_watchlist(chat_id, keys)
                for k in keys:
                    if not self.db.film(k):
                        self.db.upsert_film(k, url=f"{BASE}/film/{k}/", title=k)
                pending = [k for k in keys if self._needs_resolve(k, force)]

                async def resolve(slug):
                    res = await self.lb.tmdb_id(slug)
                    kind, tid = res if res else (None, -1)
                    self.db.upsert_film(slug, tmdb_kind=kind, tmdb_id=tid)

                await run_limited(pending, resolve, 3, progress, "Leyendo fichas de Letterboxd")
            else:
                keys = self.db.watchlist(chat_id)

            films = [self.db.film(k) for k in keys]
            stale = [f for f in films if f and (f["tmdb_id"] or -1) > 0 and (
                force or self._stale(f, region))]

            async def refresh(f):
                d = await self.details(f["tmdb_kind"], f["tmdb_id"], region)
                if d:
                    self.db.upsert_film(f["key"], title=d["title"], year=d["year"])
                    self.db.set_availability(f["tmdb_kind"], f["tmdb_id"], region,
                                             d["flatrate"], d["free"], d["link"])

            await run_limited(stale, refresh, 8, progress, "Consultando plataformas")
            mine = u["providers"]
            return [self._item(self.db.film(k), region, mine) for k in keys if self.db.film(k)]

    async def details(self, kind: str, tmdb_id: int, region: str) -> dict | None:
        """Datos de TMDB, quitando RTVE Play si no es la peli completa."""
        d = await self.tmdb.details(kind, tmdb_id, region)
        if d and self.rtve and kind == "movie" and any(is_rtve(p) for p in d["free"]):
            ok = self.db.rtve_check(tmdb_id, max_age=24 * 3600)
            if ok is None:
                ok = await self.rtve.is_full_movie(d["title"], d["year"], d["runtime"])
                if ok is not None:
                    self.db.set_rtve_check(tmdb_id, ok)
            if not ok:  # no es la peli, o no se ha podido comprobar
                d["free"] = [p for p in d["free"] if not is_rtve(p)]
        return d

    def _needs_resolve(self, key, force):
        f = self.db.film(key)
        return f["tmdb_id"] is None or (force and f["tmdb_id"] == -1)

    def _stale(self, f, region):
        a = self.db.availability(f["tmdb_kind"], f["tmdb_id"], region)
        return not a or time.time() - a["updated"] > self.ttl

    def _item(self, f, region, mine=()) -> Item:
        it = Item(f["key"], f["title"] or f["key"], f["year"] or "", f["url"] or "")
        if (f["tmdb_id"] or -1) > 0:
            a = self.db.availability(f["tmdb_kind"], f["tmdb_id"], region)
            if a:
                it.flatrate, it.free = keep(a["flatrate"], mine), a["free"]  # gratis: todas
        return it

    # ---------- import del export de Letterboxd ----------
    async def import_export(self, chat_id: int, data: bytes, progress=None) -> int:
        if data[:2] == b"PK":
            with zipfile.ZipFile(io.BytesIO(data)) as z:
                name = next((n for n in z.namelist() if n.endswith("watchlist.csv")), None)
                if not name:
                    raise ValueError("El zip no contiene watchlist.csv")
                data = z.read(name)
        rows = list(csv.DictReader(io.StringIO(data.decode("utf-8-sig"))))
        if not rows or "Name" not in rows[0]:
            raise ValueError("No parece un watchlist.csv de Letterboxd")

        keys = []
        for r in rows:
            key = "csv:" + (r.get("Letterboxd URI") or f"{r['Name']}|{r.get('Year', '')}")
            keys.append(key)
            if not self.db.film(key):
                self.db.upsert_film(key, url=r.get("Letterboxd URI", ""),
                                    title=r["Name"], year=r.get("Year", ""))

        async def resolve(key):
            f = self.db.film(key)
            tid = await self.tmdb.search_movie(f["title"], f["year"])
            self.db.upsert_film(key, tmdb_kind="movie", tmdb_id=tid or -1)

        pending = [k for k in keys if self.db.film(k)["tmdb_id"] is None]
        await run_limited(pending, resolve, 8, progress, "Buscando pelis en TMDB")
        self.db.set_watchlist(chat_id, keys)
        self.db.update_user(chat_id, source="csv")
        return len(keys)

    # ---------- análisis ----------
    # Las plataformas gratuitas (RTVE Play, Pluto TV…) no cuentan como suscripción:
    # se muestran aparte y se avisa cuando una peli pasa a estar gratis.
    @staticmethod
    def available(items: list[Item], mine: list[str]) -> dict[str, list[Item]]:
        by = defaultdict(list)
        for it in items:
            for p in it.flatrate:
                if p in mine:
                    by[p].append(it)
        return dict(sorted(by.items(), key=lambda kv: -len(kv[1])))

    @staticmethod
    def ranking(items: list[Item]) -> list[tuple[str, int]]:
        c = Counter(p for it in items for p in it.flatrate)
        return c.most_common()

    @staticmethod
    def exclusives(items: list[Item], mine: list[str]) -> dict[str, int]:
        """Pelis que solo puedes ver en esa plataforma entre las que pagas."""
        out = {p: 0 for p in mine}
        for it in items:
            have = [p for p in it.flatrate if p in mine]
            if len(have) == 1:
                out[have[0]] += 1
        return out

    def changes(self, chat_id: int, items: list[Item]):
        """Compara con la última foto. Devuelve (llegadas, salidas): llegadas a tus
        plataformas o gratis (p + FREE); salidas solo de tus plataformas."""
        u = self.user(chat_id)
        mine = set(u["providers"])
        new = {(it.key, p) for it in items for p in it.flatrate} | \
              {(it.key, p + FREE) for it in items for p in it.free}
        old = self.db.snapshot(chat_id)
        self.db.set_snapshot(chat_id, new)
        if not u["snap_init"]:
            self.db.update_user(chat_id, snap_init=1)
            return [], []
        # Fotos antiguas sin gratuitas: no avisar de todas las gratis de golpe
        old_has_free = any(p.endswith(FREE) for _, p in old)
        relevant = lambda p: p in mine or (p.endswith(FREE) and old_has_free)
        by_key = {it.key: it for it in items}
        arrivals = [(by_key[k], p) for k, p in sorted(new - old) if relevant(p)]
        departures = [(by_key[k], p) for k, p in sorted(old - new)
                      if p in mine and k in by_key]
        return arrivals, departures
