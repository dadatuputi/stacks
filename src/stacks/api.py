"""Thin wrapper around the Audible API: library, chapters, licensing, PDFs.

The library/chapters fetching here is ported near-verbatim from a script
that was run against a real 262-book account and worked cleanly. The
licensing/download-resolution code follows the same request shapes
audible-cli uses (see module docstring in crypto.py for why that's not a
DRM "crack" — it's the documented authenticated-device flow).
"""

from __future__ import annotations

import http.cookiejar
import json
import math
import re
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import audible
import httpx

from . import config
from .crypto import decrypt_voucher
from .utils import RELEASE_DATE_KEYS, atomic_open, atomic_write, https_client, valid_asin

# audible types Client.get's query parameters as ``**kwargs: dict[str, Any]``
# (that annotates each keyword's value, not the mapping), so every parameter
# passed below reads to mypy as the wrong type. Each such line carries
# ``# type: ignore[arg-type]``; warn_unused_ignores flags them once audible
# fixes the annotation.

#: The response groups every library sync asks for, in one request, the way
#: audible-cli's ``library export`` does (it passes one fixed list too). Every
#: name here is in audible-cli 0.6.0's export list, the list stacks used
#: before (ported from a script run against a real 262-book account), or both.
#:
#: Where stacks' fields come from (the API documents no exact mapping, so
#: this is approximate): ``contributors`` (authors, narrators),
#: ``product_attrs``/``product_desc``/``product_extended_attrs``/
#: ``product_details`` (title, subtitle, dates, publisher, language, format,
#: ISBN, copyright, summaries), ``media`` (cover images, runtime), ``series``
#: and ``relationships`` (series and sequence), ``category_ladders`` (genres),
#: ``rating`` and ``reviews``/``review_attrs`` (tags), ``pdf_url`` (companion
#: PDFs). The rest are product fields kept from the earlier list.
#:
#: Account-only groups (``order_details``, ``price``, ``customer_rights``,
#: ``listening_status``, ``provided_review``, ``percent_complete``,
#: ``is_finished``, ``is_downloaded``, ``is_returnable``, ``claim_code_url``)
#: are left out: nothing in stacks reads them.
#:
#: If Audible ever rejects a name here (HTTP 400 fails the whole request),
#: :func:`fetch_library` falls back to :func:`probe_groups` for that sync.
LIBRARY_GROUPS = [
    "badge_types",
    "category_ladders",
    "contributors",
    "media",
    "origin_asin",
    "pdf_url",
    "product_attrs",
    "product_desc",
    "product_details",
    "product_extended_attrs",
    "product_plan_details",
    "product_plans",
    "rating",
    "relationships",
    "review_attrs",
    "reviews",
    "series",
]
IMAGE_SIZES = "252,315,360,408,500,558,570,882,1024,2400"
BROWSER_UA = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36"
)
# The CloudFront audio endpoint 403s a browser UA — it only serves the AAX/AAXC
# file to an Audible-app UA (verified against a real download). Use this for the
# encrypted-audio stream specifically; the website/PDF routes still want BROWSER_UA.
AUDIBLE_UA = "Audible/671 CFNetwork/1240.0.4 Darwin/20.6.0"


class ApiError(RuntimeError):
    pass


_HEX128 = re.compile(r"[0-9a-fA-F]{32}")


def require_asin(asin: Any) -> str:
    """Refuse anything that isn't a plain ASIN before it goes into a URL path
    or a file name: library items come from the network or a cache file."""
    if not valid_asin(asin):
        raise ApiError(f"refusing an invalid ASIN: {str(asin)[:40]!r}")
    return asin


#: Item fields stacks reads as text. Any other type in them is dropped at load.
_TEXT_KEYS = (
    "title",
    "subtitle",
    "publisher_name",
    "publisher_summary",
    "merchandising_summary",
    "extended_product_description",
    *RELEASE_DATE_KEYS,
    "isbn",
    "language",
    "format_type",
    "sku",
    "copyright",
    "publication_name",
    "pdf_url",
)


def _text_list(value: Any, key: str) -> list[dict]:
    """The entries of a contributor or series list that have a non-blank
    string ``key``, a plain string becoming ``{key: string}``."""
    entries = [{key: e} if isinstance(e, str) else e for e in value] if isinstance(value, list) else []
    return [e for e in entries if isinstance(e, dict) and isinstance(e.get(key), str) and e[key].strip()]


def clean_item(item: dict) -> dict:
    """A copy of library ``item`` with every field stacks reads in the type
    it expects, or left out: text fields are strings, ``runtime_length_min``
    a finite number, ``authors``/``narrators`` lists of ``{"name": str}``,
    ``series`` a list of ``{"title": str}`` whose ``sequence``, if any, is a
    string, and ``product_images``, ``rating``, ``editorial_reviews`` and
    ``category_ladders`` in the shapes their readers take. Library data comes
    from the network or a cache file anyone may have edited, so one bad field
    must not stop a batch."""
    it = dict(item)
    for key in _TEXT_KEYS:
        if key in it and not isinstance(it[key], str):
            del it[key]
    runtime = it.get("runtime_length_min")
    if "runtime_length_min" in it and not (
        isinstance(runtime, (int, float)) and not isinstance(runtime, bool) and math.isfinite(runtime) and runtime >= 0
    ):
        del it["runtime_length_min"]
    for key in ("authors", "narrators"):
        if key in it:
            it[key] = _text_list(it[key], "name")
    if "series" in it:
        series = [dict(s) for s in _text_list(it["series"], "title")]
        for s in series:
            seq = s.get("sequence")
            if isinstance(seq, (int, float)) and not isinstance(seq, bool):
                s["sequence"] = str(seq)
            elif not isinstance(seq, str):
                s.pop("sequence", None)
        it["series"] = series
    if "product_images" in it:
        images = it["product_images"] if isinstance(it["product_images"], dict) else {}
        it["product_images"] = {
            k: v
            for k, v in images.items()
            if isinstance(k, str) and k.isascii() and k.isdigit() and isinstance(v, str) and v
        }
    rating = it.get("rating")
    if "rating" in it and not (isinstance(rating, dict) and isinstance(rating.get("overall_distribution", {}), dict)):
        del it["rating"]
    if "editorial_reviews" in it:
        reviews = it["editorial_reviews"]
        it["editorial_reviews"] = [r for r in reviews if isinstance(r, str)] if isinstance(reviews, list) else []
    if "category_ladders" in it:
        ladders = it["category_ladders"]
        it["category_ladders"] = [
            lad
            for lad in (ladders if isinstance(ladders, list) else [])
            if isinstance(lad, dict) and isinstance(lad.get("ladder"), list)
        ]
    return it


def valid_items(items: Any) -> list[dict]:
    """The library items that are dicts with a valid ASIN, each through
    :func:`clean_item`; the rest are dropped."""
    if not isinstance(items, list):
        return []
    return [clean_item(it) for it in items if isinstance(it, dict) and valid_asin(it.get("asin"))]


def load_cached_library(path: Path | None = None) -> list[dict] | None:
    """The cached library's valid items (see :func:`valid_items`), or None
    when there is no usable cache: missing, unreadable, not JSON, or not an
    object with an ``items`` list. The one reader of ``library.json``: the
    cache is a file on disk, so its items are checked like the API's."""
    path = config.library_cache_file() if path is None else path
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError):
        return None
    items = data.get("items") if isinstance(data, dict) else None
    return valid_items(items) if isinstance(items, list) else None


def probe_groups(client: audible.Client, groups: list[str]) -> list[str]:
    """Drop any response group the API rejects — one bad name fails the whole
    request. Only the fallback when the fixed :data:`LIBRARY_GROUPS` request
    is refused: one call per group is slow. Only a 400 (the API refusing that name) drops a group: a
    throttle, timeout or server error is retried, and re-raised if it
    persists, rather than silently caching a library without series or
    authors."""
    from audible.exceptions import BadRequest

    good = []
    for g in groups:
        for attempt in range(3):
            try:
                client.get("1.0/library", num_results=1, response_groups=g)  # type: ignore[arg-type]
                good.append(g)
                break
            except BadRequest:
                break
            except Exception as e:
                if attempt == 2:
                    raise ApiError(f"library sync failed while probing response group {g!r}: {e}") from e
                time.sleep(2 * (attempt + 1))
        time.sleep(0.2)
    return good


def fetch_library(client: audible.Client, refresh: bool = False, progress_cb=None, warn_cb=None) -> list[dict]:
    """Fetch (or load-from-cache) the full library with the response groups
    in :data:`LIBRARY_GROUPS`. Cached to disk so repeated CLI runs are
    instant.

    When Audible refuses a name in :data:`LIBRARY_GROUPS`, ``warn_cb`` (if
    given) is called once with a message naming every group dropped, so the
    list can be fixed; this module prints nothing itself."""
    from audible.exceptions import BadRequest

    cache = config.library_cache_file()
    if not refresh:
        cached = load_cached_library(cache)
        if cached is not None:
            return cached
        # missing, or damaged (e.g. an interrupted sync): fetch afresh

    groups = list(LIBRARY_GROUPS)
    try:
        items = _fetch_pages(client, groups, progress_cb)
    except BadRequest:
        # Audible refused a group name: find the ones it still accepts
        groups = probe_groups(client, LIBRARY_GROUPS)
        dropped = [g for g in LIBRARY_GROUPS if g not in groups]
        if warn_cb and dropped:
            warn_cb(
                f"Audible refused the library response group(s) {', '.join(dropped)}; "
                "synced without them. Please report this so stacks' list can be fixed."
            )
        items = _fetch_pages(client, groups, progress_cb)

    seen, out = set(), []
    for it in valid_items(items):
        if it["asin"] not in seen:
            seen.add(it["asin"])
            out.append(it)

    atomic_write(cache, json.dumps({"items": out, "response_groups": groups}, indent=1, ensure_ascii=False))
    return out


def _fetch_pages(client: audible.Client, groups: list[str], progress_cb=None) -> list[dict]:
    items: list[dict] = []
    page = 1
    while True:
        r = client.get(
            "1.0/library",
            num_results=1000,  # type: ignore[arg-type]
            page=page,  # type: ignore[arg-type]
            response_groups=", ".join(groups),  # type: ignore[arg-type]
            image_sizes=IMAGE_SIZES,  # type: ignore[arg-type]
            sort_by="-PurchaseDate",  # type: ignore[arg-type]
        )
        batch = r.get("items", []) if isinstance(r, dict) else []
        if not isinstance(batch, list):
            batch = []
        items += batch
        if progress_cb:
            progress_cb(len(items))
        if len(batch) < 1000:
            return items
        page += 1


def fetch_chapters(client: audible.Client, asin: str) -> dict:
    """The book's ``content_metadata`` (chapters under ``chapter_info``).
    Not cached: it is asked for only when a fresh download's container has
    no titled chapters."""
    require_asin(asin)
    r = client.get(
        f"1.0/content/{asin}/metadata",
        response_groups="chapter_info, content_reference, always-returned",  # type: ignore[arg-type]
        quality="High",  # type: ignore[arg-type]
        # Flat, not the nested Tree default: a flat list maps one-to-one onto
        # container chapters, with no parent "Part" entry overlapping its
        # children.
        chapter_titles_type="Flat",  # type: ignore[arg-type]
    )
    return r.get("content_metadata", {})


# --------------------------------------------------------------- licensing


@dataclass
class DownloadTarget:
    asin: str
    url: str
    codec: str  # "AAX" | "AAXC" | other
    key: str | None = None  # hex, AAXC only
    iv: str | None = None  # hex, AAXC only
    activation_bytes: str | None = None  # AAX only


# Audible's denial text names the account ("customer [A3...]", "Customer id
# [A3...]"). Errors end up in logs, CI's included, so the id is masked.
_CUSTOMER_ID = re.compile(
    r"(customer(?:[ _]?id)?\s{0,3}:?\s{0,3})(?:\[[^\]\s]{1,64}\]|\b(?-i:A[0-9A-Z]{9,20})\b)", re.IGNORECASE
)


def _redact(text: str) -> str:
    return _CUSTOMER_ID.sub(r"\1[customer]", text)


def get_license(client: audible.Client, asin: str, quality: str = "high") -> dict:
    require_asin(asin)
    body = {
        "supported_drm_types": ["Mpeg", "Adrm"],
        "quality": "High" if quality == "high" else "Normal",
        "consumption_type": "Download",
        "response_groups": "last_position_heard, pdf_url, content_reference, chapter_info",
    }
    try:
        return client.post(f"content/{asin}/licenserequest", body=body)
    except Exception as e:
        raise ApiError(_redact(f"license request failed for {asin}: {e}")) from e


def _dig(d: dict, *paths: tuple[str, ...]) -> Any:
    """Try several key-paths against a dict; return the first that resolves."""
    for path in paths:
        cur = d
        try:
            for k in path:
                cur = cur[k]
            if cur:
                return cur
        except (KeyError, TypeError):
            continue
    return None


def resolve_download(
    auth: audible.Authenticator, client: audible.Client, asin: str, quality: str = "high"
) -> DownloadTarget:
    """Ask Audible how to get the actual audio bytes for this ASIN, and
    return everything needed to fetch + decrypt it."""
    lr = get_license(client, asin, quality=quality)
    content_license = lr.get("content_license") or {}
    metadata = content_license.get("content_metadata") or {}

    status = content_license.get("status_code")
    reported_format = _dig(metadata, ("content_reference", "content_format")) or ""
    url = _dig(
        metadata,
        ("content_url", "offline_url"),
        ("content_reference", "content_url", "offline_url"),
        ("content_reference", "content_url"),
    )
    if status == "Denied" or (not url and status and status != "Granted"):
        # A refusal can still carry content_reference; Audible says why in the
        # body (audible-cli reads the same fields). A status stacks doesn't
        # know is only an error when it comes without a URL.
        reasons = [
            " / ".join(str(r[k]) for k in ("message", "rejectionReason", "validationType") if r.get(k))
            for r in content_license.get("license_denial_reasons") or []
            if isinstance(r, dict)
        ]
        message = content_license.get("message")
        detail = _redact("; ".join(str(x) for x in [message, *reasons] if x))
        raise ApiError(f"Audible refused the license for {asin} ({status}){': ' + detail if detail else ''}")
    if not url:
        raise ApiError(
            f"couldn't find a download URL in the license response for {asin} "
            f"(status {status!r}, format reported as {reported_format!r}) — Audible may have changed its API shape"
        )

    # Modern Audible serves AAXC (voucher-encrypted) even when content_format is
    # a legacy-looking string like "AAX_22_64" and drm_type is "Adrm" — the
    # downloaded file's brand is still `aaxc` and ffmpeg needs -audible_key/-iv,
    # not -activation_bytes. The reliable signal is an encrypted voucher
    # (license_response) in the response; decrypt it for the AES key/iv. Only a
    # genuinely voucher-less legacy AAX file falls back to account activation
    # bytes.
    if content_license.get("license_response"):
        voucher = decrypt_voucher(auth, lr)
        key, iv = voucher.get("key"), voucher.get("iv")
        # A wrong-length or non-hex key is a bad decrypt (or a changed voucher
        # format); never hand it to ffmpeg, which would write garbage audio.
        if not (isinstance(key, str) and _HEX128.fullmatch(key) and isinstance(iv, str) and _HEX128.fullmatch(iv)):
            raise ApiError(f"the license voucher for {asin} didn't hold a 128-bit hex key and iv")
        return DownloadTarget(asin=asin, url=str(url), codec="AAXC", key=key, iv=iv)

    if reported_format.upper().startswith("AAX"):
        ab = auth.get_activation_bytes()
        return DownloadTarget(asin=asin, url=str(url), codec="AAX", activation_bytes=ab)

    # DRM-free (rare, but some publishers opt out) — just a plain download.
    return DownloadTarget(asin=asin, url=str(url), codec=reported_format or "UNKNOWN")


# --------------------------------------------------------------- companion PDFs


def fetch_companion_pdf(auth: audible.Authenticator, item: dict, dest: Path) -> tuple[bool, str]:
    """Download a book's companion PDF. Audible serves some PDFs publicly
    (pre_purchase_docs) and others only to authenticated owners
    (post_purchase_docs, 403s without website cookies) — this tries the
    owner-gated route first since it's the superset."""
    if not valid_asin(item.get("asin")):
        return False, "invalid ASIN"
    if dest.exists():
        return True, "already on disk"

    pdf_url = item.get("pdf_url")
    if not pdf_url:
        return False, "no pdf_url for this title"

    domain = getattr(auth.locale, "domain", "com")
    # Scope the website session cookies to Audible's own domain: a bare dict
    # would make httpx send them to every host, including the public pdf_url
    # CDN and wherever a redirect leads.
    # Secure too, so a redirect to an http:// audible URL can't carry them in
    # cleartext.
    jar = http.cookiejar.CookieJar()
    for k, v in (auth.website_cookies or {}).items():
        jar.set_cookie(
            http.cookiejar.Cookie(
                version=0,
                name=k,
                value=v.replace('"', ""),
                port=None,
                port_specified=False,
                domain=f".audible.{domain}",
                domain_specified=True,
                domain_initial_dot=True,
                path="/",
                path_specified=True,
                secure=True,
                expires=None,
                discard=True,
                comment=None,
                comment_url=None,
                rest={},
            )
        )
    cookies = httpx.Cookies(jar)
    headers = {"User-Agent": BROWSER_UA, "Accept": "application/pdf,application/octet-stream,*/*"}

    candidates: list[tuple[str, httpx.Cookies | None]] = []
    if auth.website_cookies:
        candidates.append((f"https://www.audible.{domain}/companion-file/{item['asin']}", cookies))
    candidates.append((str(pdf_url), None))

    last_err = "no candidates worked"
    for url, url_cookies in candidates:
        try:
            if httpx.URL(url).scheme != "https":
                raise _PdfRefused(f"refusing a non-https PDF URL (host {host_of(url)})")
            with (
                https_client(_PdfRefused, cookies=url_cookies, headers=headers, timeout=60) as c,
                c.stream("GET", url) as r,
            ):
                r.raise_for_status()
                if r.url.scheme != "https":
                    raise _PdfRefused(f"refusing a non-https redirect (host {host_of(r.url)})")
                # atomic_open creates the .part with O_EXCL|O_NOFOLLOW, so a
                # planted symlink is never written through, and removes it
                # if the stream is refused or fails part-way.
                with atomic_open(dest, part=dest.with_suffix(".pdf.part").name) as f:
                    _stream_pdf(r, f)
            return True, "downloaded"
        except _PdfRefused as e:
            last_err = str(e)
        except httpx.InvalidURL:
            # Not an HTTPError subclass. Don't echo the URL: it may be signed.
            last_err = "bad PDF URL"
        except httpx.HTTPError as e:
            last_err = describe_http_error(e, url)
        except OSError as e:
            last_err = f"couldn't write the PDF ({e.strerror or type(e).__name__})"
    return False, last_err


#: A companion PDF larger than this is refused (the largest seen are ~100 MB).
PDF_MAX_BYTES = 200 * 1024 * 1024


class _PdfRefused(Exception):
    pass


def _stream_pdf(r: httpx.Response, f: Any) -> None:
    """Stream a PDF response into the binary file ``f``, refusing anything over
    ``PDF_MAX_BYTES`` or not starting with ``%PDF-``."""
    host = host_of(r.url)
    length = r.headers.get("content-length", "")
    if length.isdigit() and int(length) > PDF_MAX_BYTES:
        raise _PdfRefused(f"PDF from {host} is larger than {PDF_MAX_BYTES >> 20} MB")
    head = b""
    written = 0
    for chunk in r.iter_bytes(1 << 16):
        if len(head) < 5:
            head += chunk[: 5 - len(head)]
            if len(head) == 5 and head != b"%PDF-":
                raise _PdfRefused(f"response from {host} wasn't a PDF")
        written += len(chunk)
        if written > PDF_MAX_BYTES:
            raise _PdfRefused(f"PDF from {host} is larger than {PDF_MAX_BYTES >> 20} MB")
        f.write(chunk)
    if head != b"%PDF-":
        raise _PdfRefused(f"response from {host} wasn't a PDF")


def host_of(url: Any) -> str:
    try:
        return httpx.URL(str(url)).host or "?"
    except Exception:  # noqa: BLE001
        return "?"


def describe_http_error(e: BaseException, url: Any) -> str:
    """An error message without the URL: httpx's own text includes the full
    query string, which for Audible's CDN is a signed, bearer-style link."""
    if isinstance(e, httpx.HTTPStatusError):
        return f"HTTP {e.response.status_code} from {host_of(e.request.url)}"
    if isinstance(e, httpx.HTTPError):
        return f"{type(e).__name__} from {host_of(url)}"
    return str(e)
