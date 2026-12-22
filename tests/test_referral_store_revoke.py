"""A returned order gives its referral points back, even below zero."""

import pytest

from referrals.models import PointDirection, StoreReferralReward
from referrals.services import point_balance
from referrals.store_rewards import revoke_store_referral_reward
from tests.test_store_orders import payment_settings as payment_settings
from tests.test_store_orders import store_product as store_product
from tests.test_store_referral_rewards import complete
from tests.test_store_referral_rewards import order_factory as order_factory
from tests.test_store_referral_rewards import referral_pair as referral_pair
from tests.test_store_referral_rewards import reward_program as reward_program

pytestmark = pytest.mark.django_db


def spend(user, amount):
    user.point_transactions.create(
        direction=PointDirection.DEBIT, amount=amount, template="manual_adjustment", message="Đổi"
    )


def rewarded(order_factory, referrer):
    order = order_factory()
    complete(order, referrer)
    return order


def test_revoke_takes_the_full_amount_and_allows_a_negative_balance(order_factory, referral_pair):
    referrer = referral_pair[0]
    order = rewarded(order_factory, referrer)
    spend(referrer, 80)
    assert revoke_store_referral_reward(order=order, actor=referrer) == 100
    assert point_balance(referrer) == -80
    assert revoke_store_referral_reward(order=order, actor=referrer) == 0
    assert point_balance(referrer) == -80


def test_an_order_without_a_reward_revokes_nothing(order_factory, referral_pair):
    assert revoke_store_referral_reward(order=order_factory(), actor=referral_pair[0]) == 0


def test_a_revoked_first_milestone_is_awarded_again(order_factory, referral_pair):
    referrer = referral_pair[0]
    revoke_store_referral_reward(order=rewarded(order_factory, referrer), actor=referrer)
    rewarded(order_factory, referrer)
    assert point_balance(referrer) == 100


def test_first_milestone_returns_after_the_second_was_paid(order_factory, referral_pair):
    referrer = referral_pair[0]
    first = rewarded(order_factory, referrer)
    rewarded(order_factory, referrer)
    revoke_store_referral_reward(order=first, actor=referrer)
    rewarded(order_factory, referrer)
    assert point_balance(referrer) == 150
    extra = rewarded(order_factory, referrer)
    assert extra.referral_reward.skip_reason == "milestones_complete"


def test_a_revoked_reward_leaves_the_monthly_limit(order_factory, referral_pair):
    referrer = referral_pair[0]
    order = rewarded(order_factory, referrer)
    revoke_store_referral_reward(order=order, actor=referrer)
    reward = StoreReferralReward.objects.get(order=order)
    # The limit, like every milestone lookup, counts active milestones only.
    assert (reward.milestone, reward.active_milestone) == (100, None)
    assert reward.revoked_at and reward.revocation_transaction.amount == 100
