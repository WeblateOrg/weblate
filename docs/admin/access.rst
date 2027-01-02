.. _access-control:

Access control
==============

Weblate comes with a fine-grained privilege system to assign user permissions
for the whole instance with predefined roles, or by assigning one or more
groups of permissions to users for everything, or individual projects, components,
glossaries, and so on.

.. _acl:

Project access control
----------------------

.. note::

    Projects running the gratis Libre plan on Hosted Weblate are always
    :guilabel:`Public`. You can switch to the paid plan if you want to restrict
    access to your project.

Limit user access to individual projects by selecting a different
:ref:`project-access_control` setting. The available options are:

:guilabel:`Public`
   Visible to everybody.

   Any authenticated user can contribute.

   VCS repository might be exposed to everybody.

   **Choose this for open-source projects, or when your Weblate instance is private or locked-down.**
:guilabel:`Protected`
   Visible to everybody.

   Only chosen users can contribute.

   Only chosen users can access VCS repository.

   **Choose this to gain visibility, but still have control over who can contribute.**
:guilabel:`Private`
   Visible only to chosen users.

   Only chosen users can contribute.

   Only chosen users can access VCS repository.

   **Choose this for projects that should not be exposed publicly at all.**
:guilabel:`Custom`
   Visible only to chosen users.

   Only chosen users can contribute.

   Only chosen users can access VCS repository.

   Not available on Hosted Weblate.

   You will have to set up all the permissions using :ref:`custom-acl`.

   **Choose this on your own Weblate instance if you want to define access in a specific, finely customizable way.**

:guilabel:`Access control` can be changed in the :guilabel:`Access` tab of the
configuration (:guilabel:`Operations` ↓ :guilabel:`Settings`) of each respective
project.

.. image:: /screenshots/project-access.webp

The default can also be changed by setting :setting:`DEFAULT_ACCESS_CONTROL`.

Private and Custom projects can make their :ref:`project-public_sharing`
engage pages and status widgets anonymously accessible without making the rest
of the project public. Public sharing is disabled by default for these projects.

.. _statistics-access-filtering:

.. note::

    Aggregate statistics include `Private` projects and
    :ref:`restricted components <component-restricted>`, including in
    site-wide, language, and workspace summaries. Object listings, names, and
    actions in the web interface and API remain permission-filtered, so these
    aggregates do not grant access to the underlying projects or components.

.. note::

    Generic incoming :ref:`notification hooks <hooks>` are an explicit
    compatibility exception to identifier confidentiality. When supplied with
    a matching repository URL, their diagnostic response includes match counts
    and, when an update is scheduled, the project/component slug and API URL.
    This also applies to `Private` projects and restricted components, except
    components managed through an authenticated integration. The API URL does
    not bypass access control, and no project content or credentials are
    included. See :ref:`hooks-target-matching`.

.. note::

    Instance administrators can modify the default permission sets available to users
    in `Public`, `Protected`, and `Private` projects by using :ref:`custom settings <custom-acl>`.

.. seealso::

    :ref:`project-access_control`

Workspace access control
------------------------

Workspace-scoped teams are documented in :ref:`workspace-acl`.

.. _manage-acl:

Managing per-project access control
-----------------------------------

..
   Partly generated using ./manage.py list_permissions

For `Public`, `Protected` and `Private` projects:

Granting users :guilabel:`Manage project access` (see :ref:`privileges`)
allows them to assign other users in `Public`, `Protected` and
`Private` (but not `Custom`) projects via adding them to teams.

When enabling a project feature requires a built-in team name already used by a
custom team, the custom team receives a numeric suffix. Its memberships and
permissions are preserved, and the settings page reports the rename.

Existing teams with duplicate names can still be edited without changing their
names. Saving the project settings repairs duplicate names: a built-in team
keeps its name, and additional teams receive numeric suffixes. Additional
built-in teams become editable custom teams. Memberships and permissions are
preserved, and the settings page reports the renames.

These are the default teams provided with Weblate; teams can
be added or modified by users with sufficient privileges:

`Administration`
    All available permissions for the project.

`Review`
    Approve translations in a review.

    Available only if :ref:`review workflow <reviews>` is on.

For `Protected` and `Private` projects only:

`Translate`
    Translate the project and upload translations made offline.

`Sources`
    Edit source strings (if allowed in the
    :ref:`project settings <component-manage_units>`) and source-string info.

`Languages`
    Manage translated languages (add or remove translations).

`Glossary`
    Manage glossary (add, remove, and upload entries).

`Memory`
    Manage translation memory.

`Screenshots`
    Manage screenshots (add, remove, and associate them to source
    strings).

`Automatic translation`
    Can use automatic translation.

`VCS`
    Manage VCS and access the exported repository.

`Billing`
    Access billing info and settings (see :ref:`billing`).

.. image:: /screenshots/manage-users.webp

These features are available on the :guilabel:`Access control` page in
the project’s menu :guilabel:`Operations` ↓ :guilabel:`Users`.

.. hint::

    You can limit teams to languages or components,
    and assign them designated access roles (see :ref:`privileges`).

Before moving a component to another project, remove it from teams defined in
its current project. Moving a category requires removing its components from
such teams as well. Removing the last component from a team grants its roles to
the whole project, so review the team's membership and roles first.
Weblate blocks deleting a component when it would remove the last component
assignment from a team. Assign another component that will remain, or remove
the team after reviewing its roles and membership, before deleting the component.
This also applies when deleting a category or project would expand a team that
survives the deletion.

Teams left with moved components by an earlier release show those assignments
by component ID. The assignments grant no access to the destination project.
You can remove them through the :doc:`REST API </api>` after reviewing the
effect of an empty component selection on the original project.

.. _team-admins:

Team administrators
+++++++++++++++++++

.. versionadded:: 4.15

Each team can have team administrators, who can add and remove users within the team.
Administrators relying on this designation must satisfy the team's enforced
two-factor authentication. Their team management access is suspended while
they are blocked in any project covered by the team, or while a covered project
requires two-factor authentication they have not configured. For a team covering
multiple projects, the restriction applies to the whole team.

A team administrator cannot have a per-member language limit on the same
team. Remove the administrator designation before limiting a member to
specific languages. To grant team administration, first remove the limit.

If an existing membership has both settings, Weblate suspends team
administration until the conflict is resolved. Restoring a project backup
keeps the language limit and skips the conflicting administrator grant.
Permissions from other teams still apply.

This is useful in case you want to build self-governed teams.

.. _team-audit:

Team audit log
++++++++++++++

Open :guilabel:`Team audit log` from a team's page or from project or workspace
access control. Site administrators can also open it from
:guilabel:`Manage teams`.

The log records team creation, deletion, roles, language and component selection,
enforced two-factor authentication, automatic assignment rules, memberships,
and team administrator changes with the initiating account. Administrator grants
and removals also appear in the affected account's activity log.

Project entries require ``project.edit`` on that project. Workspace entries
require ``workspace.edit_members`` on that workspace. Site administrators can
read all entries, including site-wide team changes. Team administration alone
does not grant access to the detailed audit log.

Stale assignments that have moved outside a scoped team retain their identifiers
without exposing names from another project.

Entries retain team names and changes after a team is deleted. After a project
or workspace is removed, its retained records are available only to site
administrators. Retention follows :setting:`AUDITLOG_EXPIRY`.

Public translation history omits sensitive team membership changes, including
existing records. The detailed audit log starts when this feature is installed;
earlier team-definition changes cannot be reconstructed. Audit entries are
internal security records, separate from portable user settings and backup
contents.

.. _site-wide-team-management:

Site-wide team management
+++++++++++++++++++++++++

Site-wide team management is controlled by the global ``group.edit``
permission. This is a trusted administrative permission which allows creating,
editing, and deleting site-wide teams, including changing their roles and
project, component, component list, and language selections.

Project and component assignments are not limited to projects the team manager
can access directly. A team manager can therefore grant existing team members
access to a private project without gaining direct access to that project.

Treat ``group.edit`` as instance-wide access management, not as permission to
manage only teams or projects already visible to the user. To delegate access
management within a narrower scope, use a project `Administration` team,
workspace administration, or a :ref:`team administrator <team-admins>`. Team
administrators can add and remove users, but cannot change the team's access
scope.

.. _invite-user:

Inviting new users
++++++++++++++++++

Adding existing users will send them invitation to confirm. With
:setting:`REGISTRATION_OPEN` the administrator can also invite new users using
e-mail. Invited users have to complete the registration process to get access
to the project.

An invitation can also include team administration. The invitation states this
explicitly, and the user becomes a team administrator only after accepting it.
Team administrators can add or remove team members.

It is not required to have any site-wide privileges in order to do so, access management
permission on the project’s scope (e.g. a membership in the `Administration`
team) would be sufficient.

.. hint::

   If the invited user missed the validity of the invitation, a new invitation
   has to be created.

The same kind of invitations are available site-wide from the
:ref:`management interface <management-interface>` on the :guilabel:`Users` tab.
Both project administrators and site administrators can also invite multiple
users at once by pasting whitespace-separated e-mail addresses. All
invitations created in one bulk action use the selected team, and site-wide
bulk invites also apply the selected superuser flag.

Use :wladmin:`inviteuser` to send a site-wide invitation from the command line,
including an invitation for the first superuser on a new deployment.

For an individual invitation to a new superuser, select :guilabel:`Superuser
status` and :guilabel:`Allow local password setup`. The recipient opens the
e-mailed invitation link and accepts the invitation. Weblate runs the e-mail
registration pipeline, including any required terms confirmation, and signs
the recipient in to set their initial password. They can then sign in at
``/admin/login/``, even when :ref:`regular password authentication is disabled
<disable-email-auth>`. The invitation link serves
as proof of control of the e-mail address and can be used to create the account
once.

.. _site-wide-user-management:

Opening the :guilabel:`Users` page requires recent identity verification, including
for users with read-only access. Weblate requests a second factor when configured,
or an existing sign-in credential otherwise. Verification remains valid for ten
minutes and is checked again when submitting changes.

Site-wide user management is controlled by the global ``user.edit``
permission. Unlike project access management, this is a trusted administrative
permission which allows editing user accounts across the whole instance. It
includes adding or removing the managed account from any site-wide, workspace,
or project team, and granting or revoking superuser status. Human callers can
apply these changes to their own accounts. Bot accounts require a separate
administrator to manage their accounts. These actions do not require the
:guilabel:`Manage teams` permission or separate authority over the affected team.
The anonymous user and internal service bot accounts cannot be changed through
ordinary user management. Without the global ``user.view`` or ``user.edit``
permission, user search and REST user listings omit non-regular accounts,
including internal bots and :ref:`project API tokens <project-api>`.

Treat ``user.edit`` as effectively equivalent to superuser access, not as a
limited helpdesk permission. To delegate access management within a narrower
scope, use a project `Administration` team or a :ref:`team administrator
<team-admins>` instead.

Site administrators can also disable password authentication for a user. The
:guilabel:`Regenerate API key` option is enabled by default so that the current
personal API key stops working. Clear it only when the current API key should
remain active.

Bulk invitations are processed individually. Invalid addresses and addresses
with an already pending invitation are skipped while valid invitations are
still created and sent.

.. versionchanged:: 5.0

   Weblate now does not automatically create accounts or add users to the
   teams. This is only done after confirmation from the user.

.. _account-security-findings:

Account security findings
+++++++++++++++++++++++++

In :guilabel:`Manage` → :guilabel:`Users`, select :guilabel:`Validate leaked
passwords` to upload a CSV report containing usernames or e-mail addresses and
passwords. This requires the global ``user.edit`` permission and recent identity
verification. Reports and findings are shared with other administrators who have
this permission. Opening the security report or an individual finding also
requires recent identity verification.

The CSV upload form opens on a separate page after identity verification. If
verification expires before the upload is submitted, confirm your identity again
and select the file for another upload. Weblate does not retain uploads rejected
because verification expired.

Weblate detects common delimiters and credential column names automatically.
If detection fails, configure the delimiter, whether the file has a header, and
the column numbers, starting from one. Use UTF-8 files of at most 10 MiB and
50,000 data rows. The uploaded file remains available for configuration for one
hour. Validation runs in the background and redirects to stored findings when
complete. The summary counts unknown or ambiguous accounts, unusable passwords,
malformed or duplicate entries, and matching or nonmatching passwords.

Identifiers are matched against exact usernames, primary e-mail addresses, and
verified secondary e-mail addresses. E-mail matching uses the same normalization
as account recovery. Inactive users and bot accounts are included. Ambiguous
identifiers are not used for password resets. Only confirmed matches become
findings. Passwords are never displayed or stored in findings; the uploaded
credentials are temporarily encrypted and deleted after processing or expiry.

The :guilabel:`Security report` link appears once findings or validation reports
exist. Findings remain
available with their history after handling them. Filter by status, type, or
scan. Select :guilabel:`Validation reports` to return to previous uploads,
including reports with no matches and reports still running or that failed.
Reports record the uploaded filename and the administrator who submitted it.
Individual reports include resolved and dismissed findings by default. Finding
history links to each report that detected the issue, and finding details list
these reports under :guilabel:`Detected in reports`. Use the breadcrumbs to move
between user management, the security report, validation reports, and findings.

Open findings on the current page are selected by default. Select or clear
checkboxes in the browser, then submit an action. Actions apply only to checked
findings shown on that page; selections do not carry across pages. Bulk actions
require confirmation:

* :guilabel:`Reset passwords for selected accounts` disables matching local
  passwords, invalidates
  sessions, revokes all API tokens, and notifies accounts with an e-mail address.
  Single sign-on and two-factor authentication settings are preserved. Passwords
  changed since validation are skipped and their obsolete findings resolved.
* :guilabel:`Dismiss selected findings` records the administrator's decision
  without changing credentials or notifying the account. A later upload confirming the exposure
  reopens the finding; retrying the same scan does not.

The deployment check ``weblate.W052`` warns while open findings exist. Resolve or
dismiss them in the report to clear the warning. A matching credential establishes
that the current password was present in the report; it does not establish where
it was exposed.

An upgrade check also reports verified e-mail addresses that match their
account's primary address only under the database's former locale-sensitive
comparison. These findings indicate a possible earlier account compromise.
The address remains usable until an administrator reviews the finding. The
:guilabel:`Remove lookalike e-mail identities and reset selected accounts`
action removes the suspect verified address and associated sign-in identity,
disables the account password, invalidates sessions, revokes API tokens, and
notifies the primary address. Dismiss a finding only after confirming that the
address is intentionally linked to the account.

.. _block-user:

Blocking users
++++++++++++++

.. versionadded:: 4.7

If users misbehave in your project, you can block them from contributing.
Blocked users cannot access the project or use their project permissions,
including project administration permissions and permissions granted by teams
limited to its components or component lists. Site superusers are exempt.

Blocking preserves team memberships. Permissions granted by those memberships
apply again when the block expires or is removed. Blocking does not cancel
background work that was already authorized or remove existing administrative
configuration, such as add-ons.

Remove a user's project administration or team administration rights before
blocking them. Weblate rejects new blocks on administrators and direct
administrative team assignments to users blocked in a covered project. Changes
to broader team roles or project scope can still create such a combination;
the block continues to suppress project permissions in that case. Project
blocks do not revoke independent workspace permissions.

.. _cleanup-user-contributions:

Cleaning up user contributions
++++++++++++++++++++++++++++++

When blocking spam or abusive accounts, project administrators can also clean
up the user's existing contributions in that project. Use
:guilabel:`Operations` ↓ :guilabel:`Users`, block the user, and select the
cleanup actions in the block form. For users who are already blocked, use
:guilabel:`Clean up user contributions` in the blocked users list.

The available cleanup actions are:

* :guilabel:`Revert user edits` reverts the latest editable translations by
  the user.
* :guilabel:`Reject user suggestions` rejects pending suggestions by the user.
* :guilabel:`Delete user comments` deletes comments by the user.

Site administrators with the site-wide ``user.edit`` permission can perform
the same bulk cleanup across all projects from the
:ref:`management interface <management-interface>` on the :guilabel:`Users`
tab. Open the user's profile, select the :guilabel:`Edit` tab, and use
:guilabel:`Contribution cleanup`.

Per-project permission management
+++++++++++++++++++++++++++++++++

You can set your projects to :guilabel:`Protected` or :guilabel:`Private` (see
:ref:`acl`), and :ref:`manage users access <manage-acl>` per-project.

By default this prevents Weblate from granting access provided by
`Users` and `Viewers` :ref:`default teams <default-teams>` due to these teams’
own configuration. This doesn’t prevent you from granting permissions to those
projects site-wide by altering default teams, creating a new one, or creating
additional custom settings for individual component as described in :ref:`custom-acl` below.

One of the main benefits of managing permissions through the Weblate
user interface is that you can delegate it to other users without giving them
the superuser privilege. In order to do so, add them to the `Administration`
team of the project.

This project-scoped delegation is separate from the site-wide ``user.edit``
permission. Membership in a project `Administration` team allows managing
access only for that project, while ``user.edit`` grants site-wide user
management in the Weblate UI and API and should be assigned only to fully
trusted site administrators.

.. _project-api:

Per-project access tokens
+++++++++++++++++++++++++

.. versionadded:: 4.10

You can define project-scoped access tokens in :guilabel:`API access` tab. The
API tokens can have expiry date set, and their permissions can be customized by
team memberships same as with users. Weblate generates the bot account
username, e-mail address, and ``is_bot`` flag; these fields are read-only.

Deleting a project revokes its tokens unless they still belong to a team defined
by another project. Token display names do not affect revocation. Billing access
preservation when deleting the last project never promotes bot accounts to
workspace owners.

.. seealso::

   * :ref:`api-tokens`
   * :ref:`expiring-accounts`
   * :ref:`site-api-tokens`

.. _site-api-tokens:

Site-wide API tokens
++++++++++++++++++++

.. versionadded:: 2026.12

.. note::

   This feature is unavailable on Hosted Weblate.

Site administrators can create site-wide API tokens in the
:ref:`management-interface` under :guilabel:`API tokens`. These credentials are
intended for instance-level automation such as scraping
:http:get:`/api/metrics/`.

Every token must belong to at least one site-wide team, chosen when the token is
created and adjustable later from the pencil dialog. Weblate generates the bot
account username, e-mail address, and ``is_bot`` flag; these fields are
read-only. For metrics-only access,
create a site-wide team with no roles (for example `Monitoring`) and assign the
token to it. :http:get:`/api/metrics/` returns whole-server counts and is not
limited by team membership.

Token keys use the ``wls_`` prefix. The secret is shown once after creation. To
replace a leaked secret, delete the token and create another. Deleting the
underlying user account also revokes the token. Once the expiry date passes, the
scheduled background task removes the token the same way as deleting it from the
management interface.

.. seealso::

   * :ref:`api-tokens`
   * :ref:`project-api`
   * :ref:`expiring-accounts`

.. _custom-acl:

Site-wide access control
------------------------

.. note::

   This feature is unavailable on Hosted Weblate.

The permission system is based on roles defining a set of permissions,
and teams linking roles to users and translations, read :ref:`auth-model`
for more details.

The most powerful features of the Weblate’s access control system can be configured
in the :ref:`management-interface`. You can use it to manage permissions of any
project. You don’t necessarily have to switch it to :guilabel:`Custom` :ref:`access
control <acl>` to utilize it. However you must have superuser privileges in
order to use it.

If you are not interested in details of implementation, and just want to create a
simple-enough configuration based on the defaults, or don’t have a site-wide access
to the whole Weblate installation (like on `Hosted Weblate <https://hosted.weblate.org/>`_),
please refer to the :ref:`manage-acl` section.

Site-wide permission management
+++++++++++++++++++++++++++++++

To manage permissions for a whole instance at once, add users to
appropriate :ref:`default teams <default-teams>`:

* `Users` (this is done by default by the
  :ref:`automatic team assignment <autoteam>`).
* `Reviewers` (if you are using :ref:`review workflow <reviews>` with dedicated
  reviewers).
* `Managers` (if you want to delegate most of the management operations to somebody
  else).

You should keep all projects configured as `Public` (see :ref:`acl`), otherwise
the site-wide permissions provided by membership in the `Users` and `Reviewers` teams
won’t have any effect.

You may also grant additional permissions to the default teams. To change a
built-in role for every team using it, customize its permissions as described in
:ref:`default-roles`. For example, adding screenshot permissions to `Power user`
affects the `Users` team and any other teams assigned that role.

To change permissions for only one team, create a custom role and assign it to
that team. Custom roles remain independent of upstream defaults. To reduce a
team's permissions, replace or remove its existing roles as needed; adding a
narrower role does not revoke permissions granted by another role.

You can define some new custom teams as well. If you want to
keep managing your permissions site-wide for these teams, choose an
appropriate value for the :guilabel:`Project selection` (e.g.
:guilabel:`All projects` or :guilabel:`All public projects`).

Custom permissions for languages, components or projects
++++++++++++++++++++++++++++++++++++++++++++++++++++++++

You can create your own dedicated teams to manage permissions for distinct
objects such as languages, components, and projects. Although these teams can
only grant additional privileges, you can’t revoke any permission granted
by site-wide or per-project teams by adding another custom team.

**Example:**

  Restricting translation to `Czech` to a selected set of translators,
  (while keeping translations to other languages public):

  1. Remove the permission to translate `Czech` from all users. In the
     default configuration this can be done by altering the `Users`
     :ref:`default team <default-teams>`. Built-in teams reject this change in
     the team management UI, use the
     :ref:`Django admin interface <admin-interface>` instead.

     .. list-table:: Group `Users`
         :stub-columns: 1

         * - All languages
           - Turned off
         * - Languages
           - All but `Czech`

  2. Add a dedicated team for `Czech` translators.

     .. list-table:: Group `Czech translators`
         :stub-columns: 1

         * - Roles
           - `Power users`
         * - Project selection
           - `All public projects`
         * - All languages
           - Turned off
         * - Languages
           - `Czech`


  3. Add users you wish to give the permissions to into this team.

Management permissions this way is powerful, but can be quite a tedious job.
You can only delegate it to other users by granting them Superuser status.

.. _auth-model:

Users, roles, teams, and permissions
------------------------------------

The authentication models consist of several objects:

`Permission`
    Individual permission defined by Weblate. Permissions cannot be
    assigned to users, only through assignment of roles.
`Role`
    A role defines a set of permissions (and can be reused in several
    places).
`User`
    A user can belong to several teams.
`Group`
    Groups connect roles and users with authentication objects
    (projects, languages, components, and component lists).

.. graphviz::

    graph auth {

        "User" -- "Group";
        "Group" -- "Role";
        "Role" -- "Permission";
        "Group" -- "Project";
        "Group" -- "Language";
        "Group" -- "Components";
        "Group" -- "Component list";
    }

.. note::

  A team can have no roles assigned to it, in that case access to browse the
  project by anyone is assumed (see below).

Project-browsing access
+++++++++++++++++++++++

A user has to be a member of a team linked to the project, or any component
inside that project. Having membership is enough, no specific permissions are
needed to browse the project (this is used in the default `Viewers` team, see
:ref:`default-teams`).

Component-browsing access
+++++++++++++++++++++++++

Granting browsing access to a user in one project gives it access to
any component with derived browsing permissions.
With :ref:`component-restricted` on, ordinary component access requires an
explicit grant. Users with :guilabel:`Edit project settings` permission can
also browse all components in that project.

.. _perm-check:

Scope of teams
++++++++++++++

The scope of the permission assigned by the roles in the teams are applied by
the following rules:

- If the team specifies any :guilabel:`Component list`, all the permissions given to
  members of that team are granted for all the components in the component
  lists attached to the team, and an access with no additional permissions is
  granted for all the projects these components are in. :guilabel:`Components`
  and :guilabel:`Projects` are ignored.

  Weblate blocks deleting the last component list assigned to a team. Remove
  the assignment after reviewing the team's roles and membership, or assign
  another list that will remain. A team with :guilabel:`From component list`
  selected and no assigned lists grants no project or component access.

  Using huge component lists might have a performance impact, please consider
  giving access via projects instead.

- If the team specifies any :guilabel:`Components`, all the permissions given to
  the members of that team are granted for all the components attached to the
  team, and an access with no additional permissions is granted for all the
  projects these components are in. :guilabel:`Projects` are ignored.

- Otherwise, if the team specifies any :guilabel:`Projects`, either by directly
  listing them or by having :guilabel:`Projects selection` set to a value like :guilabel:`All
  public projects`, all those permissions are applied to all the projects, which
  effectively grants the same permissions to access all projects
  :ref:`unrestricted components <component-restricted>`.

- The restrictions imposed by a team’s :guilabel:`Languages` are applied separately,
  when it’s verified if a user has access to perform certain actions. Namely,
  it’s applied only to actions directly related to the translation process itself like
  reviewing, saving translations, adding suggestions, and creating new
  translations. Requesting a language from maintainers does not create a
  translation and remains available outside the team's language selection.

  Individual team memberships can further limit these permissions to selected
  languages. Leaving the per-member language limit empty applies no additional
  limit beyond the team language selection. The same language limit can be set
  when inviting new users to a project team. When a per-member language limit is
  set, the membership grants only permissions that can be evaluated for one of
  those languages. Project-wide, component-wide and global permissions from that
  team are not granted for that member. The limit stays in place and remains
  selectable when the project no longer contains that language.

  Weblate blocks deleting a language that is the last language of a per-member
  or invitation language limit, because an empty limit applies no additional
  limit. Remove the language from the limit after reviewing the membership, or
  add another language that will remain.

Aggregate translation downloads apply these rules to each translation. Project,
category, component, component-list, and workspace archives contain only
components and languages for which the user has :guilabel:`Download translation file`
permission. Restricted components therefore require an explicit component grant
for this permission even when the user can download unrestricted components in
the same project.

- The VCS permissions to commit, push, reset, and update are evaluated on the
  component that owns the repository. A member needs component-wide permission
  on that owner, even when starting an operation from a linked component in
  another project. Permissions on linked components neither grant this authority
  nor restrict the owner's authorized users. A per-member language limit cannot
  grant these permissions.

  Linking a component accepts the owner's authority over the shared checkout.
  Repository operations affect the whole checkout and its linked components.
  They do not grant access to otherwise inaccessible component pages.

  Project-wide repository status and operations include repositories for which
  the member has permission on the owner. Other repositories are listed
  separately and are not inspected or changed. An operation is denied when none
  of the project's repositories are available to it.

- The :guilabel:`Manage reports` permission applies to the complete selected
  report scope. It grants access to report data from restricted components and,
  at workspace scope, private projects even when those descendants are not
  otherwise visible to the user. Grant it only to users trusted with all report
  data in that scope. Complete workspace reports are unavailable to regular
  users until they configure two-factor authentication when any project in the
  workspace enforces it. Superusers and bot accounts are exempt.

- The :guilabel:`Edit component settings` permission allows administrative
  operations that can affect repository contents. For example, users can choose
  files through component settings or install and configure component add-ons.
  An automatic translation add-on can copy translations from an eligible
  restricted source component into a component its manager can access, even if
  that manager can not directly access the source; see :ref:`addons`.
  For a :ref:`linked component <internal-urls>`, these operations use the
  complete shared checkout. Grant this permission only to users trusted by the
  repository owner with that checkout. Ordinary translation permissions do not
  grant this administrative access.

  Changing the component URL slug or category, or moving the component to
  another project, additionally requires the :guilabel:`Edit project settings`
  permission on its current project. Moving it requires that permission on
  the destination project as well.

  Repository-wide VCS permissions protect explicit commit, push, reset, and
  update operations. They are not required for Weblate's normal background
  commit and push of translation changes made through an authorized component.

- The :guilabel:`Edit project settings` permission authorizes persistent
  administration across the project. Project backups contain all components,
  including restricted ones. It also grants direct access to all project
  components and allows editing their settings, deleting them, and changing
  restricted access, subject to billing limits. It does not grant translation,
  review, or download permissions. On restricted components, these action
  permissions must come from a team scoped to the component or a component list
  containing it; project-scoped action permissions do not apply, including for
  project administrators. Project and category add-ons also operate on
  all compatible components in their configured scope. Grant this permission
  only to users trusted with the complete project data and these administrative
  effects.

- Add-on configuration is stored system configuration rather than a delegation
  from the account which saved it. Component add-ons can consume inputs outside
  the destination component when the add-on documents such a source scope. The
  available configuration and the meaning of options such as all compatible
  components do not vary with the administrator who last saved the add-on. The
  add-on continues to run if the configuring user's permissions or account
  later change; review or remove the configuration separately during access
  revocation.

.. hint::

   Use :guilabel:`All languages` or :guilabel:`Project selection`
   to automate inclusion of all languages or projects.

.. image:: /screenshots/team-scope.webp

**Example:**

   A project ``foo`` with the components: ``foo/bar`` and
   ``foo/baz``, with reviewing and management rights, in the
   following team:

   .. list-table:: Group `Spanish Admin-Reviewers`
         :stub-columns: 1

         * - Roles
           - `Review strings`, `Manage repository`
         * - Components
           - foo/bar
         * - Languages
           - `Spanish`


   Members of that team will have these permissions (assuming the default role settings):

   - General (browsing) access to the whole project ``foo`` including both
     components in it: ``foo/bar`` and ``foo/baz``.
   - Review strings in ``foo/bar`` Spanish translation (not elsewhere).
   - Manage VCS for the whole ``foo/bar`` repository e.g. commit pending
     changes made by translators for all languages.

.. _autoteam:

Automatic team assignments
--------------------------

While editing the :guilabel:`Team`, you can specify
:guilabel:`Automatic assignments`, which is a list of regular expressions
used to automatically assign newly created users to a team based on their
e-mail addresses. Rules are evaluated only upon account creation, for every
new user on the instance.

Project and workspace rules share a short matching-time budget for each project
or workspace and for the whole instance. Rules skipped after a budget is used up
are logged. Site-wide rules are evaluated independently.

For project and workspace teams, matching rules create invitations. Users
receive an e-mail identifying automatic team assignment as the source and must
accept the invitation before joining. Pending invitations are also available
in account settings. Accounts without an e-mail address see the invitation
only in account settings. Team managers can see pending invitations.

For site-defined teams, matching users are added directly. This includes the
default teams. Existing memberships are not changed by this behavior.

The most common use-case for the feature is to assign all new users to some
default team. This behavior is used for the default `Users` and `Guest` teams
(see :ref:`default-teams`). Use regular expression ``^.*$`` to match all users.

.. image:: /screenshots/team-automatic-assignments.webp

Another use-case for this option might be to
give some additional privileges to employees of your company by default.
Assuming all of them use corporate e-mail addresses on your domain, this can
be accomplished with an expression like ``^.*@mycompany.com``.

.. note::

    Automatic team assignment to `Users` and `Viewers` is always recreated
    when upgrading from one Weblate version to another. If you want to turn it off, set the regular expression to
    ``^$`` (which won’t match anything).

.. note::

    Bulk inviting through the user interface creates invitations. Existing
    users still have to confirm the invitation before they become team members.

.. _default-roles:

Default teams and roles
-----------------------

After installation, a default set of teams is created (see :ref:`default-teams`).

These roles and teams are created upon installation. Administrators can edit
built-in role permissions in the management interface or through the REST API.
Built-in roles have fixed names and cannot be deleted. The role list identifies
built-in roles and indicates whether their permissions are customized. Editing a
role affects every team assigned that role. You no longer need to create a custom
role solely to change built-in defaults; use a custom role when you need an
independent permission set for selected teams.

During upgrades, database migrations merge changes to the built-in defaults with
your assigned permissions. Locally added permissions remain assigned, and locally
removed permissions remain excluded. New upstream permissions are added, and
permissions removed from upstream defaults are removed. Custom roles are unchanged.
The merge compares permission sets, not editing history: keeping an existing
default permission does not record a separate local addition. If an upstream
permission is removed and later reintroduced, it is treated as a new upstream
addition. A previous local removal does not survive the permission's intervening
absence from upstream defaults.

To discard customizations, select built-in roles and use :guilabel:`Reset built-in
roles to defaults` in the management interface, then confirm the reset. Resetting
applies the current upstream defaults to all teams using those roles.

.. versionchanged:: 2026.11

   Built-in role permissions became editable. On the first upgrade to this
   version, existing built-in roles are assumed to be synchronized and receive
   the current defaults. Earlier changes made through the API or database are
   replaced. Subsequent upgrades preserve local customizations.

   Existing custom roles named `Discover users` or `View user profiles` are
   renamed with a ``(custom)`` suffix before the new built-in roles are created.
   A numbered suffix is used if that name is already taken. Their permissions
   and team assignments are preserved.

.. _confidential-collaboration:

Confidential collaboration
--------------------------

The resource permission ``contribution.view_author`` controls contributor
attribution in translation history, comments, suggestions, activity, feeds, and
the REST API. Built-in translation and review roles grant it by default,
including :guilabel:`Administration`. History and attribution remain stored;
hiding identities does not remove changes, timestamps, diffs, or revert actions.

.. seealso::

   :ref:`privacy-confidential-setup` for the combined role and team configuration.

Regenerated translation exports require ``translation.download`` and remain
available without contributor identity access when the exporter explicitly
supports identity-safe output. Original files, original-file archives, and
unclassified exporters also require ``contribution.view_author`` because their
metadata can contain contributor identities. The built-in :guilabel:`Access
repository` and :guilabel:`Manage languages` roles grant contributor identity
access to preserve their original-file download capability. Remove this grant
from those roles too when configuring confidential collaboration.

The following inventory summarizes independent identity disclosure paths:

.. list-table:: Contributor identity disclosure
   :header-rows: 1

   * - Surface
     - Authorization
   * - Editor attribution, history, comments, suggestions, feeds, notifications
     - ``contribution.view_author`` on the relevant resource and language
   * - Regenerated content exports
     - ``translation.download`` and an identity-safe exporter
   * - Original files and unclassified exports
     - Download permission and contributor identity access
   * - :ref:`Git repository export <git-exporter>`
     - Independent ``vcs.access`` permission; existing commit history is retained
   * - Full reports and change downloads
     - Independent ``reports.view`` and ``change.download`` permissions
   * - Own-data reports
     - The report creator, limited to their own contributions
   * - Membership, directory, and profile information
     - Existing access-management and user permissions
   * - Workspace-only attribution
     - ``workspace.edit`` or ``workspace.edit_members``
   * - Unscoped global attribution
     - Site administrators
   * - Administrator-configured add-on searches
     - Persistent administrative configuration, independent of direct contributor access
   * - Administrator-configured integrations
     - Trusted destinations; contributor identities are retained

Author filters in full reports and change downloads use their independent
``reports.view`` and ``change.download`` permissions, including when
``contribution.view_author`` is removed.

Workspace grants do not override project, component, or language restrictions
when a history entry has a more specific resource scope.

Original archives omit auxiliary files when their translation scope is not
allowed. Auxiliary files without a translation scope require component-wide
download and contributor identity permissions. The REST API downloads of the
:http:get:`monolingual base file </api/components/(string:project)/(string:component)/monolingual_base/>`
and the :http:get:`template for new translations </api/components/(string:project)/(string:component)/new_template/>`
apply the same rules in addition to the component-wide download permission.

Configured add-ons retain their administrative search scope, just as they do
for restricted components. Removing a configuring user's contributor identity
access does not disable the saved operation.

Individual notifications use the recipient's permissions. Administrator-managed
integrations, including webhooks and Slack, are trusted exports and can retain
contributor identities. Configure their destinations for an appropriately
restricted audience, or disable them. Weblate cannot control onward sharing or
remove copies already delivered to mailboxes, downloaded files, or external
systems.

This feature hides system-provided attribution, not identifying text entered by
users in translations, comments, announcements, filenames, or other content.
It does not provide comprehensive anonymity or prevent correlation using timing
and content. See :doc:`privacy` for the separate Git commit identity, profile, and discovery
controls.

.. _privileges:

.. include:: /snippets/permissions.rst

.. warning::

   Roles do not have a separate scope; the permissions in a role determine its
   scope. A role containing a permission listed under
   :guilabel:`Site wide privileges` grants that permission across the Weblate
   instance when assigned through a site-wide team. The team's project
   selection does not narrow these permissions.

   Site-wide privileges are not granted to any default role. Treat any roles
   containing them, including customized built-in roles, as trusted administrative
   access because some are effectively equivalent to superuser status. For example, ``group.edit``
   allows changing team scope to grant access to private projects, and
   ``user.edit`` allows human users to change their own team memberships and grant
   themselves superuser status. See :ref:`site-wide-team-management` and
   :ref:`site-wide user management <site-wide-user-management>` for details.

.. include:: /snippets/roles.rst

.. _default-teams:

List of teams
+++++++++++++

The following teams are created upon installation (or after executing
:wladmin:`setupgroups`) and you are free to modify them. The migration will,
however, re-create them if you delete or rename them.

`Guests`
    Defines permissions for non-authenticated users.

    This team only contains anonymous users (see :setting:`ANONYMOUS_USER_NAME`).

    Remove roles from this team to limit permissions for
    non-authenticated users.

    Default roles: `Add suggestion`, `Access repository`, `View user profiles`

`Viewers`
    This role ensures the visibility of public projects to all users.
    By default, all users are members of this team.

    By default, :ref:`automatic team assignment <autoteam>` makes all new
    accounts members of this team when they join.

    Default roles: none

`Users`
    Default team for all users.

    By default, :ref:`automatic team assignment <autoteam>` makes all new
    accounts members of this team when they join.

    Default roles: `Power user`, `Discover users`, `View user profiles`

`Reviewers`
    Group for reviewers (see :ref:`workflows`).

    Default roles: `Review strings`

`Managers`
    Group for administrators.

    Default roles: `Administration`

`Project creators`
    .. versionadded:: 5.1

    Users who can create new projects.

    .. versionchanged:: 2026.12.1

       The team no longer grants access to existing projects.

    Default roles: `Add new projects`

.. warning::

    Never remove the predefined Weblate teams and users, as that can lead to
    unexpected problems! If you have no use for them, simply remove all their
    privileges instead.

Additional access restrictions
------------------------------

If you want to use your Weblate installation in a less public manner, i.e. allow
new users on an invitational basis only, it can be done by configuring Weblate
in such a way that only known users have an access to it. In order to do so, you can set
:setting:`REGISTRATION_OPEN` to ``False`` to prevent registrations of any new
users, and set :setting:`REQUIRE_LOGIN` to ``True`` to require signing in to access
all the site pages. This is basically the way to lock your Weblate installation.

Additionally, changing :setting:`DEFAULT_ACCESS_CONTROL` to ``100`` will make
all newly created projects private, requiring explicit access to be granted.

.. hint::

    You can use built-in :ref:`invite-user` to add new users.

.. _expiring-accounts:

Expiration of user accounts
---------------------------

Each account can have an expiry set. After the expiration, the account will be
automatically disabled. This is used for :ref:`project-api`, but can be
utilized for regular users as well.

See :doc:`privacy` to configure user discovery and profile access through roles.
