#!/usr/bin/env python3
"""
Star Cineplex Dynamic Ticket Alert System (Web UI + Background Watcher + CI Mode).

Features:
  - Live Web Dashboard at http://127.0.0.1:5050 (zero extra deps beyond Playwright)
  - Dynamically scrapes Now Showing & Coming Soon movies from starcineplex.com
    using Playwright (intercepts live JSON API responses + DOM fallback)
  - Lets you pick any movie (from live catalog or custom title) & any branch(es)
  - Polls every 5–10 minutes in the background and alerts via Telegram / Discord / Desktop
  - Persists watchlist in watchlist.json so the exact same file works in GitHub Actions (--once)

Usage:
  Launch Web UI + background watcher:
      python cineplex_alert_app.py

  Run a single headless check (for GitHub Actions / cron):
      python cineplex_alert_app.py --once --verbose
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import platform
import random
import re
import ssl
import subprocess
import sys
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from datetime import datetime
from html.parser import HTMLParser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any


# ---------------------------------------------------------------------------
# Paths & Constants
# ---------------------------------------------------------------------------

BASE_DIR = Path(__file__).resolve().parent
WATCHLIST_FILE = BASE_DIR / "watchlist.json"
CATALOG_FILE = BASE_DIR / "catalog_cache.json"
SECRETS_FILE = BASE_DIR / ".watcher_secrets.json"  # Add to .gitignore!

DEFAULT_PORT = 5050
TARGET_URLS = [
    "https://starcineplex.com",
]

KNOWN_BRANCHES = [
    "Bali Arcade (Chattogram)",
    "Finlay Square (Chattogram)",
    "Bashundhara City (Dhaka)",
    "Shimanto Shambhar (Dhaka)",
    "SKS Tower (Dhaka)",
    "Sony Square (Dhaka)",
    "Military Museum (Dhaka)",
    "Centrepoint Uttara (Dhaka)",
    "Shimanto Tower (Narayanganj)",
]

BOOKING_PATTERNS = [
    r"buy\s*tickets?",
    r"book\s*now",
    r"book\s*tickets?",
    r"get\s*tickets?",
    r"select\s*seats?",
    r"now\s*showing",
    r"show\s*times?",
    r"\b\d{1,2}:\d{2}\s*(?:am|pm)\b",
]

COMING_SOON_PATTERNS = [
    r"coming\s*soon",
    r"upcoming",
    r"notify\s*me",
]

USER_AGENT = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
    "AppleWebKit/537.36 (KHTML, like Gecko) "
    "Chrome/131.0.0.0 Safari/537.36"
)


# ---------------------------------------------------------------------------
# Thread-Safe Shared State & Logging
# ---------------------------------------------------------------------------

STATE_LOCK = threading.Lock()
ACTIVITY_LOG: list[dict[str, str]] = []
WATCHER_STATUS: dict[str, Any] = {
    "running": False,
    "interval_seconds": 300,
    "last_run": None,
    "next_run": None,
    "checking_now": False,
    "scraping_catalog": False,
}
STOP_EVENT = threading.Event()


def log_event(level: str, message: str) -> None:
    ts = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    entry = {"time": ts, "level": level, "message": message}
    with STATE_LOCK:
        ACTIVITY_LOG.insert(0, entry)
        del ACTIVITY_LOG[150:]
    print(f"[{ts}] [{level}] {message}", flush=True)


# ---------------------------------------------------------------------------
# Persistence Helpers
# ---------------------------------------------------------------------------

def load_json_file(path: Path, default: Any) -> Any:
    if path.exists():
        try:
            return json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            return default
    return default


def save_json_file(path: Path, data: Any) -> None:
    path.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")


def get_watchlist() -> list[dict[str, Any]]:
    with STATE_LOCK:
        data = load_json_file(WATCHLIST_FILE, [])
        return data if isinstance(data, list) else []


def save_watchlist(items: list[dict[str, Any]]) -> None:
    with STATE_LOCK:
        save_json_file(WATCHLIST_FILE, items)


def get_catalog() -> dict[str, Any]:
    with STATE_LOCK:
        data = load_json_file(
            CATALOG_FILE,
            {"updated_at": None, "movies": [], "branches": list(KNOWN_BRANCHES)},
        )
        if not data.get("branches"):
            data["branches"] = list(KNOWN_BRANCHES)
        return data


def save_catalog(catalog: dict[str, Any]) -> None:
    with STATE_LOCK:
        save_json_file(CATALOG_FILE, catalog)


def get_secrets() -> dict[str, str]:
    file_data = load_json_file(SECRETS_FILE, {})
    return {
        "telegram_bot_token": os.environ.get("TELEGRAM_BOT_TOKEN")
        or file_data.get("telegram_bot_token", ""),
        "telegram_chat_id": os.environ.get("TELEGRAM_CHAT_ID")
        or file_data.get("telegram_chat_id", ""),
        "discord_webhook_url": os.environ.get("DISCORD_WEBHOOK_URL")
        or file_data.get("discord_webhook_url", ""),
    }


def save_secrets(token: str, chat_id: str, discord_url: str) -> None:
    with STATE_LOCK:
        save_json_file(
            SECRETS_FILE,
            {
                "telegram_bot_token": token.strip(),
                "telegram_chat_id": chat_id.strip(),
                "discord_webhook_url": discord_url.strip(),
            },
        )


# ---------------------------------------------------------------------------
# HTML Parser
# ---------------------------------------------------------------------------

class VisibleTextExtractor(HTMLParser):
    def __init__(self) -> None:
        super().__init__()
        self._skip = 0
        self._chunks: list[str] = []
        self._cur_href: str | None = None
        self._cur_link_text: list[str] = []
        self.links: list[tuple[str, str]] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg"):
            self._skip += 1
        elif t == "a":
            self._cur_href = dict(attrs).get("href") or ""
            self._cur_link_text = []

    def handle_endtag(self, tag: str) -> None:
        t = tag.lower()
        if t in ("script", "style", "noscript", "svg"):
            self._skip = max(0, self._skip - 1)
        elif t == "a" and self._cur_href is not None:
            txt = " ".join(self._cur_link_text).strip()
            if txt or self._cur_href:
                self.links.append((txt, self._cur_href))
            self._cur_href = None
            self._cur_link_text = []

    def handle_data(self, data: str) -> None:
        if self._skip > 0:
            return
        cleaned = " ".join(data.split())
        if cleaned:
            self._chunks.append(cleaned)
            if self._cur_href is not None:
                self._cur_link_text.append(cleaned)

    def get_text(self) -> str:
        return "\n".join(self._chunks)


# ---------------------------------------------------------------------------
# Playwright Live Scraper (DOM + Intercepted JSON APIs)
# ---------------------------------------------------------------------------

def _extract_movies_from_json(payload: Any, found: dict[str, dict[str, Any]]) -> None:
    """Recursively scan intercepted JSON API responses for movie objects."""
    if isinstance(payload, list):
        for item in payload:
            _extract_movies_from_json(item, found)
    elif isinstance(payload, dict):
        title = (
            payload.get("title")
            or payload.get("movie_name")
            or payload.get("movieName")
            or payload.get("film_title")
            or payload.get("name")
        )
        # Heuristic: looks like a movie object if it has a title + movie-like metadata
        movie_hints = {
            "poster", "poster_url", "posterUrl", "release_date", "releaseDate",
            "duration", "runtime", "genre", "genres", "trailer", "synopsis",
            "tmdb_id", "imdb_id", "rating", "cast", "director", "showtimes",
            "is_upcoming", "coming_soon", "now_showing", "status",
        }
        if (
            isinstance(title, str)
            and 2 <= len(title.strip()) <= 120
            and any(k in payload for k in movie_hints)
        ):
            clean_title = " ".join(title.split())
            key = clean_title.lower()
            status_raw = str(
                payload.get("status")
                or ("coming_soon" if payload.get("coming_soon") or payload.get("is_upcoming") else "")
                or ("now_showing" if payload.get("now_showing") else "")
            ).lower()
            category = (
                "Coming Soon"
                if any(w in status_raw for w in ("coming", "upcoming", "soon"))
                else ("Now Showing" if any(w in status_raw for w in ("now", "showing", "running", "live")) else "Listed")
            )
            poster = (
                payload.get("poster")
                or payload.get("poster_url")
                or payload.get("posterUrl")
                or payload.get("image")
                or ""
            )
            release_date = str(payload.get("release_date") or payload.get("releaseDate") or "")
            existing = found.get(key)
            if not existing or (existing["category"] == "Listed" and category != "Listed"):
                found[key] = {
                    "title": clean_title,
                    "category": category,
                    "release_date": release_date[:20],
                    "poster": poster if isinstance(poster, str) else "",
                }
        for v in payload.values():
            if isinstance(v, (dict, list)):
                _extract_movies_from_json(v, found)


def fetch_rendered_snapshot(
    urls: list[str] | None = None,
    insecure: bool = True,
    discover_catalog: bool = False,
) -> dict[str, Any]:
    """
    Use Playwright headless Chromium to render Star Cineplex and capture both
    visible DOM content and any underlying JSON API payloads.
    """
    try:
        from playwright.sync_api import sync_playwright  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "Playwright is not installed. Run: python -m pip install playwright && python -m playwright install chromium"
        ) from exc

    target_urls = urls or list(TARGET_URLS)
    json_payloads: list[Any] = []
    pages_html: dict[str, str] = {}
    dom_movies: dict[str, dict[str, Any]] = {}

    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            context = browser.new_context(
                user_agent=USER_AGENT,
                ignore_https_errors=insecure,
                viewport={"width": 1366, "height": 900},
            )
            page = context.new_page()

            def _on_response(resp: Any) -> None:
                try:
                    ctype = (resp.headers or {}).get("content-type", "")
                    if "json" in ctype.lower() and resp.status == 200:
                        data = resp.json()
                        json_payloads.append(data)
                except Exception:
                    pass

            page.on("response", _on_response)

            for url in target_urls:
                page.goto(url, wait_until="domcontentloaded", timeout=60000)
                # Wait for Cloudflare "Just a moment..." redirect to finish if shown
                for _ in range(15):
                    try:
                        t_now = (page.title() or "").lower()
                        if "just a moment" not in t_now and "attention required" not in t_now:
                            break
                    except Exception:
                        pass
                    page.wait_for_timeout(2000)
                try:
                    page.wait_for_load_state("networkidle", timeout=12000)
                except Exception:
                    pass
                page.wait_for_timeout(3500)
                pages_html[url] = page.content()

                # If discovering catalog, also try clicking "Coming Soon" tab/link to load upcoming films
                if discover_catalog:
                    for tab_label in ("Coming Soon", "Now Showing"):
                        try:
                            loc = page.get_by_role("link", name=re.compile(tab_label, re.I)).first
                            if loc.count() == 0:
                                loc = page.get_by_role("button", name=re.compile(tab_label, re.I)).first
                            if loc.count() > 0:
                                loc.click(timeout=4000)
                                try:
                                    page.wait_for_load_state("networkidle", timeout=8000)
                                except Exception:
                                    pass
                                page.wait_for_timeout(2000)
                                pages_html[f"{url}#{tab_label}"] = page.content()
                                # Extract visible movie cards/headings from DOM as fallback
                                titles = page.evaluate(
                                    """() => {
                                        const out = [];
                                        const seen = new Set();
                                        const bad = /^(all|buy tickets?|book now|book tickets?|get tickets?|watch trailer|see all|show more|load more|filter|reset|star cineplex|now showing|coming soon|showtimes|branches|ticket prices|about|contact|browse|home|movies|prices|my tickets|in theatres|view all|skip to content|email us|house|schedule|browse films)$/i;
                                        for (const el of document.querySelectorAll('a, h2, h3, h4, img[alt]')) {
                                            let t = el.tagName === 'IMG' ? (el.getAttribute('alt') || '') : (el.innerText || '');
                                            t = t.split('\\n')[0].trim();
                                            if (t.length >= 2 && t.length <= 80 && !bad.test(t) && !/^\\d+$/.test(t) && !seen.has(t.toLowerCase())) {
                                                // Prefer elements inside movie links or cards
                                                const href = el.getAttribute('href') || (el.closest('a') ? el.closest('a').getAttribute('href') : '') || '';
                                                if (el.tagName === 'IMG' || /movie|film|show|detail/i.test(href) || el.closest('[class*="card"], [class*="movie"], [class*="film"]')) {
                                                    seen.add(t.toLowerCase());
                                                    out.push(t);
                                                }
                                            }
                                        }
                                        return out;
                                    }"""
                                )
                                for t in titles or []:
                                    k = t.lower()
                                    if k not in dom_movies:
                                        dom_movies[k] = {
                                            "title": t,
                                            "category": tab_label,
                                            "release_date": "",
                                            "poster": "",
                                        }
                        except Exception:
                            pass
        finally:
            browser.close()

    # Merge JSON-discovered movies (higher accuracy) with DOM-discovered fallback
    api_movies: dict[str, dict[str, Any]] = {}
    for payload in json_payloads:
        _extract_movies_from_json(payload, api_movies)

    merged_movies = dict(dom_movies)
    merged_movies.update(api_movies)

    # Sort: Coming Soon first, then Now Showing, then alphabetical
    order = {"Coming Soon": 0, "Now Showing": 1, "Listed": 2}
    movie_list = sorted(
        merged_movies.values(),
        key=lambda m: (order.get(m["category"], 9), m["title"].lower()),
    )

    return {
        "pages_html": pages_html,
        "json_blob": json.dumps(json_payloads, ensure_ascii=False),
        "movies": movie_list,
    }


def refresh_catalog(insecure: bool = True) -> dict[str, Any]:
    with STATE_LOCK:
        WATCHER_STATUS["scraping_catalog"] = True
    log_event("INFO", "Refreshing live movie catalog from Star Cineplex...")
    try:
        snap = fetch_rendered_snapshot(insecure=insecure, discover_catalog=True)
        catalog = {
            "updated_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "movies": snap["movies"],
            "branches": list(KNOWN_BRANCHES),
        }
        save_catalog(catalog)
        log_event("INFO", f"Catalog refreshed: found {len(snap['movies'])} movie(s).")
        return catalog
    finally:
        with STATE_LOCK:
            WATCHER_STATUS["scraping_catalog"] = False


# ---------------------------------------------------------------------------
# Notifications (Telegram, Discord, Desktop)
# ---------------------------------------------------------------------------

def send_telegram(message: str) -> bool:
    sec = get_secrets()
    token = sec["telegram_bot_token"]
    chat_id = sec["telegram_chat_id"]
    if not token or not chat_id:
        return False

    api_url = f"https://api.telegram.org/bot{token}/sendMessage"
    payload = json.dumps(
        {"chat_id": chat_id, "text": message[:4000], "disable_web_page_preview": False}
    ).encode("utf-8")
    req = urllib.request.Request(
        api_url, data=payload, headers={"Content-Type": "application/json"}, method="POST"
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return 200 <= resp.status < 300


def send_discord(message: str) -> bool:
    webhook = get_secrets()["discord_webhook_url"]
    if not webhook:
        return False
    payload = json.dumps({"content": message[:1950]}).encode("utf-8")
    req = urllib.request.Request(
        webhook,
        data=payload,
        headers={"Content-Type": "application/json", "User-Agent": USER_AGENT},
        method="POST",
    )
    with urllib.request.urlopen(req, timeout=15) as resp:
        return 200 <= resp.status < 300


def send_desktop_alert(title: str, message: str) -> None:
    system = platform.system()
    short_msg = message.replace("\n", " ")[:220]
    print("\a", end="", flush=True)
    try:
        if system == "Windows":
            import winsound  # type: ignore
            for _ in range(3):
                winsound.Beep(1200, 260)
                time.sleep(0.1)
            safe_title = title.replace("'", "''")
            safe_msg = short_msg.replace("'", "''")
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "$n = New-Object System.Windows.Forms.NotifyIcon; "
                "$n.Icon = [System.Drawing.SystemIcons]::Information; "
                "$n.Visible = $true; "
                f"$n.ShowBalloonTip(8000, '{safe_title}', '{safe_msg}', [System.Windows.Forms.ToolTipIcon]::Info); "
                "Start-Sleep -Seconds 2; $n.Dispose()"
            )
            subprocess.run(["powershell", "-NoProfile", "-Command", ps_script], check=False)
        elif system == "Darwin":
            subprocess.run(
                ["osascript", "-e", f'display notification "{short_msg}" with title "{title}" sound name "Glass"'],
                check=False,
            )
        elif system == "Linux":
            subprocess.run(["notify-send", "-u", "critical", title, short_msg], check=False)
    except Exception:
        pass


def notify_all(title: str, message: str, enable_desktop: bool = True) -> list[str]:
    delivered: list[str] = []
    try:
        if send_telegram(f"{title}\n\n{message}"):
            delivered.append("Telegram")
    except Exception as exc:
        log_event("WARN", f"Telegram failed: {exc}")
    try:
        if send_discord(f"**{title}**\n{message}"):
            delivered.append("Discord")
    except Exception as exc:
        log_event("WARN", f"Discord failed: {exc}")
    if enable_desktop:
        send_desktop_alert(title, message)
        delivered.append("Desktop")
    return delivered


# ---------------------------------------------------------------------------
# Dynamic Watchlist Evaluation Engine
# ---------------------------------------------------------------------------

def _branch_tokens(branch_label: str) -> list[str]:
    """Turn 'Bali Arcade (Chattogram)' into searchable keywords ['bali arcade', 'chattogram']."""
    cleaned = re.sub(r"[()]", " ", branch_label).lower()
    parts = [p.strip() for p in re.split(r"[,/]", branch_label.split("(")[0]) if p.strip()]
    tokens = [p.lower() for p in parts if len(p) >= 3]
    if "bali arcade" in cleaned:
        tokens.extend(["bali arcade", "chattogram", "chittagong"])
    elif "finlay" in cleaned:
        tokens.extend(["finlay", "chattogram", "chittagong"])
    return list(dict.fromkeys(tokens))


def evaluate_watch_item(
    item: dict[str, Any],
    combined_text: str,
    links: list[tuple[str, str]],
    base_url: str,
) -> dict[str, Any]:
    title = item["movie_title"].strip()
    # Match exact title or significant words
    escaped = re.escape(title)
    flexible = re.sub(r"\\s\+", r"\\s+", re.sub(r"\\:", r":?", escaped))
    patterns = [flexible]
    # Also match subtitle after colon if distinct (e.g., "Avengers: Doomsday" -> "Doomsday")
    if ":" in title:
        sub = title.split(":", 1)[1].strip()
        if len(sub) >= 5:
            patterns.append(rf"\b{re.escape(sub)}\b")

    windows: list[str] = []
    for pat in patterns:
        for m in re.finditer(pat, combined_text, flags=re.IGNORECASE):
            start = max(0, m.start() - 180)
            end = min(len(combined_text), m.end() + 260)
            windows.append(combined_text[start:end].replace("\n", " "))
    unique_windows = list(dict.fromkeys(windows))
    movie_found = bool(unique_windows)

    booking_hits: list[str] = []
    coming_soon_only = False
    if movie_found:
        blob = "\n".join(unique_windows)
        booking_hits = [p for p in BOOKING_PATTERNS if re.search(p, blob, re.I)]
        soon_hits = [p for p in COMING_SOON_PATTERNS if re.search(p, blob, re.I)]
        if soon_hits and not booking_hits:
            coming_soon_only = True

    # Matching booking links
    matching_links: list[str] = []
    for link_text, href in links:
        combo = f"{link_text} {href}"
        if any(re.search(pat, combo, re.I) for pat in patterns) and (
            any(re.search(p, combo, re.I) for p in BOOKING_PATTERNS)
            or any(k in href.lower() for k in ("ticket", "book", "show", "seat"))
        ):
            matching_links.append(f"{link_text or 'Book'} -> {urllib.parse.urljoin(base_url, href)}")

    # Branch check
    selected_branches: list[str] = item.get("branches") or []
    matched_branches: list[str] = []
    for br in selected_branches:
        if br.lower() == "any branch":
            matched_branches.append("Any Branch")
            continue
        toks = _branch_tokens(br)
        if any(tok in combined_text.lower() for tok in toks):
            matched_branches.append(br)

    context_blob = "\n".join(unique_windows + matching_links)
    context_hash = hashlib.sha256(context_blob.encode("utf-8")).hexdigest()[:16] if context_blob else ""
    tickets_likely_live = bool(movie_found and (booking_hits or matching_links) and not coming_soon_only)

    return {
        "movie_found": movie_found,
        "tickets_likely_live": tickets_likely_live,
        "coming_soon_only": coming_soon_only,
        "matched_branches": matched_branches,
        "matching_links": matching_links[:5],
        "snippet": unique_windows[0][:240] if unique_windows else "",
        "context_hash": context_hash,
    }


def check_all_watches(
    insecure: bool = True,
    enable_desktop: bool = True,
    verbose: bool = False,
) -> dict[str, Any]:
    items = get_watchlist()
    active_items = [i for i in items if i.get("active", True)]
    if not active_items:
        log_event("INFO", "No active movies in watchlist. Add a movie from the dashboard.")
        return {"checked": 0, "alerts": 0}

    with STATE_LOCK:
        if WATCHER_STATUS["checking_now"]:
            return {"checked": 0, "alerts": 0, "skipped": True}
        WATCHER_STATUS["checking_now"] = True

    alerts_sent = 0
    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    try:
        snap = fetch_rendered_snapshot(insecure=insecure, discover_catalog=True)
        all_text_parts: list[str] = []
        if verbose:
            log_event(
                "INFO",
                f"Scraped {len(snap['pages_html'])} view(s), detected {len(snap['movies'])} movie(s).",
            )
        all_links: list[tuple[str, str]] = []
        for url, html in snap["pages_html"].items():
            parser = VisibleTextExtractor()
            parser.feed(html)
            all_text_parts.append(parser.get_text())
            all_links.extend(parser.links)
        if snap["json_blob"]:
            all_text_parts.append(snap["json_blob"])
        combined_text = "\n".join(all_text_parts)
        if verbose and len(snap["movies"]) == 0:
            preview = " ".join(combined_text.split())[:300]
            log_event("WARN", f"0 movies found. Page preview: {preview or '(empty page)'}")

        for item in items:
            if not item.get("active", True):
                continue
            res = evaluate_watch_item(item, combined_text, all_links, TARGET_URLS[0])
            prev_hash = item.get("context_hash", "")
            already_alerted = item.get("alerted_live", False)

            live_now = res["tickets_likely_live"] and not already_alerted
            section_changed = res["movie_found"] and bool(prev_hash) and res["context_hash"] != prev_hash

            if res["tickets_likely_live"]:
                item["status"] = "live"
            elif res["coming_soon_only"]:
                item["status"] = "coming_soon"
            elif res["movie_found"]:
                item["status"] = "listed"
            else:
                item["status"] = "watching"

            item["last_checked"] = now_str
            item["last_snippet"] = res["snippet"]

            if verbose or live_now or section_changed:
                log_event(
                    "INFO",
                    f"{item['movie_title']} | status={item['status']} | "
                    f"branches={', '.join(item.get('branches') or ['Any'])}",
                )

            if live_now or section_changed:
                reason = (
                    f"Booking/showtime signals detected for {item['movie_title']}!"
                    if live_now
                    else f"{item['movie_title']} listing just CHANGED on Star Cineplex!"
                )
                branches_str = ", ".join(item.get("branches") or ["Any Branch"])
                links_str = "\n".join(res["matching_links"]) if res["matching_links"] else TARGET_URLS[0]
                msg = (
                    f"{reason}\n"
                    f"Movie: {item['movie_title']}\n"
                    f"Target Branch(es): {branches_str}\n"
                    f"Book here: {TARGET_URLS[0]}\n"
                    f"Links:\n{links_str}\n"
                    f"Snippet: {res['snippet'] or 'N/A'}"
                )
                channels = notify_all(
                    f"Ticket Alert: {item['movie_title']}", msg, enable_desktop=enable_desktop
                )
                log_event(
                    "ALERT",
                    f"Sent alert for '{item['movie_title']}' via {', '.join(channels) or 'Console'}",
                )
                alerts_sent += 1
                if live_now:
                    item["alerted_live"] = True

            item["context_hash"] = res["context_hash"]

        save_watchlist(items)
        with STATE_LOCK:
            WATCHER_STATUS["last_run"] = now_str
        return {"checked": len(active_items), "alerts": alerts_sent}
    except Exception as exc:
        log_event("ERROR", f"Check failed: {exc}")
        return {"checked": 0, "alerts": 0, "error": str(exc)}
    finally:
        with STATE_LOCK:
            WATCHER_STATUS["checking_now"] = False


# ---------------------------------------------------------------------------
# Background Polling Thread
# ---------------------------------------------------------------------------

def background_watcher_loop() -> None:
    while not STOP_EVENT.is_set():
        with STATE_LOCK:
            running = WATCHER_STATUS["running"]
            interval = max(60, int(WATCHER_STATUS["interval_seconds"]))
        if running:
            check_all_watches(insecure=True, enable_desktop=True, verbose=True)
            jitter = random.randint(-10, 10)
            wait_sec = max(30, interval + jitter)
            next_ts = datetime.fromtimestamp(time.time() + wait_sec).strftime("%H:%M:%S")
            with STATE_LOCK:
                WATCHER_STATUS["next_run"] = next_ts
            STOP_EVENT.wait(wait_sec)
        else:
            with STATE_LOCK:
                WATCHER_STATUS["next_run"] = None
            STOP_EVENT.wait(1.0)


# ---------------------------------------------------------------------------
# Embedded Modern Web UI (Single-File Zero-Build Dashboard)
# ---------------------------------------------------------------------------

DASHBOARD_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8" />
<meta name="viewport" content="width=device-width, initial-scale=1.0" />
<title>Star Cineplex Dynamic Ticket Alert</title>
<style>
  :root {
    --bg: #0b0f17;
    --panel: #131a26;
    --panel-2: #192233;
    --border: #263247;
    --text: #e6edf7;
    --muted: #8fa1bd;
    --accent: #f43f5e;
    --accent-2: #38bdf8;
    --green: #22c55e;
    --amber: #f59e0b;
  }
  * { box-sizing: border-box; }
  body {
    margin: 0;
    font-family: -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif;
    background: var(--bg);
    color: var(--text);
    line-height: 1.45;
  }
  header {
    display: flex; flex-wrap: wrap; justify-content: space-between; align-items: center;
    gap: 12px; padding: 18px 24px; background: var(--panel); border-bottom: 1px solid var(--border);
  }
  header h1 { margin: 0; font-size: 1.25rem; display: flex; align-items: center; gap: 10px; }
  .pill {
    display: inline-flex; align-items: center; gap: 6px; padding: 4px 10px;
    border-radius: 999px; font-size: 0.78rem; font-weight: 600; background: var(--panel-2); border: 1px solid var(--border);
  }
  .pill.on { color: #86efac; border-color: #166534; background: #052e16; }
  .pill.live { color: #fecdd3; border-color: #9f1239; background: #4c0519; }
  .pill.soon { color: #fde68a; border-color: #92400e; background: #451a03; }
  main {
    max-width: 1280px; margin: 0 auto; padding: 20px 24px;
    display: grid; grid-template-columns: 1.15fr 1fr; gap: 20px;
  }
  @media (max-width: 960px) { main { grid-template-columns: 1fr; } }
  .card {
    background: var(--panel); border: 1px solid var(--border); border-radius: 12px; padding: 18px;
    margin-bottom: 20px;
  }
  .card h2 {
    margin: 0 0 12px 0; font-size: 1.02rem; display: flex; justify-content: space-between; align-items: center;
  }
  .muted { color: var(--muted); font-size: 0.85rem; }
  button {
    cursor: pointer; border: 1px solid var(--border); border-radius: 8px; padding: 8px 14px;
    font-weight: 600; font-size: 0.85rem; background: var(--panel-2); color: var(--text);
    transition: opacity .15s, background .15s;
  }
  button:hover { opacity: 0.9; }
  button:disabled { opacity: 0.45; cursor: not-allowed; }
  button.primary { background: var(--accent); border-color: var(--accent); color: #fff; }
  button.blue { background: #0284c7; border-color: #0284c7; color: #fff; }
  button.green { background: #16a34a; border-color: #16a34a; color: #fff; }
  button.sm { padding: 5px 10px; font-size: 0.78rem; }
  input[type="text"], input[type="password"], select {
    width: 100%; padding: 9px 11px; border-radius: 8px; border: 1px solid var(--border);
    background: var(--bg); color: var(--text); font-size: 0.88rem;
  }
  label { display: block; font-size: 0.8rem; color: var(--muted); margin-bottom: 4px; font-weight: 600; }
  .row { display: flex; gap: 10px; align-items: center; flex-wrap: wrap; }
  .branch-grid { display: flex; flex-wrap: wrap; gap: 7px; margin: 8px 0 14px 0; }
  .branch-chip {
    padding: 5px 10px; border-radius: 999px; font-size: 0.78rem; cursor: pointer;
    border: 1px solid var(--border); background: var(--bg); color: var(--muted); user-select: none;
  }
  .branch-chip.selected { background: #0c4a6e; border-color: var(--accent-2); color: #e0f2fe; font-weight: 600; }
  .movie-grid {
    display: grid; grid-template-columns: repeat(auto-fill, minmax(190px, 1fr)); gap: 10px;
    max-height: 360px; overflow-y: auto; padding-right: 4px;
  }
  .movie-item {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 10px;
    display: flex; flex-direction: column; justify-content: space-between; gap: 8px;
  }
  .movie-title { font-weight: 600; font-size: 0.88rem; }
  .watch-item {
    background: var(--panel-2); border: 1px solid var(--border); border-radius: 10px; padding: 12px;
    margin-bottom: 10px;
  }
  .watch-head { display: flex; justify-content: space-between; align-items: flex-start; gap: 8px; }
  .log-box {
    background: #070a10; border: 1px solid var(--border); border-radius: 8px; padding: 10px;
    max-height: 240px; overflow-y: auto; font-family: ui-monospace, SFMono-Regular, Consolas, monospace;
    font-size: 0.78rem;
  }
  .log-line { padding: 3px 0; border-bottom: 1px solid #141c2b; }
  .lvl-ALERT { color: #fb7185; font-weight: 700; }
  .lvl-ERROR { color: #f87171; }
  .lvl-WARN { color: #fbbf24; }
  .lvl-INFO { color: #93c5fd; }
</style>
</head>
<body>
<header>
  <h1>🎬 Star Cineplex Dynamic Ticket Alert</h1>
  <div class="row">
    <span id="watcherBadge" class="pill">Watcher: Stopped</span>
    <select id="intervalSelect" style="width:auto">
      <option value="120">Every 2 min</option>
      <option value="300" selected>Every 5 min</option>
      <option value="600">Every 10 min</option>
      <option value="900">Every 15 min</option>
    </select>
    <button id="toggleWatcherBtn" class="green" onclick="toggleWatcher()">Start Watcher</button>
    <button id="checkNowBtn" class="blue" onclick="checkNow()">Check Now</button>
  </div>
</header>

<main>
  <!-- Left Column: Live Catalog + Add Watch -->
  <div>
    <div class="card">
      <h2>
        <span>1. Add Movie to Watch</span>
      </h2>
      <div style="margin-bottom:10px">
        <label for="movieInput">Movie Title (pick from catalog below or type any upcoming movie)</label>
        <input id="movieInput" type="text" placeholder="e.g., Avengers: Doomsday" />
      </div>
      <label>Select Star Cineplex Branch(es)</label>
      <div id="branchChips" class="branch-grid"></div>
      <button class="primary" onclick="addWatch()">+ Add to Watchlist</button>
    </div>

    <div class="card">
      <h2>
        <span>2. Live Star Cineplex Movies</span>
        <button id="refreshCatBtn" class="sm blue" onclick="refreshCatalog()">↻ Fetch Live Movies</button>
      </h2>
      <div id="catalogMeta" class="muted" style="margin-bottom:10px">Click "Fetch Live Movies" to pull upcoming &amp; now-showing films from starcineplex.com.</div>
      <div id="movieGrid" class="movie-grid"></div>
    </div>
  </div>

  <!-- Right Column: Watchlist + Telegram + Logs -->
  <div>
    <div class="card">
      <h2>
        <span>Active Watchlist</span>
        <span id="watchCount" class="muted">0 movies</span>
      </h2>
      <div id="watchlistContainer"></div>
    </div>

    <div class="card">
      <h2><span>Telegram / Discord Alerts</span></h2>
      <div style="display:grid; grid-template-columns:1fr 1fr; gap:10px; margin-bottom:10px">
        <div>
          <label>Telegram Bot Token</label>
          <input id="tgToken" type="password" placeholder="9044312689:AAH..." />
        </div>
        <div>
          <label>Telegram Chat ID</label>
          <input id="tgChatId" type="text" placeholder="1227771227" />
        </div>
      </div>
      <div style="margin-bottom:10px">
        <label>Discord Webhook URL (optional)</label>
        <input id="discordUrl" type="text" placeholder="https://discord.com/api/webhooks/..." />
      </div>
      <div class="row">
        <button class="sm" onclick="saveSettings()">Save Credentials</button>
        <button class="sm blue" onclick="testAlert()">Send Test Alert</button>
        <span id="settingsMsg" class="muted"></span>
      </div>
    </div>

    <div class="card">
      <h2><span>Live Activity Log</span></h2>
      <div id="logBox" class="log-box"></div>
    </div>
  </div>
</main>

<script>
let selectedBranches = new Set(["Bali Arcade (Chattogram)"]);
let allBranches = [];

async function api(path, opts={}) {
  const res = await fetch(path, {
    headers: { "Content-Type": "application/json" },
    ...opts
  });
  return res.json();
}

function renderBranches(branches) {
  allBranches = branches;
  const el = document.getElementById("branchChips");
  el.innerHTML = "";
  ["Any Branch", ...branches].forEach(br => {
    const chip = document.createElement("span");
    chip.className = "branch-chip" + (selectedBranches.has(br) ? " selected" : "");
    chip.textContent = br;
    chip.onclick = () => {
      if (br === "Any Branch") {
        selectedBranches = new Set(["Any Branch"]);
      } else {
        selectedBranches.delete("Any Branch");
        if (selectedBranches.has(br)) selectedBranches.delete(br);
        else selectedBranches.add(br);
        if (selectedBranches.size === 0) selectedBranches.add("Any Branch");
      }
      renderBranches(allBranches);
    };
    el.appendChild(chip);
  });
}

function renderCatalog(cat) {
  const meta = document.getElementById("catalogMeta");
  meta.textContent = cat.updated_at
    ? `Last synced: ${cat.updated_at} (${cat.movies.length} movies found)`
    : `Click "Fetch Live Movies" to pull upcoming & now-showing films from starcineplex.com.`;

  const grid = document.getElementById("movieGrid");
  if (!cat.movies || cat.movies.length === 0) {
    grid.innerHTML = '<div class="muted">No cached movies yet. Click "Fetch Live Movies" above.</div>';
    return;
  }
  grid.innerHTML = "";
  cat.movies.forEach(m => {
    const div = document.createElement("div");
    div.className = "movie-item";
    const badgeClass = m.category === "Coming Soon" ? "soon" : (m.category === "Now Showing" ? "on" : "");
    div.innerHTML = `
      <div>
        <span class="pill ${badgeClass}" style="margin-bottom:6px">${escapeHtml(m.category)}</span>
        <div class="movie-title">${escapeHtml(m.title)}</div>
        ${m.release_date ? `<div class="muted" style="margin-top:3px">${escapeHtml(m.release_date)}</div>` : ""}
      </div>
      <button class="sm primary" onclick="pickMovie('${escapeAttr(m.title)}')">Select to Watch</button>
    `;
    grid.appendChild(div);
  });
}

function pickMovie(title) {
  document.getElementById("movieInput").value = title;
  document.getElementById("movieInput").focus();
  window.scrollTo({ top: 0, behavior: "smooth" });
}

function renderWatchlist(items) {
  document.getElementById("watchCount").textContent = `${items.length} movie(s)`;
  const el = document.getElementById("watchlistContainer");
  if (!items.length) {
    el.innerHTML = '<div class="muted">Your watchlist is empty. Select a movie on the left to start tracking.</div>';
    return;
  }
  el.innerHTML = "";
  items.forEach(item => {
    const badgeMap = {
      live: ["TICKETS LIVE!", "live"],
      coming_soon: ["Coming Soon", "soon"],
      listed: ["Listed (Watching)", "on"],
      watching: ["Watching", ""],
    };
    const [label, cls] = item.active ? (badgeMap[item.status] || ["Watching", ""]) : ["Paused", ""];
    const div = document.createElement("div");
    div.className = "watch-item";
    div.innerHTML = `
      <div class="watch-head">
        <div>
          <div style="font-weight:700; font-size:0.95rem">${escapeHtml(item.movie_title)}</div>
          <div class="muted">Branches: ${escapeHtml((item.branches || ["Any Branch"]).join(", "))}</div>
          <div class="muted" style="font-size:0.76rem">Last checked: ${escapeHtml(item.last_checked || "Never")}</div>
        </div>
        <span class="pill ${cls}">${label}</span>
      </div>
      <div class="row" style="margin-top:10px">
        <button class="sm" onclick="toggleItem('${item.id}', ${!item.active})">${item.active ? "Pause" : "Resume"}</button>
        <button class="sm" onclick="resetItem('${item.id}')">Reset Alert</button>
        <button class="sm" style="color:#fda4af" onclick="deleteItem('${item.id}')">Remove</button>
      </div>
    `;
    el.appendChild(div);
  });
}

function renderStatus(st, logs) {
  const badge = document.getElementById("watcherBadge");
  const btn = document.getElementById("toggleWatcherBtn");
  if (st.running) {
    badge.className = "pill on";
    badge.textContent = st.checking_now
      ? "Watcher: Checking now..."
      : `Watcher: ON (next ~${st.next_run || "soon"})`;
    btn.textContent = "Stop Watcher";
    btn.className = "primary";
  } else {
    badge.className = "pill";
    badge.textContent = st.checking_now ? "Checking now..." : "Watcher: Stopped";
    btn.textContent = "Start Watcher";
    btn.className = "green";
  }
  document.getElementById("intervalSelect").value = String(st.interval_seconds || 300);
  document.getElementById("checkNowBtn").disabled = !!st.checking_now;
  document.getElementById("refreshCatBtn").disabled = !!st.scraping_catalog;
  document.getElementById("refreshCatBtn").textContent = st.scraping_catalog ? "Fetching..." : "↻ Fetch Live Movies";

  const logBox = document.getElementById("logBox");
  logBox.innerHTML = (logs || []).map(l =>
    `<div class="log-line"><span class="muted">[${escapeHtml(l.time)}]</span> <span class="lvl-${l.level}">[${l.level}]</span> ${escapeHtml(l.message)}</div>`
  ).join("");
}

async function loadState() {
  const data = await api("/api/state");
  if (!allBranches.length) renderBranches(data.catalog.branches || []);
  renderCatalog(data.catalog);
  renderWatchlist(data.watchlist);
  renderStatus(data.status, data.logs);
}

async function loadSettings() {
  const s = await api("/api/settings");
  document.getElementById("tgToken").value = s.telegram_bot_token || "";
  document.getElementById("tgChatId").value = s.telegram_chat_id || "";
  document.getElementById("discordUrl").value = s.discord_webhook_url || "";
}

async function addWatch() {
  const movie = document.getElementById("movieInput").value.trim();
  if (!movie) return alert("Enter or select a movie title first.");
  await api("/api/watchlist", {
    method: "POST",
    body: JSON.stringify({ movie_title: movie, branches: Array.from(selectedBranches) })
  });
  document.getElementById("movieInput").value = "";
  await loadState();
}

async function toggleItem(id, active) {
  await api("/api/watchlist/toggle", { method: "POST", body: JSON.stringify({ id, active }) });
  await loadState();
}

async function resetItem(id) {
  await api("/api/watchlist/reset", { method: "POST", body: JSON.stringify({ id }) });
  await loadState();
}

async function deleteItem(id) {
  await api("/api/watchlist/delete", { method: "POST", body: JSON.stringify({ id }) });
  await loadState();
}

async function refreshCatalog() {
  document.getElementById("refreshCatBtn").disabled = true;
  document.getElementById("refreshCatBtn").textContent = "Fetching...";
  await api("/api/catalog/refresh", { method: "POST" });
  await loadState();
}

async function toggleWatcher() {
  const interval_seconds = Number(document.getElementById("intervalSelect").value);
  await api("/api/watcher/toggle", { method: "POST", body: JSON.stringify({ interval_seconds }) });
  await loadState();
}

async function checkNow() {
  await api("/api/watcher/check-now", { method: "POST" });
  await loadState();
}

async function saveSettings() {
  await api("/api/settings", {
    method: "POST",
    body: JSON.stringify({
      telegram_bot_token: document.getElementById("tgToken").value,
      telegram_chat_id: document.getElementById("tgChatId").value,
      discord_webhook_url: document.getElementById("discordUrl").value,
    })
  });
  document.getElementById("settingsMsg").textContent = "Saved!";
  setTimeout(() => document.getElementById("settingsMsg").textContent = "", 2500);
}

async function testAlert() {
  await saveSettings();
  const r = await api("/api/settings/test", { method: "POST" });
  document.getElementById("settingsMsg").textContent = "Sent via: " + (r.channels.join(", ") || "None");
}

function escapeHtml(s) {
  return String(s || "").replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
}
function escapeAttr(s) {
  return String(s || "").replace(/\\/g, "\\\\").replace(/'/g, "\\'");
}

loadSettings();
loadState();
setInterval(loadState, 4000);
</script>
</body>
</html>
"""


# ---------------------------------------------------------------------------
# Local HTTP Server
# ---------------------------------------------------------------------------

class AlertRequestHandler(BaseHTTPRequestHandler):
    def log_message(self, format: str, *args: Any) -> None:
        pass  # Silence noisy default HTTP access logs

    def _send_json(self, payload: Any, status: int = 200) -> None:
        raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(raw)))
        self.end_headers()
        self.wfile.write(raw)

    def _read_json(self) -> dict[str, Any]:
        length = int(self.headers.get("Content-Length", "0") or "0")
        if length <= 0:
            return {}
        return json.loads(self.rfile.read(length).decode("utf-8"))

    def do_GET(self) -> None:
        if self.path in ("/", "/index.html"):
            body = DASHBOARD_HTML.encode("utf-8")
            self.send_response(HTTPStatus.OK)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        elif self.path == "/api/state":
            with STATE_LOCK:
                st = dict(WATCHER_STATUS)
                logs = list(ACTIVITY_LOG[:60])
            self._send_json({
                "catalog": get_catalog(),
                "watchlist": get_watchlist(),
                "status": st,
                "logs": logs,
            })
        elif self.path == "/api/settings":
            self._send_json(get_secrets())
        else:
            self._send_json({"error": "Not found"}, 404)

    def do_POST(self) -> None:
        body = self._read_json()

        if self.path == "/api/watchlist":
            title = (body.get("movie_title") or "").strip()
            branches = body.get("branches") or ["Any Branch"]
            if not title:
                self._send_json({"error": "movie_title required"}, 400)
                return
            items = get_watchlist()
            items.append({
                "id": uuid.uuid4().hex[:8],
                "movie_title": title,
                "branches": branches,
                "active": True,
                "status": "watching",
                "context_hash": "",
                "alerted_live": False,
                "last_checked": None,
                "last_snippet": "",
            })
            save_watchlist(items)
            log_event("INFO", f"Added '{title}' ({', '.join(branches)}) to watchlist.")
            self._send_json({"ok": True})

        elif self.path == "/api/watchlist/toggle":
            items = get_watchlist()
            for i in items:
                if i["id"] == body.get("id"):
                    i["active"] = bool(body.get("active", True))
            save_watchlist(items)
            self._send_json({"ok": True})

        elif self.path == "/api/watchlist/reset":
            items = get_watchlist()
            for i in items:
                if i["id"] == body.get("id"):
                    i["context_hash"] = ""
                    i["alerted_live"] = False
                    i["status"] = "watching"
            save_watchlist(items)
            self._send_json({"ok": True})

        elif self.path == "/api/watchlist/delete":
            items = [i for i in get_watchlist() if i["id"] != body.get("id")]
            save_watchlist(items)
            self._send_json({"ok": True})

        elif self.path == "/api/catalog/refresh":
            def _bg() -> None:
                try:
                    refresh_catalog(insecure=True)
                except Exception as exc:
                    log_event("ERROR", f"Catalog refresh failed: {exc}")
            threading.Thread(target=_bg, daemon=True).start()
            self._send_json({"ok": True})

        elif self.path == "/api/watcher/toggle":
            with STATE_LOCK:
                if body.get("interval_seconds"):
                    WATCHER_STATUS["interval_seconds"] = max(60, int(body["interval_seconds"]))
                WATCHER_STATUS["running"] = not WATCHER_STATUS["running"]
                running = WATCHER_STATUS["running"]
            log_event("INFO", f"Background watcher {'STARTED' if running else 'STOPPED'}.")
            self._send_json({"ok": True, "running": running})

        elif self.path == "/api/watcher/check-now":
            threading.Thread(
                target=check_all_watches,
                kwargs={"insecure": True, "enable_desktop": True, "verbose": True},
                daemon=True,
            ).start()
            self._send_json({"ok": True})

        elif self.path == "/api/settings":
            save_secrets(
                body.get("telegram_bot_token", ""),
                body.get("telegram_chat_id", ""),
                body.get("discord_webhook_url", ""),
            )
            log_event("INFO", "Updated notification credentials.")
            self._send_json({"ok": True})

        elif self.path == "/api/settings/test":
            channels = notify_all(
                "Test Alert — Star Cineplex Dynamic Watcher",
                "Your dynamic movie ticket alert system is connected and working!",
                enable_desktop=True,
            )
            log_event("INFO", f"Test alert sent via: {', '.join(channels) or 'None'}")
            self._send_json({"ok": True, "channels": channels})

        else:
            self._send_json({"error": "Not found"}, 404)


# ---------------------------------------------------------------------------
# Entrypoint
# ---------------------------------------------------------------------------

def seed_default_watchlist_if_empty() -> None:
    if not WATCHLIST_FILE.exists():
        save_watchlist([
            {
                "id": "doomsday",
                "movie_title": "Avengers: Doomsday",
                "branches": ["Bali Arcade (Chattogram)"],
                "active": True,
                "status": "watching",
                "context_hash": "",
                "alerted_live": False,
                "last_checked": None,
                "last_snippet": "",
            }
        ])


def main() -> int:
    parser = argparse.ArgumentParser(description="Star Cineplex Dynamic Ticket Alert System")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="Web UI port (default: 5050)")
    parser.add_argument("--once", action="store_true", help="Run a single headless check (GitHub Actions / cron)")
    parser.add_argument("--no-browser-open", action="store_true", help="Do not auto-open the web UI in your browser")
    parser.add_argument("--verbose", action="store_true", help="Verbose logging in --once mode")
    args = parser.parse_args()

    seed_default_watchlist_if_empty()

    if args.once:
        check_all_watches(insecure=True, enable_desktop=False, verbose=True)
        return 0

    worker = threading.Thread(target=background_watcher_loop, daemon=True)
    worker.start()

    url = f"http://127.0.0.1:{args.port}"
    server = ThreadingHTTPServer(("127.0.0.1", args.port), AlertRequestHandler)
    log_event("INFO", f"Dashboard running at {url} (Press Ctrl+C to stop)")

    if not args.no_browser_open:
        threading.Timer(0.8, lambda: webbrowser.open(url)).start()

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        STOP_EVENT.set()
        server.shutdown()
        log_event("INFO", "Shut down cleanly.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())