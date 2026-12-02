"""One-time Pro nudges by DM, and forwarding of members' DMs to the owner.

Each Free member gets at most one message of each kind, ever:

* ``trial``: 1 day after joining, if they never had a Whop membership: their
  personal 3-day free trial link.
* ``offer``: 5 days after joining, if the trial DM reached them and they still
  never started it: the same trial with a personal one-use code for $5 off the
  first paid month, good for 3 days. New members only (never members who were
  already in the server when this started).
* ``winback``: once a trial (or paid month) has ended without an active
  membership: a personal one-use code for $5 off the first paid month.

Members who were already in the server when this started are only contacted
after the owner approves (setting ``existing_ok``), and a trial/plan that ended
before then the same. Members listed in ``skip`` are never contacted. A DM that
cannot be delivered (closed DMs) is recorded and never retried.

Members' replies to the bot arrive as DMs; ``DMRelay`` forwards them to the
server owner, who answers from their own account.
"""

from __future__ import annotations

import json
import re
import secrets
import sqlite3
import threading
import time
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode

from .api import DiscordError
from .monitoring import emit_event, error_fields
from .pro_access import _discord_of, entitled

NUDGE_AFTER_SECONDS = 86400
OFFER_AFTER_SECONDS = 5 * 86400
OFFER_GAP_SECONDS = 2 * 86400  # at least this long after the trial DM
OFFER_DAYS = 3
SCAN_SECONDS = 600
MAX_PER_SCAN = 5
WINBACK_OFF_DOLLARS = 5
WINBACK_DAYS = 7
_CODED = {"winback": ("back", WINBACK_DAYS), "offer": ("deal", OFFER_DAYS)}
HIGH_VALUE_CENTS = 8000
_ID = re.compile(r"[0-9]{17,20}\Z")
_DM_CLOSED = 50007  # Cannot send messages to this user
ONE_TIME = "_(One-time message from the Reviewer Alerts bot. You won't get another about this.)_"


def _iso(value):
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00")).timestamp()
    except ValueError:
        return None


class NudgeStore:
    def __init__(self, path):
        self.path = Path(path)
        with self._db() as db:
            db.executescript("""
                CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
                CREATE TABLE IF NOT EXISTS nudges (
                    user_id TEXT NOT NULL, kind TEXT NOT NULL, created REAL NOT NULL,
                    state TEXT NOT NULL, code TEXT, PRIMARY KEY (user_id, kind));
                CREATE TABLE IF NOT EXISTS skip (user_id TEXT PRIMARY KEY, note TEXT);
            """)

    @contextmanager
    def _db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def setting(self, key):
        with self._db() as db:
            row = db.execute("SELECT value FROM settings WHERE key=?", (key,)).fetchone()
        return row[0] if row else None

    def set_setting(self, key, value):
        with self._db() as db:
            db.execute("INSERT INTO settings VALUES (?,?) ON CONFLICT(key) "
                       "DO UPDATE SET value=excluded.value", (key, str(value)))

    def history(self):
        """{user_id: {kind: state}}; state "code" = code reserved, DM not sent yet."""
        out = {}
        with self._db() as db:
            for user, kind, state in db.execute("SELECT user_id, kind, state FROM nudges"):
                out.setdefault(user, {})[kind] = state
        return out

    def sent_times(self, kind):
        """{user_id: when} for messages of this kind that were delivered."""
        with self._db() as db:
            return dict(db.execute(
                "SELECT user_id, created FROM nudges WHERE kind=? AND state='sent'", (kind,)))

    def skipped(self):
        with self._db() as db:
            return {row[0] for row in db.execute("SELECT user_id FROM skip")}

    def add_skip(self, user_id, note=""):
        with self._db() as db:
            db.execute("INSERT OR REPLACE INTO skip VALUES (?,?)", (user_id, note))

    def code(self, user_id, kind="winback"):
        """The code reserved for this member (made once, reused on retry)."""
        with self._db() as db:
            row = db.execute("SELECT code FROM nudges WHERE user_id=? AND kind=?",
                             (user_id, kind)).fetchone()
        return row[0] if row else None

    def record(self, user_id, kind, state, now, code=None):
        with self._db() as db:
            db.execute(
                "INSERT INTO nudges VALUES (?,?,?,?,?) ON CONFLICT(user_id, kind) DO UPDATE SET "
                "state=excluded.state, code=COALESCE(excluded.code, code)",
                (user_id, kind, now, state, code))

    def forget(self, user_id, kind):
        with self._db() as db:
            db.execute("DELETE FROM nudges WHERE user_id=? AND kind=?", (user_id, kind))


class ProNudgeWorker:
    def __init__(self, discord, pro, store, *, guild_id, excluded_roles, collector_path=None,
                 event_sink=None, clock=time.time):
        self.discord, self.pro, self.store = discord, pro, store
        self.provider = pro.provider
        self.guild = guild_id
        self.excluded = {r for r in excluded_roles if r}
        self.collector_path = collector_path
        self.event_sink, self.clock = event_sink, clock
        self._owner = None
        self._stop = threading.Event()
        self._thread = None
        self.last_error = None
        if self.store.setting("launch_at") is None:
            self.store.set_setting("launch_at", int(self.clock()))

    # ---- who gets what -----------------------------------------------------
    def _members(self):
        rows, after = [], None
        while True:
            page = self.discord.guild_members(self.guild, limit=1000, after=after)
            rows.extend(page)
            if len(page) < 1000:
                return rows
            after = page[-1]["user"]["id"]

    def _cancelled(self):
        """Memberships the bot cancelled for using the buyer's own referral code."""
        ids = getattr(self.pro, "cancelled_ids", None)
        return ids() if ids else set()

    def owner_id(self):
        if self._owner is None:
            self._owner = str(self.discord.request("GET", f"/guilds/{self.guild}")["owner_id"])
        return self._owner

    def _kind(self, uid, rows, joined, now, *, launch_at, existing_ok, done, trial_sent):
        """'trial', 'offer', 'winback', or None (has Pro, nothing due, or held for
        the owner's approval). ``done``: this member's {kind: state}."""
        if any(entitled(r, self.pro._paid_ids(rows)) for r in rows):
            return None
        if not rows:
            if done.get("trial", "code") == "code":
                return "trial" if existing_ok or joined >= launch_at else None
            sent = trial_sent.get(uid)
            if (joined >= launch_at and sent is not None and now - joined >= OFFER_AFTER_SECONDS
                    and now - sent >= OFFER_GAP_SECONDS):
                return "offer"
            return None
        ended = max((_iso(r.get("updated_at")) or 0) for r in rows)
        return "winback" if existing_ok or ended >= launch_at else None

    def plan(self, now=None):
        """[(user_id, name, kind)] due now, before the per-member Whop check."""
        now = self.clock() if now is None else now
        launch_at = float(self.store.setting("launch_at"))
        existing_ok = self.store.setting("existing_ok") == "1"
        history, skipped, owner = self.store.history(), self.store.skipped(), self.owner_id()
        trial_sent = self.store.sent_times("trial")
        by_member = {}
        cancelled = self._cancelled()
        for row in self.provider.list_memberships(any_plan=True):
            member = _discord_of(row)
            if member and row["id"] not in cancelled:
                by_member.setdefault(member, []).append(row)
        due = []
        for member in self._members():
            user = member.get("user") or {}
            uid = str(user.get("id", ""))
            joined = _iso(member.get("joined_at"))
            if (not _ID.fullmatch(uid) or user.get("bot") or uid == owner or uid in skipped
                    or set(member.get("roles", ())) & self.excluded or joined is None
                    or now - joined < NUDGE_AFTER_SECONDS):
                continue
            kind = self._kind(uid, by_member.get(uid, []), joined, now, launch_at=launch_at,
                              existing_ok=existing_ok, done=history.get(uid, {}),
                              trial_sent=trial_sent)
            if kind and history.get(uid, {}).get(kind, "code") == "code":
                due.append((uid, user.get("global_name") or user.get("username") or "", kind,
                            joined))
        return sorted(due, key=lambda d: -d[3])  # newest members first

    # ---- messages ------------------------------------------------------------
    def high_value_count(self, days=7):
        if not self.collector_path:
            return None
        try:
            db = sqlite3.connect(f"file:{self.collector_path}?mode=ro", uri=True, timeout=5)
            try:
                return db.execute(
                    "SELECT COUNT(*) FROM items WHERE first_seen>=? AND "
                    "CAST(json_extract(payload,'$.value_cents') AS INTEGER)>=?",
                    (self.clock() - days * 86400, HIGH_VALUE_CENTS)).fetchone()[0]
            finally:
                db.close()
        except sqlite3.Error:
            return None

    def _founding_line(self, view):
        if view.get("founding"):
            return f"$15/month founding price, **{view.get('left')}/25 founder spots left** (then it's $30)"
        return "$30/month"

    def trial_text(self, view, count):
        proof = (f"Last week Pro members got alerts for **{count} items worth $80+**, "
                 "usually seconds after they showed up." if count else
                 "Pro members get instant alerts for every item, including the $80+ ones.")
        return (
            f"Hey 👋 {proof}\n\n"
            f"Your **3 free Pro days** are still unused: <{view['url']}>\n"
            f"$0 today, then {self._founding_line(view)}. Cancel before day 3 and you pay nothing.\n\n"
            f"{ONE_TIME}"
        )

    def offer_text(self, view, code):
        price = "$10 instead of $15" if view.get("founding") else "$25 instead of $30"
        return (
            "Hey 👋 Still thinking about Pro? Here's a one-time deal just for you: "
            f"start your **3 free days** now and your first paid month is **{price}**.\n\n"
            f"Your code **{code.upper()}** is already filled in (good for {OFFER_DAYS} days): "
            f"<{view['url']}>\n"
            "$0 today. Cancel before day 3 and you pay nothing.\n\n"
            f"{ONE_TIME}"
        )

    def winback_text(self, view, code):
        price = "$10 instead of $15" if view.get("founding") else "$25 instead of $30"
        return (
            "Hey 👋 Your Pro trial ended, so here's a one-time offer just for you: "
            f"**${WINBACK_OFF_DOLLARS} off your first month** ({price}).\n\n"
            f"Your code **{code.upper()}** is already filled in (good for {WINBACK_DAYS} days): "
            f"<{view['url']}>\n"
            f"After that it's {self._founding_line(view)}. Cancel anytime.\n\n"
            f"{ONE_TIME}"
        )

    def _dm(self, uid, content):
        channel = self.discord.request("POST", "/users/@me/channels", {"recipient_id": uid})
        self.discord.request("POST", f"/channels/{channel['id']}/messages", {
            "content": content,
            "allowed_mentions": {"parse": [], "users": [], "roles": [], "replied_user": False},
        })

    def _send_one(self, uid, joined, count):
        """Re-check this member with Whop (Discord-linked memberships too), DM once."""
        now = self.clock()
        rows = self.provider.list_memberships(discord_id=uid, any_plan=True)
        seen = {r["id"] for r in rows}
        rows += [r for r in self.provider.list_memberships(any_plan=True)
                 if _discord_of(r) == uid and r["id"] not in seen]
        cancelled = self._cancelled()
        rows = [r for r in rows if r["id"] not in cancelled]
        if any(entitled(r, self.pro._paid_ids(rows)) for r in rows):
            return None, "has_pro"
        done = self.store.history().get(uid, {})
        kind = self._kind(uid, rows, joined, now,
                          launch_at=float(self.store.setting("launch_at")),
                          existing_ok=self.store.setting("existing_ok") == "1", done=done,
                          trial_sent=self.store.sent_times("trial"))
        if kind is None or done.get(kind, "code") != "code":
            return kind, "held"
        view = self.pro.member_view(uid)
        if view.get("active"):
            return kind, "has_pro"
        if not isinstance(view.get("url"), str):
            return kind, "no_link"
        if kind == "trial":
            content = self.trial_text(view, count)
            code = None
        else:
            if kind == "offer" and not view.get("trial"):
                return kind, "no_link"  # the offer promises a free trial
            prefix, days = _CODED[kind]
            code = self.store.code(uid, kind) or (prefix + secrets.token_hex(4))
            self.store.record(uid, kind, "code", now, code=code)
            expires = datetime.fromtimestamp(now + days * 86400, timezone.utc)
            self.provider.create_winback_promo(
                code, amount_off=WINBACK_OFF_DOLLARS,
                expires_at=expires.strftime("%Y-%m-%dT%H:00:00.000Z"),
                idempotency_key=f"{kind}:{uid}:{code}")
            url = view["url"] + ("&" if "?" in view["url"] else "?") + urlencode({"promoCode": code})
            text = self.offer_text if kind == "offer" else self.winback_text
            content = text({**view, "url": url}, code)
        self.store.record(uid, kind, "sending", now, code=code)
        try:
            self._dm(uid, content)
        except DiscordError as exc:
            if exc.provider_code == _DM_CLOSED or exc.status == 403:
                self.store.record(uid, kind, "dm_closed", now)
                return kind, "dm_closed"
            if exc.status == 429:  # nothing was sent: try again next scan
                if code is None:
                    self.store.forget(uid, kind)
                else:
                    self.store.record(uid, kind, "code", now)
                raise
            self.store.record(uid, kind, "failed", now)  # once means once: no blind retry
            raise
        self.store.record(uid, kind, "sent", now)
        return kind, "sent"

    def scan(self):
        due = self.plan()
        if not due:
            return {}
        count = self.high_value_count()
        outcomes = {}
        for uid, _name, _kind, joined in due[:MAX_PER_SCAN]:
            if self._stop.is_set():
                break
            try:
                kind, outcome = self._send_one(uid, joined, count)
            except DiscordError as exc:
                emit_event(self.event_sink, "pro_nudge_error", **error_fields(exc))
                if exc.status == 429:
                    break
                continue
            outcomes[outcome] = outcomes.get(outcome, 0) + 1
            if kind and outcome in ("has_pro", "no_link"):
                self.store.record(uid, kind, outcome, self.clock())
        emit_event(self.event_sink, "pro_nudge_scan", nudged=outcomes.get("sent", 0),
                   dm_closed=outcomes.get("dm_closed", 0))
        return outcomes

    def start(self):
        if self._thread and self._thread.is_alive():
            return

        def run():
            self._stop.wait(120)  # let Pro access finish its first poll
            while not self._stop.is_set():
                try:
                    self.scan()
                    self.last_error = None
                except Exception as exc:  # never crash the bot
                    self.last_error = type(exc).__name__
                    emit_event(self.event_sink, "pro_nudge_error", **error_fields(exc))
                self._stop.wait(SCAN_SECONDS)

        self._thread = threading.Thread(target=run, name="pro-nudge", daemon=True)
        self._thread.start()

    def stop(self):
        self._stop.set()

    def is_alive(self):
        return bool(self._thread and self._thread.is_alive())


class DMRelay:
    """Forward members' DMs to the server owner; thank the sender once a day."""

    MAX_PER_HOUR = 10
    THANKS = ("Got it 🙏 I passed your message to the server owner. "
              "They'll reply to you directly.")

    def __init__(self, discord, owner_id, *, event_sink=None, clock=time.time):
        self.discord = discord
        self.owner_id = owner_id  # callable, resolved lazily
        self.event_sink, self.clock = event_sink, clock
        self._sent = {}
        self._thanked = {}
        self._lock = threading.Lock()

    def _dm(self, uid, content):
        channel = self.discord.request("POST", "/users/@me/channels", {"recipient_id": uid})
        self.discord.request("POST", f"/channels/{channel['id']}/messages", {
            "content": content[:2000],
            "allowed_mentions": {"parse": [], "users": [], "roles": [], "replied_user": False},
        })

    def forward(self, author_id, author_name, content, attachments=()):
        author_id, now = str(author_id), self.clock()
        owner = self.owner_id()
        if not _ID.fullmatch(author_id) or author_id == owner:
            return False
        with self._lock:
            recent = [t for t in self._sent.get(author_id, []) if now - t < 3600]
            if len(recent) >= self.MAX_PER_HOUR:
                return False
            self._sent[author_id] = recent + [now]
            thank = now - self._thanked.get(author_id, 0) >= 86400
            if thank:
                self._thanked[author_id] = now
        body = (content or "").strip() or "(no text)"
        files = "".join(f"\n{url}" for url in list(attachments)[:5])
        name = re.sub(r"[`*_~|>@]", "", author_name or "")[:60]
        try:
            self._dm(owner, f"📩 **DM to the bot from {name}** (<@{author_id}>):\n>>> "
                            f"{body[:1700]}{files}")
            if thank:
                self._dm(author_id, self.THANKS)
            emit_event(self.event_sink, "owner_dm_forwarded")
            return True
        except Exception as exc:
            emit_event(self.event_sink, "pro_nudge_error", **error_fields(exc))
            return False


def preview(worker):
    """Owner review: who would get which message right now (no Whop writes)."""
    return json.dumps(worker.plan(), indent=1)
