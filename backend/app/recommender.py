import math
import re
from collections import Counter

from .catalog import CATALOG
from .models import RatedItem, Recommendation, RecommendResponse


POSITIVE_HINTS = {
    "slow": ["slow", "quiet", "melancholic", "intimate"],
    "psychological": ["psychological", "mysterious", "dark"],
    "action": ["action", "kinetic", "blockbuster"],
    "romance": ["romantic", "intimate"],
    "funny": ["funny", "light", "sharp"],
    # keys de los tags que vienen de las keywords de TMDb
    # (tmdb_client.KEYWORD_TAG_MAP), acotadas a las que alguien realmente
    # escribiría en una reseña. Sin entrada acá un tag se muestra en la UI pero
    # nunca puede ganar score: este es el único camino por el que un tag del
    # catálogo cobra bonus desde la reseña del usuario.
    "heist": ["heist"],
    "revenge": ["revenge"],
    "road trip": ["road-trip"],
    "coming of age": ["coming-of-age"],
    # ronda 2 (2026-07-30) de KEYWORD_TAG_MAP — "psychological thriller",
    # "character study" y "hold-up robbery" reusan tags ya existentes
    # (psychological/character/heist), así que ya tienen su camino de score
    # sin agregar nada acá.
    "dark comedy": ["dark-comedy"],
    "neo-noir": ["neo-noir"],
    "folk horror": ["folk-horror"],
    "survival": ["survival"],
    "on the run": ["on-the-run"],
    "revisionist western": ["revisionist-western"],
}

# invariante de Matías (TASKS.md, 2026-08-02): un match < 60 no es una
# recomendación real y nunca se muestra como tal, ni siquiera para completar
# una tanda de 6 — _finish_recommend en main.py amplía el pool de candidatos
# antes de resignarse a devolver menos de 6.
MIN_MATCH_SCORE = 60

# Peso del parecido semántico (embeddings) en los puntos de evidencia. El valor
# que llega ya viene centrado y recortado a ±2 (ver embeddings.affinity_by_key),
# así que esto es ±12 puntos como máximo: por debajo de un director repetido
# (+25) y de un match completo de tags (+30), por arriba de una década (+8).
#
# Medido sobre un pool real de 157 candidatos con un perfil de thriller de
# autor, arrancando de una base de 20 puntos: el match_score se mueve entre -13
# y +10. Es un empujón que se ve, no un desempate decorativo — que era el
# pedido — pero no alcanza para dar vuelta un pick con evidencia fuerte de
# tags. La cabeza del ranking dio Joker, Room, Pulp Fiction, Requiem for a
# Dream, Nightcrawler, Oldboy y Zodiac; la cola, My Hero Academia, Legacies,
# Anne with an E y Love Is in the Air. Si alguna vez hay que subirlo, ojo con
# el piso: a peso 10 la cola del pool empieza a caerse abajo de MIN_MATCH_SCORE
# y _finish_recommend se pone a pedir pools más grandes seguido.
EMBEDDING_WEIGHT = 6

# el lugar "distinto" de la tanda (_pick_with_variety): cuánto baja en el ranking
# puede ir a buscarlo y cuánto vale no compartir géneros. Con 20 o 30 en vez de
# 10 los aciertos bajan a 71 y 70.
VARIETY_POOL = 60
VARIETY_WEIGHT = 10

NEGATIVE_HINTS = {
    "boring": ["slow", "quiet"],
    "empty": ["slow", "melancholic"],
    "loud": ["loud", "action", "kinetic"],
}

# picker de "a tu elección" (2026-08-02, pedido de Matías: más variedad que
# los 7 géneros de antes, más categorías tipo "vibe"). Cada opción maneja su
# propio fetch dirigido a TMDb (tmdb_client.fetch_candidates_for_options) en
# vez de post-filtrar un pool que se trajo por otra razón — con opciones
# angostas (una keyword puntual) el pool nunca traía suficiente señal para
# que el post-filtro encontrara algo. "movie_genres"/"tv_genres" son ids de
# género de TMDb (con_genres, OR entre sí); "keywords" son nombres exactos
# verificados contra /search/keyword (con_keywords, resueltos a id por
# tmdb_client._resolve_keyword_id). Ambas listas pueden estar vacías si el
# tipo (movie/tv) no tiene esa categoría — la opción simplemente no aporta
# nada para ese kind_filter.
PICK_OPTIONS: list[dict] = [
    # --- géneros clásicos ---
    {"key": "action", "label": "Acción", "group": "generos",
     "tags": ["action", "kinetic", "blockbuster"], "movie_genres": [28], "tv_genres": [10759], "keywords": []},
    {"key": "adventure", "label": "Aventura", "group": "generos",
     "tags": ["kinetic", "blockbuster"], "movie_genres": [12], "tv_genres": [10759], "keywords": []},
    {"key": "animation", "label": "Animación", "group": "generos",
     "tags": ["animation", "stylized"], "movie_genres": [16], "tv_genres": [16], "keywords": []},
    {"key": "comedy", "label": "Comedia", "group": "generos",
     "tags": ["funny", "light"], "movie_genres": [35], "tv_genres": [35], "keywords": []},
    {"key": "crime", "label": "Crimen", "group": "generos",
     "tags": ["dark", "psychological"], "movie_genres": [80], "tv_genres": [80], "keywords": []},
    {"key": "documentary", "label": "Documental", "group": "generos",
     "tags": ["documentary"], "movie_genres": [99], "tv_genres": [99], "keywords": []},
    {"key": "drama", "label": "Drama", "group": "generos",
     "tags": ["character", "melancholic"], "movie_genres": [18], "tv_genres": [18], "keywords": []},
    {"key": "family", "label": "Familia", "group": "generos",
     "tags": ["light"], "movie_genres": [10751], "tv_genres": [10751], "keywords": []},
    {"key": "fantasy", "label": "Fantasía", "group": "generos",
     "tags": ["stylized"], "movie_genres": [14], "tv_genres": [10765], "keywords": []},
    {"key": "history", "label": "Historia", "group": "generos",
     "tags": ["character"], "movie_genres": [36], "tv_genres": [], "keywords": []},
    {"key": "horror", "label": "Terror / oscuro", "group": "generos",
     "tags": ["dark"], "movie_genres": [27], "tv_genres": [], "keywords": []},
    {"key": "music", "label": "Música", "group": "generos",
     "tags": ["light"], "movie_genres": [10402], "tv_genres": [], "keywords": []},
    {"key": "psychological", "label": "Psicológico / misterio", "group": "generos",
     "tags": ["psychological", "mysterious"], "movie_genres": [9648, 53], "tv_genres": [9648], "keywords": []},
    {"key": "romance", "label": "Romance", "group": "generos",
     "tags": ["romantic", "intimate"], "movie_genres": [10749], "tv_genres": [10766], "keywords": []},
    {"key": "scifi", "label": "Ciencia ficción / fantástico", "group": "generos",
     "tags": ["stylized", "mysterious"], "movie_genres": [878], "tv_genres": [10765], "keywords": []},
    {"key": "thriller", "label": "Thriller", "group": "generos",
     "tags": ["psychological", "dark"], "movie_genres": [53], "tv_genres": [], "keywords": []},
    {"key": "war", "label": "Bélica", "group": "generos",
     "tags": ["dark"], "movie_genres": [10752], "tv_genres": [10768], "keywords": []},
    {"key": "western", "label": "Western", "group": "generos",
     "tags": ["character"], "movie_genres": [37], "tv_genres": [37], "keywords": []},
    # --- vibras (curadas a mano, espíritu Flick — ver docs/build-log.md
    # 2026-08-02: las vibes "de verdad" de Flick salen de clusterizar
    # reseñas de usuarios, algo que Butaca no tiene a esa escala; esto es
    # un proxy honesto armado con keywords reales de TMDb, no clustering) ---
    {"key": "mindbender", "label": "MindBender", "group": "vibras",
     "tags": ["mind-bending"], "movie_genres": [], "tv_genres": [],
     "keywords": ["mind-bending", "nonlinear timeline", "surrealism", "psychedelic"]},
    {"key": "feelgood", "label": "Feel-Good", "group": "vibras",
     "tags": ["heartwarming"], "movie_genres": [], "tv_genres": [],
     "keywords": ["feelgood", "friendship", "heartwarming"]},
    {"key": "gothic", "label": "Gothic", "group": "vibras",
     "tags": ["gothic"], "movie_genres": [], "tv_genres": [],
     "keywords": ["gothic horror", "haunted house"]},
    {"key": "lowbrow", "label": "Lowbrow", "group": "vibras",
     "tags": ["lowbrow"], "movie_genres": [], "tv_genres": [],
     "keywords": ["spoof", "parody", "slapstick comedy"]},
    {"key": "harrowing", "label": "Harrowing / Dread", "group": "vibras",
     "tags": ["harrowing"], "movie_genres": [], "tv_genres": [],
     "keywords": ["psychological horror", "slow burn"]},
    {"key": "schlock", "label": "Schlock / Bargain Bin", "group": "vibras",
     "tags": ["schlock"], "movie_genres": [], "tv_genres": [],
     "keywords": ["b movie"]},
    {"key": "urban", "label": "Urbanas", "group": "vibras",
     "tags": ["urban"], "movie_genres": [], "tv_genres": [],
     "keywords": ["gangster", "hip-hop", "inner city"]},
    {"key": "tween", "label": "Tween", "group": "vibras",
     "tags": ["tween", "coming-of-age"], "movie_genres": [], "tv_genres": [],
     "keywords": ["teen movie", "coming of age"]},
]

# Solo las que cambian; el resto (Drama, Thriller, las vibras) es igual en inglés.
PICK_OPTION_LABELS_EN: dict[str, str] = {
    "action": "Action", "adventure": "Adventure", "animation": "Animation", "comedy": "Comedy",
    "crime": "Crime", "documentary": "Documentary", "family": "Family", "fantasy": "Fantasy",
    "history": "History", "horror": "Horror / dark", "music": "Music",
    "psychological": "Psychological / mystery", "scifi": "Sci-fi / fantastic", "war": "War",
    "urban": "Urban",
}

# vista derivada — mantiene el nombre/forma vieja para no tocar callers ni
# tests que ya usan GENRE_OPTIONS[key] -> list[str]
GENRE_OPTIONS: dict[str, list[str]] = {o["key"]: o["tags"] for o in PICK_OPTIONS}

# human-readable phrase per internal tag, used to build a "why" that names
# what actually matched instead of a single fixed template sentence — this
# is what makes the reason read as specific to that movie, not boilerplate
TAG_PHRASES: dict[str, str] = {
    "slow": "el ritmo pausado",
    "quiet": "lo silencioso",
    "melancholic": "la melancolía",
    "intimate": "lo íntimo",
    "psychological": "lo psicológico",
    "mysterious": "el misterio",
    "dark": "el tono oscuro",
    "action": "la acción",
    "kinetic": "el ritmo acelerado",
    "blockbuster": "la escala de blockbuster",
    "romantic": "el costado romántico",
    "funny": "el humor",
    "light": "el tono liviano",
    "sharp": "lo filoso",
    "loud": "la intensidad",
    "character": "el foco en los personajes",
    "stylized": "lo visualmente estilizado",
    "animation": "la animación",
    "dialogue-heavy": "los diálogos extensos",
    "walking": "las caminatas largas",
    "thriller": "el thriller",
    "architectural": "la arquitectura",
    "drama": "el drama",
    "indie": "el espíritu indie",
    "restless": "la inquietud",
    "existential": "lo existencial",
    "sad": "la tristeza",
    "prestige": "la calidad prestige",
    "mystery": "el misterio",
    "messy": "el desorden emocional",
    # tags que salen de las keywords de TMDb (tmdb_client.KEYWORD_TAG_MAP), no
    # de géneros ni del escaneo del overview
    "heist": "el golpe planificado",
    "true-story": "el hecho real detrás",
    "time-travel": "los viajes en el tiempo",
    "coming-of-age": "el coming of age",
    "revenge": "la venganza",
    "single-location": "la acción en un solo lugar",
    "road-trip": "el viaje en ruta",
    "hitman": "el asesino a sueldo",
    "dystopian": "el futuro distópico",
    "found-footage": "el found footage",
    "dark-comedy": "el humor negro",
    "neo-noir": "el neo-noir",
    "folk-horror": "el terror de raíz folk",
    "survival": "la supervivencia",
    "on-the-run": "la fuga constante",
    "revisionist-western": "el western revisionista",
    # tags del picker "a tu elección" (PICK_OPTIONS) sin equivalente en
    # géneros ni keywords de arriba — género "documental" y las vibras
    # curadas a mano (2026-08-02)
    "documentary": "lo documental",
    "mind-bending": "lo que te da vuelta la cabeza",
    "heartwarming": "lo entrañable",
    "gothic": "el tono gótico",
    "lowbrow": "el humor bruto",
    "harrowing": "la angustia sostenida",
    "schlock": "el desparpajo serie B",
    "urban": "el pulso urbano",
    "tween": "la mirada adolescente",
}


# Variante en inglés del vocabulario de arriba (pedido de Matías, 2026-08-06:
# toggle ES/EN en toda la página). Solo cubre la SALIDA visible; los tags en sí
# siguen siendo las mismas claves internas en los dos idiomas, así que el
# scoring, POSITIVE_HINTS y todo lo que matchea no se toca.
TAG_PHRASES_EN: dict[str, str] = {
    "slow": "the unhurried pace",
    "quiet": "how quiet it is",
    "melancholic": "the melancholy",
    "intimate": "how intimate it is",
    "psychological": "the psychological side",
    "mysterious": "the mystery",
    "dark": "the dark tone",
    "action": "the action",
    "kinetic": "the breakneck pace",
    "blockbuster": "the blockbuster scale",
    "romantic": "the romantic streak",
    "funny": "the humor",
    "light": "the light tone",
    "sharp": "how sharp it is",
    "loud": "the intensity",
    "character": "the focus on characters",
    "stylized": "how visually stylized it is",
    "animation": "the animation",
    "dialogue-heavy": "the long stretches of dialogue",
    "walking": "the long walks",
    "thriller": "the thriller side",
    "architectural": "the architecture",
    "drama": "the drama",
    "indie": "the indie spirit",
    "restless": "the restlessness",
    "existential": "the existential streak",
    "sad": "the sadness",
    "prestige": "the prestige craft",
    "mystery": "the mystery",
    "messy": "the emotional mess",
    "heist": "the planned heist",
    "true-story": "the true story behind it",
    "time-travel": "the time travel",
    "coming-of-age": "the coming of age",
    "revenge": "the revenge",
    "single-location": "everything happening in one place",
    "road-trip": "the road trip",
    "hitman": "the hitman angle",
    "dystopian": "the dystopian future",
    "found-footage": "the found footage",
    "dark-comedy": "the dark comedy",
    "neo-noir": "the neo-noir",
    "folk-horror": "the folk horror roots",
    "survival": "the survival stakes",
    "on-the-run": "the constant running",
    "revisionist-western": "the revisionist western",
    "documentary": "the documentary side",
    "mind-bending": "how much it bends your head",
    "heartwarming": "how endearing it is",
    "gothic": "the gothic tone",
    "lowbrow": "the crude humor",
    "harrowing": "the sustained dread",
    "schlock": "the B-movie abandon",
    "urban": "the urban pulse",
    "tween": "the teenage lens",
}

_TAG_PHRASES_BY_LANG = {"es": TAG_PHRASES, "en": TAG_PHRASES_EN}
# plantillas del "why" heurístico — el que se muestra sin sesión, cuando el LLM
# falla, y en los picks que el LLM no cubre. {} se rellenan en el mismo orden
# que en la construcción de `reasons` más abajo.
_WHY_TEMPLATES = {
    "es": {
        "join": " y ",
        "and": ", y ",
        "positive_ref": "tira para {phrase}, como lo que valoraste en «{reference}»",
        "positive": "tira para {phrase}, que es lo que venís premiando",
        "mood": "tiene {phrase}, la vibra '{mood}' que pediste hoy",
        "genre": "cae dentro de {phrase}, el género que elegiste",
        "director": "la dirige {director}, uno de tus directores más repetidos",
        "director_once": "la dirige {director}, que ya te gustó antes",
        "because": "va por el lado de «{title}», que te gustó",
        "actors": "tiene a {actors}, que ya te viene gustando",
        "decade": "es de los {decade}s, la década que más consumís",
        "fallback_tags": "es una apuesta distinta, con aire a {phrase}, para ampliar tu mapa",
        "fallback": "es una apuesta distinta para ampliar tu mapa",
        "summary_empty": "Todavía no tengo historial suficiente, así que arranco con picks bastante amplios.",
        "summary_loved": "Tu historial tira más a cine de autor, personajes marcados y algo de riesgo controlado.",
        "summary_disliked": "Tu historial parece castigar lo pretencioso y premiar cosas más directas o efectivas.",
        "summary_mood": "{base} Hoy además buscás algo con vibra '{mood}'.",
    },
    "en": {
        "join": " and ",
        "and": ", and ",
        # comillas rectas, no «»: las angulares son tipografía española
        "positive_ref": "leans into {phrase}, the same thing you valued in \"{reference}\"",
        "positive": "leans into {phrase}, which is what you keep rewarding",
        "mood": "has {phrase}, the '{mood}' vibe you asked for today",
        "genre": "falls under {phrase}, the genre you picked",
        "director": "is directed by {director}, one of your most repeated directors",
        "director_once": "is directed by {director}, whose work you've liked before",
        "because": "sits close to \"{title}\", which you liked",
        "actors": "has {actors}, who you've been liking lately",
        "decade": "is from the {decade}s, the decade you watch most",
        "fallback_tags": "is a different bet, with a hint of {phrase}, to widen your map",
        "fallback": "is a different bet, to widen your map",
        "summary_empty": "I don't have enough history yet, so I'm starting with fairly broad picks.",
        "summary_loved": "Your history leans toward auteur cinema, strong characters and some controlled risk.",
        "summary_disliked": "Your history seems to punish the pretentious and reward things that are more direct or effective.",
        "summary_mood": "{base} Today you're also after something with a '{mood}' vibe.",
    },
}


def normalize_lang(lang: str) -> str:
    return "en" if lang == "en" else "es"


def _tag_phrases(
    tags: set[str], extra_phrases: dict[str, str] | None = None, lang: str = "es"
) -> str:
    table = _TAG_PHRASES_BY_LANG[normalize_lang(lang)]
    phrases = [(extra_phrases or {}).get(tag, table.get(tag, tag)) for tag in sorted(tags)]
    if len(phrases) == 1:
        return phrases[0]
    return ", ".join(phrases[:-1]) + _WHY_TEMPLATES[normalize_lang(lang)]["join"] + phrases[-1]


def _profile_signals(profile: dict | None) -> tuple[set[str], set[str], int | None]:
    # extracts the director/actor names and heaviest decade from a persisted
    # taste profile (backend/app/taste_profile.py), for scoring candidates
    # that tmdb_client.fetch_personalized_candidates already biased toward —
    # None/empty profile (mock catalog, no TMDb, no signal yet) just yields
    # no bonus anywhere, same as before this existed
    if not profile:
        return set(), set(), None
    directors = {d["name"] for d in profile.get("top_directors", [])}
    actors = {a["name"] for a in profile.get("top_actors", []) if a["count"] >= 2 or "genre_affinity" not in profile}
    decades = profile.get("decade_breakdown", [])
    top_decade = max(decades, key=lambda d: d["count"])["decade"] if decades else None
    return directors, actors, top_decade


def _find_reference_title(
    ratings: list[RatedItem], matched_tags: set[str], win_counts: dict[str, int] | None = None
) -> str | None:
    # names the specific title from the user's own history that justifies
    # the match, so the "why" reads as tied to their taste, not a template.
    # Ties in rating (common among 5-star favorites) break by wins in the
    # "¿cuál te gustó más?" game instead of arbitrary insertion order —
    # pedido de Matías (2026-08-03): esa comparación tiene que significar algo.
    wins = win_counts or {}
    loved = sorted(
        (item for item in ratings if item.taste_rating >= 4),
        key=lambda i: (i.taste_rating, wins.get(_normalize(i.title), 0)),
        reverse=True,
    )
    for item in loved:
        if positive_tags_from_text(item.review) & matched_tags:
            return item.title
    return None


def _normalize(text: str) -> str:
    return text.strip().lower()


def capitalize_sentence(text: str) -> str:
    text = text.strip()
    return text[:1].upper() + text[1:] if text else text


def positive_tags_from_text(text: str) -> set[str]:
    normalized = _normalize(text)
    tags: set[str] = set()
    for hint, hint_tags in POSITIVE_HINTS.items():
        if re.search(rf"\b{re.escape(hint)}\b", normalized):
            tags.update(hint_tags)
    return tags


def summarize_taste(ratings: list[RatedItem], mood: str, lang: str = "es") -> str:
    templates = _WHY_TEMPLATES[normalize_lang(lang)]
    loved = [item for item in ratings if item.taste_rating >= 4]
    disliked = [item for item in ratings if item.taste_rating <= 2.5]

    if not ratings:
        base = templates["summary_empty"]
    elif len(loved) >= len(disliked):
        base = templates["summary_loved"]
    else:
        base = templates["summary_disliked"]

    mood_text = _normalize(mood)
    if mood_text:
        return capitalize_sentence(templates["summary_mood"].format(base=base, mood=mood_text))
    return capitalize_sentence(base)


def _collect_preference_tags(ratings: list[RatedItem]) -> tuple[set[str], set[str]]:
    positive_tags: Counter[str] = Counter()
    negative_tags: Counter[str] = Counter()
    known_tags = set(TAG_PHRASES) | {
        tag for hint_tags in POSITIVE_HINTS.values() for tag in hint_tags
    }

    for item in ratings:
        review = _normalize(item.review)
        if item.taste_rating >= 4:
            positive_tags.update(positive_tags_from_text(item.review))
            positive_tags.update(
                tag for user_tag in item.tags if (tag := _normalize(user_tag)) in known_tags
            )
        for hint, tags in NEGATIVE_HINTS.items():
            if hint in review:
                negative_tags.update(tags)
        if item.taste_rating <= 2:
            negative_tags.update(["loud"])

    return set(positive_tags), set(negative_tags)


def _pick_with_genre_coverage(
    scored: list[tuple[float, Recommendation, set[str], dict]],
    required_any_groups: tuple[frozenset[str], ...],
    limit: int = 6,
) -> list[Recommendation]:
    # "quiero seleccionar varias opciones, y que el resultado tenga al menos
    # una película de cada una" — a plain top-N by score can easily starve
    # out a selected option entirely, so we force one representative per
    # opción first (best-scoring candidate for that option), then fill the
    # rest by score. Itera sobre `required_any_groups` (una tupla, orden de
    # selección del usuario) en vez de un frozenset de tags aplanado — antes
    # cubría tags sueltos, no las opciones elegidas, y el orden de iteración
    # de un frozenset de strings varía con PYTHONHASHSEED (bug reportado
    # 2026-08-02: qué opción quedaba afuera cambiaba entre corridas).
    chosen: list[tuple[float, Recommendation]] = []
    chosen_ids: set[int] = set()

    for group in required_any_groups:
        if len(chosen) >= limit:
            continue
        match = next(
            (triple for triple in scored if id(triple[1]) not in chosen_ids and triple[2] & group),
            None,
        )
        if match:
            score, rec, _tags, _item = match
            chosen.append((score, rec))
            chosen_ids.add(id(rec))

    for score, rec, _tags, _item in scored:
        if len(chosen) >= limit:
            break
        if id(rec) in chosen_ids:
            continue
        chosen.append((score, rec))
        chosen_ids.add(id(rec))

    chosen.sort(key=lambda pair: pair[0], reverse=True)
    return [rec for _, rec in chosen]


def _pick_with_variety(
    scored: list[tuple[float, Recommendation, set[str], dict]],
    limit: int = 6,
) -> list[Recommendation]:
    """Los mejores por puntaje, con el último lugar para algo distinto que
    igual tenga un motivo: de lo que recomienda TMDb a partir de un título que
    esta persona amó, lo que mejor combina puntaje y géneros que los otros no
    tienen.

    Antes ese lugar era para lo mejor del top histórico de TMDb, igual para
    todos y sin relación con el gusto (El Padrino II a un fan de Superbad).
    Medido el 2026-12-29 escondiendo un tercio de lo amado en 9 perfiles, tres
    tandas cada uno: ese lugar acertó 0 de 81 veces y usó 13 títulos para 27
    lugares. Así, los aciertos pasan de 68 a 74 de 192 y no repite ninguno.
    Sin lugar reservado da 73, con una tanda bastante más pareja."""
    top, rest = scored[: limit - 1], scored[limit - 1 : VARIETY_POOL]
    if not rest:
        return [quad[1] for quad in top]

    top_genres = [set(quad[3].get("genres") or []) for quad in top]

    def _value(quad: tuple[float, Recommendation, set[str], dict]) -> float:
        genres = set(quad[3].get("genres") or [])
        overlap = max((len(genres & other) / len(genres | other) for other in top_genres if genres | other), default=1.0)
        return quad[0] + VARIETY_WEIGHT * (1 - overlap)

    # sin nada que salga de un título amado (series, catálogo mock, modos sin
    # perfil) queda el siguiente por puntaje, como un top-N común
    last = max((quad for quad in rest if quad[3].get("_because")), key=_value, default=rest[0])
    return [quad[1] for quad in sorted([*top, last], key=lambda quad: quad[0], reverse=True)]


def recommend(
    ratings: list[RatedItem],
    mood: str,
    catalog: list[dict] = CATALOG,
    also_seen: frozenset[str] = frozenset(),
    kind_filter: str = "both",
    required_any_groups: tuple[frozenset[str], ...] | None = None,
    preference_ratings: list[RatedItem] | None = None,
    profile: dict | None = None,
    rejected_tags: Counter | None = None,
    preferred_tags: Counter | None = None,
    exclude_seen: bool = True,
    limit: int = 6,
    min_score: int = MIN_MATCH_SCORE,
    extra_phrases: dict[str, str] | None = None,
    pairwise_win_counts: dict[str, int] | None = None,
    embedding_affinity: dict[tuple[int, str], float] | None = None,
    lang: str = "es",
) -> RecommendResponse:
    lang = normalize_lang(lang)
    templates = _WHY_TEMPLATES[lang]
    taste_ratings = ratings if preference_ratings is None else preference_ratings
    positive_tags, negative_tags = _collect_preference_tags(taste_ratings)
    # aplanado solo para el filtro duro y el "why" — el conteo de evidencia y
    # la cobertura de picks usan required_any_groups (abajo), no esto.
    required_any_tags = (
        frozenset().union(*required_any_groups) if required_any_groups else None
    )
    # exclude_seen=False para /weekly: ese catálogo es un set fijo ("las
    # mismas 5 para todo el mundo") — si se excluyera lo que el usuario ya
    # puntuó/marcó visto, perdería películas de esa semana en silencio
    # (bug reportado por Matías, 2026-07-31). ratings sigue usándose para
    # puntuar (arriba), solo se lo saca de la exclusión.
    seen_titles = (
        ({_normalize(item.title) for item in ratings} if exclude_seen else set())
        | {_normalize(t) for t in also_seen}
    )
    mood_text = _normalize(mood)
    mood_tags = POSITIVE_HINTS.get(mood_text, [mood_text]) if mood_text else []
    profile_directors, profile_actors, top_decade = _profile_signals(profile)
    genre_affinity = (profile or {}).get("genre_affinity") or {}
    director_counts = {d["name"]: d["count"] for d in (profile or {}).get("top_directors", [])}
    # only tags the user rejected 2+ times count: a single "no me interesa"
    # shouldn't blacklist a whole genre off the user's own taste profile — the
    # threshold is the guard against overreacting to one-off dismissals.
    effective_rejected = (
        {tag for tag, count in rejected_tags.items() if count >= 2} if rejected_tags else set()
    )
    # espejo exacto del de arriba: mismo umbral de 2, mismo peso, signo
    # opuesto. "Me interesa" se guardaba pero no movía nada (2026-08-07).
    effective_preferred = (
        {tag for tag, count in preferred_tags.items() if count >= 2} if preferred_tags else set()
    )
    # un tag marcado en los dos sentidos se anula: sin esto sumaría y restaría
    # a la vez, que es ruido con forma de señal
    contradictory = effective_rejected & effective_preferred
    effective_rejected -= contradictory
    effective_preferred -= contradictory

    # la penalización de series existe para que no desplacen películas en un
    # pool mixto; si no hay ninguna película con la que competir, se aplica a
    # todos por igual — no cambia el orden de nada y solo empuja la tanda
    # entera abajo de MIN_MATCH_SCORE. Encontrado 2026-08-02: un movimiento
    # 100% series ("Romance escolar", 36 títulos) daba 57 en los seis y
    # devolvía cero picks, con perfil afín y no afín por igual.
    pool_has_movies = any(
        item["kind"] == "movie"
        for item in catalog
        if kind_filter == "both" or item["kind"] == kind_filter
    )

    # el dict llega ya calculado desde main.py: acá no se hace red ni numpy,
    # recommender.py sigue siendo puro scoring
    affinity = embedding_affinity or {}

    scored: list[tuple[float, Recommendation, set[str], dict]] = []
    for item in catalog:
        if _normalize(item["title"]) in seen_titles:
            continue
        if kind_filter != "both" and item["kind"] != kind_filter:
            continue

        tags = set(item["tags"])
        # "opt:horror" = TMDb lo devolvió PARA esa opción. Por tag no alcanza:
        # terror, crimen y bélica comparten "dark", y pedir terror + crimen
        # daba seis de crimen que "cubrían" las dos
        groups_hit = tags | {
            f"opt:{key}"
            for key in item.get("_options") or [k for k, t in GENRE_OPTIONS.items() if tags & set(t)]
        }
        if required_any_tags and not (groups_hit & required_any_tags):
            continue

        # director/actor/decade signal from the persisted taste profile —
        # tmdb_client.fetch_personalized_candidates already biased the pool
        # toward these, this scores the actual per-candidate match on top so
        # the "why" can name the specific person/decade behind the pick.
        # item.get(...) is safe against candidates without this data (mock
        # catalog, series, unpersonalized slice): no match, no bonus.
        matched_director = item.get("director") if item.get("director") in profile_directors else None
        matched_actors = set(item.get("actors") or []) & profile_actors
        item_decade = (item["year"] // 10) * 10
        matched_decade = top_decade is not None and item_decade == top_decade

        # evidence points, proportional instead of raw counts: matching 3 of
        # 3 tags is a stronger signal than 3 of 8, and a mood that matches
        # completely beats one that grazes a single hint. 0 = no evidence
        # either way; sign carries direction.
        tag_count = max(len(tags), 1)
        points = 0.0
        points += (7.5 if genre_affinity else 30) * len(tags & positive_tags) / tag_count
        if genre_affinity and item.get("genres"):
            points += 12.5 * sum(genre_affinity.get(g, 0.0) for g in item["genres"]) / len(item["genres"])
        points -= 25 * len(tags & negative_tags) / tag_count
        points -= 15 * len(tags & effective_rejected) / tag_count
        points += 15 * len(tags & effective_preferred) / tag_count
        if mood_tags:
            points += 20 * len(tags & set(mood_tags)) / len(mood_tags)
        if required_any_groups:
            # por OPCIÓN matcheada, no por tag suelto (bug reportado
            # 2026-08-02): con el viejo `15 * len(tags & required_any_tags)`,
            # una sola opción de un tag daba 7.5 puntos -> match_score 59,
            # justo abajo de MIN_MATCH_SCORE=60 -> se descartaba siempre.
            # 1 opción -> 62, 2 -> 73 (verificado con la fórmula de abajo).
            matched_options = sum(1 for group in required_any_groups if groups_hit & group)
            points += 20 * min(matched_options, 2) / 2
        if item["kind"] == "series" and pool_has_movies:
            points -= 4
        if genre_affinity:
            # mitad de los pesos viejos: hay más señales y si no todo da 96%
            if matched_director:
                points += 12.5 if director_counts[matched_director] >= 2 else 4
            points += 5 * min(len(matched_actors), 2)
            if matched_decade:
                points += 4
            # Pesos elegidos escondiendo un tercio de lo amado en 9 perfiles y
            # midiendo cuánto aparece en los primeros 18 (2026-12-28). Subir la
            # nota general de 5 a 7.5 no mejoraba los aciertos (71 contra 73 de
            # 192) y llenaba todas las listas con el mismo top de IMDb: 27
            # títulos repetidos en 3 o más perfiles, contra 6 así.
            points += 4 * min(item.get("_support", 0), 4)
            if points and item.get("vote_count"):
                points += 5 * ((item.get("vote_average") or 7) - 7)
                points += 5 * (math.log10(max(item["vote_count"], 100)) - 3.5)
        else:
            if matched_director:
                points += 25
            points += 10 * min(len(matched_actors), 2)
            if matched_decade:
                points += 8
        # parecido semántico con el centro del gusto. Un candidato que no está
        # en el dict (sin tmdb_id, sin embedding, o pool sin señal) suma 0, que
        # en esta escala centrada es "igual que el promedio del pool" — mismo
        # criterio de "no match, no bonus" que director/actor/década.
        points += EMBEDDING_WEIGHT * (0.5 if genre_affinity else 1) * affinity.get((item.get("tmdb_id"), item["kind"]), 0.0)

        # affinity % via tanh instead of the old additive-then-clamp: 50 is
        # "no evidence", extra evidence has diminishing returns, and the
        # asymptotes at 1/99 mean strong picks keep distinct scores instead
        # of a pile of them pinning at the 99 ceiling (which made ties fall
        # back to catalog order). 40 sets the slope: one solid signal lands
        # in the 70s-80s, a near-perfect stack is needed to graze 99.
        match_score = round(50 + 49 * math.tanh(points / 40))

        if match_score < min_score:
            # un match débil (o "sin evidencia", =50) no es una recomendación
            # real — antes se dejaba pasar para siempre completar 6 picks, lo
            # que mezclaba un 88% fuerte con 45%/55%/S/D en la misma tanda.
            continue

        # reasons name the actual matched tags (and, when possible, the
        # specific title from the user's own history behind the match)
        # instead of a single fixed sentence, so two movies with different
        # matches read as genuinely different picks, not the same template.
        reasons = []
        matched_positive = tags & positive_tags
        matched_mood = tags & set(mood_tags)
        matched_genre = {
            tag
            for hit in groups_hit & (required_any_tags or frozenset())
            for tag in (GENRE_OPTIONS[hit[4:]] if hit.startswith("opt:") else [hit])
        }

        if matched_positive:
            reference = _find_reference_title(taste_ratings, matched_positive, pairwise_win_counts)
            # cap how many tags get named: a broad taste profile can match
            # most of a movie's tags at once, and citing all of them reads as
            # a generic tag dump instead of a specific reason
            phrase = _tag_phrases(set(sorted(matched_positive)[:3]), extra_phrases, lang)
            if reference:
                reasons.append(templates["positive_ref"].format(phrase=phrase, reference=reference))
            else:
                reasons.append(templates["positive"].format(phrase=phrase))
        if matched_mood:
            reasons.append(
                templates["mood"].format(
                    phrase=_tag_phrases(matched_mood, extra_phrases, lang), mood=mood_text
                )
            )
        if matched_genre:
            reasons.append(
                templates["genre"].format(
                    phrase=_tag_phrases(matched_genre, extra_phrases, lang)
                )
            )
        if matched_director:
            key = "director" if director_counts.get(matched_director, 0) >= 2 else "director_once"
            reasons.append(templates[key].format(director=matched_director))
        if item.get("_because"):
            reasons.append(templates["because"].format(title=item["_because"]))
        if matched_actors:
            reasons.append(templates["actors"].format(actors=", ".join(sorted(matched_actors))))
        if matched_decade:
            reasons.append(templates["decade"].format(decade=top_decade))
        if not reasons:
            # bug found while adding director/actor scoring: a candidate with
            # genuinely no tags at all (possible for a hand-authored catalog
            # entry, even though tmdb_client._map_result filters those out of
            # the real TMDb pipeline) made _tag_phrases IndexError on an
            # empty set — falls back to a tag-free sentence instead of crashing.
            candidate_tags = set(item["tags"][:3]) or tags
            if candidate_tags:
                own_phrase = _tag_phrases(candidate_tags, extra_phrases, lang)
                reasons.append(templates["fallback_tags"].format(phrase=own_phrase))
            else:
                reasons.append(templates["fallback"])

        scored.append(
            (
                points,
                Recommendation(
                    tmdb_id=item.get("tmdb_id"),
                    title=item["title"],
                    year=item["year"],
                    kind=item["kind"],
                    why=capitalize_sentence(templates["and"].join(reasons) + "."),
                    match_score=match_score,
                    tags=item["tags"],
                    director=item.get("director"),
                    poster_path=item.get("poster_path"),
                    backdrop_path=item.get("backdrop_path"),
                    overview=item.get("overview", ""),
                    vote_average=item.get("vote_average"),
                ),
                groups_hit,
                item,
            )
        )

    # sort by the raw float points, not the rounded match_score — rounding
    # to a display percentage creates ties that would fall back to catalog
    # order (movies always listed before series), silently starving series
    # out of the top picks even when they scored just as well.
    scored.sort(key=lambda quad: quad[0], reverse=True)

    if required_any_groups:
        picks = _pick_with_genre_coverage(scored, required_any_groups, limit=limit)
    else:
        picks = _pick_with_variety(scored, limit=limit)

    return RecommendResponse(
        taste_summary=summarize_taste(taste_ratings, mood, lang),
        recommendations=picks,
    )
