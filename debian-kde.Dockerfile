# Standalone Debian KDE desktop (browser-accessible via Selkies/Webtop)
# Includes OpenAdapt Flow + CVUI/RapidOCR quick-detection desktop control stack.

FROM lscr.io/linuxserver/webtop:debian-kde

ENV DEBIAN_FRONTEND=noninteractive \
    UV_LINK_MODE=copy \
    PATH="/opt/openadapt-venv/bin:/config/.local/bin:${PATH}"

# Desktop control + build deps for OpenAdapt/CVUI
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        curl git wget nano python3 python3-venv \
        xdotool scrot xclip xsel wmctrl \
        gcc pkg-config python3-dev libcairo2-dev libgirepository-2.0-dev \
        gir1.2-atspi-2.0 libatspi2.0-0 \
        chromium \
    && rm -rf /var/lib/apt/lists/*

# Python 3.12 venv (OpenAdapt Flow supports 3.11/3.12) + OpenAdapt + CVUI
RUN curl -LsSf https://astral.sh/uv/install.sh | sh \
    && /config/.local/bin/uv python install 3.12 \
    && /config/.local/bin/uv venv --python 3.12 /opt/openadapt-venv \
    && /config/.local/bin/uv pip install --python /opt/openadapt-venv/bin/python \
        "openadapt-flow[browser,linux]" \
        rapidocr-onnxruntime opencv-python-headless \
        pyautogui python-xlib pillow mouseinfo \
    && /opt/openadapt-venv/bin/python -m playwright install chromium || true


# Custom control API (installed at build time; started by s6 at container boot)
COPY debian/control-api.py /usr/local/bin/control-api.py
COPY debian/s6-services/control-api/ /custom-services.d/control-api/
RUN chmod 0755 /usr/local/bin/control-api.py /custom-services.d/control-api/run

# Selkies web desktop (3000/3001) + control API (8080)
EXPOSE 3000 3001 8080

# Persistent home/config volume (lsio convention)
VOLUME /config
