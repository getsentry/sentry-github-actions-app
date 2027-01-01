from __future__ import annotations

import hmac
import json
import logging
from typing import Any
from typing import ClassVar
from typing import Iterator

import pytest
import responses
import sentry_sdk
from flask import Flask
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport
from werkzeug.test import TestResponse

from src import main
from src.sentry_config import SENTRY_CONFIG_API_URL
from src.sentry_scrubbing import FILTERED
from src.sentry_scrubbing import scrub_event
from src.sentry_scrubbing import SENSITIVE_KEYS
from tests.helpers import sentry_config_response
from tests.helpers import WEBHOOK_SECRET

TOKEN = "ghs_installationtokenvalue"
# Kept out of the test bodies, as an error event includes the failing frame's source lines
CRUMB_SECRET = "SECRET-CRUMB"


class CapturingTransport(Transport):
    events: ClassVar[list[Any]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.events.extend(
            item.payload.json for item in envelope.items if item.type == "event"
        )


@pytest.fixture
def app_sentry() -> Iterator[list[Any]]:
    CapturingTransport.events = []
    main.init_sentry("https://key@o1.ingest.sentry.io/1", transport=CapturingTransport)
    yield CapturingTransport.events
    sentry_sdk.init()


@responses.activate
def test_github_tokens_are_scrubbed_from_app_errors(
    gh_app_env: None,
    app_sentry: list[Any],
    webhook_event: dict[str, Any],
) -> None:
    data = webhook_event["payload"]
    data["installation"] = {"id": 1}
    org = data["repository"]["owner"]["login"]
    responses.post(
        "https://api.github.com/app/installations/1/access_tokens",
        json={"token": TOKEN},
    )
    responses.delete("https://api.github.com/installation/token", status=204)
    responses.get(
        SENTRY_CONFIG_API_URL.replace("{owner}", org),
        json=sentry_config_response("https://foo@o1.ingest.sentry.io/2"),
    )
    # Fails after the token is in the request headers and the token response
    responses.get(data["workflow_job"]["run_url"], status=502)

    body = json.dumps(data).encode()
    signature = hmac.new(
        WEBHOOK_SECRET.encode(), msg=body, digestmod="sha256"
    ).hexdigest()
    client = main.create_app().test_client()
    resp = client.post(
        "/",
        data=body,
        headers={
            "Content-Type": "application/json",
            "X-GitHub-Event": "workflow_job",
            "X-Hub-Signature-256": f"sha256={signature}",
        },
    )
    sentry_sdk.flush()

    assert resp.status_code == 500
    assert app_sentry, "the error should reach Sentry"
    assert TOKEN not in json.dumps(app_sentry)


class AllItemsTransport(Transport):
    items: ClassVar[list[tuple[str, dict[str, Any]]]] = []

    def capture_envelope(self, envelope: Envelope) -> None:
        self.items.extend(
            (item.type or "", json.loads(item.payload.get_bytes()))
            for item in envelope.items
        )


@pytest.fixture
def all_items() -> Iterator[list[tuple[str, dict[str, Any]]]]:
    AllItemsTransport.items = []
    main.init_sentry("https://key@o1.ingest.sentry.io/1", transport=AllItemsTransport)
    yield AllItemsTransport.items
    sentry_sdk.init()


def _of_type(items: list[tuple[str, dict[str, Any]]], type_: str) -> list[Any]:
    return [payload for item_type, payload in items if item_type == type_]


def _get_probe(
    app: Flask, path: str = "/probe?token=SECRET-QUERY&page=1"
) -> TestResponse:
    resp = app.test_client().get(
        path,
        headers={
            "Authorization": "Bearer SECRET-HEADER",
            "Cookie": "session=SECRET-COOKIE",
            "X-Forwarded-For": "203.0.113.9",
            "X-Custom": "keep-me",
        },
    )
    sentry_sdk.flush()
    return resp


def test_spans_do_not_carry_secrets(
    gh_app_env: None, all_items: list[tuple[str, dict[str, Any]]]
) -> None:
    # `before_send` never sees spans, so only `data_collection` keeps secrets out of them.
    app = main.create_app()
    app.add_url_rule("/probe", "probe", lambda: "ok")

    assert _get_probe(app).status_code == 200

    spans = _of_type(all_items, "span")
    assert spans, "the request should be traced"
    dumped = json.dumps(spans)
    for secret in ("SECRET-QUERY", "SECRET-HEADER", "SECRET-COOKIE", "203.0.113.9"):
        assert secret not in dumped
    assert "keep-me" in dumped, "headers outside the denylist should be kept"


def test_error_events_do_not_carry_secrets_and_keep_breadcrumbs(
    gh_app_env: None,
    all_items: list[tuple[str, dict[str, Any]]],
) -> None:
    app = main.create_app()

    def probe() -> str:
        sentry_sdk.add_breadcrumb(
            category="probe", message="step", data={"token": CRUMB_SECRET, "n": 1}
        )
        raise RuntimeError("boom")

    app.add_url_rule("/probe", "probe", probe)

    assert _get_probe(app).status_code == 500

    (event,) = _of_type(all_items, "event")
    dumped = json.dumps(event)
    # Frame variables hold the raw WSGI environ, so the query string is only checked
    # where the SDK reports it as part of the request
    assert "SECRET-QUERY" not in json.dumps(event["request"])
    for secret in (
        "SECRET-HEADER",
        "SECRET-COOKIE",
        CRUMB_SECRET,
        "203.0.113.9",
    ):
        assert secret not in dumped
    (crumb,) = (
        c for c in event["breadcrumbs"]["values"] if c.get("category") == "probe"
    )
    assert crumb["data"] == {"token": "[Filtered]", "n": 1}
    assert event["request"]["headers"]["X-Custom"] == "keep-me"


def test_only_error_logs_become_events(
    all_items: list[tuple[str, dict[str, Any]]],
) -> None:
    logger = logging.getLogger("test_only_error_logs_become_events")
    logger.warning("just a warning")
    logger.error("a real problem")
    sentry_sdk.flush()

    (event,) = _of_type(all_items, "event")
    assert event["logentry"]["message"] == "a real problem"
    # Sentry Logs stay off, so log records are not sent as log items
    assert not _of_type(all_items, "log")


def test_scrub_event_filters_sensitive_keys_at_any_depth() -> None:
    event: Any = {
        "request": {
            "headers": {"Authorization": "a", "X-Custom": "keep"},
            "cookies": {"session": "c", "theme": "dark"},
            "data": {"outer": [{"password": "p", "name": "keep"}]},
        },
        "extra": {"nested": {"deeper": [{"API_KEY": "k"}]}},
        "user": {"ip_address": "1.2.3.4", "id": "keep"},
        "breadcrumbs": {"values": [{"data": {"token": "t", "ok": 1}}]},
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {"vars": {"headers": {"authorization": "a", "x": 1}}}
                        ]
                    }
                }
            ]
        },
    }

    scrubbed = scrub_event(event, {})

    assert scrubbed == {
        "request": {
            "headers": {"Authorization": FILTERED, "X-Custom": "keep"},
            "cookies": {"session": FILTERED, "theme": "dark"},
            "data": {"outer": [{"password": FILTERED, "name": "keep"}]},
        },
        "extra": {"nested": {"deeper": [{"API_KEY": FILTERED}]}},
        "user": {"ip_address": FILTERED, "id": "keep"},
        "breadcrumbs": {"values": [{"data": {"token": FILTERED, "ok": 1}}]},
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {"vars": {"headers": {"authorization": FILTERED, "x": 1}}}
                        ]
                    }
                }
            ]
        },
    }


@pytest.mark.parametrize("key", sorted(SENSITIVE_KEYS))
def test_scrub_event_filters_every_denylisted_key(key: str) -> None:
    event: Any = {"extra": {key.upper(): "secret", "safe": "keep"}}

    assert scrub_event(event, {})["extra"] == {key.upper(): FILTERED, "safe": "keep"}


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"request": None, "extra": None, "user": None, "breadcrumbs": None},
        {"request": {"headers": None}, "breadcrumbs": {"values": []}},
        {"extra": {1: "int key", None: {"password": "p"}}},
        {"exception": {"values": [{"stacktrace": {"frames": None}}]}},
        {"exception": {"values": [{"stacktrace": {"frames": [{}]}}]}},
    ],
    ids=["empty", "none-fields", "none-headers", "odd-keys", "no-frames", "no-vars"],
)
def test_scrub_event_tolerates_missing_or_odd_fields(event: Any) -> None:
    assert scrub_event(event, {}) is event
