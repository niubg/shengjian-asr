ARG RUNTIME=cpu
FROM python:3.12-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 PYTHONUNBUFFERED=1 PIP_NO_CACHE_DIR=1 \
    HOME=/tmp HF_HOME=/tmp/huggingface NUMBA_CACHE_DIR=/tmp/numba \
    ASR_HOST=0.0.0.0 ASR_PORT=8000 ASR_DATA_DIR=/app/data ASR_OFFLINE=1
WORKDIR /app
COPY requirements*.txt ./
RUN --mount=type=secret,id=proxy_ca \
    set -eu; \
    if [ -s /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi; \
    pip install --no-compile -r requirements.txt imageio-ffmpeg==0.6.0; \
    ln -s "$(python -c 'import imageio_ffmpeg; print(imageio_ffmpeg.get_ffmpeg_exe())')" /usr/local/bin/ffmpeg; \
    ffmpeg -version >/dev/null; \
    groupadd -g 1000 asr; useradd -u 1000 -g asr -M -d /tmp asr; \
    install -d -m 0700 -o asr -g asr /app/data /app/models

FROM base AS remote-deps
ENV ASR_BACKEND=remote ASR_OFFLINE=0

FROM base AS cpu-deps
RUN --mount=type=secret,id=proxy_ca \
    set -eu; \
    if [ -s /run/secrets/proxy_ca ]; then export PIP_CERT=/run/secrets/proxy_ca; fi; \
    pip install --no-compile --extra-index-url https://download.pytorch.org/whl/cpu \
      torch==2.8.0+cpu torchaudio==2.8.0+cpu torchvision==0.23.0+cpu \
      -r requirements-model.txt -r requirements-onnx.txt; \
    pip check; python -c 'import qwen_asr, sherpa_onnx, torch'

FROM ${RUNTIME}-deps AS service
COPY --chmod=755 asr_system/ ./asr_system/
COPY --chmod=755 scripts/ ./scripts/
COPY --chmod=644 LICENSE THIRD_PARTY.md ./
USER 1000:1000
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=10s --start-period=30s --retries=3 CMD ["python", "scripts/healthcheck.py"]
CMD ["./scripts/start.sh"]
