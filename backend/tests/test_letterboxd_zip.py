import io
import zipfile

import pytest

from backend.app import letterboxd_zip


def _build_zip(files: dict[str, str]) -> bytes:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        for name, content in files.items():
            zf.writestr(name, content)
    return buffer.getvalue()


RATINGS_CSV = (
    "Date,Name,Year,Letterboxd URI,Rating\n"
    "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,5\n"
    "2024-09-28,Taxi Driver,1976,https://boxd.it/2b8y,4\n"
)


def test_parse_letterboxd_zip_requires_a_real_zip() -> None:
    with pytest.raises(letterboxd_zip.ZipParseError):
        letterboxd_zip.parse_letterboxd_zip(b"not a zip")


def test_parse_letterboxd_zip_rejects_oversized_uncompressed_archive(monkeypatch) -> None:
    data = _build_zip({"ratings.csv": RATINGS_CSV})
    info = zipfile.ZipInfo("ratings.csv")
    info.file_size = letterboxd_zip.MAX_UNCOMPRESSED_ZIP_SIZE + 1
    monkeypatch.setattr(zipfile.ZipFile, "infolist", lambda _self: [info])

    with pytest.raises(letterboxd_zip.ZipParseError):
        letterboxd_zip.parse_letterboxd_zip(data)


def test_parse_letterboxd_zip_rejects_malformed_csv_field() -> None:
    oversized_field = "a" * 200_000
    data = _build_zip({"ratings.csv": f"Name,Rating\n{oversized_field},4.5\n"})

    with pytest.raises(letterboxd_zip.ZipParseError):
        letterboxd_zip.parse_letterboxd_zip(data)


def test_parse_letterboxd_zip_requires_ratings_or_reviews_file() -> None:
    data = _build_zip({"profile.csv": "Date,Username\n2024-01-01,someone\n"})

    with pytest.raises(letterboxd_zip.ZipParseError):
        letterboxd_zip.parse_letterboxd_zip(data)


def test_one_review_does_not_throw_away_the_other_ratings() -> None:
    """Bug real (auditoría 2026-12-28): reviews.csv solo trae lo que tiene reseña,
    y se leía EN LUGAR de ratings.csv. Con una reseña escrita se importaba una
    película y se perdían todas las demás."""
    reviews_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Review,Watched Date\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,3,psychological and dark,2024-09-27\n"
    )
    data = _build_zip({"ratings.csv": RATINGS_CSV, "reviews.csv": reviews_csv})

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    by_title = {item.title: item for item in ratings}
    assert len(by_title) == len(RATINGS_CSV.strip().splitlines()) - 1
    assert by_title["GoodFellas"].review == "psychological and dark"
    # el puntaje vigente es el de ratings.csv, no el del día de la reseña
    assert by_title["GoodFellas"].rating == 5.0


def test_a_review_longer_than_the_field_is_trimmed_not_fatal() -> None:
    data = _build_zip({"ratings.csv": RATINGS_CSV, "reviews.csv": f"Name,Rating,Review\nHeat,5,{'a' * 9000}\n"})

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    assert len(next(r for r in ratings if r.title == "Heat").review) == 5000


def test_a_short_row_and_broken_encoding_do_not_sink_the_import() -> None:
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as zf:
        zf.writestr("ratings.csv", b"Date,Name,Year,Letterboxd URI,Rating\n2024,Am\xe9lie,2001,x,4\n2024,Heat\n")
        zf.writestr("diary.csv", "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n2024,Heat\n")

    ratings, _, discarded = letterboxd_zip.parse_letterboxd_zip(buffer.getvalue())

    assert len(ratings) == 1 and discarded == 1


def test_a_remake_keeps_its_own_rating() -> None:
    data = _build_zip({"ratings.csv": "Name,Year,Rating\nSuspiria,1977,5\nSuspiria,2018,1\n"})

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    assert {(item.year, item.rating) for item in ratings} == {(1977, 5.0), (2018, 1.0)}


def test_a_favorite_keeps_the_real_rating_and_review() -> None:
    data = _build_zip({
        "reviews.csv": "Name,Year,Rating,Review\nHeat,1995,4.5,perfecta\n",
        "watched.csv": "Date,Name,Year,Letterboxd URI\n2024,Heat,1995,https://boxd.it/h\n",
        "profile.csv": "Username,Favorite Films\nyo,https://boxd.it/h\n",
    })

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    assert [(r.rating, r.review, r.source) for r in ratings] == [(4.5, "perfecta", "import")]


def test_row_count_is_capped(monkeypatch) -> None:
    monkeypatch.setattr("backend.app.csv_ingest.MAX_CSV_ROWS", 3)
    rows = "".join(f"Peli {n},4\n" for n in range(10))

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(_build_zip({"ratings.csv": "Name,Rating\n" + rows}))

    assert len(ratings) == 3


def test_parse_letterboxd_zip_boosts_rewatches() -> None:
    diary_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
        "2025-10-24,GoodFellas,1990,https://boxd.it/29FA,4,Yes,,2025-10-23\n"
    )
    data = _build_zip({"ratings.csv": RATINGS_CSV, "diary.csv": diary_csv})

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    goodfellas = next(r for r in ratings if r.title == "GoodFellas")
    assert goodfellas.rating == 5.0  # already 5, clamped, not 5.5


def test_parse_letterboxd_zip_reads_tags_from_diary_and_reviews() -> None:
    reviews_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Review,Tags\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,5,great,action\n"
        "2024-09-28,Taxi Driver,1976,https://boxd.it/2b8y,4,great,\" funny , , dark \"\n"
    )
    diary_csv = (
        "Date,Name,Year,Letterboxd URI,Rating,Rewatch,Tags,Watched Date\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,5,No,\" psychological , dark \",2024-09-28\n"
    )

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(
        _build_zip({"reviews.csv": reviews_csv, "diary.csv": diary_csv})
    )

    tags_by_title = {item.title: item.tags for item in ratings}
    assert tags_by_title["GoodFellas"] == ["psychological", "dark"]
    assert tags_by_title["Taxi Driver"] == ["funny", "dark"]


def test_parse_letterboxd_zip_defaults_to_empty_tags_without_column() -> None:
    empty_tags_reviews = (
        "Date,Name,Year,Letterboxd URI,Rating,Review,Tags\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,5,great,\n"
    )
    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(_build_zip({"ratings.csv": RATINGS_CSV}))
    reviews, _, _ = letterboxd_zip.parse_letterboxd_zip(
        _build_zip({"reviews.csv": empty_tags_reviews})
    )

    assert all(item.tags == [] for item in ratings)
    assert reviews[0].tags == []


def test_parse_letterboxd_zip_adds_liked_titles_not_already_rated() -> None:
    likes_csv = (
        "Date,Name,Year,Letterboxd URI\n"
        "2024-09-28,Whiplash,2014,https://boxd.it/7bQA\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA\n"  # already rated, should not duplicate/override
    )
    data = _build_zip({"ratings.csv": RATINGS_CSV, "likes/films.csv": likes_csv})

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    titles = {r.title: r.rating for r in ratings}
    assert titles["Whiplash"] == 4.5
    assert titles["GoodFellas"] == 5.0  # untouched by the like

    liked = next(r for r in ratings if r.title == "Whiplash")
    assert liked.source == "like"  # synthetic rating, why must not cite it as precise


def test_parse_letterboxd_zip_resolves_favorite_films_via_watched_csv() -> None:
    watched_csv = (
        "Date,Name,Year,Letterboxd URI\n"
        "2024-09-28,12 Angry Men,1957,https://boxd.it/2auI\n"
    )
    profile_csv = "Date Joined,Username,Favorite Films\n2024-09-28,someone,https://boxd.it/2auI\n"
    data = _build_zip(
        {"ratings.csv": RATINGS_CSV, "watched.csv": watched_csv, "profile.csv": profile_csv}
    )

    ratings, _, _ = letterboxd_zip.parse_letterboxd_zip(data)

    favorite = next(r for r in ratings if r.title == "12 Angry Men")
    assert favorite.rating == 5.0
    assert favorite.source == "like"  # synthetic rating, why must not cite it as precise


def test_parse_letterboxd_zip_returns_watched_titles_as_extra_seen() -> None:
    watched_csv = (
        "Date,Name,Year,Letterboxd URI\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA\n"
        "2024-09-28,Unrated Movie,2020,https://boxd.it/xyz1\n"
    )
    data = _build_zip({"ratings.csv": RATINGS_CSV, "watched.csv": watched_csv})

    _, extra_seen, _ = letterboxd_zip.parse_letterboxd_zip(data)

    assert "unrated movie" in extra_seen


def test_parse_letterboxd_zip_reports_discarded_rows_from_base_csv() -> None:
    ratings_with_gaps = (
        "Date,Name,Year,Letterboxd URI,Rating\n"
        "2024-09-28,GoodFellas,1990,https://boxd.it/29FA,5\n"
        "2024-09-28,,1976,https://boxd.it/2b8y,4\n"  # no title
        "2024-09-28,No Rating,1999,https://boxd.it/xyz1,\n"  # no rating
    )
    data = _build_zip({"ratings.csv": ratings_with_gaps})

    ratings, _, discarded = letterboxd_zip.parse_letterboxd_zip(data)

    assert len(ratings) == 1
    assert discarded == 2


def test_parse_watchlist_titles_reads_names_deduped() -> None:
    watchlist_csv = (
        "Date,Name,Year,Letterboxd URI\n"
        "2024-01-01,Dune,2021,https://boxd.it/aaa\n"
        "2024-01-02,Sicario,2015,https://boxd.it/bbb\n"
        "2024-01-03, dune ,2021,https://boxd.it/aaa\n"
    )
    data = _build_zip({"ratings.csv": RATINGS_CSV, "watchlist.csv": watchlist_csv})

    titles = letterboxd_zip.parse_watchlist_titles(data)

    assert titles == ["Dune", "Sicario"]


def test_parse_watchlist_titles_empty_when_file_absent() -> None:
    data = _build_zip({"ratings.csv": RATINGS_CSV})

    assert letterboxd_zip.parse_watchlist_titles(data) == []
