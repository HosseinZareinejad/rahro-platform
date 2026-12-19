"""Machine-readable copy of the active cancellation policy.

The values mirror the active KB articles ``cancel-window`` v2 and
``cancel-after`` v2. ``tests/test_backend.py`` fails if they drift apart, so
the agent's cited rule and the backend's eligibility check cannot disagree
silently.
"""

from dataclasses import dataclass
from datetime import datetime

from .db import as_utc


@dataclass(frozen=True)
class CancellationPolicy:
    version: str = "cancel-window@v2"
    kb_doc_id: str = "cancel-window"
    kb_version: int = 2
    free_window_seconds: int = 120
    late_fee_toman: int = 15_000
    refund_cap_toman: int = 50_000
    approval_ttl_hours: int = 72


POLICY = CancellationPolicy()


@dataclass(frozen=True)
class Assessment:
    policy_version: str
    free_window_seconds: int
    seconds_after_assignment: int | None
    fee_charged_toman: int
    within_free_window: bool | None
    refund_eligible: bool
    eligible_amount_toman: int
    reason: str


def assess_cancellation(
    assigned_at: datetime | None,
    cancelled_at: datetime | None,
    cancelled_by: str | None,
    fee_charged_toman: int,
    policy: CancellationPolicy = POLICY,
) -> Assessment:
    def result(seconds: int | None, within: bool | None, eligible: bool, reason: str) -> Assessment:
        amount = min(fee_charged_toman, policy.refund_cap_toman) if eligible else 0
        return Assessment(
            policy.version,
            policy.free_window_seconds,
            seconds,
            fee_charged_toman,
            within,
            eligible,
            amount,
            reason,
        )

    if cancelled_at is None or cancelled_by != "passenger":
        return result(None, None, False, "not_cancelled_by_passenger")
    if assigned_at is None:
        # Cancelled before any driver accepted: never billable.
        return result(None, True, fee_charged_toman > 0, "cancelled_before_assignment")
    seconds = int((as_utc(cancelled_at) - as_utc(assigned_at)).total_seconds())
    within = 0 <= seconds <= policy.free_window_seconds
    if fee_charged_toman <= 0:
        return result(seconds, within, False, "no_fee_charged")
    if within:
        return result(seconds, within, True, "fee_inside_free_window")
    return result(seconds, within, False, "fee_matches_policy")
