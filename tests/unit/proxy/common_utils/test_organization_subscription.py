from datetime import datetime, timedelta, timezone
from typing import Final

from litellm.proxy.common_utils.organization_subscription import next_subscription_expiry, subscription_expired


def test_renewing_before_expiry_retains_cycle_and_restores_day_in_longer_month():
    january_end: Final = datetime(2031, 1, 30, 21, tzinfo=timezone.utc)
    february_end, billing_day = next_subscription_expiry(january_end, 31, january_end - timedelta(days=2))
    assert february_end == datetime(2031, 2, 27, 21, tzinfo=timezone.utc)
    march_end, billing_day_after_march = next_subscription_expiry(february_end, billing_day, february_end - timedelta(days=1))
    assert march_end == datetime(2031, 3, 30, 21, tzinfo=timezone.utc)
    assert billing_day == billing_day_after_march == 31


def test_late_renewal_starts_a_full_month_and_an_exact_expiry_blocks():
    expired_at: Final = datetime(2031, 2, 27, 21)
    exact_expiry: Final = expired_at.replace(tzinfo=timezone.utc)
    assert not subscription_expired(expired_at, exact_expiry - timedelta(microseconds=1))
    assert subscription_expired(expired_at, exact_expiry)
    approved: Final = datetime(2031, 3, 15, 7, tzinfo=timezone.utc)
    expiry, billing_day = next_subscription_expiry(expired_at, 31, approved)
    assert expiry == datetime(2031, 4, 15, 7, tzinfo=timezone.utc)
    assert billing_day == 15
