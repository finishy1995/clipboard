# Off-site backup worker. Build from the repo root after scripts/fetch_backup_tools.sh:
#   docker build -f backup/Dockerfile .
FROM python:3.13-slim

ARG TARGETARCH

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    RESTIC_CACHE_DIR=/cache \
    TMPDIR=/tmp

COPY requirements.txt /tmp/requirements.txt
# The official mongodump links against Kerberos even when GSSAPI is unused.
RUN apt-get update \
    && DEBIAN_FRONTEND=noninteractive apt-get install -y --no-install-recommends libgssapi-krb5-2 ca-certificates \
    && rm -rf /var/lib/apt/lists/* \
    && pip install --no-cache-dir $(grep -E '^(pymongo|tzdata|alibabacloud-oss-v2)==' /tmp/requirements.txt) \
    && rm /tmp/requirements.txt \
    && mkdir -p /work /cache

COPY backup/bin/${TARGETARCH}/ /usr/local/bin/
RUN restic version && mongodump --version && mongorestore --version

WORKDIR /app
COPY app/__init__.py app/core.py app/db.py app/filestore.py app/oss.py /app/app/
COPY scripts/offsite_backup.py /app/scripts/

# Runs as root with every capability dropped except DAC_READ_SEARCH (see compose.yaml),
# so it can read the app's files whatever their owner, while /data stays mounted read-only.
CMD ["python", "scripts/offsite_backup.py", "run"]
