# Standalone Debian KDE desktop (browser-accessible via Selkies/Webtop)
# Includes RapidOCR/Cactus Mirage quick-detection desktop control stack.

FROM lscr.io/linuxserver/webtop:debian-kde

ENV DEBIAN_FRONTEND=noninteractive \
    UV_LINK_MODE=copy \
    HF_HOME=/config/.cache/huggingface \
    XDG_CACHE_HOME=/config/.cache \
    PATH="/opt/kde-venv/bin:/config/.local/bin:${PATH}"

# Desktop control + vision stack build/runtime deps
# xdotool/XTEST for deterministic input, at-spi2 for accessibility tree grounding, OpenCV deps via libgl1
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl git wget nano python3 python3-venv python3-gi \
        xdotool scrot xclip xsel wmctrl \
        at-spi2-core gir1.2-atspi-2.0 libatk-bridge2.0-0 \
        libgl1 libglib2.0-0 \
    && rm -rf /var/lib/apt/lists/*

# Python venv for deterministic vision/control helpers
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
    && /config/.local/bin/uv python install 3.12 \
    && /config/.local/bin/uv venv --python 3.12 /opt/kde-venv \
    && /config/.local/bin/uv pip install --python /opt/kde-venv/bin/python \
        rapidocr-onnxruntime opencv-python-headless \
        pillow numpy cactus-compute

# Optional: bake Mirage weights/engine during image build to avoid first-run download.
# Uncomment when building with network/cache available:
# RUN HF_HOME=/config/.cache/huggingface XDG_CACHE_HOME=/config/.cache \
#     /opt/kde-venv/bin/python -c "import cactus; cactus.Mirage()" || true

# Custom control API (installed at build time; started by s6 at container boot)
COPY debian/control-api.py /usr/local/bin/control-api.py
COPY debian/s6-services/control-api/ /custom-services.d/control-api/
RUN chmod 0755 /usr/local/bin/control-api.py /custom-services.d/control-api/run

# Selkies web desktop (3000/3001) + control API (8080)
EXPOSE 3000 3001 8080

# Persistent home/config volume (lsio convention)
VOLUME /config
