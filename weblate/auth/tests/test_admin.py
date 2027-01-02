# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import time
from types import SimpleNamespace
from urllib.parse import urlparse

from django.conf import settings
from django.contrib import admin
from django.contrib.admin.helpers import ACTION_CHECKBOX_NAME
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import PermissionDenied
from django.test import Client, RequestFactory, TestCase, override_settings
from django.urls import reverse
from django_otp.plugins.otp_totp.models import TOTPDevice

from weblate.accounts.models import TeamAuditLog, UserSession
from weblate.accounts.utils import SESSION_SENSITIVE_FACTOR_GRANT, remove_user
from weblate.auth.admin import WeblateGroupAdmin, WeblateUserAdmin
from weblate.auth.data import INTERNAL_BOT, PROJECT_BOT
from weblate.auth.forms import UserEditForm
from weblate.auth.models import Group, TeamMembership, User
from weblate.lang.models import Language
from weblate.utils.views import get_form_data
from weblate.workspaces.models import Workspace


class WeblateUserAdminTest(TestCase):
    def setUp(self) -> None:
        self.factory = RequestFactory()
        self.site = AdminSite()
        self.user_admin = WeblateUserAdmin(User, self.site)
        self.actor = User.objects.create_user("admin", "admin@example.com", "x")
        self.actor.is_superuser = True
        self.actor.save(update_fields=["is_superuser"])
        self.target = User.objects.create_user("target", "target@example.com", "x")
        self.users_group = Group.objects.get(name="Users")
        self.viewers_group = Group.objects.get(name="Viewers")
        self.target.groups.set([self.users_group])

    def grant_admin_verification(self) -> None:
        session = self.client.session
        session[SESSION_SENSITIVE_FACTOR_GRANT] = {
            "user": self.actor.pk,
            "hash": self.actor.get_session_auth_hash(),
            "time": int(time.time()),
        }
        session.save()

    def test_entire_admin_requires_recent_verification(self) -> None:
        self.client.force_login(self.actor)
        device = TOTPDevice.objects.create(
            user=self.target, name="Admin device", confirmed=True
        )
        config_url = reverse(
            "admin:otp_totp_totpdevice_config", kwargs={"pk": device.pk}
        )
        urls = (
            reverse("admin:index"),
            reverse("admin:authtoken_tokenproxy_changelist"),
            reverse("admin:otp_static_staticdevice_add"),
            reverse("admin:otp_totp_totpdevice_add"),
            config_url,
            reverse("admin:weblate_auth_user_change", args=[self.target.pk]),
        )
        for url in urls:
            with self.subTest(url=url):
                response = self.client.get(url)
                self.assertEqual(
                    urlparse(response["Location"]).path, reverse("first-factor-verify")
                )
        response = self.client.post(urls[2], {})
        self.assertEqual(
            urlparse(response["Location"]).path, reverse("first-factor-verify")
        )
        csrf_client = Client(enforce_csrf_checks=True)
        csrf_client.force_login(self.actor)
        self.assertEqual(csrf_client.post(urls[2], {}).status_code, 403)

        self.grant_admin_verification()
        for url in urls:
            if url == config_url:
                # The third-party view omits a title required by strict tests.
                continue
            with self.subTest(verified_url=url):
                self.assertEqual(self.client.get(url).status_code, 200)

        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        self.assertEqual(self.client.post(reverse("admin:logout")).status_code, 200)
        self.assertNotIn("_auth_user_id", self.client.session)
        self.client.force_login(self.target)
        self.assertEqual(
            urlparse(self.client.get(reverse("admin:index"))["Location"]).path,
            reverse("admin:login"),
        )

    def test_group_display_uses_prefetch(self) -> None:
        request = self.factory.get("/")
        request.user = self.actor
        with self.assertNumQueries(2):
            users = list(self.user_admin.get_queryset(request).order_by("pk"))
            names = {user.pk: self.user_admin.user_groups(user) for user in users}
        self.assertEqual(names[self.target.pk], self.users_group.name)
        self.target.groups.add(self.viewers_group)
        with self.assertNumQueries(2):
            users = list(self.user_admin.get_queryset(request).order_by("pk"))
            names = {user.pk: self.user_admin.user_groups(user) for user in users}
        self.assertIn(self.viewers_group.name, names[self.target.pk])

    def test_search_defining_workspace(self) -> None:
        workspace = Workspace.objects.create(name="Distinct workspace")
        group = Group.objects.create(
            name="Scoped translators", defining_workspace=workspace
        )
        self.target.groups.add(group)
        request = self.factory.get("/")
        request.user = self.actor
        for term in (workspace.name, group.name):
            with self.subTest(term=term):
                queryset, duplicates = self.user_admin.get_search_results(
                    request, self.user_admin.get_queryset(request), term
                )
                if duplicates:
                    queryset = queryset.distinct()
                self.assertEqual(list(queryset), [self.target])
        group_admin = WeblateGroupAdmin(Group, self.site)
        for term in (workspace.name,):
            queryset, _duplicates = group_admin.get_search_results(
                request, group_admin.get_queryset(request), term
            )
            self.assertCountEqual(queryset, workspace.defined_groups.all())

    def test_team_admin_preserves_autocomplete_selection(self) -> None:
        group = Group.objects.create(name="Autocomplete team")
        group.admins.add(self.target)
        request = self.factory.get("/")
        request.user = self.actor
        group_admin = WeblateGroupAdmin(Group, admin.site)
        form_class = group_admin.get_form(request, obj=group)
        form = form_class(instance=group)
        # Initial rendering includes existing selections without enumerating users.
        html = str(form["admins"])
        self.assertIn(f'value="{self.target.pk}" selected', html)
        self.assertNotIn(f'<option value="{self.actor.pk}"', html)
        form = form_class(
            data={
                "name": group.name,
                "project_selection": group.project_selection,
                "language_selection": group.language_selection,
                "admins": [self.target.pk, self.actor.pk],
            },
            instance=group,
        )
        self.assertTrue(form.is_valid(), form.errors)
        form.save()
        self.assertCountEqual(group.admins.all(), [self.target, self.actor])

    def test_protected_user_permissions(self) -> None:
        request = self.factory.post("/")
        request.user = self.actor
        anonymous = User.objects.get(username=settings.ANONYMOUS_USER_NAME)
        protected_bot = User.objects.create(
            username="addon:test",
            full_name="Addon Bot",
            email="addon-test@example.org",
            is_bot=True,
            is_active=False,
            kind=INTERNAL_BOT,
        )

        for protected_user in (anonymous, protected_bot):
            with self.subTest(username=protected_user.username):
                self.assertEqual(self.user_admin.action_checkbox(protected_user), "")
                self.assertFalse(
                    self.user_admin.has_change_permission(request, protected_user)
                )
                self.assertFalse(
                    self.user_admin.has_delete_permission(request, protected_user)
                )
                with self.assertRaises(PermissionDenied):
                    self.user_admin.save_model(
                        request,
                        protected_user,
                        SimpleNamespace(instance=protected_user),
                        change=True,
                    )
                with self.assertRaises(PermissionDenied):
                    self.user_admin.delete_model(request, protected_user)

    def test_project_token_permissions(self) -> None:
        request = self.factory.post("/")
        request.user = self.actor
        project_token = User.objects.create(
            username="bot-test-token",
            full_name="Project Token",
            email="bot-test-token@example.org",
            is_bot=True,
            is_active=False,
        )

        self.assertNotEqual(self.user_admin.action_checkbox(project_token), "")
        self.assertTrue(self.user_admin.has_change_permission(request, project_token))
        self.assertTrue(self.user_admin.has_delete_permission(request, project_token))

    @override_settings(INACTIVE_ACCOUNT_EXPIRY=0)
    def test_manually_anonymized_account_is_read_only(self) -> None:
        remove_user(self.target, None, actor=self.actor)
        self.client.force_login(self.actor)
        self.grant_admin_verification()
        change_url = reverse("admin:weblate_auth_user_change", args=[self.target.pk])
        response = self.client.get(change_url)
        self.assertEqual(response.status_code, 200)
        self.assertFalse(response.context["has_change_permission"])
        self.assertEqual(
            self.client.post(change_url, {"email": "restored@example.org"}).status_code,
            403,
        )
        password_url = reverse("admin:auth_user_password_change", args=[self.target.pk])
        self.assertEqual(
            self.client.post(
                password_url, {"password1": "restored", "password2": "restored"}
            ).status_code,
            403,
        )
        self.target.refresh_from_db()
        self.assertTrue(self.target.is_anonymized)
        self.assertFalse(self.target.has_usable_password())

    def test_bulk_user_actions_exclude_acting_bot(self) -> None:
        self.actor.is_bot = True
        self.actor.full_name = "Bulk test actor"
        self.actor.save(update_fields=["is_bot", "full_name"])
        self.target.full_name = "Bulk test target"
        self.target.save(update_fields=["full_name"])
        self.client.force_login(self.actor)
        self.grant_admin_verification()
        url = reverse("admin:weblate_auth_user_changelist", query={"q": "Bulk test"})
        response = self.client.get(url)
        self.assertContains(
            response, self.user_admin.action_checkbox(self.target), html=True
        )
        self.assertNotContains(
            response,
            admin.ModelAdmin.action_checkbox(self.user_admin, self.actor),
            html=True,
        )

        response = self.client.post(
            url,
            {
                "action": "delete_selected",
                "index": "0",
                "select_across": "1",
                ACTION_CHECKBOX_NAME: self.target.pk,
            },
        )
        self.assertEqual(response.status_code, 200)
        self.assertEqual(list(response.context["queryset"]), [self.target])

    def test_user_admin_writes_require_recent_verification(self) -> None:
        self.client.force_login(self.actor)
        self.grant_admin_verification()
        change_url = reverse("admin:weblate_auth_user_change", args=[self.target.pk])
        password_url = reverse("admin:auth_user_password_change", args=[self.target.pk])
        delete_url = reverse("admin:weblate_auth_user_delete", args=[self.target.pk])
        context = self.client.get(change_url).context
        change_data = get_form_data(context["adminform"].form.initial)
        for inline in context["inline_admin_formsets"]:
            for form in (inline.formset.management_form, *inline.formset.initial_forms):
                change_data.update(
                    get_form_data({field.html_name: field.value() for field in form})
                )
        changed_email = "updated@example.com"
        original_email = self.target.email
        change_data.update(
            email=changed_email,
            full_name="Target User",
            date_joined_0=self.target.date_joined.date().isoformat(),
            date_joined_1=self.target.date_joined.strftime("%H:%M:%S"),
            _save="Save",
        )
        session = self.client.session
        session.pop(SESSION_SENSITIVE_FACTOR_GRANT)
        session.save()
        new_password = "new-admin-verified-password"
        password_data = {
            "password1": new_password,
            "password2": new_password,
            "usable_password": "true",
        }
        for url, data in (
            (change_url, change_data),
            (delete_url, {"post": "yes"}),
            (password_url, password_data),
        ):
            with self.subTest(url=url):
                response = self.client.post(url, data)
                self.assertEqual(
                    urlparse(response["Location"]).path, reverse("first-factor-verify")
                )
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, original_email)
        self.assertTrue(self.target.check_password("x"))

        self.client.post(
            reverse("first-factor-verify"), {"target": "sensitive", "password": "x"}
        )
        changed = self.client.post(change_url, change_data)
        self.assertEqual(changed.status_code, 302)
        Client().force_login(self.target)
        self.assertTrue(UserSession.objects.filter(user=self.target).exists())
        self.assertRedirects(self.client.post(password_url, password_data), change_url)
        self.assertFalse(UserSession.objects.filter(user=self.target).exists())
        self.target.refresh_from_db()
        self.assertEqual(self.target.email, changed_email)
        self.assertTrue(self.target.check_password(new_password))

    def test_site_password_change_retains_current_session(self) -> None:
        self.client.force_login(self.actor)
        self.grant_admin_verification()
        other = Client()
        other.force_login(self.actor)
        old_key = self.client.session.session_key
        password = "new-admin-verified-password"
        response = self.client.post(
            reverse("admin:password_change"),
            {"old_password": "x", "new_password1": password, "new_password2": password},
        )
        self.assertRedirects(
            response,
            reverse("admin:password_change_done"),
            fetch_redirect_response=False,
        )
        self.assertNotEqual(self.client.session.session_key, old_key)
        self.assertEqual(UserSession.objects.filter(user=self.actor).count(), 1)
        self.assertEqual(self.client.get("/about/").wsgi_request.user, self.actor)
        self.assertFalse(other.get("/about/").wsgi_request.user.is_authenticated)

    def test_admin_password_change_retains_current_session(self) -> None:
        self.client.force_login(self.actor)
        self.grant_admin_verification()
        Client().force_login(self.actor)
        response = self.client.post(
            reverse("admin:auth_user_password_change", args=[self.actor.pk]),
            {
                "password1": "new-admin-verified-password",
                "password2": "new-admin-verified-password",
                "usable_password": "true",
            },
        )
        self.assertEqual(response.status_code, 302)
        self.assertEqual(UserSession.objects.filter(user=self.actor).count(), 1)
        self.assertTrue(self.client.get("/about/").wsgi_request.user.is_authenticated)

    def test_generated_token_identity_fields_are_disabled(self) -> None:
        bot = User.objects.create(
            username="bot-managed",
            full_name="Managed Bot",
            email="bot-managed@bots.noreply.weblate.org",
            is_bot=True,
            kind=PROJECT_BOT,
        )
        request = self.factory.post("/")
        request.user = self.actor
        admin_form = self.user_admin.get_form(request, obj=bot)
        for form_class in (admin_form, UserEditForm):
            with self.subTest(form=form_class):
                form = form_class(
                    data={
                        "username": "different-name",
                        "email": "other@example.org",
                        "is_active": True,
                        "full_name": "Renamed Bot",
                        "date_joined_0": bot.date_joined.date(),
                        "date_joined_1": bot.date_joined.time(),
                    },
                    instance=bot,
                )
                self.assertTrue(form.fields["username"].disabled)
                self.assertTrue(form.fields["email"].disabled)
                if "is_bot" in form.fields:
                    self.assertTrue(form.fields["is_bot"].disabled)
                self.assertTrue(form.is_valid(), form.errors)
                form.save()
                bot.refresh_from_db()
                self.assertEqual(bot.username, "bot-managed")
                self.assertEqual(bot.email, "bot-managed@bots.noreply.weblate.org")
                self.assertTrue(bot.is_bot)
                self.assertEqual(bot.full_name, "Renamed Bot")

    def test_save_related_audits_security_changes(self) -> None:
        request = self.factory.post("/")
        request.user = self.actor

        obj = User.objects.get(pk=self.target.pk)
        obj.is_superuser = True
        obj.is_active = False
        obj.full_name = "Edited name"
        form = SimpleNamespace(
            instance=obj, save_m2m=lambda: obj.groups.set([self.viewers_group])
        )

        self.user_admin.save_model(request, obj, form, change=True)
        self.user_admin.save_related(request, form, [], change=True)

        self.target.refresh_from_db()

        superuser_audit = self.target.auditlog_set.get(
            activity="superuser-granted", params__username=self.actor.username
        )
        self.assertEqual(superuser_audit.params["username"], self.actor.username)

        add_audit = self.target.auditlog_set.get(
            activity="sitewide-team-add",
            params__team=self.viewers_group.name,
            params__username=self.actor.username,
        )
        self.assertEqual(add_audit.params["username"], self.actor.username)

        remove_audit = self.target.auditlog_set.get(
            activity="sitewide-team-remove",
            params__team=self.users_group.name,
            params__username=self.actor.username,
        )
        self.assertEqual(remove_audit.params["username"], self.actor.username)
        for activity in ("disabled", "full_name"):
            audit = self.target.auditlog_set.get(activity=activity)
            self.assertEqual(audit.params["username"], self.actor.username)
            self.assertIsNone(audit.address)

    def test_new_user_inline_memberships_are_audited(self) -> None:
        request = self.factory.post("/")
        request.user = self.actor
        team = Group.objects.create(name="Explicit inline membership")
        for limited in (False, True):
            with self.subTest(limited=limited):
                target = User(username=f"created-{limited}", is_superuser=True)
                form = SimpleNamespace(instance=target, save_m2m=lambda: None)
                self.user_admin.save_model(request, target, form, change=False)
                membership = TeamMembership.objects.create(user=target, group=team)
                if limited:
                    membership.limit_languages.add(Language.objects.get(code="cs"))
                self.user_admin.save_related(request, form, [], change=False)
                entry = TeamAuditLog.objects.get(
                    team=team,
                    event=TeamAuditLog.Event.MEMBER_ADDED,
                    details__username=target.username,
                )
                self.assertEqual(entry.actor, self.actor)
                if limited:
                    limits = TeamAuditLog.objects.get(
                        team=team,
                        event=TeamAuditLog.Event.MEMBER_CHANGED,
                        details__username=target.username,
                    )
                    self.assertEqual(limits.details["limit_languages"], ["cs"])
                target.auditlog_set.get(
                    activity="sitewide-team-add", params__team=team.name
                )
                target.auditlog_set.get(activity="superuser-granted")

    def test_save_related_keeps_audit_state_per_form(self) -> None:
        second_actor = User.objects.create_user("admin-2", "admin-2@example.com", "x")
        second_actor.is_superuser = True
        second_actor.save(update_fields=["is_superuser"])
        second_target = User.objects.create_user(
            "target-2", "target-2@example.com", "x"
        )
        second_target.is_superuser = True
        second_target.save(update_fields=["is_superuser"])
        second_target.groups.set([self.viewers_group])

        first_request = self.factory.post("/")
        first_request.user = self.actor
        second_request = self.factory.post("/")
        second_request.user = second_actor

        first_obj = User.objects.get(pk=self.target.pk)
        first_obj.is_superuser = True
        first_form = SimpleNamespace(
            instance=first_obj,
            save_m2m=lambda: first_obj.groups.set([self.viewers_group]),
        )

        second_obj = User.objects.get(pk=second_target.pk)
        second_obj.is_superuser = False
        second_form = SimpleNamespace(
            instance=second_obj,
            save_m2m=lambda: second_obj.groups.set([self.users_group]),
        )

        self.user_admin.save_model(first_request, first_obj, first_form, change=True)
        self.user_admin.save_model(second_request, second_obj, second_form, change=True)
        self.user_admin.save_related(first_request, first_form, [], change=True)
        self.user_admin.save_related(second_request, second_form, [], change=True)

        self.target.refresh_from_db()
        second_target.refresh_from_db()

        self.target.auditlog_set.get(
            activity="superuser-granted", params__username=self.actor.username
        )
        self.target.auditlog_set.get(
            activity="sitewide-team-add",
            params__team=self.viewers_group.name,
            params__username=self.actor.username,
        )
        self.target.auditlog_set.get(
            activity="sitewide-team-remove",
            params__team=self.users_group.name,
            params__username=self.actor.username,
        )

        second_target.auditlog_set.get(
            activity="superuser-revoked", params__username=second_actor.username
        )
        second_target.auditlog_set.get(
            activity="sitewide-team-add",
            params__team=self.users_group.name,
            params__username=second_actor.username,
        )
        second_target.auditlog_set.get(
            activity="sitewide-team-remove",
            params__team=self.viewers_group.name,
            params__username=second_actor.username,
        )
