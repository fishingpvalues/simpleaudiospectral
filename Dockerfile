# syntax=docker/dockerfile:1.7
# simpleaudiospectral - spectral analysis for verifying lossless audio.
#
# Stage 1 builds the UI (React, Vite, Tailwind, Radix). Everything, fonts
# included, is bundled into web/dist; the page loads nothing from a CDN. It
# runs on the BUILD platform: the output is static files, so a multi-arch
# build does not emulate Node under QEMU.
# Stage 2 is the API (src/simpleaudiospectral): numpy does the DSP (installed from uv.lock), ffmpeg
# decodes any format, SoX renders the exportable spectral PNG.
FROM --platform=$BUILDPLATFORM node:22-alpine AS web
WORKDIR /web
COPY web/package.json web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY web/ ./
RUN npm run build

FROM ghcr.io/astral-sh/uv:0.12 AS uv

FROM python:3.14-slim-trixie AS runtime
ARG VERSION=dev
LABEL org.opencontainers.image.title="simpleaudiospectral" \
      org.opencontainers.image.description="Spectral analysis for verifying lossless audio" \
      org.opencontainers.image.source="https://github.com/fishingpvalues/simpleaudiospectral" \
      org.opencontainers.image.licenses="MIT" \
      org.opencontainers.image.version="${VERSION}"

# The upgrade pulls Debian security fixes the base image does not carry yet
# (zlib1g CVE-2026-76844/-85091 in python:3.14-slim-trixie, 2026-11).
# hadolint ignore=DL3005,DL3008
RUN apt-get update \
    && apt-get upgrade -y --no-install-recommends \
    && apt-get install -y --no-install-recommends sox libsox-fmt-mp3 libsox-fmt-base ffmpeg wget \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY --from=uv /uv /usr/local/bin/uv
COPY pyproject.toml uv.lock ./
# System interpreter, no venv: the image IS the environment.
ENV UV_PROJECT_ENVIRONMENT=/usr/local UV_COMPILE_BYTECODE=1 UV_LINK_MODE=copy UV_NO_CACHE=1
# pip is not needed at runtime and carries vendored packages that Trivy flags
# (msgpack, the ensurepip setuptools wheel); drop it with uv itself.
RUN uv sync --frozen --no-dev --no-install-project \
    && python3 -m pip uninstall -y -q pip \
    && rm -rf /usr/local/bin/uv /usr/local/lib/python3*/ensurepip /root/.cache

# Decoded audio is cached here as memory-mapped float32 (about 1.3 GB per hour
# of stereo 48 kHz). Mount a disk volume on it; a named volume inherits this
# ownership on first use.
RUN mkdir -p /pcm && chown 1000:1000 /pcm
VOLUME ["/pcm"]

COPY src/ ./src/
COPY --from=web /web/dist ./web
# The package runs from source: no wheel build, so no build backend in the image.
ENV APP_VERSION=${VERSION} PYTHONPATH=/app/src WEB_DIR=/app/web
# glibc keeps freed memory in per-thread arenas; with numpy worker threads that
# grew the heap until it crowded out the page cache the memory-mapped PCM
# relies on. Two arenas, and free memory goes back to the kernel above 64 MB.
# The chunk buffers (4 MB) stay below the mmap threshold on purpose: mapping and
# faulting them in anew for every chunk cost 12-15% of the analysis.
ENV MALLOC_ARENA_MAX=2 MALLOC_MMAP_THRESHOLD_=33554432 MALLOC_TRIM_THRESHOLD_=67108864

EXPOSE 4748
HEALTHCHECK --interval=60s --timeout=10s --start-period=15s --retries=3 \
    CMD ["wget", "-q", "-T", "8", "-O", "/dev/null", "http://127.0.0.1:4748/api/health"]

USER 1000:1000
CMD ["python3", "-m", "simpleaudiospectral"]
