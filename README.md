# YT downloader

A web app for making commentary videos from TikTok videos and Instagram Reels.

1. Paste TikTok or Instagram Reels links one by one (other links are rejected). Adding a link only shows the
   video on the page. Nothing is downloaded yet.
2. Under each clip, type a short commentary (25-30 words) that sums up what happened, or press
   **Generate AI commentary**. In the compilation it plays right AFTER the clip.
3. Press **Generate voiceover** (ElevenLabs, optional) when you want it read out.
4. Press **Download all for Premiere**. You get `COMPILATION_timeline.xml` (every clip in order, each followed by
   its voiceover), matching captions and script, plus one folder per clip with its MP4, WAV, voiceover, SRT,
   text and own timeline. **Combine** instead renders one finished video with the last frame held during
   each commentary.

Use it only for videos you own or have permission to use.

## Export Premiere project (my style)

**Export Premiere project (my style)** builds `MY_STYLE_timeline.xml` (1920x1080, 30 fps) in Sandro's editing
style, learned from his finished compilation: the Intro-FROM-TO overlay for 0:00-0:07 (preview clips and text are
added by hand), then each clip with a blurred copy behind it, its commentary as a "replay" (clip small on the right,
SideEye talk loop on the left, Replay overlay, voiceover), the 1 s avatar jump transition with its sfx between clips,
the Subscribe CTA after clip 3, and a jump transition at the end. V5 is left empty for captions. V6 shows each
creator's `@handle` bottom left while their clip is on screen (copyright credit; PNGs in `Credits/`).
The handle is read from the link, the platform's public page or the download, and can be fixed on each card.
The avatar files are linked from the folder typed next to the button (default: the Desktop, where they were).
Layout rules live in `premiere_style.py`.

## AI voiceover (optional, ElevenLabs)

Add `ELEVENLABS_API_KEY` in Render (Environment tab). Pick a voice at the top of the page from your own
ElevenLabs voices or the ElevenLabs Voice Library (thousands of English voices; press play to hear a free
preview), and a delivery style (natural, lively, dramatic, calm, fast). Then press **Voiceover** on a clip and
listen to it right on the card. It uses ElevenLabs' cheapest model (Flash v2.5, about 1 credit per 2 characters,
so roughly 80 credits per commentary), only runs when you press the button, and the same text, voice and style
are never paid for twice. A library voice is added to your ElevenLabs account the first time you use it.

## Discover tab: find Reels and TikToks automatically (optional, Apify)

The **Discover** tab finds Instagram Reels and TikTok videos for you by hashtag, keyword or account, and shows them
as a grid with views, likes, length and date, best first. Tick the ones you like and press **Send selected to
editor** (optionally starting AI commentary right away). Clips you've sent or hidden don't show up again.

The searching is done by [Apify](https://apify.com) on its own servers, so this app never scrapes Instagram or
TikTok itself and no login of yours is used. Only links and stats are collected (no video downloads), using
`apify/instagram-hashtag-scraper`, `apify/instagram-reel-scraper` and `clockworks/tiktok-scraper`.
Turn on **Search automatically every night** and Apify's own scheduler runs it (default 05:00 Tbilisi time),
even while the free Render server is asleep. Settings and the used/hidden list are saved on Apify too.

Setup: copy your Personal API token from Apify (Settings > API & Integrations) and add it in Render as
`APIFY_TOKEN`, then redeploy. The page shows the estimated cost before saving or searching; the default
(40 clips a night across both platforms) is about $3 to $4 a month, inside Apify's free $5 monthly credit,
and every run has a hard spending cap on Apify's side.

## Run on Render (free plan)

Click **New > Blueprint** in Render, pick this repo, and fill in:

- `ANTHROPIC_API_KEY`: your key from console.anthropic.com
- `APP_PASSWORD`: a password for the site (the browser asks for it; any username works)

The free plan has no permanent storage and sleeps after 15 minutes without visits, which wipes the videos.
Work in one sitting: add your videos, download the Premiere packages, done. Keeping the page open keeps it awake.
Commentaries are written by Claude Haiku 5.5 by default (fastest and cheapest). Set `AI_MODEL` to
`claude-sonnet-5-5` or `claude-opus-5-5` for stronger, slower writing. When a link is added, the app quietly
grabs a small low-res copy and one contact-sheet image of 8 moments, so AI write only needs one quick call.

If downloads fail with a login or "not a bot" message, export `cookies.txt` from that site (instagram.com or tiktok.com) while logged in and upload it with the **Site cookies** button. Uploads from different sites are merged.

## Run on your Mac (free, fastest)

Download `mac/Start YT Downloader.command`, put it on your Desktop and double-click it. The first start installs
everything by itself in a few minutes (uv, Python, ffmpeg, no admin password) and asks for your API keys once.
After that it starts in seconds, always fetches the latest version of the app from this repo, and opens
http://localhost:8765. It uses all of your Mac's cores and never sleeps. Close the Terminal window to stop it.
Keys live in `~/Library/Application Support/YT Downloader/keys.txt`.

If macOS says it can't open the file, right-click it and choose **Open** once.

## Run locally (any computer)

```
pip install -r requirements.txt   # also needs ffmpeg installed
ANTHROPIC_API_KEY=... uvicorn app:app --reload
```
