# Deployment

This page covers Sentry's own deployment of the app and its GitHub App. Users installing the GitHub App don't need it.

## Backend deployment

The app runs on Google Cloud Run as the `github-actions-app` service in `us-central1`. When code merges to `main`, Google Cloud Build runs [`cloudbuild.yaml`](../cloudbuild.yaml). It builds a Docker image, tags it with the commit SHA and `latest`, and deploys the SHA tag to the service as a new revision. The deploy changes only the image, so the service keeps its environment variables and secrets. To roll back, deploy an older SHA tag or route traffic to an older revision in the Cloud Run console. The GitHub App's webhook URL points at this deployment.

The Cloud Build trigger's service account needs `roles/run.developer` on the service, and `roles/iam.serviceAccountUser` on the service's runtime service account. Without them, the build pushes the image and then fails at the deploy step.

The image reports its commit SHA as the Sentry release, so the release on the app's own events shows which commit is deployed. `ci.yml` creates a Sentry release for each commit on `main` when it merges. A failed Cloud Build or a manual rollback can still leave a different commit live, so check the release on the app's events.

A Sentry project tracks errors of the backend itself. Its DSN is `APP_DSN`.

### Environment variables

| Variable | Purpose |
| --- | --- |
| `APP_DSN` | Optional. Reports the app's own errors and performance to Sentry. |
| `GH_WEBHOOK_SECRET` | Required. Secret shared with the GitHub webhook. The app rejects requests that aren't signed with it, and rejects every request when it's unset. Generate one with `python3 -c 'import secrets; print(secrets.token_urlsafe(20))'`. |
| `GH_APP_ID` | GitHub App ID, shown on the GitHub App page. Setting it turns on GitHub App mode. |
| `GH_APP_PRIVATE_KEY` | Base64-encoded GitHub App private key. On Cloud Run (`K_SERVICE` set) without this variable, the app reads the latest version of the `SentryGithubAppPrivateKey` secret in Google Secret Manager instead, once at startup. To rotate the key, add a new secret version and deploy a new revision. See `get_gh_app_private_key` in `src/web_app_handler.py`. |
| `GH_TOKEN` | Optional personal access token. The app uses it only when `GH_APP_ID` is unset. With `GH_APP_ID` set, the app doesn't start if the private key fails to load. |
| `COMMIT_TRACES_ENABLED` | Set to `true` or `1` to send `ci.commit` transactions. Requires the **Workflow run** event subscription. |
| `WORKFLOW_TRACES_ORGS` | Comma-separated GitHub orgs (e.g. `getsentry`) to send `ci.workflow` transactions for. Requires the **Workflow run** event subscription. |
| `LOGGING_LEVEL` | Optional Python logging level. Defaults to `INFO`. |
| `FLASK_ENV` | Sets the `APP_DSN` environment. Defaults to `production`. `development` adds the `/debug-sentry` route. |

## Configure the GitHub App

Only Sentry GitHub admins can change the app.

1. Set the webhook URL to the backend deployment.
2. Set the webhook secret to the deployment's `GH_WEBHOOK_SECRET`.
3. Set the permissions:
   - Actions (workflows, workflow runs, and artifacts): read-only.
   - Single file: `sentry_config.ini`.
4. Subscribe to the [Workflow job](https://docs.github.com/en/webhooks/webhook-events-and-payloads#workflow_job) event. To send commit or workflow traces, also subscribe to [Workflow run](https://docs.github.com/en/webhooks/webhook-events-and-payloads#workflow_run).
5. Under "Private keys", select "Generate a private key". GitHub downloads a `.pem` file.
6. Run `base64 -i <path_to_pem_file>` and set the output as `GH_APP_PRIVATE_KEY` on the deployment. Delete the `.pem` file.
7. Set `GH_APP_ID` on the deployment.
8. Select "Install App", install it on your GitHub org, and grant access to "All repositories".
