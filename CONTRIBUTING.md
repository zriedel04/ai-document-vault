# Contributing

## Keeping private data out of Git

This project handles personal documents, so three layers stop them reaching the repository:

1. `.gitignore` keeps vault data, databases, logs, secrets and local config untracked.
2. `scripts/check_repo_safety.py` runs as a pre-commit hook (on the staged version of each file) and in CI (on all tracked files and every file version in the full history).
3. gitleaks scans for secrets in pre-commit and in CI (full history).

The safety check rejects:

| What | Why |
| --- | --- |
| Databases (`.db`, `.sqlite*`, or SQLite content under any name) | Vault data |
| `.env` files, `config.toml`, `*.local.toml` | Secrets and local settings (only `.env.example`, `config.example.toml`, `config.demo.toml` allowed) |
| Keys and certificates, model weights, log files | Secrets, size, content leaks |
| Files in `blobs/`, `derived/`, `backups/`, `exports/`, `logs/`, `eval/private/` | Private data folders |
| Documents, archives and images outside `tests/**/fixtures/`, `demo/corpus/` (images also allowed in `docs/images/` and frontend asset folders), by file name and by file content (PDF, Office, RTF, zip, image signatures and so on) under any name | Synthetic data only |
| Files over 1 MiB (5 MiB for fixtures and lock files) | Keeps the repository small |

The check works from file names, folders, sizes and file headers, so it cannot recognise private text inside an ordinary text or JSON file. Reviewing every diff for that is part of the process. Never weaken the check to get a commit through. Put synthetic files in the fixture or demo folders instead.

If private data is ever committed, deleting the file is not enough: it stays in history. Stop, tell the maintainer, and rewrite history before anything is shared.

GitHub's free plan has no branch protection or push protection for private repositories, so these local and CI checks are the safeguard. Run them.

## Development setup

```
py -m pip install --user pre-commit
pre-commit install
```

Frontend work needs Node 22.13 or newer on an even-numbered line (22.13+, 24 or 26+; see `frontend/README.md`). From `frontend/`, `npm ci` installs the locked dependencies, and the commands in [`frontend/README.md`](frontend/README.md) run the tests, lint, type check and build. Commit `frontend/package-lock.json` with any dependency change. After an API change, regenerate `frontend/openapi.json` and the TypeScript types as described there; CI fails if they are stale.

Backend work needs Python 3.12 and [uv](https://docs.astral.sh/uv/). From `backend/`, `uv sync` installs the locked dependencies, and the commands in [`backend/README.md`](backend/README.md) run the tests, Ruff, mypy and the licence check. CI runs the same checks. Commit `backend/uv.lock` with any dependency change, and add a dependency only if its licence passes `scripts/check_python_licenses.py` (see Licences below).

## Workflow

1. Pick or open an issue.
2. Create a branch named `<type>/<description>` (never commit to `main`).
3. Make small commits using Conventional Commits (`feat:`, `fix:`, `docs:`, `test:`, `chore:`, `ci:`).
4. Run `pre-commit run --all-files` and the tests.
5. Open a pull request using the template, covering what changed, why, architectural decisions, files and components affected, and how it was tested.
6. An independent reviewer (OpenAI Codex, arranged by the maintainer) reviews the PR. Reviews run automatically or by commenting `@codex review` on the PR, and are repeated after each round of fixes until Codex reports no issues. `AGENTS.md` holds the reviewer guidelines (its `## Review guidelines` section): what blocks a merge, what to check, and how findings are reported. Each finding is evaluated on its merits: legitimate ones are fixed, and disagreement is explained in the PR rather than ignored.
7. The maintainer merges, or has delegated merging to Claude Code under the merge rule in `AGENTS.md` (Codex clean on the head commit, CI green, no conflict, and no change that needs the maintainer's decision).

Docs, ADRs, tests, `AGENTS.md` and `CLAUDE.md` are updated in the same PR as the change, so a reviewer needs no conversation history. After a major phase, the whole phase may be audited against the architecture plan and ADRs.

## Licences

Allowed: MIT, BSD-2-Clause, BSD-3-Clause, Apache-2.0, ISC, PSF-2.0, Python-2.0, Unlicense, 0BSD, Zlib, CC0-1.0.
Case by case, with a note in the PR: LGPL, MPL, and custom model licences.
Not allowed: GPL, AGPL, SSPL, non-commercial licences.

`scripts/check_python_licenses.py` and `scripts/check_npm_licenses.py` enforce this for Python and npm packages in CI. It fails on a disallowed licence and on a package whose licence it cannot read. In the Python check, an SPDX `WITH` exception is accepted only if it is on the script's `ALLOWED_EXCEPTIONS` list (today `LLVM-exception`); an unknown or custom exception fails. A free-text `License` field the check cannot parse can be read through the Python check's `TRANSLATED` table, for one package and that exact value, as the SPDX expression it means, with the Accepted ADR that reviewed the package; the expression must still pass the allowed list, so this holds with `--strict` too (today: pypdfium2, ADR 0012, whose field reads `BSD-3-Clause, Apache-2.0, dependency licenses` and is checked as `Apache-2.0 OR BSD-3-Clause`). A package accepted case by case is listed in its `REVIEWED` table with the licence it was reviewed under and the reason, and the exception is dropped if that licence changes. The runtime-only check runs with `--strict`, which ignores `REVIEWED`, so an exception can only cover development tools that are not shipped (today: `pathspec`, MPL-2.0, through mypy; and in the frontend `lightningcss`, MPL-2.0, `caniuse-lite`, CC-BY-4.0, and a few packages under MIT-0 or BlueOak-1.0.0 (lru-cache, minimatch and its dependency `@isaacs/nonrecursive-glob-match`), which are as permissive as MIT and ISC but are not on the allowed list yet; and in the Python demo corpus generator `pillow`, MIT-CMU, also permissive but not on the list yet).

The written licence audit is [`docs/licence-audit.md`](docs/licence-audit.md). [`THIRD_PARTY_NOTICES.md`](THIRD_PARTY_NOTICES.md) lists the runtime packages with their licence texts and is generated by `scripts/third_party_notices.py`; CI fails when a runtime package is added, removed, relicensed or ships a changed licence text without regenerating it (the script's docstring has the commands). A runtime dependency that bundles code under another licence than the one it declares gets a line in the audit, since the checks read only the declared licence. Review the audit again before each tagged release.

## Dependency audit

CI fails on every advisory `pip-audit` or `npm audit` reports. For npm, `scripts/check_npm_audit.py` runs `npm audit` and lets through only an advisory listed in its `EXEMPTIONS` table, which names the GitHub advisory id, the one package it covers, an expiry date and the reason, and only while every copy of that package in `frontend/package-lock.json` is development-only and no fixed release exists (every published release, under any npm tag, that is not older than the oldest installed copy is still in the advisory's range; prereleases do not count). Once a fix is published or the date passes, the build fails again until the lock file is updated or the exemption is reviewed. A package npm flags only because it depends on an exempt one is exempt with it. Anything the script cannot read fails. An exemption is added only with the owner's approval and a note in the PR (today: GHSA-fc5q-39xc-vjpf in picomatch, a build and test tool dependency with no fixed release, until 2026-12-31).

## Architecture decisions

Significant decisions are recorded as ADRs in `docs/decisions/` (see its README for the template, statuses and rules). Changing an accepted decision needs a new ADR that supersedes it and the maintainer's approval. Hardware-dependent choices stay Proposed until their spike has run on the maintainer's Windows PC. `python scripts/check_adrs.py` checks ADR structure, statuses and the index.

## AI-assisted development

Much of this project is written with AI tools. All changes go through pull requests, tests and review, and the documentation and tests are meant to let the maintainer understand and explain every major system.
