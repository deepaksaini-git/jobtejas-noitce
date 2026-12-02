#!/usr/bin/env python3
"""
Govt Portal Notice Watcher (fixed version)

Har portal ke homepage/notice page se links nikalta hai, pichhli baar ke
links se compare karta hai aur naye links Telegram par bhejta hai.

Usage:
    python watcher.py              # normal run (Telegram env vars chahiye)
    python watcher.py --dry-run    # Telegram/State ko chhue bina test run
"""
import argparse
import html
import json
import os
import re
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from urllib.parse import parse_qsl, urlencode, urljoin, urlsplit, urlunsplit

import requests
import urllib3
from bs4 import BeautifulSoup

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DEFAULT_TARGETS_FILE = os.path.join(BASE_DIR, "targets.json")
DEFAULT_STATE_FILE = os.path.join(BASE_DIR, "state.json")

# ---- Tunables ---------------------------------------------------------------
MAX_WORKERS = 8               # parallel fetches
FETCH_ATTEMPTS = 3            # retries per portal
MAX_INDIVIDUAL_ALERTS = 5     # isse zyada naye links ho to ek summary msg
SUMMARY_LIST_LIMIT = 15       # summary msg mein max itne links
BULK_THRESHOLD = 40           # isse zyada = shayad site redesign, sirf warning
MAX_SEEN_PER_PORTAL = 3000    # state ka size control
FAIL_ALERT_AFTER = 8          # itne lagataar failed runs ke baad ek alert
TELEGRAM_LIMIT = 3800         # Telegram ka limit 4096 hai; margin ke saath

# Default keywords (link text + URL par match hote hain).
# Har target mein "include" dekar ye list replace kar sakte ho.
DEFAULT_INCLUDE = (
    "recruit", "vacanc", "notif", "advt", "advertisement", "notice",
    "exam", "result", "admit", "answer key", "apprentice", "bharti",
    "syllabus", "cut off", "cutoff", "merit list", "tender", ".pdf",
)

# Inse match hone wale links hamesha ignore. Target mein "exclude" dene par
# ye list badhti hai (replace nahi hoti).
DEFAULT_EXCLUDE = (
    "facebook.com", "twitter.com", "instagram.com", "youtube.com",
    "linkedin.com", "whatsapp", "play.google.com", "apps.apple.com",
    "sitemap", "privacy", "disclaimer", "screen reader", "screenreader",
    "accessibility", "terms and conditions", "terms of use", "copyright",
    "hyperlinking", "contact us", "feedback",
)

# URL ke ye query params har baar badalte hain (session/cache) -> hata do
VOLATILE_PARAMS = {
    "sessionid", "session", "sid", "phpsessid", "jsessionid", "token",
    "csrf", "csrftoken", "csrf_token", "_", "ts", "timestamp", "rand",
    "random", "nocache", "cb", "__viewstate", "__eventvalidation",
}

HEADERS = {
    "User-Agent": (
        "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
        "AppleWebKit/537.36 (KHTML, like Gecko) "
        "Chrome/131.0.0.0 Safari/537.36"
    ),
    "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
    "Accept-Language": "en-IN,en;q=0.9,hi;q=0.8",
    "Cache-Control": "no-cache",
    "Connection": "keep-alive",
}

PERMANENT_HTTP_ERRORS = {400, 401, 403, 404, 410}  # inpar retry bekaar hai


# ---- Small helpers ----------------------------------------------------------
def esc(text):
    return html.escape(str(text), quote=True)


def load_json(path, default):
    if not os.path.exists(path):
        return default
    with open(path, "r", encoding="utf-8") as f:
        content = f.read().strip()
        return json.loads(content) if content else default


def save_json(path, data):
    tmp = f"{path}.tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=1, ensure_ascii=False)
        f.write("\n")
    os.replace(tmp, path)  # atomic: beech mein crash ho to file kharab nahi hogi


def load_state(path):
    raw = load_json(path, {})
    if not isinstance(raw, dict):
        raw = {}
    if "portals" in raw:
        raw.setdefault("failures", {})
        return raw
    # purana format {url: [links]} -> naye format mein migrate
    portals = {k: v for k, v in raw.items() if isinstance(v, list)}
    return {"portals": portals, "failures": {}}


# ---- URL / link extraction --------------------------------------------------
def normalize_url(url, strip_query=False):
    """Fragment, session-jaise volatile params aur ;jsessionid hata do."""
    url = re.sub(r";jsessionid=[^/?#]*", "", url, flags=re.I)
    parts = urlsplit(url)
    if strip_query:
        query = ""
    else:
        pairs = [
            (k, v)
            for k, v in parse_qsl(parts.query, keep_blank_values=True)
            if k.lower() not in VOLATILE_PARAMS
        ]
        query = urlencode(pairs)
    return urlunsplit(
        (parts.scheme.lower(), parts.netloc.lower(), parts.path, query, "")
    ).strip()


def extract_links(base_url, html_text, include=None, exclude=None, strip_query=False):
    """Page ke relevant links {url: title} ke roop mein, page ke order mein."""
    include = tuple(k.lower() for k in (include or DEFAULT_INCLUDE))
    exclude = tuple(DEFAULT_EXCLUDE) + tuple(k.lower() for k in (exclude or ()))

    soup = BeautifulSoup(html_text, "html.parser")
    found = {}

    for a in soup.find_all("a", href=True):
        raw_href = a["href"].strip()
        if not raw_href or raw_href.startswith(("#", "javascript:", "mailto:", "tel:")):
            continue

        full_url = normalize_url(urljoin(base_url, raw_href), strip_query)
        if urlsplit(full_url).scheme not in ("http", "https"):
            continue

        text = " ".join(a.get_text(" ", strip=True).split())
        blob = f"{text} {full_url}".lower()
        blob = blob.replace("-", " ").replace("_", " ").replace("%20", " ")

        if any(x in blob for x in exclude):
            continue
        if not any(k in blob for k in include):
            continue

        title = text[:140] if text else ""
        if full_url not in found or (title and found[full_url] == "New Link"):
            found[full_url] = title or "New Link"

    return found


# ---- Fetching ---------------------------------------------------------------
class PermanentFetchError(Exception):
    pass


def fetch_html(url, verify_ssl=True, attempts=FETCH_ATTEMPTS):
    """(html_text, final_url) deta hai. Redirect ke baad ka URL base banta hai."""
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    parsed = urlsplit(url)
    req_headers = dict(HEADERS)
    req_headers["Referer"] = f"{parsed.scheme}://{parsed.netloc}/"

    last_err = None
    for attempt in range(1, attempts + 1):
        try:
            resp = requests.get(
                url,
                headers=req_headers,
                timeout=(12, 25),
                verify=verify_ssl,
                allow_redirects=True,
            )
            if resp.status_code in PERMANENT_HTTP_ERRORS:
                raise PermanentFetchError(f"HTTP {resp.status_code}")
            resp.raise_for_status()
            if not resp.encoding or resp.encoding.lower() == "iso-8859-1":
                resp.encoding = resp.apparent_encoding or "utf-8"
            return resp.text, resp.url
        except PermanentFetchError as e:
            raise RuntimeError(str(e))
        except Exception as e:
            last_err = e
            if attempt < attempts:
                time.sleep(2 * attempt)
    raise RuntimeError(f"{type(last_err).__name__}: {str(last_err)[:200]}")


def fetch_target(item):
    """Thread mein chalta hai. (item, links | None, error | None) lautata hai."""
    try:
        text, final_url = fetch_html(item["url"], item.get("verify_ssl", True))
        links = extract_links(
            final_url,
            text,
            include=item.get("include"),
            exclude=item.get("exclude"),
            strip_query=item.get("strip_query", False),
        )
        return item, links, None
    except Exception as e:
        return item, None, str(e)


# ---- Telegram ---------------------------------------------------------------
def telegram_credentials():
    return (
        os.environ.get("TELEGRAM_BOT_TOKEN", "").strip(),
        os.environ.get("TELEGRAM_CHAT_ID", "").strip(),
    )


def send_telegram(message):
    """Success par True, fail par False. Token kabhi log mein print nahi hota."""
    token, chat_id = telegram_credentials()
    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = {
        "chat_id": chat_id,
        "text": message,
        "parse_mode": "HTML",
        "disable_web_page_preview": False,
    }

    def scrub(s):
        return str(s).replace(token, "***") if token else str(s)

    for _ in range(3):
        try:
            resp = requests.post(api_url, json=payload, timeout=20)
        except Exception as e:
            print(f"[TELEGRAM] request error: {scrub(e)[:200]}")
            return False

        if resp.status_code == 429:  # rate limit
            try:
                wait = resp.json().get("parameters", {}).get("retry_after", 5)
            except Exception:
                wait = 5
            time.sleep(min(int(wait), 30))
            continue

        if resp.ok:
            return True

        try:
            desc = resp.json().get("description", "")
        except Exception:
            desc = ""
        print(f"[TELEGRAM] HTTP {resp.status_code}: {scrub(desc)[:200]}")
        return False

    return False


def dry_run_send(message):
    print("---- [DRY-RUN] Telegram message ----")
    print(message)
    print("------------------------------------")
    return True


# ---- Message builders -------------------------------------------------------
def build_single(name, title, url):
    return (
        f"🚨 <b>New Govt Update Detected</b>\n"
        f"<b>Portal:</b> {esc(name)}\n"
        f"<b>Title:</b> {esc(title)}\n"
        f"<b>Link:</b> {esc(url)}"
    )


def build_summary(header, new):
    """Lines ko tab tak jodta hai jab tak limit na aaye (tag/entity kabhi nahi katta)."""
    lines = [header]
    length = len(header)
    shown = 0
    for url, title in new[:SUMMARY_LIST_LIMIT]:
        entry = f"• {esc(title)}\n  {esc(url)}"
        if length + len(entry) + 1 > TELEGRAM_LIMIT:
            break
        lines.append(entry)
        length += len(entry) + 1
        shown += 1
    if shown < len(new):
        lines.append(f"…aur {len(new) - shown} links. Portal khud check karo.")
    return "\n".join(lines)


# ---- Core logic -------------------------------------------------------------
def trim_seen(seen, current_urls):
    """State chhota rakho, par jo links abhi page par hain unhe kabhi mat hatao."""
    if len(seen) <= MAX_SEEN_PER_PORTAL:
        return seen
    on_page = [u for u in seen if u in current_urls]
    others = [u for u in seen if u not in current_urls]
    room = max(MAX_SEEN_PER_PORTAL - len(on_page), 0)
    return (others[-room:] if room else []) + on_page


def process_portal(item, links, state, send):
    name, url = item["name"], item["url"]
    portals = state["portals"]

    if url not in portals:
        portals[url] = list(links.keys())
        print(f"[INIT] {name}: saved {len(links)} links.")
        return

    seen = portals[url]
    seen_set = set(seen)
    new = [(u, t) for u, t in links.items() if u not in seen_set]  # page order

    if not new:
        print(f"[OK] {name}: no new links.")
        return

    if len(new) > BULK_THRESHOLD:
        header = (
            f"⚠️ <b>{esc(name)}</b>: ek saath {len(new)} naye links mile. "
            f"Shayad site redesign hui ya URL pattern badla. Pehle kuch links:"
        )
        if send(build_summary(header, new)):
            seen.extend(u for u, _ in new)
    elif len(new) > MAX_INDIVIDUAL_ALERTS:
        header = f"🚨 <b>{len(new)} naye updates</b> - {esc(name)}"
        if send(build_summary(header, new)):
            seen.extend(u for u, _ in new)
    else:
        for u, t in new:
            if not send(build_single(name, t, u)):
                print(f"[WARN] {name}: Telegram send failed for {u}, stopping batch.")
                break  # baaki agli run mein dobara try honge
            seen.append(u)  # sirf bheje hue links "seen" mante hain
            time.sleep(0.5)

    sent = len(seen) - len(seen_set)
    portals[url] = trim_seen(seen, set(links))
    print(f"[NEW] {name}: {len(new)} new, {sent} marked as sent.")


def record_success(state, url):
    state["failures"].pop(url, None)


def record_failure(state, item, err, send):
    url, name = item["url"], item["name"]
    n = min(state["failures"].get(url, 0) + 1, FAIL_ALERT_AFTER + 1)
    state["failures"][url] = n
    print(f"[ERROR] {name} ({url}): {err} [fail #{n}]")
    if n == FAIL_ALERT_AFTER:
        send(
            f"⚠️ <b>Watcher alert</b>\n"
            f"<b>{esc(name)}</b> lagataar {FAIL_ALERT_AFTER} runs se fail ho raha hai.\n"
            f"<b>Error:</b> {esc(err)}\n"
            f"Shayad site block kar rahi hai, ya URL badal gaya hai."
        )


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--dry-run", action="store_true",
                        help="Telegram na bhejo, state save na karo")
    parser.add_argument("--targets", default=DEFAULT_TARGETS_FILE)
    parser.add_argument("--state", default=DEFAULT_STATE_FILE)
    args = parser.parse_args()

    if not args.dry_run:
        token, chat_id = telegram_credentials()
        if not token or not chat_id:
            print("ERROR: TELEGRAM_BOT_TOKEN / TELEGRAM_CHAT_ID set nahi hain. "
                  "(Test karna ho to --dry-run use karo.)")
            sys.exit(1)

    send = dry_run_send if args.dry_run else send_telegram

    targets = [t for t in load_json(args.targets, []) if t.get("enabled", True)]
    state = load_state(args.state)
    before = json.dumps(state, sort_keys=True)

    ok_count = 0
    try:
        with ThreadPoolExecutor(max_workers=MAX_WORKERS) as pool:
            results = list(pool.map(fetch_target, targets))

        for item, links, err in results:
            try:
                if err is None and not links:
                    err = "koi matching link nahi mila (JS-rendered ya blocked page?)"
                if err is not None:
                    record_failure(state, item, err, send)
                    continue
                ok_count += 1
                record_success(state, item["url"])
                process_portal(item, links, state, send)
            except Exception as e:  # ek portal ki dikkat baaki ko na roke
                print(f"[ERROR] {item.get('name')}: unexpected {type(e).__name__}: {e}")
    finally:
        # crash ho to bhi jo alerts ja chuke hain unka state save ho jaye
        if not args.dry_run and json.dumps(state, sort_keys=True) != before:
            save_json(args.state, state)

    print(f"Done: {ok_count}/{len(targets)} portals OK.")
    if targets and ok_count == 0:
        sys.exit(1)  # sab fail = network/block problem, workflow red dikhe


if __name__ == "__main__":
    main()
