from urllib.error import URLError
import io
import threading
import time
from urllib.error import HTTPError

import pytest

from backend.app import tmdb_client


@pytest.fixture(autouse=True)
def clear_tmdb_cache() -> None:
    tmdb_client._DISCOVER_CACHE.clear()
    tmdb_client._SEARCH_CACHE.clear()
    tmdb_client._TASTE_CREDITS_CACHE.clear()
    tmdb_client._PERSON_CACHE.clear()
    tmdb_client._PERSONALIZED_CACHE.clear()
    tmdb_client._WATCH_PROVIDERS_CACHE.clear()
    tmdb_client._KEYWORDS_CACHE.clear()
    tmdb_client._CERTIFICATION_CACHE.clear()
    tmdb_client._TITLE_BY_ID_CACHE.clear()
    tmdb_client._KEYWORD_ID_CACHE.clear()
    tmdb_client._OPTION_CACHE.clear()


def test_fetch_candidates_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_candidates("funny")


def test_fetch_candidates_maps_genres_and_overview_to_tags(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {
            "results": [
                {
                    "title": "Fake Thriller",
                    "release_date": "2020-05-01",
                    "genre_ids": [53],  # Thriller -> psychological, dark
                    "overview": "A slow and quiet character study.",
                    "poster_path": "/poster123.jpg",
                    "backdrop_path": "/backdrop456.jpg",
                    "vote_average": 8.1,
                },
                {
                    "title": "No Year",
                    "release_date": "",
                    "genre_ids": [28],
                    "overview": "",
                },
                {
                    "title": "No Tags At All",
                    "release_date": "2019-01-01",
                    "genre_ids": [99],  # Documentary -> no mapped tags
                    "overview": "",
                },
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    candidates = tmdb_client.fetch_candidates("funny", pages=1)

    # movie-shaped fixture also gets sent through the TV discover call, but
    # it has no "name"/"first_air_date" so it maps to nothing there.
    assert len(candidates) == 1
    item = candidates[0]
    assert item["title"] == "Fake Thriller"
    assert item["year"] == 2020
    assert item["kind"] == "movie"
    assert item["genres"] == ["Thriller"]
    assert {"psychological", "dark", "slow", "quiet", "melancholic", "intimate"} <= set(
        item["tags"]
    )
    assert item["poster_path"] == "https://image.tmdb.org/t/p/w500/poster123.jpg"
    assert item["backdrop_path"] == "https://image.tmdb.org/t/p/w780/backdrop456.jpg"
    assert item["vote_average"] == 8.1
    assert len(calls) == 2
    assert "discover/movie" in calls[0] and "with_genres=35" in calls[0]  # "funny" -> Comedy
    assert "discover/tv" in calls[1] and "with_genres=35" in calls[1]


def test_fetch_candidates_includes_series_from_tv_discover(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "discover/tv" in url:
            return {
                "results": [
                    {
                        "name": "Fake Prestige Drama",
                        "first_air_date": "2021-03-01",
                        "genre_ids": [18],  # Drama -> character
                        "overview": "",
                        "poster_path": "/tvposter.jpg",
                        "vote_average": 8.5,
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    candidates = tmdb_client.fetch_candidates("funny", pages=1)

    assert len(candidates) == 1
    item = candidates[0]
    assert item["title"] == "Fake Prestige Drama"
    assert item["year"] == 2021
    assert item["kind"] == "series"
    assert item["tags"] == ["character"]
    assert item["poster_path"] == "https://image.tmdb.org/t/p/w500/tvposter.jpg"


def test_fetch_candidates_reuses_cached_pages_until_ttl_expires(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "discover/tv" in url:
            return {
                "results": [
                    {
                        "name": "Cached Show",
                        "first_air_date": "2021-03-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {
            "results": [
                {
                    "title": "Cached Movie",
                    "release_date": "2020-05-01",
                    "genre_ids": [53],
                    "overview": "dark and slow",
                }
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "_now_monotonic", lambda: 100.0)

    first = tmdb_client.fetch_candidates("funny", pages=1)
    second = tmdb_client.fetch_candidates("funny", pages=1)

    assert first == second
    assert len(calls) == 2


def test_fetch_candidates_refreshes_after_ttl(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []
    times = iter([100.0, 100.0, 401.0, 401.0, 401.0, 401.0])

    def fake_now() -> float:
        return next(times)

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "discover/tv" in url:
            return {
                "results": [
                    {
                        "name": f"Show {len(calls)}",
                        "first_air_date": "2021-03-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {
            "results": [
                {
                    "title": f"Movie {len(calls)}",
                    "release_date": "2020-05-01",
                    "genre_ids": [53],
                    "overview": "dark and slow",
                }
            ]
        }

    monkeypatch.setattr(tmdb_client, "_now_monotonic", fake_now)
    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "CACHE_TTL_SECONDS", 300)

    first = tmdb_client.fetch_candidates("funny", pages=1)
    second = tmdb_client.fetch_candidates("funny", pages=1)

    assert len(calls) == 4
    assert first != second


def _fake_option_get_json(genre_calls: list[str], keyword_calls: list[str], discover_results: dict):
    # url router para las 3 clases de request que emite
    # fetch_candidates_for_options: /search/keyword (resuelve nombre -> id),
    # /discover/movie y /discover/tv (una por opción y por kind).
    def fake_get_json(url: str) -> dict:
        if "search/keyword" in url:
            keyword_calls.append(url)
            # el nombre de la keyword viaja como "query=..." en la url
            query = url.split("query=")[1].split("&")[0]
            return {"results": [{"id": abs(hash(query)) % 10_000, "name": urllib_unquote(query)}]}
        genre_calls.append(url)
        return discover_results.get(url.split("?")[0], {"results": []})

    return fake_get_json


def urllib_unquote(text: str) -> str:
    import urllib.parse

    return urllib.parse.unquote_plus(text)


def test_fetch_candidates_for_options_stamps_option_tags(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    genre_calls: list[str] = []
    keyword_calls: list[str] = []
    discover_results = {
        "https://api.themoviedb.org/3/discover/movie": {
            "results": [
                {
                    "id": 1,
                    "title": "Tenet",
                    "release_date": "2020-08-26",
                    "genre_ids": [],
                    "overview": "",
                }
            ]
        }
    }
    monkeypatch.setattr(
        tmdb_client, "_get_json", _fake_option_get_json(genre_calls, keyword_calls, discover_results)
    )

    candidates = tmdb_client.fetch_candidates_for_options(["mindbender"], kind_filter="movie")

    assert len(candidates) == 1
    assert candidates[0]["title"] == "Tenet"
    # sin esto el candidato se hubiera descartado en _map_result: género y
    # overview vacíos no aportan ningún tag por su cuenta
    assert "mind-bending" in candidates[0]["tags"]
    assert any("with_keywords=" in url for url in genre_calls)
    assert "with_genres=" not in genre_calls[0]


def test_fetch_candidates_for_options_never_combines_options_in_one_request(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    genre_calls: list[str] = []
    keyword_calls: list[str] = []
    monkeypatch.setattr(
        tmdb_client, "_get_json", _fake_option_get_json(genre_calls, keyword_calls, {})
    )

    tmdb_client.fetch_candidates_for_options(["action", "romance"], kind_filter="movie")

    # 2 opciones elegidas, kind_filter="movie" -> exactamente 2 requests a
    # discover/movie, nunca with_genres=28|10749 combinando las dos
    movie_calls = [url for url in genre_calls if "discover/movie" in url]
    assert len(movie_calls) == 2
    for url in movie_calls:
        assert "with_genres=28" in url or "with_genres=10749" in url
        assert not ("with_genres=28" in url and "with_genres=10749" in url)


def test_fetch_candidates_for_options_one_request_per_option_and_kind(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    genre_calls: list[str] = []
    keyword_calls: list[str] = []
    monkeypatch.setattr(
        tmdb_client, "_get_json", _fake_option_get_json(genre_calls, keyword_calls, {})
    )

    tmdb_client.fetch_candidates_for_options(["action"], kind_filter="both")

    # "action" tiene movie_genres Y tv_genres -> 1 request a cada discover
    assert sum("discover/movie" in url for url in genre_calls) == 1
    assert sum("discover/tv" in url for url in genre_calls) == 1


def test_fetch_candidates_for_options_skips_unknown_keys(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", lambda url: {"results": []})

    assert tmdb_client.fetch_candidates_for_options(["not-a-real-option"]) == []


def test_resolve_keyword_id_caches(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": [{"id": 42, "name": "heist"}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    first = tmdb_client._resolve_keyword_id("heist")
    second = tmdb_client._resolve_keyword_id("heist")

    assert first == 42
    assert second == 42
    assert len(calls) == 1


def test_resolve_keyword_id_returns_none_on_miss(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", lambda url: {"results": []})

    assert tmdb_client._resolve_keyword_id("not a real keyword") is None


def test_map_result_reads_tv_fields_when_kind_is_series() -> None:
    mapped = tmdb_client._map_result(
        {
            "name": "Fake Show",
            "first_air_date": "2019-01-01",
            "genre_ids": [10765],  # Sci-Fi & Fantasy
            "overview": "",
        },
        kind="series",
        genre_tag_map=tmdb_client.TV_GENRE_ID_TAG_MAP,
    )

    assert mapped is not None
    assert mapped["kind"] == "series"
    assert mapped["year"] == 2019
    assert mapped["genres"] == ["Ciencia ficción y fantasía"]
    assert {"stylized", "mysterious"} <= set(mapped["tags"])


def test_map_result_handles_missing_images() -> None:
    mapped = tmdb_client._map_result(
        {
            "title": "No Poster",
            "release_date": "2018-01-01",
            "genre_ids": [53],
            "overview": "",
        }
    )

    assert mapped is not None
    assert mapped["poster_path"] is None
    assert mapped["backdrop_path"] is None


def test_map_result_captures_tmdb_id() -> None:
    mapped = tmdb_client._map_result(
        {
            "id": 12345,
            "title": "Has Id",
            "release_date": "2018-01-01",
            "genre_ids": [53],
            "overview": "",
        }
    )

    assert mapped is not None
    assert mapped["tmdb_id"] == 12345


def test_get_json_wraps_network_errors(monkeypatch) -> None:
    def raise_url_error(*args, **kwargs):
        raise URLError("boom")

    monkeypatch.setattr(tmdb_client.urllib.request, "urlopen", raise_url_error)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client._get_json("https://api.themoviedb.org/3/discover/movie")


def test_fetch_credits_sorts_by_order_and_limits(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/movie/42/credits" in url
        return {
            "cast": [
                {"name": "Second", "character": "B", "order": 1, "profile_path": "/b.jpg"},
                {"name": "First", "character": "A", "order": 0, "profile_path": None},
                {"name": "", "character": "no name", "order": 2},
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    cast = tmdb_client.fetch_credits(42, kind="movie", limit=2)

    assert [c["name"] for c in cast] == ["First", "Second"]
    assert cast[1]["profile_path"] == "https://image.tmdb.org/t/p/w185/b.jpg"


def test_fetch_trailer_key_prefers_official_youtube_trailer(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/tv/7/videos" in url
        return {
            "results": [
                {"site": "YouTube", "type": "Trailer", "key": "unofficial", "official": False},
                {"site": "YouTube", "type": "Trailer", "key": "official", "official": True},
                {"site": "Vimeo", "type": "Trailer", "key": "ignored"},
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    assert tmdb_client.fetch_trailer_key(7, kind="series") == "official"


def test_fetch_trailer_key_returns_none_when_no_trailer(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", lambda url: {"results": []})

    assert tmdb_client.fetch_trailer_key(1) is None


def test_search_title_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.search_title("Anything")


def test_search_title_matches_movie_first(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "search/movie" in url
        return {
            "results": [
                {
                    "id": 99,
                    "title": "Fake Drama",
                    "release_date": "2015-06-01",
                    "genre_ids": [18, 53],
                }
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    match = tmdb_client.search_title("fake drama")

    assert match == {
        "tmdb_id": 99,
        "title": "Fake Drama",
        "year": 2015,
        "kind": "movie",
        "genres": ["Drama", "Thriller"],
        "tags": ["character", "dark", "psychological"],
        "poster_path": None,
        "backdrop_path": None,
        "overview": "",
        "vote_average": None,
    }


def test_search_title_falls_back_to_tv_when_no_movie_match(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "search/movie" in url:
            return {"results": []}
        assert "search/tv" in url
        return {
            "results": [
                {"id": 7, "name": "Fake Show", "first_air_date": "2010-01-01", "genre_ids": [35]}
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    match = tmdb_client.search_title("fake show")

    assert match is not None
    assert match["kind"] == "series"
    assert match["genres"] == ["Comedia"]


def test_search_title_caches_result(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": [{"id": 1, "title": "X", "release_date": "2000-01-01", "genre_ids": []}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    tmdb_client.search_title("X")
    tmdb_client.search_title("x")  # case-insensitive cache hit

    assert len(calls) == 1


def test_search_title_with_year_pins_the_release_year(monkeypatch) -> None:
    # regresión: "Toy Story" sin año resolvía al Toy Story 5 en cartelera
    # (results[0] ordena por popularidad) en vez de la película de 1995
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    urls: list[str] = []

    def fake_get_json(url: str) -> dict:
        urls.append(url)
        assert "primary_release_year=1995" in url
        return {
            "results": [
                {"id": 862, "title": "Toy Story", "release_date": "1995-11-22", "genre_ids": [16]}
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    match = tmdb_client.search_title("Toy Story", 1995)

    assert match is not None
    assert match["tmdb_id"] == 862
    assert match["year"] == 1995
    # el año participa de la cache key: la misma búsqueda sin año no debe
    # pisar ni reusar la entrada con año
    tmdb_client.search_title("Toy Story", 1995)
    assert len(urls) == 1


def test_fetch_title_by_id_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_title_by_id(769)


def test_fetch_title_by_id_resolves_by_id_no_search(monkeypatch) -> None:
    # tmdb:movieId del RSS de username: se resuelve por id directo, nunca
    # golpea /search — mismo shape de retorno que search_title
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/movie/769" in url
        assert "search" not in url
        return {
            "id": 769,
            "title": "GoodFellas",
            "release_date": "1990-09-19",
            "genres": [{"id": 18, "name": "Drama"}, {"id": 80, "name": "Crime"}],
            "poster_path": None,
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    match = tmdb_client.fetch_title_by_id(769)

    assert match == {
        "tmdb_id": 769,
        "title": "GoodFellas",
        "year": 1990,
        "kind": "movie",
        "genres": ["Crimen", "Drama"],
        "tags": ["character", "dark", "psychological"],
        "poster_path": None,
        "backdrop_path": None,
        "overview": "",
        "vote_average": None,
        "vote_count": 0,
        "runtime": None,
    }


def test_fetch_title_by_id_caches_result(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"id": 1, "title": "X", "release_date": "2000-01-01", "genres": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    tmdb_client.fetch_title_by_id(1)
    tmdb_client.fetch_title_by_id(1)

    assert len(calls) == 1


def test_fetch_title_by_id_propagates_transient_tmdb_error(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def boom(url: str) -> dict:
        raise tmdb_client.TmdbError("404")

    monkeypatch.setattr(tmdb_client, "_get_json", boom)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_title_by_id(999999)


def test_fetch_title_by_id_caches_only_explicit_404_as_missing(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls = 0

    def missing(_url: str) -> dict:
        nonlocal calls
        calls += 1
        error = HTTPError("https://tmdb.test", 404, "not found", {}, io.BytesIO())
        raise tmdb_client.TmdbError("not found") from error

    monkeypatch.setattr(tmdb_client, "_get_json", missing)

    assert tmdb_client.fetch_title_by_id(999999) is None
    assert tmdb_client.fetch_title_by_id(999999) is None
    assert calls == 1


def test_fetch_similar_titles_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_similar_titles(569094)


def test_fetch_similar_titles_prefers_recommendations_over_similar(monkeypatch) -> None:
    # /similar matchea por keywords/géneros y devuelve cualquier cosa: para
    # "The Gentlemen" traía "Stuart Little" (reportado por Matías con captura,
    # 2026-07-31). /recommendations sale del comportamiento real de usuarios.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    called: list[str] = []

    def fake_get_json(url: str) -> dict:
        called.append(url)
        return {
            "results": [
                {"id": 1, "title": "Tagged Movie", "release_date": "2020-01-01", "genre_ids": [28]},
                {"id": 2, "title": "No Genres", "release_date": "2020-01-01", "genre_ids": []},
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    similar = tmdb_client.fetch_similar_titles(569094)

    assert "/movie/569094/recommendations" in called[0]
    assert not any("/similar" in url for url in called)  # no hizo falta el fallback
    assert [item["title"] for item in similar] == ["Tagged Movie"]  # filtra los sin tags


def test_fetch_similar_titles_falls_back_to_similar_when_recommendations_is_empty(
    monkeypatch,
) -> None:
    # títulos muy nuevos o de nicho no tienen /recommendations todavía
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "/recommendations" in url:
            return {"results": []}
        return {
            "results": [
                {"id": 9, "title": "From Similar", "release_date": "2020-01-01", "genre_ids": [28]}
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    similar = tmdb_client.fetch_similar_titles(1)

    assert [item["title"] for item in similar] == ["From Similar"]


def test_fetch_similar_titles_caps_at_the_limit(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: {
            "results": [
                {"id": i, "title": f"Movie {i}", "release_date": "2020-01-01", "genre_ids": [28]}
                for i in range(tmdb_client.SIMILAR_TITLES_LIMIT + 10)
            ]
        },
    )

    similar = tmdb_client.fetch_similar_titles(1)

    assert len(similar) == tmdb_client.SIMILAR_TITLES_LIMIT


def test_resolve_person_id_defaults_to_first_result_sorted_by_popularity(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "search/person" in url
        return {
            "results": [
                {"id": 1, "name": "James Smith", "known_for_department": "Acting", "popularity": 5.0},
                {"id": 2, "name": "James Smith", "known_for_department": "Directing", "popularity": 1.0},
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    assert tmdb_client._resolve_person_id("James Smith") == 1


def test_resolve_person_id_filters_by_expected_department(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: {
            "results": [
                {"id": 1, "name": "James Smith", "known_for_department": "Acting", "popularity": 5.0},
                {"id": 2, "name": "James Smith", "known_for_department": "Directing", "popularity": 1.0},
            ]
        },
    )

    assert tmdb_client._resolve_person_id("James Smith", expected_department="Directing") == 2


def test_resolve_person_id_caches_result(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": [{"id": 42, "known_for_department": "Directing", "popularity": 1.0}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    tmdb_client._resolve_person_id("Some Director")
    tmdb_client._resolve_person_id("some director")  # case-insensitive cache hit

    assert len(calls) == 1


def test_fetch_personalized_candidates_biases_movie_discover_by_profile(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "search/person" in url:
            return {"results": [{"id": 525, "known_for_department": "Directing", "popularity": 9.9}]}
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": 1,
                        "title": "Profile Movie",
                        "release_date": "2010-01-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(
        tmdb_client, "fetch_taste_credits", lambda tmdb_id, kind="movie": {"director": "A Director", "actors": []}
    )

    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 10.0}],
        "decade_breakdown": [{"decade": 2010, "count": 3}],
        "top_directors": [{"name": "A Director", "count": 2}],
        "top_actors": [],
    }

    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie")

    movie_call = next(url for url in calls if "discover/movie" in url)
    assert "with_genres=18" in movie_call  # Drama -> 18
    assert "with_people=525" in movie_call
    assert "primary_release_date.gte=2000-01-01" in movie_call
    assert "primary_release_date.lte=2029-12-31" in movie_call

    profile_movie = next(c for c in candidates if c["title"] == "Profile Movie")
    assert profile_movie["_source"] == "profile"
    assert profile_movie["director"] == "A Director"


def test_fetch_personalized_candidates_adds_people_only_pass_for_director_matches(monkeypatch) -> None:
    # el pool género+persona (OR) puede no traer ni una película del director
    # favorito; esta pasada extra, solo con with_people, existe justamente
    # para que el bonus de director en recommend() deje de ser un premio raro.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "search/person" in url:
            return {"results": [{"id": 525, "known_for_department": "Directing", "popularity": 9.9}]}
        if "discover/movie" in url:
            if "with_genres" in url:
                return {
                    "results": [
                        {"id": 1, "title": "Genre Movie", "release_date": "2010-01-01", "genre_ids": [18], "overview": ""}
                    ]
                }
            return {
                "results": [
                    {"id": 2, "title": "Director Movie", "release_date": "2010-01-01", "genre_ids": [18], "overview": ""}
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    def fake_credits(tmdb_id: int, kind: str = "movie") -> dict:
        if tmdb_id == 2:
            return {"director": "A Director", "actors": []}
        return {"director": None, "actors": []}

    monkeypatch.setattr(tmdb_client, "fetch_taste_credits", fake_credits)

    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 10.0}],
        "decade_breakdown": [{"decade": 2010, "count": 3}],
        "top_directors": [{"name": "A Director", "count": 2}],
        "top_actors": [],
    }

    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie")

    movie_calls = [url for url in calls if "discover/movie" in url]
    people_only_calls = [url for url in movie_calls if "with_people" in url and "with_genres" not in url]
    # la pasada people-only existe, separada de género+exploration. Se queda en
    # UNA página a propósito: es angosta (todo lo del director/actor), se agota
    # enseguida, y la que pagina en profundidad es la de solo-género.
    assert len(people_only_calls) == 1

    director_movie = next(c for c in candidates if c["title"] == "Director Movie")
    assert director_movie["director"] == "A Director"


def _profile_movie_fake_get_json(calls: list[str]):
    """Fake _get_json compartido por los tests de enriquecimiento con keywords:
    un solo candidato movie (género 18 -> tag "character")."""

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "search/person" in url:
            return {"results": []}
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": 1,
                        "title": "Profile Movie",
                        "release_date": "2010-01-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    return fake_get_json


_KEYWORD_PROFILE = {
    "genre_breakdown": [{"genre": "Drama", "weight": 10.0}],
    "decade_breakdown": [{"decade": 2010, "count": 3}],
    "top_directors": [],
    "top_actors": [],
}


def test_fetch_personalized_candidates_folds_keyword_tags_into_movie_candidates(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", _profile_movie_fake_get_json([]))
    monkeypatch.setattr(
        tmdb_client, "fetch_taste_credits", lambda tmdb_id, kind="movie": {"director": None, "actors": []}
    )
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["heist"])

    candidates = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="movie")

    movie = next(c for c in candidates if c["title"] == "Profile Movie")
    assert "heist" in movie["tags"]
    # el tag de género no se pierde: los keywords se suman, no reemplazan
    assert "character" in movie["tags"]


def test_fetch_personalized_candidates_keeps_keyword_tags_when_credits_fail(monkeypatch) -> None:
    # credits y keywords son independientes: un TmdbError en credits no puede
    # saltear el enriquecimiento por keywords del mismo item.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", _profile_movie_fake_get_json([]))

    def boom(tmdb_id, kind="movie"):
        raise tmdb_client.TmdbError("credits caidos")

    monkeypatch.setattr(tmdb_client, "fetch_taste_credits", boom)
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["revenge"])

    candidates = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="movie")

    movie = next(c for c in candidates if c["title"] == "Profile Movie")
    assert "director" not in movie
    assert "revenge" in movie["tags"]


def test_fetch_personalized_candidates_enriches_series_keyword_tags(monkeypatch) -> None:
    # las series no reciben credits (with_people no anda en /discover/tv) pero
    # sí keywords — este es su único enriquecimiento por item.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "discover/tv" in url:
            return {
                "results": [
                    {
                        "id": 7,
                        "name": "Profile Series",
                        "first_air_date": "2015-01-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["dystopia"])

    candidates = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="series")

    series = next(c for c in candidates if c["title"] == "Profile Series")
    assert "dystopian" in series["tags"]


def test_keyword_enrichment_does_not_poison_the_personalized_cache(monkeypatch) -> None:
    # _PERSONALIZED_CACHE guarda los items PRE-enriquecimiento, y _clone_items es
    # una copia shallow: item["tags"] es el mismo objeto lista que el cacheado.
    # Un .append() acá acumularía tags en cada request servido desde ese cache.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", _profile_movie_fake_get_json([]))
    monkeypatch.setattr(
        tmdb_client, "fetch_taste_credits", lambda tmdb_id, kind="movie": {"director": None, "actors": []}
    )
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["heist"])
    # tiempo congelado -> el cache de 5 min es un hit garantizado en la 2da vuelta
    monkeypatch.setattr(tmdb_client, "_now_monotonic", lambda: 100.0)

    first = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="movie")
    second = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="movie")

    tags_first = next(c for c in first if c["title"] == "Profile Movie")["tags"]
    tags_second = next(c for c in second if c["title"] == "Profile Movie")["tags"]
    assert tags_first == tags_second
    assert tags_second.count("heist") == 1


def test_fetch_personalized_candidates_skips_with_people_for_series(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        if "search/person" in url:
            return {"results": [{"id": 525, "known_for_department": "Acting", "popularity": 9.9}]}
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 10.0}],
        "decade_breakdown": [],
        "top_directors": [],
        "top_actors": [{"name": "Some Actor", "count": 2}],
    }

    tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="series")

    tv_call = next(url for url in calls if "discover/tv" in url)
    assert "with_people" not in tv_call


def test_fetch_personalized_candidates_enriches_exploration_keyword_tags(monkeypatch) -> None:
    # la exploration antes no recibía ningún enriquecimiento por keywords, así
    # que nunca competía en igualdad de condiciones con profile/series.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": 1,
                        "title": "Explore Movie",
                        "release_date": "2020-01-01",
                        "genre_ids": [28],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["heist"])

    profile = {"genre_breakdown": [], "decade_breakdown": [], "top_directors": [], "top_actors": []}
    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="both")

    movie = next(c for c in candidates if c["title"] == "Explore Movie")
    assert movie["_source"] == "exploration"
    assert "heist" in movie["tags"]


def test_fetch_personalized_candidates_enriches_exploration_series_past_the_movie_cap(monkeypatch) -> None:
    # fetch_candidates devuelve "movies + series" (movies siempre primero): si
    # el cap se aplicaba sobre la lista combinada, >= CREDITS_ENRICH_CAP movies
    # de exploration dejaban a las series de exploration siempre sin
    # enriquecer. Regresión de eso.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": i,
                        "title": f"Explore Movie {i}",
                        "release_date": "2020-01-01",
                        "genre_ids": [28],
                        "overview": "",
                    }
                    for i in range(tmdb_client.CREDITS_ENRICH_CAP)
                ]
            }
        if "discover/tv" in url:
            return {
                "results": [
                    {
                        "id": 999,
                        "name": "Explore Series",
                        "first_air_date": "2015-01-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "fetch_keywords", lambda tmdb_id, kind="movie": ["dystopia"])

    profile = {"genre_breakdown": [], "decade_breakdown": [], "top_directors": [], "top_actors": []}
    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="both")

    series = next(c for c in candidates if c["title"] == "Explore Series")
    assert series["_source"] == "exploration"
    assert "dystopian" in series["tags"]


def test_fetch_personalized_candidates_enriches_items_concurrently_and_keeps_order(monkeypatch) -> None:
    # el enriquecimiento corre en un ThreadPoolExecutor por pool: tiene que
    # solaparse (secuencial => peak siempre 1) sin cambiar el orden del pool.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    movies = [
        {"id": i, "title": f"M{i}", "release_date": "2010-01-01", "genre_ids": [18], "overview": ""}
        for i in range(6)
    ]
    monkeypatch.setattr(
        tmdb_client, "_get_json", lambda url: {"results": movies if "discover/movie" in url else []}
    )
    monkeypatch.setattr(
        tmdb_client, "fetch_taste_credits", lambda tmdb_id, kind="movie": {"director": None, "actors": []}
    )
    lock, active, peak = threading.Lock(), [0], [0]

    def fake_keywords(tmdb_id, kind="movie"):
        with lock:
            active[0] += 1
            peak[0] = max(peak[0], active[0])
        time.sleep(0.02)
        with lock:
            active[0] -= 1
        return []

    monkeypatch.setattr(tmdb_client, "fetch_keywords", fake_keywords)

    candidates = tmdb_client.fetch_personalized_candidates(_KEYWORD_PROFILE, mood="", kind_filter="movie")

    assert peak[0] >= 2
    assert [c["title"] for c in candidates[:6]] == [f"M{i}" for i in range(6)]


def test_fetch_personalized_candidates_falls_back_to_exploration_only_when_profile_has_no_signal(
    monkeypatch,
) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": 1,
                        "title": "Explore Movie",
                        "release_date": "2020-01-01",
                        "genre_ids": [28],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    profile = {"genre_breakdown": [], "decade_breakdown": [], "top_directors": [], "top_actors": []}
    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="both")

    assert candidates
    assert all(c["_source"] == "exploration" for c in candidates)


def test_fetch_personalized_candidates_dedupes_profile_and_exploration_overlap(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        if "search/person" in url:
            return {"results": []}
        if "discover/movie" in url:
            return {
                "results": [
                    {
                        "id": 1,
                        "title": "Same Movie",
                        "release_date": "2015-01-01",
                        "genre_ids": [18],
                        "overview": "",
                    }
                ]
            }
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(
        tmdb_client, "fetch_taste_credits", lambda tmdb_id, kind="movie": {"director": None, "actors": []}
    )

    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 5.0}],
        "decade_breakdown": [],
        "top_directors": [],
        "top_actors": [],
    }
    candidates = tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie")

    titles = [c["title"] for c in candidates]
    assert titles.count("Same Movie") == 1
    assert candidates[0]["_source"] == "profile"  # profile copy wins over the exploration duplicate


def test_fetch_personalized_candidates_caches_profile_discover_page(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "_now_monotonic", lambda: 100.0)

    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 5.0}],
        "decade_breakdown": [],
        "top_directors": [],
        "top_actors": [],
    }

    tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie")
    calls_after_first = len(calls)
    tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie")

    # both the profile-biased discover call (this module's own cache) and the
    # exploration slice (fetch_candidates -> its own _DISCOVER_CACHE) hit
    # cache on the second call with the same profile/mood/kind_filter
    assert len(calls) == calls_after_first


def test_fetch_taste_credits_extracts_director_and_top_cast(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/movie/42/credits" in url
        return {
            "crew": [
                {"job": "Producer", "name": "Someone Else"},
                {"job": "Director", "name": "The Director", "id": 7},
            ],
            "cast": [
                {"name": "Third", "order": 2},
                {"name": "First", "order": 0},
                {"name": "Second", "order": 1},
                {"name": "Fourth", "order": 3},
            ],
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    credits = tmdb_client.fetch_taste_credits(42, kind="movie")

    assert credits == {
        "director": "The Director",
        "actors": ["First", "Second", "Third"],
        "person_ids": {"The Director": 7},
    }


def test_fetch_keywords_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_keywords(42)


def test_fetch_keywords_reads_movie_keywords_field(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/movie/42/keywords" in url
        return {"id": 42, "keywords": [{"id": 1, "name": "heist"}, {"id": 2, "name": "revenge"}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    assert tmdb_client.fetch_keywords(42, kind="movie") == ["heist", "revenge"]


def test_fetch_keywords_reads_series_results_field(monkeypatch) -> None:
    # /movie/{id}/keywords devuelve el array bajo "keywords" y /tv/{id}/keywords
    # bajo "results": misma ruta, distinto nombre de campo. Además el endpoint
    # de series es /tv/, no /series/ (_tmdb_endpoint_kind).
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")

    def fake_get_json(url: str) -> dict:
        assert "/tv/42/keywords" in url
        return {"id": 42, "results": [{"id": 1, "name": "time loop"}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    assert tmdb_client.fetch_keywords(42, kind="series") == ["time loop"]


def test_fetch_keywords_tolerates_missing_array_and_nameless_entries(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(tmdb_client, "_get_json", lambda url: {"id": 42})
    assert tmdb_client.fetch_keywords(42) == []

    monkeypatch.setattr(
        tmdb_client, "_get_json", lambda url: {"keywords": [{"id": 1}, {"id": 2, "name": "heist"}]}
    )
    tmdb_client._KEYWORDS_CACHE.clear()
    assert tmdb_client.fetch_keywords(42) == ["heist"]


def test_fetch_keywords_caches_result_and_returns_a_copy(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"keywords": [{"id": 1, "name": "heist"}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    first = tmdb_client.fetch_keywords(42)
    tmdb_client.fetch_keywords(42)
    assert len(calls) == 1

    # mutar lo devuelto no puede contaminar el cache
    first.append("bogus")
    assert tmdb_client.fetch_keywords(42) == ["heist"]


def test_fetch_certification_reads_us_movie_rating_and_caches(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        assert "/movie/42/release_dates" in url
        return {
            "results": [
                {"iso_3166_1": "AR", "release_dates": [{"certification": "16"}]},
                {"iso_3166_1": "US", "release_dates": [{"certification": ""}, {"certification": "R"}]},
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    assert tmdb_client.fetch_certification(42) == {"certification": "R"}
    assert tmdb_client.fetch_certification(42) == {"certification": "R"}
    assert len(calls) == 1


def test_fetch_certification_reads_us_series_rating_and_degrades(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: {"results": [{"iso_3166_1": "US", "rating": "TV-MA"}]},
    )
    assert tmdb_client.fetch_certification(42, kind="series") == {"certification": "TV-MA"}

    tmdb_client._CERTIFICATION_CACHE.clear()
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: (_ for _ in ()).throw(tmdb_client.TmdbError("down")),
    )
    assert tmdb_client.fetch_certification(42) == {"certification": ""}


def test_tags_from_keywords_maps_only_curated_keywords() -> None:
    tags = tmdb_client._tags_from_keywords(["Heist", "  revenge ", "unmapped nonsense"])

    assert tags == {"heist", "revenge"}


def test_tags_from_keywords_maps_ronda_2_entries() -> None:
    # "hold-up robbery" y "character study" reusan tags ya existentes; los
    # demás son tags nuevos sumados en la ronda 2 de KEYWORD_TAG_MAP.
    tags = tmdb_client._tags_from_keywords(
        [
            "hold-up robbery",
            "psychological thriller",
            "character study",
            "dark comedy",
            "neo-noir",
            "folk horror",
            "survival",
            "on the run",
            "revisionist western",
            "historical",  # a propósito no mapeado, ver comentario en KEYWORD_TAG_MAP
        ]
    )

    assert tags == {
        "heist",
        "psychological",
        "character",
        "dark-comedy",
        "neo-noir",
        "folk-horror",
        "survival",
        "on-the-run",
        "revisionist-western",
    }


def test_fetch_watch_providers_maps_region_offers(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setenv("BUTACA_WATCH_REGION", "AR")

    def fake_get_json(url: str) -> dict:
        assert "/movie/42/watch/providers" in url
        return {
            "results": {
                "AR": {
                    "link": "https://www.themoviedb.org/movie/42/watch",
                    "flatrate": [
                        {"provider_name": "Netflix", "logo_path": "/nf.jpg", "display_priority": 1},
                        {"provider_name": "Max", "logo_path": "/max.jpg", "display_priority": 0},
                    ],
                    "rent": [{"provider_name": "Apple TV", "logo_path": "/apple.jpg"}],
                },
                "US": {"flatrate": [{"provider_name": "Hulu", "logo_path": "/hulu.jpg"}]},
            }
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    providers = tmdb_client.fetch_watch_providers(42, kind="movie")

    assert providers["link"] == "https://www.themoviedb.org/movie/42/watch"
    # sorted by display_priority, so Max (0) comes before Netflix (1)
    assert [p["name"] for p in providers["flatrate"]] == ["Max", "Netflix"]
    assert providers["flatrate"][0]["logo_path"] == "https://image.tmdb.org/t/p/w92/max.jpg"
    assert [p["name"] for p in providers["rent"]] == ["Apple TV"]
    assert providers["buy"] == []


def test_fetch_watch_providers_empty_when_region_absent(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    monkeypatch.setenv("BUTACA_WATCH_REGION", "AR")
    monkeypatch.setattr(
        tmdb_client, "_get_json", lambda url: {"results": {"US": {"flatrate": []}}}
    )

    providers = tmdb_client.fetch_watch_providers(99, kind="movie")

    assert providers == {"link": None, "flatrate": [], "rent": [], "buy": []}


def test_fetch_weekly_trending_requires_api_key(monkeypatch) -> None:
    monkeypatch.delenv("TMDB_API_KEY", raising=False)

    with pytest.raises(tmdb_client.TmdbError):
        tmdb_client.fetch_weekly_trending()


def test_fetch_weekly_trending_hits_the_real_trending_endpoint(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()

    def fake_get_json(url: str) -> dict:
        if "/keywords" in url or "append_to_response" in url:
            return {"keywords": {"keywords": []}, "credits": {}}
        if "/discover/movie" in url:
            return {
                "results": [
                    {"id": 900 + i, "title": f"Classic {i}", "release_date": "1985-01-01", "genre_ids": [28]}
                    for i in range(8)
                ]
            }
        assert "/trending/movie/week" in url
        return {
            "results": [
                {
                    "id": i,
                    "title": f"Trending {i}",
                    "release_date": "2020-01-01",
                    "genre_ids": [28],
                }
                for i in range(8)
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    trending = tmdb_client.fetch_weekly_trending()

    # capado a WEEKLY_PICKS_COUNT aunque TMDb devuelva más, con
    # WEEKLY_CLASSIC_SLOTS reservados para variedad de épocas (no todo
    # trending puro)
    assert len(trending) == tmdb_client.WEEKLY_PICKS_COUNT
    trending_count = sum(1 for t in trending if t["title"].startswith("Trending"))
    classic_count = sum(1 for t in trending if t["title"].startswith("Classic"))
    assert trending_count == tmdb_client.WEEKLY_PICKS_COUNT - tmdb_client.WEEKLY_CLASSIC_SLOTS
    assert classic_count == tmdb_client.WEEKLY_CLASSIC_SLOTS


def test_fetch_weekly_trending_paginates_when_page_one_lacks_enough_tagged_results(
    monkeypatch,
) -> None:
    # bug reportado por Matías (2026-07-31): la home mostraba solo 3 de 5 —
    # la página 1 de /trending/movie/week trae resultados sin genre_ids
    # mapeables ni overview con tags positivos, _map_result los descarta, y
    # antes se cortaba ahí sin pedir más páginas.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()

    def fake_get_json(url: str) -> dict:
        if "/discover/movie" in url:
            return {
                "results": [
                    {"id": 900 + i, "title": f"Classic {i}", "release_date": "1985-01-01", "genre_ids": [28]}
                    for i in range(tmdb_client.WEEKLY_CLASSIC_SLOTS)
                ]
            }
        if "page=1" in url:
            # sin genre_ids conocidos ni overview con tags -> _map_result los tira
            return {
                "results": [
                    {"id": i, "title": f"Untagged {i}", "release_date": "2020-01-01", "genre_ids": []}
                    for i in range(20)
                ]
            }
        return {
            "results": [
                {"id": 100 + i, "title": f"Tagged {i}", "release_date": "2020-01-01", "genre_ids": [28]}
                for i in range(20)
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    trending = tmdb_client.fetch_weekly_trending()

    assert len(trending) == tmdb_client.WEEKLY_PICKS_COUNT
    tagged = [t for t in trending if t["title"].startswith("Tagged")]
    assert len(tagged) == tmdb_client.WEEKLY_PICKS_COUNT - tmdb_client.WEEKLY_CLASSIC_SLOTS


def test_fetch_weekly_trending_enriches_candidates_with_keyword_tags(monkeypatch) -> None:
    # bug reportado por Matías (2026-07-31): las 5 semanales daban el mismo
    # match_score (81%) porque los candidatos solo tenían el vocabulario
    # chico de tags de género (~12), que un perfil de gusto diverso satura
    # completo — sin diferenciación real entre títulos. fetch_candidates
    # (usado por /recommend) ya suma keywords de TMDb a sus candidatos;
    # /weekly nunca lo hacía.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()

    def fake_get_json(url: str) -> dict:
        if "/keywords" in url:
            return {"keywords": [{"name": "heist"}]}
        if "/discover/movie" in url:
            return {
                "results": [
                    {"id": 900 + i, "title": f"Classic {i}", "release_date": "1985-01-01", "genre_ids": [28]}
                    for i in range(tmdb_client.WEEKLY_CLASSIC_SLOTS)
                ]
            }
        return {
            "results": [
                {"id": i, "title": f"Trending {i}", "release_date": "2020-01-01", "genre_ids": [28]}
                for i in range(20)
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    trending = tmdb_client.fetch_weekly_trending()

    assert all("heist" in item["tags"] for item in trending)


def test_fetch_weekly_trending_caches_within_the_same_iso_week(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {
            "results": [
                {"id": i, "title": f"X{i}", "release_date": "2020-01-01", "genre_ids": [28]}
                for i in range(tmdb_client.WEEKLY_PICKS_COUNT)
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    tmdb_client.fetch_weekly_trending()
    calls_after_first = len(calls)
    tmdb_client.fetch_weekly_trending()

    assert len(calls) == calls_after_first  # segunda llamada sirve del cache, no vuelve a pedir nada


def test_fetch_weekly_classics_filters_by_the_rotating_decade(monkeypatch) -> None:
    # variedad de épocas (pedido de Matías, 2026-07-31): la década se arma
    # con primary_release_date, no queda hardcodeada
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    captured = {}

    def fake_get_json(url: str) -> dict:
        captured["url"] = url
        return {"results": [{"id": 1, "title": "Classic", "release_date": "1985-01-01", "genre_ids": [28]}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    decade = tmdb_client.WEEKLY_CLASSIC_DECADES[tmdb_client._iso_week_number() % len(tmdb_client.WEEKLY_CLASSIC_DECADES)]
    picks = tmdb_client._fetch_weekly_classics("fake-key", set(), 2)

    assert f"primary_release_date.gte={decade}-01-01" in captured["url"]
    assert f"primary_release_date.lte={decade + 9}-12-31" in captured["url"]
    assert picks[0]["title"] == "Classic"


def test_fetch_top_rated_by_decade_uses_the_right_date_field_per_kind(monkeypatch) -> None:
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    captured: dict[str, str] = {}

    def fake_get_json(url: str) -> dict:
        if "discover/movie" in url:
            captured["movie"] = url
            return {"results": [{"id": 1, "title": "Old Movie", "release_date": "1975-01-01", "genre_ids": [18]}]}
        captured["series"] = url
        return {"results": [{"id": 2, "name": "Old Show", "first_air_date": "1975-01-01", "genre_ids": [18]}]}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    movies = tmdb_client.fetch_top_rated_by_decade("movie", 1970)
    series = tmdb_client.fetch_top_rated_by_decade("series", 1970)

    assert "primary_release_date.gte=1970-01-01" in captured["movie"]
    assert "primary_release_date.lte=1979-12-31" in captured["movie"]
    assert "sort_by=vote_average.desc" in captured["movie"]
    assert "first_air_date.gte=1970-01-01" in captured["series"]
    assert "first_air_date.lte=1979-12-31" in captured["series"]
    assert movies[0]["title"] == "Old Movie"
    assert series[0]["title"] == "Old Show"


def test_fetch_weekly_trending_backfills_with_trending_when_classics_fail(monkeypatch) -> None:
    # variedad de épocas es best-effort — si discover falla, las 5 siguen
    # completas con más trending en vez de devolver menos
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()

    def fake_get_json(url: str) -> dict:
        if "/discover/movie" in url:
            raise tmdb_client.TmdbError("boom")
        return {
            "results": [
                {"id": i, "title": f"Trending {i}", "release_date": "2020-01-01", "genre_ids": [28]}
                for i in range(20)
            ]
        }

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)

    weekly = tmdb_client.fetch_weekly_trending()

    assert len(weekly) == tmdb_client.WEEKLY_PICKS_COUNT
    assert all(t["title"].startswith("Trending") for t in weekly)


def test_fetch_weekly_trending_does_not_alias_the_cached_dict(monkeypatch) -> None:
    # _clone_items hace un .copy() por item — protege reasignar una key del
    # dict top-level (ej. item["title"] = otra cosa) de contaminar el cache
    # compartido. Mismo alcance que el resto de los caches del módulo: nunca
    # mutar item["tags"] IN PLACE (asignar una lista nueva sí es seguro),
    # así que no es lo que este test cubre.
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    tmdb_client._WEEKLY_TRENDING_CACHE.clear()
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: {"results": [{"id": 1, "title": "X", "release_date": "2020-01-01", "genre_ids": [28]}]},
    )

    first = tmdb_client.fetch_weekly_trending()
    first[0]["title"] = "Contaminated"

    second = tmdb_client.fetch_weekly_trending()

    assert second[0]["title"] == "X"


def test_fetch_popular_titles_excludes_unreleased_titles(monkeypatch) -> None:
    # bug real reportado por Matías (2026-08-03): "puntuar más" ofreció
    # "Avengers: Doomsday" (2026, sin estrenar todavía) -- imposible haberla
    # visto. TMDb "popular" mezcla estrenos futuros con mucho hype, hay que
    # filtrar por fecha real, no solo por año (mismo año que hoy no alcanza).
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    today = tmdb_client.datetime.date.today().isoformat()
    future_date = tmdb_client.datetime.date.today() + tmdb_client.datetime.timedelta(days=30)
    monkeypatch.setattr(
        tmdb_client,
        "_get_json",
        lambda url: {
            "results": [
                {"id": 1, "title": "Ya Estrenada", "release_date": today, "genre_ids": [28]},
                {"id": 2, "title": "Todavia No Sale", "release_date": future_date.isoformat(), "genre_ids": [28]},
            ]
        },
    )

    popular = tmdb_client.fetch_popular_titles("movie", 1)

    titles = {item["title"] for item in popular}
    assert titles == {"Ya Estrenada"}


def test_personalized_pool_advances_pages_instead_of_always_page_one(monkeypatch) -> None:
    # "¿en serio hay solo 4 películas en todo el mundo?" (Matías, 2026-08-07):
    # el pool pedía SIEMPRE la página 1, así que con la exclusión de
    # ya-recomendados "Nuevos picks" se quedaba sin nada nuevo. Medido contra
    # TMDb: un perfil de género típico tiene ~7.500 títulos, y mirábamos 20.
    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": []}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setattr(tmdb_client, "_resolve_person_id", lambda name, dept: 525)
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    # con directores conocidos: es justo el caso que quedaba sin ninguna
    # consulta ancha, porque todas las pasadas llevaban with_people
    profile = {
        "genre_breakdown": [{"genre": "Drama", "weight": 10.0}],
        "decade_breakdown": [],
        "top_directors": [{"name": "A Director", "count": 3}],
        "top_actors": [],
    }

    tmdb_client.fetch_personalized_candidates(profile, mood="", kind_filter="movie", start_page=4)

    movie_calls = [url for url in calls if "discover/movie" in url]
    # la pasada ancha: género sin with_people, que es la que tiene cientos de
    # páginas de margen. Arranca donde se le pide en vez de la página 1 fija.
    wide = [url for url in movie_calls if "with_genres=18" in url and "with_people" not in url]
    assert sorted(url.rsplit("page=", 1)[1] for url in wide) == ["4", "5", "6"]
    # las angostas siguen en una sola página: pedirles la 6 devuelve vacío
    narrow = [url for url in movie_calls if "with_people" in url]
    assert all(url.endswith("page=1") for url in narrow)


def test_animation_genre_carries_its_own_tag() -> None:
    """El género 16 de TMDb mapeaba SOLO a "stylized", un tag que comparte con
    Drive, Blade Runner o cualquier Wes Anderson. Sin un tag propio, marcar
    "no me interesa" en una peli animada penalizaba la estética de medio
    catálogo y no filtraba nada de lo animado (Matías, 2026-08-07)."""
    for table in (tmdb_client.GENRE_ID_TAG_MAP, tmdb_client.TV_GENRE_ID_TAG_MAP):
        assert "animation" in table[16]
    # y el tag tiene frase en los dos idiomas, si no el "why" mostraría el slug
    from backend.app.recommender import TAG_PHRASES, TAG_PHRASES_EN

    assert "animation" in TAG_PHRASES and "animation" in TAG_PHRASES_EN


def test_picker_keeps_the_low_vote_floor_so_niche_options_survive() -> None:
    """El pool por defecto subió su piso de votos para matar el sesgo anime
    (26% -> 10%, medido). El picker NO: ahí el usuario pidió algo angosto a
    propósito, y con el piso alto "b movie" queda en 0 títulos y la vibra
    Schlock se rompe entera (medido contra TMDb, 2026-08-07)."""
    assert tmdb_client.MIN_VOTE_COUNT_PICKER < tmdb_client.MIN_VOTE_COUNT

    calls: list[str] = []

    def fake_get_json(url: str) -> dict:
        calls.append(url)
        return {"results": []}

    monkeypatch = pytest.MonkeyPatch()
    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    monkeypatch.setenv("TMDB_API_KEY", "fake-key")
    try:
        tmdb_client.fetch_candidates_for_options(["horror"], "movie")
        tmdb_client.fetch_candidates("", pages=1)
    finally:
        monkeypatch.undo()

    picker = [u for u in calls if f"vote_count.gte={tmdb_client.MIN_VOTE_COUNT_PICKER}" in u]
    default = [u for u in calls if f"vote_count.gte={tmdb_client.MIN_VOTE_COUNT}" in u]
    assert picker, "el picker tiene que seguir usando el piso bajo"
    assert default, "el pool por defecto tiene que usar el piso alto"


def test_series_pool_widens_only_after_the_first_round(monkeypatch) -> None:
    """Con 3000 votos hay 156 series y se agotaban; con 1000 desde el arranque la
    primera tanda se llenaba de títulos que nadie reconoce."""
    monkeypatch.setenv("TMDB_API_KEY", "fake")
    urls: list[str] = []

    def fake_get_json(url: str) -> dict:
        urls.append(url)
        return {"results": [], "total_pages": 50}

    monkeypatch.setattr(tmdb_client, "_get_json", fake_get_json)
    tmdb_client._PERSONALIZED_CACHE.clear()

    tmdb_client._fetch_personalized_series([18], None, "fake", 1)
    first, urls[:] = list(urls), []
    tmdb_client._fetch_personalized_series([18], None, "fake", 2)

    assert first and all("vote_count.gte=3000" in url for url in first)
    assert urls and all("vote_count.gte=1000" in url for url in urls)
    assert "page=1" in urls[0]
