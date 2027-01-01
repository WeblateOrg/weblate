# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later
from __future__ import annotations

from datetime import date, datetime
from time import thread_time
from typing import TYPE_CHECKING, Any, NamedTuple, cast

from django import template
from django.contrib.auth.models import AnonymousUser
from django.contrib.humanize.templatetags.humanize import intcomma
from django.http import QueryDict
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import timezone
from django.utils.formats import date_format
from django.utils.html import escape, format_html, format_html_join, urlize
from django.utils.safestring import mark_safe
from django.utils.translation import gettext, gettext_lazy, ngettext, pgettext
from siphashc import siphash

from weblate.accounts.avatar import get_user_display
from weblate.accounts.models import DEFAULT_LISTING_COLUMNS, Profile
from weblate.accounts.visibility import (
    can_browse_users,
    can_view_contributor,
    prepare_contributor_visibility,
)
from weblate.auth.models import User
from weblate.checks.models import CHECKS
from weblate.lang.models import Language
from weblate.metrics.contributors import (
    can_view_contributor_ranking,
    contributor_ranking,
    load_ranked_contributors,
)
from weblate.metrics.models import ContributorCollection
from weblate.trans.filter import FILTERS
from weblate.trans.formatting import (
    format_language_string,
    format_source_string,
    format_unit_source,
    format_unit_target,
    get_breadcrumbs,
    get_glossary_badge,
    get_source_changes,
    try_linkify_filename,
    unit_state_class,
    unit_state_icon,
    unit_state_title,
)
from weblate.trans.models import (
    Announcement,
    Component,
    ContributorAgreement,
    Project,
    Translation,
    Unit,
)
from weblate.trans.models.alert import filter_visible_alerts
from weblate.trans.models.project import CommitPolicyChoices
from weblate.trans.models.translation import GhostTranslation
from weblate.trans.util import sort_unicode, translation_percent
from weblate.utils.docs import get_doc_url
from weblate.utils.formatting import (
    format_json,
    number_format,
    render_documentation_icon,
)
from weblate.utils.forms import FieldDocsMixin
from weblate.utils.hash import hash_to_checksum
from weblate.utils.markdown import render_markdown, with_mention_users
from weblate.utils.messages import get_message_kind as get_message_kind_impl
from weblate.utils.random import get_random_identifier
from weblate.utils.render_engine import RenderSeries, render_series
from weblate.utils.stats import (
    BaseStats,
    ProjectLanguage,
    WorkspaceLanguage,
)
from weblate.utils.templatetags.icons import icon
from weblate.utils.views import SORT_CHOICES
from weblate.workspaces.models import Workspace

if TYPE_CHECKING:
    from collections.abc import Iterable

    from django import forms
    from django.core.paginator import Page
    from django.db.models import Model, QuerySet
    from django.template.context import Context
    from django.utils.safestring import SafeString
    from django_stubs_ext import StrOrPromise

    from weblate.billing.models import LibreCheck, LibreCheckAlert
    from weblate.metrics.contributors import ContributorScope, RankedContributor
    from weblate.metrics.wrapper import MetricsWrapper
    from weblate.trans.models import (
        Alert,
        Change,
        ComponentList,
    )
    from weblate.trans.models.suggestion import Suggestion
    from weblate.utils.stats import (
        GhostCategoryLanguageStats,
        GhostProjectLanguageStats,
    )

register = template.Library()


@register.simple_tag
def tbx_term_information(unit: Unit) -> dict:
    """Group shared notes at their scope instead of repeating them per term."""
    terms = unit.tbx_terms
    notes: dict[str, list[str]] = {"concept": [], "source": [], "target": []}
    for side, records in terms.items():
        for record in records:
            term_notes = []
            for note in record["notes"]:
                scope = note.get("scope", "term")
                if scope == "term":
                    term_notes.append(note)
                else:
                    shared = notes["concept" if scope == "concept" else side]
                    if note["text"] not in shared:
                        shared.append(note["text"])
            record["notes"] = term_notes
    return {"terms": terms, "notes": notes}


TYPE_MAPPING = {True: "yes", False: "no", None: "unknown"}
# Mapping of status report flags to names
NAME_MAPPING = {
    True: gettext_lazy("Good configuration"),
    False: gettext_lazy("Bad configuration"),
    None: gettext_lazy("Possible configuration"),
}

FLAG_TEMPLATE = '<span title="{0}" class="{1}">{2}</span>'

PRIORITY_ICONS = {
    60: ("double_arrow_up", "text-danger", gettext_lazy("Priority: Very high")),
    80: ("single_arrow_up", "text-warning", gettext_lazy("Priority: High")),
    120: ("single_arrow_down", "text-muted", gettext_lazy("Priority: Low")),
    140: ("double_arrow_down", "text-secondary", gettext_lazy("Priority: Very low")),
}

get_source_changes = register.simple_tag(get_source_changes)

format_unit_target = register.inclusion_tag("snippets/format-translation.html")(
    format_unit_target
)
format_unit_source = register.inclusion_tag("snippets/format-translation.html")(
    format_unit_source
)
format_source_string = register.inclusion_tag("snippets/format-translation.html")(
    format_source_string
)
format_language_string = register.inclusion_tag("snippets/format-translation.html")(
    format_language_string
)


@register.simple_tag
def search_name(query):
    """Return name for a query string."""
    return FILTERS.get_search_name(query)


@register.simple_tag
def check_name(check):
    """Return check name, or its id if check is not known."""
    try:
        return escape(CHECKS[check].name)
    except KeyError:
        return escape(check)


@register.simple_tag
def check_description(check):
    """Return check description, or its id if check is not known."""
    try:
        return escape(CHECKS[check].description)
    except KeyError:
        return escape(check)


@register.simple_tag(takes_context=True)
def documentation(context: Context, page, anchor=""):
    """Return link to Weblate documentation."""
    # User might not be present on error pages
    user = context.get("user")
    # Alert documentation can differ from other help resources
    if hasattr(page, "get_documentation_url"):
        return page.get_documentation_url(user=user)
    # Use object method get_doc_url if present
    if hasattr(page, "get_doc_url"):
        return page.get_doc_url(user=user)
    return get_doc_url(page, anchor, user=user)


@register.simple_tag(takes_context=True)
def documentation_icon(
    context: Context, page: str, anchor: str = "", right: bool = False
) -> str:
    return render_documentation_icon(documentation(context, page, anchor), right=right)


@register.simple_tag(takes_context=True)
def form_field_doc_link(context: Context, form: forms.Form, field: forms.Field) -> str:
    if isinstance(form, FieldDocsMixin) and (field_doc := form.get_field_doc(field)):
        return render_documentation_icon(
            get_doc_url(*field_doc, user=context.get("user"))
        )
    return ""


@register.inclusion_tag("message.html")
def show_message(tags, message):
    tags = tags.split()
    final = []
    task_id = None
    for tag in tags:
        if tag.startswith("task:"):
            task_id = tag[5:]
        else:
            final.append(tag)
    return {
        "tags": " ".join(final),
        "task_id": task_id,
        "message": message,
        "progress": 0,
    }


@register.filter
def auth_link_duration(seconds: int) -> str:
    """Format an authentication lifetime without rounding."""
    if seconds % 3600 == 0:
        count = seconds // 3600
        return ngettext("%(count)s hour", "%(count)s hours", count) % {"count": count}
    if seconds % 60 == 0:
        count = seconds // 60
        return ngettext("%(count)s minute", "%(count)s minutes", count) % {
            "count": count
        }
    return ngettext("%(count)s second", "%(count)s seconds", seconds) % {
        "count": seconds
    }


@register.filter(is_safe=True)
def naturaltime(value: float | datetime, microseconds: bool = False) -> SafeString:
    """
    Render date and time values for JavaScript relative-time formatting.

    The returned markup includes the absolute timestamp in the data-datetime
    attribute. The page JavaScript replaces the visible fallback date with a
    relative value for recent timestamps.
    """
    # float is what time() returns
    if isinstance(value, float):
        value = datetime.fromtimestamp(value, tz=timezone.get_current_timezone())
    # datetime is a subclass of date
    if not isinstance(value, date):
        return value

    # Strip microseconds
    if isinstance(value, datetime) and not microseconds:
        value = value.replace(microsecond=0)

    return format_html(
        '<span title="{}" data-datetime="{}" class="naturaltime">{}</span>',
        date_format(value, "SHORT_DATETIME_FORMAT"),
        timezone.localtime(value).isoformat(),
        date_format(value, "SHORT_DATE_FORMAT"),
    )


def _get_naturaltime_bucket(
    value: float | datetime, now: datetime
) -> tuple[str, int | str] | None:
    """Return the relative-time display bucket used by JavaScript."""
    if isinstance(value, float):
        value = datetime.fromtimestamp(value, tz=timezone.get_current_timezone())
    if not isinstance(value, datetime):
        return None

    value = timezone.localtime(value).replace(microsecond=0)
    difference = (timezone.localtime(now) - value).total_seconds()
    if abs(difference) < 2:
        return ("now", 0)
    if difference > 0:
        if difference < 60:
            return ("seconds", int(difference))
        if difference < 60 * 60:
            return ("minutes", int(difference / 60))
        if difference < 60 * 60 * 24:
            return ("hours", int(difference / (60 * 60)))
    return ("date", value.isoformat())


@register.filter
def same_naturaltime(value: float | datetime, other: float | datetime) -> bool:
    """Return whether two values render to the same relative-time label."""
    now = timezone.now()
    first = _get_naturaltime_bucket(value, now)
    second = _get_naturaltime_bucket(other, now)
    if first is None or second is None:
        return value == other
    return first == second


def get_stats(obj):
    if isinstance(obj, BaseStats):
        return obj
    return obj.stats


@register.simple_tag
def review_percent(obj):
    stats = get_stats(obj)
    return list_objects_percent(
        value=stats.approved + stats.readonly,
        percent=stats.approved_percent + stats.readonly_percent,
        query="q=state:>=approved",
        total=stats.all,
        checks=stats.allchecks,
        css="zero-width-540",
    )


def translation_progress_render(
    total: int, readonly: int, approved: int, translated: int, has_review: bool
) -> StrOrPromise:
    if has_review:
        translated -= approved
        approved += readonly
        translated -= readonly

    approved_percent = translation_percent(approved, total, False)
    good_percent = translation_percent(translated, total)

    approved_tag = ""
    good_tag = ""
    if approved_percent > 0.1:
        approved_tag = format_html(
            """
            <div class="progress"
                 role="progressbar"
                 aria-valuenow="{approved}"
                 aria-valuemin="0"
                 aria-valuemax="100"
                 style="width: {approved}%"
                 title="{title}">
                    <div class="progress-bar"></div>
            </div>
            """,
            approved=f"{approved_percent:.1f}",
            title=gettext("Approved"),
        )
    if good_percent > 0.1:
        good_tag = format_html(
            """
            <div class="progress"
                 role="progressbar"
                 aria-valuenow="{good}"
                 aria-valuemin="0"
                 aria-valuemax="100"
                 style="width: {good}%"
                 title="{title}">
                    <div class="progress-bar progress-bar-success"></div>
            </div>
            """,
            good=f"{good_percent:.1f}",
            title=gettext("Translated without any problems"),
        )

    return format_html(
        """<div class="progress-stacked" title="{}">{}{}</div>""",
        gettext("Needs attention"),
        approved_tag,
        good_tag,
    )


@register.simple_tag
def translation_progress(obj):
    stats = get_stats(obj)
    return translation_progress_render(
        stats.all,
        stats.readonly,
        stats.approved,
        stats.translated_without_checks,
        stats.has_review,
    )


@register.simple_tag
def words_progress(obj):
    stats = get_stats(obj)
    return translation_progress_render(
        stats.all_words,
        stats.readonly_words,
        stats.approved_words,
        stats.translated_without_checks_words,
        stats.has_review,
    )


@register.simple_tag
def chars_progress(obj):
    stats = get_stats(obj)
    return translation_progress_render(
        stats.all_chars,
        stats.readonly_chars,
        stats.approved_chars,
        stats.translated_without_checks_chars,
        stats.has_review,
    )


unit_state_class = register.simple_tag(unit_state_class)
unit_state_icon = register.simple_tag(unit_state_icon)
unit_state_title = register.simple_tag(unit_state_title)


SUGGESTION_CHECK_DISPLAY_CPU_SECONDS = 0.5


@register.simple_tag(takes_context=True)
def suggestion_display_checks(context: Context, suggestion: Suggestion):
    """Share one CPU budget across suggestion check badges on a page."""
    # Include nodes push their own render-context scope. The root survives all
    # unit includes on a Zen page and is discarded after the response renders.
    render_context = cast("dict[str, Any]", context.render_context.dicts[0])
    key = "suggestion_check_deadline"
    if key not in render_context:
        render_context[key] = thread_time() + SUGGESTION_CHECK_DISPLAY_CPU_SECONDS
    return suggestion.get_display_checks(render_context[key])


def get_location_links(user: User | None, unit, series: RenderSeries | None = None):
    """Generate links to source files where translation was used."""
    # Fallback to source unit if it has more information
    if not unit.location and unit.source_unit.location:
        unit = unit.source_unit

    # Do we have any locations?
    if not unit.location:
        return ""

    # Is it just an ID?
    if unit.location.isdigit():
        return gettext("string ID %s") % unit.location

    # Go through all locations separated by comma. The link template is user
    # configurable, so all renders share one budget and the remaining locations
    # are not linked once it is used up.
    with render_series(series) as shared:
        return format_html_join(
            mark_safe('\n<span class="divisor">•</span>\n'),
            "{}",
            (
                (
                    try_linkify_filename(
                        location,
                        filename,
                        line,
                        unit,
                        None if shared.exhausted else user,
                        "wrap-text",
                    ),
                )
                for location, filename, line in unit.get_locations()
            ),
        )


@register.simple_tag(takes_context=True, name="get_location_links")
def get_template_location_links(context: Context, user: User | None, unit):
    """Generate location links sharing a render budget within the template."""
    # Pages such as Zen list many strings, bound them together.
    render_context = context.render_context
    if "location_links" not in render_context:
        render_context["location_links"] = RenderSeries()
    return get_location_links(user, unit, render_context["location_links"])


@register.simple_tag(takes_context=True)
def announcements(
    context: Context, project=None, component=None, language=None, category=None
):
    """Display announcement messages for given context."""
    user = context["user"]

    return format_html_join(
        "\n",
        "{}",
        (
            (
                render_to_string(
                    "message.html",
                    {
                        "tags": f"{announcement.severity} announcement",
                        "message": render_markdown(announcement.message, viewer=user),
                        "announcement": announcement,
                        "can_delete": user.has_perm(
                            "announcement.delete", announcement
                        ),
                    },
                ),
            )
            for announcement in Announcement.objects.context_filter(
                project=project,
                component=component,
                language=language,
                category=category,
            ).filter_access(user)
        ),
    )


@register.simple_tag(takes_context=True)
def active_tab(context: Context, slug):
    active = "active" if slug == context["active_tab_slug"] else ""
    return format_html('class="tab-pane {}" id="{}"', active, slug)


@register.simple_tag(takes_context=True)
def active_link(context: Context, slug):
    active = "active" if slug == context["active_tab_slug"] else ""
    return format_html('class="nav-link {}"', active)


def _needs_agreement(component, user: User) -> bool:
    if not component.effective_agreement:
        return False
    return not ContributorAgreement.objects.has_agreed(user, component)


@register.simple_tag(takes_context=True)
def needs_agreement(context: Context, component):
    return _needs_agreement(component, context["user"])


@register.simple_tag(takes_context=True)
def show_contributor_agreement(context: Context, component):
    if not _needs_agreement(component, context["user"]):
        return ""

    return render_to_string(
        "snippets/component/contributor-agreement.html",
        {
            "object": component,
            "next": context["request"].get_full_path(),
            "user": context["user"],
        },
    )


@register.simple_tag(takes_context=True)
def get_translate_url(context: Context, obj, glossary_browse=True) -> str:
    """Get translate URL based on user preference."""
    if isinstance(obj, BaseStats) or not hasattr(obj, "get_translate_url"):
        return ""
    if glossary_browse and hasattr(obj, "component") and obj.component.is_glossary:
        name = "search"
    else:
        name = context["user"].profile.translation_editor_view
    return reverse(name, kwargs={"path": obj.get_url_path()})


@register.simple_tag
def get_listing_columns(user: User | AnonymousUser) -> set[str]:
    """Get columns to show in object listings based on user preference."""
    if user.is_authenticated:
        return set(user.profile.listing_columns)
    return set(DEFAULT_LISTING_COLUMNS)


@register.simple_tag
def get_search_url(obj) -> str:
    """Get translate URL based on user preference."""
    if not hasattr(obj, "get_url_path"):
        # Ghost translation
        return ""
    return reverse("search", kwargs={"path": obj.get_url_path()})


@register.simple_tag(takes_context=True)
def get_browse_url(context: Context, obj):
    """Get translate URL based on user preference."""
    # Project listing on language page
    if "language" in context and isinstance(obj, Project):
        project_language = ProjectLanguage(obj, context["language"])
        return project_language.get_absolute_url()

    return obj.get_absolute_url()


@register.simple_tag(takes_context=True)
def init_unique_row_id(context) -> str:
    context["row_uuid"] = get_random_identifier()
    return ""


@register.simple_tag(takes_context=True)
def get_unique_row_id(context: Context, obj) -> str:
    """Get unique row ID for multiline tables."""
    return f"{context['row_uuid']}-{obj.pk}"


@register.simple_tag
def get_filter_name(name: str) -> str:
    return str(FILTERS.get_filter_name(name))


def get_alert_css_class(icon_name: str, css_class: str = "") -> str:
    if css_class:
        return css_class
    if icon_name == "state/ghost.svg":
        return "grey"
    if icon_name == "state/alert.svg":
        return "red"
    return ""


def translation_alerts(
    translation: Translation | ProjectLanguage | GhostTranslation,
) -> Iterable[tuple[str, StrOrPromise, str | None, str]]:
    if translation.is_source:
        yield (
            "state/source.svg",
            gettext("This language is used for source strings."),
            None,
            "",
        )


@register.filter
def visible_billing_alerts(
    alerts: Iterable[LibreCheckAlert], user: User
) -> list[LibreCheckAlert]:
    """Apply diagnostic visibility to the Libre-hosting checklist as well."""
    items = list(alerts)
    visible_ids = {
        alert.pk
        for alert in filter_visible_alerts((item.alert for item in items), user)
    }
    return [item for item in items if item.alert.pk in visible_ids]


@register.filter
def visible_libre_checks(checks: Iterable[LibreCheck], user: User) -> list[LibreCheck]:
    """Hide Libre-hosting checklist rows for objects the user cannot access."""
    return [
        check
        for check in checks
        if (check.project is None or user.can_access_project(check.project))
        and (check.component is None or user.can_access_component(check.component))
        and (
            check.restricted_components is None
            or any(
                user.can_access_component(component)
                for component in check.restricted_components
            )
        )
    ]


def component_alerts(
    component: Component,
    user: User,
) -> Iterable[tuple[str, StrOrPromise, str | None, str]]:
    if component.is_repo_link:
        yield (
            "state/link.svg",
            (
                gettext("This component is linked to the %(target)s repository.")
                % {"target": component.linked_component}
                if user.has_perm("meta:vcs.view", component)
                else gettext("This component uses a linked repository.")
            ),
            None,
            "",
        )

    if filter_visible_alerts(component.all_problem_alerts, user):
        yield (
            "state/alert.svg",
            gettext("Fix this component to clear its diagnostics."),
            f"{component.get_absolute_url()}#alerts",
            "",
        )

    if component.locked:
        yield ("state/lock.svg", gettext("This translation is locked."), None, "")

    if component.in_progress():
        yield (
            "state/update.svg",
            gettext("Updating translation component…"),
            f"{reverse('show_progress', kwargs={'path': component.get_url_path()})}?info=1",
            "",
        )


def project_alerts(
    project: Project,
    user: User,
) -> Iterable[tuple[str, StrOrPromise, str | None, str]]:
    has_alerts = project.__dict__.get("visible_has_alerts")
    if has_alerts is None:
        has_alerts = project.all_problem_alerts.filter_visible_conflicts(user).exists()
    if has_alerts:
        yield (
            "state/alert.svg",
            gettext("Some of the components within this project have diagnostics."),
            None,
            "",
        )

    if project.locked:
        yield ("state/lock.svg", gettext("This translation is locked."), None, "")


def get_alerts(
    *,
    context: Context,
    obj: Translation
    | Component
    | ProjectLanguage
    | Project
    | Workspace
    | GhostProjectLanguageStats
    | GhostCategoryLanguageStats,
    translation: Translation | GhostTranslation | None,
    component: Component | None,
    project: Project | None,
    project_language: ProjectLanguage | None,
) -> Iterable[tuple[str, StrOrPromise, str | None, str]]:
    global_base = context.get("global_base")

    if isinstance(obj, Component) and (priority := obj.priority) in PRIORITY_ICONS:
        selected_svg, css_class, title_text = PRIORITY_ICONS[priority]
        yield f"priorities/{selected_svg}.svg", title_text, None, css_class

    if project_language is not None:
        # For source language
        yield from translation_alerts(project_language)

    if project is not None and context["user"].has_perm("project.edit", project):
        yield ("state/admin.svg", gettext("You administrate this project."), None, "")

    if translation is not None:
        yield from translation_alerts(translation)

    if isinstance(obj, Component) and obj.restricted:
        yield ("state/shield.svg", gettext("Restricted component"), None, "")

    if component is not None:
        yield from (component_alerts(component, context["user"]))
    elif project is not None:
        yield from (project_alerts(project, context["user"]))

    if getattr(obj, "is_ghost", False):
        yield (
            (
                "state/ghost.svg",
                gettext("This translation does not yet exist."),
                None,
                "",
            )
        )
    elif global_base:
        if isinstance(global_base, str):
            global_base = getattr(obj, global_base)
        stats = get_stats(obj)

        count = global_base.source_strings - stats.all
        if count:
            yield (
                (
                    "state/ghost.svg",
                    ngettext(
                        "%(count)s string is not being translated here.",
                        "%(count)s strings are not being translated here.",
                        count,
                    )
                    % {"count": intcomma(count)},
                    None,
                    "",
                )
            )

    if is_shared := getattr(obj, "is_shared", False):
        yield (
            (
                "state/share.svg",
                gettext("Shared from the %s project.") % is_shared,
                None,
                "",
            )
        )


@register.simple_tag(takes_context=True)
def indicate_alerts(
    context: Context,
    obj: Translation
    | Component
    | ProjectLanguage
    | Project
    | Workspace
    | GhostProjectLanguageStats
    | GhostCategoryLanguageStats,
) -> str:
    translation: Translation | GhostTranslation | None = None
    component: Component | None = None
    project: Project | None = None
    project_language: ProjectLanguage | None = None

    if isinstance(obj, (Translation, GhostTranslation)):
        translation = obj
        component = obj.component
        project = component.project
    elif isinstance(obj, Component):
        component = obj
        project = component.project
    elif isinstance(obj, Project):
        project = obj
    elif isinstance(obj, ProjectLanguage):
        project = obj.project
        project_language = obj
    # There is intentionally no project-level alerts for
    # GhostProjectLanguageStats and GhostCategoryLanguageStats as these would
    # be confusing (showing alert or admin icon on ghost containers).

    icons = format_html_join(
        "\n",
        '{}<span class="state-icon {}" title="{}" alt="{}">{}</span>{}',
        (
            (
                format_html('<a href="{}">', url) if url else "",
                get_alert_css_class(icon_name, css_class),
                text,
                text,
                icon(icon_name),
                mark_safe("</a>") if url else "",
            )
            for icon_name, text, url, css_class in get_alerts(
                context=context,
                translation=translation,
                component=component,
                project=project,
                project_language=project_language,
                obj=obj,
            )
        ),
    )

    license_badge = ""
    if (
        component
        and component.effective_license
        and component.effective_license != "proprietary"
    ):
        license_badge = format_html(
            ' <span title="{}" class="license badge">{}</span>',
            component.get_license_display(),
            component.effective_license,
        )

    return format_html("{}{}", icons, license_badge)


@register.filter(is_safe=True)
def markdown(text: str) -> str:
    return format_html('<div class="markdown">{}</div>', render_markdown(text))


@register.filter
def can_dismiss_alert(alert: Alert, user: User) -> bool:
    return alert.can_user_dismiss(user)


@register.filter
def format_commit_author(
    commit, resource: Model, *, viewer: User | AnonymousUser | None = None
) -> str:
    if not can_view_contributor(viewer, resource):
        return commit["author_name"]
    users = User.objects.filter(
        social_auth__verifiedemail__email=commit["author_email"]
    )
    user = users.first()
    if user is None:
        return commit["author_name"]
    return get_user_display(user, True, True, viewer=viewer)


@register.filter
def percent_format(number: float) -> str:
    if number < 0.1:
        percent = 0
    elif number < 1:
        percent = 1
    elif number >= 99.999999:
        percent = 100
    elif number > 99:
        percent = 99
    else:
        percent = int(number)
    return mark_safe(  # ruff: ignore[suspicious-mark-safe-usage]
        # Translators: Formatting of the translation percent, insert non-breakable space if
        # your language expects it before the percent sign.
        pgettext("Translated percents", "%(percent)s%%")
        % {"percent": intcomma(percent)}
    )


number_format = register.filter(number_format)


@register.filter
def trend_format(number: int) -> str:
    if number < 0:
        prefix = "−"
        trend = "trend-down"
    else:
        prefix = "+"
        trend = "trend-up"
    number = abs(number)
    if number < 0.1:
        return "—"
    return format_html(
        '{}{} <span class="{}"></span>',
        prefix,
        percent_format(number),
        trend,
    )


@register.filter
def hash_text(name: str) -> str:
    """Hash text for use in HTML id."""
    return hash_to_checksum(siphash("Weblate URL hash", name.encode()))


@register.filter
def sort_languages(languages: Iterable[Language]) -> list[Language]:
    return sort_unicode(languages, str)


@register.filter
def toggle_sort(column: str, current: str | None) -> str:
    """Reverse an ascending column, or select a column in ascending order."""
    return f"-{column}" if current == column else column


@register.simple_tag
def sort_choices():
    return SORT_CHOICES.items()


@register.simple_tag(takes_context=True)
def render_alert(context: Context, alert: Alert) -> str:
    return alert.render(user=context["user"])


@register.simple_tag
def get_message_kind(tags) -> str:
    return get_message_kind_impl(tags)


@register.simple_tag(takes_context=True)
def get_embed_unit_query(context: Context) -> QueryDict:
    """Select search filters or fallback sorting for embedded unit links."""
    if context.get("include_search") and (params := context.get("query_params")):
        return params
    params = QueryDict(mutable=True)
    if sort_query := context.get("sort_query"):
        params["sort_by"] = sort_query
    return params


@register.simple_tag
def any_unit_has_context(units: Iterable[Unit]) -> bool:
    return any(unit.context for unit in units)


@register.filter(is_safe=True, needs_autoescape=True)
def urlize_ugc(value: str, autoescape: bool = True) -> str:
    """Convert URLs in plain text into clickable links."""
    html = urlize(value, nofollow=True, autoescape=autoescape)
    return mark_safe(html.replace('rel="nofollow"', 'rel="ugc" target="_blank"'))  # ruff: ignore[suspicious-mark-safe-usage]


get_glossary_badge = register.simple_tag(get_glossary_badge)


@register.filter
def object_display_name(obj):
    return obj.get_display_name() if isinstance(obj, Workspace) else obj


@register.simple_tag
def path_object_breadcrumbs(
    path_object, flags: bool = True, resolve_workspace: bool = True
) -> SafeString:
    return format_html_join(
        "\n",
        '<li class="breadcrumb-item"><a href="{}">{}</a></li>',
        get_breadcrumbs(
            path_object,
            flags=flags,
            resolve_workspace=resolve_workspace,
        ),
    )


@register.simple_tag
def path_object_links(path_object, flags: bool = True, resolve_workspace: bool = True):
    return format_html_join(
        "/",
        '<a href="{}">{}</a>',
        get_breadcrumbs(path_object, flags=flags, resolve_workspace=resolve_workspace),
    )


@register.simple_tag
def get_projectlanguage(project: Project, language: Language) -> ProjectLanguage:
    return ProjectLanguage(project=project, language=language)


@register.simple_tag
def get_workflow_flags(translation: Translation | None, component: Component):
    if translation:
        return {
            "suggestion_voting": translation.suggestion_voting,
            "suggestion_autoaccept": translation.suggestion_autoaccept,
            "enable_suggestions": translation.enable_suggestions,
            "restrict_direct_editing": translation.restrict_direct_editing,
            "translation_review": translation.enable_review,
        }
    return {
        "suggestion_voting": component.suggestion_voting,
        "suggestion_autoaccept": component.suggestion_autoaccept,
        "enable_suggestions": component.enable_suggestions,
        "restrict_direct_editing": False,
        "translation_review": component.project.translation_review,
    }


@register.simple_tag
def get_review_workflow(translation: Translation) -> dict:
    """Describe the effective review workflow using the existing policy resolver."""
    project = translation.component.project
    project_review = (
        project.source_review if translation.is_source else project.translation_review
    )
    workflow = translation.workflow_settings
    if not project_review or workflow is None:
        origin = gettext("Project settings")
    elif workflow.project_id is None:
        origin = gettext("Site-wide language customization")
    else:
        origin = gettext("Project-language customization")
    reviews = translation.enable_review
    policy = project.get_commit_policy_description()
    approved_only = project.commit_policy == CommitPolicyChoices.APPROVED_ONLY
    if approved_only and reviews:
        policy = gettext(
            "Only approved translations are written to the translation file."
        )
    elif project.commit_policy == CommitPolicyChoices.ALL or approved_only:
        policy = gettext(
            "All translation states, including those needing editing, "
            "are eligible to be written to the translation file."
        )
    project_language = project.project_languages[translation.language]
    settings_object = project_language if project_review else project
    settings_url = reverse("settings", kwargs={"path": settings_object.get_url_path()})
    if project_review:
        settings_label = gettext("Configure language workflow")
    else:
        settings_url += "#workflow"
        settings_label = (
            gettext("Configure source reviews")
            if translation.is_source
            else gettext("Configure translation reviews")
        )
    return {
        "enabled": reviews,
        "origin": origin,
        "policy": policy,
        "approved_only": approved_only,
        "project": project,
        "project_language": project_language,
        "settings_object": settings_object,
        "settings_url": settings_url,
        "settings_label": settings_label,
    }


@register.simple_tag
def get_review_workflows(
    obj: Translation | ProjectLanguage,
    user: User,
) -> list[dict]:
    """Group language-page workflows by owning project and source/target role."""
    if isinstance(obj, Translation):
        return [get_review_workflow(obj)]
    representatives: dict[tuple[int, bool], Translation] = {}
    for translation in obj.get_translation_set_access(user):
        representatives.setdefault(
            (translation.component.project_id, translation.is_source), translation
        )
    show_project = any(
        project_id != obj.project.pk for project_id, _ in representatives
    )
    return [
        {
            **get_review_workflow(translation),
            "role": gettext("Source strings")
            if translation.is_source
            else gettext("Translations"),
            "show_project": show_project,
        }
        for translation in sorted(
            representatives.values(),
            key=lambda item: (
                item.component.project_id != obj.project.pk,
                item.component.project.name,
                item.component.project_id,
                item.is_source,
            ),
        )
    ]


@register.simple_tag
def list_objects_number(
    value: int,
    search_url: str | None = None,
    translate_url: str | None = None,
    query: str = "",
    css: str | None = None,
    show_zero: bool = False,
):
    value_formatted: str | SafeString
    url_start: str | SafeString
    url_end: str | SafeString
    url_start = url_end = ""
    if value == 0 and not show_zero:
        value_formatted = format_html(
            """<span class="visually-hidden">{}</span>""", value
        )
    else:
        if search_url or translate_url:
            url_start = format_html(
                '<a href="{url}?{query}">',
                url=translate_url or search_url,
                query=query,
            )
            url_end = mark_safe("</a>")
        value_formatted = intcomma(value)
    return format_html(
        """
        <td class="number {css}" data-value="{value}">
            {url_start}
            {value_formatted}
            {url_end}
        </td>
        """,
        url_start=url_start,
        url_end=url_end,
        css=css if css is not None else "",
        value=value,
        value_formatted=value_formatted,
    )


@register.simple_tag
def list_objects_percent(
    percent: float,
    value: int,
    total: int,
    checks: int,
    search_url: str | None = None,
    translate_url: str | None = None,
    query: str = "",
    css: str | None = None,
):
    url_start: str | SafeString
    url_end: str | SafeString
    percent_formatted: str | SafeString
    if search_url or translate_url:
        url_start = format_html(
            '<a href="{url}?{query}">',
            url=translate_url or search_url,
            query=query,
        )
        url_end = mark_safe("</a>")
    else:
        url_start = url_end = ""

    if value and value == total and checks == 0:
        percent_formatted = format_html(
            """<span class="green" title="{}">{}</span>""",
            ngettext(
                "Completed translation with %(count)s string",
                "Completed translation with %(count)s strings",
                total,
            )
            % {"count": intcomma(total)},
            icon("check.svg"),
        )
    elif value == 0 and total == 0:
        percent_formatted = format_html(
            """<span class="green" title="{}">{}</span>""",
            gettext("No strings to translate"),
            icon("check.svg"),
        )
    else:
        percent_formatted = percent_format(percent)
    return format_html(
        """
        <td class="number {css}" data-value="{percent}" title="{value_formatted}">
            {url_start}
            {percent_formatted}
            {url_end}
        </td>
        """,
        url_start=url_start,
        url_end=url_end,
        css=css,
        percent=f"{percent:f}",
        percent_formatted=percent_formatted,
        value_formatted=gettext("%(value)s of %(all)s")
        % {"value": intcomma(value), "all": intcomma(total)},
    )


@register.inclusion_tag("snippets/info.html", takes_context=True)
def show_info(  # ruff: ignore[too-many-parameters]
    context: Context,
    *,
    workspace: Workspace | None = None,
    project: Project | None = None,
    component: Component | None = None,
    translation: Translation | None = None,
    language: Language | None = None,
    componentlist: ComponentList | None = None,
    stats: BaseStats | None = None,
    metrics: MetricsWrapper | None = None,
    show_source: bool = False,
    show_global: bool = False,
    show_full_language: bool = True,
    top_users: QuerySet[Profile] | None = None,
    total_translations: int | None = None,
    contributor_scope: ContributorScope | None = None,
):
    """
    Render project information table.

    This merely exists to be able to pass default values to {% include %}.
    """
    user = context["user"]
    directory_access = can_browse_users(user)
    if contributor_scope is None and not componentlist:
        contributor_scope = translation or component or project or language or workspace
        if project and language and not (translation or component):
            contributor_scope = ProjectLanguage(project, language)
    contributor_url = (
        reverse("user_list")
        if (show_global or componentlist) and directory_access
        else None
    )
    scoped_top_users: list[RankedContributor] = []
    if contributor_scope and can_view_contributor_ranking(user, contributor_scope):
        contributor_url = reverse(
            "contributor_list", kwargs={"path": contributor_scope.get_url_path()}
        )
        if (
            isinstance(
                contributor_scope,
                (Project, ProjectLanguage, Language, Workspace, WorkspaceLanguage),
            )
            and ContributorCollection.is_ready()
        ):
            scoped_top_users = load_ranked_contributors(
                contributor_ranking(user, contributor_scope, top_only=True)[:10]
            )
    return {
        "user": user,
        "profile_viewer": user,
        "can_browse_users": directory_access,
        "workspace": workspace,
        "project": project,
        "component": component,
        "translation": translation,
        "language": language,
        "componentlist": componentlist,
        "stats": stats,
        "metrics": metrics,
        "show_source": show_source,
        "show_global": show_global,
        "show_full_language": show_full_language,
        "top_users": scoped_top_users or top_users,
        "contributor_url": contributor_url,
        "top_contributor_url": contributor_url if scoped_top_users else None,
        "can_view_top_users": bool(scoped_top_users)
        or (
            top_users is not None
            and can_view_contributor(user, translation or component or project)
        ),
        "total_translations": total_translations,
    }


format_json = register.filter(is_safe=True)(format_json)


@register.filter(is_safe=True)
def format_headers(value: dict[str, str]) -> str:
    return format_html_join(mark_safe("<br>"), "<b>{}</b>: {}", value.items())


class PaginationQuery(NamedTuple):
    params: QueryDict
    items: list[tuple[str, list[str]]]
    fragment: str


@register.simple_tag(takes_context=True)
def get_pagination_query(context: Context, page: Page) -> PaginationQuery:
    """Share filters, sorting, and the active tab between links and forms."""
    params = context.get("query_params")
    if params is None:
        request = context.get("request")
        params = request.GET if request is not None else QueryDict()
    params = params.copy()
    if sort_by := getattr(page.paginator, "sort_by", None):
        params["sort_by"] = sort_by
    anchor = context.get("anchor")
    # Resolve lists in Python so a query parameter named "lists" cannot shadow it.
    return PaginationQuery(params, list(params.lists()), f"#{anchor}" if anchor else "")


@register.inclusion_tag("snippets/last-changes-content.html")
def format_last_changes_content(
    last_changes: Iterable[Change],
    user: str | User | AnonymousUser,
    in_email: bool = False,
    debug: bool = False,
    search_url: str | None = None,
    offset: int | None = None,
    translate_url: str | None = None,
    full_content: bool = False,
    *,
    editor_unit_id: int | None = None,
) -> dict[str, Any]:
    """
    Format last changes content for display.

    This is a simplified version of the prepare_last_changes_context function.
    """
    # ruff: ignore[import-outside-top-level]
    from weblate.trans.change_display import (
        get_change_history_context,
    )

    if user is None or isinstance(user, str):  # e.g in email digest
        user = AnonymousUser()

    last_changes = with_mention_users(last_changes)
    user = prepare_contributor_visibility(user, last_changes)
    processed_changes = []
    for change in last_changes:
        has_detail = change.pk is not None
        # Permissions
        can_revert = (
            has_detail
            and change.can_revert()
            and user.has_perm("unit.edit", change.unit)
        )
        can_block_user = (
            change.user
            and not change.user.is_anonymous
            and change.project
            and change.user != user
            and user.has_perm("project.permissions", change.project)
        )

        processed_changes.append(
            {
                "change": change,
                "show_change_link": has_detail and not full_content,
                "show_notification_link": has_detail and debug,
                "can_open_related": not in_email
                and (
                    change.unit_id != editor_unit_id
                    if change.unit_id
                    else bool(change.screenshot_id or change.path_object)
                ),
                "permissions": {
                    "can_revert": can_revert,
                    "can_block_user": can_block_user,
                },
                "ip_address": change.get_ip_address() if user.is_superuser else None,
                "origin": change.get_origin_display()
                if can_view_contributor(user, change)
                else None,
                "origin_description": change.get_origin_description()
                if can_view_contributor(user, change)
                else None,
                "history_data": get_change_history_context(
                    change,
                    include_private_details=bool(user.is_authenticated),
                    viewer=user,
                    list_preview=not full_content,
                ),
            }
        )
    return {
        "changes_with_context": processed_changes,
        "profile_viewer": user,
        "subscription_user": user if in_email else None,
        "in_email": in_email,
        "query_params": QueryDict(search_url or ""),
        "offset": offset if search_url else None,
        "translate_url": translate_url,
    }


@register.simple_tag
def get_git_export_example_url() -> str:
    url = reverse(
        "git-export",
        kwargs={
            "path": ["PROJECT", "COMPONENT"],
            "git_request": "info/refs",
        },
    )
    # Strip trailing info/refs part:
    return url[:-9]


@register.filter(is_safe=True)
def object_link(obj) -> str:
    return format_html('<a href="{}">{}</a>', obj.get_absolute_url(), str(obj))
