# Scheduling in the background

## Production setup for call-list.com

Deploy the web release first. A Cloud Run cold start installs just the two generation tables in a bounded transaction. A failure leaves the public pages available and disables queue operations on that instance. The existing schedules, request records and publication settings are untouched.

Open Google Cloud Shell in the site's project. Review and run `python3 scripts/setup_generation.py` from this release, or upload just that file and run `python3 setup_generation.py`. Supply the Gmail or Google Workspace sender and a 16-character [app password](https://myaccount.google.com/apppasswords) at its hidden prompt. Google requires two-step verification and the account must allow app passwords. Never put a password in source, a command argument or the recipient list.

The setup uses the operator's existing gcloud session. It enables Cloud Tasks, Secret Manager, IAM and Cloud Run, then provisions a queue, a dispatcher identity and a worker identity. It binds queue enqueue and dispatcher act-as access to the web service account, grants the dispatcher permission to invoke the worker job, and restricts the worker's new secret grants to the SMTP password and any database override. The worker uses the same immutable image as the website. The web service receives only queue configuration. The script checks queue table access and authenticates to Gmail without sending mail before it updates the web configuration.

Set recipients in **Configure Max Calls → Generation emails**. In **Scheduling workspace → Background runs**, start a run, wait for queue confirmation, then close the page. A job creates one unpublished draft. The administrator links use the saved row ID, so a later reuse of the version number cannot redirect a link to another draft.

Cloud Tasks sends an OAuth-authenticated POST to the Cloud Run Jobs API. This short call starts a worker with a 40-minute deadline, independently of the website's five-minute request limit. Only the worker retrieves the saved inputs. Before the managed queue is configured, the Taiwan service can also start the dedicated job directly if its existing identity already has the required Run permissions. It will only create a missing job from an immutable revision with a packaged database setting or a Secret Manager reference. This path never changes IAM or provisions email. Check **Generation history** for dispatch errors.

## Operations

* Use the Cloud Run Job's execution logs and Cloud Tasks delivery metrics to diagnose startup problems. A queued run without a live worker can be cancelled. A running worker sends a heartbeat every two seconds and checks for cancellation. A retry can reclaim a stale lease after 90 seconds. The final transaction checks ownership before saving. Temporary inputs are removed on completion, cancellation or failure.
* Email is sent to the configured list at delivery time. Notifications show the original coverage and fairness summary. Mail delivery status is separate from the draft. A sender failure does not affect the roster. An interrupted worker can pick up pending mail on its next invocation. Delivery with an uncertain SMTP acknowledgement is not automatically repeated.
* When changing the worker or solver, update the job to the new web revision's image digest with `gcloud run jobs update pmh-scheduling-taiwan-generation --region=asia-east1 --image=IMAGE_DIGEST`. Re-run the setup script when rotating Gmail credentials. It creates a new secret version.
* For rollback, pause the queue, cancel queued runs as needed and route the web service to its previous healthy revision. Leave the additive tables in place to retain history. To repair missing tables without reseeding the application, run `python -m generation_worker --migrate` using the app's database identity.
* Cloud Tasks and worker execution, stored secret versions and database activity may incur charges.

## Local or separately hosted worker

Use the application's virtual environment. Select an isolated database before starting any Python process. Set `SCHEDULE_WORKER_MODE=poll` on the web application, and run `python -m generation_worker --watch` under a supervisor with the same database. The web process remains independent of the worker. Run without `--watch` to consume a single job. A file-backed SQLite database works for local testing.

For a private SMTP deployment, set `SCHEDULE_SMTP_USERNAME`, `SCHEDULE_SMTP_PASSWORD` and `SCHEDULE_PUBLIC_URL` on the worker and `SCHEDULE_MAIL_ENABLED=1` on the website. The default is Gmail over TLS on port 465. Override `SCHEDULE_SMTP_HOST`, `SCHEDULE_SMTP_PORT` and `SCHEDULE_MAIL_FROM` for another provider. Non-465 connections require STARTTLS. Run `python -m generation_worker --check` to verify login without sending mail.
