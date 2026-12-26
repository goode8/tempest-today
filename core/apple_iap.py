"""
core/apple_iap.py

Verifies Apple App Store Server Notifications V2 and StoreKit 2 transaction
JWS strings using Apple's own `app-store-server-library` (import name:
appstoreserverlibrary) — it handles the x5c certificate-chain check against
Apple's root CA and the JWS signature. We never hand-roll crypto here.

Setup: put Apple's root CA .cer files in APPLE_ROOT_CERTS_DIR and set
APPLE_BUNDLE_ID / APPLE_APP_APPLE_ID.

Production receipts are tried first, then Sandbox: App Review and TestFlight
purchases are sandbox transactions that hit the production server.
"""

import os
from datetime import datetime, timezone as dt_timezone

from django.conf import settings
from django.utils import timezone

from appstoreserverlibrary.signed_data_verifier import SignedDataVerifier, VerificationException
from appstoreserverlibrary.models.Environment import Environment as AppleEnvironment
from appstoreserverlibrary.models.NotificationTypeV2 import NotificationTypeV2

from .models import Subscription

_verifiers = None


def _load_root_certificates():
    certs_dir = settings.APPLE_ROOT_CERTS_DIR
    if not os.path.isdir(certs_dir):
        raise RuntimeError(
            f"APPLE_ROOT_CERTS_DIR ({certs_dir}) does not exist or is not a directory."
        )
    certs = []
    for name in sorted(os.listdir(certs_dir)):
        if name.lower().endswith(('.cer', '.der', '.pem')):
            with open(os.path.join(certs_dir, name), 'rb') as f:
                certs.append(f.read())
    if not certs:
        raise RuntimeError(f"No root certificates found in {certs_dir}.")
    return certs


def get_verifiers():
    """[Production, Sandbox] verifiers (Production only when the numeric App
    Store app id is configured, which Apple requires for it)."""
    global _verifiers
    if _verifiers is None:
        roots = _load_root_certificates()
        envs = [AppleEnvironment.SANDBOX]
        if settings.APPLE_APP_APPLE_ID:
            envs.insert(0, AppleEnvironment.PRODUCTION)
        _verifiers = [
            SignedDataVerifier(
                root_certificates=roots,
                enable_online_checks=True,
                environment=env,
                bundle_id=settings.APPLE_BUNDLE_ID,
                app_apple_id=settings.APPLE_APP_APPLE_ID,
            )
            for env in envs
        ]
    return _verifiers


def _try_each(method_name, signed):
    last = None
    for verifier in get_verifiers():
        try:
            return getattr(verifier, method_name)(signed)
        except VerificationException as e:
            last = e
    raise last


def decode_notification(signed_payload):
    return _try_each('verify_and_decode_notification', signed_payload)


def decode_transaction(signed_transaction):
    return _try_each('verify_and_decode_signed_transaction', signed_transaction)


def _ms_to_datetime(ms):
    if not ms:
        return None
    return datetime.fromtimestamp(ms / 1000, tz=dt_timezone.utc)


def apply_apple_transaction(decoded_transaction, notification_type=None):
    """Find-or-create the Subscription for this transaction's
    originalTransactionId and bring it up to date. Returns the Subscription.
    Creating from a notification is safe: the JWS was verified as genuinely
    from Apple, and the app's own verify call will simply find the same row."""
    original_id = decoded_transaction.originalTransactionId
    subscription, _ = Subscription.objects.get_or_create(
        original_transaction_id=original_id,
        defaults={'platform': 'ios'},
    )

    subscription.platform = 'ios'
    if decoded_transaction.productId:
        subscription.product_id = decoded_transaction.productId
    if notification_type:
        subscription.last_notification_type = str(getattr(notification_type, 'value', notification_type))

    revoked = (
        decoded_transaction.revocationReason is not None
        or notification_type in (NotificationTypeV2.REFUND, NotificationTypeV2.REVOKE)
    )
    if revoked:
        subscription.has_premium = False
        subscription.expires_at = timezone.now()
    else:
        expires_at = _ms_to_datetime(decoded_transaction.expiresDate)
        if expires_at:
            subscription.expires_at = expires_at
        subscription.has_premium = bool(
            subscription.expires_at and subscription.expires_at > timezone.now()
        )

    subscription.save()
    return subscription


__all__ = [
    'decode_notification', 'decode_transaction', 'apply_apple_transaction', 'VerificationException',
]
