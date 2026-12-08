FROM ghcr.io/astral-sh/uv:0.13.9-python3.13-trixie-slim
WORKDIR /app
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt,ro \
    --mount=type=secret,id=pip_ca,target=/run/secrets/pip_ca \
    apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg \
    && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libsvtav1 \
    && if [ -f /run/secrets/pip_ca ]; then export SSL_CERT_FILE=/run/secrets/pip_ca; fi \
    && uv pip install --system --python /usr/local/bin/python --no-cache -r /tmp/requirements.txt \
    && mkdir /state \
    && chown 1000:1000 /state \
    && python -c "import cv2, numpy, scenedetect, yt_dlp"
ENV PMV_RENDERER=ffmpeg \
    COVE_PMV_HOST=0.0.0.0 \
    PMV_STATE_DIR=/state
COPY . /app/
USER 1000:1000
VOLUME ["/state"]
EXPOSE 8765
CMD ["python", "server.py"]
