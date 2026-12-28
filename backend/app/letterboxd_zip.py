import csv
import io
import zipfile
import zlib
from itertools import islice

from .csv_ingest import (
    MAX_CSV_ROWS,
    MAX_DATE_LENGTH,
    MAX_REVIEW_LENGTH,
    MAX_TITLE_LENGTH,
    parse_ratings_csv,
    parse_year,
)
from .models import RatedItem

# Letterboxd's own export column names are fixed, unlike a hand-pasted CSV,
# so we read these files directly instead of guessing column variants.
RATINGS_FILE = "ratings.csv"
REVIEWS_FILE = "reviews.csv"
LIKES_FILE = "likes/films.csv"
DIARY_FILE = "diary.csv"
WATCHED_FILE = "watched.csv"
PROFILE_FILE = "profile.csv"
WATCHLIST_FILE = "watchlist.csv"

LIKE_RATING = 4.5  # synthetic rating for liked-but-unrated titles
FAVORITE_RATING = 5.0  # synthetic rating for explicit "Favorite Films"
REWATCH_BONUS = 0.5
MAX_UNCOMPRESSED_ZIP_SIZE = 50 * 1024 * 1024
MAX_ZIP_ENTRIES = 1000


# un zip truncado, encriptado o con un método de compresión raro abre bien y
# recién explota al leer una entrada, cada uno con su propia excepción
_BROKEN_ZIP_ERRORS = (
    csv.Error, zipfile.BadZipFile, zlib.error, RuntimeError, NotImplementedError, ValueError, EOFError,
)


class ZipParseError(Exception):
    pass


def _open_zip(data: bytes) -> zipfile.ZipFile:
    try:
        zf = zipfile.ZipFile(io.BytesIO(data))
    except zipfile.BadZipFile as exc:
        raise ZipParseError("Ese archivo no es un .zip válido.") from exc
    infos = zf.infolist()
    if len(infos) > MAX_ZIP_ENTRIES or sum(info.file_size for info in infos) > MAX_UNCOMPRESSED_ZIP_SIZE:
        zf.close()
        raise ZipParseError("Ese zip es demasiado grande.")
    return zf


def _normalize(title: str) -> str:
    return title.strip().lower()


def _item_key(item: RatedItem) -> tuple[str, int | None]:
    return _normalize(item.title), item.year


def _row_key(row: dict[str, str]) -> tuple[str, int | None]:
    return _normalize(row.get("Name", "")[:MAX_TITLE_LENGTH]), parse_year(row.get("Year"))


def _find(
    items: dict[tuple[str, int | None], RatedItem], row: dict[str, str]
) -> RatedItem | None:
    """La fila de otro CSV del mismo zip que habla de este título. El año
    tiene que coincidir, salvo que el puntaje no lo traiga."""
    key = _row_key(row)
    if key in items:
        return items[key]
    return items.get((key[0], None))


def _read_text(zf: zipfile.ZipFile, name: str) -> str:
    # replace: un byte roto en una reseña no justifica perder el import entero
    return zf.read(name).decode("utf-8-sig", errors="replace")


def _read_csv(zf: zipfile.ZipFile, name: str) -> list[dict[str, str]]:
    if name not in zf.namelist():
        return []
    # restval="": una fila corta deja None en las columnas que faltan, y todo el
    # que lee esto llama .strip()
    return list(islice(csv.DictReader(io.StringIO(_read_text(zf, name)), restval=""), MAX_CSV_ROWS))


def _parse_tags(row: dict[str, str]) -> list[str]:
    return [tag.strip() for tag in row.get("Tags", "").split(",") if tag.strip()]


def parse_watchlist_titles(data: bytes) -> list[str]:
    """Titles from the zip's watchlist.csv (films marked to watch but not yet
    seen). Parsed separately from parse_letterboxd_zip on purpose: folding it
    into that function's return tuple would churn every call site and test that
    unpacks it, for a value only /recommend/zip's watchlist mode needs. Returns
    [] if the file is absent (older exports) or empty."""
    try:
        zf = _open_zip(data)
    except ZipParseError:
        return []

    titles: list[str] = []
    seen: set[str] = set()
    try:
        rows = _read_csv(zf, WATCHLIST_FILE)
    except _BROKEN_ZIP_ERRORS:
        return []
    for row in rows:
        title = row.get("Name", "").strip()
        key = _normalize(title)
        if title and key not in seen:
            seen.add(key)
            titles.append(title)
    return titles


def parse_letterboxd_zip(data: bytes) -> tuple[list[RatedItem], set[str], int]:
    """Returns (ratings, extra_seen, discarded_rows) — discarded_rows counts
    rows from the base ratings CSV that had no usable title+rating, so the
    caller can tell the user their import wasn't 100% complete."""
    zf = _open_zip(data)
    try:
        return _parse_open_zip(zf)
    except _BROKEN_ZIP_ERRORS as exc:
        raise ZipParseError("Uno de los CSV del zip vino mal formado.") from exc
    finally:
        zf.close()


def _parse_open_zip(zf: zipfile.ZipFile) -> tuple[list[RatedItem], set[str], int]:
    names = set(zf.namelist())
    if RATINGS_FILE not in names and REVIEWS_FILE not in names:
        raise ZipParseError(
            "No encontré ratings.csv ni reviews.csv en el zip — ¿es un export de Letterboxd?"
        )

    # ratings.csv tiene TODO lo puntuado; reviews.csv, solo lo que además tiene
    # reseña. Hasta 2026-12-28 se leía uno solo y ganaba reviews.csv: a quien
    # hubiera escrito una sola reseña se le importaba una sola película y el
    # resto de sus puntajes se perdía sin aviso.
    ratings_by_key: dict[tuple[str, int | None], RatedItem] = {}
    discarded_count = 0
    if RATINGS_FILE in names:
        parsed, discarded_count = parse_ratings_csv(_read_text(zf, RATINGS_FILE))
        ratings_by_key = {_item_key(item): item for item in parsed}
    if REVIEWS_FILE in names:
        reviewed, discarded_reviews = parse_ratings_csv(_read_text(zf, REVIEWS_FILE))
        if RATINGS_FILE not in names:
            discarded_count = discarded_reviews
        for item in reviewed:
            # el puntaje vigente es el de ratings.csv: el de la reseña es el que
            # tenía el día que la escribió
            ratings_by_key.setdefault(_item_key(item), item)
        for row in _read_csv(zf, REVIEWS_FILE):
            existing = _find(ratings_by_key, row)
            if existing is None:
                continue
            existing.review = row.get("Review", "").strip()[:MAX_REVIEW_LENGTH] or existing.review
            existing.watched_date = (
                row.get("Watched Date", "").strip()[:MAX_DATE_LENGTH] or existing.watched_date
            )
            existing.tags = _parse_tags(row) or existing.tags

    for row in _read_csv(zf, DIARY_FILE):
        existing = _find(ratings_by_key, row)
        if existing is None:
            continue
        if row.get("Rewatch") == "Yes":
            existing.rating = min(5.0, existing.rating + REWATCH_BONUS)
        # diary.csv's "Watched Date" is the actual date the user saw the
        # film, more accurate than ratings.csv's "Date" (date rated)
        watched_date = row.get("Watched Date", "").strip()[:MAX_DATE_LENGTH]
        if watched_date:
            existing.watched_date = watched_date
        diary_tags = _parse_tags(row)
        if diary_tags:
            # Diary is the per-watch record, so its tags override review-level tags.
            existing.tags = diary_tags

    for row in _read_csv(zf, LIKES_FILE):
        title = row.get("Name", "").strip()[:MAX_TITLE_LENGTH]
        key = _row_key(row)
        if title and _find(ratings_by_key, row) is None:
            ratings_by_key[key] = RatedItem(
                title=title, rating=LIKE_RATING, review="", source="like", year=key[1]
            )

    watched_rows = _read_csv(zf, WATCHED_FILE)
    extra_seen = {_normalize(row.get("Name", "")) for row in watched_rows if row.get("Name")}

    profile_rows = _read_csv(zf, PROFILE_FILE)
    favorite_uris = (
        [uri.strip() for uri in profile_rows[0].get("Favorite Films", "").split(",") if uri.strip()]
        if profile_rows
        else []
    )
    if favorite_uris:
        by_uri = {
            row["Letterboxd URI"]: row
            for row in watched_rows
            if row.get("Letterboxd URI") and row.get("Name", "").strip()
        }
        for uri in favorite_uris:
            row = by_uri.get(uri)
            if row is None:
                continue
            key = _row_key(row)
            existing = _find(ratings_by_key, row)
            # Solo lo que NO puntuó. Pisar un 4.5 real con el 5.0 sintético le
            # borraba la reseña y le inventaba un puntaje.
            if existing is None or existing.source == "like":
                ratings_by_key[key] = RatedItem(
                    title=row["Name"].strip()[:MAX_TITLE_LENGTH],
                    rating=FAVORITE_RATING,
                    review="",
                    source="like",
                    year=key[1],
                )

    return list(ratings_by_key.values()), extra_seen, discarded_count
