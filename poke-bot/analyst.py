import os
import re
import json
import time
import logging
from collections import Counter
from datetime import datetime

import gspread
import requests
import google.auth.transport.requests
from google.oauth2.service_account import Credentials
from openai import OpenAI
from dotenv import load_dotenv
from error_notifier import notify_on_crash

# ---------------------------------------------------------------------------
# Logging Setup
# ---------------------------------------------------------------------------
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)
log = logging.getLogger("bot_analyst")

# ---------------------------------------------------------------------------
# Global Configuration
# ---------------------------------------------------------------------------
load_dotenv()

CREDENTIALS_PATH = os.getenv("GOOGLE_SHEETS_CREDENTIALS", "credentials.json").strip()
SPREADSHEET_ID = os.getenv("SPREADSHEET_ID", "").strip()
DEEPSEEK_API_KEY = os.getenv("DEEPSEEK_API_KEY", "").strip()
GOOGLE_CHAT_WEBHOOK = os.getenv("GOOGLE_CHAT_WEBHOOK", "").strip()
REVIEWER_EMAIL = os.getenv("REVIEWER_EMAIL", "").strip()

SHEET_NAME = "poke ad lp"
# Pass 1 is now single-ad (no cross-contamination); Pass 2 verifies VERIFY_BATCH_SIZE at once.
VERIFY_BATCH_SIZE = 5
MAX_RETRIES = 5

# Column indices (0-indexed)
MARKET_NAMES_ROW = 1
MARKET_PRICES_ROW = 2
DATA_START_ROW = 9

COL_DATE = 0       # A
COL_ORIGIN = 1     # B
COL_USERNAME = 2   # C
COL_USERID = 3     # D
COL_MSGID = 4      # E  (Discord message ID — written by main.py for dedup)
COL_PRODUCT = 5    # F
COL_ADD = 6        # G
COL_IMAGE = 7      # H
COL_LEGIT = 8      # I
COL_CLASS = 9      # J

# WTB / Trade keywords — buying ads should never be analyzed as deals.
# Kept in sync with main.py to avoid filter divergence.
BUY_ONLY_KEYWORDS = ["wtb", "looking to buy", "iso", "want to buy", "ltb"]
TRADE_KEYWORDS = ["wtt", "trade", "swap", "ft"]
SELL_KEYWORDS = ["wts", "selling", "sale", "fs", "up for grabs", "lts"]


def contains_any_word(text: str, words: list) -> bool:
    # Whole-word regex match. Substring matching breaks on "refs" (contains "fs"),
    # "results" (contains "lts"), "traded" (contains "trade"), etc.
    for w in words:
        if re.search(r'\b' + re.escape(w) + r'\b', text):
            return True
    return False


# Sanity net for Pass 2: detects when the AI's reason text concludes a different
# class than what it put in `verified_classification`. Row 151 incident:
# reason said "should be NORMAL" twice but output field was "GOOD DEAL".
_CLASS_ALT = r"(GOOD\s+DEAL|SCAM|NORMAL|OVERPRICED|NEEDS?\s+REVIEW|IGNORE)"
_CONTRADICTION_PATTERNS = [
    rf"should\s+be\s+{_CLASS_ALT}",
    rf"actually\s+(?:is\s+|it(?:'s| is)\s+)?{_CLASS_ALT}",
    rf"verification\s+shows(?:\s+it(?:'s| is)?)?\s+(?:actually\s+)?{_CLASS_ALT}",
    rf"(?:correct|right|real|actual)\s+classification\s+(?:is|should\s+be)\s+{_CLASS_ALT}",
]


def _normalize_class_candidate(raw: str):
    """Normalize a regex-captured classification string to a canonical label."""
    candidate = re.sub(r'\s+', ' ', raw.strip().upper())
    if "GOOD" in candidate and "DEAL" in candidate:
        candidate = "GOOD DEAL"
    elif "NEED" in candidate and "REVIEW" in candidate:
        candidate = "NEEDS REVIEW"
    return candidate if candidate in VALID_CLASSIFICATIONS else None


_FINAL_MARKER_PATTERN = re.compile(
    r"FINAL(?:\s+CLASSIFICATION|\s+ANSWER)?\s*[:\-]\s*" + _CLASS_ALT,
    re.IGNORECASE,
)


def detect_pass2_contradiction(reason: str, declared: str):
    """
    Return the class the reason actually concludes, if it differs from `declared`.

    Priority:
      1. Explicit "FINAL: X" marker (primary — the AI is instructed to emit this).
      2. Heuristic patterns ("should be X", "actually X", etc.) as fallback
         for responses that ignored the marker instruction.

    Returns None if reason and declared agree (or no explicit conclusion detected).
    """
    if not reason:
        return None
    declared_norm = declared.upper().strip()

    # Primary: FINAL: marker. Use the LAST occurrence if multiple exist.
    final_matches = list(_FINAL_MARKER_PATTERN.finditer(reason))
    if final_matches:
        candidate = _normalize_class_candidate(final_matches[-1].group(1))
        if candidate and candidate != declared_norm:
            return candidate
        return None  # FINAL marker present and matches declared → trust it.

    # Fallback: heuristic patterns.
    for pat in _CONTRADICTION_PATTERNS:
        for m in re.finditer(pat, reason, re.IGNORECASE):
            candidate = _normalize_class_candidate(m.group(1))
            if candidate and candidate != declared_norm:
                return candidate
    return None

# Valid classifications
VALID_CLASSIFICATIONS = {
    "GOOD DEAL", "SCAM", "NORMAL", "OVERPRICED", "NEEDS REVIEW", "IGNORE"
}

# Color scheme for each classification (Google Sheets API format)
DEAL_COLORS = {
    "GOOD DEAL":              {"red": 0.0,  "green": 0.8,  "blue": 0.0},
    "GOOD DEAL (BLACKLISTED)": {"red": 0.4, "green": 0.4,  "blue": 0.4},
    "SCAM ALERT":             {"red": 0.9,  "green": 0.1,  "blue": 0.1},
    "NORMAL":                 {"red": 0.95, "green": 0.95, "blue": 0.95},
    "OVERPRICED":             {"red": 1.0,  "green": 0.6,  "blue": 0.0},
    "NEEDS REVIEW":           {"red": 1.0,  "green": 0.89, "blue": 0.4},
    "IGNORE":                 {"red": 0.85, "green": 0.85, "blue": 0.85},
}

# ═══════════════════════════════════════════════════════════════
# KITAKAMI DISTRIBUTOR CONFIG
# ═══════════════════════════════════════════════════════════════
KITAKAMI_URL = "https://packlist.kitakamicards.com/packlist-data.json"
KITAKAMI_DEAL_THRESHOLD = 0.875  # 87.5% of market price

# Maps Kitakami "Set|Type" keys to EN spreadsheet column names
KITAKAMI_NAME_MAP = {
    "Phantasmal Flames|Booster Pack":      "Phantasmal Flames - Loose",
    "Ascended Heroes|Booster Pack":        "Ascended Heroes - Loose",
    "Mega Evolution|Booster Pack":         "Mega Evolution - Loose",
    "White Flare|Booster Pack":            "White Flare - Loose",
    "Black Bolt|Booster Pack":             "Black Bolt - Loose",
    "Surging Sparks|Sleeved Booster Pack": "Surging Sparks - Loose",
    "Surging Sparks|Booster Pack":         "Surging Sparks - Loose",
    "Prismatic Evolutions|Booster Pack":   "Prismatic Evolutions - Loose",
    "151|Booster Pack":                    "151 - Loose",
    "Evolving Skies|Booster Pack":         "Evolving Skies - Loose",
    "Perfect Order|Booster Pack":          "Perfect Order - Loose",
}

# Discord ad notification threshold: ≤ 85% of market price
DISCORD_DEAL_THRESHOLD = 0.85

# ═══════════════════════════════════════════════════════════════
# SMART PRODUCT ABBREVIATION MAP
# ═══════════════════════════════════════════════════════════════
PRODUCT_ALIASES = {
    # Phantasmal Flames
    'pf':            'Phantasmal Flames',
    'phantasmal':    'Phantasmal Flames',
    'phantom':       'Phantasmal Flames',
    'phant flames':  'Phantasmal Flames',
    # Ascended Heroes
    'ah':            'Ascended Heroes',
    'ascended':      'Ascended Heroes',
    # White Flare
    'wf':            'White Flare',
    'white flare':   'White Flare',
    # Black Bolt
    'bb':            'Black Bolt',
    'blk bolt':      'Black Bolt',
    'black bolt':    'Black Bolt',
    # Prismatic Evolutions
    'pe':            'Prismatic Evolutions',
    'prism':         'Prismatic Evolutions',
    'prismatic':     'Prismatic Evolutions',
    'prism evo':     'Prismatic Evolutions',
    # Mega Evolution
    'me':            'Mega Evolution',
    'mega':          'Mega Evolution',
    'mega evo':      'Mega Evolution',
    # Surging Sparks
    'ss':            'Surging Sparks',
    'surging':       'Surging Sparks',
    # Evolving Skies
    'es':            'Evolving Skies',
    'evo skies':     'Evolving Skies',
    'evolving':      'Evolving Skies',
    # 151
    '151':           '151',
    'pokemon 151':   '151',
    # Perfect Order
    'po':            'Perfect Order',
    'perfect':       'Perfect Order',
    'perfect order': 'Perfect Order',
    # Destined Rivals
    'dr':            'Destined Rivals',
    'destined':      'Destined Rivals',
    'destined rivals': 'Destined Rivals',
    # Format abbreviations (these help AI, not whitelist matching)
    'etb':           'Elite Trainer Box',
    'pc etb':        'Pokemon Center Elite Trainer Box',
    'upc':           'Ultra Premium Collection',
}

# Load whitelist from config.json (same as main.py)
if os.path.exists("config.json"):
    with open("config.json", "r", encoding='utf-8') as f:
        _config = json.load(f)
    WHITELIST = _config.get('whitelist', [])
else:
    WHITELIST = []


# ---------------------------------------------------------------------------
# DeepSeek Client Setup
# ---------------------------------------------------------------------------
deepseek_client = None

def get_deepseek_client():
    """Lazy-init DeepSeek client."""
    global deepseek_client
    if deepseek_client is None:
        deepseek_client = OpenAI(
            api_key=DEEPSEEK_API_KEY,
            base_url="https://api.deepseek.com"
        )
    return deepseek_client


# ---------------------------------------------------------------------------
# Drive API — posts review comments with @mention on NEEDS REVIEW cells.
# Reuses the same service account as Sheets (drive scope already granted).
# ---------------------------------------------------------------------------
_drive_creds = None


def _get_drive_token() -> str:
    """Get a valid OAuth2 access token for Drive API. Cached + auto-refreshed."""
    global _drive_creds
    if _drive_creds is None:
        _drive_creds = Credentials.from_service_account_file(
            CREDENTIALS_PATH,
            scopes=["https://www.googleapis.com/auth/drive"],
        )
    if not _drive_creds.valid:
        _drive_creds.refresh(google.auth.transport.requests.Request())
    return _drive_creds.token


def add_review_comment(file_id: str, sheet_id: int, row_num: int):
    """
    Post a file-level Drive comment tagging REVIEWER_EMAIL with the cell
    reference (e.g. J218) embedded in the text. Reviewer receives email via
    @mention, opens the link, pastes the cell ref in the Sheets Name Box to
    jump straight to the row. Silently no-ops if REVIEWER_EMAIL is unset.

    Why no cell anchor: Sheets UI does not render Drive-API-created comments
    as inline cell triangles regardless of `anchor` format (tested both
    JSON blob and "sheets/<id>/<A1>" plain string — both accepted by backend
    but ignored by Sheets UI for cell-level rendering). So: unanchored
    comment + cell ref in text = reliable notification + one-click navigation.
    """
    if not REVIEWER_EMAIL or not file_id:
        return

    # Pull the first name from the email (part before @, title-cased) for a friendly greeting.
    reviewer_name = REVIEWER_EMAIL.split("@", 1)[0].split(".", 1)[0].capitalize()
    cell_ref = f"J{row_num}"
    # Deep link to the exact cell — Sheets auto-linkifies URLs in comments, so
    # clicking this opens the sheet tab scrolled to J{row_num}. Beats having
    # plain "J218" text that does nothing on click.
    cell_url = f"https://docs.google.com/spreadsheets/d/{file_id}/edit#gid={sheet_id}&range={cell_ref}"
    content = f"+{REVIEWER_EMAIL} Hi {reviewer_name}, plz review {cell_url}"

    url = f"https://www.googleapis.com/drive/v3/files/{file_id}/comments"
    headers = {"Authorization": f"Bearer {_get_drive_token()}", "Content-Type": "application/json"}
    params = {"fields": "id"}

    try:
        resp = requests.post(
            url, headers=headers, params=params,
            json={"content": content}, timeout=10,
        )
        resp.raise_for_status()
        log.info("📨 Review comment posted for %s → %s.", cell_ref, REVIEWER_EMAIL)
    except Exception as e:
        log.warning("Failed to post review comment for row %d: %s", row_num, e)


# ---------------------------------------------------------------------------
# Helper Functions
# ---------------------------------------------------------------------------
def expand_abbreviations(text: str) -> list[str]:
    """
    Scan text for known product abbreviations and return a list of
    full product names found.
    """
    lower = text.lower()
    found = set()
    for abbr, full_name in PRODUCT_ALIASES.items():
        pattern = r'\b' + re.escape(abbr) + r'\b'
        if re.search(pattern, lower):
            found.add(full_name.lower())
    return list(found)


def matches_whitelist(ad_text: str, product_field: str) -> bool:
    """Check if an ad mentions ANY product from the whitelist."""
    if not WHITELIST:
        return True

    combined = (ad_text + " " + product_field).lower()

    for product in WHITELIST:
        if product.lower() in combined:
            return True

    expanded_products = expand_abbreviations(combined)
    for expanded in expanded_products:
        for product in WHITELIST:
            if product.lower() in expanded or expanded in product.lower():
                return True

    return False


def parse_tier(legit_text: str) -> tuple[str, float]:
    """
    Extract tier name and score from the Legit column.
    Handles: '💎 DIAMOND | Score: 584', '🥇 GOLD | Score: 208',
             '🥇 GOLD SELLER', '👤 18 reps'
    """
    if not legit_text:
        return 'Unknown', 0

    text = legit_text.strip()

    tier_match = re.search(r'(DIAMOND|GOLD|SILVER|BRONZE|NEWCOMER|BLACKLISTED|Unranked)', text, re.IGNORECASE)
    score_match = re.search(r'Score:\s*([\d.]+)', text)

    if tier_match:
        tier = tier_match.group(1).upper()
        if tier == 'UNRANKED':
            tier = 'Unranked'
        score = float(score_match.group(1)) if score_match else 0
        return tier, score

    lower = text.lower()
    if "gold seller" in lower:
        return 'GOLD', 100
    if "silver seller" in lower:
        return 'SILVER', 50
    if "bronze seller" in lower:
        return 'BRONZE', 20
    if "no reps" in lower:
        return 'Unknown', 0

    match = re.search(r"(\d+)\s*reps?", lower)
    if match:
        reps = int(match.group(1))
        if reps >= 20:
            return 'BRONZE', reps
        return 'Newcomer', reps

    return 'Unknown', 0


def is_blacklisted(legit_text: str) -> bool:
    """Check if a seller is blacklisted. Only blacklisted sellers are blocked."""
    tier, _ = parse_tier(legit_text)
    return tier == 'BLACKLISTED'


def is_today(date_str: str) -> bool:
    """
    True if the ad's date is within yesterday, today, or tomorrow (local date).
    The +1 day (tomorrow) covers the UTC-vs-local-timezone drift: Discord timestamps
    are stored in UTC, and near midnight local time the UTC date can already be
    "tomorrow" from the local perspective — those ads should still count as recent.
    """
    if not date_str:
        return False
    today_date = datetime.now().date()
    try:
        row_date_str = date_str[:10]
        dt = datetime.strptime(row_date_str, "%Y-%m-%d").date()
        diff_days = (today_date - dt).days
        return -1 <= diff_days <= 1
    except Exception:
        return False


def safe_get(row: list, idx: int, default: str = "") -> str:
    """Safe list access."""
    if idx < len(row):
        return str(row[idx]).strip()
    return default


def normalize_classification(raw: str) -> str:
    """Normalize AI classification to a valid value."""
    clean = raw.strip().upper()
    if clean in VALID_CLASSIFICATIONS:
        return clean
    if "GOOD" in clean and "DEAL" in clean:
        return "GOOD DEAL"
    if "NEED" in clean and "REVIEW" in clean:
        return "NEEDS REVIEW"
    if "SCAM" in clean:
        return "SCAM"
    log.warning("Unknown classification from AI: '%s' -> defaulting to IGNORE", raw)
    return "IGNORE"


# ---------------------------------------------------------------------------
# Google Sheets Integration
# ---------------------------------------------------------------------------
def connect_sheets():
    """Authenticate and return spreadsheet + worksheet objects."""
    scopes = [
        "https://www.googleapis.com/auth/spreadsheets",
        "https://www.googleapis.com/auth/drive"
    ]
    creds = Credentials.from_service_account_file(CREDENTIALS_PATH, scopes=scopes)
    client = gspread.authorize(creds)
    spreadsheet = client.open_by_key(SPREADSHEET_ID)
    worksheet = spreadsheet.get_worksheet(0)
    log.info("Connected to Google Sheets successfully.")
    return spreadsheet, worksheet


def read_market_prices(ws) -> dict[str, float]:
    """Read current market prices from the top of the spreadsheet."""
    names = ws.row_values(MARKET_NAMES_ROW)
    prices = ws.row_values(MARKET_PRICES_ROW)
    market = {}
    for name, price in zip(names, prices):
        name = name.strip()
        if not name:
            continue
        try:
            market[name] = float(price.replace('$', '').replace(',', '').strip())
        except (ValueError, TypeError):
            continue
    log.info("Market prices loaded: %d products.", len(market))
    return market


def read_unclassified_ads(ws) -> list[dict]:
    """Read today's ads that don't have a classification in Column I yet."""
    all_rows = ws.get_all_values()
    ads = []
    for i, row in enumerate(all_rows):
        row_num = i + 1
        if row_num < DATA_START_ROW:
            continue

        date_str = safe_get(row, COL_DATE)
        classification = safe_get(row, COL_CLASS)

        if not date_str:
            continue
        if not is_today(date_str):
            continue
        if classification:
            continue

        ad_text = safe_get(row, COL_ADD)
        product_field = safe_get(row, COL_PRODUCT)
        legit_text = safe_get(row, COL_LEGIT)

        # WTB/TRADE FILTER — buying ads should never be analyzed as deals
        ad_lower = ad_text.lower()
        is_buy_ad = contains_any_word(ad_lower, BUY_ONLY_KEYWORDS + TRADE_KEYWORDS)
        is_sell_ad = contains_any_word(ad_lower, SELL_KEYWORDS)
        if is_buy_ad and not is_sell_ad:
            log.info("Skipping row %d (WTB/trade ad): %.60s...", row_num, ad_text)
            ads.append({
                "row_num": row_num,
                "date": date_str,
                "origin": safe_get(row, COL_ORIGIN),
                "username": safe_get(row, COL_USERNAME),
                "user_id": safe_get(row, COL_USERID),
                "product": product_field,
                "add_text": ad_text,
                "image": safe_get(row, COL_IMAGE),
                "legit": legit_text,
                "tier": parse_tier(legit_text)[0],
                "skip_ai": True,
            })
            continue

        # WHITELIST FILTER
        if not matches_whitelist(ad_text, product_field):
            log.info("Skipping row %d (no whitelist match): %.60s...", row_num, ad_text)
            ads.append({
                "row_num": row_num,
                "date": date_str,
                "origin": safe_get(row, COL_ORIGIN),
                "username": safe_get(row, COL_USERNAME),
                "user_id": safe_get(row, COL_USERID),
                "product": product_field,
                "add_text": ad_text,
                "image": safe_get(row, COL_IMAGE),
                "legit": legit_text,
                "tier": parse_tier(legit_text)[0],
                "skip_ai": True,
            })
            continue

        ads.append({
            "row_num": row_num,
            "date": date_str,
            "origin": safe_get(row, COL_ORIGIN),
            "username": safe_get(row, COL_USERNAME),
            "user_id": safe_get(row, COL_USERID),
            "product": product_field,
            "add_text": ad_text,
            "image": safe_get(row, COL_IMAGE),
            "legit": legit_text,
            "tier": parse_tier(legit_text)[0],
            "skip_ai": False,
        })

    real_ads = sum(1 for a in ads if not a.get("skip_ai"))
    skip_ads = sum(1 for a in ads if a.get("skip_ai"))
    log.info("Found %d ads to analyze + %d to auto-IGNORE (no whitelist match).", real_ads, skip_ads)
    return ads


# ---------------------------------------------------------------------------
# AI Integration (DeepSeek API — OpenAI-compatible)
# ---------------------------------------------------------------------------
def build_single_ad_prompt(ad: dict, market_prices: dict[str, float]) -> str:
    """Build the analysis prompt for a SINGLE ad (no batch cross-contamination)."""
    prices_text = "\n".join(f"  - {name}: ${price:.2f}" for name, price in market_prices.items())

    prompt = f"""You are a Pokemon TCG market analyst. Analyze this single Discord selling ad and classify the deal.

## CURRENT MARKET PRICES (reference):
{prices_text}

## TCG DICTIONARY & ABBREVIATIONS:
- **Formats:**
  - "bb" or "booster box" = 36-pack sealed box
  - "etb" = Elite Trainer Box
  - "pc etb" = Pokemon Center Elite Trainer Box
  - "bundle" or "booster bundle" = 6-pack sealed box
  - "blister", "sleeved", "loose", or "pack" = single pack
  - "case" = sealed case (usually 6 booster boxes or specific to the product)
  - "upc" = Ultra Premium Collection
  - "packs", "pcks", "pks" = loose/single packs
- **Sets (IMPORTANT - sellers use these abbreviations frequently):**
  - "pf" = Phantasmal Flames
  - "ah" = Ascended Heroes
  - "wf" = White Flare
  - "blk bolt", "black bolt", "bb" (when referring to a set, not booster box) = Black Bolt
  - "pe", "prism", "prismatic" = Prismatic Evolutions
  - "me", "mega" = Mega Evolution
  - "ss", "surging" = Surging Sparks
  - "es", "evo skies" = Evolving Skies
  - "151" = 151
  - "po", "perfect" = Perfect Order

## AD TO ANALYZE (Row {ad['row_num']}):
Seller: {ad['username']}
Reputation: {ad['legit']}
Product field: {ad['product']}
Ad text: {ad['add_text']}

## ABSOLUTE RULE — PRICE SOURCE (READ FIRST):
The ONLY valid market prices are the ones listed in the "CURRENT MARKET PRICES (reference)" section above. You MUST NOT use any other source — not your training data, not general knowledge of Pokemon TCG prices, not averages, not estimates, not guesses. If a product in the ad does NOT match an entry in that list, you have NO market price for it and you CANNOT calculate a percentage. Never fabricate a market price. Never assume a price exists just because the product is well-known. This rule overrides everything else.

## INSTRUCTIONS:
1. Identify ALL products being sold and their asking prices. For each product, check whether a reasonable match exists in the CURRENT MARKET PRICES list (e.g., "PE Bundle" matches "Prismatic Evolutions - Bundle"). Only products with a match in that list have a known market price.
2. For each product that BOTH has a match in the price list AND has a clear asking price in the ad, calculate: (asking_price / listed_market_price) * 100. Use ONLY the price from the list — never a remembered price.
3. Classify each item with a calculable percentage:
   - "GOOD DEAL" = 85% or below of market price.
   - "SCAM" = below 60% of market price.
   - "NORMAL" = 86% to 100% of market price.
   - "OVERPRICED" = above 100% of market price.
4. **MULTI-ITEM RULE (CRITICAL):** If this ad has multiple products, the final classification MUST be the BEST deal found among products that exist in the price list. Priority order: GOOD DEAL > NORMAL > NEEDS REVIEW > OVERPRICED > IGNORE > SCAM. If even ONE item is a GOOD DEAL, classify the entire ad as "GOOD DEAL" and state in the reason which item triggered it.
5. **NO PRICE / TAKING OFFERS RULE:** If products matching the price list are present but NO clear asking price (e.g., "taking offers", "DM me"), classify as "NEEDS REVIEW".
6. **PRODUCT NOT IN PRICE LIST RULE:** If a product mentioned in the ad does NOT match any entry in the CURRENT MARKET PRICES list, you CANNOT classify it. List it in `products_found` and flag in `reason` that no market reference exists, but do NOT assign it a `market_price` or `percentage`. If the entire ad has NO products matching the list, classify the whole ad as "IGNORE".
7. **NO GUESSING:** If you find yourself reaching for a price "from memory" or "roughly" or "about $X" — STOP. That price is not valid. Only the exact numbers from CURRENT MARKET PRICES are valid.

## STRICT RULE: Only use these EXACT classifications: "GOOD DEAL", "SCAM", "NORMAL", "OVERPRICED", "NEEDS REVIEW", "IGNORE". No other values are allowed.

## RESPOND IN THIS EXACT JSON FORMAT (no markdown, no code blocks, just raw JSON object):
{{
  "row_num": {ad['row_num']},
  "products_found": ["product name 1", "product name 2"],
  "asking_prices": [<price1>, <price2>],
  "market_prices": [<market1>, <market2>],
  "percentages": [<pct1>, <pct2>],
  "classification": "GOOD DEAL" | "SCAM" | "NORMAL" | "OVERPRICED" | "NEEDS REVIEW" | "IGNORE",
  "reason": "brief explanation showing which item is the best deal"
}}
"""
    return prompt


def _extract_retry_delay(error) -> int:
    """Try to parse a retry delay from an API error response."""
    try:
        err_str = str(error)
        match = re.search(r'retry.*?(\d+(?:\.\d+)?)\s*s', err_str, re.IGNORECASE)
        if match:
            return int(float(match.group(1))) + 2
    except Exception:
        pass
    return 0


def analyze_single_ad(ad: dict, market_prices: dict[str, float]) -> dict:
    """
    Send ONE ad to DeepSeek with auto-retry. Returns a single result dict.
    Eliminates cross-contamination risk from batching unrelated ads.
    Raises on persistent failure so error_notifier can fire a crash alert.
    """
    prompt = build_single_ad_prompt(ad, market_prices)
    client = get_deepseek_client()
    row_num = ad["row_num"]

    for attempt in range(1, MAX_RETRIES + 1):
        try:
            response = client.chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": "You are a Pokemon TCG market analyst. Always respond with a single valid JSON object, no markdown."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                max_tokens=1024,
                response_format={"type": "json_object"}
            )

            text = response.choices[0].message.content.strip()
            if text.startswith("`" * 3):
                text = re.sub(r"^`{3}(?:json)?\s*", "", text)
                text = re.sub(r"\s*`{3}$", "", text)

            parsed = json.loads(text)

            # Expected: a single dict with "classification"
            if isinstance(parsed, dict) and "classification" in parsed:
                parsed.setdefault("row_num", row_num)
                return parsed

            # Wrapped: {"result": {...}} or {"results": [{...}]}
            if isinstance(parsed, dict):
                for val in parsed.values():
                    if isinstance(val, dict) and "classification" in val:
                        val.setdefault("row_num", row_num)
                        return val
                    if isinstance(val, list) and val and isinstance(val[0], dict) and "classification" in val[0]:
                        result = val[0]
                        result.setdefault("row_num", row_num)
                        return result

            log.warning("Row %d: unexpected JSON structure: %s",
                        row_num, list(parsed.keys()) if isinstance(parsed, dict) else type(parsed).__name__)
            break

        except json.JSONDecodeError as e:
            log.warning("Attempt %d (row %d): invalid JSON: %s", attempt, row_num, e)
            if attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)

        except Exception as e:
            err_str = str(e)
            log.warning("Attempt %d (row %d): DeepSeek error: %s", attempt, row_num, err_str)
            if "429" in err_str or "rate" in err_str.lower():
                retry_delay = _extract_retry_delay(e)
                wait = max(retry_delay, 2 ** attempt)
                log.info("Rate limited — waiting %ds before retry...", wait)
                time.sleep(wait)
            elif attempt < MAX_RETRIES:
                time.sleep(2 ** attempt)

    log.error("Failed to analyze row %d after %d attempts.", row_num, MAX_RETRIES)
    raise RuntimeError(
        f"DeepSeek API failed for row {row_num} after {MAX_RETRIES} attempts — "
        "likely invalid API key, service down, or persistent rate limit."
    )


# ---------------------------------------------------------------------------
# Verification Pass — Independent confirmation of each classification
# ---------------------------------------------------------------------------
def build_verify_batch_prompt(items: list[dict], market_prices: dict[str, float]) -> str:
    """
    Build a batch verification prompt.
    items: list of {'ad': ..., 'first_result': ...} — each item's Pass 1 result
    is already anchored to its ad, so cross-contamination risk is minimal here.
    """
    prices_text = "\n".join(f"  - {name}: ${price:.2f}" for name, price in market_prices.items())

    items_text = ""
    for idx, item in enumerate(items):
        ad = item['ad']
        first = item['first_result']
        products = ", ".join(str(p) for p in first.get("products_found", []))
        asking = ", ".join(
            f"${p:.2f}" if isinstance(p, (int, float)) else str(p)
            for p in first.get("asking_prices", [])
        )
        market = ", ".join(
            f"${p:.2f}" if isinstance(p, (int, float)) else str(p)
            for p in first.get("market_prices", [])
        )
        pcts = ", ".join(
            f"{p:.1f}%" if isinstance(p, (int, float)) else str(p)
            for p in first.get("percentages", [])
        )

        items_text += f"""
--- Item #{idx + 1} (Row {ad['row_num']}) ---
Seller: {ad['username']}
Reputation: {ad['legit']}
Product field: {ad['product']}
Ad text: {ad['add_text']}

Previous analysis:
  Classification: {first.get('classification', 'UNKNOWN')}
  Products found: {products}
  Asking prices: {asking}
  Market prices: {market}
  Percentages: {pcts}
  Reason: {first.get('reason', 'N/A')}
"""

    prompt = f"""You are a Pokemon TCG market analyst performing VERIFICATION CHECKS on previous AI analyses.

## CURRENT MARKET PRICES:
{prices_text}

## ITEMS TO VERIFY:
{items_text}

## ABSOLUTE RULE — PRICE SOURCE (READ FIRST):
The ONLY valid market prices are the ones listed in the "CURRENT MARKET PRICES" section above. You MUST NOT use any other source — not your training data, not general knowledge, not averages, not estimates. If the previous analysis cited a `market_price` that does NOT appear in the CURRENT MARKET PRICES list above, that price is FABRICATED and the analysis is WRONG — override the classification accordingly. If a product in the ad has no match in the price list, it has no market price, full stop. Never fabricate.

## FOR EACH ITEM, verify INDEPENDENTLY (do not let one item influence another):
1. **BUY vs SELL — READ CAREFULLY.** Does the ad contain "wtb", "looking to buy", "want to buy", "iso", "ltb"?
   - If YES and there is NO selling language (wts, fs, for sale, selling) → this is a BUYING ad → MUST be "IGNORE".
   - **A price inside a WTB ad is what the buyer is willing to PAY, not a seller's offer.** Do not classify as GOOD DEAL just because a price is mentioned.
   - Example that must be IGNORE: `"WTB 50 packs of AH at $10/pack! 40+ refs available"` — the person wants to BUY at $10. Not selling at $10.
   - If the ad contains BOTH a WTB section AND a WTS/FS section → ignore the WTB part entirely and verify ONLY the selling portion.
2. **Products**: Are the products correctly identified from the ad text?
3. **Price source check (CRITICAL)**: Every `market_prices` value cited by the previous analysis MUST be literally present in the CURRENT MARKET PRICES list above. If any cited market price is NOT in that list, the previous analysis hallucinated it — the product should be treated as "not in price list" and not classified on that basis. Flag it in your reason.
4. **Asking prices**: Are the asking prices correctly extracted from the ad? Are they the SELLER's prices (not a buyer's offer)?
5. **Math**: Is the percentage (asking / market * 100) correct, using ONLY listed market prices?
6. **Classification**: Based on all above — and using ONLY products that match the price list — is the classification justified? If the previous analysis classified based on a fabricated price, the correct classification is either IGNORE (no valid products) or should be recomputed from real matches only.
7. **OUTPUT CONSISTENCY (CRITICAL)**: Your `verified_classification` field MUST be IDENTICAL to the class your reasoning concludes. Contradicting yourself between reason and output field is a hard error.
8. **MANDATORY FINAL MARKER**: Your `reason` field MUST end with this exact literal marker as its last line:

   `FINAL: <classification>`

   where `<classification>` is exactly one of: `GOOD DEAL`, `SCAM`, `NORMAL`, `OVERPRICED`, `NEEDS REVIEW`, `IGNORE`. This marker is the authoritative final answer — it MUST match the `verified_classification` field exactly. Before emitting the JSON, compare the FINAL marker with the `verified_classification` field; if they differ, fix the field to match the marker. Example reason ending: `"...percentage is 88.1%, within NORMAL range. FINAL: NORMAL"`.

## CLASSIFICATION RULES:
- "GOOD DEAL" = seller asking ≤85% of market price
- "SCAM" = seller asking <60% of market price
- "NORMAL" = 86-100% of market
- "OVERPRICED" = >100% of market
- "NEEDS REVIEW" = recognized products but no clear asking price
- "IGNORE" = no recognized products, OR this is a buying/trading ad

## RESPOND IN THIS EXACT JSON FORMAT (no markdown, no code blocks, one object per item):
[
  {{
    "row_num": <row number>,
    "verified_classification": "GOOD DEAL" | "SCAM" | "NORMAL" | "OVERPRICED" | "NEEDS REVIEW" | "IGNORE",
    "changed": true | false,
    "reason": "brief explanation"
  }}
]
"""
    return prompt


def verify_batch(items: list[dict], market_prices: dict[str, float]) -> dict[int, dict]:
    """
    Verify up to VERIFY_BATCH_SIZE ads in a single AI call.
    items: list of {'ad': ..., 'first_result': ...}
    Returns {row_num: verification_dict}. On failure, each row falls back to
    the original Pass 1 classification.
    """
    if not items:
        return {}

    prompt = build_verify_batch_prompt(items, market_prices)
    client = get_deepseek_client()

    for attempt in range(1, 3):
        try:
            response = client.chat.completions.create(
                model="deepseek-chat",
                messages=[
                    {"role": "system", "content": "You are a Pokemon TCG market analyst performing quality control on multiple items. Evaluate each item independently. Respond with valid JSON only."},
                    {"role": "user", "content": prompt}
                ],
                temperature=0.1,
                max_tokens=4096,
                response_format={"type": "json_object"}
            )

            text = response.choices[0].message.content.strip()
            if text.startswith("`" * 3):
                text = re.sub(r"^`{3}(?:json)?\s*", "", text)
                text = re.sub(r"\s*`{3}$", "", text)

            parsed = json.loads(text)

            # Unwrap — DeepSeek json_object mode often wraps an array in an object
            if isinstance(parsed, dict):
                for val in parsed.values():
                    if isinstance(val, list):
                        parsed = val
                        break
                else:
                    if "verified_classification" in parsed and "row_num" in parsed:
                        parsed = [parsed]
                    else:
                        log.warning("Verify batch: unexpected JSON structure: %s", list(parsed.keys()))
                        parsed = []

            out = {}
            for r in parsed:
                if isinstance(r, dict) and r.get("row_num") is not None:
                    out[r["row_num"]] = r
            log.info("Verify batch: %d/%d items returned.", len(out), len(items))
            return out

        except json.JSONDecodeError as e:
            log.warning("Verify batch attempt %d: invalid JSON: %s", attempt, e)
            if attempt < 2:
                time.sleep(2)
        except Exception as e:
            log.warning("Verify batch attempt %d failed: %s", attempt, e)
            if attempt < 2:
                time.sleep(2)

    # Fallback: keep each original classification
    return {
        item['ad']['row_num']: {
            "row_num": item['ad']['row_num'],
            "verified_classification": item['first_result'].get("classification", "IGNORE"),
            "changed": False,
            "reason": "Verification failed — keeping original",
        }
        for item in items
    }


# ---------------------------------------------------------------------------
# Kitakami Distributor Price Check
# ---------------------------------------------------------------------------
def fetch_kitakami_prices() -> list[dict]:
    """Fetch product prices from Kitakami Cards distributor JSON."""
    try:
        resp = requests.get(
            KITAKAMI_URL,
            params={"v": int(time.time())},
            timeout=15
        )
        resp.raise_for_status()
        all_items = resp.json()
    except Exception as e:
        log.error("Failed to fetch Kitakami data: %s", e)
        return []

    products = []
    for item in all_items:
        if item.get("comingSoon"):
            continue

        try:
            price = float(item.get("ourPrice", 0))
        except (ValueError, TypeError):
            continue

        if price <= 0:
            continue

        product_type = item.get("product", "").replace(item.get("set", ""), "").strip() or "Pack"
        key = f"{item.get('set', '')}|{product_type}"

        products.append({
            "set": item.get("set", ""),
            "type": product_type,
            "price": price,
            "stock": int(item.get("inStock", 0)),
            "key": key,
        })

    log.info("Kitakami fetched: %d products.", len(products))
    return products


def check_kitakami_deals(market_prices: dict[str, float]) -> list[dict]:
    """
    Compare Kitakami distributor prices against EN market prices.
    Returns list of deals at or below 87.5% of market.
    """
    kitakami_products = fetch_kitakami_prices()
    if not kitakami_products:
        return []

    # Build lowercase lookup for market prices
    market_lower = {k.lower(): (k, v) for k, v in market_prices.items()}

    deals = []

    for product in kitakami_products:
        # Match Kitakami product to EN column name
        en_name = None

        # Step 1: Exact map
        if product["key"] in KITAKAMI_NAME_MAP:
            en_name = KITAKAMI_NAME_MAP[product["key"]]

        # Step 1b: Fuzzy map match
        if not en_name:
            for map_key, map_val in KITAKAMI_NAME_MAP.items():
                if (product["set"].lower() in map_key.lower() and
                    ("booster pack" in product["type"].lower() or
                     "pack" in product["type"].lower() or
                     product["type"].lower() in map_key.lower())):
                    en_name = map_val
                    break

        # Step 2: Fuzzy "SetName - Loose"
        if not en_name:
            fuzzy = f"{product['set']} - Loose"
            if fuzzy.lower() in market_lower:
                en_name = market_lower[fuzzy.lower()][0]

        if not en_name:
            continue

        # Get market price
        market_price = market_prices.get(en_name)
        if not market_price or market_price <= 0:
            continue

        ratio = product["price"] / market_price

        if ratio <= KITAKAMI_DEAL_THRESHOLD:
            pct = ratio * 100
            deals.append({
                "set": product["set"],
                "type": product["type"],
                "kitakami_price": product["price"],
                "market_price": market_price,
                "en_name": en_name,
                "percentage": pct,
                "stock": product["stock"],
            })
            log.info(
                "KITAKAMI DEAL: %s — $%.2f vs Market $%.2f (%.1f%%) [%d in stock]",
                product["set"], product["price"], market_price, pct, product["stock"]
            )

    log.info("Kitakami check complete: %d deals found (threshold: %.1f%%).", len(deals), KITAKAMI_DEAL_THRESHOLD * 100)
    return deals


# ---------------------------------------------------------------------------
# Webhook Notifications (Google Chat)
# ---------------------------------------------------------------------------
def send_google_chat_alert(ad: dict, result: dict, alert_type: str):
    """Send formatted alert to Google Chat room for Discord ads."""
    if not GOOGLE_CHAT_WEBHOOK:
        return

    products = ", ".join(str(p) for p in result.get("products_found", ["?"]))
    prices = ", ".join(
        f"${p:.2f}" if isinstance(p, (int, float)) else "?"
        for p in result.get("asking_prices", [])
    )
    market = ", ".join(
        f"${p:.2f}" if isinstance(p, (int, float)) else "?"
        for p in result.get("market_prices", [])
    )
    pcts = ", ".join(
        f"{p:.0f}%" if isinstance(p, (int, float)) else "?%"
        for p in result.get("percentages", [])
    )

    headers = {
        "GOOD DEAL":    "🟢 *GOOD DEAL FOUND!*\n\n",
        "NEEDS REVIEW": "🟡 *POTENTIAL DEAL (NEEDS REVIEW)*\n\n",
    }
    header = headers.get(alert_type, "🔔 *DEAL ALERT*\n\n")

    message = {
        "text": (
            f"{header}"
            f"📦 *Products:* {products}\n"
            f"💰 *Asking:* {prices} (Market: {market} / {pcts})\n\n"
            f"👤 *Seller:* {ad['username']} (ID: {ad['user_id']})\n"
            f"⭐ *Reputation:* {ad['legit']}\n"
            f"📺 *Origin:* {ad['origin']}\n"
            f"📝 *Reason:* {result.get('reason', 'N/A')}\n\n"
            f"📋 *Spreadsheet:* https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}"
        )
    }

    try:
        resp = requests.post(GOOGLE_CHAT_WEBHOOK, json=message, timeout=10)
        resp.raise_for_status()
        log.info("Alert [%s] sent for deal from %s.", alert_type, ad["username"])
    except requests.RequestException as e:
        error_details = e.response.text if e.response is not None else str(e)
        log.error("Webhook error: %s | Details: %s", e, error_details)


def send_kitakami_alert(deals: list[dict]):
    """Send consolidated Kitakami deal alert to Google Chat."""
    if not GOOGLE_CHAT_WEBHOOK or not deals:
        return

    lines = []
    for d in deals:
        lines.append(
            f"• *{d['set']}* ({d['type']}): "
            f"${d['kitakami_price']:.2f} vs Market ${d['market_price']:.2f} "
            f"({d['percentage']:.1f}%) — {d['stock']} in stock"
        )

    message = {
        "text": (
            "🔵 *KITAKAMI DISTRIBUTOR DEALS FOUND!*\n\n"
            + "\n".join(lines)
            + f"\n\n🛒 *Shop:* https://packlist.kitakamicards.com\n"
            f"📋 *Spreadsheet:* https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}"
        )
    }

    try:
        resp = requests.post(GOOGLE_CHAT_WEBHOOK, json=message, timeout=10)
        resp.raise_for_status()
        log.info("Kitakami deal alert sent (%d deals).", len(deals))
    except requests.RequestException as e:
        error_details = e.response.text if e.response is not None else str(e)
        log.error("Kitakami webhook error: %s | Details: %s", e, error_details)


# ---------------------------------------------------------------------------
# Main Flow
# ---------------------------------------------------------------------------
def main():
    log.info("=" * 60)
    log.info("Deal Analyst Bot V5 — DeepSeek + Kitakami Monitor")
    log.info("=" * 60)

    # 1. Environment validation
    if not SPREADSHEET_ID or not DEEPSEEK_API_KEY:
        raise RuntimeError("Missing keys! Check your .env file (SPREADSHEET_ID, DEEPSEEK_API_KEY).")

    spreadsheet, ws = connect_sheets()

    # 2. Prepare data
    market_prices = read_market_prices(ws)
    if not market_prices:
        raise RuntimeError("Market prices not found.")

    # ══════════════════════════════════════════════════════════
    # PHASE 1: KITAKAMI DISTRIBUTOR CHECK
    # ══════════════════════════════════════════════════════════
    log.info("-" * 40)
    log.info("PHASE 1: Kitakami Distributor Price Check")
    log.info("-" * 40)

    kitakami_deals = check_kitakami_deals(market_prices)
    if kitakami_deals:
        send_kitakami_alert(kitakami_deals)
    else:
        log.info("No Kitakami deals below %.1f%% threshold.", KITAKAMI_DEAL_THRESHOLD * 100)

    # ══════════════════════════════════════════════════════════
    # PHASE 2: DISCORD AD ANALYSIS
    # ══════════════════════════════════════════════════════════
    log.info("-" * 40)
    log.info("PHASE 2: Discord Ad Analysis (DeepSeek)")
    log.info("-" * 40)

    ads = read_unclassified_ads(ws)
    if not ads:
        log.info("No ads to classify. Bot is resting.")
        # Still show summary if Kitakami found deals
        if kitakami_deals:
            log.info("But %d Kitakami deals were found and notified!", len(kitakami_deals))
        return

    # Separate: ads to send to AI vs auto-IGNORE
    ai_ads = [a for a in ads if not a.get("skip_ai")]
    skip_ads = [a for a in ads if a.get("skip_ai")]

    # 3. Process in batches
    updates_text = []
    updates_color = []
    stats = Counter()

    # Auto-IGNORE ads that don't match whitelist
    for ad in skip_ads:
        row_num = ad["row_num"]
        classification = "IGNORE"
        stats[classification] += 1
        updates_text.append({
            "range": f"J{row_num}",
            "values": [[classification]]
        })
        if classification in DEAL_COLORS:
            updates_color.append({
                "repeatCell": {
                    "range": {
                        "sheetId": ws.id,
                        "startRowIndex": row_num - 1,
                        "endRowIndex": row_num,
                        "startColumnIndex": COL_CLASS,
                        "endColumnIndex": COL_CLASS + 1
                    },
                    "cell": {
                        "userEnteredFormat": {
                            "backgroundColor": DEAL_COLORS[classification],
                            "textFormat": {"bold": True}
                        }
                    },
                    "fields": "userEnteredFormat(backgroundColor,textFormat)"
                }
            })

    # Track alerts to prevent duplicate notifications
    alerted_keys = set()

    # NEEDS REVIEW row numbers — comments posted AFTER sheet write so the Drive
    # anchor references the final "NEEDS REVIEW" text instead of an empty cell
    # (empty-then-written caused "Original content deleted" in comments panel).
    rows_needing_review = []

    # ══════════════════════════════════════════════════════════
    # NEW FLOW:
    #   PASS 1 (individual): analyze_single_ad — one call per ad, no cross-contamination
    #   PASS 2 (batch of VERIFY_BATCH_SIZE): verify_batch — one call per N ads
    # ══════════════════════════════════════════════════════════
    pending = []  # accumulator: [{'ad', 'first_result', 'pass1_class'}]

    def flush_verification():
        """Run Pass 2 on pending items, apply overrides, notify, queue sheet writes."""
        if not pending:
            return
        verifications = verify_batch(pending, market_prices)

        for item in pending:
            ad = item['ad']
            result = item['first_result']
            pass1_class = item['pass1_class']
            row_num = ad["row_num"]

            verification = verifications.get(row_num, {
                "verified_classification": pass1_class,
                "changed": False,
                "reason": "Verification missing — keeping original",
            })
            verified_class = normalize_classification(
                verification.get("verified_classification", pass1_class)
            )
            reason_text = verification.get("reason", "")

            # Safety net: if Pass 2's reason text concludes a different class than its
            # output field, trust the reason. Catches cases like row 151 where the AI
            # wrote "should be NORMAL" twice in the reason but emitted "GOOD DEAL".
            contradicted = detect_pass2_contradiction(reason_text, verified_class)
            if contradicted:
                log.warning(
                    "🚩 Row %d: Pass 2 SELF-CONTRADICTION — output '%s' but reason concludes '%s'. Using reason's conclusion.",
                    row_num, verified_class, contradicted,
                )
                verified_class = contradicted

            if verified_class != pass1_class:
                log.warning(
                    "⚠️ VERIFICATION OVERRIDE Row %d: %s → %s | Reason: %s",
                    row_num, pass1_class, verified_class, reason_text or "N/A",
                )
                classification = verified_class
            else:
                log.info(
                    "✅ Row %d verified: %s | Reason: %s",
                    row_num, pass1_class, reason_text or "N/A",
                )
                classification = pass1_class

            # Notification rules (same as before)
            if classification == "GOOD DEAL":
                if is_blacklisted(ad["legit"]):
                    classification = "GOOD DEAL (BLACKLISTED)"
                    log.info("Row %d -> GOOD DEAL but seller is BLACKLISTED — no notification.", row_num)
                else:
                    products_key = ad["user_id"] + "|" + ",".join(
                        sorted(str(p).lower() for p in result.get("products_found", []))
                    )
                    if products_key not in alerted_keys:
                        send_google_chat_alert(ad, result, "GOOD DEAL")
                        alerted_keys.add(products_key)
                    else:
                        log.info("Row %d -> Skipping duplicate alert (same seller + products).", row_num)

            # Defer Drive comment posting until AFTER sheet write — otherwise the
            # anchor captures an empty cell and later loses it to the batch update.
            if classification == "NEEDS REVIEW":
                rows_needing_review.append(row_num)

            reason = result.get("reason", "No justification")
            products_seen = result.get("products_found", [])
            log.info("Row %d -> %s | Products: %s | Reason: %s",
                     row_num, classification, products_seen, reason)

            stats[classification] += 1

            updates_text.append({
                "range": f"J{row_num}",
                "values": [[classification]]
            })

            if classification in DEAL_COLORS:
                updates_color.append({
                    "repeatCell": {
                        "range": {
                            "sheetId": ws.id,
                            "startRowIndex": row_num - 1,
                            "endRowIndex": row_num,
                            "startColumnIndex": COL_CLASS,
                            "endColumnIndex": COL_CLASS + 1
                        },
                        "cell": {
                            "userEnteredFormat": {
                                "backgroundColor": DEAL_COLORS[classification],
                                "textFormat": {"bold": True}
                            }
                        },
                        "fields": "userEnteredFormat(backgroundColor,textFormat)"
                    }
                })

        pending.clear()

    # Pass 1 individually; flush Pass 2 every VERIFY_BATCH_SIZE ads
    for idx, ad in enumerate(ai_ads, start=1):
        log.info("Pass 1: analyzing ad %d of %d (row %d)...", idx, len(ai_ads), ad["row_num"])
        result = analyze_single_ad(ad, market_prices)
        pass1_class = normalize_classification(result.get("classification", "IGNORE"))

        pending.append({"ad": ad, "first_result": result, "pass1_class": pass1_class})

        if len(pending) >= VERIFY_BATCH_SIZE:
            log.info("Pass 2: verifying batch of %d...", len(pending))
            flush_verification()
            # Brief pause between verify batches (matches old pacing)
            if idx < len(ai_ads):
                time.sleep(2)

    # Verify any remainder
    if pending:
        log.info("Pass 2: verifying final batch of %d...", len(pending))
        flush_verification()

    # 4. Write to Google Sheets
    if updates_text:
        log.info("Writing %d classifications to spreadsheet...", len(updates_text))
        ws.batch_update(updates_text)

    if updates_color:
        log.info("Applying color scheme (%d cells)...", len(updates_color))
        spreadsheet.batch_update({"requests": updates_color})

    # Post review comments AFTER the sheet has been written. The cells now contain
    # "NEEDS REVIEW", so the Drive anchor references real content and renders in
    # the comments panel properly (no "Original content deleted").
    if rows_needing_review and REVIEWER_EMAIL:
        log.info("Posting %d review comments for %s...", len(rows_needing_review), REVIEWER_EMAIL)
        for row_num in rows_needing_review:
            add_review_comment(SPREADSHEET_ID, ws.id, row_num)

    # 5. Summary
    log.info("=" * 60)
    log.info("OPERATION SUMMARY:")
    log.info("-" * 40)
    log.info("  KITAKAMI DEALS:           %d", len(kitakami_deals))
    log.info("-" * 40)
    for label, count in stats.most_common():
        log.info("  %-25s : %d", label, count)
    log.info("  %-25s : %d", "TOTAL DISCORD ADS", sum(stats.values()))
    log.info("=" * 60)
    log.info("Operation completed successfully!")
    log.info("=" * 60)


if __name__ == "__main__":
    with notify_on_crash(bot_name="Analyst"):
        main()
