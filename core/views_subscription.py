import json
import logging

from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_GET, require_POST

from .apple_iap import apply_apple_transaction, decode_transaction, VerificationException
from .entitlement import issue_cookie
from .google_play import apply_google_subscription

logger = logging.getLogger(__name__)


def _entitlement_response(subscription):
    """Result of a verified receipt. Sets the entitlement cookie only when the
    purchase is actually active — an expired receipt earns nothing."""
    response = JsonResponse({
        'ok': True,
        'has_premium': subscription.is_active(),
        'expires_at': subscription.expires_at.isoformat() if subscription.expires_at else None,
        'platform': subscription.platform,
    })
    if subscription.is_active():
        issue_cookie(response, subscription)
    return response


@require_GET
def subscription_status(request):
    """What the server currently believes about this device's entitlement.
    Read from the Django subscription row (kept fresh by store notifications),
    never from anything the client cached."""
    subscription = request.subscription
    return JsonResponse({
        'ok': True,
        'has_premium': request.has_premium,
        'platform': subscription.platform if subscription else 'none',
        'expires_at': subscription.expires_at.isoformat() if subscription and subscription.expires_at else None,
    })


@csrf_exempt
@require_POST
def verify_apple_purchase(request):
    """Body: {"signed_transaction": "<StoreKit 2 Transaction.jwsRepresentation>"}.
    Used for a fresh purchase, Restore Purchases, and the silent re-verify the
    app does on every launch."""
    try:
        signed_transaction = json.loads(request.body)['signed_transaction']
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid request body'}, status=400)

    try:
        decoded = decode_transaction(signed_transaction)
    except VerificationException:
        logger.warning("Apple purchase verification failed", exc_info=True)
        return JsonResponse({'ok': False, 'error': 'could not verify transaction'}, status=400)

    return _entitlement_response(apply_apple_transaction(decoded))


@csrf_exempt
@require_POST
def verify_google_purchase(request):
    """Body: {"purchase_token": "...", "product_id": "..."}. Google's own API is
    asked about the token, so a made-up token is rejected."""
    try:
        body = json.loads(request.body)
        purchase_token = body['purchase_token']
    except (ValueError, KeyError, TypeError):
        return JsonResponse({'ok': False, 'error': 'invalid request body'}, status=400)

    try:
        subscription = apply_google_subscription(purchase_token, body.get('product_id'))
    except Exception:
        logger.warning("Google purchase verification failed", exc_info=True)
        return JsonResponse({'ok': False, 'error': 'could not verify purchase'}, status=400)

    return _entitlement_response(subscription)
