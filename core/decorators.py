from functools import wraps

from django.http import JsonResponse


def premium_required(view_func):
    """Reject the request unless its entitlement cookie points at an active
    subscription. This is the real gate — it applies no matter what the app's
    UI showed, so a tampered client gets nothing."""
    @wraps(view_func)
    def wrapped(request, *args, **kwargs):
        if not request.has_premium:
            return JsonResponse({'ok': False, 'error': 'premium_required'}, status=403)
        return view_func(request, *args, **kwargs)
    return wrapped
