from __future__ import annotations

import hmac
from typing import ClassVar
from typing import Iterator
from typing import override

import pytest
import sentry_sdk
from sentry_sdk.envelope import Envelope
from sentry_sdk.transport import Transport

from src import main
from tests.helpers import WEBHOOK_SECRET

BODY = b'{"action": "queued"}'


class CapturingTransport(Transport):
    spans: ClassVar[list[dict[str, object]]] = []

    @override
    def capture_envelope(self, envelope: Envelope) -> None:
        for item in envelope.items:
            if item.type == "span" and item.payload.json:
                self.spans.extend(item.payload.json["items"])


@pytest.fixture
def app_spans(gh_app_env: None) -> Iterator[list[dict[str, object]]]:
    CapturingTransport.spans = []
    main.init_sentry("https://key@o1.ingest.sentry.io/1", transport=CapturingTransport)
    yield CapturingTransport.spans
    sentry_sdk.init()


def _post(body: bytes, signature: str) -> int:
    resp = (
        main.create_app()
        .test_client()
        .post(
            "/",
            data=body,
            headers={
                "Content-Type": "application/json",
                "X-GitHub-Event": "workflow_job",
                "X-Hub-Signature-256": f"sha256={signature}",
            },
        )
    )
    sentry_sdk.flush()
    return resp.status_code


def _sign(body: bytes) -> str:
    return hmac.new(WEBHOOK_SECRET.encode(), msg=body, digestmod="sha256").hexdigest()


def test_rejected_requests_are_not_traced(app_spans: list[dict[str, object]]) -> None:
    # Anyone can send these, so tracing them would let a flood use up the quota
    oversized = b" " * (main.MAX_WEBHOOK_BYTES + 1)
    assert _post(BODY, "0" * 64) == 400
    assert _post(oversized, "0" * 64) == 413
    assert main.create_app().test_client().post("/other").status_code == 404
    sentry_sdk.flush()

    assert app_spans == []


def test_each_signed_webhook_gets_its_own_trace(
    app_spans: list[dict[str, object]],
) -> None:
    assert _post(BODY, _sign(BODY)) == 200
    # The handler fails on a payload without an action
    assert _post(b"{}", _sign(b"{}")) == 500

    assert [(span["name"], span["status"]) for span in app_spans] == [
        ("/", "ok"),
        ("/", "error"),
    ]
    assert len({span["trace_id"] for span in app_spans}) == 2
