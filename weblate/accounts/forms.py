# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from __future__ import annotations

import json
import struct
from datetime import UTC, datetime, timedelta
from secrets import token_hex
from typing import TYPE_CHECKING, ClassVar, cast

from altcha import Payload, create_challenge, verify_solution
from crispy_forms.helper import FormHelper
from crispy_forms.layout import Div, Field, Fieldset, Layout, Submit
from django import forms
from django.conf import settings
from django.contrib.auth import authenticate, password_validation
from django.contrib.auth.forms import SetPasswordForm as DjangoSetPasswordForm
from django.core.exceptions import PermissionDenied, ValidationError
from django.db import IntegrityError, transaction
from django.db.models import BLANK_CHOICE_DASH, Q
from django.forms import Script
from django.forms.utils import ErrorDict
from django.http import Http404
from django.middleware.csrf import rotate_token
from django.urls import reverse
from django.utils import timezone
from django.utils.functional import cached_property
from django.utils.html import format_html
from django.utils.translation import (
    activate,
    get_language,
    gettext,
    gettext_lazy,
    ngettext,
    pgettext,
)
from django_otp.forms import OTPTokenForm as DjangoOTPTokenForm
from django_otp.forms import otp_verification_failed
from django_otp.plugins.otp_static.models import StaticDevice
from django_otp.plugins.otp_totp.models import TOTPDevice
from jsonschema import ValidationError as SchemaValidationError
from weblate_schemas import validate_schema

from weblate.accounts.auth import try_get_user
from weblate.accounts.captcha import MathCaptcha
from weblate.accounts.data import NotificationScope
from weblate.accounts.models import (
    LISTING_COLUMN_CHOICES,
    AuditLog,
    Profile,
    VerifiedEmail,
    validate_listing_columns,
)
from weblate.accounts.notifications import NOTIFICATIONS
from weblate.accounts.utils import (
    adjust_session_expiry,
    bound_bot_basename,
    cycle_session_keys,
    get_all_user_mails,
    get_totp_device_label,
    invalidate_reset_codes,
    reset_api_token,
)
from weblate.auth.models import BOT_NOREPLY_EMAIL_SUFFIX, Group, User
from weblate.lang.forms import LimitLanguagesField, get_language_code_choices
from weblate.lang.models import Language
from weblate.logger import LOGGER
from weblate.trans.defines import FULLNAME_LENGTH
from weblate.trans.models import Category, Component, Project, Translation
from weblate.trans.models.saved_search import MAX_SAVED_SEARCHES
from weblate.utils import messages
from weblate.utils.forms import (
    ContextDiv,
    EmailField,
    FieldDocsMixin,
    QueryField,
    SearchableSelect,
    SortedSelect,
    SortedSelectMultiple,
    UserField,
    UsernameField,
    WeblateDateInput,
)
from weblate.utils.ratelimit import (
    check_rate_limit,
    get_rate_setting,
    revert_rate_limit,
)
from weblate.utils.validators import validate_fullname
from weblate.utils.views import parse_path

if TYPE_CHECKING:
    from altcha import Challenge
    from django_otp.models import Device
    from django_stubs_ext import StrOrPromise

    from weblate.auth.models import AuthenticatedHttpRequest


class UniqueEmailMixin(forms.Form):
    validate_unique_mail = False

    @staticmethod
    def get_email_user(mail: str) -> User | None:
        """Return an active user matching the e-mail address."""
        match = UniqueEmailMixin.get_email_owner(mail)
        return match[0] if match else None

    @staticmethod
    def get_email_owner(mail: str) -> tuple[User, str] | None:
        """Return the account and stored address matching an e-mail."""
        user = User.objects.filter(email=mail, is_active=True, is_bot=False).first()
        if user is not None and user.email is not None:
            return user, user.email
        verified = (
            VerifiedEmail.objects.filter(
                email=mail, social__user__is_active=True, social__user__is_bot=False
            )
            .select_related("social__user")
            .order_by("pk")
            .first()
        )
        if verified is not None:
            return verified.social.user, verified.email
        return None

    def clean_email(self):
        """Validate whether email address is not already in use."""
        mail = self.cleaned_data["email"]
        self.cleaned_data["email_user"] = self.get_email_user(mail)
        if self.cleaned_data["email_user"] and self.validate_unique_mail:
            raise forms.ValidationError(
                gettext(
                    "This e-mail address is already in use. "
                    "Please supply a different e-mail address."
                )
            )
        return self.cleaned_data["email"]


class PasswordField(forms.CharField):
    """Password field."""

    def __init__(self, new_password: bool = False, **kwargs) -> None:
        kwargs["widget"] = forms.PasswordInput(
            attrs={
                "autocomplete": "new-password" if new_password else "current-password"
            },
            render_value=False,
        )
        kwargs["max_length"] = settings.MAXIMAL_PASSWORD_LENGTH
        kwargs["strip"] = False
        super().__init__(**kwargs)


class UniqueUsernameField(UsernameField):
    def clean(self, value):
        """Username validation, requires a unique name."""
        if value is None:
            return None
        if value is not None:
            existing = User.objects.filter(username=value)
            if existing.exists() and value != self.valid:
                raise forms.ValidationError(
                    gettext(
                        "This username is already taken. Please pick something else."
                    )
                )

        return super().clean(value)


class FullNameField(forms.CharField):
    # ruff: ignore[mutable-class-default]
    default_validators = [validate_fullname]

    def __init__(self, *args, **kwargs) -> None:
        kwargs["max_length"] = FULLNAME_LENGTH
        kwargs["label"] = gettext_lazy("Full name")
        kwargs["help_text"] = gettext_lazy(
            "Your full name may appear in version control commits, depending on the commit name setting below."
        )
        kwargs["required"] = True
        super().__init__(*args, **kwargs)


class ProfileBaseForm(forms.ModelForm):
    def add_error(self, field, error) -> None:
        if field is None and hasattr(error, "error_dict"):
            # Skip errors from model clean method on unknown fields as
            # this is partial form. This is really bound to how Profile.clean
            # behaves.
            ignored_fields = ("dashboard_component_list", "dashboard_view")
            for field_name in error.error_dict:
                if field_name in ignored_fields and not hasattr(self, field_name):
                    return
        super().add_error(field, error)


class UserDataImportForm(forms.Form):
    file = forms.FileField(label=gettext_lazy("User data file"))
    notifications = forms.BooleanField(
        label=gettext_lazy("Import general notification settings"), required=False
    )
    commit_identity = forms.BooleanField(
        label=gettext_lazy("Import commit identity choices"), required=False
    )

    def clean_file(self):
        uploaded = self.cleaned_data["file"]
        if uploaded.size > 50_000_000:
            raise forms.ValidationError(gettext("The user data file is too large."))
        try:
            data = json.load(uploaded)
            if (
                isinstance(data, dict)
                and isinstance(searches := data.get("saved_searches"), list)
                and len(searches) > MAX_SAVED_SEARCHES
            ):
                raise forms.ValidationError(
                    gettext("The uploaded file contains too many saved searches.")
                )
            validate_schema(data, "weblate-userdata.schema.json")
        except (ValueError, UnicodeError, SchemaValidationError) as error:
            detail = (
                error.message
                if isinstance(error, SchemaValidationError)
                else str(error)
            )
            raise forms.ValidationError(
                gettext("The uploaded file is not valid user data: %s") % detail[:300]
            ) from error
        if any(
            len(data["profile"].get(field, [])) > 10_000
            for field in ("languages", "secondary_languages", "watched")
        ):
            raise forms.ValidationError(
                gettext("The uploaded file contains too many settings.")
            )
        self.userdata_data = data
        return uploaded

    def clean(self):
        cleaned_data = super().clean()
        if cleaned_data.get("notifications") and hasattr(self, "userdata_data"):
            general_rules = sum(
                rule["scope"] in NotificationScope.configurable()
                and rule.get("project") is None
                and rule.get("component") is None
                and not rule.get("onetime", False)
                for rule in self.userdata_data.get("notifications", [])
            )
            if general_rules > 500:
                raise forms.ValidationError(
                    gettext("The uploaded file contains too many settings.")
                )
        return cleaned_data


class LanguagesForm(ProfileBaseForm):
    """User profile editing."""

    class Meta:
        model = Profile
        fields = ("language", "languages", "secondary_languages")
        # ruff: ignore[mutable-class-default]
        widgets = {
            "language": SortedSelect,
            "languages": SortedSelectMultiple,
            "secondary_languages": SortedSelectMultiple,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        # Remove empty choice from the form. We need it at the database level
        # to initialize user profile, but it is filled in later based on
        # languages configured in the browser.
        self.fields["language"].choices = [
            choice for choice in self.fields["language"].choices if choice[0]
        ]
        # Limit languages to ones which have translation, do this by generating choices
        # instead of queryset as the queryset would be evaluated twice as
        # ModelChoiceField copies the queryset
        languages = Language.objects.have_translation()
        choices = list(languages.as_choices(use_code=False))
        self.fields["languages"].choices = choices
        self.fields["secondary_languages"].choices = choices
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False

    def save(self, commit=True) -> None:
        super().save(commit=commit)
        # Activate selected language
        activate(self.cleaned_data["language"])


class CommitForm(FieldDocsMixin, ProfileBaseForm):
    def get_field_doc(self, field: forms.Field) -> tuple[str, str]:
        return ("admin/privacy", "private-version-control-identities")

    commit_email = forms.ChoiceField(
        label=gettext_lazy("Commit e-mail"),
        choices=[("", gettext_lazy("Use account e-mail address"))],
        help_text=gettext_lazy(
            "Used in version-control commits. The address stays in the repository forever once changes are committed by Weblate."
        ),
        required=False,
        widget=forms.Select,
    )
    commit_name = forms.TypedChoiceField(
        coerce=int,
        label=gettext_lazy("Commit name"),
        choices=[],
        help_text=gettext_lazy(
            "Used in version control commits. The name stays in the repository forever, once changes are committed by Weblate."
        ),
        required=False,
        widget=forms.Select,
    )

    class Meta:
        model = Profile
        fields = ("commit_email", "commit_name")

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        instance = self.instance

        self.fields["commit_email"].choices = instance.get_commit_email_choices()
        self.fields["commit_name"].choices = instance.get_commit_name_choices()

        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Fieldset(
                gettext_lazy("Version control identity"),
                "commit_name",
                "commit_email",
            )
        )


class ProfileForm(FieldDocsMixin, ProfileBaseForm):
    """User profile editing."""

    def get_field_doc(self, field: forms.Field) -> tuple[str, str] | None:
        if field.name == "public_email":
            return ("admin/privacy", "public-profile-and-avatars")
        return None

    public_email = forms.ChoiceField(
        label=gettext_lazy("Public e-mail"),
        choices=[("", gettext_lazy("Hide e-mail address from public view"))],
        required=False,
    )

    class Meta:
        model = Profile
        fields = (
            "website",
            "contact",
            "public_email",
            "liberapay",
            "codesite",
            "github",
            "fediverse",
            "twitter",
            "linkedin",
            "location",
            "company",
        )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["public_email"].choices = self.instance.get_public_email_choices()
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False


class SubscriptionForm(ProfileBaseForm):
    """User watched projects management."""

    class Meta:
        model = Profile
        fields = (
            "auto_watch",
            "watched",
        )
        # ruff: ignore[mutable-class-default]
        widgets = {
            "watched": forms.SelectMultiple,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        user = kwargs["instance"].user
        self.fields["watched"].required = False
        self.fields["watched"].queryset = user.allowed_projects
        # Create a mapping of project IDs to slugs
        project_slug_map = {str(p.id): p.slug for p in user.allowed_projects}
        # Add the data attribute with the JSON mapping
        self.fields["watched"].widget.attrs["data-project-slugs"] = json.dumps(
            project_slug_map
        )
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False


class UserSettingsForm(ProfileBaseForm):
    """User settings form."""

    listing_columns = forms.MultipleChoiceField(
        label=Profile._meta.get_field("listing_columns").verbose_name,  # ruff: ignore[private-member-access]
        help_text=Profile._meta.get_field("listing_columns").help_text,  # ruff: ignore[private-member-access]
        choices=LISTING_COLUMN_CHOICES,
        widget=forms.CheckboxSelectMultiple,
        required=False,
        validators=[validate_listing_columns],
    )

    class Meta:
        model = Profile
        fields = (
            "theme",
            "translate_mode",
            "zen_mode",
            "nearby_strings",
            "secondary_in_zen",
            "hide_source_secondary",
            "wide_tables",
            "listing_columns",
            "editor_link",
            "special_chars",
            "contribute_personal_tm",
        )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.fields["special_chars"].strip = False
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Fieldset(
                gettext_lazy("Display"),
                "theme",
                "wide_tables",
                "listing_columns",
            ),
            Fieldset(
                gettext_lazy("Translation"),
                "translate_mode",
                "zen_mode",
                "nearby_strings",
                "secondary_in_zen",
                "hide_source_secondary",
                "editor_link",
                "special_chars",
                "contribute_personal_tm",
            ),
        )


class DashboardSettingsForm(ProfileBaseForm):
    """Dashboard settings form."""

    class Meta:
        model = Profile
        fields = ("dashboard_view", "dashboard_component_list", "hide_completed")
        # ruff: ignore[mutable-class-default]
        widgets = {
            "dashboard_view": forms.RadioSelect,
            "dashboard_component_list": forms.HiddenInput,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Fieldset(
                gettext_lazy("Dashboard"),
                "dashboard_view",
                "dashboard_component_list",
                "hide_completed",
            )
        )
        component_lists = self.instance.allowed_dashboard_component_lists
        self.fields["dashboard_component_list"].queryset = component_lists
        choices = [
            choice
            for choice in self.fields["dashboard_view"].choices
            if choice[0] != Profile.DASHBOARD_COMPONENT_LIST
        ]
        if not component_lists:
            choices = [
                choice
                for choice in choices
                if choice[0] != Profile.DASHBOARD_COMPONENT_LISTS
            ]
        choices.extend(
            (100 + clist.id, gettext("Component list: %s") % clist.name)
            for clist in component_lists
        )
        self.fields["dashboard_view"].choices = choices
        if (
            self.instance.dashboard_view == Profile.DASHBOARD_COMPONENT_LIST
            and self.instance.dashboard_component_list
        ):
            self.initial["dashboard_view"] = (
                100 + self.instance.dashboard_component_list_id
            )

    def clean(self) -> None:
        view = self.cleaned_data.get("dashboard_view")
        if view and view >= 100:
            self.cleaned_data["dashboard_view"] = Profile.DASHBOARD_COMPONENT_LIST
            view -= 100
            for clist in self.instance.allowed_dashboard_component_lists:
                if clist.id == view:
                    self.cleaned_data["dashboard_component_list"] = clist
                    break


class UserForm(forms.ModelForm):
    """User information form."""

    email = forms.ChoiceField(
        label=gettext_lazy("Account e-mail"),
        help_text=gettext_lazy(
            "Used for e-mail notifications and as a commit e-mail if it is not configured below."
        ),
        choices=(("", ""),),
        required=True,
        widget=forms.Select,
    )

    class Meta:
        model = User
        fields = ("username", "full_name", "email")
        # ruff: ignore[mutable-class-default]
        field_classes = {
            "username": UniqueUsernameField,
            "full_name": FullNameField,
        }

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        emails = get_all_user_mails(self.instance)

        self.fields["email"].choices = [(x, x) for x in sorted(emails)]
        cast(
            "UniqueUsernameField", self.fields["username"]
        ).valid = self.instance.username

        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.layout = Layout(
            Fieldset(
                gettext_lazy("Personal information"),
                Div(
                    Div("username", css_class="col-md-6"),
                    Div("full_name", css_class="col-md-6"),
                    css_class="row",
                ),
                "email",
            )
        )

    def save(self, commit: bool = True) -> User:
        user = super().save(commit=False)
        if commit and self.changed_data:
            user.save(update_fields=set(self.changed_data) & set(self.Meta.fields))
        return user

    def audit(self, request: AuthenticatedHttpRequest) -> None:
        orig = User.objects.get(pk=self.instance.pk)
        for attr in ("username", "full_name", "email"):
            if attr not in self.changed_data:
                continue
            orig_attr = getattr(orig, attr)
            new_attr = getattr(self.instance, attr)
            if orig_attr != new_attr:
                AuditLog.objects.create(
                    orig, request, attr, old=orig_attr, new=new_attr
                )


class CaptchaWidget(forms.TextInput):
    challenge: Challenge | None = None

    class Media:
        js: ClassVar = [
            Script(
                "js/vendor/altcha.js",
                defer=True,
            )
        ]

    @staticmethod
    def serialize_challenge(challenge: Challenge) -> str:
        return json.dumps(challenge.to_dict())

    def render(self, name, value, attrs=None, renderer=None, **kwargs):
        if self.challenge is None:
            msg = "Challenge is missing!"
            raise ValueError(msg)

        return format_html(
            '<altcha-widget challenge="{}" configuration="{}" language="{}" auto="onfocus"></altcha-widget>',
            self.serialize_challenge(self.challenge),
            json.dumps({"hideFooter": True}),
            get_language() or "",
        )


class CaptchaForm(forms.Form):
    captcha = forms.IntegerField(required=True)
    altcha = forms.CharField(
        required=True, widget=CaptchaWidget, label=gettext_lazy("Human verification")
    )

    @staticmethod
    def is_altcha_available():
        # Altcha requires secure context in browser, which is available
        # with HTTPS or on localhost
        return settings.ENABLE_HTTPS or settings.SITE_DOMAIN.rsplit(":", 1)[0] in {
            "localhost",
            "127.0.0.1",
        }

    def __init__(
        self,
        *,
        request: AuthenticatedHttpRequest,
        hide_captcha: bool = False,
        data=None,
        initial=None,
    ) -> None:
        super().__init__(data=data, initial=initial)
        self.request = request
        self.challenge: Challenge | None = None

        # Possibly hide fields
        if not settings.REGISTRATION_CAPTCHA or hide_captcha:
            self.fields["altcha"].widget = forms.HiddenInput()
            self.fields["altcha"].required = False
            self.fields["captcha"].widget = forms.HiddenInput()
            self.fields["captcha"].required = False
        elif not self.is_altcha_available():
            self.fields["altcha"].widget = forms.HiddenInput()
            self.fields["altcha"].required = False

        # Initialize captcha if required
        if self.fields["captcha"].required:
            if data is None or "captcha" not in request.session:
                self.generate_captcha()
            else:
                self.mathcaptcha = MathCaptcha.unserialize(request.session["captcha"])
            self.set_label()

        # Initialize altcha if required
        if self.fields["altcha"].required:
            self.generate_challenge()
            self.fields["altcha"].widget.challenge = self.challenge
            if data is None:
                self.store_challenge()

    def generate_challenge(self) -> Challenge:
        self.challenge = create_challenge(
            algorithm="ARGON2ID",
            cost=settings.ALTCHA_COST,
            memory_cost=settings.ALTCHA_MEMORY_COST,
            parallelism=settings.ALTCHA_PARALLELISM,
            hmac_secret=settings.SECRET_KEY,
            expires_at=datetime.now(tz=UTC) + timedelta(hours=1),
        )
        return self.challenge

    def generate_captcha(self) -> None:
        self.mathcaptcha = MathCaptcha()
        self.request.session["captcha"] = self.mathcaptcha.serialize()
        self.set_label()

    def set_label(self) -> None:
        """Set correct math captcha label."""
        self.fields["captcha"].label = format_html(
            pgettext(
                "Question for a mathematics-based CAPTCHA, "
                "the %s is an arithmetic problem",
                "What is %s?",
            ).replace("%s", "{}"),
            self.mathcaptcha.display,
        )
        if self.is_bound:
            self["captcha"].label = cast("str", self.fields["captcha"].label)

    def store_challenge(self) -> None:
        self.request.session["captcha_challenge"] = self.challenge.signature

    def clean_captcha(self) -> None:
        """Validate math captcha."""
        if not self.fields["altcha"].required and not self.fields["captcha"].required:
            return
        if not self.mathcaptcha.validate(self.cleaned_data["captcha"]):
            self.generate_captcha()
            rotate_token(self.request)
            raise forms.ValidationError(
                # Translators: Shown on wrong answer to the mathematics-based CAPTCHA
                gettext("That was not correct, please try again.")
            )

    def clean_altcha(self) -> None:
        """Validate altcha."""
        if not self.fields["altcha"].required:
            return
        payload = self.data.get("altcha", "")

        try:
            payload = Payload.from_base64(payload)
        except (ValueError, KeyError, TypeError) as error:
            LOGGER.error("Invalid altcha payload: %s", error)
            raise forms.ValidationError(
                gettext("Validation failed, please try again.")
            ) from error

        # Manually guard against replay attacks
        # Use get to gracefully handle already solved challenges
        if payload.challenge.signature != self.request.session.get("captcha_challenge"):
            LOGGER.error("Outdated altcha solution")
            raise forms.ValidationError(gettext("Validation failed, please try again."))

        # Validate payload
        try:
            result = verify_solution(payload, hmac_secret=settings.SECRET_KEY)
        except (ValueError, TypeError, struct.error) as error:
            LOGGER.error("Invalid altcha solution: %s", error)
            raise forms.ValidationError(
                gettext("Validation failed, please try again.")
            ) from error

        if not result.verified:
            LOGGER.error(
                "Invalid altcha solution: expired=%s invalid_signature=%s invalid_solution=%s error=%s",
                result.expired,
                result.invalid_signature,
                result.invalid_solution,
                result.error,
            )
            raise forms.ValidationError(gettext("Validation failed, please try again."))

    def _clean_selected_fields(self, names: set[str]) -> None:
        """Clean selected fields using Django's standard field-cleaning flow."""
        for name, bound_field in self._bound_items():
            if name not in names:
                continue
            try:
                self.cleaned_data[name] = bound_field.field._clean_bound_field(  # ruff: ignore[private-member-access]
                    bound_field
                )
                clean_method = getattr(self, f"clean_{name}", None)
                if clean_method is not None:
                    self.cleaned_data[name] = clean_method()
            except ValidationError as error:
                self.add_error(name, error)

    def full_clean(self) -> None:
        """Validate CAPTCHA before processing any other form fields."""
        self._errors = ErrorDict(renderer=self.renderer)
        if not self.is_bound:
            return
        self.cleaned_data = {}
        if self.empty_permitted and not self.has_changed():
            return

        captcha_fields = {"captcha", "altcha"}
        if any(self.fields[name].required for name in captcha_fields):
            self._clean_selected_fields(captcha_fields)
            if self.errors:
                return
            remaining_fields = set(self.fields) - captcha_fields
            self._clean_selected_fields(remaining_fields)
        else:
            self._clean_fields()

        self._clean_form()
        self._post_clean()

    def is_valid(self) -> bool:
        result = super().is_valid()
        if result:
            self.cleanup_session()
        elif self.fields["altcha"].required:
            self.store_challenge()
        return result

    def cleanup_session(self) -> None:
        self.request.session.pop("captcha", None)
        self.request.session.pop("captcha_challenge", None)


class ContactForm(CaptchaForm):
    """Form for contacting site owners."""

    subject = forms.CharField(
        label=gettext_lazy("Subject"), required=True, max_length=100
    )
    name = forms.CharField(
        label=gettext_lazy("Your name"), required=True, max_length=FULLNAME_LENGTH
    )
    email = EmailField(label=gettext_lazy("Your e-mail"), required=True)
    message = forms.CharField(
        label=gettext_lazy("Message"),
        required=True,
        help_text=gettext_lazy(
            "Please contact us in English. Otherwise, we might "
            "not process your request."
        ),
        max_length=2000,
        widget=forms.Textarea,
    )

    # ruff: ignore[mutable-class-default]
    field_order = [
        "subject",
        "name",
        "email",
        "message",
        "captcha",
        "altcha",
    ]


class EmailForm(CaptchaForm, UniqueEmailMixin):
    """Email change form."""

    required_css_class = "required"
    error_css_class = "error"

    email = EmailField(
        label=gettext_lazy("E-mail"),
        help_text=gettext_lazy("An e-mail with a confirmation link will be sent here."),
    )

    # ruff: ignore[mutable-class-default]
    field_order = [
        "email",
        "captcha",
        "altcha",
    ]


class RegistrationForm(EmailForm):
    """Registration form."""

    required_css_class = "required"
    error_css_class = "error"

    username = UniqueUsernameField()
    # This has to be without underscore for social-auth
    fullname = FullNameField()

    def __init__(
        self, request=None, data=None, initial=None, hide_captcha: bool = False
    ) -> None:
        # The 'request' parameter is set for custom auth use by subclasses.
        # The form data comes in via the standard 'data' kwarg.
        self.request = request
        super().__init__(
            request=request, data=data, initial=initial, hide_captcha=hide_captcha
        )
        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            "email",
            "username",
            "fullname",
            "captcha",
            "altcha",
            ContextDiv(template="accounts/register-password.html"),
        )

    def clean(self):
        if not check_rate_limit("registration", self.request):
            lockout_period = get_rate_setting("registration", "LOCKOUT") // 60
            raise forms.ValidationError(
                ngettext(
                    (
                        "Too many failed registration attempts from this location. "
                        "Please try again in %d minute."
                    ),
                    (
                        "Too many failed registration attempts from this location. "
                        "Please try again in %d minutes."
                    ),
                    lockout_period,
                )
                % lockout_period
            )
        return self.cleaned_data


class NewPasswordForm(DjangoSetPasswordForm):
    new_password1 = PasswordField(
        label=gettext_lazy("New password"),
        help_text=password_validation.password_validators_help_text_html(),
        new_password=True,
    )
    new_password2 = PasswordField(
        label=gettext_lazy("New password confirmation"),
        new_password=True,
    )


class InvitedUserPasswordForm(NewPasswordForm):
    username = UniqueUsernameField()
    full_name = FullNameField()

    field_order = ("username", "full_name", "new_password1", "new_password2")

    def clean(self):
        self.user.username = User.normalize_username(
            self.cleaned_data.get("username", "")
        )
        self.user.full_name = self.cleaned_data.get("full_name", "")
        return super().clean()


class SetPasswordForm(NewPasswordForm):
    regenerate_api_key = forms.BooleanField(
        label=gettext_lazy("Regenerate API key"),
        help_text=gettext_lazy(
            "Leave enabled to revoke the current API key and generate a new one. "
            "This is recommended if you suspect your password was compromised. "
            "Disable it to keep your current API key active after changing your password."
        ),
        required=False,
        initial=True,
    )

    @transaction.atomic
    # pylint: disable-next=arguments-renamed
    def save(self, request: AuthenticatedHttpRequest, delete_session=False) -> None:
        usable_password = self.user.has_usable_password()
        if usable_password:
            AuditLog.objects.create(
                self.user,
                request,
                "password",
                method="changed",
                password=self.user.password,
            )
        else:
            AuditLog.objects.create(self.user, request, "password", method="configured")
        # Change the password
        password = self.cleaned_data["new_password1"]
        self.user.set_password(password)
        self.user.save(update_fields=["password"])

        # Updating the password logs out all other sessions for the user
        # except the current one and change key for current session
        cycle_session_keys(request, self.user)

        # Invalidate password reset codes
        invalidate_reset_codes(self.user)

        if self.cleaned_data.get("regenerate_api_key"):
            reset_api_token(self.user)

        if delete_session:
            request.session.flush()

        messages.success(request, gettext("Your password has been changed."))


class UserManageForm(forms.Form):
    user = UserField(
        label=gettext_lazy("User to add"),
        required=True,
        allow_email=False,
        help_text=gettext_lazy("Please type in an existing Weblate account name."),
    )


class EmptyConfirmForm(forms.Form):
    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        self.request = request
        self.user = request.user
        if "user" in kwargs:
            self.user = kwargs.pop("user")
        super().__init__(*args, **kwargs)


class PasswordConfirmForm(EmptyConfirmForm):
    password = PasswordField(
        label=gettext_lazy("Current password"),
        help_text=gettext_lazy("Leave empty if you have not set a password yet."),
        required=False,
    )

    def clean_password(self) -> None:
        cur_password = self.cleaned_data["password"]
        valid = False
        if self.user.has_usable_password():
            valid = self.user.check_password(cur_password)
        elif not cur_password:
            valid = True
        if not valid:
            rotate_token(self.request)
            raise forms.ValidationError(
                gettext("You have entered an invalid password.")
            )


class FirstFactorPasswordForm(PasswordConfirmForm):
    password = PasswordField(label=gettext_lazy("Current password"))

    def clean_password(self) -> None:
        password = self.cleaned_data["password"]
        if self.user.has_usable_password() and self.user.check_password(password):
            return
        authenticated = authenticate(
            self.request, username=self.user.username, password=password
        )
        if authenticated is None or authenticated.pk != self.user.pk:
            rotate_token(self.request)
            raise forms.ValidationError(
                gettext("You have entered an invalid password.")
            )


class ResetForm(EmailForm):
    def clean_email(self):
        if self.cleaned_data["email"] == "noreply@weblate.org":
            msg = "No password reset for deleted or anonymous user."
            raise forms.ValidationError(msg)
        return self.cleaned_data["email"]


class LoginForm(forms.Form):
    username = forms.CharField(max_length=254, label=gettext_lazy("Username or e-mail"))
    password = PasswordField(label=gettext_lazy("Password"))

    # ruff: ignore[mutable-class-default]
    error_messages = {
        "invalid_login": gettext_lazy(
            "Please enter the correct username and password."
        ),
        "inactive": gettext_lazy("This account is inactive."),
    }

    def __init__(self, request=None, *args, **kwargs) -> None:
        # The 'request' parameter is set for custom auth use by subclasses.
        # The form data comes in via the standard 'data' kwarg.
        self.request = request
        self.user_cache: User | None = None
        super().__init__(*args, **kwargs)

    def clean(self):
        username = self.cleaned_data.get("username")
        password = self.cleaned_data.get("password")

        if username and password:
            if not check_rate_limit("login", self.request):
                lockout_period = get_rate_setting("login", "LOCKOUT") // 60
                raise forms.ValidationError(
                    ngettext(
                        (
                            "Too many authentication attempts from this location. "
                            "Please try again in %d minute."
                        ),
                        (
                            "Too many authentication attempts from this location. "
                            "Please try again in %d minutes."
                        ),
                        lockout_period,
                    )
                    % lockout_period
                )
            user = self.user_cache = self.authenticate_account(username, password)
            if user is None:
                rotate_token(self.request)
                raise forms.ValidationError(
                    self.error_messages["invalid_login"], code="invalid_login"
                )
            if not user.is_active or user.is_bot:
                raise forms.ValidationError(
                    self.error_messages["inactive"], code="inactive"
                )
            adjust_session_expiry(request=self.request, user=user)
            # Keep failures from other accounts on this IP in the shared bucket.
            revert_rate_limit("login", self.request)
        return self.cleaned_data

    @transaction.atomic
    def authenticate_account(self, username: str, password: str) -> User | None:
        # Lock before checking credentials so concurrent attempts see any
        # password lockout committed by the preceding attempt.
        accounts = list(try_get_user(username, True).select_for_update().order_by("pk"))
        user = cast(
            "User | None",
            authenticate(self.request, username=username, password=password),
        )
        if user is not None and not self.allows_login(user):
            return None
        if user is None:
            for account in accounts:
                audit = AuditLog.objects.create(
                    account,
                    self.request,
                    "failed-auth",
                    method="password",
                    name=username,
                )
                audit.check_rate_limit(self.request)
        elif user.is_active and not user.is_bot:
            AuditLog.objects.create(
                user, self.request, "login", method="password", name=username
            )
        return user

    def allows_login(self, user: User) -> bool:
        return True

    def get_user(self):
        return self.user_cache


class AdminLoginForm(LoginForm):
    def allows_login(self, user: User) -> bool:
        return user.is_superuser


class NotificationForm(forms.Form):
    scope = forms.ChoiceField(
        choices=NotificationScope.choices, widget=forms.HiddenInput, required=True
    )
    project = forms.ModelChoiceField(
        widget=forms.HiddenInput, queryset=Project.objects.none(), required=False
    )
    component = forms.ModelChoiceField(
        widget=forms.HiddenInput, queryset=Component.objects.none(), required=False
    )

    def __init__(
        self, *, user, show_default, removable, subscriptions, is_active, **kwargs
    ) -> None:
        super().__init__(**kwargs)
        self.user = user
        self.is_active = is_active
        self.removable = removable
        self.show_default = show_default
        self.fields["project"].queryset = user.allowed_projects
        self.fields["component"].queryset = Component.objects.filter_access(user)
        language_fields = []
        component_fields = []
        for field, notification_cls in self.notification_fields():
            self.fields[field] = forms.ChoiceField(
                label=notification_cls.verbose,
                choices=self.get_choices(notification_cls, show_default),
                required=False,
                initial=self.get_initial(notification_cls, subscriptions, show_default),
            )
            if notification_cls.filter_languages:
                language_fields.append(field)
            else:
                component_fields.append(field)
        self.helper = FormHelper(self)
        self.helper.disable_csrf = True
        self.helper.form_tag = False
        self.helper.label_class = "col-3"
        self.helper.field_class = "col-9"
        self.helper.form_class = "form-horizontal"
        self.helper.layout = Layout(
            "scope",
            "project",
            "component",
            Fieldset(
                gettext("Component wide notifications"),
                ContextDiv(
                    template="accounts/notification-help.html",
                    context={"text": self.get_help_component()},
                ),
                *component_fields,
            ),
            Fieldset(
                gettext("Translation notifications"),
                ContextDiv(
                    template="accounts/notification-help.html",
                    context={"text": self.get_help_translation()},
                ),
                *language_fields,
            ),
        )

    @staticmethod
    def notification_fields():
        for notification_cls in NOTIFICATIONS:
            yield (f"notify-{notification_cls.get_name()}", notification_cls)

    @staticmethod
    def get_initial(notification_cls, subscriptions, show_default):
        return subscriptions.get(notification_cls.get_name(), -1 if show_default else 0)

    @staticmethod
    def get_choices(notification_cls, show_default):
        result = []
        if show_default:
            result.append((-1, gettext("Use default setting")))
        result.extend(notification_cls.get_freq_choices())
        return result

    @cached_property
    def form_params(self):
        if self.is_bound:
            self.is_valid()
            return self.cleaned_data
        return self.initial

    def get_form_param(self, name: str, default):
        result = self.form_params.get(name)
        if result is not None:
            return result
        return self.initial.get(name, default)

    @cached_property
    def form_scope(self):
        return int(self.get_form_param("scope", NotificationScope.SCOPE_WATCHED))

    @cached_property
    def form_project(self):
        return self.get_form_param("project", None)

    @cached_property
    def form_component(self):
        return self.get_form_param("component", None)

    def get_name(self):
        scope = self.form_scope
        if scope == NotificationScope.SCOPE_ALL:
            return gettext("Other projects")
        if scope == NotificationScope.SCOPE_WATCHED:
            return gettext("Watched projects")
        if scope == NotificationScope.SCOPE_ADMIN:
            return gettext("Managed projects")
        if scope == NotificationScope.SCOPE_PROJECT:
            return gettext("Project: {}").format(self.form_project)
        return gettext("Component: {}").format(self.form_component)

    def get_help_component(self):
        scope = self.form_scope
        if scope == NotificationScope.SCOPE_ALL:
            return gettext(
                "You will receive a notification for every such event"
                " in non-watched projects."
            )
        if scope == NotificationScope.SCOPE_WATCHED:
            return gettext(
                "You will receive a notification for every such event"
                " in your watched projects."
            )
        if scope == NotificationScope.SCOPE_ADMIN:
            return gettext(
                "You will receive a notification for every such event"
                " in projects where you have admin permissions."
            )
        if scope == NotificationScope.SCOPE_PROJECT:
            return gettext(
                "You will receive a notification for every such event in %(project)s."
            ) % {"project": self.form_project}
        return gettext(
            "You will receive a notification for every such event in %(component)s."
        ) % {"component": self.form_component}

    def get_help_translation(self):
        scope = self.form_scope
        if scope == NotificationScope.SCOPE_ALL:
            return gettext(
                "You will only receive these notifications for your translated "
                "languages in non-watched projects."
            )
        if scope == NotificationScope.SCOPE_WATCHED:
            return gettext(
                "You will only receive these notifications for your translated "
                "languages in your watched projects."
            )
        if scope == NotificationScope.SCOPE_ADMIN:
            return gettext(
                "You will only receive these notifications for your translated "
                "languages in projects where you have admin permissions."
            )
        if scope == NotificationScope.SCOPE_PROJECT:
            return gettext(
                "You will only receive these notifications for your"
                " translated languages in %(project)s."
            ) % {"project": self.form_project}
        return gettext(
            "You will only receive these notifications for your"
            " translated languages in %(component)s."
        ) % {"component": self.form_component}

    def save(self) -> None:
        # Lookup for this form
        lookup = {
            "scope": self.cleaned_data["scope"],
            "project": self.cleaned_data["project"],
            "component": self.cleaned_data["component"],
        }
        handled = set()
        for field, notification_cls in self.notification_fields():
            frequency = self.cleaned_data[field]
            # We do not store removed field, defaults or disabled default subscriptions
            if frequency in {"", "-1"} or (frequency == "0" and not self.show_default):
                continue
            # Create/Get from database
            subscription, _created = self.user.subscription_set.update_or_create(
                notification=notification_cls.get_name(),
                defaults={"frequency": frequency},
                **lookup,
            )
            handled.add(subscription.pk)
        # Delete stale subscriptions
        self.user.subscription_set.filter(**lookup).exclude(pk__in=handled).delete()


class UserSearchForm(forms.Form):
    """User searching form."""

    q = QueryField(parser="user")
    sort_by = forms.CharField(required=False, widget=forms.HiddenInput)

    sort_choices: ClassVar[dict[str, StrOrPromise]] = {
        "username": gettext_lazy("Username"),
        "full_name": gettext_lazy("Full name"),
        "date_joined": gettext_lazy("Date joined"),
        "profile__translated": gettext_lazy("Translations made"),
        "profile__suggested": gettext_lazy("Suggestions made"),
        "profile__commented": gettext_lazy("Comments made"),
        "profile__uploaded": gettext_lazy("Screenshots uploaded"),
    }
    sort_values = set(sort_choices) | {f"-{val}" for val in sort_choices}

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.disable_csrf = True
        self.helper.layout = Layout(
            Div(
                Field("q", template="snippets/user-query-field.html"),
                Field("sort_by", template="snippets/user-sort-field.html"),
                css_class="btn-toolbar column-gap-3",
                role="toolbar",
            ),
        )

    def clean_sort_by(self):
        sort_by = self.cleaned_data.get("sort_by")
        if sort_by:
            if sort_by not in self.sort_values:
                raise forms.ValidationError(
                    gettext("The chosen sorting is not supported.")
                )
            return sort_by
        return None


class AdminUserSearchForm(UserSearchForm):
    q = QueryField(parser="superuser")


class GroupChoiceField(forms.ModelChoiceField):
    def label_from_instance(self, obj):
        return obj.long_name()


class GroupAddForm(forms.Form):
    add_group = GroupChoiceField(
        label=gettext_lazy("Team"),
        queryset=Group.objects.select_related(
            "defining_project", "defining_workspace"
        ).order(),
        widget=SearchableSelect,
        required=True,
    )
    limit_languages = LimitLanguagesField(
        Language.objects.order(), hide_placeholder=True
    )

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        field = cast("GroupChoiceField", self.fields["add_group"])
        field.widget.attrs["data-search-url"] = reverse("team-search")
        # Keep validation against the full queryset, but render only the selected
        # option. Other choices are fetched when searching the control.
        value = self["add_group"].value()
        try:
            selected_id = int(value) if value else None
        except (TypeError, ValueError):
            selected_id = None
        if selected_id is not None and not 0 < selected_id <= 2**63 - 1:
            selected_id = None
        selected = (
            field.queryset.filter(pk=selected_id)
            if selected_id
            else field.queryset.none()
        )
        field.widget.choices = [("", field.empty_label)] + [
            (group.pk, field.label_from_instance(group)) for group in selected
        ]
        self.fields["limit_languages"].choices = get_language_code_choices(
            self.fields["limit_languages"].queryset
        )
        self.helper = FormHelper(self)
        self.helper.layout = Layout(
            "add_group",
            "limit_languages",
            Submit("add_group_button", gettext("Add to a team")),
        )


class GroupRemoveForm(forms.Form):
    remove_group = forms.ModelChoiceField(queryset=Group.objects.all(), required=True)


class TOTPDeviceForm(forms.Form):
    """Based on two_factor.forms.TOTPDeviceForm."""

    enrollment = forms.IntegerField(widget=forms.HiddenInput())

    name = forms.CharField(
        # Must match django_otp.models.Device.name
        max_length=64,
        label=gettext_lazy("Name your authentication app"),
    )
    token = forms.IntegerField(
        label=gettext_lazy("Verify the code from the app"),
        min_value=0,
        max_value=999999,
    )

    token.widget.attrs.update(
        {
            "autofocus": "autofocus",
            "inputmode": "numeric",
            "autocomplete": "one-time-code",
        }
    )

    remove_previous = forms.BooleanField(
        required=False,
        initial=True,
        label=gettext_lazy("Discard previously configured authentication apps"),
        help_text=format_html(
            "{}<br>{}",
            gettext_lazy(
                "All previously configured authentication apps will be discarded upon verification of the new app."
            ),
            gettext(
                "Other two-factor methods (such as WebAuthn and security keys) won't be affected."
            ),
        ),
    )

    # ruff: ignore[mutable-class-default]
    error_messages = {
        "invalid_token": gettext_lazy("The entered token is not valid."),
    }

    def __init__(self, device: TOTPDevice, **kwargs) -> None:
        super().__init__(**kwargs)
        self.device = device
        self.initial["enrollment"] = device.pk
        if not device.user.totpdevice_set.filter(confirmed=True).exists():
            self.fields["remove_previous"].widget = forms.HiddenInput()


class WebAuthnTokenForm(forms.Form):
    show_submit = False

    def __init__(self, user, request=None, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)

        self.user = user
        self.request = request

        self.helper = FormHelper(self)
        self.helper.form_tag = False
        self.helper.layout = Layout(
            ContextDiv(template="accounts/webauthn.html", context={"request": request}),
        )


class OTPTokenForm(DjangoOTPTokenForm):
    show_submit = True
    otp_token = forms.CharField(
        label=gettext("Recovery token"),
        help_text=gettext(
            "Recovery codes can only be used once. Remember to mark used ones as expired."
        ),
    )
    device_class: type[Device] = StaticDevice

    def __init__(self, user, request=None, *args, **kwargs) -> None:
        super().__init__(user, request, *args, **kwargs)
        self.request = request
        self.fields["otp_device"].widget = forms.HiddenInput()
        self.fields["otp_device"].required = False
        self.fields["otp_challenge"].widget = forms.HiddenInput()
        self.fields["otp_token"].required = True
        self.fields["otp_token"].widget.attrs["autofocus"] = "autofocus"
        self.fields["otp_token"].widget.attrs["autocomplete"] = "off"

        self.helper = FormHelper(self)
        self.helper.form_tag = False

    def _chosen_device(self, user) -> None:
        return None

    @staticmethod
    # ruff: ignore[unused-static-method-parameter]
    def device_choices(user):
        # Not needed as we do not support challenge/response devices
        # Also this is incompatible with WebAuthn
        return []

    def _verify_token(
        self, user: User, token: str, device: Device | None = None
    ) -> Device:
        if device is not None:
            return super()._verify_token(user, token, device)

        # We want to list only correct device classes, not all as django-otp does in match_token
        with transaction.atomic():
            device_set = self.device_class.objects.devices_for_user(
                user, confirmed=True
            )
            result = None
            for current_device in device_set.select_for_update():
                if current_device.verify_token(token):
                    result = current_device
                    break

        if result is None:
            otp_verification_failed.send(
                sender=self.__class__,
                user=user,
            )
            raise forms.ValidationError(
                self.otp_error_messages["invalid_token"], code="invalid_token"
            )
        return result


class TOTPTokenForm(OTPTokenForm):
    otp_token = forms.RegexField(
        regex=r"\A[0-9]{6}\Z",
        label=gettext_lazy("Enter the code from the app"),
        min_length=6,
        max_length=6,
    )
    device_class: type[Device] = TOTPDevice

    def __init__(self, user, request=None, *args, **kwargs) -> None:
        super().__init__(user, request, *args, **kwargs)
        devices = list(
            TOTPDevice.objects.devices_for_user(user, confirmed=True).order_by("pk")
        )
        self.single_device_id = devices[0].persistent_id if len(devices) == 1 else None
        if len(devices) > 1:
            self.fields["otp_device"] = forms.ChoiceField(
                label=gettext_lazy("Authentication app"),
                choices=BLANK_CHOICE_DASH
                + [
                    (device.persistent_id, get_totp_device_label(device))
                    for device in devices
                ],
                required=True,
            )
        else:
            del self.fields["otp_device"]
        self.fields["otp_token"].widget.attrs.update(
            {
                "inputmode": "numeric",
                "autocomplete": "one-time-code",
            }
        )
        self.helper.layout = self.helper.build_default_layout(self)

    def clean(self):
        self.cleaned_data = forms.Form.clean(self)
        # Do not verify a token when a required or invalid device choice failed.
        if not self.errors:
            self.clean_otp(self.user)
        return self.cleaned_data

    def _chosen_device(self, user: User) -> TOTPDevice:
        submitted_device_id = self.data.get("otp_device")
        if (
            self.single_device_id
            and submitted_device_id
            and submitted_device_id != self.single_device_id
        ):
            raise forms.ValidationError(
                self.otp_error_messages["device_required"], code="device_required"
            )
        device_id = self.single_device_id or (self.cleaned_data or {}).get("otp_device")
        if device_id:
            device = TOTPDevice.from_persistent_id(device_id, for_verify=True)
            if (
                isinstance(device, TOTPDevice)
                and device.user_id == user.pk
                and device.confirmed
            ):
                return device
        raise forms.ValidationError(
            self.otp_error_messages["device_required"], code="device_required"
        )

    @staticmethod
    def device_choices(user: User):
        return BLANK_CHOICE_DASH + [
            (device.persistent_id, get_totp_device_label(device))
            for device in TOTPDevice.objects.devices_for_user(
                user, confirmed=True
            ).order_by("pk")
        ]


class NotificationDebugForm(forms.Form):
    notification_target = forms.CharField(
        label=gettext_lazy("Project, category, component, or translation path"),
        max_length=1000,
        help_text=gettext_lazy(
            "Enter slash-separated slugs, for example project/category/component/cs. Project and category paths summarize inherited settings and component exceptions."
        ),
    )

    def __init__(self, request: AuthenticatedHttpRequest, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.request = request

    def clean_notification_target(self):
        path = self.cleaned_data["notification_target"].strip("/").split("/")
        if not all(path):
            raise forms.ValidationError(gettext("Enter a valid object path."))
        try:
            return parse_path(
                self.request, path, (Project, Category, Component, Translation)
            )
        except (Http404, PermissionDenied) as error:
            raise forms.ValidationError(
                gettext("The target does not exist or you cannot access it.")
            ) from error


# A concurrent create can pass the availability check and then lose the insert.
BOT_USERNAME_ALLOCATION_ATTEMPTS = 5


class BaseTokenCreateForm(forms.ModelForm):
    class Meta:
        model = User
        # ruff: ignore[mutable-class-default]
        fields = ["full_name", "date_expires"]
        # ruff: ignore[mutable-class-default]
        widgets = {
            "date_expires": WeblateDateInput(),
        }

    def clean_date_expires(self):
        expires = self.cleaned_data["date_expires"]
        if expires is None:
            return expires
        expires = expires.replace(hour=23, minute=59, second=59, microsecond=999999)
        if expires < timezone.now():
            raise ValidationError(gettext("Expiry cannot be in the past."))
        return expires

    def save(self, *args, acting_user: User | None = None, **kwargs):
        self.instance.is_bot = True
        base_name = bound_bot_basename(self.get_bot_basename())
        name = base_name
        error: IntegrityError | None = None
        for _attempt in range(BOT_USERNAME_ALLOCATION_ATTEMPTS):
            while User.objects.filter(
                Q(username=name) | Q(email=f"{name}{BOT_NOREPLY_EMAIL_SUFFIX}")
            ).exists():
                name = f"{base_name}-{token_hex(2)}"
            self.instance.username = name
            self.instance.email = f"{name}{BOT_NOREPLY_EMAIL_SUFFIX}"
            try:
                # Savepoint so a uniqueness conflict does not abort the caller.
                with transaction.atomic():
                    return super().save(*args, **kwargs)
            except IntegrityError as exc:
                self.instance.pk = None
                name = f"{base_name}-{token_hex(2)}"
                error = exc
        if error is not None:
            raise error
        msg = "Could not allocate a unique bot username"
        raise IntegrityError(msg)

    def get_bot_basename(self) -> str:
        msg = "Subclasses must implement this method"
        raise NotImplementedError(msg)
