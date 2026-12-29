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
    from helper import ENGINE, ensure_unique_availability, init_generation_tables, init_team_duty_tables

    app = create_scheduler_app()
    # Cloud Run's default request timeout is five minutes. Include data loading
    # and model setup in that window, leaving time for validation and delivery.
    app.config["SOLVE_REQUEST_BUDGET_SECONDS"] = 290
    # Each CP-SAT search worker keeps its own model and search state.
    app.config["SOLVE_SEARCH_WORKERS"] = 2
    client = app.test_client()
    try:
        with ENGINE.begin() as db:
            if db.dialect.name == 'postgresql':
                db.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
                db.exec_driver_sql("SET LOCAL statement_timeout = '12s'")
            ensure_unique_availability(db)
        # Add only the two private tables. Avoid full init_db (which also seeds
        # shared settings) and keep public service available during an outage.
        try:
            with ENGINE.begin() as db:
                if db.dialect.name == 'postgresql':
                    db.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
                    db.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
                    ready = db.exec_driver_sql(
                        "SELECT to_regclass('generation_jobs') IS NOT NULL "
                        "AND to_regclass('generation_recipients') IS NOT NULL").scalar()
                    if not ready:
                        init_generation_tables(db)
        except Exception as exc:
            app.config['GENERATION_UNAVAILABLE'] = True
            app.logger.error('Background queue initialization failed (%s)', type(exc).__name__)
        try:
            with ENGINE.begin() as db:
                if db.dialect.name == 'postgresql':
                    db.exec_driver_sql("SET LOCAL lock_timeout = '3s'")
                    db.exec_driver_sql("SET LOCAL statement_timeout = '8s'")
                init_team_duty_tables(db)
        except Exception as exc:
            app.config["TEAM_DUTY_UNAVAILABLE"] = True
            app.logger.error("Team duty storage initialization failed (%s)", type(exc).__name__)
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
