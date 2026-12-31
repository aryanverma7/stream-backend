"""
Setting metadata, secret masking and write validation for /api/config.

One source for the settings page: FIELDS describes every key in
config.example.json; keys it does not know come from `_custom_fields` or are
inferred. Secrets never leave the server - GET sends SECRET_MASK instead, and
a PUT carrying the mask back is treated as "unchanged".
"""
import json
import math
import re
from pathlib import Path

SECRET_MASK = "•" * 8
FIELD_TYPES = ("number", "text", "bool", "list", "table", "json", "secret")
_LS, _TY, _SB, _PT, _RL, _OC, _RK, _SP, _GR, _FG, _BR, _MG, _DP, _DL, _DN, _ED, _FF, _RR = (
    "Login & site", "Twitch, YouTube & Kick", "Streamer.bot", "Points (Cloudbot)", "Roulette", "Credit OCR",
    "Rank (!rank)", "Spotify", "Greeter", "Follower goal", "Break screen", "Bets & dares", "Desk panel",
    "Discord go-live", "Discord notifications", "Editor app", "Flat finder", "Reel ratings")
SECTIONS = [_LS, _TY, _SB, _PT, _RL, _OC, _RK, _SP, _GR, _FG, _BR, _MG, _DP, _DL, _DN, _ED, _FF, _RR, "Other"]

_SECRET_RE = re.compile(r"secret|token|password|api_key|webhook", re.I)
_KEY_RE = re.compile(r"^[a-z][a-z0-9_]*$")
DISCORD_ID_KEYS = ("editor_discord_user_id", "streamer_discord_user_id")
_DISCORD_ID_RE = re.compile(r"^<@!?([0-9]+)>$|^([0-9]+)$")
DISCORD_ID_HELP = ("Paste the numeric user ID: Discord > Settings > Advanced > Developer Mode on,"
                   " then right-click the person > Copy User ID.")


def clean_discord_id(value) -> "str | None":
    """'' or 17-20 digits (spaces and a <@id>/<@!id> mention wrapper removed); None when not an id."""
    s = "".join(str(value or "").split())
    m = _DISCORD_ID_RE.match(s)
    if not s:
        return ""
    digits = m and (m.group(1) or m.group(2))
    return digits if digits and 17 <= len(digits) <= 20 else None

# key: (section, type, label, description, extras)
# extras "needed": True means the settings page flags the key while it is empty;
# a key name instead flags it only while that bool setting is on.
# Rows are in reading order within each section: on/off switch, what it needs, then tuning.
_ROWS = {
    "github_client_id": (_LS, "text", "GitHub client ID", "Client ID of the GitHub OAuth app used for admin login.", {"needed": True}),
    "github_client_secret": (_LS, "secret", "GitHub client secret", "Client secret of the GitHub OAuth app used for admin login.", {"needed": True}),
    "authorized_github_usernames": (_LS, "list", "Admin GitHub users", "GitHub usernames allowed into the admin dashboard.", {"needed": True}),
    "public_base_url": (_LS, "text", "Public URL", "Public https address of this backend, no / at the end; used for logins and the tunnel health check.", {"needed": True}),
    "cloudflare_tunnel_domain": (_LS, "text", "Tunnel domain", "Cloudflare tunnel hostname that reaches this backend."),
    "site_out_dir": (_LS, "text", "Site folder", "Absolute path of the built site's out/ folder that the backend serves.", {"needed": True}),
    "app_db_path": (_LS, "text", "Database path", "Where the SQLite database lives; empty uses the default."),
    "http_host": (_LS, "text", "Listen address", "Network address the backend binds to; 0.0.0.0 means every interface."),
    "http_port": (_LS, "number", "Listen port", "TCP port the backend serves on. Restart to apply."),
    "twitch_channel": (_TY, "text", "Twitch channel", "Twitch channel name, used for live checks and the embed.", {"needed": True}),
    "twitch_client_id": (_TY, "text", "Twitch client ID", "Client ID of the Twitch app.", {"needed": True}),
    "twitch_client_secret": (_TY, "secret", "Twitch client secret", "Client secret of the Twitch app.", {"needed": True}),
    "twitch_user_access_token": (_TY, "secret", "Twitch user token", "Twitch user access token for channel queries."),
    "twitch_refresh_token": (_TY, "secret", "Twitch refresh token", "Written by Connect Twitch; lets the follower goal read the follower count."),
    "youtube_channel_id": (_TY, "text", "YouTube channel ID", "YouTube channel checked for a live broadcast and its subscriber count."),
    "youtube_api_key": (_TY, "secret", "YouTube API key", "YouTube Data API v3 key (not the Drive key) for subscriber and live viewer counts."),
    "youtube_video_ids": (_TY, "list", "Homepage videos", "YouTube video IDs shown on the homepage while offline (the part after v= in a link, or the whole link)."),
    "kick_channel": (_TY, "text", "Kick channel", "Kick channel name as in its link (the slug), for the viewer count."),
    "kick_client_id": (_TY, "text", "Kick client ID", "Client ID of the Kick app (Kick > Settings > Developer)."),
    "kick_client_secret": (_TY, "secret", "Kick client secret", "Client secret of the Kick app."),
    "kick_title_sync_action": (_TY, "text", "Kick title sync action", "Name of a Streamer.bot action with Kick's Set Channel Title (%title%) and Set Channel Category (%game%) sub-actions. When set, the Twitch title and game are copied to Kick whenever they change. Empty = off."),
    "streamlabs_channel": (_TY, "text", "Streamlabs channel", "Streamer's channel name; also the default user allowed to set the roulette agent."),
    "streamlabs_client_id": (_TY, "text", "Streamlabs client ID", "Client ID of the Streamlabs OAuth app."),
    "streamlabs_client_secret": (_TY, "secret", "Streamlabs client secret", "Client secret of the Streamlabs OAuth app."),
    "streamlabs_redirect_uri": (_TY, "text", "Streamlabs redirect URI", "OAuth callback URL registered with the Streamlabs app."),
    "streamlabs_access_token": (_TY, "secret", "Streamlabs access token", "Streamlabs access token, written by the Connect flow."),
    "streamlabs_refresh_token": (_TY, "secret", "Streamlabs refresh token", "Streamlabs refresh token, written by the Connect flow."),
    "streamerbot_ws_url": (_SB, "text", "WebSocket URL", "Streamer.bot WebSocket address; must be the gaming PC's LAN address, not localhost.", {"needed": True}),
    "streamerbot_ws_password": (_SB, "secret", "WebSocket password", "Password for Streamer.bot's WebSocket authentication.", {"needed": True}),
    "streamerbot_send_as_bot": (_SB, "bool", "Send chat as bot", "Send chat replies from the bot account instead of the broadcaster."),
    "streamerbot_subscribe_events": (_SB, "json", "Subscribed events", "Extra Streamer.bot events to subscribe to, per platform. Twitch, YouTube and Kick chat are always subscribed."),
    "streamerbot_log_raw_chat": (_SB, "bool", "Log raw chat events", "Write every whole chat event to the log, to learn what a Streamer.bot build sends."),
    "cloudbot_reply_usernames": (_PT, "list", "Cloudbot account names", "The accounts Cloudbot replies from: the bot's Twitch login, \"id:UC...\" (its channel id) for YouTube, and \"kick:<name>\" for Kick (points on Kick stay off until this is set). Replies from anyone else are ignored, and while this is empty no points can be spent or granted. To find the channel id, turn on streamerbot_log_raw_chat and look at a Cloudbot reply in the log.", {"needed": True}),
    "cloudbot_reply_timeout_seconds": (_PT, "number", "Cloudbot reply timeout", "How long to wait for Cloudbot to answer a points command.", {"unit": "seconds"}),
    "cloudbot_cache_ttl_seconds": (_PT, "number", "Balance cache time", "How long a viewer's balance read from Cloudbot is reused.", {"unit": "seconds"}),
    "streamlabs_tips_listener_enabled": (_PT, "bool", "Pay points for tips", "Grant points for Streamlabs tips; leave off while Cloudbot pays donors itself."),
    "points_exchange_rate_per_inr": (_PT, "number", "Points per rupee", "Points granted per rupee of a tip.", {"unit": "points"}),
    "roulette_chat_replies_enabled": (_RL, "bool", "Chat replies", "Answer roulette commands in chat."),
    "roulette_trigger_cost": (_RL, "number", "Trigger cost", "Points a viewer pays to start a roulette.", {"unit": "points"}),
    "roulette_vote_cost_increment": (_RL, "number", "Vote cost step", "Extra points each further vote on the same weapon costs.", {"unit": "points"}),
    "roulette_voting_duration_seconds": (_RL, "number", "Voting window", "How long chat can vote once a roulette starts.", {"unit": "seconds"}),
    "roulette_cooldown_seconds": (_RL, "number", "Cooldown", "Minimum time between two roulettes.", {"unit": "seconds"}),
    "roulette_random_pick_when_no_votes": (_RL, "bool", "Random pick on no votes", "Draw a random weapon when nobody voted."),
    "roulette_base_wheel_share": (_RL, "number", "Base wheel share", "Wheel share every weapon starts with before votes."),
    "roulette_weapon_base_costs": (_RL, "table", "Vote cost per weapon", "Per-weapon base vote cost in points, overriding the default."),
    "roulette_affordability_filter_enabled": (_RL, "bool", "Affordability filter", "Only offer weapons the OCR credit reading says can be bought."),
    "roulette_shield_reserve_creds": (_RL, "number", "Shield reserve", "Credits held back for armour when working out what is affordable.", {"unit": "credits"}),
    "roulette_ability_reserve_creds": (_RL, "number", "Ability reserve", "Credits held back for abilities when the agent is unknown.", {"unit": "credits"}),
    "roulette_current_agent": (_RL, "text", "Current agent", "Agent being played, used to size the ability reserve."),
    "roulette_agent_command_users": (_RL, "json", "Agent command users", "Usernames allowed to set the agent; null means only the streamer. A bare name is a Twitch login; write youtube:<name> for a YouTube one."),
    "roulette_agent_ability_costs": (_RL, "json", "Agent ability costs", "Credits to reserve for each agent's abilities: one total, or a cost per ability."),
    "roulette_hide_pistols_off_pistol_rounds": (_RL, "bool", "Hide pistols off pistol rounds", "Drop most sidearms from the wheel on non-pistol rounds."),
    "roulette_pistol_weapons": (_RL, "list", "Pistols", "Weapons counted as sidearms."),
    "roulette_always_votable_pistols": (_RL, "list", "Always-votable pistols", "Sidearms kept on the wheel even when pistols are hidden."),
    "roulette_pistol_round_max_creds": (_RL, "number", "Pistol round ceiling", "At or below this credit reading the round counts as a pistol round.", {"unit": "credits"}),
    "roulette_pistol_reserved_creds": (_RL, "number", "Pistol round reserve", "Credits held back on a pistol round.", {"unit": "credits"}),
    "forced_buy_queued_duration_seconds": (_RL, "number", "Forced-buy queued badge", "How long the forced-buy badge shows as queued.", {"unit": "seconds"}),
    "forced_buy_active_duration_seconds": (_RL, "number", "Forced-buy active badge", "How long the forced-buy badge stays active.", {"unit": "seconds"}),
    "ocr_agent_secret": (_OC, "secret", "Agent shared secret", "Secret the gaming PC agent sends with credit readings and heartbeats. At least 12 characters, no spaces; the gaming PC's agent_config.json must hold the same value.", {"needed": True}),
    "ocr_workers": (_OC, "number", "OCR workers", "Parallel Tesseract workers; restart to apply.", {"min": 1}),
    "ocr_reading_max_age_seconds": (_OC, "number", "Reading max age", "Backstop after which a credit reading is discarded.", {"unit": "seconds"}),
    "henrik_api_key": (_RK, "secret", "HenrikDev API key", "Key for the HenrikDev rank API.", {"needed": True}),
    "riot_name": (_RK, "text", "Riot name", "Riot ID name used for rank lookups.", {"needed": True}),
    "riot_tag": (_RK, "text", "Riot tag", "Riot ID tag, the part after the #.", {"needed": True}),
    "riot_region": (_RK, "text", "Region", "Valorant region for rank lookups: eu, na, latam, br, ap or kr."),
    "riot_platform": (_RK, "text", "Platform", "Valorant platform for rank lookups: pc or console."),
    "rank_cache_seconds": (_RK, "number", "Rank cache time", "How long a fetched rank is reused.", {"unit": "seconds"}),
    "spotify_song_requests_enabled": (_SP, "bool", "Song requests", "Let viewers queue songs with !song."),
    "spotify_client_id": (_SP, "text", "Client ID", "Client ID of the Spotify app.", {"needed": "spotify_song_requests_enabled"}),
    "spotify_client_secret": (_SP, "secret", "Client secret", "Client secret of the Spotify app.", {"needed": "spotify_song_requests_enabled"}),
    "spotify_redirect_uri": (_SP, "text", "Redirect URI", "OAuth callback URL registered with the Spotify app."),
    "spotify_refresh_token": (_SP, "secret", "Refresh token", "Spotify refresh token, written by the Connect flow.", {"needed": "spotify_song_requests_enabled"}),
    "spotify_chat_replies_enabled": (_SP, "bool", "Chat replies", "Answer song commands in chat."),
    "spotify_request_cost": (_SP, "number", "Request cost", "Points a viewer pays to queue a song.", {"unit": "points"}),
    "spotify_max_track_seconds": (_SP, "number", "Longest track", "Longest track a viewer may request.", {"unit": "seconds"}),
    "spotify_queue_preview_count": (_SP, "number", "Queue preview length", "Tracks listed by !songqueue.", {"unit": "tracks"}),
    "spotify_now_playing_poll_seconds": (_SP, "number", "Now-playing poll", "How often Spotify is asked what is playing.", {"unit": "seconds", "min": 1}),
    "greeter_enabled": (_GR, "bool", "Greeter", "Welcome first-time chatters with the Discord invite."),
    "discord_invite_url": (_GR, "text", "Discord invite", "Invite link the greeter posts; the greeter stays off without it.", {"needed": "greeter_enabled"}),
    "greeter_message": (_GR, "text", "Greeting", "Message posted to a newcomer; {discord} becomes the invite link."),
    "greeter_cooldown_seconds": (_GR, "number", "Greeting cooldown", "Minimum time between any two greetings, to survive raids.", {"unit": "seconds"}),
    "greeter_ignore_users": (_GR, "list", "Ignored users", "Usernames the greeter never welcomes, such as bots."),
    "follower_goal_title": (_FG, "text", "Goal title", "Shown above the follower goal bar, e.g. Road to 10K."),
    "follower_goal_target": (_FG, "number", "Goal", "Twitch followers plus YouTube subscribers to reach; 0 hides the bar.", {"unit": "followers", "min": 0}),
    "break_default_minutes": (_BR, "number", "Default break length", "Break length preselected on the dashboard.", {"unit": "minutes", "min": 1}),
    "current_game": (_MG, "text", "Current game", "valorant, deadlock or gta6. The game being played: the roulette only runs in Valorant, and the PC agent reads the Valorant buy menu only then."),
    "minigame_controller_users": (_MG, "list", "Mods who run games", "Who besides the streamer may open, lock and call bets and answer dares from chat. A bare name is a Twitch login. For YouTube write youtube:<channel id> (UC...), never a name: YouTube names can be copied by anyone."),
    "bets_enabled": (_MG, "bool", "Bets", "Let chat bet points with !bet."),
    "bet_window_seconds": (_MG, "number", "Betting window", "How long a bet takes stakes before it locks itself.", {"unit": "seconds", "min": 10}),
    "bet_min_stake": (_MG, "number", "Smallest bet", "Least a viewer can stake.", {"unit": "points", "min": 1}),
    "bet_max_stake": (_MG, "number", "Largest bet", "Most a viewer can stake on one bet.", {"unit": "points", "min": 1}),
    "bet_auto_cancel_minutes": (_MG, "number", "Auto-refund after", "A bet nobody calls is cancelled and refunded after this long; 0 never.", {"unit": "minutes", "min": 0}),
    "bet_presets": (_MG, "json", "Bet presets", "Ready-made bets for !bet open <name>: {\"win\": {\"question\": \"Do we win?\", \"options\": [\"yes\", \"no\"]}}. Options are one word each. Add \"counter\": {\"label\": \"Deaths\", \"line\": 2.5, \"over\": \"over\", \"under\": \"under\"} for a counted bet that settles itself from +1 taps."),
    "bet_viewer_open": (_MG, "bool", "Viewers start bets", "Let any viewer open a preset bet with !bet open <preset> <side> <amount>; their stake opens it and others join. Off: only the streamer and mods open bets."),
    "bet_viewer_open_min_stake": (_MG, "number", "Stake to start a bet", "Least a viewer must put on their own side to open a bet.", {"unit": "points", "min": 1}),
    "bet_viewer_open_cooldown_seconds": (_MG, "number", "Gap between viewer bets", "How long after a viewer opened a bet before the next viewer can.", {"unit": "seconds", "min": 0}),
    "bet_viewer_presets": (_MG, "list", "Bets viewers can start", "Preset names viewers may open; empty means all. A preset's \"game\" (Deadlock, Grand Theft Auto) must match the Twitch category when it is known."),
    "gta_ocr_mode": (_MG, "text", "GTA screen reading", "off, log or act. The PC agent reads WASTED / BUSTED / Failed / Passed off the screen while a GTA bet is open. log only records what it saw (frames in logs/gta-ocr/); act (default) settles bets from it. Passed is off by default; to turn it on, give it words in GTA screen words, e.g. {\"passed\": [\"MISSION PASSED\", \"PASSED\"]}."),
    "deadlock_ocr_mode": (_MG, "text", "Deadlock screen reading", "off, log or act. While a `win` bet is open the PC agent reads VICTORY / DEFEAT off the Deadlock screen. log only records what it saw (frames in logs/gta-ocr/); act (default) settles the bet."),
    "gta_ocr_keywords": (_MG, "json", "GTA screen words", "What counts as each screen event: {\"wasted\": [\"WASTED\"], \"busted\": [\"BUSTED\"], \"failed\": [\"MISSION FAILED\", \"FAILED\"], \"passed\": [] (off), \"victory\": [\"VICTORY\"], \"defeat\": [\"DEFEAT\"]}. Whole words, any case; only the events you list change."),
    "gta_ocr_debounce_seconds": (_MG, "number", "GTA event gap", "One event per this many seconds, since a banner stays on screen for several frames.", {"unit": "seconds", "min": 1}),
    "dares_enabled": (_MG, "bool", "Dares", "Let chat dare the streamer with !dare."),
    "dare_cost": (_MG, "number", "Dare price", "Points a dare costs; refunded if declined or not answered.", {"unit": "points", "min": 1}),
    "dare_max_length": (_MG, "number", "Longest dare", "Longest dare text read on stream.", {"unit": "characters", "min": 10}),
    "dare_blocked_words": (_MG, "list", "Blocked words", "A dare containing any of these is refused before it is charged or read aloud."),
    "dare_decision_seconds": (_MG, "number", "Time to answer", "A dare not accepted or declined in this time is declined and refunded.", {"unit": "seconds", "min": 10}),
    "dare_cooldown_seconds": (_MG, "number", "Dare cooldown", "Wait after one dare ends before the next can be sent.", {"unit": "seconds", "min": 0}),
    "dare_accepted_max_minutes": (_MG, "number", "Accepted dare shown for", "An accepted dare leaves the overlay after this long if not marked done or failed.", {"unit": "minutes", "min": 1}),
    "dare_tts_enabled": (_MG, "bool", "Read dares aloud", "Speak each dare with the Mac mini's voice through the dare overlay."),
    "dare_tts_voice": (_MG, "text", "Voice", "macOS voice name for dares (e.g. Daniel, Samantha); empty is the system voice."),
    "desk_control_key": (_DP, "secret", "Desk panel key", "Lets the iPad desk panel settle bets and answer dares. Use a random key of 24 or more characters (at least 12 are required), letters and digits; no spaces, #, & or %. Open the panel once as /desk#key=<this key> and it is remembered."),
    "pc_stats_url": (_DP, "text", "PC stats address", "LibreHardwareMonitor's data.json on the gaming PC, e.g. http://192.168.1.20:8085/data.json; empty turns the desk panel's stats off. On the PC: LHM Options > Remote Web Server > Run, and allow TCP 8085 in Windows Firewall for the private network. Leave LHM's web server password off (LAN only): this address is shown in Settings."),
    "discord_live_enabled": (_DL, "bool", "Go-live post", "Post to Discord when the stream goes live."),
    "discord_webhook_url": (_DL, "secret", "Webhook URL", "Discord webhook the go-live post is sent to.", {"needed": "discord_live_enabled"}),
    "discord_live_role_mention": (_DL, "text", "Role mention", "Put in front of the post: @everyone, @here or <@&role id>."),
    "discord_live_message": (_DL, "text", "Message", "Post text; {mention}, {name} and {title} are filled in."),
    "discord_live_image_url": (_DL, "text", "Image URL", "Image attached to the post instead of the stream thumbnail."),
    "discord_live_image_file": (_DL, "text", "Image file", "Local image file attached to the post; wins over the URL."),
    "streamerbot_golive_events": (_DL, "list", "Go-live events", "Streamer.bot event names that count as going live."),
    "discord_live_poll_seconds": (_DL, "number", "Poll interval", "How often Twitch is checked for a live stream.", {"unit": "seconds", "min": 15}),
    "discord_live_youtube_wait_seconds": (_DL, "number", "YouTube wait", "How long to wait for a YouTube broadcast before posting.", {"unit": "seconds", "min": 0}),
    "discord_live_cooldown_minutes": (_DL, "number", "Cooldown", "Minimum time between two go-live posts.", {"unit": "minutes"}),
    "discord_notifications_enabled": (_DN, "bool", "Discord notifications", "Send Discord notifications, by DM or to the server channels set below; the bell works either way."),
    "discord_bot_token": (_DN, "secret", "Discord bot token", "The bot token from the Discord Developer Portal, used to send DMs and channel posts.", {"needed": "discord_notifications_enabled"}),
    "streamer_discord_user_id": (_DN, "text", "Streamer Discord user ID", "The streamer's Discord user ID; your notifications are DMed here unless a channel below is set.", {"needed": "discord_notifications_enabled"}),
    "editor_discord_user_id": (_DN, "text", "Editor Discord user ID", "The editor's Discord user ID; their reminders and notifications are always DMed here.", {"needed": "discord_notifications_enabled"}),
    "discord_channel_editor": (_DN, "text", "Editor-app channel", "Server channel ID for your editor-app notifications (new versions, comment digests, leave, Monday quota summary); empty = DM."),
    "discord_channel_flats": (_DN, "text", "Flat finder channel", "Server channel ID for flat finder block alerts; empty = DM."),
    "discord_channel_google": (_DN, "text", "Google usage channel", "Server channel ID for Google limit and spend alerts; empty = DM."),
    "editor_github_username": (_ED, "text", "Editor GitHub user", "GitHub username allowed into the editor app only.", {"needed": True}),
    "editor_google_email": (_ED, "text", "Editor Google account", "The editor's Google account, which VODs and the brand kit are shared with.", {"needed": True}),
    "editor_google_signin": (_ED, "bool", "Editor signs in with Google", "On: the editor's browser uses their own Google sign-in (safer; needs the site address under Authorized JavaScript origins of the Drive OAuth client). Off: their browser gets the backend's Drive token, which can read, share and delete every file this app made, backups included."),
    "gdrive_client_id": (_ED, "text", "Drive client ID", "Client ID of the Google Cloud OAuth app used for Google Drive.", {"needed": True}),
    "gdrive_client_secret": (_ED, "secret", "Drive client secret", "Client secret of the Google Cloud OAuth app used for Google Drive.", {"needed": True}),
    "gdrive_redirect_uri": (_ED, "text", "Drive redirect URI", "OAuth callback URL registered with the Google Cloud app.", {"needed": True}),
    "gdrive_refresh_token": (_ED, "secret", "Drive refresh token", "Google Drive refresh token, written by the Drive connect flow.", {"needed": True}),
    "gdrive_public_api_key": (_ED, "secret", "Drive public API key", "Website-restricted Google API key that lets share-link guests play a video. Public by design; not your OAuth secret.", {}),
    "editor_quota_friday_reminder": (_ED, "bool", "Quota reminder", "DM the editor on Friday evening while the week's quota is behind."),
    "editor_quota_monday_summary": (_ED, "bool", "Quota summary", "DM the streamer on Monday morning with last week's quota."),
    "editor_sick_leaves_per_month": (_ED, "number", "Sick leave per month", "Sick days the editor may take each calendar month. Unused days don't carry over."),
    "editor_exam_leaves_per_quarter": (_ED, "number", "Exam leave per quarter", "Exam days the editor may take each calendar quarter (Jan-Mar, Apr-Jun, ...). Unused days don't carry over."),
    "flats_open_login": (_FF, "bool", "Open to any GitHub account", "Let anyone sign in with GitHub to use the flat finder (only the flat finder: the dashboard and the editor stay closed to them). Off: only you."),
    "flats_searches_per_hour": (_FF, "number", "Searches per hour per person", "How many searches one signed-in person may start in an hour. You are not limited.", {"min": 1}),
    "flats_mem_max_members": (_FF, "number", "People per household", "Most people (owner included) in one flat-hunt household. Members can use each other's site sign-ins. At most 6.", {"min": 1, "max": 6}),
    "flats_browser": (_FF, "text", "Browser for blocked sites", "off: plain requests only. camoufox or nodriver: sources built for it (99acres and Housing.com) are fetched with that headless browser, which must be installed on this machine separately (it is not part of the normal install; if it is missing, searches run without it). Cached pages never start it.", {"choices": ["off", "camoufox", "nodriver"]}),
    "flats_browser_headless": (_FF, "bool", "Hide the browser window", "Off (default): nodriver opens a visible Chrome window on the Mac Mini, which needs a logged-in desktop; Housing.com (406) and 99acres (403) refuse headless Chrome. On: Chrome runs without a window."),
    "flats_browser_pages_per_hour": (_FF, "number", "Browser pages per hour, per site", "Most pages (and area lookups) the browser may load from each of 99acres and Housing.com in an hour, over every search and person, so a search looks like one person browsing and the sites ban less. Pages already in the cache never count. Past it, that site stops for the search and the result says so. The default is 40. 0 turns those two sites off.", {"min": 0}),
    "flats_page_ttl_hours": (_FF, "number", "Keep fetched pages", "A search page fetched within this many hours is read from the hub's own copy instead of asking the site again.", {"unit": "hours", "min": 0, "max": 168}),
    "flats_proxies": (_FF, "secret", "Browser proxies", "Proxies for the browser, separated by commas or spaces, like http://user:pass@host:port; or one rotating endpoint. Pick an Indian exit with your proxy provider (most take the country in the user name); the browser speaks en-IN in Asia/Kolkata. Percent-encode the user and password (# as %23, / as %2F, ? as %3F, @ as %40, : as %3A); a proxy that does not read cleanly is skipped. Empty: no proxy. Only host:port is ever logged."),
    "flats_proxy_mode": (_FF, "text", "Proxy rotation", "sticky: one proxy for a whole search. retry: switch to the next proxy once after a site refuses.", {"choices": ["sticky", "retry"]}),
    "flats_area_urls": (_FF, "json", "Area links for 99acres and Housing.com", "Your own search page for an area, used instead of the hub's guess (99acres needs its city and locality ids, Housing.com its own page id). Key \"<city>|<area>\" as typed in a search (bangalore and bengaluru are the same city), value {\"acres99\": \"https://www.99acres.com/...\", \"housing\": \"https://housing.com/...\"}. Open the area on the site and copy the address bar. Only https links on www.99acres.com and housing.com are accepted. The hub adds the page number, and rent/buy, BHK and budget where your 99acres link has none. A link is used only for searches of its own kind: a rent link (99acres preference=R or /rent/ in the address, Housing /rent/) is skipped on a buy search and the reverse, and the hub's guess is used instead."),
    "google_routes_api_key": (_FF, "secret", "Google Routes API key", "Key for the flat finder's two-office commute search (driving times with typical traffic). In the Google Cloud console create a project, enable the Routes API, turn on billing (needed even inside the monthly free allowance) and create an API key restricted to the Routes API. The same key also serves the area and office type-ahead when Photon is unreachable (Google Places Autocomplete (New), sent in the X-Goog-Api-Key header): enable Places API (New) on that project too and add it to the key's restrictions; empty means no type-ahead fallback."),
    "flats_google_enabled": (_FF, "bool", "Google requests on", "Off is the stop switch: no Google route or type-ahead request is sent (commute searches and Google suggestions pause) until it is switched on again."),
    "google_spend_limit_month_inr": (_FF, "number", "Monthly Google spend limit (Rs)", "Once the estimated spend this month reaches this, no Google request is sent until next month and you get a Discord message. An estimate from this server's own counts; check Google's pricing page. 0 = no limit.", {"min": 0}),
    "flats_route_per_day": (_FF, "number", "Route requests per day", "Most Google route requests all commute searches together may make in one day (local time); each one is billed. Past it, flats are left out of commute searches until tomorrow and the result says so. The default is 300. 0 turns commute search off.", {"min": 0}),
    "flats_route_budget": (_FF, "number", "Route requests per search", "Most route requests one commute search may make; flats past it are left out and the result says how many. Each route request is a billed Google call; the default is 150.", {"min": 1, "max": 2500}),
    "google_price_routes_per_1000_inr": (_FF, "number", "Routes price per 1000 (Rs)", "Rupees per 1000 route requests past the free allowance, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "google_free_routes_per_month": (_FF, "number", "Free route requests per month", "Route requests per month Google does not charge for, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "flats_google_suggest_per_day": (_FF, "number", "Google type-ahead requests per day", "Most Google Places Autocomplete requests the area and office type-ahead may make in one day (local time), shared by everyone, when Photon is unreachable; each one is billed. Past it the boxes show no suggestions until tomorrow. The default 100 keeps the bill small. 0 turns the Google fallback off.", {"min": 0}),
    "google_price_places_per_1000_inr": (_FF, "number", "Type-ahead price per 1000 (Rs)", "Rupees per 1000 Places Autocomplete requests past the free allowance, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "google_free_places_per_month": (_FF, "number", "Free type-ahead requests per month", "Places Autocomplete requests per month Google does not charge for, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "flats_google_geocode_per_day": (_FF, "number", "Locality lookups per day", "Most Google reverse-geocode requests (naming the places between the two offices) all commute searches together may make in one day (local time); each one is billed, and one search makes at most 40. Needs the Geocoding API enabled on the Google key. The default is 150. 0 turns them off.", {"min": 0}),
    "google_price_geocode_per_1000_inr": (_FF, "number", "Locality lookup price per 1000 (Rs)", "Rupees per 1000 Geocoding requests past the free allowance, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "google_free_geocode_per_month": (_FF, "number", "Free locality lookups per month", "Geocoding requests per month Google does not charge for, for the spend estimate; check Google's pricing page.", {"min": 0}),
    "flats_others_routes_per_day": (_FF, "number", "Route requests per day for others", "Route requests everyone but you may spend on commute searches in one day, shared between them. 0 = only you can search by commute.", {"min": 0}),
    "flats_others_geocode_per_day": (_FF, "number", "Locality lookups per day for others", "Google locality lookups everyone but you may spend finding areas between two offices in one day, shared between them. 0 = their commute searches use typed areas only.", {"min": 0}),
    "reel_reviewer_usernames": (_RR, "list", "People who rate reels", "GitHub usernames of the friends who may open /reels and rate reels. Removing a name ends their access at once; the ratings they gave stay."),
    "reels_secret": (_RR, "secret", "Pipeline secret", "Secret clip-pipeline sends (X-Reels-Secret) to upload reels and collect the feedback. Empty: uploads are off."),
    "posting_enabled": (_RR, "bool", "Post reels by itself", "Posts good-to-go reels to YouTube Shorts and Instagram at the times below. The same switch as Pause on /reels."),
    "posting_slots_many": (_RR, "list", "Posting times, many reels left", "Times of day (India time, HH:MM) used while more good-to-go reels are left than the number below."),
    "posting_slots_few": (_RR, "list", "Posting times, few reels left", "Times of day (India time, HH:MM) used the rest of the time."),
    "posting_many_above": (_RR, "number", "Many means more than", "With more good-to-go reels left than this, the longer list of times is used."),
    "posting_live_mbps": (_RR, "number", "Reel upload speed while live (Mbps)", "The most that posting a reel may use of the connection while you are streaming."),
    "youtube_refresh_token": (_RR, "secret", "YouTube login for posting", "Written by Connect YouTube (/auth/youtube/login); not the Drive login. Setup: docs/POSTING_SETUP.md."),
    "instagram_app_id": (_RR, "text", "Meta app ID", "For posting to Instagram. From the Meta app: App settings > Basic > App ID, not an Instagram app ID. Setup: docs/POSTING_SETUP.md."),
    "instagram_app_secret": (_RR, "secret", "Meta app secret", "From the same page as the Meta app ID: App secret > Show."),
    "instagram_config_id": (_RR, "text", "Instagram configuration ID", "From the Meta app: API setup with Unified login > Configure your app. It is the number after config_id= in the login URL."),
    "instagram_access_token": (_RR, "secret", "Instagram login for posting", "Written by Connect Instagram (/auth/instagram/login)."),
    "instagram_api_version": (_RR, "text", "Instagram API version", "The version of Meta's API to call, such as v27.0."),
}

# What the code reading each key needs, checked on save (an empty value always passes):
#   min / max / integer          numbers
#   min_length / choices         text
#   pattern + pattern_help       text, full match; pattern_help is the error shown
#   item_pattern + item_help     every entry of a list
# Patterns stay within what Python and JavaScript both understand. Rules a pattern cannot express are in _CHECKS.
_LOGIN = r"[A-Za-z0-9_]{1,25}"
_GITHUB = r"[A-Za-z0-9][A-Za-z0-9-]{0,38}"
_YT_ID = r"UC[A-Za-z0-9_-]{22}"


def _text(pattern: str, message: str) -> dict:
    return {"pattern": pattern, "pattern_help": message}


def _items(pattern: str, message: str) -> dict:
    return {"item_pattern": pattern, "item_help": message}


def _callback(service: str) -> dict:
    return _text(rf"https?://[^\s/]+/auth/{service}/callback",
                 f"Must be a full link ending in /auth/{service}/callback")


_CREDENTIAL = _text(r"[!-~]+", "Must not contain spaces or unusual characters (check for a stray space when pasting)")
_WEB_LINK = _text(r"https?://[^\s/]+\S*", "Must start with http:// or https:// and contain no spaces")
_CHANNEL = _text(_LOGIN, "Must be the Twitch channel name, not a link: letters, digits and _")
_INT0, _INT1 = {"integer": True, "min": 0}, {"integer": True, "min": 1}
_MODE = {"choices": ["off", "log", "act"]}
GAMES = ["valorant", "deadlock", "gta6"]


def current_game() -> str:
    from core.config import config

    game = config.get("current_game", "valorant")
    return game if game in GAMES else "valorant"

_RULES = {
    "http_host": _text(r"[A-Za-z0-9.:-]+", "Must be an address such as 0.0.0.0, without http:// or a path"),
    "http_port": {"integer": True, "min": 1, "max": 65535},
    "streamerbot_ws_url": _text(r"wss?://(?!localhost|127\.|\[::1\])[^\s/]+\S*",
                                "Must start with ws:// or wss:// and use the gaming PC's LAN address, not localhost:"
                                " Streamer.bot runs on the other machine"),
    "streamlabs_redirect_uri": _callback("streamlabs"),
    "spotify_redirect_uri": _callback("spotify"),
    "gdrive_redirect_uri": _callback("gdrive"),
    "public_base_url": _text(r"https://[^\s/?#]+",
                             "Must look like https://hub.example.com: https, no / at the end, no path"),
    "pc_stats_url": _WEB_LINK,
    "discord_invite_url": _WEB_LINK,
    **{k: _text(r"[0-9]+", "Digits only: Developer Mode on, then right-click the channel > Copy Channel ID")
       for k in ("discord_channel_editor", "discord_channel_flats", "discord_channel_google")},
    "discord_live_image_url": _WEB_LINK,
    "discord_webhook_url": _text(r"https://(?:[a-z]+\.)?discord(?:app)?\.com/api/(?:v\d+/)?webhooks/\d+/\S+",
                                 "Must be a Discord webhook link: https://discord.com/api/webhooks/..."),
    "discord_live_role_mention": _text(r"<@&\d+>|@everyone|@here",
                                       "Must be @everyone, @here or <@&role id>; anything else pings nobody"),
    "discord_live_image_file": _text(r"/.+", "Must be a full path starting with /"),
    "site_out_dir": _text(r"/.+", "Must be a full path starting with /"),
    "app_db_path": _text(r"[^~].*", "Must not start with ~: write the full path"),
    "ocr_agent_secret": {"min_length": 12, **_text(r"[!-~]+", "Use letters and digits, no spaces")},
    "desk_control_key": {"min_length": 12, **_text(r"[!\"$'-~]+", "Use letters and digits; no spaces, #, & or %")},
    "gta_ocr_mode": _MODE,
    "deadlock_ocr_mode": _MODE,
    "current_game": {"choices": GAMES},
    "riot_region": {"choices": ["eu", "na", "latam", "br", "ap", "kr"]},
    "riot_platform": {"choices": ["pc", "console"]},
    "riot_name": _text(r"[^#/?%]+", "Only the part before the #; no #, /, ? or %"),
    "riot_tag": _text(r"[^#/?%\s]+", "Only the part after the #, without the # itself"),
    "dare_tts_voice": _text(r"[^-?\s].*", "Must be a voice name such as Daniel"),
    "twitch_channel": _CHANNEL,
    "streamlabs_channel": _CHANNEL,
    "kick_channel": _text(r"[A-Za-z0-9_-]+", "Must be the name from the kick.com link, not the link itself"),
    "youtube_channel_id": _text(_YT_ID, "Must be the channel ID: UC followed by 22 characters, not a link or @handle"),
    "editor_github_username": _text(_GITHUB, "Must be a GitHub username, not a link or an email"),
    "authorized_github_usernames": _items(_GITHUB, "each entry must be a GitHub username, not a link or an email"),
    "reel_reviewer_usernames": _items(_GITHUB, "each entry must be a GitHub username, not a link or an email"),
    "reels_secret": {"min_length": 12, **_text(r"[!-~]+", "Use letters and digits, no spaces")},
    **{k: _items(r"([01][0-9]|2[0-3]):[0-5][0-9]", "each entry must be a time such as 18:00")
       for k in ("posting_slots_many", "posting_slots_few")},
    "posting_many_above": _INT0,
    "posting_live_mbps": {"min": 0.5},
    "instagram_app_id": _text(r"\d+", "Must be a number"),
    "instagram_config_id": _text(r"\d+", "Must be a number"),
    "instagram_api_version": _text(r"v\d+\.\d+", "Must look like v27.0"),
    "editor_google_email": _text(r"[^\s@]+@[^\s@]+\.[^\s@.]+", "Must be an email address"),
    "cloudbot_reply_usernames": _items(
        rf"(?:twitch:)?@?{_LOGIN}|id:{_YT_ID}|kick:@?[A-Za-z0-9_-]+",
        "each entry must be a Twitch login, id:UC... (YouTube channel id) or kick:<name>"),
    "minigame_controller_users": _items(
        rf"(?:twitch:)?{_LOGIN}|kick:[A-Za-z0-9_-]+|youtube:{_YT_ID}",
        "each entry must be a Twitch login without @, youtube:UC... (channel id) or kick:<name>"),
    "streamerbot_golive_events": _items(r"[A-Za-z0-9]+", "each entry must be one event name, such as StreamOnline"),
    "dare_blocked_words": _items(r"\s*[A-Za-z0-9']+\s*|\s*\S+ .*\S\s*",
                                 "each entry must be one plain word (letters, digits, ') or a phrase with a space;"
                                 " anything else never matches"),
    # Seconds that may be fractions; a wait of 0 would time out before Cloudbot could answer.
    "cloudbot_reply_timeout_seconds": {"min": 1},
    "roulette_voting_duration_seconds": {"min": 1},
    "ocr_reading_max_age_seconds": {"min": 1},
    **{k: {"min": 0} for k in (
        "cloudbot_cache_ttl_seconds", "points_exchange_rate_per_inr", "roulette_cooldown_seconds",
        "roulette_base_wheel_share", "forced_buy_queued_duration_seconds", "forced_buy_active_duration_seconds",
        "rank_cache_seconds", "greeter_cooldown_seconds", "discord_live_cooldown_minutes")},
    # Read through int(), or typed into chat as a whole number of points.
    **{k: _INT0 for k in (
        "roulette_vote_cost_increment", "roulette_shield_reserve_creds", "roulette_ability_reserve_creds",
        "roulette_pistol_round_max_creds", "roulette_pistol_reserved_creds", "spotify_request_cost",
        "follower_goal_target", "bet_viewer_open_cooldown_seconds", "dare_cooldown_seconds",
        "flats_others_routes_per_day", "flats_others_geocode_per_day", "flats_google_suggest_per_day", "flats_route_per_day",
        "flats_browser_pages_per_hour",
        "google_free_routes_per_month", "google_free_places_per_month",
        "flats_google_geocode_per_day", "google_free_geocode_per_month")},
    **{k: _INT1 for k in (
        "roulette_trigger_cost", "ocr_workers", "spotify_max_track_seconds", "spotify_queue_preview_count",
        "break_default_minutes", "flats_route_budget", "flats_searches_per_hour", "flats_mem_max_members", "bet_min_stake", "bet_max_stake", "bet_viewer_open_min_stake", "dare_cost")},
    **{k: {"integer": True} for k in ("bet_window_seconds", "dare_max_length", "dare_decision_seconds")},
    # Sent as HTTP headers or OAuth form values exactly as saved.
    **{k: _CREDENTIAL for k in (
        "streamlabs_client_id", "streamlabs_client_secret", "streamlabs_access_token", "streamlabs_refresh_token",
        "github_client_id", "github_client_secret", "gdrive_client_id", "gdrive_client_secret",
        "gdrive_refresh_token", "gdrive_public_api_key", "discord_bot_token", "spotify_client_id",
        "spotify_client_secret", "spotify_refresh_token", "henrik_api_key", "twitch_client_id",
        "twitch_client_secret", "twitch_user_access_token", "twitch_refresh_token", "kick_client_id",
        "kick_client_secret", "youtube_api_key", "google_routes_api_key")},
}
FIELDS = {
    k: {"label": r[2], "description": r[3], "section": r[0], "type": r[1], **(r[4] if len(r) > 4 else {}),
        **_RULES.get(k, {})}
    for k, r in _ROWS.items()
}


# ---------- rules that need the consumer's own parser ----------
# Imported inside each check: those modules load config and each other, and core must not at import time.

def _check_weapon_costs(value, data):
    from stream.roulette import WEAPONS
    for name, cost in value.items():
        if name not in WEAPONS:
            return f"{name!r} is not a weapon; use: {', '.join(WEAPONS)}"
        if not _is_num(cost) or not _is_finite(cost) or cost != int(cost) or cost < 1:
            return f"{name}: the cost must be a whole number, 1 or more"
    return None


def _check_weapon_list(value, data):
    from stream.roulette import WEAPONS
    bad = [w for w in value if w and w.lower() not in WEAPONS]
    return f"{bad[0]!r} is not a weapon; use: {', '.join(WEAPONS)}" if bad else None


def _check_agent_costs(value, data):
    # The shapes roulette.agent_kit_cost reads: a total, or per ability a cost or {"cost", "charges"}.
    from stream.roulette import normalize_agent
    if not isinstance(value, dict):
        return 'Must be costs by agent, like {"jett": 900} or {"jett": {"updraft": {"cost": 150, "charges": 2}}}'
    for name, cost in value.items():
        if not normalize_agent(name):
            return "Every row needs an agent name"
        if cost is None:  # null: the built-in cost is used
            continue
        numbers = []
        for part in cost.values() if isinstance(cost, dict) else [cost]:
            numbers += [part.get("cost", 0), part.get("charges", 1)] if isinstance(part, dict) else [part]
        try:
            ok = all(not isinstance(n, bool) and int(n) >= 0 for n in numbers)
        except (TypeError, ValueError, OverflowError):
            ok = False
        if not ok:
            return f"{name}: every cost (and charges) must be a number, 0 or more"
    return None


def _check_agent_users(value, data):
    if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
        return "Must be null or a list of usernames"
    for v in value:
        if v and not re.fullmatch(rf"(?:twitch:)?{_LOGIN}|kick:[A-Za-z0-9_-]+|youtube:\S.*", v):
            return f"{v!r}: each entry must be a Twitch login without @, youtube:<name> or kick:<name>"
    return None


def _check_subscribe_events(value, data):
    message = 'Must be a list of event names per platform, like {"Twitch": ["Follow"]}'
    if not isinstance(value, dict):
        return message
    for platform, names in value.items():
        names = [names] if isinstance(names, str) else names
        if not platform.strip() or not isinstance(names, list) \
                or not all(isinstance(n, str) and n.strip() for n in names):
            return message
    return None


def _check_bet_presets(value, data):
    from stream import bets
    if not isinstance(value, dict):
        return 'Must be presets by name, like {"win": {"question": "Do we win?", "options": ["yes", "no"]}}'
    for name, preset in value.items():
        if not re.fullmatch(r"[^\s|]+", name):
            return f"{name!r}: a preset name must be one word without |"
        if not isinstance(preset, dict) or not isinstance(preset.get("options"), list):
            return f"{name}: needs a question and a list of options"
        question = preset.get("question")
        if not isinstance(question, str) or not question.strip():
            return f"{name}: needs a question"
        if len(question.strip()) > bets.MAX_QUESTION_LENGTH:
            return f"{name}: keep the question under {bets.MAX_QUESTION_LENGTH} characters"
        options = [str(o).lower() for o in preset["options"]]
        problem = bets.option_problem(options)
        if problem:
            return f"{name}: {problem}"
        counter = bets.clean_counter(preset.get("counter"), options)
        if preset.get("counter") is not None and (counter is None or not math.isfinite(counter["line"])):
            return f"{name}: counter needs a line (a number), and over and under must be two of the options"
        auto = preset.get("auto")
        if auto is not None and (not isinstance(auto, dict) or len(
                bets.clean_auto(auto, options, counter is not None) or {}) != len(auto)):
            return (f"{name}: auto must map {', '.join(sorted(bets.AUTO_EVENTS))} to an option"
                    " (or +1 / finish on a bet with a counter)")
    return None


def _check_viewer_presets(value, data):
    from stream import bets
    custom = data.get("bet_presets")
    known = {str(n).lower() for n in (custom if isinstance(custom, dict) and custom else bets.DEFAULT_PRESETS)}
    bad = [v for v in value if v and v.lower() not in known]
    return f"{bad[0]!r} is not a preset; use: {', '.join(sorted(known))}" if bad else None


def _check_ocr_keywords(value, data):
    from stream import game_ocr
    if not isinstance(value, dict):
        return 'Must be words per event, like {"wasted": ["WASTED"]}'
    for event, words in value.items():
        if event.lower() not in game_ocr.EVENT_ORDER:
            return f"{event!r} is not an event; use: {', '.join(game_ocr.EVENT_ORDER)}"
        words = [words] if isinstance(words, str) else words
        if not isinstance(words, list) or not all(isinstance(w, str) and game_ocr.normalize(w) for w in words):
            return f"{event}: must be a list of words made of the letters A to Z"
    return None


def _check_video_ids(value, data):
    from core.public_api import video_id
    bad = [v for v in value if v and not re.fullmatch(r"[A-Za-z0-9_-]{11}", video_id(v))]
    return f"{bad[0]!r} is not a YouTube video: paste the link or the 11 characters after v=" if bad else None


def _check_area_urls(value, data):
    from flats.sources import check_area_urls
    return check_area_urls(value)


def _check_discord_id(value, data):
    return DISCORD_ID_HELP if clean_discord_id(value) is None else None


_CHECKS = {
    "roulette_weapon_base_costs": _check_weapon_costs,
    "roulette_pistol_weapons": _check_weapon_list,
    "roulette_always_votable_pistols": _check_weapon_list,
    "roulette_agent_ability_costs": _check_agent_costs,
    "roulette_agent_command_users": _check_agent_users,
    "streamerbot_subscribe_events": _check_subscribe_events,
    "bet_presets": _check_bet_presets,
    "bet_viewer_presets": _check_viewer_presets,
    "gta_ocr_keywords": _check_ocr_keywords,
    "youtube_video_ids": _check_video_ids,
    "flats_area_urls": _check_area_urls,
    **{k: _check_discord_id for k in DISCORD_ID_KEYS},
}

# (smaller, larger): the first must not exceed the second.
_ORDERED = (("bet_min_stake", "bet_max_stake"), ("bet_viewer_open_min_stake", "bet_max_stake"))


def _name_looks_secret(key: str) -> bool:
    return bool(_SECRET_RE.search(key))


def is_secret(key: str, data: dict) -> bool:
    if key in FIELDS:
        return FIELDS[key]["type"] == "secret"
    custom = (data.get("_custom_fields") or {}).get(key)
    if isinstance(custom, dict) and "type" in custom:
        return custom["type"] == "secret" or _name_looks_secret(key)
    return _name_looks_secret(key)


def masked(data: dict) -> dict:
    return {
        k: (SECRET_MASK if v else "") if is_secret(k, data) else v
        for k, v in data.items()
    }


def _infer(value, secret: bool) -> str:
    if isinstance(value, bool):
        return "bool"
    if isinstance(value, (int, float)):
        return "number"
    if isinstance(value, list):
        return "list"
    if isinstance(value, dict):
        return "table" if all(isinstance(v, (str, int, float, bool)) for v in value.values()) else "json"
    return "secret" if secret else "text"


_EXAMPLE = Path(__file__).parent.parent / "config.example.json"


def _example_defaults() -> dict:
    try:
        return json.loads(_EXAMPLE.read_text())
    except (OSError, ValueError):
        return {}


def with_needed(data: dict) -> dict:
    """
    data plus every FIELDS key it lacks, so the settings page shows (and can fill) settings added after
    config.json was written. A needed key comes in empty, so the red banner flags it; any other key gets
    config.example.json's default. Nothing is written until a save.
    """
    example = _example_defaults()
    missing = {}
    for k, f in FIELDS.items():
        if k in data:
            continue
        if "needed" in f:
            missing[k] = [] if f["type"] == "list" else ""
        elif k in example:
            missing[k] = example[k]
    return {**missing, **data}


def schema_for(data: dict) -> dict:
    custom = data.get("_custom_fields") or {}
    fields = {}
    # Known keys in FIELDS order (the page lists a section's fields as sent), then the rest as saved.
    ordered = [k for k in FIELDS if k in data] + [k for k in data if k not in FIELDS]
    for key, value in ((k, data[k]) for k in ordered):
        if key.startswith("_"):
            continue
        if key in FIELDS:
            fields[key] = FIELDS[key]
        elif isinstance(custom.get(key), dict):
            fields[key] = {"label": key, "description": "", "section": custom[key].get("section", "Other"),
                           "type": custom[key].get("type", "text")}
        else:
            fields[key] = {"label": key, "description": "", "section": "Other",
                           "type": _infer(value, is_secret(key, data))}
    return {"sections": SECTIONS, "fields": fields}


def _is_num(v) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _is_finite(v) -> bool:
    try:
        return math.isfinite(v)
    except OverflowError:  # a whole number too big for a float
        return False


def _check_type(spec: dict, value) -> "str | None":
    t = spec["type"]
    unit = f" {spec['unit']}" if spec.get("unit") else ""
    if t == "number":
        if not _is_num(value):
            return "Must be a number"
        if not _is_finite(value):
            return "Must be a finite number"
        if spec.get("integer") and value != int(value):
            return "Must be a whole number"
        if "min" in spec and value < spec["min"]:
            return f"Must be {spec['min']}{unit} or more"
        if "max" in spec and value > spec["max"]:
            return f"Must be {spec['max']}{unit} or less"
    elif t == "bool":
        if not isinstance(value, bool):
            return "Must be true or false"
    elif t == "list":
        if not isinstance(value, list) or not all(isinstance(v, str) for v in value):
            return "Must be a list of text values"
        if "item_pattern" in spec:
            for v in value:
                if v and not re.fullmatch(spec["item_pattern"], v):
                    return f"{v!r}: {spec['item_help']}"
    elif t == "table":
        if not isinstance(value, dict) or not all(isinstance(v, (str, int, float, bool)) for v in value.values()):
            return "Must be a table of simple values"
    elif t in ("text", "secret"):
        if not isinstance(value, str):
            return "Must be text"
        if not value:
            return None
        if len(value) < spec.get("min_length", 0):
            more = f". {spec['pattern_help']}" if "pattern_help" in spec else ""
            return f"Must be at least {spec['min_length']} characters{more}"
        if "choices" in spec and value not in spec["choices"]:
            return f"Must be one of: {', '.join(spec['choices'])}"
        if "pattern" in spec and not re.fullmatch(spec["pattern"], value):
            return spec.get("pattern_help", "Not in the expected format")
    return None


def _problem(key: str, spec: dict, value, data: dict) -> "str | None":
    """Why `value` cannot be saved under `key`, or None. `data` is the whole config as it would be after the save."""
    err = _check_type(spec, value)
    if err is None and key in _CHECKS and value not in (None, "", [], {}):
        err = _CHECKS[key](value, data)
    return err


def _order_problems(data: dict):
    """(smaller key, larger key, a message for each) for every _ORDERED pair `data` breaks."""
    example = _example_defaults()
    for low, high in _ORDERED:
        a, b = data.get(low, example.get(low)), data.get(high, example.get(high))
        if _is_num(a) and _is_num(b) and a > b:
            yield (low, high, f"Must not be more than \"{FIELDS[high]['label']}\" ({b})",
                   f"Must not be less than \"{FIELDS[low]['label']}\" ({a})")


def config_problems(data: dict) -> "list[dict]":
    """Every stored value that breaks its rule, as {key, message}. Only reports: nothing is refused or changed.
    Safe to log: messages about secrets never contain the value."""
    out = []
    for key, spec in FIELDS.items():
        if data.get(key) is not None:  # null reads as "not set"
            try:
                err = _problem(key, spec, data[key], data)
            except Exception as e:  # a report must never stop startup or /api/status
                err = f"Could not be checked ({type(e).__name__})"
            if err:
                out.append({"key": key, "message": err})
    return out + [{"key": low, "message": message} for low, _, message, _ in _order_problems(data)]


_RULE_KEYS = {"min", "max", "integer", "min_length", "choices", "pattern", "pattern_help", "item_pattern", "item_help"}


def validate_update(updates: dict, data: dict) -> "tuple[str, str] | None":
    stored_custom = data.get("_custom_fields") or {}
    custom_now = dict(stored_custom)
    new_custom = updates.get("_custom_fields")
    if "_custom_fields" in updates:
        if not isinstance(new_custom, dict):
            return ("_custom_fields", "Must be an object")
        for name, spec in new_custom.items():
            if (not isinstance(spec, dict) or spec.get("type") not in FIELD_TYPES
                    or spec.get("section") not in SECTIONS):
                return ("_custom_fields", f"{name}: needs a valid type and section")
            rules = sorted(_RULE_KEYS & spec.keys())
            if rules and spec != stored_custom.get(name):  # the page resends stored fields with every save
                return ("_custom_fields", f"{name}: a custom setting cannot have rules ({', '.join(rules)})")
        custom_now.update(new_custom)
    # Rules come only from FIELDS: a pattern from a request or from config.json is never run.
    custom_now = {k: {"type": s.get("type", "text")} for k, s in custom_now.items() if isinstance(s, dict)}
    merged = {**data, **updates}
    for key, value in updates.items():
        if key == "_custom_fields":
            continue
        if key.startswith("_"):
            return (key, "Keys starting with an underscore are reserved")
        if key not in data and key not in FIELDS and not _KEY_RE.match(key):
            return (key, "Key must be lowercase letters, digits and underscores")
        spec = FIELDS.get(key) or custom_now.get(key)
        if spec is None:
            spec = {"type": _infer(data[key], False)} if key in data else None
        if spec is not None:
            err = _problem(key, spec, value, merged)
            if err:
                return (key, err)
        if key in DISCORD_ID_KEYS:
            updates[key] = clean_discord_id(value)  # store the digits, not the mention the user pasted
    # Only pairs this save touches: an old bad pair must not block an unrelated save.
    for low, high, low_message, high_message in _order_problems(merged):
        if low in updates:
            return (low, low_message)
        if high in updates:
            return (high, high_message)
    return None
