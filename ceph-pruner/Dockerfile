# ceph-pruner: frees space on a Ceph pool (Media-ec31) when it nears nearfull,
# by removing orphaned torrents through Flood and then the oldest/least-watched
# items from Maintainerr collections titled "Prune: ...". Stdlib-only Python.
# See README.md for the rules, settings and secrets.
FROM python:3.13-alpine

COPY pruner.py /app/pruner.py

ENV PYTHONUNBUFFERED=1 \
    STATE_FILE=/state/state.json

USER 1000:1000
ENTRYPOINT ["python3", "-I", "/app/pruner.py"]
