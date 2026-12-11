# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier, Lock
from time import sleep
from unittest.mock import patch

from django.conf import settings
from django.contrib.messages.middleware import MessageMiddleware
from django.contrib.sessions.backends.signed_cookies import SessionStore
from django.core.cache import cache
from django.db import connections
from django.http.request import HttpRequest
from django.http.response import HttpResponse
from django.test import RequestFactory, SimpleTestCase, TestCase
from django.test.utils import override_settings

from weblate.accounts.models import AuditLog
from weblate.auth.models import User
from weblate.utils.ratelimit import (
    CacheCounterItem,
    RateLimitBase,
    RateLimitNotify,
    check_rate_limit,
    rate_limit_notify,
    reset_rate_limit,
    revert_rate_limit,
    session_ratelimit_post,
)
from weblate.utils.tests.cache_clock import controlled_cache_clock


class RateLimitTest(SimpleTestCase):
    def get_request(self):
        request = HttpRequest()
        request.META["REMOTE_ADDR"] = "1.2.3.4"
        request.method = "POST"
        request.session = SessionStore()
        request.user = User(username=settings.ANONYMOUS_USER_NAME)

        # Initialize messages storage using fake middleware
        middleware = MessageMiddleware(lambda _request: HttpResponse())
        middleware.process_request(request)

        return request

    def setUp(self) -> None:
        # Ensure no rate limits are there, across combinations used in tests
        request = self.get_request()
        # These combinations are chosen to cover the different test scenarios below:
        # (5, 60): Basic limit test (5 attempts per 60 seconds)
        # (1, 2): Window and lockout tests (1 attempt per 2 seconds)
        # (2, 2): Interval and revert tests (2 attempts per 2 seconds)
        # (1, 1): Post test (1 attempt per 1 second)
        rate_limit_combinations = [
            (5, 60),  # Basic limit
            (1, 2),  # Window/lockout
            (2, 2),  # Interval/revert
            (1, 1),  # Post
        ]
        for attempts, window in rate_limit_combinations:
            with override_settings(
                RATELIMIT_ATTEMPTS=attempts, RATELIMIT_WINDOW=window
            ):
                reset_rate_limit("test", request)

    def test_basic(self) -> None:
        self.assertTrue(check_rate_limit("test", self.get_request()))

    @override_settings(RATELIMIT_ATTEMPTS=5, RATELIMIT_WINDOW=60)
    def test_limit(self) -> None:
        request = self.get_request()
        for _unused in range(5):
            self.assertTrue(check_rate_limit("test", request))

        self.assertFalse(check_rate_limit("test", request))

    @override_settings(RATELIMIT_LOCKOUT=600)
    def test_editor_rate_limits(self) -> None:
        request = self.get_request()
        for scope, attempts in (("machinery", 120), ("translate", 60)):
            with self.subTest(scope=scope), controlled_cache_clock() as advance:
                reset_rate_limit(scope, request)
                self.addCleanup(reset_rate_limit, scope, request)
                for _ in range(attempts):
                    self.assertTrue(check_rate_limit(scope, request))
                advance(59)
                self.assertFalse(check_rate_limit(scope, request))
                advance(60)
                self.assertTrue(check_rate_limit(scope, request))

    @override_settings(RATELIMIT_TRANSLATE_ATTEMPTS=1, RATELIMIT_TRANSLATE_LOCKOUT=90)
    def test_translate_lockout_override(self) -> None:
        request = self.get_request()
        reset_rate_limit("translate", request)
        self.addCleanup(reset_rate_limit, "translate", request)
        with controlled_cache_clock() as advance:
            self.assertTrue(check_rate_limit("translate", request))
            self.assertFalse(check_rate_limit("translate", request))
            advance(60)
            self.assertFalse(check_rate_limit("translate", request))
            advance(90)
            self.assertTrue(check_rate_limit("translate", request))

    @override_settings(RATELIMIT_ATTEMPTS=5, RATELIMIT_WINDOW=60, RATELIMIT_LOCKOUT=60)
    def test_concurrent_limit(self) -> None:
        scope = "concurrent-test"
        request = self.get_request()
        reset_rate_limit(scope, request)
        requests = [self.get_request() for _unused in range(10)]
        barrier = Barrier(len(requests))
        original_get = cache.get

        def synchronized_get(
            key: str, default: object = None, version: int | None = None
        ) -> object:
            value = original_get(key, default, version=version)
            # Synchronize the old check-then-decrement implementation so this
            # test deterministically catches concurrent over-reservation.
            if scope in key:
                barrier.wait(timeout=5)
            return value

        with (
            patch.object(cache, "get", side_effect=synchronized_get),
            ThreadPoolExecutor(max_workers=len(requests)) as executor,
        ):
            results = list(
                executor.map(
                    lambda concurrent_request: check_rate_limit(
                        scope, concurrent_request
                    ),
                    requests,
                )
            )

        self.assertEqual(results.count(True), settings.RATELIMIT_ATTEMPTS)
        self.assertEqual(results.count(False), 5)

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=2, RATELIMIT_LOCKOUT=1)
    def test_window(self) -> None:
        request = self.get_request()
        with controlled_cache_clock() as advance:
            self.assertTrue(check_rate_limit("test", request))
            advance(1)
            self.assertFalse(check_rate_limit("test", request))
            advance(2)
            self.assertTrue(check_rate_limit("test", request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=2, RATELIMIT_LOCKOUT=100)
    def test_lockout(self) -> None:
        request = self.get_request()
        with controlled_cache_clock() as advance:
            self.assertTrue(check_rate_limit("test", request))
            advance(1)
            self.assertFalse(check_rate_limit("test", request))
            advance(2)
            self.assertFalse(check_rate_limit("test", request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=2, RATELIMIT_LOCKOUT=2)
    def test_lockout_log_omits_ip_address(self) -> None:
        request = self.get_request()
        request.META["REMOTE_ADDR"] = "192.0.2.10"
        reset_rate_limit("test", request)
        try:
            self.assertTrue(check_rate_limit("test", request))
            with self.assertLogs("weblate", "INFO") as logs:
                self.assertFalse(check_rate_limit("test", request))
        finally:
            reset_rate_limit("test", request)
        self.assertNotIn("192.0.2.10", "\n".join(logs.output))

    @override_settings(RATELIMIT_ATTEMPTS=2, RATELIMIT_WINDOW=2, RATELIMIT_LOCKOUT=100)
    def test_interval(self) -> None:
        request = self.get_request()
        with controlled_cache_clock() as advance:
            self.assertTrue(check_rate_limit("test", request))
            for _ in range(3):
                advance(1.5)
                self.assertTrue(check_rate_limit("test", request))

    @override_settings(RATELIMIT_ATTEMPTS=2, RATELIMIT_WINDOW=2)
    def test_revert(self) -> None:
        request = self.get_request()
        self.assertTrue(check_rate_limit("test", request))
        self.assertTrue(check_rate_limit("test", request))
        revert_rate_limit("test", request)
        self.assertTrue(check_rate_limit("test", request))
        self.assertFalse(check_rate_limit("test", request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=1, RATELIMIT_LOCKOUT=1)
    def test_post(self) -> None:
        request = self.get_request()

        limiter = session_ratelimit_post("test")(
            # ruff: ignore[unused-lambda-parameter]
            lambda request: "RESPONSE"
        )

        with controlled_cache_clock() as advance:
            self.assertEqual(limiter(request), "RESPONSE")
            self.assertEqual(limiter(request).url, "/accounts/login/")
            self.assertEqual(limiter(self.get_request()).url, "/accounts/login/")
            advance(1)
            self.assertEqual(limiter(self.get_request()), "RESPONSE")


class RateLimitUserTest(RateLimitTest):
    def get_request(self):
        request = super().get_request()
        request.user = User()
        return request


class CacheCounterItemTest(SimpleTestCase):
    def test_decrement_recreates_missing_counter(self) -> None:
        item = CacheCounterItem("missing-counter-test", 5, 60)
        cache.delete(item.cache_key)

        self.assertEqual(item.decrement(), 5)

    def test_memcached_saturated_counter_is_rejected(self) -> None:
        limiter = RateLimitBase("memcached-saturation-test", [(1, 60)])

        with patch.object(cache, "decr", side_effect=[1, 0, 0]):
            self.assertFalse(limiter.is_limit_exceeded()[0])
            self.assertTrue(limiter.is_limit_exceeded()[0])
            self.assertTrue(limiter.is_limit_exceeded()[0])

    def test_rejected_reservation_is_not_rolled_back(self) -> None:
        limiter = RateLimitBase("rejected-reservation-test", [(1, 60)])

        with (
            patch.object(CacheCounterItem, "decrement", return_value=0),
            patch.object(CacheCounterItem, "increment") as increment,
        ):
            self.assertTrue(limiter.is_limit_exceeded()[0])

        increment.assert_not_called()


@override_settings(
    RATELIMIT_TRANSLATE_ATTEMPTS=1,
    RATELIMIT_COMMENT_ATTEMPTS=1,
    RATELIMIT_SEARCH_ATTEMPTS=1,
)
class RateLimitAuditTest(TestCase):
    def setUp(self) -> None:
        self.user = User.objects.create(username="rate-limit-user")

    def get_request(self, path: str = "/translate/example/?q=secret"):
        request = RequestFactory().post(
            path,
            HTTP_USER_AGENT=(
                "Mozilla/5.0 (X11; Linux x86_64) "
                "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0"
            ),
            REMOTE_ADDR="1.2.3.4",
        )
        request.user = self.user
        return request

    def trigger_lockout(self, scope: str, request) -> None:
        reset_rate_limit(scope, request)
        self.assertTrue(check_rate_limit(scope, request))
        self.assertFalse(check_rate_limit(scope, request))

    def test_authenticated_lockout_audit(self) -> None:
        request = self.get_request()

        self.trigger_lockout("translate", request)

        audit = AuditLog.objects.get(user=self.user, activity="rate-limit")
        self.assertEqual(
            audit.params,
            {"scope": "translate", "path": "/translate/example/"},
        )
        self.assertEqual(audit.address, "1.2.3.4")
        self.assertTrue(audit.user_agent)
        self.assertEqual(
            str(audit.get_message()),
            (
                "Rate limit exceeded for <code>translate</code> at "
                "<code>/translate/example/</code>."
            ),
        )

    def test_audit_once_per_scope_and_lockout(self) -> None:
        request = self.get_request()
        self.trigger_lockout("translate", request)

        self.assertFalse(check_rate_limit("translate", request))
        self.assertEqual(
            AuditLog.objects.filter(user=self.user, activity="rate-limit").count(),
            1,
        )

        self.trigger_lockout("comment", request)
        self.assertEqual(
            AuditLog.objects.filter(user=self.user, activity="rate-limit").count(),
            2,
        )

    def test_reset_allows_new_audit(self) -> None:
        request = self.get_request()
        self.trigger_lockout("translate", request)

        self.trigger_lockout("translate", request)

        self.assertEqual(
            AuditLog.objects.filter(user=self.user, activity="rate-limit").count(),
            2,
        )

    def test_anonymous_lockout_not_audited(self) -> None:
        request = self.get_request()
        request.user = User(username=settings.ANONYMOUS_USER_NAME)

        self.trigger_lockout("search", request)

        self.assertFalse(AuditLog.objects.filter(activity="rate-limit").exists())


class NotifyRateLimitTest(TestCase):
    @override_settings(RATELIMIT_NOTIFICATION_LIMITS=[(2, 60), (5, 60)])
    def test_allows_until_smallest_bucket(self) -> None:
        address = "mlrl-allow@example.com"

        # First two pass
        blocked, _ = rate_limit_notify(address)
        self.assertFalse(blocked)
        blocked, _ = rate_limit_notify(address)
        self.assertFalse(blocked)

        # Third is blocked due to the smallest bucket
        blocked, reason = rate_limit_notify(address)
        self.assertTrue(blocked)
        self.assertIn("2/60s", reason)

    @override_settings(RATELIMIT_NOTIFICATION_LIMITS=[(1, 60)])
    def test_separate_keys_are_independent(self) -> None:
        key_a = "mlrl-A@example.com"
        key_b = "mlrl-B@example.com"

        # A: first allowed, second blocked
        self.assertFalse(rate_limit_notify(key_a)[0])
        self.assertTrue(rate_limit_notify(key_a)[0])

        # B: still allowed independently
        self.assertFalse(rate_limit_notify(key_b)[0])

    @override_settings(RATELIMIT_NOTIFICATION_LIMITS=[(3, 60)])
    def test_reservations_are_serialized(self) -> None:
        state_lock = Lock()
        active = 0
        peak = 0

        def tracked_reservation(_limiter: RateLimitBase) -> tuple[bool, str]:
            nonlocal active, peak
            with state_lock:
                active += 1
                peak = max(peak, active)
            sleep(0.05)
            with state_lock:
                active -= 1
            return False, ""

        def reserve(_index: int) -> None:
            try:
                rate_limit_notify("serialized-notify@example.com")
            finally:
                connections.close_all()

        with (
            patch.object(RateLimitBase, "is_limit_exceeded", tracked_reservation),
            ThreadPoolExecutor(max_workers=4) as executor,
        ):
            list(executor.map(reserve, range(4)))

        self.assertEqual(peak, 1)


class NotifyRateLimitBehaviorTest(TestCase):
    def test_notify_revert_allows_one_more_then_blocks(self) -> None:
        limits = [(2, 60)]
        limiter = RateLimitNotify("mlrl-revert", limits)

        # Consume two allowed requests
        blocked, _ = limiter.is_limit_exceeded()
        self.assertFalse(blocked)
        blocked, _ = limiter.is_limit_exceeded()
        self.assertFalse(blocked)

        # Third should be blocked
        blocked, _ = limiter.is_limit_exceeded()
        self.assertTrue(blocked)

        # Revert once to add a single credit back
        limiter.revert()

        # One more should pass, then block again
        blocked, _ = limiter.is_limit_exceeded()
        self.assertFalse(blocked)
        blocked, _ = limiter.is_limit_exceeded()
        self.assertTrue(blocked)


class RateLimitHttpBehaviorTest(SimpleTestCase):
    def get_request(self):
        request = HttpRequest()
        request.META["REMOTE_ADDR"] = "5.6.7.8"
        request.method = "POST"
        request.session = SessionStore()

        # Mock messages middleware initialization
        middleware = MessageMiddleware(lambda _request: HttpResponse())
        middleware.process_request(request)

        request.user = User(username=settings.ANONYMOUS_USER_NAME)
        return request

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=60)
    def test_reset_rate_limit_clears_block(self) -> None:
        scope = "reset-case"
        request = self.get_request()
        self.assertTrue(check_rate_limit(scope, request))
        self.assertFalse(check_rate_limit(scope, request))
        reset_rate_limit(scope, request)
        self.assertTrue(check_rate_limit(scope, request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=60)
    def test_revert_rate_limit_adds_exactly_one_credit(self) -> None:
        scope = "revert-case-one"
        request = self.get_request()
        self.assertTrue(check_rate_limit(scope, request))
        revert_rate_limit(scope, request)
        self.assertTrue(check_rate_limit(scope, request))
        self.assertFalse(check_rate_limit(scope, request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=60)
    def test_login_scope_uses_address_for_signed_in_users(self) -> None:
        request = self.get_request()
        request.META["REMOTE_ADDR"] = "5.6.7.11"
        request.user = User(pk=101, username="first")
        self.assertTrue(check_rate_limit("login", request))
        request.user = User(pk=102, username="second")
        with patch.object(AuditLog.objects, "create"):
            self.assertFalse(check_rate_limit("login", request))
        reset_rate_limit("login", request)

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=60)
    def test_superuser_revert_does_not_add_credit(self) -> None:
        request = self.get_request()
        request.META["REMOTE_ADDR"] = "5.6.7.12"
        request.user = User(pk=103, username="admin", is_superuser=True)
        self.assertTrue(check_rate_limit("login", request))
        revert_rate_limit("login", request)
        request.user = User(pk=104, username="member")
        self.assertTrue(check_rate_limit("login", request))
        with patch.object(AuditLog.objects, "create"):
            self.assertFalse(check_rate_limit("login", request))
        reset_rate_limit("login", request)

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=2)
    def test_superuser_bypass(self) -> None:
        scope = "superuser-bypass"
        request = self.get_request()
        user = User()
        user.is_superuser = True
        request.user = user
        for _ in range(5):
            self.assertTrue(check_rate_limit(scope, request))

    @override_settings(RATELIMIT_ATTEMPTS=1, RATELIMIT_WINDOW=2, RATELIMIT_LOCKOUT=100)
    def test_lockout_keeps_blocked_without_time_advance(self) -> None:
        scope = "lockout-immediate"
        request = self.get_request()
        self.assertTrue(check_rate_limit(scope, request))
        self.assertFalse(check_rate_limit(scope, request))
        # Immediate subsequent call should still be blocked due to lockout
        self.assertFalse(check_rate_limit(scope, request))
