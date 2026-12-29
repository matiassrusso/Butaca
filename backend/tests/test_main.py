import io
import json
import zipfile

import pytest
from fastapi.testclient import TestClient

from backend.app import (
    db,
    embeddings,
    letterboxd_scrape,
    llm_client,
    onboarding_titles,
    vibes_clustering,
)
from backend.app import main as main_module
from backend.app.llm_client import LlmError
from backend.app.main import (
    TASTE_TAG_LOOKUP_CAP,
    _enrich_loved_ratings_with_genre_tags,
    _movement_candidates,
    _VIBE_RECOMPUTE_LOCK,
    app,
)
from backend.app.models import RatedItem, Recommendation
from backend.app.tmdb_client import TmdbError

client = TestClient(app)

VALID_RATINGS_CSV = (
    "Name,Rating,Review\n"
    "An Old Favorite,5,slow psychological action romance and funny all mixed together"
)


def _zip_bytes(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buffer.getvalue()


def _auth_headers(username: str) -> dict[str, str]:
    client.post(
        "/auth/register",
        json={"username": username, "password": "supersecret", "email": f"{username}@example.com"},
    )
    login = client.post("/auth/login", json={"username": username, "password": "supersecret"})
    return {"Authorization": f"Bearer {login.json()['token']}"}


def _post_zip(
    headers: dict[str, str],
    ratings_csv: str = VALID_RATINGS_CSV,
    mood: str = "",
    zip_files: dict[str, str] | None = None,
    **extra_form_fields: str,
):
    return client.post(
        "/recommend/zip",
        headers=headers,
        data={"mood": mood, **extra_form_fields},
        files={
            "file": (
                "export.zip",
                _zip_bytes(zip_files or {"ratings.csv": ratings_csv}),
                "application/zip",
            )
        },
    )


def test_health_accepts_get_and_head() -> None:
    # uptime monitors probe with HEAD by default; GET-only 405s every check
    assert client.get("/health").status_code == 200
    assert client.head("/health").status_code == 200


def test_security_headers_on_health() -> None:
    response = client.get("/health")

    assert response.headers["strict-transport-security"] == "max-age=31536000; includeSubDomains"
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"


def test_cors_preflight_still_allows_known_origin() -> None:
    # el middleware de hardening envuelve a CORS: el preflight tiene que seguir
    # saliendo con Access-Control-* (y, de paso, con los headers nuevos).
    response = client.options(
        "/health",
        headers={"Origin": "http://localhost:4173", "Access-Control-Request-Method": "GET"},
    )

    assert response.status_code == 200
    assert response.headers["access-control-allow-origin"] == "http://localhost:4173"
    assert response.headers["x-content-type-options"] == "nosniff"


def test_recommend_zip_rejects_non_zip_filename() -> None:
    headers = _auth_headers("notazip")
    response = client.post(
        "/recommend/zip",
        headers=headers,
        data={"mood": ""},
        files={"file": ("export.csv", b"Name,Rating\nFoo,4.5", "text/csv")},
    )

    assert response.status_code == 400


def test_recommend_zip_rejects_zip_without_ratings_or_reviews() -> None:
    headers = _auth_headers("noratings")
    response = client.post(
        "/recommend/zip",
        headers=headers,
        data={"mood": ""},
        files={
            "file": (
                "export.zip",
                _zip_bytes({"profile.csv": "Date Joined,Username\n2024-01-01,someone\n"}),
                "application/zip",
            )
        },
    )

    assert response.status_code == 400


def test_recommend_zip_rejects_ratings_csv_with_no_valid_rows() -> None:
    headers = _auth_headers("novalid")
    response = _post_zip(headers, ratings_csv="Name,Rating\nUnrated Movie,\n")

    assert response.status_code == 400


def test_recommend_zip_returns_picks_with_ids_for_valid_zip() -> None:
    headers = _auth_headers("validzip")
    response = _post_zip(headers)

    assert response.status_code == 200
    recommendations = response.json()["recommendations"]
    assert recommendations
    assert all(item["id"] is not None for item in recommendations)


def test_recommend_letterboxd_returns_picks_for_valid_username(monkeypatch) -> None:
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        lambda username: (
            [
                RatedItem(
                    title="An Old Favorite",
                    rating=5,
                    review="slow psychological action romance and funny all mixed together",
                    watched_date="2024-01-01",
                )
            ],
            set(),
        ),
    )
    headers = _auth_headers("lbusername")

    response = client.post(
        "/recommend/letterboxd",
        headers=headers,
        data={"username": "someuser", "mood": ""},
    )

    assert response.status_code == 200
    assert response.json()["recommendations"]


def test_recommend_letterboxd_persists_tmdb_id_from_rss(monkeypatch) -> None:
    # el tmdb:movieId del RSS de username tiene que sobrevivir el round-trip
    # completo: RSS -> RatedItem -> rated_items (DB) -> get_watched_items
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        lambda username: (
            [
                RatedItem(
                    title="GoodFellas", rating=5, review="", watched_date="2024-01-01", tmdb_id=769
                )
            ],
            set(),
        ),
    )
    headers = _auth_headers("lbtmdbid")

    response = client.post(
        "/recommend/letterboxd", headers=headers, data={"username": "someuser", "mood": ""}
    )

    assert response.status_code == 200
    user_id = db.get_user_by_username("lbtmdbid")["id"]
    watched = db.get_watched_items(user_id)
    goodfellas = next(item for item in watched if item["title"] == "GoodFellas")
    assert goodfellas["tmdb_id"] == 769
    assert goodfellas["source"] == "import"


def test_letterboxd_import_claims_username_then_protects_profile(monkeypatch) -> None:
    """El primer username importado queda registrado como tuyo y persiste. Un
    username distinto después genera picks pero NO toca tus rated_items —
    escenario de Matías: le mostrás la página a un amigo, pone su usuario, y
    antes te sobrescribía el perfil."""

    def diary_for(username: str):
        title = "GoodFellas" if username == "matias" else "Shrek"
        return ([RatedItem(title=title, rating=5, review="", watched_date="2024-01-01")], set())

    monkeypatch.setattr(letterboxd_scrape, "fetch_letterboxd_diary", diary_for)
    headers = _auth_headers("lbowner")
    user_id = db.get_user_by_username("lbowner")["id"]

    client.post("/recommend/letterboxd", headers=headers, data={"username": "matias", "mood": ""})

    assert client.get("/auth/me", headers=headers).json()["letterboxd_username"] == "matias"
    assert any(item["title"] == "GoodFellas" for item in db.get_watched_items(user_id))
    sessions_before = len(db.get_recommendation_history(user_id))

    # ahora el amigo
    response = client.post(
        "/recommend/letterboxd", headers=headers, data={"username": "elamigo", "mood": ""}
    )

    assert response.status_code == 200
    titles = {item["title"] for item in db.get_watched_items(user_id)}
    assert "Shrek" not in titles, "el import de otra cuenta no debe escribir en tu perfil"
    assert "GoodFellas" in titles
    body = response.json()
    assert body["ephemeral"] is True
    assert body["session_id"] is None
    assert all(item["id"] < 0 for item in body["recommendations"])
    assert len(db.get_recommendation_history(user_id)) == sessions_before
    # y el dueño no cambió
    assert client.get("/auth/me", headers=headers).json()["letterboxd_username"] == "matias"


def test_put_profile_letterboxd_overwrites_and_unlinks() -> None:
    headers = _auth_headers("lbsetter")

    client.put("/profile/letterboxd", headers=headers, json={"letterboxd_username": "  nuevo  "})
    assert client.get("/auth/me", headers=headers).json()["letterboxd_username"] == "nuevo"

    client.put("/profile/letterboxd", headers=headers, json={"letterboxd_username": ""})
    assert client.get("/auth/me", headers=headers).json()["letterboxd_username"] is None


def test_recommend_letterboxd_surfaces_scrape_errors_as_400(monkeypatch) -> None:
    def raise_scrape_error(username: str):
        raise letterboxd_scrape.ScrapeError(f"No encontré un usuario de Letterboxd llamado «{username}».")

    monkeypatch.setattr(letterboxd_scrape, "fetch_letterboxd_diary", raise_scrape_error)
    headers = _auth_headers("lbmissing")

    response = client.post(
        "/recommend/letterboxd",
        headers=headers,
        data={"username": "nosuchuser", "mood": ""},
    )

    assert response.status_code == 400


def test_recommend_letterboxd_rejects_invalid_mode(monkeypatch) -> None:
    headers = _auth_headers("lbbadmode")

    response = client.post(
        "/recommend/letterboxd",
        headers=headers,
        data={"username": "someuser", "mode": "not-a-mode"},
    )

    assert response.status_code == 400


def test_recommend_letterboxd_enriches_taste_from_tmdb_genres_when_reviews_are_empty(
    monkeypatch,
) -> None:
    # username imports never carry review text, so without genre enrichment
    # every pick falls back to the same generic "apuesta distinta" reason
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        lambda username: (
            [RatedItem(title="Loved Movie", rating=5, review="", watched_date="2024-01-01")],
            set(),
        ),
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title: {"tags": ["dark", "psychological"]},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates",
        lambda mood: [{"title": "Dark Pick", "year": 2020, "kind": "movie", "tags": ["dark"]}],
    )

    headers = _auth_headers("lbenrich")
    response = client.post(
        "/recommend/letterboxd",
        headers=headers,
        data={"username": "someuser", "mood": ""},
    )

    assert response.status_code == 200
    assert "apuesta distinta" not in response.json()["recommendations"][0]["why"]


def test_enrich_loved_ratings_adds_tmdb_genre_tags_to_loved_titles_only(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title: {"tags": ["dark", "psychological"]} if title == "Loved Movie" else None,
    )

    loved = RatedItem(title="Loved Movie", rating=5, review="")
    hated = RatedItem(title="Hated Movie", rating=1, review="")
    ratings = [loved, hated]

    _enrich_loved_ratings_with_genre_tags(ratings)

    assert set(loved.tags) == {"dark", "psychological"}
    assert hated.tags == []


def test_enrich_loved_ratings_noop_when_tmdb_not_configured(monkeypatch) -> None:
    def fail_if_called(title):
        raise AssertionError("should not call TMDb when not configured")

    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", fail_if_called)

    ratings = [RatedItem(title="Loved Movie", rating=5, review="")]
    _enrich_loved_ratings_with_genre_tags(ratings)

    assert ratings[0].tags == []


def test_enrich_loved_ratings_skips_titles_that_fail_to_match(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def raise_error(title):
        raise TmdbError("boom")

    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", raise_error)

    ratings = [RatedItem(title="Loved Movie", rating=5, review="")]
    _enrich_loved_ratings_with_genre_tags(ratings)  # must not raise

    assert ratings[0].tags == []


def test_enrich_loved_ratings_respects_lookup_cap(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_search(title):
        calls.append(title)
        return {"tags": ["dark"]}

    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", fake_search)

    ratings = [
        RatedItem(title=f"Loved {i}", rating=5, review="") for i in range(TASTE_TAG_LOOKUP_CAP + 5)
    ]
    _enrich_loved_ratings_with_genre_tags(ratings)

    assert len(calls) == TASTE_TAG_LOOKUP_CAP


def test_enrich_loved_ratings_uses_tmdb_id_when_present_no_search(monkeypatch) -> None:
    # el tmdb:movieId del RSS de username evita la búsqueda por texto —
    # ahorra el request y el riesgo de matchear un remake homónimo
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fail_if_called(title):
        raise AssertionError("no debería buscar por texto si ya tiene tmdb_id")

    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", fail_if_called)
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {"tags": ["dark", "psychological"]} if tmdb_id == 769 else None,
    )

    ratings = [RatedItem(title="GoodFellas", rating=5, review="", tmdb_id=769)]
    _enrich_loved_ratings_with_genre_tags(ratings)

    assert set(ratings[0].tags) == {"dark", "psychological"}


def test_enrich_loved_ratings_falls_back_to_search_when_id_lookup_misses(monkeypatch) -> None:
    # si el id no resuelve (título borrado de TMDb, id viejo, etc.) cae al
    # camino de siempre en vez de perder la señal
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_title_by_id", lambda tmdb_id, kind: None)
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title", lambda title: {"tags": ["dark"]}
    )

    ratings = [RatedItem(title="GoodFellas", rating=5, review="", tmdb_id=999999)]
    _enrich_loved_ratings_with_genre_tags(ratings)

    assert ratings[0].tags == ["dark"]


def test_watchlist_preference_tags_aggregates_genre_tags(monkeypatch) -> None:
    # #6 (2026-08-29): la watchlist alimenta preferred_tags como señal suave.
    # El CONTEO importa: recommender solo cuenta un tag como preferido si
    # aparece 2+ veces, así que un género en 2 títulos de la watchlist pesa.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(main_module.db, "get_watchlist_items", lambda user_id: ["A", "B", "C"])
    tags_by_title = {
        "A": {"tags": ["thriller", "dark"]},
        "B": {"tags": ["thriller"]},
        "C": {"tags": ["comedy"]},
    }
    monkeypatch.setattr(
        main_module.tmdb_client, "search_title", lambda title: tags_by_title.get(title)
    )

    result = main_module._watchlist_preference_tags(1)

    assert result["thriller"] == 2  # cruza el umbral >=2 de recommender
    assert result["dark"] == 1
    assert result["comedy"] == 1


def test_watchlist_preference_tags_empty_when_no_watchlist(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(main_module.db, "get_watchlist_items", lambda user_id: [])
    assert not main_module._watchlist_preference_tags(1)


def test_pairwise_preference_tags_weights_by_win_count(monkeypatch) -> None:
    # #8 (2026-08-29): ganar en "¿cuál te gustó más?" empuja los tags del
    # ganador al scoring, ponderado por victorias -- así un título que preferís
    # seguido (aunque lo puntuaste más bajo) cruza el umbral >=2 de recommender.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        main_module.db, "get_pairwise_win_counts", lambda uid: {"la odisea": 3, "toy story": 1}
    )
    tags_by_title = {"la odisea": {"tags": ["epic", "drama"]}, "toy story": {"tags": ["animation"]}}
    monkeypatch.setattr(
        main_module.tmdb_client, "search_title", lambda title: tags_by_title.get(title)
    )

    result = main_module._pairwise_preference_tags(1)

    assert result["epic"] == 3
    assert result["drama"] == 3
    assert result["animation"] == 1


def test_feedback_accepts_own_recommendation() -> None:
    headers = _auth_headers("feedbackok")
    picks = _post_zip(headers).json()["recommendations"]

    response = client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": picks[0]["id"], "status": "interested"},
    )

    assert response.status_code == 201


def test_site_feedback_accepts_logged_in_user() -> None:
    headers = _auth_headers("sitefeedbackuser")

    response = client.post(
        "/site-feedback",
        headers=headers,
        json={"message": "Me gustaría poder guardar listas.", "email": "contact@example.com"},
    )

    assert response.status_code == 201
    entries = db.get_site_feedback()
    assert entries[0]["user_id"] == db.get_user_by_username("sitefeedbackuser")["id"]
    assert entries[0]["message"] == "Me gustaría poder guardar listas."
    assert entries[0]["email"] == "contact@example.com"


def test_site_feedback_accepts_anonymous_user() -> None:
    response = client.post(
        "/site-feedback",
        json={"message": "Excelente idea.", "email": ""},
    )

    assert response.status_code == 201
    entry = db.get_site_feedback()[0]
    assert entry["user_id"] is None
    assert entry["email"] == ""


def test_admin_site_feedback_is_gated(monkeypatch) -> None:
    assert client.get("/admin/site-feedback").status_code == 404

    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "site-feedback-secret")
    assert client.get("/admin/site-feedback").status_code == 403

    db.save_site_feedback(None, "Para el administrador", "")
    response = client.get(
        "/admin/site-feedback", headers={"X-Admin-Token": "site-feedback-secret"}
    )

    assert response.status_code == 200
    assert response.json()["entries"][0]["message"] == "Para el administrador"


def test_interested_feedback_reaches_the_scoring_engine() -> None:
    """El botón "Me interesa" se guardaba pero recommend() nunca lo leía
    (preguntado por Matías, 2026-08-07: "¿tiene impacto?"). Recorre el camino
    real por HTTP y verifica que la señal llegue a lo que consume el motor."""
    headers = _auth_headers("interestedsignal")
    user_id = db.get_user_by_username("interestedsignal")["id"]
    picks = _post_zip(headers).json()["recommendations"]

    assert db.get_feedback_signals(user_id)["interested"] == []

    marked = picks[:2]
    for pick in marked:
        assert client.post(
            "/feedback",
            headers=headers,
            json={"recommendation_id": pick["id"], "status": "interested"},
        ).status_code == 201

    signals = db.get_feedback_signals(user_id)
    # antes del fix esta clave no existía y el motor nunca veía la señal
    assert {item["title"] for item in signals["interested"]} == {p["title"] for p in marked}
    # y no se excluye: que algo te interese no es motivo para dejar de mostrarlo
    assert all(p["title"] not in signals["seen_titles"] for p in marked)
    assert all(p["title"] not in {i["title"] for i in signals["not_interested"]} for p in marked)


def test_feedback_rejects_recommendation_from_another_user() -> None:
    headers_a = _auth_headers("owner")
    headers_b = _auth_headers("intruder")
    picks = _post_zip(headers_a).json()["recommendations"]

    response = client.post(
        "/feedback",
        headers=headers_b,
        json={"recommendation_id": picks[0]["id"], "status": "interested"},
    )

    assert response.status_code == 404


def test_rate_title_persists_to_watched_history() -> None:
    # pedido de Matías (2026-07-31): "Ya la vi" en el modal ahora puede
    # puntuar directo, sin recommendation_id — tiene que andar también para
    # picks de /weekly, que no tienen fila en recommendations_served.
    headers = _auth_headers("ratetitle")

    response = client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Spider-Man: Brand New Day", "rating": 4.5, "tmdb_id": 969681},
    )

    assert response.status_code == 201
    watched = client.get("/history/watched", headers=headers).json()["items"]
    assert any(
        item["title"] == "Spider-Man: Brand New Day"
        and item["rating"] == 4.5
        and item["source"] == "star"
        for item in watched
    )


def test_rate_title_rejects_out_of_range_rating() -> None:
    headers = _auth_headers("ratebadrange")

    response = client.post(
        "/profile/rate", headers=headers, json={"title": "X", "rating": 6}
    )

    assert response.status_code == 422


def test_rate_title_rejects_non_half_star_rating() -> None:
    headers = _auth_headers("ratebadstep")

    response = client.post(
        "/profile/rate", headers=headers, json={"title": "X", "rating": 3.25}
    )

    assert response.status_code == 422


def test_rate_title_does_not_override_letterboxd_rating() -> None:
    headers = _auth_headers("rateletterboxdpriority")
    user_id = db.get_user_by_username("rateletterboxdpriority")["id"]
    db.save_rated_items(
        user_id, [("Rocky", 4.5, "From Letterboxd", "", "import", 1366)]
    )
    # También cubre duplicados creados antes de que existiera esta regla.
    db.save_rated_items(user_id, [("Rocky (1976)", 2.0, "", "", "star", 1366)])

    response = client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Rocky", "rating": 1.0, "tmdb_id": 1366},
    )

    assert response.status_code == 201
    assert response.json() == {
        "status": "preserved",
        "rating": 4.5,
        "source": "import",
    }
    rocky = next(item for item in db.get_watched_items(user_id) if item["title"] == "Rocky")
    assert rocky["rating"] == 4.5
    assert rocky["source"] == "import"


def test_movie_details_returns_saved_butaca_rating(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_credits", lambda *args, **kwargs: [])
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_trailer_key", lambda *args, **kwargs: None)
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_watch_providers", lambda *args, **kwargs: None)
    headers = _auth_headers("detailsrating")
    client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Rocky", "rating": 4.0, "tmdb_id": 1366, "review": "Gripping."},
    )

    response = client.get("/movies/1366/details?title=Rocky", headers=headers)

    assert response.status_code == 200
    assert response.json()["user_rating"] == 4.0
    assert response.json()["rating_source"] == "star"
    assert response.json()["user_review"] == "Gripping."

    client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Rocky", "rating": 2.5, "tmdb_id": 1366},
    )
    updated = client.get("/movies/1366/details?title=Rocky", headers=headers)
    assert updated.json()["user_rating"] == 2.5


def test_recommend_zip_falls_back_to_mock_catalog_when_tmdb_fails(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def raise_tmdb_error(mood: str):
        raise TmdbError("boom")

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", raise_tmdb_error)

    headers = _auth_headers("tmdbfallback")
    response = _post_zip(headers)

    assert response.status_code == 200
    assert len(response.json()["recommendations"]) == 6


def test_recommend_zip_expands_pool_when_initial_matches_are_weak(monkeypatch) -> None:
    # invariante de Matías (TASKS.md, 2026-08-02): si el pool inicial no
    # llega a 6 picks fuertes, _finish_recommend pide un pool más grande a
    # TMDb (fetch_candidates con más páginas) antes de resignarse a mostrar
    # menos — nunca rellena con lo débil que ya había descartado.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.search_title",
        lambda title: (_ for _ in ()).throw(TmdbError("sin perfil en este test")),
    )

    def fake_fetch_candidates(mood: str, pages: int = 2):
        if pages == 4:
            return [
                {"title": "Strong Late Arrival", "year": 2021, "kind": "movie", "tags": ["psychological", "dark"]},
            ]
        return [{"title": "Weak Only", "year": 2021, "kind": "movie", "tags": ["quiet"]}]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", fake_fetch_candidates)

    headers = _auth_headers("expandpool")
    response = _post_zip(
        headers, ratings_csv="Name,Rating,Review\nAn Old Favorite,5,psychological and intense"
    )

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["recommendations"]}
    assert "Strong Late Arrival" in titles
    assert "Weak Only" not in titles


def test_recommend_zip_carries_poster_and_overview_fields(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_fetch_candidates(mood: str):
        return [
            {
                "title": "Custom Movie",
                "year": 2021,
                "kind": "movie",
                "tags": ["psychological", "dark"],
                "poster_path": "https://image.tmdb.org/t/p/w500/poster.jpg",
                "backdrop_path": "https://image.tmdb.org/t/p/w780/backdrop.jpg",
                "overview": "A moody thriller.",
                "vote_average": 7.4,
            }
        ]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", fake_fetch_candidates)

    headers = _auth_headers("posterfields")
    response = _post_zip(
        headers, ratings_csv="Name,Rating,Review\nWhiplash,4.5,psychological and intense"
    )

    assert response.status_code == 200
    item = response.json()["recommendations"][0]
    assert item["poster_path"] == "https://image.tmdb.org/t/p/w500/poster.jpg"
    assert item["backdrop_path"] == "https://image.tmdb.org/t/p/w780/backdrop.jpg"
    assert item["overview"] == "A moody thriller."
    assert item["vote_average"] == 7.4


def test_recommend_zip_uses_llm_refinement_when_configured(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")

    def fake_refine(ratings, mood, heuristic, lang="es"):
        picked = heuristic.recommendations[0].model_copy(update={"why": "elegido por el agente"})
        return heuristic.model_copy(
            update={"taste_summary": "resumen del agente", "recommendations": [picked]}
        )

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", fake_refine)

    headers = _auth_headers("llmok")
    response = _post_zip(headers)

    assert response.status_code == 200
    body = response.json()
    assert body["taste_summary"] == "resumen del agente"
    assert body["recommendations"][0]["why"] == "elegido por el agente"
    assert body["recommendations"][0]["id"] is not None
    # el pick del agente va primero, y la tanda se completa desde el pool
    # heurístico: que el LLM devuelva menos de 6 no es razón para mostrarle
    # 1 sola card al usuario (2026-08-07)
    assert len(body["recommendations"]) == 6


def test_recommend_zip_falls_back_to_heuristic_when_llm_fails(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")

    def raise_llm_error(ratings, mood, heuristic, lang="es"):
        raise LlmError("boom")

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", raise_llm_error)

    headers = _auth_headers("llmfallback")
    response = _post_zip(headers)

    assert response.status_code == 200
    assert len(response.json()["recommendations"]) == 6


def test_recommend_zip_prioritizes_new_titles_then_fills_to_six() -> None:
    headers = _auth_headers("nuevospicks")
    # tags directos (columna Tags real de Letterboxd) que cubren TODO el
    # vocabulario del catálogo mock, para que las 8 películas/series crucen
    # el piso de match y "Nuevos picks" tenga de dónde sacar títulos nuevos
    # en la segunda tanda — con señal débil, ninguna cruzaría el piso.
    broad_tags_csv = (
        "Name,Rating,Review,Tags\n"
        'An Old Favorite,5,,"dialogue-heavy,romantic,intimate,walking,'
        "psychological,dark,stylized,thriller,quiet,architectural,"
        "melancholic,slow,kinetic,action,loud,blockbuster,mysterious,drama,"
        'light,indie,restless,character,existential,sad,prestige,mystery,'
        'funny,sharp,messy"'
    )

    # el Tags de Letterboxd solo se lee de reviews.csv/diary.csv, no de
    # ratings.csv (letterboxd_zip.parse_letterboxd_zip) — reviews.csv sirve
    # además como base (Name/Rating/Review) porque RATINGS_FILES lo prefiere.
    first = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]
    second = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]

    first_titles = {item["title"] for item in first}
    second_titles = {item["title"] for item in second}
    assert len(second) == 6
    assert second_titles - first_titles


def test_recommend_zip_never_repeats_the_immediately_previous_batch(monkeypatch) -> None:
    # bug reportado por Matías (2026-08-11, con capturas): "Nuevos picks"
    # devolvió 2 títulos de la tanda anterior. filled_with_old relajaba TODO
    # el historial de already_recommended por igual, así que un pool chico
    # podía devolver exactamente el mismo pick recién mostrado. Con un pool
    # de sobra (16 títulos acá, contra los 6 que entran por tanda), el batch
    # siguiente nunca debería repetir ninguno del batch inmediatamente
    # anterior — aunque sí puede reciclar de tandas más viejas si hace falta.
    broad_tags = [
        "dialogue-heavy", "romantic", "intimate", "walking",
        "psychological", "dark", "stylized", "thriller",
        "quiet", "architectural", "melancholic", "slow",
        "kinetic", "action", "loud", "blockbuster",
        "mysterious", "drama", "light", "indie",
        "restless", "character", "existential", "sad",
        "prestige", "mystery", "funny", "sharp", "messy",
    ]
    big_catalog = [
        {
            "title": f"Fake Movie {i}",
            "year": 2000 + i,
            "kind": "movie",
            "tags": broad_tags[i % len(broad_tags): i % len(broad_tags) + 4] or broad_tags[:4],
        }
        for i in range(16)
    ]
    monkeypatch.setattr(main_module.catalog, "CATALOG", big_catalog)

    broad_tags_csv = (
        "Name,Rating,Review,Tags\n"
        'An Old Favorite,5,,"' + ",".join(broad_tags) + '"'
    )
    headers = _auth_headers("noimmediaterepeat")

    first = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]
    second = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]
    third = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]

    first_titles = {item["title"] for item in first}
    second_titles = {item["title"] for item in second}
    third_titles = {item["title"] for item in third}

    assert len(second) == 6
    assert len(third) == 6
    assert not (first_titles & second_titles)
    assert not (second_titles & third_titles)


def test_recommend_zip_filled_with_old_still_respects_match_floor(monkeypatch) -> None:
    # bug reportado por Matías (2026-08-05): "Nuevos picks" agotaba el pool
    # nuevo y caía a filled_with_old -> predict_fit, que a diferencia de
    # refine_recommendations no tiene piso de score -- el LLM devolvía 35-40%
    # y esos picks se colaban junto a otros de 78-82%.
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    broad_tags_csv = (
        "Name,Rating,Review,Tags\n"
        'An Old Favorite,5,,"dialogue-heavy,romantic,intimate,walking,'
        "psychological,dark,stylized,thriller,quiet,architectural,"
        "melancholic,slow,kinetic,action,loud,blockbuster,mysterious,drama,"
        'light,indie,restless,character,existential,sad,prestige,mystery,'
        'funny,sharp,messy"'
    )
    headers = _auth_headers("floorfilledold")

    def fake_predict(user_id, ratings, heuristic, lang="es", for_you=False):
        assert for_you  # es una recomendación: se explica, no se juzga
        picks = [
            rec.model_copy(update={"match_score": 35 if i == 0 else rec.match_score})
            for i, rec in enumerate(heuristic.recommendations)
        ]
        return heuristic.model_copy(update={"recommendations": picks})

    _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv})
    monkeypatch.setattr("backend.app.main.llm_client.predict_fit", fake_predict)
    second = _post_zip(headers, zip_files={"reviews.csv": broad_tags_csv}).json()["recommendations"]

    assert all(item["match_score"] >= 60 for item in second)


def _broad_tags_csv() -> str:
    return (
        "Name,Rating,Review,Tags\n"
        'An Old Favorite,5,,"dialogue-heavy,romantic,intimate,walking,'
        "psychological,dark,stylized,thriller,quiet,architectural,"
        "melancholic,slow,kinetic,action,loud,blockbuster,mysterious,drama,"
        'light,indie,restless,character,existential,sad,prestige,mystery,'
        'funny,sharp,messy"'
    )


def test_recommend_keeps_llm_why_when_it_scores_a_pick_below_the_floor(monkeypatch) -> None:
    # bug reportado por Matías (2026-08-23): 4/6 con badge heurístico. El LLM SÍ
    # explica el pick pero le pone su propio match_score 51-59; el piso de 60 se
    # aplicaba sobre ESE score transitorio y descartaba el pick, que volvía como
    # relleno heurístico PERDIENDO el "why" — y encima ese número nunca se
    # muestra (el que se ve es el del motor, >=60). Ahora el piso se aplica sobre
    # el score del motor, así que el why del LLM se conserva.
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("floorwhy")

    def fake_refine(ratings, mood, heuristic, lang="es"):
        # el LLM explica los 6 pero le pone 55 (hueco 51-59) a 2 de ellos
        picks = [
            rec.model_copy(update={"match_score": 55 if i < 2 else 80, "refined": True})
            for i, rec in enumerate(heuristic.recommendations[:6])
        ]
        return heuristic.model_copy(update={"recommendations": picks})

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", fake_refine)
    picks = _post_zip(headers, zip_files={"reviews.csv": _broad_tags_csv()}).json()["recommendations"]

    assert len(picks) == 6
    # el número que se muestra es el del motor, siempre por encima del piso
    assert all(item["match_score"] >= 60 for item in picks)
    # y NINGUNO cae al heurístico: el why del LLM se conserva en los 6
    assert all(item["refined"] for item in picks)


def test_recommend_refills_with_heuristic_when_the_llm_returns_fewer_than_six(monkeypatch) -> None:
    # cuando el LLM genuinamente devuelve menos de 6 picks, la tanda se repone
    # con candidatos heurísticos (por encima del piso) para no mostrar menos de
    # 6. Esos repuestos no tienen why del LLM, así que salen refined=False.
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("floorrefill")

    def fake_refine(ratings, mood, heuristic, lang="es"):
        picks = [
            rec.model_copy(update={"match_score": 80, "refined": True})
            for rec in heuristic.recommendations[:3]
        ]
        return heuristic.model_copy(update={"recommendations": picks})

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", fake_refine)
    picks = _post_zip(headers, zip_files={"reviews.csv": _broad_tags_csv()}).json()["recommendations"]

    assert len(picks) == 6
    assert all(item["match_score"] >= 60 for item in picks)
    # 3 con voz del LLM + 3 repuestos heurísticos
    assert any(not item["refined"] for item in picks)


def test_recommend_zip_rejects_invalid_mode() -> None:
    headers = _auth_headers("badmode")
    response = _post_zip(headers, mode="bogus")

    assert response.status_code == 400


def test_recommend_zip_rejects_invalid_kind_filter() -> None:
    headers = _auth_headers("badkindfilter")
    response = _post_zip(headers, kind_filter="bogus")

    assert response.status_code == 400


def test_recommend_zip_genres_mode_requires_at_least_one_genre() -> None:
    headers = _auth_headers("nogenres")
    response = _post_zip(headers, mode="genres", genres="")

    assert response.status_code == 400


def test_invalid_genres_import_does_not_persist_ratings() -> None:
    headers = _auth_headers("genreimportpure")
    user_id = db.get_user_by_username("genreimportpure")["id"]

    response = _post_zip(headers, mode="genres", genres="")

    assert response.status_code == 400
    assert db.get_watched_items(user_id) == []


def test_unknown_genre_key_import_does_not_persist_ratings() -> None:
    # _validate_recommend_genres atrapa genres="" pero no una key desconocida:
    # a esa la corta el check de required_any_groups, que tiene que correr
    # ANTES de save_rated_items (antes había un segundo bloque igual más abajo).
    headers = _auth_headers("bogusgenrekey")
    user_id = db.get_user_by_username("bogusgenrekey")["id"]

    response = _post_zip(headers, mode="genres", genres="bogus")

    assert response.status_code == 400
    assert db.get_watched_items(user_id) == []


def test_recommend_zip_genres_mode_filters_by_selected_genres(monkeypatch) -> None:
    # mode="genres" pide su propio pool a TMDb (fetch_candidates_for_options)
    # en vez de post-filtrar fetch_candidates (bug arreglado 2026-08-02).
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_fetch_for_options(keys, kind_filter, pages=1):
        return [
            {"title": "Romance Pick", "year": 2021, "kind": "movie", "tags": ["romantic"]},
        ]

    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates_for_options", fake_fetch_for_options
    )

    headers = _auth_headers("genremode")
    response = _post_zip(headers, mode="genres", genres="romance")

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["recommendations"]}
    assert titles == {"Romance Pick"}


def test_recommend_options_endpoint_lists_groups() -> None:
    from backend.app.recommender import GENRE_OPTIONS

    response = client.get("/recommend/options")

    assert response.status_code == 200
    options = response.json()["options"]
    keys = {o["key"] for o in options}
    assert keys == set(GENRE_OPTIONS.keys())
    groups = {o["group"] for o in options}
    assert "generos" in groups and "vibras" in groups


def test_recommend_genres_mode_uses_targeted_fetch_not_profile_pool(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates_for_options",
        lambda keys, kind_filter, pages=1: calls.append("options") or [
            {"title": "Romance Pick", "year": 2021, "kind": "movie", "tags": ["romantic"]}
        ],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates",
        lambda mood, pages=2: (_ for _ in ()).throw(AssertionError("no debería llamarse en mode=genres")),
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_personalized_candidates",
        lambda profile, mood, kind_filter, start_page=1: (_ for _ in ()).throw(
            AssertionError("no debería llamarse en mode=genres")
        ),
    )

    headers = _auth_headers("targetedfetch")
    response = _post_zip(headers, mode="genres", genres="romance")

    assert response.status_code == 200
    # 1 (o 2, si el pool corto de 1 pick dispara el refetch más amplio) --
    # lo que importa es que NUNCA pasa por fetch_candidates/
    # fetch_personalized_candidates (esos mocks tiran AssertionError si se
    # llaman, y no se propagó ninguna acá).
    assert calls and all(c == "options" for c in calls)


def test_recommend_genres_mode_rejects_too_many_options() -> None:
    from backend.app.recommender import GENRE_OPTIONS

    headers = _auth_headers("toomanyoptions")
    too_many = ",".join(list(GENRE_OPTIONS)[:6])

    response = _post_zip(headers, mode="genres", genres=too_many)

    assert response.status_code == 400


def test_recommend_zip_kind_filter_only_returns_series(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_fetch_candidates(mood: str):
        return [
            {"title": "A Movie", "year": 2021, "kind": "movie", "tags": ["dark"]},
            {"title": "A Series", "year": 2021, "kind": "series", "tags": ["dark"]},
        ]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", fake_fetch_candidates)

    headers = _auth_headers("kindfilter")
    response = _post_zip(headers, kind_filter="series")

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["recommendations"]}
    assert titles == {"A Series"}


def test_recommend_zip_recent_mode_returns_picks(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_fetch_candidates(mood: str):
        return [{"title": "Action Pick", "year": 2021, "kind": "movie", "tags": ["action"]}]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", fake_fetch_candidates)

    diary_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
        "2024-01-01,Old Boring Movie,2000,https://boxd.it/aaa1,5,No,,2024-01-01\n"
        "2025-06-01,Recent Action Movie,2020,https://boxd.it/aaa2,5,No,,2025-06-01\n"
    )
    ratings_csv = (
        "Name,Rating,Review\n"
        "Old Boring Movie,5,slow and quiet\n"
        "Recent Action Movie,5,action packed\n"
    )
    headers = _auth_headers("recentmode")
    response = _post_zip(
        headers,
        mode="recent",
        zip_files={"ratings.csv": ratings_csv, "diary.csv": diary_csv},
    )

    assert response.status_code == 200
    assert response.json()["recommendations"][0]["title"] == "Action Pick"


def test_movie_details_returns_cast_and_trailer(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_credits",
        lambda tmdb_id, kind: [{"name": "Actor", "character": "Role", "profile_path": None}],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_trailer_key", lambda tmdb_id, kind: "abc123"
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_watch_providers",
        lambda tmdb_id, kind: {"link": "u", "flatrate": [{"name": "Netflix", "logo_path": None}], "rent": [], "buy": []},
    )

    headers = _auth_headers("moviedetails")
    response = client.get("/movies/42/details", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["cast"] == [{"name": "Actor", "character": "Role", "profile_path": None}]
    assert body["trailer_key"] == "abc123"
    assert body["providers"]["flatrate"][0]["name"] == "Netflix"


def test_movie_details_survives_watch_providers_failure(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_credits",
        lambda tmdb_id, kind: [{"name": "Actor", "character": "Role", "profile_path": None}],
    )
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_trailer_key", lambda tmdb_id, kind: None)

    def raise_error(tmdb_id, kind):
        raise TmdbError("boom")

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_watch_providers", raise_error)

    headers = _auth_headers("providerfail")
    response = client.get("/movies/42/details", headers=headers)

    assert response.status_code == 200
    assert response.json()["providers"] is None


def test_movie_details_requires_tmdb_configured() -> None:
    headers = _auth_headers("moviedetailsnokey")
    response = client.get("/movies/42/details", headers=headers)

    assert response.status_code == 503


def test_movie_details_requires_auth() -> None:
    response = client.get("/movies/42/details")

    assert response.status_code == 401


def test_similar_titles_returns_onboarding_title_shape(monkeypatch) -> None:
    # botón "no estoy de acuerdo con el match" (pedido de Matías, 2026-07-31)
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_similar_titles",
        lambda tmdb_id, kind: [
            {"tmdb_id": 2, "title": "Similar Movie", "year": 2010, "kind": "movie", "poster_path": None}
        ],
    )

    headers = _auth_headers("similartitles")
    response = client.get("/movies/1/similar", headers=headers)

    assert response.status_code == 200
    assert response.json()["titles"] == [
        {
            "title": "Similar Movie",
            "year": 2010,
            "kind": "movie",
            "tmdb_id": 2,
            "poster_path": None,
            "rating": None,
            "rating_source": None,
        }
    ]


def test_similar_titles_requires_tmdb_configured() -> None:
    headers = _auth_headers("similarnokey")
    response = client.get("/movies/1/similar", headers=headers)

    assert response.status_code == 503


def test_similar_titles_requires_auth() -> None:
    response = client.get("/movies/1/similar")

    assert response.status_code == 401


# ─── Buscador global (pedido de Matías, 2026-07-31) ─────────────────────────


def test_titles_search_returns_movies_and_series(monkeypatch) -> None:
    # el buscador de la navbar tiene que cubrir CUALQUIER título, no solo
    # películas como el de onboarding
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_any_titles",
        lambda q: [
            {"tmdb_id": 1, "title": "A Movie", "year": 2020, "kind": "movie", "poster_path": None},
            {"tmdb_id": 2, "title": "A Series", "year": 2019, "kind": "series", "poster_path": None},
        ],
    )
    headers = _auth_headers("titlesearch")

    response = client.get("/titles/search?q=algo", headers=headers)

    assert response.status_code == 200
    assert [t["kind"] for t in response.json()["titles"]] == ["movie", "series"]


def test_titles_search_degrades_to_empty_instead_of_failing(monkeypatch) -> None:
    # un buscador que tira 502 rompe la navbar entera en cada tecla
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def boom(q):
        raise TmdbError("boom")

    monkeypatch.setattr("backend.app.main.tmdb_client.search_any_titles", boom)
    headers = _auth_headers("titlesearchfail")

    response = client.get("/titles/search?q=algo", headers=headers)

    assert response.status_code == 200
    assert response.json()["titles"] == []


def test_titles_search_requires_auth() -> None:
    assert client.get("/titles/search?q=algo").status_code == 401


def test_title_verdict_scores_and_explains_a_searched_title(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {
            "tmdb_id": tmdb_id,
            "title": "Searched Movie",
            "year": 2020,
            "kind": "movie",
            "tags": ["dark", "psychological"],
            "poster_path": None,
            "backdrop_path": None,
            "overview": "algo",
            "vote_average": 8.0,
        },
    )
    monkeypatch.setattr("backend.app.main.tmdb_client.enrich_with_keyword_tags", lambda item, kind: None)
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [RatedItem(title="Loved", rating=4.5, tags=["dark", "psychological"])],
    )
    headers = _auth_headers("verdictok")

    response = client.get("/titles/42/verdict", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["title"] == "Searched Movie"
    assert body["match_score"] > 50  # hay evidencia real, no el piso de "sin datos"
    assert body["why"]


def test_title_verdict_says_you_already_saw_it(monkeypatch) -> None:
    # mismo trato que en /weekly: si ya la puntuaste, el veredicto lo dice
    # derecho en vez de mandarle al LLM el título como candidato y como
    # historial a la vez
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {
            "tmdb_id": tmdb_id,
            "title": "Seen Movie",
            "year": 2020,
            "kind": "movie",
            "tags": ["dark"],
            "poster_path": None,
            "backdrop_path": None,
            "overview": "",
            "vote_average": 7.0,
        },
    )
    monkeypatch.setattr("backend.app.main.tmdb_client.enrich_with_keyword_tags", lambda item, kind: None)
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [RatedItem(title="Seen Movie", rating=4.5, tags=["dark"])],
    )
    headers = _auth_headers("verdictseen")

    response = client.get("/titles/42/verdict", headers=headers)

    assert response.status_code == 200
    assert response.json()["why"] == "Ya la viste — te encantó."


def test_title_verdict_404s_for_an_unknown_tmdb_id(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_title_by_id", lambda tmdb_id, kind: None)
    headers = _auth_headers("verdict404")

    assert client.get("/titles/999999/verdict", headers=headers).status_code == 404


def test_title_verdict_rejects_an_invalid_kind(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    headers = _auth_headers("verdictbadkind")

    assert client.get("/titles/1/verdict?kind=person", headers=headers).status_code == 400


def test_title_verdict_requires_auth() -> None:
    assert client.get("/titles/1/verdict").status_code == 401


def test_feedback_rejects_invalid_status() -> None:
    headers = _auth_headers("badstatus")
    picks = _post_zip(headers).json()["recommendations"]

    response = client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": picks[0]["id"], "status": "bogus"},
    )

    assert response.status_code == 422


def test_history_requires_auth() -> None:
    response = client.get("/history")

    assert response.status_code == 401


def test_history_returns_sessions_for_authenticated_user() -> None:
    headers = _auth_headers("historyuser")
    _post_zip(headers, mood="funny")
    _post_zip(
        headers,
        mood="psychological",
        ratings_csv="Name,Rating,Review\nWhiplash,4.5,psychological and intense",
    )

    response = client.get("/history", headers=headers)

    assert response.status_code == 200
    sessions = response.json()["sessions"]
    assert len(sessions) == 2
    assert sessions[0]["mood"] == "psychological"
    assert sessions[0]["recommendations"]
    assert sessions[0]["taste_summary"]
    assert all(item["id"] is not None for item in sessions[0]["recommendations"])
    assert sessions[1]["mood"] == "funny"


def test_history_excludes_other_users_sessions() -> None:
    owner_headers = _auth_headers("historyowner")
    intruder_headers = _auth_headers("historyintruder")
    _post_zip(owner_headers, mood="funny")

    response = client.get("/history", headers=intruder_headers)

    assert response.status_code == 200
    assert response.json()["sessions"] == []


def test_watched_history_requires_auth() -> None:
    response = client.get("/history/watched")

    assert response.status_code == 401


def test_watched_history_returns_items_from_uploaded_zip() -> None:
    headers = _auth_headers("watcheduser")
    _post_zip(headers, ratings_csv="Name,Rating,Review\nWhiplash,4.5,psychological and intense")

    response = client.get("/history/watched", headers=headers)

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["title"] == "Whiplash"
    assert items[0]["rating"] == 4.5
    assert items[0]["review"] == "psychological and intense"
    assert items[0]["created_at"]
    assert items[0]["watched_date"] == ""
    assert items[0]["source"] == "import"


def test_watched_history_distinguishes_precise_sources() -> None:
    # Tanto Letterboxd como el nuevo selector de Butaca guardan estrellas
    # precisas, pero conservan su fuente para mostrarla en la bitácora.
    headers = _auth_headers("watchedsource")
    _post_zip(headers, ratings_csv="Name,Rating,Review\nWhiplash,4.5,great")
    client.post(
        "/profile/rate", headers=headers, json={"title": "Manual Movie", "rating": 3.5}
    )

    items = client.get("/history/watched", headers=headers).json()["items"]

    by_title = {item["title"]: item["source"] for item in items}
    assert by_title["Whiplash"] == "import"
    assert by_title["Manual Movie"] == "star"


def test_profile_rate_saves_review_without_overwriting_letterboxd_review() -> None:
    headers = _auth_headers("reviewrate")

    saved = client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Butaca Movie", "rating": 4.5, "review": "Me quedó dando vueltas."},
    )

    assert saved.status_code == 201
    assert saved.json()["review"] == "Me quedó dando vueltas."
    watched = client.get("/history/watched", headers=headers).json()["items"]
    assert next(item for item in watched if item["title"] == "Butaca Movie")["review"] == "Me quedó dando vueltas."

    _post_zip(headers, ratings_csv="Name,Rating,Review\nImported Movie,5,Original Letterboxd review")
    preserved = client.post(
        "/profile/rate",
        headers=headers,
        json={"title": "Imported Movie", "rating": 1, "review": "Attempted overwrite"},
    )

    assert preserved.status_code == 201
    assert preserved.json()["status"] == "preserved"
    watched = client.get("/history/watched", headers=headers).json()["items"]
    imported = next(item for item in watched if item["title"] == "Imported Movie")
    assert imported["source"] == "import"
    assert imported["review"] == "Original Letterboxd review"


def test_watched_history_returns_date_from_diary() -> None:
    headers = _auth_headers("watcheddate")
    diary_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
        "2025-06-01,Whiplash,2014,https://boxd.it/7bQA,4.5,No,,2025-05-28\n"
    )
    _post_zip(
        headers,
        zip_files={
            "ratings.csv": "Name,Rating,Review\nWhiplash,4.5,psychological and intense",
            "diary.csv": diary_csv,
        },
    )

    response = client.get("/history/watched", headers=headers)

    assert response.status_code == 200
    assert response.json()["items"][0]["watched_date"] == "2025-05-28"


def test_watched_history_excludes_other_users_items() -> None:
    owner_headers = _auth_headers("watchedowner")
    intruder_headers = _auth_headers("watchedintruder")
    _post_zip(owner_headers)

    response = client.get("/history/watched", headers=intruder_headers)

    assert response.status_code == 200
    assert response.json()["items"] == []


def test_watched_history_deduplicates_reuploaded_titles() -> None:
    headers = _auth_headers("watcheddedupe")
    _post_zip(headers, ratings_csv="Name,Rating,Review\nWhiplash,4.0,first review")
    _post_zip(headers, ratings_csv="Name,Rating,Review\n whiplash ,2.5,latest review")

    response = client.get("/history/watched", headers=headers)

    assert response.status_code == 200
    items = response.json()["items"]
    assert len(items) == 1
    assert items[0]["title"] == "whiplash"
    assert items[0]["rating"] == 2.5
    assert items[0]["review"] == "latest review"


def test_taste_profile_requires_auth() -> None:
    response = client.get("/profile/taste")

    assert response.status_code == 401


def test_taste_profile_requires_tmdb_configured() -> None:
    headers = _auth_headers("profilenotmdb")

    response = client.get("/profile/taste", headers=headers)

    assert response.status_code == 503


def test_taste_profile_returns_genre_and_decade_breakdown(monkeypatch) -> None:
    headers = _auth_headers("profileuser")
    _post_zip(headers, ratings_csv="Name,Rating,Review\nMad Max: Fury Road,5,loved it")

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.search_title",
        lambda title: {
            "tmdb_id": 76341,
            "title": title,
            "year": 2015,
            "kind": "movie",
            "genres": ["Acción"],
        },
    )
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": "George Miller", "actors": ["Tom Hardy"]},
    )

    response = client.get("/profile/taste", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["matched_count"] == 1
    assert body["total_count"] == 1
    assert body["genre_breakdown"] == [{"genre": "Acción", "weight": 5.0}]
    assert body["decade_breakdown"] == [{"decade": 2010, "count": 1}]
    assert body["top_directors"] == [{"name": "George Miller", "count": 1}]
    assert body["top_actors"] == [{"name": "Tom Hardy", "count": 1}]

    # the fallback recompute inside the endpoint should persist too, so a
    # second load hits the cache instead of recomputing again
    stored = db.get_taste_profile(db.get_user_by_username("profileuser")["id"])
    assert stored is not None
    assert stored["genre_breakdown"] == [{"genre": "Acción", "weight": 5.0}]


def test_recommend_zip_persists_taste_profile_for_reuse(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.search_title",
        lambda title: {
            "tmdb_id": 76341,
            "title": title,
            "year": 2015,
            "kind": "movie",
            "genres": ["Acción"],
            "tags": [],
        },
    )
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": "George Miller", "actors": ["Tom Hardy"]},
    )
    seen_kind_filters: list[str] = []

    def fake_personalized(profile, mood, kind_filter, start_page=1):
        seen_kind_filters.append(kind_filter)
        return [{"title": "Dark Pick", "year": 2020, "kind": "movie", "tags": ["dark"]}]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_personalized_candidates", fake_personalized)

    headers = _auth_headers("persistprofile")
    response = _post_zip(
        headers, ratings_csv="Name,Rating,Review\nMad Max: Fury Road,5,loved it", kind_filter="series"
    )

    assert response.status_code == 200
    assert seen_kind_filters == ["series"]  # forwarded through, not hardcoded to "both"
    stored = db.get_taste_profile(db.get_user_by_username("persistprofile")["id"])
    assert stored is not None
    assert stored["genre_breakdown"] == [{"genre": "Acción", "weight": 5.0}]


def test_recommend_zip_enforces_daily_rate_limit(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_RECOMMEND_DAILY_LIMIT", "2")
    headers = _auth_headers("ratelimited")

    assert _post_zip(headers).status_code == 200
    assert _post_zip(headers).status_code == 200
    assert _post_zip(headers).status_code == 429


def test_recommend_rate_limit_is_per_user(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_RECOMMEND_DAILY_LIMIT", "1")
    headers_a = _auth_headers("rluser_a")
    headers_b = _auth_headers("rluser_b")

    assert _post_zip(headers_a).status_code == 200
    assert _post_zip(headers_a).status_code == 429
    # a different user has their own daily counter
    assert _post_zip(headers_b).status_code == 200


def test_admin_stats_404_when_not_configured() -> None:
    assert client.get("/admin/stats").status_code == 404


def test_admin_stats_403_with_wrong_token(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")

    assert client.get("/admin/stats", headers={"X-Admin-Token": "wrong"}).status_code == 403


def test_admin_stats_returns_counts(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")
    headers = _auth_headers("statsuser")
    picks = _post_zip(headers).json()["recommendations"]
    client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": picks[0]["id"], "status": "interested"},
    )

    response = client.get("/admin/stats", headers={"X-Admin-Token": "secret"})

    assert response.status_code == 200
    body = response.json()
    assert body["users"] >= 1
    assert body["sessions"]["total"] >= 1
    assert body["picks_served"] >= 1
    assert body["feedback"]["interested"] >= 1
    assert body["feedback"]["total"] >= 1
    assert "interested" in body["feedback_rate_pct"]


def test_recommend_excludes_not_interested_titles_even_on_pool_exhaustion(monkeypatch) -> None:
    # the whole tiny pool gets recommended on the first call, so the second
    # call's "already recommended" exclusion empties it and triggers the
    # retry — the not_interested title must still stay out even then.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_fetch_candidates(mood: str):
        return [
            {"title": "Rejected Pick", "year": 2021, "kind": "movie", "tags": ["dark"]},
            {"title": "Kept Pick", "year": 2021, "kind": "movie", "tags": ["dark"]},
        ]

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", fake_fetch_candidates)

    headers = _auth_headers("feedbackexclude")
    picks = _post_zip(headers).json()["recommendations"]
    rejected = next(item for item in picks if item["title"] == "Rejected Pick")
    client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": rejected["id"], "status": "not_interested"},
    )

    second_titles = {item["title"] for item in _post_zip(headers).json()["recommendations"]}
    assert "Rejected Pick" not in second_titles
    assert "Kept Pick" in second_titles


def test_recommend_fills_partial_pool_after_recent_exclusions(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    candidates = [
        {"title": f"Pool Pick {index}", "year": 2000 + index, "kind": "movie", "tags": ["dark"]}
        for index in range(10)
    ]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates", lambda mood: candidates
    )

    headers = _auth_headers("partialpool")
    first = _post_zip(headers, refine="0").json()["recommendations"]
    second = _post_zip(headers, refine="0").json()["recommendations"]

    assert len(first) == 6
    assert len(second) == 6


def test_recommend_zip_refine_false_skips_llm(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")

    def boom(ratings, mood, heuristic, lang="es"):
        raise AssertionError("LLM must not run when refine=0")

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", boom)

    headers = _auth_headers("norefine")
    response = _post_zip(headers, refine="0")

    assert response.status_code == 200
    body = response.json()
    assert body["refined"] is False
    assert body["session_id"] is not None


def test_refine_session_applies_llm_and_persists(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("refinesession")
    fast = _post_zip(headers, refine="0").json()
    session_id = fast["session_id"]
    rec_id = fast["recommendations"][0]["id"]

    # predict_fit (set fijo), NO refine_recommendations (elige del pool): los
    # picks de la sesión ya se le mostraron al usuario, así que TODOS tienen
    # que recibir why del agente. Antes se usaba refine_recommendations, que
    # devuelve solo los que el LLM eligió — los demás se quedaban con el why
    # heurístico persistido para siempre (bug reportado por Matías en
    # "Current picks" de la home, 2026-07-31).
    def fake_predict(user_id, ratings, heuristic, lang="es", for_you=False):
        assert for_you  # es una recomendación: se explica, no se juzga
        picks = [
            # refined=True por pick es parte del contrato de predict_fit
            # (_apply_verdict_result lo pone en cada pick que el LLM cubrió)
            rec.model_copy(update={"why": f"razón del agente {i}", "match_score": 99, "refined": True})
            for i, rec in enumerate(heuristic.recommendations)
        ]
        return heuristic.model_copy(update={"recommendations": picks})

    monkeypatch.setattr("backend.app.main.llm_client.predict_fit", fake_predict)

    response = client.post(f"/recommend/sessions/{session_id}/refine", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["refined"] is True
    assert body["recommendations"][0]["why"] == "razón del agente 0"
    assert body["recommendations"][0]["match_score"] == fast["recommendations"][0]["match_score"]
    # ningún pick se pierde por el camino
    assert len(body["recommendations"]) == len(fast["recommendations"])

    # persisted: history refleja los why reescritos, y NINGUNO quedó heurístico
    sessions = client.get("/history", headers=headers).json()["sessions"]
    session = next(item for item in sessions if item["id"] == session_id)
    updated = next(item for item in session["recommendations"] if item["id"] == rec_id)
    assert updated["why"] == "razón del agente 0"
    assert all(
        item["why"].startswith("razón del agente") for item in session["recommendations"]
    )
    # y el flag persiste con el why: antes /history no lo devolvía y la
    # bitácora marcaba HEURÍSTICO hasta los picks que el LLM sí explicó
    assert all(item["refined"] is True for item in session["recommendations"])


def test_refine_fills_the_director_and_survives_a_tmdb_failure(monkeypatch) -> None:
    def credits(tmdb_id, kind="movie"):
        if tmdb_id == 2:
            raise TmdbError("caído")
        return {"director": "Denis Villeneuve", "actors": []}

    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_taste_credits", credits)
    recs = [
        Recommendation(
            title=str(i), year=2014, kind=kind, why="", match_score=80, tags=[], tmdb_id=i
        )
        for i, kind in ((1, "movie"), (2, "movie"), (3, "series"), (None, "movie"))
    ]

    main_module._fill_directors(recs)

    assert [r.director for r in recs] == ["Denis Villeneuve", None, None, None]


def test_history_marks_heuristic_picks_as_not_refined(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("heuristichistory")
    fast = _post_zip(headers, refine="0").json()
    session_id = fast["session_id"]

    # el LLM cubre solo el primero; el resto queda con el why del motor
    def fake_predict(user_id, ratings, heuristic, lang="es", for_you=False):
        assert for_you  # es una recomendación: se explica, no se juzga
        first, *rest = heuristic.recommendations
        picks = [first.model_copy(update={"why": "razón del agente", "refined": True})] + rest
        return heuristic.model_copy(update={"recommendations": picks})

    monkeypatch.setattr("backend.app.main.llm_client.predict_fit", fake_predict)
    client.post(f"/recommend/sessions/{session_id}/refine", headers=headers)

    sessions = client.get("/history", headers=headers).json()["sessions"]
    session = next(item for item in sessions if item["id"] == session_id)
    flags = [item["refined"] for item in session["recommendations"]]
    assert flags[0] is True
    assert all(flag is False for flag in flags[1:])


def test_refine_session_404_for_other_user() -> None:
    owner = _auth_headers("refineowner")
    intruder = _auth_headers("refineintruder")
    fast = _post_zip(owner, refine="0").json()

    response = client.post(f"/recommend/sessions/{fast['session_id']}/refine", headers=intruder)

    assert response.status_code == 404


def test_refine_session_returns_heuristic_when_llm_fails(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("refinefail")
    fast = _post_zip(headers, refine="0").json()

    def raise_llm(ratings, mood, heuristic):
        raise LlmError("boom")

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", raise_llm)

    response = client.post(f"/recommend/sessions/{fast['session_id']}/refine", headers=headers)

    assert response.status_code == 200
    assert response.json()["refined"] is False


def test_recommend_watchlist_mode_400_when_empty() -> None:
    headers = _auth_headers("emptywatchlist")

    response = _post_zip(headers, mode="watchlist")

    assert response.status_code == 400


def test_recommend_watchlist_mode_recommends_from_persisted_watchlist(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_search(title):
        return {
            "tmdb_id": 1,
            "title": title,
            "year": 2021,
            "kind": "movie",
            "genres": [],
            "tags": ["dark"],
            "poster_path": None,
            "backdrop_path": None,
            "overview": "",
            "vote_average": 7.0,
        }

    # search_title is one shared function object — this single patch covers
    # both the watchlist match and the taste-profile build path
    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", fake_search)
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": None, "actors": []},
    )

    headers = _auth_headers("watchlistmode")
    watchlist_csv = (
        "Date,Name,Year,Letterboxd URI\n"
        "2024-01-01,Dune,2021,https://boxd.it/aaa\n"
        "2024-01-02,Sicario,2015,https://boxd.it/bbb\n"
    )
    _post_zip(headers, zip_files={"ratings.csv": VALID_RATINGS_CSV, "watchlist.csv": watchlist_csv})

    # second import carries no watchlist.csv — mode must use the persisted one
    response = _post_zip(headers, mode="watchlist")

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["recommendations"]}
    assert titles and titles <= {"Dune", "Sicario"}


def test_taste_profile_endpoint_reuses_persisted_profile_without_recomputing(monkeypatch) -> None:
    headers = _auth_headers("cachedprofile")
    user_id = db.get_user_by_username("cachedprofile")["id"]
    db.save_taste_profile(
        user_id,
        {
            "matched_count": 3,
            "total_count": 3,
            "genre_breakdown": [{"genre": "Drama", "weight": 12.0}],
            "decade_breakdown": [{"decade": 2000, "count": 3}],
            "top_directors": [{"name": "Someone", "count": 2}],
            "top_actors": [{"name": "Someone Else", "count": 2}],
        },
    )

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def _boom(title: str) -> dict:
        raise AssertionError("should not recompute when a profile is already persisted")

    monkeypatch.setattr("backend.app.taste_profile.tmdb_client.search_title", _boom)

    response = client.get("/profile/taste", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["genre_breakdown"] == [{"genre": "Drama", "weight": 12.0}]
    assert body["matched_count"] == 3


# ─── Onboarding without Letterboxd ──────────────────────────────────────────

_MANUAL_RATINGS = [
    {"title": t, "rating": 4.5}
    for t in [
        "The Godfather", "Jaws", "Alien", "The Shining", "Blade Runner",
        "Die Hard", "Pulp Fiction", "The Matrix", "Inception", "Parasite",
    ]
]


def _mock_strong_profile_match(monkeypatch) -> None:
    # el modo manual no tiene reseñas (solo título + estrellas), así que en
    # el catálogo mock nunca hay señal de tags — en producción el match real
    # sale del perfil de TMDb (director/actor/década), no del texto. Estos
    # mocks simulan esa señal para que /recommend/manual tenga al menos un
    # candidato que cruce el piso de match, igual que haría TMDb real.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.search_title",
        lambda title: {
            "tmdb_id": 1, "title": title, "year": 2015, "kind": "movie", "genres": ["Acción"], "tags": [],
        },
    )
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": "Fave Director", "actors": []},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_personalized_candidates",
        lambda profile, mood, kind_filter, start_page=1: [
            {
                "title": "Directed By Fave",
                "year": 2020,
                "kind": "movie",
                "tags": [],
                "director": "Fave Director",
                "actors": [],
            }
        ],
    )


def test_onboarding_titles_returns_seeds_without_tmdb_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    headers = _auth_headers("onbnokey")

    response = client.get("/onboarding/titles", headers=headers)

    assert response.status_code == 200
    titles = response.json()["titles"]
    assert len(titles) == len(onboarding_titles.ONBOARDING_TITLES)
    # no TMDb key: degrade to title/year only, no posters
    assert all(item["poster_path"] is None for item in titles)
    assert titles[0]["title"] == onboarding_titles.ONBOARDING_TITLES[0]["title"]


def test_onboarding_titles_resolves_posters_with_tmdb(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    seen_years: list[int] = []

    def fake_search(title: str, year: int | None = None) -> dict:
        seen_years.append(year)
        return {"tmdb_id": 42, "poster_path": "https://img/p.jpg"}

    monkeypatch.setattr("backend.app.main.tmdb_client.search_title", fake_search)
    headers = _auth_headers("onbposter")

    response = client.get("/onboarding/titles", headers=headers)

    assert response.status_code == 200
    titles = response.json()["titles"]
    assert all(item["poster_path"] == "https://img/p.jpg" for item in titles)
    assert all(item["tmdb_id"] == 42 for item in titles)
    # cada seed tiene que buscarse con su año curado (regresión Toy Story 5)
    assert sorted(seen_years) == sorted(s["year"] for s in onboarding_titles.ONBOARDING_TITLES)


def test_onboarding_titles_requires_auth() -> None:
    assert client.get("/onboarding/titles").status_code == 401


def test_onboarding_titles_merges_previously_rated_titles(monkeypatch) -> None:
    # feedback: el banner "Usar mi perfil" era todo o nada (no dejaba sumar
    # títulos ni cambiar ratings); ahora la grilla de onboarding precarga lo
    # que el usuario ya puntuó antes, de cualquier fuente, y sigue editable.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title, year=None: {
            "tmdb_id": 999,
            "year": 2015,
            "kind": "movie",
            "poster_path": "https://img/extra.jpg",
            "tags": [],
        },
    )
    headers = _auth_headers("onbmerge")
    client.post(
        "/recommend/manual",
        headers=headers,
        json={"ratings": _MANUAL_RATINGS + [{"title": "Nunca Sabrás Que Vi Esto", "rating": 4.0}]},
    )

    response = client.get("/onboarding/titles", headers=headers)

    assert response.status_code == 200
    titles = {item["title"]: item for item in response.json()["titles"]}

    # seed que el usuario también puntuó: aparece con su rating
    assert titles["The Godfather"]["rating"] == 4.5
    assert titles["The Godfather"]["rating_source"] == "star"
    # título puntuado que NO está en la lista semilla: también aparece,
    # resuelto contra TMDb best-effort (sin año curado)
    extra = titles["Nunca Sabrás Que Vi Esto"]
    assert extra["rating"] == 4.0
    assert extra["rating_source"] == "star"
    assert extra["tmdb_id"] == 999
    assert extra["poster_path"] == "https://img/extra.jpg"
    # seed que el usuario NO puntuó: sin rating
    unrated_seed_titles = {s["title"] for s in onboarding_titles.ONBOARDING_TITLES} - {
        r["title"] for r in _MANUAL_RATINGS
    }
    assert titles[next(iter(unrated_seed_titles))]["rating"] is None


def test_swipe_batch_requires_auth() -> None:
    assert client.get("/titles/swipe-batch").status_code == 401


def test_swipe_batch_returns_empty_without_tmdb_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    headers = _auth_headers("swipenokey")

    response = client.get("/titles/swipe-batch", headers=headers)

    assert response.status_code == 200
    assert response.json()["titles"] == []


def _fake_popular(movies_by_page: dict, series_by_page: dict):
    def fake(kind: str, page: int) -> list[dict]:
        source = movies_by_page if kind == "movie" else series_by_page
        return source.get(page, [])

    return fake


def test_swipe_batch_resolves_popular_titles(monkeypatch) -> None:
    # rediseño 2026-08-03 (pedido de Matías): la fuente pasó de la muestra
    # clusterizada de vibras a populares reales de TMDb.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(
            movies_by_page={1: [{"tmdb_id": 1, "title": "Popular Movie", "year": 2024, "kind": "movie", "poster_path": None}]},
            series_by_page={1: [{"tmdb_id": 2, "title": "Popular Series", "year": 2024, "kind": "series", "poster_path": None}]},
        ),
    )
    headers = _auth_headers("swipepopular")

    response = client.get("/titles/swipe-batch?kind=both", headers=headers)

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["titles"]}
    assert titles == {"Popular Movie", "Popular Series"}


def test_swipe_batch_defaults_to_movies_only(monkeypatch) -> None:
    # bug real (2026-08-03): sin filtro, la tanda quedaba dominada por
    # series (populares de TMDb no se solapan con Letterboxd, movie-only).
    # Matías pidió que por default solo salgan películas.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(
            movies_by_page={1: [{"tmdb_id": 1, "title": "Popular Movie", "year": 2024, "kind": "movie", "poster_path": None}]},
            series_by_page={1: [{"tmdb_id": 2, "title": "Popular Series", "year": 2024, "kind": "series", "poster_path": None}]},
        ),
    )
    headers = _auth_headers("swipedefaultkind")

    response = client.get("/titles/swipe-batch", headers=headers)

    titles = {item["title"] for item in response.json()["titles"]}
    assert titles == {"Popular Movie"}


def test_swipe_batch_kind_series_excludes_movies(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(
            movies_by_page={1: [{"tmdb_id": 1, "title": "Popular Movie", "year": 2024, "kind": "movie", "poster_path": None}]},
            series_by_page={1: [{"tmdb_id": 2, "title": "Popular Series", "year": 2024, "kind": "series", "poster_path": None}]},
        ),
    )
    headers = _auth_headers("swipekindseries")

    response = client.get("/titles/swipe-batch?kind=series", headers=headers)

    titles = {item["title"] for item in response.json()["titles"]}
    assert titles == {"Popular Series"}


def test_swipe_batch_excludes_already_rated_titles(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(
            movies_by_page={
                1: [
                    {"tmdb_id": 1, "title": "Popular Movie", "year": 2024, "kind": "movie", "poster_path": None},
                    {"tmdb_id": 2, "title": "Other Movie", "year": 2024, "kind": "movie", "poster_path": None},
                ]
            },
            series_by_page={},
        ),
    )
    headers = _auth_headers("swipeexclude")
    client.post(
        "/recommend/manual",
        headers=headers,
        json={"ratings": _MANUAL_RATINGS + [{"title": "Popular Movie", "rating": 4.0}]},
    )

    response = client.get("/titles/swipe-batch", headers=headers)

    titles = {item["title"] for item in response.json()["titles"]}
    assert "Popular Movie" not in titles
    assert "Other Movie" in titles


def test_swipe_batch_never_repeats_a_title_across_calls(monkeypatch) -> None:
    # pedido textual de Matías (2026-08-03): "la lista tiene que ir rotando
    # a medida que el usuario va votando... así la próxima vez que aprieta
    # 'puntuar más' le aparecen siempre nuevas opciones" -- ofrecida una vez
    # (puntuada o no), un título no puede volver a aparecer.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    # SWIPE_BATCH_SIZE (20) títulos en la página 1 -- la primera tanda se
    # llena entera ahí y nunca toca la página 2.
    page_one = [
        {"tmdb_id": n, "title": f"Page One Movie {n}", "year": 2024, "kind": "movie", "poster_path": None}
        for n in range(1, 21)
    ]
    page_two = [{"tmdb_id": 99, "title": "Page Two Movie", "year": 2024, "kind": "movie", "poster_path": None}]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(movies_by_page={1: page_one, 2: page_two}, series_by_page={}),
    )
    headers = _auth_headers("swiperotate")

    first = client.get("/titles/swipe-batch", headers=headers).json()["titles"]
    second = client.get("/titles/swipe-batch", headers=headers).json()["titles"]

    first_titles = {item["title"] for item in first}
    second_titles = {item["title"] for item in second}
    assert first_titles == {item["title"] for item in page_one}
    # la segunda tanda ya no tiene nada de la página 1 para ofrecer (todo
    # quedó registrado como "ya ofrecido") y pasa a la página 2
    assert first_titles.isdisjoint(second_titles)
    assert second_titles == {"Page Two Movie"}


def test_swipe_batch_resumes_past_the_old_page_ceiling(monkeypatch) -> None:
    # bug real (2026-08-03), reportado por Matías con captura ("esto no
    # puede pasar"): _swipe_popular_pool arrancaba SIEMPRE en la página 1 y
    # nunca pasaba de SWIPE_POPULAR_MAX_PAGES -- un usuario con historial
    # grande que ya vio todo lo de esas páginas quedaba en un muro
    # permanente. El cursor por kind debe permitir retomar más allá de esa
    # página en la llamada siguiente, no rescanear desde cero.
    from backend.app import main as main_module

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    max_pages = main_module.SWIPE_POPULAR_MAX_PAGES
    fresh_page = max_pages + 1
    movies_by_page = {
        page: [{"tmdb_id": page, "title": f"Watched Movie {page}", "year": 2020, "kind": "movie", "poster_path": None}]
        for page in range(1, max_pages + 1)
    }
    movies_by_page[fresh_page] = [
        {"tmdb_id": fresh_page, "title": "Fresh Movie", "year": 2024, "kind": "movie", "poster_path": None}
    ]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_popular_titles",
        _fake_popular(movies_by_page=movies_by_page, series_by_page={}),
    )
    headers = _auth_headers("swipecursor")
    client.post(
        "/recommend/manual",
        headers=headers,
        json={
            "ratings": _MANUAL_RATINGS
            + [{"title": f"Watched Movie {p}", "rating": 4.0} for p in range(1, max_pages + 1)]
        },
    )

    first = client.get("/titles/swipe-batch", headers=headers).json()["titles"]
    assert first == []

    second = client.get("/titles/swipe-batch", headers=headers).json()["titles"]
    assert {t["title"] for t in second} == {"Fresh Movie"}


def test_pairwise_match_requires_auth() -> None:
    assert client.get("/games/pairwise").status_code == 401


def test_pairwise_match_pairs_two_liked_titles_even_with_different_ratings(monkeypatch) -> None:
    # rediseño 2026-08-29 (pedido de Matías): el juego ya NO exige el mismo
    # rating -- el rating no es la preferencia actual. Empareja dos que te
    # gustaron (>= PAIRWISE_MIN_RATING) del mismo kind aunque tengan distinto
    # puntaje; lo que puntuaste bajo no entra (no tiene sentido comparar dos que
    # te dieron igual de mal). Antes solo empataba rating exacto y se agotaba.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title, year=None: {"tmdb_id": 1, "title": title, "year": 2010, "kind": "movie", "poster_path": None},
    )
    headers = _auth_headers("pairwisematch")
    user_id = db.get_user_by_username("pairwisematch")["id"]
    db.save_rated_items(
        user_id,
        [
            ("Liked High", 5.0, "", "", "import", None),
            ("Liked Mid", 4.0, "", "", "import", None),
            ("Disliked Low", 2.0, "", "", "import", None),
        ],
    )

    response = client.get("/games/pairwise", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["left"] is not None and body["right"] is not None
    titles = {body["left"]["title"], body["right"]["title"]}
    # distinto rating (5.0 vs 4.0) pero los dos te gustaron -> se enfrentan;
    # el de 2.0 nunca entra
    assert titles == {"Liked High", "Liked Mid"}


def test_pairwise_match_degrades_to_empty_pair_without_two_liked_titles(monkeypatch) -> None:
    # un solo título por encima del umbral de "me gustó" (>= PAIRWISE_MIN_RATING)
    # -> no hay par, el frontend lo trata como pool agotado
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    headers = _auth_headers("pairwisenotie")
    user_id = db.get_user_by_username("pairwisenotie")["id"]
    db.save_rated_items(
        user_id, [("Solo A", 4.5, "", "", "import", None), ("Meh B", 2.5, "", "", "import", None)]
    )

    response = client.get("/games/pairwise", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["left"] is None
    assert body["right"] is None


def test_pairwise_choose_records_preference_without_touching_ratings() -> None:
    headers = _auth_headers("pairwisechoose")
    user_id = db.get_user_by_username("pairwisechoose")["id"]
    db.save_rated_items(
        user_id, [("Winner Movie", 4.5, "", "", "import", None), ("Loser Movie", 4.5, "", "", "import", None)]
    )

    response = client.post(
        "/games/pairwise/choose",
        headers=headers,
        json={"winner_title": "Winner Movie", "loser_title": "Loser Movie"},
    )

    assert response.status_code == 201
    assert response.json() == {"status": "recorded"}
    # ninguno de los dos ratings originales se tocó -- el juego no inventa
    # ni pisa un puntaje, solo guarda la preferencia relativa
    watched = client.get("/history/watched", headers=headers).json()["items"]
    ratings_by_title = {item["title"]: item["rating"] for item in watched}
    assert ratings_by_title == {"Winner Movie": 4.5, "Loser Movie": 4.5}
    assert db.get_pairwise_win_counts(user_id) == {"winner movie": 1}


def test_pairwise_match_never_pairs_a_series_with_a_movie(monkeypatch) -> None:
    # bug real (2026-08): sin agrupar por kind, una peli y una serie con el
    # mismo rating se enfrentaban ("Breaking Bad" vs "Rocky"). Con un solo
    # título por kind no hay empate válido -> par vacío, nunca cruzado.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind="movie": {
            "tmdb_id": tmdb_id, "title": f"T{tmdb_id}", "year": 2010, "kind": kind, "poster_path": None
        },
    )
    headers = _auth_headers("pairwisekind")
    user_id = db.get_user_by_username("pairwisekind")["id"]
    db.save_rated_items(
        user_id,
        [
            ("A Movie", 4.5, "", "", "star", 10, "movie"),
            ("A Series", 4.5, "", "", "star", 20, "series"),
        ],
    )

    response = client.get("/games/pairwise", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["left"] is None and body["right"] is None


def test_pairwise_match_pairs_two_series_and_resolves_against_tv_endpoint(monkeypatch) -> None:
    # (a) dos series con el mismo rating se emparejan entre sí (y no con la
    # peli del mismo rating); (b) cada una se resuelve contra el endpoint de
    # TV, no el de movie -- los ids de movie/TV en TMDb son espacios separados.
    captured_kinds: list[str] = []

    def fake_by_id(tmdb_id, kind="movie"):
        captured_kinds.append(kind)
        return {"tmdb_id": tmdb_id, "title": f"S{tmdb_id}", "year": 2015, "kind": kind, "poster_path": None}

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_title_by_id", fake_by_id)
    headers = _auth_headers("pairwiseseries")
    user_id = db.get_user_by_username("pairwiseseries")["id"]
    db.save_rated_items(
        user_id,
        [
            ("Series One", 4.5, "", "", "star", 30, "series"),
            ("Series Two", 4.5, "", "", "star", 31, "series"),
            ("Some Movie", 4.5, "", "", "star", 32, "movie"),
        ],
    )

    response = client.get("/games/pairwise", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["left"] is not None and body["right"] is not None
    assert {body["left"]["title"], body["right"]["title"]} == {"Series One", "Series Two"}
    assert body["left"]["kind"] == "series" and body["right"]["kind"] == "series"
    # ninguna serie se resolvió contra /movie/<id>
    assert captured_kinds and all(k == "series" for k in captured_kinds)


def test_trivia_question_requires_auth() -> None:
    assert client.get("/games/trivia").status_code == 401


def test_trivia_question_builds_a_year_question_from_a_watched_title(monkeypatch) -> None:
    # rediseño 2026-08-03 (pedido de Matías): el título preguntado (subject)
    # tiene que ser algo que el usuario YA vio, no cualquier película -- los
    # distractores sí pueden ser de cualquiera.
    from backend.app import main as main_module

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(main_module, "TRIVIA_BUILDERS", (main_module._year_trivia_question,))
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title, year=None: {"tmdb_id": 1, "title": title, "year": 1999, "kind": "movie", "poster_path": None},
    )
    monkeypatch.setattr(
        # 6 = TRIVIA_OPTION_COUNT + 2, para no disparar el relleno de
        # onboarding_titles.py (que con este mock resolvería todo a
        # tmdb_id=1/año 1999 y ahogaría los distractores controlados)
        "backend.app.main.db.get_random_cluster_keys",
        lambda limit: [(n, "movie") for n in range(2, 8)],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind="movie": {
            "tmdb_id": tmdb_id, "title": f"Other {tmdb_id}", "year": 1990 + tmdb_id, "kind": "movie",
            "poster_path": None,
        },
    )
    headers = _auth_headers("triviayear")
    user_id = db.get_user_by_username("triviayear")["id"]
    db.save_rated_items(user_id, [("My Movie", 4.5, "", "", "import", None)])

    response = client.get("/games/trivia", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body is not None
    assert body["title"] == "My Movie"  # el título vino de lo que el usuario vio, no de "Other N"
    assert body["correct_answer"] == "1999"
    assert body["correct_answer"] in body["options"]
    assert len(set(body["options"])) == 4
    assert "año" in body["question"]


def test_trivia_question_builds_a_director_question(monkeypatch) -> None:
    from backend.app import main as main_module

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(main_module, "TRIVIA_BUILDERS", (main_module._director_trivia_question,))
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title, year=None: {"tmdb_id": 1, "title": title, "year": 1999, "kind": "movie", "poster_path": None},
    )
    monkeypatch.setattr(
        "backend.app.main.db.get_random_cluster_keys",
        lambda limit: [(n, "movie") for n in range(2, 8)],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind="movie": {
            "tmdb_id": tmdb_id, "title": f"Other {tmdb_id}", "year": 2000, "kind": "movie", "poster_path": None,
        },
    )
    directors = {
        1: "Director A", 2: "Director B", 3: "Director C", 4: "Director D",
        5: "Director E", 6: "Director F", 7: "Director G",
    }
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind="movie": {"director": directors[tmdb_id], "actors": []},
    )
    headers = _auth_headers("triviadirector")
    user_id = db.get_user_by_username("triviadirector")["id"]
    db.save_rated_items(user_id, [("My Movie", 4.5, "", "", "import", None)])

    response = client.get("/games/trivia", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body is not None
    assert body["title"] == "My Movie"
    assert body["correct_answer"] == "Director A"
    assert body["correct_answer"] in body["options"]
    assert len(set(body["options"])) == 4
    assert "dirigió" in body["question"]


def test_trivia_question_builds_an_actor_question(monkeypatch) -> None:
    from backend.app import main as main_module

    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(main_module, "TRIVIA_BUILDERS", (main_module._actor_trivia_question,))
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title, year=None: {"tmdb_id": 1, "title": title, "year": 1999, "kind": "movie", "poster_path": None},
    )
    monkeypatch.setattr(
        "backend.app.main.db.get_random_cluster_keys",
        lambda limit: [(n, "movie") for n in range(2, 8)],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind="movie": {
            "tmdb_id": tmdb_id, "title": f"Other {tmdb_id}", "year": 2000, "kind": "movie", "poster_path": None,
        },
    )
    credits_by_id = {
        1: {"director": "X", "actors": ["Lead Actor", "Second Actor"]},
        2: {"director": "X", "actors": ["Distractor A"]},
        3: {"director": "X", "actors": ["Distractor B"]},
        4: {"director": "X", "actors": ["Distractor C"]},
        5: {"director": "X", "actors": ["Distractor D"]},
        6: {"director": "X", "actors": ["Distractor E"]},
        7: {"director": "X", "actors": ["Distractor F"]},
    }
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind="movie": credits_by_id[tmdb_id],
    )
    headers = _auth_headers("triviaactor")
    user_id = db.get_user_by_username("triviaactor")["id"]
    db.save_rated_items(user_id, [("My Movie", 4.5, "", "", "import", None)])

    response = client.get("/games/trivia", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body is not None
    assert body["correct_answer"] == "Lead Actor"
    assert body["correct_answer"] in body["options"]
    # "Second Actor" (también del reparto real) nunca puede colarse como
    # distractor -- sería, sin querer, otra respuesta válida.
    assert "Second Actor" not in body["options"]
    assert "actuó" in body["question"]


def test_trivia_question_returns_none_without_any_watched_titles() -> None:
    headers = _auth_headers("trivianowatched")

    response = client.get("/games/trivia", headers=headers)

    assert response.status_code == 200
    assert response.json() is None


def test_onboarding_search_returns_matches(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_titles",
        lambda q, limit=8: [
            {"tmdb_id": 1, "title": "Amelie", "year": 2001, "kind": "movie", "poster_path": "p.jpg"}
        ],
    )
    headers = _auth_headers("onbsearch")

    response = client.get("/onboarding/search", params={"q": "amelie"}, headers=headers)

    assert response.status_code == 200
    titles = response.json()["titles"]
    assert len(titles) == 1
    assert titles[0]["title"] == "Amelie"


def test_onboarding_search_returns_empty_for_short_query() -> None:
    headers = _auth_headers("onbsearchshort")

    response = client.get("/onboarding/search", params={"q": "a"}, headers=headers)

    assert response.status_code == 200
    assert response.json()["titles"] == []


def test_onboarding_search_returns_empty_without_tmdb_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)
    headers = _auth_headers("onbsearchnokey")

    response = client.get("/onboarding/search", params={"q": "godfather"}, headers=headers)

    assert response.status_code == 200
    assert response.json()["titles"] == []


def test_recommend_manual_returns_picks_for_enough_ratings(monkeypatch) -> None:
    _mock_strong_profile_match(monkeypatch)
    headers = _auth_headers("manualok")

    response = client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    assert response.status_code == 200
    recommendations = response.json()["recommendations"]
    assert recommendations
    assert all(item["id"] is not None for item in recommendations)


def test_recommend_manual_rejects_too_few_ratings() -> None:
    headers = _auth_headers("manualfew")

    response = client.post(
        "/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS[:9]}
    )

    assert response.status_code == 400


def test_recommend_manual_rejects_invalid_mode() -> None:
    headers = _auth_headers("manualbadmode")

    response = client.post(
        "/recommend/manual",
        headers=headers,
        json={"ratings": _MANUAL_RATINGS, "mode": "not-a-mode"},
    )

    assert response.status_code == 400


def test_recommend_manual_excludes_rated_titles_from_picks() -> None:
    headers = _auth_headers("manualexcl")

    response = client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    assert response.status_code == 200
    rated = {item["title"] for item in _MANUAL_RATINGS}
    returned = {item["title"] for item in response.json()["recommendations"]}
    assert not (rated & returned)


def test_recommend_manual_excludes_titles_rated_in_a_different_session() -> None:
    # bug reportado por Matias (2026-07-30): puntuar "Before Sunrise" en una
    # sesion (ej. "Sin cuenta") y despues generar recomendaciones desde OTRA
    # sesion/fuente (ej. Letterboxd, acá simulado con un 2do /recommend/manual
    # con ratings distintos) la recomendaba de vuelta -- la exclusion de
    # "ya vistas" solo miraba lo puntuado EN ESE request puntual, nunca el
    # historial completo persistido (db.get_watched_items).
    headers = _auth_headers("manualcross")

    first_session = [{"title": "Before Sunrise", "rating": 4.5}] + [
        {"title": t, "rating": 4.5}
        for t in [
            "The Godfather", "Jaws", "Alien", "The Shining", "Blade Runner",
            "Die Hard", "Pulp Fiction", "The Matrix", "Inception",
        ]
    ]
    first = client.post("/recommend/manual", headers=headers, json={"ratings": first_session})
    assert first.status_code == 200

    second_session = [
        {"title": t, "rating": 4.5}
        for t in [
            "Parasite", "Whiplash", "Get Out", "La La Land", "Joker",
            "Oppenheimer", "Interstellar", "Django Unchained", "Titanic", "Gladiator",
        ]
    ]
    second = client.post("/recommend/manual", headers=headers, json={"ratings": second_session})

    assert second.status_code == 200
    titles = {item["title"] for item in second.json()["recommendations"]}
    assert "Before Sunrise" not in titles


def test_recommend_manual_persists_source_as_star() -> None:
    headers = _auth_headers("manualsource")
    client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    user_id = db.get_user_by_username("manualsource")["id"]
    watched = db.get_watched_items(user_id)

    assert watched
    assert all(item["source"] == "star" for item in watched)


def test_recommend_profile_reuses_saved_ratings_without_duplicating(monkeypatch) -> None:
    _mock_strong_profile_match(monkeypatch)
    headers = _auth_headers("profileshortcut")
    client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})
    user_id = db.get_user_by_username("profileshortcut")["id"]
    watched_before = len(db.get_watched_items(user_id))

    response = client.post("/recommend/profile", headers=headers, json={})

    assert response.status_code == 200
    assert response.json()["recommendations"]
    # persist=False: regenerating from the saved profile must not re-insert
    # the same rated_items rows
    assert len(db.get_watched_items(user_id)) == watched_before


def test_new_picks_keeps_available_unseen_titles_with_llm_enabled(monkeypatch) -> None:
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    # el modo manual no tiene reseñas, así que sin señal de TMDb (director)
    # ningún candidato cruzaría el piso de match — 8 candidatos "dirigidos
    # por" el mismo director simulan un pool con más de 6 picks fuertes,
    # para poder probar que "Nuevos picks" saca los que faltaron la vez
    # anterior en vez de repetir siempre los mismos 6.
    _mock_strong_profile_match(monkeypatch)
    strong_pool = [
        {
            "title": f"Directed By Fave {i}",
            "year": 2020,
            "kind": "movie",
            "tags": [],
            "director": "Fave Director",
            "actors": [],
        }
        for i in range(8)
    ]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_personalized_candidates",
        lambda profile, mood, kind_filter, start_page=1: strong_pool,
    )
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", lambda mood, pages=2: [])

    def rank_by_match(ratings, mood, response, lang="es"):
        return response.model_copy(
            update={
                "recommendations": sorted(
                    response.recommendations,
                    key=lambda item: item.match_score,
                    reverse=True,
                )[:6]
            }
        )

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", rank_by_match)
    monkeypatch.setattr(
        "backend.app.main.llm_client.predict_fit",
        lambda user_id, ratings, response, lang="es", for_you=False: response,
    )
    headers = _auth_headers("newpickschanges")

    first = client.post(
        "/recommend/manual",
        headers=headers,
        json={"ratings": _MANUAL_RATINGS, "refine": True},
    ).json()["recommendations"]
    second = client.post(
        "/recommend/manual",
        headers=headers,
        json={"ratings": _MANUAL_RATINGS, "refine": True},
    ).json()["recommendations"]

    first_titles = {item["title"] for item in first}
    second_titles = {item["title"] for item in second}
    unseen_available = {item["title"] for item in strong_pool} - first_titles
    assert unseen_available
    assert unseen_available <= second_titles


def test_recommend_profile_requires_existing_profile() -> None:
    headers = _auth_headers("profilenoprofile")

    response = client.post("/recommend/profile", headers=headers, json={})

    assert response.status_code == 400


def test_profile_summary_requires_auth() -> None:
    assert client.get("/profile/summary").status_code == 401


def test_profile_summary_fresh_user_has_empty_activity() -> None:
    headers = _auth_headers("summaryfresh")

    response = client.get("/profile/summary", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["username"] == "summaryfresh"
    assert body["email"] == "summaryfresh@example.com"
    assert body["email_verified"] is False
    assert body["member_since"]
    assert body["rated_count"] == 0
    assert body["session_count"] == 0
    assert body["feedback_count"] == 0
    assert body["watchlist_count"] == 0
    assert body["top_title"] is None
    # sin TMDB_API_KEY el lookup del avatar degrada a null, no a error
    assert body["avatar_url"] is None


def test_profile_summary_counts_activity() -> None:
    headers = _auth_headers("summaryactive")
    picks = _post_zip(
        headers,
        ratings_csv=(
            "Name,Rating,Review\n"
            "Whiplash,4.5,psychological and intense\n"
            "Mad Max: Fury Road,1.5,too loud"
        ),
    ).json()["recommendations"]
    client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": picks[0]["id"], "status": "interested"},
    )

    response = client.get("/profile/summary", headers=headers)

    assert response.status_code == 200
    body = response.json()
    assert body["rated_count"] == 2
    assert body["session_count"] == 1
    assert body["feedback_count"] == 1
    # top_title = la mejor puntuada, no la última importada
    assert body["top_title"] == "Whiplash"
    assert body["top_rating"] == 4.5
    assert next(item for item in body["items"] if item["title"] == "Whiplash")["review"] == "psychological and intense"


# ─── Recomendaciones de la semana (pedido de Matías, 2026-07-30) ────────────

_WEEKLY_TRENDING = [
    {
        "tmdb_id": i,
        "title": f"Weekly Movie {i}",
        "year": 2020,
        "kind": "movie",
        "tags": ["dark", "psychological"],
        "poster_path": None,
        "backdrop_path": None,
        "overview": "",
        "vote_average": 7.5,
    }
    for i in range(5)
]


def test_weekly_requires_tmdb_configured(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    assert client.get("/weekly").status_code == 503


def test_weekly_works_without_auth_no_personalization(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )

    response = client.get("/weekly")

    assert response.status_code == 200
    recs = response.json()["recommendations"]
    assert len(recs) == 5
    assert {r["title"] for r in recs} == {m["title"] for m in _WEEKLY_TRENDING}
    # sin historial no hay evidencia — match_score neutro (50, "sin evidencia")
    assert all(r["match_score"] == 50 for r in recs)


def test_weekly_same_five_movies_for_every_user_this_week(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )
    headers_a = _auth_headers("weeklyusera")
    headers_b = _auth_headers("weeklyuserb")

    titles_a = {r["title"] for r in client.get("/weekly", headers=headers_a).json()["recommendations"]}
    titles_b = {r["title"] for r in client.get("/weekly", headers=headers_b).json()["recommendations"]}
    titles_anon = {r["title"] for r in client.get("/weekly").json()["recommendations"]}

    assert titles_a == titles_b == titles_anon == {m["title"] for m in _WEEKLY_TRENDING}


def test_weekly_scores_against_the_users_real_taste(monkeypatch) -> None:
    # /recommend/manual no carga review (solo title+rating) y las tags de
    # _enrich_loved_ratings_with_genre_tags nunca se persisten (rated_items no
    # tiene columna tags) — así que el signal de un usuario real solo
    # sobrevive entre requests vía review text o el profile de directores/
    # actores/década. Para aislar lo que este test quiere probar (que /weekly
    # efectivamente pasa el historial del usuario a recommend() y puntúa con
    # eso) se mockea _rebuild_ratings directo con tags ya puestas, en vez de
    # depender de esa cadena completa de persistencia.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [
            RatedItem(title="Loved Movie", rating=4.5, tags=["dark", "psychological"])
        ],
    )
    headers = _auth_headers("weeklytaste")

    response = client.get("/weekly", headers=headers)

    assert response.status_code == 200
    recs = response.json()["recommendations"]
    assert all(r["match_score"] > 50 for r in recs)


def test_weekly_differentiates_identical_match_scores_by_vote_average(monkeypatch) -> None:
    # bug reportado por Matías (2026-07-31): 4 de las 5 semanales daban
    # exactamente el mismo match_score (81%) — confirmado contra logs de
    # producción que KEYWORD_TAG_MAP no diferenciaba esos títulos. Con el
    # mismo tag-match para todos (mismo vote_average de _WEEKLY_TRENDING no
    # sirve acá), se arma un catálogo a mano con vote_average distinto por
    # título para probar el desempate.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    catalog = [
        {**item, "vote_average": 8.5 if i == 0 else 6.5} for i, item in enumerate(_WEEKLY_TRENDING)
    ]
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_weekly_trending", lambda: catalog)
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [
            RatedItem(title="Loved Movie", rating=4.5, tags=["dark", "psychological"])
        ],
    )
    headers = _auth_headers("weeklydifferentiate")

    response = client.get("/weekly", headers=headers)

    assert response.status_code == 200
    recs = response.json()["recommendations"]
    scores = {r["tmdb_id"]: r["match_score"] for r in recs}
    # todos tenían el mismo tag-match (mismo score de recommend()) pero
    # distinto vote_average -> el desempate los separa
    assert scores[0] > scores[1]


def test_weekly_never_nudges_a_score_below_the_no_evidence_floor(monkeypatch) -> None:
    # match_score=50 es "sin evidencia" a propósito (isUnknownMatch en el
    # frontend) — el desempate por vote_average no debe tocarlo, si no un
    # 50% real (sin evidencia) se mostraría como si tuviera evidencia
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )

    response = client.get("/weekly")  # sin sesión -> sin evidencia, match_score=50

    assert response.status_code == 200
    assert all(r["match_score"] == 50 for r in response.json()["recommendations"])


def test_weekly_enriches_loved_ratings_with_tmdb_tags_before_scoring(monkeypatch) -> None:
    # bug reportado por Matías (2026-07-31): un título amado sin reseña (like
    # o favorito de Letterboxd, botón manual) llega de la DB sin tags
    # (rated_items no tiene columna tags) y /weekly nunca llamaba a
    # _enrich_loved_ratings_with_genre_tags como sí hace /recommend — así que
    # match_score quedaba en el piso de 50 aunque el LLM sí supiera que lo
    # había amado. Esto prueba que /weekly ahora pasa por el mismo
    # enriquecimiento antes de puntuar.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [RatedItem(title="Loved Movie", rating=4.5, review="", source="like")],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_title",
        lambda title: {"tags": ["dark", "psychological"]} if title == "Loved Movie" else None,
    )
    headers = _auth_headers("weeklyenrich")

    response = client.get("/weekly", headers=headers)

    assert response.status_code == 200
    assert all(r["match_score"] > 50 for r in response.json()["recommendations"])


def test_weekly_keeps_all_five_even_when_user_already_rated_one(monkeypatch) -> None:
    # bug reportado por Matías (2026-07-31): recommend() excluye del catálogo
    # cualquier título que ya esté en el historial del usuario — correcto
    # para /recommend, pero /weekly promete "las mismas 5 para todo el
    # mundo" y perdía en silencio cualquiera de las 5 que el usuario ya
    # hubiera puntuado o marcado como vista.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )
    monkeypatch.setattr(
        "backend.app.main._rebuild_ratings",
        lambda user_id: [RatedItem(title="Weekly Movie 0", rating=4.5, review="")],
    )
    headers = _auth_headers("weeklyalreadyseen")

    response = client.get("/weekly", headers=headers)

    assert response.status_code == 200
    recs = response.json()["recommendations"]
    assert {r["title"] for r in recs} == {m["title"] for m in _WEEKLY_TRENDING}


def test_weekly_uses_llm_prediction_when_configured(monkeypatch) -> None:
    # fix async (2026-08-03): predict_fit síncrono medía ~7s reales (llamada
    # a NVIDIA) bloqueando /weekly entero -- la home se veía "vacía y de la
    # nada aparece" (reporte de Matías). Ahora la primera pasada devuelve el
    # heurístico al toque (refined=False) mientras el LLM corre en
    # background; la pasada siguiente lo encuentra cacheado (refined=True).
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )
    # mockear _call_nvidia_with_fallback (no predict_fit entero) para que el
    # predict_fit REAL corra -- si se mockea predict_fit directo, el cacheo
    # que hace (_VERDICT_CACHE) nunca pasa, y peek_verdict nunca encuentra
    # nada en la segunda pasada (bug real de este test, encontrado corriéndolo)
    monkeypatch.setattr(
        "backend.app.llm_client._call_nvidia_with_fallback",
        lambda prompt, api_key: {
            "picks": [{"title": t["title"], "why": "Predicción del LLM"} for t in _WEEKLY_TRENDING]
        },
    )
    headers = _auth_headers("weeklyllm")
    client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    # kickoff_verdict corre en un thread real -- parchearlo para que llame a
    # predict_fit sincrónico deja el test determinístico sin tocar el
    # threading.Thread global (weekly_picks() usa un ThreadPoolExecutor real
    # para otra cosa -- enriquecer tags -- que un patch global rompería)
    monkeypatch.setattr(
        "backend.app.main.llm_client.kickoff_verdict",
        lambda user_id, ratings, heuristic, lang="es": llm_client.predict_fit(user_id, ratings, heuristic, lang),
    )

    first = client.get("/weekly", headers=headers)
    assert first.status_code == 200
    assert first.json()["refined"] is False

    second = client.get("/weekly", headers=headers)
    assert second.status_code == 200
    assert second.json()["refined"] is True
    assert all(r["why"] == "Predicción del LLM" for r in second.json()["recommendations"])


def test_weekly_falls_back_to_heuristic_when_llm_fails(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )

    def boom(user_id, ratings, heuristic, lang="es"):
        raise LlmError("boom")

    monkeypatch.setattr("backend.app.main.llm_client.predict_fit", boom)
    headers = _auth_headers("weeklyllmfail")
    client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    # ver comentario en test_weekly_uses_llm_prediction_when_configured -- acá
    # además hay que replicar el try/except que kickoff_verdict hace en su
    # thread real, si no el LlmError se escapa sin capturar
    def sync_kickoff(user_id, ratings, heuristic, lang="es"):
        try:
            llm_client.predict_fit(user_id, ratings, heuristic)
        except LlmError:
            pass

    monkeypatch.setattr("backend.app.main.llm_client.kickoff_verdict", sync_kickoff)

    response = client.get("/weekly", headers=headers)

    assert response.status_code == 200
    assert len(response.json()["recommendations"]) == 5
    assert response.json()["refined"] is False


class _SyncThread:
    """Corre el target al toque en vez de en un thread real, así el test
    puede afirmar el resultado sin sleeps ni polling contra un hilo de
    verdad."""

    def __init__(self, target, daemon=None):
        self._target = target

    def start(self) -> None:
        self._target()


def test_admin_vibes_recompute_is_gated(monkeypatch) -> None:
    assert client.post("/admin/vibes/recompute").status_code == 404
    assert client.get("/admin/vibes/recompute/status").status_code == 404

    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")
    assert client.post("/admin/vibes/recompute", headers={"X-Admin-Token": "wrong"}).status_code == 403
    assert (
        client.get("/admin/vibes/recompute/status", headers={"X-Admin-Token": "wrong"}).status_code
        == 403
    )


def test_admin_vibes_recompute_runs_in_background_and_status_reports_the_result(monkeypatch) -> None:
    # el POST responde al toque, sin esperar los 6,5-10+ min que puede tardar
    # una corrida pesada — Render corta requests antes de eso (TASKS.md).
    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")
    monkeypatch.setattr("backend.app.main.threading.Thread", _SyncThread)
    monkeypatch.setattr(
        "backend.app.main.vibes_clustering.recompute",
        lambda: {"seeded": 50, "embedded": 50, "l1_clusters": 3, "l2_clusters": 6},
    )

    response = client.post("/admin/vibes/recompute", headers={"X-Admin-Token": "secret"})

    assert response.status_code == 200
    assert response.json() == {"status": "started"}

    status = client.get("/admin/vibes/recompute/status", headers={"X-Admin-Token": "secret"})
    assert status.json() == {
        "status": "done",
        "result": {"seeded": 50, "embedded": 50, "l1_clusters": 3, "l2_clusters": 6},
    }


def test_admin_vibes_recompute_status_reports_error_and_releases_the_lock(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")
    monkeypatch.setattr("backend.app.main.threading.Thread", _SyncThread)

    def boom():
        raise vibes_clustering.VibeError("sin cuota")

    monkeypatch.setattr("backend.app.main.vibes_clustering.recompute", boom)

    client.post("/admin/vibes/recompute", headers={"X-Admin-Token": "secret"})

    status = client.get("/admin/vibes/recompute/status", headers={"X-Admin-Token": "secret"})
    assert status.json() == {"status": "error", "error": "sin cuota"}

    # el lock se liberó pese al error -- una corrida nueva no da 409
    monkeypatch.setattr(
        "backend.app.main.vibes_clustering.recompute",
        lambda: {"seeded": 1, "embedded": 1, "l1_clusters": 1, "l2_clusters": 1},
    )
    retry = client.post("/admin/vibes/recompute", headers={"X-Admin-Token": "secret"})
    assert retry.status_code == 200


def test_admin_vibes_recompute_rejects_a_second_call_while_one_is_running(monkeypatch) -> None:
    monkeypatch.setenv("BUTACA_ADMIN_TOKEN", "secret")

    assert _VIBE_RECOMPUTE_LOCK.acquire(blocking=False)
    try:
        response = client.post("/admin/vibes/recompute", headers={"X-Admin-Token": "secret"})
        assert response.status_code == 409
    finally:
        _VIBE_RECOMPUTE_LOCK.release()


def test_vibe_l2_tag_is_injected_and_uses_its_label_in_the_why() -> None:
    from backend.app.main import _add_vibe_cluster_tags
    from backend.app.recommender import recommend

    db.save_vibe_clusters(
        [{"level": 2, "cluster_id": 9, "label": "Crimen nocturno", "sample_titles": ["Pick"], "size": 1}],
        [{"tmdb_id": 77, "kind": "movie", "l1_cluster_id": 2, "l2_cluster_id": 9}],
    )
    candidates = [{"tmdb_id": 77, "title": "Pick", "year": 2000, "kind": "movie", "tags": []}]

    _add_vibe_cluster_tags(candidates)
    phrases = {f"vibe-l2:{row['cluster_id']}": row["label"] for row in db.get_vibe_clusters(level=2)}
    response = recommend(
        [RatedItem(title="Vista", rating=5)],
        "",
        catalog=candidates,
        required_any_groups=(frozenset({"vibe-l2:9"}),),
        extra_phrases=phrases,
    )

    assert candidates[0]["tags"] == ["vibe-l2:9"]
    assert "Crimen nocturno" in response.recommendations[0].why
    assert "vibe-l2:9" not in response.recommendations[0].why


def test_recommend_without_a_selected_movement_does_not_dilute_tags_with_vibe_labels(monkeypatch) -> None:
    """El scoring divide el match positivo por len(tags): colgar un
    `vibe-l2:N` que nadie puede matchear le baja el score justo a los títulos
    que entraron a la muestra clusterizada, frente a los que quedaron afuera."""
    db.save_vibe_clusters(
        [{"level": 2, "cluster_id": 9, "label": "Crimen nocturno", "sample_titles": [], "size": 1}],
        [{"tmdb_id": 77, "kind": "movie", "l1_cluster_id": 2, "l2_cluster_id": 9}],
    )
    seen: list[list[str]] = []
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main._enrich_loved_ratings_with_genre_tags", lambda ratings: None)
    monkeypatch.setattr("backend.app.main.taste_profile.match_titles", lambda watched: [])
    monkeypatch.setattr(
        "backend.app.main.taste_profile.build_taste_profile", lambda watched, matches=None: {}
    )
    pool = [{"tmdb_id": 77, "title": "Pick", "year": 2000, "kind": "movie", "tags": ["romantic"]}]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates_for_options",
        lambda keys, kind_filter, pages=1: [item.copy() for item in pool],
    )

    def spy(*args, **kwargs):
        seen.append(list(kwargs["catalog"][0]["tags"]))
        return recommender_recommend(*args, **kwargs)

    from backend.app.recommender import recommend as recommender_recommend

    monkeypatch.setattr("backend.app.main.recommend", spy)

    response = _post_zip(_auth_headers("nomovement"), mode="genres", genres="romance", refine="0")

    assert response.status_code == 200
    assert seen and all("vibe-l2:9" not in tags for tags in seen)


def test_selected_movement_pulls_its_own_cluster_members_not_a_generic_pool(monkeypatch) -> None:
    """Un movimiento no se puede pedir a TMDb: si el pool sale de discover,
    casi ningún cluster junta 6 picks (medido: 3 de 52 sobre la muestra real).
    Los miembros salen de title_clusters y se resuelven por id."""
    db.save_vibe_clusters(
        [{"level": 2, "cluster_id": 5, "label": "Cine samurái", "sample_titles": [], "size": 3}],
        [
            {"tmdb_id": identifier, "kind": "movie", "l1_cluster_id": 1, "l2_cluster_id": 5}
            for identifier in (101, 102, 103)
        ],
    )
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {"tmdb_id": tmdb_id, "title": f"T{tmdb_id}", "year": 1960, "kind": kind, "tags": []},
    )

    resolved = _movement_candidates(["vibe-l2:5"])

    assert sorted(item["tmdb_id"] for item in resolved) == [101, 102, 103]


def test_recommend_options_includes_persisted_movements_but_hides_tiny_ones() -> None:
    db.save_vibe_clusters(
        [
            {"level": 2, "cluster_id": 3, "label": "Futuro melancólico", "sample_titles": [], "size": 9},
            {"level": 2, "cluster_id": 4, "label": "Cluster diminuto", "sample_titles": [], "size": 2},
        ],
        [],
    )

    options = client.get("/recommend/options").json()["options"]

    assert {"key": "vibe-l2:3", "label": "Futuro melancólico", "group": "movimientos"} in options
    # un cluster de 2 títulos nunca puede llenar una tanda de 6 picks
    assert not any(option["key"] == "vibe-l2:4" for option in options)


def test_recommend_options_offers_one_chip_per_movement_name() -> None:
    """El LLM etiqueta cada cluster por su cuenta y repite nombres; el picker
    los muestra en mayúsculas, así que dos chips quedan indistinguibles."""
    db.save_vibe_clusters(
        [
            {"level": 2, "cluster_id": 2, "label": "Animales con emociones", "sample_titles": [], "size": 9},
            {"level": 2, "cluster_id": 8, "label": "animales con emociones", "sample_titles": [], "size": 15},
        ],
        [],
    )

    movements = [o for o in client.get("/recommend/options").json()["options"] if o["group"] == "movimientos"]

    assert [o["key"] for o in movements] == ["vibe-l2:8"]  # gana el cluster más grande


def test_recommend_genres_mode_fetches_and_deduplicates_a_selected_movement(monkeypatch) -> None:
    db.save_vibe_clusters(
        [{"level": 2, "cluster_id": 9, "label": "Crimen nocturno", "sample_titles": [], "size": 1}],
        [{"tmdb_id": 77, "kind": "movie", "l1_cluster_id": 2, "l2_cluster_id": 9}],
    )
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr("backend.app.main._enrich_loved_ratings_with_genre_tags", lambda ratings: None)
    monkeypatch.setattr("backend.app.main.taste_profile.match_titles", lambda watched: [])
    monkeypatch.setattr(
        "backend.app.main.taste_profile.build_taste_profile", lambda watched, matches=None: {}
    )
    static = [{"tmdb_id": 77, "title": "Pick", "year": 2000, "kind": "movie", "tags": ["romantic"]}]
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_candidates_for_options", lambda keys, kind_filter, pages=1: static
    )
    # el movimiento trae sus propios miembros por id, no un pool genérico
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {"tmdb_id": tmdb_id, "title": "Pick", "year": 2000, "kind": kind, "tags": []},
    )

    response = _post_zip(_auth_headers("movementmode"), mode="genres", genres="romance,vibe-l2:9", refine="0")

    assert response.status_code == 200
    assert [item["title"] for item in response.json()["recommendations"]] == ["Pick"]
    assert "Crimen nocturno" in response.json()["recommendations"][0]["why"]


def test_weekly_lang_en_returns_english_heuristic_text(monkeypatch) -> None:
    # end-to-end por HTTP: el Accept-Language tiene que llegar hasta el motor
    # heurístico, no solo hasta el prompt del LLM. Sin NVIDIA configurada este
    # es EXACTAMENTE el camino que ve un visitante sin sesión.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )

    response = client.get("/weekly", headers={"Accept-Language": "en"})

    assert response.status_code == 200
    body = response.json()
    assert "history" in body["taste_summary"].lower()
    assert "historial" not in body["taste_summary"].lower()


def test_weekly_defaults_to_spanish(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_weekly_trending", lambda: _WEEKLY_TRENDING
    )

    body = client.get("/weekly").json()

    assert "historial" in body["taste_summary"].lower()


def test_recommend_manual_passes_lang_through_to_the_llm(monkeypatch) -> None:
    # el Accept-Language tiene que llegar a refine_recommendations: si se
    # pierde en el camino, la página en inglés muestra why en español.
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    seen_langs = []

    def spy_refine(ratings, mood, heuristic, lang="es"):
        seen_langs.append(lang)
        return heuristic

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", spy_refine)
    headers = _auth_headers("langpassthrough")

    client.post(
        "/recommend/manual",
        headers={**headers, "Accept-Language": "en"},
        json={"ratings": _MANUAL_RATINGS},
    )

    assert seen_langs == ["en"]


def _login_error(username: str, headers: dict[str, str] | None = None) -> str:
    # un usuario distinto por assert: el lockout por intentos fallidos es por
    # usuario, y reusar uno solo devuelve "demasiados intentos" en vez del
    # error que se quiere medir
    client.post(
        "/auth/register",
        json={"username": username, "password": "supersecret", "email": f"{username}@example.com"},
    )
    response = client.post(
        "/auth/login",
        json={"username": username, "password": "wrongpassword"},
        headers=headers or {},
    )
    assert response.status_code == 401
    return response.json()["detail"]


def test_error_detail_follows_accept_language() -> None:
    # los `detail` de las HTTPException se muestran tal cual en pantalla, así
    # que en modo inglés tienen que salir en inglés (2026-08-06). Accept-Language
    # es la ÚNICA fuente de idioma del backend — ver backend/app/errors.py.
    assert _login_error("langerres") == "Usuario o contraseña incorrectos."
    assert _login_error("langerren", {"Accept-Language": "en"}) == "Wrong username or password."

    # un Accept-Language de browser real ("en-US,en;q=0.9,es;q=0.8") también
    # tiene que resolver a inglés, no caer al default por no ser un "en" pelado
    real = _login_error("langerrreal", {"Accept-Language": "en-US,en;q=0.9,es;q=0.8"})
    assert real == "Wrong username or password."

    # sin header: español, el idioma por defecto del sitio
    assert _login_error("langerrnone") == "Usuario o contraseña incorrectos."


def test_recommend_zip_error_detail_follows_accept_language() -> None:
    headers = _auth_headers("langerrzip")
    files = {"file": ("notes.txt", b"nope", "text/plain")}

    es = client.post("/recommend/zip", headers=headers, files=files)
    assert es.json()["detail"] == "Subí el .zip que exporta Letterboxd."

    en = client.post(
        "/recommend/zip", headers={**headers, "Accept-Language": "en"}, files=files
    )
    assert en.json()["detail"] == "Upload the .zip that Letterboxd exports."


def test_watchlist_add_does_not_wipe_the_imported_list() -> None:
    """El botón "La quiero ver" de /rate (2026-08-07). save_watchlist_items es
    replace-all porque un import de Letterboxd ES el estado completo — usarla
    para sumar de a uno habría borrado la watchlist importada entera."""
    headers = _auth_headers("watchlistadd")
    user_id = db.get_user_by_username("watchlistadd")["id"]
    db.save_watchlist_items(user_id, ["Imported One", "Imported Two"])

    response = client.post(
        "/profile/watchlist",
        headers=headers,
        json={"title": "Brand New Pick", "tmdb_id": 999},
    )

    assert response.status_code == 201
    assert db.get_watchlist_items(user_id) == ["Imported One", "Imported Two", "Brand New Pick"]


def test_watchlist_add_is_idempotent() -> None:
    # la tabla no tiene UNIQUE, así que sin el chequeo se acumulaban duplicados
    headers = _auth_headers("watchlistdupe")
    user_id = db.get_user_by_username("watchlistdupe")["id"]

    for _ in range(3):
        client.post("/profile/watchlist", headers=headers, json={"title": "Same Movie"})
    # y tampoco por diferencia de mayúsculas
    client.post("/profile/watchlist", headers=headers, json={"title": "same movie"})

    assert db.get_watchlist_items(user_id) == ["Same Movie"]


def test_watchlist_add_does_not_invent_a_rating() -> None:
    """No haberla visto no dice nada del gusto: inventarle un rating sería el
    mismo error que Matías marcó como grave en el juego de comparar."""
    headers = _auth_headers("watchlistnorating")
    user_id = db.get_user_by_username("watchlistnorating")["id"]

    client.post("/profile/watchlist", headers=headers, json={"title": "Unseen Movie"})

    assert db.get_watched_items(user_id) == []


def test_retag_served_adds_new_tags_without_dropping_the_old_ones(monkeypatch) -> None:
    """Migración de tags viejos (2026-08-07, autorizada por Matías). Lo crítico
    es que sea ADITIVA: las filas viejas traen keyword tags y tags de vibras
    (vibe-l2:N) que TMDb no devuelve al re-resolver el título, así que
    reemplazar en vez de sumar los borraría."""
    from backend.app.main import _retag_served_rows

    headers = _auth_headers("retagmig")
    user_id = db.get_user_by_username("retagmig")["id"]
    session_id = db.create_recommendation_session(user_id, "", "resumen")
    inserted = db.save_recommendations(
        session_id,
        user_id,
        "",
        [{
            "tmdb_id": 4242, "title": "Anime Viejo", "year": 2020, "kind": "movie",
            "why": "", "match_score": 80,
            # vocabulario viejo: sin "animation", pero CON un keyword tag y una vibra
            "tags": ["stylized", "revenge", "vibe-l2:7"],
            "poster_path": None, "backdrop_path": None, "overview": "", "vote_average": None,
        }],
    )

    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind="movie": {"tags": ["animation", "stylized"]},
    )

    result = _retag_served_rows()

    assert result["rows_updated"] == 1
    row = db.get_recommendation(inserted[0], user_id)
    tags = json.loads(row["tags"]) if isinstance(row["tags"], str) else row["tags"]
    assert "animation" in tags                      # el tag nuevo entra...
    assert {"revenge", "vibe-l2:7"} <= set(tags)     # ...y no se pierde nada
    assert tags.count("stylized") == 1               # sin duplicar lo que ya estaba


def test_engine_owns_the_match_score_but_the_llm_keeps_its_veto(monkeypatch) -> None:
    """Matías, 2026-08-07, comparando dos tandas seguidas: el LLM puntúa de
    nuevo en cada llamada, así que el mismo título daba 71% en una tanda y 78%
    en la otra sin que cambiara nada. El número pasa a ser el del motor (estable
    y comparable entre tandas); el LLM conserva el veto."""
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    headers = _auth_headers("enginescore")
    seen_engine_scores: list[int] = []

    def fake_refine(ratings, mood, heuristic, lang="es"):
        seen_engine_scores.extend(r.match_score for r in heuristic.recommendations)
        picks = []
        for i, rec in enumerate(heuristic.recommendations[:6]):
            # el primero lo veta (abajo del piso), al resto les inventa un 99
            picks.append(rec.model_copy(update={"match_score": 20 if i == 0 else 99, "refined": True}))
        return heuristic.model_copy(update={"recommendations": picks})

    monkeypatch.setattr("backend.app.main.llm_client.refine_recommendations", fake_refine)
    picks = _post_zip(headers).json()["recommendations"]

    assert seen_engine_scores, "el motor tiene que haber puntuado antes del LLM"
    # el 99 inventado por el LLM no se muestra en ningun pick
    assert all(item["match_score"] != 99 for item in picks)
    # y todo lo mostrado sale del set de scores que calculo el motor
    assert all(item["match_score"] in seen_engine_scores for item in picks)
    # el veto sigue vivo: el titulo que el LLM puntuo 20 no sobrevive con su
    # score del motor, se cae igual
    assert len(picks) == 6


# ─── Chat con tu perfil (/chat) ─────────────────────────────────────────────


def _mock_chat(monkeypatch, reply: str = "mirate Heat") -> list[tuple]:
    """Reemplaza la llamada real al LLM y devuelve la lista de llamadas, para
    poder afirmar qué contexto le llegó al agente."""
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    calls: list[tuple] = []

    def fake_chat_reply(ratings, profile, messages, lang="es", watchlist=None, feedback=None, grounding=None):
        calls.append((ratings, profile, messages, lang, watchlist, feedback))
        return reply

    monkeypatch.setattr("backend.app.main.llm_client.chat_reply", fake_chat_reply)
    monkeypatch.setattr("backend.app.main._chat_grounding", lambda messages: None)
    return calls


def _reset_chat_usage() -> None:
    from backend.app.main import _CHAT_USAGE

    _CHAT_USAGE.clear()


def test_chat_requires_a_session() -> None:
    # sin sesión no hay perfil que consultar ni contador contra el cual
    # limitar: el endpoint pide login en vez de degradar a un chatbot genérico
    response = client.post("/chat", json={"messages": [{"role": "user", "content": "hola"}]})

    assert response.status_code == 401


def test_chat_returns_the_agents_reply(monkeypatch) -> None:
    _reset_chat_usage()
    calls = _mock_chat(monkeypatch, "Mirate Heat, te va a cerrar.")
    headers = _auth_headers("chatuser")

    response = client.post(
        "/chat", headers=headers, json={"messages": [{"role": "user", "content": "algo de acción"}]}
    )

    assert response.status_code == 200
    assert response.json() == {"reply": "Mirate Heat, te va a cerrar."}
    assert calls[0][2] == [("user", "algo de acción")]


def test_chat_injects_real_tmdb_grounding_into_the_reply_prompt(monkeypatch) -> None:
    _reset_chat_usage()
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    prompts: list[str] = []
    monkeypatch.setattr(
        "backend.app.main.llm_client.extract_chat_title",
        lambda messages: {"title": "Oppenheimer", "year": 2023},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_any_titles",
        lambda title: [{"tmdb_id": 872585, "title": "Oppenheimer", "year": 2023, "kind": "movie"}],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {
            "tmdb_id": tmdb_id, "title": "Oppenheimer", "year": 2023, "kind": kind,
            "genres": ["Drama", "Historia"], "overview": "La historia de J. Robert Oppenheimer.",
            "runtime": 181, "vote_average": 8.1,
        },
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": "Christopher Nolan", "actors": ["Cillian Murphy", "Emily Blunt"]},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_keywords",
        lambda tmdb_id, kind: ["sex scene", "nudity", "biography"],
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_certification",
        lambda tmdb_id, kind: {"certification": "R"},
    )

    def fake_llm(prompt: str, api_key: str) -> dict:
        prompts.append(prompt)
        return {"reply": "Sí, con el contexto disponible."}

    monkeypatch.setattr("backend.app.llm_client._call_nvidia_with_fallback", fake_llm)
    response = client.post(
        "/chat",
        headers=_auth_headers("chatgrounded"),
        json={"messages": [{"role": "user", "content": "¿Tiene sexo Oppenheimer?"}]},
    )

    assert response.status_code == 200
    prompt = prompts[-1]
    assert "DATOS REALES DE TMDB SOBRE Oppenheimer" in prompt
    assert "Clasificación US: R" in prompt
    assert "sex scene, nudity" in prompt
    assert "Christopher Nolan" in prompt


def test_chat_without_a_title_still_replies_without_grounding(monkeypatch) -> None:
    _reset_chat_usage()
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    prompts: list[str] = []
    monkeypatch.setattr("backend.app.main.llm_client.extract_chat_title", lambda messages: None)

    def fake_llm(prompt: str, api_key: str) -> dict:
        prompts.append(prompt)
        return {"reply": "Contame qué querés ver."}

    monkeypatch.setattr("backend.app.llm_client._call_nvidia_with_fallback", fake_llm)
    response = client.post(
        "/chat",
        headers=_auth_headers("chatnotitle"),
        json={"messages": [{"role": "user", "content": "Quiero ver algo esta noche"}]},
    )

    assert response.status_code == 200
    assert "DATOS REALES DE TMDB" not in prompts[-1]


def test_chat_still_replies_when_tmdb_grounding_is_unavailable(monkeypatch) -> None:
    _reset_chat_usage()
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")
    prompts: list[str] = []
    monkeypatch.setattr(
        "backend.app.main.llm_client.extract_chat_title",
        lambda messages: {"title": "Oppenheimer", "year": 2023},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.search_any_titles",
        lambda title: (_ for _ in ()).throw(TmdbError("not configured")),
    )

    def fake_llm(prompt: str, api_key: str) -> dict:
        prompts.append(prompt)
        return {"reply": "No tengo datos verificados ahora, pero puedo hablar de la película."}

    monkeypatch.setattr("backend.app.llm_client._call_nvidia_with_fallback", fake_llm)
    response = client.post(
        "/chat",
        headers=_auth_headers("chattmdbdown"),
        json={"messages": [{"role": "user", "content": "¿Qué tal Oppenheimer?"}]},
    )

    assert response.status_code == 200
    assert "DATOS REALES DE TMDB" not in prompts[-1]


def test_chat_works_without_any_rated_history(monkeypatch) -> None:
    # usuario recién registrado: el chat tiene que contestar igual (el prompt
    # le avisa al agente que no lo conoce), no reventar
    _reset_chat_usage()
    calls = _mock_chat(monkeypatch)
    headers = _auth_headers("chatnohistory")

    response = client.post(
        "/chat", headers=headers, json={"messages": [{"role": "user", "content": "hola"}]}
    )

    assert response.status_code == 200
    assert calls[0][0] == []  # sin ratings


def test_chat_reaches_watchlist_and_feedback_signals(monkeypatch) -> None:
    # pedido de Matías (2026-08-12): que el chat sepa qué le interesa ver, qué
    # rechazó y qué ya vio sin puntuar, no solo lo puntuado con estrellas.
    _reset_chat_usage()
    headers = _auth_headers("chatsignals")
    user_id = db.get_user_by_username("chatsignals")["id"]
    db.add_watchlist_item(user_id, "Dune: Part Two")
    picks = _post_zip(headers).json()["recommendations"]
    client.post(
        "/feedback",
        headers=headers,
        json={"recommendation_id": picks[0]["id"], "status": "not_interested"},
    )
    calls = _mock_chat(monkeypatch)

    client.post("/chat", headers=headers, json={"messages": [{"role": "user", "content": "hola"}]})

    watchlist, feedback = calls[0][4], calls[0][5]
    assert watchlist == ["Dune: Part Two"]
    assert {item["title"] for item in feedback["not_interested"]} == {picks[0]["title"]}


def test_chat_rejects_an_empty_conversation(monkeypatch) -> None:
    _reset_chat_usage()
    _mock_chat(monkeypatch)
    headers = _auth_headers("chatempty")

    assert client.post("/chat", headers=headers, json={"messages": []}).status_code == 400
    # el último mensaje tiene que ser del usuario: si no, no hay nada a qué
    # contestar y se gastaría una llamada al LLM al pedo
    assert (
        client.post(
            "/chat", headers=headers, json={"messages": [{"role": "agent", "content": "hola"}]}
        ).status_code
        == 400
    )


def test_chat_503_when_the_llm_is_not_configured(monkeypatch) -> None:
    _reset_chat_usage()
    monkeypatch.delenv("NVIDIA_API_KEY", raising=False)
    headers = _auth_headers("chatnollm")

    response = client.post(
        "/chat", headers=headers, json={"messages": [{"role": "user", "content": "hola"}]}
    )

    assert response.status_code == 503


def test_chat_degrades_with_an_honest_message_when_the_llm_fails(monkeypatch) -> None:
    # el fallback de modelos ya se agotó adentro de chat_reply: acá no puede
    # salir un 500 (el frontend lo muestra como "Failed to fetch")
    _reset_chat_usage()
    monkeypatch.setenv("NVIDIA_API_KEY", "fake-key")

    def boom(ratings, profile, messages, lang="es", watchlist=None, feedback=None):
        raise LlmError("NVIDIA caída")

    monkeypatch.setattr("backend.app.main.llm_client.chat_reply", boom)
    monkeypatch.setattr("backend.app.main._chat_grounding", lambda messages: None)
    headers = _auth_headers("chatllmdown")

    response = client.post(
        "/chat", headers=headers, json={"messages": [{"role": "user", "content": "hola"}]}
    )

    assert response.status_code == 503
    assert "agente" in response.json()["detail"]


def test_chat_enforces_its_own_daily_limit(monkeypatch) -> None:
    _reset_chat_usage()
    _mock_chat(monkeypatch)
    monkeypatch.setenv("BUTACA_CHAT_DAILY_LIMIT", "2")
    headers = _auth_headers("chatlimited")
    body = {"messages": [{"role": "user", "content": "hola"}]}

    assert client.post("/chat", headers=headers, json=body).status_code == 200
    assert client.post("/chat", headers=headers, json=body).status_code == 200
    assert client.post("/chat", headers=headers, json=body).status_code == 429


def test_chat_limit_is_per_user(monkeypatch) -> None:
    _reset_chat_usage()
    _mock_chat(monkeypatch)
    monkeypatch.setenv("BUTACA_CHAT_DAILY_LIMIT", "1")
    headers_a = _auth_headers("chatlim_a")
    headers_b = _auth_headers("chatlim_b")
    body = {"messages": [{"role": "user", "content": "hola"}]}

    assert client.post("/chat", headers=headers_a, json=body).status_code == 200
    assert client.post("/chat", headers=headers_a, json=body).status_code == 429
    assert client.post("/chat", headers=headers_b, json=body).status_code == 200


def test_chat_rejects_an_oversized_message(monkeypatch) -> None:
    _reset_chat_usage()
    _mock_chat(monkeypatch)
    headers = _auth_headers("chatbigmsg")

    response = client.post(
        "/chat", headers=headers, json={"messages": [{"role": "user", "content": "x" * 5000}]}
    )

    assert response.status_code == 422


def test_chat_follows_the_accept_language_header(monkeypatch) -> None:
    _reset_chat_usage()
    calls = _mock_chat(monkeypatch)
    headers = {**_auth_headers("chatlangs"), "Accept-Language": "en"}

    client.post("/chat", headers=headers, json={"messages": [{"role": "user", "content": "hi"}]})

    assert calls[0][3] == "en"


# ─── Embeddings en el match_score ───────────────────────────────────────────


def _mock_embedding_pool(monkeypatch) -> None:
    """Perfil con director repetido (única señal del modo manual) y un pool de
    dos candidatos indistinguibles para el vocabulario de tags."""
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    ids = {row["title"]: 100 + index for index, row in enumerate(_MANUAL_RATINGS)}
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.search_title",
        lambda title: {
            "tmdb_id": ids[title], "title": title, "year": 2015, "kind": "movie",
            "genres": ["Acción"], "tags": [], "overview": "algo",
        },
    )
    monkeypatch.setattr(
        "backend.app.taste_profile.tmdb_client.fetch_taste_credits",
        lambda tmdb_id, kind: {"director": "Fave Director", "actors": []},
    )
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_personalized_candidates",
        lambda profile, mood, kind_filter, start_page=1: [
            {
                "tmdb_id": tmdb_id, "title": title, "year": 2020, "kind": "movie", "tags": [],
                "overview": "algo", "director": "Fave Director", "actors": [],
            }
            for tmdb_id, title in ((900, "Cerca Del Gusto"), (901, "Lejos Del Gusto"))
        ],
    )
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_candidates", lambda mood, pages=2: [])
    # cualquier embedding que falte se resuelve contra la DB de abajo: si algo
    # se escapa a la red, el test falla en vez de tardar
    monkeypatch.setattr(
        vibes_clustering, "_embed_batch", lambda texts: pytest.fail(f"red inesperada: {texts}")
    )


def test_embeddings_move_the_match_score_of_the_engine(monkeypatch) -> None:
    """El pool son dos candidatos idénticos salvo por su vector: sin
    embeddings empatan y el orden lo decide el catálogo."""
    _mock_embedding_pool(monkeypatch)
    db.save_title_embeddings(
        [(100 + index, "movie", [1.0, 0.0]) for index in range(len(_MANUAL_RATINGS))]
        + [(900, "movie", [1.0, 0.0]), (901, "movie", [-1.0, 0.0])],
        embeddings.MODEL,
    )
    headers = _auth_headers("embmueve")

    picks = client.post(
        "/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS}
    ).json()["recommendations"]

    by_title = {item["title"]: item["match_score"] for item in picks}
    assert picks[0]["title"] == "Cerca Del Gusto"
    # lejos del gusto baja, o directamente no llega al piso de /recommend
    assert by_title.get("Lejos Del Gusto", 0) < by_title["Cerca Del Gusto"]


def test_recommend_survives_an_embedding_failure(monkeypatch) -> None:
    """NVIDIA caído o sin cuota no puede tumbar un /recommend que ya tiene con
    qué responder — mismo criterio que el resto de los enriquecimientos."""
    _mock_embedding_pool(monkeypatch)

    def explode(loved, candidates):
        raise RuntimeError("NVIDIA sin cuota")

    monkeypatch.setattr("backend.app.main.embeddings.affinity_by_key", explode)
    headers = _auth_headers("embfalla")

    response = client.post(
        "/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS}
    )

    assert response.status_code == 200
    picks = response.json()["recommendations"]
    # sin embeddings los dos candidatos vuelven a empatar
    assert len(picks) == 2
    assert len({item["match_score"] for item in picks}) == 1


def test_recommend_logs_embedding_coverage(monkeypatch, caplog) -> None:
    """Sin este número, "el feature no mueve nada" y "el feature no corre" se
    leen igual en los logs de producción."""
    _mock_embedding_pool(monkeypatch)
    db.save_title_embeddings(
        [(100 + index, "movie", [1.0, 0.0]) for index in range(len(_MANUAL_RATINGS))]
        + [(900, "movie", [1.0, 0.0])],
        embeddings.MODEL,
    )
    # sin presupuesto para embeber lo que falta, "Lejos Del Gusto" queda sin
    # vector: es justo el caso que el log tiene que poder distinguir
    monkeypatch.setattr(embeddings, "MAX_NEW_CANDIDATES", 0)
    headers = _auth_headers("embcobertura")

    with caplog.at_level("INFO", logger="backend.app.main"):
        client.post("/recommend/manual", headers=headers, json={"ratings": _MANUAL_RATINGS})

    # 1 de los 2 candidatos del pool tenía vector
    assert any("emb=1/2" in record.getMessage() for record in caplog.records)


# ─── Mapa interactivo de vibras (/vibes/map) ────────────────────────────────


def _seed_vibe_map(with_titles: bool = True) -> None:
    """Dos movimientos (L2) adentro de un solo grupo (L1), con embedding."""
    assignments = [
        {
            "tmdb_id": 100 + index, "kind": "movie",
            "l1_cluster_id": 1, "l2_cluster_id": 1 if index < 3 else 2,
            "title": f"Peli {index}" if with_titles else "",
            "year": 1990 + index, "poster_path": f"http://img/{index}.jpg",
            "x": index / 10, "y": -index / 10,
        }
        for index in range(6)
    ]
    db.save_vibe_clusters(
        [
            {"level": 1, "cluster_id": 1, "label": "Cine negro", "sample_titles": [], "size": 6},
            {"level": 2, "cluster_id": 1, "label": "Neo-noir", "sample_titles": [], "size": 3},
            {"level": 2, "cluster_id": 2, "label": "Cine negro francés", "sample_titles": [], "size": 3},
        ],
        assignments,
    )
    db.save_title_embeddings(
        [(row["tmdb_id"], "movie", [float(index), float(index % 3), 1.0]) for index, row in enumerate(assignments)],
        vibes_clustering.EMBEDDING_MODEL,
    )


def test_vibes_map_is_public_and_labels_every_point_with_its_movement() -> None:
    _seed_vibe_map()

    body = client.get("/vibes/map").json()

    assert len(body["points"]) == 6
    assert {group["label"]: group["size"] for group in body["groups"]} == {"Cine negro": 6}
    assert {movement["label"] for movement in body["movements"]} == {"Neo-noir", "Cine negro francés"}
    point = body["points"][0]
    assert point["title"].startswith("Peli") and point["poster_path"]
    assert (point["x"], point["y"]) == (0.0, 0.0)
    # sin sesión no hay nada que resaltar
    assert all(not p["rated"] for p in body["points"])


def test_vibes_map_marks_the_titles_this_user_already_rated() -> None:
    _seed_vibe_map()
    headers = _auth_headers("mapper")
    client.post("/profile/rate", headers=headers, json={"title": "Peli 2", "rating": 4.5})

    body = client.get("/vibes/map", headers=headers).json()

    assert {point["title"] for point in body["points"] if point["rated"]} == {"Peli 2"}


def test_vibes_map_degrades_to_empty_without_a_clustering_run() -> None:
    """Base nueva (o deploy donde nunca corrió la Fase 4): pantalla vacía y
    honesta, no un 500."""
    body = client.get("/vibes/map").json()

    assert body == {"points": [], "groups": [], "movements": []}


def test_vibes_map_skips_rows_that_never_got_a_title() -> None:
    _seed_vibe_map(with_titles=False)

    assert client.get("/vibes/map").json()["points"] == []


def test_vibes_map_uses_precomputed_coordinates() -> None:
    _seed_vibe_map()

    points = client.get("/vibes/map").json()["points"]

    assert {(point["x"], point["y"]) for point in points} == {
        (index / 10, -index / 10) for index in range(6)
    }


def test_backfill_fills_the_titles_of_rows_clustered_before_the_map_existed(monkeypatch) -> None:
    from backend.app.main import _backfill_cluster_titles

    _seed_vibe_map(with_titles=False)
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        "backend.app.main.tmdb_client.fetch_title_by_id",
        lambda tmdb_id, kind: {
            "tmdb_id": tmdb_id, "title": f"Resuelta {tmdb_id}", "year": 2001,
            "kind": kind, "poster_path": None, "tags": [],
        },
    )

    result = _backfill_cluster_titles()

    assert result == {"rows_missing": 6, "rows_updated": 6}
    assert {point["title"] for point in client.get("/vibes/map").json()["points"]} == {
        f"Resuelta {identifier}" for identifier in range(100, 106)
    }
    # idempotente: una segunda corrida no tiene nada que hacer
    assert _backfill_cluster_titles() == {"rows_missing": 0, "rows_updated": 0}


# ─── "¿Qué vemos juntos?" (/recommend/together) ─────────────────────────────


def _friend_diary(ratings, extra_seen=None):
    return lambda username: (list(ratings), set(extra_seen or ()))


def _post_together(headers, friend_username="elamigo", **extra):
    return client.post(
        "/recommend/together",
        headers=headers,
        data={"friend_username": friend_username, **extra},
    )


def test_together_never_writes_the_friends_data_into_your_account(monkeypatch) -> None:
    """El requisito duro de la feature: los ratings del amigo son datos de otra
    persona y contaminarían el perfil de gusto del usuario para siempre."""
    headers = _auth_headers("togetherclean")
    user_id = db.get_user_by_username("togetherclean")["id"]
    _post_zip(headers)  # el usuario necesita historial propio para poder mergear
    before = {item["title"] for item in db.get_watched_items(user_id)}
    sessions_before = len(db.get_recommendation_history(user_id))

    saved_profiles: list[object] = []
    monkeypatch.setattr(
        "backend.app.main.db.save_taste_profile",
        lambda uid, profile: saved_profiles.append(profile),
    )
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        _friend_diary([RatedItem(title="Perfect Blue", rating=5, review="dark psychological")]),
    )

    response = _post_together(headers)

    assert response.status_code == 200
    assert {item["title"] for item in db.get_watched_items(user_id)} == before
    assert "Perfect Blue" not in before  # o sea que el assert de arriba prueba algo
    assert saved_profiles == [], "un /together no debe reescribir el taste_profile guardado"
    assert len(db.get_recommendation_history(user_id)) == sessions_before
    body = response.json()
    assert body["ephemeral"] is True
    assert body["session_id"] is None
    assert all(item["id"] < 0 for item in body["recommendations"])


def test_together_excludes_everything_either_of_them_saw(monkeypatch) -> None:
    headers = _auth_headers("togetherexclude")
    _post_zip(headers)
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        _friend_diary(
            [RatedItem(title="Perfect Blue", rating=5, review="dark psychological")],
            # visto sin puntuar: solo llega por extra_seen, no por los ratings
            extra_seen={"burning"},
        ),
    )

    titles = {item["title"] for item in _post_together(headers).json()["recommendations"]}

    assert titles, "la tanda no puede venir vacía"
    assert "Perfect Blue" not in titles
    assert "Burning" not in titles


def test_together_merges_both_histories_keeping_the_lower_rating(monkeypatch) -> None:
    """Para ver algo juntos manda el que menos lo disfrutó: si a uno le encantó
    y al otro no, ese gusto compartido no existe."""
    headers = _auth_headers("togethermerge")
    _post_zip(headers)  # deja "An Old Favorite" en 5
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        _friend_diary(
            [
                RatedItem(title="An Old Favorite", rating=1.5, review=""),
                RatedItem(title="Solo Del Amigo", rating=4.5, review="funny sharp"),
            ]
        ),
    )

    seen: dict[str, float] = {}
    real_recommend = main_module.recommend

    def spy(ratings, *args, **kwargs):
        seen.update({item.title: item.rating for item in ratings})
        return real_recommend(ratings, *args, **kwargs)

    monkeypatch.setattr("backend.app.main.recommend", spy)
    assert _post_together(headers).status_code == 200

    assert seen["An Old Favorite"] == 1.5  # el 5 del usuario pierde contra el 1.5 del amigo
    assert seen["Solo Del Amigo"] == 4.5   # y lo que solo vio uno entra igual


def test_together_needs_your_own_history_first(monkeypatch) -> None:
    headers = _auth_headers("togethernoprofile")
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        _friend_diary([RatedItem(title="Perfect Blue", rating=5, review="")]),
    )

    assert _post_together(headers).status_code == 400


def test_together_rejects_a_friend_with_no_ratings(monkeypatch) -> None:
    headers = _auth_headers("togethernofriendratings")
    _post_zip(headers)
    monkeypatch.setattr(
        letterboxd_scrape, "fetch_letterboxd_diary", _friend_diary([], extra_seen={"burning"})
    )

    response = _post_together(headers)

    assert response.status_code == 400
    assert "elamigo" in response.json()["detail"]


def test_together_surfaces_scrape_errors_in_the_requested_language(monkeypatch) -> None:
    headers = _auth_headers("togetherscrapefail")
    _post_zip(headers)

    def boom(username: str):
        raise letterboxd_scrape.ScrapeError("mensaje interno en español")

    monkeypatch.setattr(letterboxd_scrape, "fetch_letterboxd_diary", boom)

    response = client.post(
        "/recommend/together",
        headers={**headers, "Accept-Language": "en"},
        data={"friend_username": "nosuchuser"},
    )

    assert response.status_code == 400
    detail = response.json()["detail"]
    assert "nosuchuser" in detail
    assert "español" not in detail, "el mensaje al usuario sale de errors.msg, no del ScrapeError"


# ─── "¿Qué vemos juntos?" con usuario de Butaca (sin Letterboxd) ────────────


def test_allow_together_defaults_off_and_toggles(monkeypatch) -> None:
    headers = _auth_headers("toggleowner")

    me = client.get("/auth/me", headers=headers).json()
    assert me["allow_together"] is False

    response = client.put("/profile/allow-together", headers=headers, json={"allowed": True})
    assert response.status_code == 200
    assert response.json() == {"allow_together": True}
    assert client.get("/auth/me", headers=headers).json()["allow_together"] is True


def test_together_uses_a_butaca_friend_when_they_opted_in() -> None:
    # el amigo nunca usó Letterboxd: puntuó todo a mano en Butaca y activó el
    # toggle -- no debería hacer falta ningún scrape para que esto funcione
    friend_headers = _auth_headers("butacafriendok")
    client.post("/profile/rate", headers=friend_headers, json={"title": "Perfect Blue", "rating": 5})
    client.put("/profile/allow-together", headers=friend_headers, json={"allowed": True})

    headers = _auth_headers("butacauserok")
    _post_zip(headers)

    response = _post_together(headers, friend_username="butacafriendok")

    assert response.status_code == 200
    titles = {item["title"] for item in response.json()["recommendations"]}
    assert "Perfect Blue" not in titles  # ya lo vio el amigo, no puede volver como pick


def test_together_rejects_a_butaca_friend_who_did_not_opt_in() -> None:
    friend_headers = _auth_headers("butacafriendoff")
    client.post("/profile/rate", headers=friend_headers, json={"title": "Perfect Blue", "rating": 5})
    # sin activar el toggle

    headers = _auth_headers("butacauseroff")
    _post_zip(headers)

    response = _post_together(headers, friend_username="butacafriendoff")

    assert response.status_code == 400
    assert "butacafriendoff" in response.json()["detail"]


def test_together_rejects_your_own_butaca_username() -> None:
    headers = _auth_headers("togetherself")
    _post_zip(headers)

    response = _post_together(headers, friend_username="togetherself")

    assert response.status_code == 400


def test_together_falls_back_to_letterboxd_when_no_butaca_account_matches(monkeypatch) -> None:
    # username que no existe como cuenta de Butaca: tiene que seguir cayendo
    # al camino de siempre (scrape de Letterboxd), sin romper nada
    headers = _auth_headers("togetherfallback")
    _post_zip(headers)
    monkeypatch.setattr(
        letterboxd_scrape,
        "fetch_letterboxd_diary",
        _friend_diary([RatedItem(title="Perfect Blue", rating=5, review="")]),
    )

    response = _post_together(headers, friend_username="no_es_cuenta_de_butaca")

    assert response.status_code == 200


# ─── Auditoría 2026-12-28 ────────────────────────────────────────────────────


def test_zip_import_does_not_block_the_event_loop() -> None:
    """_finish_recommend bloquea varios segundos: adentro de un async def el
    servidor entero (health incluido) quedaba congelado mientras tanto."""
    import inspect

    from backend.app import main

    assert not inspect.iscoroutinefunction(main.recommend_titles_from_zip)


def test_unhandled_error_keeps_cors_headers(monkeypatch) -> None:
    def boom():
        raise RuntimeError("explotó")

    monkeypatch.setattr("backend.app.main.db.get_vibe_clusters", lambda **_kw: boom())

    response = client.get("/recommend/options", headers={"Origin": "https://butaca.xyz"})

    assert response.status_code == 500
    assert response.headers["access-control-allow-origin"] == "https://butaca.xyz"


def test_oversized_body_is_rejected_before_reading_it() -> None:
    response = client.post(
        "/recommend/zip", content=b"x", headers={"Content-Length": str(60 * 1024 * 1024)}
    )

    assert response.status_code == 413


def test_series_are_resolved_as_series(monkeypatch) -> None:
    """El id 1399 es Game of Thrones en /tv y otra cosa en /movie."""
    from backend.app import main, taste_profile
    from backend.app.models import RatedItem

    asked: list[tuple[int, str]] = []

    def fake_fetch(tmdb_id, kind="movie"):
        asked.append((tmdb_id, kind))
        return {"tmdb_id": tmdb_id, "kind": kind, "tags": ["epic"], "genres": [], "year": 2011}

    monkeypatch.setenv("TMDB_API_KEY", "fake")
    monkeypatch.setattr("backend.app.tmdb_client.fetch_title_by_id", fake_fetch)

    main._enrich_loved_ratings_with_genre_tags(
        [RatedItem(title="Game of Thrones", rating=5, tmdb_id=1399, kind="series")]
    )
    taste_profile.match_titles(
        [{"title": "Game of Thrones", "rating": 5, "tmdb_id": 1399, "kind": "series"}]
    )

    assert asked == [(1399, "series"), (1399, "series")]


def test_the_release_year_reaches_the_tmdb_search(monkeypatch) -> None:
    from backend.app import taste_profile

    asked: list[tuple] = []

    def fake_search(title, year=None):
        asked.append((title, year))
        return None

    monkeypatch.setattr("backend.app.tmdb_client.search_title", fake_search)

    taste_profile.resolve_title("Suspiria", year=1977)

    # con el año primero, y sin él solo si TMDb no la encuentra
    assert asked == [("Suspiria", 1977), ("Suspiria", None)]


def test_reimporting_replaces_rows_and_keeps_the_review() -> None:
    headers = _auth_headers("reimporta")
    user_id = db.get_user_by_username("reimporta")["id"]
    db.save_rated_items(user_id, [("Heat", 4.5, "perfecta", "2024-01-01", "import", 949, "movie", 1995)])
    for _ in range(3):
        db.save_rated_items(user_id, [("Heat", 5.0, "", "", "import", None, "movie", 1995)])

    with db.get_connection() as conn:
        rows = conn.execute("SELECT * FROM rated_items WHERE user_id = ?", (user_id,)).fetchall()
    assert len(rows) == 1
    item = client.get("/history/watched", headers=headers).json()["items"][0]
    assert (item["rating"], item["review"], item["watched_date"]) == (5.0, "perfecta", "2024-01-01")


def test_a_series_is_not_the_movie_with_the_same_name() -> None:
    headers = _auth_headers("fargo")
    user_id = db.get_user_by_username("fargo")["id"]
    db.save_rated_items(user_id, [("Fargo", 4.0, "", "", "import", None, "movie", 1996)])

    response = client.post(
        "/profile/rate", headers=headers,
        json={"title": "Fargo", "rating": 5, "tmdb_id": 60622, "kind": "series"},
    )

    assert response.json()["status"] == "saved"
    assert {(i["kind"], i["rating"]) for i in db.get_watched_items(user_id)} == {
        ("movie", 4.0), ("series", 5.0),
    }


def test_rating_something_keeps_the_profile_for_the_next_verdict() -> None:
    headers = _auth_headers("perfilvivo")
    user_id = db.get_user_by_username("perfilvivo")["id"]
    db.save_taste_profile(user_id, {"top_directors": [{"name": "Mann", "count": 3}]})

    client.post("/profile/rate", headers=headers, json={"title": "Heat", "rating": 5})

    assert db.get_taste_profile(user_id)["top_directors"][0]["name"] == "Mann"
    assert db.get_taste_profile(user_id, allow_stale=False) is None


def test_reimporting_the_watchlist_keeps_what_was_added_in_butaca() -> None:
    _auth_headers("quierover")
    user_id = db.get_user_by_username("quierover")["id"]
    db.save_watchlist_items(user_id, ["Vieja"])
    db.add_watchlist_item(user_id, "Perfect Days")

    db.save_watchlist_items(user_id, ["Nueva", "perfect days"])

    assert sorted(db.get_watchlist_items(user_id)) == ["Nueva", "Perfect Days"]


def test_new_picks_keep_advancing_after_a_hundred() -> None:
    _auth_headers("cienpicks")
    user_id = db.get_user_by_username("cienpicks")["id"]
    session_id = db.create_recommendation_session(user_id, "", "")
    pick = {"title": "X", "year": 2000, "kind": "movie", "why": "", "match_score": 80, "tags": []}
    db.save_recommendations(session_id, user_id, "", [{**pick, "title": f"X{n}"} for n in range(130)])

    assert db.count_recommended(user_id) == 130


def test_swipe_both_mixes_movies_and_series(monkeypatch) -> None:
    def fake_popular(kind, page):
        base = 0 if kind == "movie" else 10_000
        return [
            {"title": f"{kind} {base + page * 100 + n}", "year": 2020, "kind": kind, "tmdb_id": base + page * 100 + n}
            for n in range(20)
        ]

    monkeypatch.setenv("TMDB_API_KEY", "fake")
    monkeypatch.setattr("backend.app.main.tmdb_client.fetch_popular_titles", fake_popular)
    headers = _auth_headers("swipemix")

    batches = [
        client.get("/titles/swipe-batch?kind=both", headers=headers).json()["titles"] for _ in range(4)
    ]

    for batch in batches:
        assert {item["kind"] for item in batch} == {"movie", "series"}
    movies = [item["title"] for batch in batches for item in batch if item["kind"] == "movie"]
    # las 40 de las páginas 1 y 2, sin repetir ni saltear ninguna
    assert len(set(movies)) == 40
    assert set(movies) == {f"movie {page * 100 + n}" for page in (1, 2) for n in range(20)}


def test_llm_budget_per_user_degrades_to_the_engine_text(monkeypatch) -> None:
    from backend.app import main

    monkeypatch.setattr(main, "LLM_DAILY_LIMIT", 2)

    assert [main._llm_allowed(1), main._llm_allowed(1), main._llm_allowed(1)] == [True, True, False]
    assert main._llm_allowed(2)


def test_guest_can_delete_the_account_without_a_password() -> None:
    token = client.post("/auth/guest").json()["token"]
    headers = {"Authorization": f"Bearer {token}"}

    assert client.request("DELETE", "/auth/account", headers=headers, json={}).status_code == 204
    assert client.get("/auth/me", headers=headers).status_code == 401


def test_a_registered_user_still_needs_the_password_to_delete_the_account() -> None:
    headers = _auth_headers("noborrar")

    assert client.request("DELETE", "/auth/account", headers=headers, json={}).status_code == 401


def test_friend_without_permission_falls_back_to_the_public_diary(monkeypatch) -> None:
    from backend.app.models import RatedItem

    _auth_headers("mismonombre")
    headers = _auth_headers("elquepide")
    user_id = db.get_user_by_username("elquepide")["id"]
    db.save_rated_items(user_id, [("Heat", 5.0, "", "", "star", None)])
    monkeypatch.setattr(
        "backend.app.main.letterboxd_scrape.fetch_letterboxd_diary",
        lambda name: ([RatedItem(title="Collateral", rating=5)], set()),
    )

    response = client.post(
        "/recommend/together", headers=headers, data={"friend_username": "mismonombre"}
    )

    assert response.status_code == 200


def test_usernames_that_only_look_different_are_rejected() -> None:
    for username in ("   ", "victima ", "vic\u200btima"):
        response = client.post(
            "/auth/register",
            json={"username": username, "password": "supersecreta", "email": "a@b.com"},
        )
        assert response.status_code == 422


def test_seen_but_unrated_titles_stay_excluded_after_the_import(monkeypatch) -> None:
    """watched.csv se usaba solo en el request del import: "Mi perfil" después
    recomendaba películas marcadas como vistas (6 de 6 en la auditoría)."""
    monkeypatch.setattr("backend.app.main.catalog.CATALOG", [
        {"title": title, "year": 2020, "kind": "movie", "tags": ["dark", "psychological"]}
        for title in ("Vista Sin Puntuar", "Nunca Vista")
    ])
    headers = _auth_headers("vistas")
    rows = "".join(f"Vieja {n},5,dark psychological\n" for n in range(12))
    _post_zip(headers, zip_files={
        "ratings.csv": "Name,Rating,Review\n" + rows,
        "watched.csv": "Date,Name,Year,Letterboxd URI\n2024,Vista Sin Puntuar,2020,u\n",
    })

    picks = client.post("/recommend/profile", headers=headers, json={"refine": False}).json()

    assert [item["title"] for item in picks["recommendations"]] == ["Nunca Vista"]


def test_a_varied_watchlist_does_not_cancel_not_interested(monkeypatch) -> None:
    from collections import Counter

    captured = {}
    real = main_module.recommend

    def spy(*args, **kwargs):
        captured.setdefault("preferred", kwargs.get("preferred_tags"))
        return real(*args, **kwargs)

    monkeypatch.setattr(main_module, "recommend", spy)
    monkeypatch.setattr(main_module, "_watchlist_preference_tags", lambda _u: Counter(animated=5, dark=3))
    monkeypatch.setattr(main_module.db, "get_feedback_signals", lambda _u: {
        "seen_titles": [], "interested": [],
        "not_interested": [{"title": f"Anime {n}", "tags": ["animated"]} for n in range(3)],
    })

    client.post("/recommend/manual", headers=_auth_headers("rechaza"), json={"ratings": _MANUAL_RATINGS, "refine": False})

    assert captured["preferred"]["dark"] == 3
    assert captured["preferred"]["animated"] == 0


def test_weekly_picks_survive_a_restart(monkeypatch) -> None:
    from backend.app import tmdb_client

    monkeypatch.setenv("TMDB_API_KEY", "fake")
    first = [{"title": f"Semana {n}", "year": 2020, "kind": "movie", "tags": ["dark"], "tmdb_id": n} for n in range(5)]
    db.save_weekly_picks(tmdb_client.iso_week_key(), first)
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()  # proceso recién arrancado, y sin red

    response = client.get("/weekly")

    assert {item["title"] for item in response.json()["recommendations"]} == {p["title"] for p in first}
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()
