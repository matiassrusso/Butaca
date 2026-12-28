"""Aggregates a user's watched-titles history into a visual taste profile
(genre weights, decade counts, favorite directors/actors) by matching each
title against TMDb.
"""

import math
from concurrent.futures import ThreadPoolExecutor

from . import tmdb_client

# ponytail: matching + credits are one TMDb request each, and a real
# Letterboxd export can run into the hundreds of titles — cap both stages so
# a profile load stays fast. Raise these if a slower-but-fuller profile is
# worth the wait.
MAX_TITLES_TO_MATCH = 150
MAX_TITLES_FOR_CREDITS = 50
TOP_GENRES = 8
TOP_DECADES = 10
TOP_PEOPLE = 8
LOVED_RATING = 4
DISLIKED_RATING = 2.5
MAX_SEEDS = 20

# these are blocking network calls, not CPU work, so a thread pool gets real
# concurrency despite the GIL — this is what turns ~150 sequential TMDb
# round trips (each ~200-400ms, tens of seconds total) into a few seconds.
# TMDb's rate limit is ~50 req/s, well above this worker count.
MATCH_WORKERS = 10


def resolve_title(
    title: str, kind: str = "movie", tmdb_id: int | None = None, year: int | None = None
) -> dict | None:
    """El título de TMDb que corresponde a algo que el usuario puntuó.

    Único lugar donde se resuelve: cuando cada llamador lo hacía por su cuenta,
    dos de los tres pedían /movie/<id> también para las series, y como los ids
    de película y de serie son espacios separados el perfil terminaba con el
    director y los géneros de una película cualquiera."""
    if tmdb_id is not None:
        match = tmdb_client.fetch_title_by_id(tmdb_id, kind)
        if match:
            return match
    if kind == "series":
        # search_title busca película primero: una serie sin id matchearía una
        # peli con nombre parecido
        found = next(
            (item for item in tmdb_client.search_any_titles(title) if item.get("kind") == "series"),
            None,
        )
        # el buscador devuelve la ficha corta (sin géneros ni tags): hace falta la
        # completa, que es la que usan el perfil y el puntaje
        return tmdb_client.fetch_title_by_id(found["tmdb_id"], "series") if found else None
    if year is not None:
        # el año separa una remake del original. Letterboxd y TMDb no siempre
        # coinciden (festival contra estreno), así que si no aparece se busca sin él
        match = tmdb_client.search_title(title, year)
        if match:
            return match
    return tmdb_client.search_title(title)


def _match_title(item: dict) -> tuple[dict, dict | None]:
    try:
        return item, resolve_title(
            item["title"], item.get("kind") or "movie", item.get("tmdb_id"), item.get("year")
        )
    except tmdb_client.TmdbError:
        return item, None


def _fetch_credits(pair: tuple[dict, dict]) -> tuple[dict, dict | None]:
    item, match = pair
    try:
        return item, tmdb_client.fetch_taste_credits(match["tmdb_id"], kind=match["kind"])
    except tmdb_client.TmdbError:
        return item, None


def match_titles(watched_items: list[dict]) -> list[tuple[dict, dict]]:
    """Resuelve contra TMDb los títulos que más definen el gusto del usuario.

    Sale de build_taste_profile, que lo hacía y después tiraba los matches
    quedándose solo con géneros/décadas/credits. Los embeddings de
    /recommend necesitan el match completo (tmdb_id, kind, tags, overview), y
    este es el único lugar del flujo donde ya está pago: separarlo lo hace
    reusable sin una sola llamada extra de red.

    Viene ordenado por rating descendente, igual que antes.
    """
    # highest-rated first: within the cap, prioritize the titles that most
    # define this user's taste, not just the most recently imported ones
    ranked = sorted(watched_items, key=lambda item: item["rating"], reverse=True)
    # más un lugar reservado para lo peor puntuado: con historiales de cientos de
    # títulos el tope se llenaba de favoritas y el motor nunca se enteraba de qué
    # NO le gusta a la persona
    disliked = [item for item in ranked if item["rating"] <= DISLIKED_RATING]
    disliked = disliked[-(MAX_TITLES_TO_MATCH // 5):]
    kept = ranked[: MAX_TITLES_TO_MATCH - len(disliked)]
    candidates = kept + [item for item in disliked if item not in kept]

    with ThreadPoolExecutor(max_workers=MATCH_WORKERS) as pool:
        matched = pool.map(_match_title, candidates)
    return [(item, match) for item, match in matched if match]


# Qué parte del cine conocido (300 a 600 más votadas de TMDb, medido 2026-12-28)
# tiene cada género. Sin esto "el 60% de lo que amás es Drama" parece un gusto.
GENRE_BASE_RATE = {
    "Acción": 0.37, "Drama": 0.34, "Aventura": 0.30, "Comedia": 0.27, "Ciencia ficción": 0.25,
    "Thriller": 0.23, "Fantasía": 0.19, "Familia": 0.15, "Crimen": 0.14, "Romance": 0.13,
    "Animación": 0.11, "Terror": 0.11, "Misterio": 0.09, "Historia": 0.04, "Bélica": 0.03,
    "Western": 0.02, "Música": 0.02, "Documental": 0.01,
}


def _genre_affinity(loved: list, disliked: list) -> dict[str, float]:
    """-1..1 por género: cuánto más (o menos) que el promedio aparece en lo
    amado, menos la mitad de lo mismo en lo que no gustó."""
    if not loved:
        return {}

    def _lift(pairs: list, genre: str, base: float) -> float:
        if not pairs:
            return 0.0
        share = sum(genre in match["genres"] for _, match in pairs) / len(pairs)
        return math.log((share + 0.05) / (base + 0.05))

    return {
        genre: round(max(-1.0, min(1.0, (_lift(loved, genre, base) - 0.5 * _lift(disliked, genre, base)) / 1.2)), 3)
        for genre, base in GENRE_BASE_RATE.items()
    }


def build_taste_profile(
    watched_items: list[dict], matches: list[tuple[dict, dict]] | None = None
) -> dict:
    total_count = len(watched_items)
    # `matches` se pasa cuando el caller ya los resolvió (ver match_titles) para
    # no repetir las ~150 búsquedas contra TMDb; sin eso se resuelven acá.
    if matches is None:
        matches = match_titles(watched_items)

    genre_weight: dict[str, float] = {}
    decade_count: dict[int, int] = {}
    for item, match in matches:
        if item["rating"] <= DISLIKED_RATING:
            continue  # "te gusta el Terror" no sale de cuatro que odiaste
        for genre in match["genres"]:
            genre_weight[genre] = genre_weight.get(genre, 0.0) + item["rating"]
        decade = (match["year"] // 10) * 10
        decade_count[decade] = decade_count.get(decade, 0) + 1

    # Solo lo que le GUSTÓ dice qué personas buscar: contando todo, tres
    # puntajes de 1,5 a películas de Ryan Gosling lo volvían "tu actor favorito"
    loved = [pair for pair in matches if pair[0]["rating"] >= LOVED_RATING]
    disliked = [pair for pair in matches if pair[0]["rating"] <= DISLIKED_RATING]
    person_ids: dict[str, int] = {}

    director_count: dict[str, int] = {}
    actor_count: dict[str, int] = {}
    with ThreadPoolExecutor(max_workers=MATCH_WORKERS) as pool:
        credited = pool.map(_fetch_credits, loved[:MAX_TITLES_FOR_CREDITS])
    for _item, credits in credited:
        if credits is None:
            continue
        person_ids.update(credits.get("person_ids") or {})
        if credits["director"]:
            director_count[credits["director"]] = director_count.get(credits["director"], 0) + 1
        for actor in credits["actors"]:
            actor_count[actor] = actor_count.get(actor, 0) + 1

    return {
        "matched_count": len(matches),
        "total_count": total_count,
        "genre_breakdown": [
            {"genre": genre, "weight": weight}
            for genre, weight in sorted(
                genre_weight.items(), key=lambda kv: kv[1], reverse=True
            )[:TOP_GENRES]
        ],
        "decade_breakdown": [
            {"decade": decade, "count": count}
            for decade, count in sorted(decade_count.items())[-TOP_DECADES:]
        ],
        "top_directors": [
            {"name": name, "count": count, "id": person_ids.get(name)}
            for name, count in sorted(
                director_count.items(), key=lambda kv: kv[1], reverse=True
            )[:TOP_PEOPLE]
        ],
        "top_actors": [
            {"name": name, "count": count, "id": person_ids.get(name)}
            for name, count in sorted(
                actor_count.items(), key=lambda kv: kv[1], reverse=True
            )[:TOP_PEOPLE]
        ],
        "genre_affinity": _genre_affinity(loved, disliked),
        "seeds": [
            {"tmdb_id": match["tmdb_id"], "title": item["title"]}
            for item, match in loved
            if match["kind"] == "movie"
        ][:MAX_SEEDS],
    }
