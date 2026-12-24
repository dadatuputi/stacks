"""Presentation-layer helpers for browsing a cached library: search,
labels for pickers, and row formatting for tables."""

from __future__ import annotations

from . import config
from .absmeta import _DATE_KEYS
from .utils import human_duration, norm

import json


def load_cached_items() -> list[dict]:
    p = config.library_cache_file()
    if not p.exists():
        return []
    try:
        return json.loads(p.read_text())["items"]
    except (json.JSONDecodeError, KeyError, OSError):
        return []


def author_of(item: dict) -> str:
    # Library data is untrusted: an entry may lack a name or not be a dict.
    for a in item.get("authors") or []:
        if isinstance(a, dict) and isinstance(a.get("name"), str) and a["name"].strip():
            return a["name"]
    return "Unknown"


def series_of(item: dict) -> str:
    series = item.get("series") or []
    if not series:
        return ""
    s = series[0]
    seq = f" #{s['sequence']}" if s.get("sequence") else ""
    return f"{s.get('title', '')}{seq}"


def year_of(item: dict) -> str:
    # Same precedence as the metadata.json sidecar (absmeta._DATE_KEYS), so
    # the picker's year agrees with what Audiobookshelf shows.
    for key in _DATE_KEYS:
        if isinstance(d := item.get(key), str) and d.strip():
            return d.strip()[:4]
    return ""


def runtime_of(item: dict) -> str:
    mins = item.get("runtime_length_min")
    return human_duration(mins * 60) if mins else ""


def search_items(items: list[dict], query: str) -> list[dict]:
    if not query.strip():
        return items
    q = norm(query)
    terms = q.split()

    def score(item: dict) -> int:
        haystack = norm(f"{item.get('title', '')} {author_of(item)} {series_of(item)}")
        return sum(1 for t in terms if t in haystack)

    def rank(item: dict) -> tuple:
        # closest first: exact title, then title prefix, then any title
        # containing the query, then matches only via author/series
        title = norm(item.get("title", ""))
        return (title != q, not title.startswith(q), q not in title, item.get("title", ""))

    hits = [i for i in items if score(i) == len(terms)]
    hits.sort(key=rank)
    return hits


def label_for(item: dict) -> str:
    year = year_of(item)
    series = series_of(item)
    bits = [author_of(item), "—", item.get("title", item["asin"])]
    if series:
        bits.append(f"({series})")
    if year:
        bits.append(f"[{year}]")
    return " ".join(bits)


def table_row(item: dict) -> tuple[str, ...]:
    return (author_of(item), item.get("title", ""), series_of(item), year_of(item), runtime_of(item), item["asin"])
