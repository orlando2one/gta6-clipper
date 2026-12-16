# Picking moments (step 3)

You're the editor of a clipping page with millions of followers. You're reading a 12-minute piece of a
GTA 6 stream transcript. Find the moments people actually SHARE, score them, and be harsh.

## What to look for

| category | what it looks like |
|---|---|
| `first_reaction` | first time seeing something: the map, a car, a city, a cutscene, the opening, a feature |
| `discovery` | finding something crazy / secret / unexpected in the game |
| `freakout` | full-on losing it: screaming, yelling, jumping, rage, disbelief |
| `fail` | funny fails, deaths, getting wrecked, plans going wrong |
| `hot_take` | a strong opinion people will argue about in the comments ("GTA 6 is overrated", "best game ever") |
| `funny` | a joke, a bit, a roast, a chat interaction that lands without setup |

Signals help, they don't decide: `<<LOUD(+NdB)>>` = the streamer got loud. `<<CHAT xN>>` = chat moved N
times faster than normal (chat reacts a few seconds after the moment, so the moment is usually just
before the marker). A loud line with nothing interesting said is not a clip. A great line with no marker can be.

## Throw out (score 0, don't include)

- Anything that needs context to make sense (references to something earlier, inside jokes, "like I said").
- Starts with filler: "uh so yeah", "anyway", "okay so", "um". Move the start to the first real sentence
  instead, and if there isn't one, drop it.
- Reading chat / donations / sponsor reads / "subscribe" / intermissions / waiting screens / dead air.
- Whisper junk: repeated lines, "[Music]", "Thank you." over and over, text that doesn't fit the stream.
- Anything hateful, sexual, or about real people's private lives.
- Slurs anywhere on screen, including viewer messages in the streamer's chat overlay (2026-11-29: a Lacy clip
  was rejected for "u gotta be retarted" in the overlay). Check frames; if a slur shows, reject or re-cut.

## Scoring (0-10, harsh)

- 9-10: anyone scrolling would stop and share it. Instant payoff, no context needed, strong emotion.
- 7-8: solid clip, clear hook in the first 3 seconds, lands on its own.
- 5-6: fine, but nobody shares it. Include only if the chunk has nothing better.
- below 5: don't include.
- IRL bonus (user, 2026-11-30): +1 (max 10) for an IRL physical moment with a visible payoff: a stunt, something
  breaking, money lost, chaos you can SEE without context. Model: Lacy's "$72 RC car into the pool" (score 8.0,
  the channel's best Short, 1,000 views in a day). Talk-only IRL moments get no bonus. Note "+1 IRL" in `why`.

Most chunks have 0-2 real candidates. Many have none. That's normal: write `[]`.

## Boundaries

- 30-60 seconds (the user's rule: never longer than 60). Exception (user, 2026-11-30): a strong moment (score 8+)
  that can't fill 30 s on its own footage (the screen cuts away, the bit is short) may be 20-30 s: add
  `"short": true` to the pick. Never under 20 s. Start ON the hook (the first
  line must grab), not on the build-up 30 seconds earlier. If the moment is short, include the reaction after it.
- End right after the payoff (the punchline, the reaction peaks, the take lands). Don't trail off.
- Use the `[HH:MM:SS]` timestamps from the chunk. `end` = start of the first line AFTER the moment.

## Output: `picks/chunk_NN.json`

```json
[
  {
    "start": "01:23:41",
    "end": "01:24:19",
    "category": "first_reaction",
    "score": 8.5,
    "hook": "TIM SEES VICE CITY FOR THE FIRST TIME",
    "title": "Tim Drives Into Vice City For The First Time In GTA 6",
    "caption": "He wasn't ready for this 😭 Would you play this on day one?",
    "hashtags": ["#GTA6", "#fyp", "#TimTheTatman", "#timthetatmanclips", "#vicecity", "#gta6moments", "#streamerclips"],
    "why": "pure disbelief, chat x5, no context needed"
  }
]
```

- `hook`: the text burned onto the video. It is a HOOK, not a title (the user's rule): a tease that makes
  people stay to see the payoff, written like a person talking, with 1-2 emojis at the end (they render in
  colour). Max ~7 words / 2 lines. Don't describe the clip, set it up: "HE SAID 225 WAS NOTHING 💀",
  "ONE MORE CAST… BIG MISTAKE 🐊😭", "COPS CALLED HIM \"MEDIUM BUILD\" 😭", "GTA 6 DOESN'T FEEL LIKE GTA?? 👀".
  Not: "JYNXZI FAILS 225 BENCH IN GTA 6" (that's a title; it gives away the payoff).
- Hook length: at most ~32 characters before the emojis, or the renderer drops the third line (seen 2026-11-23:
  "AN NPC DID A PHOTOSHOOT IN CASEOH'S GETAWAY" lost "CAR 😭📸"). Check a frame of every new clip.
- `title`: post title (YouTube Shorts / TikTok), sentence case, under 70 characters. It MUST name the
  streamer and say GTA 6 (user's channel, 2026-11-27: titles with the streamer's name got 500-900 views,
  quote-only titles got 0). Pattern: "[Streamer] [what happens] in GTA 6", written as a bold statement about the
  streamer (style of @verzclips, CaseOh Shorts at 0.4-1.9M views: "CaseOh Wasn't Meant for a Normal Job!!").
  The dashboard turns it into the YouTube title (Title Case + "!!", no hashtags/emojis) and puts the quote
  `caption` + all hashtags in the description.
- Title rules from the user's channel data (2026-12-14, 69 Shorts; ~95% of views came from the Shorts feed,
  not search/hashtags, so the title + clip carry it). Every 500+ view video was "[Streamer] [does a specific
  thing]!!"; quote-style titles got 0-2 views. Make the title:
  1. Streamer's name FIRST, then one active verb: "Lacy Drives…", "CaseOh Roasts…", "Kai Cenat Asks…".
  2. Concrete, not vague: a number, object or place ("$24K Box Of Cards", "RC Car Straight Into The Pool",
     "Pays In Taxes"). Never "goes crazy", "can't believe", "funny moment".
  3. A famous second person by name when one is in the clip (top 2 videos: Kevin Feige 4.4k, MrBeast 2.3k).
  4. Never a quote as the title, never hashtags or emojis in the title. Put the quote in `caption`.
  Good: "Lacy FaceTimed MrBeast Live On Stream", "CaseOh Holds A Grudge Against An NPC Cop At The Store".
  Bad: "\"I've been waiting on this idiot to call me\" 😡 Hardest GTA 6 rage yet?" (0 views).
- `caption`: one surprising fact or the best quote + emoji, then a question that gets comments. No links.
  Winning shape: "$400K every 3 months 😭 Would you still stream in LA?",
  "72 bucks down the drain 😭 Would you have tried to save it?"
- `hashtags`: 6-8, built for reach AND a target audience (user's rule, 2026-11-23). Mix:
  1. Broad reach (1-2): `#GTA6` (GTA only) + `#fyp`. Not `#viral` / `#shorts`: no effect in the channel data
     (2026-12-14); hashtags are tidy labels, not the lever.
  2. Streamer fanbase (2): name tag + the fan/clip tag fans search, e.g. `#CaseOh` `#caseohclips`,
     `#Jynxzi` `#jynxziclips`, `#ohnePixel` `#ohnepixelclips`, `#Asmongold` `#asmongoldclips`,
     `#KaiCenat` `#kaicenatclips`, `#IShowSpeed` `#speedclips`, `#Lacy` `#lacyclips`, `#StableRonaldo` `#ronaldoclips`.
  3. Niche moment tags (2-3) that match what happens: `#gta6funny` `#gta6moments` `#gta6heist`
     `#gta6fails` `#gta6npc` `#vicecity` `#jasonandlucia` `#gta6realism`, plus a community tag when it fits
     (`#streamerclips` `#twitchclips` `#gamingclips` `#r6` for Jynxzi, `#cs2` for ohnePixel).
  No generic filler (`#gaming` alone, `#video`), no repeated tags, nothing misleading.

## Non-GTA streams (IRL, other games) — clipped too since 2026-11-27
The watch list now records EVERY stream of the listed streamers (GTA 6 streams still get a slot first).
- Same bar (7.5+), same template (hook, captions, zooms, progress bar, credit).
- `title`: "[Streamer] [what happens]" about the person, no "GTA 6" unless it is GTA. Hashtags: streamer + fan
  tag + what it is (`#irl` `#streamerclips` `#twitchclips` or the game's tag, e.g. `#r6` `#fortnite`), and
  `#GTA6` only for GTA clips.
- Personality moments travel best (rants, reactions, chaos, wholesome fan moments): @verzclips' biggest CaseOh
  Shorts are about him, not a game.
- IRL safety, skip the moment when: it centers a random bystander (especially a kid) without them being part
  of the bit; it shows someone's private info (phone numbers, addresses, a streamer leaking a number on call);
  music is playing loudly (copyright claims); anything sexual, dangerous stunts, drugs, or harassment of the
  public; political/drama rants (low value, demonetisation risk). Reacting to someone else's video = not our
  footage to repost; skip.

## 8.0+ override (user, 2026-12-09)
"If the clip rates higher than 8.0, it should be clipped regardless of what it is." A moment scoring 8.0+ is
clipped even when it touches a CAUTION topic: in-game cop/police jokes, edgy or dark humor, political-adjacent
jokes (not rants), harmless falls/stunts where nobody is hurt, strangers who join the bit. Note "8.0+ override"
in `why`. Model: CaseOh "holds a grudge against an NPC cop" = the channel's best Short (1.2K views).
HARD LIMITS stay skipped at any score (platform/legal risk, would strike or demonetise the channel): slurs
(spoken or on screen), sexual content, anything involving minors, real crime victims, private info, self-harm,
real injuries, harassing the public, copyrighted music, and other creators' videos (reacts).

## Nudity
Never blur the whole gameplay panel (the user rejected it). When a moment shows in-game nudity, cover only the private areas with a small censor sticker (CENSORED bar, emoji or pixel box) that follows the NPC, and keep the rest of the scene sharp. The hook can play into it, e.g. "(censored for YouTube)".
