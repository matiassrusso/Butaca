"""Mensajes de error user-facing en español e inglés.

Pedido de Matías (2026-08-06): con el toggle ES/EN, el `detail` de cada
HTTPException se muestra tal cual en pantalla — sin esto, la página en inglés
seguía diciendo "Subí el .zip que exporta Letterboxd.".

**De dónde sale el idioma acá:** del header `Accept-Language`, NO del parámetro
`lang` que ya reciben los endpoints de recomendación. Son dos cosas distintas a
propósito:

- `lang` (query/form/body) le dice al LLM en qué idioma ESCRIBIR el "why". Solo
  lo tienen los endpoints que llaman al modelo.
- `Accept-Language` es en qué idioma le HABLAMOS al usuario. Aplica a todos los
  endpoints, incluidos los de auth ("Usuario o contraseña incorrectos."), que no
  tienen ni necesitan un parámetro de idioma propio.

El frontend manda el header en cada request (ver frontend/src/lib/apiLang.ts).

Los errores de admin/internos (token de administrador, recálculo de vibras) NO
están acá a propósito: nunca los ve un usuario final.
"""

from fastapi import Header

MESSAGES: dict[str, dict[str, str]] = {
    # ─── Catálogo / TMDb ────────────────────────────────────────────────
    "tmdb_unconfigured": {
        "es": "Catálogo de TMDb no configurado.",
        "en": "The TMDb catalog isn't configured.",
    },
    "weekly_empty": {
        "es": "TMDb no devolvió películas en tendencia esta semana.",
        "en": "TMDb didn't return any trending movies this week.",
    },
    "title_not_found": {
        "es": "No encontré ese título en TMDb.",
        "en": "I couldn't find that title on TMDb.",
    },
    "title_unanalyzable": {
        "es": "No pude analizar ese título.",
        "en": "I couldn't analyze that title.",
    },
    "invalid_kind": {"es": "Tipo de título inválido.", "en": "Invalid title type."},
    "server_error": {"es": "Error interno del servidor.", "en": "Internal server error."},
    "body_too_big": {"es": "Eso pesa demasiado.", "en": "That's too large."},
    # ─── Auth ───────────────────────────────────────────────────────────
    "auth_missing": {"es": "Falta autenticación.", "en": "You need to be signed in."},
    "session_expired": {
        "es": "Sesión inválida o expirada.",
        "en": "Your session is invalid or has expired.",
    },
    "too_many_guests": {
        "es": "Se crearon demasiadas cuentas desde esta conexión. Probá de nuevo mañana.",
        "en": "Too many accounts were created from this connection. Try again tomorrow.",
    },
    "invalid_username": {
        "es": "El usuario no puede tener espacios al principio o al final ni caracteres invisibles.",
        "en": "Usernames can't start or end with spaces or contain invisible characters.",
    },
    "user_exists": {"es": "Ese usuario ya existe.", "en": "That username is taken."},
    "account_exists": {
        "es": "Esta cuenta ya está registrada.",
        "en": "This account is already registered.",
    },
    "bad_credentials": {
        "es": "Usuario o contraseña incorrectos.",
        "en": "Wrong username or password.",
    },
    "wrong_password": {"es": "Contraseña incorrecta.", "en": "Wrong password."},
    "google_disabled": {
        "es": "El login con Google no está habilitado.",
        "en": "Google sign-in isn't enabled.",
    },
    "reset_token_invalid": {
        "es": "Token de recuperación inválido o expirado.",
        "en": "That reset link is invalid or expired.",
    },
    "verify_token_invalid": {
        "es": "Token de verificación inválido o expirado.",
        "en": "That verification link is invalid or expired.",
    },
    # {seconds} — el lockout por intentos fallidos
    "too_many_attempts": {
        "es": "Demasiados intentos fallidos. Probá de nuevo en {seconds}s.",
        "en": "Too many failed attempts. Try again in {seconds}s.",
    },
    # ─── Recomendación ──────────────────────────────────────────────────
    "rate_limited": {
        "es": "Llegaste al límite de recomendaciones de hoy. Probá de nuevo mañana.",
        "en": "You've hit today's recommendation limit. Try again tomorrow.",
    },
    "invalid_mode": {
        "es": "Modo de recomendación inválido.",
        "en": "Invalid recommendation mode.",
    },
    # ─── Chat ───────────────────────────────────────────────────────────
    "chat_rate_limited": {
        "es": "Llegaste al límite de mensajes de hoy. Seguimos mañana.",
        "en": "You've hit today's message limit. Let's pick this up tomorrow.",
    },
    "chat_unavailable": {
        "es": "El agente no está disponible ahora mismo. Probá de nuevo en un rato.",
        "en": "The agent isn't available right now. Try again in a bit.",
    },
    "chat_empty": {
        "es": "Escribí algo para arrancar la charla.",
        "en": "Type something to start the conversation.",
    },
    "invalid_kind_filter": {"es": "Filtro de tipo inválido.", "en": "Invalid type filter."},
    "no_usable_ratings": {
        "es": "No encontré ratings ni reviews usables para armar recomendaciones.",
        "en": "I couldn't find any usable ratings or reviews to build recommendations from.",
    },
    # {n} — MAX_SELECTED_OPTIONS
    "too_many_options": {
        "es": "Elegí como mucho {n} opciones.",
        "en": "Pick at most {n} options.",
    },
    "no_genre_selected": {
        "es": "Elegí al menos un género para este modo.",
        "en": "Pick at least one genre for this mode.",
    },
    "watchlist_empty": {
        "es": "Tu watchlist está vacía. Importá el zip de Letterboxd (el import por username no la trae).",
        "en": "Your watchlist is empty. Import the Letterboxd zip (the username import doesn't include it).",
    },
    "watchlist_unmatched": {
        "es": "No pude matchear tu watchlist contra el catálogo de TMDb.",
        "en": "I couldn't match your watchlist against the TMDb catalog.",
    },
    "not_a_zip": {
        "es": "Subí el .zip que exporta Letterboxd.",
        "en": "Upload the .zip that Letterboxd exports.",
    },
    "zip_too_big": {"es": "Ese zip es demasiado grande.", "en": "That zip is too large."},
    "zip_unreadable": {
        "es": "No pude leer ese zip — ¿es el export de Letterboxd, sin modificar?",
        "en": "I couldn't read that zip — is it your unmodified Letterboxd export?",
    },
    "letterboxd_unavailable": {
        "es": "No pude leer ese perfil de Letterboxd. Fijate que el usuario exista y que tenga actividad pública.",
        "en": "I couldn't read that Letterboxd profile. Check that the user exists and has public activity.",
    },
    "site_feedback_limited": {
        "es": "Límite de sugerencias alcanzado. Probá de nuevo mañana.",
        "en": "You've hit the suggestion limit. Try again tomorrow.",
    },
    # {n} — MIN_MANUAL_RATINGS
    "not_enough_ratings": {
        "es": "Puntuá al menos {n} títulos para armar tu perfil.",
        "en": "Rate at least {n} titles to build your profile.",
    },
    "no_saved_profile": {
        "es": "Todavía no tenés un perfil guardado — importá tu historial primero.",
        "en": "You don't have a saved profile yet — import your history first.",
    },
    # ─── "¿Qué vemos juntos?" ───────────────────────────────────────────
    # {name} — el username de Letterboxd del amigo. Un solo mensaje para
    # todos los modos de falla (no existe, perfil privado, feed vacío,
    # Letterboxd caído) porque ScrapeError no distingue entre ellos y al
    # usuario le sirve la misma lista de cosas para chequear.
    "friend_diary_unavailable": {
        "es": "No pude leer el Letterboxd de «{name}». Fijate que el usuario exista, que el perfil sea público y que tenga actividad reciente.",
        "en": "I couldn't read “{name}”'s Letterboxd. Check that the user exists, that the profile is public, and that it has recent activity.",
    },
    "friend_no_ratings": {
        "es": "«{name}» tiene actividad pública pero sin puntajes ni likes, así que no puedo saber qué le gusta.",
        "en": "“{name}” has public activity but no ratings or likes, so I can't tell what they like.",
    },
    # {name} — existe como usuario de Butaca pero no activó el toggle de su perfil
    "friend_not_available": {
        "es": "«{name}» tiene cuenta en Butaca pero no habilitó que lo usen en «¿Qué vemos juntos?». Pedile que lo active en su perfil, o probá con su usuario de Letterboxd.",
        "en": "“{name}” has a Butaca account but hasn't enabled being used in “What do we watch together?”. Ask them to turn it on in their profile, or try their Letterboxd username instead.",
    },
    "friend_is_yourself": {
        "es": "Ese es tu propio usuario. Poné el de la persona con la que vas a ver algo.",
        "en": "That's your own username. Enter the username of the person you're watching with.",
    },
    # ─── Trivia ─────────────────────────────────────────────────────────
    "trivia_year": {"es": "¿De qué año es «{title}»?", "en": "What year is “{title}” from?"},
    "trivia_director": {"es": "¿Quién dirigió «{title}»?", "en": "Who directed “{title}”?"},
    "trivia_actor": {"es": "¿Quién actuó en «{title}»?", "en": "Who was in “{title}”?"},
    "session_not_found": {"es": "Sesión no encontrada.", "en": "Session not found."},
    "recommendation_not_found": {
        "es": "Recomendación no encontrada.",
        "en": "Recommendation not found.",
    },
}


def normalize_lang(lang: str | None) -> str:
    """'en' solo ante un pedido explícito de inglés; cualquier otra cosa (o
    nada) cae a español, que es el idioma por defecto del sitio."""
    if not lang:
        return "es"
    # Accept-Language real puede venir "en-US,en;q=0.9,es;q=0.8" — alcanza con
    # mirar el primer tag, que es el de mayor prioridad. El frontend manda un
    # "es"/"en" pelado, esto es para que un cliente de verdad tampoco rompa.
    primary = lang.split(",")[0].strip().lower()
    return "en" if primary.startswith("en") else "es"


def msg(key: str, lang: str | None = "es", **params: object) -> str:
    entry = MESSAGES[key]
    return entry[normalize_lang(lang)].format(**params)


def request_lang(accept_language: str | None = Header(default=None)) -> str:
    """Dependencia de FastAPI: el idioma en el que le hablamos al usuario."""
    return normalize_lang(accept_language)
