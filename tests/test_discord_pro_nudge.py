"""One-time Pro nudges: who gets which DM, exactly once, and DM forwarding."""

from datetime import datetime, timezone

import pytest

from discord_bridge.api import DiscordError
from discord_bridge.pro_nudge import DMRelay, NudgeStore, ProNudgeWorker

NOW = 1_800_000_000.0
DAY = 86400
GUILD, OWNER, PRO, MOD = "1" * 18, "2" * 18, "3" * 18, "4" * 18


def iso(ts):
    return datetime.fromtimestamp(ts, timezone.utc).isoformat()


def member(uid, joined, roles=(), bot=False):
    return {"user": {"id": uid, "username": f"u{uid[:3]}", "bot": bot},
            "joined_at": iso(joined), "roles": list(roles)}


def membership(uid, status, updated):
    return {"id": "mem_" + uid[:6], "status": status, "updated_at": iso(updated),
            "metadata": {"discord_user_id": uid}}


class FakeDiscord:
    def __init__(self, members):
        self.members = members
        self.sent = []  # (recipient, content)
        self.closed = set()
        self.limited = False

    def guild_members(self, guild, *, limit=1000, after=None):
        return list(self.members)

    def request(self, method, path, payload=None):
        if path == f"/guilds/{GUILD}":
            return {"owner_id": OWNER}
        if path == "/users/@me/channels":
            return {"id": "dm-" + payload["recipient_id"]}
        recipient = path.split("/")[2][3:]
        if self.limited:
            raise DiscordError(status=429, retry_after=1)
        if recipient in self.closed:
            raise DiscordError(status=403, provider_code=50007)
        self.sent.append((recipient, payload["content"]))
        return {"id": "m"}


class FakeProvider:
    def __init__(self, rows=()):
        self.rows = list(rows)
        self.promos = []

    def list_memberships(self, discord_id=None, *, any_plan=False):
        return [r for r in self.rows
                if discord_id is None or r["metadata"]["discord_user_id"] == discord_id]

    def create_winback_promo(self, code, *, amount_off, expires_at, idempotency_key):
        assert expires_at.endswith("Z")
        self.promos.append((code, amount_off, idempotency_key))
        return {"code": code}


class FakePro:
    def __init__(self, provider):
        self.provider = provider

    def _paid_ids(self, rows):
        return set()

    def member_view(self, uid):
        mine = [r for r in self.provider.rows if r["metadata"]["discord_user_id"] == uid]
        if any(r["status"] in ("active", "trialing") for r in mine):
            return {"ready": True, "active": True}
        return {"ready": True, "url": f"https://whop.com/checkout/{uid[:4]}", "trial": not mine,
                "founding": True, "left": 16}


def worker(tmp_path, members, rows=(), *, launch=NOW - 10 * DAY, existing_ok=False):
    store = NudgeStore(tmp_path / "nudge.sqlite3")
    store.set_setting("launch_at", int(launch))
    if existing_ok:
        store.set_setting("existing_ok", "1")
    discord, provider = FakeDiscord(members), FakeProvider(rows)
    w = ProNudgeWorker(discord, FakePro(provider), store, guild_id=GUILD,
                       excluded_roles=(PRO, MOD), clock=lambda: NOW)
    return w, discord, provider


NEW = "5" * 18      # joined after launch, 3 days ago
FRESH = "6" * 18    # joined 12 hours ago
OLD = "7" * 18      # joined before launch


def test_new_member_gets_trial_link_once_after_a_day(tmp_path):
    w, discord, _ = worker(tmp_path, [member(NEW, NOW - 3 * DAY), member(FRESH, NOW - DAY / 2)])
    assert w.scan() == {"sent": 1}
    [(to, text)] = discord.sent
    assert to == NEW and "https://whop.com/checkout/" in text and "3 free Pro days" in text
    assert "One-time" in text and "16/25" in text
    assert w.scan() == {}  # never again
    assert len(discord.sent) == 1


def test_existing_members_wait_for_owner_approval(tmp_path):
    w, discord, _ = worker(tmp_path, [member(OLD, NOW - 30 * DAY)])
    assert w.plan() == []
    w.store.set_setting("existing_ok", "1")
    assert [p[0] for p in w.plan()] == [OLD]
    w.scan()
    assert [to for to, _ in discord.sent] == [OLD]


def test_pro_mods_bots_owner_and_skip_list_are_never_messaged(tmp_path):
    skip = "8" * 18
    members = [member("9" * 18, NOW - 30 * DAY, roles=[PRO]),
               member("a1" * 9, NOW - 30 * DAY, roles=[MOD]),
               member("1" * 17 + "2", NOW - 30 * DAY, bot=True),
               member(OWNER, NOW - 30 * DAY), member(skip, NOW - 30 * DAY)]
    w, discord, _ = worker(tmp_path, members, existing_ok=True)
    w.store.add_skip(skip, "said no privately")
    assert w.plan() == []


def test_trial_member_without_role_yet_is_not_nudged(tmp_path):
    w, discord, _ = worker(tmp_path, [member(NEW, NOW - 3 * DAY)],
                           [membership(NEW, "trialing", NOW - DAY)])
    w.scan()
    assert discord.sent == []


def test_cancelled_trial_after_launch_gets_personal_code_once(tmp_path):
    w, discord, provider = worker(tmp_path, [member(OLD, NOW - 30 * DAY)],
                                  [membership(OLD, "canceled", NOW - DAY)])
    assert w.scan() == {"sent": 1}
    [(code, off, key)] = provider.promos
    assert off == 5 and code.startswith("back") and code in key
    [(to, text)] = discord.sent
    assert to == OLD and code.upper() in text and f"promoCode={code}" in text
    assert "$10 instead of $15" in text and "good for 7 days" in text
    w.scan()
    assert len(discord.sent) == 1 and len(provider.promos) == 1


def test_trial_that_ended_before_launch_waits_for_approval(tmp_path):
    w, discord, _ = worker(tmp_path, [member(OLD, NOW - 30 * DAY)],
                           [membership(OLD, "canceled", NOW - 20 * DAY)])
    assert w.plan() == []


def test_closed_dms_are_recorded_and_never_retried(tmp_path):
    w, discord, _ = worker(tmp_path, [member(NEW, NOW - 3 * DAY)])
    discord.closed.add(NEW)
    assert w.scan() == {"dm_closed": 1}
    assert w.store.history() == {NEW: {"trial": "dm_closed"}}
    assert w.plan() == []


def test_rate_limit_leaves_member_for_next_scan(tmp_path):
    w, discord, _ = worker(tmp_path, [member(NEW, NOW - 3 * DAY)])
    discord.limited = True
    w.scan()
    assert w.store.history() == {}
    discord.limited = False
    assert w.scan() == {"sent": 1}


def test_winback_retry_reuses_the_reserved_code(tmp_path):
    w, discord, provider = worker(tmp_path, [member(OLD, NOW - 30 * DAY)],
                                  [membership(OLD, "expired", NOW - DAY)])
    discord.limited = True
    w.scan()
    discord.limited = False
    w.scan()
    codes = {code for code, _, _ in provider.promos}
    assert len(codes) == 1 and len(discord.sent) == 1


def test_dm_relay_forwards_to_owner_and_thanks_once_a_day():
    sent = []

    class Client:
        def request(self, method, path, payload=None):
            if path == "/users/@me/channels":
                return {"id": payload["recipient_id"]}
            sent.append((path.split("/")[2], payload["content"]))
            return {}

    clock = [NOW]
    relay = DMRelay(Client(), lambda: OWNER, clock=lambda: clock[0])
    assert relay.forward(NEW, "Sam", "not interested, thanks")
    assert sent[0][0] == OWNER and "not interested" in sent[0][1] and f"<@{NEW}>" in sent[0][1]
    assert sent[1][0] == NEW and "passed your message" in sent[1][1]
    relay.forward(NEW, "Sam", "also this")
    assert [to for to, _ in sent] == [OWNER, NEW, OWNER]
    assert not relay.forward(OWNER, "me", "hi")  # the owner's own DMs stay put


@pytest.mark.parametrize("name", ["**x**", "@everyone"])
def test_dm_relay_strips_formatting_from_names(name):
    sent = []

    class Client:
        def request(self, method, path, payload=None):
            if path == "/users/@me/channels":
                return {"id": payload["recipient_id"]}
            sent.append(payload)
            return {}

    DMRelay(Client(), lambda: OWNER, clock=lambda: NOW).forward(NEW, name, "hi")
    assert "**x**" not in sent[0]["content"].split("(")[0].replace("**DM", "")
    assert sent[0]["allowed_mentions"]["parse"] == []


def test_new_member_who_never_starts_trial_gets_one_discount_offer(tmp_path):
    joined = NOW - 2 * DAY
    w, discord, provider = worker(tmp_path, [member(NEW, joined)])
    assert w.scan() == {"sent": 1}  # day 2: the trial DM
    for day in (3, 4):  # too soon after joining
        w.clock = lambda: joined + day * DAY
        assert w.plan() == []
    w.clock = lambda: joined + 5 * DAY
    assert w.scan() == {"sent": 1}
    [(code, off, key)] = provider.promos
    assert off == 5 and code.startswith("deal") and key.startswith("offer:")
    text = discord.sent[1][1]
    assert code.upper() in text and f"promoCode={code}" in text
    assert "3 free days" in text and "$10 instead of $15" in text and "good for 3 days" in text
    w.clock = lambda: joined + 30 * DAY
    assert w.plan() == []  # never a third message
    assert len(discord.sent) == 2


def test_offer_waits_two_days_after_a_late_trial_dm(tmp_path):
    joined = NOW - 5 * DAY
    w, discord, _ = worker(tmp_path, [member(NEW, joined)])
    w.scan()  # bot was down: the trial DM only goes out on day 5
    w.clock = lambda: NOW + DAY
    assert w.plan() == []
    w.clock = lambda: NOW + 2 * DAY
    assert [k for _, _, k, _ in w.plan()] == ["offer"]


def test_no_offer_for_existing_members_or_closed_dms(tmp_path):
    w, discord, _ = worker(tmp_path, [member(OLD, NOW - 30 * DAY), member(NEW, NOW - 3 * DAY)],
                           existing_ok=True)
    discord.closed.add(NEW)
    w.scan()
    assert [to for to, _ in discord.sent] == [OLD]
    w.clock = lambda: NOW + 10 * DAY
    assert w.plan() == []


def test_no_offer_once_trial_started(tmp_path):
    joined = NOW - 2 * DAY
    w, discord, provider = worker(tmp_path, [member(NEW, joined)])
    w.scan()
    provider.rows.append(membership(NEW, "trialing", NOW))
    w.clock = lambda: joined + 6 * DAY
    assert w.plan() == []
