# /// script
# requires-python = ">=3.10"
# dependencies = [
#   "flask",
#   "google-auth",
#   "google-auth-oauthlib",
#   "requests",
#   "setproctitle",
# ]
# ///
"""
Inbox — a Google Inbox clone over the Gmail API.

Triage model mirrors Inbox-by-Gmail semantics on top of native Gmail labels:
  Done   = remove the INBOX label (archive)
  Pin    = STARRED label
  Snooze = remove INBOX + add "Snoozed" label; a background scheduler re-adds
           INBOX when the snooze time arrives (state in snooze.db)
  Bundles = native Gmail categories (Promotions/Social/Updates/Forums) plus a
           light keyword classifier for Travel / Purchases / Finance.

Send-to-Things builds a things:///add deep link whose notes carry a backlink
that reopens the exact thread in this app (inboxclone://thread/<id>), with a
Gmail web permalink as the fallback.
"""
try:
    import setproctitle
    setproctitle.setproctitle("Inbox Server")
except ImportError:
    pass  # cosmetic process name only; never block startup on it
import base64
import functools
import html as _htmlmod
import ipaddress
import json
import logging
import os
import re
import secrets
import queue
import shlex
import shutil
import socket
import sqlite3
import subprocess
from collections import OrderedDict, deque
import threading
import time
from datetime import datetime, timezone
from email.message import EmailMessage
from email.utils import formataddr, getaddresses, parsedate_to_datetime
from html.parser import HTMLParser as _HTMLParser
from urllib.parse import quote, unquote, urlencode, urljoin, urlparse

import random
from concurrent.futures import ThreadPoolExecutor

logging.basicConfig(level=logging.INFO, format="%(asctime)s [%(levelname)s] %(message)s")
log = logging.getLogger("inbox")

import requests
from flask import Flask, Response, jsonify, redirect, render_template, request, send_from_directory
from google.auth.transport.requests import AuthorizedSession, Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow

import otp

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
HERE = os.path.dirname(os.path.abspath(__file__))
CRED_DIR = os.path.join(HERE, "credentials")
CLIENT_SECRET = os.path.join(CRED_DIR, "client_secret.json")
TOKEN_PATH = os.path.join(CRED_DIR, "token.json")
DB_PATH = os.path.join(HERE, "snooze.db")
PORT = 5008
# How many starred inbox messages the Pinned section pulls outside the normal page.
# A pin list longer than this stopped being a shortlist, so the tail can page in.
PINNED_MAX = 50

SCOPES = [
    "https://www.googleapis.com/auth/gmail.modify",         # read, label, archive
    "https://www.googleapis.com/auth/gmail.send",           # send / reply
    "https://www.googleapis.com/auth/gmail.settings.basic",  # create filters (re-label)
]

CATEGORY_BUNDLES = {
    "CATEGORY_PROMOTIONS": "Promos",
    "CATEGORY_SOCIAL": "Social",
    "CATEGORY_UPDATES": "Updates",
    "CATEGORY_FORUMS": "Forums",
}
# Bundle display order + icons (Material icon ligatures rendered on the client)
BUNDLE_META = {
    "Travel": {"icon": "flight", "color": "#9C27B0"},
    "Purchases": {"icon": "local_offer", "color": "#795548"},
    "Finance": {"icon": "attach_money", "color": "#679F38"},
    "Social": {"icon": "people", "color": "#DB4437"},
    "Updates": {"icon": "notifications", "color": "#FF6839"},
    "Promos": {"icon": "loyalty", "color": "#00BCD4"},
    "Forums": {"icon": "forum", "color": "#3F51B5"},
}
BUNDLE_ORDER = ["Travel", "Purchases", "Finance", "Promos", "Social", "Updates", "Forums"]
VALID_BUNDLES = set(BUNDLE_ORDER) | {"Primary"}

# User-applied re-label overrides live in Gmail labels named "Bundle/<name>".
# They win over the keyword heuristic and native categories in _bundle_for.
BUNDLE_LABEL_PREFIX = "Bundle/"
_bundle_label_by_id = {}      # Gmail labelId -> bundle name
_bundle_labels_loaded = False
_bundle_lock = threading.Lock()  # guards the _bundle_label_by_id dict across threads

# Light keyword classifiers for the Inbox-only bundles Gmail has no native label for
TRAVEL_RE = re.compile(r"\b(flight|itinerary|boarding|reservation|hotel|booking|check-?in|airline|trip|departure|gate)\b", re.I)
PURCHASE_RE = re.compile(r"\b(order|shipped|delivery|tracking|receipt|your package|dispatched|invoice|out for delivery)\b", re.I)
FINANCE_RE = re.compile(r"\b(statement|payment|invoice|balance|transaction|deposit|bank|credit card|autopay|bill is)\b", re.I)

# Highlight chips — lightweight heuristic stand-in for Inbox's schema.org/ML highlights
PRICE_RE = re.compile(r"\$\s?\d[\d,]*(?:\.\d{2})?")
TRACK_RE = re.compile(r"\b(out for delivery|arriving today|arriving|delivered|has shipped|shipped|on its way|tracking)\b", re.I)
FLIGHT_HL_RE = re.compile(r"\b(flight|boarding|departs?|gate|check[- ]?in)\b", re.I)
ORDER_RE = re.compile(r"\border\s*#?\s*[\w-]{3,}", re.I)


def compute_highlights(subject, snippet, bundle):
    blob = f"{subject} {snippet}"
    chips = []
    if bundle == "Travel" or FLIGHT_HL_RE.search(blob):
        chips.append({"icon": "flight", "text": "Travel"})
    tm = TRACK_RE.search(blob)
    if tm:
        chips.append({"icon": "local_shipping", "text": tm.group(0).title()})
    om = ORDER_RE.search(blob)
    if om:
        chips.append({"icon": "receipt_long", "text": om.group(0).strip()[:22]})
    pm = PRICE_RE.search(blob)
    if pm:
        chips.append({"icon": "payments", "text": pm.group(0).replace(" ", "")})
    seen, out = set(), []
    for c in chips:
        if c["icon"] in seen:
            continue
        seen.add(c["icon"])
        out.append(c)
    return out[:2]


app = Flask(__name__)
# Don't let the (WKWebView/browser) client cache static JS/CSS — otherwise it can
# run stale code after an update. Combined with the ?v= query, this keeps it fresh.
app.config["SEND_FILE_MAX_AGE_DEFAULT"] = 0
_user_email = None
_user_name = None    # display name from Gmail's "Send mail as" settings

# ----------------------------------------------------------------------------
# Gmail REST client (raw HTTPS via google-auth's AuthorizedSession — no
# google-api-python-client / httplib2 / discovery doc, which keeps RAM low).
# requests/urllib3 is thread-safe for issuing requests, so one session is shared.
# ----------------------------------------------------------------------------
BASE = "https://gmail.googleapis.com/gmail/v1/users/me"
_session = None
_session_lock = threading.Lock()
_RATE_REASONS = {"rateLimitExceeded", "userRateLimitExceeded", "quotaExceeded", "backendError"}


class GmailHTTPError(Exception):
    def __init__(self, status, body):
        self.status = status
        self.body = body or ""
        super().__init__(f"Gmail {status}: {self.body[:200]}")


def _persist_creds(creds):
    """Atomic 0600 write of creds to TOKEN_PATH: create with restrictive perms from
    the start (no world-readable window between open() and chmod), then rename into
    place."""
    tmp = TOKEN_PATH + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())
    os.replace(tmp, TOKEN_PATH)


class _PersistingCredentials(Credentials):
    """Credentials that write themselves back to disk after every refresh. The app is
    a long-running server, so google-auth silently refreshes the access token in
    memory roughly hourly; without this, those refreshes never reach token.json,
    leaving the on-disk token perpetually stale and forcing every cold start to hit
    the network to refresh before it can serve a single request (fragile if the
    network blips at startup)."""
    def refresh(self, request):
        super().refresh(request)
        try:
            _persist_creds(self)
        except Exception:
            log.warning("could not persist refreshed token", exc_info=True)


def _load_or_consent_creds():
    creds = None
    granted = []
    if os.path.exists(TOKEN_PATH):
        creds = _PersistingCredentials.from_authorized_user_file(TOKEN_PATH, SCOPES)
        try:
            granted = json.load(open(TOKEN_PATH)).get("scopes") or []
        except Exception:
            granted = []
    # Re-consent if a new scope was added since the token was minted (read granted
    # scopes from the file — creds.scopes just echoes what we passed in).
    have_scopes = bool(creds) and set(SCOPES).issubset(set(granted))
    if not (creds and creds.valid and have_scopes):
        if creds and creds.expired and creds.refresh_token and have_scopes:
            creds.refresh(Request())  # _PersistingCredentials.refresh writes it back
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CLIENT_SECRET, SCOPES)
            base = flow.run_local_server(port=0, prompt="consent")
            # Re-wrap so this session's future auto-refreshes also persist.
            creds = _PersistingCredentials.from_authorized_user_info(
                json.loads(base.to_json()), SCOPES)
            _persist_creds(creds)
    return creds


def get_session():
    global _session, _user_email, _user_name
    if _session is not None:
        return _session
    with _session_lock:
        if _session is None:
            _session = AuthorizedSession(_load_or_consent_creds())
    if _user_email is None:
        try:
            _user_email = gget("/profile").get("emailAddress")
        except Exception:
            pass
    if _user_name is None:
        _user_name = os.environ.get("INBOX_FROM_NAME") or _lookup_display_name()
    return _session


def _lookup_display_name():
    """The name recipients see beside the address. /profile knows only the address,
    so without this outgoing mail goes out as a bare "From: someone@gmail.com" and
    every client renders the raw address.

    Gmail's compose window uses the Google Account profile name, which the Gmail API
    doesn't expose (it's People API, behind a second consent screen). Two sources
    that need no extra scope: the "Send mail as" displayName, which Gmail fills in
    only when it overrides the account name, and failing that the From header Gmail
    itself wrote on already-sent mail. Returns "" if neither pans out — the send
    still works, it just goes out unnamed as before."""
    try:
        for sa in gget("/settings/sendAs").get("sendAs", []):
            if sa.get("isPrimary") and sa.get("displayName"):
                return sa["displayName"]
    except Exception:
        pass
    try:
        for m in gget("/messages", labelIds="SENT", maxResults=5).get("messages", []):
            msg = gget(f"/messages/{m['id']}", format="metadata", metadataHeaders=["From"])
            name, _ = _parse_addr(_header(msg.get("payload", {}).get("headers", []), "From"))
            # _parse_addr echoes the address back when there's no name phrase.
            if name and "@" not in name:
                return name
    except Exception:
        pass
    return ""


def get_service():  # back-compat: ensures auth is ready and returns the session
    return get_session()


def _is_rate(resp):
    try:
        reasons = {e.get("reason") for e in resp.json().get("error", {}).get("errors", [])}
        if reasons & _RATE_REASONS:
            return True
    except Exception:
        pass
    return "rateLimitExceeded" in resp.text or "Quota exceeded" in resp.text


# Gmail's real price list, measured in Cloud Monitoring on 2026-11-26: a message or
# draft get costs about 50 "Total Query Cost" units (the published table says 5), a
# thread get about 100, a list about 5, a history poll 2. The limit is 6,000 units per
# minute per user, and the iPhone and Android apps spend from the same 6,000. Without a
# budget one cold list (50 gets) plus its 50 body scans went over the limit, and every
# request then sat in exponential backoff for half a minute.
QUOTA_FG_BUDGET = 5400   # units per rolling minute this process may spend (Gmail: 6,000)
QUOTA_BG_BUDGET = 3000   # background stops here: a cold list (2,500) still fits
_quota_lock = threading.Lock()
_quota_log = deque()     # (monotonic time, units)
_quota_hold = {"until": 0.0}
_bg = threading.local()  # .on = True in background threads (scans, warm-up, contacts)
_ITEM_PATH = re.compile(r"^/(messages|drafts)/[^/]+$")


def _background_work(fn):
    """Run fn inside the background budget, and put the thread's flag back after."""
    @functools.wraps(fn)
    def wrapper(*a, **kw):
        prev = getattr(_bg, "on", False)
        _bg.on = True
        try:
            return fn(*a, **kw)
        finally:
            _bg.on = prev
    return wrapper


def _quota_cost(method, path):
    if method == "GET" and _ITEM_PATH.match(path):
        return 50
    if method == "GET" and path.startswith("/threads/"):
        return 100
    if path.endswith("/send"):
        return 100
    return 5


def _quota_spent(now):
    while _quota_log and now - _quota_log[0][0] >= 60:
        _quota_log.popleft()
    return sum(u for _, u in _quota_log)


def _quota_take(cost):
    """Block until this process's rolling-minute spend leaves room for `cost`."""
    budget = QUOTA_BG_BUDGET if getattr(_bg, "on", False) else QUOTA_FG_BUDGET
    while True:
        with _quota_lock:
            now = time.monotonic()
            spent = _quota_spent(now)
            hold = _quota_hold["until"] - now
            if hold <= 0 and (spent + cost <= budget or not _quota_log):
                _quota_log.append((now, cost))
                return
            wait = hold if hold > 0 else 60 - (now - _quota_log[0][0]) + 0.05
        time.sleep(min(max(wait, 0.05), 2.0))


def _quota_exceeded(seconds=15.0):
    """Gmail said no: every thread waits, so a storm of 8 workers backing off on their
    own does not keep the minute's counter full."""
    with _quota_lock:
        _quota_hold["until"] = max(_quota_hold["until"], time.monotonic() + seconds)


def _error_response(e):
    """JSON error for the web client. A quota refusal gets one plain sentence, not
    Gmail's raw 403 body."""
    text = str(e)
    if "Quota exceeded" in text or "rateLimitExceeded" in text:
        return jsonify({"error": "Gmail's per-minute limit was reached. "
                                 "This list loads again in about a minute.",
                        "quota": True}), 503
    return jsonify({"error": text}), 500


def _request(method, path, tries=6, **kw):
    s = get_session()
    url = BASE + path
    cost = _quota_cost(method, path)
    for attempt in range(tries):
        _quota_take(cost)
        try:
            r = s.request(method, url, timeout=30, **kw)
        except requests.RequestException as e:
            if attempt == tries - 1:
                raise
            delay = min(32.0, 2 ** attempt) + random.uniform(0, 0.5)
            log.warning("gmail %s %s: %s, retry %d in %.1fs", method, path, type(e).__name__,
                        attempt + 1, delay)
            time.sleep(delay)
            continue
        if r.status_code in (429, 500, 502, 503, 504) or (r.status_code == 403 and _is_rate(r)):
            if r.status_code in (403, 429):
                _quota_exceeded()
            if attempt == tries - 1:
                raise GmailHTTPError(r.status_code, r.text)
            delay = min(32.0, 2 ** attempt) + random.uniform(0, 0.5)
            # Logged because a rate-limit storm was invisible here before: it showed only
            # as requests that finished late, all at once.
            log.warning("gmail %s %s: HTTP %s, retry %d in %.1fs", method, path, r.status_code,
                        attempt + 1, delay)
            time.sleep(delay)
            continue
        if r.status_code >= 400:
            raise GmailHTTPError(r.status_code, r.text)
        return r
    raise ValueError(f"_request needs tries >= 1, got {tries}")


def _json(r):
    # Gmail answers 204 with no body where a list is empty (settings/filters on an
    # account with no filter), so an empty body is an empty object.
    return r.json() if r.content else {}


def gget(path, **params):
    return _json(_request("GET", path, params=(params or None)))


def gpost(path, json=None):
    return _json(_request("POST", path, json=json))


def gput(path, json=None):
    return _json(_request("PUT", path, json=json))


def gdelete(path):
    _request("DELETE", path)
    return {}


def gmail_permalink(thread_id):
    return f"https://mail.google.com/mail/u/0/#all/{thread_id}"


def _is_safe_public_url(url, allow_http=False):
    """SSRF guard for sender-supplied URLs. Requires a hostname that resolves only to
    public, non-loopback addresses, and https unless allow_http is set. Plain http is
    admitted for GETs that follow a sender's click tracker (HungerRush, SendGrid and
    friends still mail http:// links; the first hop is theirs to upgrade). POSTs stay
    https-only, as RFC 8058 requires."""
    try:
        p = urlparse(url)
        schemes = ("https", "http") if allow_http else ("https",)
        if p.scheme not in schemes or not p.hostname:
            return False
        port = p.port or (80 if p.scheme == "http" else 443)
        # Resolve every A/AAAA record and reject if any is private/loopback/link-local.
        infos = socket.getaddrinfo(p.hostname, port, proto=socket.IPPROTO_TCP)
        for *_, sockaddr in infos:
            ip = ipaddress.ip_address(sockaddr[0])
            if (ip.is_private or ip.is_loopback or ip.is_link_local
                    or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
                return False
        return bool(infos)
    except Exception:
        return False


# ----------------------------------------------------------------------------
# Message parsing helpers
# ----------------------------------------------------------------------------
def _header(headers, name):
    for h in headers:
        if h.get("name", "").lower() == name.lower():
            return h.get("value", "")
    return ""


def _parse_addr(value):
    # "Jane Doe <jane@x.com>" -> ("Jane Doe", "jane@x.com")
    m = re.match(r"\s*\"?([^\"<]*)\"?\s*<([^>]+)>", value or "")
    if m:
        name = m.group(1).strip() or m.group(2).strip()
        return name, m.group(2).strip()
    return (value or "").strip(), (value or "").strip()


def _domain(addr):
    return addr.rsplit("@", 1)[-1].strip(" <>").lower() if "@" in (addr or "") else ""


def _fmt_full_date(date_str):
    # Gmail's details popup: "Oct 19, 2026, 5:29 PM"
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone().strftime("%b %-d, %Y, %-I:%M %p")
    except Exception:
        return date_str or ""


def message_details(headers):
    """The rows of Gmail's "show details" popup, from one message's headers.

    mailed-by is the SPF envelope domain (smtp.mailfrom, else Return-Path). signed-by
    is the passing DKIM domain, preferring the one aligned with From the way Gmail does.
    security is TLS when Google's own Received hop says the message arrived encrypted.
    Rows Gmail would leave out (empty headers, our own sent copies) are left out too."""
    _, from_addr = _parse_addr(_header(headers, "From"))
    from_dom = _domain(from_addr)
    auth = " ".join(h.get("value", "") for h in headers
                    if h.get("name", "").lower() == "authentication-results"
                    and "mx.google.com" in h.get("value", ""))
    mailed_by = ""
    m = re.search(r"smtp\.mailfrom=([^\s;]+)", auth)
    if m:
        mailed_by = _domain(m.group(1)) or m.group(1).lower()
    elif auth:
        mailed_by = _domain(_header(headers, "Return-Path"))
    signers = [d.lower() for d in re.findall(r"dkim=pass[^;]*?header\.(?:i|d)=@?([^\s;]+)", auth)]
    signers = [s.rsplit("@", 1)[-1] for s in signers]
    signed_by = ""
    if signers:
        signed_by = next((s for s in signers if s == from_dom), None) \
            or next((s for s in signers if from_dom.endswith("." + s) or s.endswith("." + from_dom)), None) \
            or signers[0]
    security = ""
    for h in headers:
        if h.get("name", "").lower() != "received":
            continue
        v = h.get("value", "")
        if "by mx.google.com" in v:
            if re.search(r"version=TLS|Google Transport Security|\bE?SMTPS\b", v):
                security = "Standard encryption (TLS)"
            break
    rows = {
        "from": _header(headers, "From"),
        "replyTo": _header(headers, "Reply-To"),
        "to": _header(headers, "To"),
        "cc": _header(headers, "Cc"),
        "bcc": _header(headers, "Bcc"),
        "date": _fmt_full_date(_header(headers, "Date")),
        "subject": _header(headers, "Subject"),
        "mailedBy": mailed_by,
        "signedBy": signed_by,
        "security": security,
    }
    return {k: v for k, v in rows.items() if v}


def _fmt_time(date_str):
    try:
        dt = parsedate_to_datetime(date_str)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        local = dt.astimezone()
        now = datetime.now().astimezone()
        if local.date() == now.date():
            return local.strftime("%-I:%M %p")
        if (now.date() - local.date()).days == 1:
            return "Yesterday"
        if local.year == now.year:
            return local.strftime("%b %-d")
        return local.strftime("%b %-d, %Y")
    except Exception:
        return ""


def _bundle_for(labels, subject, sender, snippet):
    # 1. User re-label override (Bundle/<name>) wins over everything
    for lbl in labels:
        if lbl in _bundle_label_by_id:
            b = _bundle_label_by_id[lbl]
            return None if b == "Primary" else b
    # 2. Keyword heuristic
    blob = f"{subject} {sender} {snippet}"
    if TRAVEL_RE.search(blob):
        return "Travel"
    if PURCHASE_RE.search(blob):
        return "Purchases"
    if FINANCE_RE.search(blob):
        return "Finance"
    # 3. Native Gmail category
    for lbl in labels:
        if lbl in CATEGORY_BUNDLES:
            return CATEGORY_BUNDLES[lbl]
    return None  # Primary / main list


def parse_unsubscribe(headers):
    """Parse List-Unsubscribe / List-Unsubscribe-Post (RFC 2369 / RFC 8058)."""
    raw = _header(headers, "List-Unsubscribe")
    if not raw:
        return None
    one_click = "one-click" in _header(headers, "List-Unsubscribe-Post").lower()
    https_url, mailto, mailto_subject = None, None, "unsubscribe"
    for uri in re.findall(r"<([^>]+)>", raw):
        uri = uri.strip()
        low = uri.lower()
        if low.startswith("http") and not https_url:
            https_url = uri
        elif low.startswith("mailto:") and not mailto:
            body = uri[len("mailto:"):]
            if "?" in body:
                mailto, qs = body.split("?", 1)
                sm = re.search(r"subject=([^&]+)", qs, re.I)
                if sm:
                    from urllib.parse import unquote
                    mailto_subject = unquote(sm.group(1))
            else:
                mailto = body
    if one_click and https_url and https_url.lower().startswith("https"):
        method = "one-click"
    elif mailto:
        method = "mailto"
    elif https_url:
        method = "link"
    else:
        return None
    return {"available": True, "method": method, "httpsUrl": https_url,
            "mailto": mailto, "mailtoSubject": mailto_subject}


# Phrases that mark an opt-out link, matched against the link text AND the words right
# around it — so we catch both a plain "Unsubscribe" link and "Click here if you do not
# wish to receive emails from us" where only "Click here" is the anchor.
_UNSUB_RE = re.compile(
    r"unsubscrib|opt[\s\-]?out|wish\s+to\s+receive|no\s+longer\s+(?:wish|want)|"
    r"stop\s+receiving|stop\s+these\s+e-?mails|cancel\s+(?:your\s+)?subscription|"
    r"manage\s+(?:your\s+)?(?:e-?mail\s+)?(?:preferences|subscriptions?)|"
    r"e-?mail\s+preferences|manage\s+subscriptions?|remove\s+(?:me|from\s+(?:this\s+)?list)",
    re.I)


def find_body_unsubscribe(html):
    """Last-resort unsubscribe link for senders that omit the List-Unsubscribe header but
    bury the opt-out in the body. Scans each <a>: prefers a link whose own text says
    unsubscribe; otherwise falls back to one whose surrounding sentence does (the
    'Click here if you do not wish to receive…' pattern). Returns the same shape as
    parse_unsubscribe (always method 'link' — we never auto-POST a body link), or None."""
    if not html:
        return None
    def strip(s):
        return _htmlmod.unescape(re.sub(r"<[^>]+>", " ", s or ""))
    fallback = None
    for m in re.finditer(r'<a\b[^>]*?href=(["\'])(.*?)\1[^>]*?>(.*?)</a>', html, re.I | re.S):
        href = _htmlmod.unescape(m.group(2)).strip()
        if not href.lower().startswith("http"):
            continue
        inner = strip(m.group(3))
        if _UNSUB_RE.search(inner):
            return {"available": True, "method": "link", "httpsUrl": href,
                    "mailto": None, "mailtoSubject": "unsubscribe", "source": "body"}
        # Context window on either side of the anchor catches the phrasing-around-a-bare-link case.
        ctx = strip(html[max(0, m.start() - 200):m.start()]) + " " + inner + " " + strip(html[m.end():m.end() + 200])
        if fallback is None and _UNSUB_RE.search(ctx):
            fallback = {"available": True, "method": "link", "httpsUrl": href,
                        "mailto": None, "mailtoSubject": "unsubscribe", "source": "body"}
    return fallback


# ----------------------------------------------------------------------------
# Unsubscribe resolver
# ----------------------------------------------------------------------------
# Senders that skip RFC 8058 one-click hand you a link that lands on a
# confirmation page, usually after a redirect or two: "click here to confirm",
# a reason dropdown, a box asking which address to remove. This walks that page
# the way a person would, here on the server, so the opt-out finishes without a
# browser window ever opening. The browser is the last resort, not the first.

_BROWSER_UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
               "(KHTML, like Gecko) Chrome/125.0.0.0 Safari/537.36")

# Wording that means the opt-out already went through. Deliberately narrow: a
# confirmation page says "unsubscribe" too, and "you are about to unsubscribe"
# must not read as done.
_UNSUB_DONE_RE = re.compile("|".join([
    r"you(?:'ve| have) been (?:successfully )?(?:unsubscribed|removed|opted[\s\-]?out)",
    r"(?:has|have) been (?:successfully )?(?:unsubscribed|removed from)",
    r"(?:successfully|now) (?:unsubscribed|opted[\s\-]?out)",
    r"unsubscri(?:be|ption)[^.]{0,20}(?:was )?(?:success|complete|confirmed)",
    r"you(?:'re| are) (?:now )?(?:unsubscribed|opted[\s\-]?out)",
    r"you will no longer receive",
    r"no longer (?:be )?subscribed",
    r"removed from (?:our|the|this|that) (?:mailing |e-?mail |distribution )?list",
    r"(?:subscription|e-?mail preferences|preferences) (?:has|have) been (?:cancell?ed|updated|saved|removed)",
    r"opt[\s\-]?out (?:is )?(?:complete|successful|confirmed)",
]), re.I)

# Wording on a button, link, or form that means "this control finishes the opt-out".
_UNSUB_CONFIRM_RE = re.compile("|".join([
    r"unsubscrib",
    r"opt[\s\-]?out",
    r"remove\s+(?:me|my|this)",
    r"yes[,!\s]",
    r"confirm",
    r"stop\s+(?:receiving|all|these)",
    r"no\s+longer\s+(?:wish|want)",
    r"(?:update|save)\s+(?:my\s+)?(?:e-?mail\s+)?preferences",
]), re.I)

# Forms that must never be submitted, even if the page around them is an opt-out page.
_FORM_SKIP_RE = re.compile(r"search|log[\s\-]?in|sign[\s\-]?in|signup|register|donate|(?<!un)subscribe", re.I)

_EMAIL_FIELD_RE = re.compile(r"e-?mail|addr", re.I)
# Values/ids that mark the "take me off everything" option in a radio group or checkbox
# list. Deliberately excludes a bare "all": on a preference radio, value="all" is the
# opposite of an opt-out.
_OPTOUT_VALUE_RE = re.compile(r"unsub|opt[\s\-]?out|remove|stop|\bnone\b|no[\s_\-]?e-?mail", re.I)


class _FormScraper(_HTMLParser):
    """Pulls every <form> out of a page with the fields we would need to submit it."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.forms = []
        self._f = self._select = self._opt = self._btn = None

    def handle_starttag(self, tag, attrs):
        a = {k.lower(): (v or "") for k, v in attrs}
        if tag == "form":
            self._f = {"action": a.get("action", ""),
                       "method": (a.get("method") or "get").strip().lower(),
                       "ident": " ".join([a.get("id", ""), a.get("name", ""), a.get("class", "")]),
                       "fields": [], "text": ""}
            self.forms.append(self._f)
            return
        if self._f is None:
            return
        if tag == "input":
            self._f["fields"].append({
                "kind": "input", "type": (a.get("type") or "text").strip().lower(),
                "name": a.get("name", ""), "value": a.get("value", ""),
                "id": " ".join([a.get("id", ""), a.get("class", "")]), "checked": "checked" in a})
        elif tag == "select":
            self._select = {"kind": "select", "name": a.get("name", ""), "options": [], "selected": None}
            self._f["fields"].append(self._select)
        elif tag == "option" and self._select is not None:
            self._opt = {"value": a.get("value", ""), "text": "", "explicit": "value" in a}
            self._select["options"].append(self._opt)
            if "selected" in a:
                self._select["selected"] = self._opt
        elif tag == "textarea":
            self._f["fields"].append({"kind": "textarea", "name": a.get("name", ""), "value": ""})
        elif tag == "button":
            self._btn = {"kind": "button", "type": (a.get("type") or "submit").strip().lower(),
                         "name": a.get("name", ""), "value": a.get("value", ""), "label": ""}
            self._f["fields"].append(self._btn)

    def handle_startendtag(self, tag, attrs):
        self.handle_starttag(tag, attrs)

    def handle_endtag(self, tag):
        if tag == "form":
            self._f = self._select = self._opt = self._btn = None
        elif tag == "select":
            self._select = self._opt = None
        elif tag == "option":
            self._opt = None
        elif tag == "button":
            self._btn = None

    def handle_data(self, data):
        if self._f is None:
            return
        if self._opt is not None:
            self._opt["text"] += data
        if self._btn is not None:
            self._btn["label"] += data
        self._f["text"] += data


def _visible_text(html):
    s = re.sub(r"(?is)<(script|style)\b.*?</\1>", " ", html or "")
    return _htmlmod.unescape(re.sub(r"<[^>]+>", " ", s))


# A page whose opt-out happens in a script: the HTML already says "you are
# unsubscribed" before anything ran, and an XMLHttpRequest or fetch in an inline
# script does the actual work (9Fold FullRail, which HungerRush restaurants use, is
# one). Read over plain HTTP, that page reports success while the address stays on
# the list, so its wording only counts once a real engine has run the script.
_SCRIPT_BLOCK_RE = re.compile(r"(?is)<script\b[^>]*>(.*?)</script>")
_SCRIPT_REQUEST_RE = re.compile(r"XMLHttpRequest|\bfetch\s*\(|sendBeacon")
_SCRIPT_SEND_RE = re.compile(r"(?i)['\"]POST['\"]|\.send\s*\(|sendBeacon")


def _opt_out_runs_in_script(html):
    """True when an inline script on the page issues its own request."""
    for m in _SCRIPT_BLOCK_RE.finditer(html or ""):
        body = m.group(1)
        if _SCRIPT_REQUEST_RE.search(body) and _SCRIPT_SEND_RE.search(body):
            return True
    return False


def _scrape_forms(html):
    p = _FormScraper()
    try:
        p.feed(html or "")
    except Exception:
        pass  # malformed marketing HTML; keep whatever forms parsed before the break
    return p.forms


def _pick_unsub_form(forms, page_text):
    """The form that finishes the opt-out, or None. Refuses login forms outright and
    only guesses at an unlabeled form when it is the page's only one and the page
    itself is clearly an opt-out page."""
    usable = []
    for form in forms:
        if any(f["kind"] == "input" and f["type"] == "password" for f in form["fields"]):
            continue
        ident = form["action"] + " " + form["ident"]
        blob = " ".join([ident, form["text"]]
                        + [str(f.get("value", "")) + " " + str(f.get("label", "")) for f in form["fields"]])
        if _UNSUB_CONFIRM_RE.search(blob):
            return form
        if not _FORM_SKIP_RE.search(ident):
            usable.append(form)
    if len(usable) == 1 and _UNSUB_CONFIRM_RE.search(page_text or ""):
        return usable[0]
    return None


def _form_payload(form, email):
    """Fill a confirmation form the way a person would: keep the hidden tokens, tick the
    opt-out option, answer the "which address?" box, press the confirm button."""
    data, submits, radios = [], [], OrderedDict()
    for f in form["fields"]:
        kind = f["kind"]
        if kind == "select":
            opt = f["selected"]
            if opt is None:
                opts = [o for o in f["options"] if (o["value"] or o["text"].strip())]
                opt = (next((o for o in opts if _OPTOUT_VALUE_RE.search(o["value"] + " " + o["text"])), None)
                       or next((o for o in opts if o["value"].strip()), None)
                       or (opts[0] if opts else None))
            if f["name"] and opt is not None:
                data.append((f["name"], opt["value"] if opt["explicit"] else (opt["value"] or opt["text"].strip())))
            continue
        if kind == "textarea":
            if f["name"]:
                data.append((f["name"], ""))
            continue
        if kind == "button":
            if f["type"] == "submit":
                submits.append(f)
            continue
        t, name = f["type"], f["name"]
        if t in ("submit", "image"):
            submits.append(f)
            continue
        if t in ("button", "reset", "file") or not name:
            continue
        if t == "radio":
            radios.setdefault(name, []).append(f)
            continue
        if t == "checkbox":
            if f["checked"] or _OPTOUT_VALUE_RE.search(f"{name} {f['value']} {f['id']}"):
                data.append((name, f["value"] or "on"))
            continue
        if t == "email" or (t in ("text", "hidden") and not f["value"]
                            and _EMAIL_FIELD_RE.search(name + " " + f["id"])):
            data.append((name, f["value"] or (email or "")))
            continue
        data.append((name, f["value"]))
    for name, group in radios.items():
        pick = (next((r for r in group if r["checked"]), None)
                or next((r for r in group if _OPTOUT_VALUE_RE.search(f"{r['value']} {r['id']}")), None)
                or group[0])
        data.append((name, pick["value"] or "on"))
    if submits:
        pick = next((s for s in submits
                     if _UNSUB_CONFIRM_RE.search(f"{s.get('value', '')} {s.get('label', '')}")), submits[0])
        if pick.get("name"):
            data.append((pick["name"], pick.get("value") or ""))
    return data


def _find_confirm_link(html, base):
    """A plain <a> that finishes the job, for pages that use a link instead of a form."""
    for m in re.finditer(r'<a\b[^>]*?href=(["\'])(.*?)\1[^>]*?>(.*?)</a>', html or "", re.I | re.S):
        text = _htmlmod.unescape(re.sub(r"<[^>]+>", " ", m.group(3))).strip()
        if text and _UNSUB_CONFIRM_RE.search(text):
            href = urljoin(base, _htmlmod.unescape(m.group(2)).strip())
            if _is_safe_public_url(href):
                return href
    return None


def _find_client_redirect(html, base):
    """meta-refresh and window.location hops: the redirects a plain HTTP client misses."""
    m = re.search(r'<meta[^>]+http-equiv=["\']?refresh["\']?[^>]*content=["\'][^"\']*?url\s*=\s*([^"\'>;]+)',
                  html or "", re.I)
    if not m:
        m = re.search(r'(?:window\.|document\.)?location(?:\.href|\.replace\()?\s*(?:=|\()\s*["\']([^"\']+)["\']',
                      html or "", re.I)
    if not m:
        return None
    href = urljoin(base, _htmlmod.unescape(m.group(1).strip()))
    return href if _is_safe_public_url(href) else None


def _safe_fetch(session, method, url, data=None, max_hops=8):
    """Like session.request(follow_redirects) but SSRF-checks every hop, since each
    Location comes from the sender. Returns (response, final_url)."""
    for _ in range(max_hops):
        if not _is_safe_public_url(url, allow_http=(method == "GET")):
            raise RuntimeError(f"unsafe redirect target: {urlparse(url).hostname}")
        r = session.request(method, url, data=data, timeout=12, allow_redirects=False)
        if r.status_code in (301, 302, 303, 307, 308) and r.headers.get("Location"):
            url = urljoin(url, r.headers["Location"])
            if r.status_code in (301, 302, 303):
                method, data = "GET", None
            continue
        return r, url
    raise RuntimeError("too many redirects")


def resolve_unsubscribe_link(url, email=None, max_rounds=4):
    """Drive a sender's unsubscribe page to completion without opening a browser.

    Each round: fetch, check for a "you're unsubscribed" message, otherwise follow a
    client-side redirect, submit the confirmation form, or click the confirmation link.
    Returns {ok, confirmed, steps, finalUrl, error}; `confirmed` means the page said so
    in words, `ok` means that or we submitted the confirmation and it was accepted."""
    out = {"ok": False, "confirmed": False, "steps": [], "finalUrl": url, "error": None}
    session = requests.Session()
    session.headers.update({"User-Agent": _BROWSER_UA,
                            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
                            "Accept-Language": "en-US,en;q=0.9"})
    seen = set()
    method, data, target = "GET", None, url
    submitted = False
    try:
        for _ in range(max_rounds):
            if method == "GET" and target in seen:
                break
            seen.add(target)
            r, final = _safe_fetch(session, method, target, data)
            out["finalUrl"] = final
            ctype = (r.headers.get("Content-Type") or "text/html").lower()
            page = r.text[:400_000] if ("html" in ctype or "text/plain" in ctype) else ""
            text = _visible_text(page)
            form = _pick_unsub_form(_scrape_forms(page), text)
            if _UNSUB_DONE_RE.search(text) and (submitted or form is None):
                if not submitted and _opt_out_runs_in_script(page):
                    # Static wording; the request in the script is the opt-out, and
                    # it never ran here. Leave it to the WebKit rung.
                    out["steps"].append("scripted")
                    out["error"] = "opt-out runs in the page's script"
                    break
                out["steps"].append("confirmed")
                out.update(ok=True, confirmed=True)
                return out
            if r.status_code >= 400:
                out["error"] = f"HTTP {r.status_code}"
                break
            hop = _find_client_redirect(page, final)
            if hop and hop not in seen:
                out["steps"].append("redirect")
                method, data, target = "GET", None, hop
                continue
            if form is not None:
                action = urljoin(final, form["action"]) if form["action"] else final
                payload = _form_payload(form, email)
                out["steps"].append("form")
                submitted = True
                if form["method"] == "post":
                    method, data, target = "POST", payload, action
                else:
                    sep = "&" if "?" in action else "?"
                    method, data, target = "GET", None, action + sep + urlencode(payload)
                continue
            link = _find_confirm_link(page, final)
            if link and link not in seen:
                out["steps"].append("confirm-link")
                submitted = True
                method, data, target = "GET", None, link
                continue
            break
        out["ok"] = out["confirmed"] or (submitted and not out["error"])
    except Exception as e:
        out["error"] = str(e)
    return out


def _one_click_post(url, session=None):
    """RFC 8058 one-click POST. Returns (ok, detail, body). The body lets an
    unadvertised attempt be judged on the sender's own wording rather than on a 2xx."""
    if not _is_safe_public_url(url):
        return False, "unsafe URL", ""
    s = session or requests.Session()
    s.headers.setdefault("User-Agent", _BROWSER_UA)
    try:
        r, _final = _safe_fetch(s, "POST", url, data={"List-Unsubscribe": "One-Click"})
        body = r.text[:200_000] if "html" in (r.headers.get("Content-Type") or "").lower() else ""
        if 200 <= r.status_code < 300:
            return True, str(r.status_code), body
        return False, f"HTTP {r.status_code}", body
    except Exception as e:
        return False, str(e), ""


# A sender can advertise RFC 8058 in the header and then point it at a dead route.
# Shop (noreply@email.shop.app) does this: List-Unsubscribe names
# shop.app/unsubscribe, which answers 404 "Page not found" to GET and POST, while the
# body's "Unsubscribe here" tracker redirects to shop.app/email/unsubscribe with the
# same signed token, and that route accepts the one-click POST (200; a bad token is
# 401). So when the header's one-click fails, the body link shows the live endpoint.
def _live_one_click_target(header_url, body_url, max_hops=8):
    """Follow the body unsubscribe link's redirects without loading the last page, and
    return the first hop on the header URL's host whose path names an unsubscribe
    route and is not the header URL itself. None when the chain never reaches one."""
    host = (urlparse(header_url).hostname or "").lower()
    if not host or not body_url:
        return None
    s = requests.Session()
    s.headers["User-Agent"] = _BROWSER_UA
    url = body_url
    for _ in range(max_hops):
        if not _is_safe_public_url(url, allow_http=True):
            return None
        try:
            r = s.get(url, timeout=12, allow_redirects=False)
        except Exception:
            return None
        loc = r.headers.get("Location")
        if r.status_code not in (301, 302, 303, 307, 308) or not loc:
            return None
        url = urljoin(url, loc)
        p = urlparse(url)
        if ((p.hostname or "").lower() == host and "unsubscribe" in p.path.lower()
                and url.split("?")[0] != header_url.split("?")[0]):
            return url if _is_safe_public_url(url) else None
    return None


def _decode_body(payload):
    """Return (text, html) walking the MIME tree."""
    text, html = "", ""

    def walk(part):
        nonlocal text, html
        mime = part.get("mimeType", "")
        body = part.get("body", {})
        data = body.get("data")
        if mime == "text/plain" and data and not text:
            text = base64.urlsafe_b64decode(data).decode("utf-8", "replace")
        elif mime == "text/html" and data:
            html = base64.urlsafe_b64decode(data).decode("utf-8", "replace")
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return text, html


def drive_link_from_html(html_body, filename=None):
    """Pull the Google Docs/Drive URL for an attached file out of the message HTML.

    A Drive file rides in the body as a chip whose <a href> points at the real
    document; the MIME attachment part carries no URL, so the body is the source.
    With several attachments, prefer the anchor whose visible text matches the
    filename; otherwise return the first Drive link found."""
    if not html_body:
        return None
    drive = []
    for _q, href, inner in re.findall(r'<a\b[^>]*?href=(["\'])(.*?)\1[^>]*?>(.*?)</a>',
                                      html_body, re.I | re.S):
        href = _htmlmod.unescape(href)
        if re.match(r'https://(?:docs|drive)\.google\.com/', href):
            text = _htmlmod.unescape(re.sub(r'<[^>]+>', '', inner)).strip()
            drive.append((href, text))
    if not drive:
        bare = re.findall(r'https://(?:docs|drive)\.google\.com/[^\s"\'<>\\]+', html_body)
        return _htmlmod.unescape(bare[0]) if bare else None
    if filename:
        stem = filename.rsplit('.', 1)[0].strip().lower()
        if stem:
            for href, text in drive:
                if stem in text.lower() or stem in href.lower():
                    return href
    return drive[0][0]


_DOC_KIND_BY_PATH = [
    ("/spreadsheets/", "sheet"), ("/presentation/", "slides"),
    ("/forms/", "form"), ("/document/", "doc"),
    ("/drive/folders/", "folder"), ("drive.google.com/file/", "file"),
]
_DOC_GENERIC_TITLE = {"doc": "Google Doc", "sheet": "Google Sheet", "slides": "Google Slides",
                      "form": "Google Form", "folder": "Drive folder", "file": "Drive file"}


def extract_doc_links(html_body):
    """Pull shared Google Docs/Drive links out of an email body so the reader can
    surface them as real cards (Gmail-style chips are client-side, so the raw email
    only carries plain <a> links). Deduped by URL; utility links are skipped."""
    if not html_body:
        return []
    out, seen = [], set()
    for _q, href, inner in re.findall(r'<a\b[^>]*?href=(["\'])(.*?)\1[^>]*?>(.*?)</a>',
                                      html_body, re.I | re.S):
        href = _htmlmod.unescape(href)
        if not re.match(r'https://(?:docs|drive)\.google\.com/', href):
            continue
        if "/drive/blockuser" in href or "accounts.google.com" in href:
            continue
        key = href.split("?")[0]
        if key in seen:
            continue
        seen.add(key)
        kind = next((k for frag, k in _DOC_KIND_BY_PATH if frag in href), "file")
        text = _htmlmod.unescape(re.sub(r'<[^>]+>', '', inner)).strip()
        if not text or text.lower().startswith("http"):
            text = _DOC_GENERIC_TITLE.get(kind, "Google Drive")
        out.append({"url": href, "title": text[:120], "kind": kind})
    return out


def _is_inline_part(part):
    inline, has_cid = False, False
    for h in part.get("headers", []) or []:
        n = h.get("name", "").lower()
        if n == "content-disposition":
            inline = h.get("value", "").lower().startswith("inline")
        elif n == "content-id":
            has_cid = True
    return inline or has_cid


# Inline images smaller than this are treated as decoration (logos/signatures/spacers).
_INLINE_IMG_MAX = 30000

# An embedded image rides in the MIME tree as an attachment part and is referenced from
# the body as <img src="cid:some-content-id">. Nothing outside the message can resolve
# that scheme, so left alone every embedded image renders broken.
_CID_SRC = re.compile(r'(<img\b[^>]*?\bsrc\s*=\s*)(["\']?)cid:([^"\'\s>]+)\2', re.I)


def _inline_cid_map(payload):
    """{content-id -> (attachmentId, mimeType)} for every embedded part in the tree."""
    out = {}

    def walk(part):
        aid = (part.get("body") or {}).get("attachmentId")
        if aid:
            for h in part.get("headers", []) or []:
                if h.get("name", "").lower() == "content-id":
                    cid = (h.get("value") or "").strip().strip("<>").strip()
                    if cid:
                        out[cid.lower()] = (aid, part.get("mimeType", "application/octet-stream"))
            fn = (part.get("filename") or "").strip()
            if fn:
                # Some senders reference the part by filename rather than Content-ID.
                out.setdefault(fn.lower(), (aid, part.get("mimeType", "application/octet-stream")))
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return out


def _resolve_inline_images(html, message_id, payload):
    """Repoint <img src="cid:…"> at our own attachment proxy so embedded images render.

    These bytes already arrived with the message, so serving them tells the sender
    nothing. Remote tracking pixels are the ones the image_block setting governs."""
    if not html or "cid:" not in html.lower():
        return html
    cids = _inline_cid_map(payload)
    if not cids:
        return html

    def sub(m):
        hit = cids.get(_htmlmod.unescape(m.group(3)).strip().lower())
        if not hit:
            return m.group(0)
        aid, mime = hit
        return f'{m.group(1)}"/api/inline/{message_id}/{aid}?mime={quote(mime, safe="")}"'

    return _CID_SRC.sub(sub, html)


def _collect_attachments(payload, hide_inline_images=False):
    """Walk the MIME tree for real attachments. Hides embedded decoration (small inline
    images, or any inline image in bulk/promo mail) but keeps photos and documents."""
    out = []
    seen = set()

    def walk(part):
        fn = part.get("filename") or ""
        body = part.get("body", {})
        if fn and body.get("attachmentId"):
            mime = part.get("mimeType", "application/octet-stream")
            inline_img = mime.startswith("image/") and _is_inline_part(part)
            decoration = inline_img and (hide_inline_images or (body.get("size") or 0) < _INLINE_IMG_MAX)
            if not decoration and fn not in seen:
                seen.add(fn)
                out.append({
                    "filename": fn,
                    "mimeType": mime,
                    "size": body.get("size", 0),
                    "attachmentId": body["attachmentId"],
                    "drive": mime.startswith("application/vnd.google-apps"),
                })
        for sub in part.get("parts", []) or []:
            walk(sub)

    walk(payload)
    return out


def thread_summary(msg, outgoing=False):
    """Build a list-row summary from a metadata message resource.
    outgoing=True (Sent) shows the recipient ('To: …') instead of the sender."""
    headers = msg.get("payload", {}).get("headers", [])
    subject = _header(headers, "Subject") or "(no subject)"
    labels = msg.get("labelIds", [])
    snippet = msg.get("snippet", "")
    unsub = None
    bulk = False
    alias = None
    if outgoing:
        name, addr = _parse_addr(_header(headers, "To"))
        sender = "To: " + (name or "(no recipient)")
        bundle = None
    else:
        name, addr = _parse_addr(_header(headers, "From"))
        sender = name
        bundle = _bundle_for(labels, subject, name, snippet)
        unsub = parse_unsubscribe(headers)
        alias = _detect_alias(headers)
        # Bulk/promo mail: treat inline images as decoration (hide them as attachments)
        bulk = bool(unsub) or any(l in CATEGORY_BUNDLES for l in labels)
    atts = [dict(a, messageId=msg.get("id"))
            for a in _collect_attachments(msg.get("payload", {}), hide_inline_images=bulk)]
    return {
        "id": msg.get("threadId"),
        "messageId": msg.get("id"),
        "sender": sender,
        "senderEmail": addr,
        "subject": subject,
        "snippet": snippet,
        "time": _fmt_time(_header(headers, "Date")),
        "ts": msg.get("internalDate", "0"),
        "unread": "UNREAD" in labels,
        "pinned": "STARRED" in labels,
        "important": "IMPORTANT" in labels,
        "bundle": bundle,
        "highlights": [] if outgoing else compute_highlights(subject, snippet, bundle),
        "unsub": unsub,
        "alias": alias,
        "attachments": atts,
        "permalink": gmail_permalink(msg.get("threadId")),
    }


# ----------------------------------------------------------------------------
# Gmail operations
# ----------------------------------------------------------------------------
def list_ids(q=None, label_ids=None, max_results=60, page_token=None, return_token=False):
    params = {"maxResults": max_results}
    if q:
        params["q"] = q
    if label_ids:
        params["labelIds"] = label_ids
    if page_token:
        params["pageToken"] = page_token
    resp = gget("/messages", **params)
    ids = [m["id"] for m in resp.get("messages", [])]
    if return_token:
        return ids, resp.get("nextPageToken")
    return ids


def load_bundle_labels(force=False):
    """Cache the id->name map for our Bundle/<name> override labels."""
    global _bundle_labels_loaded
    if _bundle_labels_loaded and not force:
        return
    labels = gget("/labels").get("labels", [])
    with _bundle_lock:
        _bundle_label_by_id.clear()
        for l in labels:
            if l["name"].startswith(BUNDLE_LABEL_PREFIX):
                _bundle_label_by_id[l["id"]] = l["name"][len(BUNDLE_LABEL_PREFIX):]
        _bundle_labels_loaded = True


def ensure_bundle_label(bundle):
    lid = ensure_label(BUNDLE_LABEL_PREFIX + bundle)
    with _bundle_lock:
        _bundle_label_by_id[lid] = bundle
    return lid


def ensure_filter(sender, label_id):
    """Create a Gmail filter so future mail from sender gets label_id. Returns True if created."""
    existing = gget("/settings/filters").get("filter", [])
    stale = []
    for f in existing:
        crit = f.get("criteria", {})
        act = f.get("action", {})
        if crit.get("from", "").lower() != sender.lower():
            continue
        added = act.get("addLabelIds") or []
        if label_id in added:
            return False
        # A filter this app made for the same sender and a different bundle: with both
        # in place new mail gets two Bundle labels and lands in either one. Only a
        # filter of exactly our shape goes, because a delete removes the whole filter.
        with _bundle_lock:
            ours = len(added) == 1 and added[0] in _bundle_label_by_id
        if ours and set(crit) == {"from"} and set(act) == {"addLabelIds"}:
            stale.append(f["id"])
    body = {"criteria": {"from": sender}, "action": {"addLabelIds": [label_id]}}
    gpost("/settings/filters", json=body)
    for fid in stale:
        gdelete("/settings/filters/" + fid)
    return True


def _bare_addr(value):
    """'Jane Doe <jane@x.com>' -> 'jane@x.com', lowercased."""
    return _parse_addr(value or "")[1].strip().lower()


def find_block_filters(email):
    """Filter ids that block `email`. A block is Gmail's own construct: a filter on the
    sender whose action is TRASH (that's what the Gmail UI's Block creates, and what its
    Settings > Filters page shows as 'Delete it'), so blocks made here and blocks made in
    Gmail are the same object and unblocking in either place works."""
    email = (email or "").strip().lower()
    if not email:
        return []
    out = []
    for f in gget("/settings/filters").get("filter", []) or []:
        crit = f.get("criteria", {}) or {}
        act = f.get("action", {}) or {}
        if (crit.get("from", "").strip().lower() == email
                and "TRASH" in (act.get("addLabelIds") or [])):
            out.append(f["id"])
    return out


def list_blocked_senders():
    out = []
    for f in gget("/settings/filters").get("filter", []) or []:
        crit = f.get("criteria", {}) or {}
        act = f.get("action", {}) or {}
        sender = (crit.get("from") or "").strip()
        # Only surface plain single-sender blocks; a hand-built filter with extra
        # criteria isn't ours to present as an unblockable row.
        if (sender and "TRASH" in (act.get("addLabelIds") or [])
                and not any(crit.get(k) for k in ("to", "subject", "query", "hasAttachment"))):
            out.append({"id": f["id"], "email": sender})
    out.sort(key=lambda r: r["email"].lower())
    return out


# format=full but a fields mask that returns headers + the attachment part tree
# WITHOUT the body bytes — so list rows get attachments cheaply (no big body download).
_PART = "partId,mimeType,filename,headers,body/attachmentId,body/size"
_LIST_FIELDS = ("id,threadId,internalDate,labelIds,snippet,"
                f"payload(mimeType,headers,parts({_PART},parts({_PART},parts({_PART}))))")


# Per-message metadata cache. A message's headers, snippet, date and part tree are
# immutable once delivered; only its labelIds move (read, star, archive, bundle). So a
# repaint does not need to re-download all 50 rows -- it needs to re-download the rows
# whose labels actually changed. The history poller already knows exactly which ids
# those are, and every local mutation funnels through modify_thread, so both evict here.
# Before this cache every silent refresh cost a get (about 50 quota units) per visible
# row, which is what pushed the app past Gmail's per-user ceiling (see QUOTA_FG_BUDGET).
_META_CAP = 3000
_meta_cache = OrderedDict()      # mid -> message dict
_meta_tids = {}                  # tid -> set(mid), so a thread mutation evicts its messages
_meta_lock = threading.Lock()


def _meta_evict(mids):
    """Drop cached metadata for these message ids (their labels may have moved)."""
    mids = [m for m in mids if m]
    _meta_db_delete(mids)
    with _meta_lock:
        for mid in mids:
            msg = _meta_cache.pop(mid, None)
            if msg:
                tid = msg.get("threadId")
                if tid in _meta_tids:
                    _meta_tids[tid].discard(mid)
                    if not _meta_tids[tid]:
                        del _meta_tids[tid]


def _meta_evict_thread(tid):
    """Drop every cached message in a thread, after a local label change on it."""
    with _meta_lock:
        mids = list(_meta_tids.pop(tid, ()))
    if mids:
        _meta_evict(mids)


# The cache also lives in SQLite, so a server restart does not cost a cold refetch of
# every list (50 gets is 2,500 units). The stored history id is the anchor: on start,
# the history since that id evicts whatever moved while the server was down, and a
# too-old anchor (Gmail keeps about a week) clears the whole table.
_META_DB_KEEP = 5000


def _meta_db_delete(mids):
    if not mids:
        return
    conn = db()
    try:
        for i in range(0, len(mids), 400):
            chunk = mids[i:i + 400]
            conn.execute(f"DELETE FROM meta_cache WHERE message_id IN ({','.join('?' * len(chunk))})",
                         chunk)
        conn.commit()
    finally:
        conn.close()


def _meta_db_put(mid, msg):
    conn = db()
    try:
        conn.execute("INSERT OR REPLACE INTO meta_cache (message_id, body, at) VALUES (?, ?, ?)",
                     (mid, json.dumps(msg), int(time.time())))
        conn.commit()
    finally:
        conn.close()


def _meta_clear():
    with _meta_lock:
        _meta_cache.clear()
        _meta_tids.clear()
    conn = db()
    try:
        conn.execute("DELETE FROM meta_cache")
        conn.commit()
    finally:
        conn.close()


def _history_changed_ids(history):
    """Message ids whose labels or existence changed in a page of users.history."""
    return {m.get("id") for h in history
            for key in ("messages", "messagesAdded", "labelAdded", "labelRemoved",
                        "messagesDeleted")
            for rec in (h.get(key) or [])
            for m in ([rec] if key == "messages" else [rec.get("message", {})])
            if m.get("id")}


def _meta_restore():
    """Load the stored cache and evict what changed since its history id. Returns the
    history id the poller continues from, or None to start fresh."""
    conn = db()
    try:
        conn.execute("DELETE FROM meta_cache WHERE message_id NOT IN (SELECT message_id "
                     "FROM meta_cache ORDER BY at DESC LIMIT ?)", (_META_DB_KEEP,))
        conn.commit()
        rows = conn.execute("SELECT message_id, body FROM meta_cache ORDER BY at DESC LIMIT ?",
                            (_META_CAP,)).fetchall()[::-1]   # oldest first: LRU order
    finally:
        conn.close()
    anchor = _get_setting("meta_history_id")
    if not rows:
        return None
    if not anchor:
        _meta_clear()
        return None
    changed, latest, token = set(), anchor, None
    try:
        while True:
            params = {"startHistoryId": anchor,
                      "historyTypes": ["messageAdded", "labelAdded", "labelRemoved"]}
            if token:
                params["pageToken"] = token
            resp = gget("/history", **params)
            changed |= _history_changed_ids(resp.get("history") or [])
            latest = resp.get("historyId", latest)
            token = resp.get("nextPageToken")
            if not token:
                break
    except GmailHTTPError as e:
        if e.status == 404:   # anchor older than Gmail keeps: nothing in the table is safe
            _meta_clear()
            return None
        raise
    with _meta_lock:
        for mid, body in rows:
            if mid in changed:
                continue
            msg = json.loads(body)
            _meta_cache[mid] = msg
            if msg.get("threadId"):
                _meta_tids.setdefault(msg["threadId"], set()).add(mid)
    _meta_db_delete(list(changed))
    log.info("meta cache restored: %d rows, %d changed since history %s",
             len(_meta_cache), len(changed), anchor)
    return latest


def _meta_put(mid, msg):
    _meta_db_put(mid, msg)
    with _meta_lock:
        _meta_cache[mid] = msg
        _meta_cache.move_to_end(mid)
        tid = msg.get("threadId")
        if tid:
            _meta_tids.setdefault(tid, set()).add(mid)
        while len(_meta_cache) > _META_CAP:
            old_mid, old_msg = _meta_cache.popitem(last=False)
            old_tid = old_msg.get("threadId")
            if old_tid in _meta_tids:
                _meta_tids[old_tid].discard(old_mid)
                if not _meta_tids[old_tid]:
                    del _meta_tids[old_tid]


def _get_meta(mid):
    with _meta_lock:
        hit = _meta_cache.get(mid)
        if hit is not None:
            _meta_cache.move_to_end(mid)
            return hit
    try:
        msg = gget(f"/messages/{mid}", format="full", fields=_LIST_FIELDS)
    except Exception:
        return None  # message vanished (deleted/moved) — drop it
    _meta_put(mid, msg)
    return msg


def summarize_ids(ids, outgoing=False):
    if not ids:
        return []
    if not outgoing:
        load_bundle_labels()
    # Concurrent fetches (requests/urllib3 is thread-safe). gget retries rate-limits
    # internally; the per-minute budget in _request (QUOTA_FG_BUDGET) does the pacing.
    with ThreadPoolExecutor(max_workers=8) as ex:
        msgs = list(ex.map(_get_meta, ids))

    # newest message per thread
    by_thread = {}
    for msg in msgs:
        if not msg:
            continue
        tid = msg.get("threadId")
        prev = by_thread.get(tid)
        if not prev or int(msg.get("internalDate", 0)) > int(prev.get("internalDate", 0)):
            by_thread[tid] = msg
    summaries = [thread_summary(m, outgoing=outgoing) for m in by_thread.values()]
    if not outgoing:
        apply_body_unsub(summaries)  # body-buried opt-out from cache; scan misses in background
    summaries.sort(key=lambda r: int(r["ts"]), reverse=True)
    return summaries


def fetch_inbox(max_results=60):
    return summarize_ids(list_ids(label_ids=["INBOX"], max_results=max_results))


# Container markers every major client wraps quoted reply history in. We cut a message
# body at the earliest one so the reader shows only the new content, with the trimmed
# history behind a toggle. Conservative on purpose: we split only on these explicit
# markers (never on plain-text "On … wrote:" guesses) and only when real content
# survives above the cut — over-trimming would hide real mail.
_QUOTE_MARKERS = [
    re.compile(r'<div[^>]+class="[^"]*gmail_quote', re.I),         # Gmail
    re.compile(r'<blockquote[^>]+type="cite"', re.I),             # Apple Mail / Gmail
    re.compile(r'<blockquote[^>]+class="[^"]*gmail_quote', re.I),
    re.compile(r'<div[^>]+id="appendonsend"', re.I),             # Outlook (new)
    re.compile(r'<div[^>]+id="divRplyFwdMsg"', re.I),            # Outlook desktop
    re.compile(r'<div[^>]+id="mail-editor-reference-message-container"', re.I),  # Outlook web
    re.compile(r'<div[^>]+id="ymail_android_signature"', re.I),  # Yahoo
]


def split_quoted_html(html):
    """(visible, quoted) — split a body at the start of its quoted reply history.
    `quoted` is None when there's nothing to trim. Never cuts away all visible content."""
    if not html:
        return html, None
    cut = None
    for pat in _QUOTE_MARKERS:
        m = pat.search(html)
        if m and (cut is None or m.start() < cut):
            cut = m.start()
    if cut is None:
        return html, None
    visible, quoted = html[:cut], html[cut:]
    # Bail on a quote-only body (pure forward, or a reply with no new text + no image),
    # so the reader never hides everything behind the toggle.
    if not re.sub(r"<[^>]+>", "", visible).strip() and "<img" not in visible.lower():
        return html, None
    return visible, quoted


def fetch_thread(thread_id):
    thread = gget(f"/threads/{thread_id}", format="full")
    messages = []
    last_rfc_id = ""
    all_rfc_ids = []
    subject = ""
    unsub = None
    unsub_mid = None
    muted = False
    alias = None  # the addy alias this thread arrived to, if any (for reply-via-alias)
    draft_msg = None  # (message_id, html, files, recipients) of an unsent reply draft in this thread
    last_headers = []  # headers of the newest real message: the one a reply answers
    for m in thread.get("messages", []):
        # An autosaved reply rides in the thread as a DRAFT message — don't render it as
        # a sent bubble; capture it so the reader can restore it into the reply box.
        if "DRAFT" in m.get("labelIds", []):
            dtext, dhtml = _decode_body(m.get("payload", {}))
            if not dhtml and dtext:
                # A plain-text draft (saved by another client) has no HTML part; show
                # its text in the reply box instead of an empty editor.
                dhtml = _htmlmod.escape(dtext).replace("\r\n", "\n").replace("\n", "<br>")
            datts = [{**a, "messageId": m.get("id")}
                     for a in _collect_attachments(m.get("payload", {}))]
            dh = m.get("payload", {}).get("headers", [])
            draft_msg = (m.get("id"), dhtml, datts,
                         {k: _addr_list(_header(dh, h))
                          for k, h in (("to", "To"), ("cc", "Cc"), ("bcc", "Bcc"))})
            continue
        headers = m.get("payload", {}).get("headers", [])
        last_headers = headers
        name, email_addr = _parse_addr(_header(headers, "From"))
        subject = subject or _header(headers, "Subject")
        text, html = _decode_body(m.get("payload", {}))
        html = _resolve_inline_images(html, m.get("id"), m.get("payload", {}))
        vis_html, quoted_html = split_quoted_html(html)
        rfc_id = _header(headers, "Message-ID")
        if rfc_id:
            last_rfc_id = rfc_id
            all_rfc_ids.append(rfc_id)
        if alias is None:
            alias = _detect_alias(headers)
        u = parse_unsubscribe(headers)
        if u:
            unsub, unsub_mid = u, m.get("id")  # prefer the most recent message's list-unsubscribe
        messages.append({
            "id": m.get("id"),
            "sender": name,
            "senderEmail": email_addr,
            "to": _header(headers, "To"),
            "cc": _header(headers, "Cc"),   # needed for reply-all
            "bcc": _header(headers, "Bcc"),  # only present on the sender's sent copy
            "date": _fmt_time(_header(headers, "Date")),
            "details": message_details(headers),  # Gmail's "show details" rows
            "text": text,
            "html": vis_html,            # new content only; quoted history split out below
            "quotedHtml": quoted_html,   # trimmed reply chain, revealed by the reader's toggle
            "attachments": _collect_attachments(m.get("payload", {})),
            "docLinks": extract_doc_links(html),
            "unread": "UNREAD" in m.get("labelIds", []),
        })
    # No List-Unsubscribe header? Fall back to an opt-out link buried in the body, newest
    # message first — so senders that hide unsubscribe in the body still get the banner.
    if not unsub:
        for m in reversed(messages):
            bu = find_body_unsubscribe((m.get("html") or "") + (m.get("quotedHtml") or ""))
            if bu:
                unsub, unsub_mid = bu, m.get("id")
                break
    reply_draft = None
    if draft_msg:
        try:
            for dr in gget("/drafts", maxResults=50).get("drafts", []):
                if dr.get("message", {}).get("id") == draft_msg[0]:
                    reply_draft = {"draftId": dr["id"], "html": draft_msg[1],
                                   "attachments": draft_msg[2], **draft_msg[3]}
                    break
        except Exception:
            pass
    # Pinned reflects the newest NON-draft message (drafts don't carry STARRED state).
    real = [m for m in thread.get("messages", []) if "DRAFT" not in m.get("labelIds", [])]
    return {
        "id": thread_id,
        "subject": subject or "(no subject)",
        "messages": messages,
        "rfcMessageId": last_rfc_id,
        "allRfcIds": all_rfc_ids,           # full ancestry for the References header
        "permalink": gmail_permalink(thread_id),
        "pinned": "STARRED" in ((real[-1] if real else {}).get("labelIds", [])),
        "muted": muted,
        "unsub": unsub,
        "unsubMessageId": unsub_mid,
        "alias": alias,
        "replyDraft": reply_draft,
        # Reply and Reply-all presets; the reader shows them as editable chips.
        "replyTargets": reply_recipients(last_headers, _user_email,
                                         [alias["alias"]] if alias else []),
    }


def modify_thread(thread_id, add=None, remove=None):
    body = {}
    if add:
        body["addLabelIds"] = add
    if remove:
        body["removeLabelIds"] = remove
    resp = gpost(f"/threads/{thread_id}/modify", json=body)
    _meta_evict_thread(thread_id)  # labels just moved; cached rows for it are stale
    return resp


def ensure_label(name):
    labels = gget("/labels").get("labels", [])
    for l in labels:
        if l["name"] == name:
            return l["id"]
    created = gpost("/labels", json={"name": name, "labelListVisibility": "labelShow",
                                     "messageListVisibility": "show"})
    return created["id"]


def mark_read(thread_id):
    try:
        modify_thread(thread_id, remove=["UNREAD"])
    except Exception:
        pass


def _addr_list(*values):
    """Header values -> [{"name", "email"}], in order, one entry per address.
    getaddresses reads quoted names that hold a comma ("Doe, Jane" <j@x.com>)."""
    out, seen = [], set()
    for name, addr in getaddresses([v for v in values if v]):
        addr = addr.strip()
        if "@" not in addr or addr.lower() in seen:
            continue
        seen.add(addr.lower())
        out.append({"name": name.strip() or addr, "email": addr})
    return out


def _mailbox_key(addr):
    """One key per mailbox. Gmail ignores dots and a +tag in the local part, so
    a.b+x@gmail.com and ab@gmail.com are the same inbox."""
    local, _, domain = (addr or "").strip().lower().rpartition("@")
    if domain in ("gmail.com", "googlemail.com"):
        local, domain = local.split("+", 1)[0].replace(".", ""), "gmail.com"
    return local + "@" + domain


def reply_recipients(headers, me, also_me=()):
    """The two recipient presets for a reply to the message with these headers.

    Returns {"reply": {"to", "cc"}, "all": {"to", "cc"}}, each a list of
    {"name", "email"}. The rules are Gmail's:
    - Reply goes to Reply-To when the sender set one, otherwise to From.
    - Reply all adds the other To and Cc addresses as Cc.
    - A reply to a message I sent goes to the people I sent it to (To stays To,
      Cc stays Cc). A reply to its From would go to me and to no other person.
    - My own addresses (the account, its dotted and +tag forms, and the alias
      the thread arrived to) are never recipients.
    """
    mine = {_mailbox_key(a) for a in (me, *also_me) if a}
    not_me = lambda lst: [a for a in lst if _mailbox_key(a["email"]) not in mine]  # noqa: E731
    sender = _addr_list(_header(headers, "From"))
    to, cc = not_me(_addr_list(_header(headers, "To"))), not_me(_addr_list(_header(headers, "Cc")))
    from_me = bool(sender) and _mailbox_key(sender[0]["email"]) in mine
    if from_me:
        return {"reply": {"to": to or cc, "cc": []},
                "all": {"to": to or cc, "cc": cc if to else []}}
    primary = not_me(_addr_list(_header(headers, "Reply-To"))) or not_me(sender)
    taken = {a["email"].lower() for a in primary}
    others = [a for a in to + cc if a["email"].lower() not in taken]
    if not primary:  # no usable sender: the other recipients are all that is left
        return {"reply": {"to": others[:1], "cc": []}, "all": {"to": others, "cc": []}}
    return {"reply": {"to": primary, "cc": []}, "all": {"to": primary, "cc": others}}


_QUOTE_STYLE = "margin:0 0 0 .8ex;border-left:1px solid #ccc;padding-left:1ex"


def reply_quote(headers, text, html):
    """The message a reply answers, as the quote that goes below the new text.
    Returns (plain, html). The markup is Gmail's (div.gmail_quote + blockquote), so
    Gmail and this app's reader fold it behind the "show quoted text" control."""
    name, addr = _parse_addr(_header(headers, "From"))
    who = name if name == addr or not addr else "%s <%s>" % (name, addr)
    when = ""
    try:
        dt = parsedate_to_datetime(_header(headers, "Date"))
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        when = dt.astimezone().strftime("%a, %b %-d, %Y at %-I:%M %p")
    except Exception:
        pass
    attr = ("On %s, %s wrote:" % (when, who)) if when else "%s wrote:" % who
    if html:
        # Keep the body's content only: a second <html>/<head> inside a message breaks
        # some clients, and a script has no business in a quote.
        body = re.search(r"<body[^>]*>(.*)</body>", html, re.I | re.S)
        inner = body.group(1) if body else re.sub(r"</?(html|head|body)[^>]*>|<!doctype[^>]*>", "", html, flags=re.I)
        inner = re.sub(r"<script\b.*?</script>", "", inner, flags=re.I | re.S)
    else:
        inner = _htmlmod.escape(text or "").replace("\r\n", "\n").replace("\n", "<br>")
    plain = text or _htmlmod.unescape(re.sub(r"<[^>]+>", " ", html or ""))
    q_text = "\n\n%s\n%s" % (attr, "\n".join("> " + ln for ln in plain.replace("\r\n", "\n").split("\n")))
    q_html = ('<br><div class="gmail_quote"><div dir="ltr" class="gmail_attr">%s<br></div>'
              '<blockquote class="gmail_quote" style="%s">%s</blockquote></div>'
              % (_htmlmod.escape(attr), _QUOTE_STYLE, inner))
    return q_text, q_html


def _add_reply_quote(message_id, body_text, body_html):
    """Append the quote of `message_id` to a reply. A failed fetch must not stop the
    send, so the reply then goes out without the quote."""
    try:
        m = gget(f"/messages/{message_id}", format="full")
        text, html = _decode_body(m.get("payload", {}))
        q_text, q_html = reply_quote(m.get("payload", {}).get("headers", []), text, html)
    except Exception:
        log.warning("could not quote message %s in the reply", message_id)
        return body_text, body_html
    if not body_html:
        body_html = _htmlmod.escape(body_text or "").replace("\n", "<br>")
    return (body_text or "") + q_text, body_html + q_html


def _build_raw_message(to, subject, body, cc=None, bcc=None, in_reply_to=None,
                       references=None, body_html=None, attachments=None):
    """Build an RFC 2822 message and return its base64url-encoded form.
    Shared by the immediate-send path and the Deferred Action Engine (send-later /
    undo-send), so message content is captured at the moment the user hit Send."""
    msg = EmailMessage()
    if to:                          # a reply can go to Cc or Bcc only
        msg["To"] = to
    if cc:
        msg["Cc"] = cc
    if bcc:
        msg["Bcc"] = bcc            # Gmail strips Bcc from the delivered copy
    msg["Subject"] = subject
    if _user_email:
        # Gmail passes a raw message's From through untouched (it only checks the
        # address is one you may send as), so the display name has to be set here.
        msg["From"] = formataddr((_user_name or "", _user_email))
    if in_reply_to:
        msg["In-Reply-To"] = in_reply_to
        # RFC 2822 wants the full ancestry; fall back to just the parent id.
        msg["References"] = references or in_reply_to
    msg.set_content(body or "")          # plain-text part (fallback)
    if body_html:
        msg.add_alternative(body_html, subtype="html")  # -> multipart/alternative
    for fname, mime, data in (attachments or []):
        maintype, _, subtype = (mime or "application/octet-stream").partition("/")
        msg.add_attachment(data, maintype=maintype, subtype=subtype or "octet-stream",
                           filename=fname or "attachment")  # -> multipart/mixed
    return base64.urlsafe_b64encode(msg.as_bytes()).decode()


def _send_raw(raw, thread_id=None):
    send_body = {"raw": raw}
    if thread_id:
        send_body["threadId"] = thread_id
    return gpost("/messages/send", json=send_body)


def send_message(to, subject, body, thread_id=None, in_reply_to=None,
                 references=None, cc=None, bcc=None, body_html=None, attachments=None):
    raw = _build_raw_message(to, subject, body, cc=cc, bcc=bcc, in_reply_to=in_reply_to,
                             references=references, body_html=body_html, attachments=attachments)
    return _send_raw(raw, thread_id=thread_id)


# ----------------------------------------------------------------------------
# Persistence: snooze.db (WAL mode). Holds the Deferred Action Engine queue and
# the Settings Store. All writes are serialized through _DAE_LOCK; WAL lets reads
# run concurrently with the single writer.
# ----------------------------------------------------------------------------
_DAE_LOCK = threading.Lock()
DAE_TICK = 5            # seconds between scheduler ticks (catches the undo-send window)
_dae_wake = threading.Event()   # set to make the scheduler tick immediately


def db():
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=5000")
    return conn


def migrate_db():
    """Create the DAE + settings tables and migrate the legacy `snoozed` table.
    Idempotent — safe to run on every startup and safe to re-run after a crash."""
    conn = sqlite3.connect(DB_PATH)
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("""CREATE TABLE IF NOT EXISTS deferred_actions (
        id TEXT PRIMARY KEY, kind TEXT NOT NULL,
        thread_id TEXT, message_id TEXT,
        payload TEXT NOT NULL DEFAULT '{}',
        fire_at INTEGER NOT NULL,
        status TEXT NOT NULL DEFAULT 'pending',
        created_at INTEGER NOT NULL, attempts INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_da_fire ON deferred_actions (fire_at) WHERE status='pending'")
    conn.execute("CREATE INDEX IF NOT EXISTS idx_da_thread ON deferred_actions (thread_id) WHERE status='pending'")
    conn.execute("CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    # List-row metadata (see _meta_restore): survives a restart, evicted by history
    conn.execute("CREATE TABLE IF NOT EXISTS meta_cache (message_id TEXT PRIMARY KEY, "
                 "body TEXT NOT NULL, at INTEGER NOT NULL)")
    # Cache of the body-buried unsubscribe scan (per message): https_url='' means scanned,
    # no opt-out link found. Lets inbox list rows show the Unsubscribe banner without
    # re-downloading each body — the scan runs once, on arrival or first sight.
    conn.execute("""CREATE TABLE IF NOT EXISTS unsub_scan (
        message_id TEXT PRIMARY KEY,
        https_url  TEXT NOT NULL DEFAULT '',
        checked_at INTEGER NOT NULL
    )""")
    # Cache of the Docs/Drive link extraction (per message): links is a JSON array,
    # '[]' means scanned and nothing found. A message body never changes once it has
    # arrived, so this is a permanent answer — without it the list re-downloaded every
    # visible body on every repaint, which was the single largest quota drain in the app.
    conn.execute("""CREATE TABLE IF NOT EXISTS doc_links (
        message_id TEXT PRIMARY KEY,
        links      TEXT NOT NULL DEFAULT '[]',
        checked_at INTEGER NOT NULL
    )""")
    # Contact autocomplete (see _refresh_contacts): one row per address you have sent
    # mail to. contact_sources holds the sent messages a refresh already read, so the
    # next refresh fetches only mail sent since.
    conn.execute("""CREATE TABLE IF NOT EXISTS contacts (
        email     TEXT PRIMARY KEY,
        address   TEXT NOT NULL,
        name      TEXT NOT NULL DEFAULT '',
        last_sent INTEGER NOT NULL DEFAULT 0
    )""")
    conn.execute("CREATE TABLE IF NOT EXISTS contact_sources (message_id TEXT PRIMARY KEY)")
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    if "snoozed" in tables:
        now = int(time.time())
        for tid, wake_at in conn.execute("SELECT thread_id, wake_at FROM snoozed").fetchall():
            conn.execute(
                "INSERT OR IGNORE INTO deferred_actions "
                "(id, kind, thread_id, payload, fire_at, status, created_at, attempts) "
                "VALUES (?,?,?,?,?,?,?,0)",
                (secrets.token_hex(16), "snooze_wake", tid, "{}", int(wake_at),
                 "pending" if wake_at > now else "fired", now))
        conn.execute("DROP TABLE snoozed")
        log.info("migrated %s legacy snooze rows into deferred_actions", "all")
    conn.commit()
    conn.close()


# ---------- Settings Store ----------
SETTINGS_DEFAULTS = {
    "signature": "",
    "undo_send_window": 10,        # seconds; 0 disables undo-send
    "dark_mode": "auto",           # auto | light | dark
    "default_snooze": "later_today",
    "snippets": [],                # [{id, title, html}]
    "image_block": False,          # show remote images by default (toggle in Settings to block)
    "page_size": 50,
    "followup_default_days": 3,
    "notifications": True,         # Inbox-branded macOS banners on new unread mail
    "notification_sound": True,    # play the system alert sound with each banner
    "otp_banners": True,           # banner for an emailed verification code; click types it
}


def _get_setting(key, default=None):
    conn = db()
    row = conn.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
    conn.close()
    if row is None:
        return SETTINGS_DEFAULTS.get(key, default)
    try:
        return json.loads(row[0])
    except Exception:
        return row[0]


def _set_setting(key, value):
    with _DAE_LOCK:
        conn = db()
        conn.execute("INSERT OR REPLACE INTO settings (key, value) VALUES (?, ?)",
                     (key, json.dumps(value)))
        conn.commit()
        conn.close()


# ---------- Deferred Action Engine ----------
def _dae_enqueue(kind, fire_at, thread_id=None, message_id=None, payload=None):
    action_id = secrets.token_hex(16)
    with _DAE_LOCK:
        conn = db()
        conn.execute(
            "INSERT INTO deferred_actions "
            "(id, kind, thread_id, message_id, payload, fire_at, status, created_at, attempts) "
            "VALUES (?,?,?,?,?,?,?,?,0)",
            (action_id, kind, thread_id, message_id, json.dumps(payload or {}),
             int(fire_at), "pending", int(time.time())))
        conn.commit()
        conn.close()
    _dae_wake.set()
    return action_id


def _dae_cancel(action_id):
    with _DAE_LOCK:
        conn = db()
        n = conn.execute("UPDATE deferred_actions SET status='cancelled' "
                         "WHERE id=? AND status='pending'", (action_id,)).rowcount
        conn.commit()
        conn.close()
    return bool(n)


def _dae_cancel_kind_for_thread(kind, thread_id):
    """Cancel any pending action of `kind` for a thread (e.g. re-snooze supersedes)."""
    with _DAE_LOCK:
        conn = db()
        conn.execute("UPDATE deferred_actions SET status='cancelled' "
                     "WHERE kind=? AND thread_id=? AND status='pending'", (kind, thread_id))
        conn.commit()
        conn.close()


def _mark_action(action_id, status):
    with _DAE_LOCK:
        conn = db()
        conn.execute("UPDATE deferred_actions SET status=? WHERE id=?", (status, action_id))
        conn.commit()
        conn.close()


def _retry_or_fail(action_id, new_attempts, new_fire_at, max_attempts=5):
    with _DAE_LOCK:
        conn = db()
        if new_attempts >= max_attempts:
            conn.execute("UPDATE deferred_actions SET status='failed', attempts=? WHERE id=?",
                         (new_attempts, action_id))
        else:
            conn.execute("UPDATE deferred_actions SET attempts=?, fire_at=? WHERE id=?",
                         (new_attempts, new_fire_at, action_id))
        conn.commit()
        conn.close()


def snooze_thread(thread_id, wake_epoch):
    """Snooze a thread: archive it under the Snoozed label and queue a wake."""
    sid = ensure_label("Snoozed")
    modify_thread(thread_id, add=[sid], remove=["INBOX"])
    _dae_cancel_kind_for_thread("snooze_wake", thread_id)  # re-snooze supersedes
    _dae_enqueue("snooze_wake", wake_epoch, thread_id=thread_id)


def _handle_snooze_wake(thread_id, message_id, payload):
    sid = ensure_label("Snoozed")
    modify_thread(thread_id, add=["INBOX"], remove=[sid])
    SYNC["version"] += 1


def _handle_send(thread_id, message_id, payload):
    """Used for both send_scheduled and undo_send_commit — raw built at enqueue."""
    _send_raw(payload["raw_b64"], thread_id=thread_id)
    SYNC["version"] += 1


def _handle_followup_nudge(thread_id, message_id, payload):
    """Re-surface a sent thread to the inbox if no reply has arrived."""
    thread = gget(f"/threads/{thread_id}", format="metadata", metadataHeaders=["From"])
    sent_at = payload.get("sent_at_epoch", 0)
    has_reply = any(
        int(m.get("internalDate", 0)) / 1000 > sent_at
        and (_user_email or "") not in (_header(m.get("payload", {}).get("headers", []), "From") or "")
        for m in thread.get("messages", [])
    )
    if not has_reply:
        modify_thread(thread_id, add=["INBOX"])
        SYNC["version"] += 1


_DAE_HANDLERS = {
    "snooze_wake": _handle_snooze_wake,
    "send_scheduled": _handle_send,
    "undo_send_commit": _handle_send,
    "followup_nudge": _handle_followup_nudge,
}


def _dae_tick():
    now = int(time.time())
    with _DAE_LOCK:
        conn = db()
        due = conn.execute(
            "SELECT id, kind, thread_id, message_id, payload, attempts "
            "FROM deferred_actions WHERE status='pending' AND fire_at <= ? "
            "ORDER BY fire_at LIMIT 20", (now,)).fetchall()
        conn.close()
    for action_id, kind, thread_id, message_id, payload_json, attempts in due:
        handler = _DAE_HANDLERS.get(kind)
        if not handler:
            log.warning("DAE: unknown kind %r (action %s)", kind, action_id)
            _mark_action(action_id, "failed")
            continue
        try:
            handler(thread_id, message_id, json.loads(payload_json or "{}"))
            _mark_action(action_id, "fired")
        except Exception as exc:
            backoff = min(3600, 60 * (2 ** attempts))
            log.exception("DAE: %s %s failed (attempt %d): %s", kind, action_id, attempts + 1, exc)
            _retry_or_fail(action_id, attempts + 1, now + backoff)


def _scheduler_loop():
    """The Deferred Action Engine: poll due actions every DAE_TICK seconds."""
    while True:
        try:
            _dae_tick()
        except Exception:
            log.exception("DAE: tick crashed")
        _dae_wake.wait(timeout=DAE_TICK)
        _dae_wake.clear()


# ----------------------------------------------------------------------------
# Native push notifications — Inbox-branded macOS banners on new unread mail
# ----------------------------------------------------------------------------
# Fired by the history poller below. A click must open the thread, and on macOS 26
# only UNUserNotificationCenter banners run their click action: terminal-notifier
# rides the legacy NSUserNotification API and its -execute never fires. So banners
# go, in order, through:
#   1. /Applications/Inbox Notifier.app: a rebranded copy of a UN notifier app that
#      takes a JSON spec ("Inbox" name and icon, own row in System Settings →
#      Notifications). setup_notifier.sh builds it. Override with INBOX_UN_BRANDED.
#   2. INBOX_UN_NOTIFIER (default /Applications/MIST Notifier.app from the
#      exobrain-harness repo): same contract, but banners show that app's name.
#      Only used while (1) is missing or has no notification permission.
#   3. terminal-notifier: shows the banner, but the click does nothing on macOS 26.
#
# Fallback-only option: set INBOX_NOTIFY_SENDER to a local app's bundle id to have
# plain terminal-notifier banners show that app's name. Left unset in the repo on
# purpose — a bundle id is machine-specific and can embed a real name, which must
# never land in this public repo. (setup_notifier.sh derives the branded bundle's
# id from the installed launcher at build time for the same reason.)
_UN_BRANDED = os.environ.get("INBOX_UN_BRANDED", "/Applications/Inbox Notifier.app")
_UN_NOTIFIER = os.environ.get("INBOX_UN_NOTIFIER", "/Applications/MIST Notifier.app")
_UN_SPEC_DIR = os.path.expanduser("~/Library/Caches/inbox-notify")
_NOTIFIER = shutil.which("terminal-notifier")
_NOTIFY_SENDER = os.environ.get("INBOX_NOTIFY_SENDER")  # fallback path only, see above
_NOTIFY_ICON = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static", "favicon.png")
_notified_ids = set()   # message ids already pushed, so a re-poll never double-fires
_NOTIFIED_CAP = 500


def _un_apps():
    """UN notifier apps that exist, Inbox-branded first."""
    return [a for a in dict.fromkeys((_UN_BRANDED, _UN_NOTIFIER)) if a and os.path.isdir(a)]


def _post_un(app_path, spec):
    """Post one banner through a UN notifier app (JSON spec, `post <path>` CLI).
    True when the app reported delivery. False (not installed, permission still
    pending or denied, timeout) sends the caller to the next notifier."""
    os.makedirs(_UN_SPEC_DIR, exist_ok=True)
    spec_path = os.path.join(_UN_SPEC_DIR, f"{secrets.token_hex(6)}.json")
    result = spec_path + ".result"
    try:
        with open(spec_path, "w") as f:
            json.dump(spec, f)
        subprocess.run(["/usr/bin/open", "-n", "-a", app_path, "--args", "post", spec_path],
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=10)
        for _ in range(40):   # the app writes {"ok": ...} next to the spec, then exits
            if os.path.exists(result):
                break
            time.sleep(0.2)
        with open(result) as f:
            ok = json.load(f).get("ok") is True
    except Exception:  # noqa: BLE001 - any failure means "try the next notifier"
        log.info("banner via %s failed", app_path)
        ok = False
    finally:
        for p in (spec_path, result):
            try:
                os.remove(p)
            except OSError:
                pass
    return ok


def _post_any_un(spec):
    """Try each installed UN notifier in order; True on the first delivery."""
    return any(_post_un(a, spec) for a in _un_apps())


def _notify_tn(title, message, subtitle, target, group):
    """terminal-notifier fallback: the banner shows, the click is dead on macOS 26."""
    if not _NOTIFIER:
        return
    cmd = [_NOTIFIER, "-title", title, "-message", message]
    if subtitle:
        cmd += ["-subtitle", subtitle]
    if group:
        # Same group -> new banner replaces the stale one instead of stacking.
        cmd += ["-group", group]
    if _get_setting("notification_sound", True):
        cmd += ["-sound", "default"]
    # Plain terminal-notifier: dress it up as best we can.
    if _NOTIFY_SENDER:
        cmd += ["-sender", _NOTIFY_SENDER]   # show + group under that app (incl. its icon)
    if os.path.exists(_NOTIFY_ICON):
        cmd += ["-appIcon", _NOTIFY_ICON]    # bundled Inbox glyph — the default branding
    cmd += ["-execute", f'open "{target}"']
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    except Exception:
        log.exception("notify failed")


def _notify_spec(title, message, subtitle, target, group, sound):
    """The UN notifier spec for one mail banner. `group` doubles as the replace id,
    so new mail on a thread swaps out its stale banner instead of stacking."""
    spec = {"title": title, "body": message, "link": target,
            "group": "inbox-mail", "sound": "default" if sound else "none"}
    if subtitle:
        spec["subtitle"] = subtitle
    if group:
        spec["id"] = f"inbox-{group}"
    return spec


def _notify(title, message, subtitle=None, thread_id=None, group=None):
    """Fire one Inbox banner whose click opens the thread (or raises the app for a
    summary banner). Runs on its own thread so the poller never waits on it."""
    target = f"inboxclone://thread/{thread_id}" if thread_id else "inboxclone://"
    spec = _notify_spec(title, message, subtitle, target, group,
                        _get_setting("notification_sound", True))

    def send():
        if not _post_any_un(spec):
            _notify_tn(title, message, subtitle, target, group)
    threading.Thread(target=send, name="notify", daemon=True).start()


def _notify_new_mail(message_ids):
    """Push a banner for genuinely-new unread inbox mail. Collapses a burst into one
    summary so a bulk sync never floods the screen."""
    if not (_NOTIFIER or _un_apps()) or not _get_setting("notifications", True):
        return
    fresh = [mid for mid in message_ids if mid not in _notified_ids]
    if not fresh:
        return
    cards = []
    for mid in fresh:
        _notified_ids.add(mid)
        m = _get_meta(mid)
        if not m:
            continue
        labels = m.get("labelIds", []) or []
        if "UNREAD" not in labels or "SENT" in labels:
            continue   # already read, or it's my own outgoing mail
        headers = m.get("payload", {}).get("headers", [])
        name, addr = _parse_addr(_header(headers, "From"))
        subject = _header(headers, "Subject") or "(no subject)"
        snippet = _htmlmod.unescape(m.get("snippet", "")).strip()
        cards.append((name or addr or "New message", subject, snippet, m.get("threadId")))
    # Bound the dedupe set so it can't grow without limit on a long-running process.
    if len(_notified_ids) > _NOTIFIED_CAP:
        for mid in list(_notified_ids)[:-_NOTIFIED_CAP]:
            _notified_ids.discard(mid)
    if not cards:
        return
    if len(cards) == 1:
        sender, subject, snippet, tid = cards[0]
        # Full-card layout: sender / subject / body preview. Without a snippet the
        # subject stays in the message slot so the banner never looks empty.
        if snippet:
            _notify(sender, snippet[:180], subtitle=subject[:120], thread_id=tid,
                    group=f"thread-{tid}" if tid else None)
        else:
            _notify(sender, subject, thread_id=tid,
                    group=f"thread-{tid}" if tid else None)
    else:
        senders = ", ".join(dict.fromkeys(c[0] for c in cards))
        _notify(f"{len(cards)} new messages", senders[:120], group="new-mail-burst")


# ----------------------------------------------------------------------------
# Emailed verification codes — a banner that fills the code on click
# ----------------------------------------------------------------------------
# The history poller hands every new inbox message id to _otp_scan, which pulls
# the body, runs otp.extract_code (the rules live in otp.py; the iPhone app has a
# line-for-line port) and raises one banner per code: "Code 482913 from GitHub".
# The click runs otp-fill.sh, which copies the code and types it into the field
# that has focus, so the flow matches the system's own SMS-code popup. Codes are
# validated against [A-Z0-9]{4,8} before they touch a shell command.
#
# The click needs a notifier on UNUserNotificationCenter. terminal-notifier's
# -execute rides the legacy NSUserNotification API, and on macOS 26 a click on
# its banner never runs the command. So when a UN notifier app that takes a JSON
# spec with a "cmd:<shell>" click link is installed (MIST Notifier from the
# exobrain-harness repo, or any app at INBOX_UN_NOTIFIER with the same contract),
# code banners go through it, and terminal-notifier is the fallback.
_OTP_FILL = os.path.join(os.path.dirname(os.path.abspath(__file__)), "otp-fill.sh")
_OTP_FIELDS = ("id,threadId,internalDate,labelIds,payload(mimeType,headers,body/data,"
               "parts(mimeType,body/data,parts(mimeType,body/data,parts(mimeType,body/data))))")
_otp_seen = set()
_OTP_MAX_AGE = 15 * 60   # ignore codes older than this (a backfill after sleep)


@_background_work
def _otp_scan(message_ids):
    """Detect one-time codes in freshly arrived mail and banner each one."""
    if not (_NOTIFIER or _un_apps()) or not _get_setting("otp_banners", True):
        return
    for mid in message_ids:
        if mid in _otp_seen:
            continue
        _otp_seen.add(mid)
        try:
            full = gget(f"/messages/{mid}", format="full", fields=_OTP_FIELDS)
        except Exception:  # noqa: BLE001 - a vanished message is not an error worth a banner
            log.info("otp scan: could not fetch %s", mid)
            continue
        labels = full.get("labelIds") or []
        if "SENT" in labels or "DRAFT" in labels:
            continue
        age = time.time() - int(full.get("internalDate", 0)) / 1000
        if age > _OTP_MAX_AGE:
            continue
        headers = full.get("payload", {}).get("headers", [])
        subject = _header(headers, "Subject")
        sender = _header(headers, "From")
        text, html = _decode_body(full.get("payload", {}))
        hit = otp.extract_code(subject, text or html, sender)
        if not hit and html and text:
            hit = otp.extract_code(subject, html, sender)   # the code sat in an HTML-only cell
        if not hit:
            continue
        _notify_otp(hit["code"], hit["service"], full.get("threadId"))
    if len(_otp_seen) > _NOTIFIED_CAP:
        for old in list(_otp_seen)[:-_NOTIFIED_CAP]:
            _otp_seen.discard(old)


def _notify_otp_un(code, service, thread_id=None):
    """Post the code banner through a UN notifier app. True when it reported
    delivery; False sends the caller to the terminal-notifier fallback."""
    spec = {"title": f"Code {code} from {service}",
            "body": "Click to type it into the active field (also copied)",
            "link": f"cmd:{shlex.quote(_OTP_FILL)} {code}",
            "id": f"otp-{code}", "group": "inbox-otp",
            "sound": "default" if _get_setting("notification_sound", True) else "none"}
    ok = _post_any_un(spec)
    if ok:
        log.info("otp banner: %s from %s (thread %s, UN notifier)", code, service, thread_id)
    return ok


def _notify_otp(code, service, thread_id=None):
    """Banner: title carries the code and sender; the click types it."""
    if not re.fullmatch(r"[A-Z0-9]{4,8}", code):
        return
    if _notify_otp_un(code, service, thread_id):
        return
    if not _NOTIFIER:
        return
    cmd = [_NOTIFIER, "-title", f"Code {code} from {service}",
           "-message", "Click to type it into the active field (also copied)",
           "-group", f"otp-{code}", "-execute", f'"{_OTP_FILL}" {code}']
    if _get_setting("notification_sound", True):
        cmd += ["-sound", "default"]
    if _NOTIFY_SENDER:
        cmd += ["-sender", _NOTIFY_SENDER]
    if os.path.exists(_NOTIFY_ICON):
        cmd += ["-appIcon", _NOTIFY_ICON]
    try:
        subprocess.Popen(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        log.info("otp banner: %s from %s (thread %s)", code, service, thread_id)
    except Exception:
        log.exception("otp banner failed")


# ----------------------------------------------------------------------------
# Live sync — poll Gmail's History API for deltas, push to browsers via SSE
# ----------------------------------------------------------------------------
POLL_INTERVAL = 8  # seconds
SYNC = {"version": 0, "history_id": None}
# Deep-link signals pushed over SSE: "open this thread" (inboxclone://) and "open
# compose with these fields" (mailto:). Each carries its time, so a window that
# connects just after the link arrived (the link handler launched it) still gets
# it; see _SIGNAL_REPLAY.
_focus = {"tid": None, "v": 0, "t": 0.0}
_compose = {"fields": None, "v": 0, "t": 0.0}
_SIGNAL_REPLAY = 30   # seconds a fresh SSE client replays a pending signal


def _history_loop():
    while True:
        try:
            if SYNC["history_id"] is None:
                SYNC["history_id"] = gget("/profile").get("historyId")
                _set_setting("meta_history_id", SYNC["history_id"])
            else:
                try:
                    resp = gget("/history", startHistoryId=SYNC["history_id"],
                                historyTypes=["messageAdded", "labelAdded", "labelRemoved"])
                    if resp.get("history"):
                        SYNC["version"] += 1  # something changed -> tell the browser
                        # Someone (another client, a filter, Gmail itself) moved labels.
                        # Drop those rows from the metadata cache so the next repaint
                        # refetches exactly them and nothing else.
                        _meta_evict(list(_history_changed_ids(resp["history"])))
                        # Scan newly-arrived inbox mail for body-buried unsubscribe links now,
                        # so the banner is ready in the list row by the time it's viewed.
                        added = [ma["message"]["id"]
                                 for h in resp["history"]
                                 for ma in h.get("messagesAdded", [])
                                 if "INBOX" in (ma.get("message", {}).get("labelIds") or [])]
                        if added:
                            enqueue_unsub_scan(added)
                            _notify_new_mail(added)
                            threading.Thread(target=_otp_scan, args=(added,), daemon=True).start()
                    new_id = resp.get("historyId", SYNC["history_id"])
                    if new_id != SYNC["history_id"]:
                        _set_setting("meta_history_id", new_id)
                    SYNC["history_id"] = new_id
                except GmailHTTPError as he:
                    # 404 = startHistoryId too old; reset cursor and force a refresh
                    if he.status == 404:
                        _meta_clear()
                        SYNC["history_id"] = gget("/profile").get("historyId")
                        _set_setting("meta_history_id", SYNC["history_id"])
                        SYNC["version"] += 1
                    else:
                        raise
        except Exception:
            log.exception("history poll failed")
        time.sleep(POLL_INTERVAL)


# ----------------------------------------------------------------------------
# Body-unsubscribe scan cache
# Senders that omit the List-Unsubscribe header (KaraFun et al.) bury the opt-out in
# the body. List rows are fetched WITHOUT body bytes (cheap), so we can't scan them
# inline. Instead we scan each message's body once — on arrival (history poller) or the
# first time a list row is built — on a background worker, and cache the result so the
# Unsubscribe banner can show in the inbox list without re-downloading bodies.
# ----------------------------------------------------------------------------
# Body-only field mask: text parts down the same nesting depth as the list mask, no headers.
_BODY_FIELDS = ("payload(mimeType,body/data,parts(mimeType,body/data,"
                "parts(mimeType,body/data,parts(mimeType,body/data))))")
_unsub_q = queue.Queue()
_unsub_queued = set()           # ids already queued this run, so we don't re-enqueue dupes
_unsub_queued_lock = threading.Lock()


def unsub_cache_get(ids):
    """Return {message_id: https_url} for the scanned ids (url '' = none found)."""
    ids = [i for i in ids if i]
    if not ids:
        return {}
    out, conn = {}, db()
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for mid, url in conn.execute(
                    f"SELECT message_id, https_url FROM unsub_scan WHERE message_id IN ({ph})",
                    chunk).fetchall():
                out[mid] = url
    finally:
        conn.close()
    return out


def unsub_cache_put(mid, url):
    conn = db()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO unsub_scan (message_id, https_url, checked_at) "
                         "VALUES (?,?,?)", (mid, url or "", int(time.time())))
    finally:
        conn.close()


def doc_links_cache_get(ids):
    """Return {message_id: [link, ...]} for ids already scanned. Missing key = never scanned."""
    ids = [i for i in ids if i]
    if not ids:
        return {}
    out, conn = {}, db()
    try:
        for i in range(0, len(ids), 400):
            chunk = ids[i:i + 400]
            ph = ",".join("?" * len(chunk))
            for mid, links in conn.execute(
                    f"SELECT message_id, links FROM doc_links WHERE message_id IN ({ph})",
                    chunk).fetchall():
                try:
                    out[mid] = json.loads(links)
                except Exception:
                    out[mid] = []
    finally:
        conn.close()
    return out


def doc_links_cache_put(mid, links):
    conn = db()
    try:
        with conn:
            conn.execute("INSERT OR REPLACE INTO doc_links (message_id, links, checked_at) "
                         "VALUES (?,?,?)", (mid, json.dumps(links or []), int(time.time())))
    finally:
        conn.close()


def enqueue_unsub_scan(ids):
    """Queue message ids for a one-time body scan (skips ids already queued this run)."""
    with _unsub_queued_lock:
        fresh = [i for i in ids if i and i not in _unsub_queued]
        _unsub_queued.update(fresh)
    for i in fresh:
        _unsub_q.put(i)


@_background_work
def _unsub_scan_loop():
    found_pending = False
    while True:
        mid = _unsub_q.get()
        try:
            # Skip if a prior run already cached it (queue can outlive the cache check).
            if mid in unsub_cache_get([mid]):
                continue
            full = gget(f"/messages/{mid}", format="full", fields=_BODY_FIELDS)
            _t, html = _decode_body(full.get("payload", {}))
            info = find_body_unsubscribe(html)
            unsub_cache_put(mid, info["httpsUrl"] if info else "")
            if info:
                found_pending = True
        except Exception:
            log.exception("unsub body scan failed for %s", mid)
        finally:
            _unsub_q.task_done()
        # Coalesce UI refreshes: nudge the browser once a backfill batch drains, not per hit.
        if found_pending and _unsub_q.empty():
            SYNC["version"] += 1
            found_pending = False
        time.sleep(0.05)  # the quota budget in _request does the real pacing


def apply_body_unsub(rows):
    """For list rows with no header-based unsubscribe, fill in a body-buried opt-out from
    the cache, and enqueue a background scan for any not yet cached (shows next refresh)."""
    need = [r for r in rows if not r.get("unsub") and r.get("messageId")]
    if not need:
        return
    cached = unsub_cache_get([r["messageId"] for r in need])
    missing = []
    for r in need:
        mid = r["messageId"]
        if mid in cached:
            url = cached[mid]
            if url:
                r["unsub"] = {"available": True, "method": "link", "httpsUrl": url,
                              "mailto": None, "mailtoSubject": "unsubscribe", "source": "body"}
        else:
            missing.append(mid)
    if missing:
        enqueue_unsub_scan(missing)


# ----------------------------------------------------------------------------
# Snooze preset resolution (Inbox-style)
# ----------------------------------------------------------------------------
def resolve_snooze(preset):
    from datetime import timedelta
    now = datetime.now().astimezone()
    if preset == "later_today":
        target = now + timedelta(hours=3)
    elif preset == "tomorrow":
        target = (now + timedelta(days=1)).replace(hour=8, minute=0, second=0, microsecond=0)
    elif preset == "this_weekend":
        days = (5 - now.weekday()) % 7  # Saturday
        days = days or 7
        target = (now + timedelta(days=days)).replace(hour=8, minute=0, second=0, microsecond=0)
    elif preset == "next_week":
        days = (7 - now.weekday()) % 7 or 7
        target = (now + timedelta(days=days)).replace(hour=8, minute=0, second=0, microsecond=0)
    elif preset == "someday":
        import random
        target = (now + timedelta(days=random.randint(30, 90))).replace(hour=8, minute=0, second=0, microsecond=0)
    else:
        target = now + timedelta(hours=3)
    return int(target.timestamp())


# ----------------------------------------------------------------------------
# Routes — pages
# ----------------------------------------------------------------------------
@app.route("/")
def index():
    return render_template("index.html", open_thread="")


@app.route("/thread/<thread_id>")
def open_thread_route(thread_id):
    """Deep-link target. If the thread can't be served, fall back to Gmail."""
    gmail_fallback = request.args.get("gmail") or gmail_permalink(thread_id)
    try:
        get_service()
        fetch_thread(thread_id)  # verify it exists / is reachable
    except Exception:
        return redirect(gmail_fallback)
    return render_template("index.html", open_thread=thread_id)


@app.route("/shared/<path:name>")
def shared_file(name):
    """Scripts shared with the iOS and Android readers (shared/linkify.js)."""
    return send_from_directory(os.path.join(HERE, "shared"), name)


# ----------------------------------------------------------------------------
# Routes — API
# ----------------------------------------------------------------------------
@app.route("/api/health")
def api_health():
    authed = os.path.exists(TOKEN_PATH)
    return jsonify({"ok": True, "authed": authed, "email": _user_email})


@app.route("/api/stream")
def api_stream():
    """Server-Sent Events: emit on mailbox change (version) or a deep-link focus request."""
    def gen():
        last = SYNC["version"]
        now = time.time()
        # A signal from the last few seconds was meant for this window: the link
        # handler raised it before the page connected. Replay it once.
        last_focus = _focus["v"] - 1 if _focus["tid"] and now - _focus["t"] < _SIGNAL_REPLAY \
            else _focus["v"]
        last_compose = _compose["v"] - 1 if _compose["fields"] and now - _compose["t"] < _SIGNAL_REPLAY \
            else _compose["v"]
        yield "retry: 4000\n\n"
        while True:
            if _focus["v"] != last_focus:
                last_focus = _focus["v"]
                yield f"data: {json.dumps({'focus': _focus['tid']})}\n\n"
            elif _compose["v"] != last_compose:
                last_compose = _compose["v"]
                yield f"data: {json.dumps({'compose': _compose['fields']})}\n\n"
            elif SYNC["version"] != last:
                last = SYNC["version"]
                yield f"data: {json.dumps({'version': last})}\n\n"
            else:
                yield ": ping\n\n"  # heartbeat keeps the connection open
            time.sleep(1)
    return Response(gen(), mimetype="text/event-stream",
                    headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no",
                             "Connection": "keep-alive"})


@app.route("/api/open_thread", methods=["POST"])
def api_open_thread():
    """A deep link asks the running window to surface a thread (pushed via SSE)."""
    _focus["tid"] = (request.json or {}).get("threadId")
    _focus["t"] = time.time()
    _focus["v"] += 1
    return jsonify({"ok": True})


def parse_mailto(url):
    """RFC 6068 mailto: URL -> compose fields {to, cc, bcc, subject, body}.
    Addresses in the path and in a `to=` header join; header names are
    case-insensitive; unknown headers (In-Reply-To and others) are dropped."""
    url = (url or "").strip()
    if not url.lower().startswith("mailto:"):
        return None
    rest = url[len("mailto:"):]
    path, _, query = rest.partition("?")
    fields = {"to": [], "cc": [], "bcc": [], "subject": "", "body": ""}
    if path:
        fields["to"].append(unquote(path))
    # Split by hand: parse_qsl would turn "+" into a space, but RFC 6068 keeps "+"
    # literal (spaces arrive as %20).
    for pair in filter(None, query.split("&")):
        k, _, v = pair.partition("=")
        k, v = unquote(k).lower(), unquote(v)
        if k in ("to", "cc", "bcc") and v:
            fields[k].append(v)
        elif k in ("subject", "body") and not fields[k]:
            fields[k] = v
    for k in ("to", "cc", "bcc"):
        addrs = [a.strip() for part in fields[k] for a in part.split(",") if a.strip()]
        fields[k] = ", ".join(dict.fromkeys(addrs))
    return fields


@app.route("/api/compose", methods=["POST"])
def api_compose():
    """The mailto: handler asks the running window to open compose (pushed via SSE)."""
    url = (request.get_json(silent=True) or {}).get("url") or request.form.get("url", "")
    fields = parse_mailto(url)
    if fields is None:
        return jsonify({"ok": False, "error": "not a mailto: URL"}), 400
    _compose["fields"] = fields
    _compose["t"] = time.time()
    _compose["v"] += 1
    return jsonify({"ok": True, "fields": fields})


def _limit_arg(default=50):
    # Per-page size. Capped at 100 so a single fetch stays a small quota burst;
    # depth comes from pagination (pageToken), not from an ever-growing window.
    try:
        return min(max(int(request.args.get("limit", default)), 1), 100)
    except (TypeError, ValueError):
        return default


def inbox_totals():
    """Authoritative inbox counts straight from Gmail's INBOX label (no message fetch).

    Use the THREAD totals, not message totals: the list renders one row per
    conversation, so a thread with replies must count once. messagesTotal counts
    every message and inflates the sidebar past the number of visible rows."""
    info = gget("/labels/INBOX")
    return info.get("threadsTotal"), info.get("threadsUnread")


@app.route("/api/inbox")
def api_inbox():
    limit = _limit_arg()
    token = request.args.get("pageToken")
    try:
        ids, next_token = list_ids(label_ids=["INBOX"], max_results=limit,
                                   page_token=token, return_token=True)
        rows = summarize_ids(ids)
        # Pins are a shortlist, not a page of mail: a star from three weeks ago has to
        # stay at the top of the inbox even after 50 newer conversations bury it. Paging
        # alone can't do that (the starred thread sits several "Load more" clicks down,
        # and bundle counts satisfy the client's fill target long before it gets there),
        # so fetch the starred inbox on its own and merge it into the first page.
        if not token:
            seen_ids = set(ids)
            seen_tids = {r["id"] for r in rows}
            star_ids = [i for i in list_ids(label_ids=["INBOX", "STARRED"],
                                            max_results=PINNED_MAX)
                        if i not in seen_ids]
            if star_ids:
                rows += [r for r in summarize_ids(star_ids)
                         if r["pinned"] and r["id"] not in seen_tids]
    except Exception as e:
        return _error_response(e)
    try:
        total, unread = inbox_totals()
    except Exception:
        total, unread = None, None
    pinned = sorted((r for r in rows if r["pinned"]),
                    key=lambda r: int(r["ts"]), reverse=True)
    primary = [r for r in rows if not r["bundle"] and not r["pinned"]]
    # Smart-sort: float Gmail-flagged IMPORTANT + unread mail to the top, preserving
    # recency order within each group. A non-AI "priority inbox" honoring local/calm.
    primary.sort(key=lambda r: 0 if (r.get("important") and r.get("unread")) else 1)
    bundles = {}
    for r in rows:
        if r["pinned"]:
            continue
        if r["bundle"]:
            bundles.setdefault(r["bundle"], []).append(r)
    bundle_list = []
    for name in BUNDLE_ORDER:
        if name in bundles:
            bundle_list.append({
                "name": name,
                "icon": BUNDLE_META[name]["icon"],
                "color": BUNDLE_META[name]["color"],
                "count": len(bundles[name]),
                "items": bundles[name],
            })
    return jsonify({"pinned": pinned, "primary": primary, "bundles": bundle_list,
                    "email": _user_email, "limit": limit, "fetched": len(ids),
                    "nextPageToken": next_token, "inboxTotal": total, "inboxUnread": unread})


@app.route("/api/snoozed")
def api_snoozed():
    limit = _limit_arg()
    token = request.args.get("pageToken")
    try:
        sid = ensure_label("Snoozed")
        ids, next_token = list_ids(label_ids=[sid], max_results=limit,
                                   page_token=token, return_token=True)
        rows = summarize_ids(ids)
        conn = db()
        waked = dict(conn.execute(
            "SELECT thread_id, fire_at FROM deferred_actions "
            "WHERE kind='snooze_wake' AND status='pending'").fetchall())
        conn.close()
        for r in rows:
            w = waked.get(r["id"])
            if w:
                r["wake"] = "Snoozed until " + datetime.fromtimestamp(w).astimezone().strftime("%b %-d, %-I:%M %p")
        return jsonify({"items": rows, "email": _user_email, "limit": limit,
                        "fetched": len(ids), "nextPageToken": next_token})
    except Exception as e:
        return _error_response(e)


@app.route("/api/done_list")
def api_done_list():
    limit = _limit_arg()
    token = request.args.get("pageToken")
    try:
        ids, next_token = list_ids(q="-in:inbox -in:sent -in:draft -in:trash -in:spam -in:chats",
                                   max_results=limit, page_token=token, return_token=True)
        rows = summarize_ids(ids)
        return jsonify({"items": rows, "email": _user_email, "limit": limit,
                        "fetched": len(ids), "nextPageToken": next_token})
    except Exception as e:
        return _error_response(e)


@app.route("/api/sent")
def api_sent():
    limit = _limit_arg()
    token = request.args.get("pageToken")
    try:
        ids, next_token = list_ids(label_ids=["SENT"], max_results=limit,
                                   page_token=token, return_token=True)
        rows = summarize_ids(ids, outgoing=True)
        return jsonify({"items": rows, "email": _user_email, "limit": limit,
                        "fetched": len(ids), "nextPageToken": next_token})
    except Exception as e:
        return _error_response(e)


@app.route("/api/search")
def api_search():
    q = (request.args.get("q") or "").strip()
    if not q:
        return jsonify({"items": []})
    limit = _limit_arg()
    token = request.args.get("pageToken")
    try:
        ids, next_token = list_ids(q=q, max_results=limit, page_token=token, return_token=True)
        rows = summarize_ids(ids)
        return jsonify({"items": rows, "email": _user_email, "query": q, "limit": limit,
                        "fetched": len(ids), "nextPageToken": next_token})
    except Exception as e:
        return _error_response(e)


@app.route("/api/drafts")
def api_drafts():
    limit = _limit_arg()
    try:
        drafts = gget("/drafts", maxResults=limit).get("drafts", [])
        mid_to_did, ids = {}, []
        for dr in drafts:
            mid = (dr.get("message") or {}).get("id")
            if mid:
                mid_to_did[mid] = dr["id"]
                ids.append(mid)
        with ThreadPoolExecutor(max_workers=8) as ex:
            fetched = list(ex.map(_get_meta, ids))
        items = []
        for mid, msg in zip(ids, fetched):
            if not msg:
                continue
            headers = msg.get("payload", {}).get("headers", [])
            to_name, _ = _parse_addr(_header(headers, "To"))
            items.append({
                "draftId": mid_to_did[mid], "messageId": mid, "draft": True,
                "sender": ("To: " + (to_name or "(no recipient)")),
                "subject": _header(headers, "Subject") or "(no subject)",
                "snippet": msg.get("snippet", ""),
                "time": _fmt_time(_header(headers, "Date")),
                "ts": msg.get("internalDate", "0"),
            })
        items.sort(key=lambda r: int(r["ts"]), reverse=True)
        return jsonify({"items": items, "email": _user_email, "fetched": len(items), "nextPageToken": None})
    except Exception as e:
        return _error_response(e)


@app.route("/api/draft/<draft_id>")
def api_draft(draft_id):
    try:
        dr = gget(f"/drafts/{draft_id}", format="full")
        msg = dr.get("message", {})
        payload = msg.get("payload", {})
        headers = payload.get("headers", [])
        text, html = _decode_body(payload)
        body = text or re.sub(r"<[^>]+>", "", html or "")
        # threadId + In-Reply-To let the client open a reply draft in its thread, so the
        # message it answers stays visible; attachments carry the draft's existing files.
        return jsonify({"draftId": draft_id, "to": _header(headers, "To"),
                        "cc": _header(headers, "Cc"), "bcc": _header(headers, "Bcc"),
                        "subject": _header(headers, "Subject"), "body": body, "bodyHtml": html or None,
                        "threadId": msg.get("threadId"),
                        "inReplyTo": _header(headers, "In-Reply-To") or None,
                        "attachments": [{**a, "messageId": msg.get("id")}
                                        for a in _collect_attachments(payload)]})
    except Exception as e:
        return _error_response(e)


def _carry_draft_attachments(draft_id, keep=None):
    """(filename, mime, bytes) for each file on an existing draft, filtered by `keep`."""
    try:
        msg = gget(f"/drafts/{draft_id}", format="full").get("message", {})
    except Exception:
        log.warning("could not read draft %s to carry attachments", draft_id)
        return []
    out = []
    for a in _collect_attachments(msg.get("payload", {})):
        if a["drive"] or (keep is not None and a["filename"] not in keep):
            continue
        data = gget(f"/messages/{msg.get('id')}/attachments/{a['attachmentId']}").get("data", "")
        out.append((a["filename"], a["mimeType"], base64.urlsafe_b64decode(data)))
    return out


@app.route("/api/save_draft", methods=["POST"])
def api_save_draft():
    """Create or update a Gmail draft. Called repeatedly by the compose autosave, so
    after the first save it reuses the returned draftId to update in place (no dupes)."""
    d = request.json or {}
    to, subject = d.get("to", ""), d.get("subject", "")
    body_text, body_html = d.get("body", ""), d.get("html")
    cc, bcc = d.get("cc"), d.get("bcc")
    thread_id = d.get("threadId") or None
    in_reply_to, references = d.get("inReplyTo") or None, d.get("references") or None
    draft_id = d.get("draftId") or None
    try:
        # An update rebuilds the draft from scratch, so carry over the files it already
        # holds (ones attached in Gmail or by another client). keepAttachments names the
        # ones still wanted; absent means keep all, so an older client never drops a file.
        carried = _carry_draft_attachments(draft_id, d.get("keepAttachments")) if draft_id else []
        raw = _build_raw_message(to, subject, body_text, cc=cc, bcc=bcc,
                                 in_reply_to=in_reply_to, references=references,
                                 body_html=body_html, attachments=carried)
        message = {"raw": raw}
        if thread_id:
            message["threadId"] = thread_id
        body = {"message": message}
        res = gput(f"/drafts/{draft_id}", json=body) if draft_id else gpost("/drafts", json=body)
        return jsonify({"ok": True, "draftId": res.get("id")})
    except Exception as e:
        return _error_response(e)


@app.route("/api/discard_draft", methods=["POST"])
def api_discard_draft():
    try:
        gdelete(f"/drafts/{request.json['draftId']}")
        return jsonify({"ok": True})
    except Exception as e:
        return _error_response(e)


@app.route("/api/thread/<thread_id>")
def api_thread(thread_id):
    try:
        data = fetch_thread(thread_id)
        mark_read(thread_id)
        return jsonify(data)
    except Exception as e:
        return _error_response(e)


@app.route("/api/original/<message_id>")
def api_original(message_id):
    """Gmail's "Show original": the full RFC 822 source, every header included."""
    try:
        raw = gget(f"/messages/{message_id}", format="raw").get("raw", "")
        src = base64.urlsafe_b64decode(raw + "=" * (-len(raw) % 4)).decode("utf-8", "replace")
        return Response(src, mimetype="text/plain; charset=utf-8")
    except Exception as e:
        return _error_response(e)


@app.route("/api/attachment/<message_id>/<attachment_id>")
def api_attachment(message_id, attachment_id):
    """Stream a Gmail attachment (decoded from base64url) so the browser can open/save it."""
    try:
        data = gget(f"/messages/{message_id}/attachments/{attachment_id}")
        content = base64.urlsafe_b64decode(data.get("data", ""))
        name = (request.args.get("name") or "attachment").replace('"', "")
        mime = request.args.get("mime") or "application/octet-stream"
        # Preview images/PDFs in the browser; download everything else.
        disp = "inline" if (mime.startswith("image/") or mime == "application/pdf") else "attachment"
        return Response(content, mimetype=mime,
                        headers={"Content-Disposition": f'{disp}; filename="{name}"'})
    except Exception as e:
        return _error_response(e)


_SAFE_IMG_MIME = re.compile(r"^image/[a-z0-9.+-]{1,32}$", re.I)


@app.route("/api/inline/<message_id>/<attachment_id>")
def api_inline(message_id, attachment_id):
    """Serve an embedded (cid:) image so the body renders it. Separate from
    /api/attachment because this one is always inline, never a download."""
    try:
        mime = request.args.get("mime") or ""
        # The mime rides in the URL, so never echo it into a header unvalidated.
        if not _SAFE_IMG_MIME.match(mime):
            mime = "application/octet-stream"
        data = gget(f"/messages/{message_id}/attachments/{attachment_id}")
        content = base64.urlsafe_b64decode(data.get("data", ""))
        return Response(content, mimetype=mime, headers={
            "Content-Disposition": "inline",
            "Cache-Control": "private, max-age=3600",
        })
    except Exception as e:
        return _error_response(e)


@app.route("/api/done", methods=["POST"])
def api_done():
    tid = request.json["threadId"]
    modify_thread(tid, remove=["INBOX"])
    return jsonify({"ok": True})


@app.route("/api/undo_done", methods=["POST"])
def api_undo_done():
    tid = request.json["threadId"]
    modify_thread(tid, add=["INBOX"])
    return jsonify({"ok": True})


def _bulk_modify(ids, add=None, remove=None):
    """Apply the same label change to many threads concurrently (one HTTP round trip
    from the client, parallel Gmail calls server-side). Used by category sweep."""
    def _one(tid):
        try:
            modify_thread(tid, add=add, remove=remove)
            return True
        except Exception:
            log.exception("bulk modify failed for %s", tid)
            return False
    if not ids:
        return 0, 0
    with ThreadPoolExecutor(max_workers=8) as ex:
        results = list(ex.map(_one, ids))
    return sum(results), results.count(False)


@app.route("/api/bulk_done", methods=["POST"])
def api_bulk_done():
    ids = (request.json or {}).get("threadIds") or []
    done, failed = _bulk_modify(ids, remove=["INBOX"])
    return jsonify({"ok": True, "done": done, "failed": failed})


@app.route("/api/bulk_undo_done", methods=["POST"])
def api_bulk_undo_done():
    ids = (request.json or {}).get("threadIds") or []
    _bulk_modify(ids, add=["INBOX"])
    return jsonify({"ok": True})


@app.route("/api/pin", methods=["POST"])
def api_pin():
    tid = request.json["threadId"]
    if request.json.get("pinned"):
        modify_thread(tid, add=["STARRED"])
    else:
        modify_thread(tid, remove=["STARRED"])
    return jsonify({"ok": True})


@app.route("/api/snooze", methods=["POST"])
def api_snooze():
    tid = request.json["threadId"]
    preset = request.json.get("preset", "later_today")
    wake = request.json.get("epoch") or resolve_snooze(preset)
    snooze_thread(tid, wake)
    return jsonify({"ok": True, "wake": wake})


@app.route("/api/unsnooze", methods=["POST"])
def api_unsnooze():
    tid = request.json["threadId"]
    _dae_cancel_kind_for_thread("snooze_wake", tid)
    sid = ensure_label("Snoozed")
    modify_thread(tid, add=["INBOX"], remove=[sid])
    return jsonify({"ok": True})


@app.route("/api/relabel", methods=["POST"])
def api_relabel():
    d = request.json or {}
    tid = d.get("threadId")
    bundle = d.get("bundle")
    sender = (d.get("sender") or "").strip()
    apply_future = bool(d.get("applyFuture"))
    if not tid or bundle not in VALID_BUNDLES:
        return jsonify({"error": "bad request"}), 400
    try:
        target_id = ensure_bundle_label(bundle)
        # move: add the target Bundle/* label, strip any other Bundle/* labels
        remove = [lid for lid in _bundle_label_by_id if lid != target_id]
        modify_thread(tid, add=[target_id], remove=remove or None)
    except Exception as e:
        return _error_response(e)
    # The thread is moved at this point. A filter that fails must not report the
    # move as failed, and the page must say that future mail is not covered.
    out = {"ok": True, "bundle": bundle, "filtered": False, "future": False}
    if apply_future and sender:
        try:
            out["filtered"] = ensure_filter(sender, target_id)
            out["future"] = True
        except Exception as e:
            log.warning("relabel: filter for future mail failed: %s", e)
            out["filterError"] = str(e)[:200]
    return jsonify(out)


def _addy_encode_to(addr_str, alias):
    """Rewrite a comma-separated recipient list into addy's send-from-alias form so
    the outbound mail goes through addy and the contact only ever sees the alias:
    `aliasLocal+contactLocal=contactDomain@aliasDomain`. The message is still sent
    from the verified Gmail recipient, which is what addy requires."""
    if not addr_str or not alias or "@" not in alias:
        return addr_str
    a_local, a_domain = alias.rsplit("@", 1)
    out = []
    for part in addr_str.split(","):
        _, email_addr = _parse_addr(part.strip())
        if not email_addr or "@" not in email_addr:
            continue
        r_local, r_domain = email_addr.rsplit("@", 1)
        out.append("%s+%s=%s@%s" % (a_local, r_local, r_domain, a_domain))
    return ", ".join(out)


@app.route("/api/send", methods=["POST"])
def api_send():
    ctype = request.content_type or ""
    if ctype.startswith("multipart/form-data"):
        f = request.form
        to, subject = f.get("to", ""), f.get("subject", "")
        cc, bcc = f.get("cc") or None, f.get("bcc") or None
        body_text, body_html = f.get("text", ""), (f.get("html") or None)
        thread_id, in_reply_to = f.get("threadId") or None, f.get("inReplyTo") or None
        references = f.get("references") or None
        draft_id = f.get("draftId") or None
        send_at = f.get("sendAt") or None
        via_alias = f.get("viaAlias") or None
        quote_id = f.get("quoteMessageId") or None
        attachments = [(fl.filename, fl.mimetype, fl.read()) for fl in request.files.getlist("attachments")]
    else:
        d = request.json or {}
        to, subject = d.get("to", ""), d.get("subject", "")
        cc, bcc = d.get("cc"), d.get("bcc")
        body_text, body_html = d.get("body", ""), d.get("html")
        thread_id, in_reply_to = d.get("threadId"), d.get("inReplyTo")
        references = d.get("references")
        draft_id, attachments = d.get("draftId"), []
        send_at = d.get("sendAt")
        via_alias = d.get("viaAlias")
        quote_id = d.get("quoteMessageId")
    # Send through an alias: encode every recipient so addy relays it as the alias
    # and the contact never sees the real Gmail address.
    if via_alias:
        to = _addy_encode_to(to, via_alias)
        if cc:
            cc = _addy_encode_to(cc, via_alias)
        if bcc:
            bcc = _addy_encode_to(bcc, via_alias)
    try:
        # A reply carries the message it answers below the new text, as Gmail does, so
        # a person added to the recipients can read what the reply is about.
        if quote_id:
            body_text, body_html = _add_reply_quote(quote_id, body_text, body_html)
        raw = _build_raw_message(to, subject, body_text, cc=cc, bcc=bcc,
                                 in_reply_to=in_reply_to, references=references,
                                 body_html=body_html, attachments=attachments)
        payload = {"raw_b64": raw, "to": to, "subject": subject}
        now = int(time.time())

        def _drop_draft():
            if draft_id:
                try:
                    gdelete(f"/drafts/{draft_id}")
                except Exception:
                    log.warning("could not delete draft %s", draft_id)

        # 1. Scheduled send (explicit future time)
        try:
            send_at = int(send_at) if send_at else 0
        except (TypeError, ValueError):
            send_at = 0
        if send_at and send_at > now + 5:
            aid = _dae_enqueue("send_scheduled", send_at, thread_id=thread_id, payload=payload)
            _drop_draft()
            return jsonify({"ok": True, "scheduled": True, "actionId": aid, "sendAt": send_at})

        # 2. Undo-send window (hold N seconds, then commit unless cancelled)
        undo_window = int(_get_setting("undo_send_window", 10) or 0)
        if undo_window > 0:
            aid = _dae_enqueue("undo_send_commit", now + undo_window,
                               thread_id=thread_id, payload=payload)
            _drop_draft()
            return jsonify({"ok": True, "actionId": aid, "undoWindow": undo_window})

        # 3. Immediate send
        _send_raw(raw, thread_id=thread_id)
        _drop_draft()
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("send failed")
        return _error_response(e)


@app.route("/api/cancel_send", methods=["POST"])
def api_cancel_send():
    action_id = (request.json or {}).get("actionId")
    if not action_id:
        return jsonify({"error": "missing actionId"}), 400
    cancelled = _dae_cancel(action_id)
    return jsonify({"ok": True, "cancelled": cancelled})


@app.route("/api/settings", methods=["GET"])
def api_settings_get():
    conn = db()
    rows = conn.execute("SELECT key, value FROM settings").fetchall()
    conn.close()
    out = dict(SETTINGS_DEFAULTS)
    for k, v in rows:
        try:
            out[k] = json.loads(v)
        except Exception:
            out[k] = v
    return jsonify(out)


@app.route("/api/settings", methods=["POST"])
def api_settings_post():
    for key, value in (request.json or {}).items():
        if key in SETTINGS_DEFAULTS:
            _set_setting(key, value)
    return jsonify({"ok": True})


# Contact autocomplete, mined from the To/Cc of sent mail (covered by gmail.modify; no
# extra scope).
#
# A keystroke must never wait on Gmail. The first version rebuilt the list inside the
# request, under a lock, from up to 200 message fetches (83 s in a cold-cache repro).
# Every keystroke that arrived during a rebuild waited on the lock, and each waiting request
# held one of the six connections WebKit opens to one host. The SSE stream holds one
# more, so five keystrokes used up the window's connections, and a thread open or a
# search queued in the browser until the rebuild ended. Now the list is in SQLite and
# in memory, a request only reads it, and a stale list refreshes in a background thread
# that fetches only the sent messages that no earlier refresh read.
CONTACTS_TTL = 900     # seconds a refresh stays fresh; a keystroke after that starts one
CONTACTS_SCAN = 200    # newest sent messages each refresh looks at
# Seconds between fetches. The old rebuild ran 8 at a time (about 58 calls/s), and
# Gmail refused about one call in six with 403 rateLimitExceeded. During that rebuild a
# thread fetch took 17 to 33 s instead of under 1 s, most likely in _request's backoff
# after the same refusals. One call at a time with this gap is at most 5 calls/s.
CONTACTS_PACE = 0.2
_contacts = {"list": None, "at": 0.0, "running": False}
_contacts_lock = threading.Lock()  # guards _contacts; never held across Gmail or disk I/O


def _load_contacts():
    """Every known contact, newest correspondent first."""
    conn = db()
    try:
        rows = conn.execute(
            "SELECT address, name FROM contacts ORDER BY last_sent DESC").fetchall()
    finally:
        conn.close()
    return [{"name": name, "email": address} for address, name in rows]


def _contact_addrs(msg):
    """(name, address) for each recipient in a sent message's To and Cc."""
    headers = msg.get("payload", {}).get("headers", [])
    return [(name.strip(), addr.strip())
            for name, addr in getaddresses([_header(headers, "To"), _header(headers, "Cc")])
            if "@" in addr]


@_background_work
def _refresh_contacts():
    """Fold the recipients of recent sent mail into the contacts table. A message that
    an earlier refresh read is skipped, so after the first run a refresh costs one list
    call plus one fetch per message sent since. Runs in a background thread only, one
    paced fetch at a time and with no retries: at the first sign of a rate limit it
    stops and keeps what it read, and a later refresh continues from there."""
    t0 = time.monotonic()
    ok = False
    try:
        ids = list_ids(label_ids=["SENT"], max_results=CONTACTS_SCAN)
        conn = db()
        try:
            read_before = {r[0] for r in conn.execute("SELECT message_id FROM contact_sources")}
        finally:
            conn.close()
        todo = [m for m in ids if m not in read_before]
        fetched, stopped = [], None
        next_at = time.monotonic()
        for mid in todo:
            time.sleep(max(0.0, next_at - time.monotonic()))
            next_at = time.monotonic() + CONTACTS_PACE
            try:
                fetched.append((mid, _request(
                    "GET", f"/messages/{mid}", tries=1,
                    params={"format": "metadata", "metadataHeaders": ["To", "Cc"],
                            "fields": "internalDate,payload/headers"}).json()))
            except GmailHTTPError as e:
                if e.status == 404:
                    continue  # deleted since the list call
                stopped = f"HTTP {e.status}"  # rate limit or Gmail trouble: yield to the app
                break
            except requests.RequestException as e:
                stopped = type(e).__name__
                break
        conn = db()
        try:
            with conn:
                for mid, msg in fetched:
                    sent = int(msg.get("internalDate") or 0) // 1000
                    for name, addr in _contact_addrs(msg):
                        # The newest message sets the spelling and the name (an empty
                        # name never replaces a known one); last_sent keeps the maximum.
                        conn.execute(
                            "INSERT INTO contacts (email, address, name, last_sent) "
                            "VALUES (?,?,?,?) ON CONFLICT(email) DO UPDATE SET "
                            "address = CASE WHEN excluded.last_sent >= last_sent "
                            "  THEN excluded.address ELSE address END, "
                            "name = CASE WHEN excluded.name != '' AND "
                            "  (excluded.last_sent >= last_sent OR name = '') "
                            "  THEN excluded.name ELSE name END, "
                            "last_sent = MAX(last_sent, excluded.last_sent)",
                            (addr.lower(), addr, name, sent))
                    conn.execute("INSERT OR IGNORE INTO contact_sources (message_id) VALUES (?)",
                                 (mid,))
                # Only the newest CONTACTS_SCAN ids are ever checked again, so older
                # source rows are dead weight.
                if ids:
                    ph = ",".join("?" * len(ids))
                    conn.execute(f"DELETE FROM contact_sources WHERE message_id NOT IN ({ph})",
                                 ids)
        finally:
            conn.close()
        contacts = _load_contacts()
        with _contacts_lock:
            _contacts["list"] = contacts
        ok = stopped is None
        log.info("contacts refreshed: read %d of %d new sent messages in %.1fs%s, %d contacts",
                 len(fetched), len(todo), time.monotonic() - t0,
                 f" (stopped early on {stopped}; resumes in a minute)" if stopped else "",
                 len(contacts))
    except Exception:
        log.exception("contact refresh failed")
    finally:
        with _contacts_lock:
            _contacts["running"] = False
            # After a failure, try again in a minute instead of after the full TTL.
            _contacts["at"] = time.time() - (0 if ok else CONTACTS_TTL - 60)


def _kick_contacts_refresh(force=False):
    """Start a background refresh when the list is stale and no refresh is running.
    Returns True when it started one."""
    with _contacts_lock:
        if _contacts["running"]:
            return False
        if not force and time.time() - _contacts["at"] < CONTACTS_TTL:
            return False
        _contacts["running"] = True
    threading.Thread(target=_refresh_contacts, name="contacts-refresh", daemon=True).start()
    return True


@app.route("/api/contacts")
def api_contacts():
    q = (request.args.get("q") or "").strip().lower()
    with _contacts_lock:
        contacts = _contacts["list"]
    if contacts is None:  # first request since start: one local read, no Gmail call
        contacts = _load_contacts()
        with _contacts_lock:
            if _contacts["list"] is None:
                _contacts["list"] = contacts
    _kick_contacts_refresh()
    if q:
        contacts = [c for c in contacts
                    if q in c["email"].lower() or q in (c["name"] or "").lower()]
    return jsonify({"contacts": contacts[:8]})


@app.route("/api/mute", methods=["POST"])
def api_mute():
    d = request.json or {}
    tid = d.get("threadId")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    try:
        muted_id = ensure_label("Muted")
        if d.get("muted", True):
            modify_thread(tid, add=[muted_id], remove=["INBOX"])
        else:
            modify_thread(tid, remove=[muted_id])
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("mute failed")
        return _error_response(e)


@app.route("/api/mark", methods=["POST"])
def api_mark():
    d = request.json or {}
    tid = d.get("threadId")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    try:
        if d.get("read", True):
            modify_thread(tid, remove=["UNREAD"])
        else:
            modify_thread(tid, add=["UNREAD"])
        return jsonify({"ok": True})
    except Exception as e:
        return _error_response(e)


@app.route("/api/spam", methods=["POST"])
def api_spam():
    """Report a thread as spam. Gmail's classifier learns from this, so it also teaches
    the filter. That's why this stays separate from blocking the sender outright."""
    d = request.json or {}
    tid = d.get("threadId")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    try:
        modify_thread(tid, add=["SPAM"], remove=["INBOX", "UNREAD"])
        return jsonify({"ok": True})
    except Exception as e:
        log.exception("mark spam failed")
        return _error_response(e)


@app.route("/api/not_spam", methods=["POST"])
def api_not_spam():
    d = request.json or {}
    tid = d.get("threadId")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    try:
        modify_thread(tid, add=["INBOX"], remove=["SPAM"])
        return jsonify({"ok": True})
    except Exception as e:
        return _error_response(e)


@app.route("/api/bulk_spam", methods=["POST"])
def api_bulk_spam():
    ids = (request.json or {}).get("threadIds") or []
    done, failed = _bulk_modify(ids, add=["SPAM"], remove=["INBOX", "UNREAD"])
    return jsonify({"ok": True, "done": done, "failed": failed})


@app.route("/api/bulk_not_spam", methods=["POST"])
def api_bulk_not_spam():
    ids = (request.json or {}).get("threadIds") or []
    _bulk_modify(ids, add=["INBOX"], remove=["SPAM"])
    return jsonify({"ok": True})


@app.route("/api/blocked")
def api_blocked():
    try:
        return jsonify({"blocked": list_blocked_senders()})
    except Exception as e:
        return _error_response(e)


@app.route("/api/block", methods=["POST"])
def api_block():
    """Block a sender: everything they send from now on lands in Trash, unread and unseen.

    Gmail filters only run on mail that arrives after they exist, so the thread in hand
    gets trashed here too. Otherwise blocking someone leaves their message sitting in
    the inbox, which reads like the block failed."""
    d = request.json or {}
    email = _bare_addr(d.get("email"))
    tid = d.get("threadId")
    if not email or "@" not in email:
        return jsonify({"error": "no sender address"}), 400
    if email == (_user_email or "").lower():
        return jsonify({"error": "that's your own address"}), 400
    try:
        existing = find_block_filters(email)
        if existing:
            fid = existing[0]
        else:
            created = gpost("/settings/filters", json={
                "criteria": {"from": email},
                "action": {"addLabelIds": ["TRASH"], "removeLabelIds": ["INBOX"]},
            })
            fid = created.get("id")
        trashed = False
        if tid:
            modify_thread(tid, add=["TRASH"], remove=["INBOX", "UNREAD"])
            trashed = True
        return jsonify({"ok": True, "email": email, "filterId": fid,
                        "already": bool(existing), "trashed": trashed})
    except Exception as e:
        log.exception("block sender failed")
        return _error_response(e)


@app.route("/api/unblock", methods=["POST"])
def api_unblock():
    """Undo a block: drop the filter and (when undoing right after) un-trash the thread."""
    d = request.json or {}
    email = _bare_addr(d.get("email"))
    tid = d.get("threadId")
    if not email:
        return jsonify({"error": "no sender address"}), 400
    try:
        removed = 0
        for fid in find_block_filters(email):
            gdelete(f"/settings/filters/{fid}")
            removed += 1
        if tid:
            modify_thread(tid, add=["INBOX"], remove=["TRASH"])
        return jsonify({"ok": True, "removed": removed})
    except Exception as e:
        log.exception("unblock sender failed")
        return _error_response(e)


@app.route("/api/followup", methods=["POST"])
def api_followup():
    """Queue a 'remind me if no reply' nudge on a sent thread."""
    d = request.json or {}
    tid = d.get("threadId")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    days = int(d.get("days") or _get_setting("followup_default_days", 3))
    # Dedup: one pending nudge per thread
    conn = db()
    existing = conn.execute(
        "SELECT id FROM deferred_actions WHERE kind='followup_nudge' "
        "AND thread_id=? AND status='pending'", (tid,)).fetchone()
    conn.close()
    if existing:
        return jsonify({"ok": True, "actionId": existing[0], "deduped": True})
    now = int(time.time())
    aid = _dae_enqueue("followup_nudge", now + days * 86400, thread_id=tid,
                       message_id=d.get("messageId"),
                       payload={"sent_at_epoch": now})
    return jsonify({"ok": True, "actionId": aid, "days": days})


@app.route("/api/unsubscribe", methods=["POST"])
def api_unsubscribe():
    """Re-read the message's headers server-side and walk the whole opt-out ladder here,
    so the sender's confirmation page never becomes a browser tab:

      1. RFC 8058 one-click POST, when the sender advertises it
      2. the sender's unsubscribe page, driven to completion by resolve_unsubscribe_link
      3. a one-click POST the sender never advertised (plenty of ESPs honor it anyway)
      4. the page again in a real WebKit engine, for opt-outs that only exist in JS
      5. the List-Unsubscribe mailto
      6. the browser, and only once every one of those has failed

    Reports which rung won in `steps`, and `confirmed` when the sender said in words
    that the address is off the list."""
    mid = (request.json or {}).get("messageId")
    tid = (request.json or {}).get("threadId")
    try:
        if not mid and tid:
            th = gget(f"/threads/{tid}", format="metadata",
                      metadataHeaders=["List-Unsubscribe", "List-Unsubscribe-Post"])
            msgs = th.get("messages", [])
            mid = msgs[-1]["id"] if msgs else None
        if not mid:
            return jsonify({"error": "no message id"}), 400
        msg = gget(f"/messages/{mid}", format="metadata",
                   metadataHeaders=["List-Unsubscribe", "List-Unsubscribe-Post", "From", "Subject"])
        info = parse_unsubscribe(msg.get("payload", {}).get("headers", []))
        if not info:
            # No List-Unsubscribe header — fall back to an opt-out link buried in the body.
            full = gget(f"/messages/{mid}", format="full")
            _t, _h = _decode_body(full.get("payload", {}))
            info = find_body_unsubscribe(_h)
            if not info:
                return jsonify({"error": "no unsubscribe link found"}), 400

        url, mailto = info.get("httpsUrl"), info.get("mailto")
        steps = []

        # 1. The sender opted into RFC 8058: a 2xx here is the spec's own success signal.
        if info["method"] == "one-click" and url:
            ok, detail, _body = _one_click_post(url)
            steps.append("one-click:ok" if ok else f"one-click:{detail}")
            if ok:
                log.info("unsubscribe %s via %s", mid, steps)
                return jsonify({"ok": True, "method": "one-click", "confirmed": True, "steps": steps})
            # 1b. The advertised endpoint is dead (Shop). The body link's redirects
            #     show the live one; the sender still promised RFC 8058, so a 2xx there
            #     is the same success signal.
            if info.get("source") != "body":
                full = gget(f"/messages/{mid}", format="full")
                body = find_body_unsubscribe(_decode_body(full.get("payload", {}))[1])
                live = _live_one_click_target(url, body and body.get("httpsUrl"))
                if live:
                    ok, detail, _body = _one_click_post(live)
                    steps.append("live-one-click:ok" if ok else f"live-one-click:{detail}")
                    if ok:
                        log.info("unsubscribe %s via %s", mid, steps)
                        return jsonify({"ok": True, "method": "one-click", "confirmed": True,
                                        "steps": steps})

        # 2. Drive the confirmation page ourselves: redirects, the confirm form, the
        #    "which address?" box, the reason dropdown, the second confirm screen.
        if url:
            get_session()  # populates _user_email for pages that ask you to retype it
            res = resolve_unsubscribe_link(url, email=_user_email)
            steps += res["steps"] or ["page:nothing-to-submit"]
            if res["error"]:
                steps.append(f"page:{res['error']}")
            if res["ok"]:
                log.info("unsubscribe %s via %s", mid, steps)
                return jsonify({"ok": True, "method": "auto", "confirmed": res["confirmed"],
                                "steps": steps, "finalUrl": res["finalUrl"]})

        # 3. Unadvertised one-click. A bare 2xx proves nothing here (the endpoint may have
        #    just re-served the confirm page), so only the sender's own wording counts.
        #    Skipped for body-scraped links: find_body_unsubscribe guesses at which link
        #    is the opt-out, and a guess does not earn a POST.
        if url and info["method"] != "one-click" and info.get("source") != "body":
            ok, detail, body = _one_click_post(url)
            done = ok and bool(_UNSUB_DONE_RE.search(_visible_text(body)))
            steps.append("blind-one-click:ok" if done else f"blind-one-click:{detail if not ok else 'unconfirmed'}")
            if done:
                log.info("unsubscribe %s via %s", mid, steps)
                return jsonify({"ok": True, "method": "one-click", "confirmed": True, "steps": steps})

        # 4. Nothing in the raw HTML, so the opt-out may only exist once the page's
        #    scripts have run. Drive a real WebKit engine at it: in-process when the
        #    desktop shell's AppKit loop is running, otherwise in a helper process
        #    that brings its own.
        if url and _is_safe_public_url(url, allow_http=True):
            try:
                import unsub_webdriver
                if unsub_webdriver.available():
                    res = unsub_webdriver.drive(url, email=_user_email)
                    steps += res["steps"] or ["js:nothing"]
                    if res["error"]:
                        steps.append(f"js:{res['error']}")
                    if res["ok"]:
                        log.info("unsubscribe %s via %s", mid, steps)
                        return jsonify({"ok": True, "method": "auto",
                                        "confirmed": res["confirmed"], "steps": steps})
            except Exception as e:
                steps.append(f"js:{e}")

        # 5. Mail the list owner. Slower than the web route but it needs no browser either.
        if mailto:
            send_message(mailto, info.get("mailtoSubject") or "unsubscribe",
                         "Please unsubscribe this address from your mailing list.")
            steps.append("mailto")
            log.info("unsubscribe %s via %s", mid, steps)
            return jsonify({"ok": True, "method": "mailto", "to": mailto,
                            "confirmed": False, "steps": steps})

        # 6. Out of automatic options, so hand over the page.
        if url:
            log.info("unsubscribe %s fell through to the browser: %s", mid, steps)
            return jsonify({"ok": True, "method": "link", "url": url,
                            "confirmed": False, "steps": steps})
        return jsonify({"error": "no unsubscribe route worked", "steps": steps}), 400
    except Exception as e:
        return _error_response(e)


@app.route("/api/to_things", methods=["POST"])
def api_to_things():
    d = request.json
    tid = d["threadId"]
    title = d.get("title", "(email)")
    sender = d.get("sender", "")
    snippet = d.get("snippet", "")
    permalink = gmail_permalink(tid)
    backlink = f"inboxclone://thread/{tid}?gmail={quote(permalink, safe='')}"
    notes = f"{backlink}\n\nGmail (fallback): {permalink}\n\nFrom: {sender}\n{snippet}"
    things = f"things:///add?title={quote(title)}&notes={quote(notes)}"
    try:
        subprocess.run(["open", things], check=True)
        return jsonify({"ok": True})
    except Exception as e:
        return jsonify({"error": str(e), "url": things}), 500


MIST_CONSOLE = f"http://127.0.0.1:{os.environ.get('MIST_CONSOLE_PORT', '5014')}"
MIST_CONSOLE_BUNDLE = "com.exobrain.mist-console"


@app.route("/api/to_mist", methods=["POST"])
def api_to_mist():
    """Send to MIST: open a new chat in the MIST Console about this thread.
    The Console writes the first message (its POST /mail/chat): the thread id,
    what the list showed, and an instruction to read the whole thread. Then
    the Console comes to the front on that chat."""
    d = request.get_json(silent=True) or {}
    body = {"threadId": str(d.get("threadId") or ""), "focus": True}
    for key in ("subject", "sender", "snippet"):
        if isinstance(d.get(key), str):
            body[key] = d[key]
    try:
        r = requests.post(f"{MIST_CONSOLE}/mail/chat", json=body, timeout=5)
        out = r.json()
    except (requests.RequestException, ValueError):
        return jsonify({"error": "MIST Console not reachable"}), 502
    if not out.get("ok"):
        return jsonify({"error": out.get("error") or "MIST Console refused the thread"}), 502
    subprocess.run(["open", "-b", MIST_CONSOLE_BUNDLE], check=False)
    return jsonify({"ok": True, "sid": out.get("sid")})


@app.route("/api/doc_links", methods=["POST"])
def api_doc_links():
    """Extract shared Google Docs/Drive links for a batch of messages so the inbox can
    show them as preview chips on the card. Called lazily after the list renders (the
    list fetch skips bodies for speed). fields=payload pulls the body tree only — no
    attachment bytes, no headers."""
    mids = (request.json or {}).get("messageIds") or []
    mids = [m for m in mids if m][:80]
    if not mids:
        return jsonify({})
    # A body never changes after delivery, so the extraction is a permanent answer.
    # Serve it from SQLite and only pay Gmail for ids we have never scanned; the list
    # re-asks for every visible row on every repaint, and paying for that each time was
    # the app's largest single quota cost.
    out = doc_links_cache_get(mids)
    todo = [m for m in mids if m not in out]

    def one(mid):
        try:
            msg = gget(f"/messages/{mid}", format="full", fields="payload")
            _, html = _decode_body(msg.get("payload", {}))
            return mid, extract_doc_links(html)
        except Exception:
            return mid, None  # transient failure — leave it uncached so we retry later

    if todo:
        with ThreadPoolExecutor(max_workers=4) as ex:
            for mid, links in ex.map(one, todo):
                if links is None:
                    out[mid] = []
                    continue
                out[mid] = links
                doc_links_cache_put(mid, links)
    return jsonify(out)


@app.route("/api/drive_link")
def api_drive_link():
    """Resolve a Drive/Docs attachment chip to its real document URL on demand.

    The attachment metadata has no URL, so we fetch the message body and pull the
    chip's link from it. Falls back to opening the Gmail message (so the user still
    reaches the working chip) when no link can be found."""
    mid = request.args.get("messageId")
    if not mid:
        return jsonify({"error": "missing messageId"}), 400
    filename = request.args.get("filename")
    tid = request.args.get("threadId")
    url = None
    try:
        msg = gget(f"/messages/{mid}", format="full")
        _, html_body = _decode_body(msg.get("payload", {}))
        url = drive_link_from_html(html_body, filename)
    except Exception as e:
        logging.warning("drive_link resolve failed for %s: %s", mid, e)
    if not url:
        url = gmail_permalink(tid) if tid else "https://drive.google.com/"
    return jsonify({"url": url})


@app.route("/api/undo_things", methods=["POST"])
def api_undo_things():
    """Undo a 'Send to Things 3': trash the to-do(s) carrying this thread's backlink.

    The created task's notes always contain the unique inboxclone://thread/<id>
    backlink, so we match on that and delete via Things' AppleScript dictionary
    (delete moves the item to Things' Trash, a clean undo)."""
    tid = (request.json or {}).get("threadId", "")
    if not tid:
        return jsonify({"error": "missing threadId"}), 400
    token = f"inboxclone://thread/{tid}"
    script = (
        'tell application "Things3"\n'
        f'  set matches to to dos whose notes contains "{token}"\n'
        '  set n to count of matches\n'
        '  repeat with t in matches\n'
        '    delete t\n'
        '  end repeat\n'
        '  return n\n'
        'end tell'
    )
    try:
        out = subprocess.run(["osascript", "-e", script], capture_output=True, text=True, timeout=15)
        if out.returncode != 0:
            return jsonify({"error": (out.stderr or "osascript failed").strip()}), 500
        return jsonify({"ok": True, "removed": (out.stdout or "").strip()})
    except Exception as e:
        return _error_response(e)


# ---------- addy.io aliases (disposable email) ----------
# Key lives in the harness disposable-email/secrets.json (canonical home, gitignored)
# so the alias.py CLI and this app share one credential. Falls back to a local
# credentials/addy.json if the harness path isn't present.
ADDY_BASE = "https://app.addy.io/api/v1"
_ADDY_SECRET_PATHS = [
    os.path.expanduser("~/Documents/Exobrain harness/disposable-email/secrets.json"),
    os.path.join(CRED_DIR, "addy.json"),
]


def _addy_cfg():
    for p in _ADDY_SECRET_PATHS:
        if os.path.exists(p):
            try:
                c = json.load(open(p))
                if c.get("addy_api_key"):
                    return c
            except Exception:
                pass
    return None


def _addy_req(method, path, body=None):
    """Call the addy.io API. Returns (status_code, parsed_json_or_None)."""
    cfg = _addy_cfg()
    if not cfg:
        return 0, {"error": "addy not configured"}
    headers = {
        "Authorization": "Bearer " + cfg["addy_api_key"],
        "Accept": "application/json",
        "Content-Type": "application/json",
    }
    r = requests.request(method, ADDY_BASE + path, headers=headers,
                         json=body, timeout=20)
    data = None
    if r.text:
        try:
            data = r.json()
        except Exception:
            data = None
    return r.status_code, data


def _addy_alias_row(a):
    """Trim addy's verbose alias object to what the UI needs."""
    return {
        "id": a.get("id"),
        "email": a.get("email"),
        "active": a.get("active"),
        "description": a.get("description") or "",
        "forwarded": a.get("emails_forwarded", 0),
        "blocked": a.get("emails_blocked", 0),
        "replied": a.get("emails_replied", 0),
        "sent": a.get("emails_sent", 0),
        "created": (a.get("created_at") or "")[:10],
        "last_forwarded": a.get("last_forwarded"),
    }


# --- Tier 2: tag inbound mail with which alias it arrived to ---
_ADDY_ALIAS_CACHE = {"ts": 0.0, "map": {}}
_ADDY_CACHE_LOCK = threading.Lock()
_ADDY_CACHE_TTL = 60  # seconds; alias set changes rarely, refetch is cheap
_ADDR_RE = re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}")
# Headers addy/Gmail may carry the original alias recipient in, most specific first.
_ALIAS_HEADERS = ("X-AnonAddy-Original-Recipient", "X-Original-To", "Delivered-To",
                  "X-Forwarded-To", "To", "Cc")


def _alias_map():
    """email_lower -> {id, active, description}, cached briefly. Empty if addy off."""
    if not _addy_cfg():
        return {}
    now = time.time()
    with _ADDY_CACHE_LOCK:
        if now - _ADDY_ALIAS_CACHE["ts"] < _ADDY_CACHE_TTL and _ADDY_ALIAS_CACHE["map"]:
            return _ADDY_ALIAS_CACHE["map"]
    sc, data = _addy_req("GET", "/aliases")
    if sc != 200 or not data:
        return _ADDY_ALIAS_CACHE["map"]  # serve stale on transient error
    m = {}
    for a in data.get("data", []):
        if a.get("email"):
            m[a["email"].lower()] = {"id": a.get("id"), "active": a.get("active"),
                                     "description": a.get("description") or ""}
    with _ADDY_CACHE_LOCK:
        _ADDY_ALIAS_CACHE["ts"] = now
        _ADDY_ALIAS_CACHE["map"] = m
    return m


def _addy_cache_bust():
    with _ADDY_CACHE_LOCK:
        _ADDY_ALIAS_CACHE["ts"] = 0.0


def _detect_alias(headers):
    """If an inbound message arrived to one of the user's addy aliases, return
    {alias, id, active, description}; else None. Matches recipient headers against
    the known alias set, so it's domain-agnostic (custom shared domains work too)."""
    m = _alias_map()
    if not m:
        return None
    for hname in _ALIAS_HEADERS:
        val = _header(headers, hname)
        if not val:
            continue
        for addr in _ADDR_RE.findall(val):
            hit = m.get(addr.lower())
            if hit:
                return {"alias": addr.lower(), "id": hit["id"],
                        "active": hit["active"], "description": hit["description"]}
    return None


@app.route("/api/aliases")
def api_aliases():
    """List addy.io aliases + account quota (free plan caps active shared aliases)."""
    if not _addy_cfg():
        return jsonify({"configured": False})
    sc, data = _addy_req("GET", "/aliases")
    if sc != 200 or not data:
        return jsonify({"configured": True, "error": "list failed (%s)" % sc,
                        "aliases": []}), 200
    rows = [_addy_alias_row(a) for a in data.get("data", [])]
    rows.sort(key=lambda r: r["created"], reverse=True)
    acc_sc, acc = _addy_req("GET", "/account-details")
    quota = {}
    if acc_sc == 200 and acc:
        d = acc["data"]
        quota = {
            "active": d.get("active_shared_domain_alias_count", 0),
            "limit": d.get("active_shared_domain_alias_limit", 0),
            "domain": d.get("default_alias_domain", "anonaddy.me"),
            "recipient_count": d.get("recipient_count", 0),
            "bandwidth": d.get("bandwidth", 0),
            "bandwidth_limit": d.get("bandwidth_limit", 0),
            "plan": d.get("subscription", ""),
        }
    return jsonify({"configured": True, "aliases": rows, "quota": quota})


@app.route("/api/aliases", methods=["POST"])
def api_alias_create():
    """Mint a new alias. Body: {description}. Forwards to the addy default recipient."""
    cfg = _addy_cfg()
    if not cfg:
        return jsonify({"error": "addy not configured"}), 400
    desc = (request.json or {}).get("description", "").strip()
    body = {"domain": cfg.get("addy_domain", "anonaddy.me"), "description": desc}
    sc, data = _addy_req("POST", "/aliases", body)
    if sc not in (200, 201) or not data:
        msg = (data or {}).get("message") or "create failed (%s)" % sc
        return jsonify({"error": msg}), 400
    _addy_cache_bust()
    return jsonify({"ok": True, "alias": _addy_alias_row(data["data"])})


@app.route("/api/alias_toggle", methods=["POST"])
def api_alias_toggle():
    """Activate/deactivate an alias. Body: {id, active}. Deactivated aliases bounce mail
    and free a slot against the free-plan active cap."""
    b = request.json or {}
    aid, active = b.get("id"), b.get("active")
    if not aid:
        return jsonify({"error": "missing id"}), 400
    if active:
        sc, _ = _addy_req("POST", "/active-aliases", {"id": aid})
        ok = sc in (200, 201)
    else:
        sc, _ = _addy_req("DELETE", "/active-aliases/" + aid)
        ok = sc in (200, 204)
    if ok:
        _addy_cache_bust()
    return (jsonify({"ok": True}) if ok
            else (jsonify({"error": "toggle failed (%s)" % sc}), 400))


@app.route("/api/alias_delete", methods=["POST"])
def api_alias_delete():
    """Delete an alias. Body: {id, forget}. forget=true permanently removes it
    (frees the slot AND lets the local part be reused); otherwise a soft delete
    that bounces future mail but keeps stats."""
    b = request.json or {}
    aid = b.get("id")
    if not aid:
        return jsonify({"error": "missing id"}), 400
    if b.get("forget"):
        sc, _ = _addy_req("DELETE", "/aliases/" + aid + "/forget")
    else:
        sc, _ = _addy_req("DELETE", "/aliases/" + aid)
    if sc in (200, 204):
        _addy_cache_bust()
    return (jsonify({"ok": True}) if sc in (200, 204)
            else (jsonify({"error": "delete failed (%s)" % sc}), 400))


@_background_work
def _warm_lists():
    """Fill the metadata cache for the first page of Snoozed, Done, Sent and Drafts in
    the background, inside the background budget, so opening them is a cache read."""
    queries = [{"label_ids": None, "snoozed": True},
               {"q": "-in:inbox -in:sent -in:draft -in:trash -in:spam -in:chats"},
               {"label_ids": ["SENT"]}]
    for qd in queries:
        try:
            if qd.pop("snoozed", False):
                qd["label_ids"] = [ensure_label("Snoozed")]
            for mid in list_ids(max_results=50, **qd):
                _get_meta(mid)
        except Exception:
            log.exception("list warm-up failed")
    try:
        for dr in gget("/drafts", maxResults=50).get("drafts", []):
            mid = (dr.get("message") or {}).get("id")
            if mid:
                _get_meta(mid)
    except Exception:
        log.exception("drafts warm-up failed")


def _start_sync():
    try:
        SYNC["history_id"] = _meta_restore()
    except Exception:
        log.exception("meta cache restore failed; starting cold")
        _meta_clear()
    threading.Thread(target=_history_loop, daemon=True).start()
    threading.Thread(target=_warm_lists, name="warm-lists", daemon=True).start()


def start_background():
    """Migrate the DB, start the Deferred Action Engine, trigger auth, poll history."""
    migrate_db()
    threading.Thread(target=_scheduler_loop, daemon=True).start()
    # Trigger auth before serving so the consent flow opens cleanly on first run
    try:
        get_service()
    except Exception as e:
        print(f"[auth] deferred: {e}")
    threading.Thread(target=_start_sync, name="sync-start", daemon=True).start()
    threading.Thread(target=_unsub_scan_loop, daemon=True).start()
    _kick_contacts_refresh(force=True)  # fresh suggestions before the first keystroke


def run_server():
    start_background()
    # threaded=True is required: SSE connections are long-lived and must not block other requests
    app.run(host="127.0.0.1", port=PORT, debug=False, threaded=True, use_reloader=False)


if __name__ == "__main__":
    run_server()
