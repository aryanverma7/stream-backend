# Bets and dares

Viewer mini games on the same Cloudbot points as the roulette. They work in any game. Deadlock and GTA 6 get
ready-made bet presets.

## Bets (`stream/bets.py`)

All stakes go into one pot. When the result is called, the viewers who picked it split the pot in proportion
to their stakes. If nobody picked the result, everyone gets their stake back.

| Who | Chat | What |
|---|---|---|
| streamer / mod | `!bet open win` | open a preset (`win`, `lane`, `die10`, `deaths`, `firsttry`, `wanted`) |
| streamer / mod | `!bet open Top 3? \| yes \| no` | open a custom bet with 2 to 4 one-word options |
| viewer | `!bet open win yes 500` | start a preset bet, backed by your own stake (below) |
| viewer | `!bet yes 500` (or `!bet 1 500`) | stake points; topping up the same side is allowed |
| anyone | `!bet` | the bet and how it stands |
| streamer / mod | `!bet lock` | stop stakes early (the window locks the bet itself after `bet_window_seconds`) |
| streamer / mod | `!bet result yes` | call it and pay the winners |
| streamer / mod | `!bet +1`, `!bet -1`, `!bet finish` | counted bets (below) |
| streamer / mod | `!bet cancel` | refund everyone |

**Viewers start bets.** Any viewer can open a preset with their own stake on one side, then everyone else joins
in. Guardrails: presets only (no custom questions on stream), at least `bet_viewer_open_min_stake` (100) on their
side, `bet_viewer_open_cooldown_seconds` (300) between viewer-opened bets, and one bet at a time. A preset's
`"game"` must match the Twitch category when the backend knows it (it does while Discord live announcements are
on), so nobody opens a GTA bet during Deadlock. `bet_viewer_presets` limits which presets viewers may open, and
`bet_viewer_open: false` turns it off. Viewers can't lock or call a bet: the screen, the buttons or a mod settles
it, and a bet nobody settles is refunded.

**Counted bets** (`deaths`, `die10`) settle themselves. Tap +1 for each death. When the count passes the line,
the bet pays "over" right away. Tap Finish when the mission ends (or at 10:00) and it pays "under". Add your
own by giving a preset `"counter": {"label": "Deaths", "line": 2.5, "over": "over", "under": "under"}`.

A bet nobody calls is cancelled and refunded after `bet_auto_cancel_minutes` (45 by default).

## Dares (`stream/dares.py`)

A viewer types `!dare win a 1v1 against Haze` and pays `dare_cost` (5000 by default). The dare overlay shows it
and the Mac mini reads it aloud. You answer with `!dare accept` (the points are kept) or `!dare decline` (they
are refunded). An unanswered dare is declined and refunded after `dare_decision_seconds`. After accepting, use
`!dare done` or `!dare failed`. `!dare skip` declines it and stops the voice.

Checks run before a dare is charged or spoken: it must fit `dare_max_length`, contain no links, and contain
none of `dare_blocked_words`. **Fill in `dare_blocked_words` before going live**, because viewer text is read on
stream.

The voice is macOS `say` on the Mac mini, saved as a WAV file that the dare overlay plays, so the sound goes
through OBS. Change the voice with `dare_tts_voice` (`say -v '?'` lists the voices). Turn it off with
`dare_tts_enabled`.

## Who counts as a mod

The streamer (`streamlabs_channel`, or the roulette's `roulette_agent_command_users`) plus anyone in
`minigame_controller_users`. For YouTube, add `youtube:<channel id>` (the UC... id, never a name, because anyone can copy a YouTube name). Streamer.bot does not pass chat
roles through, so mods have to be listed here.

## The iPad / phone buttons

Set `desk_control_key` to any long random text (at least 12 characters). Then open
`https://hub.dualbladex.org/desk#key=<that key>` once on the iPad or phone. The page remembers the key. The
key is never sent in the URL, so it stays out of logs.

A button bar then appears at the bottom of the desk panel and changes with what is running:

- nothing running: one button per bet preset, to open it
- a bet: one button per result (tap twice to confirm), Lock, and Cancel & refund
- a counted bet: − / count / +1 Deaths, and Finish
- a dare: Accept / Decline, then Done / Failed

Without the key the desk panel looks the same as before.

## Restarts

Stakes and a waiting dare are saved in `app.db`. If the backend restarts in the middle, they are refunded
once Streamer.bot reconnects. If it doesn't reconnect within two minutes, the log says who is owed what.

## GTA 6: settling from the screen (`stream/game_ocr.py`)

GTA 6 comes from the PS5 through the capture card and Veyra, so the PC agent (pc-ocr) can screenshot it. While
a bet that settles from the screen is open (`deaths`, `firsttry`, `wanted`), the heartbeat answer tells the
agent to watch. It then sends the middle band of the screen about once a second. The Mac mini reads it with
Tesseract and looks for:

| Event | Default words | deaths | firsttry | wanted |
|---|---|---|---|---|
| wasted | WASTED | +1 | | no |
| busted | BUSTED | | | no |
| failed | MISSION FAILED, FAILED | | no | |
| passed | none (off by default, see below) | finish | yes | |

The deaths count runs across retries: a death shows WASTED and then the Failed screen, so `failed` leaves it
alone and only the pass settles it.

A preset can carry its own `"auto": {"wasted": "+1", "passed": "finish"}`. Each action is an option name, `+1`
or `finish`.

**`gta_ocr_mode` starts at `act`**: a spotted event settles the bet. Checked on 19 h of real VODs, it caught every
banner; its false alarms came from non-game screens, most of them "passed". So **`passed` has no words by default**:
finish those bets with the desk button, or turn it on with `"gta_ocr_keywords": {"passed": ["MISSION PASSED", "PASSED"]}`.
Set the mode to `log` to only spot and log events: they show in `/api/status` → `game_ocr` and
each matched frame is saved to `logs/gta-ocr/` (the last 60, plus a sample every 30 s in `logs/gta-ocr/samples/`, kept apart, so a missed banner can be found too), but no bet is touched. Look at
those frames and the log lines (`Game screen: WASTED ...`) to adjust `gta_ocr_keywords`. Only the events you list change,
and `[]` turns one off. Set it to `off` to stop the watching entirely. The desk-panel buttons work in every mode.

## Deadlock: settling the `win` bet from the screen

Deadlock runs on the gaming PC itself, so the same PC agent reads it. While a `win` bet is open, the agent sends
the middle of the screen, and the Mac mini looks for **VICTORY** (pays `yes`) or **DEFEAT** (pays `no`) on the
end-of-match screen. The other Deadlock presets (`lane`, `die10`) stay on the buttons.

It has its own switch, **`deadlock_ocr_mode`**, which also starts at `act`; set either to `log` on its own
while it is being checked. Matched frames go to the same `logs/gta-ocr/` folder (`...-victory.png`, `...-defeat.png`).
Deadlock has to run borderless or windowed, because Windows screenshots of exclusive full screen can come out black.
