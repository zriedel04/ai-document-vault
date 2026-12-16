"""``POST /api/ask`` (``vault.api.ask``): Ask the Vault over HTTP as Server-Sent Events.

Every document, title and question is synthetic; the "private" ones carry the canary words of
``test_ask``, so a test can show that none of them reaches a log line or an error.
"""

from __future__ import annotations

import json
import logging
import socket
import sqlite3
import threading
from collections.abc import Callable, MutableMapping
from decimal import Decimal
from pathlib import Path
from typing import Any, get_args

import anyio
import anyio.to_thread
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from pydantic import TypeAdapter
from sqlalchemy import Engine

from vault.ai.providers.base import ErrorKind, LLMError, LLMRequest, LLMResponse, StopReason, Task
from vault.ai.providers.fake import FakeProvider
from vault.ai.routing import InvalidChoiceError
from vault.ai.usage import LedgerError
from vault.answers import ask as ask_module
from vault.answers.ask import AskFailedError, AskFailure, Outcome
from vault.api import ask as api_ask
from vault.core.config import Settings
from vault.main import create_app
from vault.retrieval import answer_ranking
from vault.retrieval.answer_ranking import MAX_QUESTION_TERMS

from ..conftest import LOCAL
from .test_ask import (
    CANARIES,
    CLOUD_ROUTES,
    FAKE_ROUTES,
    NOTES,
    NOTES_TITLE,
    PRIVATE,
    PRIVATE_TITLE,
    QUESTION,
    SECTION,
    SYLLABUS,
    SYLLABUS_TITLE,
    Spy,
    add_document,
    add_local_only_label,
    formatted,
    ledger,
)
from .test_validation_errors import CANARY, INVALID, MISSING, assert_private

URL = "/api/ask"
PRICES = {"input": Decimal(2), "cached_input": Decimal("0.2"), "output": Decimal(10)}
EVENT_NAMES = frozenset({"retrieving", "answering", "result", "error"})


def make_app(vault_dir: Path, routes: dict[str, Any] | None = FAKE_ROUTES) -> FastAPI:
    config: dict[str, Any] = {
        "vault": {"path": str(vault_dir)},
        "pricing": {"fake": {"fake-answer": PRICES, "fake-deep": PRICES}},
    }
    if routes is not None:
        config["ai"] = {"routes": routes}
    return create_app(Settings.model_validate(config))


@pytest.fixture
def app(vault_dir: Path) -> FastAPI:
    return make_app(vault_dir)


@pytest.fixture
def engine(app: FastAPI) -> Engine:
    engine: Engine = app.state.engine
    return engine


@pytest.fixture(autouse=True)
def _debug(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level(logging.DEBUG)


def events(text: str) -> list[tuple[str, dict[str, Any]]]:
    """The events of an answer, read strictly: each is exactly an ``event:`` line and one
    ``data:`` line of JSON, and the body is nothing else."""
    assert text.isascii()
    assert text.endswith("\n\n")
    found = []
    for block in text[:-2].split("\n\n"):
        lines = block.split("\n")
        assert len(lines) == 2, block
        name, data = lines
        assert name.startswith("event: ")
        assert data.startswith("data: ")
        assert "\r" not in block
        event = name.removeprefix("event: ")
        assert event in EVENT_NAMES
        found.append((event, json.loads(data.removeprefix("data: "))))
    return found


def asked(client: TestClient, body: dict[str, Any] | None = None) -> list[tuple[str, Any]]:
    response = client.post(URL, json={"question": QUESTION} if body is None else body)
    assert response.status_code == 200, response.text
    assert response.headers["content-type"] == "text/event-stream; charset=utf-8"
    assert response.headers["cache-control"] == "no-store"
    return events(response.text)


def names(found: list[tuple[str, Any]]) -> list[str]:
    return [name for name, _ in found]


def use(monkeypatch: pytest.MonkeyPatch, provider: object) -> None:
    """Make every provider the route creates ``provider``."""
    monkeypatch.setattr(api_ask, "create_provider", lambda _name: provider)


# --- answers -----------------------------------------------------------------------------------


def test_a_question_is_answered_as_events_ending_with_the_validated_answer(
    client: TestClient, engine: Engine
) -> None:
    syllabus, syllabus_chunks = add_document(engine, SYLLABUS_TITLE, SYLLABUS, section=SECTION)
    notes, _ = add_document(engine, NOTES_TITLE, NOTES)
    found = asked(client)
    assert names(found) == ["retrieving", "answering", "result"]
    assert found[0][1] == {}
    assert found[1][1] == {"provider": "fake", "model": "fake-answer", "sources": 2}
    answer = found[2][1]
    (row,) = ledger(engine)
    assert answer["outcome"] == "answered"
    assert (answer["task"], answer["provider"], answer["model"]) == (
        "answer",
        "fake",
        "fake-answer",
    )
    assert answer["prompt_id"] == "answer.v2"
    assert answer["ledger_id"] == row.id
    assert (answer["insufficient_evidence"], answer["missing"], answer["findings"]) == (
        False,
        None,
        [],
    )
    assert (answer["sources_found"], answer["sources_withheld"], answer["withheld"]) == (2, 0, [])
    sources = {source["label"]: source for source in answer["sources"]}
    assert list(sources) == ["S1", "S2"]
    by_document = {source["document_id"]: source for source in answer["sources"]}
    assert set(by_document) == {syllabus, notes}
    first = by_document[syllabus]
    assert first["title"] == SYLLABUS_TITLE
    assert first["section_path"] == [SECTION]
    assert first["cited"] is True
    assert [part["chunk_id"] for part in first["parts"]] == syllabus_chunks
    assert all(part["page_start"] == 1 for part in first["parts"])
    for segment in answer["segments"]:
        assert segment["status"] == "supported"
        (citation,) = segment["citations"]
        source = sources[citation["label"]]
        assert citation["document_id"] == source["document_id"]
        assert citation["version_id"] == source["version_id"]
        assert citation["chunk_id"] == source["parts"][0]["chunk_id"]
        assert citation["chunk_ids"] == [part["chunk_id"] for part in source["parts"]]
        assert (citation["page_start"], citation["page_end"]) == (
            source["page_start"],
            source["page_end"],
        )
        assert citation["verified"] is True
        # The offsets point at the quote in the text that was sent.
        quoted = source["text"][citation["quote_start"] : citation["quote_end"]]
        assert quoted == segment["quote"]
    # Every key of the answer is one the schema documents, and the event validates against it.
    TypeAdapter(api_ask.AskEvent).validate_python({"event": "result", "data": answer})


def test_deep_and_the_pickers_choice_reach_the_service(client: TestClient, engine: Engine) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    deep = asked(client, {"question": QUESTION, "deep": True})
    assert (deep[-1][1]["task"], deep[-1][1]["model"]) == ("answer_deep", "fake-deep")
    picked = asked(
        client,
        {
            "question": QUESTION,
            "deep": False,
            "override": {"provider": "fake", "model": "fake-picked"},
        },
    )
    assert picked[1][1]["model"] == "fake-picked"
    assert picked[-1][1]["model"] == "fake-picked"
    assert [(row.task, row.model) for row in ledger(engine)] == [
        ("answer_deep", "fake-deep"),
        ("answer", "fake-picked"),
    ]


def test_a_question_ending_in_a_line_break_is_still_a_question(
    client: TestClient, engine: Engine
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    found = asked(client, {"question": QUESTION + "\n"})
    assert found[-1][1]["outcome"] == "answered"


def test_an_unverified_quote_points_at_every_chunk_of_its_source(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, chunk_ids = add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    answer = {
        "answer": [
            {"text": "The exam is on December 10.", "sources": ["S1"], "quote": "December 11"},
            {"text": "It is in Room 9.", "sources": ["S7"], "quote": "Room 9"},
        ],
        "insufficient_evidence": False,
        "missing": None,
    }
    use(monkeypatch, Spy(answer=answer))
    result = asked(client)[-1][1]
    first, second = result["segments"]
    assert first["status"] == "unverified"
    (citation,) = first["citations"]
    assert (citation["verified"], citation["quote_start"], citation["quote_end"]) == (
        False,
        None,
        None,
    )
    assert citation["chunk_ids"] == chunk_ids
    assert (second["status"], second["citations"]) == ("unsupported", [])
    assert [(f["code"], f["segment"], f["source"]) for f in result["findings"]] == [
        ("quote_not_found", 0, 0),
        ("invented_label", 1, 0),
    ]
    assert all(f["message"] for f in result["findings"])


# --- insufficient evidence ---------------------------------------------------------------------


def test_nothing_found_is_insufficient_evidence_without_a_call(
    client: TestClient, engine: Engine
) -> None:
    found = asked(client)
    assert names(found) == ["retrieving", "result"]
    answer = found[-1][1]
    assert answer["outcome"] == "no_passages"
    assert answer["insufficient_evidence"] is True
    assert (answer["segments"], answer["sources"], answer["findings"]) == ([], [], [])
    assert (answer["prompt_id"], answer["ledger_id"], answer["missing"]) == (None, None, None)
    assert ledger(engine) == []


def test_the_models_own_flag_and_note_are_returned(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    note = "No source gives the time of the exam."
    use(monkeypatch, Spy(answer={"answer": [], "insufficient_evidence": True, "missing": note}))
    answer = asked(client)[-1][1]
    assert answer["outcome"] == "answered"
    assert (answer["insufficient_evidence"], answer["missing"]) == (True, note)
    assert [source["cited"] for source in answer["sources"]] == [False]
    assert len(ledger(engine)) == 1


@pytest.mark.parametrize("by_label", [False, True])
def test_what_the_gate_withholds_is_reported_and_never_sent(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch, by_label: bool
) -> None:
    app = make_app(vault_dir, CLOUD_ROUTES)
    engine: Engine = app.state.engine
    client = TestClient(
        app, base_url=LOCAL, headers={"Authorization": f"Bearer {app.state.token}", "Origin": LOCAL}
    )
    syllabus, _ = add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    private, private_chunks = add_document(engine, PRIVATE_TITLE, PRIVATE, local_only=not by_label)
    if by_label:
        add_local_only_label(engine, private)
    spy = Spy(name="anthropic")
    use(monkeypatch, spy)
    found = asked(client)
    assert found[1][1] == {"provider": "anthropic", "model": "claude-sonnet-5-5", "sources": 1}
    answer = found[-1][1]
    assert [source["document_id"] for source in answer["sources"]] == [syllabus]
    reason = "label_local_only" if by_label else "document_local_only"
    assert answer["withheld"] == [{"chunk_id": chunk, "reason": reason} for chunk in private_chunks]
    assert (answer["sources_found"], answer["sources_withheld"]) == (2, 1)
    (request,) = spy.requests
    assert all("Vellichor" not in source.text + source.title for source in request.sources)

    # With only the withheld document left, no model is called.
    add_document(engine, PRIVATE_TITLE, PRIVATE, local_only=True)
    found = asked(client, {"question": "Canary-Vellichor penicillin allergy"})
    assert names(found) == ["retrieving", "result"]
    assert found[-1][1]["outcome"] == "all_withheld"
    assert found[-1][1]["insufficient_evidence"] is True
    assert len(spy.requests) == 1


# --- failures ----------------------------------------------------------------------------------


def no_route(app: FastAPI, _monkeypatch: pytest.MonkeyPatch) -> None:
    settings: Settings = app.state.settings
    app.state.settings = settings.model_copy(
        update={"ai": Settings.model_validate({"ai": {"routes": {"answer": None}}}).ai}
    )


def invalid_choice(_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    def refused(*_args: object) -> None:
        raise InvalidChoiceError

    monkeypatch.setattr(ask_module, "route", refused)


def retrieval_failed(_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise sqlite3.OperationalError(f"no such table near {QUESTION}")

    monkeypatch.setattr(answer_ranking, "rank_chunks", broken)


def answer_with(answer: dict[str, Any], stop: StopReason) -> Callable[..., None]:
    def setup(_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
        use(monkeypatch, Spy(answer=answer, stop=stop))

    return setup


def ledger_failed(_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise LedgerError

    monkeypatch.setattr(ask_module, "record_call", broken)


def provider_error(_app: FastAPI, monkeypatch: pytest.MonkeyPatch) -> None:
    use(monkeypatch, FakeProvider(failure=ErrorKind.TIMEOUT))


def nothing(_app: FastAPI, _monkeypatch: pytest.MonkeyPatch) -> None:
    pass


# Each failure the service names, how to cause it through the route, and the events before it.
FAILURES: dict[AskFailure, tuple[Callable[..., None], dict[str, Any], list[str]]] = {
    AskFailure.INVALID_QUESTION: (nothing, {"question": "  \n\t"}, []),
    AskFailure.NO_ROUTE: (no_route, {"question": QUESTION}, []),
    AskFailure.INVALID_CHOICE: (invalid_choice, {"question": QUESTION}, []),
    AskFailure.PROVIDER_UNAVAILABLE: (
        nothing,
        {"question": QUESTION, "override": {"provider": "openai", "model": "gpt-5"}},
        [],
    ),
    AskFailure.RETRIEVAL_FAILED: (retrieval_failed, {"question": QUESTION}, ["retrieving"]),
    AskFailure.PROVIDER_ERROR: (
        provider_error,
        {"question": QUESTION},
        ["retrieving", "answering"],
    ),
    AskFailure.CUT_OFF: (
        answer_with({"answer": []}, StopReason.MAX_TOKENS),
        {"question": QUESTION},
        ["retrieving", "answering"],
    ),
    AskFailure.REFUSED: (
        answer_with({"answer": []}, StopReason.REFUSED),
        {"question": QUESTION},
        ["retrieving", "answering"],
    ),
    AskFailure.BAD_ANSWER: (
        answer_with({"answer": "S1", "insufficient_evidence": False}, StopReason.COMPLETE),
        {"question": QUESTION},
        ["retrieving", "answering"],
    ),
    AskFailure.LEDGER_FAILED: (ledger_failed, {"question": QUESTION}, ["retrieving", "answering"]),
}


def test_every_failure_is_covered() -> None:
    assert set(FAILURES) == set(AskFailure)


@pytest.mark.parametrize("failure", list(FAILURES), ids=[f.value for f in FAILURES])
def test_each_failure_is_one_error_event_in_fixed_text(
    client: TestClient,
    app: FastAPI,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
    failure: AskFailure,
) -> None:
    setup, body, before = FAILURES[failure]
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    setup(app, monkeypatch)
    found = asked(client, body)
    assert names(found) == [*before, "error"]
    kind = ErrorKind.TIMEOUT if failure is AskFailure.PROVIDER_ERROR else None
    expected = AskFailedError(failure, kind)
    assert found[-1][1] == {
        "failure": failure.value,
        "kind": None if kind is None else kind.value,
        "message": str(expected),
        "retryable": expected.retryable,
    }
    text = json.dumps(found) + formatted(caplog)
    for canary in CANARIES:
        assert canary not in text


@pytest.mark.parametrize("kind", list(ErrorKind))
def test_a_provider_error_carries_its_kind_and_whether_to_retry(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch, kind: ErrorKind
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    use(monkeypatch, FakeProvider(failure=kind))
    error = asked(client)[-1][1]
    assert error == {
        "failure": "provider_error",
        "kind": kind.value,
        "message": f"the provider could not answer: {LLMError(kind)}",
        "retryable": LLMError(kind).retryable,
    }
    (row,) = ledger(engine)
    assert (row.status, row.error_kind) == ("error", kind.value)


def test_an_unexpected_failure_is_fixed_text_and_logged_by_class_only(
    client: TestClient,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def broken(*_args: object, **_kwargs: object) -> None:
        raise RuntimeError(f"{PRIVATE} {QUESTION}")

    monkeypatch.setattr(api_ask, "ask", broken)
    found = asked(client)
    assert found == [
        (
            "error",
            {
                "failure": "internal_error",
                "kind": None,
                "message": api_ask.INTERNAL_ERROR_TEXT,
                "retryable": False,
            },
        )
    ]
    written = formatted(caplog)
    assert " ask.route_failed " in written
    assert "RuntimeError" in written
    for canary in CANARIES:
        assert canary not in written


def test_the_default_route_to_anthropic_without_a_key_is_a_provider_error_with_no_network(
    vault_dir: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    app = make_app(vault_dir, routes=None)  # the default routes: Anthropic
    add_document(app.state.engine, SYLLABUS_TITLE, SYLLABUS)
    client = TestClient(
        app, base_url=LOCAL, headers={"Authorization": f"Bearer {app.state.token}", "Origin": LOCAL}
    )
    attempts: list[str] = []

    def refuse(what: str) -> Callable[..., None]:
        def refused(*_args: object, **_kwargs: object) -> None:
            attempts.append(what)
            raise OSError("network access refused by the test")

        return refused

    def refuse_outside(what: str, original: Callable[..., Any]) -> Callable[..., Any]:
        def checked(sock: socket.socket, address: Any, *args: object) -> Any:
            # Windows' event loop wakes itself through a socket pair joined over the
            # loopback address (asyncio's proactor and socket.socketpair's fallback).
            host = address[0] if isinstance(address, tuple) else None
            if sock.family in (socket.AF_INET, socket.AF_INET6) and host in ("127.0.0.1", "::1"):
                return original(sock, address, *args)
            attempts.append(what)
            raise OSError("network access refused by the test")

        return checked

    # Resolving any name and connecting anywhere but the loopback address are refused.
    monkeypatch.setattr(socket.socket, "connect", refuse_outside("connect", socket.socket.connect))
    monkeypatch.setattr(
        socket.socket, "connect_ex", refuse_outside("connect_ex", socket.socket.connect_ex)
    )
    for name in ("create_connection", "getaddrinfo", "gethostbyname"):
        monkeypatch.setattr(socket, name, refuse(name))
    found = asked(client)
    assert names(found) == ["retrieving", "answering", "error"]
    assert found[1][1] == {"provider": "anthropic", "model": "claude-sonnet-5-5", "sources": 1}
    assert found[-1][1] == {
        "failure": "provider_error",
        "kind": "authentication",
        "message": f"the provider could not answer: {LLMError(ErrorKind.AUTHENTICATION)}",
        "retryable": False,
    }
    assert attempts == []
    (row,) = ledger(app.state.engine)
    assert (row.provider, row.status, row.error_kind) == ("anthropic", "error", "authentication")


# --- the request -------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("body", "loc"),
    [
        ({}, ["body", "question"]),
        ({"question": 5}, ["body", "question"]),
        ({"question": None}, ["body", "question"]),
        ({"question": True}, ["body", "question"]),
        ({"question": [CANARY]}, ["body", "question"]),
        ({"question": {CANARY: CANARY}}, ["body", "question"]),
        ({"question": CANARY, "deep": "true"}, ["body", "deep"]),
        ({"question": CANARY, "deep": "false"}, ["body", "deep"]),
        ({"question": CANARY, "deep": 1}, ["body", "deep"]),
        ({"question": CANARY, "deep": 0}, ["body", "deep"]),
        ({"question": CANARY, "deep": None}, ["body", "deep"]),
        ({"question": CANARY, "deep": CANARY}, ["body", "deep"]),
        ({"question": CANARY, "override": CANARY}, ["body", "override"]),
        ({"question": CANARY, "override": "fake/fake-answer"}, ["body", "override"]),
        ({"question": CANARY, "override": {}}, ["body", "override"]),
        ({"question": CANARY, "override": {"provider": "fake"}}, ["body", "override"]),
        ({"question": CANARY, "override": {"model": "fake-answer"}}, ["body", "override"]),
        (
            {"question": CANARY, "override": {"provider": "Fake", "model": "fake-answer"}},
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": CANARY, "model": "fake-answer"}},
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": "fake", "model": "fake-answer\n"}},
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": "fake", "model": "fake answer"}},
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": "fake", "model": ""}},
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": "fake", "model": 5}},
            ["body", "override"],
        ),
        (
            {
                "question": CANARY,
                "override": {"provider": "fake", "model": "fake-answer", "batch": False},
            },
            ["body", "override"],
        ),
        (
            {"question": CANARY, "override": {"provider": "fake", "model": CANARY, CANARY: 1}},
            ["body", "override"],
        ),
        ({"question": CANARY, CANARY: CANARY}, ["body"]),
        ({"question": CANARY, "Question": CANARY}, ["body"]),
        ({"question": CANARY, "scope": CANARY}, ["body"]),
    ],
)
def test_a_body_that_is_not_a_question_is_refused_in_fixed_text(
    client: TestClient,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    body: dict[str, Any],
    loc: list[str],
) -> None:
    response = client.post(URL, json=body)
    assert_private(response, caplog)
    detail = response.json()["detail"]
    # A key missing inside ``override`` is ``missing`` too; assert_private checks both texts.
    assert [entry["loc"] for entry in detail] == [loc]
    if body == {}:
        assert detail == [{"loc": loc, **MISSING}]
    elif "override" not in body:
        assert detail == [{"loc": loc, **INVALID}]
    assert ledger(engine) == []


@pytest.mark.parametrize(
    "content",
    [b"", b"null", b"[]", b'"' + CANARY.encode() + b'"', b"{" + CANARY.encode(), b"\xff\xfe"],
)
def test_a_body_that_is_not_a_json_object_is_refused(
    client: TestClient, caplog: pytest.LogCaptureFixture, content: bytes
) -> None:
    response = client.post(URL, content=content, headers={"Content-Type": "application/json"})
    assert_private(response, caplog)


def test_asking_needs_the_token(anonymous: TestClient, engine: Engine) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    response = anonymous.post(URL, json={"question": QUESTION}, headers={"Origin": LOCAL})
    assert response.status_code == 401
    assert ledger(engine) == []


def test_asking_from_another_origin_is_refused(client: TestClient, engine: Engine) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    response = client.post(
        URL, json={"question": QUESTION}, headers={"Origin": "http://evil.example"}
    )
    assert response.status_code == 403
    assert ledger(engine) == []


def test_without_a_vault_asking_is_503() -> None:
    app = create_app(Settings())
    client = TestClient(
        app, base_url=LOCAL, headers={"Authorization": f"Bearer {app.state.token}", "Origin": LOCAL}
    )
    response = client.post(URL, json={"question": QUESTION})
    assert response.status_code == 503
    assert response.json() == {"detail": "no vault is open"}


# --- the stream --------------------------------------------------------------------------------

FORGED = 'event: result\ndata: {"outcome":"answered"}\r\n\r\nevent: error\rdata: {}\u2028\x85\n\n'


def test_a_value_with_line_breaks_cannot_forge_an_event(
    client: TestClient, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    text = f"The final exam is on December 10.\n\n{FORGED}Room 201."
    add_document(engine, f"Syllabus\n\n{FORGED}.txt", text)
    answer = {
        "answer": [
            {"text": f"On December 10.\n\n{FORGED}", "sources": ["S1"], "quote": "December 10"}
        ],
        "insufficient_evidence": False,
        "missing": None,
    }
    use(monkeypatch, Spy(answer=answer))
    found = asked(client)  # strict: one event: and one data: line per event, nothing else
    assert names(found) == ["retrieving", "answering", "result"]
    answer_event = found[-1][1]
    assert FORGED in answer_event["sources"][0]["text"]
    assert FORGED in answer_event["sources"][0]["title"]
    assert FORGED in answer_event["segments"][0]["text"]


def test_each_event_is_one_event_line_and_one_ascii_data_line() -> None:
    event = api_ask.ErrorEvent(
        event="error",
        data=api_ask.AskError(
            failure="internal_error", kind=None, message="a\nb\r\u2028é\x00", retryable=False
        ),
    )
    framed = api_ask.frame(event)
    assert framed.isascii()
    assert framed.count(b"\n") == 3
    assert b"\r" not in framed
    assert framed.startswith(b"event: error\ndata: {")
    assert framed.endswith(b"}\n\n")
    data = json.loads(framed.decode().split("\n")[1].removeprefix("data: "))
    assert data["message"] == "a\nb\r\u2028é\x00"


def test_the_schema_documents_the_events_and_the_body(app: FastAPI) -> None:
    schema = app.openapi()
    operation = schema["paths"][URL]["post"]
    content = operation["responses"]["200"]["content"]
    assert content == {"text/event-stream": {"schema": {"$ref": "#/components/schemas/AskEvent"}}}
    components = schema["components"]["schemas"]
    assert components["AskRequest"]["additionalProperties"] is False
    assert components["ModelChoice"]["additionalProperties"] is False
    mapping = components["AskEvent"]["discriminator"]["mapping"]
    assert set(mapping) == EVENT_NAMES
    for name in ("RetrievingEvent", "AnsweringEvent", "ResultEvent", "ErrorEvent"):
        assert components[name]["required"] == ["event", "data"]


def test_the_schemas_closed_values_are_the_services() -> None:
    assert set(api_ask._TASK_NAMES) == {Task.ANSWER, Task.ANSWER_DEEP}
    assert set(get_args(api_ask.AskTaskName)) == set(api_ask._TASK_NAMES.values())
    assert all(name == task.value for task, name in api_ask._TASK_NAMES.items())
    assert set(api_ask._OUTCOME_NAMES) == set(Outcome)
    assert set(get_args(api_ask.AskOutcome)) == {outcome.value for outcome in Outcome}
    assert all(name == outcome.value for outcome, name in api_ask._OUTCOME_NAMES.items())


def test_no_schema_name_is_qualified_by_its_module(app: FastAPI) -> None:
    # Two models or enums of one name would be renamed ``vault__...`` in the frontend's types.
    assert not [name for name in app.openapi()["components"]["schemas"] if "__" in name]


def test_nothing_private_reaches_the_log(
    client: TestClient,
    engine: Engine,
    caplog: pytest.LogCaptureFixture,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS, section=SECTION)
    add_document(engine, PRIVATE_TITLE, PRIVATE)
    add_document(engine, NOTES_TITLE, NOTES)
    asked(client)
    asked(client, {"question": "Canary-Vellichor penicillin"})
    use(monkeypatch, FakeProvider(failure=ErrorKind.TIMEOUT))
    asked(client)
    asked(client, {"question": "Canary-Petrichor " * (MAX_QUESTION_TERMS + 1)})
    client.post(URL, json={"question": QUESTION, "deep": "Canary-Petrichor"})
    written = formatted(caplog)
    assert " ask.answered " in written
    assert " ask.failed " in written
    for canary in CANARIES:
        assert canary not in written, canary
    assert "December" not in written


# --- one question at a time and clients that leave ---------------------------------------------


class Held:
    """A provider whose ``generate`` waits until the test lets it go, counting the calls that run
    at once; it then answers as the fake does."""

    name = "fake"

    def __init__(self) -> None:
        self.inner = FakeProvider()
        self.started = threading.Semaphore(0)
        self.go = threading.Event()
        self.lock = threading.Lock()
        self.running = 0
        self.most = 0
        self.calls = 0

    def generate(self, req: LLMRequest) -> LLMResponse:
        with self.lock:
            self.calls += 1
            self.running += 1
            self.most = max(self.most, self.running)
        self.started.release()
        try:
            assert self.go.wait(10)
            return self.inner.generate(req)
        finally:
            with self.lock:
                self.running -= 1

    def stream(self, req: LLMRequest) -> Any:
        return self.inner.stream(req)

    def count_tokens(self, req: LLMRequest) -> int:
        return self.inner.count_tokens(req)


class Exchange:
    """One request to the app as a server would make it, with a client that can leave."""

    def __init__(self, app: FastAPI, question: str = QUESTION) -> None:
        self.app = app
        self.body = json.dumps({"question": question}).encode()
        self.leave = anyio.Event()
        self.sent: list[dict[str, Any]] = []
        self.done = anyio.Event()

    async def run(self) -> None:
        scope = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.3"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": URL,
            "raw_path": URL.encode(),
            "root_path": "",
            "query_string": b"",
            "headers": [
                (b"host", b"localhost"),
                (b"origin", LOCAL.encode()),
                (b"authorization", f"Bearer {self.app.state.token}".encode()),
                (b"content-type", b"application/json"),
                (b"content-length", str(len(self.body)).encode()),
            ],
            "client": ("127.0.0.1", 50000),
            "server": ("localhost", 80),
            "state": {},
        }
        read = False

        async def receive() -> dict[str, Any]:
            nonlocal read
            if not read:
                read = True
                return {"type": "http.request", "body": self.body, "more_body": False}
            await self.leave.wait()
            return {"type": "http.disconnect"}

        async def send(message: MutableMapping[str, Any]) -> None:
            self.sent.append(dict(message))

        try:
            await self.app(scope, receive, send)
        finally:
            self.done.set()

    @property
    def text(self) -> str:
        return b"".join(
            m.get("body", b"") for m in self.sent if m["type"] == "http.response.body"
        ).decode()

    @property
    def finished(self) -> bool:
        return any(
            m["type"] == "http.response.body" and not m.get("more_body", False) for m in self.sent
        )


async def started(held: Held) -> None:
    assert await anyio.to_thread.run_sync(held.started.acquire, True, 10)


def test_one_question_runs_at_a_time(
    app: FastAPI, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    held = Held()
    use(monkeypatch, held)
    first, second = Exchange(app), Exchange(app)

    async def main() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(first.run)
            await started(held)
            group.start_soon(second.run)
            await anyio.sleep(0.3)
            assert held.calls == 1  # the second waits for the slot
            held.go.set()
            await first.done.wait()
            await second.done.wait()

    anyio.run(main)
    assert (held.calls, held.most) == (2, 1)
    for exchange in (first, second):
        assert exchange.finished
        assert names(events(exchange.text)) == ["retrieving", "answering", "result"]
    assert [row.status for row in ledger(engine)] == ["ok", "ok"]


def test_a_client_that_leaves_mid_answer_leaves_a_complete_record(
    app: FastAPI, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    held = Held()
    use(monkeypatch, held)
    leaving = Exchange(app)
    after = Exchange(app)

    async def main() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(leaving.run)
            await started(held)
            leaving.leave.set()
            await anyio.sleep(0.2)
            assert not leaving.done.is_set()  # the call that was sent is finished, not dropped
            held.go.set()
            await leaving.done.wait()
            # The slot is free again.
            group.start_soon(after.run)
            await after.done.wait()

    anyio.run(main)
    # The result of the abandoned question was not sent, and its call was recorded once.
    assert names(events(leaving.text)) == ["retrieving", "answering"]
    assert not leaving.finished
    assert names(events(after.text)) == ["retrieving", "answering", "result"]
    rows = ledger(engine)
    assert [row.status for row in rows] == ["ok", "ok"]
    assert all(row.output_tokens is not None for row in rows)


def test_a_client_that_leaves_while_waiting_is_never_asked(
    app: FastAPI, engine: Engine, monkeypatch: pytest.MonkeyPatch
) -> None:
    add_document(engine, SYLLABUS_TITLE, SYLLABUS)
    held = Held()
    use(monkeypatch, held)
    first, waiting = Exchange(app), Exchange(app)

    async def main() -> None:
        async with anyio.create_task_group() as group:
            group.start_soon(first.run)
            await started(held)
            group.start_soon(waiting.run)
            await anyio.sleep(0.2)
            waiting.leave.set()
            with anyio.fail_after(5):
                await waiting.done.wait()  # it stops at once, without waiting for the slot
            held.go.set()
            await first.done.wait()

    anyio.run(main)
    assert held.calls == 1
    assert waiting.text == ""
    assert names(events(first.text)) == ["retrieving", "answering", "result"]
    assert len(ledger(engine)) == 1
