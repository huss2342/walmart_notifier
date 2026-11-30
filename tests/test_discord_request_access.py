"""Saved-request pause/resume sweep keyed on the paid Pro role only."""

import copy
import json

import pytest
from discord_bridge.api import DiscordError
from discord_bridge.request_access import RequestAccessSweep

GUILD = "1562530389866717295"
PRO = "1562530389866717298"
USER = "1562530389866717300"
OTHER = "1562530389866717301"


def member(user, roles=()):
    return {"user": {"id": user, "bot": False}, "roles": list(roles)}


class Discord:
    def __init__(self):
        self.members = {USER: member(USER, [PRO]), OTHER: member(OTHER, [PRO])}
        self.failure = None
        self.reads = 0

    def request(self, method, path, payload=None):
        assert method == "GET" and path.startswith(f"/guilds/{GUILD}/members/")
        self.reads += 1
        if self.failure:
            raise self.failure
        user = path.rsplit("/", 1)[1]
        if user not in self.members:
            raise DiscordError(status=404, provider_code=10007)
        return copy.deepcopy(self.members[user])


class Requests:
    def __init__(self):
        self.users, self.paused = {USER, OTHER}, set()
        self.revoked, self.resumed = [], []

    def owners(self, *, limit=50, after=None):
        users = sorted(self.users, key=int)
        return [u for u in users if after is None or int(u) > int(after)][:limit]

    def revoke_user(self, user):
        self.users.discard(user)
        self.paused.add(user)
        self.revoked.append(user)

    def paused_owners(self, *, now=None):
        return sorted(self.paused, key=int)

    def resume_user(self, user, *, now=None):
        self.paused.discard(user)
        self.users.add(user)
        self.resumed.append(user)
        return [{"id": 1}]


def setup():
    discord, requests, now = Discord(), Requests(), [1000.0]
    sweep = RequestAccessSweep(
        discord, {"guild_id": GUILD, "roles": {"pro": PRO}}, requests, clock=lambda: now[0]
    )
    return sweep, discord, requests, now


def test_pro_loss_pauses_and_provider_failure_is_not_loss():
    sweep, discord, requests, now = setup()
    sweep.step()
    assert not requests.revoked
    now[0] += 300
    discord.failure = DiscordError(status=503)
    sweep.step()
    assert not requests.revoked
    discord.failure = None
    discord.members[USER]["roles"] = []
    sweep.step()
    assert requests.revoked == [USER], "a failed sweep retries on the next step"
    discord.members[OTHER]["roles"] = []
    sweep.step()
    assert requests.revoked == [USER], "a completed sweep rests for five minutes"
    now[0] += 300
    sweep.step()
    assert requests.revoked == [USER, OTHER]


def test_departed_member_is_paused_and_stays_paused():
    sweep, discord, requests, now = setup()
    del discord.members[USER]
    sweep.step()
    assert requests.revoked == [USER]
    now[0] += 600
    sweep.step()
    assert requests.resumed == [] and USER in requests.paused


def test_paused_requests_come_back_when_pro_returns():
    sweep, discord, requests, now = setup()
    discord.members[USER]["roles"] = []
    sweep.step()
    assert requests.paused == {USER}
    now[0] += 60
    sweep.step()
    assert requests.resumed == []  # still no Pro
    discord.members[USER]["roles"] = [PRO]
    now[0] += 60
    sweep.step()
    assert requests.resumed == [USER] and USER in requests.users


@pytest.mark.parametrize("provider_code", [None, 10004])
def test_404_without_unknown_member_code_is_not_absence(provider_code):
    sweep, discord, requests, _ = setup()
    discord.failure = DiscordError(status=404, provider_code=provider_code)
    sweep.step()
    assert not requests.revoked


def test_malformed_member_response_keeps_saved_requests():
    sweep, discord, requests, _ = setup()
    discord.members[USER] = {"user": {"id": OTHER}, "roles": []}
    sweep.step()
    assert requests.revoked == []


def test_errors_are_logged_without_member_ids(tmp_path):
    from discord_bridge.monitoring import DeliveryMonitor

    sweep, discord, _, _ = setup()
    monitor = DeliveryMonitor(tmp_path / "logs", entry_point="collector_worker", console=False)
    sweep.event_sink = monitor.emit
    discord.failure = DiscordError("Private member body", status=503)
    sweep.step()
    rows = [json.loads(line) for line in monitor.path.read_text().splitlines()]
    error = next(row for row in rows if row.get("phase") == "member")
    assert error["component"] == "request-access" and error["status"] == 503
    assert USER not in json.dumps(rows) and "Private" not in json.dumps(rows)


def test_server_and_pro_role_must_be_distinct():
    with pytest.raises(ValueError):
        RequestAccessSweep(Discord(), {"guild_id": GUILD, "roles": {"pro": GUILD}}, Requests())
