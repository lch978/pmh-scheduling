"""Private scheduling notifications. Never include names, rosters or raw solver errors."""
import calendar
from contextlib import contextmanager
from email.message import EmailMessage
import json
import os
import re
import smtplib
import ssl
from urllib.parse import urlsplit

from sqlalchemy import text

import helper as h


def email_address(value):
    """Allow a single mailbox, without display names, lists or header characters."""
    value = value.strip(' ').lower()
    local, _, host = value.partition('@')
    if (len(value) > 254 or len(local) > 64 or '.' not in host
            or not re.fullmatch(r"[a-z0-9!#$%&'*+/=?^_`{|}~-]+(?:\.[a-z0-9!#$%&'*+/=?^_`{|}~-]+)*", local)
            or not all(re.fullmatch('[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?', part)
                       for part in host.split('.'))):
        raise ValueError('Enter one valid email address.')
    return value


def recipients(db):
    return db.execute(text("SELECT email FROM generation_recipients ORDER BY email")).scalars().all()


def configured():
    return bool(os.getenv('SCHEDULE_SMTP_USERNAME') and os.getenv('SCHEDULE_SMTP_PASSWORD'))


def build_message(job, recipient):
    origin = os.getenv('SCHEDULE_PUBLIC_URL', 'https://call-list.com').rstrip('/')
    url = urlsplit(origin)
    if (url.scheme != 'https' or not url.hostname or url.username or url.password
            or url.path or url.query or url.fragment):
        raise ValueError('Set an HTTPS public origin for scheduling emails.')
    period = f"{calendar.month_name[job['month']]} {job['year']}"
    workspace = f"{origin}/schedule_workspace?year={job['year']}&month={job['month']}"
    message = EmailMessage()
    message['To'] = email_address(recipient)
    message['From'] = email_address(os.getenv('SCHEDULE_MAIL_FROM') or os.environ['SCHEDULE_SMTP_USERNAME'])
    if job['status'] == 'completed':
        summary = json.loads(job['result'])
        elapsed = job['finished'] - job['started']
        message['Subject'] = f"{period} call schedule draft ready"
        lines = [f"A new draft is ready for {period}. The published call list is unchanged.",
                 f"Required coverage  {summary['filled']} of {summary['required']}",
                 f"Unfilled duties  {summary['required'] - summary['filled']}",
                 f"Mandatory warnings  {summary['hard']}",
                 f"Fairness target  {summary['fairness']}",
                 f"Generation time  {elapsed // 60} min {elapsed % 60} sec",
                 '', 'Sign in as an administrator to review this version or download Excel.',
                 f"{workspace}&version_id={job['version_id']}",
                 f"{origin}/schedule_versions/{job['version_id']}/excel"]
    else:
        message['Subject'] = f"{period} call schedule generation failed"
        lines = [f"Generation for {period} failed. No draft was saved.", job['error'],
                 '', 'Sign in to review generation history and try again.', workspace + '&history=1']
    message.set_content('\n'.join(lines))
    return message


@contextmanager
def smtp_client():
    host = os.getenv('SCHEDULE_SMTP_HOST', 'smtp.gmail.com')
    port = int(os.getenv('SCHEDULE_SMTP_PORT', '465'))
    context = ssl.create_default_context()
    connection = smtplib.SMTP_SSL if port == 465 else smtplib.SMTP
    options = {'context': context} if port == 465 else {}
    with connection(host, port, timeout=15, **options) as smtp:
        if port != 465:
            smtp.starttls(context=context)
        smtp.login(os.environ['SCHEDULE_SMTP_USERNAME'], os.environ['SCHEDULE_SMTP_PASSWORD'])
        yield smtp


def deliver(job, addresses):
    if not addresses:
        return 'no_recipients'
    if not configured():
        return 'not_configured'
    sent = 0
    # Separate envelopes and To headers keep recipients private.
    with smtp_client() as smtp:
        for address in addresses:
            try:
                smtp.send_message(build_message(job, address))
                sent += 1
            except smtplib.SMTPRecipientsRefused:
                continue
    if sent == len(addresses):
        return 'sent'
    return 'partial' if sent else 'failed'


def notify(job_id):
    """Only one worker can claim a notification, after the draft transaction commits."""
    with h.ENGINE.begin() as db:
        job = db.execute(text("""
            UPDATE generation_jobs SET notification='sending'
            WHERE id=:id AND notification='pending' AND status IN ('completed','failed')
            RETURNING year,month,status,started,finished,result,error,version_id
        """), {'id': job_id}).mappings().first()
        if not job:
            return
        addresses = recipients(db)
    try:
        outcome = deliver(job, addresses)
    except Exception:
        # SMTP errors can include addresses and credentials. Never persist them.
        outcome = 'failed'
    with h.ENGINE.begin() as db:
        db.execute(text("UPDATE generation_jobs SET notification=:result WHERE id=:id"),
                   {'result': outcome, 'id': job_id})
