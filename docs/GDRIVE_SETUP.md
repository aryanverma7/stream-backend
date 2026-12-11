# Google Drive setup (one time, about 20 minutes)

The editor app keeps the stream VODs, the edited videos and a nightly backup of its database in
your Google Drive. This guide connects it. You only do this once. Use the Google account that has
the Google One plan (the big storage), because that is where the files will live.

You will need: that Google account, the editor's Google email address, and your admin login to the
site.

## Part 1: Make the Google app

1. Go to `https://console.cloud.google.com` and sign in with the Google One account.
2. At the top of the page, open the project picker and create a **new project**. Call it
   "DualBladeX Editor". Wait for it to be created, then make sure it is the selected project.
3. Open the menu and find **APIs & Services**, then the library of APIs. Search for
   **Google Drive API**, open it and press **Enable**.
4. Open **Google Auth Platform** (search for it in the top bar; older consoles call it
   "OAuth consent screen"). Press **Get started** and fill in the short wizard:
   - App name: "DualBladeX Editor". User support email: your own email.
   - Audience: **External**.
   - Contact information: your own email.
   The wizard only covers part of it. The rest lives in the left-hand menu: **Branding**, **Audience**,
   **Clients** and **Data Access**.
5. **Branding.** Check the app name, support email and developer contact email are filled, then add:
   - Application home page: `https://hub.dualbladex.org`
   - Application privacy policy link: `https://hub.dualbladex.org/privacy`
   - Application terms of service link: `https://hub.dualbladex.org/terms`
   - Authorized domains: `dualbladex.org`
   Do **not** upload a logo; a logo makes Google insist on a full verification review. Press **Save**.
6. **Data Access** (optional). Press **Add or remove scopes**, filter for `drive.file`, tick the one ending
   in `.../auth/drive.file` ("See, edit, create and delete only the specific Google Drive files you use
   with this app"), press **Update**, then **Save**. Part 5 adds one more scope;
   add no others. If you skip this, the connect step in Part 3 asks for the same permission anyway.
7. **Publish the app.** Open **Audience**. Under "Publishing status: Testing" press **Publish app**, then
   confirm. If the button is grayed out, Google says which Branding field is still missing. This step
   matters:
   - While the app is in Testing, Google cancels its login every 7 days, and uploads and deletes would
     silently stop working a week after setup.
   - Publishing does not need Google to review anything, because the `drive.file` scope is the
     low-risk kind. You may see a note that the app is "unverified". That is fine, it is only you
     using it.
8. **Clients.** Press **Create client**.
   - Application type: **Web application**.
   - Name: anything, for example "DualBladeX backend".
   - Under **Authorized JavaScript origins**, add `https://hub.dualbladex.org` (Part 5 needs it).
   - Under **Authorized redirect URIs**, add this exact address, with nothing before or after it:
     `https://hub.dualbladex.org/auth/gdrive/callback`
   - Create it. Google shows a **Client ID** and a **Client secret**. Copy both now: Google may not
     show the secret again.

## Part 2: Tell the site

9. Log in to the site as admin and open the dashboard's **Settings** page. Find the **Editor app**
   section and fill in:
   - **Drive client ID**: the Client ID from step 8.
   - **Drive client secret**: the Client secret from step 8.
   - **Drive redirect URI**: `https://hub.dualbladex.org/auth/gdrive/callback` (it may already be filled in).
   - **Editor Google account**: the editor's Google email address. VODs and the brand kit folder are
     shared with this address.
   - Leave **Drive refresh token** empty. The next step fills it in by itself.
   Save the settings.

## Part 3: Connect

10. While still logged in as admin, open `https://hub.dualbladex.org/auth/gdrive/login` in your browser.
11. Google asks which account to use. Choose the Google One account and approve the access it asks
   for. You are sent back to the dashboard.
12. Open Google Drive. You should see a folder called **DualBladeX Editor**, containing three
    folders: **Projects**, **Brand kit** and **Backups**. The Brand kit folder is shared with the
    editor automatically.

If the folder does not appear, run step 10 again. It is safe to repeat. If Google says no refresh
token came back, open your Google account's security page, remove the "DualBladeX Editor" app from
the apps with access, and run step 10 again.

## Part 4: Share links (only if you want no-login links for guests)

A share link lets someone without an account watch one version and leave notes for you to approve.
Their browser plays the file straight from Google, which needs a public API key. That key is public
by design: it only identifies the app, and you restrict it to your site.

1. In the same Google Cloud project, open **APIs & Services > Credentials > Create credentials > API key**.
2. Click the new key. Under **Application restrictions** choose **Websites** and add
   `https://hub.dualbladex.org/*`.
3. Under **API restrictions** choose **Restrict key** and tick **Google Drive API**. Save.
4. In the dashboard, open **Settings > Editor app > Drive public API key**, paste the key and save.

While a link is live, that one file is viewable by anyone who has the link. Google limits how often
a public file can be downloaded, so links suit a few viewers, not an audience. If the Mac Mini is off
when a link expires, the file stays shared until it is back on; if it starts with a clock it cannot
trust, it revokes every live link at once, and you make a new one.

## Part 5: The editor's own Google sign-in

The editor watches and downloads files with their own Google account, so the site never gives their
browser the key to every file the app made. Do this once, in the same Google Cloud project:

1. Open **Google Auth Platform > Clients** (older consoles: **Credentials**) and open the client from
   Part 1. Under **Authorized JavaScript origins** add `https://hub.dualbladex.org`. Save. Google can
   take a while to apply it.
2. Open **Data Access > Add or remove scopes**, tick the one ending in `.../auth/drive.readonly`, press
   **Update**, then **Save**.
3. If the app is still in **Testing**, open **Audience** and add the editor's Google email under **Test users**.
4. In the dashboard's **Settings > Editor app**, check that **Editor Google account** is that same email.

Google calls `drive.readonly` a restricted scope. Until Google reviews the app, the editor sees a
"Google hasn't verified this app" page and continues with **Advanced**.

## What lives where

- **Projects**: one folder per stream VOD or tape, named like `2026-10-24 Stream title`, with a subfolder
  for each video, clip or reel. Edited files are named `v1 - filename`, `v2 - filename`, and so on.
- **Backups**: a copy of the app's database every night around 4 AM. The newest 7 are kept.
- **Brand kit**: yours to fill with logos and overlays. The editor can read it.

Only files made by this app are visible to it. It cannot see the rest of your Drive.

## The editor's leave

Leave is kept in the app's database, not on Drive. The editor (or you) can take sick days and exam days
from the editor page; they are granted at once. The allowance is in Settings > Editor app: "Sick leave per
month" (default 2) and "Exam leave per quarter" (default 4, quarters are Jan-Mar, Apr-Jun, Jul-Sep,
Oct-Dec). Unused days do not carry over, and a cancelled day is given back. When the editor takes or
cancels leave you get a Discord DM straight away. A week with leave is judged by minutes, and its target
is cut by one seventh per leave day.

Open the dashboard and the editor in a browser profile with no extensions: an extension can read
every page you open, including your comments and the editor's Drive links.

## If the database is ever corrupted

The app's database (`app.db` on the Mac Mini) holds the projects, comments and logins. A corrupt
database does not stop the backend from starting: the overlays, chat commands and dashboard pages
keep working, but logging in and every editor-app call fail with a database error, and the log
complains about the database being corrupt or "malformed". When that happens, do this. The app
will not quietly start a fresh empty one, on purpose.

1. Stop the backend.
2. In Google Drive, open **DualBladeX Editor**, then **Backups**, and download the newest
   `app-YYYY-MM-DD.db` (the one with the latest date).
3. On the Mac Mini, put that file where the database lives (the **Database path** setting, or by
   default `app.db` next to `main.py`), replacing the broken one. Also delete any `app.db-wal` and
   `app.db-shm` files next to it.
4. Start the backend again.

You lose at most what happened since the last backup (up to a day). Drive itself still has all the videos.
