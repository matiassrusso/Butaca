import hmac
import logging
import os
import random
import secrets
import sqlite3
import threading
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from itertools import zip_longest

from fastapi import BackgroundTasks, Depends, FastAPI, File, Form, HTTPException, Header, Request, UploadFile
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from . import (
    auth,
    catalog,
    db,
    embeddings,
    errors,
    google_auth,
    letterboxd_scrape,
    letterboxd_zip,
    llm_client,
    mailer,
    onboarding_titles,
    taste_profile,
    tmdb_client,
    vibes_clustering,
    wrapped,
)
from .models import (
    AllowTogetherRequest,
    AuthResponse,
    CatalogStatsResponse,
    ChatRequest,
    ChatResponse,
    DeleteAccountRequest,
    EmailVerificationConfirmRequest,
    FeedbackRequest,
    GoogleAuthRequest,
    ManualRecommendRequest,
    MovieDetails,
    OnboardingTitle,
    OnboardingTitlesResponse,
    PairwiseChoiceRequest,
    PairwiseMatchResponse,
    PasswordResetConfirmRequest,
    PasswordResetRequest,
    PickOption,
    PickOptionsResponse,
    ProfileRecommendRequest,
    RatedItem,
    LetterboxdUsernameRequest,
    RateTitleRequest,
    RecommendationHistoryResponse,
    PasswordResetStartResponse,
    Recommendation,
    RegisterResponse,
    RecommendResponse,
    RegisterRequest,
    SiteFeedbackRequest,
    TasteProfileResponse,
    TriviaQuestion,
    UserCredentials,
    VibeMapCluster,
    VibeMapPoint,
    VibeMapResponse,
    WatchedHistoryResponse,
    WatchlistAddRequest,
    WrappedResponse,
)
from .recommender import (
    GENRE_OPTIONS,
    MIN_MATCH_SCORE,
    PICK_OPTION_LABELS_EN,
    PICK_OPTIONS,
    recommend,
)

MAX_ZIP_SIZE = 20 * 1024 * 1024  # 20MB — real Letterboxd exports run in the tens of KB
VALID_MODES = {"profile", "recent", "genres", "watchlist"}
VALID_KIND_FILTERS = {"movie", "series", "both"}
RECENT_WINDOW = 10  # how many of the user's most-recently-watched titles count as "lo último que vi"
# picker "a tu elección": cada opción elegida es un request aparte a TMDb
# (tmdb_client.fetch_candidates_for_options) — sin tope, elegir 25 opciones
# dispara 50 requests en un solo /recommend.
MAX_SELECTED_OPTIONS = 5
MIN_MANUAL_RATINGS = 10  # onboarding without Letterboxd needs at least this many rated seed titles
DEFAULT_RECOMMEND_DAILY_LIMIT = 20  # per user; protects TMDb/NIM quotas. 0 = off.
# Contador propio, separado del de recomendaciones: una charla es la forma más
# fácil de fundir la cuota de NVIDIA (compartida con /recommend, /weekly y el
# labeling de clusters), y un mensaje cuesta bastante menos que una tanda de
# picks, así que el número no puede ser el mismo. Conservador a propósito.
DEFAULT_CHAT_DAILY_LIMIT = 30  # per user; 0 = off.
LLM_DAILY_LIMIT = 40  # per user, fuera de /chat (que tiene su propio contador)
GUESTS_PER_IP_DAILY_LIMIT = 30  # alto a propósito: una facultad entera sale por una sola IP
MAX_BODY_SIZE = 25 * 1024 * 1024  # el zip de 20MB más el resto del form
ONBOARDING_EXTRA_CAP = 60  # títulos ya puntuados que se suman a la grilla semilla
DEFAULT_SITE_FEEDBACK_DAILY_LIMIT = 5  # per user or IP; 0 = off.
WATCHLIST_MATCH_CAP = 60  # how many watchlist titles to resolve against TMDb per request
MOVEMENT_MEMBER_CAP = 40  # títulos por movimiento elegido que se resuelven contra TMDb
MIN_MOVEMENT_SIZE = 6  # un movimiento con menos títulos que una tanda de picks no se ofrece
SWIPE_BATCH_SIZE = 20  # cuántos títulos sin puntuar se ofrecen por tanda en la sección de swipe
SWIPE_CLUSTER_OVERSAMPLE = 3  # margen para sobrevivir el filtro de "ya puntuado" (usado por trivia)
SWIPE_POPULAR_MAX_PAGES = 40  # páginas a escanear desde el cursor por llamada antes de rendirse
TRIVIA_OPTION_COUNT = 4  # una correcta + 3 distractores
TRIVIA_ATTEMPTS = 4  # cuántos pools random se prueban antes de rendirse (ver _build_trivia_question)
_VIBE_RECOMPUTE_LOCK = threading.Lock()

# ponytail: uvicorn only wires handlers for its own "uvicorn.*" loggers, not
# root — without this, logger.warning() calls below fall back to Python's
# bare "handler of last resort" (WARNING+ only, no timestamp/level/module),
# so nothing below WARNING ever reaches Render's log viewer at all.
logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
logger = logging.getLogger(__name__)
# ponytail: recommend() only reads taste signal from review text and
# explicit Letterboxd Tags — titles with neither (any username-scraped
# import, or a zip rating with no review) contribute nothing, so the "why"
# collapses to the same generic fallback for everyone. Filling in each loved
# title's real TMDb genre closes that gap; capped since this runs
# synchronously in the request path (raise if latency allows more).
TASTE_TAG_LOOKUP_CAP = 30


def _debug_mode() -> bool:
    return os.environ.get("BUTACA_DEBUG", "").strip().lower() in {"1", "true", "yes"}


def _recommend_daily_limit() -> int:
    raw = os.environ.get("BUTACA_RECOMMEND_DAILY_LIMIT", "").strip()
    if not raw:
        return DEFAULT_RECOMMEND_DAILY_LIMIT
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_RECOMMEND_DAILY_LIMIT


def _refine_enabled(value: str) -> bool:
    # default on: only an explicit falsy value turns the LLM refine off (the
    # frontend passes "0" for the fast first render, then calls the refine
    # endpoint separately).
    return value.strip().lower() not in {"0", "false", "no"}


def _rebuild_ratings(user_id: int) -> list[RatedItem]:
    return [
        RatedItem(
            title=item["title"],
            rating=item["rating"],
            review=item.get("review", ""),
            watched_date=item.get("watched_date", ""),
            source=item.get("source", "import"),
            tmdb_id=item.get("tmdb_id"),
            kind=item.get("kind", "movie"),
            year=item.get("year"),
        )
        for item in db.get_watched_items(user_id)
    ]


def _chat_daily_limit() -> int:
    raw = os.environ.get("BUTACA_CHAT_DAILY_LIMIT", "").strip()
    if not raw:
        return DEFAULT_CHAT_DAILY_LIMIT
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_CHAT_DAILY_LIMIT


# ponytail: contador en memoria, no una tabla — el de recomendaciones cuenta
# filas que ya existían (sessions), y el chat no persiste nada, así que una
# tabla nueva existiría SOLO para contar. El techo conocido: se resetea al
# reiniciar el proceso y no se comparte entre workers (Render free corre uno
# solo). Si algún día hay más de un worker, esto pasa a una tabla o a Redis.
_CHAT_USAGE: dict[int, tuple[str, int]] = {}
_CHAT_USAGE_LOCK = threading.Lock()
_SITE_FEEDBACK_USAGE: dict[str, tuple[str, int]] = {}
_SITE_FEEDBACK_USAGE_LOCK = threading.Lock()
_DAILY_USAGE: dict[str, tuple[str, int]] = {}
_DAILY_USAGE_LOCK = threading.Lock()


def _spend_daily(key: str, limit: int) -> bool:
    """Gasta uno del cupo diario de `key`; False si ya no queda. En memoria, con
    el mismo techo conocido que _CHAT_USAGE."""
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _DAILY_USAGE_LOCK:
        if len(_DAILY_USAGE) > 10_000:  # no crecer sin techo con keys por IP
            for old in [k for k, (day, _) in _DAILY_USAGE.items() if day != today]:
                del _DAILY_USAGE[old]
        day, count = _DAILY_USAGE.get(key, (today, 0))
        if day != today:
            count = 0
        if count >= limit:
            return False
        _DAILY_USAGE[key] = (today, count + 1)
        return True


def _llm_allowed(user_id: int) -> bool:
    """Cupo por persona para los caminos con LLM que no cuentan como sesión de
    /recommend (veredicto del buscador, refine, juntos). Groq da ~300 llamadas
    por día para todo el sitio y un solo invitado podía gastarlas todas. Al
    agotarse se sigue con el texto del motor, no con un error."""
    return _spend_daily(f"llm:{user_id}", LLM_DAILY_LIMIT)


def _client_ip(request: Request) -> str:
    # Render está detrás de Cloudflare: request.client es siempre el proxy, así
    # que todos los visitantes compartían el mismo cupo. CF-Connecting-IP lo
    # escribe el borde y Cloudflare rechaza al cliente que intente mandarlo;
    # X-Forwarded-For no sirve, el primer valor lo elige quien hace el request.
    return request.headers.get("cf-connecting-ip") or (
        request.client.host if request.client else "unknown"
    )


def _enforce_chat_rate_limit(user_id: int, lang: str = "es") -> None:
    limit = _chat_daily_limit()
    if limit <= 0:
        return
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _CHAT_USAGE_LOCK:
        day, count = _CHAT_USAGE.get(user_id, (today, 0))
        if day != today:
            count = 0
        if count >= limit:
            raise HTTPException(status_code=429, detail=errors.msg("chat_rate_limited", lang))
        _CHAT_USAGE[user_id] = (today, count + 1)


def _refund_chat_message(user_id: int) -> None:
    # si el modelo no contestó, ese mensaje no se cobra
    with _CHAT_USAGE_LOCK:
        if user_id in _CHAT_USAGE:
            day, count = _CHAT_USAGE[user_id]
            _CHAT_USAGE[user_id] = (day, max(0, count - 1))


def _site_feedback_daily_limit() -> int:
    raw = os.environ.get("BUTACA_SITE_FEEDBACK_DAILY_LIMIT", "").strip()
    if not raw:
        return DEFAULT_SITE_FEEDBACK_DAILY_LIMIT
    try:
        return int(raw)
    except ValueError:
        return DEFAULT_SITE_FEEDBACK_DAILY_LIMIT


def _enforce_site_feedback_rate_limit(
    request: Request, user_id: int | None, lang: str = "es"
) -> None:
    limit = _site_feedback_daily_limit()
    if limit <= 0:
        return
    key = f"user:{user_id}" if user_id is not None else f"ip:{_client_ip(request)}"
    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    with _SITE_FEEDBACK_USAGE_LOCK:
        day, count = _SITE_FEEDBACK_USAGE.get(key, (today, 0))
        if day != today:
            count = 0
        if count >= limit:
            raise HTTPException(status_code=429, detail=errors.msg("site_feedback_limited", lang))
        _SITE_FEEDBACK_USAGE[key] = (today, count + 1)


def _enforce_recommend_rate_limit(user_id: int, lang: str = "es") -> None:
    limit = _recommend_daily_limit()
    if limit <= 0:
        return
    today_start = datetime.now(timezone.utc).strftime("%Y-%m-%d 00:00:00")
    if db.count_sessions_since(user_id, today_start) >= limit:
        raise HTTPException(
            status_code=429,
            detail=errors.msg("rate_limited", lang),
        )


_DEFAULT_ALLOWED_ORIGINS = [
    "https://butaca.xyz",
    "https://www.butaca.xyz",
    "https://pelipick.vercel.app",
    "http://localhost:4173",
    "http://127.0.0.1:4173",
]
_ALLOWED_ORIGINS = [
    origin.strip()
    for origin in os.environ.get("BUTACA_ALLOWED_ORIGINS", "").split(",")
    if origin.strip()
] or _DEFAULT_ALLOWED_ORIGINS

app = FastAPI(title="Butaca API")


@app.middleware("http")
async def guard_requests(request: Request, call_next):
    """Va declarado ANTES que CORS, así queda adentro: lo que responda desde acá
    sale con los Access-Control-*. Un exception_handler(Exception) no sirve para
    eso (Starlette lo corre por fuera de todo middleware), y el browser mostraba
    "Failed to fetch" en vez del 500."""
    lang = errors.request_lang(request.headers.get("accept-language"))
    length = request.headers.get("content-length", "")
    # antes de leerlo: el body se levantaba entero a memoria antes del 401
    if length.isdigit() and int(length) > MAX_BODY_SIZE:
        return JSONResponse(status_code=413, content={"detail": errors.msg("body_too_big", lang)})
    try:
        return await call_next(request)
    except Exception:
        logger.exception("Unhandled exception on %s %s", request.method, request.url.path)
        return JSONResponse(status_code=500, content={"detail": errors.msg("server_error", lang)})


app.add_middleware(
    CORSMiddleware,
    allow_origins=_ALLOWED_ORIGINS,
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)


@app.middleware("http")
async def security_headers(request: Request, call_next):
    # add_middleware inserta en el índice 0, así que este (agregado después)
    # queda por FUERA de CORS: los preflight también salen con estos headers
    # y los Access-Control-* los sigue poniendo CORSMiddleware adentro.
    response = await call_next(request)
    response.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    response.headers.setdefault("X-Content-Type-Options", "nosniff")
    response.headers.setdefault("Referrer-Policy", "no-referrer")  # API JSON, no navega
    return response


@app.api_route("/health", methods=["GET", "HEAD"])
def health() -> dict[str, str]:
    # HEAD too: uptime monitors (UptimeRobot et al.) probe with HEAD by
    # default, and GET-only would 405 every check — a false "down" alert on
    # a backend that's actually fine.
    return {"status": "ok"}


@app.get("/recommend/options", response_model=PickOptionsResponse)
def recommend_options(lang: str = Depends(errors.request_lang)) -> PickOptionsResponse:
    """Opciones del picker "a tu elección" (modo genres) — reemplaza el
    array `genreOptions` que el frontend tenía hardcodeado y duplicado a
    mano (a 7 opciones tolerable, a 25+ garantiza que se desincronice).
    Sin auth, como /catalog/stats: es metadata pública del picker, no datos
    de usuario."""
    options = [
        PickOption(
            key=o["key"],
            label=PICK_OPTION_LABELS_EN.get(o["key"], o["label"]) if lang == "en" else o["label"],
            group=o["group"],
        )
        for o in PICK_OPTIONS
    ]
    # un movimiento con menos títulos que una tanda de picks no se puede
    # ofrecer: por más que se amplíe el pool, el cluster ES el catálogo (en la
    # muestra real quedaron 10 de 52 clusters con 1 a 5 miembros).
    movements = db.get_vibe_clusters(level=2, min_size=MIN_MOVEMENT_SIZE)
    # el LLM etiqueta cada cluster por separado, así que dos pueden terminar
    # con el mismo nombre (pasó en la muestra real: "Animales con emociones"
    # y "animales con emociones"). El picker los muestra en mayúsculas: dos
    # chips idénticos que el usuario no puede distinguir. Se ofrece el más
    # grande de cada nombre; el tag del otro sigue siendo válido si llega.
    by_label: dict[str, dict] = {}
    for row in sorted(movements, key=lambda r: -r["size"]):
        by_label.setdefault(row["label"].strip().casefold(), row)
    options.extend(
        PickOption(key=f"vibe-l2:{row['cluster_id']}", label=row["label"], group="movimientos")
        for row in sorted(by_label.values(), key=lambda r: r["cluster_id"])
    )
    return PickOptionsResponse(options=options)


# La proyección solo cambia cuando corre /admin/vibes/recompute (o el backfill
# de títulos), o sea casi nunca: se calcula una vez por proceso y se guarda.
# Recalcular 1023 vectores de 2048 dimensiones en cada visita es tirar CPU al
# pedo, y más en el free tier de Render.
_VIBE_MAP_CACHE: dict | None = None
_VIBE_MAP_CACHE_LOCK = threading.Lock()


def _invalidate_vibe_map_cache() -> None:
    global _VIBE_MAP_CACHE
    with _VIBE_MAP_CACHE_LOCK:
        _VIBE_MAP_CACHE = None


def _build_vibe_map() -> dict:
    # sin título no hay nada que mostrar al pasar el mouse: son filas viejas,
    # de antes de que title_clusters guardara el nombre (ver
    # /admin/vibes/backfill-titles). Se saltean en vez de dibujar puntos mudos.
    rows = [row for row in db.get_vibe_map_rows() if row["title"]]
    if not rows:
        return {"points": [], "groups": [], "movements": []}

    points = [
        {
            "tmdb_id": row["tmdb_id"],
            "kind": row["kind"],
            "title": row["title"],
            "year": row["year"],
            "poster_path": row["poster_path"],
            "x": row["x"],
            "y": row["y"],
            "group_id": row["l1_cluster_id"],
            "movement_id": row["l2_cluster_id"],
        }
        for row in rows
    ]

    labels = {(row["level"], row["cluster_id"]): row["label"] for row in db.get_vibe_clusters()}

    def _clusters(level: int, key: str) -> list[dict]:
        # el tamaño sale de los puntos que de verdad se dibujan, no de
        # cluster_labels.size: si alguna fila quedó sin título, la leyenda
        # prometería más puntos de los que hay en pantalla.
        sizes = Counter(point[key] for point in points)
        return [
            {"id": cluster_id, "label": labels.get((level, cluster_id), "?"), "size": size}
            for cluster_id, size in sizes.most_common()
        ]

    return {
        "points": points,
        "groups": _clusters(1, "group_id"),
        "movements": _clusters(2, "movement_id"),
    }


@app.get("/vibes/map", response_model=VibeMapResponse)
def vibes_map(user: sqlite3.Row | None = Depends(auth.get_optional_user)) -> VibeMapResponse:
    """El universo clusterizado de la Fase 4, proyectado a 2D para poder
    mirarlo: cada punto es un título y cada isla un movimiento que encontró
    Leiden. Público como /weekly — sin sesión se ve el mapa entero; con
    sesión, además, se marcan los títulos que esa persona ya puntuó o vio.

    Degrada a vacío si en este ambiente todavía no corrió el clustering (base
    nueva): un mapa sin puntos es una pantalla honesta, un 500 no."""
    global _VIBE_MAP_CACHE
    with _VIBE_MAP_CACHE_LOCK:
        if _VIBE_MAP_CACHE is None:
            _VIBE_MAP_CACHE = _build_vibe_map()
        cached = _VIBE_MAP_CACHE

    watched: set[str] = set()
    if user is not None:
        watched = {item["title"].strip().lower() for item in db.get_watched_items(user["id"])}

    return VibeMapResponse(
        points=[
            VibeMapPoint(**point, rated=point["title"].strip().lower() in watched)
            for point in cached["points"]
        ],
        groups=[VibeMapCluster(**row) for row in cached["groups"]],
        movements=[VibeMapCluster(**row) for row in cached["movements"]],
    )


@app.get("/catalog/stats", response_model=CatalogStatsResponse)
def catalog_stats(lang: str = Depends(errors.request_lang)) -> CatalogStatsResponse:
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))
    try:
        stats = tmdb_client.fetch_catalog_stats()
    except tmdb_client.TmdbError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return CatalogStatsResponse(**stats)


def _adjust_match_scores(heuristic: RecommendResponse) -> RecommendResponse:
    """El vocabulario de tags que usa recommend() para puntuar es chico
    (genero + KEYWORD_TAG_MAP, una allowlist angosta) y para un perfil de
    gusto activo/diverso satura rápido: varios candidatos terminan con el
    mismo match_score exacto (reportado por Matías, 2026-07-31 — 4 de 5
    semanales en 81%; confirmado contra logs de producción que
    KEYWORD_TAG_MAP no matcheaba nada para esos 4 títulos puntuales, así
    que el enrichment de la ronda anterior no alcanzaba a diferenciarlos).
    vote_average de TMDb es dato real que sí varía por título — se usa acá
    como desempate suave, SOLO en /weekly (recommend() no se toca, lo usa
    también /recommend) y solo cuando ya hay evidencia real: nunca sobre
    el piso de 50, que es "sin evidencia" a propósito (ver
    frontend/src/lib/match.ts, isUnknownMatch)."""
    nudged = []
    for rec in heuristic.recommendations:
        if rec.match_score != 50 and rec.vote_average is not None:
            nudge = round((rec.vote_average - 7.0) * 3)
            score = max(1, min(99, rec.match_score + nudge))
            if score == 50:
                # 50 es el código de "sin evidencia": caer justo ahí mostraba
                # "Match desconocido" en un título que sí la tiene
                score = 51 if rec.match_score > 50 else 49
            rec = rec.model_copy(update={"match_score": score})
        nudged.append(rec)
    return heuristic.model_copy(update={"recommendations": nudged})


_WEEKLY_LOCK = threading.Lock()
_weekly_ready = ""  # semana ya leída de la base (o guardada) por este proceso


def _weekly_titles() -> list[dict]:
    global _weekly_ready
    week = tmdb_client.iso_week_key()
    if _weekly_ready == week:
        return tmdb_client.fetch_weekly_trending()
    with _WEEKLY_LOCK:
        stored = db.get_weekly_picks(week)
        if stored:
            tmdb_client.seed_weekly_trending(week, stored)
        picks = tmdb_client.fetch_weekly_trending()
        if picks and not stored:
            db.save_weekly_picks(week, picks)
        if picks:
            _weekly_ready = week
        return picks


@app.get("/weekly", response_model=RecommendResponse)
def weekly_picks(
    user: sqlite3.Row | None = Depends(auth.get_optional_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    """Pedido de Matías (2026-07-30): 5 recomendaciones semanales, iguales
    para todos — 3 de TMDb /trending/movie/week real + 2 de variedad de
    épocas (tmdb_client.WEEKLY_CLASSIC_SLOTS, pedido 2026-07-31: antes las
    5 daban siempre estrenos del año actual), sin curación editorial a
    mano en ningún lado. Público: sin sesión (o sin historial) se devuelven sin
    personalizar, con match_score neutro y why genérico — recommend() ya
    degrada así solo con ratings=[]. Con sesión y algo de historial, se
    puntúan contra el perfil real; si el LLM está configurado, además
    predice explícitamente si le va a gustar o no a esa persona en
    particular (llm_client.predict_fit, prompt de predicción, no de
    recomendación). exclude_seen=False a propósito: el catálogo acá es fijo
    (las mismas 5 para todos), así que ya haber puntuado/marcado vista
    alguna de esas 5 no puede hacerla desaparecer — solo afecta el
    match_score/why, nunca cuáles 5 se muestran."""
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))
    try:
        trending = _weekly_titles()
    except tmdb_client.TmdbError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if not trending:
        raise HTTPException(status_code=502, detail=errors.msg("weekly_empty", lang))

    ratings = _rebuild_ratings(user["id"]) if user else []
    profile = db.get_taste_profile(user["id"]) if user else None

    # sin esto, match_score queda ciego a cualquier título amado sin reseña
    # (likes, favoritos, botones del modo manual) — se le escapaba a /weekly
    # porque /recommend lo hace en _finish_recommend pero acá nunca se
    # llamó (bug reportado por Matías, 2026-07-31: 50% match para Spider-Man
    # pese a que el "why" del LLM sí sabía que lo había amado).
    _enrich_loved_ratings_with_genre_tags(ratings)

    # min_score=0: acá el catálogo es un set fijo (las mismas 5 de la semana),
    # no un pool para elegir — el piso de recommender.MIN_MATCH_SCORE es para
    # /recommend, donde SÍ hay de dónde elegir. Un match débil en /weekly se
    # muestra igual, con su score bajo/S/D.
    heuristic = recommend(
        ratings, mood="", catalog=trending, also_seen=frozenset(), profile=profile,
        exclude_seen=False, min_score=0, lang=lang,
    )
    if not (profile or {}).get("genre_affinity"):  # el motor ya usa el voto de TMDb
        heuristic = _adjust_match_scores(heuristic)

    if user and ratings and llm_client.is_configured():
        # veredicto async (2026-08-03): predict_fit síncrono medía ~7s reales
        # (llamada a NVIDIA) bloqueando toda la respuesta -- la home se veía
        # "vacía y de la nada aparece" (reporte de Matías). peek_verdict
        # devuelve YA lo cacheado sin llamar al LLM; si no hay nada todavía,
        # se dispara en background (kickoff_verdict, con dedup propio) y se
        # devuelve el heurístico al toque -- el frontend hace polling hasta
        # que `refined` da True.
        cached = llm_client.peek_verdict(user["id"], ratings, heuristic, lang)
        if cached is not None:
            cached.refined = True
            return cached
        llm_client.kickoff_verdict(user["id"], ratings, heuristic, lang)

    return heuristic


@app.get("/titles/search", response_model=OnboardingTitlesResponse)
def titles_search(
    q: str, user: sqlite3.Row = Depends(auth.get_current_user)
) -> OnboardingTitlesResponse:
    """Buscador de la navbar (pedido de Matías, 2026-07-31): cualquier peli o
    serie, no solo las de la lista semilla del onboarding — de ahí
    search_any_titles (/search/multi) y no search_titles (movies-only).
    Degrada a lista vacía ante cualquier problema de TMDb: un buscador que
    devuelve nada es molesto, uno que tira 502 rompe la navbar entera."""
    if len(q.strip()) < 2 or not tmdb_client.is_configured():
        return OnboardingTitlesResponse(titles=[])
    try:
        results = tmdb_client.search_any_titles(q)
    except tmdb_client.TmdbError:
        return OnboardingTitlesResponse(titles=[])
    return OnboardingTitlesResponse(titles=[OnboardingTitle(**r) for r in results])


@app.get("/titles/{tmdb_id}/verdict", response_model=Recommendation)
def title_verdict(
    tmdb_id: int,
    kind: str = "movie",
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> Recommendation:
    """El veredicto de Butaca sobre UN título que el usuario buscó: cuánto le
    va a gustar (match_score) y qué opina el agente (why).

    Deliberadamente la misma tubería que /weekly, paso por paso — enriquecer
    el título, enriquecer el historial, puntuar, ajustar score, veredicto del
    LLM — para que el número y el tono sean IGUALES a los de la home y
    /recommend. Ese es el pedido de Matías (2026-07-31): "que siempre sea lo
    mismo no importa dónde estés"."""
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))
    if kind not in ("movie", "series"):
        raise HTTPException(status_code=400, detail=errors.msg("invalid_kind", lang))

    try:
        item = tmdb_client.fetch_title_by_id(tmdb_id, kind=kind)
    except tmdb_client.TmdbError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    if item is None:
        raise HTTPException(status_code=404, detail=errors.msg("title_not_found", lang))

    tmdb_client.enrich_with_keyword_tags(item, kind)

    ratings = _rebuild_ratings(user["id"])
    profile = db.get_taste_profile(user["id"])
    _enrich_loved_ratings_with_genre_tags(ratings)

    # min_score=0: acá se opina sobre EL título que el usuario buscó, no se
    # elige de un pool — el veredicto tiene que salir aunque sea un mal match.
    heuristic = recommend(
        ratings, mood="", catalog=[item], also_seen=frozenset(), profile=profile,
        exclude_seen=False, min_score=0, lang=lang,
    )
    if not heuristic.recommendations:
        raise HTTPException(status_code=502, detail=errors.msg("title_unanalyzable", lang))
    if not (profile or {}).get("genre_affinity"):  # el motor ya usa el voto de TMDb
        heuristic = _adjust_match_scores(heuristic)

    if ratings and llm_client.is_configured() and _llm_allowed(user["id"]):
        try:
            heuristic = llm_client.predict_fit(user["id"], ratings, heuristic, lang)
        except llm_client.LlmError as exc:
            logger.warning("Title verdict LLM failed, falling back to heuristic: %s", exc)

    return heuristic.recommendations[0]


def _require_admin_token(x_admin_token: str | None) -> None:
    # gated by a shared secret in BUTACA_ADMIN_TOKEN. When that env isn't
    # set (any environment that hasn't opted in) the endpoint 404s as if it
    # didn't exist, so it's never reachable in prod without deliberate setup.
    expected = os.environ.get("BUTACA_ADMIN_TOKEN", "").strip()
    if not expected:
        raise HTTPException(status_code=404, detail="No encontrado.")
    if not x_admin_token or not hmac.compare_digest(
        x_admin_token.encode("utf-8"), expected.encode("utf-8")
    ):
        raise HTTPException(status_code=403, detail="Token de administrador inválido.")


@app.get("/admin/stats")
def admin_stats(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    return db.get_admin_stats()


@app.get("/admin/site-feedback")
def admin_site_feedback(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    return {"entries": db.get_site_feedback()}


# corrido en un thread aparte (ver recompute_vibes): una corrida pesada de
# verdad (semilla nueva, cache frío) puede tardar 10+ min, y Render corta el
# request bastante antes de eso — devolver 200 al toque y dejar que el job
# siga en background saca ese riesgo del todo. _VIBE_RECOMPUTE_LOCK sigue
# siendo la única fuente de verdad sobre si hay una corrida en curso; este
# dict es solo para que /admin/vibes/recompute/status tenga algo que mostrar.
_VIBE_RECOMPUTE_STATE: dict = {"status": "idle"}


def _run_vibe_recompute() -> None:
    global _VIBE_RECOMPUTE_STATE
    try:
        result = vibes_clustering.recompute()
        # los clusters cambiaron: la proyección cacheada del mapa quedó vieja
        _invalidate_vibe_map_cache()
        _VIBE_RECOMPUTE_STATE = {"status": "done", "result": result}
    except Exception as exc:
        logger.exception("Vibe recompute failed: %s", exc)
        _VIBE_RECOMPUTE_STATE = {"status": "error", "error": str(exc)}
    finally:
        _VIBE_RECOMPUTE_LOCK.release()


@app.post("/admin/vibes/recompute")
def recompute_vibes(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    if not _VIBE_RECOMPUTE_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="El recálculo de vibras ya está corriendo.")
    global _VIBE_RECOMPUTE_STATE
    _VIBE_RECOMPUTE_STATE = {"status": "running"}
    threading.Thread(target=_run_vibe_recompute, daemon=True).start()
    return {"status": "started"}


@app.get("/admin/vibes/recompute/status")
def vibe_recompute_status(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    return _VIBE_RECOMPUTE_STATE


def _retag_served_rows() -> dict:
    """Rellena los tags de vocabulario NUEVO en filas viejas de
    recommendations_served.

    Los tags se guardan congelados al momento de servir el pick, y
    get_feedback_signals los lee de ahí — así que cuando se agrega un tag al
    vocabulario (2026-08-07: "animation", que antes no existía y hacía que
    rechazar anime penalizara "stylized"), todo el feedback anterior queda
    contado contra el vocabulario viejo y no cuenta para el nuevo.

    ADITIVA a propósito: suma los tags de género que falten y NO pisa los que
    ya están. Las filas viejas pueden traer keyword tags
    (_enrich_with_keyword_tags) y tags de vibras (vibe-l2:N) que TMDb no
    devuelve al re-resolver el título — reemplazar en vez de sumar los
    borraría."""
    rows = db.get_served_rows_for_retag()
    updates: list[tuple[int, list[str]]] = []
    resolved: dict[tuple[int, str], list[str]] = {}
    failed = 0

    for row in rows:
        key = (row["tmdb_id"], row["kind"])
        if key not in resolved:
            try:
                item = tmdb_client.fetch_title_by_id(row["tmdb_id"], kind=row["kind"])
            except tmdb_client.TmdbError:
                item = None
            if item is None:
                failed += 1
                resolved[key] = []
            else:
                resolved[key] = item.get("tags", [])
        missing = [tag for tag in resolved[key] if tag not in row["tags"]]
        if missing:
            updates.append((row["id"], row["tags"] + missing))

    db.update_served_tags(updates)
    return {
        "rows_scanned": len(rows),
        "titles_resolved": len(resolved),
        "rows_updated": len(updates),
        "titles_unresolved": failed,
    }


_RETAG_STATE: dict = {"status": "idle"}
_RETAG_LOCK = threading.Lock()


def _run_retag() -> None:
    global _RETAG_STATE
    try:
        _RETAG_STATE = {"status": "done", "result": _retag_served_rows()}
    except Exception as exc:  # noqa: BLE001 - mismo criterio que _run_vibe_recompute
        logger.warning("Retag of served rows failed: %s", exc, exc_info=True)
        _RETAG_STATE = {"status": "error", "error": str(exc)}
    finally:
        _RETAG_LOCK.release()


@app.post("/admin/retag-served")
def retag_served(x_admin_token: str | None = Header(default=None)) -> dict:
    """Migración one-off, en background por lo mismo que el recálculo de
    vibras: son N requests a TMDb y Render corta el request antes."""
    _require_admin_token(x_admin_token)
    if not _RETAG_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="El retag ya está corriendo.")
    global _RETAG_STATE
    _RETAG_STATE = {"status": "running"}
    threading.Thread(target=_run_retag, daemon=True).start()
    return {"status": "started"}


@app.get("/admin/retag-served/status")
def retag_served_status(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    return _RETAG_STATE


def _backfill_cluster_titles() -> dict:
    """Migración one-off: title_clusters empezó guardando solo el id, así que
    las filas que ya estaban no tienen título y el mapa de vibras las saltea.
    Las resuelve una vez contra TMDb y las persiste — idempotente (solo mira
    las que tienen title = ''), así que se puede volver a correr sin miedo.
    El próximo recompute ya las guarda solo."""
    keys = db.get_cluster_keys_without_title()

    def _resolve(key: tuple[int, str]) -> tuple | None:
        try:
            item = tmdb_client.fetch_title_by_id(key[0], kind=key[1])
        except tmdb_client.TmdbError:
            return None
        if not item or not item.get("title"):
            return None
        return (key[0], key[1], item["title"], item.get("year") or 0, item.get("poster_path"))

    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        resolved = [row for row in pool.map(_resolve, keys) if row is not None]
    db.update_cluster_titles(resolved)
    _invalidate_vibe_map_cache()
    return {"rows_missing": len(keys), "rows_updated": len(resolved)}


_BACKFILL_TITLES_STATE: dict = {"status": "idle"}
_BACKFILL_TITLES_LOCK = threading.Lock()


def _run_backfill_titles() -> None:
    global _BACKFILL_TITLES_STATE
    try:
        _BACKFILL_TITLES_STATE = {"status": "done", "result": _backfill_cluster_titles()}
    except Exception as exc:  # noqa: BLE001 - mismo criterio que _run_retag
        logger.warning("Backfill of cluster titles failed: %s", exc, exc_info=True)
        _BACKFILL_TITLES_STATE = {"status": "error", "error": str(exc)}
    finally:
        _BACKFILL_TITLES_LOCK.release()


@app.post("/admin/vibes/backfill-titles")
def backfill_cluster_titles(x_admin_token: str | None = Header(default=None)) -> dict:
    """En background por lo mismo que el retag: son ~1000 requests a TMDb y
    Render corta el request mucho antes."""
    _require_admin_token(x_admin_token)
    if not _BACKFILL_TITLES_LOCK.acquire(blocking=False):
        raise HTTPException(status_code=409, detail="El backfill ya está corriendo.")
    global _BACKFILL_TITLES_STATE
    _BACKFILL_TITLES_STATE = {"status": "running"}
    threading.Thread(target=_run_backfill_titles, daemon=True).start()
    return {"status": "started"}


@app.get("/admin/vibes/backfill-titles/status")
def backfill_cluster_titles_status(x_admin_token: str | None = Header(default=None)) -> dict:
    _require_admin_token(x_admin_token)
    return _BACKFILL_TITLES_STATE


def _send_mail(label: str, send, *args: str) -> None:
    try:
        send(*args)
        logger.info("%s email sent.", label)
    except mailer.MailError as exc:
        logger.warning("%s email failed to send: %s", label, exc)


def _issue_email_verification(user_id: int, email: str | None, background: BackgroundTasks) -> str:
    """Generate + persist a verification token and try to email it. Same
    degrade as the password reset flow: without Resend (or without an email on
    file) the mail is skipped and logged; the token is still returned so the
    caller can expose it under BUTACA_DEBUG for local testing."""
    token, token_hash = auth.create_email_verification_token()
    expires_at = auth.now_ts() + auth.EMAIL_VERIFICATION_TTL_SECONDS
    db.save_email_verification_token(user_id, token_hash, expires_at)

    if not mailer.is_configured():
        logger.warning("Verification email skipped: RESEND_API_KEY no está configurada.")
    elif not email:
        logger.warning("Verification email skipped: el usuario no tiene email cargado.")
    else:
        # después de responder: con Resend lento, el registro esperaba el mail
        background.add_task(_send_mail, "Verification", mailer.send_verification_email, email, token)

    return token


def _validate_new_username(username: str, lang: str) -> None:
    # "victima " o un nombre con un espacio de ancho cero se ven igual que el
    # original en pantalla
    if username != username.strip() or not username.isprintable():
        raise HTTPException(status_code=422, detail=errors.msg("invalid_username", lang))


@app.post("/auth/register", response_model=RegisterResponse, status_code=201)
def register(
    payload: RegisterRequest,
    background: BackgroundTasks,
    lang: str = Depends(errors.request_lang),
) -> RegisterResponse:
    _validate_new_username(payload.username, lang)
    if db.get_user_by_username(payload.username) is not None:
        raise HTTPException(status_code=409, detail=errors.msg("user_exists", lang))

    password_hash, password_salt = auth.hash_password(payload.password)
    try:
        user_id = db.create_user(payload.username, password_hash, password_salt, payload.email)
    except db.IntegrityErrors as exc:  # dos registros a la vez con el mismo nombre
        raise HTTPException(status_code=409, detail=errors.msg("user_exists", lang)) from exc
    token = auth.create_token()
    db.create_session(token, user_id)

    verification_token = _issue_email_verification(user_id, payload.email, background)
    exposed = verification_token if _debug_mode() else None
    return RegisterResponse(token=token, username=payload.username, verification_token=exposed)


@app.post("/auth/guest", response_model=AuthResponse, status_code=201)
def guest_login(
    request: Request, lang: str = Depends(errors.request_lang)
) -> AuthResponse:
    """Cuenta real (mismo user/session que login/register) con username
    generado y sin password recuperable — reusa todo el resto de la app
    (perfil, historial, juegos) sin pedirle nada al usuario. Si limpia el
    localStorage pierde el acceso: no hay flujo de "reclamar" esta cuenta."""
    if not _spend_daily(f"guest:{_client_ip(request)}", GUESTS_PER_IP_DAILY_LIMIT):
        raise HTTPException(status_code=429, detail=errors.msg("too_many_guests", lang))
    username = f"invitado-{secrets.token_hex(4)}"
    password_hash, password_salt = auth.hash_password(secrets.token_urlsafe(24))
    user_id = db.create_user(username, password_hash, password_salt, None, is_guest=True)
    token = auth.create_token()
    db.create_session(token, user_id)
    return AuthResponse(token=token, username=username)


def _unique_username(preferred: str) -> str:
    base = "".join(c for c in preferred.lower() if c.isalnum() or c in "-_")[:40] or "cinefilo"
    base = base.rjust(3, "0")
    if db.get_user_by_username(base) is None:
        return base
    while True:
        candidate = f"{base}-{secrets.token_hex(3)}"
        if db.get_user_by_username(candidate) is None:
            return candidate


@app.post("/auth/google", response_model=AuthResponse)
def google_login(
    payload: GoogleAuthRequest,
    current: sqlite3.Row | None = Depends(auth.get_optional_user),
    lang: str = Depends(errors.request_lang),
) -> AuthResponse:
    """Login/registro con Google. Manda el access token del popup de Google.

    Si hay una sesión de invitado abierta, la cuenta de Google se ata a ESA
    cuenta en vez de crear una nueva, por lo mismo que /auth/claim: el
    historial que juntó probando no se tira.
    """
    if not google_auth.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("google_disabled", lang))

    try:
        profile = google_auth.verify_access_token(payload.access_token)
    except google_auth.GoogleAuthError as exc:
        raise HTTPException(status_code=401, detail=str(exc)) from exc

    user = db.get_user_by_google_sub(profile["sub"])

    if user is None:
        # una cuenta local con ese mismo mail es del dueño del mail: Google ya
        # lo verificó, así que atarlas es correcto y evita cuentas duplicadas
        existing = db.get_user_by_email(profile["email"])
        if existing is not None and existing["email_verified"]:
            db.link_google_account(existing["id"], profile["sub"], profile["email"])
            user = db.get_user_by_username(existing["username"])
        elif current is not None and current["is_guest"]:
            db.link_google_account(current["id"], profile["sub"], profile["email"])
            user = db.get_user_by_username(current["username"])
        else:
            username = _unique_username(profile["email"].split("@")[0])
            password_hash, password_salt = auth.hash_password(secrets.token_urlsafe(24))
            user_id = db.create_user(username, password_hash, password_salt, profile["email"])
            db.link_google_account(user_id, profile["sub"], profile["email"])
            user = db.get_user_by_username(username)

    token = auth.create_token()
    db.create_session(token, user["id"])
    return AuthResponse(token=token, username=user["username"])


@app.post("/auth/claim", response_model=AuthResponse)
def claim_guest_account(
    payload: RegisterRequest,
    background: BackgroundTasks,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> AuthResponse:
    """Le pone usuario/mail/contraseña a una cuenta de invitado sin migrar
    datos: es la misma fila, así que el historial que juntó probando no se
    pierde. Registrarse de cero sí lo perdería."""
    if not user["is_guest"]:
        raise HTTPException(status_code=409, detail=errors.msg("account_exists", lang))

    _validate_new_username(payload.username, lang)
    existing = db.get_user_by_username(payload.username)
    if existing is not None and existing["id"] != user["id"]:
        raise HTTPException(status_code=409, detail=errors.msg("user_exists", lang))

    password_hash, password_salt = auth.hash_password(payload.password)
    try:
        db.claim_guest_account(
            user["id"], payload.username, password_hash, password_salt, payload.email
        )
    except db.IntegrityErrors as exc:
        raise HTTPException(status_code=409, detail=errors.msg("user_exists", lang)) from exc
    _issue_email_verification(user["id"], payload.email, background)

    # sesión nueva por la misma razón que reset_password: la cuenta pasó a
    # tener contraseña, así que los tokens de la etapa de invitado se cortan
    db.delete_sessions_for_user(user["id"])
    token = auth.create_token()
    db.create_session(token, user["id"])
    return AuthResponse(token=token, username=payload.username)


@app.post("/auth/login", response_model=AuthResponse)
def login(
    payload: UserCredentials, lang: str = Depends(errors.request_lang)
) -> AuthResponse:
    now = auth.now_ts()
    attempt = db.get_login_attempt(payload.username)
    if attempt is not None and attempt["locked_until"] > now:
        wait_seconds = attempt["locked_until"] - now
        raise HTTPException(
            status_code=429,
            detail=errors.msg("too_many_attempts", lang, seconds=wait_seconds),
        )

    user = db.get_user_by_username(payload.username)
    if user is None:
        auth.burn_password_check(payload.password)
    if user is None or not auth.verify_password(
        payload.password, user["password_hash"], user["password_salt"]
    ):
        lock_seconds = auth.login_lock_seconds(db.record_failed_login(payload.username))
        if lock_seconds:
            db.lock_login(payload.username, now + lock_seconds)
            raise HTTPException(
                status_code=429,
                detail=errors.msg("too_many_attempts", lang, seconds=lock_seconds),
            )
        raise HTTPException(status_code=401, detail=errors.msg("bad_credentials", lang))

    db.clear_login_attempts(payload.username)
    token = auth.create_token()
    db.create_session(token, user["id"])
    return AuthResponse(token=token, username=user["username"])


@app.post("/auth/forgot-password", response_model=PasswordResetStartResponse)
def forgot_password(
    payload: PasswordResetRequest, background: BackgroundTasks
) -> PasswordResetStartResponse:
    user = db.get_user_by_username(payload.username)
    if user is None:
        return PasswordResetStartResponse(status="ok", reset_token=None)

    token, token_hash = auth.create_password_reset_token()
    expires_at = auth.now_ts() + auth.RESET_TOKEN_TTL_SECONDS
    db.save_password_reset_token(user["id"], token_hash, expires_at)

    if not mailer.is_configured():
        logger.warning("Password reset email skipped: RESEND_API_KEY no está configurada.")
    elif not user["email"]:
        logger.warning("Password reset email skipped: el usuario no tiene email cargado.")
    else:
        # después de responder: además de no esperar, así la demora no delata
        # qué usuarios existen
        background.add_task(
            _send_mail, "Password reset", mailer.send_password_reset_email, user["email"], token
        )

    exposed_token = token if _debug_mode() else None
    return PasswordResetStartResponse(status="ok", reset_token=exposed_token)


@app.post("/auth/reset-password", status_code=204)
def reset_password(
    payload: PasswordResetConfirmRequest, lang: str = Depends(errors.request_lang)
) -> None:
    token_record = db.get_password_reset_token(auth.hash_token(payload.token))
    if token_record is None or token_record["expires_at"] < auth.now_ts():
        raise HTTPException(status_code=400, detail=errors.msg("reset_token_invalid", lang))

    password_hash, password_salt = auth.hash_password(payload.password)
    db.update_user_password(token_record["user_id"], password_hash, password_salt)
    db.delete_password_reset_tokens_for_user(token_record["user_id"])
    db.delete_sessions_for_user(token_record["user_id"])
    db.clear_login_attempts(token_record["username"])


@app.post("/auth/verify-email", status_code=204)
def verify_email(
    payload: EmailVerificationConfirmRequest, lang: str = Depends(errors.request_lang)
) -> None:
    # public like /auth/reset-password: the user clicks a mailed link and may
    # not have a live session in that tab
    token_record = db.get_email_verification_token(auth.hash_token(payload.token))
    if token_record is None or token_record["expires_at"] < auth.now_ts():
        raise HTTPException(status_code=400, detail=errors.msg("verify_token_invalid", lang))
    db.mark_email_verified(token_record["user_id"])


@app.post("/auth/verify-email/resend", response_model=PasswordResetStartResponse)
def resend_verification(
    background: BackgroundTasks,
    user: sqlite3.Row = Depends(auth.get_current_user),
) -> PasswordResetStartResponse:
    if user["email_verified"]:
        return PasswordResetStartResponse(status="ok", reset_token=None)
    token = _issue_email_verification(user["id"], user["email"], background)
    exposed = token if _debug_mode() else None
    return PasswordResetStartResponse(status="ok", reset_token=exposed)


@app.get("/auth/me")
def me(user: sqlite3.Row = Depends(auth.get_current_user)) -> dict:
    return {
        "username": user["username"],
        "email": user["email"],
        # never block features on this (see plan): it's a non-blocking prompt
        "email_verified": bool(user["email_verified"]),
        "letterboxd_username": user["letterboxd_username"],
        "is_guest": bool(user["is_guest"]),
        "allow_together": bool(user["allow_together"]),
        "has_google": bool(user["google_sub"]),
    }


@app.put("/profile/letterboxd")
def set_letterboxd_username(
    payload: LetterboxdUsernameRequest, user: sqlite3.Row = Depends(auth.get_current_user)
) -> dict:
    """Tu cuenta de Letterboxd. Se autocompleta con el primer import por
    username; esto existe para corregirla (o desvincularla mandando "") si el
    primero fue el de otra persona. Ver recommend_titles_from_letterboxd por
    qué importa quién es el dueño."""
    db.set_letterboxd_username(user["id"], payload.letterboxd_username)
    return {"letterboxd_username": payload.letterboxd_username.strip() or None}


@app.put("/profile/allow-together")
def set_allow_together(
    payload: AllowTogetherRequest, user: sqlite3.Row = Depends(auth.get_current_user)
) -> dict:
    """Off por default: a diferencia de un diario de Letterboxd (público por
    elección del usuario en otra plataforma), tu username de Butaca no es
    información pública — activar esto es lo que deja que alguien te use
    como amigo en /recommend/together sin pasar por Letterboxd."""
    db.set_allow_together(user["id"], payload.allowed)
    return {"allow_together": payload.allowed}


@app.post("/auth/logout", status_code=204)
def logout(authorization: str | None = Header(default=None)) -> None:
    if authorization and authorization.startswith("Bearer "):
        db.delete_session(authorization.removeprefix("Bearer ").strip())


@app.delete("/auth/account", status_code=204)
def delete_account(
    payload: DeleteAccountRequest,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> None:
    # re-confirm with the password: a leaked/borrowed session token must not be
    # enough to irreversibly wipe the account
    # Un invitado y una cuenta creada con Google tienen una contraseña al azar que
    # nadie conoce: pedirla los dejaba sin forma de borrarse. El invitado no
    # tiene nada mejor que su sesión; Google se reconfirma con un token nuevo.
    if user["is_guest"]:
        confirmed = True
    elif payload.google_access_token and user["google_sub"]:
        try:
            profile = google_auth.verify_access_token(payload.google_access_token)
        except google_auth.GoogleAuthError as exc:
            raise HTTPException(status_code=401, detail=str(exc)) from exc
        confirmed = profile["sub"] == user["google_sub"]
    else:
        confirmed = auth.verify_password(
            payload.password, user["password_hash"], user["password_salt"]
        )
    if not confirmed:
        raise HTTPException(status_code=401, detail=errors.msg("wrong_password", lang))
    db.delete_user_completely(user["id"], user["username"])


@app.get("/history", response_model=RecommendationHistoryResponse)
def recommendation_history(
    user: sqlite3.Row = Depends(auth.get_current_user),
) -> RecommendationHistoryResponse:
    return RecommendationHistoryResponse(sessions=db.get_recommendation_history(user["id"]))


@app.get("/history/watched", response_model=WatchedHistoryResponse)
def watched_history(
    user: sqlite3.Row = Depends(auth.get_current_user),
) -> WatchedHistoryResponse:
    return WatchedHistoryResponse(items=db.get_watched_items(user["id"]))


@app.get("/profile/taste", response_model=TasteProfileResponse)
def taste_profile_endpoint(
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> TasteProfileResponse:
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))

    # ponytail: reuse the profile persisted by the last /recommend/zip or
    # /recommend/letterboxd call (see _finish_recommend) instead of redoing
    # ~200 TMDb requests on every page load. Only recompute here if none
    # exists yet — pre-feature users, or someone hitting this before their
    # first import — and persist that recompute so future calls hit cache.
    persisted = db.get_taste_profile(user["id"], allow_stale=False)
    if persisted is not None:
        return TasteProfileResponse(**persisted)

    watched = db.get_watched_items(user["id"])
    profile = taste_profile.build_taste_profile(watched)
    db.save_taste_profile(user["id"], profile)
    return TasteProfileResponse(**profile)


@app.get("/profile/summary")
def profile_summary(user: sqlite3.Row = Depends(auth.get_current_user)) -> dict:
    summary = db.get_profile_summary(user["id"])
    summary["items"] = db.get_watched_items(user["id"])

    # avatar (feedback #16): un still de la peli mejor puntuada del usuario —
    # personal y determinístico en vez de random. Best-effort: sin TMDb (o si
    # falla la búsqueda) queda null y el frontend cae a la inicial.
    avatar_url = None
    if summary["top_title"]:
        try:
            match = tmdb_client.search_title(summary["top_title"])
            if match:
                avatar_url = match.get("backdrop_path") or match.get("poster_path")
        except Exception as exc:  # noqa: BLE001 - mismo criterio que _finish_recommend
            logger.warning("profile summary avatar lookup failed: %s", exc)
    summary["avatar_url"] = avatar_url
    return summary


def _enrich_wrapped(data: dict) -> None:
    """Le cuelga al resumen anual lo que necesita red: pósters y año de estreno
    de las favoritas, décadas del año, y los movimientos de vibras.

    Best-effort a propósito. Los títulos de `rated_items` NO tienen tmdb_id
    (verificado sobre la base real: 0 de 2568 en el usuario más grande), así
    que la única forma de cruzarlos con `title_clusters` es resolverlos por
    nombre. Se hace acotado a las mejores del año, en paralelo, y contra el
    cache de 24hs de search_title. Sin TMDb la página sale igual, solo que sin
    pósters ni movimientos, que es lo que pasa en local con la key vieja.
    """
    titles = data.pop("_resolve_titles", [])
    cluster_counts = Counter(
        {int(key): value for key, value in data.pop("_served_cluster_ids", {}).items()}
    )
    resolved: dict[str, dict] = {}

    if titles and tmdb_client.is_configured():
        def _resolve(title: str) -> tuple[str, dict | None]:
            try:
                return title, tmdb_client.search_title(title)
            except tmdb_client.TmdbError:
                return title, None

        try:
            with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
                resolved = {title: match for title, match in pool.map(_resolve, titles) if match}
        except Exception:  # noqa: BLE001 - mismo criterio que el avatar de /profile/summary
            logger.warning("wrapped: la resolución contra TMDb falló", exc_info=True)

    for favorite in data["favorites"]:
        match = resolved.get(favorite["title"])
        if match:
            favorite["poster_path"] = match.get("poster_path")
            favorite["release_year"] = match.get("year")
            favorite["tmdb_id"] = match.get("tmdb_id")
            favorite["kind"] = match.get("kind")

    decade_counts = Counter(
        (match["year"] // 10) * 10 for match in resolved.values() if match.get("year")
    )
    data["decades"] = [
        {"decade": decade, "count": count} for decade, count in sorted(decade_counts.items())
    ]

    keys = [
        (match["tmdb_id"], match["kind"])
        for match in resolved.values()
        if match.get("tmdb_id") is not None and match.get("kind")
    ]
    if keys:
        cluster_counts.update(db.get_title_clusters_by_tmdb_ids(keys).values())
    if cluster_counts:
        labels = {row["cluster_id"]: row["label"] for row in db.get_vibe_clusters(level=2)}
        data["movements"] = [
            {"label": labels[cluster_id], "count": count}
            for cluster_id, count in cluster_counts.most_common()
            if cluster_id in labels
        ][:5]


@app.get("/wrapped", response_model=WrappedResponse)
def wrapped_year(
    year: int | None = None, user: sqlite3.Row = Depends(auth.get_current_user)
) -> WrappedResponse:
    """El resumen anual del usuario logueado, y nada más: no hay forma de pedir
    el de otra persona. Un resumen público expondría reseñas y puntajes que el
    dueño no eligió publicar, así que eso queda como decisión de Matías (ver
    TASKS.md) y no se inventa acá."""
    data = wrapped.summarize(
        db.get_watched_items(user["id"]),
        db.get_recommendation_history(user["id"]),
        year,
    )
    _enrich_wrapped(data)
    return WrappedResponse(**data)


def _validate_recommend_params(mode: str, kind_filter: str, lang: str = "es") -> None:
    if mode not in VALID_MODES:
        raise HTTPException(status_code=400, detail=errors.msg("invalid_mode", lang))
    if kind_filter not in VALID_KIND_FILTERS:
        raise HTTPException(status_code=400, detail=errors.msg("invalid_kind_filter", lang))


def _validate_recommend_genres(mode: str, genres: str, lang: str) -> None:
    if mode == "genres" and not any(key.strip() for key in genres.split(",")):
        raise HTTPException(status_code=400, detail=errors.msg("no_genre_selected", lang))


def _enrich_loved_ratings_with_genre_tags(ratings: list[RatedItem]) -> None:
    """Mutates loved titles (rating >= 4) in place, adding their real TMDb
    genre tags on top of whatever tags they already have. Only loved titles
    qualify, since _collect_preference_tags treats any tag on a RatedItem as
    positive signal regardless of rating — tagging a hated movie this way
    would flip its genre into a false positive."""
    if not tmdb_client.is_configured():
        return
    loved = sorted(
        (r for r in ratings if r.taste_rating >= 4), key=lambda r: r.taste_rating, reverse=True
    )
    loved = loved[:TASTE_TAG_LOOKUP_CAP]
    if not loved:
        return

    def _match(item: RatedItem) -> tuple[RatedItem, dict | None]:
        try:
            return item, taste_profile.resolve_title(
                item.title, item.kind, item.tmdb_id, item.year
            )
        except tmdb_client.TmdbError:
            return item, None

    # blocking network calls, not CPU work — a thread pool gets real
    # concurrency here despite the GIL (see taste_profile.MATCH_WORKERS)
    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        results = pool.map(_match, loved)
    for item, match in results:
        if match:
            item.tags = list(item.tags) + match["tags"]


def _watchlist_candidates(titles: list[str]) -> list[dict]:
    """Resolve the user's Letterboxd watchlist titles to TMDb candidates so
    recommend() can rank them by taste, instead of pulling fresh discover
    results. Parallel like _enrich_loved_ratings_with_genre_tags — these are
    blocking network calls, not CPU work."""
    if not tmdb_client.is_configured() or not titles:
        return []

    def _match(title: str) -> dict | None:
        try:
            return tmdb_client.search_title(title)
        except tmdb_client.TmdbError:
            return None

    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        results = pool.map(_match, titles[:WATCHLIST_MATCH_CAP])
    return [match for match in results if match]


def _watchlist_preference_tags(user_id: int) -> Counter[str]:
    """Tags de género de la watchlist del usuario, como señal positiva SUAVE
    para el scoring (pedido de Matías, 2026-08-29: "la quiero ver" debería
    afinar el perfil, no solo alimentar el modo watchlist y el chat). Se suman
    al MISMO preferred_tags que feedback['interested'], así un género que
    aparece en 2+ títulos de la watchlist cruza el umbral de recommender y
    empuja picks parecidos, sin dominar (mismo peso que "me interesa").
    Barato: search_title ya trae los tags de género y cachea 24h; capado y en
    paralelo como _watchlist_candidates."""
    titles = db.get_watchlist_items(user_id)
    if not titles or not tmdb_client.is_configured():
        return Counter()

    def _tags(title: str) -> list[str]:
        try:
            match = tmdb_client.search_title(title)
            return match.get("tags", []) if match else []
        except tmdb_client.TmdbError:
            return []

    tags: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        for title_tags in pool.map(_tags, titles[:WATCHLIST_MATCH_CAP]):
            tags.update(title_tags)
    return tags


def _pairwise_preference_tags(user_id: int) -> Counter[str]:
    """Los títulos que ganás en "¿cuál te gustó más?" empujan sus tags de género
    como señal positiva (rediseño 2026-08-29, pedido de Matías: la elección debe
    PESAR sobre las estrellas, no solo elegir a quién citar en el "why" —
    _find_reference_title). Ponderado por victorias: un título que preferís
    consistentemente cruza el umbral de recommender aunque lo hayas puntuado más
    bajo que otros. Pocos títulos (los que comparaste) → search cacheado, barato."""
    win_counts = db.get_pairwise_win_counts(user_id)
    if not win_counts or not tmdb_client.is_configured():
        return Counter()
    # los más ganadores primero, con el mismo tope que la watchlist: en serie y
    # sin tope eran 100 búsquedas una atrás de otra dentro de un /recommend
    winners = sorted(win_counts.items(), key=lambda pair: -pair[1])[:WATCHLIST_MATCH_CAP]

    def _tags(title: str) -> list[str]:
        try:
            return (tmdb_client.search_title(title) or {}).get("tags", [])
        except tmdb_client.TmdbError:
            return []

    tags: Counter[str] = Counter()
    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        for (_, wins), title_tags in zip(winners, pool.map(_tags, [title for title, _ in winners])):
            for tag in title_tags:
                tags[tag] += wins
    return tags


def _movement_candidates(vibe_tags: list[str]) -> list[dict]:
    """Resuelve contra TMDb los títulos que el clustering puso en cada
    movimiento elegido.

    No se puede pedir un movimiento a TMDb: los clusters son nuestros, salen
    de embeddings de metadata. Antes esto traía el pool genérico de discover
    y esperaba que se solapara con el cluster — medido sobre la muestra real
    (52 clusters L2, pool de 78 títulos), solo 3 de 52 movimientos juntaban
    los 6 picks; el resto devolvía casi nada. La membresía ya está en
    title_clusters, así que se resuelve directo por id (fetch_title_by_id
    cachea 24h, mismo patrón paralelo que _watchlist_candidates)."""
    if not tmdb_client.is_configured() or not vibe_tags:
        return []
    keys: list[tuple[int, str]] = []
    for tag in vibe_tags:
        keys.extend(db.get_cluster_member_keys(int(tag.split(":")[1]), MOVEMENT_MEMBER_CAP))

    def _resolve(key: tuple[int, str]) -> dict | None:
        try:
            return tmdb_client.fetch_title_by_id(key[0], kind=key[1])
        except tmdb_client.TmdbError:
            return None

    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        results = pool.map(_resolve, keys)
    return [item for item in results if item]


def _add_vibe_cluster_tags(candidates: list[dict]) -> None:
    """Attach cached L2 tags without mutating TMDb cache-owned tag lists.

    Solo se llama cuando el usuario eligió un movimiento: el scoring de
    recommend() divide el match positivo por len(tags), así que un tag que
    nadie puede matchear DILUYE el score (mismo motivo por el que los keyword
    tags están capeados en 2 por título). Como solo los títulos de la muestra
    clusterizada lo reciben, colgarlo siempre penalizaría justo a esos frente
    a los que quedaron afuera de la muestra."""
    keys = list({(item["tmdb_id"], item["kind"]) for item in candidates if item.get("tmdb_id") is not None})
    assignments = db.get_title_clusters_by_tmdb_ids(keys)
    for item in candidates:
        cluster_id = assignments.get((item.get("tmdb_id"), item.get("kind")))
        if cluster_id is not None:
            item["tags"] = sorted(set(item["tags"]) | {f"vibe-l2:{cluster_id}"})


def _finish_recommend(
    ratings: list[RatedItem],
    extra_seen: set[str],
    mood: str,
    mode: str,
    kind_filter: str,
    genres: str,
    user: sqlite3.Row,
    discarded_rows: int = 0,
    refine: bool = True,
    persist: bool = True,
    ephemeral: bool = False,
    lang: str = "es",
    audience_note: str = "",
) -> RecommendResponse:
    """Shared tail of both /recommend/zip and /recommend/letterboxd: once a
    source has produced (ratings, extra_seen), the rest of the flow —
    candidates, exclusion, scoring, LLM refine, persistence — is identical.
    refine=False skips the (slow) LLM step and returns the heuristic picks
    immediately; the frontend then calls /recommend/sessions/{id}/refine to
    swap in the LLM-written reasons without blocking the first render.
    persist=False when ratings were just read back from the DB (the "usar mi
    perfil" shortcut) — re-saving them would insert duplicate rated_items."""
    _validate_recommend_genres(mode, genres, lang)
    # parseo de "a tu elección" ANTES del fetch de candidatos — el picker
    # maneja su propio pedido a TMDb (fetch_candidates_for_options), no
    # post-filtra el pool de perfil/mood como antes (bug reportado
    # 2026-08-02: opciones angostas nunca traían señal suficiente).
    selected_genres = [key.strip() for key in genres.split(",") if key.strip()]
    if len(selected_genres) > MAX_SELECTED_OPTIONS:
        raise HTTPException(status_code=400, detail=errors.msg("too_many_options", lang, n=MAX_SELECTED_OPTIONS))
    # tupla ordenada (orden de selección), una entrada por opción elegida —
    # no un frozenset aplanado (bug reportado 2026-08-02: cobertura por tag
    # suelto, no por opción, con orden de iteración no determinístico).
    vibe_labels = {f"vibe-l2:{row['cluster_id']}": row["label"] for row in db.get_vibe_clusters(level=2)}
    selected_static_options = [key for key in selected_genres if key in GENRE_OPTIONS]
    selected_vibe_tags = [key for key in selected_genres if key in vibe_labels]
    required_any_groups = tuple(
        [frozenset({f"opt:{key}"}) for key in selected_static_options]
        + [frozenset({tag}) for tag in selected_vibe_tags]
    )
    if mode == "genres" and not required_any_groups:
        raise HTTPException(status_code=400, detail=errors.msg("no_genre_selected", lang))
    _enforce_recommend_rate_limit(user["id"], lang)

    if not ratings:
        raise HTTPException(
            status_code=400,
            detail=errors.msg("no_usable_ratings", lang),
        )

    _enrich_loved_ratings_with_genre_tags(ratings)

    if persist:
        # save ratings before computing the taste profile (moved up from the
        # end of this function) so the profile reflects this import and can
        # bias *this* request's own candidates below, not just future ones —
        # see docs/(C) plan-de-trabajo.md §4 for why this used to run too late.
        db.save_rated_items(
            user["id"],
            [
                (
                    item.title, item.rating, item.review, item.watched_date, item.source,
                    item.tmdb_id, item.kind, item.year,
                )
                for item in ratings
            ],
        )
        db.save_seen_titles(user["id"], set(extra_seen))

    # el historial completo del usuario, sin importar la fuente (zip,
    # username, manual) — hoisted acá arriba porque tanto el perfil como la
    # exclusión de "ya vistas" más abajo tienen que leer del mismo lugar
    watched = [item.model_dump() for item in ratings] if ephemeral else db.get_watched_items(user["id"])

    # Guarded broadly: this is a personalization/caching side effect, not the
    # point of the request — a TMDb hiccup (or a mocked search_title missing
    # fields it expects, see TASKS.md) should degrade to the unpersonalized
    # pool below, not fail an otherwise-servable recommend call.
    profile: dict | None = None
    # los mismos matches que alimentan el perfil, reusados más abajo para los
    # embeddings — resolverlos es lo caro (~150 búsquedas contra TMDb) y acá ya
    # está pago (ver taste_profile.match_titles)
    taste_matches: list[tuple[dict, dict]] = []
    if tmdb_client.is_configured():
        try:
            taste_matches = taste_profile.match_titles(watched)
            profile = taste_profile.build_taste_profile(watched, taste_matches)
            if not ephemeral:
                db.save_taste_profile(user["id"], profile)
        except Exception:
            logger.warning("Taste profile computation failed, falling back to unpersonalized candidates", exc_info=True)
            profile = None

    # títulos ya recomendados antes a este usuario. Se lee acá arriba (y no
    # junto al resto de las exclusiones, más abajo) porque su TAMAÑO decide
    # desde qué página de TMDb se pide el pool personalizado: sin eso el pool
    # era siempre la misma página 1 y "Nuevos picks" no tenía de dónde sacar
    # algo nuevo.
    already_recommended = set() if ephemeral else db.get_recently_recommended_titles(user["id"])

    if mode == "watchlist":
        # recommend FROM the user's Letterboxd watchlist instead of discover.
        # The list is persisted per import; username imports don't carry one,
        # so this leans on a previously imported zip.
        watchlist = db.get_watchlist_items(user["id"])
        if not watchlist:
            raise HTTPException(
                status_code=400,
                detail=errors.msg("watchlist_empty", lang),
            )
        candidates = _watchlist_candidates(watchlist)
        if not candidates:
            raise HTTPException(
                status_code=400,
                detail=errors.msg("watchlist_unmatched", lang),
            )
    elif mode == "genres":
        candidates = catalog.CATALOG
        if tmdb_client.is_configured():
            try:
                candidates = tmdb_client.fetch_candidates_for_options(selected_static_options, kind_filter)
                # cada movimiento aporta sus propios títulos (los del cluster),
                # igual que cada género aporta su propio fetch dirigido.
                candidates += _movement_candidates(selected_vibe_tags)
                seen_candidates: set[tuple[int | None, str]] = set()
                deduped_candidates = []
                for item in candidates:
                    key = (item.get("tmdb_id"), item["kind"])
                    if key not in seen_candidates:
                        seen_candidates.add(key)
                        deduped_candidates.append(item)
                candidates = deduped_candidates
            except tmdb_client.TmdbError as exc:
                logger.warning("TMDb options fetch failed, falling back to mock catalog: %s", exc)
                candidates = catalog.CATALOG
    else:
        candidates = catalog.CATALOG
        if tmdb_client.is_configured():
            try:
                if profile and profile.get("genre_breakdown"):
                    # avanzar en el catálogo a medida que el usuario consume
                    # picks: sin esto el pool era siempre la misma página 1 y
                    # "Nuevos picks" se quedaba sin nada nuevo que ofrecer
                    # (ver tmdb_client.PERSONALIZED_PAGES). Da la vuelta al
                    # llegar al tope de la ventana; para entonces la exclusión
                    # de ya-recomendados ya no tiene casi nada que filtrar.
                    consumed_pages = (0 if ephemeral else db.count_recommended(user["id"])) // 20
                    start_page = 1 + (consumed_pages % tmdb_client.PERSONALIZED_PAGE_WINDOW)
                    candidates = tmdb_client.fetch_personalized_candidates(
                        profile, mood, kind_filter, start_page
                    )
                else:
                    candidates = tmdb_client.fetch_candidates(mood)
            except tmdb_client.TmdbError as exc:
                logger.warning("TMDb candidates fetch failed, falling back to mock catalog: %s", exc)
                candidates = catalog.CATALOG

    if selected_vibe_tags:
        _add_vibe_cluster_tags(candidates)

    # explicit feedback is a hard exclusion, unlike "already recommended"
    # (relaxed on retry below): a title the user marked seen or not_interested
    # must never resurface, so fold it into extra_seen up front. The tags of
    # not_interested picks feed a scoring penalty in recommend().
    feedback = (
        {"seen_titles": [], "not_interested": [], "interested": []}
        if ephemeral
        else db.get_feedback_signals(user["id"])
    )
    extra_seen = set(extra_seen) | set(feedback["seen_titles"]) | {
        item["title"] for item in feedback["not_interested"]
    }
    if not ephemeral:
        # lo visto sin puntuar de un import anterior: antes se usaba solo en ESE
        # request, y "Mi perfil" recomendaba 6 de 6 películas ya vistas
        extra_seen |= db.get_seen_titles(user["id"])
    rejected_tags: Counter[str] = Counter()
    for item in feedback["not_interested"]:
        rejected_tags.update(item["tags"])
    # "me interesa" es el espejo de "no me interesa" — ver recommender.recommend.
    # A diferencia del negativo, NO entra en extra_seen: que algo te interese no
    # es motivo para dejar de mostrártelo.
    preferred_tags: Counter[str] = Counter()
    for item in feedback["interested"]:
        preferred_tags.update(item["tags"])
    # "La quiero ver" (watchlist) como señal positiva suave — ver
    # _watchlist_preference_tags. No en modo watchlist (ahí la watchlist ES el
    # pool) ni en ephemeral (/together no tiene watchlist propia).
    if not ephemeral and mode != "watchlist":
        soft = _watchlist_preference_tags(user["id"])
        # las victorias del juego "¿cuál te gustó más?" también empujan gusto
        soft.update(_pairwise_preference_tags(user["id"]))
        # ...pero no contra un "no me interesa" explícito y repetido: con una
        # watchlist variada casi todos los tags cruzaban el umbral y cancelaban
        # todos los rechazos (recommender: preferido le gana a rechazado)
        preferred_tags.update({tag: n for tag, n in soft.items() if rejected_tags[tag] < 2})

    # exclude titles already recommended to this user before, so hitting
    # "nuevos picks" and regenerating with the same source+mood surfaces
    # different movies instead of the same deterministic top 5
    # (ya calculado más arriba, antes del fetch de candidatos, porque su
    # tamaño decide desde qué página de TMDb se pide el pool)
    # bug real (reportado por Matías, 2026-07-30): puntuar en "Sin cuenta" y
    # después generar con el .zip/username de Letterboxd (u otra sesión
    # manual) recomendaba de vuelta esas mismas películas — `extra_seen`
    # solo trae lo puntuado EN ESTE request puntual, `ratings` acá abajo
    # también, así que una fuente nueva no sabía nada de lo puntuado por
    # otra. `watched` (arriba) es el historial completo y unificado sin
    # importar la fuente — se suma acá para que la exclusión sea real
    # "todo lo que alguna vez viste", no solo "lo que trajo este import".
    also_seen = (
        frozenset(extra_seen)
        | frozenset(already_recommended)
        | frozenset(item["title"] for item in watched)
    )

    # "según lo último que vi" narrows the taste signal to the user's most
    # recently watched titles instead of their whole history — exclusion
    # (also_seen) now genuinely covers everything they've ever watched,
    # regardless of source
    preference_ratings = None
    if mode == "recent":
        preference_ratings = sorted(
            ratings, key=lambda item: item.watched_date, reverse=True
        )[:RECENT_WINDOW]

    pairwise_win_counts = db.get_pairwise_win_counts(user["id"])

    # Parecido semántico entre lo que el usuario amó y el pool. Toda la red y
    # el numpy quedan de este lado: recommender.recommend() solo recibe el dict
    # y suma puntos.
    #
    # Se calcula una sola vez, sobre el pool inicial. Si más abajo hace falta un
    # pool más ancho, esos títulos nuevos quedan sin entrada y suman 0, que en
    # la escala centrada es "igual que el promedio" — vale mucho más que pagar
    # otra ida y vuelta a NVIDIA en un camino que ya es el lento.
    #
    # Guardado ancho a propósito, igual que el resto de los enriquecimientos de
    # esta función: NVIDIA caído o sin cuota degrada al scoring de siempre, no
    # tumba un /recommend que ya tiene con qué responder.
    embedding_affinity: dict[tuple[int, str], float] = {}
    try:
        loved_matches = [match for item, match in taste_matches if item["rating"] >= 4]
        embedding_affinity = embeddings.affinity_by_key(loved_matches, candidates)
    except Exception:
        logger.warning("Embedding affinity failed, scoring without it", exc_info=True)
    # cuántos candidatos del pool llegaron a tener vector: sin esto, "el feature
    # no mueve nada" y "el feature no se está ejecutando" se leen igual en los
    # logs de producción (error de diagnóstico que ya pasó en este proyecto)
    embedding_coverage = f"{len(embedding_affinity)}/{len(candidates)}"

    def _score(pool: list[dict], seen: frozenset[str], limit: int) -> RecommendResponse:
        return recommend(
            ratings,
            mood,
            catalog=pool,
            also_seen=seen,
            kind_filter=kind_filter,
            required_any_groups=required_any_groups or None,
            preference_ratings=preference_ratings,
            profile=profile,
            rejected_tags=rejected_tags or None,
            preferred_tags=preferred_tags or None,
            limit=limit,
            extra_phrases=vibe_labels,
            pairwise_win_counts=pairwise_win_counts,
            embedding_affinity=embedding_affinity or None,
            lang=lang,
        )

    # ephemeral no crea sesión, así que no pasa por _enforce_recommend_rate_limit:
    # sin esto /together y el import de un usuario ajeno no tenían ningún tope
    use_llm = (
        refine and llm_client.is_configured() and (not ephemeral or _llm_allowed(user["id"]))
    )
    candidate_limit = 12 if use_llm else 6
    response = _score(candidates, also_seen, candidate_limit)

    # un match < recommender.MIN_MATCH_SCORE ya viene descartado de response
    # (invariante de Matías, TASKS.md 2026-08-02) — si eso deja el pool corto,
    # se pide un pool más grande a TMDb antes de resignarse a mostrar menos
    # de 6. No aplica a watchlist: ese catálogo es un set cerrado del import,
    # no hay "más" para pedir.
    if mode != "watchlist" and len(response.recommendations) < 6 and tmdb_client.is_configured():
        # guardado ancho a propósito, igual que el resto de los
        # enriquecimientos best-effort de esta función: esto es un intento
        # extra por conseguir más picks fuertes, nunca debe tumbar un
        # /recommend que ya tiene una respuesta válida (aunque corta).
        try:
            # mode="genres" con fetch_candidates(mood, pages=4) desperdiciaba
            # 4 páginas enteras: esos ítems no llevan tag de ninguna opción
            # elegida, así que el filtro duro de recommend() los descartaba a
            # todos (bug encontrado 2026-08-02 diseñando este picker).
            # un movimiento es un set cerrado (los miembros del cluster, ya
            # traídos enteros arriba): pedir más páginas de discover para él
            # es el mismo desperdicio que describe el comentario de arriba,
            # así que solo se ensanchan las opciones estáticas.
            broader = (
                tmdb_client.fetch_candidates_for_options(selected_static_options, kind_filter, pages=3)
                if mode == "genres"
                else tmdb_client.fetch_candidates(mood, pages=4)
            )
        except Exception:
            logger.warning("Broader TMDb candidate fetch failed, keeping the shorter pool", exc_info=True)
            broader = []
        if broader:
            logger.info("Strong-match pool too small (%d), fetching a broader TMDb pool", len(response.recommendations))
            existing_titles = {item["title"].casefold() for item in candidates}
            candidates = candidates + [
                item for item in broader if item["title"].casefold() not in existing_titles
            ]
            if selected_vibe_tags:
                _add_vibe_cluster_tags(candidates)
            response = _score(candidates, also_seen, candidate_limit)

    # Only reintroduce old picks when there aren't six genuinely new ones.
    # Filling the LLM's 12-candidate shortlist with old high-scoring titles
    # made "Nuevos picks" select the exact same six again.
    filled_with_old = False
    if len(response.recommendations) < 6 and already_recommended:
        logger.info("Candidate pool partially exhausted by already-recommended exclusion, filling without it")
        # solo se relaja already_recommended (soft, "no lo repitas de vuelta
        # tan rápido") — extra_seen/watched siguen siendo hard exclusions,
        # nunca hay que recomendar algo que el usuario ya vio de verdad.
        # Primer intento: la última tanda servida queda TAMBIÉN hard-excluida,
        # porque relajar todo el historial dejaba que "Nuevos picks"
        # repitiera el pick de la tanda anterior (reportado por Matías,
        # 2026-08-11: mismo título 2 veces seguidas). Si el pool es tan chico
        # que ni así llega a 6, un segundo intento suelta esa exclusión
        # también — mejor repetir algo viejo que mostrar menos de 6 picks.
        hard_exclusions = frozenset(extra_seen) | frozenset(item["title"] for item in watched)
        last_batch = frozenset(db.get_last_session_titles(user["id"]))
        relaxed = _score(candidates, hard_exclusions | last_batch, 6)

        existing = {item.title.casefold() for item in response.recommendations}
        for item in relaxed.recommendations:
            if item.title.casefold() not in existing:
                response.recommendations.append(item)
                existing.add(item.title.casefold())
                filled_with_old = True
            if len(response.recommendations) == 6:
                break

        if len(response.recommendations) < 6:
            fully_relaxed = _score(candidates, hard_exclusions, 6)
            for item in fully_relaxed.recommendations:
                if item.title.casefold() not in existing:
                    response.recommendations.append(item)
                    existing.add(item.title.casefold())
                    filled_with_old = True
                if len(response.recommendations) == 6:
                    break

    # el pool heurístico ANTES del LLM: todos sus picks ya pasan el piso
    # (_score corre con min_score=MIN_MATCH_SCORE) y vienen ordenados por
    # score. Es de acá que se repone lo que el filtro de abajo descarte —
    # la llamada al LLM pisa `response`, así que hay que guardarlo antes.
    pre_llm_picks = list(response.recommendations)
    # el match_score que puntuó el MOTOR, por título. Es el que se muestra: ver
    # la restauración más abajo.
    engine_scores = {rec.title.casefold(): rec.match_score for rec in pre_llm_picks}

    refined = False
    if refine and not use_llm:
        logger.warning("LLM refine skipped: sin proveedor configurado o cupo diario del usuario agotado.")
    elif use_llm:
        try:
            # predict_fit preserves the chosen set. refine_recommendations is
            # allowed to drop candidates, so after a fallback fill it could
            # discard every genuinely new title in favor of old high scorers.
            # audience_note no viaja a predict_fit: ese camino (filled_with_old)
            # necesita already_recommended no vacío, y /recommend/together corre
            # ephemeral=True -> already_recommended siempre vacío -> nunca se toma.
            # Llamada sin el 5to argumento cuando no hace falta (todo excepto
            # /together): así los mocks existentes de refine_recommendations en
            # los tests, con firma de 4 parámetros, no se rompen.
            response = (
                llm_client.predict_fit(user["id"], ratings, response, lang, for_you=True)
                if filled_with_old
                else (
                    llm_client.refine_recommendations(ratings, mood, response, lang, audience_note)
                    if audience_note
                    else llm_client.refine_recommendations(ratings, mood, response, lang)
                )
            )
            refined = True
        except llm_client.LlmError as exc:
            logger.warning("LLM refine failed, falling back to heuristic why: %s", exc)

    # El match_score que se MUESTRA es el del MOTOR, no el del LLM, y se restaura
    # ACÁ, ANTES del piso, a propósito.
    #
    # Por qué el del motor (Matías, 2026-08-07, comparando dos tandas seguidas):
    # el LLM puntúa de nuevo en cada llamada, así que el mismo título daba 71%
    # en una tanda y 78% en la siguiente sin que cambiara nada. Dos tandas son
    # dos opiniones independientes: sus números no están en la misma escala. El
    # del motor es estable y comparable. Acotado a /recommend: /weekly y el
    # buscador siguen mostrando el número del LLM (set fijo y cacheado, no hay
    # dos llamadas que comparar; ahí el LLM estima donde el motor no tiene
    # evidencia, match_score=50 = "Match desconocido").
    #
    # Por qué ANTES del piso (Matías, 2026-08-23: 4/6 con badge heurístico):
    # el piso de MIN_MATCH_SCORE es un invariante de /recommend, pero filtrar
    # por el score TRANSITORIO del LLM tiraba picks que el LLM SÍ había explicado
    # y puntuó 51-59, que volvían como relleno heurístico perdiendo el "why" —
    # y encima ese número nunca se muestra. El motor ya garantiza >=60 para todo
    # lo que eligió, así que aplicar el piso sobre el score real mantiene el
    # invariante (nada se muestra <60) sin descartar explicaciones válidas.
    restored = [
        rec.model_copy(update={"match_score": engine_scores[key]})
        if (key := rec.title.casefold()) in engine_scores
        else rec
        for rec in response.recommendations
    ]
    strong = [rec for rec in restored if rec.match_score >= MIN_MATCH_SCORE]

    # ...y REPONER lo que se descartó. Filtrar sin reponer era la mitad del
    # trabajo: el LLM le pone su propio match_score a cada pick que elige, así
    # que un título que el heurístico había puntuado >=60 puede volver en 55 y
    # desaparecer, dejando la tanda en 4 (reportado por Matías con captura,
    # 2026-08-07: picks=4 con 65/70/75/85). Los candidatos del pool heurístico
    # que el LLM no eligió siguen estando por encima del piso, así que la
    # tanda vuelve a 6 sin bajar la vara. Quedan con `refined=False`, que es
    # justo lo que el frontend usa para marcar los picks sin voz del LLM.
    if len(strong) < 6:
        dropped = len(response.recommendations) - len(strong)
        chosen = {rec.title.casefold() for rec in strong}
        for rec in pre_llm_picks:
            if len(strong) == 6:
                break
            if rec.title.casefold() in chosen or rec.match_score < MIN_MATCH_SCORE:
                continue
            strong.append(rec)
            chosen.add(rec.title.casefold())
        logger.info(
            "Match floor dropped %d pick(s) below %d; refilled the batch to %d",
            dropped,
            MIN_MATCH_SCORE,
            len(strong),
        )

    response.recommendations = strong[:6]

    session_id = None
    if ephemeral:
        for index, item in enumerate(response.recommendations, start=1):
            item.id = -index
    else:
        session_id = db.create_recommendation_session(user["id"], mood, response.taste_summary)
        inserted_ids = db.save_recommendations(
            session_id,
            user["id"],
            mood,
            [item.model_dump() for item in response.recommendations],
        )
        for item, new_id in zip(response.recommendations, inserted_ids):
            item.id = new_id

    response.discarded_rows = discarded_rows
    response.session_id = session_id
    response.refined = refined
    response.ephemeral = ephemeral
    logger.info(
        "recommend done user=%s mode=%s kind=%s personalized=%s llm=%s refined=%s picks=%d emb=%s discarded_rows=%d",
        user["id"],
        mode,
        kind_filter,
        bool(profile),
        llm_client.is_configured(),
        refined,
        len(response.recommendations),
        embedding_coverage,
        discarded_rows,
    )
    return response


@app.post("/recommend/zip", response_model=RecommendResponse)
def recommend_titles_from_zip(
    mood: str = Form("", max_length=100),
    mode: str = Form("profile"),
    kind_filter: str = Form("both"),
    genres: str = Form("", max_length=500),
    refine: str = Form("1"),
    file: UploadFile = File(...),
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    _validate_recommend_params(mode, kind_filter, lang)
    _validate_recommend_genres(mode, genres, lang)

    if not (file.filename or "").lower().endswith(".zip"):
        raise HTTPException(status_code=400, detail=errors.msg("not_a_zip", lang))

    # def y no async: lo de abajo bloquea varios segundos (TMDb, base, LLM) y
    # adentro de un async def congelaba el servidor entero, /health incluido
    data = file.file.read(MAX_ZIP_SIZE + 1)
    if len(data) > MAX_ZIP_SIZE:
        raise HTTPException(status_code=400, detail=errors.msg("zip_too_big", lang))

    try:
        ratings, extra_seen, discarded_rows = letterboxd_zip.parse_letterboxd_zip(data)
    except letterboxd_zip.ZipParseError as exc:
        detail = str(exc) if lang == "es" else errors.msg("zip_unreadable", lang)
        raise HTTPException(status_code=400, detail=detail) from exc

    # persist this import's watchlist so "watchlist" mode (this request or a
    # later one) has it. Only overwrite when non-empty, so an export missing
    # the file — or an emptied list — doesn't silently wipe a good one.
    watchlist_titles = letterboxd_zip.parse_watchlist_titles(data)
    if watchlist_titles:
        db.save_watchlist_items(user["id"], watchlist_titles)

    return _finish_recommend(
        ratings, extra_seen, mood, mode, kind_filter, genres, user, discarded_rows,
        refine=_refine_enabled(refine), lang=lang,
    )


@app.post("/recommend/letterboxd", response_model=RecommendResponse)
def recommend_titles_from_letterboxd(
    username: str = Form(...),
    mood: str = Form("", max_length=100),
    mode: str = Form("profile"),
    kind_filter: str = Form("both"),
    genres: str = Form("", max_length=500),
    refine: str = Form("1"),
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    _validate_recommend_params(mode, kind_filter, lang)
    _validate_recommend_genres(mode, genres, lang)

    try:
        ratings, extra_seen = letterboxd_scrape.fetch_letterboxd_diary(username)
    except letterboxd_scrape.ScrapeError as exc:
        detail = str(exc) if lang == "es" else errors.msg("letterboxd_unavailable", lang)
        raise HTTPException(status_code=400, detail=detail) from exc

    # Pedido de Matías (2026-07-31): "capaz le estás mostrando la página a algún
    # amigo y pone su usuario y te cambia todos tus ratings de Butaca".
    # Importar persiste al perfil, así que el username tiene dueño: el primero
    # que se usa queda registrado como tuyo, y cualquier otro genera
    # recomendaciones sin guardar nada (persist=False).
    stored_username = (user["letterboxd_username"] or "").strip().lower()
    requested_username = username.strip().lower()
    if not stored_username:
        db.set_letterboxd_username(user["id"], username)
    is_own_account = not stored_username or stored_username == requested_username

    return _finish_recommend(
        ratings, extra_seen, mood, mode, kind_filter, genres, user,
        refine=_refine_enabled(refine) if is_own_account else True,
        persist=is_own_account,
        ephemeral=not is_own_account,
        lang=lang,
    )


@app.post("/recommend/together", response_model=RecommendResponse)
def recommend_titles_together(
    friend_username: str = Form(...),
    mood: str = Form("", max_length=100),
    kind_filter: str = Form("both"),
    refine: str = Form("1"),
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    """«¿Qué vemos juntos?»: picks para DOS, mezclando el historial del usuario
    logueado con el diario público de Letterboxd de un amigo.

    El amigo NO necesita cuenta de Butaca: su diario ya es público y el
    proyecto ya sabe leerlo (el mismo `fetch_letterboxd_diary` del import por
    username), así que inventar un flujo de invitaciones sería trabajo de más
    para llegar exactamente a los mismos datos.

    persist=False + ephemeral=True es el punto delicado de todo esto: los
    ratings del amigo son datos de OTRA persona y contaminarían el perfil de
    gusto del usuario para siempre. persist=False no los escribe en
    `rated_items`; ephemeral=True evita el `save_taste_profile` y la sesión
    persistida, y de paso hace que `watched` (la base de la exclusión) sea la
    lista mergeada de los dos en vez de solo el historial del usuario — que es
    justo lo que hace falta para que ningún pick sea algo que el amigo ya vio.

    `friend_username` acepta DOS cosas, en este orden (pedido de Matías,
    2026-08-12): si existe una cuenta de Butaca con ese username Y esa cuenta
    activó `allow_together`, se usa su perfil real (sin necesitar Letterboxd
    de ninguno de los dos lados). Si no hay cuenta de Butaca con ese nombre,
    cae al camino de siempre: username público de Letterboxd. El toggle
    existe porque, a diferencia de un diario de Letterboxd (público por
    elección del usuario en OTRA plataforma), un username de Butaca no es
    información pública por defecto.
    """
    # sin `mode`/`genres` a propósito: acá la pregunta es "¿qué vemos hoy?", y
    # los otros modos (watchlist, géneros elegidos a mano) son de una sola
    # persona. "profile" es el que usa el gusto mergeado.
    _validate_recommend_params("profile", kind_filter, lang)

    friend_name = friend_username.strip()
    friend_account = db.get_user_by_username(friend_name)
    if friend_account is not None and friend_account["id"] == user["id"]:
        raise HTTPException(status_code=400, detail=errors.msg("friend_is_yourself", lang))
    # Con cuenta pero sin permiso NO se corta acá: mucha gente usa el mismo nombre
    # en los dos sitios, y su diario de Letterboxd es público igual. Antes el error
    # le sugería "probá con su usuario de Letterboxd", que era el que ya había puesto.
    if friend_account is not None and friend_account["allow_together"]:
        friend_ratings = _rebuild_ratings(friend_account["id"])
        # "vista sin puntuar" del lado Butaca: el mismo feedback status="seen"
        # que ya usa recommend() para el propio usuario (ver db.get_feedback_signals)
        friend_seen = set(
            db.get_feedback_signals(friend_account["id"])["seen_titles"]
        ) | db.get_seen_titles(friend_account["id"])
    else:
        try:
            friend_ratings, friend_seen = letterboxd_scrape.fetch_letterboxd_diary(friend_name)
        except letterboxd_scrape.ScrapeError as exc:
            # el texto del ScrapeError está hardcodeado en español; lo que ve el
            # usuario tiene que seguir el Accept-Language como todo el resto
            key = "friend_diary_unavailable" if friend_account is None else "friend_not_available"
            raise HTTPException(
                status_code=400, detail=errors.msg(key, lang, name=friend_name)
            ) from exc

    if not friend_ratings:
        raise HTTPException(
            status_code=400,
            detail=errors.msg("friend_no_ratings", lang, name=friend_name),
        )

    own_ratings = _rebuild_ratings(user["id"])
    if not own_ratings:
        raise HTTPException(status_code=400, detail=errors.msg("no_saved_profile", lang))

    # Merge por título normalizado, quedándose con el puntaje MÁS BAJO de los
    # dos: para ver algo juntos manda el que menos lo disfrutó. Si a uno le
    # encantó y al otro no, ese gusto compartido no existe y no debería
    # arrastrar la tanda entera hacia ese lado.
    merged: dict[str, RatedItem] = {}
    for item in own_ratings + friend_ratings:
        key = item.title.strip().lower()
        current = merged.get(key)
        if current is None or item.rating < current.rating:
            merged[key] = item

    return _finish_recommend(
        list(merged.values()),
        # lo que cualquiera de los dos vio sin puntuar: no llega por `ratings`,
        # así que sin esto podría salir recomendado algo ya visto
        set(friend_seen)
        | db.get_seen_titles(user["id"])
        | set(db.get_feedback_signals(user["id"])["seen_titles"]),
        mood,
        "profile",
        kind_filter,
        "",
        user,
        refine=_refine_enabled(refine),
        persist=False,
        ephemeral=True,
        lang=lang,
        # lang ya viene normalizado ("es"/"en") por errors.request_lang
        audience_note=llm_client.TOGETHER_NOTE_BY_LANG[lang],
    )


@app.get("/onboarding/titles", response_model=OnboardingTitlesResponse)
def onboarding_titles_endpoint(
    user: sqlite3.Row = Depends(auth.get_current_user),
) -> OnboardingTitlesResponse:
    """Títulos semilla para un usuario sin Letterboxd, mezclados con
    cualquier título que ya haya puntuado antes (de cualquier fuente, no solo
    modo manual) para que vuelva y vea sus propias puntuaciones precargadas y
    editables — reemplaza el banner "Usar mi perfil", que era todo o nada:
    una vez usado no dejaba sumar títulos nuevos ni cambiar los ya puntuados.
    Posters/ids se resuelven contra TMDb en paralelo (mismo patrón que
    _watchlist_candidates); sin TMDb key degradan a title/year solo
    (poster_path=None)."""
    seeds = onboarding_titles.ONBOARDING_TITLES
    watched = db.get_watched_items(user["id"])
    rating_by_title = {
        item["title"].strip().lower(): (item["rating"], item.get("source", "import"))
        for item in watched
    }

    seed_keys = {seed["title"].strip().lower() for seed in seeds}
    # títulos puntuados que no están en la lista semilla (sumados a mano en
    # una sesión anterior vía /onboarding/search, o traídos de un zip/username
    # previo): sin año curado, se resuelven contra TMDb por título solo, mismo
    # best-effort que search_title ya usa en el resto del proyecto
    # Solo los más recientes: con un historial importado eran miles de búsquedas
    # (2.500 puntajes, ~50s) para una grilla que nadie recorre entera.
    extra = [
        {
            "title": item["title"], "year": item["year"],
            "tmdb_id": item["tmdb_id"], "kind": item["kind"],
            "rating": item["rating"], "source": item["source"],
        }
        for item in watched
        if item["title"].strip().lower() not in seed_keys
    ][:ONBOARDING_EXTRA_CAP]
    entries = seeds + extra

    matches: list[dict | None] = [None] * len(entries)
    if tmdb_client.is_configured():
        def _match(entry: dict) -> dict | None:
            try:
                # el año curado fija la película exacta — sin él, "Toy Story"
                # resolvía al Toy Story 5 en cartelera, no al de 1995
                if "kind" in entry:
                    return taste_profile.resolve_title(
                        entry["title"], entry["kind"], entry["tmdb_id"], entry["year"]
                    )
                return tmdb_client.search_title(entry["title"], entry["year"])
            except tmdb_client.TmdbError:
                return None

        with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
            matches = list(pool.map(_match, entries))

    titles = []
    for entry, match in zip(entries, matches):
        match = match or {}
        rating, source = (
            (entry["rating"], entry["source"])
            if "rating" in entry
            else rating_by_title.get(entry["title"].strip().lower(), (None, None))
        )
        titles.append(
            OnboardingTitle(
                title=entry["title"],
                year=entry["year"] or match.get("year") or 0,
                kind=entry.get("kind") or match.get("kind") or "movie",
                tmdb_id=entry.get("tmdb_id") or match.get("tmdb_id"),
                poster_path=match.get("poster_path"),
                rating=rating,
                rating_source=source,
            )
        )
    return OnboardingTitlesResponse(titles=titles)


@app.get("/onboarding/search", response_model=OnboardingTitlesResponse)
def onboarding_search_endpoint(
    q: str,
    user: sqlite3.Row = Depends(auth.get_current_user),
) -> OnboardingTitlesResponse:
    """Search TMDb for a film the user has seen but that isn't in the seed
    list, so they can add it to their onboarding ratings. Degrades to an empty
    list without a TMDb key or on any TMDb hiccup — a failed search must not
    block onboarding."""
    if len(q.strip()) < 2 or not tmdb_client.is_configured():
        return OnboardingTitlesResponse(titles=[])
    try:
        results = tmdb_client.search_titles(q)
    except tmdb_client.TmdbError:
        return OnboardingTitlesResponse(titles=[])
    return OnboardingTitlesResponse(titles=[OnboardingTitle(**r) for r in results])


def _unwatched_candidate_pool(user_id: int, count: int, extra_exclude: set[str] = frozenset()) -> list[dict]:
    """Tanda random de títulos sin puntuar, dicts crudos con shape de TMDb
    (title/year/kind/tmdb_id/poster_path). Sale de title_clusters (la
    muestra clusterizada de la Fase 4, variada por construcción) en vez de
    discover por popularidad — mismo motivo que la semilla de vibras:
    discover ordenado por popularidad muestra siempre los mismos
    blockbusters. Se completa con onboarding_titles.py si el cluster no
    alcanza (usuario con casi todo puntuado, o title_clusters vacío/sin
    correr la Fase 4 en este ambiente). Compartido por /titles/swipe-batch y
    el juego "¿cuál te gustó más?"."""
    if not tmdb_client.is_configured():
        return []

    watched_titles = {item["title"].strip().lower() for item in db.get_watched_items(user_id)}
    # la watchlist también se excluye: un título que el usuario ya marcó como
    # "La quiero ver" no tiene que volver a aparecer preguntándole si lo vio
    # (2026-08-07). No está en get_watched_items porque no lo vio ni lo puntuó.
    watchlisted = {title.strip().lower() for title in db.get_watchlist_items(user_id)}
    seen_titles = watched_titles | watchlisted | extra_exclude

    def _resolve_by_id(key: tuple[int, str]) -> dict | None:
        try:
            return tmdb_client.fetch_title_by_id(key[0], kind=key[1])
        except tmdb_client.TmdbError:
            return None

    cluster_keys = db.get_random_cluster_keys(count * SWIPE_CLUSTER_OVERSAMPLE)
    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        resolved = list(pool.map(_resolve_by_id, cluster_keys))

    picked = []
    for item in resolved:
        if not item:
            continue
        key = item["title"].strip().lower()
        if key in seen_titles:
            continue
        seen_titles.add(key)
        picked.append(item)

    if len(picked) < count:
        extra_seed = [t for t in onboarding_titles.ONBOARDING_TITLES if t["title"].strip().lower() not in seen_titles]

        def _match_curated(entry: dict) -> dict | None:
            try:
                return tmdb_client.search_title(entry["title"], entry.get("year"))
            except tmdb_client.TmdbError:
                return None

        with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
            extra_resolved = list(pool.map(_match_curated, extra_seed))
        for item in extra_resolved:
            if not item:
                continue
            key = item["title"].strip().lower()
            if key in seen_titles:
                continue
            seen_titles.add(key)
            picked.append(item)

    random.shuffle(picked)
    return picked[:count]


SWIPE_KINDS = {"movie": ("movie",), "series": ("series",), "both": ("movie", "series")}


def _swipe_popular_pool(user_id: int, count: int, kinds: tuple[str, ...] = ("movie", "series")) -> list[dict]:
    """Populares real de TMDb para "puntuar más" -- rediseñado 2026-08-03 a
    pedido de Matías: la idea es que el usuario reconozca algo popular que
    vio y quizás se olvidó de anotar, no descubrir algo de nicho (por eso
    populares reales, no la muestra clusterizada de vibras). Excluye lo ya
    visto Y lo ya ofrecido en una tanda anterior (`swipe_asked_titles`) para
    que la próxima tanda rote de verdad. `kinds` filtra movie/series/ambos
    -- default ambos, pero el catálogo popular de TMDb devuelve series con
    mucha más frecuencia sin solaparse con lo que la gente puntúa en
    Letterboxd (movie-only), así que sin filtro la tanda queda dominada por
    series (bug real reportado 2026-08-03).

    Retoma desde `swipe_pool_cursor` por kind en vez de arrancar siempre en
    la página 1: para un usuario con historial grande, rescanear desde cero
    cada vez significaba una llamada cada vez más lenta y, al llegar al
    tope de páginas, un muro permanente sin salida -- "esto no puede pasar"
    (bug real reportado por Matías, 2026-08-03)."""
    if not tmdb_client.is_configured():
        return []
    watched_titles = {item["title"].strip().lower() for item in db.get_watched_items(user_id)}
    seen_titles = watched_titles | db.get_swipe_asked_titles(user_id)

    cursors = {kind: db.get_swipe_pool_cursor(user_id, kind) for kind in kinds}
    picked: list[dict] = []
    # cada formato junta su parte por separado: turnándose por página, la primera
    # (películas) llenaba sola la tanda y "ambas" nunca mostraba una serie
    for index, kind in enumerate(kinds):
        quota = count // len(kinds) + (1 if index < count % len(kinds) else 0)
        chosen: list[dict] = []
        for _ in range(SWIPE_POPULAR_MAX_PAGES):
            try:
                results = tmdb_client.fetch_popular_titles(kind, cursors[kind])
            except tmdb_client.TmdbError:
                break
            fresh = []
            for item in results:
                key = item["title"].strip().lower()
                if key not in seen_titles:
                    seen_titles.add(key)
                    fresh.append(item)
            room = quota - len(chosen)
            chosen += fresh[:room]
            if len(fresh) > room:
                # sobró algo de esta página: el cursor se queda y la próxima tanda
                # la termina (lo ya ofrecido lo saltea swipe_asked_titles)
                break
            cursors[kind] += 1
            if len(chosen) >= quota:
                break
        picked += chosen
        db.set_swipe_pool_cursor(user_id, kind, cursors[kind])
    if len(kinds) > 1:
        by_kind = [[item for item in picked if item["kind"] == kind] for kind in kinds]
        picked = [item for pair in zip_longest(*by_kind) for item in pair if item is not None]
    return picked


@app.get("/titles/swipe-batch", response_model=OnboardingTitlesResponse)
def swipe_batch(
    kind: str = "movie",
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> OnboardingTitlesResponse:
    """Tanda de títulos MUY POPULARES sin puntuar para la sección de swipe
    "marcá lo que viste" (idea de Matías, 2026-08-02): un lugar donde volver
    cuando quiera y sumar de a poco, sin depender del onboarding (una vez) o
    un reimport de Letterboxd. Cada título devuelto queda registrado como
    "ya ofrecido" -- la próxima tanda nunca lo repite, la hayas puntuado o
    marcado "no la vi". `kind` filtra movie/series/both (default movie:
    piden mayormente puntuar películas)."""
    if kind not in SWIPE_KINDS:
        raise HTTPException(status_code=400, detail=errors.msg("invalid_kind", lang))
    picked = _swipe_popular_pool(user["id"], SWIPE_BATCH_SIZE, SWIPE_KINDS[kind])
    titles = [
        OnboardingTitle(
            title=item["title"],
            year=item.get("year") or 0,
            kind=item.get("kind") or "movie",
            tmdb_id=item.get("tmdb_id"),
            poster_path=item.get("poster_path"),
        )
        for item in picked
    ]
    if titles:
        db.record_swipe_asked_titles(user["id"], [t.title for t in titles])
    return OnboardingTitlesResponse(titles=titles)


def _resolve_watched_title(row: dict) -> dict | None:
    """rated_items guarda title/tmdb_id/kind -- year/poster se resuelven contra
    TMDb al vuelo (mismo patrón que /onboarding/titles). El kind es clave: los
    ids de movie y TV en TMDb son espacios separados, así que resolver una
    serie contra /movie/<id> devuelve una peli random (bug real 2026-08)."""
    try:
        return taste_profile.resolve_title(
            row["title"], row.get("kind") or "movie", row.get("tmdb_id"), row.get("year")
        )
    except tmdb_client.TmdbError:
        return None


# "¿Cuál te gustó más?": NO exige el mismo rating (rediseño 2026-08-29, pedido
# de Matías). El rating no es la preferencia actual: podés preferir una peli que
# puntuaste MÁS BAJO (ej. La Odisea > Toy Story) por el tipo de cine que hoy te
# gusta. Comparás dos que te gustaron, de distinto puntaje o género, y esa
# elección alimenta el scoring (ver _pairwise_preference_tags), no solo el "why".
# Antes solo empataba por rating exacto → se agotaba en pocas rondas ("solo 5").
# Ahora el pool es "todo lo que te gustó del mismo kind" → prácticamente ilimitado.
# Se restringe a rating >= PAIRWISE_MIN_RATING (no tiene sentido comparar dos que
# te dieron igual de mal) y al MISMO kind (nunca serie vs peli, bug 2026-08).
PAIRWISE_MIN_RATING = 3.5


def _pairwise_pair(user_id: int) -> tuple[dict, dict] | tuple[None, None]:
    liked = [
        item for item in db.get_watched_items(user_id)
        if item["rating"] >= PAIRWISE_MIN_RATING
    ]
    by_kind: dict[str, list[dict]] = {}
    for item in liked:
        by_kind.setdefault(item.get("kind") or "movie", []).append(item)
    groups = [group for group in by_kind.values() if len(group) >= 2]
    if not groups:
        return None, None
    a, b = random.sample(random.choice(groups), 2)
    return a, b


@app.get("/games/pairwise", response_model=PairwiseMatchResponse)
def pairwise_match(user: sqlite3.Row = Depends(auth.get_current_user)) -> PairwiseMatchResponse:
    """Un par de títulos del MISMO kind que al usuario le gustaron (rating alto,
    no necesariamente igual), para el juego "¿cuál te gustó más?". None en
    cualquiera de los dos lados si no tiene 2 títulos que le hayan gustado del
    mismo kind -- el frontend lo trata igual que un pool agotado."""
    if not tmdb_client.is_configured():
        return PairwiseMatchResponse()
    row_a, row_b = _pairwise_pair(user["id"])
    if row_a is None or row_b is None:
        return PairwiseMatchResponse()
    resolved_a, resolved_b = _resolve_watched_title(row_a), _resolve_watched_title(row_b)
    if not resolved_a or not resolved_b:
        return PairwiseMatchResponse()

    def _to_option(row: dict, resolved: dict) -> OnboardingTitle:
        return OnboardingTitle(
            title=row["title"],
            year=resolved.get("year") or 0,
            kind=resolved.get("kind") or "movie",
            tmdb_id=resolved.get("tmdb_id") or row.get("tmdb_id"),
            poster_path=resolved.get("poster_path"),
        )

    return PairwiseMatchResponse(left=_to_option(row_a, resolved_a), right=_to_option(row_b, resolved_b))


@app.post("/games/pairwise/choose", status_code=201)
def pairwise_choose(
    payload: PairwiseChoiceRequest, user: sqlite3.Row = Depends(auth.get_current_user)
) -> dict[str, str]:
    """El ganador ya tiene un rating real -- los dos títulos vienen del
    propio historial del usuario, no se inventa un rating nuevo. Se guarda
    como preferencia relativa (pairwise_preferences), que
    recommender._find_reference_title usa para desempatar entre "amados"
    con el mismo rating al elegir a cuál citar en el "why"."""
    db.record_pairwise_preference(user["id"], payload.winner_title, payload.loser_title)
    return {"status": "recorded"}


def _year_trivia_question(
    subject: dict, others: list[dict], lang: str = "es"
) -> TriviaQuestion | None:
    distractor_years = sorted(
        {item["year"] for item in others if item.get("year") and item["year"] != subject.get("year")},
        # más difícil que un distractor cualquiera: los años más CERCANOS al
        # real (pedido de Matías, 2026-08-03: "tendría que haber preguntas
        # más difíciles") no se pueden descartar por ser obviamente lejanos.
        key=lambda year: abs(year - subject["year"]),
    )
    if not subject.get("year") or len(distractor_years) < TRIVIA_OPTION_COUNT - 1:
        return None
    options = [str(subject["year"])] + [str(y) for y in distractor_years[: TRIVIA_OPTION_COUNT - 1]]
    random.shuffle(options)
    return TriviaQuestion(
        title=subject["title"],
        poster_path=subject.get("poster_path"),
        question=errors.msg("trivia_year", lang, title=subject["title"]),
        options=options,
        correct_answer=str(subject["year"]),
    )


def _director_trivia_question(
    subject: dict, others: list[dict], lang: str = "es"
) -> TriviaQuestion | None:
    def _director_of(item: dict) -> str | None:
        try:
            return tmdb_client.fetch_taste_credits(item["tmdb_id"], kind=item.get("kind", "movie")).get("director")
        except tmdb_client.TmdbError:
            return None

    correct = _director_of(subject) if subject.get("tmdb_id") else None
    if not correct:
        return None

    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        other_directors = list(pool.map(_director_of, others))
    distractors = {d for d in other_directors if d and d != correct}
    if len(distractors) < TRIVIA_OPTION_COUNT - 1:
        return None

    options = [correct] + list(distractors)[: TRIVIA_OPTION_COUNT - 1]
    random.shuffle(options)
    return TriviaQuestion(
        title=subject["title"],
        poster_path=subject.get("poster_path"),
        question=errors.msg("trivia_director", lang, title=subject["title"]),
        options=options,
        correct_answer=correct,
    )


def _actor_trivia_question(
    subject: dict, others: list[dict], lang: str = "es"
) -> TriviaQuestion | None:
    """Más centrada en la propia película que año/director (pedido de
    Matías, 2026-08-03) -- hay que reconocer el reparto, no solo un dato de
    ficha técnica."""

    def _actors_of(item: dict) -> list[str]:
        try:
            return tmdb_client.fetch_taste_credits(item["tmdb_id"], kind=item.get("kind", "movie")).get("actors") or []
        except tmdb_client.TmdbError:
            return []

    subject_actors = _actors_of(subject) if subject.get("tmdb_id") else []
    if not subject_actors:
        return None
    correct = subject_actors[0]

    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        other_actors = list(pool.map(_actors_of, others))
    # se excluye TODO el reparto propio, no solo `correct`: un distractor que
    # también actuó en la película sería, sin querer, otra respuesta válida.
    distractors = {a for actors in other_actors for a in actors} - set(subject_actors)
    if len(distractors) < TRIVIA_OPTION_COUNT - 1:
        return None

    options = [correct] + list(distractors)[: TRIVIA_OPTION_COUNT - 1]
    random.shuffle(options)
    return TriviaQuestion(
        title=subject["title"],
        poster_path=subject.get("poster_path"),
        question=errors.msg("trivia_actor", lang, title=subject["title"]),
        options=options,
        correct_answer=correct,
    )


TRIVIA_BUILDERS = (_year_trivia_question, _director_trivia_question, _actor_trivia_question)


def _build_trivia_question(user_id: int, lang: str = "es") -> TriviaQuestion | None:
    """Puro entretenimiento (Matías la pidió sabiendo que no genera señal de
    gusto, a diferencia de "¿cuál te gustó más?"). El título preguntado
    (subject) sale del propio historial visto del usuario -- reconocer algo
    que viste es lo que hace la trivia entretenida, a diferencia de adivinar
    sobre una película cualquiera (pedido de Matías, 2026-08-03). Los
    distractores sí pueden ser de cualquier película real (confirmado por
    Matías), así que salen del pool general de _unwatched_candidate_pool.
    Se reintenta con un subject/pool nuevos en cada intento en vez de fallar
    en silencio ante una combinación puntual sin distractores suficientes."""
    watched = db.get_watched_items(user_id)
    if not watched:
        return None
    for _ in range(TRIVIA_ATTEMPTS):
        subject_row = random.choice(watched)
        subject = _resolve_watched_title(subject_row)
        if not subject or not subject.get("year"):
            continue
        others = _unwatched_candidate_pool(user_id, TRIVIA_OPTION_COUNT + 2)
        if len(others) < TRIVIA_OPTION_COUNT - 1:
            continue
        question = random.choice(TRIVIA_BUILDERS)(subject, others, lang)
        if question is not None:
            return question
    return None


@app.get("/games/trivia", response_model=TriviaQuestion | None)
def trivia_question(
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> TriviaQuestion | None:
    """Trivia de año/director/actor sobre un título que el usuario YA vio,
    con distractores de cualquier película real. None cuando no se pudo
    armar una pregunta con distractores suficientes (historial muy chico) --
    el frontend lo trata igual que el pool agotado del pairwise, ofreciendo
    reintentar."""
    return _build_trivia_question(user["id"], lang)


@app.post("/recommend/manual", response_model=RecommendResponse)
def recommend_titles_manual(
    payload: ManualRecommendRequest,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    """Onboarding without Letterboxd: the user rated a handful of seed titles
    by hand. Build RatedItems and hand off to the shared _finish_recommend."""
    _validate_recommend_params(payload.mode, payload.kind_filter, lang)
    _validate_recommend_genres(payload.mode, payload.genres, lang)

    if len(payload.ratings) < MIN_MANUAL_RATINGS:
        raise HTTPException(
            status_code=400,
            detail=errors.msg("not_enough_ratings", lang, n=MIN_MANUAL_RATINGS),
        )

    ratings = [
        RatedItem(
            title=item.title, rating=item.rating, source="star", kind=item.kind,
            tmdb_id=item.tmdb_id, year=item.year,
        )
        for item in payload.ratings
    ]
    # every rated title is one the user has seen — never recommend it back
    extra_seen = {item.title for item in ratings}

    return _finish_recommend(
        ratings,
        extra_seen,
        payload.mood,
        payload.mode,
        payload.kind_filter,
        payload.genres,
        user,
        refine=payload.refine,
        lang=lang,
    )


@app.post("/recommend/profile", response_model=RecommendResponse)
def recommend_titles_from_profile(
    payload: ProfileRecommendRequest,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    """Regenerar picks con el perfil ya guardado, sin pedir la fuente de
    nuevo — feedback: los usuarios de modo manual tenían que re-puntuar las
    mismas pelis cada vez que volvían, aunque el perfil ya estaba guardado."""
    _validate_recommend_params(payload.mode, payload.kind_filter, lang)
    _validate_recommend_genres(payload.mode, payload.genres, lang)

    ratings = _rebuild_ratings(user["id"])
    if len(ratings) < MIN_MANUAL_RATINGS:
        raise HTTPException(
            status_code=400,
            detail=errors.msg("no_saved_profile", lang),
        )

    return _finish_recommend(
        ratings, set(), payload.mood, payload.mode, payload.kind_filter, payload.genres,
        user, refine=payload.refine, persist=False, lang=lang,
    )


def _fill_directors(recommendations: list[Recommendation]) -> None:
    """El director no se guarda con el pick y sin él el LLM lo adivina. Casi
    siempre sale del caché que dejó armar la tanda, segundos antes."""

    def _fill(rec: Recommendation) -> None:
        try:
            rec.director = tmdb_client.fetch_taste_credits(rec.tmdb_id).get("director")
        except tmdb_client.TmdbError as exc:
            logger.info("Sin director para %s: %s", rec.title, exc)

    missing = [r for r in recommendations if r.kind == "movie" and r.tmdb_id and not r.director]
    with ThreadPoolExecutor(max_workers=taste_profile.MATCH_WORKERS) as pool:
        list(pool.map(_fill, missing))


@app.post("/recommend/sessions/{session_id}/refine", response_model=RecommendResponse)
def refine_session(
    session_id: int,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> RecommendResponse:
    """Second half of progressive rendering: re-run the LLM over a session's
    already-served heuristic picks and persist the rewritten reasons. Returns
    refined=False (200, not an error) when the LLM isn't configured or fails,
    so the frontend just keeps the heuristic text.

    Usa predict_fit y NO refine_recommendations aunque el nombre diga "refine":
    los picks de esta sesión YA se le mostraron al usuario, así que la tarea es
    opinar sobre un set fijo, no elegir de un pool. refine_recommendations
    elige y descarta — devolvía menos picks de los que la sesión tenía, y los
    que no cubría se quedaban con el why heurístico persistido para siempre.
    Eso es lo que Matías vio en "Current picks" de la home (2026-07-31): 1 de 3
    con voz del LLM y 2 con el texto genérico del motor."""
    session = db.get_recommendation_session(session_id, user["id"])
    if session is None:
        raise HTTPException(status_code=404, detail=errors.msg("session_not_found", lang))

    rec_rows = db.get_session_recommendations(session_id, user["id"])
    recommendations = [Recommendation(**row) for row in rec_rows]
    heuristic = RecommendResponse(
        taste_summary=session["taste_summary"],
        recommendations=recommendations,
        session_id=session_id,
    )

    if not llm_client.is_configured():
        logger.warning("Session refine skipped: no hay proveedor LLM configurado (GROQ_API_KEY / NVIDIA_API_KEY).")
        return heuristic
    if not recommendations or not _llm_allowed(user["id"]):
        return heuristic

    _fill_directors(recommendations)
    try:
        refined = llm_client.predict_fit(
            user["id"], _rebuild_ratings(user["id"]), heuristic, lang, for_you=True
        )
    except llm_client.LlmError as exc:
        logger.warning("Session refine failed, returning heuristic: %s", exc)
        return heuristic

    engine_scores = {rec.id: rec.match_score for rec in recommendations if rec.id is not None}
    refined.recommendations = [
        rec.model_copy(update={"match_score": engine_scores[rec.id]})
        if rec.id in engine_scores else rec
        for rec in refined.recommendations
    ]

    db.update_session_refinement(
        session_id,
        refined.taste_summary,
        [(rec.id, rec.why, rec.refined) for rec in refined.recommendations if rec.id is not None],
    )
    refined.session_id = session_id
    refined.refined = True
    return refined


@app.get("/movies/{tmdb_id}/details", response_model=MovieDetails)
def movie_details(
    tmdb_id: int,
    kind: str = "movie",
    title: str = "",
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> MovieDetails:
    if kind not in {"movie", "series"}:
        raise HTTPException(status_code=400, detail=errors.msg("invalid_kind", lang))
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))

    try:
        cast = tmdb_client.fetch_credits(tmdb_id, kind=kind)
        trailer_key = tmdb_client.fetch_trailer_key(tmdb_id, kind=kind)
    except tmdb_client.TmdbError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc

    # providers is a nice-to-have; a failure here shouldn't sink the whole
    # detail response — same graceful degrade as the rest of the modal.
    try:
        providers = tmdb_client.fetch_watch_providers(tmdb_id, kind=kind)
    except tmdb_client.TmdbError:
        providers = None

    rated = db.get_preferred_rated_item(user["id"], title, tmdb_id, kind)
    return MovieDetails(
        cast=cast,
        trailer_key=trailer_key,
        providers=providers,
        user_rating=rated["rating"] if rated else None,
        rating_source=rated["source"] if rated else None,
        user_review=rated["review"] if rated else "",
    )


@app.get("/movies/{tmdb_id}/similar", response_model=OnboardingTitlesResponse)
def similar_titles(
    tmdb_id: int,
    kind: str = "movie",
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> OnboardingTitlesResponse:
    """Botón "no estoy de acuerdo con el match" del modal (pedido de
    Matías, 2026-07-31): si un título llega sin evidencia real en el
    perfil (ej. ama a Spider-Man pero nunca puntuó nada de esa saga),
    ofrece similares de TMDb para votar — mismo shape que
    /onboarding/titles, así el frontend reusa la misma grilla de rating."""
    if kind not in {"movie", "series"}:
        raise HTTPException(status_code=400, detail=errors.msg("invalid_kind", lang))
    if not tmdb_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("tmdb_unconfigured", lang))
    try:
        similar = tmdb_client.fetch_similar_titles(tmdb_id, kind=kind)
    except tmdb_client.TmdbError as exc:
        raise HTTPException(status_code=502, detail=str(exc)) from exc
    return OnboardingTitlesResponse(
        titles=[
            OnboardingTitle(
                title=item["title"],
                year=item["year"],
                kind=item["kind"],
                tmdb_id=item.get("tmdb_id"),
                poster_path=item.get("poster_path"),
            )
            for item in similar
        ]
    )


@app.post("/feedback", status_code=201)
def submit_feedback(
    payload: FeedbackRequest,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> dict[str, str]:
    recommendation = db.get_recommendation(payload.recommendation_id, user["id"])
    if recommendation is None:
        raise HTTPException(status_code=404, detail=errors.msg("recommendation_not_found", lang))

    db.save_feedback(user["id"], payload.recommendation_id, payload.status)
    return {"status": "ok"}


@app.post("/site-feedback", status_code=201)
def submit_site_feedback(
    payload: SiteFeedbackRequest,
    request: Request,
    user: sqlite3.Row | None = Depends(auth.get_optional_user),
    lang: str = Depends(errors.request_lang),
) -> dict[str, str]:
    message = payload.message.strip()
    if not message:
        raise HTTPException(status_code=422, detail="El mensaje no puede estar vacío.")

    email = payload.email.strip()
    user_id = user["id"] if user else None
    _enforce_site_feedback_rate_limit(request, user_id, lang)
    db.save_site_feedback(user_id, message, email)

    recipient = os.environ.get("BUTACA_FEEDBACK_EMAIL", "").strip()
    if recipient and mailer.is_configured():
        try:
            mailer.send_site_feedback_email(recipient, message, email)
        except mailer.MailError as exc:
            logger.warning("Site feedback notification failed to send: %s", exc)

    return {"status": "ok"}


@app.post("/profile/rate", status_code=201)
def rate_title(
    payload: RateTitleRequest, user: sqlite3.Row = Depends(auth.get_current_user)
) -> dict[str, str | float]:
    """Guarda un rating explícito de Butaca, en pasos de media estrella."""
    existing = db.get_preferred_rated_item(
        user["id"], payload.title, payload.tmdb_id, payload.kind
    )
    if existing and existing["source"] == "import":
        return {
            "status": "preserved",
            "rating": existing["rating"],
            "source": "import",
        }
    db.save_rated_items(
        user["id"], [(payload.title, payload.rating, payload.review, "", "star", payload.tmdb_id, payload.kind)]
    )
    db.invalidate_taste_profile(user["id"])
    return {"status": "saved", "rating": payload.rating, "review": payload.review, "source": "star"}


def _chat_grounding(messages: list[tuple[str, str]]) -> dict | None:
    """Resolve one chat title to real TMDb data without making chat depend on it."""
    try:
        extracted = llm_client.extract_chat_title(messages)
        if not extracted:
            return None
        matches = tmdb_client.search_any_titles(extracted["title"])
        if extracted["year"] is not None:
            matches = [match for match in matches if match.get("year") == extracted["year"]]
        if not matches:
            return None
        match = matches[0]
        details = tmdb_client.fetch_title_by_id(match["tmdb_id"], kind=match["kind"])
        if not details:
            return None
        try:
            credits = tmdb_client.fetch_taste_credits(match["tmdb_id"], kind=match["kind"])
        except tmdb_client.TmdbError:
            credits = {"director": None, "actors": []}
        try:
            keywords = tmdb_client.fetch_keywords(match["tmdb_id"], kind=match["kind"])
        except tmdb_client.TmdbError:
            keywords = []
        certification = tmdb_client.fetch_certification(match["tmdb_id"], kind=match["kind"])
        return {
            **details,
            "director": credits.get("director"),
            "actors": credits.get("actors", []),
            "keywords": keywords,
            "certification": certification.get("certification", ""),
        }
    except Exception as exc:
        # Grounding enriches an otherwise useful chat. A provider failure must
        # never turn a general film question into a 500.
        logger.warning("Chat grounding unavailable: %s", exc)
        return None


@app.post("/chat", response_model=ChatResponse)
def chat(
    payload: ChatRequest,
    user: sqlite3.Row = Depends(auth.get_current_user),
    lang: str = Depends(errors.request_lang),
) -> ChatResponse:
    """Charla libre con el agente de Butaca, que ya conoce el gusto real de
    esta persona (pedido de Matías, aprobado 2026-08-09). Es la versión
    conversacional de lo que hoy solo se puede pedir por el wizard de
    /recommend; misma voz y mismas reglas de escritura que el resto del sitio
    (llm_client.AGENT_VOICE), lo único distinto es la TAREA.

    Pide sesión a propósito: sin perfil el chat no aporta nada que no dé
    cualquier chatbot, y el rate limit necesita un user_id contra el que
    contar. Un usuario logueado SIN historial sí entra, y el prompt le avisa
    al agente que no lo conoce en vez de dejarlo inventar.

    Sin historial de conversación en la base: lo sostiene el cliente y lo
    manda en cada turno. Una tabla existiría solo para reconstruir lo que ya
    viene en el request.

    No se llama a _enrich_loved_ratings_with_genre_tags como /weekly: son
    hasta 30 requests a TMDb, y por mensaje de chat es carísimo. El contexto
    de géneros/directores sale del taste_profile ya persistido, que es más
    rico y cuesta una query."""
    messages = [(m.role, m.content.strip()) for m in payload.messages if m.content.strip()]
    if not messages or messages[-1][0] != "user":
        raise HTTPException(status_code=400, detail=errors.msg("chat_empty", lang))
    if not llm_client.is_configured():
        raise HTTPException(status_code=503, detail=errors.msg("chat_unavailable", lang))

    _enforce_chat_rate_limit(user["id"], lang)

    ratings = _rebuild_ratings(user["id"])
    profile = db.get_taste_profile(user["id"])
    watchlist = db.get_watchlist_items(user["id"])
    feedback = db.get_feedback_signals(user["id"])
    grounding = _chat_grounding(messages)
    try:
        if grounding:
            reply = llm_client.chat_reply(
                ratings, profile, messages, lang, watchlist, feedback, grounding=grounding
            )
        else:
            reply = llm_client.chat_reply(ratings, profile, messages, lang, watchlist, feedback)
    except llm_client.LlmError as exc:
        # el fallback de modelos ya se agotó adentro — acá degradamos con un
        # mensaje honesto en vez de un 500 que el frontend muestra como
        # "Failed to fetch"
        logger.warning("Chat LLM failed for user %s: %s", user["id"], exc)
        _refund_chat_message(user["id"])
        raise HTTPException(status_code=503, detail=errors.msg("chat_unavailable", lang)) from exc

    return ChatResponse(reply=reply)


@app.post("/profile/watchlist", status_code=201)
def add_to_watchlist(
    payload: WatchlistAddRequest, user: sqlite3.Row = Depends(auth.get_current_user)
) -> dict[str, str]:
    """Botón "La quiero ver" de /rate (pedido de Matías, 2026-08-07): la vio
    pasar, no la vio todavía, pero la quiere ver.

    Va a la MISMA watchlist que importa el zip de Letterboxd, así que
    alimenta el modo "watchlist" del wizard que ya existía. No puntúa nada: no
    verla todavía no dice nada del gusto, e inventarle un rating sería el
    mismo error que Matías marcó como "grave" en el juego de comparar
    (2026-08-03) — fabricar datos del usuario."""
    db.add_watchlist_item(user["id"], payload.title)
    return {"status": "saved"}
