# Desk panel (iPad)

A third screen on the desk, in three tabs: the gaming PC's load and temperatures beside the merged
Twitch, YouTube and Kick chat; music and the bet/dare buttons; channel numbers and AI usage (Claude and Gemini). It is a web page the Mac Mini serves at `/desk`; the iPad just
shows it. The gaming PC only runs LibreHardwareMonitor, and the Mac Mini asks it for numbers every
2 seconds while the panel is open. With the iPad off it only checks once every 30 seconds, so the
admin dashboard's Status page can show whether the hardware monitor is reachable.

![Desk panel](desk-panel.png)

## 1. On the gaming PC: LibreHardwareMonitor

1. Download LibreHardwareMonitor from its GitHub releases page
   (github.com/LibreHardwareMonitor/LibreHardwareMonitor/releases), unzip it somewhere permanent
   (for example `C:\Tools\LibreHardwareMonitor`) and run `LibreHardwareMonitor.exe` as administrator
   once (it needs that to read the CPU sensors).
2. **Options > Remote Web Server > Run**. The port is 8085 (Options > Remote Web Server > Port).
   Check it works on the PC itself: open `http://localhost:8085/data.json` in a browser.
3. **Options > Run On Windows Startup**, **Options > Start Minimized** and **Options > Minimize To Tray**,
   so it is always there after a reboot without a window.
4. Windows Firewall: allow TCP 8085 in for the **private** network only. In an administrator
   PowerShell:

   ```powershell
   New-NetFirewallRule -DisplayName "LibreHardwareMonitor web" -Direction Inbound -Protocol TCP -LocalPort 8085 -Profile Private -Action Allow
   ```

   The home network must be set to Private (Settings > Network & Internet > your connection).
5. Note the PC's LAN address (`ipconfig`, the IPv4 address, e.g. `192.168.1.20`). Giving the PC a
   fixed address in the router keeps it from changing.

## 2. On the Mac Mini: Settings

In the admin dashboard, Settings > **Desk panel** > **PC stats address**:
`http://192.168.1.20:8085/data.json` (your PC's address). Save. Empty turns the stats off; the
panel then says "PC stats address not set".

## 3. On the iPad

1. Open Safari and go to `https://<your public site host>/desk`
   (or on the home network `http://<Mac Mini LAN address>:8765/desk`). No login is needed: the page
   shows only chat that is already public and the PC's temperatures.
2. Share > **Add to Home Screen**. Open it from the new icon: it runs full screen with no Safari bars.
3. A web page cannot keep an iPad awake, so set **Settings > Display & Brightness > Auto-Lock > Never**.
4. Keep it on the charger.

## The tabs

The panel opens on **Live** the first time, then on whichever tab was open last.

- **Live**: RIG and CHAT side by side (one above the other in portrait).
- **Music & Games**: the bet and dare buttons, then what Spotify is playing (cover, who requested it, progress),
  previous / play or pause / next, volume down and up (5 % a tap) and the next 3 songs in the queue. An amber dot on the
  tab means a bet or dare is live.
- **Channel & AI**: followers (YouTube: subscribers), today's change and live viewers for each
  platform, the follower goal (all three platforms added together), then **AI usage**: a card per Claude role and one
  for Gemini.

The buttons, the queue and AI usage need the desk key: open `/desk#key=<key>`
once, or tap **Enter desk key** on Music & Games. A new `#key=` typed into an open page is taken straight away.

- **Change today**: from 12:00 AM to 11:59 PM (the Mac Mini's clock), compared with the last count stored before
  midnight. Counts are stored every 10 minutes, but only while the panel or a stats overlay is open, and kept 8 days.
  If the history only starts today, or nothing was stored yesterday, the panel says "since" and the time it starts
  from. YouTube rounds
  its subscriber count, so small changes there do not show.
- **Loading**: opening the page shows a full-screen LOADING with a spinning star until the first connection or data
  (10 seconds at most). After that, four small moving red bars beside a panel's title mean that panel is waiting for its
  data, or is taking more than a quarter of a second to reload. A tapped button turns striped until the answer is in,
  and the buttons beside it fade and ignore taps. A request without an answer fails after 15 seconds. With Reduce
  Motion on, all three stand still.
- **Music messages**: "No active device" means Spotify has to be playing somewhere first. Some devices do not allow
  their volume to be changed from outside; the panel says so.
- **Claude**: each role's 5-hour and weekly use with the reset times, and whether the week's allowance will last at
  this pace. In solo mode only the primary shows. After 20 minutes without news it goes grey: "the PC is off or duo is
  not running". The last report survives a backend restart. The numbers are only
  given out with the desk key; the public widget socket just says that they changed. A window that is 80% used or more
  turns amber.
- **Gemini**: the balance left with a used bar and its refresh date ("Balance not set" until one is entered on the PC),
  requests today and when that count resets (midnight in Los Angeles, shown in the iPad's time), and what was spent
  this month. Google has no way to ask for these, so the PC counts its own calls: every figure is an estimate. An amber
  "Google refused the last call (limit reached)" stays until a later call works. No Gemini card means the PC's duo does
  not send it yet. Its **Chat** part is the Gemini app, which has limits (every 5 hours, and weekly) but no way to ask for
  them: it counts the PC's own chat checks, and shows the two percentages only after you type them in on the PC
  (`duo gemini-chat <5h %> --week <%>`), with the time you did. The 5-hour one goes away after 5 hours, the weekly one
  after 7 days. No Chat part means the chat was never used.

### For the PC's duo: sending AI usage

`POST /api/desk/claude-usage` with header `X-Desk-Key`, JSON, at most 8192 bytes. Every key below must be there and no
others, except `gemini` and `gemini_chat`, which may be left out or `null`; `five_hour`, `seven_day`, `forecast` and the times may be `null`; `secondary` may be left out. Times are Unix
seconds. A wrong body gets 400 with the reason, an oversize one 413, a wrong key 403.

```json
{"sent_at": 1796300000, "mode": "team", "roles": {"primary": {
  "five_hour": {"used": 42, "resets_at": 1796310000}, "seven_day": {"used": 71, "resets_at": 1796600000},
  "forecast": {"runs_out_at": 1796500000, "lasts": false}, "signed_out": false}},
 "gemini": {"requests_today": 12, "day_resets_at": 1798012800, "today_usd": 0.04, "month_usd": 0.31,
  "left_usd": 9.69, "credit_usd": 10, "refresh_at": 1800000000, "blocked_at": null},
 "gemini_chat": {"checks_5h": 2, "checks_week": 9, "used_5h_pct": 35, "used_week_pct": 60, "set_at": 1798000000}}
```

In `gemini`, dollars run from 0 to 100000 and requests from 0 to 1000000. `left_usd`, `credit_usd` and `refresh_at` are
`null` until a balance is entered; `blocked_at` is the time of the newest refusal, `null` once a later call works.

In `gemini_chat` everything but `set_at` is a whole number: checks from 0 to 1000000, percentages from 0 to 100 or `null`
when not known. `set_at` is when the percentages were typed in, `null` when neither is known.

## Reading it

- On each tile (under the value in landscape, top right in portrait), **AVG / HI / LO** is that value's average, highest and lowest this session. The line
  under RIG says when the session started. A session starts when the PC answers after 15 minutes of
  silence (so switching the PC off for the night starts fresh). The Mac Mini keeps checking every
  30 seconds with the iPad off, so the session covers the whole time the PC is on, not just while
  the panel is open. The average is weighted by time. Restarting the backend or changing the PC stats
  address also starts a new session.
- Tuned for a Ryzen 7 7700X and an RTX 4070 Super. CPU: amber at 88 °C, red at 95 °C (the 7700X is built to run up
  to 95 °C under heavy load, so short visits there are normal; sitting at 95 while gaming is not). GPU core: amber
  at 80 °C, red at 87 °C (normal gaming is 60-75 °C). GPU hot spot: amber at 92 °C, red at 100 °C.
- The tiles go grey with a message when the PC has not answered for 6 seconds: "PC unreachable"
  (LHM closed, web server off, firewall, wrong address), "Bad data from LibreHardwareMonitor"
  (the address points at something else). The Mac Mini logs each outage once.
- The dot next to CHAT is green while the chat connection is up. The last 150 messages are kept.
