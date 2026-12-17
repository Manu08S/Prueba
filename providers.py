"""Qué plataformas se muestran.

Solo las conocidas en España, para no llenar los resultados de plataformas
minoritarias (Acontra+, Tivify…). No se aplica a las gratuitas: esas se muestran
todas, sean conocidas o no. Las que el usuario marque a mano con
/plataforma se le muestran siempre, aunque no estén en esta lista.
"""
import os

# Se compara sin mayúsculas: el nombre de TMDB debe ser igual o empezar por uno de estos.
MAIN = [
    # suscripción
    "netflix", "amazon prime video", "prime video", "disney plus", "disney+",
    "hbo max", "max", "movistar plus", "movistar+", "filmin", "apple tv+", "apple tv plus",
    "skyshowtime", "mubi", "atresplayer", "mitele", "crunchyroll", "dazn", "flixolé", "flixole",
    # gratis
    "rtve play", "rtve", "pluto tv", "rakuten tv",
    # alquiler / compra
    "apple tv", "google play movies", "amazon video", "youtube",
]
MAIN += [x.strip().lower() for x in os.getenv("EXTRA_PROVIDERS", "").split(",") if x.strip()]

# Los "canales" dentro de otra plataforma (p. ej. "MUBI Amazon Channel") solo añaden ruido
_CHANNEL = ("amazon channel", "apple tv channel", "prime video channel")


def is_main(name: str) -> bool:
    n = name.lower()
    if any(c in n for c in _CHANNEL):
        return False
    # igual, o empieza por él seguido de algo que no sea letra (p. ej. "Movistar Plus+ Ficción")
    return any(n == m or (n.startswith(m) and not n[len(m)].isalnum()) for m in MAIN)


def visible(name: str, mine) -> bool:
    return name in mine or is_main(name)


def keep(names: list[str], mine) -> list[str]:
    return [n for n in names if visible(n, mine)]
