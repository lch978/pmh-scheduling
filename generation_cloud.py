"""Start a separate Cloud Run Job. The worker claims its inputs from PostgreSQL."""
import base64
import json
import os
import re
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen


def _metadata(key):
    req = Request('http://metadata.google.internal/computeMetadata/v1/' + key,
                  headers={'Metadata-Flavor': 'Google'})
    with urlopen(req, timeout=4) as response:
        return response.read().decode()


def _google(url, payload=None):
    token = json.loads(_metadata('instance/service-accounts/default/token'))['access_token']
    data = None if payload is None else json.dumps(payload).encode()
    req = Request(url, data=data, headers={'Authorization': 'Bearer ' + token, 'Content-Type': 'application/json'})
    with urlopen(req, timeout=10) as response:
        return json.load(response)


def _tasks_ready():
    return all(os.getenv(key) for key in ('SCHEDULE_TASK_QUEUE', 'SCHEDULE_RUN_JOB', 'SCHEDULE_TASK_ACCOUNT'))


def _on_demand():
    return (os.getenv('K_SERVICE') == 'pmh-scheduling-taiwan' and bool(os.getenv('K_REVISION'))
            and not os.getenv('SCHEDULE_WORKER_MODE') and not os.getenv('SCHEDULE_TASK_QUEUE'))


def queue_enabled():
    return os.getenv('SCHEDULE_WORKER_MODE') == 'poll' or _tasks_ready() or _on_demand()


def enqueue_task(job_id):
    """Have Cloud Tasks start one execution without embedding roster data."""
    queue = os.environ['SCHEDULE_TASK_QUEUE']
    job = os.environ['SCHEDULE_RUN_JOB']
    if (not re.fullmatch(r'projects/[a-z0-9-]+/locations/[a-z0-9-]+/queues/[a-zA-Z0-9_-]+', queue)
            or not re.fullmatch(r'projects/[a-z0-9-]+/locations/[a-z0-9-]+/jobs/[a-z0-9-]+', job)):
        raise ValueError('Invalid worker configuration.')
    # Only the short jobs.run API call uses the HTTP task deadline. The solver
    # runs inside the Job, with a separate timeout including startup and mail.
    task = {
        'name': f'{queue}/tasks/solve-{job_id}',
        'httpRequest': {
            'url': f'https://run.googleapis.com/v2/{job}:run', 'httpMethod': 'POST',
            'headers': {'Content-Type': 'application/json'},
            'body': base64.b64encode(b'{}').decode('ascii'),
            'oauthToken': {'serviceAccountEmail': os.environ['SCHEDULE_TASK_ACCOUNT'],
                           'scope': 'https://www.googleapis.com/auth/cloud-platform'},
        },
    }
    _google(f'https://cloudtasks.googleapis.com/v2/{queue}/tasks', {'task': task})


def _start_on_demand():
    """Before Tasks setup, use the existing service identity if it already has permission.

    Provision only a dedicated worker from this service's immutable image. Do
    not grant permissions, copy web secrets or modify any existing resources.
    """
    project = _metadata('project/project-id')
    parent = f'https://run.googleapis.com/v2/projects/{project}/locations/asia-east1'
    job_id = 'pmh-scheduling-taiwan-generation'
    target = f'{parent}/jobs/{job_id}'
    label = {'component': 'pmh-generation'}
    try:
        existing = _google(target)
    except HTTPError as exc:
        if exc.code != 404:
            raise
    else:
        if existing.get('labels', {}).get('component') != label['component']:
            raise RuntimeError('Worker name already in use')
        _google(target + ':run', {})
        return
    revision = _google(f"{parent}/services/pmh-scheduling-taiwan/revisions/{os.environ['K_REVISION']}")
    web = revision['containers'][0]
    image = web['image']
    if '@sha256:' not in image:
        raise RuntimeError('Use an immutable worker image')
    environment = []
    for var in web.get('env', []):
        if var['name'] == 'DATABASE_URL':
            if 'valueSource' not in var:
                raise RuntimeError('Configure the database through Secret Manager')
            environment.append(var)
    template = {
        'taskCount': 1,
        'template': {
            'containers': [{'image': image, 'command': ['python'], 'args': ['-m', 'generation_worker'],
                            'env': environment, 'resources': {'limits': {'cpu': '2', 'memory': '2Gi'}}}],
            'serviceAccount': revision['serviceAccount'], 'timeout': '2400s', 'maxRetries': 1,
        },
    }
    operation = _google(f'{parent}/jobs?jobId={job_id}', {'labels': label, 'template': template})
    for _ in range(12):
        if operation.get('done'):
            if 'error' in operation:
                raise RuntimeError('Failed to create worker')
            _google(target + ':run', {})
            return
        time.sleep(1)
        operation = _google('https://run.googleapis.com/v2/' + operation['name'])
    raise TimeoutError('Worker creation is still pending')


def dispatch(job_id):
    if _tasks_ready():
        enqueue_task(job_id)
    elif _on_demand():
        _start_on_demand()
    else:
        raise RuntimeError('Configure a worker before dispatch')
