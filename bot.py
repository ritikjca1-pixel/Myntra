import os
import json
import time
import threading
import logging
import sys
from datetime import datetime

import requests as std_requests

# ── Logging ──────────────────────────────────────────────────────────────────
logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    stream=sys.stdout,
)
log = logging.getLogger(__name__)

# ── Inject config before importing scraper ───────────────────────────────────
import types
config = types.ModuleType("config")
config.CSV_OUTPUT_PATH      = os.environ.get("CSV_OUTPUT_PATH", "results.csv")
config.PRICE_HISTORY_PATH   = os.environ.get("PRICE_HISTORY_PATH", "price_history.json")
config.CHECK_INTERVAL_HOURS = 1
config.TELEGRAM_ENABLED     = False  # bot handles alerts itself
config.WHATSAPP_ENABLED     = False
config.TELEGRAM_BOT_TOKEN   = ""
config.TELEGRAM_CHAT_ID     = ""
config.TWILIO_ACCOUNT_SID   = ""
config.TWILIO_AUTH_TOKEN    = ""
config.TWILIO_WHATSAPP_FROM = ""
config.TWILIO_WHATSAPP_TO   = ""
sys.modules["config"] = config

import scraper

# ── Env config ───────────────────────────────────────────────────────────────
BOT_TOKEN       = os.environ["TELEGRAM_BOT_TOKEN"]
CHAT_ID         = str(os.environ["TELEGRAM_CHAT_ID"])
ALERT_TOKEN     = os.environ["ALERT_BOT_TOKEN"]
ALERT_CHAT_ID   = str(os.environ["ALERT_CHAT_ID"])
GH_TOKEN        = os.environ["GITHUB_GIST_TOKEN"]
GIST_ID         = os.environ.get("GITHUB_GIST_ID", "")
GIST_ID_DB      = os.environ.get("GITHUB_GIST_ID_DB", "")
GIST_FILENAME   = "myntra_links.json"
GIST_DB_FILE    = "myntra_db.json"
SCRAPE_INTERVAL = int(os.environ.get("SCRAPE_INTERVAL_SEC", "40"))

TG_API    = f"https://api.telegram.org/bot{BOT_TOKEN}"
ALERT_API = f"https://api.telegram.org/bot{ALERT_TOKEN}"

# ── In-memory state ───────────────────────────────────────────────────────────
state = {
    "links":          [],    # [{"title": str, "url": str, "seen": bool}]
    "running":        True,
    "last_checked":   "Never",
    "current_action": "Starting up…",
    "gist_id":        GIST_ID,
    "gist_id_db":     GIST_ID_DB,
    "blocked_urls":   [],
}

# product_db: { url -> { product_id -> {brand, product_name, price, mrp, discount, product_link} } }
product_db = {}

# ── Conversation state ────────────────────────────────────────────────────────
conversation = {
    "step":      None,
    "title":     "",
    "url_parts": [],
}

# ── GitHub Gist helpers ───────────────────────────────────────────────────────

def _gist_headers():
    return {
        "Authorization": f"token {GH_TOKEN}",
        "Accept": "application/vnd.github+json",
    }


def _load_gist(gist_id, filename, default):
    """Load JSON from a Gist file. Returns parsed object or default."""
    r = std_requests.get(
        f"https://api.github.com/gists/{gist_id}",
        headers=_gist_headers(), timeout=15
    )
    if r.status_code == 200:
        content = r.json()["files"].get(filename, {}).get("content", "")
        if content:
            try:
                return json.loads(content)
            except json.JSONDecodeError:
                pass
    return default


def _save_gist(gist_id, filename, data):
    """Save JSON to a Gist file. Returns True on success."""
    payload = json.dumps(data, ensure_ascii=False, indent=2)
    r = std_requests.patch(
        f"https://api.github.com/gists/{gist_id}",
        headers=_gist_headers(),
        json={"files": {filename: {"content": payload}}},
        timeout=15,
    )
    if r.status_code == 200:
        return True
    if r.status_code == 403:
        log.error(
            "Gist %s save FORBIDDEN (HTTP 403). "
            "Your GITHUB_GIST_TOKEN does not have write access to this Gist. "
            "Make sure the token has the 'gist' scope and owns this Gist, "
            "or set GITHUB_GIST_ID to a Gist owned by the token account.",
            gist_id,
        )
    else:
        log.error("Failed to save Gist %s: HTTP %s %s", gist_id, r.status_code, r.text[:200])
    return False


def _create_gist(description, filename, content_default):
    """Create a new private Gist. Returns new gist ID."""
    r = std_requests.post(
        "https://api.github.com/gists",
        headers=_gist_headers(),
        json={
            "description": description,
            "public": False,
            "files": {filename: {"content": content_default}},
        },
        timeout=15,
    )
    r.raise_for_status()
    return r.json()["id"]



def _verify_token():
    """Log GitHub token owner and verify gist write access on startup."""
    r = std_requests.get(
        "https://api.github.com/user",
        headers=_gist_headers(), timeout=10
    )
    if r.status_code == 200:
        login = r.json().get('login', '?')
        log.info("GitHub token owner: @%s", login)
    else:
        log.error("GitHub token invalid! /user returned HTTP %s", r.status_code)
        return
    # Check each configured Gist ID to confirm ownership
    for env_name, gist_id in [("GITHUB_GIST_ID", GIST_ID), ("GITHUB_GIST_ID_DB", GIST_ID_DB)]:
        if not gist_id:
            continue
        rg = std_requests.get(
            f"https://api.github.com/gists/{gist_id}",
            headers=_gist_headers(), timeout=10
        )
        if rg.status_code == 200:
            owner = rg.json().get('owner', {}).get('login', '?')
            if owner != login:
                log.error(
                    "%s=%s is owned by @%s but token belongs to @%s — "
                    "you can only write to Gists owned by your own account!",
                    env_name, gist_id, owner, login
                )
            else:
                log.info("%s=%s OK (owned by @%s)", env_name, gist_id, login)
        elif rg.status_code == 404:
            log.warning("%s=%s not found — bot will create a new one.", env_name, gist_id)
        else:
            log.error("%s=%s returned HTTP %s", env_name, gist_id, rg.status_code)


def load_links_gist():
    gist_id = state["gist_id"]
    if gist_id:
        data = _load_gist(gist_id, GIST_FILENAME, None)
        if data is not None:
            state["links"] = data
            log.info("Loaded %d links from Gist %s", len(state["links"]), gist_id)
            return
        log.warning("Could not read links Gist %s, creating new one.", gist_id)
    new_id = _create_gist("Myntra Price Monitor — links", GIST_FILENAME, "[]")
    state["gist_id"] = new_id
    state["links"]   = []
    log.info("Created links Gist: %s", new_id)
    send_control(
        f"✅ Created new links Gist. Add to Railway env vars:\n`GITHUB_GIST_ID={new_id}`"
    )


def save_links_gist():
    if not state["gist_id"]:
        return
    _save_gist(state["gist_id"], GIST_FILENAME, state["links"])


def load_db_gist():
    global product_db
    gist_id = state["gist_id_db"]
    if gist_id:
        data = _load_gist(gist_id, GIST_DB_FILE, None)
        if data is not None:
            product_db = data
            total = sum(len(v) for v in product_db.values())
            log.info("Loaded product DB: %d URLs, %d products", len(product_db), total)
            return
        log.warning("Could not read DB Gist %s, creating new one.", gist_id)
    new_id = _create_gist("Myntra Price Monitor — product DB", GIST_DB_FILE, "{}")
    state["gist_id_db"] = new_id
    product_db = {}
    log.info("Created DB Gist: %s", new_id)
    send_control(
        f"✅ Created new product DB Gist. Add to Railway env vars:\n`GITHUB_GIST_ID_DB={new_id}`"
    )


def save_db_gist():
    if not state["gist_id_db"]:
        return
    _save_gist(state["gist_id_db"], GIST_DB_FILE, product_db)


# ── Telegram helpers ──────────────────────────────────────────────────────────

def _send(api_url, chat_id, text, parse_mode=None):
    chunks = [text[i:i+4000] for i in range(0, len(text), 4000)]
    for chunk in chunks:
        try:
            payload = {"chat_id": chat_id, "text": chunk}
            if parse_mode:
                payload["parse_mode"] = parse_mode
            std_requests.post(f"{api_url}/sendMessage", json=payload, timeout=10)
        except Exception as e:
            log.error("Telegram send error: %s", e)


def send_control(text, parse_mode=None):
    """Send to the control bot (you)."""
    _send(TG_API, CHAT_ID, text, parse_mode)


def send_document(api_url, chat_id, filepath, caption=""):
    try:
        with open(filepath, "rb") as f:
            files = {"document": f}
            data  = {"chat_id": chat_id}
            if caption:
                data["caption"] = caption
            std_requests.post(f"{api_url}/sendDocument", data=data, files=files, timeout=60)
    except Exception as e:
        log.error("Telegram sendDocument error: %s", e)


def send_alert(text, parse_mode=None):
    """Send to the alert bot (price drops / new products)."""
    _send(ALERT_API, ALERT_CHAT_ID, text, parse_mode)


def get_updates(offset: int):
    try:
        r = std_requests.get(
            f"{TG_API}/getUpdates",
            params={"offset": offset, "timeout": 30},
            timeout=40,
        )
        if r.status_code == 200:
            return r.json().get("result", [])
    except Exception as e:
        log.warning("getUpdates error: %s", e)
    return []


def extract_full_url(msg: dict) -> str:
    raw_text = msg.get("text", "")
    entities = msg.get("entities", [])
    for ent in entities:
        etype = ent.get("type")
        if etype == "text_link":
            return ent.get("url", "")
        if etype == "url":
            try:
                utf16 = raw_text.encode("utf-16-le")
                start = ent["offset"] * 2
                end   = start + ent["length"] * 2
                return utf16[start:end].decode("utf-16-le")
            except Exception as e:
                log.warning("URL entity decode failed: %s", e)
    return raw_text.strip()


# ── Product DB helpers ────────────────────────────────────────────────────────

def _product_key(p):
    """
    Extract a stable unique numeric styleId for a product.
    Priority:
      1. product_id / productId field (if numeric)
      2. Numeric segment extracted from product_id (if it's a URL path)
      3. Numeric segment extracted from product_link (always a full URL
         like https://www.myntra.com/shirts/brand/name/28571486/buy)
    """
    def _extract_numeric(s):
        """Pull the first all-digit segment from a URL/path string."""
        if not s or str(s) == 'None':
            return ''
        for part in reversed(str(s).rstrip('/').split('/')):
            if part.isdigit():
                return part
        return ''

    # 1. Direct numeric product_id
    pid = str(p.get('product_id') or p.get('productId') or '').strip()
    if pid and pid != 'None':
        if pid.isdigit():
            return pid
        # It's a path — extract numeric tail
        key = _extract_numeric(pid)
        if key:
            return key

    # 2. Fall back to product_link which is ALWAYS a full Myntra URL
    # e.g. https://www.myntra.com/shirts/peter-england/name/28571486/buy
    link = str(p.get('product_link') or '').strip()
    if link:
        key = _extract_numeric(link)
        if key:
            return key

    return ''

def _product_record(p, title=""):
    return {
        "title":        title,
        "brand":        p.get("brand", ""),
        "product_name": p.get("product_name", ""),
        "price":        p.get("price"),
        "mrp":          p.get("mrp"),
        "discount":     p.get("discount", ""),
        "product_link": p.get("product_link", ""),
    }


def _global_unique_count():
    """Count distinct products across ALL links (dedupes products that
    appear under multiple overlapping filters/links)."""
    seen_keys = set()
    for db_for_url in product_db.values():
        seen_keys.update(db_for_url.keys())
    return len(seen_keys)


def _export_db_csv(filepath):
    """Dump the whole product_db to a CSV file — one row per (url, product)."""
    import csv
    fieldnames = [
        "link_title", "url", "product_key", "brand", "product_name",
        "price", "mrp", "discount", "product_link",
    ]
    with open(filepath, "w", newline="", encoding="utf-8") as f:
        writer = csv.DictWriter(f, fieldnames=fieldnames)
        writer.writeheader()
        for url, db_for_url in product_db.items():
            for key, rec in db_for_url.items():
                writer.writerow({
                    "link_title":   rec.get("title", ""),
                    "url":          url,
                    "product_key":  key,
                    "brand":        rec.get("brand", ""),
                    "product_name": rec.get("product_name", ""),
                    "price":        rec.get("price", ""),
                    "mrp":          rec.get("mrp", ""),
                    "discount":     rec.get("discount", ""),
                    "product_link": rec.get("product_link", ""),
                })
    return filepath


def process_scrape_results(url, title, rows, is_first_run):
    """
    Merge scraped rows into product_db for this URL.

    Rules:
    - DB is ADDITIVE: existing products are never deleted just because they
      weren't seen in the current scrape (handles partial/blocked scrapes).
    - First run: populate DB silently, return counts only (no alerts).
    - Subsequent runs: alert on new products and price drops.

    Returns (new_count, drop_count).
    """
    global product_db

    # Always start from whatever we already have stored for this URL
    db_for_url = product_db.get(url, {})
    new_count  = 0
    drop_count = 0
    skipped    = 0

    # DIAGNOSTIC: check key distribution across ALL rows
    if rows:
        sample = [str(p.get('product_id', 'MISSING'))[:60] for p in rows[:3]]
        sample_keys = [_product_key(p) for p in rows[:3]]
        sample_links = [str(p.get('product_link', 'MISSING'))[:60] for p in rows[:3]]
        all_keys = [_product_key(p) for p in rows]
        empty_keys = sum(1 for k in all_keys if not k)
        unique_keys = len(set(k for k in all_keys if k))
        log.info("[KEY DIAG] url=%s | total=%d | unique_keys=%d | empty_keys=%d | "
                 "sample_ids=%s | sample_links=%s | sample_keys=%s",
                 url[:40], len(rows), unique_keys, empty_keys,
                 sample, sample_links, sample_keys)

    for p in rows:
        key = _product_key(p)
        if not key:
            skipped += 1
            continue

        if key not in db_for_url:
            # Genuinely new product - add to DB
            new_count += 1
            db_for_url[key] = _product_record(p, title)
            if not is_first_run:
                _send_new_product_alert(p, title)
        else:
            # Known product - check for price drop then update snapshot
            old_price = db_for_url[key].get("price")
            new_price = p.get("price")
            try:
                if float(new_price) < float(old_price):
                    drop_count += 1
                    _send_price_drop_alert(p, title, old_price, new_price)
            except (TypeError, ValueError):
                pass
            # Always refresh the stored snapshot with latest data
            db_for_url[key] = _product_record(p, title)

    # Merge back - never wipe products that weren't in this scrape cycle
    product_db[url] = db_for_url

    log.info(
        "[%s] scraped=%d | db_total=%d | new=%d | drops=%d | skipped_no_id=%d | first_run=%s",
        title or url[:40], len(rows), len(db_for_url),
        new_count, drop_count, skipped, is_first_run,
    )
    return new_count, drop_count


def _fmt_price(val):
    try:
        return f"₹{int(float(val))}"
    except (TypeError, ValueError):
        return str(val) if val else "N/A"


def _send_new_product_alert(p, title):
    brand = p.get("brand", "")
    name  = p.get("product_name", "")
    price = _fmt_price(p.get("price"))
    mrp   = _fmt_price(p.get("mrp"))
    link  = p.get("product_link", "")
    tag   = f"[{title}]\n" if title else ""
    text  = f"🆕 NEW PRODUCT\n{tag}{brand}\n{name}\nPrice: {price}  MRP: {mrp}\n{link}"
    send_alert(text)
    time.sleep(0.1)  # avoid Telegram flood limits


def _send_price_drop_alert(p, title, old_price, new_price):
    brand = p.get("brand", "")
    name  = p.get("product_name", "")
    link  = p.get("product_link", "")
    mrp   = _fmt_price(p.get("mrp"))
    tag   = f"[{title}]\n" if title else ""
    text  = (
        f"📉 PRICE DROP\n{tag}{brand}\n{name}\n"
        f"{_fmt_price(old_price)} → {_fmt_price(new_price)}\n"
        f"MRP: {mrp}\n{link}"
    )
    send_alert(text)
    time.sleep(0.1)


# ── Command handlers ──────────────────────────────────────────────────────────

HELP_TEXT = """Myntra Price Monitor Bot 🛍

Link management:
/add - Add a new Myntra URL (bot guides you)
/list - Show all monitored URLs
/remove - Remove a URL
/cancel - Cancel any ongoing action

While adding a URL:
/skip - Skip the title
/done - Save URL immediately

Scraper control:
/start - Resume scraping
/stop - Pause scraping
/status - Show bot status
/runnow - Trigger immediate scrape
/export - Download full product database as CSV
/resetdb - Wipe DB and rebuild baseline fresh

/help - Show this message"""


def cmd_resetdb():
    global product_db
    product_db = {}
    for entry in state["links"]:
        entry["seen"] = False
    save_db_gist()
    save_links_gist()
    send_control(
        "Product DB wiped. All links reset to first-run mode.\n"
        "Next scrape cycle will silently rebuild the full baseline."
    )


def cmd_help():
    send_control(HELP_TEXT)


def cmd_list():
    if not state["links"]:
        send_control("No links added yet. Send /add to add one.")
        return
    lines = [f"Monitored URLs: ({len(state['links'])} total)\n"]
    blocked_set = set(state.get("blocked_urls", []))
    for i, entry in enumerate(state["links"], 1):
        title   = entry.get("title") or "(no title)"
        seen    = "✅" if entry.get("seen") else "🆕"
        count   = len(product_db.get(entry["url"], {}))
        flag    = " ⚠️ blocked/truncated last run" if entry["url"] in blocked_set else ""
        lines.append(f"{i}. {seen} {title} ({count} products){flag}")
    send_control("\n".join(lines))


def cmd_add_start():
    conversation["step"]      = "waiting_title"
    conversation["title"]     = ""
    conversation["url_parts"] = []
    send_control(
        "➕ Add a new Myntra URL\n\n"
        "Step 1/2 — What should I call this link?\n"
        "(e.g. Men's Shirts, Women's Kurtas)\n\n"
        "Or send /skip to add without a title."
    )


def cmd_add_got_title(text):
    conversation["title"] = "" if text.startswith("/skip") else text.strip()
    conversation["step"]      = "waiting_url"
    conversation["url_parts"] = []
    send_control(
        "Step 2/2 — Paste the Myntra URL.\n\n"
        "For long URLs, add a dot before it:\n"
        ". https://www.myntra.com/...\n\n"
        "The dot will be stripped automatically.\n"
        "Or send /done after pasting if it arrives in parts."
    )


def cmd_add_got_url(msg):
    raw = msg.get("text", "").strip()
    # Dot prefix → guaranteed plain text
    if raw.startswith(". ") or raw.startswith(".\u00a0"):
        url = raw[2:].strip()
    elif raw.startswith(".") and len(raw) > 1 and raw[1] != ".":
        url = raw[1:].strip()
    else:
        url = extract_full_url(msg)

    conversation["url_parts"].append(url)

    def _delayed():
        time.sleep(3)
        if conversation["step"] == "waiting_url":
            _do_finalize()

    threading.Thread(target=_delayed, daemon=True).start()


def _do_finalize():
    if conversation["step"] != "waiting_url":
        return
    url = "".join(conversation["url_parts"]).strip()
    conversation["step"]      = None
    conversation["url_parts"] = []
    title = conversation["title"]
    conversation["title"] = ""

    if "myntra.com" not in url:
        send_control(
            "❌ That doesn't look like a Myntra URL.\n"
            "Send /add to try again.\n\n"
            "Tip: add a dot before the URL for long links:\n"
            ". https://www.myntra.com/..."
        )
        return

    state["links"].append({"title": title, "url": url, "seen": False})
    save_links_gist()
    label = title if title else "(no title)"
    send_control(
        f"✅ Added: {label}\n"
        f"You now have {len(state['links'])} link(s).\n"
        f"This URL will be scraped on the next cycle. "
        f"First run will populate the database silently."
    )


def cmd_add_finalize():
    _do_finalize()


def cmd_remove_start():
    if not state["links"]:
        send_control("No links to remove.")
        return
    lines = ["Which link to remove? Reply with the number:\n"]
    for i, entry in enumerate(state["links"], 1):
        lines.append(f"{i}. {entry.get('title') or '(no title)'}")
    send_control("\n".join(lines))
    conversation["step"] = "waiting_remove"


def cmd_remove_got_number(text):
    if not text.strip().isdigit():
        send_control("Please reply with just the number.")
        return
    idx = int(text.strip()) - 1
    if idx < 0 or idx >= len(state["links"]):
        send_control(f"Invalid number. You have {len(state['links'])} link(s).")
        return
    removed = state["links"].pop(idx)
    # Also remove from product DB
    removed_url = removed.get("url", "")
    if removed_url in product_db:
        del product_db[removed_url]
        save_db_gist()
    save_links_gist()
    conversation["step"] = None
    send_control(
        f"🗑 Removed: {removed.get('title') or removed_url}\n"
        f"You now have {len(state['links'])} link(s)."
    )


def cmd_cancel():
    conversation["step"]      = None
    conversation["title"]     = ""
    conversation["url_parts"] = []
    send_control("Cancelled. Send /help to see commands.")


def cmd_stop():
    state["running"] = False
    send_control("🛑 Scraper paused. Send /start to resume.")


def cmd_start():
    state["running"] = True
    send_control("▶️ Scraper resumed!")


def cmd_status():
    status    = "🟢 Running" if state["running"] else "🔴 Stopped"
    total_p   = sum(len(v) for v in product_db.values())
    unique_p  = _global_unique_count()
    blocked_n = len(state.get("blocked_urls", []))
    blocked_line = f"\n⚠️ {blocked_n} link(s) stopped early last run (likely rate-limited) — see /list" if blocked_n else ""
    send_control(
        f"Status: {status}\n"
        f"Links monitored: {len(state['links'])}\n"
        f"Products in DB (sum per link): {total_p}\n"
        f"Unique products overall: {unique_p}\n"
        f"Last checked: {state['last_checked']}\n"
        f"Current action: {state['current_action']}\n"
        f"Scrape interval: {SCRAPE_INTERVAL}s"
        f"{blocked_line}"
    )


def cmd_export():
    total_p = sum(len(v) for v in product_db.values())
    if total_p == 0:
        send_control("Database is empty — nothing to export yet.")
        return
    send_control(f"📦 Exporting {total_p} rows ({_global_unique_count()} unique products)…")
    filepath = "/tmp/myntra_products.csv"
    try:
        _export_db_csv(filepath)
        send_document(TG_API, CHAT_ID, filepath, caption="Full product database export")
    except Exception as e:
        log.error("Export failed: %s", e)
        send_control(f"❌ Export failed: {e}")


_run_now_event = threading.Event()

def cmd_runnow():
    send_control("⚡ Triggering an immediate scrape cycle…")
    _run_now_event.set()


# ── Telegram polling thread ───────────────────────────────────────────────────

def polling_loop():
    offset = 0
    log.info("Telegram polling started.")
    while True:
        updates = get_updates(offset)
        for upd in updates:
            offset = upd["update_id"] + 1
            msg    = upd.get("message", {})
            if str(msg.get("chat", {}).get("id")) != CHAT_ID:
                continue
            text = (msg.get("text") or "").strip()
            if not text:
                continue

            log.info("CMD: %s", text[:80])

            if text.startswith("/cancel"):
                cmd_cancel(); continue

            if text.startswith("/done"):
                if conversation["step"] == "waiting_url":
                    cmd_add_finalize()
                else:
                    send_control("Nothing to finalize. Send /add to start.")
                continue

            step = conversation["step"]

            if step == "waiting_title":
                cmd_add_got_title(text); continue

            if step == "waiting_url":
                if text.startswith("/"):
                    cmd_cancel()
                else:
                    cmd_add_got_url(msg); continue

            if step == "waiting_remove":
                if not text.startswith("/"):
                    cmd_remove_got_number(text); continue
                else:
                    cmd_cancel()

            if text.startswith("/resetdb"):    cmd_resetdb()
            elif text.startswith("/help"):       cmd_help()
            elif text.startswith("/list"):     cmd_list()
            elif text.startswith("/add"):      cmd_add_start()
            elif text.startswith("/remove"):   cmd_remove_start()
            elif text.startswith("/stop"):     cmd_stop()
            elif text.startswith("/start"):    cmd_start()
            elif text.startswith("/status"):   cmd_status()
            elif text.startswith("/runnow"):   cmd_runnow()
            elif text.startswith("/export"):   cmd_export()
            else: send_control("Unknown command. Try /help")


# ── Scraper worker thread ─────────────────────────────────────────────────────

def scraper_loop():
    log.info("Scraper worker started. Interval: %ds", SCRAPE_INTERVAL)
    while True:
        triggered = _run_now_event.wait(timeout=SCRAPE_INTERVAL)
        if triggered:
            _run_now_event.clear()

        if not state["running"]:
            state["current_action"] = "Paused by user."
            time.sleep(5)
            continue

        links = state["links"]
        if not links:
            state["current_action"] = "No URLs - add some with /add"
            continue

        try:
            state["current_action"] = "Scraping..."

            def live(msg):
                state["current_action"] = msg

            # One shared curl_cffi session for the whole cycle (single warm-up,
            # shared cookies). We scrape each URL individually so rows are NEVER
            # re-grouped by URL string -- that lookup was silently dropping all
            # rows whenever the stored URL differed even slightly from what the
            # scraper tagged on _source_url.
            scraper._WARMED_UP = False
            from curl_cffi import requests as cffi_requests
            session = cffi_requests.Session(impersonate="chrome110")

            total_new    = 0
            total_drops  = 0
            blocked_urls = []
            first_run_msgs = []

            for idx, entry in enumerate(links, 1):
                url      = entry["url"].strip()
                title    = entry.get("title", "")
                is_first = not entry.get("seen", False)

                state["current_action"] = (
                    f"Link {idx}/{len(links)}: {title or url[:45]}..."
                )
                log.info("Scraping link %d/%d: %s", idx, len(links), url[:80])

                try:
                    rows, blocked = scraper.scrape_url(
                        session, url, title, progress_callback=live
                    )
                except Exception as e:
                    log.error("scrape_url failed for %s: %s", url, e, exc_info=True)
                    send_control(f"Error scraping {title or url[:50]}:\n{e}")
                    continue

                if blocked:
                    blocked_urls.append(url)
                    log.warning("Link stopped early (blocked/rate-limited): %s", url)

                log.info(
                    "Link %d scraped %d rows (blocked=%s)", idx, len(rows), blocked
                )

                new_c, drop_c = process_scrape_results(url, title, rows, is_first)
                total_new   += new_c
                total_drops += drop_c

                if is_first:
                    entry["seen"] = True
                    label = title if title else url[:50]
                    first_run_msgs.append(
                        f"First scrape done: {label}\n"
                        f"   {new_c} products added to database."
                    )

                # Save after every URL so a crash mid-cycle loses nothing
                save_db_gist()

            state["blocked_urls"] = blocked_urls
            save_links_gist()

            state["last_checked"] = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
            total_in_db = sum(len(v) for v in product_db.values())
            state["current_action"] = (
                f"Done. DB={total_in_db} products. "
                f"New={total_new} Drops={total_drops}. "
                f"Next run in {SCRAPE_INTERVAL}s."
            )

            for msg in first_run_msgs:
                send_control(msg)

            log.info(
                "Cycle complete. db=%d new=%d drops=%d blocked=%d",
                total_in_db, total_new, total_drops, len(blocked_urls),
            )

        except Exception as e:
            state["current_action"] = f"Error: {e}"
            log.error("Scraper error: %s", e, exc_info=True)
            send_control(f"Scraper error:\n{e}")


# ── Entry point ───────────────────────────────────────────────────────────────

if __name__ == "__main__":
    log.info("Bot starting…")
    _verify_token()
    load_links_gist()
    load_db_gist()

    total_products = sum(len(v) for v in product_db.values())
    send_control(
        f"🤖 Myntra Price Monitor started!\n"
        f"Links: {len(state['links'])}\n"
        f"Products in DB: {total_products}\n"
        f"Interval: {SCRAPE_INTERVAL}s\n"
        f"Send /help to see commands."
    )

    t_poll   = threading.Thread(target=polling_loop, daemon=True, name="tg-poll")
    t_scrape = threading.Thread(target=scraper_loop, daemon=True, name="scraper")
    t_poll.start()
    t_scrape.start()
    t_poll.join()
