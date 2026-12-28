"""Persistent scheduling queue, independent of the browser and web process."""
import datetime as dt
import json
import os
import re
import time
import uuid

from flask import flash, jsonify, redirect, request, url_for
from sqlalchemy import text

from generation_cloud import dispatch, queue_enabled
import generation_mail as mail
import helper as h
from scheduling_workspace import generation_request, MissingHistory, solver_inputs


TIME_OPTIONS = (10, 30, 60, 120, 300, 600, 900, 1800)


def mail_enabled():
    # In Cloud Run only the worker needs the SMTP secret.
    return mail.configured() or os.getenv('SCHEDULE_MAIL_ENABLED') == '1'


def snapshot(ctx, fixed):
    args = solver_inputs(ctx, fixed)
    # The solver derives preceding-day requests again. Include the first day of
    # the following month and avoid storing unrelated months of leave.
    start = args['days'][0]
    end = (dt.date.fromisoformat(args['days'][-1]) + dt.timedelta(days=1)).isoformat()
    args['availability_override'] = {
        sid: [item for item in rows if start <= str(item['date']) <= end and not item.get('automatic')]
        for sid, rows in args['availability_override'].items()
    }
    return json.dumps(args, default=str)


def submit(data):
    ctx, fixed = generation_request(data)
    seconds = int(data.get('time_limit_seconds', 60))
    if seconds not in TIME_OPTIONS:
        raise ValueError('Choose a time allowance between 10 seconds and 30 minutes.')
    job_id = uuid.uuid4().hex
    db = h.get_db()
    db.execute(text("""
        INSERT INTO generation_jobs (id, year, month, seconds, status, submitted, inputs)
        VALUES (:id, :year, :month, :seconds, 'queued', :submitted, :inputs)
    """), dict(id=job_id, year=ctx['year'], month=ctx['month'], seconds=seconds,
               submitted=int(time.time()), inputs=snapshot(ctx, fixed)))
    db.commit()
    if os.getenv('SCHEDULE_WORKER_MODE') != 'poll':
        try:
            dispatch(job_id)
        except Exception:
            # A timeout can follow successful dispatch. A claimed run owns its result.
            with db.begin():
                changed = db.execute(text("""
                    UPDATE generation_jobs SET status='failed', finished=:now, inputs=NULL,
                        error='Could not start the background worker. Check the Google Cloud worker configuration.',
                        notification='pending'
                    WHERE id=:id AND status='queued'
                """), {'id': job_id, 'now': int(time.time())}).rowcount
            if changed:
                if mail.configured():
                    mail.notify(job_id)
                return jsonify(error='Could not start the background worker. Check the Google Cloud worker configuration.'), 503
    return jsonify(job_id=job_id, status='queued'), 202


def register_generation(app, admin_required):
    @app.before_request
    def check_generation_schema():
        if app.config.get('GENERATION_UNAVAILABLE') and request.endpoint in (
                'change_recipient', 'start_background_generation', 'generation_history',
                'cancel_background_generation'):
            return jsonify(error='Background storage is unavailable. Check the worker setup.'), 503

    @app.post('/scheduling/recipients')
    @admin_required
    def change_recipient():
        try:
            address = mail.email_address(request.form.get('email', ''))
        except ValueError as error:
            flash(str(error), 'error')
        else:
            db = h.get_db()
            with db.begin():
                if request.form.get('action') == 'remove':
                    db.execute(text("DELETE FROM generation_recipients WHERE email=:email"), {'email': address})
                    flash('Email address removed.', 'success')
                else:
                    added = db.execute(text(
                        "INSERT INTO generation_recipients(email) VALUES (:email) ON CONFLICT DO NOTHING"
                    ), {'email': address}).rowcount
                    flash('Email address added.' if added else 'This address is already on the list.',
                          'success' if added else 'warning')
        return redirect(url_for('config_max_calls', _anchor='notifications'))

    @app.post('/api/scheduling/jobs')
    @admin_required
    def start_background_generation():
        if not queue_enabled():
            return jsonify(error='Background worker setup is incomplete. You can still generate on this page.'), 503
        try:
            return submit(request.get_json(silent=True) or {})
        except MissingHistory as error:
            return jsonify(error=str(error), prior=error.prior), 409
        except (ValueError, TypeError) as error:
            return jsonify(error=str(error)), 400

    @app.get('/api/scheduling/jobs')
    @admin_required
    def generation_history():
        db = h.get_db()
        before = request.args.get('before')
        page_filter = ''
        params = {}
        if before:
            if not re.fullmatch(r'[0-9]{1,12}-[0-9a-f]{32}', before):
                return jsonify(error='Invalid history page.'), 400
            submitted, job_id = before.split('-')
            page_filter = 'WHERE (j.submitted,j.id) < (:submitted,:id)'
            params = {'submitted': int(submitted), 'id': job_id}
        rows = db.execute(text(f"""
            SELECT j.id,j.year,j.month,j.seconds,j.status,j.submitted,j.started,j.finished,j.heartbeat,
                   j.stage,j.error,j.result,j.notification,v.version,v.id AS version_id,v.published
            FROM generation_jobs j LEFT JOIN saved_schedule_versions v ON j.version_id=v.id
            {page_filter} ORDER BY j.submitted DESC,j.id DESC LIMIT 21
        """), params).mappings().all()
        jobs = [dict(row, result=json.loads(row['result']) if row['result'] else None) for row in rows[:20]]
        now = int(time.time())
        for job in jobs:
            heartbeat = job.pop('heartbeat')
            if ((job['status'] == 'running' and heartbeat and now - heartbeat > 90)
                    or (job['status'] == 'queued' and now - job['submitted'] > 300)):
                job['stage'] = 'Waiting for a worker. Check the Cloud Run job if this persists.'
        more = f"{jobs[-1]['submitted']}-{jobs[-1]['id']}" if len(rows) > 20 else None
        response = jsonify(jobs=jobs, more=more, enabled=queue_enabled(), mail_ready=mail_enabled(),
                           recipients=len(mail.recipients(db)))
        response.headers['Cache-Control'] = 'no-store'
        return response

    @app.post('/api/scheduling/jobs/<job_id>/cancel')
    @admin_required
    def cancel_background_generation(job_id):
        db = h.get_db()
        with db.begin():
            changed = db.execute(text("""
                UPDATE generation_jobs SET status='cancelled', finished=:now, inputs=NULL, stage=NULL
                WHERE id=:id AND status IN ('queued','running')
            """), {'id': job_id, 'now': int(time.time())}).rowcount
            if not changed:
                return jsonify(error='This generation is no longer active. Refresh history to see its result.'), 409
        return jsonify(status='cancelled')
