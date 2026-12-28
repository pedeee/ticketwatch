#!/usr/bin/env python3
"""
ticketwatch_v2.py — High-performance monitor for Ticketweb event pages.

Features
────────
• Batch processing system (handles 281 URLs across 5 batches)
• Intelligent rate limiting to avoid IP blocks
• Enhanced anti-bot protection for GitHub Actions
• Batched notifications (summarizes changes, reduces spam)
• Single health check when no changes occur
• Robust error handling with retries
• Progress reporting and execution metrics
• Cloudflare-aware fallback when needed

Configuration
─────────────
• Conservative settings for GitHub Actions to avoid IP blocking
• MAX_CONCURRENT = 3 (GitHub Actions) / 20 (local)
• REQUEST_DELAY = 3.0s (GitHub Actions) / 0.1s (local)
• BATCH_SIZE = 10 changes per notification batch
"""

import json, os, re, sys, requests, random
import asyncio, time
from typing import Dict, Any, List, Tuple, Optional
from bs4 import BeautifulSoup
from subprocess import run, DEVNULL
from dateutil import parser as dtparse, tz
import datetime as dt
from dataclasses import dataclass
from playwright.async_api import async_playwright

# Use the user's Playwright browser cache when running in environments (e.g. Cursor)
# that set PLAYWRIGHT_BROWSERS_PATH to a sandbox path where browsers aren't installed.
_user_playwright_cache = os.path.expanduser("~/Library/Caches/ms-playwright")
if os.path.exists(_user_playwright_cache):
    os.environ["PLAYWRIGHT_BROWSERS_PATH"] = _user_playwright_cache

# ─── Files & constants ────────────────────────────────────────────────────
# Batch system: each batch file has its own state and failed URLs tracking
if len(sys.argv) > 1 and sys.argv[1]:
    URL_FILE = sys.argv[1]  # e.g. url_batches/batch1.txt
    STATE_FILE = f"{URL_FILE}.state.json"
    FAILED_URLS_FILE = f"{URL_FILE}.failed.json"
else:
    # Fallback for local testing (not used in production)
    URL_FILE = "urls.txt"
    STATE_FILE = "state.json"
    FAILED_URLS_FILE = "failed_urls.json"

# ─── Configuration ────────────────────────────────────────────────────────
# ─── Enhanced headers for GitHub Actions ─────────────────────────────────
def get_enhanced_headers():
    """Get enhanced headers that work better in GitHub Actions"""
    return {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36",
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,image/apng,*/*;q=0.8,application/signed-exchange;v=b3;q=0.7",
        "Accept-Language": "en-US,en;q=0.9",
        "Accept-Encoding": "gzip, deflate, br",
        "DNT": "1",
        "Connection": "keep-alive",
        "Upgrade-Insecure-Requests": "1",
        "Sec-Fetch-Dest": "document",
        "Sec-Fetch-Mode": "navigate",
        "Sec-Fetch-Site": "none",
        "Sec-Fetch-User": "?1",
        "Cache-Control": "max-age=0",
        "sec-ch-ua": '"Not_A Brand";v="8", "Chromium";v="120", "Google Chrome";v="120"',
        "sec-ch-ua-mobile": "?0",
        "sec-ch-ua-platform": '"Windows"'
    }

HEADERS = get_enhanced_headers()
PRICE_SELECTOR  = "lowest"           # or "highest"
EXCLUDE_HINTS   = ("fee", "fees", "service", "processing")

# Playwright settings - enhanced anti-bot evasion
IS_GITHUB_ACTIONS = os.getenv("GITHUB_ACTIONS") == "true"
if IS_GITHUB_ACTIONS:
    # Ultra-conservative anti-bot evasion settings
    MAX_CONCURRENT  = 1              # Process 1 URL at a time (most human-like)
    REQUEST_DELAY   = 10.0           # 10 second delay between requests
    RETRY_ATTEMPTS  = 2              # 2 retries for reliability
else:
    MAX_CONCURRENT  = 3              # Moderate concurrency (worked best)
    REQUEST_DELAY   = 1.0            # Base 1s + random 0-2s = 1-3s per request  
    RETRY_ATTEMPTS  = 1              # No retries

BATCH_SIZE      = 10                 # changes per notification batch
DEBUG_DATE      = False              # detailed date parsing debug

@dataclass
class Change:
    """Represents a detected change in event status"""
    title: str
    old_status: str
    new_status: str
    url: str
    event_dt: Optional[str] = None

# ─── Simple HTTP session ───────────────────────────────────────────────────

# ─── Telegram credentials (set as repo Secrets) ───────────────────────────
TG_TOKEN = os.getenv("TG_TOKEN")
TG_CHAT  = os.getenv("TG_CHAT")

# ─── Helpers ──────────────────────────────────────────────────────────────
def fmt(s: Dict[str, Any]) -> str:
    if s.get("soldout"):
        return "SOLD OUT"
    if s.get("price") is not None:
        return f"${s['price']:.2f}"
    return "unknown"

# ─── Ticket types, tiers & purchase limits (embedded page data) ───────────
# TicketWeb event pages embed the full ticket setup as JSON: the order limit shown on
# the page ("Order Limited to N Tickets"), each ticket type (General Admission, Balcony,
# VIP…), each price tier inside it (GA1, Tier 2, Early Bird…), whether each is sold out,
# and the quantity the page will actually let you select for it.
TICKET_KEYS = ("ticket_type", "available_ticket_types", "tickets", "purchase_limit",
               "limit_alerts", "ticket_data_ok")
# Bookkeeping about where `price` came from; like TICKET_KEYS, not a change in itself.
PRICE_META_KEYS = ("legacy_price", "price_source")

def _next_payload(html: str) -> str:
    """Concatenate the page's embedded data chunks into one string."""
    chunks = []
    for m in re.finditer(r'self\.__next_f\.push\(\[1,("(?:[^"\\]|\\.)*")\]\)', html):
        try:
            chunks.append(json.loads(m.group(1)))
        except Exception:
            pass
    return "".join(chunks)

def _balanced_json(s: str, start: int) -> Optional[str]:
    """Return the balanced {...} / [...] starting at s[start], or None."""
    depth = 0
    in_str = False
    esc = False
    for j in range(start, len(s)):
        c = s[j]
        if in_str:
            if esc:
                esc = False
            elif c == '\\':
                esc = True
            elif c == '"':
                in_str = False
        elif c == '"':
            in_str = True
        elif c in '{[':
            depth += 1
        elif c in '}]':
            depth -= 1
            if depth == 0:
                return s[start:j + 1]
    return None

def _embedded_object(payload: str, key: str) -> Optional[Dict[str, Any]]:
    """Find `"key":{...}` in the embedded data and parse it."""
    for m in re.finditer(r'"%s":\{' % re.escape(key), payload):
        blob = _balanced_json(payload, m.end() - 1)
        if blob:
            try:
                obj = json.loads(blob)
                if isinstance(obj, dict):
                    return obj
            except Exception:
                continue
    return None

def _ticket_label(section_name: Optional[str], tier_name: Optional[str]) -> str:
    """'General Admission – GA2'; just the section name when the tier repeats it."""
    section_name = " ".join((section_name or "").split())
    tier_name = " ".join((tier_name or "").split())
    if not tier_name or tier_name.lower() == section_name.lower():
        return section_name or "Unknown"
    if not section_name:
        return tier_name
    return f"{section_name} – {tier_name}"

def _parse_event_dt(date_str: str, html: str):
    """Parse a show time into UTC without using this computer's timezone.

    A time with no timezone used to be read as local time, so the same show was stored
    4 hours differently on the laptop than on GitHub, and every event looked changed.
    """
    parsed = dtparse.parse(date_str)
    if parsed.tzinfo is not None:
        return parsed.astimezone(tz.tzutc())
    payload = _next_payload(html)
    details = _embedded_object(payload, "eventDetails") if payload else None
    start = (details or {}).get("startTime")
    if start:
        zoned = dtparse.parse(start)
        if zoned.tzinfo is not None:
            return zoned.astimezone(tz.tzutc())
    # No timezone anywhere. Keep the clock time as written so every machine stores the same value.
    return parsed.replace(tzinfo=tz.tzutc())

def _prices_differ(old_price, new_price) -> bool:
    if old_price is None and new_price is None:
        return False
    if old_price is None or new_price is None:
        return True
    return abs(float(old_price) - float(new_price)) >= 0.01

def status_changed(old: Dict[str, Any], now: Dict[str, Any]) -> bool:
    """True only when the alert-worthy status changed: sold out, or the price by a cent or more.

    A rewritten show time, title, or identical price must not count. Those rewrites are what
    turned every event into a price-change alert on the first GitHub scan.
    """
    if bool(old.get("soldout")) != bool(now.get("soldout")):
        return True
    return _prices_differ(old.get("price"), now.get("price"))

def _as_int(v) -> Optional[int]:
    try:
        return int(v)
    except (TypeError, ValueError):
        return None

def extract_ticket_data(html: str) -> Dict[str, Any]:
    """Read ticket types, tiers and purchase limits from the page's embedded data.

    Returns the TICKET_KEYS fields. `ticket_data_ok` is False when the page had no ticket
    data at all (blocked page, layout change), as opposed to an event with nothing listed.
    """
    empty = {"ticket_type": None, "available_ticket_types": [], "tickets": None,
             "purchase_limit": None, "limit_alerts": [], "ticket_data_ok": False}
    try:
        payload = _next_payload(html)
        if not payload:
            return empty
        details = _embedded_object(payload, "eventDetails")
        sections_obj = _embedded_object(payload, "eventSections")
        if details is None and sections_obj is None:
            return empty

        page_limit = _as_int((details or {}).get("purchaseLimit"))
        sections = (sections_obj or {}).get("sections") or []
        sections = sorted(sections, key=lambda s: (s.get("displayOrder") is None, s.get("displayOrder") or 0))

        tickets: List[Dict[str, Any]] = []
        for sec in sections:
            sec_name = sec.get("name")
            sec_soldout = bool(sec.get("isSoldOut"))
            prices = sec.get("prices") or []
            if not prices:
                # Ticket type listed with no price tiers (e.g. a sold-out Balcony)
                tickets.append({
                    "label": _ticket_label(sec_name, None), "section": sec_name, "tier": None,
                    "price": None, "soldout": True if sec_soldout else None,
                    "selectable": None, "configured_max": None,
                    "availability": sec.get("ismAvailability"),
                })
                continue
            for p in prices:
                selectable = _as_int(p.get("purcahseLimit"))  # (sic) TicketWeb's own spelling
                if selectable is None:
                    selectable = _as_int(p.get("purchaseLimit"))
                try:
                    price_val = float(p.get("price")) if p.get("price") not in (None, "") else None
                except (TypeError, ValueError):
                    price_val = None
                tickets.append({
                    "label": _ticket_label(sec_name, p.get("name")), "section": sec_name, "tier": p.get("name"),
                    "price": price_val,
                    "soldout": bool(p.get("isSoldOut")) or sec_soldout or selectable == 0,
                    "selectable": selectable,
                    "configured_max": _as_int(p.get("maxPurchaseLimit")),
                    "availability": sec.get("ismAvailability"),
                })

        available = [t for t in tickets if t["soldout"] is False]
        available_labels: List[str] = []
        for t in available:
            if t["label"] not in available_labels:
                available_labels.append(t["label"])

        # A ticket you can't select the full page limit of → needs a manual look.
        limit_alerts = []
        if page_limit:
            for position, t in enumerate(available):
                sel = t["selectable"]
                if sel is not None and 0 < sel < page_limit:
                    cmax = t["configured_max"]
                    limit_alerts.append({
                        "ticket": t["label"],
                        "selectable": sel,
                        "page_limit": page_limit,
                        "configured_max": cmax,
                        # low_stock: page would normally allow more of this ticket than it does now.
                        # type_cap: this ticket type is simply set up with a smaller cap than the order limit.
                        "reason": "low_stock" if (cmax is None or sel < cmax) else "type_cap",
                        "position": position,   # which quantity stepper on the page (0 = first)
                        "stepper_max": None,    # filled in by verify_limit_alerts()
                    })

        return {
            "ticket_type": available_labels[0] if available_labels else None,
            "available_ticket_types": available_labels,
            "tickets": tickets,
            "purchase_limit": page_limit,
            "limit_alerts": limit_alerts,
            "ticket_data_ok": True,
        }
    except Exception:
        return empty

def without_ticket_fields(s: Dict[str, Any]) -> Dict[str, Any]:
    """State entry minus ticket-tracking fields (used so they don't count as price/status changes)."""
    return {k: v for k, v in s.items() if k not in TICKET_KEYS and k not in PRICE_META_KEYS}

def is_price_source_correction(old: Dict[str, Any], now: Dict[str, Any]) -> bool:
    """True when a price differs only because this is the first scan using page-data prices.

    The old text-based reader still runs (`legacy_price`). If it reads the same value that
    was stored last time, nothing really changed on the page — the stored number is just
    being corrected — so it must not be reported as a price rise or drop.
    """
    return (
        old.get("price_source") not in ("page_data", "page_data_carried")
        and now.get("price_source") == "page_data"
        and old.get("price") is not None
        and now.get("price") != old.get("price")
        and now.get("legacy_price") == old.get("price")
    )

def carry_forward_ticket_fields(new: Dict[str, Any], old: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """If this fetch had no ticket data, keep the last known ticket fields.

    Otherwise a blocked/odd page would wipe the baseline and the next real change would go unreported.
    `ticket_data_ok` stays False so the scan can still count the page as unreadable.
    """
    if new.get("ticket_data_ok") or not old or old.get("tickets") is None:
        return new
    for k in TICKET_KEYS:
        if k != "ticket_data_ok" and k in old:
            new[k] = old[k]
    # Same idea for the price: a real page that merely lacks ticket data would otherwise fall
    # back to the old text-based reader and show a false price change. (Blocked pages have no
    # price at all and are left alone so the rescan still picks them up.)
    if (old.get("price_source") in ("page_data", "page_data_carried")
            and old.get("price") is not None
            and new.get("price") is not None and not new.get("soldout")):
        new["price"] = old["price"]
        new["price_source"] = "page_data_carried"
    return new

def describe_ticket_type_change(old: Dict[str, Any], now: Dict[str, Any]) -> Optional[str]:
    """Describe a change in which ticket types / tiers are available since the last scan.

    Returns None when there is nothing to report: no baseline yet, nothing changed, or the
    event is sold out on either side (that is already covered by the sold-out report).
    """
    if old.get("tickets") is None:
        return None  # first time we record ticket types for this event — baseline only
    if old.get("soldout") or now.get("soldout"):
        return None
    old_types = old.get("available_ticket_types") or []
    new_types = now.get("available_ticket_types") or []
    if not old_types:
        return None
    old_type, new_type = old.get("ticket_type"), now.get("ticket_type")
    if set(old_types) == set(new_types) and old_type == new_type:
        return None

    listed_now = {t.get("label"): t for t in (now.get("tickets") or [])}
    parts = []
    if old_type != new_type:
        parts.append(f"{old_type} → {new_type or 'nothing available'}")
    gone = [t for t in old_types if t not in new_types]
    added = [t for t in new_types if t not in old_types]
    if gone:
        gone_desc = [
            f"{t} ({'sold out' if listed_now.get(t, {}).get('soldout') else 'no longer listed'})"
            for t in gone
        ]
        parts.append("no longer available: " + ", ".join(gone_desc))
    if added:
        parts.append("now available: " + ", ".join(added))
    if new_types and not added:
        parts.append("left on sale: " + ", ".join(new_types))
    return " | ".join(parts)

# ─── Changes per ticket type (GA, GA PLUS, Sunset VIP… on the same event) ───
def _norm_words(text: Optional[str]) -> str:
    """'GA - Tier 2' → 'ga', 'GA+ - Tier 1' → 'ga+', 'Tier 3 (Full Price)' → 'full price'."""
    t = (text or "").lower()
    t = re.sub(r"\b(tier|phase|round|release|wave)\b", " ", t)
    t = re.sub(r"\d+", " ", t)
    t = re.sub(r"[^a-z+]+", " ", t)
    return " ".join(t.split())

def _type_key(t: Dict[str, Any]) -> Tuple[str, str]:
    """Same ticket type across scans even when its price tier moves (Tier 2 → Tier 3)."""
    return (_norm_words(t.get("section") or t.get("label")), _norm_words(t.get("tier")))

def _on_sale(t: Dict[str, Any]) -> bool:
    return t.get("soldout") is False

def ticket_type_count(s: Dict[str, Any]) -> int:
    return len({_type_key(t) for t in (s.get("tickets") or [])})

def is_multi_type(old: Dict[str, Any], now: Dict[str, Any]) -> bool:
    """Event sells more than one kind of ticket (e.g. GA, GA PLUS and Sunset VIP)."""
    keys = {_type_key(t) for t in (old.get("tickets") or []) + (now.get("tickets") or [])}
    return len(keys) >= 2

def _type_name(t: Dict[str, Any], tickets: List[Dict[str, Any]]) -> str:
    """The ticket type's section name, or the full label when two types share a section."""
    sec = " ".join((t.get("section") or "").split())
    if sec and sum(1 for x in tickets if (x.get("section") or "").strip() == (t.get("section") or "").strip()) == 1:
        return sec
    return t.get("label") or sec or "Ticket"

def on_sale_summary(now: Dict[str, Any]) -> List[Dict[str, Any]]:
    tickets = now.get("tickets") or []
    return [{"type": _type_name(t, tickets), "price": t.get("price")}
            for t in tickets if _on_sale(t)]

def _section(t: Dict[str, Any]) -> str:
    return " ".join((t.get("section") or t.get("label") or "").split()).lower()

def _is_free(t: Dict[str, Any]) -> bool:
    return t.get("price") is not None and float(t.get("price") or 0) == 0

def sold_out_sections(s: Dict[str, Any]) -> List[str]:
    """Ticket types (sections) with nothing left on a show that still has other tickets on sale.

    Free RSVPs don't count, the same as for a whole show. A closed tier inside a section that
    still sells a later tier (Early Bird gone, ADV on sale) is not a sold-out ticket type.
    """
    tickets = s.get("tickets") or []
    if s.get("soldout") or not any(_on_sale(t) for t in tickets) or not is_multi_type(s, s):
        return []
    out, seen = [], set()
    for t in tickets:
        sec = _section(t)
        if sec in seen:
            continue
        seen.add(sec)
        group = [x for x in tickets if _section(x) == sec]
        if all(x.get("soldout") is True for x in group) and not all(_is_free(x) for x in group):
            out.append(" ".join((t.get("section") or t.get("label") or "Ticket").split()))
    return out

def describe_section_changes(old: Dict[str, Any], now: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Every change to each ticket type of a multi-type event since the last scan.

    Kinds: soldout, back, price, tier (new tier, same price), added, removed.
    Returns [] when there is no baseline, the event has one ticket type (the headline
    price and tier reports cover those), or the whole event sold out / came back
    (the event-level sold-out report covers that).
    """
    old_t, new_t = old.get("tickets"), now.get("tickets")
    if old_t is None or new_t is None or not is_multi_type(old, now):
        return []
    if old.get("soldout") or now.get("soldout"):
        return []

    def by_key(tickets):
        out: Dict[Tuple[str, str], Dict[str, Any]] = {}
        for t in tickets:
            k = _type_key(t)
            # Several tiers of one type listed at once (Tier 1 sold out, Tier 2 on sale): use the live one.
            if k not in out or (not _on_sale(out[k]) and _on_sale(t)):
                out[k] = t
        return out

    om, nm = by_key(old_t), by_key(new_t)
    pairs = [(om[k], nm[k]) for k in om if k in nm]
    lone_old = [om[k] for k in om if k not in nm]
    lone_new = [nm[k] for k in nm if k not in om]
    # A tier renamed inside the same section (Early Bird → ADV) is still the same ticket type.
    for o in list(lone_old):
        same_sec_old = [x for x in lone_old if _type_key(x)[0] == _type_key(o)[0]]
        same_sec_new = [x for x in lone_new if _type_key(x)[0] == _type_key(o)[0]]
        if len(same_sec_old) == 1 and len(same_sec_new) == 1:
            pairs.append((o, same_sec_new[0]))
            lone_old.remove(o)
            lone_new.remove(same_sec_new[0])

    # A tier that closed while its section moved on (GA Tier 1 sold out, Tier 2 on sale) is a
    # price/tier change, not a sold-out ticket type.
    for i, (o, n) in enumerate(list(pairs)):
        if _on_sale(o) and not _on_sale(n):
            sec = _section(n)
            nxt = [x for x in lone_new if _section(x) == sec and _on_sale(x)]
            if nxt:
                pairs[i] = (o, nxt[0])
                lone_new.remove(nxt[0])
            elif any(_section(x) == sec and _on_sale(x) for x in new_t):
                pairs[i] = None
    pairs = [pr for pr in pairs if pr]

    changes: List[Dict[str, Any]] = []
    for o, n in pairs:
        item = {"type": _type_name(n, new_t), "old_price": o.get("price"), "new_price": n.get("price"),
                "old_tier": o.get("tier"), "new_tier": n.get("tier")}
        if _on_sale(o) and not _on_sale(n):
            if not _is_free(o):
                changes.append({**item, "kind": "soldout"})
        elif not _on_sale(o) and _on_sale(n):
            changes.append({**item, "kind": "back"})
        elif _on_sale(o) and _on_sale(n):
            if _prices_differ(o.get("price"), n.get("price")):
                changes.append({**item, "kind": "price"})
            elif (o.get("label") or "") != (n.get("label") or ""):
                changes.append({**item, "kind": "tier"})
    for n in lone_new:
        if _on_sale(n):
            changes.append({"kind": "added", "type": _type_name(n, new_t), "new_price": n.get("price"),
                            "new_tier": n.get("tier")})
    for o in lone_old:
        if _on_sale(o):
            changes.append({"kind": "removed", "type": _type_name(o, old_t), "old_price": o.get("price"),
                            "old_tier": o.get("tier")})
    return changes

def limit_alert_status(old: Dict[str, Any], alert: Dict[str, Any]) -> str:
    """NEW / CHANGED (was n) / STILL, compared with the alerts stored from the last scan."""
    prev = [a for a in (old.get("limit_alerts") or []) if a.get("ticket") == alert.get("ticket")]
    if not prev:
        return "NEW"
    if prev[0].get("selectable") != alert.get("selectable"):
        return f"CHANGED (was {prev[0].get('selectable')})"
    return "STILL"

def describe_limit_alert(alert: Dict[str, Any]) -> str:
    sel, limit, cmax = alert.get("selectable"), alert.get("page_limit"), alert.get("configured_max")
    text = f"{alert.get('ticket')}: can only select {sel}, page says limit {limit}"
    if alert.get("reason") == "type_cap":
        text += f" (this ticket type is set up with a cap of {cmax})"
    stepper = alert.get("stepper_max")
    if stepper is None:
        text += " — from page data, not confirmed on the + button"
    elif stepper == sel:
        text += f" — confirmed on the page, + stops at {stepper}"
    else:
        text += f" — but the + button stopped at {stepper}"
    return text

async def verify_limit_alerts(page, event_data: Dict[str, Any]) -> None:
    """Confirm limit alerts on the live page by pressing '+' until it stops.

    Only the on-page quantity stepper is touched (and put back to 0). Buy Tickets is never
    pressed, so nothing is held or added to a cart.
    """
    alerts = event_data.get("limit_alerts") or []
    if not alerts:
        return
    try:
        form = page.locator("#ticket-form")
        plus_all = form.locator("#plusTktBtn")
        minus_all = form.locator("#minusTktBtn")
        qty_all = form.locator('button[aria-label^="Ticket quantity"]')
        n_available = sum(1 for t in (event_data.get("tickets") or []) if t.get("soldout") is False)
        # One stepper per available ticket, in page order. If that doesn't hold, don't guess.
        if await plus_all.count() != n_available:
            return
        for alert in alerts:
            i = alert.get("position")
            if i is None:
                continue
            plus, minus, qty_btn = plus_all.nth(i), minus_all.nth(i), qty_all.nth(i)

            async def current_qty():
                label = await qty_btn.get_attribute("aria-label", timeout=3000)
                m = re.search(r"currently (\d+)", label or "")
                return int(m.group(1)) if m else None

            last = await current_qty()
            for _ in range(12):
                if await plus.is_disabled(timeout=3000):
                    break
                await plus.click(timeout=3000)
                await page.wait_for_timeout(200)
                now_qty = await current_qty()
                if now_qty == last:
                    break
                last = now_qty
            alert["stepper_max"] = last
            for _ in range(12):
                if await minus.is_disabled(timeout=3000):
                    break
                await minus.click(timeout=3000)
                await page.wait_for_timeout(80)
    except Exception:
        pass  # verification is a bonus; the alert from page data still stands

def is_past(event_iso: str) -> bool:
    if not event_iso:
        return False
    event_dt = dtparse.parse(event_iso)
    return event_dt < dt.datetime.now(tz.tzutc())

# ─── Scrape one event page ────────────────────────────────────────────────
# Ticket types that don't count when deciding whether an event is sold out: VIP packages and
# upgrades (the general admission is what's bought), and free RSVP / kids-free entries.
_VIP_TICKET = re.compile(
    r"\bvip\b|v\.i\.p|meet\s*(?:&|and|\+|n|/)?\s*greet|\bm\s*&\s*g\b|\bpackage\b|platinum|diamond|"
    r"backstage|soundcheck|upgrade|\bbooth\b|bottle service|\bsuite\b|hospitality|front row|early entry", re.I)

def _is_vip_ticket(t: Dict[str, Any]) -> bool:
    return bool(_VIP_TICKET.search(f"{t.get('section') or ''} {t.get('label') or ''}"))

def _is_free_ticket(t: Dict[str, Any]) -> bool:
    return t.get("price") == 0 or (t.get("price") is None and bool(re.search(r"\bfree\b", t.get("label") or "", re.I)))

def extract_status(html: str) -> Dict[str, Any]:
    soup  = BeautifulSoup(html, "html.parser")
    text  = soup.get_text(" ", strip=True)
    
    # Debug: Log HTML length and first 500 chars in GitHub Actions
    if IS_GITHUB_ACTIONS:
        print(f"🔍 HTML length: {len(html)} chars, text length: {len(text)} chars")
        if len(text) < 1000:
            print(f"🔍 First 500 chars of text: {text[:500]}")
        else:
            print(f"🔍 Text looks normal (length: {len(text)})")


    # 1. Check for various event status indicators first -------------------
    is_cancelled = False
    is_terminated = False
    is_presale = False
    banner_sold_out = False
    
    # Check for "not available" message (current Ticketweb issue)
    not_available_indicators = soup.find_all(string=re.compile(r'(the event you\'re looking for is not available|event not available|not available)', re.I))
    if not_available_indicators:
        if DEBUG_DATE:
            print("DEBUG: Event shows 'not available' - likely Angular app issue")
        # Don't mark as sold out, just return unknown status
    
    # Check for cancelled/postponed events
    cancelled_indicators = soup.find_all(string=re.compile(r'(event cancelled|event canceled|event postponed)', re.I))
    if cancelled_indicators:
        is_cancelled = True
        if DEBUG_DATE:
            print("DEBUG: Event is cancelled/postponed")
    
    # Check for terminated events (past events)
    terminated_indicators = soup.find_all(string=re.compile(r'(ticket sales terminated|tickets are currently unavailable)', re.I))
    if terminated_indicators:
        is_terminated = True
        if DEBUG_DATE:
            print("DEBUG: Event ticket sales are terminated")
    
    # Check for presale events
    presale_indicators = soup.find_all(string=re.compile(r'(on sale soon|sale starts|presale)', re.I))
    if presale_indicators:
        is_presale = True
        if DEBUG_DATE:
            print("DEBUG: Event is on presale/coming soon")
    
    # Check for GLOBAL sold out banner ONLY (not tier-level "Sold Out" labels)
    # Look for the specific global banner patterns
    soldout_indicators = soup.find_all(
        string=re.compile(
            r'this show is currently sold out',
            re.I,
        )
    )
    
    # Also check full text for the global banner pattern
    full_text_lower = text.lower()
    has_global_banner = (
        'this show is currently sold out' in full_text_lower or
        ('currently sold out' in full_text_lower and 'check back soon' in full_text_lower) or
        ('join the waitlist' in full_text_lower and 'sold out' in full_text_lower)
    )
    
    # Check if there are active quantity selectors (strong signal tickets are available)
    has_quantity_selector = bool(
        soup.find('input', {'type': 'number'}) or
        soup.find('input', {'name': re.compile(r'quantity', re.I)}) or
        soup.find('button', string=re.compile(r'[\+\-]')) or
        (soup.find('button', string=re.compile(r'buy tickets', re.I)) and not soup.find('button', {'disabled': True}))
    )
    
    # Only mark as sold out if global banner exists AND no quantity selectors
    if (soldout_indicators or has_global_banner) and not has_quantity_selector:
        banner_sold_out = True
        if DEBUG_DATE:
            print("DEBUG: Event is sold out (global banner, no quantity selectors)")
    else:
        banner_sold_out = False
        if DEBUG_DATE and (soldout_indicators or has_global_banner):
            print("DEBUG: Has sold-out text but quantity selectors present - NOT marking as sold out")

    # 2. Event date ---------------------------------------------------------
    date_str = None

    # Try structured data first (JSON-LD)
    json_scripts = soup.find_all('script', type='application/ld+json')
    for script in json_scripts:
        try:
            data = json.loads(script.string)
            if isinstance(data, dict) and data.get('@type') == 'Event':
                if data.get('startDate'):
                    date_str = data['startDate']
                    break
        except:
            pass

    # meta property="event:start_time"
    if not date_str:
        mtag = soup.find("meta", property="event:start_time")
        if mtag and mtag.get("content"):
            date_str = mtag["content"]

    # <time> tag
    if not date_str:
        ttag = soup.find("time")
        if ttag and ttag.get_text(strip=True):
            date_str = ttag.get_text(strip=True)

    # <p class="date"> (mobile)
    if not date_str:
        pdate = soup.find("p", class_="date")
        if pdate and pdate.get_text(strip=True):
            date_str = pdate.get_text(" ", strip=True)

    # Fallback regex e.g. "Sat Jun 28 2025"
    if not date_str:
        m = re.search(
            r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun)\s+"
            r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+"
            r"\d{1,2}\s+\d{4}", text
        )
        if m:
            date_str = m.group(0)
    
    # Additional patterns for current Ticketweb structure
    if not date_str:
        # Look for patterns like "Fri, 12 Sep, 7:30 PM EDT"
        date_patterns = [
            r"(Mon|Tue|Wed|Thu|Fri|Sat|Sun),\s+\d{1,2}\s+(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec),\s+\d{1,2}:\d{2}\s+(AM|PM)\s+(EST|EDT|PST|PDT|CST|CDT|MST|MDT)",
            r"(Jan|Feb|Mar|Apr|May|Jun|Jul|Aug|Sep|Oct|Nov|Dec)\s+\d{1,2}",
            r"(January|February|March|April|May|June|July|August|September|October|November|December)\s+\d{1,2}",
            r"\d{1,2}/\d{1,2}/\d{4}",
            r"\d{4}-\d{2}-\d{2}"
        ]
        
        for pattern in date_patterns:
            m = re.search(pattern, text)
            if m:
                date_str = m.group(0)
                break

    event_dt = None
    if date_str:
        try:
            event_dt = _parse_event_dt(date_str, html)
        except (ValueError, TypeError, dtparse.ParserError) as e:
            if DEBUG_DATE:
                print("DEBUG parse fail:", e, date_str)

    # 3. Title --------------------------------------------------------------
    meta = soup.find("meta", property="og:title")
    title = (meta["content"].strip() if meta and meta.get("content")
             else soup.title.string.strip() if soup.title and soup.title.string
             else "<unknown event>")
    title = re.sub(r"\s+\|.*$", "", title)

    # 4. Price detection (updated for new Ticketweb structure) -------------
    price = None
    price_range = None
    
    has_available_tier: Optional[bool] = None

    # Skip price detection if a global sold-out banner is detected
    # (prices might still appear in HTML for reference, but aren't available)
    if banner_sold_out:
        price = None
    else:
        # First, try to get price from structured data
        for script in json_scripts:
            try:
                data = json.loads(script.string)
                if isinstance(data, dict) and data.get('@type') == 'Event':
                    offers = data.get('offers', {})
                    if isinstance(offers, dict):
                        price_str = offers.get('price', '')
                        if price_str and price_str.strip():
                            try:
                                # Remove currency symbols and parse
                                price_value = float(re.sub(r'[^\d.]', '', price_str))
                                # Check if this structured data price corresponds to a sold-out tier
                                price_str_formatted = f"${price_value:.2f}"
                                price_matches = list(re.finditer(re.escape(price_str_formatted), text))
                                is_sold_out_price = False
                                for match in price_matches:
                                    context = text[max(0, match.start() - 100): match.end() + 100].lower()
                                    if "sold out" in context:
                                        is_sold_out_price = True
                                        break
                                
                                # Only use structured data price if it's not sold out
                                if not is_sold_out_price:
                                    price = price_value
                                    break
                            except ValueError:
                                pass
            except:
                pass
    
        # Smart Tier Detection System - Parse ticket tiers intelligently
        prices: List[float] = []
        available_tiers = []
        has_available_tier = False
        
        # First check: do we have ANY active quantity selectors on the page?
        # This is a strong signal that tickets are available
        has_any_quantity_controls = bool(
            soup.find('input', {'type': 'number'}) or
            soup.find('input', {'name': re.compile(r'quantity', re.I)}) or
            soup.find('select', {'name': re.compile(r'quantity', re.I)}) or
            soup.find('button', string=re.compile(r'[\+\-]', re.I)) or
            soup.find('button', string=re.compile(r'add to cart', re.I))
        )
        
        if price is None:
            # Get all text content for analysis
            full_text = soup.get_text()
            
            # Look for ticket tier patterns in the HTML
            tier_patterns = [
                r'GA\d+',  # GA1, GA2, GA3
                r'Early Bird',
                r'Advance',
                r'General Admission',
                r'VIP',
                r'Balcony',
                r'Premium'
            ]
            
            # Find all price patterns in the text
            price_matches = list(re.finditer(r'\$([0-9]{1,5}(?:\.[0-9]{2})?)', full_text))
            
            # Group prices by their context to identify base prices vs fees
            price_groups = {}
            
            for match in price_matches:
                price_val = float(match.group(1))
                price_str = f"${match.group(1)}"
                
                # Get context around this price
                context_start = max(0, match.start() - 100)
                context_end = min(len(full_text), match.end() + 100)
                context = full_text[context_start:context_end]
                
                # Skip very low prices (likely not ticket prices)
                if price_val < 8:
                    continue
                
                # Check if this is a base ticket price (not a fee)
                is_base_price = any(indicator in context.lower() for indicator in ['ga', 'general admission', 'advance', 'early bird', 'vip', 'balcony'])
                
                # Check if this is explicitly a fee
                is_fee = any(fee_word in context.lower() for fee_word in ['(+$', 'fee', 'tax', 'service charge'])
                
                if is_fee and not is_base_price:
                    continue
                
                # Determine availability - check for sold out text AND quantity selectors
                tier_sold_out = "sold out" in context.lower()
                
                # If we see quantity selector elements, this tier is likely available
                has_quantity_controls = any(control in context.lower() for control in ['quantity', 'select', 'add to cart', '+', '-', 'buy tickets'])
                
                # Override sold out status if we have quantity controls (more reliable indicator)
                if has_quantity_controls:
                    tier_sold_out = False
                
                # Identify tier name
                tier_name = "Unknown"
                for pattern in tier_patterns:
                    if re.search(pattern, context, re.I):
                        tier_name = re.search(pattern, context, re.I).group(0)
                        break
                
                # Store tier information
                tier_key = f"{tier_name}_{price_val}"
                if tier_key not in price_groups:
                    price_groups[tier_key] = {
                        'price': price_val,
                        'name': tier_name,
                        'available': not tier_sold_out,
                        'context': context[:100]
                    }
                    available_tiers.append(price_groups[tier_key])
            
            # Sort tiers by price (lowest first)
            available_tiers.sort(key=lambda x: x['price'])
            
            # Find the lowest available tier
            lowest_available_tier = None
            for tier in available_tiers:
                if tier['available']:
                    lowest_available_tier = tier
                    has_available_tier = True
                    break
            
            if lowest_available_tier:
                price = lowest_available_tier['price']
                # Check if this is VIP-only scenario
                if price > 100:
                    ga_indicators = ["general admission", "ga", "advance", "early bird", "standard"]
                    has_ga_evidence = any(indicator in text.lower() for indicator in ga_indicators)
                    if has_ga_evidence:
                        # High prices + GA evidence = GA is sold out, only VIP available
                        price = None
            else:
                # No available tiers found explicitly
                price = None
                # However, if we detected quantity controls on the page,
                # it means tickets ARE available (we just didn't parse price correctly)
                if has_any_quantity_controls:
                    has_available_tier = True
                else:
                    has_available_tier = False
                has_available_tier = False
    
    # Determine if sold out based on all status indicators
    soldout = False
    
    # Only mark as sold out if we have EXPLICIT indicators
    if is_cancelled or is_terminated:
        soldout = True
        price = None  # Clear price when sold out
    # If we detect global sold-out banner (and no quantity selectors), mark as sold out
    elif banner_sold_out:
        soldout = True
        price = None  # Clear price when sold out
    # If any tier is clearly available (has quantity controls), do NOT mark sold out
    elif has_available_tier is True:
        soldout = False
    # If no available tiers found and no price, likely sold out
    elif has_available_tier is False and price is None:
        soldout = True
    # Check for VIP-only scenarios (high prices with GA evidence)
    elif price and price > 100:
        ga_indicators = ["general admission", "ga", "advance", "early bird", "standard"]
        has_ga_evidence = any(indicator in text.lower() for indicator in ga_indicators)
        
        if has_ga_evidence:
            # High prices + GA evidence = GA is sold out, only VIP available
            soldout = True
            price = None  # Don't report VIP prices
        else:
            # High prices but no GA evidence = legitimate high-priced event
            soldout = False
    # For presale events that aren't sold out, don't mark as sold out - they're just not on sale yet
    elif is_presale:
        soldout = False
    # If we have "not available" message, don't assume sold out - just mark as unknown
    elif not_available_indicators:
        soldout = False  # Don't assume sold out for "not available" messages
    # Default: don't assume sold out - be ultra conservative
    else:
        soldout = False  # Ultra-conservative approach - only mark sold out with explicit evidence

    # Never mark as sold out when we got a verification/error page (wrong content)
    # These titles indicate Cloudflare or server error — we didn't see the real event page
    _placeholder_titles = (
        "let's get your identity verified",
        "ticketweb",  # often from error/redirect pages
        "504 gateway",
        "gateway time-out",
    )
    if title and any(p in title.lower() for p in _placeholder_titles):
        soldout = False

    if DEBUG_DATE:
        print("DEBUG:", title, "Price:", price, "Price Range:", price_range, "Sold out:", soldout, 
              "Cancelled:", is_cancelled, "Terminated:", is_terminated, "Presale:", is_presale, "Sold Out Banner:", banner_sold_out)
        print("DEBUG Prices found:", prices)

    result = {
        "title": title,
        "price": price,
        "price_range": price_range,
        "soldout": soldout,
        "cancelled": is_cancelled,
        "terminated": is_terminated,
        "presale": is_presale,
        "sold_out_banner": banner_sold_out,
        "event_dt": event_dt.isoformat() if event_dt else None,
    }

    # Ticket types, tiers and purchase limits come from the page's embedded ticket data.
    ticket_fields = extract_ticket_data(html)
    result.update(ticket_fields)

    # Sold-out check from the page's own ticket data. "Sold out" here means the regular tickets
    # (general admission, tiers, seats) are gone: VIP/meet-and-greet packages and free RSVPs left
    # on sale don't count, as in the "GA sold out, only VIP left" rule above. Cancelled or
    # terminated events and a sold-out banner stay sold out whatever the data says.
    #  - Every regular ticket is marked sold out → sold out (catches VIP-only pages that the text
    #    rule misses, e.g. when the VIP ticket costs under $100). On a page that mentions a presale
    #    only if something (a VIP ticket) is on sale, since "not on sale yet" also shows as 0 selectable.
    #  - A regular ticket has a price and can be selected → on sale (the text rules marked the
    #    Badlands nights sold out because GA cost over $100, Dec 2026).
    _tickets = (ticket_fields["tickets"] or []) if ticket_fields["ticket_data_ok"] else []
    _regular = [t for t in _tickets if not _is_vip_ticket(t) and not _is_free_ticket(t)]
    if _regular and not (is_cancelled or is_terminated or banner_sold_out):
        _anything_on_sale = any(t["soldout"] is False and (t["selectable"] or 0) > 0 for t in _tickets)
        if not soldout and all(t["soldout"] is True for t in _regular) and (_anything_on_sale or not is_presale):
            soldout = True
            price = None
            result.update(soldout=True, price=None)
        elif soldout and any(t["soldout"] is False and (t["selectable"] or 0) > 0 and t["price"] is not None
                             for t in _regular):
            soldout = False
            result["soldout"] = False

    # Price: use the page data's price for the current ticket (the first regular ticket on sale
    # in page order). The text-based price above
    # is kept as `legacy_price` and remains the fallback when the page has no ticket data.
    result["legacy_price"] = price
    result["price_source"] = "legacy"
    if ticket_fields["ticket_data_ok"] and not soldout:
        # The first regular ticket on sale (a VIP package listed first isn't the price that matters);
        # a VIP/free ticket only if nothing regular is on sale.
        on_sale = [t for t in ticket_fields["tickets"] if t["soldout"] is False and t["price"] is not None]
        current = next((t for t in on_sale if not _is_vip_ticket(t) and not _is_free_ticket(t)),
                       on_sale[0] if on_sale else None)
        if current is not None:
            result["price"] = current["price"]
            result["price_source"] = "page_data"
    
    # Debug: Log extraction result in GitHub Actions
    if IS_GITHUB_ACTIONS:
        print(f"🔍 Extraction result: {result}")
    
    return result

# ─── Notification wrappers ────────────────────────────────────────────────
def mac_banner(title: str, message: str, url: str):
    try:
        run(["terminal-notifier", "-title", title, "-message", message, "-open", url],
            stdout=DEVNULL, stderr=DEVNULL, check=False)
    except FileNotFoundError:
        pass

def get_status_emoji(old_status: str, new_status: str) -> str:
    """Get appropriate emoji based on status change"""
    if "SOLD OUT" in new_status:
        return "🚫"  # Sold out
    elif "unknown" in old_status:
        return "🆕"  # New price discovered
    elif old_status != new_status:
        try:
            old_price = float(old_status.replace("$", "")) if "$" in old_status else 0
            new_price = float(new_status.replace("$", "")) if "$" in new_status else 0
            if new_price > old_price:
                return "📈"  # Price increase
            else:
                return "📉"  # Price decrease
        except:
            return "🔄"  # General change
    return "🎟️"

def get_urgency_emoji(event_dt: str) -> str:
    """Get urgency emoji based on how soon the event is"""
    if not event_dt:
        return "📅"
    try:
        event_date = dtparse.parse(event_dt)
        days_until = (event_date - dt.datetime.now(tz.tzutc())).days
        if days_until <= 7:
            return "🔥"  # Very urgent (this week)
        elif days_until <= 30:
            return "⚡"  # Urgent (this month)
        elif days_until <= 90:
            return "⏰"  # Soon (next 3 months)
        else:
            return "📅"  # Future
    except:
        return "📅"

def telegram_push(title: str, message: str, url: str = None):
    if not (TG_TOKEN and TG_CHAT):
        print(f"⚠️ Telegram credentials missing: TG_TOKEN={'✓' if TG_TOKEN else '✗'}, TG_CHAT={'✓' if TG_CHAT else '✗'}")
        return
    if url:
        message = f"{message}\n\n🔗 <a href='{url}'>View Event</a>"

    # During a multi-batch scan, hold every alert and send them together at the end.
    alerts_path = os.getenv("TW_ALERTS_FILE")
    if alerts_path:
        try:
            with open(alerts_path, "a") as f:
                f.write(json.dumps({"title": title, "text": message}, ensure_ascii=False) + "\n")
            print(f"📝 Queued alert: {title}")
        except Exception as e:
            print(f"⚠️ Could not queue alert: {e}")
        return

    msg = f"🎫 <b>{title}</b>\n\n{message}"
    api = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    try:
        print(f"📱 Sending Telegram notification: {title}")
        response = requests.post(api,
                      data={"chat_id": TG_CHAT, "text": msg,
                            "parse_mode": "HTML", "disable_web_page_preview": True},
                      timeout=10)
        print(f"✅ Telegram sent successfully: {response.status_code}")
    except (requests.RequestException, requests.Timeout) as e:
        print("✖ Telegram error:", e)

_pending_alerts: List[Dict[str, Any]] = []

def note_alert(kind: str, **fields) -> None:
    """Record one alert. A full scan holds these and sends a single digest at the end."""
    record = {"kind": kind, **fields}
    path = os.getenv("TW_ALERTS_FILE")
    if path:
        try:
            with open(path, "a") as f:
                f.write(json.dumps(record, ensure_ascii=False) + "\n")
        except Exception as e:
            print(f"⚠️ Could not queue alert: {e}")
        return
    _pending_alerts.append(record)

def _event_name(title: str, limit: int = 70) -> str:
    name = (title or "Unknown").replace("Tickets for ", "").strip()
    if len(name) > limit:
        name = name[:limit - 1].rstrip() + "…"
    return name

def _when(iso: Optional[str]) -> str:
    if not iso:
        return ""
    try:
        return dtparse.parse(iso).strftime("%a, %b %-d")
    except Exception:
        return ""

def _linked_name(title: str, url: Optional[str]) -> str:
    name = _tg_escape(_event_name(title))
    if url:
        return f'<a href="{url}">{name}</a>'
    return name

def _pretty_tier(desc: str) -> List[str]:
    """Turn the stored change into one short line, like 'Early Bird → GA2'."""
    parts = [part.strip() for part in (desc or "").split(" | ") if part.strip()]
    arrow = next((part for part in parts if "→" in part), None)
    if arrow:
        left, right = [side.strip() for side in arrow.split("→", 1)]
        if " – " in left and " – " in right:
            left_head, left_name = left.split(" – ", 1)
            right_head, right_name = right.split(" – ", 1)
            if left_head == right_head:
                return [f"{left_name} → {right_name}"]
        return [f"{left} → {right}"]
    lines = []
    for part in parts:
        part = part.replace("no longer available: ", "")
        part = part.replace(" (sold out)", " sold out")
        part = part.replace(" (no longer listed)", " no longer listed")
        part = part.replace("now available: ", "Now on sale: ")
        part = part.replace("left on sale: ", "Still on sale: ")
        lines.append(part)
    return lines

def _money(v) -> str:
    try:
        return f"${float(v):.2f}"
    except (TypeError, ValueError):
        return str(v) if v else "?"

def _num(v) -> Optional[float]:
    try:
        return float(str(v).replace("$", ""))
    except (TypeError, ValueError):
        return None

def _tier_note(row: Dict[str, Any]) -> str:
    old_t, new_t = row.get("old_tier"), row.get("new_tier")
    if old_t and new_t and old_t != new_t:
        return f" ({old_t} → {new_t})"
    return ""

def describe_type_row(row: Dict[str, Any]) -> str:
    """One plain-text line for a ticket type change (console and Telegram)."""
    kind, name = row.get("kind"), row.get("type") or "Ticket"
    if kind == "soldout":
        return f"{name} SOLD OUT (was {_money(row.get('old_price'))})"
    if kind == "back":
        return f"{name} back on sale at {_money(row.get('new_price'))}"
    if kind == "price":
        return f"{name}: {_money(row.get('old_price'))} → {_money(row.get('new_price'))}{_tier_note(row)}"
    if kind == "tier":
        return f"{name}: now {row.get('new_tier')} (was {row.get('old_tier')}), still {_money(row.get('new_price'))}"
    if kind == "added":
        return f"New ticket type: {name} {_money(row.get('new_price'))}"
    if kind == "removed":
        return f"{name} no longer listed (was {_money(row.get('old_price'))})"
    return name

def render_digest(records: List[Dict[str, Any]]) -> List[str]:
    """One scan, one message. Sold out always comes first and is impossible to miss."""
    removed_urls = {r.get("url") for r in records if r.get("kind") == "removed" and r.get("url")}

    def unique(kind: str) -> List[Dict[str, Any]]:
        seen = set()
        out = []
        for record in records:
            if record.get("kind") != kind:
                continue
            key = record.get("url") or record.get("title")
            if key in seen:
                continue
            seen.add(key)
            out.append(record)
        out.sort(key=lambda r: r.get("event_dt") or "9999")
        return out

    sold = [r for r in unique("soldout") if r.get("url") not in removed_urls]
    price_recs = [r for r in unique("price") if r.get("url") not in removed_urls]
    back = [r for r in price_recs if "SOLD OUT" in str(r.get("old") or "")]
    prices = [r for r in price_recs if r not in back]
    types = [r for r in unique("types") if r.get("url") not in removed_urls]
    limits = unique("limit")
    limits.sort(key=lambda r: (r.get("status") == "STILL", r.get("event_dt") or "9999"))
    tiers = unique("tier")
    corrections = unique("correction")
    removed = unique("removed")
    failed = unique("failed")

    def rows_of(record, kinds):
        return [row for row in (record.get("changes") or []) if row.get("kind") in kinds]

    def head(record: Dict[str, Any], bold: bool = False) -> str:
        name = _linked_name(record.get("title"), record.get("url"))
        return f"<b>{name}</b>" if bold else name

    def when(record: Dict[str, Any]) -> str:
        return _when(record.get("event_dt")) or "date TBD"

    def still_on_sale(record: Dict[str, Any]) -> str:
        left = record.get("on_sale") or []
        if not left:
            return "Nothing else on sale"
        return "Still on sale: " + ", ".join(
            f"{_tg_escape(x.get('type') or '?')} {_money(x.get('price'))}" for x in left)

    blocks: List[str] = []

    # 🚨 SOLD OUT. New since the last scan first (loud), then everything still sold out (every scan).
    sold_items = []
    new_types = set()  # (url, ticket type) that sold out in this scan
    for r in sold:
        sold_items.append(f"🔴 {head(r, True)}\n📅 {when(r)} · <b>WHOLE SHOW SOLD OUT</b>\n"
                          f"<i>was {_tg_escape(str(r.get('old') or 'on sale'))}</i>")
    for r in types:
        gone = rows_of(r, ("soldout",))
        if not gone:
            continue
        lines = [f"🔴 {head(r, True)}", f"📅 {when(r)}"]
        for row in gone:
            new_types.add((r.get("url"), " ".join((row.get("type") or "").split()).lower()))
            lines.append(f"❌ <b>{_tg_escape(row.get('type'))} SOLD OUT</b> <i>(was {_money(row.get('old_price'))})</i>")
        lines.append(f"<i>{still_on_sale(r)}</i>")
        sold_items.append("\n".join(lines))
    sold_count = len(sold) + sum(len(rows_of(r, ("soldout",))) for r in types)
    if sold_items:
        blocks.append(f"🚨🚨🚨 <b>NEW SOLD OUT ({sold_count})</b> 🚨🚨🚨\n<blockquote>"
                      + "\n\n".join(sold_items) + "</blockquote>")

    new_urls = {r.get("url") for r in sold}
    still_items = []
    for r in unique("soldout_now"):
        if r.get("url") in new_urls or r.get("url") in removed_urls:
            continue
        mark = " · <i>not rechecked this scan</i>" if r.get("unchecked") else ""
        if r.get("cancelled"):
            mark = " · <b>CANCELLED</b>" + mark
        still_items.append((r.get("event_dt") or "9999", f"⛔ {head(r)} · {when(r)}{mark}"))
    for r in unique("type_soldout_now"):
        if r.get("url") in removed_urls:
            continue
        left = [t for t in (r.get("types") or [])
                if (r.get("url"), " ".join(t.split()).lower()) not in new_types]
        if not left:
            continue
        mark = " · <i>not rechecked this scan</i>" if r.get("unchecked") else ""
        still_items.append((r.get("event_dt") or "9999",
                            f"⛔ {head(r)} · {when(r)} · <b>{_tg_escape(', '.join(left))}</b> only{mark}"))
    still_items.sort(key=lambda x: x[0])
    if still_items:
        blocks.append(f"⛔ <b>STILL SOLD OUT ({len(still_items)})</b> · <i>already reported</i>\n\n"
                      + "\n".join(item for _, item in still_items))

    # 🟢 Back on sale
    back_items = [f"🟢 {head(r)}\n📅 {when(r)} · back on sale at <b>{_tg_escape(str(r.get('new')))}</b>" for r in back]
    for r in types:
        for row in rows_of(r, ("back",)):
            back_items.append(f"🟢 {head(r)}\n📅 {when(r)} · <b>{_tg_escape(row.get('type'))}</b> back on sale at "
                              f"<b>{_money(row.get('new_price'))}</b>")
    if back_items:
        blocks.append("🟢 <b>BACK ON SALE</b>\n\n" + "\n\n".join(back_items))

    # 💲 Price changes: one arrow per ticket type
    price_items = []
    for r in prices:
        o, n = _num(r.get("old")), _num(r.get("new"))
        arrow = "🆕" if o is None else ("📈" if (n or 0) > o else "📉")
        price_items.append((r.get("event_dt") or "9999",
                            f"{head(r)}\n📅 {when(r)}\n{arrow} {_tg_escape(str(r.get('old')))} → "
                            f"<b>{_tg_escape(str(r.get('new')))}</b>"))
    for r in types:
        moved = rows_of(r, ("price",))
        if not moved:
            continue
        lines = [head(r), f"📅 {when(r)}"]
        for row in moved:
            up = (row.get("new_price") or 0) > (row.get("old_price") or 0)
            lines.append(f"{'📈' if up else '📉'} {_tg_escape(row.get('type'))}: {_money(row.get('old_price'))} → "
                         f"<b>{_money(row.get('new_price'))}</b>{_tg_escape(_tier_note(row))}")
        price_items.append((r.get("event_dt") or "9999", "\n".join(lines)))
    price_items.sort(key=lambda x: x[0])
    price_count = len(prices) + sum(len(rows_of(r, ("price",))) for r in types)
    if price_items:
        blocks.append("💲 <b>PRICE CHANGES</b>\n\n" + "\n\n".join(item for _, item in price_items))

    # ⚠️ Few tickets left
    limit_items = []
    for record in limits:
        extra = ""
        was = re.search(r"was \d+", record.get("status") or "")
        if was:
            extra = " · " + was.group(0)
        limit_items.append(f"⚠️ {head(record)}\n📅 {when(record)} · {_tg_escape(record.get('ticket'))}: "
                           f"{record.get('selectable')} of {record.get('page_limit')}{extra}")
    if limit_items:
        blocks.append("⚠️ <b>FEW TICKETS LEFT</b>\n\n" + "\n\n".join(limit_items))

    # 🎟️ Ticket types added / removed / tier renamed
    tier_items = []
    for record in tiers:
        body = "\n".join(_tg_escape(line) for line in _pretty_tier(record.get("desc") or ""))
        tier_items.append(f"{head(record)}\n📅 {when(record)}" + ("\n" + body if body else ""))
    for r in types:
        other = rows_of(r, ("added", "removed", "tier"))
        if not other:
            continue
        icons = {"added": "🆕", "removed": "➖", "tier": "🔁"}
        lines = [head(r), f"📅 {when(r)}"] + [f"{icons[row['kind']]} {_tg_escape(describe_type_row(row))}" for row in other]
        tier_items.append("\n".join(lines))
    if tier_items:
        blocks.append("🎟️ <b>TICKET TYPE CHANGES</b>\n\n" + "\n\n".join(tier_items))

    if corrections:
        lines = ["Stored prices fixed. Not a real change."]
        for record in corrections:
            lines.append(
                f"{_tg_escape(_event_name(record.get('title')))} · ${record.get('old'):.2f} → ${record.get('new'):.2f}"
            )
        blocks.append("🛠️ <b>Corrected prices</b>\n\n" + "\n".join(lines))
    if removed:
        lines = []
        for record in removed:
            w = _when(record.get("event_dt"))
            lines.append(_tg_escape(_event_name(record.get("title"))) + (f" · {w}" if w else ""))
        blocks.append("🗑️ <b>Removed</b>\nShow already happened\n\n" + "\n".join(lines))
    if failed:
        lines = []
        for record in failed[:8]:
            lines.append(_linked_name(record.get("reason") or "Could not scan", record.get("url")))
        extra = f"\n… and {len(failed) - 8} more" if len(failed) > 8 else ""
        blocks.append("❓ <b>Could not scan</b>\n\n" + "\n".join(lines) + extra)

    now = dt.datetime.now(tz.gettz("America/Halifax"))
    stamp = now.strftime("%A, %b %-d")
    if not blocks:
        health = next((r for r in records if r.get("kind") == "health"), None)
        if not health:
            return []
        quiet = (f"🎫 <b>Ticketwatch</b> · {stamp}\n\n✅ No changes.\n"
                 f"{health.get('monitored', 0)} events · {health.get('sold_out', 0)} sold out")
        return [quiet]

    # The first line is what the phone notification shows.
    counts = []
    if sold_count:
        counts.append(f"🚨 {sold_count} new sold out")
    if still_items:
        counts.append(f"⛔ {len(still_items)} still sold out")
    if back_items:
        counts.append(f"🟢 {len(back_items)} back")
    if price_count:
        counts.append(f"💲 {price_count} price change{'s' if price_count != 1 else ''}")
    if limit_items:
        counts.append(f"⚠️ {len(limit_items)} low")
    if tier_items:
        counts.append(f"🎟️ {len(tier_items)} type change{'s' if len(tier_items) != 1 else ''}")
    if sold_count:
        top = f"🚨 <b>NEW SOLD OUT ALERT</b> 🚨\n🎫 Ticketwatch · {stamp}"
    else:
        top = f"🎫 <b>Ticketwatch</b> · {stamp}"
    if not (sold_count or back_items or price_count or limit_items or tier_items):
        counts.insert(0, "✅ no new changes")
    header = top + ("\n" + " · ".join(counts) if counts else "")
    sep = "\n━━━━━━━━━━━━━━━\n"

    # Split between sections (or between events inside a long section); never inside a <blockquote>.
    messages: List[str] = []
    current = header
    for block in blocks:
        piece = current + sep + block
        if len(piece) <= 3500:
            current = piece
            continue
        messages.append(current)
        if len(block) <= 3500:
            current = block
            continue
        heading, _, rest = block.partition("\n")
        quoted = rest.startswith("<blockquote>")
        inner = rest.removeprefix("<blockquote>").removesuffix("</blockquote>").strip("\n")
        joiner = "\n\n"
        items = inner.split(joiner)
        if any(len(item) > 3000 for item in items):
            joiner = "\n"  # a one-line-per-show list (still sold out)
            items = inner.split(joiner)
        wrap = ((lambda xs: "<blockquote>" + joiner.join(xs) + "</blockquote>") if quoted
                else (lambda xs: joiner.join(xs)))
        chunk: List[str] = []
        for item in items:
            if chunk and len(heading) + len(wrap(chunk + [item])) > 3400:
                messages.append(heading + "\n" + wrap(chunk))
                chunk = []
            chunk.append(item)
        current = heading + "\n" + wrap(chunk) if chunk else ""
    if current:
        messages.append(current)
    if len(messages) > 1:
        messages = [messages[0]] + [f"🎫 <b>Ticketwatch</b>, continued\n\n{part}" for part in messages[1:]]
    return messages

def send_digest(records: List[Dict[str, Any]]) -> None:
    messages = render_digest(records)
    if not messages:
        print("No alerts to send")
        return
    if not (TG_TOKEN and TG_CHAT):
        print(f"⚠️ Telegram credentials missing: TG_TOKEN={'✓' if TG_TOKEN else '✗'}, TG_CHAT={'✓' if TG_CHAT else '✗'}")
        for message in messages:
            print(message)
        return
    api = f"https://api.telegram.org/bot{TG_TOKEN}/sendMessage"
    print(f"Sending {len(messages)} digest message(s)")
    for message in messages:
        try:
            response = requests.post(
                api,
                data={"chat_id": TG_CHAT, "text": message, "parse_mode": "HTML", "disable_web_page_preview": True},
                timeout=10,
            )
            print(f"✅ Telegram sent: {response.status_code}")
            if response.status_code == 400:
                # Formatting rejected: send the same words without HTML so the alert still arrives.
                plain = re.sub(r"<[^>]+>", "", message).replace("&lt;", "<").replace("&gt;", ">").replace("&amp;", "&")
                response = requests.post(api, data={"chat_id": TG_CHAT, "text": plain,
                                                    "disable_web_page_preview": True}, timeout=10)
                print(f"↩️ Resent as plain text: {response.status_code}")
        except (requests.RequestException, requests.Timeout) as e:
            print("✖ Telegram error:", e)
        time.sleep(0.4)

def flush_pending_alerts() -> None:
    """Send the digest for a single local batch. A GitHub scan sends once, after every batch."""
    if os.getenv("TW_ALERTS_FILE") or not _pending_alerts:
        return
    send_digest(_pending_alerts)
    _pending_alerts.clear()

def send_queued_alerts(path: str) -> None:
    """Send the held scan as one digest."""
    os.environ.pop("TW_ALERTS_FILE", None)
    if not os.path.exists(path):
        print("No queued alerts")
        return
    records = []
    with open(path) as f:
        for line in f:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if item.get("kind"):
                records.append(item)
    print(f"{len(records)} alert(s) collected")
    send_digest(records)

def send_failed_urls_notification(failed_urls):
    """Send notification about URLs that failed to scan"""
    if not (TG_TOKEN and TG_CHAT) or not failed_urls:
        return
    
    # Group failures by reason
    failures_by_reason = {}
    for failed_url in failed_urls:
        reason = failed_url.get("reason", "Unknown")
        if reason not in failures_by_reason:
            failures_by_reason[reason] = []
        failures_by_reason[reason].append(failed_url)
    
    # Create notification message
    total_failed = len(failed_urls)
    msg = f"""⚠️ <b>{total_failed} URLs Failed to Scan</b>

🔍 <b>Manual Review Required:</b>

"""
    
    # Show failures by reason
    for reason, urls in failures_by_reason.items():
        msg += f"📋 <b>{reason}</b> ({len(urls)} URLs):\n"
        for i, failed_url in enumerate(urls[:3], 1):  # Show first 3 URLs per reason
            url = failed_url.get("url", "")
            # Extract event name from URL if possible
            event_name = url.split("/")[-1].replace("-", " ").title() if "/" in url else url[:30]
            msg += f" {i}. 🔗 <a href='{url}'>Check Manually</a>\n"
        
        if len(urls) > 3:
            msg += f"    ... and {len(urls) - 3} more\n"
        msg += "\n"
    
    msg += f"""🛠️ <b>Next Steps:</b>
• Check URLs manually for sold-out status
• Remove permanently sold-out events
• Retry blocked URLs later"""
    
    telegram_push("⚠️ Failed to Scan", msg)

def send_sold_out_reminders(sold_out_events, failed_count=0):
    """Send hourly reminders for sold-out events with clickable links"""
    if not (TG_TOKEN and TG_CHAT) or not sold_out_events:
        return
    
    # Sort all events by date (earliest first)
    sorted_events = sorted(sold_out_events, key=lambda x: x["event_dt"] or "9999")
    
    # Create simple sold-out reminder
    reminder_msg = f"""🔴 <b>{len(sold_out_events)} events sold out:</b>

"""
    
    # Show all sold-out events in date order
    for i, event in enumerate(sorted_events[:15], 1):  # Show up to 15 events
        title = event['title'].replace("Tickets for ", "").strip()
        if len(title) > 45:
            title = title[:42] + "..."
        
        date_str = "TBD"
        if event["event_dt"]:
            try:
                dt_obj = dtparse.parse(event["event_dt"])
                date_str = dt_obj.strftime("%a, %b %d")
            except:
                pass
        
        reminder_msg += f" {i:2}. 🚫 <b>{title}</b>\n"
        reminder_msg += f"    📅 {date_str}\n"
        reminder_msg += f"    🔗 <a href='{event['url']}'>Check Availability</a>\n\n"
    
    # Show remaining count if there are more
    if len(sorted_events) > 15:
        reminder_msg += f"    ... and {len(sorted_events) - 15} more sold-out events\n\n"
    
    # Add failed URLs note if any
    if failed_count > 0:
        reminder_msg += f"⚠️ <b>Note:</b> {failed_count} URLs failed to scan - manual review needed\n\n"
    
    # Send reminder
    telegram_push("🚫 Sold Out Reminder", reminder_msg)

def _tg_escape(text: str) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")

def telegram_lines(title: str, lines: List[str]) -> None:
    """Send lines to Telegram, splitting so each message stays under the size limit."""
    if not lines or not (TG_TOKEN and TG_CHAT):
        return
    chunk: List[str] = []
    size = 0
    for line in lines:
        if chunk and size + len(line) + 1 > 3200:
            telegram_push(title, "\n".join(chunk))
            chunk, size = [], 0
        chunk.append(line)
        size += len(line) + 1
    if chunk:
        telegram_push(title, "\n".join(chunk))

def telegram_ticket_alerts(limit_alert_rows, ticket_type_changes, price_corrections,
                           section_changes=()) -> None:
    """Record low-stock, tier changes, per-ticket-type changes and price corrections for the digest."""
    for event, url, rows, on_sale in section_changes:
        note_alert(
            "types",
            title=event.get("title"),
            url=url,
            event_dt=event.get("event_dt"),
            changes=rows,
            on_sale=on_sale,
        )
    for event, url, alert, status in limit_alert_rows:
        if alert.get("reason") != "low_stock":
            continue
        note_alert(
            "limit",
            title=event.get("title"),
            url=url,
            event_dt=event.get("event_dt"),
            ticket=alert.get("ticket"),
            selectable=alert.get("selectable"),
            page_limit=alert.get("page_limit"),
            status=status,
        )
    for event, url, desc in ticket_type_changes:
        note_alert(
            "tier",
            title=event.get("title"),
            url=url,
            event_dt=event.get("event_dt"),
            desc=desc,
        )
    for event, url, old_p, new_p in price_corrections:
        note_alert(
            "correction",
            title=event.get("title"),
            url=url,
            event_dt=event.get("event_dt"),
            old=old_p,
            new=new_p,
        )

def telegram_batch_changes(changes: List[Change]):
    """Record sold-out and price changes for the digest."""
    for change in changes:
        kind = "soldout" if "SOLD OUT" in (change.new_status or "") else "price"
        note_alert(
            kind,
            title=change.title,
            url=change.url,
            event_dt=change.event_dt,
            old=change.old_status,
            new=change.new_status,
        )

def notify(title: str, message: str, url: str):
    mac_banner(title, message, url)
    telegram_push(title, message, url)

# ─── File helpers ─────────────────────────────────────────────────────────
def load_lines(path: str) -> list[str]:
    if not os.path.exists(path):
        sys.exit(f"✖ {path} missing – add some Ticketweb URLs first.")
    with open(path) as f:
        urls = []
        for line in f:
            line = line.strip()
            if line and not line.startswith("#"):
                # Extract URL part before any comment
                url = line.split('#')[0].strip()
                if url:
                    urls.append(url)
        return urls

def load_failed_urls() -> set:
    """Load URLs that failed in previous runs"""
    try:
        if os.path.exists(FAILED_URLS_FILE):
            with open(FAILED_URLS_FILE) as f:
                failed_data = json.load(f)
                return set(failed_data.get("failed_urls", []))
    except:
        pass
    return set()

def save_failed_urls(failed_urls: set):
    """Save URLs that failed this run for priority next time"""
    try:
        failed_data = {
            "failed_urls": list(failed_urls),
            "timestamp": dt.datetime.now().isoformat(),
            "count": len(failed_urls)
        }
        with open(FAILED_URLS_FILE, "w") as f:
            json.dump(failed_data, f, indent=2)
    except Exception as e:
        print(f"⚠️ Could not save failed URLs: {e}")

def select_urls_with_priority(all_urls: list[str], target_count: int = 250) -> list[str]:
    """Select URLs with priority for previously failed ones"""
    # Load previously failed URLs
    failed_urls = load_failed_urls()
    
    # Separate failed and successful URLs
    priority_urls = [url for url in all_urls if url in failed_urls]
    other_urls = [url for url in all_urls if url not in failed_urls]
    
    # Always include all failed URLs (they get priority)
    selected_urls = priority_urls[:]
    
    # Fill remaining slots with random selection from other URLs
    remaining_slots = target_count - len(priority_urls)
    if remaining_slots > 0 and other_urls:
        # Shuffle other URLs for random selection
        random.shuffle(other_urls)
        selected_urls.extend(other_urls[:remaining_slots])
    
    # If we have fewer URLs than target, just return all
    if len(selected_urls) < target_count and len(all_urls) < target_count:
        selected_urls = all_urls[:]
    
    print(f"📊 URL Selection Strategy:")
    print(f"   🔴 Priority (failed): {len(priority_urls)} URLs")
    print(f"   🔀 Random selection: {min(remaining_slots, len(other_urls))} URLs") 
    print(f"   🎯 Total selected: {len(selected_urls)}/{len(all_urls)} URLs")
    
    return selected_urls

def load_state(path: str):
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}

def save_state(path: str, data):
    with open(path, "w") as f:
        json.dump(data, f, indent=2)

def sort_urls_by_date(urls: List[str], event_data: Dict[str, Dict[str, Any]]) -> Tuple[List[str], List[str]]:
    """Sort URLs by event date, return (sorted_urls, urls_without_dates)"""
    urls_with_dates = []
    urls_without_dates = []
    
    for url in urls:
        event_info = event_data.get(url)
        if event_info and event_info.get("event_dt"):
            urls_with_dates.append((url, event_info["event_dt"]))
        else:
            urls_without_dates.append(url)
    
    # Sort by date (earliest first)
    urls_with_dates.sort(key=lambda x: x[1])
    sorted_urls = [url for url, _ in urls_with_dates]
    
    return sorted_urls + urls_without_dates, urls_without_dates

def save_sorted_urls(path: str, urls: List[str], event_data: Dict[str, Dict[str, Any]]):
    """Save URLs sorted by event date with date comments"""
    sorted_urls, urls_without_dates = sort_urls_by_date(urls, event_data)
    
    with open(path, "w") as f:
        f.write("# Ticketwatch URLs - Automatically sorted by event date\n")
        f.write("# Format: URL  # Event Name - Date\n\n")
        
        current_month = None
        for url in sorted_urls:
            event_info = event_data.get(url, {})
            title = event_info.get("title", "Unknown Event")
            
            if event_info.get("event_dt"):
                try:
                    event_dt = dtparse.parse(event_info["event_dt"])
                    month_year = event_dt.strftime("%B %Y")
                    date_str = event_dt.strftime("%b %d")
                    
                    # Add month headers
                    if current_month != month_year:
                        if current_month is not None:
                            f.write("\n")
                        f.write(f"# === {month_year} ===\n")
                        current_month = month_year
                    
                    f.write(f"{url}  # {title} - {date_str}\n")
                except:
                    f.write(f"{url}  # {title} - Date parsing error\n")
            else:
                if current_month is not None:
                    f.write("\n# === Events without dates ===\n")
                    current_month = None
                f.write(f"{url}  # {title} - No date found\n")
    
    print(f"📅 Saved {len(sorted_urls)} URLs sorted by date")
    if urls_without_dates:
        print(f"⚠️  {len(urls_without_dates)} URLs missing event dates")

# ─── Async fetching with rate limiting ───────────────────────────────────
async def fetch_url_with_search(url: str, page, state_data: Dict) -> Tuple[str, Optional[Dict[str, Any]], Optional[str]]:
    """Fetch URL by SEARCHING for event using the SAME reused tab (like real single-tab browsing)"""
    clean_url = url.split('#')[0].strip()
    
    try:
        # Extract event ID from URL for validation (e.g., "14071754")
        expected_event_id = None
        url_parts = clean_url.split('/event/')
        if len(url_parts) > 1:
            event_path = url_parts[1]
            # Event ID is the last segment after last slash
            path_segments = event_path.split('/')
            if len(path_segments) > 0:
                expected_event_id = path_segments[-1]
        
        # Get event name from state data
        event_state = state_data.get(clean_url, {})
        event_title = event_state.get('title', '')
        
        # Extract searchable name from title (remove "Tickets for" prefix)
        search_name = event_title.replace('Tickets for ', '').strip()
        
        # If no title in state, try to extract from URL
        if not search_name:
            # Extract from URL: /event/EVENT-NAME-venue-tickets/ID
            if len(url_parts) > 1:
                event_slug = url_parts[1].split('/')[0]
                # Convert slug to searchable name (e.g., "charli-xcx-night-the-pearl-tickets" -> "charli xcx night")
                search_name = ' '.join(event_slug.split('-')[:4])  # Take first 4 words
        
        if not search_name:
            # Fallback: just navigate directly
            response = await page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)
        else:
            # Navigate to search results page directly (faster than clicking search)
            search_url = f"https://www.ticketweb.ca/search?q={search_name.replace(' ', '+')}"
            await page.goto(search_url, wait_until="domcontentloaded", timeout=20000)
            
            # Quick wait for results to load
            await page.wait_for_timeout(1000)
            
            # ✅ NEW: Extract ALL event links from search results and find the matching one
            try:
                # Get all event links from search results
                event_links = await page.query_selector_all('a[href*="/event/"]')
                
                matched_link = None
                for link in event_links:
                    href = await link.get_attribute('href')
                    if href and expected_event_id and expected_event_id in href:
                        # Found the matching event!
                        matched_link = link
                        break
                
                if matched_link:
                    # Click the correct matching event
                    await matched_link.click()
                    await page.wait_for_load_state("domcontentloaded", timeout=20000)
                elif len(event_links) > 0:
                    # No match found but there are results - try fallback to direct navigation
                    # This might work if the event is just not showing up in search correctly
                    await page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)
                else:
                    # No search results at all - navigate directly
                    await page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)
            except:
                # Fallback: navigate directly
                await page.goto(clean_url, wait_until="domcontentloaded", timeout=30000)
        
        # ✅ CRITICAL URL VALIDATION: Verify we're on the correct event page
        current_url = page.url
        
        # Check if the event ID matches
        if expected_event_id and expected_event_id not in current_url:
            return clean_url, None, f"URL_MISMATCH: Expected ID {expected_event_id}, landed on {current_url[-60:]}"
        
        # Additional check: ensure we're on a ticketweb event page
        if 'ticketweb.ca/event/' not in current_url:
            return clean_url, None, f"URL_MISMATCH: Not on event page, got {current_url[-60:]}"
        
        # Wait for final content to load
        await page.wait_for_timeout(2000)
        
        # Get content and extract data
        html = await page.content()
        event_data = extract_status(html)
        
        if event_data and event_data.get("title") and event_data.get("title") != "<unknown event>":
            # If the page data says fewer tickets can be selected than the stated limit,
            # confirm it on the live quantity stepper before reporting.
            if event_data.get("limit_alerts"):
                await verify_limit_alerts(page, event_data)
            # No ticket data on this fetch → keep last known ticket fields as the baseline
            carry_forward_ticket_fields(event_data, state_data.get(clean_url))
            return clean_url, event_data, None
        else:
            return clean_url, None, "Failed to extract event data"
                    
    except asyncio.TimeoutError:
        return clean_url, None, "Timeout exceeded"
    except Exception as e:
        error_msg = str(e)
        if "Timeout" in error_msg:
            return clean_url, None, "Timeout exceeded"
        else:
            return clean_url, None, f"Error: {error_msg[:50]}"
    # Don't close page - we're reusing it for all URLs!

async def fetch_all_urls(
    urls: List[str],
    state_path: Optional[str] = None,
    base_state: Optional[Dict[str, Dict[str, Any]]] = None,
) -> Tuple[Dict[str, Dict[str, Any]], Dict[str, str]]:
    """Fetch all URLs SEQUENTIALLY (single-tab browsing) with progress reporting
    
    Returns:
        Tuple of (successful_results, failed_urls_with_reasons)
    """
    results = {}
    failed_urls = {}
    completed = 0
    
    print(f"🔄 Starting to check {len(urls)} URLs with Playwright (single-tab browsing)...")
    start_time = time.time()
    
    # Launch ONE browser for all URLs with ADVANCED anti-detection
    async with async_playwright() as p:
        browser = await p.chromium.launch(
            headless=True,
            args=[
                '--disable-blink-features=AutomationControlled',
                '--disable-dev-shm-usage',
                '--no-sandbox',
                '--disable-setuid-sandbox',
                '--disable-accelerated-2d-canvas',
                '--no-first-run',
                '--no-zygote',
                '--disable-gpu',
            ]
        )
        
        # Create ONE shared context (one browser window)
        context = await browser.new_context(
            viewport={'width': 1920, 'height': 1080},
            user_agent='Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36',
            locale='en-US',
            timezone_id='America/Toronto',
        )
        
        # Create ONE page (one tab) that we'll reuse for all URLs
        print("🏠 Opening browser and visiting homepage...")
        page = await context.new_page()
        await page.add_init_script("""
            Object.defineProperty(navigator, 'webdriver', { get: () => undefined });
            window.navigator.chrome = { runtime: {} };
            Object.defineProperty(navigator, 'plugins', { get: () => [1, 2, 3, 4, 5] });
        """)
        await page.goto("https://www.ticketweb.ca/", wait_until="domcontentloaded", timeout=20000)
        print("✅ Homepage loaded\n")
        
        try:
            # Process URLs SEQUENTIALLY in the same tab (like real single-tab browsing)
            print(f"🔄 Processing {len(urls)} URLs sequentially from homepage tab...\n")
            
            for i, url in enumerate(urls, 1):
                # Add delay before each URL (human-like pacing)
                if REQUEST_DELAY > 0 and i > 1:  # Skip delay for first URL
                    actual_delay = REQUEST_DELAY + random.uniform(0, 1.0)
                    await asyncio.sleep(actual_delay)
                
                # Process this URL from the same tab
                clean_url, status, failure_reason = await fetch_url_with_search(url, page, base_state or {})
                completed += 1
                
                if status:
                    results[clean_url] = status
                    print(f"✅ [{i}/{len(urls)}] {status.get('title', 'Unknown')[:50]}")
                else:
                    failed_urls[clean_url] = failure_reason or "Unknown failure"
                    print(f"❌ [{i}/{len(urls)}] Failed: {failure_reason}")
                
                # Progress reporting
                report_interval = 10 if IS_GITHUB_ACTIONS else 20
                if completed % report_interval == 0 or completed == len(urls):
                    elapsed = time.time() - start_time
                    rate = completed / elapsed if elapsed > 0 else 0
                    success_rate = len(results) / completed * 100 if completed > 0 else 0
                    print(f"\n📊 Progress: {completed}/{len(urls)} ({completed/len(urls)*100:.1f}%) "
                          f"- {rate:.1f} URLs/sec - {success_rate:.1f}% success\n")
                    if state_path and base_state is not None:
                        try:
                            merged_state = dict(base_state)
                            merged_state.update(results)
                            save_state(state_path, merged_state)
                            print(f"💾 Partial state saved ({len(results)} updated)\n")
                        except Exception as e:
                            print(f"⚠️ Partial state save failed: {e}\n")
        finally:
            await page.close()
            await context.close()
            await browser.close()
    
    elapsed = time.time() - start_time
    success_rate = len(results) / len(urls) * 100 if len(urls) > 0 else 0
    
    print(f"✅ Completed in {elapsed:.1f}s - {len(results)} successful, {len(failed_urls)} failed")
    print(f"📊 Success rate: {success_rate:.1f}% ({len(results)}/{len(urls)})")
    
    if failed_urls:
        print(f"⚠️  {len(failed_urls)} URLs failed to scan:")
        for url, reason in list(failed_urls.items())[:5]:  # Show first 5 failures
            print(f"   • {reason}: {url[:60]}...")
        if len(failed_urls) > 5:
            print(f"   ... and {len(failed_urls) - 5} more failed URLs")
    
    return results, failed_urls

# ─── Main processing logic ────────────────────────────────────────────────
async def main():
    """Main async processing function"""
    print("🎟️ Ticketwatch starting...")
    
    # Load all URLs from file
    all_urls = load_lines(URL_FILE)
    
    # For batch system: scan ALL URLs in the batch file
    # For consolidated system: use smart selection
    if len(sys.argv) > 1 and sys.argv[1]:
        # Running with batch file - scan ALL URLs in this batch
        selected_urls = all_urls
        print(f"🎯 Batch mode: Scanning ALL {len(selected_urls)} URLs")
    else:
        # Running with consolidated urls.txt - use smart selection
        # Process all URLs in GitHub Actions, or up to 280 locally
        target_count = len(all_urls) if IS_GITHUB_ACTIONS else min(280, len(all_urls))
        try:
            selected_urls = select_urls_with_priority(all_urls, target_count)
            print(f"🎯 Consolidated mode: Selected {len(selected_urls)}/{len(all_urls)} URLs")
        except Exception as e:
            print(f"❌ URL selection failed: {e}, using all URLs")
            selected_urls = all_urls[:target_count]
    
    before = load_state(STATE_FILE)
    
    # Fetch selected URLs concurrently  
    after, failed_urls_with_reasons = await fetch_all_urls(
        selected_urls,
        state_path=STATE_FILE,
        base_state=before,
    )
    
    # Process results
    past_events = []  # Store past events for notification (but don't remove)
    changes = []
    ticket_type_changes = []   # (now, url, description)
    section_changes = []       # (now, url, [per-ticket-type changes], [types on sale]) multi-type events
    limit_alert_rows = []      # (now, url, alert, "NEW" | "CHANGED (was n)" | "STILL")
    ticket_data_missing = []   # (now, url) pages fetched but with no readable ticket data
    ticket_data_read = 0
    price_corrections = []     # (now, url, old_price, new_price) stored price fixed by the source switch
    
    for url, now in after.items():
        # Identify past shows (but don't remove them)
        if is_past(now["event_dt"]):
            past_events.append({
                "url": url,
                "title": now["title"],
                "event_dt": now["event_dt"]
            })
            # Continue processing (don't skip past events)
        
        # Check for changes
        old = before.get(url, {"price": None, "soldout": None})

        # Ticket type / tier changes and purchase-limit alerts (reported in their own sections)
        if now.get("ticket_data_ok"):
            ticket_data_read += 1
            if not is_past(now["event_dt"]):
                if is_multi_type(old, now):
                    # GA / GA PLUS / VIP on one event: report every ticket type, not just the first
                    type_rows = describe_section_changes(old, now)
                    if type_rows:
                        section_changes.append((now, url, type_rows, on_sale_summary(now)))
                else:
                    type_change = describe_ticket_type_change(old, now)
                    if type_change:
                        ticket_type_changes.append((now, url, type_change))
                for alert in now.get("limit_alerts") or []:
                    limit_alert_rows.append((now, url, alert, limit_alert_status(old, alert)))
        else:
            ticket_data_missing.append((now, url))

        # First scan with page-data prices: a stored price being corrected is not a price change
        old_cmp, now_cmp = without_ticket_fields(old), without_ticket_fields(now)
        if is_price_source_correction(old, now):
            price_corrections.append((now, url, old.get("price"), now.get("price")))
            old_cmp["price"] = now_cmp.get("price")

        # Only a real sold-out or price change is an alert. Date and title rewrites are saved, not sent.
        covered_by_types = (
            bool(section_changes) and section_changes[-1][1] == url
            and bool(old.get("soldout")) == bool(now.get("soldout"))
        )  # the per-ticket-type report already shows this price move
        if status_changed(old_cmp, now_cmp) and not covered_by_types:
            change = Change(
                title=now["title"],
                old_status=fmt(old),
                new_status=fmt(now),
                url=url,
                event_dt=now.get("event_dt")
            )
            changes.append(change)
        else:
            # Debug: show why no change was detected
            if IS_GITHUB_ACTIONS and len(changes) < 5:  # Only show first few for debugging
                print(f"🔍 No change for {now['title'][:30]}... - old: {fmt(old)}, new: {fmt(now)}")

    # ── Ticket limit alerts & ticket type / tier changes ──────────────────
    def _short_title(d: Dict[str, Any]) -> str:
        return (d.get("title") or "?").replace("Tickets for ", "").strip()[:60]

    def _short_date(d: Dict[str, Any]) -> str:
        try:
            return dtparse.parse(d["event_dt"]).strftime("%b %d") if d.get("event_dt") else "no date"
        except Exception:
            return "no date"

    print(f"\n🎟️  Ticket data read for {ticket_data_read}/{len(after)} fetched events")
    if ticket_data_missing:
        print(f"⚠️  No ticket data on {len(ticket_data_missing)} page(s) — tier/limit checks skipped for these:")
        for d, u in ticket_data_missing[:15]:
            print(f"   • {_short_title(d)} — {u}")
        if len(ticket_data_missing) > 15:
            print(f"   ... and {len(ticket_data_missing) - 15} more")

    if limit_alert_rows:
        print(f"\n🚨 TICKET LIMIT ALERTS ({len(limit_alert_rows)}) — fewer tickets selectable than the page limit, check manually:")
        for d, u, alert, status in sorted(limit_alert_rows, key=lambda r: (r[3] == "STILL", r[0].get("event_dt") or "")):
            print(f"   • [{status}] {_short_title(d)} ({_short_date(d)})")
            print(f"       {describe_limit_alert(alert)}")
            print(f"       {u}")
    else:
        print("✅ No ticket limit alerts")

    if section_changes:
        print(f"\n🎟️  CHANGES BY TICKET TYPE ({len(section_changes)} events):")
        for d, u, rows, _ in sorted(section_changes, key=lambda r: r[0].get("event_dt") or ""):
            print(f"   • {_short_date(d)} — {_short_title(d)}")
            for r in rows:
                print(f"       {describe_type_row(r)}")

    if ticket_type_changes:
        print(f"\n🎟️  TICKET TYPE / TIER CHANGES ({len(ticket_type_changes)}):")
        for d, u, desc in sorted(ticket_type_changes, key=lambda r: r[0].get("event_dt") or ""):
            print(f"   • {_short_title(d)} ({_short_date(d)})")
            print(f"       {desc}")
            print(f"       {u}")
    else:
        print("✅ No ticket type / tier changes")

    if price_corrections:
        print(f"\n🔧 PRICE CORRECTIONS ({len(price_corrections)}) — stored price fixed from page data, NOT a real price change:")
        for d, u, old_p, new_p in sorted(price_corrections, key=lambda r: r[0].get("event_dt") or ""):
            print(f"   • {_short_title(d)} ({_short_date(d)}): ${old_p:.2f} → ${new_p:.2f}  [{d.get('ticket_type')}]")
    print()

    telegram_ticket_alerts(limit_alert_rows, ticket_type_changes, price_corrections, section_changes)
    
    # Track failed URLs for priority next time
    successful_urls = set(after.keys())
    failed_urls = set(selected_urls) - successful_urls
    save_failed_urls(failed_urls)
    
    if failed_urls:
        print(f"🔴 {len(failed_urls)} URLs failed - will get priority next run")
    else:
        print("🟢 All selected URLs succeeded!")
    
    # Remove past events from batch
    past_event_urls = {e["url"] for e in past_events}
    if past_event_urls:
        all_urls = [u for u in all_urls if u not in past_event_urls]
    
    # Only re-sort URLs if we successfully fetched REAL data (not "Unknown Event")
    if after and len(after) > 0:
        # Check if we have any real event data (not just "Unknown Event" entries)
        real_events = [url for url, data in after.items() 
                      if data and data.get("title") and not data.get("title").startswith("Unknown Event")]
        
        if real_events:
            save_sorted_urls(URL_FILE, all_urls, after)
            print("✅ URLs re-sorted by date")
        else:
            print("⚠️ Skipping URL re-sort - no real event data found (all Unknown Events)")
    else:
        print("⚠️ Skipping URL re-sort due to fetch failure")
    
    # Report past events that were auto-removed
    if past_events:
        print(f"\n🗑️  Removed {len(past_events)} past event(s) from batch:")
        
        # Sort past events by how long ago they were
        sorted_past_events = sorted(past_events, key=lambda x: x["event_dt"] or "")
        
        cleanup_msg = f"""🗑️ Removed <b>{len(past_events)} past event(s)</b> from batch

🗓️ <b>Removed Events:</b>"""
        
        for i, event in enumerate(sorted_past_events[:8], 1):  # Show up to 8
            date_str = "No date"
            days_ago = ""
            if event["event_dt"]:
                try:
                    dt_obj = dtparse.parse(event["event_dt"])
                    date_str = dt_obj.strftime("%b %d, %Y")
                    days_passed = (dt.datetime.now(tz.tzutc()) - dt_obj).days
                    if days_passed > 0:
                        days_ago = f" ({days_passed} days ago)"
                except:
                    pass
            
            title = event['title'].replace("Tickets for ", "").strip()
            if len(title) > 35:
                title = title[:32] + "..."
            
            print(f"  • {title} ({date_str})")
            cleanup_msg += f"\n {i:2}. 📅 <b>{title}</b>"
            cleanup_msg += f"\n     🕐 {date_str}{days_ago}"
        
        if len(past_events) > 8:
            cleanup_msg += f"\n    ... and {len(past_events) - 8} more events"
        
        cleanup_msg += f"""

✅ Automatically removed from batch file."""
        
        for event in past_events:
            note_alert(
                "removed",
                title=event.get("title"),
                url=event.get("url"),
                event_dt=event.get("event_dt"),
            )
    
    # Save state (merge with previous to avoid wiping on failed scans, exclude past events)
    merged_state = dict(before)
    merged_state.update(after)
    for url in past_event_urls:
        merged_state.pop(url, None)
    save_state(STATE_FILE, merged_state)
    # State is saved here and committed by the GitHub Actions workflow after the scan.
    # Committing from inside the scan used to push to main and stop the run — including
    # the Telegram alerts — whenever that push failed.

    # Every scan lists every show (and ticket type) that is sold out right now. The digest marks
    # which ones are new since the last scan; the rest show again under "still sold out".
    for url in all_urls:
        s_now = merged_state.get(url)
        if not s_now or is_past(s_now.get("event_dt")):
            continue
        if s_now.get("soldout"):
            note_alert("soldout_now", title=s_now.get("title"), url=url, event_dt=s_now.get("event_dt"),
                       unchecked=url in failed_urls_with_reasons,
                       cancelled=bool(s_now.get("cancelled") or s_now.get("terminated")))
        else:
            gone_types = sold_out_sections(s_now)
            if gone_types:
                note_alert("type_soldout_now", title=s_now.get("title"), url=url,
                           event_dt=s_now.get("event_dt"), types=gone_types,
                           on_sale=on_sale_summary(s_now), unchecked=url in failed_urls_with_reasons)

    # Save batch stats for aggregation (exclude past events from counts)
    batch_stats = {
        "monitored_count": len(after) - len(past_event_urls),
        "failed_count": len(failed_urls_with_reasons),
        "sold_out_events": [],
        "failed_urls": []
    }
    
    # Collect sold-out events (exclude past events - they've been removed)
    for url, event_data in after.items():
        if url in past_event_urls:
            continue
        if event_data.get("soldout"):
            batch_stats["sold_out_events"].append({
                "url": url,
                "title": event_data.get("title", "Unknown Event"),
                "event_dt": event_data.get("event_dt")
            })
    
    # Collect failed URLs with reasons
    for url, reason in failed_urls_with_reasons.items():
        batch_stats["failed_urls"].append({
            "url": url,
            "reason": reason,
            "timestamp": dt.datetime.now().isoformat()
        })
    
    # Save stats to shared file for primary batch to aggregate
    if len(sys.argv) > 1 and sys.argv[1]:
        # For batch files, save in url_batches directory
        stats_file = f"{URL_FILE}.stats.json"
    else:
        # For consolidated urls.txt, save in root
        stats_file = "batch_stats.json"
    
    print(f"📊 Saving stats to: {stats_file}")
    with open(stats_file, "w") as f:
        json.dump(batch_stats, f, indent=2)
    print(f"✅ Stats saved: {batch_stats['monitored_count']} monitored, {len(batch_stats['sold_out_events'])} sold out, {batch_stats['failed_count']} failed")
    
    print(f"🔴 Found {len(batch_stats['sold_out_events'])} sold-out events in this batch")
    if batch_stats['failed_count'] > 0:
        print(f"⚠️  {batch_stats['failed_count']} URLs failed to scan - manual review needed")
    
    # Aggregate all batch stats (only for primary batch)
    is_primary = os.getenv("PRIMARY", "false").lower() == "true"
    if is_primary:
        # Collect stats from all batches
        total_monitored = 0
        total_failed = 0
        all_sold_out_events = []
        all_failed_urls = []
        
        # Check all possible batch stats files
        for batch_num in range(1, 6):  # batch1.txt to batch5.txt
            batch_stats_path = f"url_batches/batch{batch_num}.txt.stats.json"
            print(f"🔍 Checking: {batch_stats_path}")
            try:
                if os.path.exists(batch_stats_path):
                    with open(batch_stats_path, 'r') as f:
                        batch_data = json.load(f)
                        total_monitored += batch_data.get("monitored_count", 0)
                        total_failed += batch_data.get("failed_count", 0)
                        all_sold_out_events.extend(batch_data.get("sold_out_events", []))
                        all_failed_urls.extend(batch_data.get("failed_urls", []))
                        print(f"📊 Batch {batch_num}: {batch_data.get('monitored_count', 0)} monitored, {len(batch_data.get('sold_out_events', []))} sold out, {batch_data.get('failed_count', 0)} failed")
                else:
                    print(f"❌ File not found: {batch_stats_path}")
            except (FileNotFoundError, json.JSONDecodeError) as e:
                print(f"❌ Error reading {batch_stats_path}: {e}")
                # Batch file doesn't exist or is invalid, skip
                pass
        
        print(f"🎯 TOTAL AGGREGATED: {total_monitored} monitored, {len(all_sold_out_events)} sold out, {total_failed} failed")
        sold_out_events = all_sold_out_events
        failed_urls = all_failed_urls
        monitored_count = total_monitored
        failed_count = total_failed
    else:
        # Non-primary batches use their own counts
        sold_out_events = batch_stats["sold_out_events"] 
        failed_urls = batch_stats["failed_urls"]
        monitored_count = len(after)
        failed_count = len(failed_urls_with_reasons)
    
    # Handle notifications
    if changes:
        # Sort by event date (soonest first)
        changes.sort(key=lambda c: c.event_dt or "9999")
        
        print(f"\n🚨 {len(changes)} changes detected!")
        for change in changes:
            print(f"  • {change.title}: {change.old_status} → {change.new_status}")
        
        # Send batched notifications
        telegram_batch_changes(changes)
    else:
        print(f"\n✅ No changes detected")
        print(f"📊 Monitored {len(after)} events")
        print(f"🔍 Debug: before={len(before)} entries, after={len(after)} entries")
        
        # Show sample of current data
        if after:
            sample_url = list(after.keys())[0]
            sample_data = after[sample_url]
            print(f"📋 Sample data: {sample_data}")
            print(f"📋 Sample formatted: {fmt(sample_data)}")
        
    if failed_urls and is_primary:
        for failed_url in failed_urls:
            note_alert("failed", url=failed_url.get("url"), reason=failed_url.get("reason") or "Could not scan")

    if not changes and is_primary:
        print("✅ No changes detected")
        print(f"📊 Monitored {monitored_count} events, {len(sold_out_events)} sold out, {failed_count} failed")
        note_alert("health", monitored=monitored_count, sold_out=len(sold_out_events), failed=failed_count)

    flush_pending_alerts()

def run_main():
    """Wrapper to run async main function"""
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n⏹️ Stopped by user")
    except Exception as e:
        print(f"💥 Error: {e}")
        telegram_push("Ticketwatch Error", f"💥 System error: {e}")
        raise

# ──────────────────────────────────────────────────────────────────────────
if __name__ == "__main__":
    if len(sys.argv) > 2 and sys.argv[1] == "--send-queued-alerts":
        send_queued_alerts(sys.argv[2])
    else:
        run_main()