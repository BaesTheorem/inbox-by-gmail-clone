# Inbox: a Google Inbox clone over the Gmail API

A local, single-user email client that recreates the look and triage model of the
deprecated **Inbox by Gmail**, with one-tap **Send to Things 3** that backlinks
straight to the email.

![Inbox clone screenshot](docs/screenshot.png)

> *Screenshot uses mock data; the app runs against your own Gmail.*

Reverse-engineered from a detailed UX spec of the original product; see
**[docs/DESIGN.md](docs/DESIGN.md)** for the full design document (colors, typography,
components, interactions, and history).

> 🤖 **Android:** a native Kotlin/Compose app lives in [`android/`](android/README.md), with a setup wizard that connects a fresh Gmail account without a terminal. `./android/scripts/build-apk.sh` produces one signed 2.4 MB APK you can hand to someone.

> 📱 **iPhone:** a native SwiftUI app exists in a separate private repo (checked out at `ios/` next to this code, which the gitignore skips). Mac-independent (talks to Gmail directly), same triage model, same Send to Things backlinks. It replaced the PWA plan in [docs/ROADMAP.md](docs/ROADMAP.md).

## Architecture
- **Backend:** `app.py`: Flask + Gmail API (`uv run --script`, deps inline via PEP 723).
- **Frontend:** `templates/index.html` + `static/{style.css,app.js}`: vanilla SPA styled to the Inbox spec.
- **Shared reader script:** `shared/linkify.js` makes bare URLs and email addresses in a message body into links, as Gmail does. The Mac reader loads it from `/shared/linkify.js`, iOS bundles it as a resource, and Android merges it as an asset. Edit only this copy. `tests/test_linkify.py` runs it in headless Chromium (`LINKIFY_ENGINE=webkit` for WebKit).
- **Launcher:** `/Applications/Inbox.app`: starts the server, opens the browser, and handles `inboxclone://` deep links.
- **Port:** `http://127.0.0.1:5008`

## Triage model (maps Inbox semantics onto native Gmail labels)
| Inbox action | Gmail mechanism |
|---|---|
| Done | remove `INBOX` label (archive) |
| Pin | `STARRED` label |
| Snooze | remove `INBOX` + add `Snoozed`; background scheduler re-adds `INBOX` at wake time (state in `snooze.db`) |
| Bundles | native categories (Promos/Social/Updates/Forums) + keyword classifier for Travel/Purchases/Finance |
| Report spam | add `SPAM` + remove `INBOX`/`UNREAD` (undo re-adds `INBOX`, drops `SPAM`) |
| Block sender | Gmail filter on `from:` whose action is `TRASH`, plus trashing the thread in hand |

## Send to Things 3
Each thread/card has a **Send to Things** action. It fires:
```
things:///add?title=<subject>&notes=<backlink + gmail fallback + sender/snippet>
```
The note's backlink is `inboxclone://thread/<threadId>?gmail=<gmail permalink>`.
Tapping it in Things launches **Inbox.app** (starting the server if needed) and reopens
the exact thread; if the clone can't serve it, it falls back to the Gmail web permalink.

## Send to MIST
Next to Send to Things, each card and the reader toolbar have a **Send to MIST** button.
It needs the [MIST Console](https://github.com/BaesTheorem/mist-console) on the same Mac.
`POST /api/to_mist` passes the thread id, subject, sender and snippet to the Console's
`POST /mail/chat` (port 5014, or `MIST_CONSOLE_PORT`). The Console opens a new chat that
tells MIST to read the thread, then comes to the front. No mail body leaves the app: MIST
reads the thread through her own Gmail access. If the Console is not running, the button
shows "MIST Console not reachable".

## Credentials (GITIGNORED, must be rebuilt on a fresh clone)
This repo intentionally ships **no credentials**. To run:
1. Google Cloud Console → create a project → enable the **Gmail API**.
2. OAuth consent screen → **External**, add yourself as the user; set publishing status
   to **In production** (avoids the 7-day refresh-token expiry that "Testing" imposes).
3. Create an **OAuth client ID → Desktop app**; download the JSON.
4. Save it as `credentials/client_secret.json`.
5. First launch opens a Google consent page; approve (click *Advanced → Go to app* past
   the unverified-app warning). A `credentials/token.json` is written (chmod 600) and reused.

Scopes used: `gmail.modify` (read/label/archive) + `gmail.send` (compose/reply). No delete scope.

## Setup (one-time): the lean venv the launcher uses
```
cd ~/Documents/inbox-clone
uv venv .venv
uv pip install --python .venv/bin/python flask google-auth google-auth-oauthlib \
  requests pywebview pyobjc-framework-Cocoa pyobjc-framework-WebKit
```
`Inbox.app` runs `./.venv/bin/python desktop.py` directly (no `uv` at runtime, which saves
~40MB of wrapper process). The Gmail layer uses raw HTTPS via google-auth's
`AuthorizedSession` (no google-api-python-client/httplib2, which keeps RAM ~276MB total,
~2.3x lighter than Chrome).

The launchd job `com.exobrain.inbox-server` runs from its own `.venv-server`, built from the
`# /// script` block in `app.py` by the harness wrapper `run-script-venv`. A `uv run --script`
daemon holds a lock on `~/.cache/uv` for its whole life, which blocked the weekly cache prune.
`uv run --script app.py` still works for a hand start.

## Run
- **Native desktop app (default):** double-click `/Applications/Inbox.app` → native macOS
  **WKWebView** window (system WebKit, no Chromium). Starts the server in-process; quitting
  the window stops everything. Singleton: a second launch no-ops if one is running.
- **Browser:** `cd ~/Documents/inbox-by-gmail-clone && uv run --script app.py`, then open
  `http://127.0.0.1:5008` in any browser. To keep that URL live as a bookmark, run the same
  command from a launchd agent with `KeepAlive`. Inbox.app then attaches its window to that
  server and does not start a second one.

## Deep links with the native window
`inboxclone://` is owned by a hidden helper, **`~/Library/Application Support/Inbox/Inbox
Link Handler.app`** (`link_handler.applescript`, `LSUIElement`). On a Things backlink it
ensures Inbox.app is running, then `POST /api/open_thread`; the SPA receives a `focus`
event over SSE and opens that thread (falls back to the Gmail web permalink if the app
can't start). A bare `inboxclone://` just opens/raises the app (used by summary
notifications).
## Default email app
`./setup_link_handler.sh --default` builds the link handler, registers it for
`mailto:` as well as `inboxclone://`, and makes it the default email app (macOS can ask
you to confirm). A `mailto:` link anywhere (a browser, a PDF, Contacts) then opens
Inbox with a prefilled compose: to, cc, bcc, subject and body per RFC 6068
(`parse_mailto` in `app.py`, `tests/test_mailto.py`). If the server cannot start, the
link goes to Gmail's web compose. To undo, pick another app in Mail → Settings →
General → Default email reader.

External links *inside emails* are routed to the default browser via pywebview's
`js_api.open_external` (WKWebView can't open new tabs itself).

## Gmail quota
Gmail charges about 50 units for each message or draft get (measured in Cloud
Monitoring, 2026-11). The published table says 5. The limit is 6,000 units per
minute per user. The Mac app, the iPhone app and the Android app spend from the
same 6,000. Thus one minute holds approximately 120 message gets.

- `_request` keeps a rolling-minute budget (`QUOTA_FG_BUDGET`). Background
  scans stop at `QUOTA_BG_BUDGET`, so a click always has room.
- After a quota 403, all threads wait 15 seconds. They do not back off one at a
  time.
- List-row metadata is in `snooze.db` (`meta_cache`). A restart does not refetch
  the lists. On start, the history since the stored id removes the rows that
  changed.
- A background warm-up fills Snoozed, Done, Sent and Drafts after each start.

## Implemented
- Inbox list with Bundles, Pin (★), Done (archive), Snooze (real, scheduler-backed)
- **Snoozed** view (with wake-time labels) and **Done** view (recently archived)
- **Search**: Gmail query syntax via the top search bar (Enter to run)
- **Highlights chips** on cards: Travel/shipping/order/price, heuristic from subject+snippet
- **Snooze presets**: Later today / Tomorrow / This weekend / Next week / Someday / **Pick date & time**
- Nav **bundle filters** (click a bundle in the drawer to see just its mail)
- Pagination: loads 100 messages/page with a **Load more** button (raises the limit by
  100, capped at 500/page). Metadata fetched in chunked batches of 50 (Gmail's batch cap).
  Applies to inbox, snoozed, done, and search; live-sync refresh keeps the loaded depth.
- Compose + inline reply (Gmail API send, threaded)
- Tables in compose and reply (`static/tables.js`): a grid button in the toolbar inserts one, Tab moves from cell to cell and adds a row after the last cell, and a small bar over the table adds or deletes rows and columns and sets the heading row. Each table carries the legacy attributes (`border`, `cellpadding`, `bgcolor`) that Outlook's Word renderer reads, plus inline styles on every cell for readers that drop `<style>` blocks, so it needs no stylesheet. A pasted table with no border of its own gets the same look, and a Markdown pipe table pasted as plain text becomes a real table. The plain text part of the message holds the cells with tabs between them. Tests: `tests/test_tables.py` (Playwright; `TABLES_ENGINE=webkit` for the Mac window's engine) and `tests/test_table_mime.py`. The iPhone and Android compose screens are plain text and have no tables.
- A reply carries the message it answers below your text as Gmail's quoted block, so a
  person you add to the recipients can read what the reply is about
- Reply recipients as To / Cc / Bcc chips: the Reply and Reply-all buttons load a preset
  (Reply-To wins over From), then you can remove any person, add one with contact suggestions, or drag a chip to a different field
- Send-to-Things with `inboxclone://` backlink + Gmail fallback (right-most action everywhere)
- **Multi-select**: hover a card's avatar to reveal a checkbox; selecting shows a top
  bulk-action bar (Pin / Snooze / Done / Send to Things) acting on all selected at once.
- **Re-label / move to bundle**: card + reader "label" action moves an email to any bundle
  via a `Bundle/<name>` Gmail label that overrides the heuristic + native category. Checkbox
  **"Apply to future from [sender]"** creates a Gmail **filter** so future mail from that sender
  auto-lands there. Needs the `gmail.settings.basic` scope (one-time re-consent).
- **Unsubscribe without the click-through** (RFC 2369 / RFC 8058): inline link on inbox
  cards + a banner at the top of the email, shown when a `List-Unsubscribe` header exists
  or a body scan found an opt-out link. The server re-reads headers at action time and
  walks a ladder, stopping at the first rung that works: (1) `POST List-Unsubscribe=One-Click`
  to the https URI when the sender advertises RFC 8058; (2) **the sender's confirmation
  page, driven to completion server-side**: it follows redirects (including meta-refresh
  and `window.location`), fills the confirm form, keeps the hidden tokens, ticks the
  opt-out radio, types your address into the "which address?" box, answers the reason
  dropdown, presses the confirm button, and repeats for a second confirm screen, up to
  four rounds; (3) a one-click POST the sender never advertised, accepted only if the
  response says in words that you are off the list; (4) **the page again in a real
  WebKit engine**, offscreen, for opt-outs that only exist once the page's scripts have
  run: it ticks the opt-out control, types your address, presses the confirm button and
  reads the result. A control there can be a real button, a link, or a bare `div` or
  `span` that only a pointer cursor marks as a button (Alibaba's preference page is
  built that way). The driver skips greyed-out controls, remembers what it pressed so a
  page that wants several presses in a row (opt out, save, "are you sure?") moves
  forward, for up to six rounds, and catches a result message that shows for a moment
  and then goes away (in-process under the desktop shell's AppKit loop, otherwise in a
  helper process that starts its own, so the launchd server gets this rung too); (5) the
  `mailto:` route, sent from your account; (6) the browser, and only once all of that
  has failed. Every hop is SSRF-checked (publicly-resolving host; plain `http://` click
  trackers are followed on GET, POSTs stay https-only), login forms are never submitted,
  a page that says "we're sorry to see you go" above a confirm button is not mistaken
  for success, and a page whose "you are unsubscribed" wording is static while a script
  does the real opt-out (FullRail, used by HungerRush) is handed to the WebKit rung
  instead of being believed. Confirmation prompt guards accidental clicks.
- **Report spam**: card action, reader action, bulk-bar action, and Gmail's own `!` key.
  Undo ("not spam") is on the snackbar, and it both restores `INBOX` and clears `SPAM` so
  Gmail stops re-filing the thread.
- **Sender details**: the reader shows the sender's address next to the name. The caret on
  the recipients line opens Gmail's "show details" rows: from, reply-to, to, cc, bcc, date,
  subject, mailed-by (SPF envelope domain), signed-by (DKIM domain aligned with From) and
  security (TLS on Google's receiving hop). "Show original" opens the raw message from
  `/api/original/<id>`.
- **Block sender**: reader action (and a Settings field to block an address by hand). Creates
  the same object Gmail's own Block does, a `from:` filter whose action is Trash, so blocks
  made here show up in Gmail's Settings → Filters and unblocking in either place works.
  Filters only apply to mail that arrives after they exist, so the open thread is trashed
  too; undo deletes the filter and un-trashes it. Settings lists every blocked sender with
  an Unblock button, read live from the account.
- **Embedded images**: `<img src="cid:…">` parts are rewritten server-side to an
  `/api/inline/<msg>/<att>` proxy, so images attached to a message actually render instead
  of showing as broken. These bytes arrived with the mail, so they display even when remote
  images are blocked; the blocking CSP allows `data:` + same-origin only, which still cuts
  off remote tracking pixels. Remote images load by default (Settings → "Block remote
  images" turns tracker-blocking on).
- **Live sync**: a background thread polls Gmail's History API for deltas and pushes
  them to the browser over SSE (`/api/stream`); the UI auto-refreshes (preserving scroll +
  expanded bundles + selection). No manual Refresh needed. Requires `threaded=True` on the
  Flask server. (Chosen over Gmail Pub/Sub push, which needs a public HTTPS endpoint
  a 127.0.0.1 app can't provide without a tunnel.)
- **Desktop notifications**: when the live-sync poller sees new *unread* inbox mail it
  fires a full macOS banner attributed to **Inbox** (sender as title, subject as subtitle,
  body snippet as the message, real app icon, optional sound); clicking opens that exact
  thread via `inboxclone://`. Repeated mail on one thread replaces its stale banner, and
  a burst collapses into one summary banner whose click raises the app. Toggles in
  Settings → "Desktop notifications for new mail" / "Play sound with notifications".
  On macOS 26 only `UNUserNotificationCenter` banners run their click, so run
  `./setup_notifier.sh` once: it builds **`/Applications/Inbox Notifier.app`**, a
  rebranded copy of a UN notifier app (MIST Notifier from
  [exobrain-harness](https://github.com/BaesTheorem/exobrain-harness) `mist-notifier/`,
  or any app at `INBOX_UN_SOURCE` that takes the same JSON spec), and sends a test
  banner. Permission is stored per bundle id, so the bundle keeps the id
  `<launcher id>.notifier` and a rebuild keeps the grant. If the test banner says it
  was not delivered, turn on **Inbox** in System Settings → Notifications. Until then
  banners go through the unbranded UN notifier (`INBOX_UN_NOTIFIER`, with its name on
  them), and as a last resort through terminal-notifier
  (`brew install terminal-notifier`), whose banners show but cannot be clicked. A
  window that the click launches still opens the thread: the server replays a deep
  link for 30 seconds to a page that connects late.
- **Verification-code banners.** When a one-time code arrives by email (a login code,
  a sign-in verification, an activation code) the poller raises a banner that leads with
  the code: "Code 482913 from GitHub". Clicking it runs `otp-fill.sh`, which copies the
  code and types it into the field that has keyboard focus, the same move as the system's
  own SMS-code popup. The rules live in `otp.py` (pure functions, `tests/test_otp.py`):
  a message counts only when its subject or opening text announces a code, and the token
  must sit next to those words. Meeting passcodes, receipts, card last-fours, phone
  numbers, promo codes and FAQ mentions of "your verification code" are excluded by
  their surroundings. Toggle in Settings → "Banner for emailed verification codes".
  The click needs a notifier on `UNUserNotificationCenter`: on macOS 26 a click on a
  terminal-notifier banner never runs its `-execute` command. When
  `/Applications/MIST Notifier.app` (from
  [exobrain-harness](https://github.com/BaesTheorem/exobrain-harness), `mist-notifier/`)
  is installed, code banners go through it; set `INBOX_UN_NOTIFIER` to use another app
  with the same JSON-spec and `cmd:` click contract. Without one, the banner falls back
  to terminal-notifier and the click can do nothing. Typing needs the Accessibility
  grant for the notifier app that runs the click (System Settings → Privacy & Security
  → Accessibility); until it is granted the click still copies the code. The iPhone app ports the same rules as an AutoFill extension (see `ios/`).

## Not yet built
- Snooze-by-location (geofencing isn't feasible from a local web app; Inbox itself
  retired it in 2018; replaced here by Pick date & time + Someday)
- True schema.org/ML Highlights (current chips are keyword heuristics on metadata)
- True Gmail Pub/Sub push (would need a public webhook / tunnel; SSE+History covers it)
