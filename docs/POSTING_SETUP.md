# Auto-posting setup: YouTube and Instagram (one time)

The hub posts your good-to-go reels to YouTube Shorts and Instagram. It needs one login for each. You do this once.

You need: your admin login to the hub, the Google account that owns the YouTube channel, and your Instagram account. In this guide
the hub is `https://hub.dualbladex.org`. If "Public URL" in Settings says something else, use that everywhere below.

Google and Meta rename buttons now and then. If a name is a little different, take the closest one.

## Part 1: YouTube

This uses the Google app you already made for Google Drive (`docs/GDRIVE_SETUP.md`). The Drive login itself is not touched.

1. Open `https://console.cloud.google.com` with the account you made that app with, and pick its project at the top
   ("DualBladeX Editor").
2. Open **APIs & Services > Library**. Search for each of these two, open it and press **Enable**:
   - **YouTube Data API v3**
   - **YouTube Analytics API**
3. Open **Google Auth Platform > Clients** and click the web client you made for Drive. Under **Authorized redirect URIs** press
   **Add URI**, paste this, and press **Save**. Leave the addresses that are already there.
   `https://hub.dualbladex.org/auth/youtube/callback`
   Google can take from 5 minutes to a few hours to accept a new address.
4. Open **Google Auth Platform > Data Access** and press **Add or remove scopes**. Under "Manually add scopes" paste these three
   lines, press **Add to table**, then **Update**, then **Save**:
   ```
   https://www.googleapis.com/auth/youtube.upload
   https://www.googleapis.com/auth/youtube.readonly
   https://www.googleapis.com/auth/yt-analytics.readonly
   ```
5. Open **Google Auth Platform > Audience** and look at **Publishing status**. **It must say "In production".** If it says
   "Testing", press **Publish app** and confirm. **An app left in "Testing" loses its login after 7 days, every time**, and posting
   stops until you connect again. If you connected while it still said "Testing", connect once more after publishing.
6. Open `https://hub.dualbladex.org/auth/youtube/login` in the browser where you are signed in to the hub.
   - Pick the account, and the channel, the reels should go to.
   - Google warns that it has not verified this app. It is your own app: press **Advanced**, then **Go to DualBladeX Editor**.
     You do not need Google's verification for yourself.
   - **Tick every box**, then **Continue**.
7. You land on `/reels`. The channel's name is now stored with the login. If you see an error instead, it says what to do.

For your own cover pictures the channel must be verified with a phone number: `https://www.youtube.com/verify`. Without that the
reel is still posted, with a note that YouTube refused the cover.

## Part 2: Instagram

### Your Instagram account

1. In the Instagram app: **Settings > Account type and tools**. It must be a professional account (**Creator** or **Business**). If
   not, press **Switch to professional account**. It must also be public.

### The Meta app

2. Open `https://developers.facebook.com/apps` and sign in with your Facebook account. The first time it asks you to register as a
   developer.
3. Press **Create app**. Skip connecting a business for now. As use case choose **Other**, then **Next**; as type choose
   **Business**, then **Next**. Give it a name such as "DualBladeX reels" and your email, and create it.
4. On the app's dashboard scroll to **Instagram** and press **Set up**. In the left menu open
   **Instagram > API setup with Instagram login**.
5. On that page, in the step about access tokens, press **Add account** and sign in with your Instagram account. If the page says
   the account needs a role first: open **App roles > Roles**, add your Instagram name there, accept the invitation on Instagram's
   website, and come back.
6. In the step **Set up Instagram business login** press **Set up**, paste this as the redirect URL, and save:
   `https://hub.dualbladex.org/auth/instagram/callback`
7. At the top of the same page are the **Instagram app ID** and the **Instagram app secret** (press **Show**). These are not the
   "App ID" and "App secret" under App settings.
8. In the hub open **Settings > Reel ratings** and fill in **Instagram app ID** and **Instagram app secret**. Save.

You can leave the app in development mode, and App Review is not needed: Meta asks for that only when an app serves accounts
that are not yours.

### Connect

9. Open `https://hub.dualbladex.org/auth/instagram/login` in the browser where you are signed in to the hub. Sign in to
   Instagram, leave every switch on, and press **Allow**. You land on `/reels`.

The hub renews this login by itself every week. It ends only when the hub is off for 60 days, you change your Instagram password, or
you remove the app on Instagram. Then you get a Discord message with the link to connect again.

## Part 3: Switch on

Nothing is posted until you say so. Look at the schedule on `/reels` first, then switch posting on there. Switching on is refused
while one of the two logins is missing.

## When something goes wrong

| What you see | What to do |
|---|---|
| Discord: the YouTube login stopped working, about a week after connecting | The Google app is still in "Testing": Part 1, step 5, then step 6 |
| Google: `redirect_uri_mismatch` | The address of Part 1, step 3 is missing or has a typo, or Google has not taken it over yet |
| "tick every box" | Connect again and tick all of them |
| "Google would not say which channel this is" | One of the two APIs of Part 1, step 2 is not enabled |
| Instagram: "Invalid redirect_uri" | Compare the address of Part 2, step 6 letter by letter |
| "Instagram refused the login" | The app ID or secret in Settings is the Meta app's instead of Instagram's: Part 2, step 7 |
| A post says "may or may not be posted" | Look on the platform, then press **Posted** or **Try again** on `/reels` |
