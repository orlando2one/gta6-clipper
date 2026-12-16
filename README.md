# GTA 6 Clipper

Turns GTA 6 streams (YouTube, Twitch, Kick) into vertical clips ready to post: facecam on top, gameplay
below, a hook title, word-by-word captions, and a post caption with hashtags.

- `skills/gta6-clipper`: Claude Code skill that clips finished streams and VODs.
- `skills/gta6-live-clipper`: Claude Code skill that clips streams while they are live.
- `GTA6-Clips/`: a local dashboard of every run, clip and pick (ships with a small demo run).

It downloads audio first, transcribes on your PC (faster-whisper), finds loud moments and chat spikes,
has Claude pick the best moments, then downloads only the minutes it needs. No API keys required.

## Quick start (Windows 10/11)

Needs [Python 3](https://www.python.org/downloads/) and [Claude Code](https://claude.com/claude-code).

1. Clone: `git clone https://github.com/<you>/gta6-clipper` and `cd gta6-clipper`
2. Install: `powershell -ExecutionPolicy Bypass -File install.ps1` (copies the skills to `~\.claude\skills`,
   the dashboard to `~\GTA6-Clips`, and installs ffmpeg, yt-dlp and the speech model, about 500 MB)
3. Run: in Claude Code say `clip this stream <link>`. See the results with
   `python ~\GTA6-Clips\dashboard_server.py` and open http://127.0.0.1:8765

The dashboard shows a demo run until your first real one exists.

## Settings (optional)

- `GTA6-Clips\config.json` (copy from `config.example.json`): dashboard port, skills folder, and your
  channel's Shorts URL so posted clips get marked automatically.
- `skills\gta6-clipper\.env` (copy from `.env.example`): Twitch app ID and secret to include Twitch in discovery.
- `~\GTA6-Clips\watchlist.json`: streamers the live clipper watches (see `skills/gta6-live-clipper/SKILL.md`).
- `skills\gta6-clipper\facecam_boxes.json`: fixed facecam positions for streamers whose cam the face finder misses.
