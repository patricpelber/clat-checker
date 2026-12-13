#!/usr/bin/env python3
"""
CLAT result checker.

Checks the official Consortium of NLUs website every few minutes and sends
push notifications to your phone through ntfy (https://ntfy.sh):

  * URGENT (loud) alert when a new "result" / "scorecard" / "rank list" link appears
  * normal alert when any other new notice is posted (e.g. final answer key)
  * "still running" heartbeat every few hours
  * warning if the site can't be reached for a while, and "back online" after

Only uses the Python standard library - nothing to install.

Environment variables:
  NTFY_TOPIC        your private ntfy topic name (phone app alerts)
  WA_PHONE          your WhatsApp number with country code, e.g. +919876543210
  WA_APIKEY         your CallMeBot API key (free) - WhatsApp alerts
  STOAT_TOKEN       your Stoat bot token            - Stoat alerts
  STOAT_CHANNEL     the Stoat channel ID to post in
  CHECK_EVERY_SEC   seconds between checks          (default 120)
  RUN_FOR_MIN       how long one run loops, minutes  (default 340)
  HEARTBEAT_HOURS   hours between "still running"    (default 3)
  MODE              "watch" (default), "test" (send a fake loud alert), "once"
"""

import hashlib
import json
import os
import re
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timedelta, timezone
from html.parser import HTMLParser
from urllib.parse import urlencode, urljoin

# ---------------------------------------------------------------- settings
PAGES = [
    "https://consortiumofnlus.ac.in/clat-2027/",
    "https://consortiumofnlus.ac.in/",
]
SITE = "https://consortiumofnlus.ac.in/"

# A new link whose text or URL matches this means the result is (very likely) out.
RESULT_RE = re.compile(
    r"result|score\s*-?\s*card|rank\s*list|merit\s*list|marks\s*statement",
    re.IGNORECASE,
)
# Ignore old-cycle links so a leftover "CLAT 2026 result" never triggers.
OLD_YEAR_RE = re.compile(r"20(1\d|2[0-6])(?!\d)")
# ...unless the same text also mentions 2027.
THIS_YEAR_RE = re.compile(r"2027")

STATE_FILE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "state.json")
IST = timezone(timedelta(hours=5, minutes=30))
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")

TOPIC = os.environ.get("NTFY_TOPIC", "").strip()
WA_PHONE = os.environ.get("WA_PHONE", "").strip().replace(" ", "")
WA_APIKEY = os.environ.get("WA_APIKEY", "").strip()
STOAT_TOKEN = os.environ.get("STOAT_TOKEN", "").strip()
STOAT_CHANNEL = os.environ.get("STOAT_CHANNEL", "").strip()
# Stoat (formerly Revolt) is moving its API after the rebrand, so try each.
STOAT_APIS = [b for b in [os.environ.get("STOAT_API", "").strip().rstrip("/"),
                          "https://api.stoat.chat", "https://stoat.chat/api",
                          "https://api.revolt.chat"] if b]
CHECK_EVERY = int(os.environ.get("CHECK_EVERY_SEC", "120"))
RUN_FOR = int(os.environ.get("RUN_FOR_MIN", "340")) * 60
HEARTBEAT = float(os.environ.get("HEARTBEAT_HOURS", "3")) * 3600
MODE = os.environ.get("MODE", "watch").strip().lower()

URGENT_REPEATS = 10         # loud alarms sent when result found
URGENT_GAP_SEC = 60         # seconds between the loud alarms
FAILS_BEFORE_WARNING = 5    # consecutive failed checks before "can't reach site"


def now_ist():
    return datetime.now(IST).strftime("%d %b %I:%M %p IST")


def log(msg):
    print(f"[{now_ist()}] {msg}", flush=True)


# ---------------------------------------------------------------- notify
def whatsapp(text):
    """Send a WhatsApp message to yourself via CallMeBot (free, personal use)."""
    if not (WA_PHONE and WA_APIKEY):
        return False
    url = ("https://api.callmebot.com/whatsapp.php?"
           + urlencode({"phone": WA_PHONE, "text": text, "apikey": WA_APIKEY}))
    for attempt in range(3):
        try:
            req = urllib.request.Request(url, headers={"User-Agent": UA})
            with urllib.request.urlopen(req, timeout=40) as r:
                body = r.read().decode("utf-8", "replace")
            if "error" in body.lower() and "queued" not in body.lower():
                log(f"whatsapp API said: {body[:200]}")
            else:
                log("whatsapp sent")
                return True
        except Exception as e:  # noqa: BLE001
            log(f"whatsapp failed (try {attempt + 1}): {e}")
        time.sleep(5)
    return False


def stoat(text):
    """Post a message to your Stoat channel through your own bot."""
    if not (STOAT_TOKEN and STOAT_CHANNEL):
        return False
    data = json.dumps({"content": text[:1900]}).encode("utf-8")
    for base in STOAT_APIS:
        req = urllib.request.Request(
            f"{base}/channels/{STOAT_CHANNEL}/messages", data=data, method="POST",
            headers={"X-Bot-Token": STOAT_TOKEN, "Content-Type": "application/json",
                     "User-Agent": UA})
        for attempt in range(2):
            try:
                with urllib.request.urlopen(req, timeout=30) as r:
                    log(f"stoat sent via {base} ({r.status})")
                    if STOAT_APIS[0] != base:      # remember the one that works
                        STOAT_APIS.remove(base)
                        STOAT_APIS.insert(0, base)
                    return True
            except urllib.error.HTTPError as e:
                body = e.read().decode("utf-8", "replace")[:200]
                log(f"stoat {base} HTTP {e.code}: {body}")
                if e.code == 429:
                    time.sleep(11)
                    continue
                break
            except Exception as e:  # noqa: BLE001
                log(f"stoat {base} failed: {e}")
                break
    return False


def notify(title, message, priority=3, tags="", click=SITE, wa=True):
    """Send to ntfy (phone app), plus WhatsApp and Stoat if set up."""
    if wa:
        icon = {5: "\U0001F6A8", 4: "\U0001F514", 3: "\u2139\uFE0F",
                2: "\u2705"}.get(priority, "")
        whatsapp(f"{icon} *{title}*\n{message}")
        stoat(f"{icon} **{title}**\n{message}\n{click}")
    return ntfy_send(title, message, priority, tags, click)


def ntfy_send(title, message, priority=3, tags="", click=SITE):
    """Send a push notification via ntfy. priority 5 = urgent/loud."""
    if not TOPIC:
        log(f"(no NTFY_TOPIC set) would notify: {title} | {message}")
        return False
    headers = {
        # header values must be plain ASCII - emojis go in Tags instead
        "Title": title.encode("ascii", "ignore").decode(),
        "Priority": str(priority),
        "Click": click,
    }
    if tags:
        headers["Tags"] = tags
    req = urllib.request.Request(
        f"https://ntfy.sh/{TOPIC}", data=message.encode("utf-8"),
        headers=headers, method="POST")
    for attempt in range(3):
        try:
            with urllib.request.urlopen(req, timeout=20) as r:
                log(f"notified ({r.status}): {title}")
                return True
        except Exception as e:  # noqa: BLE001
            log(f"notify failed (try {attempt + 1}): {e}")
            time.sleep(3)
    return False


# ---------------------------------------------------------------- parsing
class LinkParser(HTMLParser):
    def __init__(self, base):
        super().__init__()
        self.base = base
        self.links = []          # (text, href)
        self._href = None
        self._buf = []

    def handle_starttag(self, tag, attrs):
        if tag == "a":
            self._href = dict(attrs).get("href") or ""
            self._buf = []

    def handle_data(self, data):
        if self._href is not None:
            self._buf.append(data)

    def handle_endtag(self, tag):
        if tag == "a" and self._href is not None:
            text = " ".join("".join(self._buf).split())
            href = urljoin(self.base, self._href.strip())
            if text or href:
                self.links.append((text, href))
            self._href = None


def link_key(text, href):
    return hashlib.sha1(f"{text}|{href}".encode()).hexdigest()[:16]


def is_result_link(text, href):
    blob = f"{text} {href}"
    if not RESULT_RE.search(blob):
        return False
    if OLD_YEAR_RE.search(blob) and not THIS_YEAR_RE.search(blob):
        return False
    return True


def is_noise(text, href):
    """Skip menu/social/anchor links so 'new notice' alerts stay meaningful."""
    if href.startswith(("javascript:", "mailto:", "tel:")) or href.endswith("#"):
        return True
    if not href.startswith(SITE) and "consortiumofnlus" not in href:
        return True
    return len(text) < 4


def fetch(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA,
                                               "Cache-Control": "no-cache"})
    with urllib.request.urlopen(req, timeout=30) as r:
        return r.read().decode("utf-8", "replace")


def scan():
    """Return dict key -> (text, href) of all links across PAGES.
    Raises if *no* page could be fetched."""
    found, errors = {}, []
    for url in PAGES:
        try:
            p = LinkParser(url)
            p.feed(fetch(url))
            for text, href in p.links:
                found[link_key(text, href)] = (text, href)
        except urllib.error.HTTPError as e:
            if e.code == 404:
                continue            # optional page doesn't exist yet - fine
            errors.append(f"{url}: HTTP {e.code}")
        except Exception as e:      # noqa: BLE001
            errors.append(f"{url}: {e}")
    if not found:
        raise RuntimeError("; ".join(errors) or "no links found on any page")
    return found


# ---------------------------------------------------------------- state
def load_state():
    try:
        with open(STATE_FILE) as f:
            return json.load(f)
    except (FileNotFoundError, json.JSONDecodeError):
        return {}


def save_state(state):
    with open(STATE_FILE, "w") as f:
        json.dump(state, f, indent=1, sort_keys=True)


# ---------------------------------------------------------------- main loop
def main():
    if MODE == "test":
        notify("TEST: CLAT RESULT IS OUT (test alert)",
               "This is a test of the loud alert. If you heard it, you're set up. "
               "Tap to open the CLAT site.", priority=5,
               tags="rotating_light,loudspeaker")
        notify("Test: still-running message",
               "This is what the regular 'still running' message looks like.",
               priority=2, tags="white_check_mark", wa=False)
        return

    state = load_state()
    known = state.get("known", {})                  # key -> [text, href]
    alerted = state.get("result_alerted", False)
    urgent_left = state.get("urgent_left", 0)
    last_hb = state.get("last_heartbeat", 0)
    fails = 0
    warned_down = state.get("warned_down", False)
    checks_since_hb = state.get("checks_since_hb", 0)
    first_run = not known
    announced = first_run       # first-ever run sends its own "LIVE" message

    start = time.time()
    end = start + (60 if MODE == "once" else RUN_FOR)
    log(f"Starting. first_run={first_run}, result_alerted={alerted}")

    while True:
        try:
            links = scan()
            fails = 0
            checks_since_hb += 1
            if warned_down:
                notify("CLAT checker: site reachable again",
                       f"Back online at {now_ist()}. Checking continues.",
                       priority=3, tags="white_check_mark")
                warned_down = False

            if not announced:
                notify("CLAT checker started",
                       f"Started {now_ist()}. Site reachable, checking every "
                       f"{CHECK_EVERY // 60} min. "
                       + ("Result already found earlier." if alerted
                          else "No result yet."),
                       priority=2, tags="arrow_forward", wa=False)  # silent
                announced = True

            if first_run:
                known = {k: list(v) for k, v in links.items()}
                result_like = [t for t, h in links.values() if is_result_link(t, h)]
                notify("CLAT checker is LIVE",
                       f"Started {now_ist()}. Watching {len(links)} links on the "
                       f"CLAT site, checking every {CHECK_EVERY // 60} min.\n"
                       + (f"Result-like links already there (ignored): "
                          f"{'; '.join(result_like[:5])}" if result_like
                          else "No result link on the site yet."),
                       priority=3, tags="rocket")
                first_run = False
                last_hb = time.time()
                checks_since_hb = 0
            else:
                new = {k: v for k, v in links.items() if k not in known}
                result_new = [(t, h) for t, h in new.values() if is_result_link(t, h)]
                other_new = [(t, h) for t, h in new.values()
                             if not is_result_link(t, h) and not is_noise(t, h)]

                if result_new and not alerted:
                    alerted = True
                    urgent_left = URGENT_REPEATS
                    state["result_links"] = result_new
                    log(f"RESULT FOUND: {result_new}")

                if other_new:
                    lines = "\n".join(f"- {t or h}" for t, h in other_new[:5])
                    notify("New notice on CLAT website",
                           f"{lines}\n(Not the result yet, but keep an eye out.)",
                           priority=4, tags="bell", click=other_new[0][1])

                for k in new:
                    known[k] = list(new[k])

            if urgent_left > 0:
                t, h = state.get("result_links", [["", SITE]])[0]
                notify("CLAT RESULT IS OUT!",
                       f"New on the official site: {t or h}\n{h}\n"
                       f"Tap to open. (alert {URGENT_REPEATS - urgent_left + 1}"
                       f"/{URGENT_REPEATS})",
                       priority=5, tags="rotating_light,tada", click=h)
                urgent_left -= 1

        except Exception as e:      # noqa: BLE001
            fails += 1
            log(f"check failed ({fails}): {e}")
            if fails >= FAILS_BEFORE_WARNING and not warned_down:
                notify("CLAT checker: can't reach the CLAT site",
                       f"{fails} checks in a row failed (last: {str(e)[:150]}). "
                       "The site may be down or overloaded - this often happens "
                       "right when results come out, so check it yourself too. "
                       "I'll keep trying and tell you when it's back.",
                       priority=4, tags="warning")
                warned_down = True

        # heartbeat
        if time.time() - last_hb >= HEARTBEAT:
            status = ("site reachable" if fails == 0
                      else f"site NOT reachable for last {fails} checks")
            notify("CLAT checker: still running",
                   f"All good at {now_ist()}. {checks_since_hb} successful checks "
                   f"since last update, {status}. "
                   + ("Result already found." if alerted else "No result yet."),
                   priority=2, tags="white_check_mark", wa=False)   # silent
            last_hb = time.time()
            checks_since_hb = 0

        state.update(known=known, result_alerted=alerted, urgent_left=urgent_left,
                     last_heartbeat=last_hb, warned_down=warned_down,
                     checks_since_hb=checks_since_hb, last_check=now_ist())
        save_state(state)

        wait = URGENT_GAP_SEC if urgent_left > 0 else CHECK_EVERY
        if time.time() + wait > end:
            break
        time.sleep(wait)

    log("Run finished; the next scheduled run continues the watch.")


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(0)
