from django.db import models
from django.utils import timezone


class DeviceToken(models.Model):
    PLATFORM_CHOICES = [('android', 'Android'), ('ios', 'iOS')]

    # Nullable: rows registered before premium-gating existed have no owner.
    # They're skipped by check_and_send_alerts until that install re-registers
    # under an active subscription.
    subscription = models.ForeignKey(
        'Subscription', null=True, blank=True,
        on_delete=models.CASCADE, related_name='device_tokens',
    )
    token    = models.CharField(max_length=512, unique=True)
    platform = models.CharField(max_length=10, choices=PLATFORM_CHOICES)
    city_1   = models.CharField(max_length=200, blank=True)
    city_2   = models.CharField(max_length=200, blank=True)
    city_3   = models.CharField(max_length=200, blank=True)
    last_alert_state = models.TextField(default='{}')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    def cities(self):
        return [c for c in [self.city_1, self.city_2, self.city_3] if c]

    def __str__(self):
        cities = ', '.join(self.cities()) or 'no cities'
        return f"{self.platform}: {self.token[:20]}… ({cities})"


class SearchLog(models.Model):
    query       = models.CharField(max_length=200, unique=True)  # what they typed
    region      = models.CharField(max_length=200, blank=True, null=True)  # resolved city/state
    count       = models.PositiveIntegerField(default=1)
    last_searched = models.DateTimeField(auto_now=True)
    is_random   = models.BooleanField(default=False)  # whether it was a random search
    class Meta:
        ordering = ['-count']

    def __str__(self):
        return f"{'🎲' if self.is_random else '🔍'} {self.query} → {self.region} ({self.count}x)"


class Subscription(models.Model):
    """One row per store purchase (an Apple originalTransactionId or a Google
    purchaseToken). There are no user accounts: the purchase itself is the
    identity. The app proves it holds an entitlement by sending the store's
    receipt to the verify endpoints, which return a signed cookie (see
    core/entitlement.py). Store notifications keep this row current.
    """
    PLATFORM_CHOICES = [('ios', 'iOS'), ('android', 'Android'), ('none', 'None')]

    has_premium = models.BooleanField(default=False)
    platform = models.CharField(max_length=10, choices=PLATFORM_CHOICES, default='none')
    product_id = models.CharField(max_length=200, blank=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    # Reconciliation keys. Nullable+unique so a row only needs the one that
    # applies to its platform.
    original_transaction_id = models.CharField(max_length=200, blank=True, null=True, unique=True)  # Apple
    purchase_token = models.CharField(max_length=1000, blank=True, null=True, unique=True)  # Google

    last_notification_type = models.CharField(max_length=50, blank=True)
    created_at = models.DateTimeField(default=timezone.now)
    updated_at = models.DateTimeField(auto_now=True)

    def is_active(self):
        return bool(self.has_premium and self.expires_at and self.expires_at > timezone.now())

    def __str__(self):
        return f"{self.platform} #{self.pk}: {'premium' if self.is_active() else 'free'}"
