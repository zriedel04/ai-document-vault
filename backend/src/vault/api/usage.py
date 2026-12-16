"""The usage ledger, read only: a month's totals by provider and task, and the latest calls one
page at a time (plan section 9, "Usage tracking"; the MVP's "Monthly usage summary" and Phase 5's
"usage ledger and list view"), so the owner can see what the AI calls cost before the Phase 9
dashboard exists.

A ledger row holds no prompt, passage, title or answer (:mod:`vault.ai.usage`), and these answers
carry only its columns. Months are UTC months, as every time in ``vault.db`` is UTC: the server
keeps no record of the owner's zone, and a UTC month is the same span for every reader and never
moves with a daylight-saving change.

The query parameters are read as text and checked here with ``fullmatch``, because the framework's
own integer parsing takes ``"5\\n"``, ``"5_0"`` and ``"5.0"``; a parameter the route does not take,
or one given twice, is refused rather than ignored. Every refusal is a 422 in fixed text that
repeats nothing from the request. Nothing here is logged.
"""

from __future__ import annotations

import re
from datetime import datetime
from typing import Annotated, Final, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from pydantic import BaseModel, WithJsonSchema
from sqlalchemy import Engine

from vault.ai.usage import UsageTotals, recent_calls, usage_totals
from vault.core.security import LocalUser, current_user
from vault.jobs.queue import utc_now

router = APIRouter(tags=["usage"])

DEFAULT_PAGE: Final = 50
MAX_PAGE: Final = 100
# The months the summary takes: none before 2000 can hold a row, and 9999 is the last year a
# datetime holds.
FIRST_YEAR: Final = 2000
LAST_YEAR: Final = 9999
# The largest integer SQLite stores, the largest row id there can be.
MAX_ID: Final = 2**63 - 1

_MONTH: Final = re.compile(r"(\d{4})-(\d{2})", re.ASCII)
_LIMIT: Final = re.compile(r"[1-9]\d{0,2}", re.ASCII)
_ID: Final = re.compile(r"[1-9]\d{0,18}", re.ASCII)

MONTH_REFUSED: Final = (
    f"month must be a month written YYYY-MM, from {FIRST_YEAR}-01 to {LAST_YEAR}-12"
)
LIMIT_REFUSED: Final = f"limit must be a whole number from 1 to {MAX_PAGE}"
BEFORE_REFUSED: Final = "before must be the id of a ledger row, a whole number from 1"
UNKNOWN_PARAMETER: Final = (
    "the request has a query parameter this route does not take, or one twice"
)

# The values of the ledger's closed columns (vault.db.schema: AI_TASKS, PROVIDER_NAMES,
# AI_REQUEST_STATUSES, AI_ERROR_KINDS), spelled out so the API schema lists them; a test checks
# that they agree.
TaskName = Literal["answer", "answer_deep", "classify", "query_rewrite"]
ProviderName = Literal["anthropic", "openai", "fake"]
StatusName = Literal["ok", "error"]
ErrorKindName = Literal[
    "authentication", "rate_limited", "unavailable", "timeout", "invalid_request", "bad_response"
]


class Totals(BaseModel):
    """What a set of calls adds up to; every figure is an exact integer. ``est_cost_nanousd`` sums
    the known estimates only (US dollars x 10^9): ``unknown_cost_calls`` counts the ``ok`` calls
    left out of it because their model has no price, so the cost is complete only when that is 0.
    An ``error`` call has no tokens and no estimate, because the provider reported none."""

    calls: int
    ok_calls: int
    error_calls: int
    input_tokens: int
    cached_tokens: int
    output_tokens: int
    est_cost_nanousd: int
    unknown_cost_calls: int


class ProviderTaskTotals(Totals):
    provider: ProviderName
    task: TaskName


class UsageSummary(BaseModel):
    # The month, ``YYYY-MM``, and the UTC span it covers: from ``starts_at`` (inclusive) to
    # ``ends_at`` (exclusive; null for 9999-12, which runs to the end of the calendar).
    month: str
    starts_at: datetime
    ends_at: datetime | None
    # One entry per provider and task with calls in the month, by provider and then task.
    groups: list[ProviderTaskTotals]
    # Every call of the month.
    total: Totals


class UsageCall(BaseModel):
    """One ledger row, exactly its columns. Token counts are null for an ``error`` call, and the
    cost is null when it is unknown (an error, or a model with no price), never 0."""

    id: int
    created_at: datetime
    task: TaskName
    provider: ProviderName
    model: str
    status: StatusName
    error_kind: ErrorKindName | None
    input_tokens: int | None
    cached_tokens: int | None
    output_tokens: int | None
    est_cost_nanousd: int | None
    latency_ms: int
    doc_count: int


class UsageCalls(BaseModel):
    items: list[UsageCall]
    limit: int
    # The ``before`` that gives the next page, or null when this page holds the oldest call.
    next_before: int | None


def _engine(request: Request) -> Engine:
    engine: Engine | None = request.app.state.engine
    if engine is None:
        raise HTTPException(status_code=503, detail="no vault is open")
    return engine


def _only(request: Request, names: frozenset[str]) -> None:
    keys = [key for key, _value in request.query_params.multi_items()]
    if not set(keys) <= names or len(keys) != len(set(keys)):
        raise HTTPException(status_code=422, detail=UNKNOWN_PARAMETER)


def month_span(text: str) -> tuple[datetime, datetime | None]:
    """The UTC span of the month ``YYYY-MM``; ``ValueError`` with fixed text for anything else (a
    trailing newline, a sign, other digits than ASCII, a month 00 or 13, a year out of range)."""
    match = _MONTH.fullmatch(text)
    if match is None:
        raise ValueError(MONTH_REFUSED)
    year, month = int(match.group(1)), int(match.group(2))
    if not (FIRST_YEAR <= year <= LAST_YEAR and 1 <= month <= 12):
        raise ValueError(MONTH_REFUSED)
    start = datetime(year, month, 1)  # naive UTC, as the ledger stores times
    if month < 12:
        return start, start.replace(month=month + 1)
    if year < LAST_YEAR:
        return start, start.replace(year=year + 1, month=1)
    return start, None


def _whole(text: str, pattern: re.Pattern[str], largest: int, refused: str) -> int:
    if pattern.fullmatch(text) is None or int(text) > largest:
        raise HTTPException(status_code=422, detail=refused)
    return int(text)


def _totals(totals: UsageTotals) -> Totals:
    return Totals.model_validate(totals, from_attributes=True)


MonthParam = Annotated[
    str | None,
    Query(description="A UTC month, YYYY-MM; left out, the current one"),
    WithJsonSchema({"type": "string", "pattern": r"^\d{4}-\d{2}$"}),
]
LimitParam = Annotated[
    str | None,
    Query(description=f"Rows per page, 1 to {MAX_PAGE}; left out, {DEFAULT_PAGE}"),
    WithJsonSchema({"type": "integer", "minimum": 1, "maximum": MAX_PAGE}),
]
BeforeParam = Annotated[
    str | None,
    Query(description="Only rows with an id below this one: the next_before of the last page"),
    WithJsonSchema({"type": "integer", "minimum": 1, "maximum": MAX_ID}),
]


@router.get(
    "/ai/usage/summary",
    responses={422: {"description": "The month or a query parameter is not one the route takes"}},
)
async def read_usage_summary(
    request: Request,
    _user: Annotated[LocalUser, Depends(current_user)],
    month: MonthParam = None,
) -> UsageSummary:
    """The calls of one UTC month (``month``, ``YYYY-MM``, from 2000-01 to 9999-12; left out, the
    current month in UTC) added up by provider and task, and in all: calls, ``ok`` and ``error``
    calls, input, cached and output tokens, and the estimated cost in whole nano-dollars with the
    number of ``ok`` calls whose cost is unknown and so not in it. Added up in SQL over
    ``ai_requests``, in one read snapshot, so the groups and the total agree."""
    _only(request, frozenset({"month"}))
    if month is None:
        now = utc_now()
        month = f"{now.year:04d}-{now.month:02d}"
    try:
        start, end = month_span(month)
    except ValueError as error:
        raise HTTPException(status_code=422, detail=str(error)) from None
    report = await run_in_threadpool(usage_totals, _engine(request), start, end)
    return UsageSummary(
        month=month,
        starts_at=start,
        ends_at=end,
        groups=[
            ProviderTaskTotals(
                provider=group.provider,
                task=group.task.value,
                **_totals(group.totals).model_dump(),
            )
            for group in report.groups
        ],
        total=_totals(report.total),
    )


@router.get(
    "/ai/usage",
    responses={
        422: {"description": "limit, before or a query parameter is not one the route takes"}
    },
)
async def read_usage(
    request: Request,
    _user: Annotated[LocalUser, Depends(current_user)],
    limit: LimitParam = None,
    before: BeforeParam = None,
) -> UsageCalls:
    """The latest ledger rows, newest first (in the order they were written, by id), up to
    ``limit`` (1 to 100, default 50). To read further, pass the page's ``next_before`` as
    ``before``; rows written meanwhile do not shift the pages, as an offset would."""
    _only(request, frozenset({"limit", "before"}))
    size = DEFAULT_PAGE if limit is None else _whole(limit, _LIMIT, MAX_PAGE, LIMIT_REFUSED)
    below = None if before is None else _whole(before, _ID, MAX_ID, BEFORE_REFUSED)
    # One row more than the page shows whether an older page exists.
    rows = await run_in_threadpool(recent_calls, _engine(request), size + 1, below)
    page = rows[:size]
    return UsageCalls(
        items=[
            UsageCall(
                id=row.id,
                created_at=row.created_at,
                task=row.task.value,
                provider=row.provider,
                model=row.model,
                status=row.status.value,
                error_kind=None if row.error_kind is None else row.error_kind.value,
                input_tokens=row.input_tokens,
                cached_tokens=row.cached_tokens,
                output_tokens=row.output_tokens,
                est_cost_nanousd=row.est_cost_nanousd,
                latency_ms=row.latency_ms,
                doc_count=row.doc_count,
            )
            for row in page
        ],
        limit=size,
        next_before=page[-1].id if len(rows) > size else None,
    )
