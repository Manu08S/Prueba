"""Lectura de la watchlist pública de Letterboxd (no hay API pública)."""
import asyncio
import re

import httpx

BASE = "https://letterboxd.com"
HEADERS = {
    "User-Agent": "Mozilla/5.0 (X11; Linux x86_64) AppleWebKit/537.36 "
                  "(KHTML, like Gecko) Chrome/131.0 Safari/537.36",
    "Accept-Language": "es-ES,es;q=0.9,en;q=0.8",
}

# Letterboxd ha cambiado el marcado varias veces; se aceptan las variantes conocidas.
_SLUG_PATTERNS = [
    re.compile(r'data-(?:target-link|item-link|film-link)="/film/([^/"]+)/"'),
    re.compile(r'data-(?:film-slug|item-slug)="([^"/]+)"'),
]
_TMDB_ATTR = re.compile(r'data-tmdb-id="(\d+)"')
_TMDB_TYPE = re.compile(r'data-tmdb-type="(\w+)"')
_TMDB_LINK = re.compile(r'themoviedb\.org/(movie|tv)/(\d+)')


class LetterboxdError(Exception):
    pass


def parse_watchlist_page(html: str) -> list[str]:
    seen, out = set(), []
    for pat in _SLUG_PATTERNS:
        for m in pat.finditer(html):
            slug = m.group(1)
            if slug not in seen:
                seen.add(slug)
                out.append(slug)
        if out:  # usar el primer patrón que funcione para mantener el orden
            break
    return out


def parse_tmdb(html: str) -> tuple[str, int] | None:
    m = _TMDB_ATTR.search(html)
    if m:
        t = _TMDB_TYPE.search(html)
        kind = t.group(1) if t and t.group(1) in ("movie", "tv") else "movie"
        return kind, int(m.group(1))
    m = _TMDB_LINK.search(html)
    if m:
        return m.group(1), int(m.group(2))
    return None


class Letterboxd:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _get(self, url: str) -> httpx.Response:
        for attempt in range(4):
            try:
                r = await self.client.get(url, headers=HEADERS)
            except httpx.TransportError:
                if attempt == 3:
                    raise LetterboxdError("No puedo conectar con Letterboxd ahora mismo.")
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code in (429, 500, 502, 503, 504):
                await asyncio.sleep(2 ** attempt + 1)
                continue
            return r
        return r

    async def watchlist(self, user: str) -> list[str]:
        slugs: list[str] = []
        for page in range(1, 200):
            url = f"{BASE}/{user}/watchlist/" + (f"page/{page}/" if page > 1 else "")
            r = await self._get(url)
            if r.status_code == 404:
                if page == 1:
                    raise LetterboxdError(f"No encuentro el usuario «{user}» en Letterboxd.")
                break
            if r.status_code == 403:
                raise LetterboxdError(
                    "Letterboxd ha bloqueado la consulta automática. Puedes mandarme el "
                    "export (Ajustes → Datos → Exportar) como archivo .zip o watchlist.csv.")
            r.raise_for_status()
            found = [s for s in parse_watchlist_page(r.text) if s not in slugs]
            if not found:
                break
            slugs.extend(found)
            await asyncio.sleep(0.5)
        return slugs

    async def tmdb_id(self, slug: str) -> tuple[str, int] | None:
        r = await self._get(f"{BASE}/film/{slug}/")
        if r.status_code != 200:
            return None
        await asyncio.sleep(0.3)
        return parse_tmdb(r.text)
