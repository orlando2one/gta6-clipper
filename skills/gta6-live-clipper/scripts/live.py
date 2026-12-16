#!/usr/bin/env python3
"""GTA 6 LIVE Clipper: clips a stream WHILE it's live.

  start URL [URL...]   start recording each live stream into a rolling local buffer (background)
  next RUN [RUN...]    wait for the next 5-minute transcript window (from any of the runs) and print it
  clip RUN [RUN...]    render every new pick straight from the local buffer (no re-download)
  status RUN [RUN...]  what each recorder is doing
  stop RUN [RUN...]    stop recording (buffer is cleaned up; clips stay)

The recorder (hidden `_daemon` command) keeps 1-minute video segments for --buffer-min minutes,
transcribes each one on this PC as it lands, tracks loudness and (Twitch) chat speed, and writes
windows/window_NNN.md every --window-min minutes. Claude reads each window and writes
picks/window_NNN.json (same format as the VOD clipper). Shares the gta6-clipper engine + venv.
"""
import argparse, csv, json, os, random, signal, socket, statistics, subprocess, sys, threading, time
from pathlib import Path

HERE = Path(__file__).resolve().parent.parent
VOD = Path(os.environ.get("GTA6_CLIPPER_DIR", HERE.parent / "gta6-clipper"))
sys.path.insert(0, str(VOD / "scripts"))
import gta6clip as g  # noqa: E402

RUNS = Path(os.environ.get("GTA6_LIVE_DIR", Path.home() / "GTA6-Clips" / "live"))
SEG = 60


def log(*a):
    print(*a, flush=True)


def jload(p, default):
    try:
        return json.loads(Path(p).read_text(encoding="utf-8"))
    except Exception:
        return default


def jsave(p, obj):
    tmp = Path(str(p) + ".tmp")
    tmp.write_text(json.dumps(obj, indent=1), encoding="utf-8")
    for i in range(20):  # Windows refuses the swap while another process is reading the file: retry
        try:
            tmp.replace(p)
            return
        except PermissionError:
            time.sleep(0.05 * (i + 1))
    Path(p).write_text(tmp.read_text(encoding="utf-8"), encoding="utf-8")


def pid_alive(pid):
    """os.kill(pid, 0) is NOT safe on Windows (signal 0 = Ctrl+C). Ask the kernel instead."""
    if os.name != "nt":
        try:
            os.kill(pid, 0)
            return True
        except OSError:
            return False
    import ctypes
    k = ctypes.windll.kernel32
    h = k.OpenProcess(0x1000, False, pid)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not h:
        return False
    code = ctypes.c_ulong()
    ok = k.GetExitCodeProcess(h, ctypes.byref(code))
    k.CloseHandle(h)
    return bool(ok) and code.value == 259  # STILL_ACTIVE


def kill_tree(proc):
    if proc.poll() is not None:
        return
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True,
                       creationflags=g.NO_WINDOW)
    else:
        proc.terminate()


# ================================================================ daemon (runs in background)
class Daemon:
    def __init__(self, rd):
        self.rd = rd
        self.cfg = jload(rd / "stream.json", {})
        self.state = jload(rd / "state.json", {})
        self.seg_dir = rd / "buffer"
        self.seg_dir.mkdir(exist_ok=True)
        (rd / "windows").mkdir(exist_ok=True)
        (rd / "picks").mkdir(exist_ok=True)
        self.transcript = jload(rd / "transcript.json", [])
        self.rms = []          # (stream_t, dB) per second
        self.loud = []         # {"start","end","db"}
        self.chat_times = []   # stream time of each chat message
        self.done_segs = set(jload(rd / "segments.json", {}).keys())
        self.t0_wall = None
        self.stop = False

    def save_state(self, **kw):
        self.state.update(kw, updated=time.time())
        jsave(self.rd / "state.json", self.state)

    # ---- recorder: yt-dlp -> ffmpeg 1-minute segments
    @staticmethod
    def seg_names(k):
        """File pattern + segment list for reconnect attempt k (attempt 0 keeps the original names)."""
        return ("seg_%05d.ts", "segs.csv") if k == 0 else (f"seg_r{k:02d}_%05d.ts", f"segs_r{k:02d}.csv")

    def still_live(self):
        """True if the stream is still live. Network trouble counts as 'maybe': retried by the caller."""
        try:
            meta = g.ytdlp_json(self.cfg["url"], self.cfg.get("cookies"), ["--no-playlist"])
            return bool(meta.get("is_live") or meta.get("live_status") == "is_live")
        except Exception:
            return None

    def record(self):
        q = self.cfg.get("quality", 720)
        cmd = g.YTDLP + g.cookie_args(self.cfg.get("cookies")) + [
            "-f", f"best[height<={q}]/bv*[height<={q}]+ba/best", "-o", "-", self.cfg["url"]]
        self.t0_wall = time.time()
        attempts = [{"k": 0, "start_wall": self.t0_wall}]
        self.save_state(recording=True, started_wall=self.t0_wall, attempts=attempts)
        k = 0
        while True:
            pattern, seglist = self.seg_names(k)
            # +genpts+igndts: Twitch stitches ads in front (and mid-stream) with timestamps that jump back
            # (seen 2026-11-29: 16636 s -> 1.4 s). Without these flags the segmenter never cuts again and every
            # recording lost ~5 min per ad. Tested on a stuck piece: 1-min cuts again, audio/video within 15 ms.
            ff = ["ffmpeg", "-hide_banner", "-loglevel", "error", "-fflags", "+genpts+igndts",
                  "-i", "pipe:0", "-map", "0:v:0", "-map", "0:a:0",
                  "-c", "copy",
                  # after a stitched ad the first video packets keep the ad's pts (17283 s) while dts restarts
                  # at 1.4 s; replace any pts that is >10 s ahead of its dts so the segmenter can cut again
                  "-bsf:v", r"setts=pts=if(gt(PTS-DTS\,10/TB)\,DTS\,PTS)",
                  "-f", "segment", "-segment_time", str(SEG), "-reset_timestamps", "1",
                  "-segment_list", str(self.rd / seglist), "-segment_list_type", "csv",
                  str(self.seg_dir / pattern)]
            yt = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=open(self.rd / "ytdlp.log", "ab"),
                                  creationflags=g.NO_WINDOW)
            ffp = subprocess.Popen(ff, stdin=yt.stdout, stderr=open(self.rd / "ffmpeg.log", "ab"),
                                   creationflags=g.NO_WINDOW)
            yt.stdout.close()
            self.procs = [yt, ffp]
            # Watchdog: with stream copy the segmenter can only cut on keyframes. Some streams (seen with Jynxzi
            # 2026-11-24 and 11-27, likely Twitch ad splices / timestamp jumps) never give it a cut point and one
            # piece grows for hours (2.6 GB), so nothing gets transcribed. If no new piece appears for 4x the
            # piece length, kill this attempt; the loop below reconnects with fresh pieces.
            last_n, last_t = None, time.time()
            while ffp.poll() is None:
                time.sleep(10)
                # newest piece name, not the count: the 10-min buffer deletes old pieces, so the count stays flat
                n = max((p.name for p in self.seg_dir.glob("seg_*.ts")), default=None)
                if n != last_n:
                    last_n, last_t = n, time.time()
                elif time.time() - last_t > SEG * 4:
                    with open(self.rd / "ytdlp.log", "a", encoding="utf-8") as fh:
                        fh.write(f"\n[{time.ctime()}] no new piece for {SEG * 4}s: restarting the recorder\n")
                    for p in (yt, ffp):
                        try:
                            p.kill()
                        except Exception:
                            pass
                    break
            ffp.wait()
            yt.wait()
            # The download dropped. Stop for real only if asked to, or if the stream is over.
            # A network blip or a Twitch hiccup must not end the run: reconnect into the same run.
            if (self.rd / "stop").exists() or getattr(self, "stopping", False):
                break
            live = None
            for _ in range(10):  # up to ~5 min of "can't tell" (network down) before giving up
                live = self.still_live()
                if live is not None:
                    break
                time.sleep(30)
            if not live:
                break
            k += 1
            time.sleep(3)
            with open(self.rd / "ytdlp.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n[{time.ctime()}] download dropped while still live: reconnecting (attempt {k})\n")
            attempts.append({"k": k, "start_wall": time.time()})
            self.save_state(attempts=attempts, reconnects=k)
        self.save_state(recording=False, ended_wall=time.time())

    # ---- Twitch chat speed (official anonymous read-only chat connection)
    def chat(self):
        url = self.cfg["url"]
        if "twitch.tv" not in url:
            return
        chan = url.rstrip("/").split("/")[-1].lower()
        while not self.stop:
            try:
                s = socket.create_connection(("irc.chat.twitch.tv", 6667), timeout=30)
                s.sendall(f"NICK justinfan{random.randint(10000, 99999)}\r\nJOIN #{chan}\r\n".encode())
                buf = b""
                while not self.stop:
                    data = s.recv(4096)
                    if not data:
                        break
                    buf += data
                    *lines, buf = buf.split(b"\r\n")
                    for ln in lines:
                        if ln.startswith(b"PING"):
                            s.sendall(b"PONG :tmi.twitch.tv\r\n")
                        elif b" PRIVMSG " in ln and self.t0_wall:
                            self.chat_times.append(time.time() - self.t0_wall)
            except Exception:
                time.sleep(10)

    def chat_spikes(self, a, b):
        """10-second bins between a and b vs the trailing 5-minute median."""
        out = []
        t = a - a % 10
        while t < b:
            c = sum(1 for x in self.chat_times if t <= x < t + 10)
            hist = [sum(1 for x in self.chat_times if u <= x < u + 10) for u in range(int(t - 300), int(t), 10)]
            base = max(1.0, statistics.median(hist)) if hist else 1.0
            if c >= 8 and c / base >= 2.5:
                out.append({"start": t, "end": t + 10, "x": round(c / base, 1)})
            t += 10
        return out

    # ---- processor: transcribe + loudness for each finished segment
    def segments(self):
        """All finished segments on one stream timeline. Each reconnect attempt has its own segment
        list whose times restart at 0; it is placed at its wall-clock start relative to the first attempt
        (the time the connection was down simply has no segments)."""
        attempts = self.state.get("attempts") or [{"k": 0, "start_wall": self.state.get("started_wall", 0)}]
        w0 = attempts[0].get("start_wall") or 0
        out = []
        for at in attempts:
            p = self.rd / self.seg_names(at["k"])[1]
            rows = []
            if p.exists():
                for r in csv.reader(p.read_text(encoding="utf-8").splitlines()):
                    if len(r) >= 3:
                        rows.append((r[0], float(r[1]), float(r[2])))
            if not rows:
                continue
            # ffmpeg writes cumulative times; normalise to this attempt's first segment, then shift
            base = rows[0][1]
            off = 0.0 if at["k"] == 0 else max((at.get("start_wall") or w0) - w0, out[-1][2] if out else 0.0)
            out += [(f, s - base + off, e - base + off) for f, s, e in rows]
        return out

    def process_segment(self, fname, st, en):
        f = self.seg_dir / fname
        wav = self.rd / "seg.wav"
        g.run(["ffmpeg", "-y", "-loglevel", "error", "-i", str(f), "-vn", "-ac", "1", "-ar", "16000", str(wav)])
        try:
            segs = g.transcribe(wav, self.rd / "seg_whisper")
        except Exception:
            segs = []
        r = g.run(["ffmpeg", "-hide_banner", "-nostats", "-i", str(wav), "-af",
                   "asetnsamples=n=16000,astats=metadata=1:reset=1,ametadata=print:key=lavfi.astats.Overall.RMS_level:file=-",
                   "-f", "null", "-"])
        import re
        vals = [(-90.0 if v == "-inf" else float(v)) for v in re.findall(r"RMS_level=(-?[\d.]+|-inf)", r.stdout)]
        for i, v in enumerate(vals):
            t = st + i
            hist = [x for _, x in self.rms[-180:]] or [v]
            base = statistics.median(hist)
            self.rms.append((t, v))
            if v > -32 and v - base >= 9:
                if self.loud and t - self.loud[-1]["end"] <= 2:
                    self.loud[-1]["end"] = t
                    self.loud[-1]["db"] = max(self.loud[-1]["db"], round(v - base, 1))
                else:
                    self.loud.append({"start": t, "end": t, "db": round(v - base, 1)})
        for s in segs:
            self.transcript.append({"start": s["start"] + st, "end": min(s["end"], en - st) + st, "text": s["text"]})
        wav.unlink(missing_ok=True)
        jsave(self.rd / "transcript.json", self.transcript)
        jsave(self.rd / "signals.json", {"loud": self.loud})

    def write_windows(self, covered):
        W = self.cfg.get("window_min", 5) * 60
        k = self.state.get("windows", 0)
        while (k + 1) * W <= covered:
            a, b = max(0, k * W - 45), (k + 1) * W  # 45 s overlap so nothing is cut in half
            chat = self.chat_spikes(a, b)
            lines = [f"# LIVE {self.cfg.get('streamer')}: {self.cfg.get('title')}",
                     f"Window {k + 1}  ({g.hms(a)} to {g.hms(b)} of the recording)",
                     "Markers: LOUD(+dB over normal) = streamer got loud. CHAT xN = chat moving N times faster than normal.", ""]
            for s in self.transcript:
                if s["end"] <= a or s["start"] >= b:
                    continue
                tags = [f"LOUD(+{e['db']:.0f}dB)" for e in self.loud if e["start"] <= s["end"] and e["end"] + 1 >= s["start"]][:1]
                tags += [f"CHAT x{e['x']}" for e in chat if e["start"] - 15 <= s["end"] and e["end"] >= s["start"]][:1]
                lines.append(f"[{g.hms(s['start'])}] {s['text']}" + (f"   <<{' '.join(tags)}>>" if tags else ""))
            (self.rd / "windows" / f"window_{k + 1:03d}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            k += 1
            self.save_state(windows=k)

    def flush_last_window(self, covered):
        W = self.cfg.get("window_min", 5) * 60
        k = self.state.get("windows", 0)
        if covered - k * W > 60:  # stream ended mid-window: write the partial one
            self.cfg["window_min_override"] = True
            a, b = max(0, k * W - 45), covered
            lines = [f"# LIVE {self.cfg.get('streamer')}: {self.cfg.get('title')}",
                     f"Window {k + 1} (final, {g.hms(a)} to {g.hms(b)})", ""]
            lines += [f"[{g.hms(s['start'])}] {s['text']}" for s in self.transcript if a < s["end"] and s["start"] < b]
            (self.rd / "windows" / f"window_{k + 1:03d}.md").write_text("\n".join(lines) + "\n", encoding="utf-8")
            self.save_state(windows=k + 1)

    def cleanup_buffer(self, newest_end):
        keep_from = newest_end - self.cfg.get("buffer_min", 15) * 60
        held = jload(self.rd / "hold.json", [])  # [start,end] ranges the clip step still needs
        for f, s, e in self.segments():
            if e < keep_from and not any(e >= h[0] and s <= h[1] for h in held):
                try:
                    (self.seg_dir / f).unlink(missing_ok=True)
                except OSError:
                    pass  # a clip render has it open right now (Windows file lock): delete it next pass

    def run(self):
        if os.name == "nt":
            # Keep the PC from idle-sleeping while this recorder runs (what video players do). It changes no
            # settings and ends with this process; a closed lid or pressing Sleep still sleeps.
            try:
                import ctypes
                ES_CONTINUOUS, ES_SYSTEM_REQUIRED = 0x80000000, 0x00000001
                ctypes.windll.kernel32.SetThreadExecutionState(ES_CONTINUOUS | ES_SYSTEM_REQUIRED)
            except Exception:
                pass
        threading.Thread(target=self.record, daemon=True).start()
        threading.Thread(target=self.chat, daemon=True).start()
        signal.signal(signal.SIGTERM, lambda *_: self.shutdown())
        time.sleep(5)
        while True:
            if (self.rd / "stop").exists() and not getattr(self, "stopping", False):
                self.stopping = self.shutdown()  # False until the recorder has actually started
            rows = self.segments()
            meta = jload(self.rd / "segments.json", {})
            for f, s, e in rows:
                if f not in self.done_segs:
                    self.process_segment(f, s, e)
                    self.done_segs.add(f)
                    meta[f] = [s, e]
                    jsave(self.rd / "segments.json", meta)
            covered = rows[-1][2] if rows else 0
            self.save_state(covered=covered, segments=len(rows))
            self.write_windows(covered)
            if rows:
                self.cleanup_buffer(covered)
            self.watchdog()
            if not self.state.get("recording") and self.state.get("ended_wall"):
                # pick up the last segment ffmpeg closed on exit, then finish
                if all(f in self.done_segs for f, _, _ in self.segments()):
                    self.flush_last_window(covered)
                    self.save_state(ended=True)
                    self.stop = True
                    return
            time.sleep(5)

    def watchdog(self, stall=180):
        """A download can hang without exiting (e.g. after the PC wakes from sleep): no new video for
        `stall` seconds while recording -> kill yt-dlp so record() runs its reconnect path."""
        procs = getattr(self, "procs", [])
        if not procs or not self.state.get("recording") or (self.rd / "stop").exists():
            return
        files = [f for f in self.seg_dir.glob("*.ts")]
        newest = max((f.stat().st_mtime for f in files), default=self.state.get("started_wall") or time.time())
        now = time.time()
        if now - newest > stall and now - getattr(self, "last_kick", 0) > stall:
            self.last_kick = now
            with open(self.rd / "ytdlp.log", "a", encoding="utf-8") as fh:
                fh.write(f"\n[{time.ctime()}] no new video for {int(now - newest)} s: restarting the download\n")
            try:
                kill_tree(procs[0])
            except Exception:
                pass

    def shutdown(self):
        """Stop yt-dlp; ffmpeg then sees the end of its input and closes the last segment cleanly."""
        procs = getattr(self, "procs", [])
        if not procs:
            return False
        try:
            kill_tree(procs[0])
            procs[1].wait(timeout=15)
        except Exception:
            for p in procs:
                try:
                    kill_tree(p)
                except Exception:
                    pass
        return True


# ================================================================ CLI
def cmd_start(a):
    RUNS.mkdir(parents=True, exist_ok=True)
    for url in a.urls:
        try:
            meta = g.ytdlp_json(url, a.cookies, ["--no-playlist"])
        except Exception as e:
            log(f"FAILED {url}: {e}")
            continue
        if not meta.get("is_live") and meta.get("live_status") != "is_live":
            log(f"NOT LIVE: {url}  (for finished streams use the gta6-clipper skill)")
            continue
        streamer = meta.get("uploader") or meta.get("channel") or "streamer"
        rd = RUNS / f"{time.strftime('%Y-%m-%d-%H%M')}-{g.slug(streamer, 24)}"
        rd.mkdir(parents=True, exist_ok=True)
        jsave(rd / "stream.json", {"url": url, "webpage_url": meta.get("webpage_url") or url, "streamer": streamer,
                                   "title": meta.get("title"), "cookies": a.cookies, "quality": a.quality,
                                   "buffer_min": a.buffer_min, "window_min": a.window_min})
        jsave(rd / "state.json", {"windows": 0})
        p = spawn_daemon([sys.executable, __file__, "_daemon", str(rd)], rd / "daemon.log")
        (rd / "pid").write_text(str(p.pid), encoding="utf-8")
        log(f"RECORDING {streamer}: {meta.get('title')}\n  run: {rd}")


def spawn_daemon(cmd, logf):
    """Background recorder that outlives this command and never opens a console window."""
    out = open(logf, "ab")
    if os.name != "nt":
        return subprocess.Popen(cmd, start_new_session=True, stdout=out, stderr=subprocess.STDOUT)
    base = subprocess.CREATE_NEW_PROCESS_GROUP | subprocess.CREATE_NO_WINDOW
    try:  # break out of the terminal's job so closing it doesn't kill the recorder
        return subprocess.Popen(cmd, creationflags=base | 0x01000000, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)
    except OSError:
        return subprocess.Popen(cmd, creationflags=base, stdout=out, stderr=subprocess.STDOUT,
                                stdin=subprocess.DEVNULL)


def pending_windows(rd):
    done = {p.stem for p in (rd / "picks").glob("window_*.json")}
    return [w for w in sorted((rd / "windows").glob("window_*.md")) if w.stem not in done]


def auto_runs():
    """Runs that need Claude: recorder running, windows waiting, or ended but not final-clipped yet."""
    out = []
    for rd in sorted(RUNS.iterdir()) if RUNS.is_dir() else []:
        st = jload(rd / "state.json", {})
        try:
            # an ended run never counts as alive: Windows reuses PIDs, so an old run's pid can belong to
            # some other process now (this kept old streams popping up as "STREAM ENDED")
            alive = not st.get("ended") and pid_alive(int((rd / "pid").read_text(encoding="utf-8")))
        except Exception:
            alive = False
        leftover = (rd / "buffer").is_dir() and any((rd / "buffer").iterdir())
        if alive or pending_windows(rd) or (st.get("ended") and leftover):
            out.append(rd)
    return out


def cmd_next(a):
    if a.all:  # rotator mode: follow whatever is being recorded right now (re-scanned while waiting)
        deadline = time.time() + a.wait
        while True:
            runs = auto_runs()
            for rd in runs:
                pw = pending_windows(rd)
                if pw:
                    w = pw[0]
                    log(f"RUN: {rd}\nWINDOW: {w.name}  ->  write {rd / 'picks' / (w.stem + '.json')}\n")
                    log(w.read_text(encoding="utf-8"))
                    return
            done = [rd for rd in runs if jload(rd / "state.json", {}).get("ended")]
            if done:
                log("STREAM ENDED: " + " ".join(str(rd) for rd in done) + "\nRun clip on it one last time.")
                return
            if time.time() > deadline:
                st = {rd.name: g.hms(jload(rd / "state.json", {}).get("covered", 0)) for rd in runs}
                log(f"NO NEW WINDOW YET (recording: {st or 'nobody live'}). Run next --all again.")
                return
            time.sleep(5)
    runs = [Path(r) for r in a.runs]
    deadline = time.time() + a.wait
    while True:
        for rd in runs:
            pw = pending_windows(rd)
            if pw:
                w = pw[0]
                log(f"RUN: {rd}\nWINDOW: {w.name}  ->  write {rd / 'picks' / (w.stem + '.json')}\n")
                log(w.read_text(encoding="utf-8"))
                return
        if all(jload(rd / "state.json", {}).get("ended") for rd in runs):
            log("STREAM ENDED: no more windows. Run clip one last time, then report.")
            return
        if time.time() > deadline:
            st = {rd.name: jload(rd / "state.json", {}).get("covered", 0) for rd in runs}
            log(f"NO NEW WINDOW YET (recorded so far: { {k: g.hms(v) for k, v in st.items()} }). Run next again.")
            return
        time.sleep(5)


def cmd_clip(a):
    for r in a.runs:
        rd = Path(r)
        info = jload(rd / "stream.json", {})
        rendered = jload(rd / "rendered.json", [])
        meta = jload(rd / "segments.json", {})
        segs = sorted((s, e, f) for f, (s, e) in meta.items() if (rd / "buffer" / f).exists())
        cands = []
        for p in sorted((rd / "picks").glob("window_*.json")):
            for c in jload(p, []):
                try:
                    c["_s"], c["_e"] = g.parse_ts(c["start"]), g.parse_ts(c["end"])
                    if float(c.get("score", 0)) >= a.min_score and 12 <= c["_e"] - c["_s"] <= 75:
                        # user's rule: clips are 30-60 s. Stretch short picks (keeps the reaction after the
                        # moment), trim long ones at the end.
                        # user 2026-11-30: a strong pick (score 8+) marked "short": true may be 20-30 s
                        floor = 20 if c.get("short") and float(c["score"]) >= 8 else 30
                        if c["_e"] - c["_s"] < floor:
                            c["_e"] = c["_s"] + floor
                        c["_e"] = min(c["_e"], c["_s"] + 60)
                        cands.append(c)
                except Exception:
                    pass
        new = 0
        for c in sorted(cands, key=lambda c: -float(c["score"])):
            if any(not (c["_e"] + 10 < x["_s"] or c["_s"] > x["_e"] + 10) for x in rendered):
                continue
            need = [x for x in segs if x[1] > c["_s"] - 3 and x[0] < c["_e"] + 1]
            if any(b[0] - a_[1] > 2 for a_, b in zip(need, need[1:])):
                log(f"  skipped (spans a reconnect gap in the recording): {c.get('title')}")
                rendered.append({**c, "skipped": "spans a reconnect gap"})
                continue
            ended = jload(rd / "state.json", {}).get("ended")
            if need and need[0][0] <= c["_s"] - 3 and need[-1][1] < c["_e"] and not ended:
                # the end of the moment is still being recorded: try again on the next clip run
                log(f"  waiting for the recording to catch up: {c.get('title')}")
                continue
            if not need or need[0][0] > c["_s"] - 3 or need[-1][1] < c["_e"]:
                log(f"  skipped (out of buffer): {c.get('title')}")
                rendered.append({**c, "skipped": "out of buffer"})
                continue
            n = len([x for x in rendered if not x.get("skipped")]) + 1
            work = rd / f"work_{n:02d}"
            work.mkdir(exist_ok=True)
            lst = work / "segs.txt"
            lst.write_text("".join(f"file '{(rd / 'buffer' / f).resolve().as_posix()}'\n" for _, _, f in need), encoding="utf-8")
            src = work / "src.ts"
            g.run(["ffmpeg", "-y", "-loglevel", "error", "-f", "concat", "-safe", "0", "-i", str(lst), "-c", "copy", str(src)])
            try:
                out, mode = g.render_one(rd, info, c, n, None, a.keep, local_src=src, src_start=need[0][0])
                rendered.append({k: v for k, v in c.items()} | {"file": str(out), "layout": mode})
                new += 1
                log(f"  CLIP {n}: {c.get('title')}  ({g.hms(c['_s'])}, {round(c['_e'] - c['_s'])}s, {mode}) -> {out}")
            except Exception as e:
                log(f"  clip FAILED: {c.get('title')}: {e}")
                rendered.append({**c, "skipped": str(e)[:200]})
            jsave(rd / "rendered.json", rendered)
        log(f"[{info.get('streamer')}] {new} new clip(s). Total: {len([x for x in rendered if not x.get('skipped')])} in {rd / 'clips'}")
        if not a.keep:
            purge_finished_buffer(rd)


def purge_finished_buffer(rd):
    """Once the stream has ended and every window has been picked and clipped, the raw recording is
    no longer needed: delete it so only the finished clips stay on disk."""
    st = jload(rd / "state.json", {})
    if not st.get("ended") or pending_windows(rd):
        return
    buf = rd / "buffer"
    files = [f for f in buf.glob("*") if f.is_file()] if buf.is_dir() else []
    work = [w for w in rd.glob("work_*") if w.is_dir()]
    if not files and not work:
        return
    freed = sum(f.stat().st_size for f in files) + sum(f.stat().st_size for w in work for f in w.rglob("*") if f.is_file())
    for f in files:
        try:
            f.unlink()
        except OSError:
            pass
    for w in work:
        for f in sorted(w.rglob("*"), reverse=True):
            try:
                f.unlink() if f.is_file() else f.rmdir()
            except OSError:
                pass
        try:
            w.rmdir()
        except OSError:
            pass
    log(f"  stream ended: deleted the leftover recording ({freed / 1e6:.0f} MB). Clips are kept.")


def cmd_status(a):
    for r in a.runs:
        rd = Path(r)
        st, info = jload(rd / "state.json", {}), jload(rd / "stream.json", {})
        rendered = [x for x in jload(rd / "rendered.json", []) if not x.get("skipped")]
        try:
            alive = pid_alive(int((rd / "pid").read_text(encoding="utf-8")))
        except Exception:
            alive = False
        log(json.dumps({"run": str(rd), "streamer": info.get("streamer"), "recorder_running": alive,
                        "recorded": g.hms(st.get("covered", 0)), "windows": st.get("windows", 0),
                        "windows_waiting_for_picks": [w.name for w in pending_windows(rd)],
                        "clips": len(rendered), "ended": st.get("ended", False)}, indent=1))


def cmd_stop(a):
    """Drop a stop file: the recorder ends yt-dlp, lets ffmpeg close the last segment, writes the last window."""
    for r in a.runs:
        rd = Path(r)
        try:
            pid = int((rd / "pid").read_text(encoding="utf-8"))
        except Exception:
            pid = None
        if not pid or not pid_alive(pid):
            log(f"{rd.name}: not running")
            continue
        (rd / "stop").write_text(time.ctime(), encoding="utf-8")
        log(f"stopping {rd.name} (last window is written once the recorder closes)")


def main():
    if not (VOD / ".ready").exists():
        sys.exit(f"Set up the GTA 6 clipper first: powershell -NoProfile -ExecutionPolicy Bypass -File \"{VOD / 'scripts' / 'setup.ps1'}\"")
    p = argparse.ArgumentParser()
    sp = p.add_subparsers(dest="cmd", required=True)
    s = sp.add_parser("start"); s.add_argument("urls", nargs="+"); s.add_argument("--cookies")
    # 10 min of buffer = one 5-min window + overlap + picking/render time, with ~2 min to spare (was 15)
    s.add_argument("--quality", type=int, default=720); s.add_argument("--buffer-min", type=int, default=10)
    s.add_argument("--window-min", type=int, default=5)
    n = sp.add_parser("next"); n.add_argument("runs", nargs="*"); n.add_argument("--wait", type=int, default=540)
    n.add_argument("--all", action="store_true", help="follow every run that needs reading (watch-list rotator)")
    c = sp.add_parser("clip"); c.add_argument("runs", nargs="+"); c.add_argument("--min-score", type=float, default=7.5)
    c.add_argument("--keep", action="store_true", help="keep the leftover recording after the stream ends")
    for name in ("status", "stop"):
        x = sp.add_parser(name); x.add_argument("runs", nargs="+")
    d = sp.add_parser("_daemon"); d.add_argument("run")
    a = p.parse_args()
    if a.cmd == "_daemon":
        Daemon(Path(a.run)).run()
        return
    {"start": cmd_start, "next": cmd_next, "clip": cmd_clip, "status": cmd_status, "stop": cmd_stop}[a.cmd](a)


if __name__ == "__main__":
    main()
