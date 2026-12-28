"""Run in the project owner's Google Cloud Shell. No third-party Python packages needed."""
from getpass import getpass, GetPassWarning
import json
import re
import subprocess
import sys
import time
import warnings

PROJECT = 'adept-fx-439413-b8'
REGION = 'asia-east1'
SERVICE = 'pmh-scheduling-taiwan'
JOB = SERVICE + '-generation'
QUEUE = 'pmh-generation'
LOCATION = f'projects/{PROJECT}/locations/{REGION}'
REGION_FLAG = '--region=' + REGION
LOCATION_FLAG = '--location=' + REGION


def lookup_failure(args, stderr):
    """Give Cloud Shell users a safe next step without echoing command output."""
    command = ' '.join(args[:3])
    if re.search(r'PERMISSION_DENIED|permission .*denied|forbidden|\b403\b', stderr, re.I):
        return ('PERMISSION_DENIED', f'Check that your Google account can run {command} in {PROJECT}.')
    # gcloud also appends "which is the active account ..." to authenticated
    # 404 responses. Only an explicit authentication failure should stop setup.
    if re.search(r'\bUNAUTHENTICATED\b|do not currently have an active account|no active account'
                 r'|invalid_grant|\b401\b|reauthentication (?:is )?(?:required|needed)', stderr, re.I):
        return ('UNAUTHENTICATED', 'Authorize Cloud Shell with the project owner account and retry.')
    # The Run CLI converts its 404 into "Cannot find job [name]." rather
    # than including the NOT_FOUND API status used by other gcloud commands.
    if (re.search(r'NOT_FOUND|not found|could not be found|could not find', stderr, re.I)
            or (args[:3] == ('run', 'jobs', 'describe') and f'Cannot find job [{args[3]}]' in stderr)
            or re.search(r'Cannot find (?:service|revision)\b', stderr, re.I)):
        return ('NOT_FOUND', f'Check the resource in {PROJECT}, region {REGION}.')
    if re.search(r'INVALID_ARGUMENT|unrecognized arguments|invalid choice', stderr, re.I):
        return ('INVALID_ARGUMENT', 'Check that Cloud Shell is using the current Google Cloud CLI.')
    if 'ALREADY_EXISTS' in stderr:
        return ('ALREADY_EXISTS', 'Review the existing resource before retrying.')
    return ('CLI_ERROR', 'Check Cloud Shell authorization and connectivity, then retry.')


def gcloud(*args, stdin=None, optional=False):
    result = subprocess.run(['gcloud', '--quiet', '--project=' + PROJECT, *args],
                            input=stdin, text=True, capture_output=True)
    if result.returncode:
        code, hint = lookup_failure(args, result.stderr)
        if optional and code == 'NOT_FOUND':
            return ''
        # Never print service descriptions, secret values or unfiltered CLI errors.
        raise SystemExit(f"Failed during gcloud {' '.join(args[:3])} ({code}). {hint}")
    return result.stdout.strip()


def ensure_account(name):
    address = f'{name}@{PROJECT}.iam.gserviceaccount.com'
    if not gcloud('iam', 'service-accounts', 'describe', address, '--format=value(email)', optional=True):
        gcloud('iam', 'service-accounts', 'create', name)
        # IAM creation can take a moment to propagate.
        time.sleep(5)
    return address


def ensure_secret(name):
    if not gcloud('secrets', 'describe', name, '--format=value(name)', optional=True):
        gcloud('secrets', 'create', name, '--replication-policy=automatic')


def store_secret(name, value):
    version = gcloud('secrets', 'versions', 'add', name, '--data-file=-', '--format=value(name)', stdin=value)
    return name + ':' + version.rsplit('/', 1)[-1]


def main():
    if not sys.stdin.isatty():
        raise SystemExit('Run this file interactively from Google Cloud Shell.')
    print(f'Configuring Gmail, Cloud Tasks and a 40-minute worker for {SERVICE} in {PROJECT}.')
    service = json.loads(gcloud('run', 'services', 'describe', SERVICE, REGION_FLAG, '--format=json'))
    revision = service['status']['latestReadyRevisionName']
    image = gcloud('run', 'revisions', 'describe', revision, REGION_FLAG, '--format=value(status.imageDigest)')
    if '@sha256:' not in image:
        raise SystemExit('No immutable image for the ready service revision.')
    spec = service['spec']['template']['spec']
    web = spec.get('serviceAccountName') or '896330601032-compute@developer.gserviceaccount.com'
    db = next((e for e in spec['containers'][0].get('env', []) if e['name'] == 'DATABASE_URL'), None)
    existing = gcloud('run', 'jobs', 'describe', JOB, REGION_FLAG, '--format=json', optional=True)
    if existing and json.loads(existing)['metadata'].get('labels', {}).get('component') != 'pmh-generation':
        raise SystemExit('An unrelated job already uses the requested name.')
    print('Found the existing scheduling worker.' if existing else 'First setup will create the scheduling worker.')
    sender = input('Gmail or Workspace sender address: ').strip()
    if not re.fullmatch(r'[a-zA-Z0-9._+-]+@[a-zA-Z0-9.-]+\.[a-zA-Z]{2,}', sender):
        raise SystemExit('Invalid sender address.')
    print('Preparing the queue and scoped worker identities…')
    gcloud('services', 'enable', 'cloudtasks.googleapis.com', 'secretmanager.googleapis.com',
           'run.googleapis.com', 'iam.googleapis.com')
    worker = ensure_account('pmh-generation-worker')
    dispatcher = ensure_account('pmh-generation-dispatch')
    if not gcloud('tasks', 'queues', 'describe', QUEUE, LOCATION_FLAG, '--format=value(name)', optional=True):
        gcloud('tasks', 'queues', 'create', QUEUE, LOCATION_FLAG, '--max-attempts=5', '--min-backoff=10s',
               '--max-dispatches-per-second=1')
    gcloud('tasks', 'queues', 'add-iam-policy-binding', QUEUE, LOCATION_FLAG,
           '--member=serviceAccount:' + web, '--role=roles/cloudtasks.enqueuer')
    gcloud('iam', 'service-accounts', 'add-iam-policy-binding', dispatcher,
           '--member=serviceAccount:' + web, '--role=roles/iam.serviceAccountUser')
    gmail_secret = 'pmh-generation-gmail'
    ensure_secret(gmail_secret)
    secrets = {}
    # With no DATABASE_URL override the same private image supplies the database.
    if db:
        if 'valueFrom' in db:
            ref = db['valueFrom']['secretKeyRef']
            secrets['DATABASE_URL'] = ref['name'] + ':' + ref['key']
        else:
            ensure_secret('pmh-generation-db')
            secrets['DATABASE_URL'] = store_secret('pmh-generation-db', db['value'])
    for binding in [gmail_secret, *secrets.values()]:
        gcloud('secrets', 'add-iam-policy-binding', binding.split(':')[0],
               '--member=serviceAccount:' + worker, '--role=roles/secretmanager.secretAccessor')
    print('Cloud resources prepared. Enter the Google app password only at the hidden prompt below.')
    with warnings.catch_warnings():
        warnings.simplefilter('error', GetPassWarning)
        try:
            password = getpass('16-character Google app password (hidden): ').replace(' ', '')
        except GetPassWarning:
            raise SystemExit('Hidden input is unavailable. Retry in an interactive Cloud Shell terminal.') from None
    if not re.fullmatch(r'[a-zA-Z0-9]{16}', password):
        raise SystemExit('Create a Google app password at https://myaccount.google.com/apppasswords')
    secrets['SCHEDULE_SMTP_PASSWORD'] = store_secret(gmail_secret, password)
    del password
    print('Deploying the worker from the web service’s image…')
    gcloud('run', 'jobs', 'deploy', JOB, REGION_FLAG, '--image=' + image, '--service-account=' + worker,
           '--tasks=1', '--cpu=2', '--memory=2Gi', '--task-timeout=40m', '--max-retries=1',
           '--command=python', '--args=-m,generation_worker', '--labels=component=pmh-generation',
           '--set-secrets=' + ','.join(f'{k}={v}' for k, v in secrets.items()),
           '--set-env-vars=SCHEDULE_SMTP_USERNAME=' + sender + ',SCHEDULE_PUBLIC_URL=https://call-list.com')
    gcloud('run', 'jobs', 'add-iam-policy-binding', JOB, REGION_FLAG,
           '--member=serviceAccount:' + dispatcher, '--role=roles/run.invoker')
    print('Checking the queue and Gmail login without sending any messages…')
    gcloud('run', 'jobs', 'execute', JOB, REGION_FLAG, '--args=-m,generation_worker,--check', '--wait')
    print('Connecting the web service to Cloud Tasks…')
    config = dict(SCHEDULE_TASK_QUEUE=f'{LOCATION}/queues/{QUEUE}', SCHEDULE_TASK_ACCOUNT=dispatcher,
                  SCHEDULE_RUN_JOB=f'{LOCATION}/jobs/{JOB}', SCHEDULE_MAIL_ENABLED='1',
                  SCHEDULE_WORKER_MODE='tasks')
    gcloud('run', 'services', 'update', SERVICE, REGION_FLAG,
           '--update-env-vars=' + ','.join(f'{k}={v}' for k, v in config.items()))
    print('Ready. Add recipients at https://call-list.com/config_max_calls#notifications')


if __name__ == '__main__':
    main()
