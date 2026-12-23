"""Load the deployed settings and check the app before Gunicorn opens its port."""

import os
from pathlib import Path

from dotenv import load_dotenv


def create_app():
    # Cloud Run settings take precedence over the previous image's configuration.
    load_dotenv("/app/.env", override=False)
    if not os.environ.get("SECRET_KEY"):
        os.environ["SECRET_KEY"] = Path(__file__).with_name(".session-key").read_text(encoding="ascii")

    from app import create_app as create_scheduler_app
    from helper import ENGINE

    app = create_scheduler_app()
    # Cloud Run's default request timeout is five minutes. Include data loading
    # and model setup in that window, leaving time for validation and delivery.
    app.config["SOLVE_REQUEST_BUDGET_SECONDS"] = 290
    # Each CP-SAT search worker keeps its own model and search state.
    app.config["SOLVE_SEARCH_WORKERS"] = 2
    client = app.test_client()
    try:
        for path, marker in (
            ("/", b"<title>Saved Schedule for"),
            ("/availability", b'id="requestCalendar"'),
            ("/admin_login", b'name="csrf_token"'),
        ):
            response = client.get(path, base_url="https://call-list.com", follow_redirects=True)
            if response.status_code != 200 or marker not in response.data:
                raise RuntimeError(f"Cloud Run startup check failed for {path} (HTTP {response.status_code})")
    finally:
        # The Gunicorn master will fork after preload. Close its database pool first.
        ENGINE.dispose()

    app.logger.info("Cloud Run startup checks passed for the saved schedule, request calendar, and admin login")
    return app
