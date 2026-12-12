import hashlib
import hmac
from collections.abc import Mapping

from django.conf import settings
from django.db import transaction
from rest_framework.throttling import SimpleRateThrottle, UserRateThrottle

from config.phones import InvalidPhoneNumber, normalize_vietnam_phone
from memberships.models import StoreVoucherWindow


class CSAPurchaseCreateThrottle(UserRateThrottle):
    scope = "csa_purchase_create"
    rate = "5/minute"


class CSAVoucherPreviewThrottle(UserRateThrottle):
    scope = "csa_voucher_preview"
    rate = "10/minute"


class StoreVoucherThrottle(UserRateThrottle):
    """Slow down code guessing without limiting ordinary Store quotes and checkouts."""

    scope = "store_voucher"
    rate = "30/minute"

    def allow_request(self, request, view):
        if not isinstance(request.data, Mapping) or "coupon_code" not in request.data:
            return True
        if not request.user or not request.user.is_authenticated:
            # Guests cannot look up codes. Keep DRF's per-IP backoff for invalid requests.
            return super().allow_request(request, view)
        # Commit before checkout starts, including for rejected codes and replayed keys.
        with transaction.atomic():
            window, _ = StoreVoucherWindow.objects.select_for_update().get_or_create(
                user_id=request.user.pk
            )
            self.now = self.timer()
            self.history = [t for t in window.timestamps if t > self.now - self.duration]
            if len(self.history) >= self.num_requests:
                return self.throttle_failure()
            window.timestamps = [self.now, *self.history]
            window.save(update_fields=["timestamps"])
            return True


class CSAPurchaseConfirmThrottle(UserRateThrottle):
    scope = "csa_purchase_confirm"
    rate = "20/minute"


class CSATrackerIPThrottle(SimpleRateThrottle):
    scope = "csa_tracker_ip"
    rate = "20/minute"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class CSATrackerCredentialThrottle(SimpleRateThrottle):
    scope = "csa_tracker_credential"
    rate = "5/minute"

    def get_cache_key(self, request, view):
        data = request.data if hasattr(request.data, "get") else {}
        raw_phone = str(data.get("phone", ""))[:64].strip()
        try:
            phone_key = normalize_vietnam_phone(raw_phone)
        except InvalidPhoneNumber:
            phone_key = raw_phone
        credential = "\x00".join(
            (
                str(data.get("reference_code", ""))[:64].strip().upper(),
                phone_key,
            )
        )
        digest = hmac.new(
            settings.SECRET_KEY.encode(),
            credential.encode(),
            hashlib.sha256,
        ).hexdigest()
        return self.cache_format % {"scope": self.scope, "ident": digest}


class CSATrackerSessionThrottle(SimpleRateThrottle):
    scope = "csa_tracker_session"
    rate = "60/minute"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}


class CSAContractVerificationThrottle(SimpleRateThrottle):
    scope = "csa_contract_verification"
    rate = "20/minute"

    def get_cache_key(self, request, view):
        return self.cache_format % {"scope": self.scope, "ident": self.get_ident(request)}
