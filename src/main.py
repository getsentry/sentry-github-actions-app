from __future__ import annotations

import logging
import os
from typing import Any
from typing import NoReturn

import sentry_sdk
from flask import abort
from flask import Flask
from flask import jsonify
from flask import request
from flask import Response
from sentry_sdk import capture_exception
from sentry_sdk.integrations.flask import FlaskIntegration
from sentry_sdk.integrations.logging import LoggingIntegration

from .sentry_scrubbing import scrub_event
from .web_app_handler import WebAppHandler


def init_sentry(dsn: str, **options: Any) -> None:
    # This tracks errors and performance of the app itself rather than GH workflows
    sentry_sdk.init(
        dsn=dsn,
        integrations=[
            FlaskIntegration(),
            # 3.0 changed the defaults: `level` now sends Sentry Logs and `event_level`
            # is off, so this keeps 2.x's errors-only events
            LoggingIntegration(level=None, event_level=logging.ERROR),
        ],
        # Set traces_sample_rate to 1.0 to capture 100%
        # of transactions for performance monitoring.
        # We recommend adjusting this value in production.
        traces_sample_rate=1.0,
        environment=os.environ.get("FLASK_ENV", "production"),
        # 3.0 attaches stack traces to logged messages by default, 2.x did not
        attach_stacktrace=False,
        data_collection={
            "user_info": False,
            "http_bodies": ["incoming_request"],
            "graphql": {"document": False, "variables": False},
            "gen_ai": {"inputs": False, "outputs": False},
            "mcp": {"inputs": False, "outputs": False},
            "database_query_data": False,
            "queues": False,
            "http_headers": {
                "request": {
                    "mode": "denylist",
                    "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
                },
            },
            "cookies": {
                "mode": "denylist",
                "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
            },
            "url_query_params": {
                "mode": "denylist",
                "terms": ["forwarded", "-ip", "remote-", "via", "-user"],
            },
            "stack_frame_variables": {"mode": "denylist"},
        },
        # GitHub tokens sit in dicts in the frames' local variables (e.g. the request
        # `headers` and the access token response), and data_collection only checks
        # top-level variable names
        before_send=scrub_event,
        **options,
    )


APP_DSN = os.environ.get("APP_DSN")
if APP_DSN:
    init_sentry(APP_DSN)

LOGGING_LEVEL = os.environ.get("LOGGING_LEVEL", "INFO")
# Set the logging level for all loggers (e.g. requests)
logging.getLogger().setLevel(LOGGING_LEVEL)
logging.basicConfig()

# Logger for this module
logger = logging.getLogger(__name__)
logger.setLevel(LOGGING_LEVEL)
logger.info("App logging is working.")

# GitHub caps webhook payloads at 25 MB. Anyone can POST to the app, and it reads the
# whole body to check the signature, so don't read more than a webhook can be.
MAX_WEBHOOK_BYTES = 25 * 1024 * 1024


def create_app() -> Flask:
    # The handler reads its config (e.g. the GitHub App's private key) from the
    # environment, so build it when the app starts rather than on import
    handler = WebAppHandler()
    app = Flask(__name__)
    app.config["MAX_CONTENT_LENGTH"] = MAX_WEBHOOK_BYTES

    @app.route("/", methods=["POST"])
    def main() -> tuple[Response, int]:
        if not handler.valid_signature(request.data, request.headers):
            abort(
                400,
                "The secret you are using on your Github webhook does not match this app's secret.",
            )

        # Top-level crash preventing try block
        try:
            reason, http_code = handler.handle_event(
                request.get_json(), request.headers
            )
            return jsonify({"reason": reason}), http_code
        except Exception as e:
            logger.exception(e)
            capture_exception(e)
            return jsonify({"reason": "There was an error."}), 500

    if os.environ.get("FLASK_ENV") == "development":

        @app.route("/debug-sentry")
        def trigger_error() -> NoReturn:
            try:
                raise ZeroDivisionError("division by zero")
            except Exception as e:
                # Report it to Sentry
                capture_exception(e)
                # Let Flask handle the rest
                raise e

    return app
