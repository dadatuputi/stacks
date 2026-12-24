"""Report what's actually inside a folder of .m4b files: chapters, cover
art, and tag coverage. Read-only — never modifies anything."""

from __future__ import annotations

import json
import subprocess
from collections import Counter
from collections.abc import Mapping
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from mutagen.mp4 import MP4

KNOWN = [
    ("\xa9nam", "title"),
    ("\xa9ART", "artist"),
    ("aART", "albumartist"),
    ("\xa9alb", "album"),
    ("\xa9wrt", "narrator/composer"),
    ("\xa9day", "date"),
    ("\xa9gen", "genre"),
    ("\xa9cmt", "comment"),
    ("desc", "desc"),
    ("ldes", "longdesc"),
    ("cprt", "copyright"),
    ("stik", "mediakind"),
    ("trkn", "tracknum"),
    ("covr", "cover"),
    ("\xa9too", "encoder"),
]


#: ffprobe reads only headers; longer than this is a hung process (a stalled
#: network mount, a crafted file), and one file must not stall the audit.
PROBE_TIMEOUT_S = 120


def _ffprobe(p: Path) -> dict:
    try:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-of", "json", "-show_format", "-show_streams", "-show_chapters", str(p)],
            check=False,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=PROBE_TIMEOUT_S,
        )
    except OSError as e:  # ffprobe not installed
        return {"_error": f"ffprobe unavailable: {e.strerror or e}"}
    except subprocess.TimeoutExpired:
        return {"_error": f"ffprobe gave no answer in {PROBE_TIMEOUT_S} s"}
    if r.returncode:
        return {"_error": r.stderr.strip()[:200] or f"ffprobe exited {r.returncode}"}
    try:
        d = json.loads(r.stdout)
    except ValueError:
        return {"_error": "ffprobe output was not JSON"}
    return d if isinstance(d, dict) else {"_error": "ffprobe output was not a JSON object"}


def _dicts(value) -> list[dict]:
    return [v for v in value if isinstance(v, dict)] if isinstance(value, list) else []


def inspect(p: Path) -> dict:
    """One file's report. Never raises for a bad file: a broken symlink, an
    unreadable file or ffprobe output missing the usual keys becomes an
    ``error`` entry, so one file can't abort an audit of a whole library."""
    try:
        return _inspect(p)
    except Exception as e:  # noqa: BLE001 — report the file, keep auditing
        return {"file": p.name, "error": f"{type(e).__name__}: {e}"[:200]}


def _inspect(p: Path) -> dict:
    try:
        out = {"file": p.name, "size": p.stat().st_size}
    except OSError as e:  # e.g. a symlink whose target is gone
        return {"file": p.name, "error": f"unreadable: {e.strerror or e}"}
    d = _ffprobe(p)
    if "_error" in d:
        out["error"] = d["_error"]
        return out

    chapters = _dicts(d.get("chapters"))
    out["chapters"] = len(chapters)
    out["chapter_titles"] = sum(1 for c in chapters if (c.get("tags") or {}).get("title"))
    if chapters:
        out["first_chapter"] = (chapters[0].get("tags") or {}).get("title")

    streams = _dicts(d.get("streams"))
    out["audio"] = [s.get("codec_name") or "?" for s in streams if s.get("codec_type") == "audio"]
    out["video"] = [s.get("codec_name") or "?" for s in streams if s.get("codec_type") == "video"]
    fmt = d.get("format")
    if not isinstance(fmt, dict):
        fmt = {}
    try:
        out["duration_h"] = round(float(fmt.get("duration") or 0) / 3600, 2)
    except (TypeError, ValueError):
        out["duration_h"] = 0.0

    try:
        t: Mapping[str, Any] = MP4(p).tags or {}
    except Exception as e:  # noqa: BLE001
        out["mutagen_error"] = str(e)
        return out

    present: list[str] = []
    missing: list[str] = []
    for atom, label in KNOWN:
        (present if atom in t else missing).append(label)
    out["present"], out["missing"] = present, missing
    out["freeform"] = sorted(k.split(":")[-1] for k in t if k.startswith("----"))
    out["other_atoms"] = sorted(k for k in t if k not in dict(KNOWN) and not k.startswith("----"))
    if "covr" in t:
        out["cover_bytes"] = len(bytes(t["covr"][0]))
    return out


def audit_dir(directory: Path, workers: int = 6) -> list[dict]:
    # recursive: an organized library is <root>/<Author>/<Book>/<Book>.m4b
    files = sorted(
        p for p in directory.rglob("*.m4b") if not any(part.startswith(".") for part in p.relative_to(directory).parts)
    )
    with ThreadPoolExecutor(workers) as ex:
        return list(ex.map(inspect, files))


def summarize(rows: list[dict]) -> dict:
    ok = [r for r in rows if "error" not in r]
    errs = [r for r in rows if "error" in r]
    with_ch = [r for r in ok if r.get("chapters")]
    no_ch = [r["file"] for r in ok if not r.get("chapters")]
    covers = [r for r in ok if "cover_bytes" in r]

    tally: Counter[str] = Counter()
    for r in ok:
        tally.update(r.get("present", []))
    ff: Counter[str] = Counter()
    for r in ok:
        ff.update(r.get("freeform", []))

    return {
        "n": len(rows),
        "errors": [(r["file"], r["error"]) for r in errs],
        "with_chapters": len(with_ch),
        "no_chapters": no_ch,
        "fully_titled_chapters": sum(1 for r in with_ch if r["chapter_titles"] == r["chapters"]),
        "covers": len(covers),
        "cover_sizes_kb": sorted(r["cover_bytes"] // 1024 for r in covers),
        "tag_coverage": {label: tally.get(label, 0) for _, label in KNOWN},
        "freeform_coverage": dict(ff),
        "total_files": len(ok),
    }
