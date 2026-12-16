#!/usr/bin/env python3
"""GTA 6 LIVE Clipper: watch-list rotator.

Keeps up to `max_live` recordings going from a watch list. Every `check_every_min` minutes it asks each
streamer who is not being recorded whether they are live. A free slot goes to the first live streamer in
list order (the list order is the priority). A recording is never cut off to make room: when a stream
ends, its slot goes to the next live streamer at the following check.

  python rotator.py            run forever (started hidden in the background)
  python rotator.py --once     one check, then exit (testing)

Files (in ~/GTA6-Clips):
  watchlist.json         {"max_live": 2, "check_every_min": 3, "streamers": [{"name", "url"}, ...]}
                         edited by Claude; re-read every check, so changes apply without a restart
  watchlist_status.json  what the rotator last saw per streamer (read by the dashboard)
  activity.jsonl         went live / started recording / waiting for a slot / offline events
"""
import argparse, json, os, re, sys, time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import live  # noqa: E402  (shares RUNS, the gta6-clipper engine, pid checks and the hidden daemon spawner)

ROOT = live.RUNS.parent
WATCH = ROOT / "watchlist.json"
STATUS = ROOT / "watchlist_status.json"
ACTIVITY = ROOT / "activity.jsonl"
LOG = ROOT / "rotator.log"


_MUTEX = None  # kept open for the life of the process; Windows frees it when the rotator exits


def other_rotator(take_lock=True):
    """Return a reason string if another background rotator is already running, else None.

    1) A named Windows mutex that every rotator (from 2026-12-13 on) holds while it runs.
    2) rotator.pid from an older rotator without the mutex: only trusted if that pid is alive AND its
       command line still contains rotator.py (after a reboot the pid may belong to some other program).
    """
    global _MUTEX
    if os.name == "nt":
        import ctypes
        k = ctypes.windll.kernel32
        k.CreateMutexW.restype = ctypes.c_void_p
        if take_lock:
            _MUTEX = k.CreateMutexW(None, False, "Local\\GTA6ClipperRotator")
            if _MUTEX and k.GetLastError() == 183:  # ERROR_ALREADY_EXISTS
                return "another rotator holds the GTA6ClipperRotator lock"
        else:  # --once: only look, never take the lock (a booting background rotator must still win it)
            k.OpenMutexW.restype = ctypes.c_void_p
            h = k.OpenMutexW(0x00100000, False, "Local\\GTA6ClipperRotator")  # SYNCHRONIZE
            if h:
                k.CloseHandle(ctypes.c_void_p(h))
                return "another rotator holds the GTA6ClipperRotator lock"
    pf = ROOT / "rotator.pid"
    try:
        pid = int(pf.read_text(encoding="utf-8").strip())
    except Exception:
        return None
    if pid == os.getpid() or not live.pid_alive(pid):
        return None
    if os.name == "nt":
        import subprocess
        try:
            cmd = subprocess.run(["powershell", "-NoProfile", "-Command",
                                  f"(Get-CimInstance Win32_Process -Filter 'ProcessId={pid}').CommandLine"],
                                 capture_output=True, text=True, timeout=20,
                                 creationflags=0x08000000).stdout  # CREATE_NO_WINDOW
        except Exception:
            return None
        if "rotator.py" in cmd and "--once" not in cmd:
            return f"rotator pid {pid} is still running"
        return None
    return f"rotator pid {pid} is still running"


def say(msg):
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    print(line, flush=True)
    with open(LOG, "a", encoding="utf-8") as f:
        f.write(line + "\n")


def event(name, kind, text):
    with open(ACTIVITY, "a", encoding="utf-8") as f:
        f.write(json.dumps({"t": time.time(), "streamer": name, "kind": kind, "text": text}, ensure_ascii=False) + "\n")
    say(f"[{name}] {text}")


def norm(url):
    return str(url or "").lower().rstrip("/").replace("https://", "").replace("http://", "").replace("www.", "")


def active_runs():
    """Recordings whose recorder process is still running, keyed by normalised URL."""
    out = {}
    if not live.RUNS.is_dir():
        return out
    for rd in live.RUNS.iterdir():
        st = live.jload(rd / "state.json", {})
        if st.get("ended"):
            continue
        try:
            pid = int((rd / "pid").read_text(encoding="utf-8"))
        except Exception:
            continue
        if live.pid_alive(pid):
            info = live.jload(rd / "stream.json", {})
            out[norm(info.get("url"))] = rd
    return out


BENCH = ROOT / "bench.json"
DEMOTED = ROOT / "demoted.json"  # {name: since}: dropped to the bottom of the list until their stream ends


def run_is_dry(rd, minutes):
    """True when a recording has run `minutes` with no rendered clip (user 2026-11-29: Jynxzi, 60 min)."""
    # counts recorded stream time (state "covered"), not wall time, so minutes lost to a stuck recorder don't count
    st = live.jload(rd / "state.json", {})
    covered = float(st.get("covered") or 0)
    clips = list((rd / "clips").glob("*.mp4")) if (rd / "clips").is_dir() else []
    return covered >= minutes * 60 and not clips


def demoted(name):
    return name in live.jload(DEMOTED, {})


def set_demoted(name, on):
    d = live.jload(DEMOTED, {})
    if on and name not in d:
        d[name] = time.time()
    elif not on and name in d:
        d.pop(name)
    else:
        return
    live.jsave(DEMOTED, d)
# titles without GTA that clearly say IRL/reacts never get even a free slot (2026-11-24: StableRonaldo's garage sale
# and Lacy's Miami food stream both grabbed the open slot)
IRL_RE = re.compile(r"\birl\b|\breacts?\b|just chatting|garage sale|\bvlog\b|cooking|\bchef\b|\bdinner\b|\bdesktop\b|black friday|shopping", re.I)
GTA_RE = re.compile(r"\bgta\s*(6|vi)\b|\bgta6\b|\bgtavi\b|grand theft auto|\bgta\b", re.I)


def is_live(url):
    """(live?, stream title). Twitch puts the streamer's own title in `description`."""
    try:
        meta = live.g.ytdlp_json(url, None, ["--no-playlist"])
    except Exception as e:
        msg = str(e).lower()
        if "not currently live" in msg or "is offline" in msg or "not live" in msg or "will begin" in msg:
            return False, None
        return None, str(e)[:160]  # unknown (network etc.): don't count as offline
    title = meta.get("description") if "twitch.tv" in url else meta.get("title")
    return bool(meta.get("is_live") or meta.get("live_status") == "is_live"), (title or meta.get("title") or "")[:200]


def benched(name):
    b = live.jload(BENCH, {}).get(name)
    return b if b and b.get("until", 0) > time.time() else None


def bench(name, minutes, reason):
    """Claude calls this when a recording turns out not to be GTA 6: stop it, keep the slot free of them."""
    data = live.jload(BENCH, {})
    data[name] = {"until": time.time() + minutes * 60, "reason": reason}
    live.jsave(BENCH, data)
    s = next((s for s in live.jload(WATCH, {}).get("streamers", []) if s["name"].lower() == name.lower()), None)
    if s:
        urls = [s["url"]] + list(s.get("also", []))
        act = active_runs()
        for u in urls:
            rd = act.get(norm(u))
            if rd:
                live.cmd_stop(argparse.Namespace(runs=[str(rd)]))
    event(s["name"] if s else name, "status", f"Stopped and benched {minutes} min: {reason}")


def start(url):
    args = argparse.Namespace(urls=[url], cookies=None, quality=720, buffer_min=10, window_min=5)
    live.cmd_start(args)


def check(prev):
    cfg = live.jload(WATCH, {})
    max_live = int(cfg.get("max_live", 2))
    streamers = cfg.get("streamers", [])
    act = active_runs()
    status = {}
    free = max_live - len(act)
    for s in streamers:
        name, url = s["name"], s["url"]
        urls = [url] + list(s.get("also", []))  # e.g. Twitch + YouTube: whichever is live gets recorded
        was = prev.get(name, {}).get("status")
        rd = next((act[norm(u)] for u in urls if norm(u) in act), None)
        if rd and s.get("demote_if_no_clips_min") and not demoted(name) and run_is_dry(rd, float(s["demote_if_no_clips_min"])):
            set_demoted(name, True)
            event(name, "status", f"No clips in {int(s['demote_if_no_clips_min'])} min: bumped to the bottom of the list "
                                  "for this stream")
        if rd and demoted(name):
            # user 2026-12-14: a demoted streamer stops recording right away, even with no one waiting
            # (it only cost disk and reader time); not recorded again until their stream ends
            if not (rd / "stop").exists():
                live.cmd_stop(argparse.Namespace(runs=[str(rd)]))
                event(name, "status", "Demoted: recording stopped for the rest of this stream")
            status[name] = {"status": "demoted", "url": url, "run": rd.name}
            continue
        if rd:
            # keep the stream title we saw when it started (is it GTA?) for the priority check
            status[name] = {"status": "recording", "run": rd.name, "url": url,
                            "title": (prev.get(name) or {}).get("title")}
            continue
        b = benched(name)
        if b:
            status[name] = {"status": "benched", "url": url, "until": b["until"], "reason": b.get("reason")}
            continue
        ok, info = None, None
        for u in urls:
            ok, info = is_live(u)
            if ok:
                url = u
                break
        if ok is None:
            status[name] = {"status": was or "unknown", "url": url, "error": info}
            continue
        if not ok:
            status[name] = {"status": "offline", "url": url}
            set_demoted(name, False)  # demotion lasts for one stream only
            if was in ("recording", "waiting", "not_gta", "demoted"):
                event(name, "status", "Offline now")
            continue
        if demoted(name):
            status[name] = {"status": "demoted", "url": url, "title": info}  # live, but not recorded again this stream
            continue
        titled = GTA_RE.search(info or "")
        irl = IRL_RE.search(info or "")
        if cfg.get("gta_only", True) and not titled and (free <= 0 or irl):
            # Many streamers (CaseOh) never put the game in the title: such a stream only takes a FREE slot,
            # and Claude benches it after reading the first piece if it isn't GTA 6.
            status[name] = {"status": "not_gta", "url": url, "title": info}
            if was != "not_gta":
                why = "looks like an IRL/reacts stream" if irl else "both slots are busy"
                event(name, "status", f"Live, title doesn't say GTA and {why}, skipped ({(info or '')[:60]})")
            continue
        if free <= 0:
            # Priority = (GTA stream first, then list order). A stream bumps the weakest current recording only
            # if it ranks strictly higher: a GTA stream beats any non-GTA one; within the same kind, list order.
            # (user 2026-11-27: record every stream, but GTA 6 comes first)
            order = [x["name"] for x in streamers]

            def is_gta(n):
                st = status.get(n) or prev.get(n) or {}
                return bool(GTA_RE.search(st.get("title") or ""))

            def rank(n, gta):
                return (2 if demoted(n) else 0 if gta else 1, order.index(n))
            mine = rank(name, bool(titled))
            rec = [x["name"] for x in streamers
                   if x["name"] != name and any(norm(u) in act for u in [x["url"]] + list(x.get("also", [])))]
            lower = [n for n in rec if rank(n, is_gta(n)) > mine]
            if lower:
                victim = max(lower, key=lambda n: rank(n, is_gta(n)))
                vs = next(x for x in streamers if x["name"] == victim)
                for u in [vs["url"]] + list(vs.get("also", [])):
                    if norm(u) in act:
                        live.cmd_stop(argparse.Namespace(runs=[str(act.pop(norm(u)))]))
                event(victim, "status", f"Stopped to make room for {name} (higher on the list)")
                free += 1
        if free > 0:
            before = set(active_runs().values())
            start(url)
            new = [r for r in active_runs().values() if r not in before]
            if new:
                free -= 1
                status[name] = {"status": "recording", "run": new[0].name, "url": url, "title": info}
                event(name, "start", f"Went live: started recording ({info or 'live stream'})")
            else:
                status[name] = {"status": "waiting", "url": url, "title": info, "error": "could not start"}
                event(name, "fail", "Is live but the recorder did not start; retrying next check")
        else:
            status[name] = {"status": "waiting", "url": url, "title": info}
            if was != "waiting":
                event(name, "status", f"Went live, but both slots are busy: starts as soon as a slot frees up")
    for name, st in status.items():
        st["checked"] = time.time()
    live.jsave(STATUS, {"updated": time.time(), "max_live": max_live, "slots_used": max_live - max(free, 0),
                        "streamers": [dict(status[s["name"]], name=s["name"]) for s in streamers if s["name"] in status]})
    return status


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--once", action="store_true")
    ap.add_argument("--bench", metavar="NAME", help="stop NAME's recording and skip them for --minutes")
    ap.add_argument("--minutes", type=float, default=30)
    ap.add_argument("--reason", default="not playing GTA 6")
    ap.add_argument("--start", metavar="NAME", help="record NAME now, stopping the lowest-ranked recording if full")
    a = ap.parse_args()
    if a.start:
        cfg = live.jload(WATCH, {})
        streamers = cfg.get("streamers", [])
        order = [x["name"].lower() for x in streamers]
        s = next(x for x in streamers if x["name"].lower() == a.start.lower())
        act = active_runs()
        recs = [x for x in streamers if any(norm(u) in act for u in [x["url"]] + list(x.get("also", [])))]
        if len(act) >= int(cfg.get("max_live", 2)) and recs:
            v = max(recs, key=lambda x: order.index(x["name"].lower()))
            for u in [v["url"]] + list(v.get("also", [])):
                if norm(u) in act:
                    live.cmd_stop(argparse.Namespace(runs=[str(act[norm(u)])]))
            event(v["name"], "status", f"Stopped to make room for {s['name']} (higher on the list)")
        before = set(active_runs().values())
        start(s["url"])
        if [r for r in active_runs().values() if r not in before]:
            event(s["name"], "start", "Started recording (GTA 6 confirmed)")
        else:
            say(f"[{s['name']}] could not start a recording (not live?)")
        return
    if a.bench:
        bench(a.bench, a.minutes, a.reason)
        return
    if os.name == "nt":
        try:  # keep the PC from idle-sleeping while the rotator runs
            import ctypes
            ctypes.windll.kernel32.SetThreadExecutionState(0x80000000 | 0x00000001)
        except Exception:
            pass
    why = other_rotator(take_lock=not a.once)
    if why:  # never run two rotators (not even a --once check): the 2-recording limit would break
        say(f"not {'running --once' if a.once else 'starting a second rotator'}: {why}")
        return
    if not a.once:  # a one-off check must not overwrite the background rotator's pid
        (ROOT / "rotator.pid").write_text(str(os.getpid()), encoding="utf-8")
    prev = {s.get("name"): s for s in live.jload(STATUS, {}).get("streamers", [])}
    say(f"rotator running (pid {os.getpid()})")
    while True:
        try:
            prev = check(prev)
        except Exception as e:
            say(f"check failed: {e}")
        if a.once:
            return
        mins = float(live.jload(WATCH, {}).get("check_every_min", 3))
        time.sleep(max(60, mins * 60))


if __name__ == "__main__":
    main()
