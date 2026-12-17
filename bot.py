import datetime as dt
import html
import re
import logging
import os
import time
from contextvars import ContextVar
from zoneinfo import ZoneInfo

import httpx
from telegram import InlineKeyboardButton, InlineKeyboardMarkup, Update
from telegram.constants import ParseMode
from telegram.ext import (Application, ApplicationBuilder, CallbackQueryHandler,
                          CommandHandler, ContextTypes, ExtBot, MessageHandler, filters)

from db import DB
from letterboxd import Letterboxd, LetterboxdError
from providers import is_main, keep
from rtve import RTVEChecker
from service import FREE, Item, NeedUser, Service
from tmdb import TMDB

logging.basicConfig(format="%(asctime)s %(levelname)s %(name)s: %(message)s", level=logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
log = logging.getLogger("bot")

TOKEN = os.environ["TELEGRAM_TOKEN"]
TMDB_KEY = os.environ["TMDB_API_KEY"]
REGION = os.getenv("REGION", "ES").upper()
LANGUAGE = os.getenv("LANGUAGE", "es-ES")
TZ = ZoneInfo(os.getenv("TZ", "Europe/Madrid"))
CHECK_TIME = os.getenv("CHECK_TIME", "10:00")
DB_PATH = os.getenv("DB_PATH", "bot.db")
ALLOWED = {int(x) for x in os.getenv("ALLOWED_CHAT_IDS", "").replace(" ", "").split(",") if x}

TOP_PROVIDERS = 30
MAX_MSG = 3900

HELP = (
    "🎬 <b>Watchlist × plataformas</b>\n\n"
    "/usuario <i>nombre</i> — tu usuario de Letterboxd (watchlist pública)\n"
    "/plataformas — marca las plataformas que pagas\n"
    "/plataforma <i>texto</i> — busca una que no salga en la lista\n"
    "/disponibles — qué puedes ver ya con lo que pagas\n"
    "/ranking — qué plataforma cubre más de tu watchlist\n"
    "/buscar <i>título</i> — dónde ver cualquier peli o serie "
    "(o escríbeme el título directamente)\n"
    "/actualizar — fuerza a recargar todo\n"
    "/avisos <i>hora</i>|on|off — aviso diario de pelis que llegan o se van (p. ej. /avisos 21:30)\n"
    "/limpio on|off — borrar la conversación anterior al escribir algo nuevo\n\n"
    "¿Watchlist privada o Letterboxd da problemas? Mándame el export "
    "(Letterboxd → Ajustes → Datos → Exportar) como .zip o watchlist.csv."
)


def svc(ctx: ContextTypes.DEFAULT_TYPE) -> Service:
    return ctx.application.bot_data["svc"]


# ---------------- modo limpio ----------------
# Cada "intercambio" es tu mensaje + las respuestas del bot. Al empezar uno nuevo,
# se borra el anterior. Los avisos diarios no pertenecen a ninguno y no se borran.
CURRENT: ContextVar[list[int] | None] = ContextVar("exchange", default=None)


class TrackingBot(ExtBot):
    async def send_message(self, *args, **kwargs):
        msg = await super().send_message(*args, **kwargs)
        cur = CURRENT.get()
        if cur is not None:
            cur.append(msg.message_id)
        return msg


async def delete_quietly(bot, chat_id: int, ids: list[int]):
    if not ids:
        return
    try:
        await bot.delete_messages(chat_id, ids)
    except Exception:  # p. ej. alguno tiene más de 48 h: probar de uno en uno
        for i in ids:
            try:
                await bot.delete_message(chat_id, i)
            except Exception:
                pass


def guarded(fn):
    async def wrapper(update: Update, ctx: ContextTypes.DEFAULT_TYPE):
        cid = update.effective_chat.id
        if ALLOWED and cid not in ALLOWED:
            if update.effective_message:
                await update.effective_message.reply_text(
                    f"Bot privado. Tu chat id es {cid} (añádelo a ALLOWED_CHAT_IDS).")
            return
        if not ctx.application.job_queue.get_jobs_by_name(f"avisos-{cid}"):
            schedule_user(ctx.application, cid)
        exchanges = ctx.application.bot_data.setdefault("exchanges", {})
        if update.callback_query:  # un botón sigue dentro del intercambio actual
            cur = exchanges.setdefault(cid, [])
        else:
            prev = exchanges.pop(cid, [])
            if svc(ctx).user(cid).get("clean", 1):
                await delete_quietly(ctx.bot, cid, prev)
            cur = [update.effective_message.message_id]
            exchanges[cid] = cur
        token = CURRENT.set(cur)
        try:
            return await fn(update, ctx)
        finally:
            CURRENT.reset(token)
    return wrapper


def esc(s: str) -> str:
    return html.escape(s, quote=False)


def film_line(it: Item, extra: str = "") -> str:
    name = esc(it.label)
    link = f'<a href="{html.escape(it.url)}">{name}</a>' if it.url else name
    return f"• {link}{extra}"


def chunks(text: str) -> list[str]:
    out, cur = [], ""
    for line in text.split("\n"):
        if len(cur) + len(line) + 1 > MAX_MSG:
            out.append(cur)
            cur = ""
        cur += line + "\n"
    if cur.strip():
        out.append(cur)
    return out


async def send_long(msg_to_edit, chat_id, bot, text: str):
    parts = chunks(text)
    opts = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True)
    if msg_to_edit:
        await msg_to_edit.edit_text(parts[0], **opts)
        parts = parts[1:]
    for p in parts:
        await bot.send_message(chat_id, p, **opts)


async def run_sync(update: Update, ctx, force=False):
    msg = await update.effective_message.reply_text("⏳ Revisando tu watchlist…")
    last = [0.0]

    async def progress(done, total, stage):
        if time.monotonic() - last[0] < 2.5 and done != total:
            return
        last[0] = time.monotonic()
        try:
            await msg.edit_text(f"⏳ {stage}: {done}/{total}")
        except Exception:
            pass

    try:
        items = await svc(ctx).sync(update.effective_chat.id, force, progress)
    except NeedUser:
        await msg.edit_text("Primero dime tu usuario de Letterboxd: /usuario nombre")
        return None, msg
    except LetterboxdError as e:
        await msg.edit_text(f"⚠️ {e}")
        return None, msg
    if not items:
        await msg.edit_text("Tu watchlist está vacía o es privada. "
                            "Si es privada, mándame el export de Letterboxd.")
        return None, msg
    return items, msg


# ---------------- comandos ----------------
@guarded
async def cmd_start(update: Update, ctx):
    svc(ctx).user(update.effective_chat.id)
    await update.effective_message.reply_text(HELP, parse_mode=ParseMode.HTML)


@guarded
async def cmd_usuario(update: Update, ctx):
    if not ctx.args:
        u = svc(ctx).user(update.effective_chat.id)
        await update.effective_message.reply_text(
            f"Usuario actual: {u['lb_user'] or '(ninguno)'}\nUso: /usuario nombre")
        return
    name = ctx.args[0].strip().strip("@").rstrip("/").split("/")[-1].lower()
    svc(ctx).db.update_user(update.effective_chat.id, lb_user=name, source="lb")
    items, msg = await run_sync(update, ctx)
    if items is None:
        return
    mine = svc(ctx).user(update.effective_chat.id)["providers"]
    tail = "Ahora usa /disponibles." if mine else "Ahora marca lo que pagas con /plataformas."
    await msg.edit_text(f"✅ {len(items)} pelis en la watchlist de {name}. {tail}")


async def provider_list(ctx, region: str) -> list[str]:
    cache = ctx.application.bot_data.setdefault("providers", {})
    if region not in cache or time.time() - cache[region][0] > 86400:
        cache[region] = (time.time(), await svc(ctx).tmdb.region_providers(region))
    return cache[region][1]


def providers_keyboard(all_names: list[str], mine: list[str]) -> InlineKeyboardMarkup:
    top = [n for n in all_names if is_main(n)][:TOP_PROVIDERS]
    # las que ya pagas siempre visibles, aunque no estén entre las más populares
    names = top + [n for n in mine if n not in top and n in all_names]
    rows, row = [], []
    for n in names:
        idx = all_names.index(n)
        row.append(InlineKeyboardButton(("✅ " if n in mine else "") + n, callback_data=f"p:{idx}"))
        if len(row) == 2:
            rows.append(row)
            row = []
    if row:
        rows.append(row)
    rows.append([InlineKeyboardButton("✔️ Listo", callback_data="p:done")])
    return InlineKeyboardMarkup(rows)


@guarded
async def cmd_plataformas(update: Update, ctx):
    u = svc(ctx).user(update.effective_chat.id)
    names = await provider_list(ctx, u["region"])
    await update.effective_message.reply_text(
        "Marca las plataformas que pagas:", reply_markup=providers_keyboard(names, u["providers"]))


@guarded
async def cmd_plataforma(update: Update, ctx):
    q = " ".join(ctx.args).strip().lower()
    if not q:
        await update.effective_message.reply_text("Uso: /plataforma filmin")
        return
    u = svc(ctx).user(update.effective_chat.id)
    names = await provider_list(ctx, u["region"])
    hits = [n for n in names if q in n.lower()][:12]
    if not hits:
        await update.effective_message.reply_text("No encuentro ninguna plataforma con ese nombre.")
        return
    kb = [[InlineKeyboardButton(("✅ " if n in u["providers"] else "") + n,
                                callback_data=f"p:{names.index(n)}:s")] for n in hits]
    await update.effective_message.reply_text("Toca para añadir/quitar:",
                                              reply_markup=InlineKeyboardMarkup(kb))


@guarded
async def on_provider_button(update: Update, ctx):
    q = update.callback_query
    cid = update.effective_chat.id
    u = svc(ctx).user(cid)
    names = await provider_list(ctx, u["region"])
    parts = q.data.split(":")
    if parts[1] == "done":
        await q.answer()
        mine = u["providers"]
        await q.edit_message_text(
            "Plataformas guardadas: " + (", ".join(mine) if mine else "ninguna") +
            ("\n\nUsa /disponibles para ver qué puedes ver." if mine else ""))
        return
    idx = int(parts[1])
    if idx >= len(names):
        await q.answer("Lista desactualizada, vuelve a abrir /plataformas")
        return
    name = names[idx]
    mine = set(u["providers"])
    mine ^= {name}
    svc(ctx).db.update_user(cid, providers=list(mine))
    await q.answer(("Añadida: " if name in mine else "Quitada: ") + name)
    mine = sorted(mine)
    if len(parts) > 2:  # teclado de búsqueda
        kb = [[InlineKeyboardButton(("✅ " if b.text.removeprefix("✅ ") in mine else "")
                                    + b.text.removeprefix("✅ "), callback_data=b.callback_data)]
              for r in q.message.reply_markup.inline_keyboard for b in r]
        await q.edit_message_reply_markup(InlineKeyboardMarkup(kb))
    else:
        await q.edit_message_reply_markup(providers_keyboard(names, mine))


@guarded
async def cmd_disponibles(update: Update, ctx):
    cid = update.effective_chat.id
    items, msg = await run_sync(update, ctx)
    if items is None:
        return
    mine = svc(ctx).user(cid)["providers"]
    by = Service.available(items, mine)
    n_avail = len({it.key for lst in by.values() for it in lst})
    elsewhere = sum(1 for it in items if it.flatrate and not set(it.flatrate) & set(mine))
    lines = [f"🎬 <b>{n_avail}</b> de {len(items)} pelis de tu watchlist están en lo que pagas\n"]
    for p, lst in by.items():
        lines.append(f"<b>{esc(p)}</b> · {len(lst)}")
        lines += [film_line(it) for it in lst]
        lines.append("")
    free = [it for it in items if it.free]
    if free:
        lines.append(f"🆓 <b>Gratis ahora mismo</b> · {len(free)}")
        lines += [film_line(it, f" — {esc(', '.join(it.free))}") for it in free]
        lines.append("")
    if elsewhere:
        lines.append(f"Otras {elsewhere} están en plataformas que no pagas → /ranking")
    if not mine:
        lines.append("\nMarca lo que pagas con /plataformas.")
    await send_long(msg, cid, ctx.bot, "\n".join(lines))


@guarded
async def cmd_ranking(update: Update, ctx):
    cid = update.effective_chat.id
    mine = svc(ctx).user(cid)["providers"]
    items, msg = await run_sync(update, ctx)
    if items is None:
        return
    rank = Service.ranking(items)
    covered = sum(1 for it in items if it.flatrate)
    lines = [f"📊 <b>Plataformas por pelis de tu watchlist</b>",
             f"{covered} de {len(items)} están en alguna plataforma de suscripción.\n"]
    for i, (p, n) in enumerate(rank[:15], 1):
        lines.append(f"{i}. {'✅ ' if p in mine else ''}{esc(p)} — {n}")
    if mine:
        lines.append("\n<b>Lo que pagas</b> (pelis que solo tienes ahí):")
        excl = Service.exclusives(items, mine)
        for p in sorted(mine, key=lambda p: excl[p]):
            total = dict(rank).get(p, 0)
            note = " → podrías darla de baja sin perder nada" if excl[p] == 0 else ""
            lines.append(f"• {esc(p)}: {total} en total, {excl[p]} exclusivas{note}")
        best_missing = next(((p, n) for p, n in rank if p not in mine), None)
        if best_missing:
            p, n = best_missing
            extra = sum(1 for it in items if p in it.flatrate and not set(it.flatrate) & set(mine))
            lines.append(f"\n💡 Si añadieras <b>{esc(p)}</b> ganarías {extra} pelis nuevas.")
    await send_long(msg, cid, ctx.bot, "\n".join(lines))


@guarded
async def cmd_actualizar(update: Update, ctx):
    items, msg = await run_sync(update, ctx, force=True)
    if items is not None:
        await msg.edit_text(f"✅ Actualizado: {len(items)} pelis. Usa /disponibles.")


@guarded
async def cmd_avisos(update: Update, ctx):
    cid = update.effective_chat.id
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "off"):
        svc(ctx).db.update_user(cid, notify=int(arg == "on"))
    elif arg:
        hhmm = parse_time(arg)
        if not hhmm:
            await update.effective_message.reply_text(
                "No entiendo esa hora. Ejemplos: /avisos 21:30 · /avisos 9 · /avisos off")
            return
        svc(ctx).db.update_user(cid, notify=1, notify_time=hhmm)
    schedule_user(ctx.application, cid)
    u = svc(ctx).user(cid)
    estado = f"activados, a las {user_time(u)}" if u["notify"] else "desactivados"
    await update.effective_message.reply_text(
        f"🔔 Avisos diarios {estado}.\n\n"
        "Cambia la hora con /avisos 21:30, o actívalos y desactívalos con /avisos on|off")


@guarded
async def cmd_limpio(update: Update, ctx):
    cid = update.effective_chat.id
    arg = (ctx.args[0].lower() if ctx.args else "")
    if arg in ("on", "off"):
        svc(ctx).db.update_user(cid, clean=int(arg == "on"))
    on = svc(ctx).user(cid).get("clean", 1)
    await update.effective_message.reply_text(
        f"Modo limpio: {'activado' if on else 'desactivado'}. "
        + ("Al escribir algo nuevo borro lo anterior (los avisos diarios se quedan). "
           if on else "") + "Cambia con /limpio on|off")


@guarded
async def on_document(update: Update, ctx):
    doc = update.effective_message.document
    if not doc.file_name.lower().endswith((".zip", ".csv")):
        return
    msg = await update.effective_message.reply_text("⏳ Importando export de Letterboxd…")
    data = bytes(await (await doc.get_file()).download_as_bytearray())
    last = [0.0]

    async def progress(done, total, stage):
        if time.monotonic() - last[0] > 2.5 or done == total:
            last[0] = time.monotonic()
            try:
                await msg.edit_text(f"⏳ {stage}: {done}/{total}")
            except Exception:
                pass

    try:
        n = await svc(ctx).import_export(update.effective_chat.id, data, progress)
    except (ValueError, KeyError) as e:
        await msg.edit_text(f"⚠️ {e}")
        return
    await msg.edit_text(f"✅ Importadas {n} pelis. Usa /disponibles.\n"
                        "(Para volver a leerla de la web usa /usuario nombre.)")


# ---------------- buscar una peli ----------------
def where_to_watch(title: str, year: str, kind: str, d: dict, mine: list[str]) -> str:
    def fmt(names):
        names = sorted(names, key=lambda n: n not in mine)  # las tuyas primero
        return ", ".join(("✅ " if n in mine else "") + esc(n) for n in names)

    tipo = "📺" if kind == "tv" else "🎬"
    lines = [f"{tipo} <b>{esc(title)}</b>" + (f" ({year})" if year else "")]
    have = [n for n in d["flatrate"] if n in mine]
    if have:
        lines.append("\n🎉 <b>Puedes verla ya</b> en " + ", ".join(map(esc, have)))
    elif d["flatrate"]:
        lines.append("\nNo está en ninguna de tus plataformas.")
    elif not d["free"]:
        lines.append("\nNo está en ninguna plataforma de streaming en España.")
    if d["free"]:
        lines.append("\n🆓 <b>Está gratis</b> en " + ", ".join(map(esc, d["free"])))
    lines.append("")
    if d["flatrate"]:
        lines.append(f"<b>Suscripción:</b> {fmt(d['flatrate'])}")
    if d["rent"]:
        lines.append(f"<b>Alquiler:</b> {fmt(d['rent'])}")
    if d["buy"]:
        lines.append(f"<b>Compra:</b> {fmt(d['buy'])}")
    if d.get("link"):
        lines.append(f'\n<a href="{html.escape(d["link"])}">Ver en TMDB/JustWatch</a>')
    return "\n".join(lines)


async def show_title(ctx, chat_id: int, kind: str, tmdb_id: int, others: list[dict], edit=None):
    s = svc(ctx)
    u = s.user(chat_id)
    d = await s.details(kind, tmdb_id, u["region"])
    if not d:
        text = "No he podido cargar esa peli."
    else:
        for cat in ("flatrate", "rent", "buy"):  # las gratuitas se muestran todas
            d[cat] = keep(d[cat], u["providers"])
        text = where_to_watch(d["title"], d["year"], kind, d, u["providers"])
        if not u["providers"]:
            text += "\n\n(Marca lo que pagas con /plataformas para ver ✅ en las tuyas.)"
    kb = None
    if others:
        text += "\n\n¿No es esta? Prueba con:"
        kb = InlineKeyboardMarkup([[InlineKeyboardButton(
            ("📺 " if o["kind"] == "tv" else "") + o["title"][:40] + (f" ({o['year']})" if o["year"] else ""),
            callback_data=f"b:{o['kind']}:{o['id']}")] for o in others])
    opts = dict(parse_mode=ParseMode.HTML, disable_web_page_preview=True, reply_markup=kb)
    if edit:
        await edit.edit_text(text, **opts)
    else:
        await ctx.bot.send_message(chat_id, text, **opts)


async def do_search(update: Update, ctx, query: str):
    query = query.strip()
    if not query:
        await update.effective_message.reply_text("Uso: /buscar título (puedes añadir el año)")
        return
    msg = await update.effective_message.reply_text(f"🔎 Buscando «{query}»…")
    results = await svc(ctx).tmdb.search(query)
    if not results:
        await msg.edit_text(f"No encuentro nada con «{query}». Prueba con el título original.")
        return
    first, others = results[0], results[1:]
    await show_title(ctx, update.effective_chat.id, first["kind"], first["id"], others, edit=msg)


@guarded
async def cmd_buscar(update: Update, ctx):
    await do_search(update, ctx, " ".join(ctx.args))


@guarded
async def on_text(update: Update, ctx):
    await do_search(update, ctx, update.effective_message.text)


@guarded
async def on_search_button(update: Update, ctx):
    q = update.callback_query
    await q.answer()
    _, kind, tid = q.data.split(":")
    await show_title(ctx, update.effective_chat.id, kind, int(tid), [])


# ---------------- aviso diario ----------------
def parse_time(text: str) -> str | None:
    m = re.fullmatch(r"(\d{1,2})(?:[:.h](\d{2}))?h?", text.strip().lower())
    if not m:
        return None
    h, mi = int(m.group(1)), int(m.group(2) or 0)
    return f"{h:02d}:{mi:02d}" if h < 24 and mi < 60 else None


def user_time(u: dict) -> str:
    return u.get("notify_time") or CHECK_TIME


def schedule_user(app: Application, cid: int):
    """(Re)programa el aviso diario de un usuario a su hora."""
    name = f"avisos-{cid}"
    for job in app.job_queue.get_jobs_by_name(name):
        job.schedule_removal()
    u = app.bot_data["svc"].user(cid)
    if not u["notify"]:
        return
    h, m = map(int, user_time(u).split(":"))
    app.job_queue.run_daily(user_check, dt.time(h, m, tzinfo=TZ), chat_id=cid, name=name)


async def user_check(ctx: ContextTypes.DEFAULT_TYPE):
    s, cid = svc(ctx), ctx.job.chat_id
    if ALLOWED and cid not in ALLOWED:
        return
    u = s.user(cid)
    if not u["notify"] or not u["providers"] or (u["source"] == "lb" and not u["lb_user"]):
        return
    try:
        items = await s.sync(cid)
        arrivals, departures = s.changes(cid, items)
    except Exception:
        log.exception("Fallo en el aviso diario de %s", cid)
        return
    if not arrivals and not departures:
        return
    paid = [(it, p) for it, p in arrivals if not p.endswith(FREE)]
    free = [(it, p.removesuffix(FREE)) for it, p in arrivals if p.endswith(FREE)]
    lines = ["🔔 <b>Novedades en tu watchlist</b>\n"]
    if paid:
        lines.append("➕ <b>Llegan a tus plataformas</b>")
        lines += [film_line(it, f" — {esc(p)}") for it, p in paid]
        lines.append("")
    if free:
        lines.append("🆓 <b>Ahora están gratis</b>")
        lines += [film_line(it, f" — gratis en {esc(p)}") for it, p in free]
        lines.append("")
    if departures:
        lines.append("➖ <b>Se van</b>")
        lines += [film_line(it, f" — {esc(p)}") for it, p in departures]
    await send_long(None, cid, ctx.bot, "\n".join(lines))


async def post_init(app: Application):
    client = httpx.AsyncClient(timeout=25, follow_redirects=True)
    app.bot_data["http"] = client
    app.bot_data["svc"] = Service(DB(DB_PATH), Letterboxd(client),
                                  TMDB(client, TMDB_KEY, LANGUAGE), REGION,
                                  rtve=RTVEChecker(client))
    await app.bot.set_my_commands([
        ("disponibles", "Qué puedo ver con lo que pago"),
        ("ranking", "Qué plataforma cubre más"),
        ("buscar", "Dónde ver una peli o serie"),
        ("plataformas", "Elegir plataformas que pago"),
        ("usuario", "Usuario de Letterboxd"),
        ("actualizar", "Recargar todo"),
        ("avisos", "Hora del aviso diario, on/off"),
        ("limpio", "Modo limpio on/off"),
        ("ayuda", "Ayuda"),
    ])
    for cid in app.bot_data["svc"].db.all_users():
        schedule_user(app, cid)
    log.info("Bot listo. Región %s, aviso diario por defecto a las %s", REGION, CHECK_TIME)


async def post_shutdown(app: Application):
    await app.bot_data["http"].aclose()


def main():
    app = (ApplicationBuilder().bot(TrackingBot(token=TOKEN))
           .post_init(post_init).post_shutdown(post_shutdown).build())
    app.add_handler(CommandHandler(["start", "ayuda", "help"], cmd_start))
    app.add_handler(CommandHandler("usuario", cmd_usuario))
    app.add_handler(CommandHandler("plataformas", cmd_plataformas))
    app.add_handler(CommandHandler("plataforma", cmd_plataforma))
    app.add_handler(CommandHandler("disponibles", cmd_disponibles))
    app.add_handler(CommandHandler("ranking", cmd_ranking))
    app.add_handler(CommandHandler("actualizar", cmd_actualizar))
    app.add_handler(CommandHandler("avisos", cmd_avisos))
    app.add_handler(CommandHandler("limpio", cmd_limpio))
    app.add_handler(CommandHandler("buscar", cmd_buscar))
    app.add_handler(CallbackQueryHandler(on_provider_button, pattern=r"^p:"))
    app.add_handler(CallbackQueryHandler(on_search_button, pattern=r"^b:"))
    app.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    app.add_handler(MessageHandler(filters.Document.ALL, on_document))
    app.run_polling(allowed_updates=Update.ALL_TYPES)


if __name__ == "__main__":
    main()
