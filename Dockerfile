# The offline verifier uses this same pinned Debian compiler image.
FROM node:22@sha256:e13726ca604184d7a91fcacab1fc09eefd642dc28e79ac34e85540dd93b78cfb AS schema-preflight
COPY deploy/schema-preflight.c deploy/build-schema-preflight.sh /build/
RUN sh /build/build-schema-preflight.sh /usr/local/bin/photohost-schema-preflight \
    && /usr/local/bin/photohost-schema-preflight --self-test

FROM node:26-bookworm-slim@sha256:0042e17d232a87a2cd485be1da7900fca4d10a4ad11b29e9285da1d2e54798c9 AS frontend
WORKDIR /build
COPY api/frontend/package*.json api/frontend/.npmrc ./
RUN npm ci --ignore-scripts --no-audit
COPY api/frontend/ ./
RUN npm run build

# Base images are digest-pinned; bump tag and digest together after review.
FROM python:3.15-slim-bookworm@sha256:498829c717b1e59fc42f0e7865eafe4e04ca0f70a3769d4ae70ba218df54507c AS runtime
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 \
    HOME=/tmp XDG_CACHE_HOME=/tmp/cache MPLCONFIGDIR=/tmp/matplotlib \
    PHOTOHOST_ROOT=/srv/photohost \
    HF_HOME=/srv/photohost/models/huggingface \
    TORCH_HOME=/srv/photohost/models/torch \
    HF_HUB_OFFLINE=1 TRANSFORMERS_OFFLINE=1 \
    HF_HUB_DISABLE_TELEMETRY=1 NO_ALBUMENTATIONS_UPDATE=1 DO_NOT_TRACK=1 \
    VIPS_BLOCK_UNTRUSTED=1 \
    OMP_NUM_THREADS=2 OPENBLAS_NUM_THREADS=2
RUN apt-get update && apt-get install -y --no-install-recommends \
    libvips42 libheif1 libgomp1 libglib2.0-0 libgl1 \
    util-linux ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /srv/photohost/app
# Every wheel/sdist (including build backends) is hash-verified; nothing is
# resolved or fetched outside the locks.
COPY requirements.lock requirements-build.lock ./
RUN pip install --no-cache-dir --require-hashes --no-deps -r requirements-build.lock \
    && pip install --no-cache-dir --require-hashes --no-deps --no-build-isolation -r requirements.lock

FROM runtime AS ml-runtime
COPY requirements-ml.lock ./
RUN apt-get update && apt-get install -y --no-install-recommends \
    build-essential python3-dev \
    && pip install --no-cache-dir --require-hashes --no-deps --no-build-isolation -r requirements-ml.lock \
    && apt-get purge -y build-essential python3-dev && apt-get autoremove -y \
    && rm -rf /var/lib/apt/lists/*

# API/frontend-only releases must not restart the singleton OneDrive writer.
FROM runtime AS sync-service
COPY contracts/ contracts/
COPY sync/ sync/
COPY deploy/container-entrypoint.sh /usr/local/bin/photohost-entrypoint
RUN chmod +x /usr/local/bin/photohost-entrypoint
ENTRYPOINT ["photohost-entrypoint"]

FROM runtime AS base
COPY --from=schema-preflight /usr/local/bin/photohost-schema-preflight /usr/local/bin/photohost-schema-preflight
COPY pyproject.toml ./
COPY contracts/ contracts/
COPY sync/ sync/
COPY worker/ worker/
COPY api/ api/
COPY deploy/health_watch.py deploy/health_watch.py
COPY --from=frontend /build/dist/ api/frontend/dist/
RUN pip install --no-cache-dir --no-deps --no-build-isolation .
COPY deploy/container-entrypoint.sh /usr/local/bin/photohost-entrypoint
RUN chmod +x /usr/local/bin/photohost-entrypoint
ENTRYPOINT ["photohost-entrypoint"]

FROM ml-runtime AS ml
COPY --from=base /srv/photohost/app/ /srv/photohost/app/
COPY --from=base /usr/local/bin/photohost-entrypoint /usr/local/bin/photohost-entrypoint
RUN pip install --no-cache-dir --no-deps --no-build-isolation .
ENTRYPOINT ["photohost-entrypoint"]