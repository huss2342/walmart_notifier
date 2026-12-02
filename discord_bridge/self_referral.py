"""Stop members from checking out with their own referral code.

Whop can't refuse a code for one particular buyer, and a referrer sees their
own code in their share link. So the Pro poll screens every new membership:
one bought with the buyer's own friend code is cancelled at Whop at once (a
trial before it is ever charged; anything already paid is refunded in full
first), never gets Pro, and the member is told to start again without the
code. Members who really referred someone (another buyer used their code) may
use it themselves.

Memberships created before this guard first ran are never touched (no
retroactive cancels).
"""

from __future__ import annotations

import time
from datetime import datetime

from .monitoring import emit_event, error_fields
from .pro_access import _discord_of

DM = ("Heads up: you checked out with **your own** invite code. Invite codes are for "
      "friends you bring in, so I cancelled that checkout and {money}.\n\n"
      "You can start Pro again without the code from the **Get Pro** button: {where}")
NOT_CHARGED = "you were **not charged**"
REFUNDED = "**refunded your payment in full**"


def _discord_ids(row):
    ids = {_discord_of(row)}
    for account in row.get("external_accounts") or ():
        if isinstance(account, dict) and account.get("platform") == "discord":
            ids.add(str(account.get("external_id") or ""))
    return ids - {None, ""}


def _charged(payment):
    try:
        return float((payment.get("total") or {}).get("amount") or 0) > 0
    except (TypeError, ValueError, AttributeError):
        return False


class SelfReferralGuard:
    def __init__(self, provider, referrals, store, discord, *, where="", event_sink=None,
                 clock=time.time):
        self.provider, self.referrals, self.store, self.discord = (
            provider, referrals, store, discord)
        self.where, self.event_sink, self.clock = where, event_sink, clock
        if self.store.flag("self_referral_since") is None:
            self.store.set_flag("self_referral_since", int(self.clock()))
        self.since = float(self.store.flag("self_referral_since"))

    def _new(self, row):
        try:
            created = datetime.fromisoformat(str(row.get("created_at")).replace("Z", "+00:00"))
        except ValueError:
            return False
        return created.timestamp() >= self.since

    def _owner(self, row):
        """The referral profile whose friend code this membership used, if it's the buyer's."""
        promo = row.get("promo_code_id")
        if not promo:
            return None
        try:
            profile = self.referrals.profile_for_promo(promo)
        except ValueError:
            return None
        if profile is None:
            return None
        mine = profile["discord_id"] in _discord_ids(row) or (
            profile.get("whop_user_id") and profile["whop_user_id"] == row.get("user_id"))
        return profile if mine else None

    def _referred_someone(self, profile, row, rows):
        user, promo = row.get("user_id"), row.get("promo_code_id")
        if any(r is not row and r.get("promo_code_id") == promo and r.get("user_id") != user
               and profile["discord_id"] not in _discord_ids(r) for r in rows):
            return True
        return any(r["referee_whop_user_id"] != user and r["reason"] != "self_referral"
                   for r in self.referrals.rewards(profile["discord_id"]))

    def screen(self, rows):
        """``rows`` minus memberships bought with the buyer's own code."""
        voided = self.store.voided()
        out = []
        for row in rows:
            state = voided.get(row["id"])
            if state == "cancelled":
                continue
            profile = None if state or not self._new(row) else self._owner(row)
            if profile is None or self._referred_someone(profile, row, rows):
                out.append(row)
                continue
            try:
                refunded = row.get("status") != "trialing" and self._refund(row)
                self.provider.cancel_membership(
                    row["id"], reason="Checked out with own referral code",
                    idempotency_key=f"self-referral:{row['id']}")
            except Exception as exc:  # no Pro meanwhile; retried next poll
                emit_event(self.event_sink, "self_referral_error", **error_fields(exc))
                continue
            self.store.set_voided(row["id"], profile["discord_id"], "cancelled", self.clock())
            emit_event(self.event_sink, "self_referral_detected",
                       outcome="refunded" if refunded else "cancelled")
            self._dm(profile["discord_id"], REFUNDED if refunded else NOT_CHARGED)
        return out

    def _refund(self, row):
        """Refund every real charge of this membership; True if there was one."""
        paid = [p for p in self.provider.list_payments()
                if p.get("membership_id") == row["id"] and p.get("status") == "paid"
                and _charged(p)]
        for payment in paid:
            self.provider.refund_payment(
                payment["id"], idempotency_key=f"self-referral-refund:{payment['id']}")
        return bool(paid)

    def _dm(self, uid, money):
        try:
            channel = self.discord.request("POST", "/users/@me/channels", {"recipient_id": uid})
            self.discord.request("POST", f"/channels/{channel['id']}/messages", {
                "content": DM.format(money=money, where=self.where),
                "allowed_mentions": {"parse": [], "users": [], "roles": [], "replied_user": False},
            })
        except Exception as exc:  # DMs can be closed; the cancel is what matters
            emit_event(self.event_sink, "self_referral_error", **error_fields(exc))
