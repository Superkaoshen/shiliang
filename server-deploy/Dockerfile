FROM python:3.12-slim-bookworm
ENV PYTHONUNBUFFERED=1 PYTHONDONTWRITEBYTECODE=1 DISPLAY=:99 HOME=/data/home DATA_DIR=/data CHROME_BIN=/usr/bin/chromium
RUN apt-get update && apt-get install -y --no-install-recommends \
    chromium xvfb x11-utils x11vnc openbox novnc websockify nginx gosu tini \
    fonts-noto-cjk ca-certificates curl \
    && rm -rf /var/lib/apt/lists/* \
    && useradd --uid 1000 --create-home app
WORKDIR /app
COPY requirements.txt /app/
RUN pip install --no-cache-dir -r requirements.txt
COPY . /app/
RUN chmod +x /app/entrypoint.sh /app/run.sh
EXPOSE 8080
ENTRYPOINT ["/usr/bin/tini", "--", "/app/entrypoint.sh"]
