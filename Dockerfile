# Reuse the runtime and deployed configuration from pmh-scheduling-taiwan-00051-4ck.
FROM asia-east1-docker.pkg.dev/adept-fx-439413-b8/cloud-run-source-deploy/pmh-scheduling/pmh-scheduling-taiwan@sha256:84870ff21a294d8c6ed1ede584ff65d46c32ca15b2dd067ef7d86320cf262c5a

WORKDIR /srv/pmh
COPY requirements-import.txt .
RUN python -m pip install --no-cache-dir -r requirements-import.txt
COPY . .

# Report which settings the previous image supplied, without logging their values.
RUN python -c 'from dotenv import dotenv_values; settings = dotenv_values("/app/.env"); keys = ("DATABASE_URL", "SECRET_KEY", "BASIC_AUTH_USERNAME", "BASIC_AUTH_PASSWORD"); print("Packaged startup settings in the previous image:", ", ".join(key for key in keys if settings.get(key)) or "none")'

# Keep a strong session key consistent across instances of this image.
RUN umask 077 && python -c 'from pathlib import Path; from secrets import token_urlsafe; Path("/srv/pmh/.session-key").write_text(token_urlsafe(48), encoding="ascii")'

# Check the inherited Python dependencies and startup path using a disposable database.
RUN DATABASE_URL=sqlite:///:memory: K_SERVICE=build-check SECRET_KEY=build-check-secret \
    BASIC_AUTH_USERNAME=build-check BASIC_AUTH_PASSWORD=build-check \
    python -c 'import os; from app import create_app; from cloud_run import create_app as create_release; create_app(initialize_db=True); os.environ["SECRET_KEY"] = ""; create_release()'

# A threaded worker can keep a generation response open past the sync worker
# timeout and still serve the public schedule and other requests.
CMD ["gunicorn", "--preload", "--threads", "4", "-b", "0.0.0.0:8080", "cloud_run:create_app()"]
