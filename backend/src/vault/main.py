"""Application factory."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path

import anyio
from fastapi import FastAPI

from vault.api import (
    ask,
    documents,
    errors,
    health,
    imports,
    labels,
    processing,
    search,
    session,
    shutdown,
    usage,
)
from vault.core.config import Settings, load_settings
from vault.core.headers import SecurityHeadersMiddleware
from vault.core.logging import configure_logging, log_event, metric
from vault.core.security import LocalSecurityMiddleware, load_or_create_token, new_token
from vault.db.chunks import chunk_entries
from vault.db.engine import create_vault_engine
from vault.db.migrate import upgrade_to_latest
from vault.ingest import chunk_stage, extract_stage, metadata_stage
from vault.ingest.importer import Importer
from vault.ingest.orphans import sweep_orphans
from vault.ingest.path_metadata import label_pending_sources
from vault.jobs.queue import JobQueue, utc_now
from vault.jobs.sandbox import SandboxLimits
from vault.jobs.worker import WorkerPool
from vault.retrieval import vectors
from vault.storage.blobs import BlobStore
from vault.storage.layout import ensure_vault
from vault.web import INDEX, find_file, install_frontend

logger = logging.getLogger(__name__)

# backend/src/vault/main.py -> the repository root, where frontend/dist is built.
# How long shutdown waits for running jobs; one still running is queued again at the next start.
WORKER_STOP_SECONDS = 10.0
DEFAULT_FRONTEND_DIST = Path(__file__).resolve().parents[3] / "frontend" / "dist"


def create_app(settings: Settings | None = None, *, serve_frontend: bool = True) -> FastAPI:
    """Build the application. ``settings`` defaults to :func:`load_settings`.

    With ``vault.path`` set, the vault folder is validated and created, the install's token is read
    (or created), the blob store recovers from a crash (leftover copies and locks are removed, then
    every blob is made read-only again), the database is migrated, blobs that no database row uses
    are moved to ``blobs/orphans/``, vectors in ``index.db`` whose chunk is gone are removed (or a
    damaged ``index.db`` is emptied), jobs that a killed process left running are queued again,
    import sources recorded before folder labels existed get their labels (once) and documents
    whose file properties were never read get a ``metadata`` job, and current versions whose pages
    an older extractor version wrote get an ``extract`` job (once), all before the first request.
    The worker pool (``vault.jobs.worker``) starts with the server and is stopped when it shuts
    down. A bad vault folder (inside a Git repository, say) or a
    damaged blob store (the temporary folder is a link) or a link where ``index.db`` belongs stops
    the start-up.
    Without a vault (demo mode, tests) there is no database and the token is random for this
    process only, so only the open endpoints work.

    The built frontend is served when ``dist/index.html`` exists (the ``frontend.dist`` setting, or
    ``frontend/dist`` by default). ``serve_frontend=False`` leaves it out, for the schema export.
    """
    settings = settings or load_settings()
    configure_logging(settings.logging.level)

    engine = None
    index_db = None
    blobs = None
    importer = None
    workers = None
    if settings.vault.path is not None:
        paths = ensure_vault(settings.vault.path)
        token = load_or_create_token(paths.token_file)
        blobs = BlobStore(paths.blobs)
        removed = blobs.clean_temp()  # first: seal() does not count a blob a crash left linked
        sealed = blobs.seal()
        log_event(logger, "blobs.recovered", removed=metric(removed), sealed=metric(sealed))
        upgrade_to_latest(paths.db)
        engine = create_vault_engine(paths.db)
        # Before any worker runs: jobs a killed process left running are queued again.
        queue = JobQueue(engine)
        recovery = queue.recover()
        log_event(
            logger,
            "jobs.recovered",
            requeued=metric(recovery.requeued),
            failed=metric(recovery.failed),
        )
        # Before any import can run: blobs a crash left without a row are moved aside, not deleted.
        orphans = sweep_orphans(engine, blobs)
        log_event(
            logger,
            "blobs.orphans",
            moved=metric(orphans.moved),
            failed=metric(orphans.failed),
            strays=metric(orphans.strays),
        )
        # Before any request: vectors a crash left after a permanent delete are removed.
        index_db = paths.index_db
        swept = vectors.sweep(index_db, partial(chunk_entries, engine))
        log_event(logger, "vectors.swept", removed=metric(swept.removed), rebuilt=swept.rebuilt)
        # Before any import can run: sources recorded before folder labels existed get theirs.
        backfill = label_pending_sources(engine, utc_now())
        if backfill is not None:
            log_event(
                logger,
                "labels.backfilled",
                added=metric(backfill.added),
                skipped=metric(backfill.skipped),
            )
        # Before any import can run: documents whose file properties were never read get a job.
        pending = metadata_stage.queue_pending(engine, queue)
        log_event(logger, "metadata.queued", jobs=metric(pending))
        # Before any worker runs: versions whose pages an older extractor wrote are queued again.
        outdated = extract_stage.queue_outdated(engine, queue)
        log_event(logger, "extract.outdated", jobs=metric(outdated))
        importer = Importer(engine, blobs)
        # Only extraction (of the types with an extractor), DOCX and PDF file properties and
        # chunking have handlers so far; jobs of the other stages and types wait in the queue.
        options = settings.processing
        workers = WorkerPool(
            queue,
            handlers={
                extract_stage.EXTRACT_STAGE: extract_stage.handler(
                    engine,
                    queue,
                    blobs,
                    SandboxLimits.from_settings(options),
                    options.text_fallback_encoding,
                ),
                metadata_stage.METADATA_STAGE: metadata_stage.handler(
                    engine, queue, blobs, SandboxLimits.from_settings(options)
                ),
                chunk_stage.CHUNK_STAGE: chunk_stage.handler(engine, queue),
            },
            limits=settings.workers.limits(),
            extensions={extract_stage.EXTRACT_STAGE: extract_stage.EXTENSIONS},
        )
    else:
        token = new_token()

    @asynccontextmanager
    async def lifespan(_app: FastAPI) -> AsyncIterator[None]:
        # Recovery above ran before this: the pool must never start while jobs are left running.
        if workers is not None:
            workers.start()
        try:
            yield
        finally:
            if workers is not None:
                await anyio.to_thread.run_sync(workers.stop, WORKER_STOP_SECONDS)
            if engine is not None:
                engine.dispose()

    app = FastAPI(
        title="AI Document Vault",
        openapi_url="/api/openapi.json",
        docs_url="/api/docs",
        redoc_url=None,
        lifespan=lifespan,
    )
    # Before any route: a refused request is answered in fixed text, never with its own values.
    errors.install(app)
    ask.install(app)
    app.state.settings = settings
    app.state.token = token
    app.state.engine = engine
    app.state.blobs = blobs
    app.state.index_db = index_db
    app.state.importer = importer
    app.state.workers = workers
    app.state.upload_slots = anyio.Semaphore(imports.UPLOAD_SLOTS)
    # One question at a time (``vault.api.ask``).
    app.state.ask_slots = anyio.Semaphore(ask.ASK_SLOTS)
    # Set by ``python -m vault`` to ask uvicorn to stop (``POST /api/shutdown``); None otherwise.
    app.state.request_shutdown = None
    app.add_middleware(LocalSecurityMiddleware, token=token)
    # Added last, so it is outermost and its headers are on the refusals above as well.
    app.add_middleware(SecurityHeadersMiddleware)
    app.include_router(health.router, prefix="/api")
    app.include_router(ask.router, prefix="/api")
    app.include_router(session.router, prefix="/api")
    app.include_router(documents.router, prefix="/api")
    app.include_router(imports.router, prefix="/api")
    app.include_router(labels.router, prefix="/api")
    app.include_router(processing.router, prefix="/api")
    app.include_router(search.router, prefix="/api")
    app.include_router(shutdown.router, prefix="/api")
    app.include_router(usage.router, prefix="/api")
    dist = settings.frontend.dist or DEFAULT_FRONTEND_DIST
    serving = serve_frontend and find_file(dist, INDEX) is not None
    if serving:
        install_frontend(app, dist)
    log_event(logger, "app.created", has_vault=engine is not None, frontend=serving)
    return app
