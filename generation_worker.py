"""Consume the durable queue in Cloud Run Jobs or a supervised polling process."""
import argparse
import json
import logging
import os
import threading
import time
import uuid

from dotenv import load_dotenv
from sqlalchemy import text

if os.environ.get('CLOUD_RUN_JOB'):
    load_dotenv('/app/.env', override=False)

import generation_mail as mail
import helper as h
from scheduling_workspace import _names, _schedule_ids, insert_version

LOG = logging.getLogger(__name__)
POLL_SECONDS = 2
STALE_SECONDS = 90


def claim():
    """Claim at most one run, fencing out a worker whose lease has expired."""
    now = int(time.time())
    with h.ENGINE.begin() as db:
        lock = ' FOR UPDATE SKIP LOCKED' if db.dialect.name == 'postgresql' else ''
        job = db.execute(text(f"""
            UPDATE generation_jobs
            SET status='running', started=:now, heartbeat=:now, owner=:owner, stage='Preparing schedule'
            WHERE id=(
                SELECT id FROM generation_jobs
                WHERE status='queued' OR (status='running' AND heartbeat < :stale)
                ORDER BY submitted,id LIMIT 1{lock}
            )
            RETURNING id,owner,year,month,started,seconds,inputs
        """), dict(now=now, stale=now-STALE_SECONDS, owner=uuid.uuid4().hex)).mappings().first()
        return dict(job) if job else None


def heartbeat(job, stage):
    with h.ENGINE.begin() as db:
        return db.execute(text("""
            UPDATE generation_jobs SET heartbeat=:now, stage=:stage
            WHERE id=:id AND owner=:owner AND status='running'
        """), dict(now=int(time.time()), stage=stage, id=job['id'], owner=job['owner'])).rowcount == 1


def finish(job, *, schedule=None, summary=None, error=None):
    """Cancellation and draft creation serialize on the same row, even across instances."""
    db = h.get_db()
    with db.begin():
        now = int(time.time())
        changed = db.execute(text("""
            UPDATE generation_jobs SET status=:status, finished=:now, stage=NULL, inputs=NULL,
                result=:result, error=:error, notification='pending'
            WHERE id=:id AND owner=:owner AND status='running'
        """), dict(status='failed' if error else 'completed', now=now, id=job['id'], owner=job['owner'],
                   error=error, result=json.dumps(summary) if summary else None)).rowcount
        if not changed:
            return
        if not error:
            _, version_id, _ = insert_version(db, job['year'], job['month'], schedule, '', background=True)
            db.execute(text("UPDATE generation_jobs SET version_id=:version_id WHERE id=:id"),
                       dict(version_id=version_id, id=job['id']))


def solve(job, cancel, progress):
    from scheduler import solve_schedule_or_tools
    args = json.loads(job['inputs'])
    args['availability_override'] = {int(k): v for k, v in args['availability_override'].items()}
    args['team_day_prefs_override'] = {
        team: {int(k): v for k, v in prefs.items()} for team, prefs in args['team_day_prefs_override'].items()
    }
    solution, _ = solve_schedule_or_tools(
        **args, time_limit_seconds=job['seconds'], num_search_workers=2,
        cancel_event=cancel, progress_callback=progress)
    if cancel.is_set():
        return
    if not solution or 'errors' in solution:
        finish(job, error='No schedule was found. Review the locks and try a longer time allowance.')
        return
    report = solution['__report__']
    if report.get('cancelled') or not all(day in solution for day in args['days']):
        raise ValueError('Incomplete result')
    clean = _schedule_ids(solution, args['surgeons'], job['year'], job['month'])
    for day, row in args['preassignments'].items():
        for level, value in row.items():
            if value is not None and clean[day][level] != (None if value == -1 else value):
                raise ValueError('Unexpected change to a locked duty')
    summary = {
        'filled': report['coverage']['filled'], 'required': report['coverage']['required'],
        'hard': report['summary']['hard_violations'],
        'fairness': {'met': 'Met', 'proven_impossible_at_this_priority': 'Unmet'}.get(
            report.get('fairness_target_status'), 'Unconfirmed'),
    }
    finish(job, schedule=_names(clean, args['surgeons']), summary=summary)


def process(job):
    cancel, done = threading.Event(), threading.Event()
    stage = 'Preparing schedule'

    def progress(update):
        nonlocal stage
        if update.get('stage'):
            stage = str(update['stage']).replace('_', ' ').capitalize()

    def monitor():
        while not done.wait(POLL_SECONDS):
            try:
                if not heartbeat(job, stage):
                    cancel.set()
                    break
            except Exception:
                # Commit still requires the lease even if a heartbeat is lost.
                LOG.warning('Could not refresh generation lease')

    watcher = threading.Thread(target=monitor, daemon=True)
    watcher.start()
    try:
        solve(job, cancel, progress)
    except Exception as exc:
        LOG.error('Background generation failed (%s)', type(exc).__name__)
        finish(job, error='The scheduler could not complete this run. Check the inputs and try again.')
    finally:
        done.set()
        watcher.join(timeout=3)
    mail.notify(job['id'])


def run_one(app):
    with app.app_context():
        # Pick up unsent notifications if a worker stopped immediately after committing.
        with h.ENGINE.connect() as db:
            pending = db.execute(text(
                "SELECT id FROM generation_jobs WHERE notification='pending' ORDER BY finished LIMIT 10"
            )).scalars().all()
        for job_id in pending:
            mail.notify(job_id)
        job = claim()
        if job:
            process(job)
        return bool(job)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--watch', action='store_true', help='Run continuously outside Cloud Run Jobs')
    parser.add_argument('--migrate', action='store_true', help='Install generation tables and exit')
    parser.add_argument('--check', action='store_true', help='Check the queue and SMTP login without sending mail')
    options = parser.parse_args()
    if options.check:
        try:
            with h.ENGINE.connect() as db:
                db.execute(text("SELECT id FROM generation_jobs LIMIT 0"))
                db.execute(text("SELECT email FROM generation_recipients LIMIT 0"))
            with mail.smtp_client() as smtp:
                smtp.noop()
        except Exception as exc:
            raise SystemExit(f'Worker connection check failed ({type(exc).__name__})') from None
        print('Queue and email login checks passed. No email was sent.')
        return
    if options.migrate:
        with h.ENGINE.begin() as db:
            h.init_generation_tables(db)
        return
    from flask import Flask
    app = Flask(__name__)
    app.teardown_appcontext(h.close_db)
    if not options.watch:
        if int(os.getenv('CLOUD_RUN_TASK_ATTEMPT', '0')) > 0:
            # Let a killed predecessor's lease expire before claiming its job.
            time.sleep(STALE_SECONDS + 2)
        run_one(app)
        return
    while True:
        if not run_one(app):
            time.sleep(POLL_SECONDS)


if __name__ == '__main__':
    main()
