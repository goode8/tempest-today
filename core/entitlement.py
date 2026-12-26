"""
core/entitlement.py

There are no user accounts. A device proves it owns a subscription by sending
the store receipt to /api/iap/verify-*/, and Django answers with a signed
cookie naming the Subscription row. Every later request that carries the cookie
is checked against that row, which the store notifications keep current — the
cookie only says *which* subscription, never *whether it's active*.

The cookie lives in the app's WebView (where the pin, favorites and push
registration all run). The native shell silently re-sends its store receipt on
every launch, so a cleared cookie or expired subscription heals itself.
"""

from django.conf import settings
from django.core import signing

from .models import Subscription

COOKIE_NAME = 'tt_ent'
SALT = 'tempest.entitlement.v1'
MAX_AGE = 60 * 60 * 24 * 365  # 1 year, refreshed on every native re-verify


def _sign(subscription):
    return signing.dumps({'sid': subscription.pk}, salt=SALT)


def issue_cookie(response, subscription):
    response.set_cookie(
        COOKIE_NAME,
        _sign(subscription),
        max_age=MAX_AGE,
        httponly=True,
        secure=not settings.DEBUG,
        samesite='Lax',
    )
    return response


def clear_cookie(response):
    response.delete_cookie(COOKIE_NAME, samesite='Lax')
    return response


def get_subscription(request):
    """The Subscription this request's cookie points at (active or not), or
    None if there's no valid cookie."""
    raw = request.COOKIES.get(COOKIE_NAME)
    if not raw:
        return None
    try:
        sid = signing.loads(raw, salt=SALT, max_age=MAX_AGE)['sid']
    except (signing.BadSignature, KeyError):
        return None
    return Subscription.objects.filter(pk=sid).first()
