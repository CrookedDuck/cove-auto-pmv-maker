FROM debian:trixie-slim
WORKDIR /app
RUN --mount=type=bind,source=requirements.txt,target=/tmp/requirements.txt,ro \
    --mount=type=secret,id=pip_ca,target=/run/secrets/pip_ca \
    apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libsvtav1 \
    && python3 -m venv /opt/pmv-venv \
    && if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi \
    && /opt/pmv-venv/bin/pip install --no-cache-dir -r /tmp/requirements.txt \
    && mkdir /state \
    && chown 1000:1000 /state \
    && /opt/pmv-venv/bin/python -c "import cv2, numpy, scenedetect, yt_dlp"
ENV PATH="/opt/pmv-venv/bin:$PATH" \
    PMV_RENDERER=ffmpeg \
    COVE_PMV_HOST=0.0.0.0 \
    PMV_STATE_DIR=/state
COPY . /app/
USER 1000:1000
VOLUME ["/state"]
EXPOSE 8765
CMD ["python", "server.py"]
