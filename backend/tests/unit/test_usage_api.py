"""The usage ledger's read-only API: the month's totals by provider and task, and the latest calls
one page at a time (plan section 9, "Usage tracking"). Synthetic rows only."""

from __future__ import annotations

import logging
import typing
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import Engine, insert

from vault.ai.providers.base import (
    PROVIDER_NAMES,
    ErrorKind,
    LLMError,
    LLMRequest,
    LLMResponse,
    Message,
    Role,
    SourceBlock,
    StopReason,
    Task,
    Usage,
)
from vault.ai.usage import recent_calls, record_call, usage_totals
from vault.api import usage as usage_api
from vault.api.usage import month_span
from vault.core.config import ModelPrice
from vault.db.schema import AI_ERROR_KINDS, AI_REQUEST_STATUSES, AI_TASKS, ai_requests

from ..conftest import LOCAL

SUMMARY = "/api/ai/usage/summary"
CALLS = "/api/ai/usage"
MARKER = "ZEBRA-USAGE-API-MARKER"
# Above 2^53, where a float stops holding every integer: a float sum would lose the 1s.
BIG = 2**53 + 1
TOTAL_KEYS = {
    "calls",
    "ok_calls",
    "error_calls",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "est_cost_nanousd",
    "unknown_cost_calls",
}
ROW_KEYS = {
    "id",
    "created_at",
    "task",
    "provider",
    "model",
    "status",
    "error_kind",
    "input_tokens",
    "cached_tokens",
    "output_tokens",
    "est_cost_nanousd",
    "latency_ms",
    "doc_count",
}
EMPTY = dict.fromkeys(TOTAL_KEYS, 0)


def _engine(app: FastAPI) -> Engine:
    engine: Engine = app.state.engine
    return engine


def add(
    app: FastAPI,
    when: datetime,
    *,
    task: str = "answer",
    provider: str = "anthropic",
    model: str = "claude-sonnet-5-5",
    cost: int | None = 1000,
    inp: int = 100,
    cached: int = 10,
    out: int = 20,
    error: str | None = None,
    latency: int = 500,
    docs: int = 2,
) -> int:
    """One ledger row written as ``record_call`` writes it (an error row has no counts or cost)."""
    row: dict[str, Any] = {
        "created_at": when,
        "task": task,
        "provider": provider,
        "model": model,
        "status": "ok" if error is None else "error",
        "error_kind": error,
        "input_tokens": None if error else inp,
        "cached_tokens": None if error else cached,
        "output_tokens": None if error else out,
        "est_cost_nanousd": None if error else cost,
        "latency_ms": latency,
        "doc_count": docs,
    }
    with _engine(app).begin() as connection:
        result = connection.execute(insert(ai_requests).values(row))
        key = result.inserted_primary_key
        assert key is not None
        row_id: int = key[0]
    return row_id


def summary(client: TestClient, month: str | None = None) -> dict[str, Any]:
    response = client.get(SUMMARY, params={} if month is None else {"month": month})
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def calls(client: TestClient, **params: Any) -> dict[str, Any]:
    response = client.get(CALLS, params=params)
    assert response.status_code == 200, response.text
    body: dict[str, Any] = response.json()
    return body


def group(body: dict[str, Any], provider: str, task: str) -> dict[str, Any]:
    found = [g for g in body["groups"] if (g["provider"], g["task"]) == (provider, task)]
    assert len(found) == 1
    return {key: found[0][key] for key in TOTAL_KEYS}


# --- the summary ---------------------------------------------------------------------------------


def test_an_empty_ledger_sums_to_zero(client: TestClient) -> None:
    body = summary(client, "2026-11")
    assert body == {
        "month": "2026-11",
        "starts_at": "2026-11-01T00:00:00",
        "ends_at": "2026-12-01T00:00:00",
        "groups": [],
        "total": EMPTY,
    }


def test_the_month_adds_up_by_provider_and_task(client: TestClient, app: FastAPI) -> None:
    add(app, datetime(2026, 11, 1, 0, 0, 0), cost=1000, inp=100, cached=10, out=20)
    add(app, datetime(2026, 11, 30, 23, 59, 59, 999999), cost=2500, inp=300, cached=0, out=7)
    add(app, datetime(2026, 11, 15), task="classify", cost=40, inp=50, cached=5, out=1)
    add(
        app,
        datetime(2026, 11, 15),
        provider="openai",
        model="gpt-5",
        cost=None,
        inp=9,
        cached=0,
        out=3,
    )
    add(app, datetime(2026, 11, 16), error="timeout", latency=30000)
    add(app, datetime(2026, 11, 17), provider="openai", model="gpt-5", error="rate_limited")
    # Outside the month on either side: never counted.
    add(app, datetime(2026, 10, 31, 23, 59, 59, 999999), cost=7_000_000)
    add(app, datetime(2026, 12, 1, 0, 0, 0), cost=9_000_000)

    body = summary(client, "2026-11")
    assert [(g["provider"], g["task"]) for g in body["groups"]] == [
        ("anthropic", "answer"),
        ("anthropic", "classify"),
        ("openai", "answer"),
    ]
    assert group(body, "anthropic", "answer") == {
        "calls": 3,
        "ok_calls": 2,
        "error_calls": 1,
        "input_tokens": 400,
        "cached_tokens": 10,
        "output_tokens": 27,
        "est_cost_nanousd": 3500,
        "unknown_cost_calls": 0,
    }
    assert group(body, "anthropic", "classify") == {
        "calls": 1,
        "ok_calls": 1,
        "error_calls": 0,
        "input_tokens": 50,
        "cached_tokens": 5,
        "output_tokens": 1,
        "est_cost_nanousd": 40,
        "unknown_cost_calls": 0,
    }
    # An unpriced call: its tokens count, its cost is unknown, never 0, and the total says so.
    assert group(body, "openai", "answer") == {
        "calls": 2,
        "ok_calls": 1,
        "error_calls": 1,
        "input_tokens": 9,
        "cached_tokens": 0,
        "output_tokens": 3,
        "est_cost_nanousd": 0,
        "unknown_cost_calls": 1,
    }
    assert body["total"] == {
        "calls": 6,
        "ok_calls": 4,
        "error_calls": 2,
        "input_tokens": 459,
        "cached_tokens": 15,
        "output_tokens": 31,
        "est_cost_nanousd": 3540,
        "unknown_cost_calls": 1,
    }
    # The groups add up to the total, figure by figure.
    for key in TOTAL_KEYS:
        assert sum(g[key] for g in body["groups"]) == body["total"][key]

    assert summary(client, "2026-10")["total"]["est_cost_nanousd"] == 7_000_000
    assert summary(client, "2026-12")["total"]["est_cost_nanousd"] == 9_000_000
    assert summary(client, "2026-09")["total"] == EMPTY


def test_a_month_of_errors_only_has_no_tokens_and_no_unknown_cost(
    client: TestClient, app: FastAPI
) -> None:
    add(app, datetime(2026, 3, 2), error="authentication")
    add(app, datetime(2026, 3, 3), error="unavailable")
    assert summary(client, "2026-03")["total"] == {**EMPTY, "calls": 2, "error_calls": 2}


def test_sums_are_exact_integers_beyond_a_float(client: TestClient, app: FastAPI) -> None:
    add(app, datetime(2026, 5, 1), cost=BIG, inp=BIG, cached=BIG, out=BIG)
    add(app, datetime(2026, 5, 2), cost=BIG, inp=BIG, cached=1, out=1)
    response = client.get(SUMMARY, params={"month": "2026-05"})
    total = response.json()["total"]
    assert total["est_cost_nanousd"] == 2 * BIG
    assert total["input_tokens"] == 2 * BIG
    assert total["cached_tokens"] == BIG + 1
    assert total["output_tokens"] == BIG + 1
    # In the bytes themselves: an integer, not a float written with an exponent or a point.
    assert f'"est_cost_nanousd":{2 * BIG}' in response.text
    assert all(isinstance(value, int) for value in total.values())


def test_costs_written_by_the_recorder_add_up_exactly(client: TestClient, app: FastAPI) -> None:
    pricing = {
        "anthropic": {
            "claude-sonnet-5-5": ModelPrice(
                input=Decimal("0.1"), cached_input=Decimal("0.2"), output=Decimal("0.3")
            )
        }
    }
    when = datetime(2026, 7, 4, 12, tzinfo=UTC)
    for _ in range(3):
        record_call(
            _engine(app),
            pricing,
            provider="anthropic",
            request=request(),
            outcome=response(),
            doc_count=1,
            now=when,
        )
    record_call(
        _engine(app),
        pricing,
        provider="anthropic",
        request=request(),
        outcome=LLMError(ErrorKind.TIMEOUT),
        doc_count=1,
        latency_ms=5,
        now=when,
    )
    # Each call: 10^6 tokens in at $0.1 and 10^6 out at $0.3 per million, $0.4 exactly.
    total = summary(client, "2026-07")["total"]
    assert total["est_cost_nanousd"] == 3 * 400_000_000
    assert total["calls"] == 4
    assert total["error_calls"] == 1


def test_the_default_month_is_the_current_utc_month(
    client: TestClient, app: FastAPI, monkeypatch: pytest.MonkeyPatch
) -> None:
    # 23:30 on 31 January in UTC is still January, whatever zone the server runs in.
    monkeypatch.setattr(usage_api, "utc_now", lambda: datetime(2027, 1, 31, 23, 30))
    add(app, datetime(2027, 1, 31, 23, 0), cost=5)
    add(app, datetime(2027, 2, 1, 0, 0), cost=7)
    body = summary(client)
    assert body["month"] == "2027-01"
    assert body["total"]["est_cost_nanousd"] == 5


def test_the_spans_of_months_and_years(client: TestClient) -> None:
    assert month_span("2026-02") == (datetime(2026, 2, 1), datetime(2026, 3, 1))
    assert month_span("2026-12") == (datetime(2026, 12, 1), datetime(2027, 1, 1))
    assert month_span("2000-01") == (datetime(2000, 1, 1), datetime(2000, 2, 1))
    # The last month has no next month that a datetime holds: open at the end.
    assert month_span("9999-12") == (datetime(9999, 12, 1), None)
    last = summary(client, "9999-12")
    assert last["ends_at"] is None
    assert last["total"] == EMPTY


def test_the_last_month_counts_its_rows(client: TestClient, app: FastAPI) -> None:
    add(app, datetime(9999, 12, 31, 23, 59, 59), cost=3)
    add(app, datetime(9999, 11, 30), cost=4)
    assert summary(client, "9999-12")["total"]["est_cost_nanousd"] == 3


@pytest.mark.parametrize(
    "month",
    [
        "2026-11\n",
        "2026-11\r",
        "2026-11 ",
        " 2026-11",
        "2026-1",
        "26-11",
        "2026/11",
        "2026-11-01",
        "2026-00",
        "2026-13",
        "1999-12",
        "+2026-11",
        "20261",
        "\uff12\uff10\uff12\uff16-\uff11\uff11",  # fullwidth digits
        "\u0662\u0660\u0662\u0666-\u0661\u0661",  # Arabic-Indic digits
        "",
        "november",
        f"{MARKER}",
    ],
)
def test_a_month_that_is_not_one_is_refused_in_fixed_text(client: TestClient, month: str) -> None:
    response = client.get(SUMMARY, params={"month": month})
    assert response.status_code == 422
    assert response.json() == {"detail": usage_api.MONTH_REFUSED}
    if month.strip():
        assert month.strip() not in response.text


@pytest.mark.parametrize(
    "query",
    [
        "?month=2026-11&month=2026-12",
        "?month=2026-11&extra=1",
        f"?{MARKER}=2026-11",
        "?Month=2026-11",
        "?limit=5",
    ],
)
def test_the_summary_refuses_parameters_it_does_not_take(client: TestClient, query: str) -> None:
    response = client.get(SUMMARY + query)
    assert response.status_code == 422
    assert response.json() == {"detail": usage_api.UNKNOWN_PARAMETER}
    assert MARKER not in response.text


# --- the list ------------------------------------------------------------------------------------


def test_an_empty_ledger_has_no_calls(client: TestClient) -> None:
    assert calls(client) == {"items": [], "limit": 50, "next_before": None}


def test_the_list_holds_the_ledgers_columns_newest_first(client: TestClient, app: FastAPI) -> None:
    first = add(app, datetime(2026, 11, 2, 9, 30), cost=None, model="gpt-5", provider="openai")
    second = add(app, datetime(2026, 11, 2, 9, 31), error="bad_response", latency=77, docs=0)
    # Written last with an earlier time (the clock moved back): still the newest by id.
    third = add(app, datetime(2026, 11, 1), task="query_rewrite", cost=12, docs=5)
    body = calls(client)
    assert [item["id"] for item in body["items"]] == [third, second, first]
    assert body["next_before"] is None
    assert all(set(item) == ROW_KEYS for item in body["items"])
    assert body["items"][1] == {
        "id": second,
        "created_at": "2026-11-02T09:31:00",
        "task": "answer",
        "provider": "anthropic",
        "model": "claude-sonnet-5-5",
        "status": "error",
        "error_kind": "bad_response",
        "input_tokens": None,
        "cached_tokens": None,
        "output_tokens": None,
        "est_cost_nanousd": None,
        "latency_ms": 77,
        "doc_count": 0,
    }
    # An unpriced call's cost is null, never 0.
    assert body["items"][2]["est_cost_nanousd"] is None
    assert body["items"][2]["input_tokens"] == 100
    assert body["items"][0]["est_cost_nanousd"] == 12


def test_pages_follow_next_before_to_the_oldest_call(client: TestClient, app: FastAPI) -> None:
    written = [add(app, datetime(2026, 11, 1, 0, minute)) for minute in range(7)]
    seen: list[int] = []
    page = calls(client, limit=3)
    pages = 1
    while page["next_before"] is not None:
        seen += [item["id"] for item in page["items"]]
        assert page["next_before"] == page["items"][-1]["id"]
        page = calls(client, limit=3, before=page["next_before"])
        pages += 1
    seen += [item["id"] for item in page["items"]]
    assert seen == written[::-1]
    assert pages == 3
    # A page that ends exactly at the oldest call says there is no next one.
    exact = calls(client, limit=7)
    assert len(exact["items"]) == 7
    assert exact["next_before"] is None
    # A row written while paging does not shift the older pages.
    first_page = calls(client, limit=3)
    add(app, datetime(2026, 11, 2))
    second_page = calls(client, limit=3, before=first_page["next_before"])
    assert [item["id"] for item in second_page["items"]] == written[3::-1][:3]


def test_before_an_unknown_or_large_id_lists_from_there(client: TestClient, app: FastAPI) -> None:
    written = [add(app, datetime(2026, 11, 1, 0, minute)) for minute in range(3)]
    assert [i["id"] for i in calls(client, before=written[1])["items"]] == [written[0]]
    assert calls(client, before=1)["items"] == []
    assert len(calls(client, before=2**63 - 1)["items"]) == 3
    assert calls(client, limit=100)["limit"] == 100


@pytest.mark.parametrize(
    ("name", "value", "detail"),
    [
        *[
            ("limit", value, usage_api.LIMIT_REFUSED)
            for value in [
                "5\n",
                "5\r",
                "5 ",
                " 5",
                "05",
                "+5",
                "5_0",
                "5.0",
                "1e1",
                "0",
                "-1",
                "101",
                "\u0661\u0660",  # Arabic-Indic digits
                "",
                "true",
                MARKER,
            ]
        ],
        *[
            ("before", value, usage_api.BEFORE_REFUSED)
            for value in [
                "3\n",
                "0",
                "-3",
                "03",
                "3.0",
                "3_0",
                str(2**63),
                "1" * 20,
                "",
                "null",
                MARKER,
            ]
        ],
    ],
)
def test_a_bad_limit_or_before_is_refused_in_fixed_text(
    client: TestClient, name: str, value: str, detail: str
) -> None:
    response = client.get(CALLS, params={name: value})
    assert response.status_code == 422
    assert response.json() == {"detail": detail}
    assert MARKER not in response.text


@pytest.mark.parametrize(
    "query",
    ["?limit=5&limit=6", "?before=3&before=4", "?offset=10", "?month=2026-11", f"?{MARKER}=1"],
)
def test_the_list_refuses_parameters_it_does_not_take(client: TestClient, query: str) -> None:
    response = client.get(CALLS + query)
    assert response.status_code == 422
    assert response.json() == {"detail": usage_api.UNKNOWN_PARAMETER}
    assert MARKER not in response.text


# --- both ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("url", [SUMMARY, CALLS, f"{SUMMARY}?month=2026-11", f"{CALLS}?limit=1"])
def test_both_need_the_token(anonymous: TestClient, app: FastAPI, url: str) -> None:
    add(app, datetime(2026, 11, 1))
    response = anonymous.get(url, headers={"Origin": LOCAL})
    assert response.status_code == 401
    assert "claude-sonnet" not in response.text


def test_without_a_vault_both_answer_503() -> None:
    from vault.core.config import Settings
    from vault.main import create_app

    app = create_app(Settings(), serve_frontend=False)
    client = TestClient(
        app,
        base_url=LOCAL,
        headers={"Authorization": f"Bearer {app.state.token}", "Origin": LOCAL},
    )
    assert client.get(SUMMARY).status_code == 503
    assert client.get(CALLS).status_code == 503


def test_nothing_from_a_prompt_reaches_the_answers_or_the_log(
    client: TestClient, app: FastAPI, caplog: pytest.LogCaptureFixture
) -> None:
    record_call(
        _engine(app),
        {},
        provider="anthropic",
        request=request(),
        outcome=response(),
        doc_count=1,
        now=datetime(2026, 11, 3, tzinfo=UTC),
    )
    caplog.clear()
    with caplog.at_level(logging.DEBUG):
        listed = client.get(CALLS)
        summed = client.get(SUMMARY, params={"month": "2026-11"})
    assert MARKER not in listed.text
    assert MARKER not in summed.text
    assert "req_" not in listed.text
    assert MARKER not in caplog.text
    assert set(listed.json()["items"][0]) == ROW_KEYS


def test_the_schemas_closed_values_match_the_ledgers() -> None:
    assert set(typing.get_args(usage_api.TaskName)) == set(AI_TASKS)
    assert set(typing.get_args(usage_api.ProviderName)) == set(PROVIDER_NAMES)
    assert set(typing.get_args(usage_api.StatusName)) == set(AI_REQUEST_STATUSES)
    assert set(typing.get_args(usage_api.ErrorKindName)) == set(AI_ERROR_KINDS)


def test_the_api_schema_documents_the_parameters_as_their_kinds(app: FastAPI) -> None:
    paths = app.openapi()["paths"]
    summary_params = {p["name"]: p["schema"] for p in paths[SUMMARY]["get"]["parameters"]}
    list_params = {p["name"]: p["schema"] for p in paths[CALLS]["get"]["parameters"]}
    assert summary_params["month"]["type"] == "string"
    assert list_params["limit"]["type"] == "integer"
    assert list_params["limit"]["maximum"] == usage_api.MAX_PAGE
    assert list_params["before"]["type"] == "integer"


def test_the_readers_refuse_arguments_of_the_wrong_kind(app: FastAPI) -> None:
    engine = _engine(app)
    with pytest.raises(ValueError, match="without a time zone"):
        usage_totals(engine, datetime(2026, 1, 1, tzinfo=UTC), None)
    with pytest.raises(ValueError, match="without a time zone"):
        usage_totals(engine, datetime(2026, 1, 1), datetime(2026, 2, 1, tzinfo=UTC))
    with pytest.raises(ValueError, match="limit"):
        recent_calls(engine, -1)
    with pytest.raises(ValueError, match="before"):
        recent_calls(engine, 1, True)


# --- synthetic provider traffic ----------------------------------------------------------------


def request() -> LLMRequest:
    """A request whose every text field holds MARKER."""
    return LLMRequest(
        task=Task.ANSWER,
        model="claude-sonnet-5-5",
        system=f"Answer only from the sources. {MARKER}",
        messages=(Message(Role.USER, f"When is the synthetic milestone due? {MARKER}"),),
        sources=(
            SourceBlock(
                label="S1",
                title=f"Synthetic plan {MARKER}",
                text=f"The milestone is due on day 7. {MARKER}",
                page_start=1,
                page_end=1,
            ),
        ),
        max_output_tokens=500,
    )


def response() -> LLMResponse:
    return LLMResponse(
        text=f"Day 7 [S1]. {MARKER}",
        structured=None,
        usage=Usage(input=1_000_000, output=1_000_000, cached=0),
        stop_reason=StopReason.COMPLETE,
        provider_request_id=f"req_{MARKER}",
        latency_ms=1234,
    )
