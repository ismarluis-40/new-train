"""
═══════════════════════════════════════════════════════════════════════════════
  EXPLAIN BLACKLIST — Diagnostic tool for Rep Auditor's blacklist decisions
═══════════════════════════════════════════════════════════════════════════════

Interactive diagnostic. Run the script, paste a user ID when prompted, and it
will scan every rep channel for messages mentioning that user and show which
ones the classifier flagged as 'scam' — exactly the ones that caused a
blacklist.

Reuses repsbot.py's DiscordAPI + classify_message so the diagnosis is
byte-identical to what the real bot decides.

Run it:
    python explain_blacklist.py
    → Enter user ID to investigate: 1067591264331124777
    → report prints to the terminal.
"""

import re
from datetime import datetime, timedelta

from repsbot import (
    DiscordAPI,
    classify_message,
    SCAM_PATTERNS,
    REF_CHANNELS,
    DISCORD_AUTH,
    DISCORD_AGENT,
    DISCORD_PROPS,
    DISCORD_TOKEN_TYPE,
    BOT_USER_ID,
)

# ─── Config (change these if you need a different scan window) ───
DAYS_TO_SCAN = 30   # how many days back to look
MAX_PAGES = 30      # max pages of 100 msgs per channel (30 ≈ 3000 msgs)


def find_matched_scam_patterns(raw: str) -> list:
    """Which SCAM_PATTERNS from repsbot matched — for context in the report."""
    return [p for p in SCAM_PATTERNS if re.search(p, raw)]


def scan_for_user(user_id: str, days: int, max_pages: int) -> dict:
    """
    Scan every rep channel for messages mentioning `user_id`, classify each
    with the same function the main bot uses, and return a structured summary.
    """
    if not DISCORD_AUTH:
        raise ValueError(
            "Discord token not configured. Check config.json has an 'auth' "
            "field, or set DISCORD_TOKEN in .env."
        )

    discord = DiscordAPI(
        auth_token=DISCORD_AUTH,
        user_agent=DISCORD_AGENT,
        super_props=DISCORD_PROPS,
        token_type=DISCORD_TOKEN_TYPE,
    )

    cutoff_time = datetime.utcnow() - timedelta(days=days)

    summary = {
        "user_id": user_id,
        "days": days,
        "cutoff": cutoff_time.isoformat(),
        "positive": 0,
        "negative": 0,
        "scam": 0,
        "scam_messages": [],
        "negative_messages": [],
    }

    for channel_id in REF_CHANNELS:
        # Same humanized pacing as the main bot — avoids account flagging.
        discord._human_delay("channel")
        discord._maybe_coffee_break()

        print(f"Scanning channel {channel_id}...")
        messages = discord.get_all_messages_since(
            channel_id, cutoff_time, max_pages,
        )

        for msg in messages:
            content = msg.get("content", "")
            if not content:
                continue

            author_id = str(msg.get("author", {}).get("id", ""))

            # Same filters as the main bot: skip bots and self-vouches.
            if author_id == BOT_USER_ID:
                continue
            if msg.get("author", {}).get("bot", False):
                continue
            if author_id == user_id:
                continue

            mentions = re.findall(r"<@!?(\d+)>", content)
            if user_id not in mentions:
                continue

            classification, confidence, reasoning = classify_message(
                content, channel_id,
            )

            entry = {
                "channel": channel_id,
                "author_id": author_id,
                "timestamp": msg.get("timestamp", ""),
                "content": content,
                "confidence": confidence,
                "reasoning": reasoning,
            }

            if classification == "scam":
                entry["matched_patterns"] = find_matched_scam_patterns(
                    content.lower(),
                )
                summary["scam_messages"].append(entry)
                summary["scam"] += 1
            elif classification == "negative":
                summary["negative_messages"].append(entry)
                summary["negative"] += 1
            else:
                summary["positive"] += 1

    return summary


def print_report(summary: dict):
    """Print a human-readable report straight to the terminal."""
    bar = "═" * 60
    sub = "─" * 60

    print()
    print(bar)
    print(f"🔍 Rep Analysis for user: {summary['user_id']}")
    print(f"   Scanned last {summary['days']} days "
          f"(cutoff: {summary['cutoff']} UTC)")
    print(bar)
    print()

    blacklisted = summary["scam"] > 0
    status = "🚫 BLACKLISTED" if blacklisted else "✅ not blacklisted"
    print(f"Status: {status}")
    print()

    print("Counts:")
    print(f"  Positive reps:  {summary['positive']}")
    print(f"  Negative reps:  {summary['negative']}")
    suffix = "  ← TRIGGERED BLACKLIST" if blacklisted else ""
    print(f"  Scam reps:      {summary['scam']}{suffix}")
    print()

    if summary["scam_messages"]:
        print(bar)
        print("SCAM-CLASSIFIED MESSAGES (these caused the blacklist):")
        print(bar)
        for i, entry in enumerate(summary["scam_messages"], 1):
            print()
            print(f"[{i}] {entry['timestamp']}")
            print(f"    Channel:    {entry['channel']}")
            print(f"    Author:     {entry['author_id']}")
            print(f"    Matched:    {', '.join(entry['matched_patterns'])}")
            print(f"    Confidence: {entry['confidence']}")
            print(f"    Reasoning:  {entry['reasoning']}")
            print(f"    {sub}")
            print("    Content:")
            for content_line in entry["content"].splitlines():
                print(f"      {content_line}")
            print(f"    {sub}")
        print()

    if summary["negative_messages"]:
        print(bar)
        print("NEGATIVE (non-scam) messages — context only:")
        print(bar)
        for i, entry in enumerate(summary["negative_messages"], 1):
            print()
            print(f"[{i}] {entry['timestamp']} | channel: {entry['channel']}")
            print(f"    Reasoning: {entry['reasoning']}")
            print("    Content:")
            for content_line in entry["content"].splitlines():
                print(f"      {content_line}")
        print()


def main():
    print("═" * 60)
    print("🕵️  Rep Auditor — Blacklist Diagnostic")
    print("═" * 60)
    print()
    user_id = input("Enter user ID to investigate: ").strip()
    if not user_id or not user_id.isdigit():
        print("❌ Invalid user ID. Must be a numeric Discord snowflake.")
        return

    print()
    print(f"Starting scan for user {user_id}, last {DAYS_TO_SCAN} days...")
    print("Humanized delays are active — this may take a few minutes.")
    print()

    summary = scan_for_user(user_id, DAYS_TO_SCAN, MAX_PAGES)
    print_report(summary)


if __name__ == "__main__":
    main()
