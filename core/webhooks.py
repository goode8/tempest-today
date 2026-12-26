"""
core/webhooks.py

Server-to-server notification receivers:
  - POST /api/webhooks/apple/  — App Store Server Notifications V2
  - POST /api/webhooks/google/ — Google Play Real-time Developer Notifications (Pub/Sub push)

Both are public endpoints (the store, not a logged-in user, calls these) —
authenticity is established by verifying the payload's signature/token, not
by session auth. Both create the Subscription row if the purchase isn't known yet (the store
already vouched for it), so a notification arriving before the app's own
verify call is harmless — the app's call just finds the same row.
"""

import base64
import json
import logging

from django.conf import settings
from django.http import HttpResponse, HttpResponseBadRequest, JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .apple_iap import apply_apple_transaction, decode_notification, decode_transaction, VerificationException
from .google_play import apply_google_subscription, verify_pubsub_bearer_token

logger = logging.getLogger(__name__)


@csrf_exempt
@require_POST
def apple_webhook(request):
    try:
        body = json.loads(request.body)
        signed_payload = body['signedPayload']
    except (ValueError, KeyError):
        return HttpResponseBadRequest("malformed payload")

    try:
        notification = decode_notification(signed_payload)
    except VerificationException:
        logger.warning("Apple webhook: signature verification failed", exc_info=True)
        return HttpResponseBadRequest("signature verification failed")

    data = notification.data
    if data is None or not data.signedTransactionInfo:
        # Notification types with no transaction (e.g. TEST) — nothing to update.
        return HttpResponse(status=200)

    try:
        transaction = decode_transaction(data.signedTransactionInfo)
    except VerificationException:
        logger.warning("Apple webhook: transaction verification failed", exc_info=True)
        return HttpResponseBadRequest("transaction verification failed")

    apply_apple_transaction(transaction, notification_type=notification.notificationType)
    return HttpResponse(status=200)


@csrf_exempt
@require_POST
def google_webhook(request):
    if settings.GOOGLE_PUBSUB_AUDIENCE:
        try:
            verify_pubsub_bearer_token(request.META.get('HTTP_AUTHORIZATION', ''))
        except ValueError:
            logger.warning("Google webhook: bearer token verification failed", exc_info=True)
            return JsonResponse({'ok': False}, status=401)

    try:
        envelope = json.loads(request.body)
        message_data = envelope['message']['data']
    except (ValueError, KeyError):
        return HttpResponseBadRequest("malformed envelope")

    try:
        payload = json.loads(base64.b64decode(message_data))
    except (ValueError, TypeError):
        return HttpResponseBadRequest("malformed message data")

    notification = payload.get('subscriptionNotification')
    if not notification:
        # testNotification, oneTimeProductNotification, etc — nothing to do.
        return HttpResponse(status=200)

    purchase_token = notification.get('purchaseToken')
    product_id = notification.get('subscriptionId')
    if not purchase_token:
        return HttpResponse(status=200)

    try:
        apply_google_subscription(purchase_token, product_id)
    except Exception:
        logger.warning("Google webhook: failed to fetch subscription state", exc_info=True)
        # Ask Google to retry — this failure could be transient (API outage).
        return JsonResponse({'ok': False}, status=500)

    return HttpResponse(status=200)
