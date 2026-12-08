FROM debian:trixie-slim
RUN apt-get update && apt-get install -y --no-install-recommends \
        ca-certificates ffmpeg python3 python3-venv \
    && rm -rf /var/lib/apt/lists/* \
    && ffmpeg -hide_banner -encoders 2>/dev/null | grep -q libsvtav1 \
    && python3 -m venv /opt/pmv-venv
ENV PATH="/opt/pmv-venv/bin:$PATH" \
    PMV_RENDERER=ffmpeg \
    COVE_PMV_HOST=0.0.0.0 \
    PMV_STATE_DIR=/state
WORKDIR /app
COPY requirements.txt .
RUN --mount=type=secret,id=pip_ca,target=/run/secrets/pip_ca \
    if [ -f /run/secrets/pip_ca ]; then export PIP_CERT=/run/secrets/pip_ca; fi \
    && pip install --no-cache-dir -r requirements.txt \
    && mkdir /state \
    && chown 1000:1000 /state
COPY *.py *.onnx *_LICENSE.txt ./
COPY renderers/ ./renderers/
USER 1000:1000
VOLUME ["/state"]
EXPOSE 8765
CMD ["python", "server.py"]
