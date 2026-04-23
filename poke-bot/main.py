import json
import os
import requests
import time
import re
import gspread
import random
from datetime import datetime, timedelta
from oauth2client.service_account import ServiceAccountCredentials
from error_notifier import notify_on_crash

# --- 1. ACCESS SETTINGS ---
if os.path.exists("config.json"):
    with open("config.json", "r", encoding='utf-8') as f:
        config = json.load(f)
else:
    config = {"auth": "", "agent": "", "props": "", "channels": []}

HEADERS = {
    'Authorization': config['auth'],
    'user-agent': config['agent'],
    'x-super-properties': config['props']
}

TARGET_CHANNELS = config['channels']

WHITELIST = config.get('whitelist', [])

SELL_KEYWORDS = ["wts", "selling", "sale", "fs", "up for grabs", "lts"]
BUY_ONLY_KEYWORDS = ["wtb", "looking to buy", "iso", "want to buy", "ltb"]
TRADE_KEYWORDS = ["wtt", "trade", "swap", "ft"]


def contains_any_word(text: str, words: list) -> bool:
    # Whole-word regex match. Substring matching breaks on "refs" (contains "fs"),
    # "results" (contains "lts"), "traded" (contains "trade"), etc.
    for w in words:
        if re.search(r'\b' + re.escape(w) + r'\b', text):
            return True
    return False

JSON_FILE = 'credentials.json'
SHEET_NAME = 'poke ad lp'

# ============================================================
#  SPREADSHEET LAYOUT CONSTANTS
#  Row 1-6:  Price headers + market prices (EN, Kitakami, JP)
#  Row 7-8:  (empty)
#  Row 9:    Buttons row
#  Row 10:   (empty)
#  Row 11:   Tool icons
#  Row 12:   Ad table headers
#  Row 13+:  Ad data
#
#  Column layout (row 13+):
#    A=timestamp  B=channel  C=author_name  D=user_id
#    E=message_id (Discord snowflake — primary dedup key)
#    F=product_summary  G=content  H=image  I=rep_label
# ============================================================
AD_DATA_START_ROW = 13


def _is_discord_id(s):
    # Discord snowflakes are 17–20 digit numeric strings
    return s.isdigit() and 17 <= len(s) <= 20


# --- 2. REPUTATION LOGIC (Updated for 15-column Reputation_DB) ---
# New layout: A=Rank, B=User ID, C=DB Vouches, D=Confirmed Trades,
#   E=Positive, F=Negative, G=Scam, H=Final Score,
#   I=Positive %, J=Final Tier, K-N=Reps from tiers, O=Scam Evidence

def carregar_reputacao(spreadsheet):
    """
    Load vendor reputation from Reputation_DB tab.
    Only reads: B=User ID, H=Final Score, J=Final Tier.
    Returns dict: {user_id: {'tier': str, 'score': float}}
    """
    try:
        aba_rep = None
        for aba in spreadsheet.worksheets():
            if aba.title == "Reputation_DB":
                aba_rep = aba
                break
        if not aba_rep:
            return {}

        dados = aba_rep.get_all_values()[1:]  # Skip header row
        rep_dict = {}
        for linha in dados:
            if not linha or len(linha) < 10:
                continue
            uid = str(linha[1]).strip()  # Column B = User ID
            if not uid:
                continue
            rep_dict[uid] = {
                'tier': str(linha[9]).strip() if len(linha) > 9 else 'Unranked',   # Column J = Final Tier
                'score': float(linha[7]) if len(linha) > 7 and linha[7] else 0,    # Column H = Final Score
            }
        return rep_dict
    except Exception as e:
        print(f"⚠️ Error loading reputation: {e}")
        return {}


def classificar_vendedor(user_id, rep_dict):
    """
    Classify a seller based on their tier and score from Reputation_DB.
    Returns (label_string, background_color_dict) for the ads sheet.
    """
    data = rep_dict.get(str(user_id))

    if not data:
        return "❓ No reps", {"red": 1.0, "green": 1.0, "blue": 1.0}

    tier = data.get('tier', 'Unranked')
    score = data.get('score', 0)
    score_display = int(score) if score == int(score) else round(score, 1)

    # Match the exact tier names from the rep bot
    if tier == 'Diamond':
        return f"💎 DIAMOND | Score: {score_display}", {"red": 0.0, "green": 1.0, "blue": 1.0}
    elif tier == 'Gold':
        return f"🥇 GOLD | Score: {score_display}", {"red": 1.0, "green": 0.84, "blue": 0.0}
    elif tier == 'Silver':
        return f"🥈 SILVER | Score: {score_display}", {"red": 0.75, "green": 0.75, "blue": 0.75}
    elif tier == 'Bronze':
        return f"🥉 BRONZE | Score: {score_display}", {"red": 0.8, "green": 0.5, "blue": 0.2}
    elif tier == 'Newcomer':
        return f"👤 NEWCOMER | Score: {score_display}", {"red": 0.68, "green": 0.85, "blue": 0.95}
    elif tier == 'BLACKLISTED':
        return "🚫 BLACKLISTED", {"red": 1.0, "green": 0.85, "blue": 0.85}
    elif tier == 'Unranked' and score > 0:
        return f"👤 Unranked | Score: {score_display}", {"red": 0.88, "green": 0.95, "blue": 1.0}
    else:
        return "❓ No reps", {"red": 1.0, "green": 1.0, "blue": 1.0}


# --- 3. MAIN ENGINE ---

def run_humanized_scraper():
    print("\n" + "="*50)
    print("🤖 Pokémon Scraper V14.3 - ROW 13 LAYOUT FIX")
    print("="*50)

    try:
        scope = ["https://spreadsheets.google.com/feeds", "https://www.googleapis.com/auth/drive"]
        creds = ServiceAccountCredentials.from_json_keyfile_name(JSON_FILE, scope)
        client = gspread.authorize(creds)
        spreadsheet = client.open(SHEET_NAME)
        worksheet = spreadsheet.get_worksheet(0)

        reputacao = carregar_reputacao(spreadsheet)
        print(f"📊 Loaded {len(reputacao)} vendors from Reputation_DB")

        all_rows = worksheet.get_all_values()

        # Dedup by Discord message ID (col E) — unique, stable, immune to Sheets round-trip issues.
        # Legacy rows (written before col E existed) fall back to old token: date + uid + content (col F).
        seen_message_ids = set()
        seen_legacy_tokens = set()

        def ingest_dedup_rows(rows):
            for r in rows:
                if len(r) < 4 or not r[0].strip():
                    continue
                msg_id_cell = r[4].strip().lstrip(chr(39)) if len(r) > 4 else ''
                if _is_discord_id(msg_id_cell):
                    seen_message_ids.add(msg_id_cell)
                elif len(r) >= 6:
                    token = f"{r[0].strip()}-{r[3].strip().lstrip(chr(39))}-{r[5].strip()}".lower()
                    seen_legacy_tokens.add(token)

        ingest_dedup_rows(all_rows[AD_DATA_START_ROW-1:])

        # Also check Archives tab — ads moved there should not come back
        try:
            archives = spreadsheet.worksheet("Archives")
            archive_rows = archives.get_all_values()
            before_ids = len(seen_message_ids)
            before_legacy = len(seen_legacy_tokens)
            ingest_dedup_rows(archive_rows[1:])
            added = (len(seen_message_ids) - before_ids) + (len(seen_legacy_tokens) - before_legacy)
            print(f"📦 Loaded {added} archived ads (will skip these)")
        except gspread.exceptions.WorksheetNotFound:
            print("ℹ️ No Archives tab found — skipping archive check")
        except Exception as e:
            print(f"⚠️ Could not read Archives tab: {e}")

        data_buffer, format_requests = [], []
        two_weeks_ago = datetime.now() - timedelta(days=14)

        # --- Humanized behavior ---
        canais_para_proximo_cafe = random.randint(3, 7)
        canais_lidos_desde_o_ultimo_cafe = 0

        for channel in TARGET_CHANNELS:
            canais_lidos_desde_o_ultimo_cafe += 1

            wait_time = random.uniform(3.5, 7.2)
            print(f"⏳ Lendo canal {channel.get('name', 'Desconhecido')}... aguardando {wait_time:.2f}s para disfarçar.")
            time.sleep(wait_time)

            if canais_lidos_desde_o_ultimo_cafe >= canais_para_proximo_cafe:
                coffee_break = random.uniform(15.0, 25.0)
                print(f"☕ Pausa para o café... o bot tá 'descansando' por {coffee_break:.1f}s.")
                time.sleep(coffee_break)
                canais_lidos_desde_o_ultimo_cafe = 0
                canais_para_proximo_cafe = random.randint(3, 7)

            url = f"https://discord.com/api/v9/channels/{channel['id']}/messages?limit=100"
            resp = requests.get(url, headers=HEADERS)
            try:
                messages = resp.json()
            except Exception:
                messages = None

            if not isinstance(messages, list):
                ch_name = channel.get('name', channel['id'])
                print(f"⚠️ AVISO: canal '{ch_name}' falhou. HTTP {resp.status_code} — resposta: {str(messages)[:200]}")
                continue

            for msg in messages:
                content = msg.get('content', '')
                if not content:
                    continue

                timestamp_str = msg.get('timestamp', '')
                msg_date = datetime.fromisoformat(timestamp_str.replace('Z', '+00:00')).replace(tzinfo=None)
                if msg_date < two_weeks_ago:
                    continue

                author_name = msg.get('author', {}).get('username', 'N/A')
                author_id = msg.get('author', {}).get('id', 'N/A')
                msg_id = str(msg.get('id', '')).strip()
                image = f'=IMAGE("{msg["attachments"][0]["url"]}")' if msg.get('attachments') else "NO IMAGE"
                clean_content = content.lower()

                is_buy_ad = contains_any_word(clean_content, BUY_ONLY_KEYWORDS + TRADE_KEYWORDS)
                is_sell_ad = contains_any_word(clean_content, SELL_KEYWORDS)
                if is_buy_ad and not is_sell_ad:
                    continue

                found_products = [p for p in WHITELIST if p.lower() in clean_content]
                product_summary = ", ".join(found_products) if found_products else ""

                # Primary dedup: Discord message ID (unique, stable).
                # Legacy dedup: old token, for rows written before col E existed.
                if msg_id and msg_id in seen_message_ids:
                    continue
                legacy_token = f"{timestamp_str}-{author_id}-{content.strip()}".lower()
                if legacy_token in seen_legacy_tokens:
                    continue

                nivel_label, cor_linha = classificar_vendedor(author_id, reputacao)
                data_buffer.append([
                    timestamp_str, channel['name'], author_name, f"'{author_id}",
                    f"'{msg_id}", product_summary, content.strip(), image, nivel_label
                ])
                format_requests.append(cor_linha)
                if msg_id:
                    seen_message_ids.add(msg_id)
                seen_legacy_tokens.add(legacy_token)

        if data_buffer:
            # >>> CHANGED: Find first empty row starting from row 13 (not 9)
            col_a = worksheet.col_values(1)
            start_row = AD_DATA_START_ROW
            for i in range(AD_DATA_START_ROW - 1, len(col_a)):
                if not col_a[i].strip():
                    start_row = i + 1
                    break
            else:
                start_row = len(col_a) + 1

            if start_row < AD_DATA_START_ROW:
                start_row = AD_DATA_START_ROW

            # 1. Update the Data
            print(f"✍️ Writing {len(data_buffer)} ads to Row {start_row}...")
            range_name = f'A{start_row}:I{start_row + len(data_buffer) - 1}'
            worksheet.update(values=data_buffer, range_name=range_name, value_input_option='USER_ENTERED')

            # 2. Update Formatting (Batch) — rep label now in col I (index 8)
            requests_list = []
            for i, cor in enumerate(format_requests):
                row_idx = start_row + i - 1
                requests_list.append({
                    "repeatCell": {
                        "range": {"sheetId": worksheet.id, "startRowIndex": row_idx, "endRowIndex": row_idx + 1, "startColumnIndex": 8, "endColumnIndex": 9},
                        "cell": {"userEnteredFormat": {"backgroundColor": cor, "textFormat": {"bold": True}}},
                        "fields": "userEnteredFormat(backgroundColor,textFormat)"
                    }
                })
            spreadsheet.batch_update({"requests": requests_list})

            # 3. CHRONOLOGICAL SORTING (Row 13 to Bottom — never touch rows above)
            print("📅 Sorting table: Oldest ads on top...")
            total_rows = start_row + len(data_buffer)
            worksheet.sort((1, 'asc'), range=f'A{AD_DATA_START_ROW}:I{total_rows + 100}')

            print(f"✅ Mission Accomplished! Data is now organized by date.")
        else:
            print("🤷‍♂️ No new ads found to sort.")

    except Exception as e:
        print(f"❌ Error: {e}")
        raise

if __name__ == "__main__":
    with notify_on_crash(bot_name="Main Scraper"):
        run_humanized_scraper()
