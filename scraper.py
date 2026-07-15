#!/usr/bin/env python3
"""
Myntra Price Monitor (API method, no Selenium/browser)
==========================================================
PATCHED:
 - Robust price/MRP extraction (handles flat numbers AND nested dicts)
 - Diagnostics: prints WHY products are dropped each run
 - Persistence moved to Postgres (see app.py) instead of fragile JSON file
"""

import argparse
import csv
import json
import os
import random
import sys
import time
import traceback
from datetime import datetime
from urllib.parse import urlparse, parse_qs, unquote

from curl_cffi import requests
from curl_cffi.requests.errors import RequestsError

import config

# --------------------------------------------------------------------------
# SCRAPER CONFIG
# --------------------------------------------------------------------------

API_BASE = "https://www.myntra.com/gateway/v2/search"

HEADERS = {
    "Accept": "application/json, text/plain, */*",
    "Referer": "https://www.myntra.com/",
    "x-requested-with": "browser"
}

PRODUCTS_PER_PAGE = 50
REQUEST_TIMEOUT = 30
MAX_RETRIES = 3
DELAY_RANGE = (1.5, 3.5)
MAX_PAGES_SAFETY = 200

# Set this to True (or env DEBUG_RAW=1) to dump one raw product per URL
DEBUG_RAW = os.getenv("DEBUG_RAW", "0") == "1"


# --------------------------------------------------------------------------
# URL -> API PARAMETER TRANSLATION
# --------------------------------------------------------------------------

def parse_myntra_url(url: str):
    parsed = urlparse(url)
    if "myntra.com" not in parsed.netloc:
        raise ValueError(f"Not a myntra.com URL: {url}")

    category_path = parsed.path.strip("/")
    if not category_path:
        raise ValueError(f"Could not find a category path in URL: {url}")

    qs = parse_qs(parsed.query, keep_blank_values=True)
    params = {k: unquote(v[-1]) for k, v in qs.items()}

    return category_path, params


def build_api_url(category_path: str):
    return f"{API_BASE}/{category_path}"


# --------------------------------------------------------------------------
# AUTO-SPLITTING FOR FILTERS THAT EXCEED MYNTRA'S PAGINATION CEILING
# --------------------------------------------------------------------------
# Myntra's search API blocks deep pagination (HTTP 400) once offset crosses
# a ceiling (commonly ~500) for a given filtered query, REGARDLESS of how
# many products actually match. If totalCount reports more than we can
# reach, we split the "Price" range in the rf filter in half and recurse
# on each half until every sub-range is small enough to fully paginate.

PAGINATION_CEILING = 480  # stay safely under Myntra's ~500 offset block


def _split_rf_segments(rf_value):
    return rf_value.split("::") if rf_value else []


def _get_price_range(rf_value):
    for seg in _split_rf_segments(rf_value):
        if seg.startswith("Price:"):
            body = seg.split(":", 1)[1]
            nums = body.replace(" TO ", "_").split("_")
            try:
                return float(nums[0]), float(nums[1])
            except (ValueError, IndexError):
                return None
    return None


def _set_price_range(rf_value, low, high):
    segs = _split_rf_segments(rf_value)
    new_seg = f"Price:{low}_{high}_{low} TO {high}"
    out, found = [], False
    for seg in segs:
        if seg.startswith("Price:"):
            out.append(new_seg)
            found = True
        else:
            out.append(seg)
    if not found:
        out.append(new_seg)
    return "::".join(out)


# --------------------------------------------------------------------------
# FETCHING & ROUTING
# --------------------------------------------------------------------------

_WARMED_UP = False

def warm_up_session(session, progress_callback=None):
    global _WARMED_UP
    if _WARMED_UP:
        return

    try:
        if progress_callback:
            progress_callback("Routing Step 1/2: Simulating visit to myntra.com homepage...")
        session.get("https://www.myntra.com/", headers=HEADERS, timeout=REQUEST_TIMEOUT)
        time.sleep(random.uniform(2.0, 4.0))

        if progress_callback:
            progress_callback("Routing Step 2/2: Simulating visit to myntra.com/clothing...")
        session.get("https://www.myntra.com/clothing", headers=HEADERS, timeout=REQUEST_TIMEOUT)
        time.sleep(random.uniform(2.0, 4.0))

        _WARMED_UP = True
        if progress_callback:
            progress_callback("Routing complete. Session cookies established. Proceeding to API...")

    except RequestsError as e:
        msg = f"[warning] Routing sequence failed: {e}"
        print(msg, file=sys.stderr)
        if progress_callback:
            progress_callback(msg)


def fetch_page(session, category_path, base_params, page_number, progress_callback=None):
    warm_up_session(session, progress_callback)

    api_url = build_api_url(category_path)

    params = dict(base_params)
    rows_per_page = int(params.get("rows", PRODUCTS_PER_PAGE))
    params.setdefault("rows", rows_per_page)
    params["p"] = page_number
    # Myntra's search API ignores "p" alone for offsetting results — it needs
    # an explicit offset "o" too, otherwise every page request returns the
    # same first `rows_per_page` products (offset 0), which is why all pages
    # were coming back identical.
    params["o"] = (page_number - 1) * rows_per_page

    last_err = None
    for attempt in range(1, MAX_RETRIES + 1):
        try:
            resp = session.get(api_url, params=params, headers=HEADERS, timeout=REQUEST_TIMEOUT)
            if resp.status_code == 200:
                try:
                    return resp.json()
                except json.JSONDecodeError:
                    last_err = "Response was not valid JSON (got HTML? possibly blocked)"
            elif resp.status_code == 400:
                print(f"  Page {page_number} returned HTTP 400 (Bad Request) - stopping pagination here.")
                return "PAGINATION_LIMIT"
            elif resp.status_code == 403:
                last_err = "403 Forbidden - Myntra is likely blocking this request pattern"
            elif resp.status_code == 401:
                last_err = "401 Unauthorized - session/cookie issue"
            elif resp.status_code == 429:
                last_err = "429 Too Many Requests - back off / slow down"
                time.sleep(5 * attempt)
            else:
                last_err = f"HTTP {resp.status_code}"
        except RequestsError as e:
            last_err = str(e)

        print(f"  [retry {attempt}/{MAX_RETRIES}] {last_err}", file=sys.stderr)
        time.sleep(2 * attempt)

    print(f"  [FAILED] page {page_number}: {last_err}", file=sys.stderr)
    return "FETCH_FAILED:" + (last_err or "unknown error")


def extract_products(api_response):
    if not api_response:
        return [], 0

    if "products" in api_response:
        return api_response["products"], api_response.get("totalCount", 0)

    results = api_response.get("results")
    if isinstance(results, dict) and "products" in results:
        return results["products"], results.get("totalCount") or api_response.get("totalCount") or 0

    def find_list_of_dicts(node):
        if isinstance(node, list) and node and isinstance(node[0], dict):
            return node
        if isinstance(node, dict):
            for v in node.values():
                found = find_list_of_dicts(v)
                if found is not None:
                    return found
        return None

    return find_list_of_dicts(api_response) or [], 0


# --------------------------------------------------------------------------
# ESSENTIAL FIELD EXTRACTION (PATCHED - more robust)
# --------------------------------------------------------------------------

def first_present(d, keys, default=None):
    for k in keys:
        if isinstance(d, dict) and k in d and d[k] not in (None, ""):
            return d[k]
    return default


def _to_number(v):
    """Try to convert a value to a float; return None if impossible."""
    if v is None or v == "":
        return None
    if isinstance(v, (int, float)):
        return float(v)
    # strings like "1,299" or "Rs. 1299"
    if isinstance(v, str):
        cleaned = "".join(ch for ch in v if ch.isdigit() or ch == ".")
        if cleaned:
            try:
                return float(cleaned)
            except ValueError:
                return None
    return None


def extract_essentials(product: dict):
    # Try direct numeric ID fields first
    product_id = first_present(product, ["productId", "id", "styleId"])

    # Fall back to extracting the numeric styleId from landingPageUrl
    # e.g. "shirts/brand-name-shirt/28571486" -> "28571486"
    if not product_id:
        landing = first_present(product, ["landingPageUrl"], default="")
        if landing:
            parts = str(landing).rstrip("/").split("/")
            for part in reversed(parts):
                if part.isdigit():
                    product_id = part
                    break
            # If no numeric part, use the full path as a stable unique key
            if not product_id:
                product_id = landing

    name = first_present(product, ["productName", "product", "name"], default="")

    link = first_present(product, ["landingPageUrl", "url", "link"], default="")
    if link and not link.startswith("http"):
        link = f"https://www.myntra.com/{link.lstrip('/')}"

    rating = first_present(product, ["rating", "myntraRating"], default="")
    rating_count = first_present(product, ["ratingCount", "ratingsCount"], default="")

    # --- PRICE / MRP (robust) ---
    raw_price = product.get("price")
    price_obj = raw_price if isinstance(raw_price, dict) else {}

    # MRP can be flat or nested
    mrp = (first_present(product, ["mrp"])
           or first_present(price_obj, ["mrp", "max"]))

    # Current/selling price
    if isinstance(raw_price, dict):
        price = first_present(price_obj, ["discounted", "min", "price", "selling"])
    else:
        price = first_present(product, ["discountedPrice", "sellingPrice", "price"])

    # Fall back to MRP if no selling price found
    if price in (None, ""):
        price = mrp

    # Normalise to numbers (so DB + comparisons work reliably)
    price = _to_number(price)
    mrp = _to_number(mrp)

    discount = first_present(
        product,
        ["discountDisplayLabel", "discount", "discountPercent", "discountPercentage"],
        default="",
    )

    brand = first_present(product, ["brand"], default="")
    if isinstance(brand, dict):
        brand = brand.get("name", "")

    return {
        "product_id": str(product_id) if product_id is not None else None,
        "brand": brand,
        "product_name": name,
        "product_link": link,
        "rating": rating,
        "rating_count": rating_count,
        "price": price,
        "mrp": mrp,
        "discount": discount,
    }


# --------------------------------------------------------------------------
# SCRAPE LOGIC
# --------------------------------------------------------------------------

def _paginate_one_range(session, category_path, params, url, title, progress_callback=None):
    """Fetch every page for ONE (already narrow enough) filter/price range."""
    all_products = []
    page = 1
    blocked = False
    dumped_raw = False
    prev_page_ids = None
    reported_total = None

    while page <= MAX_PAGES_SAFETY:
        msg = f"Fetching page {page}... (Found {len(all_products)} items so far) | URL: {url[:40]}..."
        print(f"  {msg}")
        if progress_callback:
            progress_callback(msg)

        data = fetch_page(session, category_path, params, page, progress_callback)

        if data == "PAGINATION_LIMIT":
            print(f"  Stopping at {len(all_products)} products (Myntra's pagination ceiling reached).")
            break
        if isinstance(data, str) and data.startswith("FETCH_FAILED:"):
            err = data.split(":", 1)[1]
            warn = f"  STOPPED EARLY due to errors after page {page-1}: {err}"
            print(warn, file=sys.stderr)
            if progress_callback:
                progress_callback(f"Stopped early (blocked?) at {len(all_products)} items: {err}")
            blocked = True
            break
        if data is None:
            break

        products, total_count = extract_products(data)
        if reported_total is None and total_count:
            reported_total = total_count
        if not products:
            print("  No more products found, stopping pagination.")
            break

        if DEBUG_RAW and not dumped_raw:
            print("[DEBUG raw product]:")
            print(json.dumps(products[0], indent=2, ensure_ascii=False)[:3000])
            dumped_raw = True

        current_page_ids = {
            first_present(p, ["productId", "id", "styleId"]) for p in products
        }
        if prev_page_ids is not None and current_page_ids == prev_page_ids:
            warn = f"  Page {page} returned identical products to page {page-1} - pagination stuck, stopping."
            print(warn, file=sys.stderr)
            if progress_callback:
                progress_callback(warn)
            break
        prev_page_ids = current_page_ids

        for p in products:
            essentials = extract_essentials(p)
            essentials["_source_url"] = url
            essentials["_source_title"] = title
            all_products.append(essentials)

        has_next = data.get("hasNextPage")
        if has_next is False:
            print("  API reports hasNextPage=False, stopping.")
            break
        if total_count and len(all_products) >= total_count:
            print(f"  Reached reported total of {total_count} products.")
            break
        if has_next is None and len(products) < PRODUCTS_PER_PAGE:
            break

        page += 1
        time.sleep(random.uniform(*DELAY_RANGE))

    return all_products, blocked, reported_total


def _check_price_band(products, low, high, progress_callback=None):
    """
    Diagnostic only: verify that the products Myntra actually returned for a
    Price:low_high filter really fall inside [low, high]. If a large chunk
    don't, the 'rf' price filter isn't being honored server-side for this
    request, which means totalCount and the split itself can't be trusted
    either - the API may just be returning ~the same pool regardless of the
    requested sub-range.
    """
    if not products:
        return
    checked, out_of_band = 0, 0
    for p in products:
        try:
            price_val = float(p.get("price"))
        except (TypeError, ValueError):
            continue
        checked += 1
        # small tolerance for rounding
        if price_val < low - 1 or price_val > high + 1:
            out_of_band += 1
    if checked and out_of_band:
        pct = round(100 * out_of_band / checked)
        msg = (f"  [diag] Price band check {low}-{high}: {out_of_band}/{checked} "
               f"products ({pct}%) returned OUTSIDE the requested band - "
               f"Myntra's Price filter may not be fully honored for this query, "
               f"so its totalCount/split here can't be trusted as exact.")
        print(msg, file=sys.stderr)
        if progress_callback:
            progress_callback(msg)


def _scrape_with_auto_split(session, category_path, params, url, title, progress_callback=None, depth=0):
    products, blocked, reported_total = _paginate_one_range(
        session, category_path, params, url, title, progress_callback
    )

    # If we hit the ceiling (collected fewer than the API claims exist) and
    # this query has a splittable Price range, split it and recurse instead
    # of accepting an incomplete result.
    price_range = _get_price_range(params.get("rf", ""))
    if price_range:
        low, high = price_range
        _check_price_band(products, low, high, progress_callback)
    if (
        reported_total
        and len(products) < reported_total
        and not blocked
        and price_range
        and depth < 8
    ):
        low, high = price_range
        mid = round((low + high) / 2, 1)
        if low < mid < high:
            msg = (f"  Myntra reports {reported_total} total products for this "
                   f"query (self-reported, not verified) but only {len(products)} "
                   f"were reachable (ceiling hit). Splitting Price {low}-{high} "
                   f"into {low}-{mid} and {mid}-{high}...")
            print(msg)
            if progress_callback:
                progress_callback(msg)

            left_params = dict(params)
            left_params["rf"] = _set_price_range(params.get("rf", ""), low, mid)
            right_params = dict(params)
            right_params["rf"] = _set_price_range(params.get("rf", ""), mid, high)

            left_products, left_blocked, _ = _scrape_with_auto_split(
                session, category_path, left_params, url, title, progress_callback, depth + 1
            )
            right_products, right_blocked, _ = _scrape_with_auto_split(
                session, category_path, right_params, url, title, progress_callback, depth + 1
            )

            merged, seen = [], set()
            for p in left_products + right_products:
                pid = p.get("product_id")
                if pid in seen:
                    continue
                seen.add(pid)
                merged.append(p)
            return merged, (blocked or left_blocked or right_blocked), reported_total

    return products, blocked, reported_total


def scrape_url(session, url, title="", progress_callback=None):
    print(f"\n=== Scraping: {url} ===")
    if progress_callback:
        progress_callback(f"Connecting to: {url[:60]}...")

    try:
        category_path, params = parse_myntra_url(url)
    except ValueError as e:
        msg = f"[SKIP] Invalid URL: {e}"
        print(msg, file=sys.stderr)
        if progress_callback:
            progress_callback(msg)
        return [], False

    all_products, blocked, _ = _scrape_with_auto_split(
        session, category_path, params, url, title, progress_callback
    )

    finish_msg = f"Finished link. Total items extracted: {len(all_products)}"
    if blocked:
        finish_msg += "  (stopped early - looked blocked/rate-limited, NOT a complete result)"
    print(finish_msg)
    if progress_callback:
        progress_callback(finish_msg)

    return all_products, blocked


def scrape_all(urls, progress_callback=None):
    global _WARMED_UP
    _WARMED_UP = False

    session = requests.Session(impersonate="chrome110")

    all_rows = []
    blocked_urls = []
    total_urls = len(urls)

    for idx, entry in enumerate(urls, 1):
        if isinstance(entry, (list, tuple)):
            title, url = entry[0], entry[1]
        else:
            title, url = "", entry

        if progress_callback:
            progress_callback(f"Starting Link {idx} of {total_urls}...")

        rows, blocked = scrape_url(session, url.strip(), title, progress_callback)
        all_rows.extend(rows)
        if blocked:
            blocked_urls.append(url.strip())
        time.sleep(random.uniform(*DELAY_RANGE))

    return all_rows, blocked_urls


# --------------------------------------------------------------------------
# CSV OUTPUT (still written as a backup)
# --------------------------------------------------------------------------

CSV_FIELDS = [
    "product_id", "brand", "product_name", "product_link",
    "rating", "rating_count", "price", "mrp", "discount",
    "_source_title", "_source_url",
]

def write_csv(rows, path):
    if not rows:
        print("No products scraped. CSV not written.", file=sys.stderr)
        return
    with open(path, "w", newline="", encoding="utf-8-sig") as f:
        writer = csv.DictWriter(f, fieldnames=CSV_FIELDS, extrasaction="ignore")
        writer.writeheader()
        for row in rows:
            writer.writerow(row)
    print(f"CSV written: {path} ({len(rows)} products)")


# --------------------------------------------------------------------------
# PRICE CHANGE DETECTION (PATCHED - uses a DB-backed history dict)
# --------------------------------------------------------------------------
# `history` is now a plain dict { product_id: {"price": .., "mrp": .., ...} }
# It is loaded from / saved to Postgres in app.py. The logic here is unchanged
# except it now reports diagnostics so you can SEE why products are dropped.

def detect_price_changes(rows, history):
    changes = []
    new_products = []
    now = datetime.now().isoformat(timespec="seconds")

    skipped_no_id = 0
    skipped_no_price = 0
    added_or_updated = 0

    for row in rows:
        pid = row.get("product_id")
        if pid is None:
            skipped_no_id += 1
            continue
        pid = str(pid)

        current_price = row.get("price")
        if current_price in (None, ""):
            skipped_no_price += 1
            continue

        prev_entry = history.get(pid)

        if prev_entry is None:
            new_products.append({
                "title": row.get("_source_title", ""),
                "product_name": row.get("product_name"),
                "product_link": row.get("product_link"),
                "price": current_price,
                "mrp": row.get("mrp"),
                "discount": row.get("discount"),
                "brand": row.get("brand", ""),
            })
        else:
            prev_price = prev_entry.get("price")
            price_dropped = False
            try:
                price_dropped = float(current_price) < float(prev_price)
            except (TypeError, ValueError):
                price_dropped = False

            if price_dropped:
                changes.append({
                    "title": row.get("_source_title", ""),
                    "product_name": row.get("product_name"),
                    "product_link": row.get("product_link"),
                    "old_price": prev_price,
                    "new_price": current_price,
                    "mrp": row.get("mrp"),
                    "discount": row.get("discount"),
                })

        # Always store/refresh the latest snapshot for this product
        history[pid] = {
            "product_name": row.get("product_name"),
            "product_link": row.get("product_link"),
            "brand": row.get("brand", ""),
            "price": current_price,
            "mrp": row.get("mrp"),
            "discount": row.get("discount"),
            "source_title": row.get("_source_title", ""),
            "last_checked": now,
        }
        added_or_updated += 1

    print(f"[diag] scraped_rows={len(rows)} | stored_in_db={added_or_updated} "
          f"| skipped_no_id={skipped_no_id} | skipped_no_price={skipped_no_price} "
          f"| new={len(new_products)} | price_drops={len(changes)}", file=sys.stderr)

    return changes, new_products, history


# --------------------------------------------------------------------------
# ALERTS
# --------------------------------------------------------------------------

def format_change_message(change):
    old = change["old_price"]
    new = change["new_price"]
    mrp = change.get("mrp")

    try:
        direction = "DROPPED" if float(new) < float(old) else "INCREASED"
    except (TypeError, ValueError):
        direction = "CHANGED"

    discount_str = "N/A"
    try:
        mrp_val = float(mrp)
        new_val = float(new)
        if mrp_val > 0:
            pct = (mrp_val - new_val) / mrp_val * 100
            discount_str = f"{round(pct)}%"
    except (TypeError, ValueError, ZeroDivisionError):
        discount_str = "N/A"

    title = change.get("title", "")
    title_line = f"[{title}]\n" if title else ""

    return (
        f"{direction}\n"
        f"{title_line}"
        f"{change['product_name']}\n"
        f"{old} -> {new}\n"
        f"MRP: {mrp if mrp not in (None, '') else 'N/A'}  |  Discount: {discount_str}\n"
        f"{change['product_link']}"
    )


def format_new_product_message(product):
    mrp = product.get("mrp")
    price = product.get("price")
    brand = product.get("brand", "")

    discount_str = "N/A"
    try:
        mrp_val = float(mrp)
        price_val = float(price)
        if mrp_val > 0:
            pct = (mrp_val - price_val) / mrp_val * 100
            discount_str = f"{round(pct)}%"
    except (TypeError, ValueError, ZeroDivisionError):
        pass

    title = product.get("title", "")
    title_line = f"[{title}]\n" if title else ""
    brand_line = f"{brand}\n" if brand else ""

    return (
        f"NEW PRODUCT\n"
        f"{title_line}"
        f"{brand_line}"
        f"{product['product_name']}\n"
        f"Price: {price}  |  MRP: {mrp if mrp not in (None, '') else 'N/A'}  |  Discount: {discount_str}\n"
        f"{product['product_link']}"
    )


def alert_terminal(changes, new_products=None):
    if not changes and not new_products:
        print("\nNo price drops or new products this run.")
        return
    if new_products:
        print(f"\n{'='*60}\n {len(new_products)} NEW PRODUCT(S) FOUND\n{'='*60}")
        for p in new_products:
            print(format_new_product_message(p))
            print("-" * 60)
    if changes:
        print(f"\n{'='*60}\n {len(changes)} PRICE DROP(S) DETECTED\n{'='*60}")
        for c in changes:
            print(format_change_message(c))
            print("-" * 60)


def alert_telegram(changes, new_products=None):
    if not getattr(config, "TELEGRAM_ENABLED", False):
        return
    token = config.TELEGRAM_BOT_TOKEN
    chat_id = config.TELEGRAM_CHAT_ID
    if "PASTE_YOUR" in token or "PASTE_YOUR" in chat_id:
        print("  [telegram] skipped - credentials not filled in config.py", file=sys.stderr)
        return

    url = f"https://api.telegram.org/bot{token}/sendMessage"

    for p in (new_products or []):
        text = format_new_product_message(p)
        try:
            resp = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=10)
            if resp.status_code != 200:
                print(f"  [telegram] failed: HTTP {resp.status_code} {resp.text[:200]}", file=sys.stderr)
        except RequestsError as e:
            print(f"  [telegram] error: {e}", file=sys.stderr)
        time.sleep(0.5)

    for c in (changes or []):
        text = format_change_message(c)
        try:
            resp = requests.post(url, data={"chat_id": chat_id, "text": text}, timeout=10)
            if resp.status_code != 200:
                print(f"  [telegram] failed: HTTP {resp.status_code} {resp.text[:200]}", file=sys.stderr)
        except RequestsError as e:
            print(f"  [telegram] error: {e}", file=sys.stderr)
        time.sleep(0.5)


def alert_whatsapp(changes, new_products=None):
    if not getattr(config, "WHATSAPP_ENABLED", False):
        return
    sid = config.TWILIO_ACCOUNT_SID
    token = config.TWILIO_AUTH_TOKEN
    if "PASTE_YOUR" in sid or "PASTE_YOUR" in token:
        print("  [whatsapp] skipped - Twilio credentials not filled in config.py", file=sys.stderr)
        return

    url = f"https://api.twilio.com/2010-04-01/Accounts/{sid}/Messages.json"

    all_messages = [(format_new_product_message(p), p) for p in (new_products or [])] + \
                   [(format_change_message(c), c) for c in (changes or [])]

    for text, _ in all_messages:
        try:
            resp = requests.post(
                url,
                data={
                    "From": config.TWILIO_WHATSAPP_FROM,
                    "To": config.TWILIO_WHATSAPP_TO,
                    "Body": text,
                },
                auth=(sid, token),
                timeout=10,
            )
            if resp.status_code not in (200, 201):
                print(f"  [whatsapp] failed: HTTP {resp.status_code} {resp.text[:200]}", file=sys.stderr)
        except RequestsError as e:
            print(f"  [whatsapp] error: {e}", file=sys.stderr)
        time.sleep(0.5)


def send_alerts(changes, new_products=None):
    alert_terminal(changes, new_products)
    alert_telegram(changes, new_products)
    alert_whatsapp(changes, new_products)


# --------------------------------------------------------------------------
# MAIN RUN (PATCHED - accepts DB load/save callbacks)
# --------------------------------------------------------------------------

def run_once(urls, progress_callback=None,
             load_history=None, save_history=None):
    """
    load_history(): returns dict {product_id: {...}}  (from DB)
    save_history(history): persists the dict          (to DB)
    If not provided, falls back to the local JSON file (CLI use).
    """
    start_msg = f"\n{'#'*70}\n# Run started: {datetime.now().isoformat(timespec='seconds')}\n{'#'*70}"
    print(start_msg)
    if progress_callback:
        progress_callback("Initializing run sequence...")

    rows, blocked_urls = scrape_all(urls, progress_callback)

    if progress_callback:
        progress_callback("Writing data to CSV backup...")
    try:
        write_csv(rows, config.CSV_OUTPUT_PATH)
    except Exception as e:
        print(f"[warning] CSV write failed: {e}", file=sys.stderr)

    if progress_callback:
        progress_callback("Loading price history...")

    if load_history is None:
        history = _load_price_history_file(config.PRICE_HISTORY_PATH)
    else:
        history = load_history()

    if progress_callback:
        progress_callback("Detecting price changes against history...")
    changes, new_products, history = detect_price_changes(rows, history)

    if save_history is None:
        _save_price_history_file(history, config.PRICE_HISTORY_PATH)
    else:
        save_history(history)

    if progress_callback:
        progress_callback(f"Sending alerts: {len(changes)} drops, {len(new_products)} new...")
    send_alerts(changes, new_products)

    return rows, changes, new_products, blocked_urls


# --- JSON file fallback (only used when running the CLI directly) ---

def _load_price_history_file(path):
    if not os.path.exists(path):
        return {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            return json.load(f)
    except (json.JSONDecodeError, OSError):
        print(f"  [warning] could not read {path}, starting fresh", file=sys.stderr)
        return {}


def _save_price_history_file(history, path):
    with open(path, "w", encoding="utf-8") as f:
        json.dump(history, f, indent=2)


# --------------------------------------------------------------------------
# CLI
# --------------------------------------------------------------------------

def load_urls_from_file(path):
    if not os.path.exists(path):
        return None
    urls = []
    with open(path, "r", encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if "|" in line:
                title, url = line.split("|", 1)
                title = title.strip()
                url = url.strip()
            else:
                url = line
                title = ""
            urls.append((title, url))
    return urls


def main():
    parser = argparse.ArgumentParser(description="Monitor Myntra listing prices and alert on changes.")
    parser.add_argument("urls", nargs="*", help="Myntra listing URL(s); overrides links.txt if given")
    parser.add_argument("--links-file", default="links.txt", help="Path to file with one Myntra URL per line")
    parser.add_argument("--once", action="store_true", help="Run a single check and exit (no loop)")
    args = parser.parse_args()

    def get_urls():
        if args.urls:
            return args.urls
        urls = load_urls_from_file(args.links_file)
        if urls is None:
            print(f"'{args.links_file}' not found.", file=sys.stderr)
            return None
        return urls

    urls = get_urls()
    if not urls:
        if urls is not None:
            print(f"'{args.links_file}' exists but has no URLs in it.", file=sys.stderr)
        sys.exit(1)

    if args.once:
        run_once(urls)
        return

    interval_seconds = config.CHECK_INTERVAL_HOURS * 3600
    print(f"Starting monitor loop. Checking every {config.CHECK_INTERVAL_HOURS} hour(s). Ctrl+C to stop.")

    while True:
        current_urls = get_urls()
        if not current_urls:
            print("  [warning] no URLs available this cycle, skipping run.", file=sys.stderr)
        else:
            try:
                run_once(current_urls)
            except Exception as e:
                print(f"\n[ERROR] Run failed: {e}", file=sys.stderr)
                traceback.print_exc()

        print(f"\nSleeping for {config.CHECK_INTERVAL_HOURS} hour(s)...")
        time.sleep(interval_seconds)


if __name__ == "__main__":
    main()
