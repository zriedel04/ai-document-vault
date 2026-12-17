"""Ask the Vault over HTTP: ``POST /api/ask`` (plan sections 8 to 11, ADRs 0009 to 0011).

The route calls :func:`vault.answers.ask.ask` exactly as it is, and answers with Server-Sent
Events (plan section 2: "answers streamed by Server-Sent Events"). The service is not streaming:
it returns one validated answer at the end, so the model's text is not sent token by token. What
the stream carries is the progress the service passes through without any new provider work, and
then its one result:

``retrieving``
    The question was accepted and routed and the provider exists; retrieval starts. Data ``{}``.
``answering``
    The sources passed the egress gate and the request goes to the provider now. Data: the
    ``provider``, the ``model`` and the number of ``sources`` sent.
``result``
    The validated answer (:class:`AskAnswer`). Last event.
``error``
    The question could not be answered (:class:`AskError`): the fixed failure code and text of
    :class:`~vault.answers.ask.AskFailedError`, its provider error kind and ``retryable``, or
    ``internal_error`` for a failure the service does not name (a bug), whose text is fixed too.
    Last event.

``retrieving`` and ``answering`` each come at most once and only when that step is reached (a
question refused before retrieval sends only ``error``; one that finds nothing sends no
``answering``). They are reported by wrapping the provider factory and the provider that
:func:`ask` is given: the factory reports ``retrieving`` after the provider is made, which
:func:`ask` does right before retrieval, and the provider reports ``answering`` when ``generate``
is called. Neither wrapper changes what is sent or returned, and reporting never raises into the
service (a closed stream is ignored), so a progress event can never turn into a recorded error.

Each event is ``event: <name>`` and one ``data:`` line of JSON with every character outside
ASCII escaped, so no value (a title, a passage, a quote) can hold a line break that ends the
field or forges another event. The OpenAPI schema documents the events as :class:`AskEvent`.

**One question at a time.** A question holds :data:`ASK_SLOTS` (one) for the whole of its run.
Another waits for it, holding its connection, and is never started if its client leaves while it
waits. Questions are serialised because each one is a paid call, and the budget check that Phase 9
puts before every call must not race another question.

**A client that leaves.** Once the question has started, it runs to its end in its worker thread:
the provider call cannot be taken back, and :func:`ask` writes its usage row in one transaction
after the call, so stopping it half-way could only lose the record of a call that was made. The
result is then dropped unsent. The request body is JSON (:class:`AskRequest`); nothing here logs
the question, a passage, a title or the answer.
"""

from __future__ import annotations

import contextlib
import json
import logging
import threading
from collections.abc import Callable, Generator
from functools import partial
from typing import Annotated, Any, Final, Literal, cast

import anyio
import anyio.from_thread
import anyio.to_thread
from anyio.streams.memory import MemoryObjectSendStream
from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from pydantic import BaseModel, Field, RootModel, StrictBool, StrictStr
from sqlalchemy import Engine
from starlette.background import BackgroundTask
from starlette.responses import Response
from starlette.types import Receive, Scope, Send

from vault.ai.egress import Withheld
from vault.ai.providers.base import ErrorKind, LLMEvent, LLMProvider, LLMRequest, LLMResponse, Task
from vault.ai.providers.registry import create_provider
from vault.ai.routing import ModelChoice, ProviderName
from vault.answers.ask import AskFailedError, AskFailure, AskResult, Outcome, ask
from vault.answers.citations import FindingCode, SegmentStatus
from vault.api.models import RequestBody
from vault.core.config import Settings
from vault.core.logging import log_event
from vault.core.security import LocalUser, current_user

logger = logging.getLogger(__name__)

router = APIRouter(tags=["ask"])

# Questions answered at once. The rest wait for the slot; see the module docstring.
ASK_SLOTS: Final = 1
MEDIA_TYPE: Final = "text/event-stream"
INTERNAL_ERROR_TEXT: Final = "the question could not be answered"

# The tasks a question is asked as, spelled out so the API schema lists only these two.
AskTaskName = Literal["answer", "answer_deep"]
_TASK_NAMES: Final[dict[Task, AskTaskName]] = {
    Task.ANSWER: "answer",
    Task.ANSWER_DEEP: "answer_deep",
}
# The service's outcomes, spelled out under their own name: the importer's ``Outcome`` already
# names a schema, and a second one would rename both in the frontend's types. A test ties them.
AskOutcome = Literal["answered", "no_passages", "all_withheld"]
_OUTCOME_NAMES: Final[dict[Outcome, AskOutcome]] = {
    Outcome.ANSWERED: "answered",
    Outcome.NO_PASSAGES: "no_passages",
    Outcome.ALL_WITHHELD: "all_withheld",
}


class AskRequest(RequestBody):
    """A question: exactly what :func:`vault.answers.ask.ask` takes. The question's own limits
    (text, at most 2,000 characters and 64 terms) are the service's, answered as an ``error``
    event with ``invalid_question``; a value of the wrong kind (a number for the question, the
    text ``"true"`` for ``deep``) or an unknown key is the fixed-text 422."""

    question: StrictStr
    # The "Deep answer" toggle: the ``answer_deep`` route instead of ``answer``.
    deep: StrictBool = False
    # The Ask screen's picker for this question: a provider and one of its models, checked as
    # the router checks it (``vault.ai.routing.ModelChoice``: strict, no other key).
    override: ModelChoice | None = None


class AskRetrieving(BaseModel):
    pass


class AskAnswering(BaseModel):
    provider: ProviderName
    model: str
    # The passages in the request (S1 to Sn).
    sources: int


class AskCitation(BaseModel):
    """A label of a kept segment as the server resolved it (plan section 11)."""

    label: str
    document_id: str
    version_id: str
    # The source's first chunk, under which the source was validated.
    chunk_id: int
    # The chunks the verified quote touches, or every chunk of the source when it was not found.
    chunk_ids: list[int]
    # The source's pages.
    page_start: int
    page_end: int
    # Whether the quote was found in the source; then ``quote_start``/``quote_end`` are its
    # offsets in that source's ``text``.
    verified: bool
    quote_start: int | None
    quote_end: int | None


class AskSegment(BaseModel):
    text: str
    quote: str | None
    status: SegmentStatus
    citations: list[AskCitation]


class AskFinding(BaseModel):
    """A rule the model's answer broke: the segment's place in the model's list and the label's
    place in that segment (from 0), never text from the answer."""

    code: FindingCode
    segment: int | None
    source: int | None
    message: str


class AskSourcePart(BaseModel):
    """The span ``source_start``..``source_end`` of a source's text that is one chunk's, and
    where that span is on the pages, in the chunk's own coordinates."""

    chunk_id: int
    source_start: int
    source_end: int
    page_start: int
    char_start: int
    page_end: int
    char_end: int


class AskSource(BaseModel):
    """A passage exactly as it was sent to the model (what the AI saw)."""

    label: str
    document_id: str
    version_id: str
    title: str
    page_start: int
    page_end: int
    section_path: list[str]
    text: str
    parts: list[AskSourcePart]
    # Whether a kept segment cites it.
    cited: bool


class AskWithheld(BaseModel):
    """A chunk the egress gate kept on this machine, and why."""

    chunk_id: int
    reason: Withheld


class AskAnswer(BaseModel):
    """The validated answer. ``outcome`` ``no_passages`` or ``all_withheld`` means no model was
    called: no segment, no source, no prompt and no usage row."""

    outcome: AskOutcome
    task: AskTaskName
    provider: ProviderName
    model: str
    prompt_id: str | None
    insufficient_evidence: bool
    # What the model says is missing, when it set the flag.
    missing: str | None
    segments: list[AskSegment]
    findings: list[AskFinding]
    # Every source sent, S1 first.
    sources: list[AskSource]
    # Sources packed before the egress gate, and those it withheld (not sent).
    sources_found: int
    sources_withheld: int
    withheld: list[AskWithheld]
    # The ``ai_requests`` row of the call (``GET /api/ai/usage``).
    ledger_id: int | None


class AskError(BaseModel):
    """Why the question was not answered: a fixed code and its fixed text, nothing from the
    question or the vault."""

    failure: AskFailure | Literal["internal_error"]
    # The provider's error kind, for ``provider_error`` only.
    kind: ErrorKind | None
    message: str
    # Whether the same question may succeed later (a rate limit, an outage, a timeout).
    retryable: bool


class RetrievingEvent(BaseModel):
    event: Literal["retrieving"]
    data: AskRetrieving


class AnsweringEvent(BaseModel):
    event: Literal["answering"]
    data: AskAnswering


class ResultEvent(BaseModel):
    event: Literal["result"]
    data: AskAnswer


class ErrorEvent(BaseModel):
    event: Literal["error"]
    data: AskError


type _Event = RetrievingEvent | AnsweringEvent | ResultEvent | ErrorEvent

# The most events one question sends: each progress event once, then the result or the error.
MAX_EVENTS: Final = 3


class AskEvent(
    RootModel[
        Annotated[
            RetrievingEvent | AnsweringEvent | ResultEvent | ErrorEvent,
            Field(discriminator="event"),
        ]
    ]
):
    """One Server-Sent Event of ``POST /api/ask``: sent as ``event: <event>`` and one ``data:``
    line holding ``data`` as JSON."""


def frame(event: _Event) -> bytes:
    """``event`` as one Server-Sent Event. ``ensure_ascii`` escapes every character outside ASCII
    and JSON escapes every control character, so the data is one line whatever a value holds."""
    data = json.dumps(
        event.data.model_dump(mode="json"),
        ensure_ascii=True,
        allow_nan=False,
        separators=(",", ":"),
    )
    return f"event: {event.event}\ndata: {data}\n\n".encode("ascii")


class _Progress:
    """Hands progress events from the worker thread to the response, each kind at most once.

    Reporting never raises: a stream the response has closed or an event loop that is stopping
    only loses the progress event, never the question."""

    def __init__(self, sender: MemoryObjectSendStream[_Event]) -> None:
        self._sender = sender
        self._sent: set[str] = set()
        self._lock = threading.Lock()

    def report(self, event: _Event) -> None:
        with self._lock:
            if event.event in self._sent:
                return
            self._sent.add(event.event)
        # RuntimeError: not in a worker thread of a running loop, or the loop has stopped.
        with contextlib.suppress(
            anyio.BrokenResourceError, anyio.ClosedResourceError, anyio.WouldBlock, RuntimeError
        ):
            anyio.from_thread.run_sync(self._sender.send_nowait, event)


class _ReportingProvider:
    """``inner``, reporting ``answering`` when a request is about to be sent. Everything else is
    passed through unchanged."""

    def __init__(self, inner: LLMProvider, progress: _Progress) -> None:
        self.name: str = inner.name
        self._inner = inner
        self._progress = progress

    def generate(self, req: LLMRequest) -> LLMResponse:
        # model_construct: building the event cannot raise into the service.
        answering = AskAnswering.model_construct(
            provider=cast("ProviderName", self.name), model=req.model, sources=len(req.sources)
        )
        self._progress.report(AnsweringEvent.model_construct(event="answering", data=answering))
        return self._inner.generate(req)

    def stream(self, req: LLMRequest) -> Generator[LLMEvent, None, None]:
        return self._inner.stream(req)

    def count_tokens(self, req: LLMRequest) -> int:
        return self._inner.count_tokens(req)


def _answer(result: AskResult) -> AskAnswer:
    validated = result.validated
    segments: list[AskSegment] = []
    if validated is not None:
        for segment in validated.segments:
            citations = []
            for citation in segment.citations:
                span = citation.quote_span
                citations.append(
                    AskCitation(
                        label=citation.label,
                        document_id=citation.document_id,
                        version_id=citation.version_id,
                        chunk_id=citation.chunk_id,
                        chunk_ids=list(result.chunks_for(citation)),
                        page_start=citation.page_start,
                        page_end=citation.page_end,
                        verified=span is not None,
                        quote_start=None if span is None else span[0],
                        quote_end=None if span is None else span[1],
                    )
                )
            segments.append(
                AskSegment(
                    text=segment.text,
                    quote=segment.quote,
                    status=segment.status,
                    citations=citations,
                )
            )
    return AskAnswer(
        outcome=_OUTCOME_NAMES[result.outcome],
        task=_TASK_NAMES[result.task],
        provider=result.provider,
        model=result.model,
        prompt_id=result.prompt_id,
        insufficient_evidence=result.insufficient_evidence,
        missing=None if validated is None else validated.missing,
        segments=segments,
        findings=[]
        if validated is None
        else [
            AskFinding(
                code=finding.code,
                segment=finding.segment,
                source=finding.source,
                message=finding.message,
            )
            for finding in validated.findings
        ],
        sources=[
            AskSource(
                label=source.label,
                document_id=source.document_id,
                version_id=source.version_id,
                title=source.title,
                page_start=source.page_start,
                page_end=source.page_end,
                section_path=list(source.section_path),
                text=source.text,
                parts=[
                    AskSourcePart(
                        chunk_id=part.chunk_id,
                        source_start=part.source_start,
                        source_end=part.source_end,
                        page_start=part.page_start,
                        char_start=part.char_start,
                        page_end=part.page_end,
                        char_end=part.char_end,
                    )
                    for part in source.parts
                ],
                cited=source.cited,
            )
            for source in result.sources
        ],
        sources_found=result.sources_found,
        sources_withheld=result.sources_withheld,
        withheld=[AskWithheld(chunk_id=chunk, reason=reason) for chunk, reason in result.withheld],
        ledger_id=result.ledger_id,
    )


def _failed(error: AskFailedError) -> ErrorEvent:
    return ErrorEvent(
        event="error",
        data=AskError(
            failure=error.failure, kind=error.kind, message=str(error), retryable=error.retryable
        ),
    )


INTERNAL_ERROR: Final = ErrorEvent(
    event="error",
    data=AskError(
        failure="internal_error", kind=None, message=INTERNAL_ERROR_TEXT, retryable=False
    ),
)


def answer_question(
    engine: Engine, settings: Settings, body: AskRequest, progress: _Progress
) -> _Event:
    """Ask ``body``'s question (in a worker thread) and return the last event to send."""

    def providers(name: str) -> LLMProvider:
        provider = create_provider(name)
        progress.report(RetrievingEvent(event="retrieving", data=AskRetrieving()))
        return _ReportingProvider(provider, progress)

    try:
        result = ask(
            engine,
            settings,
            body.question,
            deep=body.deep,
            override=body.override,
            providers=providers,
        )
        return ResultEvent(event="result", data=_answer(result))
    except AskFailedError as error:
        return _failed(error)
    except Exception:  # a bug: the client gets fixed text, the log the class and the place
        log_event(logger, "ask.route_failed", level=logging.ERROR, exc_info=True)
        return INTERNAL_ERROR


class AskStream(Response):
    """The event stream of one question. See the module docstring for what it sends and when."""

    media_type = MEDIA_TYPE

    def __init__(self, run: Callable[[_Progress], _Event], slots: anyio.Semaphore) -> None:
        self._run = run
        self._slots = slots
        self.status_code = 200
        self.background: BackgroundTask | None = None
        # No copy of an answer is kept by the browser's cache.
        self.init_headers({"Cache-Control": "no-store"})

    async def _ask(
        self, sender: MemoryObjectSendStream[_Event], gone: anyio.Event, waiting: anyio.CancelScope
    ) -> None:
        acquired = False
        with waiting:  # cancelled when the client leaves while the question waits for its slot
            await self._slots.acquire()
            acquired = True
        if not acquired:
            return
        try:
            if gone.is_set():
                return
            progress = _Progress(sender)
            # Not abandoned on cancellation: a question that started runs to its end, usage row
            # included, even when the client has left or the server is stopping.
            last = await anyio.to_thread.run_sync(self._run, progress)
            sender.send_nowait(last)
        finally:
            self._slots.release()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        gone = anyio.Event()
        waiting = anyio.CancelScope()
        delivered = anyio.Event()
        sender, events = anyio.create_memory_object_stream[_Event](max_buffer_size=MAX_EVENTS)

        async def watch() -> None:
            while (await receive())["type"] != "http.disconnect":
                pass
            gone.set()
            waiting.cancel()

        async def deliver() -> None:
            async with events:
                async for event in events:
                    if gone.is_set():
                        continue
                    try:
                        await send(
                            {"type": "http.response.body", "body": frame(event), "more_body": True}
                        )
                    except OSError:  # ASGI 2.4: the client has gone
                        gone.set()
            delivered.set()

        try:
            await send(
                {
                    "type": "http.response.start",
                    "status": self.status_code,
                    "headers": self.raw_headers,
                }
            )
        except OSError:  # ASGI 2.4: the client left before anything was asked
            return
        async with anyio.create_task_group() as group:
            group.start_soon(watch)
            group.start_soon(deliver)
            async with sender:
                await self._ask(sender, gone, waiting)
            await delivered.wait()
            group.cancel_scope.cancel()
        if not gone.is_set():
            with contextlib.suppress(OSError):
                await send({"type": "http.response.body", "body": b"", "more_body": False})


def install(app: FastAPI) -> None:
    """Document the 200 answer of ``POST /api/ask`` as :class:`AskEvent` alone.

    FastAPI writes ``{"type": "string"}`` for a response class that is not JSON and then merges
    the documented model into it, which would say that each event is both a string and an
    object. The ``type`` is removed where the event schema is referenced."""
    openapi = app.openapi

    def documented() -> dict[str, Any]:
        if app.openapi_schema is not None:
            return app.openapi_schema
        schema = openapi()
        operation = schema.get("paths", {}).get("/api/ask", {}).get("post", {})
        content = operation.get("responses", {}).get("200", {}).get("content", {})
        event = content.get(MEDIA_TYPE, {}).get("schema", {})
        if "$ref" in event:
            event.pop("type", None)
        app.openapi_schema = schema
        return schema

    app.openapi = documented  # type: ignore[method-assign]


@router.post(
    "/ask",
    response_class=AskStream,
    response_model=None,
    status_code=200,
    responses={
        200: {
            "model": AskEvent,
            "description": (
                "Server-Sent Events: `retrieving` and `answering` at most once each, as those "
                "steps are reached, then one `result` or one `error`. Each event is "
                "`event: <event>` and one `data:` line holding `data` as JSON."
            ),
        },
        503: {"description": "No vault is open"},
    },
)
async def ask_the_vault(
    request: Request,
    body: AskRequest,
    _user: Annotated[LocalUser, Depends(current_user)],
) -> Response:
    """Answer ``question`` from the vault with validated citations, as Server-Sent Events.

    The question is retrieved against, packed, passed through the egress gate (every provider
    but the offline fake) and sent to the model that the ``answer`` route names, the
    ``answer_deep`` route with ``deep``, or ``override``; one usage row is written per call. The
    answer comes as one ``result`` event after the whole answer is validated, not token by token.
    A failure after the request was accepted is an ``error`` event with fixed text. One question
    runs at a time; the next waits. The question goes in the body, never in the address, and is
    never logged."""
    engine: Engine | None = request.app.state.engine
    if engine is None:
        raise HTTPException(status_code=503, detail="no vault is open")
    settings: Settings = request.app.state.settings
    return AskStream(partial(answer_question, engine, settings, body), request.app.state.ask_slots)
