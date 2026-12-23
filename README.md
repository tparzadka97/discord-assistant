# Discord Personal Assistant

A private Discord bot that logs workouts, calories and body weight, posts new videos from the finance creators you follow, and writes a daily plain-English market brief from what they say. You talk to it in normal sentences; Claude does the parsing.

## What it does

| When (ET) | What | Where |
|---|---|---|
| 6:45am | Today's split, last session's numbers, what to add, weigh-in reminder, with **Start workout** and **Log weight** buttons | #workouts |
| 9:00am | Market brief from finance creators' last 24h of videos: the headline, three points, why they're for or against each ticker, and what's coming up. "Who said what" adds the names and links | #market-brief |
| 8:00pm, 9:30pm | "X cal and Yg protein left before bed (10pm)", or a menu of your usual foods if the day looks half logged | #nutrition |
| Every 30 min | New videos from your finance channels: a one-line summary and why they're bullish, bearish or mixed on each stock (Shorts and livestreams skipped). "Full summary" adds the main points. Set `finance_only: false` to get every subscription | #youtube-feed |
| Sunday 7pm | Weekly report: workouts, calories, weight, each main lift up or down, and sets by muscle | #assistant |
| Monday 5am | Re-sync subscriptions, auto-flag new finance channels | #bot-logs |

Change any of these in `config.yaml`, then restart.

Examples of what you can type, in any channel:
- `bench 185 3x8, incline db 60s 3x10, cable fly 40 3x12`
- `2 eggs, 2 slices sourdough with butter, black coffee` or a **photo** of your plate
- `protein bar 210 cal 20g protein` (exact numbers are used as-is)
- `184.6` in the morning (weigh-in)
- `save that as usual breakfast`, then later `usual breakfast`
- `that was 2 eggs not 3`, `delete my last set`
- `my goal is 2200 cal and 190g protein, cutting to 175`
- `how's my bench trending?`, `what's left today?`, `what did my guys say about NVDA?`
- `Meet Kevin isn't a finance channel`, `add Graham Stephan to finance`

Buttons on the cards log the usual things in one tap (same sets as last time, the suggested weight, foods you have often, today's weigh-in), and **Undo** takes back what a card logged. **What's left** lists the rest of today's workout. Buttons only work while the Mac is awake; typed messages from the last 12 hours are answered when it wakes.

Name a restaurant or brand and the bot looks up its published nutrition first, links the page it used and marks those foods "(looked up)" on the card. If nothing is published it estimates and says so. Foods it has looked up once aren't searched for again. A lookup takes about 15 seconds and costs about 15 cents; `web_lookup` in `config.yaml` limits or turns it off.

Slash commands: `/today` and `/test-job` (runs any scheduled job immediately).

## One-time setup (about 20 minutes)

You need a Mac with Python 3.12. Get the code and install what it uses, then run everything below from this folder:
```bash
git clone https://github.com/tparzadka97/discord-assistant.git
cd discord-assistant
python3.12 -m venv .venv
.venv/bin/pip install -r requirements.txt
```

### 1. Discord bot
1. In Discord, create a server (**+**, then *Create My Own*, then *For me and my friends*).
2. In User Settings, go to **Advanced** and turn on **Developer Mode**. Right-click the server icon and choose **Copy Server ID** (this is `DISCORD_GUILD_ID`). Right-click your own name and choose **Copy User ID** (this is `DISCORD_OWNER_ID`).
3. Go to https://discord.com/developers/applications, choose **New Application**, open the **Bot** tab, click **Reset Token** and copy it (this is `DISCORD_TOKEN`). On the same page, turn on **Message Content Intent**.
4. Open **OAuth2**, then **URL Generator**. Tick the `bot` and `applications.commands` scopes, then the permissions *Manage Channels, View Channels, Send Messages, Attach Files, Embed Links, Read Message History*. Open the generated URL and add the bot to your server.

### 2. Claude API key
At https://console.anthropic.com, create an API key (this is `ANTHROPIC_API_KEY`). Under **Limits**, set a monthly spend cap (for example $25; the bot stops answering if it hits the cap).

### 3. YouTube access (read-only)
1. At https://console.cloud.google.com, create a project. Open **APIs & Services**, then **Library**, and enable **YouTube Data API v3**.
2. Open the **OAuth consent screen**. Choose **External**, fill in the app name and your email, and add yourself under **Test users**.
3. Open **Credentials**, then **Create credentials**, then **OAuth client ID**, with type **Desktop app**. Download the JSON file and save it as `client_secret.json` in this folder.
4. Run the command below. A browser window opens; sign in and allow read-only access.
   ```bash
   .venv/bin/python scripts/youtube_auth.py
   ```

### 4. Secrets
```bash
cp .env.example .env
```
Open `.env` and paste in the four values from above. Two more are optional:
- `YOUTUBE_API_KEY` (Google Cloud, **Credentials**, **API key**): keeps upload checks working when the YouTube sign-in expires.
- `GEMINI_API_KEY` (https://aistudio.google.com): summarizes videos when YouTube won't hand over a transcript.

### 5. Run it
Try it in the foreground first:
```bash
.venv/bin/python -m bot.main
```
The bot creates its channels and posts "Online" in #bot-logs. Message it in #assistant. Press Ctrl+C when you're done.

Then install it as a background service. It starts at login, restarts if it crashes, and keeps the Mac awake while it runs on the power adapter:
```bash
./scripts/install_service.sh
```

### 6. Keep the Mac available
- Leave it **plugged in** with the lid open, or closed with an external display. `caffeinate` prevents idle sleep, but closing the lid on battery still sleeps the Mac.
- Optional: wake the Mac each morning even if it did fall asleep:
  ```bash
  sudo pmset repeat wakeorpoweron MTWRFSU 06:40:00
  ```
- If the Mac does sleep, jobs it missed run when it wakes, as long as they're still useful: the check-in within 2h, the brief within 8h, and reminders within 45 min. A job that fails, for example because Wi-Fi isn't back yet, is retried within the same limits.

## Day-to-day
- Logs: `logs/bot.log`; errors are also posted to #bot-logs.
- Scheduled posts arrive as plain words and turn into a card a moment later, so Discord marks them "edited". Phones show a card as a blank notification, and this gives them something to show.
- Restart after editing config or code:
  ```bash
  launchctl kickstart -k gui/$(id -u)/com.assistant.discord
  ```
- Google ends the YouTube sign-in every 7 days while your Google Cloud app is in **Testing**. The bot tells you when that happens; run `scripts/youtube_auth.py` again (setup step 3).
- YouTube sometimes blocks transcript downloads for a few hours. The bot waits 2 to 12 hours before trying again, then fills in the missing summaries. Until then the market brief can be short or empty, unless `GEMINI_API_KEY` is set.
- Run the tests:
  ```bash
  .venv/bin/python -m pytest -q
  ```
- Data lives in `data/assistant.db` (SQLite). It's backed up nightly to `data/backups/` and iCloud Drive (`backup` in `config.yaml`), keeping 14 days. To restore, stop the bot, copy a backup over `data/assistant.db`, and start it again.

## Costs
- Everything runs on Claude Sonnet 5.6. Chat and logging cost roughly 1–2¢ per message, reading a video transcript about 2¢ (around $8/month at a dozen videos a day), the daily market brief about 3¢, and a restaurant lookup about 15¢. Expect about **$10–20/month**. To spend less, set `models.fast: claude-haiku-5-5` in `config.yaml`, which makes videos and lookups far cheaper.
- YouTube: RSS feeds are free, and the subscription sync uses about 1 unit of the 10,000/day free quota.

## Layout
```
bot/main.py        Discord client, slash commands, scheduled jobs
bot/agent.py       Claude tool-use loop + tool definitions
bot/fitness.py     sets, PRs, est. 1RM, what to lift next
bot/lookup.py      web lookups for restaurant and brand nutrition
bot/nutrition.py   meals, goals, reminders, weight trend, maintenance estimate
bot/youtube.py     subscriptions, RSS polling, transcripts
bot/market.py      per-video extraction + daily brief
bot/gemini.py      backup video summaries when there's no transcript
bot/llm.py         shared Claude API settings, retries and fallback
bot/scheduler.py   wall-clock scheduler that survives Mac sleep
bot/cards.py       what messages look like: cards, progress bars, buttons
bot/weekly.py      the numbers in the weekly report
bot/backup.py      nightly database copies
bot/db.py          SQLite storage
bot/config.py      reads config.yaml and .env
scripts/           YouTube sign-in, background service install
launchd/           template for the background service
tests/             run with pytest
```
