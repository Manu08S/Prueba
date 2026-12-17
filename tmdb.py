"""Cliente mínimo de TMDB. Sus datos de "dónde ver" vienen de JustWatch."""
import asyncio
import re

import httpx

API = "https://api.themoviedb.org/3"

_ADS = re.compile(r"\s+(?:(?:Basic|Standard|Estándar)\s+)?with Ads$", re.I)


def normalize(name: str) -> str:
    """'Netflix Standard with Ads' -> 'Netflix', para no duplicar plataformas."""
    return _ADS.sub("", name.strip())


class TMDB:
    def __init__(self, client: httpx.AsyncClient, key: str, language: str = "es-ES"):
        self.client = client
        self.language = language
        # Vale tanto la API key (v3) como el "API Read Access Token" (v4, empieza por eyJ)
        if key.startswith("eyJ"):
            self.headers, self.auth = {"Authorization": f"Bearer {key}"}, {}
        else:
            self.headers, self.auth = {}, {"api_key": key}

    async def _get(self, path: str, **params):
        params = {**self.auth, "language": self.language, **params}
        for attempt in range(4):
            try:
                r = await self.client.get(API + path, params=params, headers=self.headers)
            except httpx.TransportError:
                if attempt == 3:
                    raise
                await asyncio.sleep(2 ** attempt)
                continue
            if r.status_code == 429 or r.status_code >= 500:
                await asyncio.sleep(2 ** attempt + 1)
                continue
            if r.status_code == 404:
                return None
            r.raise_for_status()
            return r.json()
        r.raise_for_status()

    async def details(self, kind: str, tmdb_id: int, region: str) -> dict | None:
        d = await self._get(f"/{kind}/{tmdb_id}", append_to_response="watch/providers")
        if not d:
            return None
        wp = d.get("watch/providers", {}).get("results", {}).get(region, {})
        names = lambda cats: sorted({normalize(p["provider_name"])
                                     for c in cats for p in wp.get(c, [])})
        date = d.get("release_date") or d.get("first_air_date") or ""
        return {
            "title": d.get("title") or d.get("name") or "?",
            "year": date[:4],
            "runtime": d.get("runtime") or 0,  # minutos (solo películas)
            "flatrate": names(["flatrate"]),
            "free": names(["free", "ads"]),
            "rent": names(["rent"]),
            "buy": names(["buy"]),
            "link": wp.get("link"),
        }

    async def _search(self, query: str) -> list[dict]:
        d = await self._get("/search/multi", query=query, include_adult="false")
        out = []
        for r in (d or {}).get("results", []):
            if r.get("media_type") not in ("movie", "tv"):
                continue
            date = r.get("release_date") or r.get("first_air_date") or ""
            out.append({"kind": r["media_type"], "id": r["id"],
                        "title": r.get("title") or r.get("name") or "?", "year": date[:4]})
        return out

    async def search(self, query: str) -> list[dict]:
        """Películas y series que coinciden con el texto. Acepta 'Título 2023'."""
        query = query.strip()
        results = await self._search(query)
        # Si acaba en un año, probar también sin él (sin romper "Blade Runner 2049")
        m = re.search(r"\s*\(?((?:19|20)\d{2})\)?$", query)
        if m and m.start() > 0:
            year = m.group(1)
            exact = [r for r in await self._search(query[:m.start()]) if r["year"] == year]
            seen = {(r["kind"], r["id"]) for r in exact}
            results = exact + [r for r in results if (r["kind"], r["id"]) not in seen]
        return results[:6]

    async def search_movie(self, name: str, year: str | None) -> int | None:
        for params in ({"query": name, "year": year} if year else None, {"query": name}):
            if not params:
                continue
            d = await self._get("/search/movie", **params)
            if d and d.get("results"):
                return d["results"][0]["id"]
        return None

    async def region_providers(self, region: str) -> list[str]:
        """Plataformas de la región ordenadas por popularidad, sin duplicados."""
        d = await self._get("/watch/providers/movie", watch_region=region)
        items = sorted(d.get("results", []),
                       key=lambda p: p.get("display_priorities", {}).get(region, 999))
        out: list[str] = []
        for p in items:
            n = normalize(p["provider_name"])
            if n not in out:
                out.append(n)
        return out
