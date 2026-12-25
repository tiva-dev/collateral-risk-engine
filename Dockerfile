# CRI service image: the API (CRI_SERVICE_ROLE=api), the private worker
# (CRI_SERVICE_ROLE=worker) and the operational Cloud Run Jobs share it.
FROM python:3.11-slim AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 PIP_DISABLE_PIP_VERSION_CHECK=1
WORKDIR /service
# requirements.lock is requirements.txt resolved, every file by its hash: the image that holds the keys takes
# nothing newer than what was tested. Refresh: uv pip compile requirements.txt --python-version 3.11 --generate-hashes -o requirements.lock
COPY requirements.lock ./
RUN pip install --require-hashes -r requirements.lock
COPY app ./app
COPY shadow_engines ./shadow_engines
COPY research/__init__.py ./research/__init__.py
COPY research/methodology_lab ./research/methodology_lab
ARG GIT_SHA=unknown
ENV CRI_GIT_SHA=${GIT_SHA} \
    HISTORICAL_DATA_CACHE_DIR=/tmp/cri-cache \
    CRI_FALLBACK_AUDIT_PATH=/tmp/cri-audit/audit_log.jsonl
RUN useradd --system --uid 10001 --no-create-home cri \
 && mkdir -p /tmp/cri-cache /tmp/cri-audit /service/data/audit \
 && chown -R cri /tmp/cri-cache /tmp/cri-audit /service/data
USER 10001
EXPOSE 8080
CMD ["sh", "-c", "exec uvicorn app.platform.app:create_app --factory --host 0.0.0.0 --port ${PORT:-8080} --proxy-headers --forwarded-allow-ips='*' --no-server-header"]

# Research and backtesting image for Cloud Run Jobs.
FROM base AS research
USER root
COPY research ./research
USER 10001
CMD ["python", "-m", "research.methodology_lab.run_experiments"]
