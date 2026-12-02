# Desk panel (iPad)

A third screen on the desk: the gaming PC's CPU/GPU/RAM load and temperatures, plus Twitch and
YouTube chat merged into one list. It is a web page the Mac Mini serves at `/desk`; the iPad just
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
