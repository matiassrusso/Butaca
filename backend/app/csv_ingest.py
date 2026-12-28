import csv
import io
from itertools import islice

from .models import RatedItem

TITLE_FIELDS = ("Name", "Title", "Film")
RATING_FIELDS = ("Rating", "Watched Rating", "Letterboxd Rating")
REVIEW_FIELDS = ("Review", "Review Text", "Comments")
DATE_FIELDS = ("Watched Date", "Date")
YEAR_FIELDS = ("Year", "Release Year")

# Topes de RatedItem (models.py). Se recorta acá porque una reseña larga es uso
# normal de Letterboxd: antes una sola de más de 5.000 caracteres tiraba un 500
# y no se importaba nada.
MAX_TITLE_LENGTH = 300
MAX_REVIEW_LENGTH = 5000
MAX_DATE_LENGTH = 20

# El límite de memoria real: 1,5M de filas comprimen a 3,7MB y parseadas ocupaban
# 3GB, en una instancia de 512MB. Un cinéfilo muy activo tiene ~5.000.
MAX_CSV_ROWS = 20_000


def _pick(row: dict[str, str], names: tuple[str, ...]) -> str:
    for name in names:
        value = row.get(name, "")
        if value:
            return value.strip()
    return ""


def _parse_rating(value: str) -> float | None:
    raw = value.strip()
    if not raw:
        return None

    try:
        parsed = float(raw)
    except ValueError:
        stars = raw.count("★")
        if not stars and "½" not in raw:
            return None
        parsed = min(5.0, stars + (0.5 if "½" in raw else 0.0))

    if not 0 <= parsed <= 5:
        return None
    return parsed


def parse_year(value: str | None) -> int | None:
    try:
        year = int((value or "").strip())
    except ValueError:
        return None
    return year if 1870 <= year <= 2100 else None


def parse_ratings_csv(content: str) -> tuple[list[RatedItem], int]:
    stream = io.StringIO(content.lstrip("﻿").strip())
    reader = csv.DictReader(stream, restval="")
    if reader.fieldnames:
        reader.fieldnames = [name.strip() if name else name for name in reader.fieldnames]
    ratings: list[RatedItem] = []
    discarded = 0

    for row in islice(reader, MAX_CSV_ROWS):
        title = _pick(row, TITLE_FIELDS)
        rating = _parse_rating(_pick(row, RATING_FIELDS))
        if not title or rating is None:
            discarded += 1
            continue

        ratings.append(
            RatedItem(
                title=title[:MAX_TITLE_LENGTH],
                rating=rating,
                review=_pick(row, REVIEW_FIELDS)[:MAX_REVIEW_LENGTH],
                watched_date=_pick(row, DATE_FIELDS)[:MAX_DATE_LENGTH],
                year=parse_year(_pick(row, YEAR_FIELDS)),
            )
        )

    return ratings, discarded
