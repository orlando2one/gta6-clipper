"""GTA 6 Clipper dashboard server.

Serves a live web dashboard of every clipping run under this folder at http://127.0.0.1:8765
and prints a running activity log (recorder status, pieces read, picks, clips) to the terminal.

Read-only for run files: it never changes or deletes them. It writes only posted.json (which clips the user
has downloaded / posted, from the card buttons and from matching the channel's public Shorts titles). Listens on localhost only.
Run:  <gta6-clipper venv python> dashboard_server.py [--port 8765]
"""
import argparse
import difflib
import subprocess
import json
import mimetypes
import os
import re
import sys
import threading
import time
from datetime import datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
# Windows lets two servers share a port when SO_REUSEADDR is on: keep it off so a second copy fails to start.
ThreadingHTTPServer.allow_reuse_address = False
from pathlib import Path
from urllib.parse import unquote, urlparse

ROOT = Path(__file__).resolve().parent


def load_config():
    """config.json if you made one, else config.example.json."""
    for name in ("config.json", "config.example.json"):
        if (ROOT / name).exists():
            try:
                return json.loads((ROOT / name).read_text(encoding="utf-8"))
            except Exception:
                pass
    return {}


CFG = load_config()
SKILLS = Path(CFG.get("skills_dir") or "~/.claude/skills").expanduser()   # where the two Claude skills live
DEMO_RUN = ROOT / "demo-run"   # sample run shipped with the repo; hidden as soon as you have a real one
PAGE = ROOT / "dashboard.html"
LIVE_BAR = 7.5
NEAR_BAR = 6.5
SERVABLE = {".mp4", ".txt", ".jpg", ".png"}

C = {"dim": "\033[90m", "green": "\033[92m", "yellow": "\033[93m", "red": "\033[91m",
     "cyan": "\033[96m", "mag": "\033[95m", "bold": "\033[1m", "off": "\033[0m"}
if os.name == "nt":
    os.system("")  # enable ANSI colors in the Windows console
for _s in (sys.stdout, sys.stderr):  # emoji in hooks must never crash a print (cp1252 console)
    try:
        _s.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass


def log(msg, color=None):
    stamp = datetime.now().strftime("%H:%M:%S")
    col = C.get(color, "")
    print(f"{C['dim']}{stamp}{C['off']}  {col}{msg}{C['off'] if col else ''}", flush=True)


ACTIVITY_FILE = ROOT / "activity.jsonl"
ACTIVITY = []          # newest last; also persisted so the feed survives restarts
ACTIVITY_LOCK = threading.Lock()


def load_activity(keep=300):
    if ACTIVITY_FILE.exists():
        for line in ACTIVITY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-keep:]:
            try:
                ACTIVITY.append(json.loads(line))
            except Exception:
                pass


def event(streamer, kind, text, color=None):
    """One line in the activity feed (dashboard) + the server log + activity.jsonl."""
    e = {"t": time.time(), "streamer": streamer, "kind": kind, "text": text}
    with ACTIVITY_LOCK:
        ACTIVITY.append(e)
        del ACTIVITY[:-300]
        with open(ACTIVITY_FILE, "a", encoding="utf-8") as fh:
            fh.write(json.dumps(e, ensure_ascii=False) + "\n")
    try:
        log(f"[{streamer}] {text}", color)
    except Exception:
        pass


def jload(p, default=None):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def secs(hms):
    try:
        h, m, s = str(hms).split(":")
        return int(h) * 3600 + int(m) * 60 + float(s)
    except Exception:
        return 0.0


def hms(sec):
    sec = int(max(0, sec or 0))
    return f"{sec // 3600}:{sec % 3600 // 60:02d}:{sec % 60:02d}"


def find_runs():
    runs = []
    live = ROOT / "live"
    if live.is_dir():
        runs += [d for d in live.iterdir() if d.is_dir() and (d / "stream.json").exists()]
    runs += [d for d in ROOT.iterdir() if d.is_dir() and d.name != "live" and (d / "stream.json").exists()]
    real = [d for d in runs if d != DEMO_RUN]
    return sorted(real or runs, key=lambda d: d.stat().st_mtime, reverse=True)


def media_url(path):
    try:
        rel = Path(path).resolve().relative_to(ROOT)
    except Exception:
        return None
    return "/media/" + "/".join(rel.parts)


# ---- posted tracking (user 2026-12-05: "check it off ... which ones I have posted and which ones I haven't")
POSTED = ROOT / "posted.json"          # {media_url: {"state": "posted"|"downloaded", "t", "by", "url"?}}
CHANNEL = ROOT / "channel.json"        # {"shorts_url": "https://www.youtube.com/@.../shorts"}
YTDLP_PY = SKILLS / "gta6-clipper" / ".venv" / "Scripts" / "python.exe"
_posted_lock = threading.Lock()
_yt = {"titles": [], "checked": None, "error": None}


def posted_all():
    return jload(POSTED, {}) or {}


def set_posted(key, state, by="you", url=None):
    with _posted_lock:
        d = posted_all()
        if state:
            cur = d.get(key) or {}
            if cur.get("state") == "posted" and state == "downloaded":
                return  # downloading again never un-posts a clip
            d[key] = {"state": state, "t": time.time(), "by": by, **({"url": url} if url else {})}
        else:
            d.pop(key, None)
        tmp = POSTED.with_suffix(".tmp")
        tmp.write_text(json.dumps(d, indent=1), encoding="utf-8")
        tmp.replace(POSTED)


def norm_title(t):
    return re.sub(r"[^a-z0-9]+", " ", str(t or "").lower()).strip()


def yt_sync_once():
    """Read the channel's public Shorts list (titles only, no login) and mark clips whose YouTube title matches."""
    url = CFG.get("shorts_url") or (jload(CHANNEL, {}) or {}).get("shorts_url")
    if not url:
        return
    py = str(YTDLP_PY) if YTDLP_PY.exists() else sys.executable
    try:
        out = subprocess.run([py, "-m", "yt_dlp", "--flat-playlist", "-J", url], capture_output=True,
                             timeout=180, encoding="utf-8", errors="replace").stdout
        entries = (json.loads(out) or {}).get("entries") or []
    except Exception as e:
        _yt.update(error=str(e)[:120], checked=time.time())
        return
    titles = [(norm_title(e.get("title")), e.get("id")) for e in entries if e.get("title")]
    _yt.update(titles=titles, checked=time.time(), error=None)
    log(f"YouTube check: {len(titles)} Shorts on the channel", "cyan")


def yt_match(yt_title):
    """The channel's Short whose title matches this clip's YouTube title (exact after normalising, or 92%+ alike)."""
    n = norm_title(yt_title)
    if not n:
        return None
    for t, vid in _yt["titles"]:
        if t == n or difflib.SequenceMatcher(None, t, n).ratio() >= 0.92:
            return vid
    return None


class YTSync(threading.Thread):
    daemon = True

    def run(self):
        while True:
            yt_sync_once()
            time.sleep(20 * 60)


EMOJI_RE = re.compile("[\U0001F300-\U0001FAFF☀-➿]")


def yt_post(c, streamer):
    """YouTube Shorts title + description (user's rule 2026-11-27: the channel's videos with the streamer's
    name in the title got 500-900 views, quote-only titles got 0). Title = who + what + GTA 6 + 1-2 emojis +
    2 hashtags, max 100 chars. Description = the quote caption + all hashtags."""
    name = display_name(streamer)
    tag = "#" + re.sub(r"\W", "", name)
    base = (c.get("title") or c.get("hook") or "").strip().rstrip(".")
    if name.lower() not in base.lower():
        base = f"{name}: {base}"
    # (no longer forcing "in GTA 6": since 2026-11-27 every stream is clipped, IRL and other games too)
    is_gta = "gta" in " ".join(str(c.get(k) or "") for k in ("title", "hook", "caption")).lower() or \
        any("gta" in t.lower() for t in (c.get("hashtags") or []))
    # Title style of @verzclips (same niche, CaseOh Shorts at 0.4-1.9M views, 2026-11-27): Title Case statement
    # about the streamer ending in "!!", NO hashtags or emojis in the title (they go in the description).
    base = " ".join(w if w.isupper() or any(ch.isupper() for ch in w[1:]) else w[:1].upper() + w[1:]
                    for w in base.split())
    tags = (["#GTA6"] if is_gta else []) + [tag]
    title = base.rstrip("!?.") + "!!"
    allt = list(dict.fromkeys(tags + list(c.get("hashtags") or [])))  # no #shorts: no effect in channel data (2026-12-14)
    desc = "\n\n".join(x for x in [c.get("caption"), f"Clip from {name}'s {'GTA 6 ' if is_gta else ''}stream.", " ".join(allt)] if x)
    return title[:100], desc


def vod_rendered(d: Path):
    """VOD runs from gta6clip.py write no rendered.json: rebuild the list from clips/*.txt + the picks they came from."""
    picks = {}
    for pf in sorted((d / "picks").glob("*.json")) if (d / "picks").is_dir() else []:
        for it in jload(pf, []) or []:
            if isinstance(it, dict) and it.get("title"):
                picks[it["title"].strip().lower()] = it
    out = []
    for f in sorted((d / "clips").glob("clip_*.mp4")):
        txt = f.with_suffix(".txt")
        body = txt.read_text(encoding="utf-8", errors="replace") if txt.exists() else ""
        m = re.search(r"^TITLE: (.+)$", body, re.M)
        title = m.group(1).strip() if m else f.stem
        it = dict(picks.get(title.lower(), {}))
        it.setdefault("title", title)
        sc = re.search(r"Score: ([\d.]+)", body)
        if sc and "score" not in it:
            it["score"] = float(sc.group(1))
        it["file"] = str(f)
        out.append(it)
    return out


def read_run(d: Path):
    stream = jload(d / "stream.json", {}) or {}
    state = jload(d / "state.json", {}) or {}
    rendered = jload(d / "rendered.json", []) or []
    if not rendered and (d / "clips").is_dir():
        rendered = vod_rendered(d)
    is_live = d.parent.name == "live"
    now = time.time()

    if is_live:
        fresh = state.get("updated") and now - float(state["updated"]) < 120
        if state.get("ended"):
            status = "ended"
        elif state.get("recording") and fresh:
            status = "recording"
        elif state.get("recording"):
            status = "stalled"
        else:
            status = "stopped"
    else:
        status = "vod"

    src = d / "windows" if (d / "windows").is_dir() else d / "chunks"
    pieces = sorted(p.stem for p in src.glob("*.md")) if src.is_dir() else []
    pick_files = sorted((d / "picks").glob("*.json")) if (d / "picks").is_dir() else []
    read = {p.stem for p in pick_files}

    clips, skipped = [], []
    for i, c in enumerate([x for x in rendered if not x.get("skipped")], 1):
        f = Path(c.get("file", ""))
        if not f.is_absolute():  # live.py stores paths relative to GTA6-Clips when run from there
            f = ROOT / f
        txt = f.with_suffix(".txt")
        txt_body = txt.read_text(encoding="utf-8", errors="replace") if txt.exists() else ""
        sm = re.search(r"^SYNC: (.+)$", txt_body, re.M)
        yt_title, yt_desc = yt_post(c, stream.get("streamer") or d.name.split("-")[-1])
        clips.append({
            "yt_title": yt_title, "yt_desc": yt_desc,
            "n": i, "title": c.get("title"), "hook": c.get("hook"), "start": c.get("start"),
            "end": c.get("end"), "len": round(secs(c.get("end")) - secs(c.get("start"))),
            "layout": c.get("layout"), "score": c.get("score"), "category": c.get("category"),
            "caption": c.get("caption"), "hashtags": c.get("hashtags") or [], "why": c.get("why"),
            "exists": f.exists(), "video": media_url(f) if f.exists() else None,
            "txt": txt_body or None,
            "sync": sm.group(1).strip() if sm else None,
            "sync_ok": bool(sm and sm.group(1).startswith("verified")),
            "made": f.stat().st_mtime if f.exists() else None,
        })
        key = clips[-1]["video"]
        if key:
            st = posted_all().get(key)
            vid = yt_match(yt_title) if (not st or st.get("state") != "posted") else None
            if vid:  # found on the channel: mark it posted for good
                set_posted(key, "posted", by="youtube", url=f"https://youtube.com/shorts/{vid}")
                st = posted_all().get(key)
            clips[-1]["posted"] = st
    for c in rendered:
        if c.get("skipped"):
            skipped.append({"title": c.get("title"), "start": c.get("start"), "reason": c.get("skipped")})

    clipped_starts = {c["start"] for c in clips}
    picks, near = [], []
    for pf in pick_files:
        items = [x for x in (jload(pf, []) or []) if isinstance(x, dict) and x.get("start")]
        out = []
        for it in sorted(items, key=lambda x: -float(x.get("score", 0))):
            sc = float(it.get("score", 0))
            st = "clipped" if it["start"] in clipped_starts else ("queued" if sc >= LIVE_BAR else "low")
            row = {"score": sc, "start": it["start"], "end": it.get("end"), "hook": it.get("hook"),
                   "title": it.get("title"), "why": it.get("why"), "state": st}
            out.append(row)
            if st != "clipped" and sc >= NEAR_BAR:
                near.append({**row, "piece": pf.stem})
        picks.append({"piece": pf.stem, "time": pf.stat().st_mtime, "items": out})
    near.sort(key=lambda x: -x["score"])

    return {
        "id": "/".join(d.relative_to(ROOT).parts), "kind": "live" if is_live else "vod",
        "streamer": stream.get("streamer") or "?", "title": stream.get("title") or d.name,
        "url": stream.get("webpage_url") or stream.get("url"), "status": status,
        "recorded": state.get("covered"), "recorded_hms": hms(state.get("covered")),
        "updated": state.get("updated"), "pieces_total": len(pieces), "pieces_read": len(read),
        "waiting": [p for p in pieces if p not in read], "clips": clips, "skipped": skipped,
        "picks": picks[::-1], "near": near, "folder": str(d / "clips"),
        "live_bar": LIVE_BAR, "reconnects": state.get("reconnects", 0),
        "started": state.get("started_wall"), "ended_at": state.get("ended_wall"),
    }


DISPLAY_NAMES = {"caseoh_": "CaseOh", "caseoh": "CaseOh", "kaicenat": "Kai Cenat", "jynxzi": "Jynxzi",
                 "ohnepixel": "ohnePixel", "stableronaldo": "StableRonaldo", "ishowspeed": "IShowSpeed",
                 "lacy": "Lacy", "zackrawrr": "Asmongold"}


def display_name(streamer):
    s = str(streamer or "?")
    return DISPLAY_NAMES.get(s.lower(), s)


def snapshot():
    """Clips grouped by STREAMER (all their streams together, newest first) + a strip of live recordings."""
    runs = []
    for d in find_runs():
        try:
            runs.append(read_run(d))
        except Exception as e:  # never let one broken run take the dashboard down
            log(f"could not read {d.name}: {e}", "red")
    live, groups = [], {}
    for r in runs:
        name = display_name(r["streamer"])
        if r["status"] in ("recording", "stalled"):
            latest = [dict(it, piece=p["piece"]) for p in r["picks"][:6] for it in p["items"]]
            live.append({"id": r["id"], "streamer": name, "status": r["status"], "recorded_hms": r["recorded_hms"],
                         "pieces_read": r["pieces_read"], "pieces_total": r["pieces_total"],
                         "waiting": len(r["waiting"]), "updated": r["updated"], "url": r["url"],
                         "clips": len([c for c in r["clips"] if c.get("sync_ok") and c.get("exists")]),
                         "latest": latest[:4], "last_read": r["picks"][0]["time"] if r["picks"] else None})
        # Only verified clips are shown: an unverified (or deleted) clip is not postable, so it is noise here
        for c in r["clips"]:
            if c.get("sync_ok") and c.get("exists"):
                groups.setdefault(name, []).append({**c, "streamer": name, "run": r["id"],
                                                    "from_replay": r["kind"] == "vod"})
    for l in live:  # a creator being recorded right now gets a section even before the first clip
        groups.setdefault(l["streamer"], [])
    sections = []
    for name, clips in groups.items():
        if not clips:
            sections.append({"streamer": name, "clips": [], "newest": time.time() + 1})  # live: show first
            continue
        clips.sort(key=lambda c: -(c.get("made") or 0))
        sections.append({"streamer": name, "clips": clips, "newest": clips[0].get("made") or 0})
    sections.sort(key=lambda s: -s["newest"])
    stats, per = build_stats(runs, groups)
    for s in sections:
        s["stats"] = per.get(s["streamer"], {})
    wl = jload(ROOT / "watchlist_status.json", {}) or {}
    return {"generated": time.time(), "live": live, "sections": sections, "stats": stats,
            "youtube": {"checked": _yt["checked"], "shorts": len(_yt["titles"]), "error": _yt["error"]},
            "activity": read_activity(), "watchlist": wl, "reader": READER["stalled"], "rec_stalled": REC["stalled"], "catchup": catchup_waiting(),
            "total_clips": sum(len(s["clips"]) for s in sections)}


_ACT = {"mtime": None, "rows": []}


def read_activity(n=150):
    """Tail of activity.jsonl (written by this server AND the watch-list rotator), newest first."""
    try:
        mt = ACTIVITY_FILE.stat().st_mtime
    except OSError:
        return []
    if mt != _ACT["mtime"]:
        rows = []
        for line in ACTIVITY_FILE.read_text(encoding="utf-8", errors="replace").splitlines()[-n:]:
            try:
                rows.append(json.loads(line))
            except Exception:
                pass
        rows.sort(key=lambda e: e.get("t", 0))
        _ACT.update(mtime=mt, rows=rows[::-1])
    return _ACT["rows"]


def folder_mb(d):
    try:
        return sum(f.stat().st_size for f in Path(d).rglob("*") if f.is_file()) / 1e6
    except Exception:
        return 0.0


_STORAGE = {"t": 0, "mb": 0.0}


def storage_mb():
    if time.time() - _STORAGE["t"] > 60:  # walking the folder is slow-ish; refresh once a minute
        _STORAGE.update(t=time.time(), mb=folder_mb(ROOT))
    return _STORAGE["mb"]


def build_stats(runs, groups):
    """Overall + per-creator numbers for the stats bar and section headers."""
    midnight = datetime.now().replace(hour=0, minute=0, second=0, microsecond=0).timestamp()
    per = {}
    tot = {"streams": 0, "seconds": 0.0, "pieces": 0, "picks": 0, "scores": [], "near": 0, "fails": 0}
    for r in runs:
        name = display_name(r["streamer"])
        p = per.setdefault(name, {"streams": 0, "seconds": 0.0, "pieces": 0, "scores": [], "near": 0,
                                  "fails": 0, "live": False})
        if r["kind"] == "live":
            p["streams"] += 1
            tot["streams"] += 1
            p["seconds"] += float(r["recorded"] or 0)
            tot["seconds"] += float(r["recorded"] or 0)
            p["pieces"] += r["pieces_read"]
            tot["pieces"] += r["pieces_read"]
        if r["status"] in ("recording", "stalled"):
            p["live"] = True
        sc = [it["score"] for pk in r["picks"] for it in pk["items"]]
        p["scores"] += sc
        tot["scores"] += sc
        p["near"] += len(r["near"])
        tot["near"] += len(r["near"])
        p["fails"] += len(r["skipped"])
        tot["fails"] += len(r["skipped"])
    out_per = {}
    all_clips = [c for cl in groups.values() for c in cl]
    for name, p in per.items():
        clips = groups.get(name, [])
        best = max(clips, key=lambda c: float(c.get("score") or 0), default=None)
        hrs = p["seconds"] / 3600
        out_per[name] = {
            "clips": len(clips), "streams": p["streams"], "hours": round(hrs, 1),
            "pieces": p["pieces"], "moments": len(p["scores"]),
            "avg_score": round(sum(p["scores"]) / len(p["scores"]), 1) if p["scores"] else None,
            "near": p["near"], "fails": p["fails"], "live": p["live"],
            "clips_per_hour": round(len(clips) / hrs, 2) if hrs >= 0.1 else None,
            "best": {"title": best.get("title"), "score": best.get("score")} if best else None,
            "last_clip": max((c.get("made") or 0 for c in clips), default=None) or None,
            "sync_ms": round(sum(abs(sync_ms(c)) for c in clips) / len(clips)) if clips else None,
        }
    hrs = tot["seconds"] / 3600
    stats = {
        "clips": len(all_clips),
        "clips_today": sum(1 for c in all_clips if (c.get("made") or 0) >= midnight),
        "streams": tot["streams"], "hours": round(hrs, 1), "pieces": tot["pieces"],
        "moments": len(tot["scores"]),
        "avg_score": round(sum(tot["scores"]) / len(tot["scores"]), 1) if tot["scores"] else None,
        "near": tot["near"], "fails": tot["fails"],
        "clips_per_hour": round(len(all_clips) / hrs, 2) if hrs >= 0.1 else None,
        "avg_len": round(sum(c["len"] for c in all_clips) / len(all_clips)) if all_clips else None,
        "storage_mb": round(storage_mb()),
        "live_now": sum(1 for p in per.values() if p["live"]),
    }
    return stats, out_per


def sync_ms(c):
    m = re.search(r"([+-]?\d+) ms", c.get("sync") or "")
    return int(m.group(1)) if m else 0


class Watcher(threading.Thread):
    """Prints a server-style activity log whenever something changes on disk."""

    daemon = True

    def __init__(self, interval=5):
        super().__init__()
        self.interval = interval
        self.seen = {}

    def run(self):
        first = True
        while True:
            try:
                for d in find_runs():
                    try:
                        r = read_run(d)
                    except Exception:
                        continue
                    if first and r["status"] not in ("recording", "stalled"):
                        self.seen[r["id"]] = {"status": r["status"], "picks": {p["piece"] for p in r["picks"]},
                                              "clips": {c["start"] for c in r["clips"]}, "total": r["pieces_total"],
                                              "skipped": {s.get("start") for s in r["skipped"]},
                                              "reconnects": r["reconnects"]}
                        continue  # ended streams: no startup noise in the log
                    self.diff(r, first)
            except Exception as e:
                log(f"watcher error: {e}", "red")
            first = False
            time.sleep(self.interval)

    def diff(self, r, first):
        name = display_name(r["streamer"])
        prev = self.seen.get(r["id"])
        picks = {p["piece"]: p for p in r["picks"]}
        clips = {c["start"]: c for c in r["clips"]}
        skipped = {s.get("start"): s for s in r["skipped"]}
        if prev is None:
            if first:  # dashboard (re)started while this stream was already being recorded
                log(f"[{name}] {r['status'].upper()}: recorded {r['recorded_hms']}, read "
                    f"{r['pieces_read']}/{r['pieces_total']}, {len(r['clips'])} clips", "green")
            elif r["kind"] == "live":
                event(name, "start", "Started recording the live stream", "green")
            else:
                event(name, "start", "Remaking clips from the stream replay", "cyan")
            self.seen[r["id"]] = {"status": r["status"], "picks": set(picks), "clips": set(clips),
                                  "skipped": set(skipped), "total": r["pieces_total"],
                                  "reconnects": r["reconnects"]}
            return
        if r["status"] != prev["status"]:
            text = {"recording": "Recording again", "stalled": "Recording STALLED: no new video",
                    "ended": f"Stream ended: recorded {r['recorded_hms']}, {len(r['clips'])} clips from it",
                    "stopped": "Recording stopped"}.get(r["status"], f"Status: {r['status']}")
            event(name, "status", text, {"recording": "green", "stalled": "red", "ended": "yellow"}.get(r["status"]))
        if r["reconnects"] > prev.get("reconnects", 0):
            event(name, "reconnect", "Download dropped or froze (PC sleep / network): reconnected automatically", "yellow")
        for piece in sorted(set(picks) - prev["picks"]):
            items = picks[piece]["items"]
            label = piece.replace("window_", "piece ").replace("chunk_", "piece ")
            if not items:
                event(name, "read", f"Read {label}: nothing clip-worthy", "dim")
            for it in items:
                tag = {"queued": "making a clip", "clipped": "clipped", "low": "below the 7.5 bar"}[it["state"]]
                event(name, "pick", f"Read {label}: scored {it['score']:.1f} ({tag}): {it['hook']}",
                      "yellow" if it["state"] != "low" else None)
        for st in sorted(set(clips) - prev["clips"]):
            c = clips[st]
            ok = "✓ sync verified" if c.get("sync_ok") else "⚠ sync NOT verified"
            event(name, "clip", f"New clip ({c['len']}s, {ok}): {c['title']}", "green")
        for st in sorted(set(skipped) - prev.get("skipped", set())):
            s = skipped[st]
            event(name, "fail", f"Clip not made: {s.get('title')} ({str(s.get('reason'))[:90]})", "red")
        prev.update(status=r["status"], picks=set(picks), clips=set(clips), skipped=set(skipped),
                    total=r["pieces_total"], reconnects=r["reconnects"])


READER_STALL_MIN = 30      # alert when a written window has waited this long without a pick file
READER = {"stalled": None}  # snapshot() exposes this for the red banner


def unread_windows(max_age_h=24):
    """Live-run windows that have no picks/<name>.json yet (written in the last max_age_h hours)."""
    out, now = [], time.time()
    live = ROOT / "live"
    if not live.is_dir():
        return out
    for d in live.iterdir():
        wdir = d / "windows"
        if not wdir.is_dir():
            continue
        for w in wdir.glob("window_*.md"):
            try:
                age = now - w.stat().st_mtime
            except OSError:
                continue
            if age < max_age_h * 3600 and not (d / "picks" / (w.stem + ".json")).exists():
                out.append((age, d, w))
    return out


REC_STALL_MIN = 10          # alert when a live recording has written no new video for this long
REC = {"stalled": []}       # snapshot() exposes this for the red banner


def recording_gaps():
    """Live runs still marked recording whose newest buffer segment is older than REC_STALL_MIN."""
    out, now = [], time.time()
    live = ROOT / "live"
    if not live.is_dir():
        return out
    for d in live.iterdir():
        st = jload(d / "state.json", {}) or {}
        if st.get("ended") or not st.get("recording"):
            continue
        segs = list((d / "buffer").glob("*.ts")) if (d / "buffer").is_dir() else []
        if not segs:
            continue
        newest = max(f.stat().st_mtime for f in segs)
        name = display_name((jload(d / "stream.json", {}) or {}).get("streamer") or d.name)
        out.append((d.name, name, now - newest))
    return out


CATCHUP_QUEUE = ROOT / "catchup_queue.json"
CATCHUP_PY = SKILLS / "gta6-live-clipper" / "scripts" / "catchup.py"
VENV_PY = SKILLS / "gta6-clipper" / ".venv" / "Scripts" / "pythonw.exe"


def queue_catchup(rid, name, gap_min, how):
    """Add a replay catch-up for a recording gap (once per run) and make sure the worker runs."""
    d = ROOT / "live" / rid
    stream = jload(d / "stream.json", {}) or {}
    state = jload(d / "state.json", {}) or {}
    q = jload(CATCHUP_QUEUE, []) or []
    if any(e.get("id") == rid for e in q):
        return
    q.append({"id": rid, "streamer": name, "url": stream.get("url") or stream.get("webpage_url"),
              "started_wall": state.get("started_wall"), "gap_min": gap_min, "how": how,
              "queued": time.time(), "status": "pending"})
    CATCHUP_QUEUE.write_text(json.dumps(q, indent=1), encoding="utf-8")
    event(name, "status", f"Replay catch-up queued for the {gap_min} min gap: runs after the stream ends", "yellow")
    try:
        flags = 0x08000000 | 0x00000200 | 0x00000008  # NO_WINDOW | NEW_PROCESS_GROUP | DETACHED
        subprocess.Popen([str(VENV_PY), str(CATCHUP_PY)], creationflags=flags, cwd=str(CATCHUP_PY.parent),
                         stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception as e:
        log(f"could not start catch-up worker: {e}", "red")


def catchup_waiting():
    """Queue entries: pending/prepping, or ready with chunks Claude has not read yet (for the banner)."""
    out = []
    for e in jload(CATCHUP_QUEUE, []) or []:
        if e.get("status") == "pending":
            out.append({"streamer": e.get("streamer"), "state": "waiting for the stream to end / prepping"})
        elif e.get("status") == "ready" and e.get("run"):
            d = Path(e["run"])
            chunks = {c.stem for c in (d / "chunks").glob("chunk_*.md")} if (d / "chunks").is_dir() else set()
            done = {c.stem for c in (d / "picks").glob("chunk_*.json")} if (d / "picks").is_dir() else set()
            if chunks - done:
                out.append({"streamer": e.get("streamer"), "state": f"replay ready, {len(chunks - done)} chunks unread: ask Claude to read it"})
    return out


class ReaderWatchdog(threading.Thread):
    """Alerts on the dashboard when the Claude reader loop stops reading windows (unread > 30 min)."""

    daemon = True

    def run(self):
        last_alert = 0
        gaps = {}  # run id -> minutes without video when we alerted
        while True:
            try:
                stalled = []
                cur = recording_gaps()
                for rid in [r for r in gaps if r not in {c[0] for c in cur}]:  # run ended during a gap
                    nm = display_name((jload(ROOT / "live" / rid / "stream.json", {}) or {}).get("streamer") or rid)
                    queue_catchup(rid, nm, gaps.pop(rid), "stream ended during the gap")
                for rid, name, age in cur:
                    mins = int(age // 60)
                    if age >= REC_STALL_MIN * 60:
                        stalled.append({"streamer": name, "minutes": mins})
                        if rid not in gaps:
                            event(name, "status", f"Recording STALLED: no new video for {mins} min "
                                  f"(PC asleep or network down). That part must be caught up from the replay", "red")
                        gaps[rid] = max(gaps.get(rid, 0), mins)
                    elif rid in gaps:
                        g = gaps.pop(rid)
                        event(name, "status", f"Recording resumed after a {g} min gap", "yellow")
                        queue_catchup(rid, name, g, "recording resumed")
                REC["stalled"] = stalled
            except Exception as e:
                log(f"recording watchdog error: {e}", "red")
            try:
                un = unread_windows()
                old = [u for u in un if u[0] >= READER_STALL_MIN * 60]
                if old:
                    oldest = max(u[0] for u in old)
                    names = sorted({display_name((jload(u[1] / "stream.json", {}) or {}).get("streamer") or u[1].name) for u in old})
                    READER["stalled"] = {"unread": len(un), "oldest_min": int(oldest // 60), "streamers": names}
                    if time.time() - last_alert >= 3600:  # repeat at most once an hour while still stuck
                        event(", ".join(names), "status",
                              f"Reader loop STALLED: {len(un)} window(s) unread, oldest {int(oldest // 60)} min. "
                              f"Ask Claude to restart live.py next --all", "red")
                        last_alert = time.time()
                else:
                    if READER["stalled"]:
                        event("Reader", "status", "Reader loop caught up: no unread windows", "green")
                    READER["stalled"] = None
                    last_alert = 0
            except Exception as e:
                log(f"reader watchdog error: {e}", "red")
            time.sleep(60)


class Handler(BaseHTTPRequestHandler):
    server_version = "GTA6Dashboard/1.0"

    def log_message(self, fmt, *args):  # quiet: only log page loads and media, not API polls
        line = fmt % args
        if "/api/" not in line and "/media/" not in line and "favicon" not in line:
            log(f"http {self.client_address[0]} {line}", "dim")

    def send_bytes(self, body, ctype, code=200):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        path = urlparse(self.path).path
        if path in ("/", "/index.html"):
            return self.send_bytes(PAGE.read_bytes(), "text/html; charset=utf-8")
        if path == "/api/runs":
            return self.send_bytes(json.dumps(snapshot()).encode(), "application/json")
        if path.startswith("/media/"):
            dl = "dl=1" in (urlparse(self.path).query or "")
            if dl:
                set_posted(unquote(path), "downloaded")
            return self.serve_media(unquote(path[len("/media/"):]), download=dl)
        self.send_bytes(b"not found", "text/plain", 404)

    def do_POST(self):
        # only this page may write: same-origin JSON (blocks other websites posting to localhost)
        origin = self.headers.get("Origin", "")
        host = self.headers.get("Host", "")
        if urlparse(self.path).path != "/api/mark" or (origin and urlparse(origin).netloc != host)                 or "application/json" not in self.headers.get("Content-Type", ""):
            return self.send_bytes(b"forbidden", "text/plain", 403)
        try:
            body = json.loads(self.rfile.read(min(int(self.headers.get("Content-Length", 0)), 4096)) or b"{}")
            key, state = str(body["key"]), body.get("state")
            if not key.startswith("/media/") or state not in ("posted", "downloaded", None):
                raise ValueError
        except Exception:
            return self.send_bytes(b"bad request", "text/plain", 400)
        set_posted(key, state)
        self.send_bytes(b'{"ok":true}', "application/json")

    def serve_media(self, rel, download=False):
        try:
            f = (ROOT / rel).resolve()
            f.relative_to(ROOT)
        except Exception:
            return self.send_bytes(b"forbidden", "text/plain", 403)
        if f.suffix.lower() not in SERVABLE or not f.is_file():
            return self.send_bytes(b"not found", "text/plain", 404)
        size = f.stat().st_size
        ctype = mimetypes.guess_type(f.name)[0] or "application/octet-stream"
        start, end, code = 0, size - 1, 200
        m = re.match(r"bytes=(\d*)-(\d*)", self.headers.get("Range", ""))
        if m and (m.group(1) or m.group(2)):
            if m.group(1):
                start = int(m.group(1))
                end = int(m.group(2)) if m.group(2) else size - 1
            else:
                start = max(0, size - int(m.group(2)))
            end = min(end, size - 1)
            if start > end:
                self.send_response(416)
                self.send_header("Content-Range", f"bytes */{size}")
                self.end_headers()
                return
            code = 206
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Accept-Ranges", "bytes")
        self.send_header("Content-Length", str(end - start + 1))
        if code == 206:
            self.send_header("Content-Range", f"bytes {start}-{end}/{size}")
        if download:
            self.send_header("Content-Disposition", f'attachment; filename="{f.name}"')
        self.end_headers()
        try:
            with open(f, "rb") as fh:
                fh.seek(start)
                left = end - start + 1
                while left > 0:
                    chunk = fh.read(min(1 << 16, left))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    left -= len(chunk)
        except (ConnectionResetError, BrokenPipeError, ConnectionAbortedError):
            pass  # browser stopped the video download, normal when seeking


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=int(CFG.get("port") or 8765))
    a = ap.parse_args()
    srv = ThreadingHTTPServer(("127.0.0.1", a.port), Handler)
    print(f"{C['mag']}{C['bold']}GTA 6 CLIPPER DASHBOARD SERVER{C['off']}")
    print(f"{C['dim']}watching {ROOT}  (read-only){C['off']}")
    print(f"{C['cyan']}open http://127.0.0.1:{a.port}{C['off']}   Ctrl+C to stop\n", flush=True)
    load_activity()
    Watcher().start()
    YTSync().start()
    ReaderWatchdog().start()
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        log("stopping", "yellow")


if __name__ == "__main__":
    main()
