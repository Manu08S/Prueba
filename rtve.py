"""Comprueba que lo que JustWatch marca como "gratis en RTVE Play" es la peli completa.

JustWatch a veces enlaza la presentación de "Historia de nuestro cine" u otro
programa cuyo título es el de la peli. Para cada enlace de RTVE que da JustWatch
se consulta la API de RTVE: solo cuenta si es un vídeo "Completo" que dura al menos
el 80 % de lo que dura la peli según TMDB (así valen también los cortos).
"""
import logging
import re
import unicodedata

import httpx

log = logging.getLogger(__name__)

JUSTWATCH = "https://apis.justwatch.com/graphql"
RTVE_API = "https://www.rtve.es/api/videos/{id}.json"
# El vídeo debe durar al menos el 80 % de la peli según TMDB (créditos, versiones…).
# Si TMDB no da la duración, al menos 40 minutos.
MIN_RATIO = 0.8
FALLBACK_MIN = 40

_QUERY = """query($q:String!){popularTitles(country:ES,first:5,filter:{searchQuery:$q}){edges{node{
content(country:ES,language:"es"){title originalReleaseYear}
offers(country:ES,platform:WEB){monetizationType package{clearName} standardWebURL}}}}}"""

UNKNOWN = None  # no se pudo comprobar (red caída, API cambiada…)


def is_rtve(name: str) -> bool:
    return "rtve" in name.lower()


def _norm(s: str) -> str:
    s = unicodedata.normalize("NFKD", s).encode("ascii", "ignore").decode().lower()
    return re.sub(r"[^a-z0-9]", "", s)


def _rtve_id(url: str) -> str | None:
    m = re.search(r"/(\d{5,})/?(?:\?.*)?$", url or "")
    return m.group(1) if m else None


def min_ms(runtime_min: int) -> int:
    return int((runtime_min * MIN_RATIO if runtime_min else FALLBACK_MIN) * 60_000)


def is_full_video(item: dict, runtime_min: int = 0) -> bool:
    """Decide con los datos de la API de RTVE si el vídeo es la peli completa."""
    kind = ((item.get("type") or {}).get("name") or "").lower()
    durations = [q.get("duration") or 0 for q in item.get("qualities") or []]
    duration = max(durations + [item.get("duration") or 0])
    if kind and kind != "completo":
        return False
    return duration >= min_ms(runtime_min)


class RTVEChecker:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client

    async def _rtve_urls(self, title: str, year: str) -> list[str] | None:
        r = await self.client.post(JUSTWATCH, json={"query": _QUERY, "variables": {"q": title}},
                                   headers={"User-Agent": "Mozilla/5.0"})
        r.raise_for_status()
        edges = (((r.json().get("data") or {}).get("popularTitles") or {}).get("edges")) or []
        for e in edges:
            node = e.get("node") or {}
            c = node.get("content") or {}
            y = str(c.get("originalReleaseYear") or "")
            if year and y and abs(int(y) - int(year)) > 1:
                continue
            if _norm(c.get("title") or "") != _norm(title) and not year:
                continue
            return [o.get("standardWebURL") for o in node.get("offers") or []
                    if is_rtve((o.get("package") or {}).get("clearName") or "")
                    and o.get("monetizationType") in ("FREE", "ADS")]
        return []

    async def is_full_movie(self, title: str, year: str, runtime_min: int = 0) -> bool | None:
        """True: está la peli completa. False: no (o es otro vídeo). None: no se pudo comprobar."""
        try:
            urls = await self._rtve_urls(title, year)
            for url in urls or []:
                vid = _rtve_id(url)
                if not vid:
                    continue
                r = await self.client.get(RTVE_API.format(id=vid), headers={"User-Agent": "Mozilla/5.0"})
                if r.status_code != 200:
                    continue
                items = ((r.json().get("page") or {}).get("items")) or []
                if items and is_full_video(items[0], runtime_min):
                    return True
            return False
        except Exception as e:
            log.warning("No pude comprobar RTVE para %s (%s): %s", title, year, e)
            return UNKNOWN
