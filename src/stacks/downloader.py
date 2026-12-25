"""Download, decrypt, and remux audiobooks into playable .m4b files.

Flow per book:
    1. license request  -> DownloadTarget (url + codec + key/iv or activation_bytes)
    2. stream the encrypted file to a temp path, with a live progress bar
    3. ffmpeg remuxes + decrypts in one shot (stream copy — no re-encode,
       so this is fast and lossless) into the final .m4b
    4. if the container came out with zero named chapters, best-effort
       inject titles fetched from Audible's chapter API
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from pathlib import Path

import audible
import httpx

from . import absmeta, api, organizer
from .matcher import runtimes_agree
from .utils import FF, NAME_BYTES, fit_bytes, https_client, mp4_tags, sanitize, valid_asin


class DownloadError(RuntimeError):
    pass


class FfmpegTimeout(DownloadError):
    """ffmpeg ran past its time limit and was stopped."""


def require_ffmpeg() -> None:
    """Refuse a batch up front when ffmpeg or ffprobe is missing: every
    download is checked with ffprobe after the remux, so without it each
    book would fail only after the whole file had been fetched."""
    missing = [tool for tool in ("ffmpeg", "ffprobe") if shutil.which(tool) is None]
    if missing:
        raise DownloadError(
            f"{' and '.join(missing)} {'is' if len(missing) == 1 else 'are'} not on your PATH. Install ffmpeg first "
            "(macOS: `brew install ffmpeg`, Debian/Ubuntu: `apt install ffmpeg`; ffprobe ships with it) "
            "— stacks needs an ffmpeg build with AAX/AAXC demuxer support "
            "(any ffmpeg from the last few years has this)."
        )


@dataclass
class DownloadResult:
    asin: str
    title: str
    path: Path | None
    ok: bool
    error: str | None = None
    #: True when the file was already on disk and nothing was downloaded, so
    #: its tags may carry the user's own edits.
    existing: bool = False


def _dest_filename(item: dict, with_asin: bool = False) -> str:
    """``Author - Title.m4b``, or ``Author - Title_ASIN.m4b`` when two
    editions of a book would otherwise share a name (the ``_ASIN`` suffix is
    the form ``utils.ASIN_IN_NAME`` reads back)."""
    author = sanitize((absmeta.names(item.get("authors")) or ["Unknown Author"])[0], 60)
    title = sanitize(item.get("title") or item["asin"], 90)
    tail = (f"_{item['asin']}" if with_asin else "") + ".m4b"
    return fit_bytes(f"{author} - {title}", NAME_BYTES - len(tail)) + tail


def dest_filenames(items: list[dict]) -> dict[str, str]:
    """ASIN -> output filename for a batch: books whose plain names collide
    (abridged + unabridged, two narrators) each get the ``_ASIN`` form."""
    counts: dict[str, int] = {}
    for it in items:
        counts[_dest_filename(it).lower()] = counts.get(_dest_filename(it).lower(), 0) + 1
    return {it["asin"]: _dest_filename(it, with_asin=counts[_dest_filename(it).lower()] > 1) for it in items}


def _tag_asin(path: Path, asin: str) -> None:
    """Stamp just the ASIN atom right after remux, so every downloaded file
    identifies its edition even with enrich off; otherwise a later download
    of another edition with the same name can't tell the two apart."""
    try:
        from mutagen.mp4 import MP4, MP4FreeForm

        f = MP4(path)
        mp4_tags(f)[f"----:{FF}:ASIN"] = [MP4FreeForm(asin.encode("utf-8"))]
        f.save()
    except Exception:  # noqa: BLE001, S110 — a missing tag only weakens edition detection
        pass


class _Truncated(Exception):
    """The connection ended before Content-Length bytes arrived."""


#: Attempts per file, and the first back-off (doubled after each failure).
STREAM_ATTEMPTS = 4
STREAM_BACKOFF_S = 2.0


def _http_client(**kw) -> httpx.Client:
    """https only, redirects included: the audio URL is a signed, bearer-style link."""
    return https_client(DownloadError, timeout=httpx.Timeout(30, read=120), **kw)


_CONTENT_RANGE = re.compile(r"bytes (\d+)-(\d+)/(\d+|\*)")


class _RangeMismatch(Exception):
    """A 206 that doesn't continue where the partial file ends."""


def _expected_total(r: httpx.Response, offset: int) -> int:
    """The full file size, or 0 when the server doesn't say.

    For a 206 the Content-Range must start exactly at ``offset`` (the bytes
    already on disk); anything else would splice the wrong bytes in."""
    if r.status_code == 206:
        m = _CONTENT_RANGE.fullmatch(r.headers.get("content-range", "").strip())
        if not m or int(m.group(1)) != offset:
            raise _RangeMismatch(f"server resumed at {m.group(1) if m else '?'} instead of {offset}")
        return int(m.group(3)) if m.group(3).isdigit() else 0
    length = r.headers.get("content-length", "")
    return offset + int(length) if length.isdigit() else 0


def _stream_to_file(
    url: str,
    dest: Path,
    on_progress: Callable[[int, int], None] | None = None,
    attempts: int = STREAM_ATTEMPTS,
    backoff: float = STREAM_BACKOFF_S,
    cancel: threading.Event | None = None,
) -> None:
    """Stream ``url`` to ``dest``, resuming with a Range request after a
    dropped connection or a 5xx, and refusing a short or empty file.

    A connection that closes early ends the byte iterator without an error,
    so without the length check a truncated book would be handed to ffmpeg,
    which happily remuxes whatever audio arrived."""
    if httpx.URL(url).scheme != "https":
        raise DownloadError(f"refusing a non-https download URL (host {api.host_of(url)})")
    tmp = dest.with_suffix(dest.suffix + ".part")
    tmp.unlink(missing_ok=True)
    if cancel is not None and cancel.is_set():
        raise DownloadError("cancelled")
    done = 0
    total = 0
    last_err: BaseException | None = None

    for attempt in range(attempts):
        if attempt:
            time.sleep(backoff * (2 ** (attempt - 1)))
        # identity: Content-Length must count the same bytes we write
        headers = {"User-Agent": api.AUDIBLE_UA, "Accept-Encoding": "identity"}
        if done:
            headers["Range"] = f"bytes={done}-"
        try:
            with _http_client() as c, c.stream("GET", url, headers=headers) as r:
                r.raise_for_status()
                if r.url.scheme != "https":  # belt and braces for a client without the hook
                    raise DownloadError(f"refusing a non-https redirect (host {api.host_of(r.url)})")
                if done and r.status_code != 206:
                    done = 0  # server ignored the Range header: start over
                total = _expected_total(r, done) or total
                with open(tmp, "ab" if done else "wb") as f:
                    for chunk in r.iter_bytes(1 << 20):
                        if cancel is not None and cancel.is_set():
                            raise DownloadError("cancelled")
                        f.write(chunk)
                        done += len(chunk)
                        if on_progress:
                            on_progress(done, total)
            if total and done < total:
                raise _Truncated(f"connection closed at {done:,} of {total:,} bytes")
            if total and done > total:
                tmp.unlink(missing_ok=True)
                raise DownloadError(f"received {done:,} bytes, more than the {total:,} announced")
            if done == 0:
                tmp.unlink(missing_ok=True)
                raise DownloadError(f"the server sent an empty file (host {api.host_of(url)})")
            tmp.replace(dest)
            return
        except httpx.HTTPStatusError as e:
            if e.response.status_code < 500:
                raise DownloadError(f"download refused: {api.describe_http_error(e, url)}") from None
            last_err = e
        except _RangeMismatch as e:
            done, total = 0, 0  # next attempt starts from byte 0
            tmp.unlink(missing_ok=True)
            last_err = e
        except (httpx.TransportError, _Truncated) as e:
            last_err = e

    tmp.unlink(missing_ok=True)
    reason = api.describe_http_error(last_err, url) if last_err is not None else "no attempt was made"
    raise DownloadError(f"download failed after {attempts} attempts: {reason}")


#: Every ffprobe call, and the decode check: each reads a few headers or
#: ``VERIFY_SECONDS`` of audio, so two minutes means a hung process (a stalled
#: network mount, a crafted file that sends ffmpeg into a loop).
PROBE_TIMEOUT_S = 120
#: A remux or chapter injection is a stream copy, bound by disk speed, and a
#: book can be over a gigabyte on a slow network share. Its limit is this
#: base plus the input's size at ``COPY_MIN_BYTES_PER_S``: a stall still ends,
#: a slow disk never cuts off a healthy run.
FFMPEG_BASE_TIMEOUT_S = 300
COPY_MIN_BYTES_PER_S = 1 << 20  # 1 MiB/s: a 1 GB book gets ~22 minutes
#: The DRM-free fallback re-encodes to AAC, which is CPU-bound and far slower
#: than a copy: allow it a much lower rate (a 600 MB book gets ~2.7 hours).
ENCODE_MIN_BYTES_PER_S = 64 << 10


def scaled_timeout(path: Path, min_bytes_per_s: int = COPY_MIN_BYTES_PER_S) -> float:
    """Seconds to allow an ffmpeg run over ``path``: see ``FFMPEG_BASE_TIMEOUT_S``."""
    try:
        size = Path(path).stat().st_size
    except OSError:
        size = 0
    return FFMPEG_BASE_TIMEOUT_S + size / min_bytes_per_s


def _run_ffmpeg(args: list[str], timeout: float) -> None:
    try:
        proc = subprocess.run(
            ["ffmpeg", "-y", "-loglevel", "error", *args], check=False, capture_output=True, text=True, timeout=timeout
        )
    except subprocess.TimeoutExpired:
        # subprocess.run has already killed ffmpeg
        raise FfmpegTimeout(f"ffmpeg was stopped after {timeout:.0f} s without finishing") from None
    if proc.returncode != 0:
        raise DownloadError(f"ffmpeg failed: {proc.stderr.strip()[-800:]}")


def _input(path: Path, fmt: str | None = None) -> list[str]:
    """ffmpeg input options for a local file. ``-protocol_whitelist file``
    stops a crafted container from making ffmpeg open other protocols
    (http, a reference to another file over the network), and an absolute
    path can never be read as an option or a ``proto:`` URL."""
    return ["-protocol_whitelist", "file", *(["-f", fmt] if fmt else []), "-i", _abs(path)]


def _abs(path: Path) -> str:
    return str(Path(path).absolute())


def _decrypt_and_remux(target: api.DownloadTarget, raw_path: Path, out_path: Path) -> None:
    out = ["-c", "copy", "-f", "mp4", _abs(out_path)]
    copy_timeout = scaled_timeout(raw_path)
    if target.codec.upper() == "AAXC":
        if not (target.key and target.iv):
            raise DownloadError("AAXC download but no decryption key/iv resolved")
        # The key and iv are on ffmpeg's command line (visible in the process
        # list) for the length of this run: ffmpeg has no other way to take
        # them. See "Known exceptions" in CLAUDE.md.
        _run_ffmpeg(
            ["-audible_key", target.key, "-audible_iv", target.iv, *_input(raw_path, "mov"), *out], copy_timeout
        )
    elif target.codec.upper().startswith("AAX"):
        if not target.activation_bytes:
            raise DownloadError("AAX download but no activation_bytes resolved")
        _run_ffmpeg(["-activation_bytes", str(target.activation_bytes), *_input(raw_path, "mov"), *out], copy_timeout)
    else:
        # DRM-free fallback: normalize into an m4b container. MP4 accepts an
        # MP3 stream, so a stream copy "succeeds" for an MP3 book and yields
        # MP3-in-M4B, which many audiobook players reject: copy only AAC/ALAC.
        # Only an ffmpeg error falls through to the re-encode: a copy that
        # ran out of time would run out again, far slower, for hours.
        if _audio_codec(raw_path) in ("aac", "alac"):
            try:
                _run_ffmpeg([*_input(raw_path), *out], copy_timeout)
                return
            except FfmpegTimeout:
                raise
            except DownloadError:
                pass
        _run_ffmpeg(
            [*_input(raw_path), "-vn", "-c:a", "aac", "-b:a", "128k", "-f", "mp4", _abs(out_path)],
            scaled_timeout(raw_path, ENCODE_MIN_BYTES_PER_S),
        )


def ffprobe(path: Path, *args: str, timeout: float = PROBE_TIMEOUT_S) -> subprocess.CompletedProcess:
    """Run ffprobe with ``args`` on one local file; every ffprobe call in
    stacks goes through here. As with :func:`_input`, the path is made
    absolute (a file named ``-version.m4b`` can't be read as an option, nor
    ``x:y.m4b`` as a protocol) and ``-protocol_whitelist file`` keeps a
    crafted container from opening anything else. Raises OSError when
    ffprobe can't be run and ``subprocess.TimeoutExpired`` past ``timeout``."""
    return subprocess.run(
        ["ffprobe", "-v", "error", "-protocol_whitelist", "file", *args, _abs(path)],
        check=False,
        capture_output=True,
        text=True,
        errors="replace",
        timeout=timeout,
    )


def _probe_audio(path: Path, field: str) -> str | None:
    """One field of the first audio stream, or None if ffprobe can't tell."""
    try:
        proc = ffprobe(path, "-select_streams", "a:0", "-show_entries", f"stream={field}", "-of", "default=nw=1:nk=1")
    except (OSError, subprocess.TimeoutExpired):
        return None
    return proc.stdout.strip().lower() or None


def _audio_codec(path: Path) -> str | None:
    """The first audio stream's codec name, or None if ffprobe can't tell."""
    return _probe_audio(path, "codec_name")


#: Seconds of audio decoded to prove a decrypt worked.
VERIFY_SECONDS = 30


def _verify_decodes(path: Path, codec: str = "AAXC") -> None:
    """Prove the output is real audio. For AAX/AAXC that means not a
    well-formed container around still-encrypted bytes: a wrong key passes
    ffprobe (the container metadata is intact) but decodes as errors or
    ~27-channel garbage, so for those the channel count is checked too. Every
    format has its first ``VERIFY_SECONDS`` decoded; a DRM-free book may
    legitimately be multichannel, so it gets only that check."""
    encrypted = codec.upper().startswith("AAX")
    channels = _probe_audio(path, "channels")
    if channels is None or not channels.isdigit():
        raise DownloadError("downloaded file has no readable audio stream")
    if encrypted and int(channels) > 2:
        raise DownloadError(f"decrypted audio has {channels} channels — the decryption key was likely wrong")
    try:
        proc = subprocess.run(
            [
                "ffmpeg",
                "-nostdin",
                "-v",
                "error",
                "-t",
                str(VERIFY_SECONDS),
                *_input(path),
                "-map",
                "0:a:0",
                "-f",
                "null",
                "-",
            ],
            check=False,
            capture_output=True,
            text=True,
            timeout=PROBE_TIMEOUT_S,
        )
    except subprocess.TimeoutExpired:
        raise DownloadError(
            f"decoding the first {VERIFY_SECONDS} s of audio took over {PROBE_TIMEOUT_S} s and was stopped"
        ) from None
    if proc.returncode != 0 or proc.stderr.strip():
        detail = proc.stderr.strip()[-300:] or "ffmpeg failed"
        if encrypted:
            raise DownloadError(
                f"decrypted audio doesn't decode cleanly (the decryption key was likely wrong): {detail}"
            )
        raise DownloadError(f"downloaded audio doesn't decode cleanly (a damaged or unsupported file): {detail}")


def _verify_runtime(path: Path, item: dict) -> None:
    """Refuse an output clearly shorter than the book's runtime in the
    library. ``_verify_decodes`` reads only the first ``VERIFY_SECONDS``, and
    a stream sent without Content-Length is accepted at whatever length
    arrived, so this is what catches a truncated book. A book whose item
    states no runtime is not checked; nor is one that came out longer."""
    library_min = item.get("runtime_length_min")
    if isinstance(library_min, bool) or not isinstance(library_min, (int, float)) or library_min <= 0:
        return
    try:
        proc = ffprobe(path, "-show_entries", "format=duration", "-of", "default=nw=1:nk=1")
        file_min = float(proc.stdout.strip()) / 60
    except (OSError, subprocess.TimeoutExpired, ValueError):
        raise DownloadError("couldn't read the downloaded book's length to check it is complete") from None
    if file_min < library_min and not runtimes_agree(library_min, file_min):
        raise DownloadError(
            f"downloaded audio runs {file_min:.0f} min but the library says {library_min:.0f} min — "
            "the download was likely cut short, or the library's runtime is wrong "
            "(run `stacks library sync`, then try again)"
        )


def _has_titled_chapters(path: Path) -> bool:
    try:
        proc = ffprobe(path, "-of", "json", "-show_chapters")
        import json as _json

        chapters = _json.loads(proc.stdout).get("chapters", [])
        return bool(chapters) and all((c.get("tags") or {}).get("title") for c in chapters)
    except Exception:  # noqa: BLE001 — TimeoutExpired included
        return True  # don't block on a probe failure


def _ffmeta_escape(text: str) -> str:
    """Escape a value for ffmpeg's FFMETADATA1 format: ``=``, ``;``, ``#``,
    ``\\`` and newlines are special and must be backslash-escaped."""
    out = []
    for ch in text:
        if ch in "=;#\\\n":
            out.append("\\")
        out.append(ch)
    return "".join(out)


def chapters_ffmetadata(chapter_payload) -> str | None:
    """Render Audible's chapter payload as an FFMETADATA1 document, or None
    when it holds no usable chapters.

    ``api.fetch_chapters`` returns the ``content_metadata`` dict, whose
    chapters live under ``chapter_info.chapters`` (and may nest sub-chapters
    under ``chapters``). The parsing is shared with the Audiobookshelf
    sidecar code, which already handles every shape."""
    from .absmeta import chapters_from_audible

    chapters = chapters_from_audible(chapter_payload)
    if not chapters:
        return None
    lines = [";FFMETADATA1"]
    for ch in chapters:
        start_ms = round(ch["start"] * 1000)
        end_ms = round(ch["end"] * 1000)
        if end_ms <= start_ms:
            continue
        lines += [
            "[CHAPTER]",
            "TIMEBASE=1/1000",
            f"START={start_ms}",
            f"END={end_ms}",
            f"title={_ffmeta_escape(ch['title'])}",
        ]
    if len(lines) == 1:
        return None
    return "\n".join(lines) + "\n"


def _inject_chapters(path: Path, chapter_payload: dict) -> bool:
    """Best-effort: if the remuxed file has no titled chapters, pull titles
    from Audible's chapter API and mux them in. Never raises — a missing or
    oddly-shaped chapter payload just means we leave the file as-is.

    Only the chapters come from the metadata file: the book's own tags and
    every stream (audio and cover art) are kept from the original."""
    try:
        meta_text = chapters_ffmetadata(chapter_payload)
        if not meta_text:
            return False

        with tempfile.TemporaryDirectory() as td:
            meta_path = Path(td) / "chapters.ffmeta"
            meta_path.write_text(meta_text, encoding="utf-8")
            fixed = Path(td) / "fixed.m4b"
            _run_ffmpeg(
                [
                    *_input(path),
                    *_input(meta_path, "ffmetadata"),
                    "-map",
                    "0",
                    "-map_metadata",
                    "0",
                    "-map_chapters",
                    "1",
                    "-c",
                    "copy",
                    "-f",
                    "mp4",
                    _abs(fixed),
                ],
                scaled_timeout(path),
            )
            shutil.copy2(fixed, path)
        return True
    except Exception:  # noqa: BLE001
        return False


def download_one(
    auth: audible.Authenticator,
    client: audible.Client,
    item: dict,
    dest_dir: Path,
    quality: str = "high",
    fix_chapters: bool = True,
    on_progress: Callable[[int, int], None] | None = None,
    filename: str | None = None,
    force: bool = False,
    cancel: threading.Event | None = None,
) -> DownloadResult:
    """Download, decrypt and remux one book into ``dest_dir``.

    An existing file at the output name counts as already downloaded unless
    ``force`` is set, or its ASIN tag names a *different* book, in which case
    this one is written as ``Author - Title_ASIN.m4b`` instead. Work happens
    in a hidden temp folder inside ``dest_dir`` and is renamed into place, so
    an interrupted run never leaves a partial file under the final name (and
    the scratch space is on the destination drive, not a small /tmp)."""
    raw_asin = item.get("asin")
    asin = valid_asin(raw_asin)
    if asin is None:
        # it goes into a scratch path, an output name and URL paths
        title = item.get("title", raw_asin)
        return DownloadResult(asin=str(raw_asin), title=str(title), path=None, ok=False, error="invalid ASIN")
    title = item.get("title", asin)
    dest_dir.mkdir(parents=True, exist_ok=True)
    out_path = dest_dir / (filename or _dest_filename(item))

    if out_path.exists() and out_path.stat().st_size > 0:
        other = organizer.file_asin(out_path)
        if other and other != asin:
            out_path = dest_dir / _dest_filename(item, with_asin=True)
    plain = dest_dir / _dest_filename(item)
    if (
        not force
        and plain != out_path
        and plain.exists()
        and plain.stat().st_size > 0
        and organizer.file_asin(plain) == asin
    ):
        # downloaded earlier under the plain name, before a colliding edition
        # joined the batch: don't fetch it a second time under the _ASIN name
        out_path = plain
    if out_path.is_symlink():
        # Not this download's own file: a link could point at any file the
        # user can write, and the follow-up stamp would tag it as this book.
        return DownloadResult(
            asin=asin,
            title=title,
            path=None,
            ok=False,
            error=f"{out_path.name} is a symlink, not followed: move it away to download here",
        )
    if not force and out_path.exists() and out_path.stat().st_size > 0:
        return DownloadResult(asin=asin, title=title, path=out_path, ok=True, error="already downloaded", existing=True)

    try:
        target = api.resolve_download(auth, client, asin, quality=quality)
        with tempfile.TemporaryDirectory(dir=dest_dir, prefix=".stacks-") as td:
            raw_ext = ".aaxc" if target.codec.upper() == "AAXC" else ".aax"
            raw_path = Path(td) / f"{asin}{raw_ext}"
            _stream_to_file(target.url, raw_path, on_progress=on_progress, cancel=cancel)
            tmp_out = Path(td) / out_path.name
            _decrypt_and_remux(target, raw_path, tmp_out)
            _verify_decodes(tmp_out, target.codec)
            _verify_runtime(tmp_out, item)

            if fix_chapters and not _has_titled_chapters(tmp_out):
                try:
                    chapters = api.fetch_chapters(client, asin)
                    _inject_chapters(tmp_out, chapters)
                except Exception:  # noqa: BLE001, S110 — untitled/no chapters beats a failed download
                    pass

            _tag_asin(tmp_out, asin)  # last: the chapter remux drops freeform atoms
            os.replace(tmp_out, out_path)  # same filesystem: atomic
        return DownloadResult(asin=asin, title=title, path=out_path, ok=True)
    except Exception as e:  # noqa: BLE001
        return DownloadResult(asin=asin, title=title, path=None, ok=False, error=str(e)[:300])


#: A scratch folder older than this was left by a killed run, not a live one.
STALE_SCRATCH_S = 12 * 3600


def _clean_stale_scratch(dest_dir: Path) -> None:
    """Remove ``.stacks-*`` scratch folders a killed run left behind (each can
    hold a partial download of hundreds of MB). Recent ones may belong to a
    run still in progress, so only old ones go."""
    if not dest_dir.is_dir():
        return
    cutoff = time.time() - STALE_SCRATCH_S
    for d in dest_dir.glob(".stacks-*"):
        try:
            if d.is_dir() and d.stat().st_mtime < cutoff:
                shutil.rmtree(d, ignore_errors=True)
        except OSError:
            pass


def download_many(
    auth: audible.Authenticator,
    client: audible.Client,
    items: list[dict],
    dest_dir: Path,
    quality: str = "high",
    workers: int = 4,
    fix_chapters: bool = True,
    on_task_progress: Callable[[str, int, int], None] | None = None,
    on_task_done: Callable[[DownloadResult], None] | None = None,
    force: bool = False,
) -> list[DownloadResult]:
    """Download several books concurrently. `on_task_progress(asin, done, total)`
    and `on_task_done(result)` are called from worker threads — keep them
    fast and thread-safe (a rich Progress object is fine)."""
    require_ffmpeg()
    _clean_stale_scratch(dest_dir)
    results: list[DownloadResult] = []
    # one task per ASIN: a book queued twice would race two workers onto one file
    items = list({it["asin"]: it for it in items}.values())
    names = dest_filenames(items)

    cancel = threading.Event()

    def _work(item: dict) -> DownloadResult:
        asin = item["asin"]
        cb = (lambda done, total: on_task_progress(asin, done, total)) if on_task_progress else None
        return download_one(
            auth,
            client,
            item,
            dest_dir,
            quality=quality,
            fix_chapters=fix_chapters,
            on_progress=cb,
            filename=names[asin],
            force=force,
            cancel=cancel,
        )

    # Not a `with` block: its exit waits for every queued book. On Ctrl-C,
    # drop the queue, tell running downloads to stop at their next chunk,
    # and wait only for those to wind down.
    ex = ThreadPoolExecutor(max_workers=max(1, workers))
    try:
        futures = {ex.submit(_work, item): item for item in items}
        for fut in as_completed(futures):
            result = fut.result()
            results.append(result)
            if on_task_done:
                on_task_done(result)
    except BaseException:
        cancel.set()
        ex.shutdown(wait=True, cancel_futures=True)
        raise
    ex.shutdown(wait=True)
    return results
