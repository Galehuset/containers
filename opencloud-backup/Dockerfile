# opencloud-backup: encrypted offsite backup of OpenCloud (decomposeds3) to
# Backblaze B2 with integrity checks and Pushgateway metrics. See README.md.
FROM alpine:3.25

# Image version (also tagged :VERSION by CI); bump when backup.py changes.
ARG VERSION=1.0.0

RUN apk add --no-cache python3 py3-msgpack rclone kubectl zstd tar ca-certificates tzdata

COPY backup.py /app/backup.py

ENV PYTHONUNBUFFERED=1 \
    HOME=/tmp \
    RCLONE_CONFIG=/dev/null
USER 1000:1000
ENTRYPOINT ["python3", "-I", "/app/backup.py"]
