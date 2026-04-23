"""
error_notifier.py
─────────────────
Shared crash-alert module for all TCG bots (main.py, analyst.py, repsbot.py).

Sends a Google Chat card notification when a bot crashes with an uncaught
exception. Drop this file next to each bot and add 3 lines to the bot's
__main__ block (see USAGE below).

─────────────────  SETUP  ─────────────────
1. In Google Chat, create a Space (or open an existing one).
2. Click the space name → "Apps & integrations" → "Manage webhooks".
3. Click "Add webhook", give it a name like "TCG Bot Alerts", save.
4. Copy the webhook URL.
5. Add to config.json of each bot:
     "chat_webhook": "https://chat.googleapis.com/v1/spaces/XXXX/messages?key=..."

─────────────────  USAGE  ─────────────────
At the bottom of main.py / analyst.py / repsbot.py, wrap the entry point:

    from error_notifier import notify_on_crash

    if __name__ == "__main__":
        with notify_on_crash(bot_name="Main Scraper"):
            run_humanized_scraper()

That's it. If anything inside the `with` block raises an uncaught exception,
you'll get a Google Chat notification with the bot name, error type, message,
and full traceback. The exception is re-raised after, so your logs still show it.
"""

import json
import os
import socket
import traceback
import requests
from datetime import datetime
from contextlib import contextmanager


def _load_webhook_url():
    """Read the Google Chat webhook URL from config.json."""
    try:
        if os.path.exists("config.json"):
            with open("config.json", "r", encoding="utf-8") as f:
                config = json.load(f)
            return config.get("chat_webhook", "").strip()
    except Exception as e:
        print(f"⚠️ error_notifier: could not read config.json — {e}")
    return ""


def send_crash_notification(bot_name: str, error: BaseException, tb_string: str = None):
    """
    Post a crash card to Google Chat.

    Parameters
    ----------
    bot_name : str
        Short name for the bot — e.g. "Main Scraper", "Analyst", "Reps Bot".
    error : BaseException
        The exception that was raised.
    tb_string : str, optional
        Full traceback string. If None, it will be captured from sys.exc_info().
    """
    webhook_url = _load_webhook_url()
    if not webhook_url:
        print("⚠️ error_notifier: no chat_webhook in config.json — skipping alert")
        return

    if tb_string is None:
        tb_string = traceback.format_exc()

    # Trim traceback to keep the card readable (Google Chat has message limits)
    tb_trimmed = tb_string.strip()
    if len(tb_trimmed) > 3500:
        tb_trimmed = tb_trimmed[:3500] + "\n... (truncated)"

    timestamp = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    hostname = socket.gethostname()
    error_type = type(error).__name__
    error_msg = str(error) or "(no message)"

    # Google Chat card v2 format — renders as a nice alert card
    card_payload = {
        "cardsV2": [{
            "cardId": f"crash-{bot_name}-{timestamp}",
            "card": {
                "header": {
                    "title": f"🚨 {bot_name} CRASHED",
                    "subtitle": f"{error_type}: {error_msg[:100]}",
                    "imageUrl": "https://fonts.gstatic.com/s/i/googlematerialicons/error/v12/red-500/48dp/2x/gm_error_red_500_48dp.png",
                    "imageType": "CIRCLE"
                },
                "sections": [
                    {
                        "header": "Details",
                        "widgets": [
                            {"decoratedText": {"topLabel": "Bot",       "text": bot_name}},
                            {"decoratedText": {"topLabel": "Time",      "text": timestamp}},
                            {"decoratedText": {"topLabel": "Host",      "text": hostname}},
                            {"decoratedText": {"topLabel": "Exception", "text": f"{error_type}: {error_msg}"}},
                        ]
                    },
                    {
                        "header": "Traceback",
                        "widgets": [
                            {"textParagraph": {"text": f"<font face=\"monospace\">{_escape_html(tb_trimmed)}</font>"}}
                        ]
                    }
                ]
            }
        }]
    }

    try:
        resp = requests.post(
            webhook_url,
            json=card_payload,
            headers={"Content-Type": "application/json; charset=UTF-8"},
            timeout=10,
        )
        if resp.status_code == 200:
            print(f"📨 Crash alert sent to Google Chat ({bot_name})")
        else:
            print(f"⚠️ error_notifier: webhook returned {resp.status_code} — {resp.text[:200]}")
    except Exception as e:
        print(f"⚠️ error_notifier: failed to send webhook — {e}")


def _escape_html(text: str) -> str:
    """Escape HTML special chars for Google Chat text widgets."""
    return (text.replace("&", "&amp;")
                .replace("<", "&lt;")
                .replace(">", "&gt;"))


@contextmanager
def notify_on_crash(bot_name: str):
    """
    Context manager that wraps bot execution.
    If an uncaught exception fires, post a Google Chat alert, then re-raise.

    Usage:
        with notify_on_crash("Main Scraper"):
            run_humanized_scraper()
    """
    try:
        yield
    except BaseException as e:
        # KeyboardInterrupt / SystemExit pass through silently — you stopped it on purpose
        if isinstance(e, (KeyboardInterrupt, SystemExit)):
            raise
        tb = traceback.format_exc()
        print(f"\n❌ {bot_name} crashed: {type(e).__name__}: {e}")
        send_crash_notification(bot_name, e, tb)
        raise
