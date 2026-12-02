FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    HF_HOME=/models HF_HUB_OFFLINE=0 OMP_NUM_THREADS=4 LOG_FORMAT=json
WORKDIR /app

# torch CPU wheel (~200 MB instead of ~2 GB with CUDA)
RUN pip install torch --index-url https://download.pytorch.org/whl/cpu
COPY requirements.txt requirements-api.txt ./
# praat-parselmouth ships no aarch64 wheel: on arm64 compile it and drop the toolchain in the same layer.
# The pip cache mount keeps the compiled wheel across builds, so a requirements.txt change doesn't rebuild it.
ARG TARGETARCH
RUN --mount=type=cache,target=/root/.cache/pip \
    if [ "$TARGETARCH" = "arm64" ]; then \
      apt-get update && apt-get install -y --no-install-recommends build-essential cmake ninja-build; fi \
 && env -u PIP_NO_CACHE_DIR pip install -r requirements.txt \
 && if [ "$TARGETARCH" = "arm64" ]; then \
      apt-get purge -y --auto-remove build-essential cmake ninja-build && rm -rf /var/lib/apt/lists/*; fi

COPY core ./core
COPY config ./config
COPY scripts ./scripts
# Build with --build-arg WITH_WHISPER=1 to also bake the optional Whisper engine (+~0.8 GB)
ARG WITH_WHISPER=0
RUN python scripts/download_models.py $( [ "$WITH_WHISPER" = "1" ] && echo --whisper )
ENV HF_HUB_OFFLINE=1

COPY app ./app
COPY migrations ./migrations

# Run without root. /models stays root-owned and read-only (offline at runtime; a chown would duplicate ~2 GB);
# temp audio goes to /tmp and the home dir is there for libraries that cache under ~
RUN useradd --system --create-home --uid 10001 app
USER app

EXPOSE 8000
# bash /dev/tcp instead of python -c: avoids starting an interpreter every 30 s
HEALTHCHECK --interval=30s --timeout=5s --start-period=60s CMD bash -c 'exec 3<>/dev/tcp/127.0.0.1/${PORT:-8000} && printf "GET /actuator/health HTTP/1.0\r\nHost: localhost\r\n\r\n" >&3 && head -1 <&3 | grep -q " 200"'
# A single process: the worker thread and the models (~2 GB) live in it. Do not add --workers.
CMD ["sh", "-c", "uvicorn app.main:app --host 0.0.0.0 --port ${PORT:-8000} --proxy-headers --forwarded-allow-ips='*'"]
