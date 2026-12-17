# Watchlist × plataformas (bot de Telegram)

Cruza tu watchlist de Letterboxd con las plataformas de streaming que pagas y te avisa
cuando una peli llega o se va de ellas. Los datos de disponibilidad vienen de TMDB,
que a su vez los obtiene de JustWatch.

## Puesta en marcha

1. **Bot de Telegram**: habla con @BotFather → `/newbot` → copia el token.
2. **API de TMDB** (gratis): crea una cuenta en themoviedb.org → Ajustes → API →
   copia la *API Key* o el *API Read Access Token*.
3. En el servidor:
   ```bash
   cp .env.example .env     # rellena TELEGRAM_TOKEN y TMDB_API_KEY
   docker compose up -d --build
   docker compose logs -f
   ```
4. Escribe `/start` al bot. Para que solo lo uses tú, pon tu chat id en `ALLOWED_CHAT_IDS`
   (si está configurado y escribes desde otro chat, el bot te dice el id) y reinicia.

Sin Docker: `pip install -r requirements.txt` y `python bot.py` con las variables de `.env`
exportadas.

## Uso

| Comando | Qué hace |
|---|---|
| `/usuario nombre` | Tu usuario de Letterboxd (la watchlist tiene que ser pública) |
| `/plataformas` | Botones para marcar lo que pagas |
| `/plataforma texto` | Buscar una plataforma que no salga entre las 30 más populares |
| `/disponibles` | Pelis de tu watchlist que puedes ver ya con lo que pagas, agrupadas por plataforma, y aparte las que están gratis |
| `/ranking` | Qué plataformas cubren más de tu watchlist, cuántas exclusivas tiene cada una de las tuyas y qué ganarías añadiendo otra |
| `/buscar título` | Dónde ver cualquier peli o serie: suscripción, gratis, alquiler y compra, con ✅ en las tuyas. También vale escribir el título sin comando, y puedes añadir el año (`Aftersun 2022`) |
| `/actualizar` | Recarga todo, sin usar la caché |
| `/avisos 21:30` / `/avisos on\|off` | Aviso diario con lo que llega o se va de tus plataformas, a la hora que elijas (por defecto `CHECK_TIME`) |
| `/limpio on\|off` | Modo limpio (activado por defecto): al escribir algo nuevo se borra la conversación anterior. Los avisos diarios no se borran |

Si tu watchlist es privada o Letterboxd bloquea la lectura, mándale al bot el export
(Letterboxd → Ajustes → Datos → Exportar): vale el `.zip` entero o solo `watchlist.csv`.

## Notas

- Solo se muestran las plataformas conocidas en España (Netflix, Prime Video, Disney+, Max,
  Movistar Plus+, Filmin, MUBI, SkyShowtime, Apple TV+, Atresplayer, RTVE Play, Pluto TV…).
  Las minoritarias (Acontra+, Tivify…) y los canales de Amazon se ocultan, salvo cuando una peli
  está **gratis**: las gratuitas se muestran siempre, sean conocidas o no. Una que marques tú
  con `/plataforma` se te muestra siempre. Para añadir más a la lista de todos:
  `EXTRA_PROVIDERS=Tivify,Acontra Plus` en el `.env`. La lista está en `providers.py`.

- Solo cuenta lo incluido en la suscripción (*flatrate*). Alquiler y compra no cuentan.
  Las plataformas gratuitas o con anuncios (RTVE Play, Pluto TV…) no cuentan como suscripción:
  salen aparte ("Gratis ahora mismo", "Está gratis en…") y el aviso diario te dice cuándo una
  peli de tu watchlist pasa a estar gratis.
- Las variantes con anuncios ("Netflix Standard with Ads") se agrupan con la plataforma principal.
  Los canales de Amazon (p. ej. "MUBI Amazon Channel") se tratan como plataformas distintas.
- La primera carga de una watchlist grande tarda unos minutos, porque hay que abrir cada ficha en
  Letterboxd para sacar su ID de TMDB. Después queda en caché (`data/bot.db`).
- **RTVE Play**: JustWatch a veces confunde la peli con la presentación de *Historia de nuestro
  cine* u otro programa con el mismo título. Antes de decir que una peli está gratis en RTVE, el
  bot busca el enlace en JustWatch y consulta el vídeo en la API de RTVE: solo cuenta si es
  "Completo" y dura al menos el 80 % de la peli según TMDB. Si no se puede comprobar, no se muestra.
- TMDB no da fechas de salida, así que "se van" se detecta el día después de que ocurra.
- El primer aviso diario solo guarda una foto del estado actual; los cambios se notifican a partir del segundo.
