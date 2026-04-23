# Pokémon TCG Bot Suite

Two-bot system for monitoring Pokémon TCG Discord marketplaces, classifying
deals with AI, and tracking seller reputation.

## Bots

### `poke-bot/` — Deal finder + AI classifier
- **`main.py`** — Scrapes Discord channels for sell ads, dedups by message ID,
  writes to a Google Sheet.
- **`analyst.py`** — 2-pass AI classification (DeepSeek). Pass 1 analyses each
  ad individually (no cross-contamination); Pass 2 verifies batches with a
  hard consistency check (`FINAL:` marker + self-contradiction detector).
  Alerts Google Chat on `GOOD DEAL`, posts Drive comments tagging a reviewer
  on `NEEDS REVIEW`.
- **`error_notifier.py`** — Shared Google Chat crash alerter.

### `reps-checker/` — Seller reputation engine
- **`repsbot.py`** — VADER-sentiment rep auditor. Scans rep/vouch channels,
  classifies mentions (positive / negative / scam), runs 2-pass tier-weighted
  scoring (Diamond / Gold / Silver / Bronze / Newcomer / Unranked / Blacklisted).
- **`explain_blacklist.py`** — Interactive diagnostic: paste a user ID, see
  exactly which messages caused the classifier to mark them as scam.
- **`error_notifier.py`** — Same as above.

## Quick start

Each bot folder is independent. Install and run separately.

### 1. Python + dependencies

Requires **Python 3.9+**. In each bot folder:

```bash
pip install --user -r requirements.txt
```

### 2. Google Sheets service account

1. Create a GCP project at https://console.cloud.google.com.
2. Enable **Google Sheets API** and **Google Drive API**.
3. Create a service account, generate a JSON key.
4. Rename the downloaded JSON to `credentials.json`, place in each bot folder.
5. Share your target Google Sheet with the service account email
   (shown in the JSON as `client_email`) with **Editor** access.

See `credentials.json.example` for the expected structure.

### 3. `.env` file (poke-bot)

Copy `.env.example` → `.env` and fill in:

| Variable | Description |
|---|---|
| `SPREADSHEET_ID` | Between `/d/` and `/edit` in your sheet's URL |
| `DEEPSEEK_API_KEY` | Get at https://platform.deepseek.com/ |
| `REVIEWER_EMAIL` | Person tagged on `NEEDS REVIEW` — must have sheet access |
| `GOOGLE_CHAT_WEBHOOK` | Webhook URL from your Chat space |

### 4. `config.json` (both bots)

Copy `config.json.example` → `config.json`. Fill in:

- `auth` — Discord token (user token for self-bot, or bot token).
- `agent`, `props` — your browser's user-agent and `x-super-properties` (find via DevTools Network tab on discord.com).
- `channels` / `rep_channels` — Discord channel IDs.
- `whitelist` (poke-bot only) — product names to filter for.
- `chat_webhook` — same URL as in `.env`.

### 5. Run manually

```bash
# poke-bot
cd poke-bot
python3 main.py     # scrape + write
python3 analyst.py  # AI classify

# reps-checker
cd ../reps-checker
python3 repsbot.py              # scan reps, recompute tiers
python3 explain_blacklist.py    # interactive diagnostic
```

### 6. Schedule

**macOS (launchd):** create a `.plist` in `~/Library/LaunchAgents/` with
`StartCalendarInterval` — the recommended approach (survives sleep/reboot,
no TCC issues if bot folders are outside Desktop/Documents).

**Linux (cron):** add to `crontab -e`:
```
0 */3 * * * cd /path/to/poke-bot && /usr/bin/python3 main.py >> cron.log 2>&1
1 */3 * * * cd /path/to/poke-bot && /usr/bin/python3 analyst.py >> cron.log 2>&1
0 0,12 * * * cd /path/to/reps-checker && /usr/bin/python3 repsbot.py >> cron.log 2>&1
```

**Windows (Task Scheduler):** create `.bat` wrappers that `cd` + `python main.py`
and schedule via Task Scheduler GUI.

## Architecture highlights

- **Dedup by Discord message ID** (snowflake in column E of the sheet), not
  by timestamp+content — immune to Google Sheets round-trip reformatting.
- **Humanized Discord API access** — random delays (3.5–7.2s per channel),
  coffee-break pauses (15–25s every 3–7 channels), jittered pagination.
  Reduces self-bot detection risk but does NOT eliminate it (Discord user
  tokens used as bots remain against ToS).
- **Pass 1 individual / Pass 2 batch** in the analyst — Pass 1 sends one ad
  per API call (zero cross-contamination); Pass 2 batches 5 ads per call
  (amortises the verification cost).
- **`FINAL:` marker** — Pass 2 prompt requires the AI to end its reasoning
  with `FINAL: <classification>`. The code detects contradictions between
  this marker and the output field, and defers to the reasoning.
- **ABSOLUTE PRICE RULE** — the classifier is explicitly forbidden from
  using any market price that isn't in the sheet. Prevents hallucinated
  prices from training data.

## Security notes

- **Never commit** `.env`, `config.json`, `credentials.json` — `.gitignore`
  excludes them.
- **Discord self-bot tokens are against Discord ToS.** Use a bot account
  where possible. If using a user token, accept the risk of account flagging.
- **Service account JSON contains a private key** — treat as a password.
  If leaked, revoke immediately in GCP Console → IAM → Service Accounts.
- **Webhook URLs are sensitive** — anyone holding them can post to your
  Chat space. Rotate if exposed.
- **`REVIEWER_EMAIL` must have at least View access to the Sheet** or Drive
  `@mention` notifications won't deliver.

## License

MIT.
