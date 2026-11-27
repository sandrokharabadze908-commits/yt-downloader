# YT downloader

A web app for making YouTube commentary videos.

1. Paste YouTube, TikTok or Instagram Reels links one by one.
2. The app downloads each video, and Claude watches it (frames + transcript) and writes an entertaining, timed commentary script.
3. Download a Premiere Pro package per video (video MP4, audio WAV, SRT captions, plain-text script, and an XML timeline), or tick several videos and combine them into one file.

Use it only for videos you own or have permission to use.

## Run on Render

Click **New > Blueprint** in Render, pick this repo, and fill in:

- `ANTHROPIC_API_KEY`: your key from console.anthropic.com
- `APP_PASSWORD`: a password for the site (the browser asks for it; any username works)

If downloads fail with a login or "not a bot" message, export `cookies.txt` from that site (youtube.com, instagram.com, tiktok.com) while logged in and upload it with the **Site cookies** button. Uploads from different sites are merged.

## Run locally

```
pip install -r requirements.txt   # also needs ffmpeg installed
ANTHROPIC_API_KEY=... uvicorn app:app --reload
```
