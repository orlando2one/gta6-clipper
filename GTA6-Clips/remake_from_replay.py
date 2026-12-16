"""Remake live-clipped clips from the stream's replay, with the verified (A/V-synced) renderer.

For each clip of a live run:
  1. estimate where it is in the replay (replay start time vs when our recording started),
  2. download a few minutes of replay AUDIO around that spot and find the exact position by matching
     the existing clip's sound against it,
  3. download just that piece of replay VIDEO,
  4. render it again with gta6clip.render_one (which measures picture vs sound and refuses bad clips).
New clips go to GTA6-Clips/<run>-replay/. Old clips are NOT touched here; replacing them is a separate,
explicit step once the new ones are checked.

Usage: python remake_from_replay.py <live run dir> <replay url> [--only N,N] [--log file]
"""
import argparse, json, os, re, shutil, subprocess, sys, time
from pathlib import Path

import numpy as np

SKILL = Path(os.environ.get("GTA6_SKILLS_DIR") or Path.home() / ".claude" / "skills") / "gta6-clipper"
sys.path.insert(0, str(SKILL / "scripts"))
cfg = json.loads((SKILL / "config.json").read_text(encoding="utf-8"))
os.environ["PATH"] = os.pathsep.join(cfg.get("path_dirs", [])) + os.pathsep + os.environ["PATH"]
import gta6clip as g  # noqa: E402

SR = 8000
LOGF = None


def log(msg):
    line = f"{time.strftime('%H:%M:%S')}  {msg}"
    print(line, flush=True)
    if LOGF:
        with open(LOGF, "a", encoding="utf-8") as fh:
            fh.write(line + "\n")


def pcm(path, start=None, dur=None):
    args = ["ffmpeg", "-v", "error"]
    if start is not None:
        args += ["-ss", f"{start:.3f}"]
    if dur is not None:
        args += ["-t", f"{dur:.3f}"]
    r = subprocess.run(args + ["-i", str(path), "-vn", "-ac", "1", "-ar", str(SR), "-f", "s16le", "-"],
                       capture_output=True, creationflags=g.NO_WINDOW)
    return np.frombuffer(r.stdout, np.int16).astype(np.float32)


def best_match(hay, needle):
    """Normalised cross-correlation peak of needle inside hay: (index, confidence)."""
    m = len(hay) + len(needle)
    corr = np.fft.irfft(np.fft.rfft(hay, m) * np.conj(np.fft.rfft(needle, m)), m)[: len(hay) - len(needle)]
    k = int(np.argmax(corr))
    a = np.abs(corr)
    far = np.ones(len(a), bool)
    far[max(0, k - SR): k + SR] = False
    second = a[far].max() if far.any() else 1e-9
    return k, float(corr[k] / (second + 1e-9))


def ytdlp(args):
    return subprocess.run(g.YTDLP + args, capture_output=True, text=True, creationflags=g.NO_WINDOW)


def replay_info(url):
    r = ytdlp(["-J", "--no-playlist", url])
    if r.returncode != 0:
        raise RuntimeError(r.stderr[-300:])
    return json.loads(r.stdout)


def download_section(url, a, b, out_stem, audio_only):
    # Twitch video formats already carry the sound: take one muxed stream. Merging a separate audio-only
    # stream lets the two be cut at different segment boundaries (seen: picture 7.0 s off the sound).
    fmt = "bestaudio/audio_only/worst" if audio_only else "b[height<=1080][fps<=60]/b[height<=1080]/bv*[height<=1080]+ba/b"
    for p in out_stem.parent.glob(out_stem.name + ".*"):
        p.unlink()
    args = ["--no-playlist", "-f", fmt, "--download-sections", f"*{max(0, a):.1f}-{b:.1f}",
            "-o", str(out_stem) + ".%(ext)s", url]
    if not audio_only:
        args += ["--merge-output-format", "mp4"]
        if os.environ.get("REMAKE_EXACT_CUTS"):
            # finished VODs: without this the piece can start at an earlier segment boundary (seen: +7.0 s)
            args += ["--force-keyframes-at-cuts"]
    r = ytdlp(args)
    got = [p for p in out_stem.parent.glob(out_stem.name + ".*") if p.suffix not in (".part", ".ytdl")]
    if not got:
        raise RuntimeError("download failed: " + (r.stderr or "")[-300:])
    return got[0]


def main():
    global LOGF
    ap = argparse.ArgumentParser()
    ap.add_argument("run")
    ap.add_argument("replay")
    ap.add_argument("--only", default="")
    ap.add_argument("--log")
    ap.add_argument("--hooks", help="JSON {run name: {clip number: new on-screen hook}}")
    ap.add_argument("--shift", type=float, help="known replay-minus-recording offset in seconds (skips the estimate)")
    ap.add_argument("--at", default="", help="known replay positions from an earlier match, e.g. 4=36494")
    ap.add_argument("--from-picks", help="JSON list of NEW picks (with 'n' = clip number) for moments that were "
                                         "never clipped live; placed at recording time + --shift")
    a = ap.parse_args()
    LOGF = a.log
    run = Path(a.run)
    stream = json.loads((run / "stream.json").read_text(encoding="utf-8"))
    state = json.loads((run / "state.json").read_text(encoding="utf-8"))
    if a.from_picks:
        if a.shift is None:
            raise SystemExit("--from-picks needs --shift (checked beforehand against the replay)")
        rendered = [{**p, "file": f"backlog/clip_{int(p['n']):02d}_new.mp4"}
                    for p in json.loads(Path(a.from_picks).read_text(encoding="utf-8"))]
    else:
        rendered = [c for c in json.loads((run / "rendered.json").read_text(encoding="utf-8")) if not c.get("skipped")]

    def num(c):
        m = re.search(r"clip_(\d+)_", Path(c.get("file", "")).name)
        return int(m.group(1)) if m else 999
    rendered.sort(key=num)
    hooks = (json.loads(Path(a.hooks).read_text(encoding="utf-8")).get(run.name, {}) if a.hooks else {})
    only = {int(x) for x in a.only.split(",") if x.strip()}
    known_at = {int(k): float(v) for k, v in (x.split("=") for x in a.at.split(",") if "=" in x)}

    info = replay_info(a.replay)
    vod_start = info.get("release_timestamp") or info.get("timestamp")
    rec_start = state.get("started_wall")
    shift = (rec_start - vod_start) if (vod_start and rec_start) else None
    if a.shift is not None:
        shift = a.shift
    log(f"[{stream['streamer']}] replay '{info.get('title')}' {info.get('duration_string')}, "
        f"recording started {('%+.0f s' % shift) if shift is not None else '?'} into it")

    out = run.parent.parent / f"{run.name}-replay" if run.parent.name == "live" else run.parent / f"{run.name}-replay"
    out.mkdir(exist_ok=True)
    (out / "stream.json").write_text(json.dumps({**stream, "url": a.replay, "webpage_url": a.replay,
                                                  "title": f"{stream.get('title')} (remade from replay)"}),
                                     encoding="utf-8")
    tmp = out / "tmp"
    tmp.mkdir(exist_ok=True)
    results_p = out / "rendered.json"
    results = json.loads(results_p.read_text(encoding="utf-8")) if results_p.exists() else []
    done_titles = {r.get("orig_file") for r in results if not r.get("skipped")}

    for c in rendered:
        i = num(c)
        if only and i not in only:
            continue
        if c.get("file") in done_titles:
            log(f"  clip {i}: already remade, skipping")
            continue
        t0 = time.time()
        old = Path(c["file"])
        length = g.parse_ts(c["end"]) - g.parse_ts(c["start"])
        rec_t = g.parse_ts(c["start"])
        try:
            pos = known_at.get(i)
            if pos is None and a.from_picks:
                pos = rec_t + a.shift
            if pos is None and not old.exists():
                raise RuntimeError("original clip file is missing, nothing to match against")
            needle = pcm(old, 1.0, min(20.0, length - 2)) if pos is None else None
            # 1) find it in the replay audio: start narrow around the estimate, widen if needed
            for span in ((180, 900) if pos is None else ()):
                est = rec_t + (shift or 0)
                lo, hi = est - span, est + span + length
                aud = download_section(a.replay, lo, hi, tmp / f"a{i:02d}", audio_only=True)
                hay = pcm(aud)
                if len(hay) < len(needle) + SR:
                    continue
                k, conf = best_match(hay, needle)
                cand = max(0, lo) + k / SR - 1.0
                log(f"  clip {i}: audio match at replay {g.hms(cand)} (confidence {conf:.1f}x, window ±{span}s)")
                if conf >= 2.0:
                    pos = cand
                    break
            if pos is None:
                raise RuntimeError("could not find this moment in the replay audio")
            # replays can have cuts (muted/removed parts): predict the next clip from this one
            shift = pos - rec_t
            # 2) download that piece of video (8 s lead-in so the cut never lands before the file starts)
            lead = 8.0
            vid = download_section(a.replay, pos - lead, pos + length + 3, tmp / f"v{i:02d}", audio_only=False)
            src_start = max(0.0, pos - lead)
            pick = {k: v for k, v in c.items() if not k.startswith("_") and k not in ("file", "layout", "n")}
            pick["_s"], pick["_e"] = pos, pos + length
            if str(i) in hooks:
                pick["hook"] = hooks[str(i)]
            n = i  # keep the original clip number
            info_s = {"streamer": stream["streamer"], "webpage_url": a.replay}
            new, mode = g.render_one(out, info_s, pick, n, None, False, local_src=vid, src_start=src_start)
            note = new.with_suffix(".txt").read_text(encoding="utf-8").strip().splitlines()[-1]
            results.append({**{k: v for k, v in pick.items() if not k.startswith("_")},
                            "start": g.hms(pos), "end": g.hms(pos + length), "file": str(new),
                            "layout": mode, "orig_file": c["file"], "sync": note})
            log(f"  clip {i}: DONE {new.name} ({mode}) {note}  [{time.time() - t0:.0f}s]")
        except Exception as e:
            results.append({"title": c.get("title"), "orig_file": c["file"], "skipped": str(e)[:300]})
            log(f"  clip {i}: FAILED {c.get('title')}: {e}")
        results_p.write_text(json.dumps(results, indent=1, ensure_ascii=False), encoding="utf-8")
        for p in tmp.glob("*"):
            try:
                p.unlink()
            except OSError:
                pass
    shutil.rmtree(tmp, ignore_errors=True)
    ok = [r for r in results if not r.get("skipped")]
    log(f"[{stream['streamer']}] finished: {len(ok)} remade and verified, "
        f"{len(results) - len(ok)} failed. Folder: {out}")


if __name__ == "__main__":
    main()

