FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt
COPY . .
# Free hosting has no permanent disk: files live until the server restarts or sleeps.
ENV DATA_DIR=/tmp/data PORT=10000
# yt-dlp is upgraded at every start because YouTube changes often and old versions stop working.
CMD pip install -q --no-cache-dir -U yt-dlp || true; uvicorn app:app --host 0.0.0.0 --port ${PORT}
