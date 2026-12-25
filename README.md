# stacks

Download, decrypt, tag, and organize your Audible library from a single
command-line tool. stacks downloads books (individually or in batch), decrypts
them to plain `.m4b` files, stamps full metadata and cover art, and files them
into an `Author/Title/` library. It provides both an interactive menu and
scriptable subcommands.

```
   _____ __             __
  / ___// /_____ ______/ /_______
  \__ \/ __/ __ `/ ___/ //_/ ___/
 ___/ / /_/ /_/ / /__/ ,< (__  )
/____/\__/\__,_/\___/_/|_/____/

your Audible library, downloaded · decrypted · tagged · shelved
```

## Features

- **Download** — select books from a searchable checkbox picker, or pass
  ASINs, search terms, or `--all` on the command line. Downloads run
  concurrently with per-file progress bars.
- **Decrypt** — Audible delivers audio in an encrypted AAX/AAXC container.
  stacks requests a playback license for each book, derives the decryption key
  from your authenticated device, and remuxes to `.m4b` with ffmpeg
  stream-copy (no re-encoding). It works only on books your account owns.
- **Enrich** — stamps title, author, narrator, series, genres, dates,
  description, copyright, and cover art (up to 2400px), plus ASIN, SKU (the
  catalog id of the edition), publisher, and rating as freeform atoms. Nothing
  about your account (such as the purchase date) goes into the file, since
  Audiobookshelf shows embedded tags to every user of a library; enrich
  removes the `PURCHASE_DATE` atom older versions of stacks wrote (run
  `stacks enrich <library>` once over a library they organized; enrich
  searches subfolders, but skips a symlinked `.m4b` and lists it as
  skipped, since it edits files in place). `stacks enrich` also tags files
  obtained elsewhere by matching them to your library on ASIN, filename,
  title, or title+runtime. A file whose ASIN tag names a book that isn't in
  your library (another account or region, or a book bought since the last
  `stacks library sync`) is left alone, not matched by filename or title.
  The album tag is the book's own title, so players
  that group by album keep each book separate; the series goes in the grouping
  tag as `"Redwall #2"`, the form Audiobookshelf uses. Re-running enrich
  without `--force` only fills in missing tags, so hand edits such as a
  title or author are kept. The ASIN, album, grouping and series tags always
  follow your library, but when a book leaves its series only the series tags
  stacks wrote are removed; ones you set by hand stay. `--force` overwrites
  and removes everything. The Audible rating is now stored as
  `AUDIBLE_RATING`; the old `RATING` atom stacks wrote is removed on the next
  run, and a `RATING` from another tool is left alone.
  Enrich edits each file in place, with no copy kept. When the new tags
  don't fit in the room the file has for them, the tagging library
  ([mutagen](https://mutagen.readthedocs.io/)) moves the audio further into
  the file to make space, and a crash or power cut during that move can leave
  the book damaged. Back up files you have no other copy of before you enrich
  them; a book downloaded with stacks can be downloaded again.
- **Organize** — lays files out as `Author/Author - Title/`, resolving
  same-author/same-title collisions with a narrator → year → ASIN ladder and
  merging author-name variants (`J.R.R. Tolkien` / `J. R. R. Tolkien`) through
  a reviewable alias file. Each book folder also gets an
  [Audiobookshelf](https://www.audiobookshelf.org/)-compatible `metadata.json`
  (see below) and the book's Audible product details as `audible.json`.
- **Companion PDFs** — downloads the reference PDFs some titles ship alongside
  the audio, including owner-gated files.
- **Audit** — read-only health report for a folder of `.m4b` files: chapter
  coverage, cover art, and tag coverage.
- **Doctor** — `stacks doctor` preflight-checks ffmpeg AAXC support, login and
  device identity, library-cache freshness, and download-directory space.
  `--online` adds a live API call to confirm the token is valid.

Every capability is available as a scriptable subcommand; the interactive menu
is a layer on top.

## Requirements

- Python 3.11 to 3.14. The `audible` releases stacks supports (0.13.1 and
  later 0.13 releases) require Python below 3.15.
- [ffmpeg](https://ffmpeg.org/) on `PATH`, version 4.4 or later. Current
  Audible downloads are AAXC, and ffmpeg can decrypt AAXC only from 4.4 on
  (its `-audible_key`/`-audible_iv` options); a build without them still
  copies the encrypted audio into a file that looks valid but won't play.
  `stacks doctor` checks your ffmpeg for AAXC support. ffprobe, which comes
  with ffmpeg, must be on `PATH` too: every download is checked with it.

## Install

```bash
# ffmpeg
brew install ffmpeg          # macOS
sudo apt install ffmpeg      # Debian/Ubuntu

# stacks
git clone https://github.com/<you>/stacks.git
cd stacks
pipx install .               # or: pip install .
```

`pipx` is recommended so `stacks` runs in an isolated environment.

## Usage

Start the interactive menu:

```bash
stacks
```

The first run signs you in to Audible (email, password, and any 2FA/CAPTCHA),
then presents the menu: download, enrich, organize, write Audiobookshelf
metadata, fetch PDFs, audit, run doctor, refresh the library cache, or manage
your account.

Scriptable subcommands:

```bash
stacks doctor                              # preflight checks
stacks auth login                          # one-time sign-in
stacks auth keyring on                     # optional: keep the auth-file password in the OS keyring
stacks library sync                        # cache the library (also runs on first use)
stacks library list --search "sanderson"   # browse the cache

stacks download --all --out ~/Audiobooks   # download everything
stacks download B002V1O3XG B00ABCXYZ0      # specific ASINs
stacks download "project hail mary"        # search terms
stacks download --all -L ~/Library          # skip books already in ~/Library

stacks enrich ~/Audiobooks --dry-run       # see what enrich would change, writing nothing
stacks enrich ~/Audiobooks                 # tag files from any source, subfolders too
stacks organize ~/Audiobooks --out ~/Library --apply   # without --out: ~/Audiobooks/Library
stacks metadata ~/Library                  # refresh Audiobookshelf sidecars in place
stacks pdfs
stacks audit ~/Library
```

Run `stacks <command> --help` for the options on any subcommand, and
`stacks --version` for the installed version. Before the first `stacks enrich`
over a large folder tree, run it with `--dry-run`: it lists each file's match
and the tags it would change, and writes nothing.

`stacks organize <folder>` builds the library in `<folder>/Library` unless you
pass `--out`; the menu's Organize entry offers the same default. Organizing as
part of a download (`stacks download --organize`, or the menu's "Move into
Author/Title folders" question) is different: it files books into
`Author/Title/` folders directly inside the download folder. Organize
leaves a symlinked `.m4b` where it is and lists it as skipped: moving the
link would leave it pointing nowhere if it is relative.

Organize puts each book's companion PDF beside it when it finds one in the
stacks cache folder, where `stacks pdfs` saves them by default. For PDFs
saved elsewhere with `stacks pdfs --out DIR`, pass the same folder as
`stacks organize --pdfs DIR`; the menu's Organize entry looks in the cache
folder only.

Author aliases are read from `author_aliases.json` in the folder being
organized (or the file given with `--aliases`): a JSON object mapping each
spelling to the name to use, such as `{"J. R. R. Tolkien": "J.R.R. Tolkien"}`.
Entries that don't map a name to a name are ignored with a warning; a file that
isn't such an object (invalid JSON, a symlink, or over 8 MB) stops the organize
with an error. `stacks organize --suggest-aliases` writes a proposal to review.

> **Changed after 0.1.0.** Up to 0.1.0, `stacks organize` without `--out`
> built `Library` in the current working directory. It now builds it inside the
> folder being organized. Scripts that relied on the old location should pass
> `--out ./Library`.

`stacks download` skips books that are already on disk: anything in a
subfolder of the download folder, or under a folder passed with
`--library`/`-L`, whose ASIN matches
(read from the book folder's `audible.json`, the file's ASIN tag, or its
filename). Books moved into `Author/Title/` folders are therefore not fetched
again. `--redownload` turns the check off and replaces the existing file, for
example to repair a broken download. With `--organize`, the fresh file then
replaces the organized copy in the download folder, wherever it was filed
(a narrator, year or `[ASIN]` folder too), but only a copy whose own ASIN tag
or filename names the book. A copy is left alone, with a `WARN` line, and
the fresh download stays in the download folder, when only a sidecar vouches
for it, when its folder also holds another book (another book's `.m4b` or
sidecars, or a subfolder), or when the book is filed more than once.
A symlink named like the book in the download folder is not taken as the
download: that book fails with an error until the link is moved away.

`stacks auth login` won't replace an existing login for a profile, since that
would leave the old device registered with Amazon. Run `stacks auth logout`
first (it deregisters the device; if that fails for any reason other than an
expired login it keeps the file and exits 1, and `--keep-device` just deletes
it), or use another `--profile`. The same applies to `stacks auth import`.
`stacks auth import` copies the login and leaves the file you imported in
place, and says so: that file still holds the same refresh token and device
key, so delete it once nothing else uses it.

### Exit status

Commands exit with `0` when they did all their work, and `2` for a usage error
such as an unknown option or a folder that doesn't exist. They exit with `1`
in these cases:

| Command | Exits 1 when |
|---|---|
| `download` | a book failed to download; tagging, a companion PDF or organizing failed for a downloaded book (including a book folder whose sidecars couldn't be written); an ASIN or search term matched no book, or several books with none an exact title match (the books that did match are still downloaded first); no book was selected or matched at all |
| `enrich` | a matched file couldn't be tagged, with or without `--force`; the folder and its subfolders have no `.m4b` files |
| `organize` | the author alias file can't be read; no file matched a book in the library; with `--apply`, a book couldn't be moved or copied into place, or a book folder's `metadata.json`/`audible.json` couldn't be written (an `ERROR` line) |
| `auth status` | a saved login exists but can't be opened (a mistyped password, a damaged file) |
| `auth logout` | the device couldn't be deregistered (or the auth file couldn't be opened), so the auth file was kept; `--keep-device` just deletes it |
| `metadata` | no `.m4b` file under the folder matched a book in the library; a book folder's sidecars couldn't be written |
| `pdfs` | a companion PDF failed to download |
| `audit` | the folder has no `.m4b` files |
| `doctor` | a check failed (warnings alone exit 0) |
| `auth login`, `auth import` | the sign-in or import failed or was cancelled; with `import --keyring`, also when the keyring wouldn't store the password (the file is still imported) |
| `auth deregister-all` | the deregistration failed |
| `auth keyring on` | the password is wrong, the auth file isn't encrypted, or the keyring wouldn't store it |
| `auth keyring off` | the keyring couldn't delete the stored password (it is still there) |

`enrich`, `organize`, `metadata`, `pdfs` and `library list` also exit 1 when
there is no cached library yet. Any command exits 1 when its saved login can't
be opened (for example, a mistyped auth-file password), when the stacks config or
cache folder can't be used safely (for example, it belongs to another user), or when
an unexpected error occurs. Some things are reported without changing the exit
status: books skipped because they are already on disk, files that `enrich`
couldn't match to a book, symlinked `.m4b` files that `enrich` or `organize` skipped,
files that `organize` or `metadata` couldn't match
while others did match, books `organize` left in place because their
destination holds another book or already holds the book under another name
(`SKIP` lines), a `metadata.json` kept because
it differs from what stacks last wrote (`KEPT` lines; `--force` replaces it),
a book placed without its cover image or companion PDF because that file
couldn't be written, a book placed whose original couldn't be removed after a
move across drives, an organized copy `--redownload` didn't replace because
stacks couldn't confirm the file there is the book, because it shares a folder
with other books, or because the book is filed more than once (`WARN` lines),
and files that `audit` couldn't read.

### Sign-in verification codes

If Audible's email or SMS verification code does not arrive, enable an
authenticator app under Amazon → Login & Security → Two-Step Verification and
sign in again. stacks then prompts for a time-based OTP code, which is
generated locally and does not depend on email or SMS delivery.

## Audiobookshelf

`stacks organize` writes two sidecar files into every book folder, plus a
hidden digest of the `metadata.json` it wrote:

| File | Read by | Contents |
|---|---|---|
| `metadata.json` | Audiobookshelf (`absMetadata`) | Title, subtitle, authors, narrators, series (`"Redwall #2"`), genres, tags, published year/date, publisher, description, ISBN, ASIN, language, explicit, abridged |
| `audible.json` | stacks (to recognise the book) | The book's Audible product fields, unmodified: ASIN, title, subtitle, authors, narrators, series, publisher, summaries, release dates, ISBN, language, format, categories |
| `.stacks-metadata.sha256` | stacks | The sha256 of the `metadata.json` stacks last wrote, in `sha256sum` format. While `metadata.json` still matches it, stacks may replace the file on a later run; a `metadata.json` that Audiobookshelf or a person changed is kept unless you pass `--force`. Audiobookshelf skips dotfiles. |

Audiobookshelf reads a book folder's `metadata.json` as its highest-priority
metadata source, above folder structure and embedded audio tags, and discards
any value whose type it does not expect. So the file has to be in ABS's own
schema: authors and narrators as plain strings, a series as `"Name #Sequence"`,
`publishedYear` as a string. The raw Audible record is not in that shape, which
is why it lives under a filename ABS ignores.

The `asin` field is included, so a later Quick Match in Audiobookshelf is an
exact lookup rather than a title guess.

`audible.json` holds product fields only. A library sync asks Audible for
product data only, but a cache synced by an older stacks also has account
data for each book (order details, price, listening progress, your own
review) until the next `stacks library sync`. Audiobookshelf can serve a book
folder to every user of the server, so none of that is written into the
folder. Running `stacks metadata`
over a library written by an older stacks replaces any `audible.json` that
still holds it.

Two details of that mapping are worth knowing:

- **`publishedYear` is the recording's release year, not the book's.** Audible's
  `release_date` records when the *audiobook* was published, so the 1986 Redwall
  novel carries its 2003 recording date. That is the right value for an
  audiobook library, but do not read it as the work's original publication year.
- **`abridged` is mapped from `format_type` explicitly**, never as "anything
  that isn't unabridged". Audible files lecture series, talks and audio-first
  works as `original_recording` (about 7% of a real library), and those are
  marked unabridged, not abridged. An unrecognized format is left unset rather
  than guessed at.

Both files are written by `stacks organize`, and by `stacks metadata <folder>`
for a library that is already laid out (or one book's folder in it):

```bash
stacks metadata ~/Library    # refresh the sidecars in place, no files moved
```

> **Upgrading from stacks ≤ 0.1.0.** Older versions wrote the raw Audible dump
> *as* `metadata.json`. Audiobookshelf accepted it as authoritative and
> validated its mismatched field types down to empty, clearing the author and
> series on every scanned book, and dropping publisher, year and description
> with them. Renaming the file in a new version does not clean up copies
> already on disk: run `stacks metadata <library>` once over an existing
> library to overwrite them, then rescan in Audiobookshelf.

## Configuration

stacks keeps its files in your system's standard folders, found with
[platformdirs](https://pypi.org/project/platformdirs/):

| | Linux | macOS | Windows |
|---|---|---|---|
| Config | `~/.config/stacks` | `~/Library/Application Support/stacks` | `%LOCALAPPDATA%\stacks` |
| Cache | `~/.cache/stacks` | `~/Library/Caches/stacks` | `%LOCALAPPDATA%\stacks\Cache` |

On Linux, `XDG_CONFIG_HOME` and `XDG_CACHE_HOME` move them when set
(platformdirs 4.6 and later, which stacks requires, honour them on macOS
too). Set `STACKS_HOME`
to keep everything in one folder instead: the config files go at its top
level and the cache in its `cache/` subfolder. Both folders are owner-only
(0700) and auth files are 0600. `stacks doctor` shows which folders are in
use.

| File | Folder | Contents |
|---|---|---|
| `auth-<profile>.json` | config | Saved login, optionally password-encrypted at rest |
| `auth-<profile>.keyring` | config | Empty marker: this profile keeps its auth-file password in the system keyring |
| `keyring-id` | config | Random id that names this stacks folder's entries in the system keyring |
| `settings.json` | config | Defaults: `download_dir`, `quality` (`high` or `normal`), `workers`, `auto_enrich`, `auto_organize`, `fetch_pdfs` |
| `library.json` | cache | Library metadata, refreshed by `stacks library sync` |
| `pdfs/` | cache | Downloaded companion PDFs |

Companion PDFs live in the cache folder, which macOS and disk-cleanup tools
may empty; `stacks pdfs` fetches them again.

> **Moving from `~/.stacks`.** Versions before this one kept everything in
> `~/.stacks`. The first run of a newer stacks, without `STACKS_HOME`,
> renames that folder to the config folder, then renames its `cache/`
> subfolder to the cache folder, and says so. Each is a single rename, so
> nothing is copied or deleted, and a move can't stop halfway. `~/.stacks`
> is then recreated holding only a `MOVED.txt` that says where things went.
>
> stacks leaves `~/.stacks` alone and keeps using it, with a warning each
> run, when the move isn't safe or doesn't work: when `~/.stacks` is a link
> (to a synced or shared folder, say), when the config folder is a link,
> when the config or cache folder is a link into it, when the config folder already holds files but no login or
> settings, or when the rename fails, for example because the folders are on
> different filesystems. The warning says `stacks is using ~/.stacks for
> this run`. Move the folder yourself, or set `STACKS_HOME` to keep using it.
> A `~/.stacks` that is empty, or a link to nothing, is simply ignored. One
> that belongs to another user is never read or moved; stacks names its
> owner in a warning each run. Relative links inside `~/.stacks` that point
> outside it break after the move: replace them with absolute ones first. If only the cache can't
> be moved, your login still moves, and the old cache stays in the config
> folder's `cache/` subfolder: `stacks library sync` rebuilds it in the new
> place. That subfolder also holds your downloaded PDFs (`pdfs/`): move
> them to the new cache folder first, or run `stacks pdfs` again; then the
> old one can be deleted. `MOVED.txt` then says the cache is still there,
> and `stacks doctor` warns while that subfolder exists. Doctor can't tell
> it from the cache of an older stacks run with `STACKS_HOME` set to the
> config folder (see below), so delete it only if it is neither.
>
> **An older stacks still looks in `~/.stacks`**, so after the move it no
> longer finds the login and settings that moved. If you have more than one install (say, two
> environments on one machine), upgrade them all, or run the older one with
> `STACKS_HOME` set to the new config folder, for example
> `STACKS_HOME="$HOME/Library/Application Support/stacks" stacks` on macOS.
> That older stacks then keeps its library cache and PDFs in the config
> folder's `cache/` subfolder, separate from the new cache folder (on
> Windows that subfolder is the new cache folder).
> If an older stacks writes a login or settings into `~/.stacks` afterwards,
> stacks keeps using the config folder, and warns each run (as does
> `stacks doctor`) that `~/.stacks` still holds those files, until you delete
> or move them. To use such a login with this stacks, import it under
> another profile name (`stacks --profile <name> auth import <file>`)
> rather than moving it into the config folder, where it could replace the
> login already there.
>
> stacks prints this advice itself: after the move, in `MOVED.txt`, in the
> warning each run while `~/.stacks` holds a login or settings again, and in
> `stacks doctor`.

Settings that are missing take their defaults. A value of the wrong type in
`settings.json` (say `"workers": "4"`), or a `workers` below 1, is replaced by
its default, and a `workers` above 16 by 16, with a warning from
`stacks download` and the menu; `stacks doctor` lists such values too.
`stacks download --workers` takes 1 to 16 and refuses anything else.

### Errors and debugging

A subcommand that hits an unexpected error prints a one-line message and
exits with status 1; the menu prints the message and returns to the menu. Set
`STACKS_DEBUG=1` to print the traceback as well, in either case:

```bash
STACKS_DEBUG=1 stacks download B002V1O3XG
```

The traceback never includes local variables, since they can hold passwords
and tokens, and terminal control characters are removed from error messages.
Check it for file paths and book titles before you share it.

### Keeping the auth-file password in the system keyring

An encrypted auth file asks for its password every time stacks opens it.
To skip the prompt, keep the password in your operating system's credential
store (macOS Keychain, Windows Credential Locker, or a Secret Service such as
GNOME Keyring or KWallet on Linux) through the
[keyring](https://pypi.org/project/keyring/) package. It is off until you
turn it on, per profile:

```bash
stacks auth keyring on     # asks for the password once, checks it, saves it
stacks auth keyring off    # deletes it from the keyring
```

`stacks auth login` and the menu's import offer the same when you choose
encryption, and `stacks auth import --keyring` does it non-interactively.
The entry is stored under the service name `stacks-cli`, as
`<profile>@<id>`, where the id is a random value stacks keeps in the
`keyring-id` file in its config folder (so the entry follows the folder if
you move it).
`stacks auth logout` deletes it along with the auth file, and `stacks doctor`
shows whether a profile uses it and whether the stored password still opens
the file.

If the keyring can't be read (a headless Linux box often has no backend, or
the store is locked), or the stored password no longer opens the file, stacks
says so and asks for the password as before. Anyone who can unlock your
keyring as you can read the password, so this trades the prompt for the
keyring's own protection.

### Multiple accounts

Use multiple accounts with `stacks --profile <name> ...`. Each profile other
than `default` keeps its own library cache under
`profile-<name>/` in the cache folder, so two accounts never overwrite each other's library.

Older versions also cached the account's activation bytes in
`activation_bytes` / `activation_bytes-<profile>`. Nothing reads those any
more, and since they are account key material stacks deletes them the next
time it opens the config folder or `~/.stacks`.

## How decryption works

Audible's apps decrypt audio locally using a key derived from the device
identity and a per-book license issued to your account. stacks asks the same
license endpoint for each book, and the license carries an encrypted voucher.
The [`audible`](https://github.com/mkb79/Audible) package's
`aescipher.decrypt_voucher_from_licenserequest` (the function audible-cli
uses) decrypts that voucher with a key derived from your registered device
and account. The voucher holds the AES key and IV that ffmpeg's AAXC demuxer
needs (`-audible_key`/`-audible_iv`). Legacy AAX files use your account's
activation bytes instead. After the remux, stacks decodes the first 30
seconds of the result to check the decryption: a wrong key gives a file that
still looks valid to `ffprobe` but does not decode. It then compares the
file's length with the book's runtime in your library and refuses a file
that is clearly shorter (by more than 3 minutes or 5%, whichever is more),
which catches a download that was cut short. It works only on books
your signed-in account owns.

Downloading DRM-protected content programmatically may conflict with Audible's
Terms of Service. stacks is intended for personal backups of purchased books.
Do not redistribute its output.

## Development

Install the exact, hash-checked versions CI uses from the lock, then stacks
itself without resolving anything further:

```bash
python -m venv .venv && . .venv/bin/activate
pip install --require-hashes -r requirements-dev.txt
pip install --no-deps --no-build-isolation -e .   # builds with the locked setuptools
pip check                     # the lock satisfies pyproject.toml

pytest -q -rs                 # every test should run; -rs lists any skip
ruff check . && ruff format --check .
mypy                          # settings in pyproject.toml
deptry src                    # imports vs. declared dependencies
```

(`pip install -e ".[dev]"` also works; it resolves the newest versions that
pyproject.toml allows instead of the locked ones.)

`requirements-dev.txt` is generated from pyproject.toml (the runtime
dependencies plus the `dev` extra) by
[pip-tools](https://pip-tools.readthedocs.io/), with the oldest supported
Python so that nothing a newer interpreter skips is left out. After changing
a dependency in pyproject.toml, regenerate it:

```bash
python3.11 -m venv /tmp/pip-tools && /tmp/pip-tools/bin/pip install pip-tools
/tmp/pip-tools/bin/pip-compile --extra dev --generate-hashes --allow-unsafe \
    --strip-extras --output-file requirements-dev.txt pyproject.toml
```

pip-compile keeps the existing pins where they still satisfy pyproject.toml;
add `--upgrade` (or `--upgrade-package NAME`) to move them forward.

### Versions

The version comes from git tags through
[setuptools-scm](https://setuptools-scm.readthedocs.io/): a build of the
commit tagged `v0.2.0` is `0.2.0`, and a build three commits later reads
like `0.2.1.dev3+g1a2b3c4d5`. `stacks --version` therefore names the commit
an install came from. `+unknown` in it means the build found no `v*` tag
(a shallow clone, or no history at all). To release, tag a commit on `main` (`git tag v0.3.0 &&
git push origin v0.3.0`). An editable install takes its version when it is
installed, so reinstall it (`pip install --no-deps --no-build-isolation -e .`)
to see a new one. A tool install (`uv tool`, `pipx`) keeps its own copy of
stacks and its dependencies; upgrade it separately.

The test suite covers the pure logic (title/author matching, filename
sanitization, alias merging, folder-collision disambiguation, preflight
checks, and auth-prompt handling) with synthetic data. It needs no network.
The ffmpeg round-trip tests (decrypt, decode check, chapter injection) need
`ffmpeg` and `ffprobe` on the PATH and are skipped without them; CI fails on
any skipped test, so a full, CI-equivalent run needs ffmpeg installed.

## Acknowledgements

Built on [`audible`](https://github.com/mkb79/Audible) (API client and auth),
[`mutagen`](https://mutagen.readthedocs.io/) (MP4 tagging), and ffmpeg
(decrypt/remux). The licensing and AAXC voucher request shapes follow
[`audible-cli`](https://github.com/mkb79/audible-cli).

## License

MIT — see [LICENSE](LICENSE). That covers stacks' own code.

stacks depends on [`audible`](https://github.com/mkb79/Audible), which is
licensed AGPL-3.0-only. pip installs it separately; stacks does not bundle or
vendor it. If you redistribute stacks together with `audible` (for example in
a frozen binary, container image or other bundle), that combined work is
subject to the AGPL-3.0 as well, including its source-availability terms.
