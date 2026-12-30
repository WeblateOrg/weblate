# Copyright © Michal Čihař <michal@weblate.org>
#
# SPDX-License-Identifier: GPL-3.0-or-later

from django import template

register = template.Library()


@register.simple_tag(takes_context=True)
def perm(context, permission, obj=None):
    try:
        user = context["user"]
    except KeyError as error:
        msg = f"Missing user in context, cannot check permission {permission}"
        raise ValueError(msg) from error
    return user.has_perm(permission, obj)


@register.filter
def can_access_project(user, project):
    return user.can_access_project(project)


@register.filter
def can_access_component(user, component):
    return user.can_access_component(component)
