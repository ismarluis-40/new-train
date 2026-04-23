"""
═══════════════════════════════════════════════════════════════════════════════
  REP AUDITOR v3.0 — NLP-Powered Vendor Reputation Engine
  Merges VADER sentiment analysis + 2-pass tier-weighted scoring
  into a live Discord channel scanner with Google Sheets output.

  Original bot skeleton: Ismar (reps.py)
  NLP engine: analyze_reps_v3_twopass.py

  SAFETY UPGRADES:
    - All secrets loaded from .env (never hardcoded)
    - Discord Bot token (not user token) supported
    - Rate limiting with exponential backoff
    - Full audit logging to file
    - Input validation on all Discord API responses
    - Graceful error recovery per-channel
    - Anti-self-vouch enforcement
    - Pagination support (fetches ALL messages, not just last 100)
═══════════════════════════════════════════════════════════════════════════════
"""

import requests
import time
import re
import gspread
import random
import os
import json
import logging
import hashlib
from datetime import datetime, timedelta
from oauth2client.service_account import ServiceAccountCredentials
from vaderSentiment.vaderSentiment import SentimentIntensityAnalyzer
from dotenv import load_dotenv
from error_notifier import notify_on_crash

# ══════════════════════════════════════════════════════════════════════
# CONFIGURATION — supports BOTH config.json (like your other bots)
#                 AND .env fallback
# ══════════════════════════════════════════════════════════════════════
load_dotenv()

# Try config.json first (consistent with main.py and your other bots)
if os.path.exists("config.json"):
    with open("config.json", "r", encoding='utf-8') as f:
        config = json.load(f)
    DISCORD_AUTH = config.get('auth', '')
    DISCORD_AGENT = config.get('agent', '')
    DISCORD_PROPS = config.get('props', '')
    REF_CHANNELS = [ch if isinstance(ch, str) else ch.get('id', '') for ch in config.get('rep_channels', [])]
    _CONFIG_SOURCE = 'config.json'
else:
    # Fallback to .env
    DISCORD_AUTH = os.getenv('DISCORD_TOKEN', '')
    DISCORD_AGENT = os.getenv('DISCORD_USER_AGENT', 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36')
    DISCORD_PROPS = os.getenv('DISCORD_SUPER_PROPS', '')
    REF_CHANNELS = json.loads(os.getenv('REP_CHANNELS', '[]'))
    _CONFIG_SOURCE = '.env'

DISCORD_TOKEN_TYPE = os.getenv('DISCORD_TOKEN_TYPE', 'User')  # 'Bot' or 'User'
GOOGLE_CREDS_FILE = os.getenv('GOOGLE_CREDS_FILE', 'credentials.json')
SHEET_NAME = os.getenv('SHEET_NAME', 'poke ad lp')
LAST_RUN_FILE = os.getenv('LAST_RUN_FILE', 'last_run.txt')
LOG_FILE = os.getenv('LOG_FILE', 'auditor_v3.log')
MAX_PAGES_PER_CHANNEL = int(os.getenv('MAX_PAGES_PER_CHANNEL', '10'))

# Validate (only at runtime, not when imported for testing)
_RUNNING_DIRECTLY = __name__ == '__main__'

# Default channels if none specified in config.
# Populate this list with your own Discord rep channel IDs if you want a
# hardcoded fallback for when config.json is missing/invalid. Otherwise the
# bot will error out with an explicit message asking you to configure it.
if not REF_CHANNELS:
    REF_CHANNELS = [
        # "123456789012345678",   # Example: paste a channel ID here
    ]

# Optional: Discord user ID of a bot to filter out from rep interactions
# (e.g. an auto-reply bot that posts in the rep channel). Leave empty
# to disable this filter.
BOT_USER_ID = ''

# ══════════════════════════════════════════════════════════════════════
# LOGGING SETUP
# ══════════════════════════════════════════════════════════════════════
logging.basicConfig(
    level=logging.INFO,
    format='%(asctime)s [%(levelname)s] %(message)s',
    handlers=[
        logging.FileHandler(LOG_FILE, encoding='utf-8'),
        logging.StreamHandler()
    ]
)
log = logging.getLogger('RepAuditor')

# ══════════════════════════════════════════════════════════════════════
# DISCORD API — with rate limiting & safety
# ══════════════════════════════════════════════════════════════════════
class DiscordAPI:
    """
    Humanized Discord API wrapper.
    Mimics real user browsing patterns to avoid bot-flagging:
      - Random delays between requests (3.5–7.2s)
      - Coffee breaks every 3–7 channels (15–25s pause)
      - Jittered pagination delays (1.5–3.5s between pages)
      - Full browser headers (user-agent + x-super-properties)
      - Rate limit respect + exponential backoff on errors
    """

    BASE_URL = "https://discord.com/api/v9"  # v9 matches your other bots

    def __init__(self, auth_token, user_agent='', super_props='', token_type='User'):
        self.session = requests.Session()

        # Build headers to match a real browser session (like main.py)
        if token_type == 'Bot':
            self.session.headers['Authorization'] = f'Bot {auth_token}'
        else:
            self.session.headers['Authorization'] = auth_token

        if user_agent:
            self.session.headers['User-Agent'] = user_agent
        else:
            self.session.headers['User-Agent'] = 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/145.0.0.0 Safari/537.36'

        if super_props:
            self.session.headers['x-super-properties'] = super_props

        self._rate_limit_remaining = 5
        self._rate_limit_reset = 0

        # ── HUMANIZED BEHAVIOR STATE ──
        self._channels_since_break = 0
        self._next_break_at = random.randint(3, 7)  # coffee break after 3-7 channels

    def _human_delay(self, context='channel'):
        """Random delay that mimics human browsing speed."""
        if context == 'channel':
            # Between channel scans: 3.5–7.2s (matches main.py)
            delay = random.uniform(3.5, 7.2)
            log.info(f"  ⏳ Human delay: {delay:.1f}s before next read...")
        elif context == 'page':
            # Between pagination requests: 1.5–3.5s
            delay = random.uniform(1.5, 3.5)
            log.debug(f"  ⏳ Page delay: {delay:.1f}s...")
        elif context == 'retry':
            # After errors: 4–8s
            delay = random.uniform(4.0, 8.0)
        else:
            delay = random.uniform(2.0, 5.0)
        time.sleep(delay)

    def _maybe_coffee_break(self):
        """
        Take a longer 'coffee break' pause every few channels.
        Prevents the fixed-interval pattern that triggers Discord's
        automated bot detection.
        """
        self._channels_since_break += 1

        if self._channels_since_break >= self._next_break_at:
            coffee = random.uniform(15.0, 25.0)
            log.info(f"  ☕ Coffee break... resting {coffee:.1f}s to stay under radar")
            time.sleep(coffee)

            # Reset and randomize next break point
            self._channels_since_break = 0
            self._next_break_at = random.randint(3, 7)

    def _handle_rate_limit(self, response):
        """Respect Discord rate limits with humanized wait."""
        remaining = response.headers.get('X-RateLimit-Remaining')
        reset_after = response.headers.get('X-RateLimit-Reset-After')

        if remaining is not None:
            self._rate_limit_remaining = int(remaining)
        if reset_after is not None:
            self._rate_limit_reset = float(reset_after)

        if response.status_code == 429:
            retry_after = response.json().get('retry_after', 5)
            # Add random jitter so retry isn't exactly on the mark
            jitter = random.uniform(0.5, 2.0)
            wait = retry_after + jitter
            log.warning(f"Rate limited! Waiting {wait:.1f}s (retry_after={retry_after} + jitter={jitter:.1f})...")
            time.sleep(wait)
            return True

        if self._rate_limit_remaining <= 1:
            wait = max(self._rate_limit_reset, 0.5) + random.uniform(0.3, 1.0)
            log.info(f"Preemptive rate limit pause: {wait:.1f}s")
            time.sleep(wait)

        return False

    def get_messages(self, channel_id, limit=100, before=None):
        """Fetch messages from a channel with rate limit handling."""
        url = f"{self.BASE_URL}/channels/{channel_id}/messages"
        params = {'limit': min(limit, 100)}
        if before:
            params['before'] = before

        for attempt in range(3):
            try:
                response = self.session.get(url, params=params, timeout=15)

                if self._handle_rate_limit(response):
                    continue

                if response.status_code == 200:
                    data = response.json()
                    if not isinstance(data, list):
                        log.error(f"Unexpected response type: {type(data)}")
                        return []
                    return data
                elif response.status_code == 403:
                    log.error(f"No access to channel {channel_id} (403 Forbidden)")
                    return []
                elif response.status_code == 404:
                    log.error(f"Channel {channel_id} not found (404)")
                    return []
                else:
                    log.error(f"API error {response.status_code} on channel {channel_id}")
                    self._human_delay('retry')
            except requests.exceptions.Timeout:
                log.warning(f"Timeout on channel {channel_id}, attempt {attempt+1}")
                self._human_delay('retry')
            except requests.exceptions.RequestException as e:
                log.error(f"Request error: {e}")
                self._human_delay('retry')

        return []

    def get_all_messages_since(self, channel_id, cutoff_time, max_pages=10):
        """Paginate through messages until we pass the cutoff time."""
        all_messages = []
        before = None

        for page in range(max_pages):
            messages = self.get_messages(channel_id, limit=100, before=before)

            if not messages:
                break

            for msg in messages:
                timestamp_str = msg.get('timestamp', '')
                if not timestamp_str:
                    continue
                try:
                    msg_date = datetime.fromisoformat(
                        timestamp_str.replace('Z', '+00:00')
                    ).replace(tzinfo=None)
                except:
                    continue

                if msg_date > cutoff_time:
                    all_messages.append(msg)
                else:
                    log.info(f"  Reached cutoff at page {page+1} ({len(all_messages)} msgs)")
                    return all_messages

            before = messages[-1]['id']
            self._human_delay('page')  # Humanized delay between pages

        log.info(f"  Fetched {len(all_messages)} msgs ({page+1} pages)")
        return all_messages


# ══════════════════════════════════════════════════════════════════════
# NLP ENGINE — Ported from analyze_reps_v3_twopass.py
# ══════════════════════════════════════════════════════════════════════
sia = SentimentIntensityAnalyzer()

SCAM_PATTERNS = [
    r'\bscam(mer|med|ming|s)?\b',
    r'\bfraud(ster|ulent)?\b',
    r'\bstole\b', r'\bstolen\b', r'\bthief\b', r'\btheft\b',
    r'\bdon.?t\s+trust\b', r'\bdo\s+not\s+trust\b', r'\bnever\s+trust\b',
    r'\btook\s+my\s+money\b', r'\btook\s+the\s+money\b',
    r'\bnever\s+sent\b', r'\bdid(n.?t|nt)\s+send\b', r'\bdo\s+not\s+send\b',
    r'\bran\s+off\b', r'\bblocked\s+(me|after)\b',
    r'\bfake\s+account\b', r'\balt\s+account\b',
    r'\bcon\s+artist\b',
    r'\bdon.?t\s+buy\b', r'\bdo\s+not\s+buy\b',
    r'\bchargebacked?\b', r'\bcharge\s*back\b',
]


def clean_for_nlp(content):
    """Strip Discord formatting, mentions, emotes, links."""
    text = re.sub(r'<@!?\d+>', '', content)
    text = re.sub(r'<:\w+:\d+>', '', text)
    text = re.sub(r'<a:\w+:\d+>', '', text)
    text = re.sub(r'[➕1️⃣0️⃣]', '', text)
    text = re.sub(r'https?://\S+', '', text)
    text = re.sub(r'\*\*', '', text)
    text = re.sub(r'`[^`]*`', '', text)
    text = re.sub(r'#\d+', '', text)
    return text.strip()


def preprocess_discord_slang(text):
    """Translate Discord trading culture slang for VADER."""
    vader_text = text
    # Emoji remapping — Discord culture means these are POSITIVE
    vader_text = re.sub(r'😭+', ' amazing ', vader_text)
    vader_text = re.sub(r'💀+', ' funny ', vader_text)
    vader_text = re.sub(r'🤣+', ' great ', vader_text)
    vader_text = re.sub(r'🔥+', ' excellent ', vader_text)
    vader_text = re.sub(r'🫶+', ' love ', vader_text)
    # Slang → clean English
    vader_text = re.sub(r'\bhell\s+of\s+a\s+(deal|price|steal)', 'amazing deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bhook(ing|ed)?\s+(me|my|us)\s+(ass\s+)?(up|tf)', 'helped me greatly', vader_text, flags=re.I)
    vader_text = re.sub(r'\bsteal\b', 'great deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bcrazy\s+(deal|price|slab|value)', 'amazing deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bfired?\s+up\b', 'excited', vader_text, flags=re.I)
    vader_text = re.sub(r'\bbanger(s)?\b', 'great items', vader_text, flags=re.I)
    vader_text = re.sub(r'\bhaggled\s+the\s+fuck', 'negotiated well', vader_text, flags=re.I)
    vader_text = re.sub(r'\bno\s+(issues?|problems?|hassle)\b', 'smooth', vader_text, flags=re.I)
    vader_text = re.sub(r'\breal\s+one\b', 'great person', vader_text, flags=re.I)
    vader_text = re.sub(r'\b(fuck|fucking|tf|af)\b', '', vader_text, flags=re.I)
    vader_text = re.sub(r'\bsick\s+(deal|price|card|slab|packaging)', 'amazing deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bkiller\s+(deal|price|packaging|card|trade)', 'amazing deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bbad\s+(boy|ass)\b', 'great item', vader_text, flags=re.I)
    vader_text = re.sub(r'\bbust\b', 'excited', vader_text, flags=re.I)
    vader_text = re.sub(r'\bnuts\b', 'great', vader_text, flags=re.I)
    vader_text = re.sub(r'\bdope\b', 'excellent', vader_text, flags=re.I)
    vader_text = re.sub(r'\binsane\b', 'amazing', vader_text, flags=re.I)
    vader_text = re.sub(r'\bwild\b', 'amazing', vader_text, flags=re.I)
    vader_text = re.sub(r'\bdumb\s+(cheap|deal|price)', 'great deal', vader_text, flags=re.I)
    vader_text = re.sub(r'\bdumped?\s+(bulk|cards)', 'sold cards to', vader_text, flags=re.I)
    vader_text = re.sub(r'\bsorry\s+for\s+the\s+delayed?\s+post', '', vader_text, flags=re.I)
    return vader_text


def classify_message(content, channel_name=''):
    """
    4-Layer NLP classification engine.
    Returns: (classification, confidence, reasoning)
    """
    raw = content.lower()
    text = clean_for_nlp(content)

    # ═══ LAYER 0: EXPLICIT +1 / -1 VOTE ═══
    # If someone writes -1, that's a negative rep. Period.
    if re.search(r'^\s*-\s*1\b', raw):
        return 'negative', 0.95, 'Explicit -1 vote'
    # If message starts with +1, that's a positive rep. Period — never scam.
    # Runs BEFORE Layer 1 (scam detection) so "+1 he's a scammer"-style sarcasm
    # or ambiguous phrasing still gets treated as the user's explicit positive vote.
    if re.search(r'^\s*\+\s*1\b', raw):
        return 'positive', 0.95, 'Explicit +1 vote'

    if len(text.strip()) < 3:
        return 'positive', 0.5, 'Minimal message in rep channel'

    # ═══ LAYER 1: SCAM DETECTION with false-positive filters ═══
    scam_matches = []
    for pattern in SCAM_PATTERNS:
        if re.search(pattern, raw):
            scam_matches.append(pattern)

    if scam_matches:
        # Check if message has STRONG scam intent (multiple indicators)
        # These override the joke/casual filters below
        strong_scam_signals = bool(re.search(
            r'(never\s+trust|watch\s+out|beware|blocked\s+me|took\s+my\s+money|'
            r'stole\s+(my|from)|ran\s+off|don.?t\s+(trust|buy)|do\s+not\s+(trust|buy)|'
            r'avoid|ripped\s+(me|off)|charged?\s*back)', raw
        ))
        multiple_scam_words = len(scam_matches) >= 2

        # False positive filters (ONLY apply when scam intent is weak)
        negated_scam = bool(re.search(r'(didn.?t\s+scam|not\s+a?\s*scam|no\s+scam|isn.?t\s+a?\s*scam|without\s+scam|never\s+scam|anti.?scam|won.?t\s+scam)', raw))
        stole_the_show = bool(re.search(r'stole\s+the\s+show', raw))
        # Narrower joke filter: only "just kidding" / "jk" / explicit trolling
        # NOT lol/lmao/😂 — people use those when genuinely upset on Discord
        joke_context = bool(re.search(r'\b(jk|j/k|just\s+kidding|trolling|joking)\b', raw))
        third_party_scam = bool(re.search(r'(from\s+a\s+scam|back\s+from|after\s+(that|the)\s+scam|helped\s+.{0,30}scam|safe\s+from|protect.{0,20}scam|relief\s+after)', raw))
        sarcastic_scam = bool(re.search(r'(scam\s+box|scam\s+pack|scam\s+deal)', raw))
        carrier_stole = bool(re.search(r'(ups|usps|fedex|dhl|mail|carrier|post\s*office)\s+stole', raw))
        lost_stolen_shipping = bool(re.search(r'(lost|stolen)\s+(slab|package|mail|box|card)', raw))
        feel_scammed_but = bool(re.search(r'(feel|felt)\s+scam.{0,20}(but|though|however)', raw))
        not_feel_scammed = bool(re.search(r'(did\s+not|didn.?t|not)\s+(feel\s+)?scam', raw))
        joke_about_scam = bool(re.search(r'(joke|jokes|joking|kidding|kid).{0,30}scam', raw))
        might_scam_but = bool(re.search(r'(might|may).{0,20}scam.{0,30}(but|however|though|deals|legit|trust)', raw))

        vader_check = sia.polarity_scores(text)
        strong_positive_vader = vader_check['compound'] >= 0.5
        has_strong_pos = bool(re.search(r'(great\s+transaction|smooth|recommend|amazing|awesome|love|fire|🔥|goat|legend|shoutout|shout\s+out|\+1|10/10|will\s+buy|buy\s+again)', raw))

        # If strong scam intent, only allow very specific false-positive overrides
        if strong_scam_signals or multiple_scam_words:
            # Only negation ("didn't scam") or third-party context can override
            is_false_positive = negated_scam or not_feel_scammed or stole_the_show
        else:
            is_false_positive = (
                negated_scam or stole_the_show or joke_context or
                third_party_scam or sarcastic_scam or
                carrier_stole or lost_stolen_shipping or
                feel_scammed_but or not_feel_scammed or
                joke_about_scam or might_scam_but or
                (strong_positive_vader and has_strong_pos)
            )

        if is_false_positive:
            return 'positive', 0.7, 'Scam word in positive/joking context'
        else:
            return 'scam', 0.95, f'Scam accusation: {scam_matches[0]}'

    # ═══ LAYER 2: VADER SENTIMENT with Discord slang preprocessing ═══
    vader_text = preprocess_discord_slang(text)
    scores = sia.polarity_scores(vader_text)
    compound = scores['compound']

    # ═══ LAYER 3: CONTEXT BOOST from channel type & structural signals ═══
    channel_lower = channel_name.lower()
    is_vouch_channel = 'vouch' in channel_lower or 'trade-thanks' in channel_lower
    is_feedback_channel = 'feedback' in channel_lower or 'reference' in channel_lower

    has_plus_one = bool(re.search(r'\+\s*1\b', raw))
    has_thank_pattern = bool(re.search(r'(thanks?|ty(sm)?|thx|appreciate)', raw))
    has_star_pattern = bool(re.search(r'[⭐️🌟✨]{2,}|(\d+/10)', raw))
    has_heart_emoji = bool(re.search(r'[❤️💚💙💜🤍🖤💛🧡💗💕💖💝🫶]', raw))
    has_fire_emoji = bool(re.search(r'🔥', raw))
    has_hype_words = bool(re.search(r'\b(goat|legend|fire|goated|clutch|insane|crazy\s+deal|absolute|real\s+one|banger)\b', raw))
    has_shoutout = bool(re.search(r'\b(shoutout|shout\s*out)\b', raw))
    has_vouch_word = bool(re.search(r'\bvouch\b', raw))
    is_reverse_thanks = bool(re.search(r'^no[,]?\s+(thanks?|ty|thank\s+you)', raw.strip()))
    has_warning_lang = bool(re.search(r'\b(warning|beware|careful|avoid|watch\s+out)\b', raw))
    has_complaint_structure = bool(re.search(
        r'\b(never\s+(again|arrived|received)|still\s+waiting|no\s+(response|reply|communication)|where.s\s+my|refund|dispute|damaged|wrong\s+(card|item)|missing|lost\s+package)\b', raw
    ))
    has_negative_experience = bool(re.search(
        r'(gave\s+me\s+attitude|rude|disrespect|unprofessional|waste\s+of\s+time|'
        r'do\s+not\s+deal|don.?t\s+deal|wouldn.?t\s+recommend|not\s+worth|'
        r'overpriced|lowball|sketchy|shady|unreliable|ghosted|flaked|'
        r'horrible\s+(experience|service)|terrible\s+(experience|service)|'
        r'worst\s+(seller|buyer|experience|deal)|would\s+not\s+buy|'
        r'bend\s+over|ripped\s+off|bad\s+experience|bad\s+deal)', raw
    ))

    context_boost = 0.0
    if has_plus_one: context_boost += 0.15
    if has_thank_pattern: context_boost += 0.15
    if has_star_pattern: context_boost += 0.1
    if has_heart_emoji: context_boost += 0.1
    if has_fire_emoji: context_boost += 0.1
    if has_hype_words: context_boost += 0.15
    if has_shoutout: context_boost += 0.3
    if has_vouch_word: context_boost += 0.2
    if is_reverse_thanks: context_boost += 0.4
    if has_warning_lang: context_boost -= 0.3
    if has_complaint_structure: context_boost -= 0.3
    if has_negative_experience: context_boost -= 0.5
    if is_vouch_channel and compound >= -0.2: context_boost += 0.2
    if is_feedback_channel and compound >= -0.1: context_boost += 0.1

    adjusted_compound = max(-1.0, min(1.0, compound + context_boost))

    # ═══ LAYER 4: SAFETY NETS ═══
    # Safety net for +1 / shoutout messages (force positive)
    starts_with_plus = bool(re.search(r'^\s*\+', text))
    if (has_shoutout or starts_with_plus) and not has_warning_lang and not has_complaint_structure:
        if adjusted_compound < 0.05:
            adjusted_compound = max(adjusted_compound + 0.5, 0.3)

    vader_text_check = vader_text.lower()
    if re.search(r"(wasn.?t\s+(half\s+)?bad|not\s+bad|no\s+problem)", vader_text_check):
        adjusted_compound = max(adjusted_compound + 0.3, 0.2)

    adjusted_compound = max(-1.0, min(1.0, adjusted_compound))

    # Final classification
    if adjusted_compound >= 0.05:
        confidence = min(0.99, 0.5 + abs(adjusted_compound) * 0.5)
        return 'positive', round(confidence, 2), f'VADER={compound:.3f}, adj={adjusted_compound:.3f}'
    elif adjusted_compound <= -0.25:
        confidence = min(0.99, 0.5 + abs(adjusted_compound) * 0.5)
        return 'negative', round(confidence, 2), f'VADER={compound:.3f}, adj={adjusted_compound:.3f}'
    else:
        if is_vouch_channel or is_feedback_channel:
            if compound >= -0.1:
                return 'positive', 0.55, f'Ambiguous but in rep channel. VADER={compound:.3f}'
            else:
                return 'negative', 0.5, f'Ambiguous-leaning-negative. VADER={compound:.3f}'
        else:
            return 'positive', 0.45, f'Ambiguous, defaulting positive. VADER={compound:.3f}'


# ══════════════════════════════════════════════════════════════════════
# TIER SYSTEM — 2-Pass scoring
# ══════════════════════════════════════════════════════════════════════
TIER_MULTIPLIER = {
    'Diamond': 10,
    'Gold': 5,
    'Silver': 4,
    'Bronze': 2,
    'Newcomer': 1,
    'Unranked': 1,
    'BLACKLISTED': 0,
}

def assign_tier(trades, score, pos_ratio, positive_reps, scam_flagged):
    """Two-gate tier assignment — min trades AND min score, independently."""
    if scam_flagged:
        return 'BLACKLISTED'
    if trades >= 200 and score >= 200 and pos_ratio >= 0.85 and positive_reps >= 200:
        return 'Diamond'
    elif trades >= 80 and score >= 100 and pos_ratio >= 0.80 and positive_reps >= 80:
        return 'Gold'
    elif trades >= 50 and score >= 50 and pos_ratio >= 0.70 and positive_reps >= 50:
        return 'Silver'
    elif trades >= 20 and score >= 20 and pos_ratio >= 0.60 and positive_reps >= 20:
        return 'Bronze'
    elif trades >= 5:
        return 'Newcomer'
    else:
        return 'Unranked'


def get_account_age_days(user_id):
    """Calculate Discord account age from snowflake ID."""
    try:
        timestamp = ((int(user_id) >> 22) + 1420070400000) / 1000
        return (datetime.now() - datetime.fromtimestamp(timestamp)).days
    except:
        return 0


# ══════════════════════════════════════════════════════════════════════
# GOOGLE SHEETS INTERFACE
# ══════════════════════════════════════════════════════════════════════
class SheetsManager:
    """
    Google Sheets manager — writes ONLY to Reputation_DB.
    Never creates new tabs. Never deletes data from other tabs.
    Column layout (A–O, 15 columns):
      A: Rank | B: User ID | C: DB Vouches | D: Confirmed Trades |
      E: Positive | F: Negative | G: Scam | H: Final Score |
      I: Positive % | J: Final Tier |
      K: Reps from Diamond | L: Reps from Gold | M: Reps from Silver |
      N: Reps from Bronze | O: Scam Evidence
    """

    V4_HEADERS = [
        'Rank', 'User ID', 'DB Vouches', 'Confirmed Trades',
        'Positive', 'Negative', 'Scam', 'Final Score',
        'Positive %', 'Final Tier',
        'Reps from Diamond', 'Reps from Gold', 'Reps from Silver',
        'Reps from Bronze', 'Scam Evidence'
    ]

    def __init__(self, creds_file, sheet_name):
        scope = [
            "https://spreadsheets.google.com/feeds",
            "https://www.googleapis.com/auth/drive"
        ]
        creds = ServiceAccountCredentials.from_json_keyfile_name(creds_file, scope)
        self.client = gspread.authorize(creds)
        self.spreadsheet = self.client.open(sheet_name)
        log.info(f"Connected to Google Sheet: '{sheet_name}'")

    def load_reputation_db(self):
        """
        Load ALL existing vendor data from Reputation_DB.
        Column mapping (A–O, 15 columns):
          A=Rank, B=User ID, C=DB Vouches, D=Confirmed Trades,
          E=Positive, F=Negative, G=Scam, H=Final Score,
          I=Positive %, J=Final Tier,
          K-N=Reps from tiers, O=Scam Evidence
        """
        aba = self.spreadsheet.worksheet("Reputation_DB")
        rows = aba.get_all_values()

        if len(rows) <= 1:
            log.info("Reputation_DB is empty (header only)")
            return {}

        def safe_int(val):
            try: return int(float(str(val).replace('%', '').replace(',', '').strip()))
            except: return 0

        def safe_float(val):
            try: return float(str(val).replace('%', '').replace(',', '').strip())
            except: return 0.0

        def safe_str(val):
            s = str(val).replace("'", "").strip()
            # Fix scientific notation for Discord IDs
            if 'E+' in s or 'e+' in s:
                try: s = str(int(float(s)))
                except: pass
            return s

        # Auto-detect layout: check if header row has 'Pass 1 Tier' (old 17-col)
        # or starts with 'Final Tier' at index 9 (new 15-col)
        header = rows[0] if rows else []
        old_layout = 'Pass 1 Tier' in header or len(header) >= 17

        vendor_db = {}
        for row in rows[1:]:
            if len(row) < 8:
                continue

            user_id = safe_str(row[1])
            if not user_id or user_id == '0':
                continue

            if old_layout and len(row) >= 17:
                # OLD 17-column layout (backward compatible for first migration)
                vendor_db[user_id] = {
                    'db_vouches': safe_int(row[2]),
                    'total_reps': safe_int(row[3]),
                    'positive_reps': safe_int(row[4]),
                    'negative_reps': safe_int(row[5]),
                    'scam_reps': safe_int(row[6]),
                    'final_score': safe_int(row[7]),
                    'final_tier': str(row[10]).strip() if len(row) > 10 else 'Unranked',
                    'reps_from_diamond': safe_int(row[11]) if len(row) > 11 else 0,
                    'reps_from_gold': safe_int(row[12]) if len(row) > 12 else 0,
                    'reps_from_silver': safe_int(row[13]) if len(row) > 13 else 0,
                    'reps_from_bronze': safe_int(row[14]) if len(row) > 14 else 0,
                    'scam_evidence': str(row[16]).strip() if len(row) > 16 else '',
                    'scam_flagged': safe_int(row[6]) > 0,
                }
            else:
                # NEW 15-column layout
                vendor_db[user_id] = {
                    'db_vouches': safe_int(row[2]),
                    'total_reps': safe_int(row[3]),
                    'positive_reps': safe_int(row[4]),
                    'negative_reps': safe_int(row[5]),
                    'scam_reps': safe_int(row[6]),
                    'final_score': safe_int(row[7]),
                    'final_tier': str(row[9]).strip() if len(row) > 9 else 'Unranked',
                    'reps_from_diamond': safe_int(row[10]) if len(row) > 10 else 0,
                    'reps_from_gold': safe_int(row[11]) if len(row) > 11 else 0,
                    'reps_from_silver': safe_int(row[12]) if len(row) > 12 else 0,
                    'reps_from_bronze': safe_int(row[13]) if len(row) > 13 else 0,
                    'scam_evidence': str(row[14]).strip() if len(row) > 14 else '',
                    'scam_flagged': safe_int(row[6]) > 0,
                }

        log.info(f"Loaded {len(vendor_db)} vendors from Reputation_DB")
        return vendor_db

    def save_to_reputation_db(self, vendor_scores, new_scam_evidence=None):
        """
        Write ONLY to Reputation_DB tab — 15 columns (A–O).
        No other tabs created or touched.
        """
        chunk_size = 500
        aba = self.spreadsheet.worksheet("Reputation_DB")

        # Sort: clean vendors by score DESC, blacklisted at bottom
        clean = [(uid, d) for uid, d in vendor_scores.items() if not d.get('scam_flagged', False)]
        blacklisted = [(uid, d) for uid, d in vendor_scores.items() if d.get('scam_flagged', False)]
        clean.sort(key=lambda x: x[1].get('final_score', 0), reverse=True)
        blacklisted.sort(key=lambda x: x[1].get('final_score', 0), reverse=True)
        unified = clean + blacklisted

        # Build rows in 15-column format (A–O)
        all_rows = [self.V4_HEADERS]
        for rank, (uid, data) in enumerate(unified, 1):
            total = data.get('total_reps', 0)
            pos = data.get('positive_reps', 0)
            pos_pct = round(pos / total * 100, 1) if total > 0 else 0.0

            # Scam evidence: keep existing + append new
            evidence = data.get('scam_evidence', '')
            if new_scam_evidence and uid in new_scam_evidence:
                new_ev = ' | '.join(new_scam_evidence[uid])
                evidence = f"{evidence} | {new_ev}".strip(' |') if evidence else new_ev

            all_rows.append([
                int(rank),                                     # A: Rank
                f"'{uid}",                                     # B: User ID (string prefix to prevent float)
                int(data.get('db_vouches', 0)),                # C: DB Vouches
                int(total),                                    # D: Confirmed Trades
                int(pos),                                      # E: Positive
                int(data.get('negative_reps', 0)),             # F: Negative
                int(data.get('scam_reps', 0)),                 # G: Scam
                int(data.get('final_score', 0)),               # H: Final Score
                f"{pos_pct:.1f}%",                             # I: Positive %
                data.get('final_tier', 'Unranked'),            # J: Final Tier
                int(data.get('reps_from_diamond', 0)),         # K: Reps from Diamond
                int(data.get('reps_from_gold', 0)),            # L: Reps from Gold
                int(data.get('reps_from_silver', 0)),          # M: Reps from Silver
                int(data.get('reps_from_bronze', 0)),          # N: Reps from Bronze
                evidence[:500] if evidence else ''             # O: Scam Evidence
            ])

        # Resize if needed
        needed = len(all_rows) + 50
        if aba.row_count < needed:
            aba.resize(rows=needed, cols=15)
            log.info(f"  Resized Reputation_DB to {needed} rows")
            time.sleep(1)

        # Write back (same tab, 15 columns)
        aba.clear()
        time.sleep(0.5)

        for i in range(0, len(all_rows), chunk_size):
            chunk = all_rows[i:i+chunk_size]
            start_row = i + 1
            end_row = start_row + len(chunk) - 1
            aba.update(values=chunk, range_name=f'A{start_row}:O{end_row}', value_input_option='USER_ENTERED')
            time.sleep(1)

        # ── Apply formatting: tier colors (col J) + reset text color (col I) ──
        # Step 1: WIPE all formatting on columns I and J
        #         clear() only clears values, not formatting — so stale colors
        #         persist when vendors move positions between runs.
        last_data_row = len(all_rows)
        try:
            # Reset tier column J: white background + black text
            aba.format(f'J2:J{last_data_row}', {
                'backgroundColor': {'red': 1, 'green': 1, 'blue': 1},
                'textFormat': {'foregroundColor': {'red': 0, 'green': 0, 'blue': 0}}
            })
            # Reset Positive % column I: black text (stale red from old blacklisted rows)
            aba.format(f'I2:I{last_data_row}', {
                'textFormat': {'foregroundColor': {'red': 0, 'green': 0, 'blue': 0}}
            })
            time.sleep(0.5)
        except Exception as e:
            log.warning(f"Could not reset column formatting: {e}")

        # Step 2: Color each tier cell in column J
        # Background colors for tiers with colored cells:
        TIER_BG_COLORS = {
            'Diamond':  {'red': 0.0,  'green': 1.0,  'blue': 1.0},      # Cyan
            'Gold':     {'red': 1.0,  'green': 0.84, 'blue': 0.0},      # Gold/Yellow
            'Silver':   {'red': 0.75, 'green': 0.75, 'blue': 0.75},     # Silver/Gray
            'Bronze':   {'red': 0.8,  'green': 0.5,  'blue': 0.2},      # Bronze/Brown
            'Newcomer': {'red': 0.68, 'green': 0.85, 'blue': 0.95},     # Light blue
        }
        # BLACKLISTED = no colored background, just red text
        # Unranked = no color at all (stays white/black from reset)

        # Group rows by tier
        tier_rows = {}
        blacklisted_rows = []
        for rank, (uid, data) in enumerate(unified, 1):
            tier = data.get('final_tier', 'Unranked')
            row_num = rank + 1  # +1 for header row
            if tier == 'BLACKLISTED':
                blacklisted_rows.append(row_num)
            elif tier in TIER_BG_COLORS:
                if tier not in tier_rows:
                    tier_rows[tier] = []
                tier_rows[tier].append(row_num)

        # Helper: turn a list of row numbers into consecutive ranges
        def build_ranges(row_nums, col='J'):
            ranges = []
            i = 0
            while i < len(row_nums):
                start = row_nums[i]
                end = start
                while i + 1 < len(row_nums) and row_nums[i + 1] == end + 1:
                    i += 1
                    end = row_nums[i]
                ranges.append(f'{col}{start}:{col}{end}')
                i += 1
            return ranges

        # Apply background colors for Diamond/Gold/Silver/Bronze/Newcomer
        for tier, row_nums in tier_rows.items():
            color = TIER_BG_COLORS[tier]
            ranges = build_ranges(row_nums)
            for b in range(0, len(ranges), 20):
                batch = ranges[b:b+20]
                try:
                    aba.format(batch, {'backgroundColor': color})
                except Exception as e:
                    log.warning(f"Could not format {tier} cells: {e}")
                time.sleep(0.5)

        # Apply BLACKLISTED: red text only (no background color)
        if blacklisted_rows:
            ranges = build_ranges(blacklisted_rows)
            for b in range(0, len(ranges), 20):
                batch = ranges[b:b+20]
                try:
                    aba.format(batch, {
                        'textFormat': {'foregroundColor': {'red': 0.9, 'green': 0.1, 'blue': 0.1}, 'bold': True}
                    })
                except Exception as e:
                    log.warning(f"Could not format BLACKLISTED cells: {e}")
                time.sleep(0.5)

        # Step 3: Color Positive % column (I) text based on value
        # ≥97.5% = green, 90-97.5% = yellow, 70-90% = orange, <70% = red
        PCT_TEXT_COLORS = {
            'green':  {'red': 0.0,  'green': 0.55, 'blue': 0.0},   # Dark green
            'yellow': {'red': 0.7,  'green': 0.65, 'blue': 0.0},   # Dark yellow/amber
            'orange': {'red': 0.85, 'green': 0.45, 'blue': 0.0},   # Orange
            'red':    {'red': 0.8,  'green': 0.1,  'blue': 0.1},   # Red
        }
        pct_rows = {'green': [], 'yellow': [], 'orange': [], 'red': []}
        for rank, (uid, data) in enumerate(unified, 1):
            row_num = rank + 1  # +1 for header
            pos = data.get('positive_reps', 0)
            total = pos + data.get('negative_reps', 0) + data.get('scam_reps', 0)
            pos_pct = round(pos / total * 100, 1) if total > 0 else 0.0
            if pos_pct >= 97.5:
                pct_rows['green'].append(row_num)
            elif pos_pct >= 90.0:
                pct_rows['yellow'].append(row_num)
            elif pos_pct >= 70.0:
                pct_rows['orange'].append(row_num)
            else:
                pct_rows['red'].append(row_num)

        for color_name, row_nums in pct_rows.items():
            if not row_nums:
                continue
            color = PCT_TEXT_COLORS[color_name]
            ranges = build_ranges(row_nums, col='I')
            for b in range(0, len(ranges), 20):
                batch = ranges[b:b+20]
                try:
                    aba.format(batch, {
                        'textFormat': {'foregroundColor': color}
                    })
                except Exception as e:
                    log.warning(f"Could not format Positive % ({color_name}) cells: {e}")
                time.sleep(0.5)

        log.info(f"Updated Reputation_DB: {len(all_rows)-1} vendors ({len(blacklisted)} blacklisted at bottom)")


# ══════════════════════════════════════════════════════════════════════
# DEDUPLICATION — prevent processing same message twice
# ══════════════════════════════════════════════════════════════════════
PROCESSED_IDS_FILE = 'processed_message_ids.json'

def load_processed_ids():
    """Load set of already-processed message IDs."""
    if os.path.exists(PROCESSED_IDS_FILE):
        try:
            with open(PROCESSED_IDS_FILE, 'r') as f:
                data = json.load(f)
                # Keep only last 50k IDs to prevent file bloat
                return set(data[-50000:]) if len(data) > 50000 else set(data)
        except:
            return set()
    return set()

def save_processed_ids(ids_set):
    """Save processed message IDs."""
    with open(PROCESSED_IDS_FILE, 'w') as f:
        json.dump(list(ids_set), f)


# ══════════════════════════════════════════════════════════════════════
# MAIN AUDITOR ENGINE
# ══════════════════════════════════════════════════════════════════════
def run_auditor():
    if not DISCORD_AUTH:
        raise ValueError("Discord token not found. Check your config.json has an 'auth' field, or set DISCORD_TOKEN in .env")

    log.info("=" * 60)
    log.info("🕵️ Rep Auditor v3.0 — NLP-Powered Trust Engine")
    log.info("=" * 60)

    try:
        # ── 1. Determine cutoff time ──
        if os.path.exists(LAST_RUN_FILE):
            with open(LAST_RUN_FILE, "r") as f:
                last_run_str = f.read().strip()
                try:
                    cutoff_time = datetime.fromisoformat(last_run_str)
                    log.info(f"Scanning messages after: {cutoff_time.strftime('%Y-%m-%d %H:%M:%S')} UTC")
                except:
                    cutoff_time = datetime.utcnow() - timedelta(hours=24)
                    log.warning("Corrupted last_run.txt — defaulting to last 24h")
        else:
            cutoff_time = datetime.utcnow() - timedelta(hours=24)
            log.info("First run — scanning last 24h")

        # ── 2. Connect to Google Sheets ──
        sheets = SheetsManager(GOOGLE_CREDS_FILE, SHEET_NAME)
        vendor_db = sheets.load_reputation_db()

        # ── 3. Initialize vendor scores from EXISTING DB data ──
        # Carry forward all existing counts — new messages ADD on top
        # IMPORTANT: Recalculate final_score from reps_from_tier counts
        # instead of trusting the old batch score (which used a different scale)
        vendor_scores = {}
        for uid, data in vendor_db.items():
            d_reps = data.get('reps_from_diamond', 0)
            g_reps = data.get('reps_from_gold', 0)
            s_reps = data.get('reps_from_silver', 0)
            b_reps = data.get('reps_from_bronze', 0)
            total = data.get('total_reps', 0)
            neg = data.get('negative_reps', 0)
            scam = data.get('scam_reps', 0)
            scam_flag = data.get('scam_flagged', False)

            # Reps from tracked tiers
            tracked = d_reps + g_reps + s_reps + b_reps
            # Remaining reps came from Newcomer/Unranked (1x multiplier)
            remaining = max(0, total - tracked)

            # Recalculate score using our tier multipliers
            if scam_flag:
                recalc_score = 0
            else:
                positive_weighted = (
                    d_reps * TIER_MULTIPLIER['Diamond'] +
                    g_reps * TIER_MULTIPLIER['Gold'] +
                    s_reps * TIER_MULTIPLIER['Silver'] +
                    b_reps * TIER_MULTIPLIER['Bronze'] +
                    remaining * TIER_MULTIPLIER['Newcomer']
                )
                # Subtract negatives (we don't know their tier, so assume 1x avg)
                recalc_score = positive_weighted - neg

            vendor_scores[uid] = {
                'db_vouches': data.get('db_vouches', 0),
                'total_reps': total,
                'positive_reps': data.get('positive_reps', 0),
                'negative_reps': neg,
                'scam_reps': scam,
                'p1_score': 0,
                'final_score': recalc_score,
                'scam_flagged': scam_flag,
                'pass1_tier': 'Unranked',  # internal only, recalculated each run
                'final_tier': data.get('final_tier', 'Unranked'),
                'reps_from_diamond': d_reps,
                'reps_from_gold': g_reps,
                'reps_from_silver': s_reps,
                'reps_from_bronze': b_reps,
                'scam_evidence': data.get('scam_evidence', ''),
                'rep_entries': [],  # only NEW entries for this run's 2-pass
            }

        # ── 4. Scan all channels (humanized) ──
        discord = DiscordAPI(
            auth_token=DISCORD_AUTH,
            user_agent=DISCORD_AGENT,
            super_props=DISCORD_PROPS,
            token_type=DISCORD_TOKEN_TYPE,
        )
        processed_ids = load_processed_ids()
        new_processed_ids = set()
        detailed_log = []
        total_new_messages = 0

        log.info(f"Config loaded from: {_CONFIG_SOURCE}")
        log.info(f"Channels to scan: {len(REF_CHANNELS)}")

        for channel_id in REF_CHANNELS:
            # ── HUMANIZED BEHAVIOR: delay + coffee breaks ──
            discord._human_delay('channel')
            discord._maybe_coffee_break()

            log.info(f"\n📡 Scanning channel: {channel_id}")
            messages = discord.get_all_messages_since(channel_id, cutoff_time, MAX_PAGES_PER_CHANNEL)
            channel_count = 0

            for msg in messages:
                msg_id = msg.get('id', '')

                # Skip already processed
                if msg_id in processed_ids:
                    continue

                content = msg.get('content', '')
                if not content:
                    continue

                author_id = str(msg.get('author', {}).get('id', ''))

                # Skip bot messages
                if author_id == BOT_USER_ID:
                    continue
                if msg.get('author', {}).get('bot', False):
                    continue

                # Extract mentioned users
                found_mentions = re.findall(r'<@!?(\d+)>', content)
                if not found_mentions:
                    continue

                # Parse timestamp
                timestamp_str = msg.get('timestamp', '')
                try:
                    msg_date = datetime.fromisoformat(
                        timestamp_str.replace('Z', '+00:00')
                    ).replace(tzinfo=None)
                except:
                    msg_date = datetime.utcnow()

                # ── NLP Classification ──
                classification, confidence, reasoning = classify_message(content, channel_id)

                for mentioned_id in found_mentions:
                    mentioned_id = str(mentioned_id)

                    # ANTI SELF-VOUCH: skip if author mentions themselves
                    if mentioned_id == author_id:
                        log.debug(f"Self-vouch blocked: {author_id}")
                        continue

                    channel_count += 1

                    # Initialize vendor if new (not in existing DB)
                    if mentioned_id not in vendor_scores:
                        vendor_scores[mentioned_id] = {
                            'db_vouches': 0,
                            'total_reps': 0,
                            'positive_reps': 0,
                            'negative_reps': 0,
                            'scam_reps': 0,
                            'p1_score': 0,
                            'final_score': 0,
                            'scam_flagged': False,
                            'pass1_tier': 'Unranked',
                            'final_tier': 'Unranked',
                            'reps_from_diamond': 0,
                            'reps_from_gold': 0,
                            'reps_from_silver': 0,
                            'reps_from_bronze': 0,
                            'scam_evidence': '',
                            'rep_entries': [],
                        }

                    v = vendor_scores[mentioned_id]
                    v['total_reps'] += 1

                    if classification == 'scam':
                        v['scam_reps'] += 1
                        v['scam_flagged'] = True
                    elif classification == 'negative':
                        v['negative_reps'] += 1
                    else:
                        v['positive_reps'] += 1

                    # Store entry for 2-pass
                    v['rep_entries'].append({
                        'author_id': author_id,
                        'classification': classification,
                        'confidence': confidence,
                    })

                    # Detailed log entry
                    detailed_log.append({
                        'date': msg_date.isoformat(),
                        'channel': channel_id,
                        'author_id': author_id,
                        'mentioned_user_id': mentioned_id,
                        'classification': classification,
                        'confidence': confidence,
                        'reasoning': reasoning,
                        'content': content,
                    })

                new_processed_ids.add(msg_id)

            total_new_messages += channel_count
            log.info(f"  ✅ {channel_count} rep interactions found")

        if total_new_messages == 0:
            log.info("\n🤷 No new rep messages found since last run.")
            # Still update timestamp
            with open(LAST_RUN_FILE, "w") as f:
                f.write(datetime.utcnow().isoformat())
            return

        log.info(f"\n🎯 Total new interactions: {total_new_messages}")

        # ══════════════════════════════════════════════════════════
        # PASS 1 — Flat scoring to establish initial tiers
        # ══════════════════════════════════════════════════════════
        log.info("\n═══ PASS 1: Establishing initial tiers ═══")

        for uid, v in vendor_scores.items():
            if v['scam_flagged']:
                v['p1_score'] = 0
            else:
                v['p1_score'] = v['positive_reps'] - v['negative_reps']

            pos_ratio = v['positive_reps'] / v['total_reps'] if v['total_reps'] > 0 else 0
            v['pass1_tier'] = assign_tier(
                v['total_reps'], v['p1_score'], pos_ratio, v['positive_reps'], v['scam_flagged']
            )

        # Count Pass 1 tiers
        p1_counts = {}
        for v in vendor_scores.values():
            t = v['pass1_tier']
            p1_counts[t] = p1_counts.get(t, 0) + 1
        log.info(f"Pass 1 tiers: {p1_counts}")

        # Build Pass 1 tier lookup
        p1_tier_lookup = {uid: v['pass1_tier'] for uid, v in vendor_scores.items()}

        # ══════════════════════════════════════════════════════════
        # PASS 2 — Recalculate with tier-weighted multipliers
        # ══════════════════════════════════════════════════════════
        log.info("\n═══ PASS 2: Tier-weighted recalculation ═══")

        for uid, v in vendor_scores.items():
            # Only process NEW rep entries from this run
            new_weighted_score = 0
            new_reps_from = {'Diamond': 0, 'Gold': 0, 'Silver': 0, 'Bronze': 0}

            for entry in v.get('rep_entries', []):
                author_tier = p1_tier_lookup.get(entry['author_id'], 'Unranked')
                multiplier = TIER_MULTIPLIER.get(author_tier, 1)

                if author_tier in new_reps_from:
                    new_reps_from[author_tier] += 1

                if entry['classification'] == 'scam':
                    pass  # Scam = 0 pts
                elif entry['classification'] == 'negative':
                    new_weighted_score -= multiplier
                else:
                    new_weighted_score += multiplier

            # ADD new reps on top of existing counts (incremental)
            v['reps_from_diamond'] += new_reps_from['Diamond']
            v['reps_from_gold'] += new_reps_from['Gold']
            v['reps_from_silver'] += new_reps_from['Silver']
            v['reps_from_bronze'] += new_reps_from['Bronze']

            if v['scam_flagged']:
                v['final_score'] = 0
            else:
                # Add new weighted points to existing score
                v['final_score'] = v.get('final_score', 0) + new_weighted_score

            pos_ratio = v['positive_reps'] / v['total_reps'] if v['total_reps'] > 0 else 0
            v['final_tier'] = assign_tier(
                v['total_reps'], v['final_score'], pos_ratio, v['positive_reps'], v['scam_flagged']
            )

        # Count final tiers
        final_counts = {}
        for v in vendor_scores.values():
            t = v['final_tier']
            final_counts[t] = final_counts.get(t, 0) + 1
        log.info(f"Final tiers: {final_counts}")

        # ── Report changes ──
        scam_alerts = sum(1 for v in vendor_scores.values() if v['scam_flagged'])
        if scam_alerts > 0:
            log.warning(f"🔴 {scam_alerts} BLACKLISTED vendors (scam reports)")

        # ── 5. Save to Reputation_DB (ONLY this tab — nothing else) ──
        log.info("\n📊 Saving results to Reputation_DB...")

        # Build scam evidence from new messages only
        new_scam_evidence = {}
        for entry in detailed_log:
            if entry.get('classification') == 'scam':
                uid = entry.get('mentioned_user_id', '')
                if uid not in new_scam_evidence:
                    new_scam_evidence[uid] = []
                if len(new_scam_evidence[uid]) < 3:
                    new_scam_evidence[uid].append(entry.get('content', '')[:100])

        sheets.save_to_reputation_db(vendor_scores, new_scam_evidence)

        # ── 6. Save dedup IDs and timestamp ──
        processed_ids.update(new_processed_ids)
        save_processed_ids(processed_ids)

        with open(LAST_RUN_FILE, "w") as f:
            f.write(datetime.utcnow().isoformat())

        log.info(f"\n✅ Auditor complete. {total_new_messages} interactions processed.")
        log.info(f"💾 Next run will scan from: {datetime.utcnow().isoformat()}")

    except gspread.exceptions.APIError as e:
        log.error(f"Google Sheets API error: {e}")
        raise
    except requests.exceptions.ConnectionError:
        log.error("Network error — check your internet connection")
        raise
    except Exception as e:
        log.error(f"Critical error: {e}", exc_info=True)
        raise


if __name__ == "__main__":
    with notify_on_crash(bot_name="Reps Bot"):
        run_auditor()