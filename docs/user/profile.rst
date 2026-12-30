Registration and user profile
=============================

Registration
------------

Everybody can browse projects, view translations or suggest translations by default.
Only registered users are allowed to actually save changes, and are credited for
every translation made.

You can register by following a few simple steps:

1. Fill out the registration form with your credentials.
2. Activate registration by following the link in the e-mail you receive.
3. Optionally adjust your profile to choose which languages you know.

.. _dashboard:

Dashboard
---------

When you sign in, you will see an overview of projects and components,
as well as their respective translation progression.

Components of projects you are watching are shown by default, and
cross-referenced with your preferred languages.

.. hint::

    You can switch to different views using the navigation tabs.

.. image:: /screenshots/dashboard-dropdown.webp

The menu has these options:

- :guilabel:`Projects` > :guilabel:`Browse all projects` in the main menu showing translation status
  for each project on the Weblate instance.
- Selecting a language in the main menu :guilabel:`Languages` will show translation status of all projects,
  filtered by one of your primary languages.
- :guilabel:`Watched translations` in the Dashboard will show translation status of only those
  projects you are watching, filtered by your primary languages.

In addition, the drop-down can also show any number of *component lists*, sets
of project components preconfigured by the Weblate administrator, see
:ref:`componentlists`.

You can configure your personal default dashboard view in the :guilabel:`Preferences` section of
your user profile settings.

.. note::

   When Weblate is configured for a single project using
   :setting:`SINGLE_PROJECT` in the :file:`settings.py` file (see :ref:`config`), the dashboard
   will not be shown, as the user will be redirected to a single project or component instead.

.. _user-profile:

User profile
------------
The user profile is accessible by clicking your user icon in the top-right of the top menu,
then the :guilabel:`Settings` menu.

The settings tabs separate account and commit identity, public profile information,
preferences, security, and developer access. Name and e-mail address are used in
VCS commits, so keep this info accurate.


.. note::

    All language selections only offer currently translated languages.

.. hint::

    Request or add other languages you want to translate by clicking the button to make
    them available too.

Languages
---------

Interface language
++++++++++++++++++

Choose the language you want to display the UI in.

.. _profile-translated-languages:

Translated languages
++++++++++++++++++++

Choose which languages you prefer to translate, and they will be offered on the
main page of watched projects, so that you have easier access to all these translations
in each of those languages.

.. image:: /screenshots/your-translations.webp

.. _secondary-languages:

Secondary languages
+++++++++++++++++++

You can define which secondary languages are shown to you as a guide while translating.
An example can be seen in the following image, where
the Hebrew language is shown as secondarily:

.. image:: /screenshots/secondary-language.webp

.. hint::

   This can be also configured in the project
   (:ref:`project-secondary_language`) or component
   (:ref:`component-secondary_language`). In that case it can be used for
   :ref:`secondary-language-workflow`.

.. _profile-preferences:

Preferences
-----------

Theme
+++++

Choose whether Weblate follows system settings for dark or light theme, or choose one of them manually.

Table columns
+++++++++++++

By default, Weblate hides some columns in listings (languages,
components, projects, …) when the browser window is too narrow to fit them.
Enable :guilabel:`Show all columns in lists using horizontal scrolling` to keep
all columns instead and scroll the table horizontally when needed.

Use :guilabel:`Visible columns in lists` to choose which statistics columns
are shown in the listings. This way you can hide numbers you are not
interested in, or make room for additional ones such as :guilabel:`Total
strings`.

Default dashboard view
++++++++++++++++++++++

On the :guilabel:`Preferences` tab, you can pick which of the available
dashboard views to present by default. If you pick the :guilabel:`Component
list`, you have to select which component list will be displayed from the
:guilabel:`Default component list` drop-down.

.. seealso::

    :ref:`componentlists`

Editor link
+++++++++++

A source code link is shown in the web-browser configured in the
:ref:`component` by default.

.. hint::

    By setting the :guilabel:`Editor link`, you use your local editor to open the VCS source code
    file of translated strings. You can use :ref:`markup`.

    Usually something like ``editor://open/?file={{filename}}&line={{line}}`` is a good option.
    Editor links can use ``filename``, ``line``, and ``branch``. The branch is
    empty when you do not have permission to view repository details.

.. seealso::

    You can find more info on registering custom URL protocols for the editor in
    the `Nette documentation <https://tracy.nette.org/en/open-files-in-ide>`_.

.. _profile-specialchars:

Special characters
++++++++++++++++++

Additional special characters to include in the :ref:`visual-keyboard`.

.. _notifications:

Notifications
-------------

Subscribe to various notifications from the :guilabel:`Notifications` tab.
Notifications for selected events on watched or administered
projects will be sent to you per e-mail.

Some of the notifications are sent only for events in your languages (for
example about new strings to translate), while some trigger at component level
(for example merge errors). These two groups of notifications are visually
separated in the settings.

The :guilabel:`Translation activity summary` notification is digest-only and
summarizes added, updated, translated, approved, needs editing, and unfinished
strings.

Each periodic notification e-mail contains entries from all matching projects.
Listings of individual changes contain up to 100 entries and indicate when
additional entries were omitted, while grouped summaries are not limited.

You can toggle notifications for watched projects and administered projects and it
can be further tweaked (or muted) per project and component. Visit the component
overview page and select appropriate choice from the :guilabel:`Watching` menu.

Project and component notification subscriptions are automatically removed when
you lose access to their targets. Cleanup runs hourly for a different group of
users, checking every user once daily. Subscriptions are retained during temporary
project blocks or while two-factor authentication requirements are unmet.

In case :guilabel:`Automatically watch projects on contribution` is enabled you
will automatically start watching projects upon contributing to them. The
default value depends on :setting:`DEFAULT_AUTO_WATCH`.

.. note::

    You will not receive notifications for your own actions.

.. hint::

    Sending out notifications is limited, you will not receive more than 1000
    e-mails per day. Any further notifications for you will be discarded.

Open :guilabel:`Notification diagnostics` from your notification settings to
inspect your own subscriptions. Administrators with management access and
permission to edit users can open the same page for another user from that
user's :guilabel:`Edit` tab. The :guilabel:`Overview` tab includes watched
projects, notification languages, and subscriptions grouped by scope and target.
In the :guilabel:`Diagnostics` tab, enter an object path such as
``project/category/component/cs``. Project and category paths summarize inherited
project settings and exceptions across all accessible
components. Equivalent component settings are grouped together, with counts and
up to five example links to inspect individual components. Component paths show
effective settings and language restrictions; translation paths check the selected
language specifically. Broad summaries do not enumerate individual translations.
Summaries are limited to 200 accessible components and 10 original projects
(including the selected project). For larger scopes, choose a smaller category,
a component, or a translation; partial summaries are not shown.
Lists of more than five watched projects or notification languages show counts
instead of individual links.

Only events with a matching subscription are shown, including disabled
subscriptions and subscriptions blocked by language or account conditions.
Event conditions and overridden subscriptions are shown directly. Subscription
links highlight the matching row in the :guilabel:`Overview` tab. Component
example links open diagnostics for that component. Shared components use
subscriptions from their original project.

The diagnostics check eligibility without sending e-mail. Notifications that
depend on event details, such as mentions or alerts, are marked as conditional.
Actual delivery also depends on the event author, digest content, and rate limits.

.. image:: /screenshots/profile-subscriptions.webp

.. _profile-account:

Account
-------

The :guilabel:`Account` tab contains your username, name, account e-mail, and
commit identity. You can verify another e-mail address here. The account
management section at the bottom lets you export your user data (see
:ref:`schema-userdata`), import settings, or remove your account.

When you add an e-mail address, verification instructions are sent to the new
address; access to your old mailbox is not required. Open the verification link
while signed in to the account where you requested it, then follow the
confirmation steps. You may be asked for your current password.
Adding an address does not change your account e-mail address. After verification,
you can select the new address in the :guilabel:`Account` tab.

When a connected service provides e-mail verification data during sign-in,
Weblate refreshes the addresses verified by that service. Missing e-mail claims
leave the stored addresses unchanged; an explicitly empty verified-address list
removes that service's stored addresses. If your account e-mail loses its last
verification, Weblate selects another available, verified address or clears
the account e-mail if none is available. You can still sign in through the
connected service. Add and verify an address to restore password recovery,
then select it as your account e-mail to receive notifications. Verified
secondary addresses can also be used for password recovery.
Pending confirmation links for removed addresses are invalidated. An address
still verified by another connected identity remains available.

If you changed your service's e-mail addresses before upgrading Weblate,
check your :guilabel:`Account` settings and replace any retired account e-mail.
Previously removed addresses cannot always be identified automatically.

If the new address already belongs to another account, that mailbox
receives guidance on recovering access instead of a verification link. Sign out
before recovering the other account.
Contact support, when available, for help moving an address between accounts.
The browser displays the same confirmation page in both cases to avoid
disclosing whether an account exists.

Changing or resetting your password invalidates pending e-mail additions.
Request a new verification link to continue adding an address.

Account e-mail addresses match without regard to ASCII letter case. Non-ASCII
characters must match exactly when signing in or resetting a password.

You can import settings from a user data file on the :guilabel:`Account` tab.
Compatible language, editor, dashboard, watched-project, and public-profile
settings replace the corresponding settings on this server. Unavailable values
are skipped and shown after import. The file must be no larger than 50 MB.
Contribution counts, activity history,
username, and account e-mail are not imported.

Personal :ref:`saved-searches` from the file are added to your existing ones;
a saved search with the same name is replaced. The file can contain up to 50
saved searches. If the combined total would exceed the :ref:`saved search limit
<saved-searches>`, extra new searches are skipped.
Accounts with more than 50 searches from an older release should remove excess
searches before exporting data; otherwise, the export cannot be imported.

General notification settings and commit identity choices can be imported
separately by selecting the corresponding options. Both are off by default.
An imported commit e-mail unknown to this account is replaced with the current
site's generated private address. If private addresses are disabled, the unknown
address is skipped and your existing choice is preserved.
Imported public e-mail addresses must be known to the current account. Both
public and commit e-mail addresses must pass the current site's e-mail validation.
Project- and component-specific and one-time notification rules are included
in the export but not imported.

The :guilabel:`Commit e-mail` and :guilabel:`Commit name` settings let you choose
private identities instead of your account e-mail and name in version control
commits. Use these to avoid publishing your real e-mail and name there. Be aware
that using a different e-mail can disconnect your contributions on other servers
(for example your contributions will no longer link to your profile on GitHub).
Administrators can make private identities the default by setting
:setting:`PRIVATE_COMMIT_EMAIL_OPT_IN` and :setting:`PRIVATE_COMMIT_NAME_OPT_IN`
to ``False``. Your explicit choices override these defaults.

.. seealso::

   :doc:`/admin/privacy`

Changes to these settings affect future commits. Names and e-mail addresses
already recorded in repository history remain unchanged.

.. image:: /screenshots/profile-account.webp

.. _profile:

Public profile
--------------

All of the fields on this page are optional and can be deleted at any time, and
by filling them out, you're giving us consent to share this data wherever your
user profile appears.

Public profile URLs, such as :guilabel:`Website URL`, :guilabel:`Contact URL`,
:guilabel:`Fediverse URL`, and :guilabel:`Code site URL`, should point to a
website, contact, or profile page. Obvious direct file download links can be
rejected, and public profile links show a warning before leaving Weblate where
possible.

The :guilabel:`Code site URL` should use common code-hosting profile paths,
such as ``/username`` or ``/~username``; existing repository-style links such
as ``/username/project`` or ``/group/subgroup/project`` are also accepted. The
:guilabel:`Fediverse URL`
should use common profile paths, such as ``/username``, ``/@username``,
``/web/@username``, ``/users/username``, ``/accounts/username``,
``/channel/username``, ``/profile/username``, ``/u/username``, or
``/people/identifier``.

Avatar can be shown for each user (depending on :setting:`ENABLE_AVATARS`).
These images are obtained using https://gravatar.com/.

.. seealso::

   :doc:`/admin/privacy`

.. _profile-security:

Security
--------

The :guilabel:`Security` tab manages your password, connected sign-in identities,
active sessions, and two-factor authentication. Security keys, authenticator
apps, and recovery codes each show their current status and management actions.

.. image:: /screenshots/authentication.webp

.. note::

   The list of sign-in services depends on your Weblate configuration, but can
   include sites such as GitLab, GitHub, Google, Facebook, or Bitbucket and other
   OAuth 2.0 providers.

Previously connected services remain listed after an administrator removes their
authentication backend. You can still use :guilabel:`Disconnect` to remove their
sign-in identities from your account. Disconnecting an identity signs out all
other browser sessions, even if you have a password. You stay signed in on the
current browser and your password stays the same.

.. _active-sessions:

Active sessions
+++++++++++++++

Use :guilabel:`Active sessions` to review where you are signed in. Each entry
shows the browser and device, IP address, sign-in time, and recent activity.
Weblate marks the session you are using as :guilabel:`Current session`.
Activity times can lag by up to five minutes. Closing a browser or losing a
session from the server cache can leave an entry listed until it expires.

Choose :guilabel:`Sign out` beside a session to end it. If you have lost a
device or see activity you do not recognize, choose :guilabel:`Sign out all
other sessions`. Weblate may ask you to confirm your identity. The other
browsers lose access on their next request. API keys and OAuth tokens remain
valid.

After an upgrade, older sessions appear when next used and show that time
as their sign-in time. Signing out all other sessions also ends older sessions
that have yet to appear in the list.

Licenses
--------

Developer settings
------------------

You can get or reset your API access token and view usage examples here. Use
:guilabel:`Manage code-hosting connections` for integrations with workspaces you
administer. These connections are separate from the sign-in identities in
:guilabel:`Security`.

.. _audit-log:

Activity
--------

The audit log keeps track of the actions performed with your account. It logs IP
address and browser for every important action with your account. The critical
actions also trigger a notification to a primary e-mail address.

.. seealso::

   :ref:`reverse-proxy`
