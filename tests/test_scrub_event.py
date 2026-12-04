from __future__ import annotations

from typing import Any
from typing import cast
from typing import TYPE_CHECKING

import pytest

from src.sentry_scrubbing import FILTERED
from src.sentry_scrubbing import scrub_event

if TYPE_CHECKING:
    from sentry_sdk._types import Event


def scrub(event: dict[str, Any]) -> dict[str, Any]:
    return cast("dict[str, Any]", scrub_event(cast("Event", event), {}))


def frame_vars(event: dict[str, Any]) -> dict[str, Any]:
    vars_: dict[str, Any] = event["exception"]["values"][0]["stacktrace"]["frames"][0][
        "vars"
    ]
    return vars_


def test_scrubs_nested_keys_in_frame_vars() -> None:
    event = {
        "exception": {
            "values": [
                {
                    "stacktrace": {
                        "frames": [
                            {
                                "vars": {
                                    "headers": {"Authorization": "secret"},
                                    "responses": [{"token": "secret", "id": 1}],
                                    "name": "kept",
                                }
                            }
                        ]
                    }
                }
            ]
        }
    }

    assert frame_vars(scrub(event)) == {
        "headers": {"Authorization": FILTERED},
        "responses": [{"token": FILTERED, "id": 1}],
        "name": "kept",
    }


def test_scrubs_threads_stacktraces() -> None:
    event = {
        "threads": {
            "values": [
                {"stacktrace": {"frames": [{"vars": {"creds": {"password": "x"}}}]}}
            ]
        }
    }

    scrubbed = scrub(event)

    (frame,) = scrubbed["threads"]["values"][0]["stacktrace"]["frames"]
    assert frame["vars"] == {"creds": {"password": FILTERED}}


def test_scrubs_request_headers_cookies_and_data() -> None:
    event = {
        "request": {
            "headers": {"Authorization": "secret", "Accept": "*/*"},
            "cookies": {"session": "secret", "theme": "dark"},
            "data": {"installation": {"id": 1}, "api_key": "secret"},
            "url": "https://example.com/",
        }
    }

    assert scrub(event)["request"] == {
        "headers": {"Authorization": FILTERED, "Accept": "*/*"},
        "cookies": {"session": FILTERED, "theme": "dark"},
        "data": {"installation": {"id": 1}, "api_key": FILTERED},
        "url": "https://example.com/",
    }


def test_scrubs_extra_user_and_breadcrumb_data() -> None:
    event = {
        "extra": {"response": {"token": "secret", "status": 502}},
        "user": {"id": "1", "ip_address": "203.0.113.1"},
        "breadcrumbs": {
            "values": [
                {"message": "no data"},
                {"data": {"headers": {"cookie": "secret"}, "url": "https://x.test"}},
            ]
        },
    }

    scrubbed = scrub(event)

    assert scrubbed["extra"] == {"response": {"token": FILTERED, "status": 502}}
    assert scrubbed["user"] == {"id": "1", "ip_address": FILTERED}
    assert scrubbed["breadcrumbs"]["values"] == [
        {"message": "no data"},
        {"data": {"headers": {"cookie": FILTERED}, "url": "https://x.test"}},
    ]


@pytest.mark.parametrize("key", ["Token", "PASSWORD", "X_Forwarded_For"])
def test_key_match_ignores_case(key: str) -> None:
    assert scrub({"extra": {key: "secret"}})["extra"] == {key: FILTERED}


def test_leaves_keys_that_only_contain_a_sensitive_word() -> None:
    # Matching is exact, like the 2.x scrubber's, so e.g. `token_type` stays readable
    extra = {"token_type": "bearer", "author": "octocat"}

    assert scrub({"extra": dict(extra)})["extra"] == extra


@pytest.mark.parametrize(
    "event",
    [
        {},
        {"request": None, "extra": None, "user": None, "breadcrumbs": None},
        {"breadcrumbs": {"values": [{"data": None}]}},
        {"exception": {"values": [{"stacktrace": {"frames": [{}]}}]}},
        {"exception": {"values": [{"stacktrace": {"frames": None}}]}},
    ],
)
def test_tolerates_missing_sections(event: dict[str, Any]) -> None:
    assert scrub(event) == event
