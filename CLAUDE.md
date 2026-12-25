# CLAUDE.md — working notes for whoever (human or agent) picks this up next

This file is for you, not for end users — see README.md for that. It exists
so a fresh Claude Code session (or a human skimming the repo) doesn't have
to re-derive project state from scratch.

## What this is

`stacks` is a pip-installable CLI (`src/` layout, `pyproject.toml`, console
entry point `stacks`) that downloads audiobooks from Audible, decrypts them
(AAX/AAXC via ffmpeg's native demuxer support), stamps full metadata + cover
art, and organizes them into `Author/Title/` folders. It has both an
interactive menu (`stacks` with no args) and scriptable subcommands.

## Module map

| File | Responsibility |
|---|---|
| `config.py` | Config and cache folders (platformdirs, or `$STACKS_HOME`), the one-time move out of `~/.stacks`, `Settings` dataclass. No network. |
| `auth.py` | Interactive login wizard, auth-file import, status/logout, the opt-in keyring for the file's password. Wraps `audible.Authenticator`. |
| `session.py` | One-liner context manager: load auth -> open `audible.Client`. |
| `api.py` | Library fetch (paginated, cached; `load_cached_library` is the one reader of the cache; `valid_items`/`clean_item` drop items without a valid ASIN and fields of the wrong type, once, at load), chapter fetch, license-request → `DownloadTarget` resolution, companion-PDF fetch (cookie-gated + public fallback). |
| `crypto.py` | AAXC voucher decrypt: a thin wrapper over `audible.aescipher.decrypt_voucher_from_licenserequest` that types its errors (`VoucherDecryptError`). |
| `downloader.py` | Stream-download the encrypted file, ffmpeg decrypt+remux to `.m4b`, best-effort chapter injection, concurrent batch orchestration. `ffprobe()` is the one ffprobe call (audit uses it too). |
| `tagger.py` | Stamps an Audible library `item` dict onto an `.m4b`'s MP4 atoms + cover art. Pure — no matching, no network beyond cover image fetch. `stamp` reads and saves through file objects opened without following a link (`_open_regular`), so the guard holds at the write, not only in callers. |
| `matcher.py` | Fuzzy-matches an arbitrary local `.m4b` back to a library item (ASIN tag → filename → title → title+duration → tokens/prefix+duration; an ASIN in the tag or name that the library lacks is refused, not guessed past). Used by `enrich` for files that didn't come from `stacks download`. |
| `organizer.py` | Folder-layout planning with narrator→year→ASIN disambiguation, author-alias clustering/suggestion. Writes the per-book sidecars via `absmeta`. |
| `absmeta.py` | Maps an Audible product dict onto Audiobookshelf's `metadata.json` schema, and writes it plus the raw dump as `audible.json`. Pure, no network. `names` and `series` are the one reader of an item's authors/narrators and of its series; every module goes through them. |
| `audit.py` | Read-only ffprobe/mutagen report on a folder of `.m4b`s. |
| `doctor.py` | Preflight diagnostics (ffmpeg+AAXC support, auth/device-identity, library cache, download-dir writability/space, optional live API probe). Pure/injectable check functions, testable without a real environment. |
| `ops.py` | One implementation per shared operation (enrich, organize plan/apply, metadata, PDFs, audit), returning result objects. `enrich` and `plan_organize` skip a symlinked file and list it (`SYMLINK`) rather than retag or move it; `utils.m4b_files` still lists links for the read-only callers. Never prompts, prints or exits; `cli.py` and `interactive.py` gather inputs, call it, and print with the `render_*` functions in `ui.py`. |
| `catalog.py` | Presentation-layer search/labeling over the cached library, used by both `cli.py` and `interactive.py`. |
| `ui.py` | Rich theme, banner, table/progress-bar factories — all the "snazzy" visuals live here — plus the shared renderers for `ops.py` results and doctor checks. |
| `interactive.py` | The menu-driven flow. Two functions (`pick_books`, `run_downloads`) are deliberately public because `cli.py`'s `download` command reuses them when invoked without explicit ASINs. |
| `cli.py` | Typer app; every subcommand is a thin wrapper calling into the modules above. |
| `utils.py` | Shared helpers: name normalization and `sanitize`, atomic file writes, `m4b_files` (the one way books are listed), `https_client` (the one https-only HTTP client), `INVISIBLE` (bidi/zero-width characters kept out of names and output), `redact_customer_id` (masks the account id in any Audible error text before it is shown). |

`matcher.py`/`tagger.py`/`organizer.py`/`audit.py` are near-verbatim ports of
four standalone scripts that were run against a real 262-book Audible
library in a prior session and worked cleanly (100% chapter/cover/tag
coverage, correct disambiguation, correct alias merging). That logic is
proven. Tests in `tests/` cover it with synthetic data.

## Download path — VERIFIED (2026-08-03)

The full license-request → AAXC-decrypt → ffmpeg-remux path has now completed
real end-to-end runs against a live account (3 books: Cricket in Times Square,
Alien: Out of the Shadows, Ponzi Supernova). Each produced a valid `.m4b` that
decodes to clean stereo narration (mean ≈ −21 dB), with titled chapters and
embedded cover art. Two real bugs surfaced and were fixed during that run:

1. **Download UA (`downloader._stream_to_file`).** The CloudFront audio
   endpoint 403s a browser User-Agent; it only serves the file to an
   Audible-app UA. Fixed by streaming with `api.AUDIBLE_UA`
   (`Audible/671 CFNetwork/...`). The website/PDF routes still use
   `api.BROWSER_UA` — don't unify them.
2. **AAXC vs AAX detection (`api.resolve_download`).** Modern Audible serves
   **AAXC** (voucher-encrypted) even when the license reports
   `content_format: "AAX_22_64"` and `drm_type: "Adrm"` — the downloaded file's
   brand is still `aaxc` and ffmpeg needs `-audible_key`/`-audible_iv`, not
   `-activation_bytes`. Feeding `-activation_bytes` to an AAXC file does NOT
   error — ffmpeg silently stream-copies the still-encrypted audio, yielding a
   valid-looking container whose audio decodes to ~27-channel garbage. Detection
   is now by voucher presence (`content_license.license_response`), not the
   format string. `crypto.decrypt_voucher` is confirmed correct (32-hex-char
   key + iv, accepted by ffmpeg's aaxc demuxer).

Regression-check a suspect decrypt by **decoding**, not probing: a bad decrypt
passes `ffprobe` (container metadata is intact) but `ffmpeg -i file -t 10 -f
null -` throws `channel element not allocated` / decodes as 27 channels.
`downloader._verify_decodes` now does exactly this after every remux (decode
the first 30 s, refuse errors or more than 2 channels), so a bad key fails the
download instead of producing a garbage `.m4b`.

Legacy true-AAX (voucher-less, `activation_bytes`) and DRM-free branches exist
but haven't been exercised against a real file — no AAX-only titles were in the
test account.

### Fast iteration title

`stacks download "Ponzi Supernova"` (ASIN B06Y4G67WB, free, ~72 MB) was the
quickest real download to test with (2026-08). Audible denied it on
2026-12-25, but it denied a purchased book the same way, so see the
live-audible note below before blaming the title; no run since has shown
whether it downloads again.

## Running tests

```bash
pip install --require-hashes -r requirements-dev.txt   # the lock CI installs
pip install --no-deps --no-build-isolation -e .   # with the locked setuptools
pip check          # the lock satisfies pyproject.toml
pytest -q -rs      # all offline; the ffmpeg round-trip tests skip if ffmpeg is absent
ruff check . && ruff format --check .   # both silent; config in pyproject.toml
mypy               # checks src; config in pyproject.toml
deptry src         # no missing, unused or transitive-only imports
```

CI fails on any skipped test, any ruff, mypy, deptry or `pip check`
finding, and an unformatted file. `requirements-dev.txt` is pip-compile
output from pyproject.toml; after changing a dependency, regenerate it with
the command in README.md ("Development"), from Python 3.11.

CI's `platform-folders` job runs only `tests/test_migration.py`,
`tests/test_home_dir.py` and `tests/test_config.py` on Windows and Intel
macOS, so the move's platform branches run for real. There a skip fails
the job unless it is on Windows and its reason starts with `platform:`
(`PLATFORM_SKIP` in `tests/conftest.py`, used by the `posix_modes`,
`posix_uids` and `needs_symlinks` markers there): use one of those markers
for a test that can't run on an OS, never a bare `skipif`. All three are
Windows-only, so macOS allows no skip; a marker for a macOS-only gap would
need the job's check changed too. The lock is compiled on Linux,
so Windows also installs `.github/ci-tools/windows.txt` (colorama,
pywin32-ctypes); regenerate it with `pip-compile --no-header
--generate-hashes` in that folder if the lock gains a Windows-only
dependency. cryptography has no Intel macOS wheel, so that runner builds it
from the locked sdist, with unpinned build tools (see "Known exception:
unpinned build tools for cryptography on Intel macOS" below).

Typing notes: mypy type-checks calls into `audible`. Its `Client.get`/`post`
annotate `**kwargs` as `dict[str, Any]`, so each query-parameter keyword line
in `api.py` carries `# type: ignore[arg-type]` (`warn_unused_ignores` flags
them once audible fixes the annotation). mutagen declares
`FileType.tags = None`, so go through `utils.mp4_tags` to get a file's
tags. There is no `py.typed`: stacks is a CLI, not a library.

## Audiobookshelf sidecars (2026-08-27)

`organizer.apply_plan` used to dump the raw Audible product dict (~156 keys)
into each book folder as `metadata.json`. That name is Audiobookshelf's
`absMetadata` source, which is **last in ABS's default precedence and therefore
highest priority** — above folder structure and embedded audio tags. ABS
type-checks each key and silently drops mismatches, and its `stringArray`
validator filters out non-strings, so `authors: [{name: ...}]` validated down
to `[]` — ABS authoritatively setting every book's authors and series to empty.
Reported against a real 261-book library.

Now: the product fields go to `audible.json` (a name ABS ignores) and
`absmeta.py` builds a real ABS-schema `metadata.json` alongside it. Since
2026-12 `audible.json` holds only the keys in `absmeta.RAW_KEYS`, not the
whole library item: ABS serves book folders to every user of the server,
and an item can carry account data. A sync requests only
`api.LIBRARY_GROUPS`, which leaves out the account groups (order details,
price, listening status, the user's own review), but a cache synced by an
older stacks still holds them until the next sync. A key `build_metadata` or an ASIN reader starts
using must be added to `RAW_KEYS`, or it will be missing from `audible.json`. Things to keep in mind
when touching `absmeta.py`:

- Only keys in `ABS_KEYS` may be written, in ABS's expected types — a wrong
  type is worse than a missing key, because ABS overwrites with the empty
  validated value rather than falling through to the next source.
- A series sequence is parsed by ABS with `/ #([^#\s]+)$/`. A sequence
  containing whitespace or a second `#` would be swallowed into the series
  *name*, so `_series` drops the sequence rather than mis-name the series.
- Chapters are all-or-nothing in ABS (one bad entry rejects the whole array),
  hence `clean_chapters` returning None instead of a partial list. Nothing
  currently passes chapters — the `.m4b`'s embedded chapters already reach ABS
  through `audioMetatags` — but `chapters_from_audible` is there for the
  `api.fetch_chapters` payload if a caller wants them.
- `abridged` comes from an explicit `format_type` map, never
  `fmt != "unabridged"`: Audible uses `original_recording` for lecture series
  and audio-first works (238/18/4 unabridged/original_recording/abridged in a
  261-book sample), so the naive comparison mislabels ~7% of a library.
  Unrecognized formats are left out.
- A key with no value (None or `[]`) is left out, never written. ABS's
  `AbsMetadataFileScanner` skips a null, and skips an empty array only for
  authors/genres/tags/chapters — an empty `narrators` or `series` *is*
  applied, blanking what ABS read from the audio tags.
- Entities are decoded in a loop (`utils.unescape_all`, `utils.strip_html`) because
  Audible summaries are sometimes double-encoded — one `html.unescape` pass
  leaves `&amp;` behind, or reveals markup that then still needs stripping.
  `strip_html` runs the stdlib `html.parser.HTMLParser` (no tree, no
  BeautifulSoup) and parses the raw string *first*, decoding leftovers in the
  extracted text afterwards; it reparses only when the input holds an encoded
  tag (`&lt;p&gt;`). Decoding before parsing turned a correctly encoded
  `n&lt;m` into a tag that swallowed the rest of the summary.
  Known limits of `strip_html`: a `<` counts as markup only if it begins a
  well-formed tag, comment or declaration, so text shaped exactly like a tag
  (`<grades 3-7>`) is still dropped. Tags of raw-text elements (`script`,
  `style`, `title`, `textarea`, `xmp`, `iframe`, `template`, ...) are never
  markup: html.parser would read everything after them as raw text and the
  rest of the summary would vanish, so they come out as text, body included.
  The parser subclass emits a line break for `<br>` and for the end tag of
  `p`, `div`, `li` and `h1`-`h6`. BeautifulSoup was dropped because building
  and fixing up its tree went quadratic on deeply nested `<p>`/`<div>`, and
  inserting the breaks as text before parsing matched a `>` inside a quoted
  attribute. A numeric character reference with too many digits for `int()`
  (`&#` + 5000 digits) becomes U+FFFD before decoding instead of raising.
  Keep it linear — `tests/test_utils.py` times hostile inputs.
- `publishedYear`/`publishedDate` are the *recording's* release date, not the
  work's publication date. That's the honest value for an audiobook library;
  just don't describe it as the book's publication year. `utils.release_date`
  is the one place that picks it (release_date → issue_date →
  publication_datetime); the organizer's year rung uses it too, and only a
  four-digit year ever reaches a folder name. Before 2026-12 the year rung
  tried the keys in the opposite order (publication_datetime first). The
  change is deliberate — publication_datetime is a UTC timestamp that can
  land in the next or previous year — but it means a year-disambiguated
  folder from an older stacks can get a different name on a new organize.
  Likewise, since 2026-12 `sanitize` and `fit_bytes` strip a trailing `.`
  left by a cut (PR 47). Existing folders keep their old names: organize
  lists only the top level of the folder it is given, so `stacks organize
  <library>` never sees a book already filed in `Author/Title./`, and a
  redownload replaces the old copy where it is (`_old_copy`). Only new
  placements get the new name. The one way an old folder is left behind is
  organizing that single book folder on its own (`stacks organize
  "Lib/Author/Title." --out Lib --apply`): the .m4b moves and the folder
  keeps only `metadata.json`/`audible.json`/`.stacks-metadata.sha256` (and
  cover). `apply_plan` reports that as a `WARN` line (`_sidecars_only`:
  nothing else in it, `audible.json` naming this ASIN) and never deletes it.
- Migration: renaming doesn't clean up files already on disk, so
  `stacks metadata <library>` (menu: 🧾) rewrites the sidecars for an existing
  tree, and `apply_plan` refreshes them even on its `SKIP (exists)` path.
- `metadata.json` is shared: ABS writes it too ("store metadata with item"),
  and people edit it. Each time stacks writes one it records the sha256 of
  the exact bytes in `.stacks-metadata.sha256` (sha256sum format; ABS skips
  dotfiles). `write_sidecars` replaces an existing `metadata.json` when its
  bytes match that digest, so a later change to `build_metadata` never
  freezes stacks' own files. Fallbacks for folders from before the digest:
  a legacy raw dump; exactly what stacks builds from the `audible.json`
  beside it; or — only when no digest was ever recorded — a file with this
  book's `asin`, only ABS-schema keys in stacks' types, and no `chapters`
  (ABS's own saved file always has `chapters`; stacks has never written
  one). That last rule would also accept a hand edit of a pre-digest stacks
  file — a one-time cost of migrating. Anything else is kept and reported;
  `stacks metadata --force` / `stacks organize --force` (menu: a confirm
  prompt) replace it. `audible.json` is stacks' own and always rewritten.
  All of these go through `utils.atomic_write` (temp file, fsync,
  `os.replace`), so a planted symlink is replaced, never written through.
- Replace-by-rename has a cost: the write needs write permission on the
  book *directory*, not just the file, and the new file starts out owned by
  the process. `atomic_open` copies the old file's mode and tries
  `fchown` to its owner/group; that only succeeds as root (or for the same
  owner), so otherwise the replaced file ends up owned by whoever ran
  stacks. A library owned by another user (say, the ABS container's) needs
  stacks to run as that user or with group write. A folder whose sidecars
  can't be written (read-only, full disk) is reported and skipped; the rest
  of the run goes on.
- `organizer._taken` decides whether a destination folder already holds
  another book. Any .m4b in it other than the planned file must carry this
  book's ASIN (tag or `_ASIN` name): Audiobookshelf reads every audio file
  in a folder as one book, so a renamed or unidentifiable file there would
  merge the two. The planned file itself is identified by its tag or name,
  else the folder's `audible.json`, else its `metadata.json`, so a folder
  organized before 2026-08-27 (raw-dump `metadata.json`, no `audible.json`,
  an .m4b with neither ASIN tag nor `_ASIN` name) is matched and migrated
  instead of being copied again into an `[ASIN]` folder.
- The flip side: a planned-name .m4b that can't be identified at all (no
  ASIN tag, no `_ASIN` in its name, and no `audible.json`/`metadata.json`
  beside it), or any other .m4b in the folder that isn't this book (another
  ASIN, or none), means another book is there, so the new book goes to the
  `Title [ASIN]` folder instead of being written beside it. If that folder
  is taken too, the book is skipped with
  `SKIP (destination holds another book)`, which `organize` (CLI and menu)
  prints as a warning and leaves out of the "organized N book(s)" count.
- A folder that already holds the book under another file name (its
  sidecars name this ASIN, and its .m4b has no ASIN of its own) is
  `organizer._stray`: the book is skipped with
  `SKIP (book already there under another name)` rather than placed in an
  `[ASIN]` folder, which would make ABS show it twice. `--redownload` into
  such a folder skips too: the untagged file isn't a copy it may replace.

## Where state lives (2026-12)

`config.home_dir()` is the **config** folder: auth files, their
`.keyring` markers, `keyring-id` and `settings.json`. `config.cache_dir()`
is the **cache** folder: `library.json`, `profile-<name>/library.json` and
`pdfs/`. Without `STACKS_HOME` they are platformdirs'
`user_config_path("stacks", appauthor=False)` and `user_cache_path(...)`
(`~/.config/stacks` and `~/.cache/stacks` on Linux,
`~/Library/Application Support/stacks` and `~/Library/Caches/stacks` on
macOS). With `STACKS_HOME` everything is under it as before (cache in
`cache/`), and no migration runs; CI's live login relies on that. Both go
through `_private_dir`: created 0700, a non-folder or another user's folder
refused (`HomeDirError`), and an existing folder tightened to 0700, except
a `STACKS_HOME` the user made and the `cache/` folder inside it (both are
created 0700 when missing). The library cache is account data, so the
cache folder is 0700 too.

`config._roots()` runs `_migrate` once per process (keyed by the three
paths, so tests get a fresh one). It moves `~/.stacks` only when
`STACKS_HOME` is unset and `~/.stacks` is a real folder (checked with
`lstat`, so never a link) owned by the user and holding an `auth-*.json` or
`settings.json` (checked first, links followed, so an empty or dangling
link is ignored, never an error). A `~/.stacks` owned by another user is
never read or moved: `Migration.warnings` names the owner (nothing when it
is readable and has no config), and `legacy_auth_files()` skips it. When
the config folder already holds a login or settings (`_has_config(cfg)`),
stacks always uses it: that is a move made earlier, with an older stacks
writing to `~/.stacks` since, and the report only warns that `~/.stacks`
still holds those files (`Migration.moved` is False), that deleting or
moving them stops the warning, and that `stacks doctor` shows it. It lists
`~/.stacks` again first: when another stacks moved it in the meantime,
only `MOVED.txt` is left and there is no warning. It refuses, and this
run falls back to `~/.stacks` with `Migration.error` set
(`config.fallback_reason()`), when the realpath of the config or cache
folder is `~/.stacks`, lies inside it or contains it (checked before
`_has_config(cfg)`, which a link to `~/.stacks` would pass), or when the
config folder holds other files but no config. A `~/.stacks` that is a
symlink is refused the same way:
renaming it would move the link, and its target (a Dropbox or shared
folder) is the user's to place; the warning names `STACKS_HOME=<target>`.
A config folder that is a symlink (checked with `os.path.islink`, so a
dangling one too) is refused the same way, naming its path: `rename` of a
folder onto a link fails with a bare "Not a directory".

The move is `os.rename(~/.stacks, config)`, then
`os.rename(<config>/cache, cache)` when the cache folder is missing or
empty and neither side is a link. **Why a single rename:** it can't
half-finish, and nothing is copied or deleted, so there is no journal,
resume or rollback to get wrong (an earlier per-file version had all three,
and a `samefile` check that followed links could unlink the only copy).
**Why no copy across filesystems:** a copy is exactly the half-finished,
two-copies state the rename avoids; EXDEV and any other `OSError` leave
everything in place and fall back to `~/.stacks` for that run. Windows'
rename won't replace even an empty folder, so there (`config._WINDOWS`) an
empty config folder is `rmdir`ed first. ENOENT, or config found in the
config folder after a failure, means another stacks moved it at the same
moment, and this one uses the config folder without a report. A failed
cache rename is only a warning; `MOVED.txt` (left in a recreated, 0700
`~/.stacks`) then names where the cache really is, and `doctor.check_folders`
warns for as long as `<config>/cache` exists apart from the cache folder.

User-facing advice about the move lives in one place each:
`config.older_stacks_note` (an older stacks still reading `~/.stacks`) and
`config.leftover_cache_note` (a cache the move left behind). MOVED.txt,
`ui.render_migration` and the doctor hint call them; README's "Moving from
`~/.stacks`" explains the same for users. `config.migrate()` hands the
report out once; the CLI's root callback prints it, and bare `stacks`
prints it after the banner (the menu clears the screen first).
`platformdirs>=4.6` is the floor: the first release that honours `XDG_*`
on macOS.

Tests never see the real folders: conftest sets `STACKS_HOME`, `HOME` and
`USERPROFILE` (Windows' `Path.home()`) into `tmp_path`, pins
`config.legacy_home` there, replaces
`platformdirs.user_config_path`/`user_cache_path` with `tmp_path` paths,
and clears the migration state. `tests/test_migration.py` unsets
`STACKS_HOME` to exercise the move, and monkeypatches `os.rename` to
simulate a failed rename.

## Moving from ~/.stacks: the advice text

The advice stacks prints about an older stacks that still reads
`~/.stacks`, and about a cache the move left in `<config>/cache`, has one
copy each in the code: `config.older_stacks_note` and
`config.leftover_cache_note`. `MOVED.txt`, the move's report, the warning
about files left in `~/.stacks` and `stacks doctor` all build from them;
change the wording there. README's "Moving from ~/.stacks" says the same
in prose and needs the same change by hand.

## Things a next pass might reasonably improve

- `doctor.check_auth` relies on audible's `detect_file_encryption`, which
  returns `"bytes"` for *any* file that isn't JSON. So binary garbage reads
  as "possibly encrypted" (warn), not "damaged" (fail). The probe can't do
  better without the password; the message says "encrypted (or not JSON)".
  The probe is `audible.aescipher.detect_file_encryption`, in the same
  public module as the `decrypt_voucher_from_licenserequest` that
  `crypto.py` wraps; if a future audible moves it and the import fails,
  doctor gives the same warn rather than calling the file damaged.

- The live download path is tested by `.github/workflows/live-audible.yml`,
  run by hand (workflow_dispatch, main only). It downloads the book named
  by its `asin` input (default 1524779261, a purchased book) with a
  CI-only device's auth file held as a `live-audible` environment secret
  (`STACKS_AUTH_CI`, plus `STACKS_AUTH_CI_PASSWORD` if encrypted), then
  decodes the whole file. CI on pushes and PRs stays offline.
  On 2026-12-25 its first runs were denied for every title, free and
  purchased alike (`RequesterEligibility`/`Membership` and
  `CustomerThrottled`/`Ownership`). That matches mkb79/Audible issue 909:
  Audible denies licenses to iPhone registrations made before audible
  0.13.1 (32-hex-digit serial, old app profile), and a fresh registration
  cleared it there. `doctor.check_auth` warns about such a registration.
  Confirmed here the same day: the old login came from a stale tool install
  still on audible 0.12; a login made with 0.13.1 was granted, and the run
  downloaded Atomic Habits (5 h 36 min) and decoded the whole file as
  stereo AAC with chapters and cover (stacks 0.2.0, main 19ad7c6).
- `downloader._inject_chapters` is best-effort and only fires when ffmpeg's
  native chapter parsing comes up empty/untitled. Until 2026-12 it read
  `payload["chapters"]`, but `api.fetch_chapters` returns `content_metadata`,
  whose chapters are under `chapter_info.chapters` — so it never fired, and
  its `-map_metadata 1` would have wiped the book's tags if it had. It now
  parses via `absmeta.chapters_from_audible`, keeps tags/streams from input 0,
  and asks for `chapter_titles_type="Flat"` (audible-cli's request shape).
  Covered by an ffmpeg round-trip test; still not run against a live book
  whose container lacked chapters (every real download so far had them).
- `_stream_to_file` checks the byte count against Content-Length and resumes
  with Range after a drop. An early close does NOT raise in httpx — the
  iterator just ends — so without the check a truncated book remuxes cleanly.
  A response with no Content-Length can't be checked that way, so after the
  remux `_verify_runtime` refuses an output shorter than the item's
  `runtime_length_min` by more than `matcher.runtimes_agree`'s tolerance
  (max of 3 min and 5%). An item with no runtime is not checked. The 5%
  is loose for a long book: a 30 h book can lose up to 90 min and still
  pass, so this catches a stream cut off early, not a few missing minutes.
  The failure message points at `stacks library sync`, since a stale or
  wrong `runtime_length_min` in the cache fails the check too.
- ~~No `stacks doctor`/preflight command~~ — done. `stacks doctor` (and the
  🩺 menu entry) checks ffmpeg presence + **AAXC decrypt support** (probes
  `ffmpeg -h demuxer=mov` for `-audible_key`, the accurate signal — note the
  standalone `aax` demuxer ffmpeg lists is CRI's unrelated format; a build
  without it is a `fail`), ffprobe (a `fail` too: `_verify_decodes` needs it,
  and `require_ffmpeg` refuses a batch without it),
  auth file + the three device-identity fields the voucher key derives from
  (opening an encrypted file with its keyring password when the profile
  uses one), whether the keyring is in use and its password still works,
  library-cache freshness, and download-dir writability/free space. `--online`
  adds a live single-item library call to confirm the token isn't expired.
  Exit code is nonzero only on a hard `fail`. It notably catches the gap
  `downloader.require_ffmpeg()` misses: an ffmpeg that exists but can't do AAXC.

## Design decisions and known exceptions (2026-12)

These record why stacks keeps code that an off-the-shelf tool might seem to
cover, and where it knowingly falls short of the zero-trust defaults.

### Why not an audible-cli plugin

audible-cli (checked: the 0.6.0 wheel from PyPI, and its GitHub README)
already does the license request, the download with resume, cover/chapter/PDF
fetches, library export and login, and it loads plugins from the
`audible.cli_plugins` entry point. stacks keeps its own versions because:

- **What stacks is for isn't in audible-cli.** audible-cli stops at the
  encrypted `.aaxc` plus a voucher file; it never runs ffmpeg (no call to it
  in the 0.6.0 package). stacks' value is everything after that: the
  ffmpeg remux to `.m4b`, the decode check that catches a wrong key
  (a bad decrypt passes ffprobe), chapter injection, tagging, matching files
  from elsewhere, the `Author/Title` layout with collision handling, ABS
  sidecars, audit and doctor. As a plugin, all of that would still be
  stacks' own code; only the download half would move.
- **The download half is small and already leans on `audible`.** Login,
  token refresh, the API client and voucher decryption are the `audible`
  package's (audible-cli is built on the same package). What stacks adds
  is the request shapes (copied from audible-cli), https-only and
  truncation checks on the stream, and a cookie jar scoped to Audible's own
  domain for owner-gated PDFs.
- **One tool, one config.** A plugin would make users install and
  configure audible-cli (its own profiles and auth files) to get a stacks
  feature; stacks would also have to track audible-cli's plugin interface
  and its async download internals, which are not a documented API.
- **Licence.** audible-cli is AGPL-3.0-only, so vendoring or importing it
  would bring AGPL terms into stacks, which is MIT. That is not a reason
  unique to audible-cli, though: the `audible` package stacks already
  imports is AGPL-3.0-only too (checked in its 0.13.1 metadata). The owner
  decided (2026-12-25) to keep stacks MIT with a README note on that
  dependency: stacks doesn't bundle `audible`, and anyone redistributing the
  two together takes on the AGPL terms. Don't vendor `audible` code into
  stacks, which would change that.

Revisit if audible-cli grows a documented download API, or if stacks'
download code needs a fix audible-cli already has.

### Why stacks writes ABS sidecars and tags itself

The alternative is to stamp only the ASIN and let Audiobookshelf's Quick
Match and Embed Metadata fill in the rest. stacks doesn't rely on that
because:

- **It works without ABS.** Players that read the `.m4b` directly (phones,
  Rockbox, Plex/Jellyfin) see only embedded tags; many stacks libraries have
  no ABS server at all.
- **It works offline of ABS and with ABS's own data off.** The sidecar and
  tags are there at the first scan, without a match step per book or per
  library.
- **The data is the user's own library record.** ABS's Audible provider
  (`server/providers/Audible.js`, checked on GitHub) looks an ASIN up on
  `api.audnex.us`, a third-party mirror of the public catalog, and searches
  `api.audible.<tld>/1.0/catalog/products`, with no authentication. stacks
  already holds the same product record from the user's library, so it
  needs no extra service and no catalog lookup per book.
- **ABS's sidecar precedence is the reason the sidecar exists.** ABS ranks
  `metadata.json` above embedded tags, and stacks once wrote the wrong shape
  there (see "Audiobookshelf sidecars" above), so writing a correct one is
  also the repair path for libraries organized by older versions.

Only product data goes into the `.m4b`. Embedded tags are served by ABS to
every user of a library, so account data stays out: until 2026-12 the
tagger wrote a `----:com.apple.iTunes:PURCHASE_DATE` atom, and `stamp` now
removes it from any file that carries stacks' ASIN atom (`enrich` lists
books recursively, like `audit` and `metadata`, so one run covers an
organized library). The `SKU` atom
stays: it is the catalog's id for the edition (`BK_RECO_000123`-style), the
same for every buyer, not an order or account value.

Not verified here: whether Quick Match would produce the same series,
narrator and genre values as `absmeta.build_metadata` for a real library,
and how ABS's prober reads a freeform `----:com.apple.iTunes:ASIN` atom.

### Known exception: questionary internals in the menu

`interactive._key_select` makes a menu shortcut key select and submit in
one press. questionary's documented `use_shortcuts` only moves the pointer
(Enter then submits), so the function imports
`questionary.prompts.common.InquirerControl`, finds it in the prompt's
layout, and adds key bindings that set its `pointed_at`/`is_answered` and
exit the application. None of that is public API; it was written against
questionary 2.1.1 (the locked version), and pyproject's `<3` bound is the
only guard. If a questionary release breaks it, fall back to plain
`use_shortcuts=True` (one extra Enter) rather than patching deeper.
`tests/test_key_menu.py` drives `_key_select` through a pipe input, so a
break shows up there.

The menu's `_new_file_password` and `auth.choose_file_password` both ask
for a new auth-file password twice but are not duplicates: the menu's uses
questionary (Ctrl-C cancels, a mismatch aborts) and the CLI's uses
typer.prompt (re-asks on an empty entry or a mismatch). Both refuse an
empty password.

### Known exception: long-lived Audible credentials on disk

The auth file holds Audible's refresh token and device private key.
Audible's device-registration model issues no short-lived alternative: the
refresh token lasts until the device is deregistered, and every library
call, license request and voucher decrypt needs it. stacks allows the file
to be saved unencrypted (declining encryption at login, or
`stacks auth import --no-encrypt`), protected only by mode 0600 in a 0700
folder. With a password it is encrypted at rest, and the password is asked
on every run unless the profile opts in to the OS keyring (since 2026-12):
`stacks auth keyring on`, or yes to the offer at login/import, stores it
with the `keyring` package under the service `stacks-cli` and the username
`<profile>@<home id>`. The home id is 32 random hex characters written once,
on the first store, to `keyring-id` in the stacks home (0600), through a
temp file and `os.link`, so it never exists half-written. An empty or
otherwise malformed `keyring-id` fails the store with a message that says
to delete it. It is not
derived from a path, so the entry survives moving the home (or a later move
to the platform folders, which carries `keyring-id` with the auth files), and two
homes, relative `STACKS_HOME`s included, never share an entry. A copy of the
home shares its id, and so its entries, with the original; delete
`keyring-id` in the copy to give it its own. No `keyring-id` means nothing
was ever stored from that home, and stacks doesn't call the keyring.
An empty `auth-<profile>.keyring` marker records the opt-in; without it
stacks never calls the keyring, so a profile that didn't opt in never sees
an unlock dialog. `auth.load` tries the keyring first and falls back to the
prompt, with a warning, when it can't be read or the password no longer
opens the file. Every keyring call is best-effort (a headless Linux box
usually has no backend) and messages name only the exception type, never
its text. `keyring` is a required dependency, not an extra: the opt-in
command then works on any install, it is pure Python (Linux adds
SecretStorage and jeepney; `cryptography` is already there for `audible`),
and stacks does nothing with it until a profile turns it on. Tests run on
keyring's `fail` backend by default (an autouse fixture in conftest) and an
in-memory backend where they need one. The keyring only moves the password
from the user's head to the user's keychain: whoever can unlock that can
open the file. `stacks auth logout` deletes the stored password and
deregisters the device, which is the kill switch for a leaked file.
`auth.keyring_forget` returns True (deleted), False (nothing stored: no
marker, no home id, or a `PasswordDeleteError` after which the entry no
longer reads back) or the exception's type name when the keyring couldn't
delete it. keyring raises `PasswordDeleteError` for real failures too (the
macOS backend for any Keychain error, locked or denied; KWallet for a
cancelled prompt), hence the read-back. Only the first two remove the
marker; a failure keeps both the marker and the entry, and `auth keyring
off` (exit 1) says it is still there; `logout` and `deregister-all` say so
in a warning and still exit 0, since the auth file was removed.
`login` and `import` forget a leftover marker and entry before saving, so a
hand-deleted auth file's password never carries over to the next one.
`keyring_store` touches the marker only after the entry reads back, and
deletes the entry again if the marker can't be written.

### Known exception: unpinned build tools for cryptography on Intel macOS

CI's `platform-folders` job runs on `macos-26-intel`, where cryptography
ships no wheel, so pip builds it from the locked sdist. The sdist itself is
hash-checked, but pip fetches its build backend (maturin, setuptools, cffi)
into an isolated build environment that `--require-hashes` doesn't cover, so
those arrive at whatever versions PyPI serves that day. The build tools'
own dependencies (pycparser for cffi, for example) arrive unpinned the same
way. The job's `actions/setup-python` pip cache is keyed on the lock files,
so a cryptography wheel built with that day's tools can be reused from the
cache on later runs until the lock changes. Pinning them would
mean a hash-locked build-deps file plus `--no-build-isolation`, which could
not be tested on macOS when this was written. The gap affects only that CI
job, which uses no secrets, has a read-only token and publishes nothing.
Revisit if cryptography ships an Intel macOS wheel again (then the gap
closes) or the job moves to arm64.

### Known exception: AAXC key on ffmpeg's command line

ffmpeg takes the AAXC key and iv only as the `-audible_key`/`-audible_iv`
options; it has no option to read them from a file, stdin or the
environment. So for the length of each remux they are visible to other
local users in the process list (`/proc/<pid>/cmdline`). The exposure is
limited: the key decrypts that one book only, and the book itself is being
written to disk in the clear moments later. Legacy AAX `-activation_bytes`
has the same exposure, and that value is per account.

