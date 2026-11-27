FROM python:3.13-slim
RUN apt-get update && apt-get install -y --no-install-recommends ffmpeg ca-certificates && rm -rf /var/lib/apt/lists/*
WORKDIR /app
COPY requirements.txt .
# yt-dlp is installed fresh at every deploy (sites change often). Redeploy to pick up a newer one.
RUN pip install --no-cache-dir -r requirements.txt && pip install --no-cache-dir -U yt-dlp
COPY . .
# Free hosting has no permanent disk: files live until the server restarts or sleeps.
ENV DATA_DIR=/tmp/data PORT=10000
CMD exec uvicorn app:app --host 0.0.0.0 --port ${PORT}
