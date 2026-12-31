.. _workspaces:

Workspaces
==========

Workspaces group related translation projects. They sit above projects and
provide a shared place for project listings, workspace-scoped access control,
and billing details when the billing module is enabled.

Workspace membership does not grant access to translate or manage projects in
the workspace. Project access is still controlled by the project access control
settings and project teams, see :ref:`acl`.

The workspace page lists projects in that workspace that you can access.
Members of the :guilabel:`Project creators` team can open the workspace to add
projects even when they have access to none of its existing projects.

.. image:: /screenshots/workspace-projects.webp

Signed-in users can also review grouped project and component findings on the
workspace :guilabel:`Diagnostics` tab. See :ref:`diagnostics-overviews`.

Signed-in users can open :guilabel:`Projects` ↓ :guilabel:`My workspaces` to
list workspaces where they have an explicit workspace-team assignment. This
list also includes workspaces containing a watched project when the workspace
contains more than one project in total. Public project access or site-wide
management access alone does not add workspaces to this list.

When at least two workspaces match these rules, a :guilabel:`Workspaces` menu
appears in the global navigation. It shows up to ten workspaces ordered by name,
with a :guilabel:`My workspaces` link to the full listing. Workspace navigation
does not grant additional access to projects.

Site managers can list all workspaces in the management interface at
:guilabel:`Manage` ↓ :guilabel:`Workspaces`.

.. image:: /screenshots/workspaces.webp

Workspace statistics aggregate all owned and shared content, including projects
and restricted components that you cannot access. Project listings and actions
remain permission-filtered. See
:ref:`statistics access filtering <statistics-access-filtering>`.

The :guilabel:`Languages` tab lists language statistics across workspace
projects. Select a language to open its translation overview, then use
:guilabel:`Translate`, :guilabel:`Zen`, or a review status link to work across
projects while keeping the workspace and language selected. Each translation
uses its project's workflow and permissions.

As on project pages, language statistics and component listings include shared
components. Workspace language search, translation, and review actions cover
owned components only. Open a shared component's translation individually to
work on it. Aggregate statistics retain the visibility rules described above;
translation listings and actions remain permission-filtered.

The workspace :guilabel:`Files` menu downloads a ZIP archive of owned
components that you can access and have permission to download. Workspace
membership does not bypass project access control or component restrictions.
The menu also provides :guilabel:`Upload translation` guidance. Uploading at
workspace level is not supported; select a project and open an individual
translation to upload a file.

Users who can edit translations in an accessible project can choose
:guilabel:`Operations` ↓ :guilabel:`Search and replace` to replace text across
permission-filtered owned project content in the workspace. The existing
:ref:`search-replace` preview and confirmation workflow applies.

.. _workspace-removal:

Workspace removal
-----------------

Users with the :guilabel:`Edit workspace settings` permission can remove a
workspace from :guilabel:`Operations` ↓ :guilabel:`Organize or remove`.

Only empty workspaces can be removed. Move or remove all projects in the
workspace first. Workspaces associated with billing cannot be removed.

.. _workspace-project-creation:

Project creation and moves
--------------------------

Projects can be created with or without a workspace:

* Creating a project in a workspace requires the
  :guilabel:`Add projects to workspace` permission for that workspace.
* Creating a project without a workspace requires the site-wide
  :guilabel:`Add new projects` permission.

When creating a project with the :ref:`api`, pass the workspace UUID in the
``workspace`` field.

Existing projects can be moved between workspaces from the project
:guilabel:`Organize` tab or by changing the ``workspace`` field with the
:ref:`api`. Moving a project requires permission to edit the project and the
:guilabel:`Edit workspace settings` permission for the source and target
workspace. The target workspace also requires the
:guilabel:`Add projects to workspace` permission. Moving a project out of a
workspace also requires the site-wide :guilabel:`Add new projects` permission.

If the target workspace's billing plan permits only public content, the
project must use :guilabel:`Public` access and have no restricted components.
An API request may make a project public and move it in the same update, but
restricted components must be made public separately. Superusers retain their
exemption from this access restriction; billing validity and project-slot
limits still apply.

Existing incompatible projects are not changed automatically. On Hosted Weblate,
the Libre hosting checklist reports non-public projects and restricted
components for administrator review.

.. _workspace-settings:

Workspace settings
------------------

Workspace settings define workspace identity and defaults inherited by projects
and components.

.. _workspace-name:

Workspace name
++++++++++++++

The workspace name appears on the dashboard, in workspace listings and
selectors, and in project navigation.
Turn off :guilabel:`Name workspace automatically` to enter your own name.
In manual mode, leave the name blank to display the workspace UUID.

.. _workspace-name-managed:

Name workspace automatically
++++++++++++++++++++++++++++

Automatic naming is enabled by default for new workspaces. Weblate uses the
billing customer name when available. Otherwise, a workspace containing exactly
one project with :guilabel:`Public` access uses that project's current name.
All other workspaces without a billing customer name display their UUID.

.. _workspace-propagation-scope:

Translation propagation scope
+++++++++++++++++++++++++++++

Select where :ref:`translation-propagation` shares translations of matching
strings:

* :guilabel:`Project` (default): components within the same project.
* :guilabel:`Workspace`: components across all projects in this workspace.
* :guilabel:`Matching component name within workspace`: components with the
  same exact, case-sensitive display name across projects in this workspace.
  Component slugs and categories do not affect matching.

Projects without a workspace always use project-wide propagation. Components
can still opt out using :ref:`component-allow_translation_propagation`.
Propagation requires permission to edit each destination string and preserves
translation authorship. Approved translations retain their state only when
reviews are enabled at the destination and the initiating user has permission
to review there. Otherwise, the text is propagated as translated, awaiting
review where enabled. Changing the scope does not synchronize existing
translations.

The :ref:`check-inconsistent` and :ref:`check-reused` checks follow this scope.
Cross-project check comparisons require both projects to use Public or Protected
access control. Private and Custom projects compare strings only within their
own project. Restricted components keep their existing visibility boundaries.

.. _workspace-use-workspace-tm:

Use workspace translation memory
++++++++++++++++++++++++++++++++

Whether projects in this workspace can use translation memory shared within the
workspace. Individual projects also have to enable workspace translation memory.

.. _workspace-contribute-workspace-tm:

Contribute to workspace translation memory
++++++++++++++++++++++++++++++++++++++++++

Whether projects in this workspace can contribute translations to the workspace
translation memory. Individual projects also have to enable contribution.

Users with permission to edit the workspace can open
:guilabel:`Operations` ↓ :guilabel:`Translation memory` to browse, download,
delete, or rebuild automatically created workspace translation-memory entries.
See :ref:`memory-user`.

.. _workspace-license:

Translation license
+++++++++++++++++++

Default translation license for projects and components in this workspace.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-license`

.. _workspace-agreement:

Contributor license agreement
+++++++++++++++++++++++++++++

Default contributor license agreement for projects and components in this
workspace. Markdown can be used for text formatting or inserting links.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-agreement`

.. _workspace-new-lang:

Adding new translation
++++++++++++++++++++++

Default behavior for requests to create new translations in projects and
components in this workspace.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-new_lang`

.. _workspace-language-code-style:

Language code style
+++++++++++++++++++

Default language code style for translations created by Weblate in projects
and components in this workspace.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-language_code_style`

.. _workspace-secondary-language:

Secondary language
++++++++++++++++++

Default secondary language to show together with the source language while
translating projects and components in this workspace.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`secondary-languages`
   * :ref:`component-secondary_language`

.. _workspace-check-flags:

Translation flags
+++++++++++++++++

Workspace-level translation flags. These are merged with project, component,
and translation flags instead of being inherited as a replacement.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`custom-checks`

.. _workspace-commit-message:
.. _workspace-add-message:
.. _workspace-delete-message:
.. _workspace-merge-message:
.. _workspace-addon-message:
.. _workspace-pull-message:

Commit, add, delete, merge, add-on, and merge request messages
++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

Default commit and merge request message templates for projects and components
in this workspace. These templates use the same markup as component message
settings.

The built-in defaults follow Conventional Commits and include
Weblate links where available. Use :guilabel:`Restore site default` next to a
message editor to restore the current installation default for that message.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`markup`
   * :ref:`component-commit_message`

.. _workspace-inherited-settings:

Settings inheritance
--------------------

Settings inheritance lets common defaults be configured once and reused in
lower scopes:

* Workspaces define defaults for projects in the workspace.
* Projects define defaults for categories and components in the project.
* Categories define defaults for nested categories and components in the
  category.
* Components use the effective value from the nearest inherited scope unless
  inheritance is disabled for that setting.

This is available for translation license, contributor license agreement,
adding new translations, language code style, secondary language, enforced
checks, and commit message templates.

Project, category, and component settings expose :guilabel:`Inherit from
workspace`, :guilabel:`Inherit from project`, or :guilabel:`Inherit from
category` checkboxes for these values. When inheritance is enabled, the
inherited value is shown in the settings form; disable inheritance and save to
edit the stored override value.

Translation flags are handled differently. Workspace, project, category,
component, and translation flags are merged, so each level can add flags
without replacing the lower levels.

When a workspace is created, these defaults are copied from the current
installation defaults. Later changes to installation defaults do not update
existing workspaces.

Workspace-less projects also store their own defaults when created and do not
inherit from a workspace unless moved into one and configured to inherit.

When upgrading existing installations, Weblate consolidates matching settings:
if all components in a project use the same value, the value is moved to the
project and those components inherit it. The same consolidation is then applied
from projects to workspaces. Category settings are initialized to inherit from
their parent and matching explicit child overrides can be consolidated to the
category. Differing values remain configured directly on the lower scope.

.. seealso::

   * :ref:`workspace-settings`
   * :ref:`project`
   * :ref:`component`

.. _workspace-acl:

Workspace access control
------------------------

Workspaces have workspace-scoped teams. These teams control workspace-level
actions only; they do not grant translation access to the projects in the
workspace.

.. image:: /screenshots/workspace-access.webp

The default workspace teams are:

`Owners`
    Can edit workspace settings, add projects to the workspace, manage
    workspace access, and :ref:`manage workspace billing <workspace-billing>`.

`Project creators`
    Can add projects to the workspace.

Users can still view a workspace page when they can access at least one project
in that workspace. This does not grant billing access or permission to add more
projects.

.. _workspace-billing:

Billing
-------

When :ref:`billing` is enabled, a billing plan is assigned to a workspace.
Projects in that workspace count against the workspace billing plan.

A billing customer name takes precedence over a project-derived name when
:ref:`workspace-name-managed` is enabled.

Users with the :guilabel:`Edit workspace settings` permission (``workspace.edit``)
for the workspace can view and pay its billing plan, disable recurring payments,
and terminate the plan. Termination requires an active or trial billing plan
and a workspace with no projects. Billing notification e-mails are sent to these
users.

When the last project is removed and no active workspace owner has recorded
activity in the past 90 days, Weblate gives the project's administrators
workspace ownership. Sign-ins, recorded account use, and history changes
attributed to the owner count as activity. Newly created accounts without a
sign-in have a 90-day grace period. Weblate records authenticated account use
even when :setting:`INACTIVE_ACCOUNT_EXPIRY` is disabled.
This also applies when another workspace manager or site-wide billing manager
can manage the plan. Removing the last project does not revoke workspace
memberships granted previously.

Administrative plan overrides, trial extensions, and Libre hosting approvals
require the site-wide :guilabel:`Manage billing` permission (``billing.manage``).

Billing is optional. Workspaces are still available when the billing module is
not installed.

Upgrading from billing owners
-----------------------------

Older Weblate versions stored billing owners directly on billing plans. These
users are migrated to the workspace :guilabel:`Owners` team for the workspace
covered by the billing plan.

.. seealso::

   * :ref:`adding-projects`
   * :ref:`access-control`
   * :ref:`billing`
   * :ref:`api`
