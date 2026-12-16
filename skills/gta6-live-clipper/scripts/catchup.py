#!/usr/bin/env python3
"""GTA 6 LIVE Clipper: automatic replay catch-up for recording gaps.

When a live recording loses video (PC asleep, network down), the dashboard watchdog adds an entry to
~/GTA6-Clips/catchup_queue.json and starts this worker. For each pending entry the worker:
  1. waits until the streamer is offline (rotator's watchlist_status.json, matched by channel URL),
  2. finds that stream's Twitch replay (the archive whose start is closest to the recording's start),
  3. runs `gta6clip.py prep <replay>` so the transcript chunks are ready,
  4. marks the entry "ready" and posts a line in the dashboard activity feed.
Reading the chunks and rendering clips stays with the Claude reader (picks rules need judgment).

  python catchup.py          process the queue until nothing is pending, then exit
  python catchup.py status   print the queue
"""
import json, os, subprocess, sys, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import live  # noqa: E402

ROOT = live.RUNS.parent
QUEUE = ROOT / "catchup_queue.json"
STATUS = ROOT / "watchlist_status.json"
ACTIVITY = ROOT / "activity.jsonl"
CLIPPER = Path.home() / ".claude" / "skills" / "gta6-clipper"
PY = CLIPPER / ".venv" / "Scripts" / ("python.exe" if os.name == "nt" else "python")
YTDLP = CLIPPER / ".venv" / "Scripts" / ("yt-dlp.exe" if os.name == "nt" else "yt-dlp")
NOWIN = 0x08000000 if os.name == "nt" else 0  # CREATE_NO_WINDOW
_MUTEX = None


def say(msg):
    print(f"{time.strftime('%H:%M:%S')}  {msg}", flush=True)


def event(streamer, text):
    with open(ACTIVITY, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "streamer": streamer, "kind": "status", "text": text},
                           ensure_ascii=False) + "\n")
    say(f"[{streamer}] {text}")


def load():
    return live.jload(QUEUE, []) or []


def save(q):
    live.jsave(QUEUE, q)


def norm(url):
    return (url or "").rstrip("/").lower()


def is_live(url):
    st = live.jload(STATUS, {}) or {}
    for s in st.get("streamers", []):
        if norm(s.get("url")) == norm(url):
            return s.get("status") not in (None, "offline")
    return False  # not on the watch list any more: treat as offline


def find_replay(url, started_wall):
    """Twitch archive whose start is closest to the recording start; newest archive as a fallback."""
    out = subprocess.run([str(YTDLP), "--flat-playlist", "--playlist-end", "4", "--print", "%(id)s",
                          url.rstrip("/") + "/videos?filter=archives&sort=time"],
                         capture_output=True, text=True, timeout=180, creationflags=NOWIN).stdout
    ids = [l.strip() for l in out.splitlines() if l.strip().startswith("v")]
    if not ids:
        return None
    best, best_d = None, None
    for vid in ids:
        try:
            ts = subprocess.run([str(YTDLP), "--skip-download", "--print", "%(timestamp)s",
                                 f"https://www.twitch.tv/videos/{vid[1:]}"],
                                capture_output=True, text=True, timeout=120, creationflags=NOWIN).stdout.strip()
            d = abs(float(ts) - started_wall)
        except Exception:
            continue
        if best_d is None or d < best_d:
            best, best_d = vid, d
    if best is not None and best_d < 3 * 3600:
        return best
    return ids[0]


def prep(vid):
    p = subprocess.run([str(PY), "-X", "utf8", str(CLIPPER / "scripts" / "gta6clip.py"), "prep",
                        f"https://www.twitch.tv/videos/{vid[1:]}"],
                       capture_output=True, text=True, timeout=6 * 3600, creationflags=NOWIN,
                       cwd=str(CLIPPER / "scripts"))
    run = None
    for line in (p.stdout + p.stderr).splitlines():
        line = line.strip()
        if line.endswith(f"-{vid}") and Path(line).is_dir():  # the RUNS: line, e.g. ...\2026-12-13-caseoh-v2955323009
            run = line
    return run, (p.stdout + p.stderr)[-600:]


def single_instance():
    global _MUTEX
    if os.name != "nt":
        return True
    import ctypes
    k = ctypes.windll.kernel32
    k.CreateMutexW.restype = ctypes.c_void_p
    _MUTEX = k.CreateMutexW(None, False, "Local\\GTA6ClipperCatchup")
    return not (_MUTEX and k.GetLastError() == 183)


def work():
    if not single_instance():
        say("another catch-up worker is running")
        return
    while True:
        q = load()
        pending = [e for e in q if e.get("status") == "pending"]
        if not pending:
            say("queue empty")
            return
        did = False
        for e in pending:
            if is_live(e["url"]):
                continue  # replay is only complete after the stream ends
            name = e.get("streamer", "?")
            vid = find_replay(e["url"], e.get("started_wall") or e.get("gap_start", time.time()))
            if not vid:
                e["tries"] = e.get("tries", 0) + 1
                if e["tries"] >= 6:
                    e["status"] = "failed"
                    event(name, "Catch-up failed: no Twitch replay found (deleted or subscriber-only?)")
                save_entry(e)
                continue
            event(name, f"Catch-up: prepping replay {vid} for the {e.get('gap_min', '?')} min recording gap")
            run, tail = prep(vid)
            e.update(status="ready" if run else "failed", vod=vid, run=run, done=time.time())
            if not run:
                e["error"] = tail
            save_entry(e)
            event(name, f"Catch-up ready: replay {vid} transcribed; Claude reader must read it ({run})" if run
                  else f"Catch-up failed preparing replay {vid}")
            did = True
        if not did:
            time.sleep(180)  # streamer(s) still live: check again in 3 min


def save_entry(e):
    q = load()
    for i, x in enumerate(q):
        if x.get("id") == e.get("id"):
            q[i] = e
    save(q)


if __name__ == "__main__":
    if len(sys.argv) > 1 and sys.argv[1] == "status":
        for e in load():
            print(f"{e.get('status'):8} {e.get('streamer'):14} gap {e.get('gap_min')} min  run={e.get('run')}")
    else:
        work()
