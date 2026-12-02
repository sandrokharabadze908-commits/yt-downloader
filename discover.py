"""Discover: finds Instagram Reels and TikTok videos with Apify, so this server never scrapes (no IP bans).

How it works
- Apify runs the searches on its own servers, on a nightly schedule that Apify itself triggers
  (Render's free plan sleeps, so it can't be the alarm clock).
- Only links and stats are collected (no video downloads), which keeps it cheap.
- Settings and the list of clips you've used or hidden live in an Apify key-value store,
  so a Render restart loses nothing.
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

API = os.environ.get("APIFY_API", "https://api.apify.com/v2")
STORE_NAME = "yt-downloader-discover"
SCHEDULE_NAME = "yt-downloader-nightly"
TIMEZONE = os.environ.get("DISCOVER_TIMEZONE", "Asia/Tbilisi")

# Official / most-used Apify actors. Prices are Apify's Free-plan prices per result (late 2026).
# Only links and stats are scraped: no video downloads, date filters or sorting add-ons (those cost extra).
ACTORS = {
    "ig_hashtag": {"actor": "apify~instagram-hashtag-scraper", "price": 0.0026, "platform": "instagram"},
    "ig_reels": {"actor": "apify~instagram-reel-scraper", "price": 0.0026, "platform": "instagram"},
    "tiktok": {"actor": "clockworks~tiktok-scraper", "price": 0.0037, "platform": "tiktok"},
}
START_FEE = 0.001  # per actor start
FREE_MONTHLY = 5.0

DEFAULTS = {
    "instagram": True,
    "tiktok": True,
    "hashtags": ["funnyvideos", "fail", "funnyfails", "comedy"],
    "keywords": ["funny fails"],
    "ig_accounts": [],
    "tt_accounts": [],
    "clips_per_night": 40,     # total for both platforms, split evenly
    "min_views": 10000,
    "max_seconds": 180,
    "max_age_days": 365,
    "nightly": False,          # turned on from the Discover tab
    "hour": 5,                 # 5 AM Tbilisi time
}


def token() -> str:
    return os.environ.get("APIFY_TOKEN", "").strip()


class ApifyError(RuntimeError):
    pass


def call(method: str, path: str, body=None, params: dict | None = None, raw: bool = False, timeout: float = 30):
    if not token():
        raise ApifyError("Add APIFY_TOKEN in Render to use Discover.")
    url = API + path + ("?" + urllib.parse.urlencode(params) if params else "")
    data = None
    headers = {"Authorization": f"Bearer {token()}"}
    if body is not None:
        data = json.dumps(body).encode()
        headers["Content-Type"] = "application/json"
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            txt = r.read()
    except urllib.error.HTTPError as e:
        if e.code == 404 and raw:
            return None
        detail = e.read().decode("utf-8", "ignore")
        try:
            detail = json.loads(detail)["error"]["message"]
        except Exception:  # noqa: BLE001
            pass
        if e.code in (401, 403):
            detail = "Apify didn't accept the APIFY_TOKEN. Copy it again from Apify > Settings > API & Integrations. " + str(detail)
        raise ApifyError(f"Apify: {detail}") from None
    except urllib.error.URLError as e:
        raise ApifyError(f"Couldn't reach Apify: {e.reason}") from None
    if raw:
        return txt
    return json.loads(txt or b"{}").get("data") if txt else None


# ---------- storage on Apify (survives Render restarts) ----------
_store_id = None
_lock = threading.Lock()


def store_id() -> str:
    global _store_id
    if not _store_id:
        _store_id = call("POST", "/key-value-stores", params={"name": STORE_NAME})["id"]
    return _store_id


def read(key: str, default):
    txt = call("GET", f"/key-value-stores/{store_id()}/records/{key}", raw=True)
    if not txt:
        return default
    try:
        return json.loads(txt)
    except ValueError:
        return default


def write(key: str, value):
    call("PUT", f"/key-value-stores/{store_id()}/records/{key}", body=value, raw=True)


def settings() -> dict:
    s = dict(DEFAULTS)
    saved = read("settings", {}) or {}
    # The first version's filters were too strict (hashtag searches mostly return older top clips).
    # Move anyone still on those exact old defaults to the new ones.
    if saved.get("v", 1) < 2 and (saved.get("min_views"), saved.get("max_seconds"), saved.get("max_age_days")) == (50000, 90, 30):
        for k in ("min_views", "max_seconds", "max_age_days"):
            saved.pop(k)
    s.update(saved)
    return s


def clean_list(xs, strip="#@") -> list[str]:
    if isinstance(xs, str):
        xs = xs.replace("\n", ",").split(",")
    out = []
    for x in xs or []:
        x = str(x).strip().lstrip(strip).strip()
        if "instagram.com/" in x or "tiktok.com/@" in x:
            x = x.rstrip("/").split("/")[-1].lstrip("@")
        if x and x.lower() not in [o.lower() for o in out]:
            out.append(x)
    return out[:60]


def save_settings(new: dict) -> dict:
    s = settings()
    for k in ("hashtags", "keywords", "ig_accounts", "tt_accounts"):
        if k in new:
            s[k] = clean_list(new[k], "#@" if k != "keywords" else "")
    for k in ("instagram", "tiktok", "nightly"):
        if k in new:
            s[k] = bool(new[k])
    for k, lo, hi in (("clips_per_night", 2, 1000), ("min_views", 0, 10**10), ("max_seconds", 5, 3600),
                      ("max_age_days", 1, 3650), ("hour", 0, 23)):
        if k in new:
            try:
                s[k] = max(lo, min(hi, int(new[k])))
            except (TypeError, ValueError):
                pass
    s["v"] = 2
    write("settings", s)
    return s


def seen() -> dict:
    return read("seen", {}) or {}


def mark(keys: list[str], how: str):
    with _lock:
        s = seen()
        now = int(time.time())
        for k in keys:
            if how == "unhide":
                s.pop(k, None)
            else:
                s[k] = {"s": how, "t": now}
        cutoff = now - 180 * 86400  # forget after 6 months
        s = {k: v for k, v in s.items() if v.get("t", now) > cutoff}
        write("seen", s)


# ---------- what to run, and what it costs ----------
def plan(s: dict) -> list[dict]:
    """One entry per Apify actor run: actor, input, expected results and cost."""
    platforms = [p for p in ("instagram", "tiktok") if s.get(p)]
    if not platforms:
        return []
    budget = max(1, int(s["clips_per_night"]) // len(platforms))
    runs = []
    if "instagram" in platforms:
        tags, kws, accs = s["hashtags"], s["keywords"], s["ig_accounts"]
        terms = len(tags) + len(kws) + len(accs)
        if terms:
            per = max(1, budget // terms)
            if tags:
                runs.append({"kind": "ig_hashtag", "label": "Instagram hashtags", "results": per * len(tags),
                             "input": {"hashtags": tags, "resultsType": "reels", "resultsLimit": per}})
            if kws:
                runs.append({"kind": "ig_hashtag", "label": "Instagram keywords", "results": per * len(kws),
                             "input": {"hashtags": kws, "keywordSearch": True, "resultsType": "reels",
                                       "resultsLimit": per}})
            if accs:
                runs.append({"kind": "ig_reels", "label": "Instagram accounts", "results": per * len(accs),
                             "input": {"username": accs, "resultsLimit": per, "skipPinnedPosts": True}})
    if "tiktok" in platforms:
        tags, kws, accs = s["hashtags"], s["keywords"], s["tt_accounts"]
        terms = len(tags) + len(kws) + len(accs)
        if terms:
            per = max(1, budget // terms)
            inp = {"resultsPerPage": per, "shouldDownloadVideos": False, "shouldDownloadCovers": False,
                   "shouldDownloadSlideshowImages": False, "shouldDownloadAvatars": False,
                   "shouldDownloadMusicCovers": False}
            if tags:
                inp["hashtags"] = tags
            if kws:
                inp["searchQueries"] = kws
            if accs:
                inp["profiles"] = accs
                inp["profileSorting"] = "latest"
                inp["excludePinnedPosts"] = True
            runs.append({"kind": "tiktok", "label": "TikTok", "results": per * terms, "input": inp})
    for r in runs:
        r["cost"] = round(r["results"] * ACTORS[r["kind"]]["price"] + START_FEE, 4)
        # Hard limits on Apify's side: at most this many paid results, and a spending cap
        # (Apify won't accept a cap under $0.50 per run, so the result limit is what really keeps it cheap).
        r["max_items"] = r["results"] + 5
        r["cap"] = max(0.5, round(r["cost"] * 1.5 + 0.02, 2))
    return runs


def estimate(s: dict) -> dict:
    runs = plan(s)
    night = sum(r["cost"] for r in runs)
    return {"runs": [{k: r[k] for k in ("label", "results", "cost")} for r in runs],
            "results": sum(r["results"] for r in runs), "per_night": round(night, 3),
            "per_month": round(night * 30, 2), "free_monthly": FREE_MONTHLY,
            "fits_free": night * 30 <= FREE_MONTHLY}


_actor_ids: dict[str, str] = {}


def actor_id(name: str) -> str:
    if name not in _actor_ids:
        _actor_ids[name] = call("GET", f"/acts/{name}")["id"]
    return _actor_ids[name]


def run_now(s: dict) -> int:
    runs = plan(s)
    if not runs:
        raise ApifyError("Add at least one hashtag, keyword or account, and turn on Instagram or TikTok.")
    for r in runs:
        call("POST", f"/acts/{ACTORS[r['kind']]['actor']}/runs", body=r["input"],
             params={"maxTotalChargeUsd": r["cap"], "maxItems": r["max_items"]})
    return len(runs)


def find_schedule():
    items = (call("GET", "/schedules", params={"limit": 100}) or {}).get("items", [])
    return next((x for x in items if x.get("name") == SCHEDULE_NAME), None)


def sync_schedule(s: dict) -> dict | None:
    """Create, update or switch off the nightly schedule on Apify to match the settings."""
    runs = plan(s)
    existing = find_schedule()
    if not s.get("nightly") or not runs:
        if existing and existing.get("isEnabled"):
            call("PUT", f"/schedules/{existing['id']}", body={"isEnabled": False})
        return None
    body = {
        "name": SCHEDULE_NAME,
        "title": "YT downloader: nightly Reels + TikTok search",
        "cronExpression": f"0 {int(s['hour'])} * * *",
        "timezone": TIMEZONE,
        "isEnabled": True,
        "isExclusive": True,
        "actions": [{
            "type": "RUN_ACTOR",
            "actorId": actor_id(ACTORS[r["kind"]]["actor"]),
            "runInput": {"body": json.dumps(r["input"]), "contentType": "application/json; charset=utf-8"},
            "runOptions": {"maxTotalChargeUsd": r["cap"], "maxItems": r["max_items"], "timeoutSecs": 1800},
        } for r in runs],
    }
    if existing:
        return call("PUT", f"/schedules/{existing['id']}", body=body)
    return call("POST", "/schedules", body=body)


def schedule_info() -> dict | None:
    sc = find_schedule()
    if not sc:
        return None
    return {"enabled": sc.get("isEnabled"), "next": sc.get("nextRunAt"), "last": sc.get("lastRunAt"),
            "cron": sc.get("cronExpression"), "timezone": sc.get("timezone")}


# ---------- results ----------
def _num(*xs):
    for x in xs:
        if isinstance(x, (int, float)) and x >= 0:
            return int(x)
    return None


def normalize(item: dict, kind: str) -> dict | None:
    if item.get("error"):
        return None
    if ACTORS[kind]["platform"] == "tiktok":
        url = item.get("webVideoUrl")
        if not url or item.get("isSlideshow") or item.get("imagePost"):
            return None
        vm = item.get("videoMeta") or {}
        am = item.get("authorMeta") or {}
        return {"key": f"tt:{item.get('id')}", "platform": "tiktok", "url": url,
                "thumb": vm.get("coverUrl") or vm.get("originalCoverUrl"),
                "views": _num(item.get("playCount")), "likes": _num(item.get("diggCount")),
                "comments": _num(item.get("commentCount")), "shares": _num(item.get("shareCount")),
                "seconds": _num(vm.get("duration")), "date": item.get("createTimeISO"),
                "author": am.get("name") or am.get("nickName") or "", "caption": (item.get("text") or "")[:300],
                "found_by": item.get("searchQuery") or item.get("input") or ""}
    url = item.get("url")
    is_video = (item.get("type") == "Video" or item.get("productType") == "clips" or item.get("videoUrl")
                or item.get("videoDuration") or "/reel" in (url or ""))
    if not url or not is_video:
        return None
    code = item.get("shortCode") or url.rstrip("/").split("/")[-1]
    return {"key": f"ig:{code}", "platform": "instagram", "url": f"https://www.instagram.com/reel/{code}/",
            "thumb": item.get("displayUrl"), "video": item.get("videoUrl"),
            "views": _num(item.get("videoPlayCount"), item.get("igPlayCount"), item.get("videoViewCount")),
            "likes": _num(item.get("likesCount")), "comments": _num(item.get("commentsCount")),
            "shares": _num(item.get("sharesCount"), item.get("reshareCount")),
            "seconds": _num(item.get("videoDuration")), "date": item.get("timestamp"),
            "author": item.get("ownerUsername") or "", "caption": (item.get("caption") or "")[:300],
            "found_by": item.get("searchTerm") or item.get("inputUrl") or ""}


_cache = {"t": 0, "items": [], "runs": []}
ACTOR_LABELS = {"ig_hashtag": "Instagram hashtags/keywords", "ig_reels": "Instagram accounts", "tiktok": "TikTok"}


def latest(force: bool = False, runs_per_actor: int = 4) -> dict:
    """Merge the last few successful runs of each actor (newest first), drop duplicates."""
    if not force and time.time() - _cache["t"] < 300:
        return _cache
    items, by_key, runs_info = [], {}, []
    for kind, a in ACTORS.items():
        data = call("GET", f"/acts/{a['actor']}/runs", params={"desc": 1, "limit": runs_per_actor + 3}) or {}
        ok = 0
        for idx, run in enumerate(data.get("items", [])):
            info = {"label": ACTOR_LABELS[kind], "status": run.get("status"), "started": run.get("startedAt"),
                    "finished": run.get("finishedAt"), "message": (run.get("statusMessage") or "")[:300],
                    "raw": None, "usable": None,
                    "latest": idx == 0 or (run.get("startedAt") or "")[:15] == (data["items"][0].get("startedAt") or "")[:15]}
            runs_info.append(info)
            if run.get("status") != "SUCCEEDED" or ok >= runs_per_actor:
                continue
            ok += 1
            rows = json.loads(call("GET", f"/datasets/{run['defaultDatasetId']}/items",
                                   params={"clean": 1, "limit": 2000, "format": "json"}, raw=True) or b"[]")
            info["raw"], info["usable"] = len(rows), 0
            for it in rows:
                n = normalize(it, kind)
                if n:
                    info["usable"] += 1
                if n and n["key"] not in by_key:
                    n["run_at"] = run.get("finishedAt")
                    by_key[n["key"]] = n
                    items.append(n)
    _cache.update(t=time.time(), items=items, runs=runs_info)
    return _cache


def running() -> list[dict]:
    out = []
    for kind, a in ACTORS.items():
        data = call("GET", f"/acts/{a['actor']}/runs", params={"desc": 1, "limit": 3}) or {}
        out += [{"label": kind, "started": r.get("startedAt")} for r in data.get("items", [])
                if r.get("status") in ("READY", "RUNNING")]
    return out


def ig_owners(codes: list[str]) -> dict[str, str]:
    """Last resort when Instagram's free embed page doesn't say who posted a reel: one tiny Apify run
    (about $0.003 per reel) that returns the reel's details, including the owner's username."""
    if not codes:
        return {}
    rows = call("POST", f"/acts/{ACTORS['ig_reels']['actor']}/run-sync-get-dataset-items",
                body={"username": [f"https://www.instagram.com/reel/{c}/" for c in codes], "resultsLimit": 1},
                params={"maxItems": len(codes), "maxTotalChargeUsd": 0.5, "timeout": 150}, raw=True, timeout=170)
    out = {}
    for it in json.loads(rows or b"[]"):
        if isinstance(it, dict) and it.get("ownerUsername"):
            out[it.get("shortCode") or ""] = it["ownerUsername"]
    return out


def lookup(url: str) -> dict | None:
    """Details (cover, caption, author) of one clip via Apify. Costs about $0.003-0.004."""
    if "tiktok.com" in url:
        kind, body = "tiktok", {"postURLs": [url], "resultsPerPage": 1, "shouldDownloadVideos": False,
                                "shouldDownloadCovers": False}
    else:
        kind, body = "ig_reels", {"username": [url], "resultsLimit": 1}
    rows = call("POST", f"/acts/{ACTORS[kind]['actor']}/run-sync-get-dataset-items", body=body,
                params={"maxItems": 1, "maxTotalChargeUsd": 0.5, "timeout": 120}, raw=True, timeout=140)
    for it in json.loads(rows or b"[]"):
        n = normalize(it, kind) if isinstance(it, dict) else None
        if n:
            return n
    return None
