"""A member can't check out with their own referral code (unless they really referred someone)."""

from discord_bridge.self_referral import SelfReferralGuard

from test_discord_pro_access import (
    FOUND, OTHER, USER, Discord, Whop, member, paid, service,
)

PROMO, OTHER_PROMO = "promo_mine01", "promo_other1"
PROFILES = {PROMO: {"discord_id": USER, "whop_user_id": "user_me0001"},
            OTHER_PROMO: {"discord_id": OTHER, "whop_user_id": "user_ot0001"}}


class Referrals:
    def __init__(self, rewards=()):
        self._rewards = list(rewards)

    def profile_for_promo(self, promo_id):
        return PROFILES.get(promo_id)

    def rewards(self, discord_id):
        return [r for r in self._rewards if r["referrer"] == discord_id]


class CancellingWhop(Whop):
    def __init__(self, rows, fail=False):
        super().__init__(rows)
        self.cancelled, self.fail, self.refunded = [], fail, []

    def refund_payment(self, payment_id, *, idempotency_key):
        self.refunded.append((payment_id, idempotency_key))
        return {"id": payment_id}

    def cancel_membership(self, membership_id, *, reason, idempotency_key):
        if self.fail:
            raise RuntimeError("whop down")
        self.cancelled.append((membership_id, idempotency_key))
        for row in self.rows:
            if row["id"] == membership_id:
                row["status"] = "canceled"
        return {"id": membership_id}


def coded(mid, promo, status="trialing", discord=USER, user="user_me0001",
          created="2026-12-02T00:00:00Z"):
    return {**member(mid, status=status, discord=discord), "promo_code_id": promo,
            "user_id": user, "created_at": created}


def setup(tmp_path, rows, rewards=(), fail=False):
    whop, discord = CancellingWhop(rows, fail=fail), Discord()
    svc = service(tmp_path, whop, discord)
    svc.guard = SelfReferralGuard(whop, Referrals(rewards), svc.store, discord, where="#welcome",
                                  clock=lambda: 1_796_000_000)  # 2026-12-01
    return svc, whop, discord


def test_own_code_trial_is_cancelled_never_gets_pro_and_member_is_told(tmp_path):
    svc, whop, discord = setup(tmp_path, [coded("mem_self", PROMO)])
    svc.poll()
    assert whop.cancelled == [("mem_self", "self-referral:mem_self")]
    assert discord.calls == []  # no Pro role
    assert discord.dms == [USER] and "your own** invite code" in discord.dm_texts[0]
    assert "not charged" in discord.dm_texts[0]
    svc.poll()
    assert len(whop.cancelled) == 1 and len(discord.dms) == 1


def test_cancelled_own_code_checkout_does_not_cost_the_free_trial(tmp_path):
    svc, whop, _ = setup(tmp_path, [coded("mem_self", PROMO)])
    svc.poll()
    view = svc.member_view(USER)
    assert view["trial"] is True and whop.created[-1][0] == FOUND


def test_friends_code_and_no_code_are_untouched(tmp_path):
    svc, whop, discord = setup(tmp_path, [coded("mem_f", OTHER_PROMO), member("mem_plain")])
    svc.poll()
    assert whop.cancelled == [] and discord.calls == [("PUT", USER)]


def test_matched_by_whop_account_too(tmp_path):
    row = coded("mem_self", PROMO, discord=None)
    row["external_accounts"] = [{"platform": "discord", "external_id": USER}]
    svc, whop, _ = setup(tmp_path, [row])
    svc.poll()
    assert [m for m, _ in whop.cancelled] == ["mem_self"]


def test_member_who_really_referred_someone_may_use_own_code(tmp_path):
    friend = coded("mem_friend", PROMO, discord=OTHER, user="user_ot0001")
    svc, whop, discord = setup(tmp_path, [coded("mem_self", PROMO), friend])
    svc.poll()
    assert whop.cancelled == [] and ("PUT", USER) in discord.calls


def test_earlier_paid_referral_also_counts(tmp_path):
    reward = {"referrer": USER, "referee_whop_user_id": "user_ot0001", "reason": None}
    svc, whop, _ = setup(tmp_path, [coded("mem_self", PROMO)], rewards=[reward])
    svc.poll()
    assert whop.cancelled == []


def test_paid_own_code_membership_is_refunded_cancelled_and_never_gets_pro(tmp_path):
    svc, whop, discord = setup(tmp_path, [coded("mem_self", PROMO, status="active")])
    whop.payments = [paid("mem_self", amount="10.50"), paid("mem_self", amount="0.00") | {"id": "pay_zero"},
                     paid("mem_other")]
    svc.poll()
    assert whop.refunded == [("pay_mem_self", "self-referral-refund:pay_mem_self")]
    assert [m for m, _ in whop.cancelled] == ["mem_self"] and discord.calls == []
    assert "refunded your payment in full" in discord.dm_texts[0]
    svc.poll()
    assert len(whop.refunded) == 1 and len(discord.dms) == 1


def test_trial_is_never_refunded(tmp_path):
    svc, whop, discord = setup(tmp_path, [coded("mem_self", PROMO)])
    whop.payments = [paid("mem_self", amount="10.50")]
    svc.poll()
    assert whop.refunded == [] and "not charged" in discord.dm_texts[0]


def test_failed_cancel_withholds_pro_and_retries(tmp_path):
    svc, whop, discord = setup(tmp_path, [coded("mem_self", PROMO)], fail=True)
    svc.poll()
    assert discord.calls == [] and svc.store.voided() == {}
    whop.fail = False
    svc.poll()
    assert [m for m, _ in whop.cancelled] == ["mem_self"] and discord.calls == []


def test_memberships_from_before_the_guard_are_never_cancelled(tmp_path):
    old = coded("mem_old", PROMO, created="2026-11-29T00:00:00Z")
    svc, whop, discord = setup(tmp_path, [old])
    svc.poll()
    assert whop.cancelled == [] and discord.calls == [("PUT", USER)]
