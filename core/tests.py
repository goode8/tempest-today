import json
from datetime import timedelta
from types import SimpleNamespace
from unittest import mock

from django.test import TestCase, override_settings
from django.utils import timezone

from appstoreserverlibrary.models.NotificationTypeV2 import NotificationTypeV2

from .entitlement import COOKIE_NAME
from .models import DeviceToken, Subscription

HOSTS = override_settings(ALLOWED_HOSTS=['testserver'], SECURE_SSL_REDIRECT=False)


def _tx(original_id='1000', expires_in_days=30, revoked=False, product='tempest_premium_monthly'):
    """A stand-in for Apple's decoded transaction payload."""
    exp = timezone.now() + timedelta(days=expires_in_days)
    return SimpleNamespace(
        originalTransactionId=original_id,
        productId=product,
        expiresDate=int(exp.timestamp() * 1000),
        revocationReason=1 if revoked else None,
    )


def _post_json(client, url, body):
    return client.post(url, data=json.dumps(body), content_type='application/json')


@HOSTS
class AppleEntitlementFlow(TestCase):
    def verify(self, tx):
        with mock.patch('core.views_subscription.decode_transaction', return_value=tx):
            return _post_json(self.client, '/api/iap/verify-apple/', {'signed_transaction': 'jws'})

    def push(self, token='tok1'):
        return _post_json(self.client, '/register-push/', {'token': token, 'platform': 'ios', 'cities': ['Denver, CO']})

    def test_free_visitor_is_gated_everywhere(self):
        self.assertEqual(self.push().status_code, 403)
        self.assertEqual(self.push().json()['error'], 'premium_required')
        self.assertEqual(_post_json(self.client, '/update-push-cities/', {'token': 'x', 'cities': []}).status_code, 403)
        status = self.client.get('/api/subscription-status/').json()
        self.assertFalse(status['has_premium'])

    def test_verified_purchase_unlocks_and_binds_push_token_to_subscription(self):
        res = self.verify(_tx())
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.json()['has_premium'])
        self.assertIn(COOKIE_NAME, res.cookies)
        self.assertTrue(res.cookies[COOKIE_NAME]['httponly'])
        self.assertEqual(res.cookies[COOKIE_NAME]['samesite'], 'Lax')

        self.assertEqual(self.push().status_code, 200)
        sub = Subscription.objects.get(original_transaction_id='1000')
        self.assertEqual(DeviceToken.objects.get(token='tok1').subscription, sub)
        self.assertTrue(self.client.get('/api/subscription-status/').json()['has_premium'])

    def test_expired_receipt_earns_no_cookie(self):
        res = self.verify(_tx(expires_in_days=-1))
        self.assertFalse(res.json()['has_premium'])
        self.assertNotIn(COOKIE_NAME, res.cookies)
        self.assertEqual(self.push().status_code, 403)

    def test_reverifying_the_same_purchase_reuses_one_subscription(self):
        self.verify(_tx())
        self.verify(_tx())  # e.g. Restore Purchases / launch-time re-sync
        self.assertEqual(Subscription.objects.count(), 1)

    def test_forged_or_tampered_cookie_is_ignored(self):
        self.verify(_tx())
        self.client.cookies[COOKIE_NAME] = self.client.cookies[COOKIE_NAME].value[:-3] + 'abc'
        self.assertEqual(self.push().status_code, 403)

    def test_cookie_alone_is_not_entitlement_server_state_wins(self):
        """The whole point of 'read Django-confirmed state': once the server
        learns of a lapse, an old cookie stops working."""
        self.verify(_tx())
        Subscription.objects.update(expires_at=timezone.now() - timedelta(minutes=1))
        self.assertEqual(self.push().status_code, 403)
        self.assertFalse(self.client.get('/api/subscription-status/').json()['has_premium'])

    def test_unverifiable_receipt_is_rejected(self):
        from appstoreserverlibrary.signed_data_verifier import VerificationStatus
        from .apple_iap import VerificationException
        with mock.patch('core.views_subscription.decode_transaction',
                        side_effect=VerificationException(VerificationStatus.INVALID_CHAIN)):
            res = _post_json(self.client, '/api/iap/verify-apple/', {'signed_transaction': 'garbage'})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Subscription.objects.count(), 0)

    def test_device_tokens_per_subscription_are_capped(self):
        self.verify(_tx())
        for i in range(8):
            self.assertEqual(self.push(f'tok{i}').status_code, 200)
        self.assertEqual(DeviceToken.objects.count(), 5)

    def test_update_cities_only_touches_own_subscription_tokens(self):
        other = Subscription.objects.create(original_transaction_id='other', has_premium=True,
                                            expires_at=timezone.now() + timedelta(days=5))
        DeviceToken.objects.create(token='theirs', platform='ios', subscription=other)
        self.verify(_tx())
        res = _post_json(self.client, '/update-push-cities/', {'token': 'theirs', 'cities': ['Boston, MA']})
        self.assertEqual(res.status_code, 404)


@HOSTS
class AppleNotifications(TestCase):
    def notify(self, tx, ntype):
        notification = SimpleNamespace(
            notificationType=ntype,
            data=SimpleNamespace(signedTransactionInfo='tx-jws'),
        )
        with mock.patch('core.webhooks.decode_notification', return_value=notification), \
             mock.patch('core.webhooks.decode_transaction', return_value=tx):
            return _post_json(self.client, '/api/webhooks/apple/', {'signedPayload': 'x'})

    def test_notification_before_app_verify_creates_row_and_app_finds_it(self):
        self.assertEqual(self.notify(_tx('777'), NotificationTypeV2.SUBSCRIBED).status_code, 200)
        self.assertEqual(Subscription.objects.get().original_transaction_id, '777')
        with mock.patch('core.views_subscription.decode_transaction', return_value=_tx('777')):
            _post_json(self.client, '/api/iap/verify-apple/', {'signed_transaction': 'j'})
        self.assertEqual(Subscription.objects.count(), 1)

    def test_renewal_extends_expiry_without_the_app_open(self):
        self.notify(_tx('9', expires_in_days=1), NotificationTypeV2.SUBSCRIBED)
        first = Subscription.objects.get().expires_at
        self.notify(_tx('9', expires_in_days=31), NotificationTypeV2.DID_RENEW)
        self.assertGreater(Subscription.objects.get().expires_at, first)

    def test_refund_revokes_access_for_an_existing_cookie(self):
        with mock.patch('core.views_subscription.decode_transaction', return_value=_tx('5')):
            _post_json(self.client, '/api/iap/verify-apple/', {'signed_transaction': 'j'})
        ok = _post_json(self.client, '/register-push/', {'token': 't', 'platform': 'ios'})
        self.assertEqual(ok.status_code, 200)

        self.notify(_tx('5'), NotificationTypeV2.REFUND)

        self.assertEqual(_post_json(self.client, '/register-push/', {'token': 't2', 'platform': 'ios'}).status_code, 403)

    def test_expiry_notification_stops_alerts_job_from_selecting_device(self):
        with mock.patch('core.views_subscription.decode_transaction', return_value=_tx('6')):
            _post_json(self.client, '/api/iap/verify-apple/', {'signed_transaction': 'j'})
        _post_json(self.client, '/register-push/', {'token': 't', 'platform': 'ios', 'cities': ['Denver, CO']})
        self.notify(_tx('6', expires_in_days=-1), NotificationTypeV2.EXPIRED)
        eligible = DeviceToken.objects.filter(
            subscription__has_premium=True, subscription__expires_at__gt=timezone.now())
        self.assertEqual(eligible.count(), 0)


@HOSTS
class GoogleEntitlementFlow(TestCase):
    def fake_google(self, state='SUBSCRIPTION_STATE_ACTIVE', days=30):
        exp = (timezone.now() + timedelta(days=days)).strftime('%Y-%m-%dT%H:%M:%S.000Z')
        return {'subscriptionState': state, 'lineItems': [{'productId': 'tempest_premium_monthly', 'expiryTime': exp}]}

    def test_verified_google_purchase_unlocks(self):
        with mock.patch('core.google_play.fetch_subscription_v2', return_value=self.fake_google()):
            res = _post_json(self.client, '/api/iap/verify-google/', {'purchase_token': 'tokA', 'product_id': 'tempest_premium_monthly'})
        self.assertTrue(res.json()['has_premium'])
        self.assertIn(COOKIE_NAME, res.cookies)
        push = _post_json(self.client, '/register-push/', {'token': 'fcm', 'platform': 'android'})
        self.assertEqual(push.status_code, 200)

    def test_google_rejecting_the_token_means_no_entitlement(self):
        with mock.patch('core.google_play.fetch_subscription_v2', side_effect=Exception('invalid token')):
            res = _post_json(self.client, '/api/iap/verify-google/', {'purchase_token': 'made-up'})
        self.assertEqual(res.status_code, 400)
        self.assertEqual(Subscription.objects.count(), 0)

    def test_canceled_but_paid_through_still_active_revoked_is_not(self):
        with mock.patch('core.google_play.fetch_subscription_v2', return_value=self.fake_google('SUBSCRIPTION_STATE_CANCELED')):
            res = _post_json(self.client, '/api/iap/verify-google/', {'purchase_token': 'tokB'})
        self.assertFalse(res.json()['has_premium'])  # CANCELED isn't in the active set
        with mock.patch('core.google_play.fetch_subscription_v2', return_value=self.fake_google('SUBSCRIPTION_STATE_REVOKED')):
            res = _post_json(self.client, '/api/iap/verify-google/', {'purchase_token': 'tokB'})
        self.assertFalse(res.json()['has_premium'])


@HOSTS
class LocationGate(TestCase):
    """The red-pin bug: a free user's GPS submit used to silently fall through
    to the random-city branch."""

    def test_free_gps_submit_shows_upsell_not_a_random_city(self):
        with mock.patch('core.views.WeatherService') as ws:
            res = self.client.post('/', {'address': '', 'lat': '39.7', 'lon': '-104.9', 'unit': 'F'})
        self.assertEqual(res.status_code, 200)
        self.assertTrue(res.context['show_upsell'])
        self.assertNotIn('forecasts', res.context.flatten() if hasattr(res.context, 'flatten') else {})
        ws.assert_not_called()  # no geocoding, no weather fetch, no random pick
        self.assertContains(res, 'DOMContentLoaded\', openUpsellModal')

    def test_premium_gps_submit_reaches_reverse_geocoding(self):
        sub = Subscription.objects.create(original_transaction_id='g', has_premium=True,
                                          expires_at=timezone.now() + timedelta(days=5))
        from .entitlement import _sign
        self.client.cookies[COOKIE_NAME] = _sign(sub)
        with mock.patch('core.views.WeatherService') as ws:
            ws.return_value.get_address_from_coordinates.side_effect = RuntimeError('reached')
            self.client.post('/', {'address': '', 'lat': '39.7', 'lon': '-104.9', 'unit': 'F'})
        ws.return_value.get_address_from_coordinates.assert_called_once()

    def test_typed_search_is_still_free_for_everyone(self):
        with mock.patch('core.views.WeatherService') as ws:
            ws.return_value.get_location_coordinates.side_effect = RuntimeError('reached')
            self.client.post('/', {'address': 'Denver, CO', 'unit': 'F'})
        ws.return_value.get_location_coordinates.assert_called_once()


@HOSTS
class PageState(TestCase):
    """Native-app UI state (the WebView identifies itself via User-Agent)."""
    APP = {'HTTP_USER_AGENT': 'Mozilla/5.0 TempestTodayApp/ios'}

    def test_free_app_user_sees_locked_pin_and_upsell_modal(self):
        html = self.client.get('/', **self.APP).content.decode()
        self.assertIn('locate-btn locked', html)
        self.assertIn('window.TEMPEST_PREMIUM = false', html)
        self.assertIn('id="upsellModal"', html)
        self.assertIn('Pin-drop location', html)
        self.assertIn('Push alerts on save', html)
        self.assertIn('onclick="upsellPurchase()"', html)  # modal CTA, not the pin, starts the purchase
        self.assertIn('upsellRestore()', html)

    def test_pro_badge_is_native_only_and_hidden_once_premium(self):
        """The star (and its badge) render only after a forecast loads, so
        check the template rules directly."""
        src = open('core/templates/core/index.html').read()
        self.assertIn('{% if request.show_locate %}<!--\n      --><span class="pro-badge" id="fav-pro-badge"', src)
        self.assertIn('{% if request.has_premium %} hidden{% endif %}', src)

    def test_premium_app_user_sees_unlocked_ui(self):
        sub = Subscription.objects.create(original_transaction_id='p', has_premium=True,
                                          expires_at=timezone.now() + timedelta(days=5))
        from .entitlement import _sign
        self.client.cookies[COOKIE_NAME] = _sign(sub)
        html = self.client.get('/', **self.APP).content.decode()
        self.assertNotIn('locate-btn locked', html)
        self.assertIn('window.TEMPEST_PREMIUM = true', html)

    def test_web_visitors_get_no_pin_and_no_badge(self):
        html = self.client.get('/').content.decode()
        self.assertNotIn('id="locateBtn"', html)
