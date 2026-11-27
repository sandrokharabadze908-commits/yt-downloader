FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Free hosting has no permanent disk: files live until the server restarts or sleeps.
ENV DATA_DIR=/tmp/data PORT=10000
# Start the web server right away. yt-dlp is refreshed in the background (sites change often);
# the app loads yt-dlp only when it needs it, so the newer version is picked up without slowing startup.
CMD (pip install -q --no-cache-dir -U yt-dlp >/dev/null 2>&1 &) ; exec uvicorn app:app --host 0.0.0.0 --port ${PORT}
