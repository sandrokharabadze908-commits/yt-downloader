# YT downloader

A web app for making commentary videos from TikTok videos and Instagram Reels.

1. Paste TikTok or Instagram Reels links one by one. Other links (including YouTube) are rejected.
2. The app downloads each video, and Claude watches it (frames + transcript) and writes an entertaining, timed commentary script.
3. Download a Premiere Pro package per video (video MP4, audio WAV, SRT captions, plain-text script, and an XML timeline), or tick several videos and combine them into one file.

Use it only for videos you own or have permission to use.

## Run on Render (free plan)

Click **New > Blueprint** in Render, pick this repo, and fill in:

- `ANTHROPIC_API_KEY`: your key from console.anthropic.com
- `APP_PASSWORD`: a password for the site (the browser asks for it; any username works)

The free plan has no permanent storage and sleeps after 15 minutes without visits, which wipes the videos.
Work in one sitting: add your videos, download the Premiere packages, done. Keeping the page open keeps it awake.
Scripts are written by Claude Sonnet 5.5 by default (cost-efficient). Set `CLAUDE_MODEL` to `claude-haiku-5-5`
for the cheapest option or `claude-opus-5-5` for the strongest writing.

If downloads fail with a login or "not a bot" message, export `cookies.txt` from that site (instagram.com or tiktok.com) while logged in and upload it with the **Site cookies** button. Uploads from different sites are merged.

## Run locally

```
pip install -r requirements.txt   # also needs ffmpeg installed
ANTHROPIC_API_KEY=... uvicorn app:app --reload
```
