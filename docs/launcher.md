# The launcher (`vault.ps1`)

One PowerShell script at the repository root installs, starts and stops the app on Windows. It runs in Windows PowerShell 5.1 (the one every Windows 11 PC has) and in PowerShell 7. The full command table is in `docs/architecture.md` (section 4); this page says what the script does today and where it differs from that table.

| Command | What it does |
| --- | --- |
| `.\vault.ps1 install` | `uv sync --locked` in `backend/`, `npm ci` and `npm run build` in `frontend/`. Stops with the install command if `uv` or Node is missing. |
| `.\vault.ps1 run` | Starts the server hidden in the background, waits until `/api/health` answers with the launch id it was started with (below), reads the token from the vault folder and opens the browser at `http://127.0.0.1:8765/#token=<token>` (ADR 0016). Run again while the server is up, it only opens the browser, at the address and with the token of the server that is up (the settings it was started with are in the record in `.run/`), and says so if `config.toml` has changed since. `-NoBrowser` skips that. |
| `.\vault.ps1 stop` | Stops the server that `run` started gracefully: asks it to shut down (`POST /api/shutdown` with the token), so running jobs get their bounded wait, and ends the process only if it cannot be asked or has not exited within 30 seconds, saying so (below). |
| `.\vault.ps1 dev` | Starts the server like `run` and the Vite dev server (`http://127.0.0.1:5173/`) in the window, and opens the browser once Vite answers with its own launch id; Ctrl+C stops both. Refuses to start if something already answers on port 5173. |
| `.\vault.ps1 check` | Checks the vault without changing it (plan section 17): runs `python -m vault.check` in `backend/`, which reads the same settings as the server. Exits with 0 when nothing is wrong and 1 when the check found a problem or could not run. See below. |
| `.\vault.ps1 backup -To <folder>` | Snapshots `vault.db` and copies the original files that are not yet in the folder (below). Safe while the app runs; it does not start or stop the server. |
| `.\vault.ps1 restore -From <snapshot> -To <folder>` | Restores a snapshot, or the latest one of a backup folder, into a new, empty vault folder (below). It never writes over a vault, and it neither starts nor stops the server nor changes the settings. |
| `.\vault.ps1 export -To <folder> [-IncludeTrash] [-Layout folder\|collection]` | Writes every document's original into a new or empty folder, in the folders it was imported from (or by collection with `-Layout collection`), with `manifest.json` and `manifest.csv` (below). Documents in the trash only with `-IncludeTrash`. Safe while the app runs. |

## Settings

The server reads `backend\config.toml` (copy `config.example.toml` there and set `vault.path`), or the file named by the `AIVAULT_CONFIG` environment variable. The launcher never parses that file: it asks the backend (`vault.core.config.load_settings`) for the vault folder, host and port, so it cannot disagree with the server. Without a vault folder it stops with a message, because the app has no database and no token then.

## State and logs

The launcher keeps a process id and the server's output in `.run/` (git-ignored). The record holds the process id and the process's start time, so `stop` never ends a process that only reuses the number, the host, port and vault folder the server was started with, and its launch id (below), which `stop` uses to prove which process answers before it sends the token. The server's console output goes to `.run\server.out.log` and `.run\server.err.log`; the backend's logging holds no document content (see `backend/README.md`).

The record is UTF-8 without a byte order mark, written and read the same way in both editions, because the vault folder in it may have an accented letter in a Windows user name (Windows PowerShell's `-Encoding ASCII` would turn it into `?`). The backend reports the folder to the launcher as JSON with escaped letters, so the console's code page never touches it.

## Starting is serialised and checks the port

`run`, `stop` and `dev` (while it starts the server) hold one lock per checkout (a named mutex over the `.run` folder) around "is it running, start it, write the record". Two commands started together therefore take turns, and the second finds the server the first started, instead of both starting one and the loser deleting the winner's record. A command that cannot get the lock within two minutes stops with a plain message. Windows releases the lock of a process that ended, and the next command takes it over.

Before it starts anything, the launcher also tries to connect to the configured address (and, for `dev`, to Vite's port 5173), and refuses if something answers, so that the usual case (another copy of the app, another dev server) gets a plain message.

That check alone cannot keep the token from another program: one can take the port after it, and the server binds only after its start-up checks, which can take minutes. So readiness is not "something answers". The launcher starts the server, and Vite for `dev`, with a fresh random launch id in the environment variable `VAULT_LAUNCH_ID`; `/api/health` (`backend/src/vault/api/health.py`) and Vite's `/__vault/launch` (`frontend/vite.config.ts`) answer with it, and the browser is opened, with the token, only when the answer holds the same id. No other program, and no other Windows account, can read the environment of the process the launcher started. An answer with any other id, or none, stops the start with a message and ends the process that was started. The id is not a secret once the server is up: anyone may ask `/api/health` for it, and the next start uses a new one.

If start-up does not complete for any reason (the record cannot be written, the server exits or does not answer within 20 minutes, Ctrl+C), the launcher ends the server it started, so no server runs that `stop` cannot find. The wait is long because the first start of an existing vault checks the access list of every file below it, which the backend allows 15 minutes; after ten seconds the launcher says that it is still starting. A server that exits is noticed at once. A record is removed only if it still names the process that was ended (its id and start time): `stop` can end the server of a `dev` that is still open, `run` can then start another one, and `dev` closing later must not forget that one. `dev` ends its server under the lock, like every other change to the record, the same graceful way as `stop` (below) while the record still names it.

## Stopping is graceful

`stop` holds the lock throughout, and does this:

1. It reads the record. A record that cannot be read, or whose process has ended or is another process with the same number, is stale: it is removed and `stop` says the server is not running.
2. It asks `/api/health` on the recorded address and goes on only if the answer holds the recorded launch id, so the request below, and the token in it, can reach no other program. Between that answer and the request the server holds the port.
3. It reads the token from the recorded vault folder and sends `POST /api/shutdown` with `Authorization: Bearer <token>` and the `Origin` of that address, without any proxy (the system's proxy setting is ignored) and with a 5-second timeout. The server answers 202 and then shuts down: uvicorn lets open requests finish for up to 5 seconds and the worker pool lets running jobs end for up to 10 (`backend/README.md`, Stopping the server).
4. It waits up to 30 seconds (`$script:StopSeconds`, which a backend test keeps above those two bounds together) for the process to exit, and only then removes the record, and only if it still names that process. It prints `The server stopped cleanly.`

If any step fails (the record comes from an older launcher and has no launch id, nothing answers, another program answers with another id or none, the token file cannot be read, the request gets no answer or is refused, or the server has not exited after 30 seconds), `stop` prints why, in fixed text that never holds the token or the folder, and ends the process as before: `Stop-Process`, then up to ten seconds for it to go. A job that was running then is queued again at the next start (`JobQueue.recover`). If Windows refuses to end it, or it is still there after those ten seconds, `stop` says so, exits with an error and keeps the record so that it can be run again; the record is never removed on the strength of the request alone.

## The integrity check

`check` runs SQLite's `PRAGMA integrity_check` and `PRAGMA foreign_key_check` on `vault.db` (and on `index.db` if it exists), re-hashes every blob, reports every entry in the blob store that is not a blob (links, hard links, one hash under several names, anything else out of place), and compares the database with the store: versions whose blob is missing, blob rows that no version uses and whose file is gone, blobs that no row records and blobs that no version uses. The report gives the count and kind of each problem and, for blob problems, the content hash; it never prints a file name, a path or a document name, and every message is fixed text. The backend returns 0 (nothing wrong), 1 (a problem was found) or 2 (the check could not run: no settings, no vault folder); the launcher exits with 1 for either failure, with a message that says which.

It only reads: the databases are opened read-only, and nothing is migrated, sealed, moved to `blobs/orphans/` or deleted. Repairing what it finds is a restore from backup or the owner's decision. When `vault.db` has no SQLite side files, opening it creates an empty `-wal` and the `-shm` index, as any SQLite reader of a WAL database does; neither holds database pages.

It can run while the server runs. It takes no launcher lock and touches no record, the database is in WAL mode, so a reader sees one committed snapshot and neither side blocks the other, and blobs are only read. The store and the database cannot be read at the same instant, so every difference between them and every odd entry is looked at once more after the first pass, and one that has gone (an import that finished in between) is not reported. An import that is still copying when the check ends can still show as a blob without a row: run the check again, or with the server stopped, to tell that from damage.
## Backup

`backup -To <folder>` runs `python -m vault.backup` in `backend/` with the backend's own settings, so it backs up the vault the server uses. The folder is resolved against the current PowerShell location (a relative `-To` means the folder you are in, not `backend/`) and goes to Python in the environment variable `VAULT_BACKUP_TO`, never on its command line: Windows PowerShell 5.1 does not escape a trailing backslash inside the quotes it adds around a path with a space, so `"E:\My Backups\"` would reach Python with a stray quote. The backend's lines are passed on as they are, and the launcher stops with the exit code if the backup does not complete.

What ends up in the folder:

```
<folder>\
  backup.lock                          held while a backup runs
  blobs\sha256\aa\bb\<hash>.<ext>        every original file, copied once, read-only
  snapshots\2026-10-17T143005Z\         one folder per backup, named by the UTC time
    vault.db                           consistent copy of the database, read-only
    config.toml                        the settings file, read-only
    local-token                        the app's token (ADR 0016), for your account only
```

The database snapshot is SQLite's `VACUUM INTO`, consistent while the app writes. Only original files the snapshot lists and the folder does not hold yet are copied, each to a temporary name, checked against its hash and its exact size and then given its name, so an interrupted backup or a full disk never leaves a partial file under a final name. `local-token` is copied too, as ADR 0016 says, so a restored vault keeps the token your browser holds; a vault without one yet is backed up without it. `index.db`, `derived\` and `logs\` are left out (the app rebuilds them). The command prints counts and the snapshot's name only, never a file name or the folder. It refuses a folder inside the vault, inside a Git repository or reached through a link or junction, and never overwrites a snapshot; on Windows it makes a new folder private to your account, checks every folder and file below it after writing, and warns if anything in the backup can be read by other accounts (use a BitLocker-encrypted drive). Old snapshots are not deleted yet (the plan's 14 daily and 12 monthly): delete them by hand. A snapshot folder without `vault.db` is a backup that was interrupted and can be deleted; each run makes any file an interrupted run left writable read-only again. Details: `backend/README.md`, section Backup.

## Restore

`restore -From <snapshot> -To <folder>` runs `python -m vault.restore` in `backend/`. Both folders are resolved against the current PowerShell location and go to Python in the environment variables `VAULT_RESTORE_FROM` and `VAULT_RESTORE_TO`, never on its command line, for the reason given under Backup; the variables are put back as they were afterwards. `-From` is one snapshot (`E:\VaultBackups\snapshots\2026-10-17T143005Z`) or the backup folder itself (`E:\VaultBackups`), which means its newest snapshot with a `vault.db`. `-To` is the new vault folder: it must not exist yet or be empty.

What the restored folder holds: `vault.db` (a copy of the snapshot's database, which must pass SQLite's full `PRAGMA integrity_check`), `blobs\` with every original file the database lists, each copied from the backup's store and checked against its hash and its exact size before it gets its name, read-only, `local-token` (so the token your browser keeps still works) and the snapshot's `config.toml`. The app reads its settings from `backend\config.toml`, not from that copy, so to use the restored vault set `vault.path` in `backend\config.toml` to the new folder (the copy's `vault.path` still names the old one) and start the app: it creates `derived\`, `logs\` and `backups\`, updates an older database and queues again any job the snapshot caught running. When the settings name a vault folder that is missing or empty (a replaced drive), the restore may go into that very folder and the settings need no change. Then run `.\vault.ps1 check`.

Everything is written into a new folder beside the target, `.vault-restore-<random>`, which gets the target's name only when all of it is there, so an interrupted or failed restore never leaves anything under that name that looks like a vault. A failed or interrupted run removes its folder; one that was killed leaves it, and the next restore beside it counts it so you can delete it. An original file the backup does not hold, or whose bytes do not match, is counted and left out, the rest of the vault is still restored, and the command exits with 1: `.\vault.ps1 check` on the new vault then lists the missing files by hash. The output is counts and the snapshot's name only. It refuses a target inside the backup folder, inside a vault folder that holds files, inside a Git repository or reached through a link or junction, and a source reached through one. On Windows the new folder is made private to your account before anything is written into it and everything below it is checked afterwards; the app refuses to start on a vault that other accounts can read, so a restore that cannot be private (a drive that keeps no permissions) is refused. Details: `backend/README.md`, section Restore.

## Export

`export -To <folder>` runs `python -m vault.export` in `backend/` with the backend's settings. The folder is resolved and passed exactly as for `backup` (in `VAULT_EXPORT_TO`, never on the command line); `-IncludeTrash` becomes `--include-trash`, and `-Layout folder` or `-Layout collection` (in any case) becomes `--layout folder` or `--layout collection`; any other `-Layout` value is refused with fixed text that does not repeat it, before the backend runs. The folder must be new or empty: an export never writes into a folder that holds anything.

```
<folder>\
  files\School\CSE485\syllabus.pdf   each original, in the folders of its first import
  files\upload.txt                   a browser upload, which has no folders
  manifest.json                      every document's states, title, labels, file properties,
                                     versions, imports, hashes, sizes, and where it was written
  manifest.csv                       the same for Excel, one row per import
```

With `-Layout collection` the originals are laid out by collection instead:

```
<folder>\
  files\Collections\School\CSE485\syllabus.pdf   once in each collection the document is in
  files\Collections\Work\syllabus.pdf             (a nested collection is a nested folder)
  files\Unfiled\Downloads\upload.txt              a document in no collection, in the folders
                                                 of its first import
```

`Collections` and `Unfiled` are fixed folders the export makes, so a collection named `Unfiled` goes to `files\Collections\Unfiled\`. A document in several collections is a copy in each, and the manifest lists every path it was written to (`files`). Tags do not place a file.

Names are made safe for Windows (no `<>:"/\|?*` or control characters, no trailing dot or space, no device name such as `CON` or `NUL`, at most 120 characters), two documents with the same name in a folder (in any case) are both kept as `name.txt` and `name (2).txt`, and every path stays under 260 characters, so Explorer opens all of it; the manifest keeps the original names and folders, and each document's title, labels and the properties its file states (title, author, created, modified; in `manifest.csv` the columns `file_title`, `file_author`, `file_created` and `file_modified`, and the labels one cell holding a JSON list). `manifest.csv` is UTF-8 with a byte order mark, and a cell that would start a formula in Excel (`=`, `+`, `-`, `@`, a tab) gets a `'` in front; `manifest.json` has the exact values. The export is built in a hidden `.vault-export-...` folder beside the target and renamed only when complete; one left by an interrupted export can be deleted. The command prints counts only. Details: `backend/README.md`, section Export.

## The token

The token is never printed. It is in the address handed to the browser, which makes it visible to other local programs for a moment as part of the browser's command line; ADR 0016 accepts that limit and describes the alternative.

## Differences from the plan's table

- `install` does not install `uv` or Node. It stops and prints the `winget` command. Piping a downloaded script into PowerShell is not something a launcher should do silently.
- `install` does not download the embedding and OCR models. Which models are used depends on the spikes that are still to be run (ADRs 0013 to 0015).
- `dev` does not reload the backend: stop and start it after a backend change. It needs the server on `127.0.0.1:8765`, the address the Vite proxy in `frontend/vite.config.ts` is fixed to, and refuses any other host or port (`localhost` can resolve to `::1`).
- `configure`, `update` and `demo` arrive with the features they serve.
- `check` (section 17) is here before Phase 10, where the plan lists it, because its parts (`BlobStore.verify` and `scan`) already exist. It checks the vault the settings name now, not the one a running server was started with.
- `backup` keeps every snapshot; the plan's retention (14 daily and 12 monthly) and the scheduled daily run are not part of it yet.
- `restore` (section 17) is here before Phase 10 too. It queues no re-embedding, because nothing embeds yet and every other derived table (pages, chunks, the keyword index) is in `vault.db` and comes back with it. It takes `-To`, which the plan's line leaves out, because it never chooses a folder by itself.

- `export` (section 17, Phase 10) is here early, laid out by original folder (the default) or by collection (`-Layout collection`).

## Tests

`scripts/tests/launcher.tests.ps1` checks the token shape (including a trailing newline, as lesson 4 in `CLAUDE.md` asks), the address, the process record (including a folder name with letters outside ASCII), the port check, the lock, `stop` when the server cannot be ended, the graceful `stop` against a stand-in HTTP server and a stand-in process (a server that shuts down when asked, with the token from a vault folder with non-ASCII letters and the right `Origin`; one that takes the request and does not exit; a request refused with 401, 403, 500 or 503; nothing answering; another program answering with another id, the id in another case, none or not JSON, which never receives the token or the request; a record without a launch id; a vault folder without its token; a process that can be neither asked nor ended, or that is reported as exited but still runs, whose record is kept; a stale record), a start-up that fails after the server has started, a record that names another process, the launch id (an answer with the same id, another one, none, or not JSON, a process that exits, one that never answers), the token file, how `check` turns the backend's exit code into its own (with a stand-in for Python that records its arguments, in a backend folder of its own), `backup` (no folder, a relative folder, a folder with a space and a trailing backslash, the folder kept off the backend's command line and out of the environment afterwards, a backend that fails, run against an in-process stand-in for Python in a backend folder of its own), `export` (the same, plus `-IncludeTrash`, `-Layout` in any case and with `-IncludeTrash`, and `-Layout` values that are refused without being repeated or the backend run, also from the command line) and how the script is called, in both PowerShell editions. The `Launcher (Windows)` CI job also runs `install`, `run`, a second `run`, `stop` (which must report a clean stop, with `server.shutdown_requested` and `workers.stopped` in the server's log) and a refused start without a vault folder, a refused start on a port something else holds, two `run` commands started together, `dev` with a taken Vite port, `dev` ending its server when Vite ends, and `dev` leaving alone a server that `run` started after `stop` had ended dev's own, and `check` passing the vault (also beside the running server) and failing it, without naming the file, once a stray file is put in the blob store, against a real server (in a vault folder with an accented letter in its name, so the record is read back by the other edition as well), in both editions, using a throwaway vault in the runner's temporary folder. The same job runs `backup` in both editions while the server runs, into a folder with a space, an accented letter and a trailing backslash, checks that two snapshots exist and that the folder is never printed, and checks that a folder inside the vault is refused. It then runs `restore` from that backup folder in both editions into new folders with an accented letter and a trailing backslash, checks that neither folder is printed, that `check` passes the restored vault and that a second restore into it is refused. The script's own tests cover `restore` like `backup` (no snapshot, no target, relative folders, folders with a space, an accented letter and a trailing backslash, both kept off the command line and put back in the environment afterwards, a backend that fails). It also runs `export` in both editions into a new folder with a space and an accented letter and checks the manifests, that nothing is printed but counts, and that a second export into the same folder is refused. Opening the browser is the one step CI cannot show.
