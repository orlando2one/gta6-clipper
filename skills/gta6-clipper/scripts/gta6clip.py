#!/usr/bin/env python3
"""GTA 6 Clipper: stream link (or nothing) -> ready-to-post vertical clips.

  discover            find today's biggest GTA 6 streams (YouTube + Twitch)
  prep URL [URL...]   steps 1+2: audio-only download, local transcript, loud moments,
                      chat speed-ups (YouTube replays), 12-minute chunks for the AI to read
  status RUN          show what a run has and what's left
  render RUN          step 4: rank the AI's picks, download only those minutes,
                      find the facecam, stack facecam over gameplay, hook + word captions,
                      post caption + hashtags

Step 3 (picking) is done by the Claude Code session itself (no API keys); see SKILL.md.
Windows edition. Run with the skill's venv:  .venv\\Scripts\\python.exe scripts\\gta6clip.py <command>
"""
import argparse, concurrent.futures as cf, datetime as dt, json, math, os, re, shutil
import statistics, subprocess, sys, threading, time, urllib.request
from pathlib import Path

SKILL = Path(__file__).resolve().parent.parent
RUNS = Path(os.environ.get("GTA6_CLIPS_DIR", Path.home() / "GTA6-Clips"))
CFG = json.loads((SKILL / "config.json").read_text(encoding="utf-8-sig")) if (SKILL / "config.json").exists() else {}

# Windows: print UTF-8 (stream titles have emoji), make yt-dlp child processes UTF-8 too, and put the
# tools setup.ps1 installed (ffmpeg, deno) on PATH even before the terminal is restarted.
for _st in (sys.stdout, sys.stderr):
    if hasattr(_st, "reconfigure"):
        _st.reconfigure(encoding="utf-8", errors="replace")
os.environ["PYTHONUTF8"] = "1"
os.environ["PYTHONIOENCODING"] = "utf-8"
_pd = CFG.get("path_dirs") or []
for _d in reversed([_pd] if isinstance(_pd, str) else _pd):
    if _d and _d not in os.environ.get("PATH", ""):
        os.environ["PATH"] = _d + os.pathsep + os.environ.get("PATH", "")
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)  # no console windows popping up for ffmpeg
CHUNK_SEC = 12 * 60
YTDLP = [sys.executable, "-m", "yt_dlp", "--no-warnings", "--quiet", "--no-progress"]
GTA_RE = re.compile(r"\bgta\s*(6|vi)\b|grand theft auto\s*(6|vi)\b", re.I)


# ---------------------------------------------------------------- helpers
def log(*a):
    print(*a, flush=True)


def run(cmd, **kw):
    kw.setdefault("creationflags", NO_WINDOW)
    return subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace", **kw)


def cookie_args(c):
    if not c:
        return []
    return ["--cookies", c] if os.path.isfile(c) else ["--cookies-from-browser", c]


def hms(s):
    s = max(0, int(round(s)))
    return f"{s // 3600:02d}:{s % 3600 // 60:02d}:{s % 60:02d}"


def parse_ts(v):
    if isinstance(v, (int, float)):
        return float(v)
    parts = [float(p) for p in str(v).strip().split(":")]
    sec = 0.0
    for p in parts:
        sec = sec * 60 + p
    return sec


def slug(s, n=40):
    s = re.sub(r"[^a-zA-Z0-9]+", "-", s or "stream").strip("-").lower()
    return s[:n] or "stream"


def ytdlp_json(url, cookies=None, extra=()):
    r = run(YTDLP + cookie_args(cookies) + list(extra) + ["-J", url])
    if r.returncode != 0:
        raise RuntimeError(r.stderr.strip().splitlines()[-1] if r.stderr.strip() else "yt-dlp failed")
    return json.loads(r.stdout)


# ---------------------------------------------------------------- discover
def load_env():
    env = {}
    f = SKILL / ".env"
    if f.exists():
        for line in f.read_text(encoding="utf-8").splitlines():
            if "=" in line and not line.strip().startswith("#"):
                k, v = line.split("=", 1)
                env[k.strip()] = v.strip().strip('"')
    return {**env, **os.environ}


def helix(path, cid, token):
    req = urllib.request.Request(f"https://api.twitch.tv/helix/{path}",
                                 headers={"Client-ID": cid, "Authorization": f"Bearer {token}"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read())


def discover_twitch(limit):
    """Official Twitch API. Needs a free Twitch dev app (dev.twitch.tv/console):
    TWITCH_CLIENT_ID + TWITCH_CLIENT_SECRET in the skill's .env. Skipped without them."""
    env = load_env()
    cid, sec = env.get("TWITCH_CLIENT_ID"), env.get("TWITCH_CLIENT_SECRET")
    if not (cid and sec):
        log("  twitch: skipped (add TWITCH_CLIENT_ID / TWITCH_CLIENT_SECRET to .env to include Twitch)")
        return []
    out = []
    try:
        body = f"client_id={cid}&client_secret={sec}&grant_type=client_credentials".encode()
        with urllib.request.urlopen(urllib.request.Request("https://id.twitch.tv/oauth2/token", data=body), timeout=20) as r:
            tok = json.loads(r.read())["access_token"]
        games = helix("games?name=Grand%20Theft%20Auto%20VI", cid, tok).get("data") or []
        streams = helix(f"streams?game_id={games[0]['id']}&first=20", cid, tok).get("data", []) if games else []
        for st in streams[: limit * 2]:
            vids = helix(f"videos?user_id={st['user_id']}&type=archive&first=1", cid, tok).get("data") or []
            if vids:
                out.append({"platform": "twitch", "streamer": st["user_name"], "title": st["title"],
                            "viewers": st["viewer_count"], "live_now": True, "url": vids[0]["url"]})
    except Exception as e:
        log(f"  twitch: skipped ({e})")
    return out


def discover_youtube(limit):
    """Finished GTA 6 streams from today / this week (clippable now) + what's live right now."""
    out, seen = [], set()
    searches = [("GTA+6+stream", "EgIIAg%3D%3D"), ("GTA+6+live", "EgIIAg%3D%3D"),
                ("GTA+6+stream", "EgIIAw%3D%3D"), ("GTA+6", "EgJAAQ%3D%3D")]
    for q, sp in searches:
        try:
            pl = ytdlp_json(f"https://www.youtube.com/results?search_query={q}&sp={sp}",
                            extra=["--flat-playlist", "--playlist-end", "40"])
        except Exception as e:
            log(f"  youtube search skipped: {e}")
            continue
        for e in pl.get("entries") or []:
            if not e or e.get("id") in seen or not GTA_RE.search(e.get("title") or ""):
                continue
            live = e.get("live_status") == "is_live"
            if not live and (e.get("duration") or 0) < 40 * 60:  # regular videos aren't streams
                continue
            seen.add(e["id"])
            out.append({"platform": "youtube", "streamer": e.get("channel") or e.get("uploader") or "",
                        "title": e.get("title", ""), "live_now": live,
                        "viewers": (e.get("concurrent_view_count") or 0) * 20 if live else (e.get("view_count") or 0),
                        "length": hms(e.get("duration") or 0), "url": f"https://www.youtube.com/watch?v={e['id']}"})
    return out


def cmd_discover(a):
    log("Finding today's biggest GTA 6 streams...")
    with cf.ThreadPoolExecutor(2) as ex:
        tw, yt = ex.submit(discover_twitch, a.limit), ex.submit(discover_youtube, a.limit)
        streams = tw.result() + yt.result()
    # clippable first (finished YouTube replays + Twitch archives), YouTube still-live last
    streams.sort(key=lambda s: (s["platform"] == "youtube" and s["live_now"], -s["viewers"]))
    seen, picked = set(), []
    for s in streams:
        k = s["streamer"].lower()
        if k not in seen:
            seen.add(k)
            picked.append(s)
    picked = picked[: a.limit]
    RUNS.mkdir(parents=True, exist_ok=True)
    (RUNS / f"discover-{dt.date.today()}.json").write_text(json.dumps(picked, indent=2), encoding="utf-8")
    for i, s in enumerate(picked, 1):
        tag = "LIVE NOW, clip after it ends" if s["platform"] == "youtube" and s["live_now"] else s.get("length", "archive")
        log(f"{i}. [{s['platform']}] {s['streamer']} ({tag}) {s['title'][:80]}\n   {s['url']}")
    if not picked:
        log("Nothing found. Paste stream links instead.")


# ---------------------------------------------------------------- prep (steps 1 + 2)
def loud_moments(wav):
    """Per-second RMS, flag seconds well above the local baseline (yelling / losing it)."""
    r = run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav), "-af",
             "asetnsamples=n=16000,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
             "-f", "null", "-"])
    vals = []
    for m in re.finditer(r"RMS_level=(-?[\d.]+|-inf)", r.stdout):
        v = m.group(1)
        vals.append(-90.0 if v == "-inf" else float(v))
    events = []
    if not vals:
        return events, vals
    W = 90
    for i, v in enumerate(vals):
        if v < -32:
            continue
        lo, hi = max(0, i - W), min(len(vals), i + W)
        base = statistics.median(vals[lo:hi])
        if v - base >= 9:
            events.append((i, round(v - base, 1)))
    # merge consecutive seconds into events
    merged = []
    for t, d in events:
        if merged and t - merged[-1]["end"] <= 2:
            merged[-1]["end"] = t
            merged[-1]["db"] = max(merged[-1]["db"], d)
        else:
            merged.append({"start": t, "end": t, "db": d})
    return merged, vals


def chat_spikes(chat_file):
    """YouTube replay chat: messages per 10 s vs the local baseline."""
    if not chat_file or not Path(chat_file).exists():
        return []
    times = []
    with open(chat_file, encoding="utf-8", errors="replace") as f:
        for line in f:
            try:
                ms = json.loads(line)["replayChatItemAction"]["videoOffsetTimeMsec"]
                times.append(int(ms) / 1000)
            except Exception:
                pass
    if len(times) < 50:
        return []
    nb = int(max(times) // 10) + 1
    bins = [0] * nb
    for t in times:
        if t >= 0:
            bins[int(t // 10)] += 1
    out = []
    for i, c in enumerate(bins):
        lo, hi = max(0, i - 30), min(nb, i + 30)
        base = max(1.0, statistics.median(bins[lo:hi]))
        if c >= 8 and c / base >= 2.5:
            out.append({"start": i * 10, "end": i * 10 + 10, "x": round(c / base, 1), "msgs": c})
    return out


_FW, _FW_LOCK = None, threading.Lock()


def whisper_model():
    """faster-whisper (CTranslate2), CPU int8. Loaded once per process, shared by threads."""
    global _FW
    with _FW_LOCK:
        if _FW is None:
            from faster_whisper import WhisperModel
            _FW = WhisperModel(CFG.get("whisper_model", "small.en"), device=os.environ.get("GTA6_WHISPER_DEVICE", "cpu"),
                               compute_type=os.environ.get("GTA6_WHISPER_COMPUTE", "int8"), num_workers=2,
                               download_root=CFG.get("whisper_dir"))
    return _FW


def transcribe(wav, out_base=None, words=False):
    """Speech -> text on this PC. words=True returns one entry per word (for the captions)."""
    try:
        import wave
        import numpy as np
        with wave.open(str(wav), "rb") as wf:  # our wavs are always 16 kHz mono 16-bit (ffmpeg -ac 1 -ar 16000)
            pcm = np.frombuffer(wf.readframes(wf.getnframes()), np.int16).astype(np.float32) / 32768.0
        if pcm.size < 1600:
            return []
        it, _ = whisper_model().transcribe(pcm, language="en", beam_size=1 if not words else 5,
                                           word_timestamps=words, vad_filter=True,
                                           condition_on_previous_text=False)
        segs = []
        for s in it:
            if words:
                for w in s.words or []:
                    if w.word.strip():
                        segs.append({"start": w.start, "end": w.end, "text": w.word.strip()})
            elif s.text.strip():
                segs.append({"start": s.start, "end": s.end, "text": s.text.strip()})
        return segs
    except Exception as e:
        raise RuntimeError(f"whisper failed: {e}")


def prep_one(url, cookies, force=False):
    t0 = time.time()
    meta = ytdlp_json(url, cookies, ["--no-playlist"])
    if meta.get("live_status") == "is_live" and meta.get("extractor_key", "").lower().startswith("youtube"):
        return {"url": url, "error": "still live on YouTube: clip it once the replay is up (Twitch archives work while live)"}
    streamer = meta.get("uploader") or meta.get("channel") or "streamer"
    rid = f"{dt.date.today()}-{slug(streamer, 24)}-{slug(str(meta.get('id')), 16)}"
    rd = RUNS / rid
    (rd / "chunks").mkdir(parents=True, exist_ok=True)
    (rd / "picks").mkdir(exist_ok=True)
    info = {"url": url, "webpage_url": meta.get("webpage_url") or url, "id": meta.get("id"),
            "title": meta.get("title"), "streamer": streamer, "platform": meta.get("extractor_key"),
            "duration": meta.get("duration"), "cookies": cookies}
    (rd / "stream.json").write_text(json.dumps(info, indent=2), encoding="utf-8")
    if (rd / "transcript.json").exists() and not force:
        log(f"[{streamer}] already prepped -> {rd}")
        return {"run": str(rd), "streamer": streamer, "cached": True}

    log(f"[{streamer}] 1/2 downloading audio only ({hms(meta.get('duration') or 0)} stream)")
    is_yt = "youtube" in (meta.get("extractor_key") or "").lower()
    with cf.ThreadPoolExecutor(2) as ex:
        fa = ex.submit(run, YTDLP + cookie_args(cookies) + ["--no-playlist", "-f", "bestaudio/audio_only/worst",
                                                             "-o", str(rd / "audio.%(ext)s"), url])
        fc = ex.submit(run, YTDLP + cookie_args(cookies) + ["--no-playlist", "--skip-download", "--write-subs",
                                                             "--sub-langs", "live_chat", "-o", str(rd / "chat"), url]) if is_yt else None
        ra = fa.result()
        if fc:
            fc.result()
    src = next((p for p in rd.glob("audio.*") if p.suffix not in (".part", ".ytdl", ".wav")), None)
    if not src:  # Twitch highlights / edited VODs break yt-dlp's own HLS downloader: retry through ffmpeg
        for p in rd.glob("audio.*"):
            p.unlink(missing_ok=True)
        ra = run(YTDLP + cookie_args(cookies) + ["--no-playlist", "--downloader", "m3u8:ffmpeg", "-f",
                                                 "bestaudio/audio_only/worst", "-o", str(rd / "audio.%(ext)s"), url])
        src = next((p for p in rd.glob("audio.*") if p.suffix not in (".part", ".ytdl", ".wav")), None)
    if not src:
        raise RuntimeError(f"audio download failed: {ra.stderr[-300:]}")
    wav = rd / "audio.wav"
    run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(src), "-ac", "1", "-ar", "16000", str(wav)])
    src.unlink(missing_ok=True)
    t_dl = time.time()

    log(f"[{streamer}] 2/2 transcribing on this PC + scanning for loud moments and chat spikes")
    with cf.ThreadPoolExecutor(2) as ex:
        fs = ex.submit(transcribe, wav, rd / "whisper")
        fl = ex.submit(loud_moments, wav)
        segs = fs.result()
        loud, _ = fl.result()
    chat_file = next(iter(rd.glob("chat*.live_chat.json")), None)
    chat = chat_spikes(chat_file)
    wav.unlink(missing_ok=True)
    (rd / "whisper.json").unlink(missing_ok=True)
    (rd / "transcript.json").write_text(json.dumps(segs), encoding="utf-8")
    (rd / "signals.json").write_text(json.dumps({"loud": loud, "chat": chat}, indent=1), encoding="utf-8")

    # ---- 12-minute chunks with signal markers inline
    dur = meta.get("duration") or (segs[-1]["end"] if segs else 0)
    n = max(1, math.ceil(dur / CHUNK_SEC))
    for ci in range(n):
        a, b = ci * CHUNK_SEC, (ci + 1) * CHUNK_SEC
        lines = [f"# {streamer}: {info['title']}", f"Chunk {ci + 1}/{n}  ({hms(a)} to {hms(b)})",
                 "Markers: LOUD(+dB over normal) = streamer got loud. CHAT xN = chat moving N times faster than normal.", ""]
        for s in segs:
            if s["end"] <= a or s["start"] >= b:
                continue
            tags = []
            for e in loud:
                if e["start"] <= s["end"] and e["end"] + 1 >= s["start"]:
                    tags.append(f"LOUD(+{e['db']:.0f}dB)")
                    break
            for e in chat:  # chat reacts a few seconds late
                if e["start"] - 15 <= s["end"] and e["end"] >= s["start"]:
                    tags.append(f"CHAT x{e['x']}")
                    break
            lines.append(f"[{hms(s['start'])}] {s['text']}" + (f"   <<{' '.join(tags)}>>" if tags else ""))
        (rd / "chunks" / f"chunk_{ci + 1:02d}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
    timing = {"prep_started": t0, "download_sec": round(t_dl - t0), "analyse_sec": round(time.time() - t_dl),
              "chunks": n, "segments": len(segs), "loud_events": len(loud), "chat_spikes": len(chat)}
    (rd / "timing.json").write_text(json.dumps(timing, indent=1), encoding="utf-8")
    log(f"[{streamer}] ready: {n} chunks, {len(loud)} loud moments, {len(chat)} chat spikes "
        f"({round(time.time() - t0)}s) -> {rd}")
    return {"run": str(rd), "streamer": streamer, "chunks": n}


def cmd_prep(a):
    RUNS.mkdir(parents=True, exist_ok=True)
    results = []
    with cf.ThreadPoolExecutor(a.jobs) as ex:
        futs = {ex.submit(prep_one, u, a.cookies, a.force): u for u in a.urls}
        for f in cf.as_completed(futs):
            try:
                results.append(f.result())
            except Exception as e:
                results.append({"url": futs[f], "error": str(e)})
                log(f"FAILED {futs[f]}: {e}")
    log("\nRUNS:")
    for r in results:
        log(f"  {r.get('run') or ''}  {r.get('error') or ''}")
    if results and all(r.get("error") for r in results):
        sys.exit(1)


# ---------------------------------------------------------------- status
def cmd_status(a):
    rd = Path(a.run)
    chunks = sorted((rd / "chunks").glob("chunk_*.md"))
    picked = {p.stem for p in (rd / "picks").glob("chunk_*.json")}
    todo = [c.name for c in chunks if c.stem not in picked]
    cands = sum(len(json.loads(p.read_text(encoding="utf-8"))) for p in (rd / "picks").glob("chunk_*.json"))
    log(json.dumps({"run": str(rd), "chunks": len(chunks), "picked_chunks": len(picked), "candidates": cands,
                    "chunks_left": todo, "clips": sorted(x.name for x in (rd / "clips").glob("*.mp4"))
                    if (rd / "clips").exists() else []}, indent=1))


# ---------------------------------------------------------------- render (step 4)
def select(rd, top, min_score):
    segs = json.loads((rd / "transcript.json").read_text(encoding="utf-8"))
    cands = []
    for p in sorted((rd / "picks").glob("chunk_*.json")):
        try:
            for c in json.loads(p.read_text(encoding="utf-8")):
                c["_s"], c["_e"] = parse_ts(c["start"]), parse_ts(c["end"])
                cands.append(c)
        except Exception as e:
            log(f"  bad pick file {p.name}: {e}")
    total = len(cands)
    ok = []
    for c in sorted(cands, key=lambda c: -float(c.get("score", 0))):
        if float(c.get("score", 0)) < min_score:
            continue
        # snap to sentence boundaries so clips don't start/end mid-word
        st = max([s["start"] for s in segs if s["start"] <= c["_s"] + 0.5] or [c["_s"]])
        en = min([s["end"] for s in segs if s["end"] >= c["_e"] - 0.5] or [c["_e"]])
        if en - st > 60:  # user's rule: clips are 30-60 s
            en = st + 60
        # user 2026-11-30: a strong pick (score 8+) marked "short": true may be 20-30 s (e.g. the screen cuts away)
        floor = 20 if c.get("short") and float(c.get("score", 0)) >= 8 else 30
        if en - st < floor:
            en = st + floor
        if en - st < 12:
            continue
        if any(not (en + 20 < o["_s"] or st > o["_e"] + 20) for o in ok):
            continue
        c["_s"], c["_e"] = max(0, st - 0.25), en + 0.4
        ok.append(c)
        if len(ok) >= top:
            break
    return ok, total


def find_facecam(video, W, H):
    """Sample frames, find a face that sits in the same small spot (a facecam overlay),
    then find the overlay box edges from static straight lines around it."""
    import cv2
    import numpy as np
    cv2.setLogLevel(0) if hasattr(cv2, "setLogLevel") else None
    cap = cv2.VideoCapture(str(video))
    nfr = int(cap.get(cv2.CAP_PROP_FRAME_COUNT)) or 300
    det = None
    ym = CFG.get("yunet_model")
    if ym and Path(ym).exists():
        det = cv2.FaceDetectorYN.create(ym, "", (W, H), 0.75, 0.3, 50)
    haar = None
    if det is None and hasattr(cv2, "CascadeClassifier"):
        haar = cv2.CascadeClassifier(cv2.data.haarcascades + "haarcascade_frontalface_default.xml")
    faces, grads = [], []
    for i in range(12):
        cap.set(cv2.CAP_PROP_POS_FRAMES, int(nfr * (i + 0.5) / 12))
        ok, fr = cap.read()
        if not ok:
            continue
        g = cv2.cvtColor(fr, cv2.COLOR_BGR2GRAY)
        grads.append((np.abs(cv2.Sobel(g, cv2.CV_32F, 1, 0)), np.abs(cv2.Sobel(g, cv2.CV_32F, 0, 1))))
        found = []
        if det is not None:
            _, res = det.detect(fr)
            if res is not None:
                found = [tuple(map(float, r[:4])) for r in res]
        elif haar is not None:
            found = [tuple(map(float, f)) for f in haar.detectMultiScale(g, 1.1, 6, minSize=(40, 40))]
        faces.append(found)
    cap.release()
    flat = [f for fs in faces for f in fs]
    if not flat:
        return {"mode": "gameplay"}
    # cluster by centre; keep the most persistent cluster
    best, best_n = None, 0
    for f in flat:
        cx, cy = f[0] + f[2] / 2, f[1] + f[3] / 2
        members = [g for g in flat if abs(g[0] + g[2] / 2 - cx) < W * 0.06 and abs(g[1] + g[3] / 2 - cy) < H * 0.08]
        if len(members) > best_n:
            best, best_n = members, len(members)
    if best_n < max(3, len(faces) * 0.4):
        return {"mode": "gameplay"}
    fx = statistics.median(m[0] for m in best); fy = statistics.median(m[1] for m in best)
    fw = statistics.median(m[2] for m in best); fh = statistics.median(m[3] for m in best)
    if fw > W * 0.2:  # face fills the screen: it's a camera view, not an overlay
        return {"mode": "cam", "face": [fx, fy, fw, fh]}

    gx = np.median(np.stack([g[0] for g in grads]), axis=0)  # vertical edges, static over time
    gy = np.median(np.stack([g[1] for g in grads]), axis=0)  # horizontal edges

    def scan(profile, start, stop):
        rng = range(int(start), int(stop), 1 if stop > start else -1)
        vals = [(profile[i], i) for i in rng if 0 <= i < len(profile)]
        if len(vals) < 5:
            return None
        v, i = max(vals)
        return i if v > 3.5 * (statistics.median(x for x, _ in vals) + 1e-3) and v > 6 else None

    y0, y1 = int(max(0, fy - fh * 0.5)), int(min(H, fy + fh * 1.5))
    x0, x1 = int(max(0, fx - fw * 0.5)), int(min(W, fx + fw * 1.5))
    colp = gx[y0:y1].mean(axis=0)
    rowp = gy[:, x0:x1].mean(axis=1)
    L = scan(colp, fx - fw * 0.15, fx - fw * 2.6)
    R = scan(colp, fx + fw * 1.15, fx + fw * 3.6)
    T = scan(rowp, fy - fh * 0.15, fy - fh * 2.2)
    B = scan(rowp, fy + fh * 1.15, fy + fh * 3.2)
    # fallbacks: typical facecam framing around the face
    cw_guess = fw * 3.4
    ch_guess = cw_guess * 0.75
    L = L if L is not None else fx + fw / 2 - cw_guess / 2
    R = R if R is not None else fx + fw / 2 + cw_guess / 2
    T = T if T is not None else fy + fh * 0.45 - ch_guess * 0.45
    B = B if B is not None else fy + fh * 0.45 + ch_guess * 0.55
    L, R = max(0, L + 2), min(W, R - 2)
    T, B = max(0, T + 2), min(H, B - 2)
    if R - L < fw * 1.4 or B - T < fh * 1.4:
        return {"mode": "gameplay"}
    return {"mode": "facecam", "box": [int(L), int(T), int(R - L), int(B - T)], "face": [fx, fy, fw, fh]}


def font(size):
    from PIL import ImageFont
    fonts = Path(os.environ.get("WINDIR", r"C:\\Windows")) / "Fonts"
    for f in (fonts / "ariblk.ttf", fonts / "impact.ttf", fonts / "arialbd.ttf",
              "/System/Library/Fonts/Supplemental/Arial Black.ttf"):
        if Path(f).exists():
            return ImageFont.truetype(f, size)
    return ImageFont.load_default()


EMOJI_RE = re.compile("([\U0001F000-\U0001FAFF\u2600-\u27BF\u2B00-\u2BFF][\uFE0F\u200D\U0001F3FB-\U0001F3FF"
                      "\U0001F000-\U0001FAFF\u2600-\u27BF]*)")


def emoji_font(size):
    from PIL import ImageFont
    f = Path(os.environ.get("WINDIR", r"C:\\Windows")) / "Fonts" / "seguiemj.ttf"
    return ImageFont.truetype(str(f), size) if f.exists() else None


def rich_runs(text):
    """Split text into (piece, is_emoji) runs so emoji can be drawn with the colour emoji font."""
    return [(p, bool(EMOJI_RE.fullmatch(p))) for p in EMOJI_RE.split(text) if p]


def rich_len(draw, text, fnt, efnt):
    return sum(draw.textlength(p, font=(efnt if e and efnt else fnt)) for p, e in rich_runs(text))


def rich_text(draw, cx, cy, text, fnt, efnt, fill, stroke=0, stroke_fill=(0, 0, 0)):
    """Draw text centred on (cx, cy), emoji in colour, everything else in `fnt` (optionally outlined)."""
    x = cx - rich_len(draw, text, fnt, efnt) / 2
    for p, e in rich_runs(text):
        if e and efnt:
            draw.text((x, cy), p, font=efnt, embedded_color=True, anchor="lm")
            x += draw.textlength(p, font=efnt)
        else:
            draw.text((x, cy), p, font=fnt, fill=fill, anchor="lm", stroke_width=stroke, stroke_fill=stroke_fill)
            x += draw.textlength(p, font=fnt)


# On-screen hook look (the user's choice: big, bold colour, no box, made to stop the scroll).
# HOOK_COLOR env var can switch it: "yellow" (default) or "red".
HOOK_COLORS = {"yellow": (255, 222, 0), "red": (255, 45, 45)}


def wrap(draw, text, fnt, maxw, efnt=None):
    lines, cur = [], ""
    for w in text.split():
        t = (cur + " " + w).strip()
        if rich_len(draw, t, fnt, efnt) <= maxw or not cur:
            cur = t
        else:
            lines.append(cur)
            cur = w
    return lines + ([cur] if cur else [])


def caption_frames(words, hook, seam_y, cap_y, dur, outdir):
    """Build one transparent 1080x1920 PNG per caption state + an ffconcat list."""
    from PIL import Image, ImageDraw
    outdir.mkdir(exist_ok=True)
    hf, cf_, hef = font(74), font(84), emoji_font(68)
    hook_fill = HOOK_COLORS.get(os.environ.get("HOOK_COLOR", "yellow"), HOOK_COLORS["yellow"])

    def hook_layer():
        """Big bold hook: coloured text, thick black outline and a soft drop shadow, no box."""
        from PIL import ImageFilter
        im = Image.new("RGBA", (1080, 1920), (0, 0, 0, 0))
        if not hook:
            return im
        d = ImageDraw.Draw(im)
        lines = wrap(d, hook.upper(), hf, 1000, hef)[:3]
        lh = 88
        top = seam_y - lh * len(lines) // 2
        # shadow: the same text in black, offset down and blurred
        sh = Image.new("RGBA", im.size, (0, 0, 0, 0))
        sd = ImageDraw.Draw(sh)
        for i, l in enumerate(lines):
            rich_text(sd, 540, top + 8 + i * lh + lh / 2, l, hf, None, (0, 0, 0, 200), 9, (0, 0, 0, 200))
        im.alpha_composite(sh.filter(ImageFilter.GaussianBlur(7)))
        for i, l in enumerate(lines):
            rich_text(d, 540, top + i * lh + lh / 2, l, hf, hef, hook_fill, 8, (0, 0, 0))
        return im

    hook_img = hook_layer()

    def base():
        return hook_img.copy()

    # group words into 1-3 word chunks
    groups, cur = [], []
    for w in words:
        if cur and (len(cur) >= 3 or w["s"] - cur[-1]["e"] > 0.45 or re.search(r"[.?!,]$", cur[-1]["t"])):
            groups.append(cur)
            cur = []
        cur.append(w)
    if cur:
        groups.append(cur)

    states = []  # (t0, t1, group, active_idx)
    for g in groups:
        for i, w in enumerate(g):
            t1 = g[i + 1]["s"] if i + 1 < len(g) else w["e"]
            states.append((w["s"], max(t1, w["s"] + 0.08), g, i))
    timeline, t, k = [], 0.0, 0
    blank = outdir / "blank.png"
    base().save(blank)
    for t0, t1, g, ai in states:
        if t0 > t + 0.02:
            timeline.append((blank, t0 - t))
        im = base()
        d = ImageDraw.Draw(im)
        text = [w["t"].upper() for w in g]
        widths = [d.textlength(x, font=cf_) for x in text]
        space = d.textlength(" ", font=cf_)
        total = sum(widths) + space * (len(text) - 1)
        scale_font = cf_
        if total > 1000:
            scale_font = font(int(84 * 1000 / total))
            widths = [d.textlength(x, font=scale_font) for x in text]
            space = d.textlength(" ", font=scale_font)
            total = sum(widths) + space * (len(text) - 1)
        x = 540 - total / 2
        for j, (word, wd) in enumerate(zip(text, widths)):
            d.text((x, cap_y), word, font=scale_font, anchor="lm",
                   fill=(255, 221, 0) if j == ai else (255, 255, 255), stroke_width=7, stroke_fill=(0, 0, 0))
            x += wd + space
        p = outdir / f"c{k:04d}.png"
        im.save(p)
        k += 1
        start = max(t, t0)
        timeline.append((p, max(0.04, t1 - start)))
        t = start + max(0.04, t1 - start)
    if t < dur:
        timeline.append((blank, dur - t))
    lst = outdir / "list.ffconcat"
    body = ["ffconcat version 1.0"]
    for p, d_ in timeline:
        body += [f"file '{p.name}'", f"duration {d_:.3f}"]
    body.append(f"file '{timeline[-1][0].name}'")
    lst.write_text("\n".join(body) + "\n", encoding="utf-8")
    return lst


def clip_words(src, ss, dur, work):
    wav = work / "w.wav"
    run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{ss:.2f}", "-t", f"{dur:.2f}", "-i", str(src),
         "-ac", "1", "-ar", "16000", str(wav)])
    segs = transcribe(wav, work / "words", words=True)
    words = []
    for s in segs:
        t = s["text"].strip()
        if not t or re.fullmatch(r"\[.*\]|\(.*\)", t):
            continue
        if re.fullmatch(r"[^\w]+", t) and words:
            words[-1]["t"] += t
            continue
        words.append({"t": t, "s": s["start"], "e": s["end"]})
    wav.unlink(missing_ok=True)
    return words


SYNC_TOLERANCE = 0.045  # seconds; about one frame at 30 fps. Anything worse is not a usable clip.


def verify_sync(src, out, seek, vchain, dur, expect):
    """Measure what the viewer actually gets: does the clip's picture line up with its sound?

    The clip's SOUND is matched against the source audio (cross-correlation), and the clip's PICTURE
    (rebuilt with the exact same timing filters, minus the layout) is matched frame-by-frame against
    the source frames with their real timestamps. Both land somewhere on the source timeline; the
    difference is the A/V offset. Returns (offset, audio_at, video_at), or None if the picture was too
    static to match reliably (e.g. a paused menu)."""
    import numpy as np
    sr, span = 8000, min(dur, 25.0)
    win = expect + span + 6
    seek_args = ["-ss", f"{seek:.3f}", "-t", f"{win:.3f}", "-i", str(src)]

    def pcm(args):
        r = subprocess.run(["ffmpeg", "-v", "error", *args, "-vn", "-ac", "1", "-ar", str(sr),
                            "-af", "aresample=async=1:first_pts=0", "-f", "s16le", "-"],
                           capture_output=True, creationflags=NO_WINDOW)
        return np.frombuffer(r.stdout, np.int16).astype(np.float32)

    def gray(args, vf, with_pts):
        r = subprocess.run(["ffmpeg", "-v", "info", "-hide_banner", *args, "-map", "0:v:0", "-vf",
                            vf + ",scale=64:36:flags=area,format=gray" + (",showinfo" if with_pts else ""),
                            "-fps_mode", "passthrough", "-f", "rawvideo", "-"],
                           capture_output=True, creationflags=NO_WINDOW)
        fr = np.frombuffer(r.stdout, np.uint8).reshape(-1, 36, 64).astype(np.float32)
        fr = fr - fr.mean(axis=(1, 2), keepdims=True)
        pts = [float(x) for x in re.findall(rb"pts_time:([-\d.]+)", r.stderr)] if with_pts else None
        return fr, pts

    src_a = pcm(seek_args)
    clip_a = pcm(["-i", str(out)])
    src_f, src_t = gray(seek_args, "null", True)
    n = min(len(src_f), len(src_t))
    src_f, src_t = src_f[:n], np.array(src_t[:n])
    probe, _ = gray(["-ss", f"{seek:.3f}", "-i", str(src), "-t", f"{expect + span + 1:.3f}"], vchain, False)
    if len(src_a) < sr * 4 or len(clip_a) < sr * 4 or n < 30 or len(probe) < 60:
        return None
    # sound: where does clip t=1..7 s sit in the source?
    seg = clip_a[sr: sr * 7]
    m = len(src_a) + len(seg)
    corr = np.fft.irfft(np.fft.rfft(src_a, m) * np.conj(np.fft.rfft(seg, m)), m)[: len(src_a) - len(seg)]
    audio_at = int(np.argmax(corr)) / sr - 1.0
    # picture: where do clip frames sit in the source? keep only unambiguous matches
    est = []
    for t in np.arange(1.5, span - 0.5, 0.5):
        k = int(round(t * 30))
        if k >= len(probe):
            break
        d = ((src_f - probe[k]) ** 2).mean(axis=(1, 2))
        j = int(np.argmin(d))
        far = np.abs(src_t - src_t[j]) > 0.15
        if far.any() and d[far].min() > 1.5 * d[j] + 1e-3:
            est.append(src_t[j] - t)
    if len(est) < 4:
        return None
    video_at = float(np.median(est))
    return video_at - audio_at, audio_at, video_at


def loud_peaks(src, start, dur, n=2, gap=6.0):
    """Clip-relative seconds of the n loudest reaction spikes (for punch-in zooms). Only spikes clearly
    above the clip's normal level (~+8 dB) count, at least `gap` s apart."""
    import numpy as np
    sr, hop = 8000, 0.25
    r = subprocess.run(["ffmpeg", "-v", "error", "-ss", f"{start:.3f}", "-t", f"{dur:.3f}", "-i", str(src), "-vn",
                        "-ac", "1", "-ar", str(sr), "-f", "s16le", "-"], capture_output=True, creationflags=NO_WINDOW)
    a = np.frombuffer(r.stdout, np.int16).astype(np.float32)
    k = int(sr * hop)
    if len(a) < k * 8:
        return []
    rms = np.sqrt((a[: len(a) // k * k].reshape(-1, k) ** 2).mean(axis=1)) + 1e-6
    floor = float(np.median(rms))
    out = []
    for i in np.argsort(-rms):
        t = i * hop
        if rms[i] < floor * 2.5 or len(out) >= n:
            break
        if 1.0 <= t <= dur - 2.5 and all(abs(t - p) >= gap for p in out):
            out.append(float(t))
    return sorted(out)


def credit_tag(info):
    """Small on-screen source credit, e.g. 'twitch.tv/caseoh_' (user 2026-11-27, copied from a working clip
    channel that shows 'KICK kick.com/<streamer>' on every Short): credits the streamer, fits clipping programs."""
    url = str(info.get("webpage_url") or info.get("url") or "")
    m = re.search(r"(twitch\.tv|kick\.com|youtube\.com)/(@?[\w.-]+)", url)
    if not m or m.group(2) in ("videos", "watch"):
        name = str(info.get("streamer") or "").strip()
        if not name:
            return ""
        text = f"twitch.tv/{name.lower()}"
    else:
        text = f"{m.group(1)}/{m.group(2)}"
    text = text.replace(":", r"\:").replace("'", "")
    font = "C\\:/Windows/Fonts/arialbd.ttf" if os.name == "nt" else "DejaVuSans-Bold"
    return (f",drawtext=fontfile='{font}':text='{text}':fontsize=34:fontcolor=white:borderw=3:bordercolor=black"
            f":x=28:y=h-72")


def punch_in(peaks, w, h, z=1.18):
    """zoompan that snaps to z for ~2 s at each peak (meme-style reaction zoom), else 1x."""
    if not peaks:
        return ""
    on = "+".join(f"between(it,{max(0, p - 0.15):.2f},{p + 1.85:.2f})" for p in peaks)
    return (f",zoompan=z='if({on},{z},1)':x='iw/2-(iw/zoom/2)':y='ih/2-(ih/zoom/2)'"
            f":d=1:s={w}x{h}:fps=30")


VOICE_DIR = Path.home() / "GTA6-Clips" / "voice"
VOICE_ALIASES = {"caseoh_": "caseoh", "queso": "caseoh", "zackrawrr": "asmongold", "jinxie": "jynxzi"}


def voice_files(streamer):
    """The user's own intro lines for this streamer: GTA6-Clips/voice/<streamer>/*.(wav|mp3|m4a|ogg)."""
    key = str(streamer or "").lower()
    key = VOICE_ALIASES.get(key, key.rstrip("_"))
    d = VOICE_DIR / key
    return sorted(p for p in d.glob("*") if p.suffix.lower() in (".wav", ".mp3", ".m4a", ".ogg", ".aac", ".flac")) \
        if d.is_dir() else []


def add_voiceover(out, streamer, n):
    """Mix the user's intro line over the first seconds of a finished, sync-verified clip. The stream sound
    dips under the voice and comes back after; the picture is copied untouched, so A/V sync stays verified.
    Several recordings per streamer are rotated by clip number."""
    if (VOICE_DIR / "OFF").exists():  # user turned voiceovers off 2026-11-27; recordings kept for later
        return None
    files = voice_files(streamer)
    if not files:
        return None
    vo = files[(n - 1) % len(files)]
    vdur = float(run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", str(vo)])
                 .stdout.strip() or 0)
    if not 0.3 < vdur < 8:
        log(f"  voiceover skipped: {vo.name} is {vdur:.1f}s (keep intro lines under 8 s)")
        return None
    end = 0.15 + vdur + 0.25
    tmp = out.with_name(out.stem + ".vo.mp4")
    r = run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(out), "-i", str(vo), "-filter_complex",
             f"[0:a]volume='if(lt(t,{end:.2f}),0.28,1)':eval=frame[bg];"
             "[1:a]aformat=sample_rates=48000:channel_layouts=stereo,loudnorm=I=-14:TP=-1.5,adelay=150|150[v];"
             "[bg][v]amix=inputs=2:duration=first:dropout_transition=0:normalize=0,alimiter=limit=0.95[a]",
             "-map", "0:v", "-map", "[a]", "-c:v", "copy", "-c:a", "aac", "-b:a", "160k",
             "-movflags", "+faststart", str(tmp)])
    if r.returncode != 0 or not tmp.exists():
        log(f"  voiceover failed, clip kept without it: {r.stderr[-200:]}")
        tmp.unlink(missing_ok=True)
        return None
    tmp.replace(out)
    log(f"  voiceover: {vo.name} ({vdur:.1f}s) over the start")
    return vo.name


def render_one(rd, info, c, n, cookies, keep, local_src=None, src_start=None):
    """local_src/src_start: a file already on disk that starts at stream time src_start
    (the live clipper cuts from its buffer instead of downloading)."""
    clips = rd / "clips"
    clips.mkdir(exist_ok=True)
    work = rd / f"work_{n:02d}"
    work.mkdir(exist_ok=True)
    pad = 3.0
    a, b = max(0, c["_s"] - pad), c["_e"] + 1
    if local_src is not None:
        a = src_start
    src = Path(local_src) if local_src is not None else next(work.glob("src.*"), None)
    if not src:
        r = run(YTDLP + cookie_args(cookies) + ["--no-playlist", "-f",
                "bv*[height<=1080][fps<=60]+ba/b[height<=1080]/bv*+ba/b", "--download-sections", f"*{a:.1f}-{b:.1f}",
                "--merge-output-format", "mp4", "-o", str(work / "src.%(ext)s"), info["webpage_url"]])
        src = next((p for p in work.glob("src.*") if p.suffix in (".mp4", ".mkv", ".webm")), None)
        if not src:
            raise RuntimeError("section download failed: " + r.stderr[-300:])
    pr = json.loads(run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                         "stream=width,height:format=duration", "-of", "json", str(src)]).stdout)
    W, H = pr["streams"][0]["width"], pr["streams"][0]["height"]
    sdur = float(pr["format"]["duration"])
    ss = min(c["_s"] - a, max(0, sdur - 5))
    dur = min(c["_e"] - c["_s"], sdur - ss)

    boxes = json.loads((SKILL / "facecam_boxes.json").read_text(encoding="utf-8")) \
        if (SKILL / "facecam_boxes.json").exists() else {}
    fixed = c.get("facecam_box") or boxes.get(str(info.get("streamer", "")).lower())
    if fixed and c.get("layout") != "gameplay":
        # known cam position for this streamer: more reliable than the face finder for cut-out cams
        fl, ft, fw_, fh_ = fixed
        fc = {"mode": "facecam", "box": (int(fl * W) // 2 * 2, int(ft * H) // 2 * 2,
                                         int(fw_ * W) // 2 * 2, int(fh_ * H) // 2 * 2)}
    else:
        fc = find_facecam(src, W, H)
    forced = c.get("layout")  # per-pick override when the detector gets it wrong (scene switches mid-clip)
    if forced == "gameplay" or (forced == "cam" and "face" not in fc):
        fc = {"mode": "gameplay"}
    elif forced == "cam":
        fc = {"mode": "cam", "face": fc["face"]}
    words = clip_words(src, ss, dur, work)
    if fc["mode"] == "facecam":
        L, T, cw, ch = fc["box"]
        top_h = int(min(960, max(560, 1080 * ch / cw)))
        top_h -= top_h % 2
        bot_h = 1920 - top_h
        gw, gh = H * 1080 / bot_h, H
        if gw > W:
            gw, gh = W, W * bot_h / 1080
        gx, gy = (W - gw) / 2, (H - gh) / 2
        if os.environ.get("FACECAM_FIT") == "1":  # whole cam visible (zoomed out) over a blurred fill, sharpened
            zf = float(os.environ.get("FACECAM_ZOOM", "0.9"))
            fw_, fh_ = int(1080 * zf) // 2 * 2, int(top_h * zf) // 2 * 2
            topf = (f"[a]crop={cw}:{ch}:{L}:{T},split[ca][cb];"
                    f"[ca]scale=1080:{top_h}:force_original_aspect_ratio=increase,crop=1080:{top_h},boxblur=24:2,eq=brightness=-0.12[cbg];"
                    f"[cb]scale={fw_}:{fh_}:force_original_aspect_ratio=decrease:flags=lanczos,unsharp=5:5:0.7[cfg];"
                    f"[cbg][cfg]overlay=(W-w)/2:(H-h)/2[top];")
        else:
            topf = f"[a]crop={cw}:{ch}:{L}:{T},scale=1080:{top_h}:force_original_aspect_ratio=increase,crop=1080:{top_h}[top];"
        vf = (f"[0:v]setpts=PTS-STARTPTS,fps=30,scale={W}:{H},split[a][b];" + topf +
              f"[b]crop={int(gw)}:{int(gh)}:{int(gx)}:{int(gy)},scale=1080:{bot_h}[bot];[top][bot]vstack[base]")
        seam, cap_y = top_h, top_h + int(bot_h * 0.58)
    elif fc["mode"] == "cam":
        fx, fy, fw, fh = fc["face"]
        cw = min(W, H * 9 / 16)
        cx = min(max(0, fx + fw / 2 - cw / 2), W - cw)
        vf = f"[0:v]setpts=PTS-STARTPTS,fps=30,scale={W}:{H},crop={int(cw)}:{H}:{int(cx)}:0,scale=1080:1920[base]"
        seam, cap_y = 300, 1380
    else:  # no facecam: full frame in the middle over a blurred fill
        vf = ("[0:v]setpts=PTS-STARTPTS,fps=30,split[a][b];[a]scale=1080:1920:force_original_aspect_ratio=increase,crop=1080:1920,"
              "boxblur=30:3,eq=brightness=-0.15[bg];[b]scale=1080:-2[fg];[bg][fg]overlay=0:(H-h)/2[base]")
        seam, cap_y = 560, 1420
    # censor: [[from, to], ...] seconds of the clip whose GAMEPLAY gets a heavy blur (e.g. NPC nudity).
    # Facecam, hook and captions stay sharp (they're drawn on top / kept out of the blurred panel).
    if c.get("censor"):
        when = "+".join(f"between(t,{float(x):.2f},{float(y):.2f})" for x, y in c["censor"])
        blur = f"boxblur=luma_radius=40:luma_power=4:chroma_radius=20:chroma_power=4:enable='{when}'"
        if fc["mode"] == "facecam":
            vf = vf.replace(f"scale=1080:{bot_h}[bot]", f"scale=1080:{bot_h},{blur}[bot]", 1)
        else:
            vf = vf[: vf.rindex("[base]")] + f",{blur}[base]"
    # Own editing on top of the stream footage (user, 2026-11-27: less "near-identical re-upload"):
    # punch-in zooms on the streamer at the loudest reactions + a progress bar (added at the overlay step).
    if c.get("edits", True):
        try:
            peaks = loud_peaks(src, ss, dur)
        except Exception as e:
            peaks = []
            log(f"  punch-in skipped: {e}")
        if peaks:
            if fc["mode"] == "facecam":
                vf = vf.replace(f"crop=1080:{top_h}[top];", f"crop=1080:{top_h}{punch_in(peaks, 1080, top_h)}[top];", 1)
                vf = vf.replace("[cbg][cfg]overlay=(W-w)/2:(H-h)/2[top];",
                                f"[cbg][cfg]overlay=(W-w)/2:(H-h)/2{punch_in(peaks, 1080, top_h)}[top];", 1)
            else:
                vf = vf[: vf.rindex("[base]")] + punch_in(peaks, 1080, 1920) + "[base]"
            log(f"  punch-in zooms at {', '.join(f'{p:.1f}s' for p in peaks)}")
    lst = caption_frames(words, c.get("hook") or c.get("title"), seam, cap_y, dur, work / "cap")
    out = clips / f"clip_{n:02d}_{slug(c.get('title') or c.get('hook'), 40)}.mp4"
    # A/V sync: a fast seek straight to `ss` can land on the NEXT keyframe, so the picture starts up to
    # ~2 s late; zeroing that gap pushes the whole picture ahead of the sound. Instead seek a few seconds
    # early (lands before `ss`), then cut BOTH streams on the same timestamps with trim/atrim, so the
    # picture and sound start on the same instant.
    pre = max(0.0, ss - 6.0)
    off = ss - pre
    vf = vf.replace("[0:v]setpts=PTS-STARTPTS,",
                    f"[0:v]trim=start={off:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,", 1)
    r = run(["ffmpeg", "-y", "-loglevel", "error", "-ss", f"{pre:.3f}", "-i", str(src),
             "-f", "concat", "-safe", "0", "-i", str(lst), "-filter_complex",
             vf + ";[1:v]format=rgba[ov];[base][ov]overlay=0:0:eof_action=repeat:format=auto" +
             (credit_tag(info) if c.get("edits", True) else "") +
             ((f"[cv];color=c=0xffde00:s=1080x10:r=30:d={dur:.3f}[pb];"
               f"[cv][pb]overlay=x='-W+W*t/{max(dur, 1):.3f}':y=H-10:eof_action=pass,format=yuv420p[v];")
              if c.get("edits", True) else ",format=yuv420p[v];") +
             f"[0:a]atrim=start={off:.3f}:duration={dur:.3f},asetpts=PTS-STARTPTS,"
             "loudnorm=I=-14:TP=-1.5:LRA=11,aresample=48000[aout]",
             "-map", "[v]", "-map", "[aout]", "-c:v", "libx264", "-preset", "veryfast", "-crf", "20",
             "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out)])
    if r.returncode != 0:
        raise RuntimeError("render failed: " + r.stderr[-500:])
    # Never hand over an unchecked clip: measure picture vs sound against the source.
    vchain = f"trim=start={off:.3f}:duration={dur:.3f},setpts=PTS-STARTPTS,fps=30"
    try:
        res = verify_sync(src, out, pre, vchain, dur, off)
    except Exception as e:
        res = None
        log(f"  sync check could not run: {e}")
    if res is not None and abs(res[0]) > SYNC_TOLERANCE:
        out.unlink(missing_ok=True)
        raise RuntimeError(f"audio/video out of sync by {res[0]:+.3f} s (picture minus sound): clip deleted")
    sync_note = (f"SYNC: verified, picture vs sound {res[0] * 1000:+.0f} ms" if res is not None
                 else "SYNC: NOT VERIFIED (picture too static to measure): check before posting")
    log(f"  {sync_note}")
    if c.get("edits", True):
        add_voiceover(out, info.get("streamer"), n)
    tags = " ".join(c.get("hashtags") or ["#GTA6", "#GTAVI", "#gta6clips"])
    post = (f"TITLE: {c.get('title', '')}\n\nCAPTION:\n{c.get('caption', '')}\n\n{tags}\n\n"
            f"Source: {info['streamer']}, {info['webpage_url']} at {hms(c['_s'])}\n"
            f"Category: {c.get('category')}  Score: {c.get('score')}  Layout: {fc['mode']}\n{sync_note}\n")
    out.with_suffix(".txt").write_text(post, encoding="utf-8")
    if not keep:
        shutil.rmtree(work, ignore_errors=True)
        if local_src is not None:
            Path(local_src).unlink(missing_ok=True)
    return out, fc["mode"]


def cmd_render(a):
    rd = Path(a.run)
    info = json.loads((rd / "stream.json").read_text(encoding="utf-8"))
    t0 = time.time()
    picks, total = select(rd, a.top, a.min_score)
    log(f"[{info['streamer']}] {total} possible moments -> keeping best {len(picks)}")
    made = []
    for n, c in enumerate(picks, 1):
        try:
            out, mode = render_one(rd, info, c, n, a.cookies or info.get("cookies"), a.keep)
            made.append({"file": str(out), "title": c.get("title"), "score": c.get("score"), "layout": mode,
                         "at": hms(c["_s"]), "len": round(c["_e"] - c["_s"])})
            log(f"  clip {n}: {c.get('title')}  ({hms(c['_s'])}, {round(c['_e'] - c['_s'])}s, {mode}) -> {out.name}")
        except Exception as e:
            log(f"  clip {n} FAILED: {e}")
    tm = json.loads((rd / "timing.json").read_text(encoding="utf-8")) if (rd / "timing.json").exists() else {}
    tm["render_sec"] = round(time.time() - t0)
    tm["total_sec"] = round(time.time() - tm.get("prep_started", t0))
    (rd / "timing.json").write_text(json.dumps(tm, indent=1), encoding="utf-8")
    summary = {"stream": info["title"], "streamer": info["streamer"], "length": hms(info.get("duration") or 0),
               "moments_found": total, "clips": made, "total_time": hms(tm["total_sec"])}
    (rd / "clips" / "summary.json").write_text(json.dumps(summary, indent=1), encoding="utf-8")
    log(f"\n{info['streamer']}: {summary['length']} stream -> {total} moments -> {len(made)} clips "
        f"(total {summary['total_time']}) -> {rd / 'clips'}")


# ---------------------------------------------------------------- main
def main():
    if not (SKILL / ".ready").exists():
        sys.exit("Not set up yet. Run: powershell -NoProfile -ExecutionPolicy Bypass -File scripts\\setup.ps1")
    p = argparse.ArgumentParser()
    sp = p.add_subparsers(dest="cmd", required=True)
    d = sp.add_parser("discover"); d.add_argument("--limit", type=int, default=7)
    pr = sp.add_parser("prep"); pr.add_argument("urls", nargs="+")
    pr.add_argument("--cookies", help="firefox / edge / chrome, or a cookies.txt path (age-restricted YouTube, Kick). On Windows firefox or cookies.txt is the reliable one")
    pr.add_argument("--jobs", type=int, default=2, help="streams processed at once (2 is safe on a 16 GB PC)")
    pr.add_argument("--force", action="store_true")
    s = sp.add_parser("status"); s.add_argument("run")
    r = sp.add_parser("render"); r.add_argument("run")
    r.add_argument("--top", type=int, default=3); r.add_argument("--min-score", type=float, default=7.0)
    r.add_argument("--cookies"); r.add_argument("--keep", action="store_true", help="keep downloaded source sections")
    a = p.parse_args()
    {"discover": cmd_discover, "prep": cmd_prep, "status": cmd_status, "render": cmd_render}[a.cmd](a)


if __name__ == "__main__":
    main()
