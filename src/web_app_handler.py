from __future__ import annotations

import base64
import hmac
import logging
import os
import re
from typing import Any
from typing import Callable
from typing import Mapping
from typing import NamedTuple
from urllib.parse import urlsplit

import requests
from sentry_sdk import metrics
from sentry_sdk.utils import BadDsn
from werkzeug.datastructures import Headers

from .github_app import GithubAppToken
from .github_sdk import GITHUB_API_URL
from .github_sdk import GithubClient
from src.sentry_config import fetch_config_for_github_org
from src.sentry_config import GITHUB_OWNER_PATTERN
from src.sentry_config import MissingConfig
from src.sentry_config import OrgConfig

LOGGING_LEVEL = os.environ.get("LOGGING_LEVEL", logging.INFO)
logger = logging.getLogger(__name__)
logger.setLevel(LOGGING_LEVEL)

GITHUB_REPO_NAME_PATTERN = re.compile(r"[A-Za-z0-9._-]+")
# Responses from GitHub or the org's Sentry project that only the org or the remote
# end can fix, by the metric they're counted under. Anyone can install the app, so
# reporting them would let one org flood the app's own Sentry project.
REFUSED_STATUSES = {403: "forbidden", 429: "rate_limited"}

# Flask's request headers, or a dict in tests
WebhookHeaders = Mapping[str, str] | Headers
# Sends the event's trace with the client and config of the payload's org
Sender = Callable[[GithubClient, OrgConfig], object]


def commit_traces_enabled() -> bool:
    # Off by default: it costs one GitHub API call per successful workflow run
    return os.environ.get("COMMIT_TRACES_ENABLED", "").lower() in ("1", "true")


def workflow_traces_enabled(org: str) -> bool:
    # Off by default, and opt-in per GitHub org (e.g. `getsentry`) while we verify it.
    # It costs one GitHub API call per completed workflow run
    orgs = os.environ.get("WORKFLOW_TRACES_ORGS", "")
    return org in {o.strip() for o in orgs.split(",") if o.strip()}


class WebAppHandler:
    def __init__(self, dry_run: bool = False) -> None:
        self.config = init_config()
        self.dry_run = dry_run

    def handle_event(
        self, data: dict[str, Any], headers: WebhookHeaders
    ) -> tuple[str, int]:
        # We return 200 to make webhook not turn red since everything got processed well
        http_code = 200
        reason = "OK"
        event = headers["X-GitHub-Event"]

        if event == "workflow_job":
            if data["action"] != "completed":
                reason = "We cannot do anything with this workflow state."
            elif data["workflow_job"]["conclusion"] == "skipped":
                # These are not traced, so don't spend GitHub API calls on them
                reason = "Skipped jobs are not traced."
            elif not self.dry_run:
                reason, http_code = self._send(
                    event,
                    data,
                    lambda client, _: client.send_trace(data["workflow_job"]),
                )
        elif event == "workflow_run":
            workflow_traces = workflow_traces_enabled(
                data["repository"]["owner"]["login"]
            )
            if not (commit_traces_enabled() or workflow_traces):
                reason = "Workflow run traces are not enabled."
            elif data["action"] != "completed":
                reason = "We cannot do anything with this workflow state."
            elif (
                not workflow_traces and data["workflow_run"]["conclusion"] != "success"
            ):
                # Only a successful run can turn its commit green, so don't spend
                # GitHub API calls on the others
                reason = "Only successful workflow runs can turn a commit green."
            elif not self.dry_run:

                def send(client: GithubClient, config: OrgConfig) -> None:
                    # Commit traces go first, so a failure in the opt-in workflow
                    # trace (e.g. listing the run's jobs times out) can't lose them
                    if commit_traces_enabled():
                        client.send_commit_trace(
                            data["workflow_run"], config.commit_workflows
                        )
                    if workflow_traces:
                        client.send_workflow_trace(data["workflow_run"])

                reason, http_code = self._send(event, data, send)
        else:
            reason = "Event not supported."

        return reason, http_code

    def _send(self, event: str, data: dict[str, Any], send: Sender) -> tuple[str, int]:
        # Only GitHub App webhooks carry an installation; repository webhooks don't
        installation_id: int | None = (data.get("installation") or {}).get("id")
        org: str = data["repository"]["owner"]["login"]
        if self.config.gh_app and installation_id is None:
            return (
                "The payload has no installation. Send it from the GitHub App's webhook.",
                400,
            )
        if not _targets_payload_repository(event, data):
            return "The payload's workflow doesn't belong to its repository.", 400

        try:
            # We are executing in Github App mode (the installation was checked above)
            if self.config.gh_app and installation_id is not None:
                with GithubAppToken(
                    private_key=self.config.gh_app.private_key,
                    app_id=self.config.gh_app.app_id,
                ).get_token(installation_id) as token:
                    self._send_with_token(token, installation_id, org, send)
            else:
                self._send_with_token(self.config.gh.token, installation_id, org, send)
        except BadDsn as e:
            # It's up to the org to fix its .sentry repo, so this isn't an error on our end
            logger.warning("%s has an invalid DSN in its sentry_config.ini: %s", org, e)
            metrics.count("invalid_dsn", 1, attributes={"owner": org})
            return "The DSN in the org's .sentry/sentry_config.ini is invalid.", 200
        except MissingConfig as e:
            # The org installed the app without setting it up, so it's up to the org
            logger.warning("%s", e)
            metrics.count("missing_config", 1, attributes={"owner": org})
            return "The org has no .sentry/sentry_config.ini the app can read.", 200
        except requests.HTTPError as e:
            if e.response is None or e.response.status_code not in REFUSED_STATUSES:
                raise
            # GitHub or the org's Sentry project refused us (e.g. a suspended
            # installation, a disabled DSN, or a rate limit). It's up to the org or
            # the remote end, so this isn't an error on our end.
            status = e.response.status_code
            host = urlsplit(e.response.url).hostname or ""
            logger.warning("%s got a %s from %s: %s", org, status, host, e)
            metrics.count(
                REFUSED_STATUSES[status], 1, attributes={"owner": org, "host": host}
            )
            return f"{host} refused the request with a {status}.", 200
        except (requests.ConnectionError, requests.Timeout) as e:
            # A timeout, reset, or TLS failure talking to GitHub or the org's Sentry
            # project. The trace is lost either way, and there's nothing to fix on our
            # end, so count it rather than report it. (SSLError is a ConnectionError.)
            url = e.request.url if e.request else None
            host = urlsplit(url or "").hostname or ""
            logger.warning("%s hit a network error talking to %s: %s", org, host, e)
            metrics.count("network_error", 1, attributes={"owner": org, "host": host})
            return f"The request to {host} failed with a network error.", 200
        return "OK", 200

    def _send_with_token(
        self,
        token: str | None,
        installation_id: int | None,
        org: str,
        send: Sender,
    ) -> None:
        config = fetch_config_for_github_org(org, token, installation_id)
        client = GithubClient(token=token, dsn=config.dsn, dry_run=self.dry_run)
        send(client, config)

    def valid_signature(self, body: bytes, headers: WebhookHeaders) -> bool:
        # Without a secret anyone could send a payload, and the app would act on it
        # with the token of whichever installation the payload names
        if not self.config.gh.webhook_secret:
            return False
        signature = headers.get("X-Hub-Signature-256", "").replace("sha256=", "")
        body_signature = hmac.new(
            self.config.gh.webhook_secret.encode(),
            msg=body,
            digestmod="sha256",
        ).hexdigest()
        # compare_digest raises TypeError for a str with non-ASCII characters, and
        # anyone can send this header, so compare bytes to reject it rather than crash
        return hmac.compare_digest(body_signature.encode(), signature.encode())


def _targets_payload_repository(event: str, data: dict[str, Any]) -> bool:
    """Whether the workflow the app reads with the token is in the payload's repository.

    The DSN comes from the repository owner's .sentry repo, so a workflow from another
    repository would send that repository's data to the owner's Sentry project.
    """
    repo: str = data["repository"]["full_name"]
    owner, _, name = repo.partition("/")
    if owner.lower() != data["repository"]["owner"]["login"].lower():
        return False
    # The name ends up in API URLs, so it can't hold another path (e.g. `../other/repo`)
    if (
        not GITHUB_OWNER_PATTERN.fullmatch(owner)
        or not GITHUB_REPO_NAME_PATTERN.fullmatch(name)
        or name in (".", "..")
    ):
        return False
    if event == "workflow_job":
        run_url = (
            rf"{re.escape(GITHUB_API_URL)}/repos/{re.escape(repo)}/actions/runs/\d+"
        )
        return bool(
            re.fullmatch(run_url, data["workflow_job"]["run_url"], re.IGNORECASE)
        )
    run_repo: str = data["workflow_run"]["repository"]["full_name"]
    return run_repo.lower() == repo.lower()


class GithubAppConfig(NamedTuple):
    app_id: str
    private_key: str


class GitHubConfig(NamedTuple):
    webhook_secret: str | None
    token: str | None


class Config(NamedTuple):
    gh_app: GithubAppConfig | None
    gh: GitHubConfig


def get_gh_app_private_key() -> str:
    # K_SERVICE is a reserved variable for Google Cloud services
    if os.environ.get("K_SERVICE") and not os.environ.get("GH_APP_PRIVATE_KEY"):
        # XXX: Put in here since it currently affects test execution
        # ImportError: dlopen(/Users/armenzg/code/github-actions-app/.venv/lib/python3.10/site-packages/grpc/_cython/cygrpc.cpython-310-darwin.so, 0x0002): tried: '/Users/armenzg/code/github-actions-app/.venv/lib/python3.10/site-packages/grpc/_cython/cygrpc.cpython-310-darwin.so'
        # (mach-o file, but is an incompatible architecture (have 'x86_64', need 'arm64e'))
        from google.cloud import secretmanager

        gcp_client = secretmanager.SecretManagerServiceClient()
        # The latest version, so rotating the key only needs a new secret version and
        # a new revision, not a code change
        uri = "projects/sentry-dev-tooling/secrets/SentryGithubAppPrivateKey/versions/latest"

        logger.info(f"Grabbing secret from {uri}")
        private_key = base64.b64decode(
            gcp_client.access_secret_version(
                name=uri,
            ).payload.data.decode("UTF-8"),
        ).decode()
    else:
        # Outside Cloud Run, or when the variable is set, read the key from the environment
        private_key = base64.b64decode(os.environ["GH_APP_PRIVATE_KEY"]).decode()
    return private_key


def init_config() -> Config:
    gh_app = None
    # This variable is the key to enabling Github App mode or not. If the key doesn't
    # load, fail rather than fall back to GH_TOKEN: in that mode every installation's
    # webhooks would run with one person's token.
    if os.environ.get("GH_APP_ID"):
        gh_app = GithubAppConfig(
            app_id=os.environ["GH_APP_ID"],
            private_key=get_gh_app_private_key(),
        )

    webhook_secret = os.environ.get("GH_WEBHOOK_SECRET")
    if not webhook_secret:
        logger.error("GH_WEBHOOK_SECRET is not set, so every webhook will be rejected.")

    return Config(
        gh_app,
        GitHubConfig(
            # This token is a PAT
            token=os.environ.get("GH_TOKEN"),
            webhook_secret=webhook_secret,
        ),
    )
