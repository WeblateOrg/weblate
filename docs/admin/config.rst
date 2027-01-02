.. _config:

Configuration
=============

All settings are stored in :file:`settings.py` (as is usual for Django).

.. note::

    After changing any of these settings, you need to restart Weblate — both
    WSGI and Celery processes.

    In case it is run as ``mod_wsgi``, you need to restart Apache to reload the
    configuration.

.. seealso::

    Please also check :doc:`Django's documentation <django:ref/settings>` for
    parameters configuring Django itself.

.. setting:: ADMINS_CONTACT

ADMINS_CONTACT
--------------

Configures where contact form sends e-mails. If not configured,
e-mail addresses from :setting:`ADMINS` are used.

Configure this as a list of e-mail addresses:

.. code-block:: python

   ADMINS_CONTACT = ["admin@example.com", "support@example.com"]

.. seealso::

   * :setting:`CONTACT_FORM`
   * :setting:`ADMINS`


.. setting:: ALLOWED_ASSET_DOMAINS

ALLOWED_ASSET_DOMAINS
---------------------

.. versionadded:: 5.14

Configures which domains are allowed for fetching assets in Weblate.

This enhances security by preventing loading assets from untrusted sources.
Assets are downloaded once by the Weblate server and stored locally, rather than
being served directly from external domains to users.

The allowlist is applied to the initial URL and to every HTTP redirect target
before Weblate follows it. Redirects to hosts outside of this allowlist are
rejected.

It expects a list of host/domain names. You can use fully qualified names
(e.g ``www.example.com``) or prepend with a period as a wildcard to match
all subdomains (e.g ``.example.com`` will match ``cdn.example.com`` or ``static.example.com``).

Defaults to ``["*"]``, which allows all domains.

**Example**

.. code-block:: python

   ALLOWED_ASSET_DOMAINS = [
       # Allows only cdn.anotherdomain.org
       "cdn.anotherdomain.org",
       # Allows example.com and all its subdomains
       ".example.com",
   ]

This is currently used in the following places:

* Screenshot uploads, see :ref:`screenshots`
* Remote HTML downloads for the :ref:`addon-weblate.cdn.cdnjs` add-on

.. seealso::

   * :setting:`ALLOWED_ASSET_SIZE`
   * :setting:`ASSET_RESTRICT_PRIVATE`
   * :setting:`ASSET_PRIVATE_ALLOWLIST`

.. setting:: ALLOWED_MACHINERY_DOMAINS

ALLOWED_MACHINERY_DOMAINS
-------------------------

Configures which custom translation service domains are explicitly allowed in
project-level translation service configuration.

This setting applies only to translation services and does not affect
:setting:`ALLOWED_ASSET_DOMAINS`.

It expects a list of host/domain names. You can use fully qualified names or
prepend with a period as a wildcard to match all subdomains.

Defaults to ``[]``.

The allowlist affects project-managed translation services in two ways: it
permits the configured endpoint during outbound validation, and it marks matching
hosts as trusted when deciding whether remote provider error details or response
bodies can be shown to the user. Matching hosts are also exempt from private-target
restrictions. For direct connections, Weblate does not resolve, pin, or verify
the peer address of matching hosts. Only add hosts or domains whose network
destinations are trusted. When a configured :ref:`http-proxy` is used, the
proxy is trusted to resolve the destination hostname.

.. setting:: ALLOWED_ASSET_SIZE

ALLOWED_ASSET_SIZE
------------------

.. versionadded:: 5.14

Configures size limit in bytes for fetching or uploading assets into Weblate. Defaults to 10 MB.

For screenshot URL uploads and remote CDN add-on HTML, the limit counts
response bytes after decompression, before the complete body is buffered.
See :ref:`outbound-http-limits` for other HTTP response limits.

.. seealso::

   * :ref:`screenshots`
   * :ref:`fonts`
   * :setting:`ALLOWED_ASSET_DOMAINS`

.. setting:: ASSET_PRIVATE_ALLOWLIST

ASSET_PRIVATE_ALLOWLIST
-----------------------

.. versionadded:: 2025.5

Defines hostnames or domains exempt from :setting:`ASSET_RESTRICT_PRIVATE`
for remote asset downloads that enforce private-target checks. Entries follow
Django host matching semantics, so values such as ``assets.internal.example``
or ``.internal.example`` can be used.

This does not replace :setting:`ALLOWED_ASSET_DOMAINS`; remote assets must
still match the asset domain allowlist.

Default configuration:

.. code-block:: python

   ASSET_PRIVATE_ALLOWLIST = []

.. seealso::

   * :setting:`ALLOWED_ASSET_DOMAINS`
   * :setting:`ASSET_RESTRICT_PRIVATE`

.. setting:: ASSET_RESTRICT_PRIVATE

ASSET_RESTRICT_PRIVATE
----------------------

.. versionadded:: 2025.5

Reject remote asset URLs pointing to internal or non-public addresses unless
the target host is included in :setting:`ASSET_PRIVATE_ALLOWLIST`. On by
default.

When enabled, hostnames that cannot be resolved during validation are rejected
unless they are explicitly included in :setting:`ASSET_PRIVATE_ALLOWLIST`.
This currently applies to screenshot URL uploads and remote HTML downloads for
the :ref:`addon-weblate.cdn.cdnjs` add-on.

.. seealso::

   * :ref:`screenshots`
   * :ref:`addon-weblate.cdn.cdnjs`
   * :setting:`ALLOWED_ASSET_DOMAINS`
   * :setting:`ASSET_PRIVATE_ALLOWLIST`

.. setting:: ALTCHA_COST

ALTCHA_COST
-----------

.. versionadded:: 2025.5

Argon2id time cost for the ALTCHA proof-of-work challenge. Defaults to ``3``.

Replaces ``ALTCHA_MAX_NUMBER``, which applied to the removed ALTCHA widget v2.

.. setting:: ALTCHA_MEMORY_COST

ALTCHA_MEMORY_COST
------------------

.. versionadded:: 2025.5

Argon2id memory cost in KiB. Defaults to ``65536``.

.. setting:: ALTCHA_PARALLELISM

ALTCHA_PARALLELISM
------------------

.. versionadded:: 2025.5

Argon2id parallelism factor. Defaults to ``1``.

.. seealso::

    `ALTCHA Proof of Work Mechanism <https://altcha.org/docs/integration/proof-of-work-captcha/>`_

.. setting:: ANONYMOUS_USER_NAME

ANONYMOUS_USER_NAME
-------------------

Username of users that are not signed in.

.. seealso::

    :ref:`access-control`

.. setting:: AUDITLOG_EXPIRY

AUDITLOG_EXPIRY
---------------

The maximum number of days Weblate will keep audit logs containing information
about the account activity.

Defaults to 180 days.

.. seealso::

   :doc:`/admin/privacy`

.. setting:: AUTH_LOCK_ATTEMPTS

AUTH_LOCK_ATTEMPTS
------------------

Maximum number of failed authentication attempts before rate limiting is applied.

This is currently applied in the following locations:

* Sign in. Deletes the account password, preventing the user from signing in
  without requesting a new password.
* Second-factor sign in. Deletes the account password after this many rejected
  second-factor submissions since the last successful second-factor sign in.
  This also invalidates pending password sign-ins. Other authentication methods
  and API tokens remain usable.
* Password reset. Prevents new e-mails from being sent, avoiding spamming
  users with too many password-reset attempts.

The account lockout applies per account, even when requests arrive
concurrently or from different addresses.

Defaults to 10.

.. seealso::

    :ref:`rate-limit`

.. setting:: AUTO_UPDATE

AUTO_UPDATE
-----------

Updates all repositories on a daily basis.

Every hour, Weblate queues updates for repositories whose component ID modulo 24
matches the current UTC hour. This distributes updates throughout the day. For
example, component ID ``25`` is selected during the hour from 01:00 to 01:59 UTC.
Linked components use the schedule of the component that owns their shared
repository.

The assigned hour determines when updates are queued, not when they finish.
Execution can be delayed by queued tasks or repository operations. Restarting
Celery does not change the assigned hour. This setting does not provide a
configurable update time window.

When a repository update fails because of a temporary problem, such as a
timeout or an HTTP 500, 502, 503, or 504 server error, Weblate retries it
before the next assigned hour. The delay before each retry equals how long the
update has been failing, so retries happen after about 1, 2, 4, 8, and 16 hours
until the daily update takes over. A successful update stops the retries. Other
failures, such as rejected credentials or a missing repository, are not retried
early because a retry cannot fix them.

.. hint::

    Useful if you are not using :ref:`hooks` to update Weblate repositories automatically.

.. note::

    On/off options exist in addition to string selection for backward compatibility.

The options are:

``"none"``
    No daily updates.
``"remote"`` also ``False``
    Fetch remote changes without merging them into the working copy. This is the
    default; ``False`` does not disable daily updates.
``"full"`` also ``True``
    Fetch remote changes and merge them into the working copy.

.. note::

    Automatic updates require that :ref:`celery` is working. Restart Celery after
    changing this setting for the new value to take effect.

.. setting:: AVATAR_URL_PREFIX

AVATAR_URL_PREFIX
-----------------

Prefix for constructing avatar URLs as:
``${AVATAR_URL_PREFIX}/avatar/${MAIL_HASH}?${PARAMS}``.
The following services are known to work:

Gravatar (default), as per https://gravatar.com/
    ``AVATAR_URL_PREFIX = 'https://www.gravatar.com/'``
Libravatar, as per https://www.libravatar.org/
   ``AVATAR_URL_PREFIX = 'https://www.libravatar.org/'``

.. seealso::

   * :doc:`/admin/privacy`
   * :ref:`production-cache-avatar`
   * :setting:`ENABLE_AVATARS`
   * :ref:`avatars`

.. setting:: AVATAR_URL_TEMPLATE

AVATAR_URL_TEMPLATE
-------------------

.. versionadded:: 2026.10

Template to generate avatar URLs. Defaults to ``"{AVATAR_URL_PREFIX}avatar/{mail_hash}?{querystring}"``.

It can contain ``{AVATAR_URL_PREFIX}``, ``{mail_hash}``, ``{querystring}``, ``{username}``, and ``{size}``.

For example, to fetch avatars by username instead of e-mail hash (as needed by
Codeberg's Forgejo-backed avatar service)::

    AVATAR_URL_TEMPLATE = "{AVATAR_URL_PREFIX}avatar/{username}/{size}"

.. seealso::

   * :doc:`/admin/privacy`
   * :setting:`AVATAR_URL_PREFIX`
   * :ref:`production-cache-avatar`
   * :setting:`ENABLE_AVATARS`
   * :ref:`avatars`

.. setting:: SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD

SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD
----------------------------------------------

Lifetime in seconds for e-mail verification codes, team invitations, and
signed password-reset scope tokens. Defaults to ``172800`` (two days).
Set it to ``0`` or ``None`` to disable expiry for those items.
Weblate checks expiry when they are used, independently of scheduled cleanup.
Confirmation links can expire sooner if the
:ref:`paused authentication flow <authentication-storage-cleanup>` expires first.

In Docker, use :envvar:`WEBLATE_SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD`.


.. setting:: SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES

SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES
---------------------------------

.. versionadded:: 2027.1

Set to ``["idp_launch"]`` to allow users to :ref:`sign in from an identity
provider <idp-launch>`. The default is an empty list.

In Docker, use :envvar:`WEBLATE_SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES`.

.. setting:: SOCIAL_AUTH_SYNC_USERNAME

SOCIAL_AUTH_SYNC_USERNAME
-------------------------

.. versionadded:: 2027.1

Controls whether Weblate updates an existing username on sign-in from an
:doc:`authentication provider <auth>`.

* ``None`` (default) enables synchronization when exactly one social authentication
  provider is configured. Each SAML identity provider counts separately.
  E-mail, local passwords, and LDAP do not count.
* ``True`` enables synchronization for all social authentication providers.
* ``False`` disables synchronization.

A backend-specific setting takes precedence. For example, to synchronize
usernames only from SUSEID even if other providers are enabled::

    SOCIAL_AUTH_SYNC_USERNAME = False
    SOCIAL_AUTH_OPENSUSE_OIDC_SYNC_USERNAME = True

In Docker, use :envvar:`WEBLATE_SOCIAL_AUTH_SYNC_USERNAME`.


.. setting:: AUTH_PASSWORD_DAYS

AUTH_PASSWORD_DAYS
------------------

The number of days of password history Weblate checks for reuse. Weblate
checks the current password if usable, then up to 16 of the most recent usable
passwords from this period.

The check uses the audit log. Set :setting:`AUDITLOG_EXPIRY` to at least this
many days to retain history for the full period.

.. note::

    Password changes made prior to Weblate 2.15 will not be accounted for in this policy.

Defaults to 180 days.

Confirmed password-reset form submissions are rate-limited per account.

.. setting:: AUTOFIX_LIST

AUTOFIX_LIST
------------

List of automatic fixes to apply when saving a string.

.. note::

    Provide a fully-qualified path to the Python class that implements the
    autofixer interface.

Available fixes are described at :ref:`autofix`.

You can select which ones to use:

.. code-block:: python

    AUTOFIX_LIST = (
        "weblate.trans.autofixes.whitespace.SameBookendingWhitespace",
        "weblate.trans.autofixes.chars.ReplaceTrailingDotsWithEllipsis",
    )

.. seealso::

   * :ref:`autofix`
   * :ref:`custom-autofix`
   * :ref:`custom-modules`

.. setting:: BACKGROUND_TASKS

BACKGROUND_TASKS
----------------

.. versionadded:: 4.5.2

Defines how often lengthy maintenance tasks should be triggered for a
component.

Right now this controls:

* :ref:`addon-weblate.autotranslate.autotranslate` add-on
* :doc:`checks` recalculation

Possible choices:

* ``monthly`` (this is the default)
* ``weekly``
* ``daily``
* ``never``

.. note::

   Increasing the frequency is not recommended when Weblate contains thousands
   of components.

.. setting:: BASIC_LANGUAGES

BASIC_LANGUAGES
---------------

.. versionadded:: 4.4

List of languages to offer users for starting a new translation. When not
specified, a built-in list is used (which includes all commonly used languages, but
without country specific variants).

This only limits non privileged users to add unwanted languages. Project
admins are still presented with the full selection of languages defined in Weblate.

.. note::

   This does not define new languages for Weblate — it only filters existing ones
   in the database.

**Example:**

.. code-block:: python

   BASIC_LANGUAGES = {"cs", "it", "ja", "en"}

.. seealso::

    :ref:`languages`

.. setting:: BORG_EXTRA_ARGS

BORG_EXTRA_ARGS
---------------

.. versionadded:: 4.9

You can pass additional arguments to :command:`borg create` when built-in backups are triggered.

**Example:**

.. code-block:: python

   BORG_EXTRA_ARGS = ["--exclude", "vcs/"]

.. seealso::

   * :ref:`backup`
   * :doc:`borg:usage/create`

.. setting:: CACHE_DIR

CACHE_DIR
---------

.. versionadded:: 4.16

Directory where Weblate stores cache files. Defaults to :file:`cache` subfolder
in :setting:`DATA_DIR`.

Change this to local or temporary filesystem if :setting:`DATA_DIR` is on a
network filesystem.

Weblate stores generated helper files here and executes some of them, so
:setting:`CACHE_DIR` has to be writable and mounted on a filesystem that allows
execution. Avoid using ``noexec`` mount options for this directory.

The Docker container uses a separate volume for this, see :ref:`docker-volume`.

The following subdirectories usually exist:

:file:`ssh`
   Generated helper files used for VCS access.
:file:`fonts`
   Local copies of uploaded :ref:`fonts` used for rendering.
:file:`avatar`
   Cached user avatars, see :ref:`avatars`.
:file:`static`
   Default location for static Django files, specified by :setting:`django:STATIC_ROOT`. See :ref:`static-files`.
:file:`tesseract`
   OCR trained data for :ref:`screenshots`.

.. setting:: CSP_SCRIPT_SRC
.. setting:: CSP_IMG_SRC
.. setting:: CSP_CONNECT_SRC
.. setting:: CSP_STYLE_SRC
.. setting:: CSP_FONT_SRC
.. setting:: CSP_FORM_SRC

CSP_SCRIPT_SRC, CSP_IMG_SRC, CSP_CONNECT_SRC, CSP_STYLE_SRC, CSP_FONT_SRC, CSP_FORM_SRC
---------------------------------------------------------------------------------------

Customize the :http:header:`Content-Security-Policy` header for Weblate. The header is
automatically generated based on enabled integrations with third-party services
(Matomo, Google Analytics, Sentry, …).

All these default to an empty list.

**Example:**

.. code-block:: python

    # Enable Cloudflare Javascript optimizations
    CSP_SCRIPT_SRC = ["ajax.cloudflare.com"]

.. seealso::

    * :ref:`csp`
    * `Content Security Policy (CSP) <https://developer.mozilla.org/en-US/docs/Web/HTTP/Guides/CSP>`_

.. setting:: CHECK_LIST

CHECK_LIST
----------

List of quality checks to perform on a translation.

.. note::

    Provide a fully-qualified path to the Python class implementing the check
    interface.

Adjust the list of checks to include ones relevant to you.

All built-in :ref:`checks` are turned on by default, from
where you can change these settings. By default they are commented out in :ref:`sample-configuration`
so that default values are used. New checks are then carried out for each new Weblate version.

You can turn off all checks:

.. code-block:: python

    CHECK_LIST = ()

You can turn on only a few:

.. code-block:: python

    CHECK_LIST = (
        "weblate.checks.chars.BeginNewlineCheck",
        "weblate.checks.chars.EndNewlineCheck",
        "weblate.checks.chars.MaxLengthCheck",
    )

.. note::

    Changing this setting only affects newly changed translations. Existing checks
    will still be stored in the database. To also apply changes to the stored translations, run
    :wladmin:`updatechecks`.

.. seealso::

   * :ref:`checks`
   * :ref:`own-checks`
   * :ref:`custom-modules`

.. setting:: COMMIT_PENDING_HOURS

COMMIT_PENDING_HOURS
--------------------

Number of hours between committing pending changes by way of the background task.

.. seealso::

   * :ref:`component`
   * :ref:`component-commit_pending_age`
   * :ref:`production-cron`
   * :wladmin:`commit_pending`


.. setting:: COMPONENT_ZIP_UPLOAD_MAX_SIZE

COMPONENT_ZIP_UPLOAD_MAX_SIZE
-----------------------------

.. versionadded:: 5.17.1

Configures the maximum size, in bytes, for uploaded component ZIP files.
Defaults to 50 MB.

In Docker, configure this using the ``WEBLATE_COMPONENT_ZIP_UPLOAD_MAX_SIZE``
environment variable.

.. seealso::

   * :ref:`component`

.. setting:: CONTACT_FORM

CONTACT_FORM
------------

.. versionadded:: 4.6

Configures how e-mail from the contact form is being sent.
Choose a configuration that matches the configuration of your mail server.

``"reply-to"``
   The sender is used as :mailheader:`Reply-To`, this is the default behaviour.
``"from"``
   The sender is used as :mailheader:`From`. Your mail server needs to allow
   sending such e-mails.
``"disabled"``
   Disables the contact form entirely.

   .. versionadded:: 5.15


.. seealso::

   * :doc:`/admin/privacy`
   * :setting:`ADMINS_CONTACT`

.. setting:: DATA_DIR

DATA_DIR
--------

The folder Weblate stores all data in. It contains links to VCS repositories,
a fulltext index and various configuration files for external tools.

The following subdirectories usually exist:

:file:`home`
    Home directory used for invoking scripts.
:file:`ssh`
    SSH keys and configuration.
:file:`media`
    Default location for Django media files, specified by :setting:`django:MEDIA_ROOT`. Contains uploaded screenshots, see :ref:`screenshots`.
:file:`vcs`
    Version-control repositories for translations.
:file:`translation-uploads`
    Private temporary files for background translation uploads. Share this
    directory between web and Celery worker processes, with read/write access
    only for Weblate. Jobs expire after six hours; hourly cleanup removes
    abandoned files older than 24 hours while leaving active uploads intact.
:file:`backups`
    Daily backup data. Please check :ref:`backup-dumps` for details.
:file:`fonts`:
    User-uploaded fonts, see :ref:`fonts`. They can be stored elsewhere, see
    :ref:`font-storage`.
:file:`cache`
    Various caches. Can be placed elsewhere using :setting:`CACHE_DIR`.

    The Docker container uses a separate volume for this, see :ref:`docker-volume`.

.. note::

    This directory has to be writable by Weblate. Running it as WSGI means
    the ``www-data`` user should have write access to it.

    The easiest way to achieve this is to make the user the owner of the directory:

    .. code-block:: sh

        sudo chown www-data:www-data -R $DATA_DIR

Defaults to ``/home/weblate/data``, but it is expected to be configured.

.. seealso::

    * :ref:`file-permissions`
    * :doc:`backup`
    * :setting:`CACHE_DIR`

.. setting:: DATABASE_BACKUP

DATABASE_BACKUP
---------------

Whether the database backups should be stored as plain text, compressed or skipped.
The authorized values are:

* ``"plain"``
* ``"compressed"``
* ``"none"``

.. seealso::

    :ref:`backup`

.. setting:: DEFAULT_ACCESS_CONTROL

DEFAULT_ACCESS_CONTROL
----------------------

The default access-control setting for new projects:

``0``
   :guilabel:`Public`
``1``
   :guilabel:`Protected`
``100``
   :guilabel:`Private`
``200``
   :guilabel:`Custom`

Use :guilabel:`Custom` if you are managing ACL manually, which means not relying
on the internal Weblate management.

.. seealso::

   * :doc:`/admin/privacy`
   * :ref:`acl`
   * :ref:`project-access_control`

.. setting:: DEFAULT_AUTO_WATCH

DEFAULT_AUTO_WATCH
------------------

.. versionadded:: 4.5

Configures whether :guilabel:`Automatically watch projects on contribution`
should be turned on for new users. Defaults to ``True``.

.. seealso::

   :ref:`notifications`

.. setting:: DEFAULT_RESTRICTED_COMPONENT

DEFAULT_RESTRICTED_COMPONENT
----------------------------

.. versionadded:: 4.1

The default value for component restriction.

.. seealso::

   * :ref:`component-restricted`
   * :ref:`perm-check`

.. setting:: DEFAULT_COMMIT_MESSAGE
.. setting:: DEFAULT_ADD_MESSAGE
.. setting:: DEFAULT_DELETE_MESSAGE
.. setting:: DEFAULT_MERGE_MESSAGE
.. setting:: DEFAULT_ADDON_MESSAGE

DEFAULT_ADD_MESSAGE, DEFAULT_ADDON_MESSAGE, DEFAULT_COMMIT_MESSAGE, DEFAULT_DELETE_MESSAGE, DEFAULT_MERGE_MESSAGE
-----------------------------------------------------------------------------------------------------------------

Default commit messages for different operations, please check :ref:`component` for details.

The built-in defaults follow Conventional Commits and include
Weblate links where available. Changing these settings affects newly created
defaults; existing message templates can be reset in the settings forms with
:guilabel:`Restore site default`. For inherited values, restoring the site
default also disables inheritance for that message.


.. seealso::

   * :ref:`markup`
   * :ref:`component`
   * :ref:`component-commit_message`


.. setting:: DEFAULT_ADDONS

DEFAULT_ADDONS
--------------

Default add-ons to install for every created component.

.. note::

   This setting affects only newly created components.

Example:

.. code-block:: python

   DEFAULT_ADDONS = {
       # Add-on with no parameters
       "weblate.flags.target_edit": {},
       # Add-on with parameters
       "weblate.autotranslate.autotranslate": {
           "mode": "suggest",
           "filter_type": "todo",
           "auto_source": "mt",
           "component": "",
           "engines": ["weblate-translation-memory"],
           "threshold": "80",
       },
   }

.. seealso::

   * :wladmin:`install_addon`
   * :doc:`addons`
   * :setting:`WEBLATE_ADDONS`

.. setting:: DEFAULT_COMMITER_EMAIL

DEFAULT_COMMITER_EMAIL
----------------------

Committer e-mail address, defaulting to ``noreply@weblate.org``.

This identifies Weblate as the committer, separately from the translator recorded
as the author. To make translators' author e-mail addresses private by default,
set :setting:`PRIVATE_COMMIT_EMAIL_OPT_IN` to ``False``.

For Git, Weblate applies this address to new commits in all checkouts after
you restart its services. It takes precedence over the checkout's committer
configuration.

.. seealso::

   :setting:`DEFAULT_COMMITER_NAME`

.. setting:: DEFAULT_COMMITER_NAME

DEFAULT_COMMITER_NAME
---------------------

Committer name, defaulting to ``Weblate``.

This identifies Weblate as the committer, separately from the translator recorded
as the author. To make translators' author names private by default, set
:setting:`PRIVATE_COMMIT_NAME_OPT_IN` to ``False``.

For Git, Weblate applies this name to new commits in all checkouts after you
restart its services. It takes precedence over the checkout's committer
configuration.

.. seealso::

   :setting:`DEFAULT_COMMITER_EMAIL`

.. setting:: DEFAULT_LANGUAGE

DEFAULT_LANGUAGE
----------------

.. versionadded:: 4.3.2

:ref:`component-source_language` for any new components.

Defaults to `en`. The matching language object needs to exist in the database.

.. seealso::

   * :ref:`languages`
   * :ref:`component-source_language`

.. setting:: DEFAULT_MERGE_STYLE

DEFAULT_MERGE_STYLE
-------------------

:ref:`component-merge_style` for any new components.

* `rebase` - default
* `merge`

.. seealso::

   * :ref:`component`
   * :ref:`component-merge_style`

.. setting:: DEFAULT_NOTIFICATIONS

DEFAULT_NOTIFICATIONS
---------------------

.. versionadded:: 2026.10.1

Default notification settings for every newly created user.

A list of 3-tuples consisting of notification scope, notification frequency and notification handler.

.. include:: /snippets/notifications-config.rst

.. note::

   This setting affects only newly created users.

Example:

.. code-block:: python

   DEFAULT_NOTIFICATIONS = [
       (0, 1, "MentionCommentNotificaton"),
       (10, 1, "LastAuthorCommentNotificaton"),
   ]

.. seealso::

   * :ref:`notifications`


.. setting:: DEFAULT_SHARED_TM

DEFAULT_SHARED_TM
-----------------

Configures the default value of :ref:`project-use_shared_tm` and :ref:`project-contribute_shared_tm`.


.. setting:: DEFAULT_WORKSPACE_TM

DEFAULT_WORKSPACE_TM
--------------------

.. versionadded:: 2026.11.2

Configures the default value of :ref:`project-use-workspace-tm` and :ref:`project-contribute-workspace-tm`.


.. setting:: DEFAULT_TRANSLATION_REVIEW

DEFAULT_TRANSLATION_REVIEW
--------------------------

.. versionadded:: 5.16

Configures the default value for :ref:`project-translation_review`, turned off by default.

.. setting:: DEFAULT_SOURCE_REVIEW

DEFAULT_SOURCE_REVIEW
---------------------

.. versionadded:: 5.16

Configures the default value for :ref:`project-source_review`, turned off by default.

.. setting:: DEFAULT_AUTOCLEAN_TM

DEFAULT_AUTOCLEAN_TM
--------------------

.. versionadded:: 5.13

Configures the default value of :ref:`project-autoclean_tm`.

.. setting:: DEFAULT_TRANSLATION_PROPAGATION

DEFAULT_TRANSLATION_PROPAGATION
-------------------------------

Default setting for translation propagation, defaults to ``True``.

.. seealso::

   * :ref:`component`
   * :ref:`component-allow_translation_propagation`

.. setting:: DEFAULT_PULL_MESSAGE

.. _config-pull-message:

DEFAULT_PULL_MESSAGE
--------------------

Configures the default title and message for pull requests.

The built-in default follows Conventional Commits and includes
Weblate links and translation status.

.. setting:: ENABLE_AVATARS

ENABLE_AVATARS
--------------

Whether to turn on Gravatar-based avatars for users. On by default.

Avatars are fetched and cached on the server, lowering the risk of
leaking private info, speeding up the user experience.

.. seealso::

   * :doc:`/admin/privacy`
   * :ref:`production-cache-avatar`
   * :setting:`AVATAR_URL_PREFIX`
   * :ref:`avatars`

.. setting:: ENABLE_HOOKS

ENABLE_HOOKS
------------

Whether to turn on anonymous remote hooks.

.. seealso::

   :ref:`hooks`

.. setting:: ENABLE_HTTPS

ENABLE_HTTPS
------------

.. versionchanged:: 5.7

   Weblate now requires https for WebAuthn support.

Whether to send links to Weblate as HTTPS or HTTP. This setting affects sent
e-mails and generated absolute URLs.

In the default configuration this is also used for several Django settings
related to HTTPS — it enables secure cookies, toggles HSTS or enables
redirection to a HTTPS URL.

The HTTPS redirection might be problematic in some cases and you might hit
an issue with infinite redirection in case you are using a reverse proxy doing
an SSL termination which does not correctly pass protocol headers to Django.
Please tweak your reverse proxy configuration to emit :http:header:`X-Forwarded-Proto` or
:http:header:`Forwarded` headers or configure :setting:`django:SECURE_PROXY_SSL_HEADER` to
let Django correctly detect the SSL status.

In case this is disabled, Weblate will fail to start with an
``otp_webauthn.E031`` error. You can silence this error by adding it to
:setting:`django:SILENCED_SYSTEM_CHECKS`, but still WebAuthn will not work for
sites without HTTPS.

.. seealso::

    * :setting:`django:SESSION_COOKIE_SECURE`
    * :setting:`django:CSRF_COOKIE_SECURE`
    * :setting:`django:SECURE_SSL_REDIRECT`
    * :setting:`django:SECURE_PROXY_SSL_HEADER`
    * :ref:`production-site`

.. setting:: ENABLE_SHARING

ENABLE_SHARING
--------------

Turn on/off the :guilabel:`Community` menu so users can share translation progress on social networks.

.. seealso::

   :ref:`promotion`

.. setting:: EXTRA_HTML_HEAD

EXTRA_HTML_HEAD
---------------

.. versionadded:: 4.15

Insert additional markup into the HTML header. Can be used for verification of site ownership, for example:

.. code-block:: python

   EXTRA_HTML_HEAD = '<link href="https://fosstodon.org/@weblate" rel="me">'

.. warning::

   No sanitization is performed on the string. It is inserted as-is into the HTML header.

.. setting:: GET_HELP_URL

GET_HELP_URL
------------

.. versionadded:: 4.5.2

URL where support for your Weblate instance can be found.

.. setting:: GITEA_CREDENTIALS

GITEA_CREDENTIALS
-----------------

.. versionadded:: 4.12

List for credentials for Gitea servers.

.. code-block:: python

    GITEA_CREDENTIALS = {
        "try.gitea.io": {
            "username": "weblate",
            "token": "your-api-token",
        },
    }

.. include:: /snippets/vcs-credentials.rst

.. seealso::

   * :doc:`/admin/code-hosting`
   * :ref:`code-hosting-gitea-pull-requests`
   * `Creating a Gitea personal access token`_

.. _Creating a Gitea personal access token: https://docs.gitea.com/development/api-usage

.. setting:: GITLAB_CREDENTIALS

GITLAB_CREDENTIALS
------------------

.. versionadded:: 4.3

List for credentials for GitLab servers.

.. code-block:: python

    GITLAB_CREDENTIALS = {
        "gitlab.com": {
            "username": "weblate",
            "token": "your-api-token",
        },
    }

.. note::

   The personal access token needs the :guilabel:`api` scope to be able to use the API.

.. include:: /snippets/vcs-credentials.rst

.. seealso::

   * :ref:`code-hosting-gitlab-merge-requests`
   * `GitLab: Personal access token <https://docs.gitlab.com/user/profile/personal_access_tokens/>`_

.. setting:: GITHUB_CREDENTIALS

GITHUB_CREDENTIALS
------------------

.. versionadded:: 4.3

List for credentials for GitHub servers.

.. code-block:: python

    GITHUB_CREDENTIALS = {
        "api.github.com": {
            "username": "weblate",
            "token": "your-api-token",
        },
    }

.. note::

   It is possible to use both fine-grained personal access tokens and classic
   personal access tokens. The fine-grained tokens are limited to a single
   organization, so it won't work if you want Weblate to fork a repository
   outside the organization (typically to the user namespace).

   To clone, push and create pull requests, the read and write access to
   :guilabel:`Contents` and :guilabel:`Pull requests` is required.

   :guilabel:`Administration` might also be necessary for forking a repository
   if you intend to use forking and the original repository is not public.

.. hint::

   Use ``api.github.com`` as an API host for https://github.com/.

.. include:: /snippets/vcs-credentials.rst

.. seealso::

   * :ref:`code-hosting-github-pull-requests`
   * `Creating a GitHub personal access token`_

.. _Creating a GitHub personal access token: https://docs.github.com/en/authentication/keeping-your-account-and-data-secure/creating-a-personal-access-token

.. setting:: GITHUB_LEGACY_APP_WEBHOOK_SECRET

GITHUB_LEGACY_APP_WEBHOOK_SECRET
--------------------------------

.. versionadded:: 2026.8

Webhook secret for a legacy GitHub App which delivers events to the generic
GitHub webhook URL, ``/hooks/github/``.

App webhook deliveries to the generic URL are rejected when this setting is
empty or their ``X-Hub-Signature-256`` does not match. Ordinary repository
webhooks are unaffected. GitHub Apps registered through Weblate use their
per-App webhook URLs and do not use this setting.

Weblate processes only ``push`` events from the legacy App. A verified legacy
push can update existing components. Other verified legacy App events are
acknowledged with HTTP 201 and ignored.

.. code-block:: python

   GITHUB_LEGACY_APP_WEBHOOK_SECRET = "your-webhook-secret"

.. seealso::

   * :ref:`code-hosting-github-notifications`
   * :ref:`code-hosting-github-app-webhook`

.. setting:: BITBUCKETSERVER_CREDENTIALS

BITBUCKETSERVER_CREDENTIALS
---------------------------

.. versionadded:: 4.16

List for credentials for Bitbucket Data Center.

.. code-block:: python

    BITBUCKETSERVER_CREDENTIALS = {
        "git.self-hosted.com": {
            "username": "weblate",
            "token": "http-access-token",
        },
    }

.. include:: /snippets/vcs-credentials.rst

.. seealso::

   * :ref:`code-hosting-bitbucket-data-center-pull-requests`
   * `Bitbucket: HTTP access token <https://confluence.atlassian.com/bitbucketserver/http-access-tokens-939515499.html>`_

.. setting:: BITBUCKETCLOUD_CREDENTIALS

BITBUCKETCLOUD_CREDENTIALS
--------------------------

.. versionadded:: 5.8

Credentials for Bitbucket Cloud. Use ``bitbucket.org`` as the key, including
for repositories cloned over SSH from ``ssh.bitbucket.org``. Weblate sends API
requests to ``api.bitbucket.org``.

.. code-block:: python

    BITBUCKETCLOUD_CREDENTIALS = {
        "bitbucket.org": {
            "username": "your-email",
            "workspace": "your-workspace-slug",
            "token": "your-api-token",
        },
    }

The following configuration is available for each host:

``username``
    API user.
``workspace``
    The user workspace slug.
``token``
    The API token with `pullrequest:write` permission.

Additional settings not described here can be found at :ref:`settings-credentials`.

.. seealso::

   * :ref:`code-hosting-bitbucket-cloud-pull-requests`
   * `Create an API token <https://support.atlassian.com/bitbucket-cloud/docs/create-an-api-token/>`_
   * `API token permissions <https://support.atlassian.com/bitbucket-cloud/docs/api-token-permissions/>`_

.. setting:: AZURE_DEVOPS_CREDENTIALS

AZURE_DEVOPS_CREDENTIALS
------------------------

.. versionadded:: 5.2

List for credentials for Azure DevOps servers.

.. code-block:: python

    AZURE_DEVOPS_CREDENTIALS = {
        "dev.azure.com": {
            "username": "project-name",
            "token": "your-api-token",
            "organization": "organization-name",
        },
    }

The configuration dictionary consists of credentials defined for each API host.
The API host might be different from what you use in the web browser, for
example GitHub API is accessed as ``api.github.com``.

The following configuration is available for each host:

``username``
   The name of the Azure DevOps project. This is not the repository name.
``organization``
    The name of the organization of the project.
``workItemIds``
    An optional list of work items IDs from your organization. When provided
    new pull requests will have these attached.
``token``
   API token for the API user, required.

Additional settings not described here can be found at :ref:`settings-credentials`.

.. seealso::

   * :ref:`code-hosting-azure-devops-pull-requests`
   * `Azure DevOps: Personal access token <https://learn.microsoft.com/en-us/azure/devops/organizations/accounts/use-personal-access-tokens-to-authenticate?view=azure-devops&tabs=Windows>`_

.. setting:: GOOGLE_ANALYTICS_ID

GOOGLE_ANALYTICS_ID
-------------------

Google Analytics ID to turn on monitoring of Weblate using Google Universal Analytics.

.. note::

   Google Analytics 4 integration is currently not available for Weblate,
   please see https://github.com/WeblateOrg/weblate/issues/14015.

.. setting:: HIDE_REPO_CREDENTIALS

HIDE_REPO_CREDENTIALS
---------------------

Hide repository credentials from the web interface. In case you have repository
URL with user and password, Weblate will hide it when related info is shown to
users.

For example instead of ``https://user:password@git.example.com/repo.git`` it
will show just ``https://git.example.com/repo.git``. It tries to clean up VCS
error messages too in a similar manner.

.. note::

    On by default.

.. setting:: VERSION_DISPLAY

VERSION_DISPLAY
---------------

.. versionadded:: 5.17

Controls how prominently Weblate exposes its own version.

Supported values are:

``show``
    Show the version in shared UI such as the footer and expose it in
    :http:get:`/api/metrics/`.

``soft``
    Hide the version from prominent shared UI, while keeping it discoverable on
    the :guilabel:`About` page and in :http:get:`/api/metrics/`.

``hide``
    Hide the version from shared UI and :http:get:`/api/metrics/`. This also
    makes anonymous documentation links point to the latest documentation
    instead of the version matching the installed release.

Hiding the version is a recommended security practice in some corporations,
but it does not prevent an attacker from inferring the version by probing
behavior.

.. note::

    The default is ``show``.

.. setting:: HIDE_VERSION

HIDE_VERSION
------------

.. versionadded:: 4.3.1
.. deprecated:: 5.17

Compatibility alias for :setting:`VERSION_DISPLAY`. Set this to ``True`` to
get the same behavior as ``VERSION_DISPLAY = "hide"``.

.. setting:: INACTIVE_ACCOUNT_EXPIRY

INACTIVE_ACCOUNT_EXPIRY
-----------------------

The number of days of inactivity before Weblate schedules account removal.
The default is ``0``, which disables automatic account removal.

Weblate checks active accounts with an e-mail address daily. It excludes bots,
superusers, and accounts past their configured expiry. It queues a warning
30 days before removal, a reminder at least five days before removal, and a
final notice after anonymization. The notice periods start when Weblate queues
each message. Delivery is best effort. Signing in or using an authenticated
browser session or Weblate API token, including for Git exports, cancels
pending removal. Changing the account's primary e-mail address also counts
as activity and cancels pending removal. Confirming a password reset also
cancels removal, even if the user leaves before setting a new password.
Requesting a reset alone has no effect on the schedule.

Weblate records authenticated account use at most once per hour per account,
including read-only browser and API requests, even when this policy is disabled.
Before scheduling or removing an account that appears stale, Weblate also checks
the account's most recent recorded change. Browsing and read-only API requests
before activity recording was enabled may have left no activity record. Accounts
with no recent activity on record can receive a warning on the first check.

Disabling the policy clears pending removals at the next check.
:setting:`AUDITLOG_EXPIRY` controls how long removal audit entries are retained.

.. seealso::

   :doc:`/admin/privacy`

.. setting:: INTERNAL_BOT_EMAIL_TEMPLATE

INTERNAL_BOT_EMAIL_TEMPLATE
---------------------------

.. versionadded:: 2026.7.1

Template used to generate e-mail addresses for internal Weblate bot accounts.
Defaults to ``"noreply-{scope}-{name}@weblate.org"``.

It can contain ``{scope}``, ``{name}``, ``{username}``, ``{site_title}``, and
``{site_domain}``.

Use ``{scope}`` and ``{name}`` when generating the e-mail local part. The
``{username}`` value contains the internal ``scope:name`` username.

Existing internal service bot accounts are updated when :wladmin:`migrate` is
run. Project and site :ref:`API token <api-tokens>` accounts are not affected.

.. setting:: IP_BEHIND_REVERSE_PROXY

IP_BEHIND_REVERSE_PROXY
-----------------------

Indicates whether Weblate is running behind a reverse proxy.

If set to ``True``, Weblate gets IP address from a header defined by
:setting:`IP_PROXY_HEADER`.

.. warning::

   The reverse proxy which connects to Weblate must overwrite the configured
   header or append a verified peer address at the position selected by
   :setting:`IP_PROXY_OFFSET`. Weblate does not verify which peer supplied the
   header, so trusting a client-controlled value allows IP address spoofing.

   Ensure that untrusted clients cannot reach Weblate without passing through
   the trusted proxy.

.. note::

    This is not on by default.

.. seealso::

   * :ref:`reverse-proxy`
   * :ref:`rate-limit`
   * :setting:`IP_PROXY_HEADER`
   * :setting:`IP_PROXY_OFFSET`

.. setting:: IP_PROXY_HEADER

IP_PROXY_HEADER
---------------

Indicates which header Weblate should obtain the IP address from when
:setting:`IP_BEHIND_REVERSE_PROXY` is turned on.

Defaults to ``HTTP_X_FORWARDED_FOR``.

.. seealso::

   * :ref:`reverse-proxy`
   * :ref:`rate-limit`
   * :setting:`django:SECURE_PROXY_SSL_HEADER`
   * :setting:`IP_BEHIND_REVERSE_PROXY`
   * :setting:`IP_PROXY_OFFSET`

.. setting:: IP_PROXY_OFFSET

IP_PROXY_OFFSET
---------------

.. versionchanged:: 5.0.1

    The default changed from 1 to -1.

Indicates which part of :setting:`IP_PROXY_HEADER` is used as client IP
address.

Depending on your setup, this header might consist of several IP addresses,
(for example ``X-Forwarded-For: client-ip, proxy-a, proxy-b``) and you can configure
which address from the header is used as client IP address here.

.. warning::

   Setting this affects the security of your installation. Select only an
   address added or verified by a proxy under your control. Addresses supplied
   by the client are untrusted. Ensure that the selected offset matches how
   your proxies construct the header.

   See <https://developer.mozilla.org/en-US/docs/Web/HTTP/Reference/Headers/X-Forwarded-For#security_and_privacy_concerns> for more details.

Defaults to -1.

.. seealso::

   * :ref:`reverse-proxy`
   * :ref:`rate-limit`
   * :setting:`django:SECURE_PROXY_SSL_HEADER`
   * :setting:`IP_BEHIND_REVERSE_PROXY`
   * :setting:`IP_PROXY_HEADER`

.. setting:: LEGAL_DOCUMENT_CSS_CLASS

LEGAL_DOCUMENT_CSS_CLASS
------------------------

.. versionadded:: 2026.7

CSS class added to the wrappers around legal document templates.

Defaults to ``"tos"``. Weblate does not attach styling to this class; custom
legal styles can use it to target document wrappers. Set this to an empty
string to render legal documents without a wrapper class.

.. code-block:: python

   LEGAL_DOCUMENT_CSS_CLASS = ""

.. seealso::

   * :ref:`legal`
   * :ref:`legal-customization`

.. setting:: LEGAL_HIDDEN_DOCUMENTS

LEGAL_HIDDEN_DOCUMENTS
----------------------

.. versionadded:: 2026.7

List of legal document page identifiers to hide from the legal module.

The ``index`` page is always visible. Supported document identifiers are
``terms``, ``cookies``, ``privacy``, and ``contracts``.

Hidden pages are removed from the legal menu and return a 404 response when
requested directly. When legal document confirmation is enabled, leaving
:setting:`LEGAL_URL` unset makes confirmation embed the terms template, even
if ``terms`` is hidden. Hiding ``privacy`` without :setting:`PRIVACY_URL` makes
confirmation cover only the terms.

Links exposed through the ``terms_url`` and ``privacy_url`` template variables
use :setting:`LEGAL_URL` and :setting:`PRIVACY_URL` first when configured.
Otherwise, they link to the visible internal legal page. Hidden pages have no
link when no external URL is configured.

With legal document confirmation enabled, setting :setting:`LEGAL_URL` makes
the confirmation page link to the external terms document instead of embedding
:file:`legal/documents/tos.html`. When a privacy policy link is available, the
confirmation covers both documents. If ``privacy`` is hidden and
:setting:`PRIVACY_URL` is unset, it covers only the terms.

In non-Docker deployments, define :setting:`LEGAL_URL` and any
:setting:`LEGAL_HIDDEN_DOCUMENTS` before ``SPECTACULAR_SETTINGS`` is created so
the API schema terms link uses the same URL.

.. code-block:: python

   LEGAL_HIDDEN_DOCUMENTS = ("contracts",)

.. seealso::

   :ref:`legal`

.. setting:: LEGAL_TOS_DATE

LEGAL_TOS_DATE
--------------

.. versionadded:: 4.15

.. note::

   You need :ref:`legal` installed to make this work.

Date of the legal documents users last agreed to. Whenever the date changes,
users are required to agree with the current terms of service and, when a
privacy policy link is available, the privacy policy.

.. code-block:: python

   from datetime import date

   LEGAL_TOS_DATE = date(2022, 2, 2)

.. setting:: LEGAL_URL

LEGAL_URL
---------

URL where your Weblate instance shows its legal documents.

.. hint::

    When the :ref:`legal` module is enabled, this URL takes priority over its
    internal terms page in document links. The default terms template links to
    this URL when visited directly.

Example:

.. code-block:: python

    LEGAL_URL = "https://weblate.org/terms/"

.. seealso::

   :setting:`PRIVACY_URL`

.. setting:: LICENSE_EXTRA

LICENSE_EXTRA
-------------

Additional licenses to include in the license choices.

.. note::

    Each license definition should be a tuple of its short name, a long name, a URL and a boolean, indicating whether it is a libre license.

For example:

.. code-block:: python

    LICENSE_EXTRA = [
        (
            "AGPL-3.0",
            "GNU Affero General Public License v3.0",
            "https://www.gnu.org/licenses/agpl-3.0-standalone.html",
            True,
        ),
    ]

.. setting:: LICENSE_FILTER

LICENSE_FILTER
--------------

.. versionchanged:: 4.3

    Setting this to blank value now disables license alert.

Filter list of licenses to show. This also disables the license alert when set
to empty.

.. note::

    This filter uses the short license names.

For example:

.. code-block:: python

    LICENSE_FILTER = {"AGPL-3.0", "GPL-3.0-or-later"}

Following disables the license alert:

.. code-block:: python

    LICENSE_FILTER = set()

.. seealso::

    :ref:`alerts`

.. setting:: LICENSE_REQUIRED

LICENSE_REQUIRED
----------------

Defines whether the license attribute in :ref:`component` is required.

.. note::

    This is off by default.

.. setting:: LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH

LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH
-----------------------------------------

Whether the length of a given translation should be limited.
The restriction is the length of the source string × 10 characters.

.. hint::

    Set this to ``False`` to allow longer translations (up to 10,000 characters) irrespective of source string length.

.. note::

    Defaults to ``True``.

.. setting:: LOCALIZE_CDN_URL
.. setting:: LOCALIZE_CDN_PATH

LOCALIZE_CDN_URL and LOCALIZE_CDN_PATH
--------------------------------------

These settings configure the CDN add-ons, including
:ref:`addon-weblate.cdn.cdnjs`, :ref:`addon-weblate.cdn.files`, and
:ref:`addon-weblate.cdn.kotlin`.
:setting:`LOCALIZE_CDN_URL` defines root URL where the localization CDN is
available and :setting:`LOCALIZE_CDN_PATH` defines path where Weblate should
store generated files which will be served at the :setting:`LOCALIZE_CDN_URL`.
The files are served by your web server or CDN, not by Weblate; see
:ref:`cdn-server-security` for secure serving guidance.

.. hint::

   On Hosted Weblate, this uses ``https://weblate-cdn.com/``.

.. seealso::

   * :ref:`addon-weblate.cdn.cdnjs`
   * :ref:`addon-weblate.cdn.files`
   * :ref:`addon-weblate.cdn.kotlin`

.. setting:: PIWIK_SITE_ID
.. setting:: MATOMO_SITE_ID

MATOMO_SITE_ID
--------------

ID of the site in Matomo (formerly Piwik) you want to use for tracking Weblate.

.. note::

    This integration does not support the Matomo Tag Manager.

.. seealso::

   :setting:`MATOMO_URL`

.. setting:: PIWIK_URL
.. setting:: MATOMO_URL

MATOMO_URL
----------

Full URL (including trailing slash) of a Matomo (formerly Piwik) installation you want
to use to track Weblate use. Please check <https://matomo.org/> for more details.

.. hint::

    This integration does not support the Matomo Tag Manager.

For example:

.. code-block:: python

    MATOMO_SITE_ID = 1
    MATOMO_URL = "https://example.matomo.cloud/"

.. seealso::

   :setting:`MATOMO_SITE_ID`

.. setting:: NEARBY_MESSAGES

NEARBY_MESSAGES
---------------

Number of nearby strings to show in each direction in the full editor.

This is just a default value, users can adjust this in :ref:`user-profile`.

.. setting:: DEFAULT_PAGE_LIMIT

DEFAULT_PAGE_LIMIT
------------------

.. versionadded:: 4.7

Default number of elements to display when pagination is active.

.. setting:: PAGURE_CREDENTIALS

PAGURE_CREDENTIALS
------------------

.. versionadded:: 4.3.2

List for credentials for Pagure servers.

.. code-block:: python

    PAGURE_CREDENTIALS = {
        "pagure.io": {
            "username": "weblate",
            "token": "your-api-token",
        },
    }

.. include:: /snippets/vcs-credentials.rst

.. seealso::

   * :ref:`code-hosting-pagure-merge-requests`
   * `Pagure API <https://pagure.io/api/0/>`_

.. setting:: PASSWORD_MINIMAL_STRENGTH

PASSWORD_MINIMAL_STRENGTH
-------------------------

.. versionadded:: 5.10.2

Minimal password score as evaluated by the `zxcvbn
<https://github.com/dwolfhub/zxcvbn-python>`_ password strength estimator.

Defaults to 0, which means strength checking is disabled.

.. seealso::

   * :ref:`password-authentication`
   * :envvar:`WEBLATE_MIN_PASSWORD_SCORE`

.. setting:: PASSWORD_RESET_URL

PASSWORD_RESET_URL
------------------

.. versionadded:: 5.17

URL for password reset when authentication is handled by an external identity provider, such as LDAP, SAML, or OAuth.

When set, :guilabel:`Forgot your password?` on the sign-in page links to this URL
instead of Weblate's built-in password reset page.

.. setting:: PRIVACY_URL

PRIVACY_URL
-----------

.. versionadded:: 4.8.1

URL where your Weblate instance shows its privacy policy.

.. hint::

    When the :ref:`legal` module is enabled, this URL takes priority over its
    internal privacy page in document links. The default privacy template links
    to this URL when visited directly.

Example:

.. code-block:: python

    PRIVACY_URL = "https://weblate.org/terms/"

.. seealso::

   :setting:`LEGAL_URL`

.. setting:: PRIVATE_COMMIT_EMAIL_OPT_IN

PRIVATE_COMMIT_EMAIL_OPT_IN
---------------------------

.. versionadded:: 4.15

Configures whether the private commit e-mail is opt-in or opt-out.

With ``True`` (the default), users use their account e-mail unless they choose a
private commit e-mail. Set to ``False`` to use
:setting:`PRIVATE_COMMIT_EMAIL_TEMPLATE` by default.

.. hint::

   This setting applies to new and existing users who have not explicitly chosen
   a commit e-mail. Users can still choose their account e-mail in the
   :ref:`profile-account` settings. Bot accounts do not use the private default.

.. seealso::

   * :doc:`/admin/privacy`
   * :ref:`profile`
   * :setting:`PRIVATE_COMMIT_EMAIL_TEMPLATE`

.. setting:: PRIVATE_COMMIT_EMAIL_TEMPLATE

PRIVATE_COMMIT_EMAIL_TEMPLATE
-----------------------------

.. versionadded:: 4.15

Template to generate a private commit e-mail for a user. Defaults to ``"user-{user_id}@users.noreply.{site_domain}"``.

It can contain ``{user_id}``, ``{username}``, ``{site_title}``, and ``{site_domain}``.

Set to a blank string to disable private commit e-mails and use the account
e-mail when no commit e-mail has been explicitly chosen.

The default template uses the user ID rather than the username. Changing the
template alone does not make private commit e-mails the default.

.. versionchanged:: 2026.11

   The default previously used ``"{username}@users.noreply.{site_domain}"``.
   Configure that template explicitly to retain the previous generated addresses.
   Explicitly selected commit e-mail addresses are not changed.

.. note::

   Using a different commit e-mail is opt-in for users unless configured by
   :setting:`PRIVATE_COMMIT_EMAIL_OPT_IN`. Users can configure their commit e-mail in
   the :ref:`profile`.

.. seealso::

   :doc:`/admin/privacy`

.. setting:: PRIVATE_COMMIT_NAME_OPT_IN

PRIVATE_COMMIT_NAME_OPT_IN
--------------------------

.. versionadded:: 5.16

Configures whether the private commit name is opt-in or opt-out.

With ``True`` (the default), users use their account name unless they choose a
private commit name. Set to ``False`` to use
:setting:`PRIVATE_COMMIT_NAME_TEMPLATE` by default.

.. hint::

   This setting applies to new and existing users who have not explicitly chosen
   a commit name. Users can still choose their account name in the
   :ref:`profile-account` settings. Bot accounts use their account name.

.. seealso::

   * :doc:`/admin/privacy`
   * :ref:`profile`
   * :setting:`PRIVATE_COMMIT_NAME_TEMPLATE`

.. setting:: PRIVATE_COMMIT_NAME_TEMPLATE

PRIVATE_COMMIT_NAME_TEMPLATE
----------------------------

.. versionadded:: 5.16

Template to generate a private commit name for a user. Defaults to ``"{site_title} user {user_id}"``.

It can contain ``{user_id}``, ``{username}``, ``{site_title}``, and ``{site_domain}``.

Set to a blank string to disable private commit names and use the account name.
Changing the template alone does not make private commit names the default.

.. note::

   Using a different commit name is opt-in for users unless configured by
   :setting:`PRIVATE_COMMIT_NAME_OPT_IN`. Users can configure their commit name in
   the :ref:`profile`.

.. seealso::

   :doc:`/admin/privacy`

.. setting:: PROJECT_BACKUP_KEEP_COUNT

PROJECT_BACKUP_KEEP_COUNT
-------------------------

.. versionadded:: 4.14

Defines how many backups per project are kept on the server. Defaults to 3.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_KEEP_DAYS

PROJECT_BACKUP_KEEP_DAYS
------------------------

.. versionadded:: 4.14

Defines how long the project backups will be kept on the server. Defaults to 30 days.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_UPLOAD_MAX_SIZE

PROJECT_BACKUP_UPLOAD_MAX_SIZE
------------------------------

.. versionadded:: 5.17.1

Configures the maximum size, in bytes, for uploaded project backup ZIP files.
Defaults to 536870912 bytes (512 MiB).

In Docker, configure this using the ``WEBLATE_PROJECT_BACKUP_UPLOAD_MAX_SIZE``
environment variable. Docker setups can also be constrained by
:envvar:`CLIENT_MAX_BODY_SIZE`; other deployments can be constrained by their
reverse proxy request body-size limit.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_IMPORT_MAX_MEMBERS

PROJECT_BACKUP_IMPORT_MAX_MEMBERS
---------------------------------

.. versionadded:: 5.17

Defines the maximum number of ZIP entries allowed when importing a project
backup.

This is a safeguard against malformed or intentionally fragmented archives.
Defaults to 100000 entries.

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MAX_MEMBERS`` environment variable.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE

PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE
------------------------------------------

Limits estimated memory use while parsing JSON files in an imported project
backup. Defaults to 1073741824 bytes (1 GiB). Before parsing, Weblate charges
twice the JSON source size, 256 bytes per object opening, and 64 bytes per
string, array opening, member separator, or element separator. Punctuation
inside strings is excluded. The charges accumulate across JSON files in the
archive. This limit is separate from the ZIP size limit and can be increased
for unusually large projects.

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE`` environment variable.

.. setting:: PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE

PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE
-------------------------------------------------

.. versionadded:: 5.17.1

Defines the maximum total uncompressed size, in bytes, for ZIP entries in an
imported project backup. Defaults to 536870912 bytes (512 MiB).

This limits archives that are small when uploaded but expand to much more data
during validation or restore.

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE`` environment
variable.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE

PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE
-----------------------------------------------

.. versionadded:: 5.17

Defines the maximum uncompressed size, in bytes, for a single highly
compressed ZIP entry in an imported project backup.

An entry is rejected only when its uncompressed size exceeds this limit and
its compression ratio exceeds
:setting:`PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO`. Entries at or
below this limit are allowed regardless of compression ratio. Large entries
that compress poorly are also allowed. The total uncompressed size remains
bounded by :setting:`PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE`.
Defaults to 262144000 bytes (250 MiB).

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE`` environment
variable.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE

PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE
------------------------------------

.. versionadded:: 5.17

Defines the minimum uncompressed size, in bytes, for checking the compression
ratio of an entry that already exceeds
:setting:`PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE`. Smaller files are
allowed regardless of compression ratio. Defaults to 1048576 bytes (1 MiB),
which is below the default compressed-entry size threshold and therefore does
not further restrict the check unless the thresholds are changed.

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE`` environment variable.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO

PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO
------------------------------------------------

.. versionadded:: 5.17

Defines the maximum allowed ratio between the uncompressed and compressed size
for a large ZIP entry during project backup import.

This is used together with
:setting:`PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE` and
:setting:`PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE` to detect suspiciously
compressed entries while still allowing large repository pack files and other
low-compression content. Defaults to 250.

In Docker, configure this using the
``WEBLATE_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO`` environment
variable.

.. seealso::

   :ref:`projectbackup`

.. setting:: PROJECT_NAME_RESTRICT_RE

PROJECT_NAME_RESTRICT_RE
------------------------

.. versionadded:: 4.15

Defines a regular expression to restrict project naming. Any matching names will be rejected.

.. seealso::

   :ref:`project-name`

.. setting:: PROJECT_WEB_RESTRICT_HOST

PROJECT_WEB_RESTRICT_HOST
-------------------------

.. versionadded:: 4.16.2

Reject using certain hosts in project website. Any subdomain is matched, so
including ``example.com`` will block ``test.example.com`` as well. The list
should contain lower case strings only, the parsed domain is lower cased before
matching.

Default configuration:

.. code-block:: python

   PROJECT_WEB_RESTRICT_HOST = {"localhost"}

.. seealso::

   * :ref:`project-web`
   * :setting:`PROJECT_WEB_RESTRICT_NUMERIC`
   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`
   * :setting:`PROJECT_WEB_RESTRICT_RE`
   * :setting:`PROJECT_WEB_RESTRICT_ALLOWLIST`

.. setting:: PROJECT_WEB_RESTRICT_ALLOWLIST

PROJECT_WEB_RESTRICT_ALLOWLIST
------------------------------

.. versionadded:: 5.17

Defines a set of project slugs exempt from
:setting:`PROJECT_WEB_RESTRICT_HOST`, :setting:`PROJECT_WEB_RESTRICT_NUMERIC`,
:setting:`PROJECT_WEB_RESTRICT_PRIVATE`, and
:setting:`PROJECT_WEB_RESTRICT_RE` when validating the project website.
Project slugs are matched case-insensitively.

.. caution::

   This exemption weakens outbound URL protections for matching projects,
   including the private-target restriction enforced by
   :setting:`PROJECT_WEB_RESTRICT_PRIVATE`. Use it only for trusted,
   administrator-managed projects where bypassing these checks is intentional.

Default configuration:

.. code-block:: python

   PROJECT_WEB_RESTRICT_ALLOWLIST = set()

.. seealso::

   * :ref:`project-web`
   * :setting:`PROJECT_WEB_RESTRICT_HOST`
   * :setting:`PROJECT_WEB_RESTRICT_NUMERIC`
   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`
   * :setting:`PROJECT_WEB_RESTRICT_RE`


.. setting:: PROJECT_WEB_RESTRICT_NUMERIC

PROJECT_WEB_RESTRICT_NUMERIC
----------------------------

.. versionadded:: 4.16.2

Reject using numeric IP address in project website. On by default.

.. seealso::

   * :ref:`project-web`
   * :setting:`PROJECT_WEB_RESTRICT_HOST`
   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`
   * :setting:`PROJECT_WEB_RESTRICT_RE`

.. setting:: PROJECT_WEB_RESTRICT_PRIVATE

PROJECT_WEB_RESTRICT_PRIVATE
----------------------------

.. versionadded:: 5.17

Reject using project website and repository browser URLs pointing to internal or
non-public addresses. On by default.

.. seealso::

   * :ref:`project-web`
   * :ref:`component-repoweb`
   * :setting:`PROJECT_WEB_RESTRICT_HOST`
   * :setting:`PROJECT_WEB_RESTRICT_NUMERIC`
   * :setting:`PROJECT_WEB_RESTRICT_RE`

.. setting:: PROJECT_WEB_RESTRICT_RE

PROJECT_WEB_RESTRICT_RE
-----------------------

.. versionadded:: 4.15

Defines a regular expression to limit what can be entered as :ref:`project-web`. Any matching URLs will be rejected.

.. seealso::

   * :ref:`project-web`
   * :setting:`PROJECT_WEB_RESTRICT_HOST`
   * :setting:`PROJECT_WEB_RESTRICT_NUMERIC`
   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`

.. setting:: WEBHOOK_PRIVATE_ALLOWLIST

WEBHOOK_PRIVATE_ALLOWLIST
-------------------------

.. versionadded:: 5.17

Defines hostnames or domains exempt from :setting:`WEBHOOK_RESTRICT_PRIVATE`
for outbound webhook delivery. Entries follow Django host matching semantics,
so values such as ``hooks.internal.example`` or ``.internal.example`` can be
used.

Default configuration:

.. code-block:: python

   WEBHOOK_PRIVATE_ALLOWLIST = []

.. seealso::

   * :setting:`WEBHOOK_RESTRICT_PRIVATE`

.. setting:: WEBHOOK_RESTRICT_PRIVATE

WEBHOOK_RESTRICT_PRIVATE
------------------------

.. versionadded:: 5.17

Reject webhook URLs pointing to internal or non-public addresses unless the
target host is included in :setting:`WEBHOOK_PRIVATE_ALLOWLIST`. On by default.

When enabled, hostnames that cannot be resolved during validation are rejected
unless they are explicitly included in :setting:`WEBHOOK_PRIVATE_ALLOWLIST`.

.. seealso::

   * :ref:`addon-weblate.webhook.webhook`
   * :setting:`WEBHOOK_PRIVATE_ALLOWLIST`

.. setting:: PUBLIC_ENGAGE

PUBLIC_ENGAGE
-------------

.. versionadded:: 5.16.2

Allows public engage page even with :setting:`REQUIRE_LOGIN`.

.. seealso::

   * :ref:`promotion`

.. setting:: REPORT_EXPIRY

REPORT_EXPIRY
-------------

Defines how many days generated translation reports are retained. Defaults to
90 days. Changing the value also changes when existing reports become eligible
for removal by the daily cleanup task.

.. setting:: RATELIMIT_NOTIFICATION_LIMITS

RATELIMIT_NOTIFICATION_LIMITS
-----------------------------

.. versionadded:: 5.14

Limits how many notifications for a single user will be sent out.

The default setting is:

.. code-block:: python

    # Multi-level rate limiting for email notifications
    # Each tuple contains (max_emails, time_window_seconds)
    RATELIMIT_NOTIFICATION_LIMITS = [
        # Prevent burst sends - 3 emails per 2 minutes
        (3, 120),
        # Equalize to avoid getting blocked for too long - 10 emails per hour
        (10, 3600),
        # Daily limit: 50 emails per day
        (50, 86400),
    ]


.. setting:: API_RATELIMIT_ANON

API_RATELIMIT_ANON
------------------

.. versionadded:: 2026.10

Default anonymous :ref:`API rate limit <api-rate>`. Defaults to ``"100/day"``.
Rates use a request count and a period of seconds, minutes, hours, or days, for
example ``"100/hour"``. A zero count rejects every request covered by this
throttle; ``None`` disables this throttle. Anonymous requests without an IP
override are also subject to :setting:`API_RATELIMIT_USER`.

.. setting:: API_RATELIMIT_USER

API_RATELIMIT_USER
------------------

.. versionadded:: 2026.10

Default authenticated :ref:`API rate limit <api-rate>`. Defaults to
``"5000/hour"``. Uses the same rate syntax as :setting:`API_RATELIMIT_ANON`.
Authenticated requests are counted per user; anonymous requests are counted
per client IP. Set ``None`` to disable this throttle.

.. setting:: API_RATELIMIT_USER_OVERRIDES

API_RATELIMIT_USER_OVERRIDES
----------------------------

.. versionadded:: 2026.10

Mapping of exact usernames to API rate limits. Defaults to an empty dictionary.
Override rates require a positive request count, or ``None`` for an exemption.
These rules take precedence over :setting:`API_RATELIMIT_IP_OVERRIDES`.

.. code-block:: python

    API_RATELIMIT_USER_OVERRIDES = {"automation": "20000/hour"}

.. setting:: API_RATELIMIT_IP_OVERRIDES

API_RATELIMIT_IP_OVERRIDES
--------------------------

.. versionadded:: 2026.10

Mapping of IPv4 or IPv6 addresses and CIDR networks to API rate limits. Defaults
to an empty dictionary. The most specific matching network applies to both
anonymous and authenticated requests, unless a username override matches.
CIDRs must specify network addresses; duplicate normalized networks are rejected.
Override rates require a positive request count, or ``None`` for an exemption.

.. code-block:: python

    API_RATELIMIT_IP_OVERRIDES = {
        "192.0.2.42": None,
        "198.51.100.0/24": "10000/hour",
        "2001:db8::/48": "10000/hour",
    }

See :ref:`api-rate` for counting behavior and trusted proxy requirements.

.. setting:: RATELIMIT_ATTEMPTS

RATELIMIT_ATTEMPTS
------------------

Maximum number of authentication attempts before rate limiting is applied.

Defaults to 5.

.. seealso::

   * :ref:`rate-limit`
   * :setting:`RATELIMIT_WINDOW`
   * :setting:`RATELIMIT_LOCKOUT`

.. setting:: RATELIMIT_WINDOW

RATELIMIT_WINDOW
----------------

How long authentication is accepted after rate limiting applies.

An amount of seconds, defaulting to 300 (5 minutes).

.. seealso::

   * :ref:`rate-limit`
   * :setting:`RATELIMIT_ATTEMPTS`
   * :setting:`RATELIMIT_LOCKOUT`

.. setting:: RATELIMIT_LOCKOUT

RATELIMIT_LOCKOUT
-----------------

How long authentication is locked after rate limiting applies.

An amount of seconds defaulting to 600 (10 minutes).

.. seealso::

   * :ref:`rate-limit`
   * :setting:`RATELIMIT_ATTEMPTS`
   * :setting:`RATELIMIT_WINDOW`

.. setting:: RATELIMIT_BULK_EDIT_ATTEMPTS

RATELIMIT_BULK_EDIT_ATTEMPTS
----------------------------

Maximum browser bulk-edit submissions per user during
:setting:`RATELIMIT_BULK_EDIT_WINDOW`. Defaults to 10. Preview requests count
toward this limit.

.. setting:: RATELIMIT_BULK_EDIT_WINDOW

RATELIMIT_BULK_EDIT_WINDOW
--------------------------

Window for browser bulk-edit rate limiting, in seconds. Defaults to 60.

.. setting:: RATELIMIT_BULK_EDIT_LOCKOUT

RATELIMIT_BULK_EDIT_LOCKOUT
---------------------------

Lockout after exceeding the browser bulk-edit rate limit, in seconds. Defaults
to 60.

.. setting:: RATELIMIT_UPLOAD_ATTEMPTS

RATELIMIT_UPLOAD_ATTEMPTS
-------------------------

Maximum translation and translation-memory upload attempts per user through the
web interface during :setting:`RATELIMIT_UPLOAD_WINDOW`. Defaults to 10.
Superusers are exempt. Uploads rejected before the upload permission check do
not count.
REST translation uploads count toward :ref:`api-rate`.

.. setting:: RATELIMIT_UPLOAD_WINDOW

RATELIMIT_UPLOAD_WINDOW
-----------------------

Window for translation upload rate limiting, in seconds. Defaults to 60.

.. setting:: RATELIMIT_UPLOAD_LOCKOUT

RATELIMIT_UPLOAD_LOCKOUT
------------------------

Lockout after exceeding the translation upload rate limit, in seconds.
Defaults to 60.

.. setting:: RATELIMIT_MACHINERY_ATTEMPTS

RATELIMIT_MACHINERY_ATTEMPTS
----------------------------

Maximum interactive machine-translation requests per user during
:setting:`RATELIMIT_MACHINERY_WINDOW`. Defaults to 120. The usual superuser
rate-limit exemption applies.

The editor sends one request per service when loading automatic suggestions.
For example, loading suggestions from three services for 30 strings uses 90
requests. Translation memory searches in the editor also count towards this
limit.

Interactive requests also allow at most two concurrent calls per user per
configured service installation. Other installations remain available. Excess
requests return HTTP 429. Slots are released on completion or failure.
Disconnected requests retain their slots until the provider work finishes,
including synchronous calls already running in executor threads. If a worker
exits, PostgreSQL releases its slots when its database session ends.

.. setting:: RATELIMIT_MACHINERY_WINDOW

RATELIMIT_MACHINERY_WINDOW
--------------------------

Window for interactive machine-translation rate limiting, in seconds. Defaults
to 60.

.. setting:: RATELIMIT_MACHINERY_LOCKOUT

RATELIMIT_MACHINERY_LOCKOUT
---------------------------

Lockout after exceeding the interactive machine-translation rate limit, in
seconds. Defaults to 60.

.. setting:: RATELIMIT_TRANSLATE_ATTEMPTS

RATELIMIT_TRANSLATE_ATTEMPTS
----------------------------

Maximum number of translation or suggestion submissions per user during
:setting:`RATELIMIT_TRANSLATE_WINDOW`. Defaults to 60. The classic and Zen
editors share this limit.

.. setting:: RATELIMIT_TRANSLATE_WINDOW

RATELIMIT_TRANSLATE_WINDOW
--------------------------

Window for translation and suggestion submissions, in seconds. Defaults to 60.

.. setting:: RATELIMIT_TRANSLATE_LOCKOUT

RATELIMIT_TRANSLATE_LOCKOUT
---------------------------

Lockout after exceeding the translation submission limit, in seconds.
Defaults to 60. Each rejected submission restarts the lockout.

.. versionchanged:: 2027.1.0

   The default no longer inherits :setting:`RATELIMIT_LOCKOUT`.

.. setting:: RATELIMIT_OCR_ATTEMPTS

RATELIMIT_OCR_ATTEMPTS
----------------------

Maximum screenshot image text searches per signed-in session during
:setting:`RATELIMIT_OCR_WINDOW`. Defaults to 6.

.. setting:: RATELIMIT_OCR_WINDOW

RATELIMIT_OCR_WINDOW
--------------------

Window for screenshot image text search rate limiting, in seconds. Defaults to 60.

.. setting:: RATELIMIT_OCR_LOCKOUT

RATELIMIT_OCR_LOCKOUT
---------------------

Lockout after exceeding the screenshot image text search rate limit, in seconds.
Defaults to 60.

.. setting:: REGISTRATION_ALLOW_BACKENDS

REGISTRATION_ALLOW_BACKENDS
---------------------------

.. versionadded:: 4.1

List of authentication backends to allow registration from. This only limits
new registrations, users can still authenticate and add authentication using
all configured authentication backends.

It is recommended to keep :setting:`REGISTRATION_OPEN` on while limiting
registration backends, otherwise users will be able to register, but Weblate
will not show links to register in the user interface.

Example:

.. code-block:: python

    REGISTRATION_ALLOW_BACKENDS = ["azuread-oauth2", "azuread-tenant-oauth2"]

.. hint::

   The backend names match names used in the URL for authentication.

.. seealso::

   * :setting:`REGISTRATION_OPEN`
   * :doc:`auth`

.. setting:: REGISTRATION_CAPTCHA

REGISTRATION_CAPTCHA
--------------------

Whether registration of new accounts is protected by a CAPTCHA. Defaults to enabled.

If turned on, a CAPTCHA is added to all pages where a user enters their e-mail address:

* New account registration.
* Password recovery.
* Adding e-mail to an account.
* Contact form for users that are not signed in.

The protection currently consists of following steps:

* Mathematical captcha to be solved by the user.
* Proof of work challenge calculated by the browser. The difficulty can be adjusted using :setting:`ALTCHA_COST`, :setting:`ALTCHA_MEMORY_COST`, and :setting:`ALTCHA_PARALLELISM`.

.. setting:: REGISTRATION_EMAIL_MATCH

REGISTRATION_EMAIL_MATCH
------------------------

Allows you to filter which e-mail addresses can register.

The restriction also applies to addresses imported from authentication
providers and addresses selected as public or commit e-mail addresses.
Provider addresses that do not match are skipped. This includes GitHub
noreply addresses: to use them for commits, explicitly allow
``users.noreply.github.com`` in the expression.

Defaults to ``.*``, which allows any e-mail address to be registered.

You can use it to restrict registration to a single e-mail domain:

.. code-block:: python

    REGISTRATION_EMAIL_MATCH = r"^.*@weblate\.org$"

.. setting:: REGISTRATION_ALLOW_DISPOSABLE_EMAILS

REGISTRATION_ALLOW_DISPOSABLE_EMAILS
------------------------------------

.. versionadded:: 5.16.1

Allow registration with disposable e-mail domains. When enabled, the
disposable domain blocklist is bypassed. Default is ``False``.

This also applies to addresses imported from authentication providers and
addresses selected as public or commit e-mail addresses.

.. seealso::

   - :setting:`REGISTRATION_EMAIL_MATCH`
   - :envvar:`WEBLATE_REGISTRATION_ALLOW_DISPOSABLE_EMAILS`

.. setting:: REGISTRATION_OPEN

REGISTRATION_OPEN
-----------------

Whether registration of new accounts is currently permitted.
Defaults to enabled.

This setting affects built-in authentication by e-mail address or through the
Python Social Auth (you can allow certain back-ends using
:setting:`REGISTRATION_ALLOW_BACKENDS`).

.. note::

   If using third-party authentication methods such as :ref:`ldap-auth`, it
   just hides the registration form, but new users might still be able to sign
   in and create accounts.

.. seealso::

   * :setting:`REGISTRATION_ALLOW_BACKENDS`
   * :setting:`REGISTRATION_EMAIL_MATCH`
   * :doc:`auth`

.. setting:: REGISTRATION_REBIND

REGISTRATION_REBIND
-------------------

.. versionadded:: 4.16

Allow signed-out users to link a new third-party authentication provider to an
existing account when its e-mail address matches. Turn this on when migrating
between trusted authentication providers. Existing users can add a provider
while signed in regardless of this setting. E-mail registration and password
reset use their own confirmation flow and are not affected.

.. note::

   Off by default. When enabled, Weblate trusts configured providers' e-mail
   claims for account matching. Use only providers that verify these addresses;
   otherwise another person could link an identity to an existing account.

.. setting:: REPOSITORY_ALERT_THRESHOLD

REPOSITORY_ALERT_THRESHOLD
--------------------------

.. versionadded:: 4.0.2

Threshold for triggering an alert when Weblate's checkout is missing upstream
commits. The alert is raised when the number of missing commits exceeds this
setting, which defaults to 25.

.. seealso::

   :ref:`alerts`

.. setting:: OIDC_PROVIDER_ENABLED

OIDC_PROVIDER_ENABLED
---------------------

.. versionadded:: 2026.11

Enable Weblate's optional :ref:`oidc-provider`. Defaults to ``False``.
Install the ``oidc`` extra, add ``weblate.oidc`` and ``oauth2_provider`` to
:setting:`django:INSTALLED_APPS`, and configure signing keys before enabling it.

.. setting:: OAUTH2_PROVIDER

OAUTH2_PROVIDER
---------------

.. versionadded:: 2026.11

Configuration dictionary for the optional :ref:`oidc-provider`, using
`Django OAuth Toolkit settings <https://django-oauth-toolkit.readthedocs.io/en/stable/settings.html>`_.
``OIDC_RSA_PRIVATE_KEY`` must contain an unencrypted RSA private key of at
least 2048 bits. ``OIDC_RSA_PRIVATE_KEYS_INACTIVE`` can contain previous keys
for rotation. Load keys from protected files rather than storing them in
version control.

Weblate supplies identity scopes, its claim validator, the canonical issuer,
HTTPS redirect requirements, S256 PKCE, one-hour access and ID token lifetimes,
and rotating refresh tokens with a 30-day idle expiry. Entries in this
dictionary override these defaults. Keep the Weblate claim validator to
preserve account eligibility checks and identity claim mapping. The provider
accepts RS256 authorization-code clients and refresh tokens. Public clients
authenticate using S256 PKCE without a client secret.

Weblate enables the toolkit's RFC 9700 protections by default. Authorization
responses include the ``iss`` issuer parameter, and newly issued access and
refresh tokens are stored as hashes. Enabling hashed storage does not erase
plaintext token values already present in the database.

``REFRESH_TOKEN_GRACE_PERIOD_SECONDS`` defaults to ``0``. A client that loses a
refresh response may need the user to sign in again. A nonzero grace period
requires setting ``COMPLIANT_BCP_RFC9700_TOKEN_STORAGE`` to ``False``, which stores
usable token values in the database. The toolkit's deployment checks reject
combining hashed storage with a nonzero grace period. They also reject disabling
refresh-token replay protection or PKCE, allowing HTTP callbacks, or enabling
wildcard redirect matching while the corresponding compliance gates are enabled.

.. setting:: REQUIRE_LOGIN

REQUIRE_LOGIN
-------------

.. versionadded:: 4.1

This enables :class:`django:django.contrib.auth.middleware.LoginRequiredMiddleware`
and configures REST framework to require authentication for all API endpoints.

.. versionchanged:: 5.15

   Weblate now relies on Django built-in middleware.

.. note::

    This is implemented in the :ref:`sample-configuration`. For Docker, use
    :envvar:`WEBLATE_REQUIRE_LOGIN`.

.. seealso::

   :doc:`/admin/privacy`

.. setting:: GOOGLE_CLOUD_ERROR_REPORTING

GOOGLE_CLOUD_ERROR_REPORTING
----------------------------

Configuration for :ref:`collecting-errors` using Google Cloud Error Reporting.
Set to ``None`` to disable the integration, or set to a dictionary of keyword
arguments for the Google Cloud Error Reporting client.

Weblate automatically supplies ``service`` as ``weblate`` and ``version`` as
the current Weblate version or Git revision. Explicit values in the dictionary
override these defaults.

.. setting:: OPENTELEMETRY_ENABLED

OPENTELEMETRY_ENABLED
---------------------

.. versionadded:: 2026.6

Enable backend tracing using OpenTelemetry. Disabled by default.

Traces are exported only when this is enabled and
:setting:`OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT` is configured.

.. setting:: OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT

OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT
------------------------------------

OTLP HTTP traces endpoint for OpenTelemetry, for example
``https://collector.example.com/v1/traces``.

.. setting:: OPENTELEMETRY_EXPORTER_OTLP_HEADERS

OPENTELEMETRY_EXPORTER_OTLP_HEADERS
-----------------------------------

Additional HTTP headers for the OpenTelemetry OTLP exporter. Defaults to an
empty dictionary.

.. setting:: OPENTELEMETRY_EXTRA_RESOURCE_ATTRIBUTES

OPENTELEMETRY_EXTRA_RESOURCE_ATTRIBUTES
---------------------------------------

Additional OpenTelemetry resource attributes. Defaults to an empty dictionary.

.. setting:: OPENTELEMETRY_SERVICE_NAME

OPENTELEMETRY_SERVICE_NAME
--------------------------

OpenTelemetry service name. Defaults to ``weblate``.

.. setting:: OPENTELEMETRY_TRACES_SAMPLE_RATE

OPENTELEMETRY_TRACES_SAMPLE_RATE
--------------------------------

Configure sampling rate for OpenTelemetry traces. Set to 1 to trace all events,
0 (the default) disables tracing.

.. setting:: SENTRY_DSN

SENTRY_DSN
----------

Sentry DSN to use for :ref:`collecting-errors`.

.. seealso::

   `Django integration for Sentry <https://docs.sentry.io/platforms/python/integrations/django/>`_

.. setting:: SENTRY_ENVIRONMENT

SENTRY_ENVIRONMENT
------------------

Configures environment for Sentry. Defaults to ``devel``.

.. setting:: SENTRY_MONITOR_BEAT_TASKS

SENTRY_MONITOR_BEAT_TASKS
-------------------------

.. versionadded:: 5.13

Choose which Celery Beat tasks to monitor with Sentry.

``none``
    Disable Celery Beat check-ins.
``heartbeat`` (default)
    Monitor the two-minute Celery heartbeat. Hosted Weblate also monitors
    ``pending-payments`` and ``recurring-payments``.
``all``
    Monitor all Celery Beat tasks supported by the Sentry SDK.

Existing boolean settings still work. ``True`` selects ``all`` and ``False``
selects ``none``. For existing Sentry monitors that no longer receive check-ins,
disable them in Sentry to stop missed check-in alerts and free quota for the
next billing cycle.

.. setting:: SENTRY_PROFILES_SAMPLE_RATE

SENTRY_PROFILES_SAMPLE_RATE
---------------------------

Configure Sentry's profiler session sampling rate. At ``1`` (the default),
sampled traces start profiling. At ``0``, profiling is disabled. The profiler
captures Python stacks across the process while sampled spans are active,
so overlapping requests can share a profiler session. Fractional rates
select profiler sessions when the SDK initializes.

.. seealso::

   `Sentry Performance Monitoring <https://docs.sentry.io/product/sentry-basics/performance-monitoring/>`_

.. setting:: SENTRY_SEND_PII

SENTRY_SEND_PII
---------------

Allow Sentry to collect user information, incoming request bodies, and
non-sensitive cookies. Turned off by default. Weblate filters known credentials
in both modes.

.. versionchanged:: 5.7

   This is turned off by default now, used to be turned on by default.

.. setting:: SENTRY_TRACES_SAMPLE_RATE

SENTRY_TRACES_SAMPLE_RATE
-------------------------

Configure the base sampling rate for :ref:`Sentry traces <sentry-integration>`.
Set to ``0`` (the default) to disable sampling for new traces.

.. seealso::

   `Sentry Profiling <https://docs.sentry.io/product/profiling/>`_

.. setting:: SESSION_COOKIE_AGE_2FA

SESSION_COOKIE_AGE_2FA
----------------------

.. versionadded:: 5.13.1

Set session expiry while in :ref:`2fa`. This complements
:setting:`django:SESSION_COOKIE_AGE` which is used for unauthenticated users.

.. setting:: SESSION_COOKIE_AGE_AUTHENTICATED

SESSION_COOKIE_AGE_AUTHENTICATED
--------------------------------

.. versionadded:: 4.3

Set session expiry for authenticated users. This complements
:setting:`django:SESSION_COOKIE_AGE` which is used for unauthenticated users.

.. seealso::

    :setting:`django:SESSION_COOKIE_AGE`

.. setting:: SIMPLIFY_LANGUAGES

SIMPLIFY_LANGUAGES
------------------

Use simple language codes for default language/country combinations.
For example an ``fr_FR`` translation will use the ``fr`` language code.
This is usually the desired behavior, as it simplifies listing languages
for these default combinations.

Turn this off if you want to different translations for each variant.

.. setting:: HIDE_SHARED_GLOSSARY_COMPONENTS

HIDE_SHARED_GLOSSARY_COMPONENTS
-------------------------------

.. versionadded:: 5.16

Glossary components are typically shared into other projects to make them
available for translation work. When these are visible in the component list of
projects that are using them, it can cause confusion or distract translators
from the actual components that are meant to be translated.

This is turned off by default, making shared glossary components visible.

.. setting:: SITE_DOMAIN

SITE_DOMAIN
-----------

Configures site domain. Necessary to produce correct absolute links in
many scopes (for example activation e-mails, notifications or RSS feeds).

If Weblate is running on a non-standard port, include it here as well.

**Examples:**

.. code-block:: python

    # Production site with domain name
    SITE_DOMAIN = "weblate.example.com"

    # Local development with IP address and port
    SITE_DOMAIN = "127.0.0.1:8000"

.. note::

    This setting should only contain the domain name. For configuring protocol,
    (turning on and enforcing HTTPS) use :setting:`ENABLE_HTTPS` and for changing
    the URL, use :setting:`URL_PREFIX`.

.. hint::

   On a Docker container, the site domain is configured through
   :envvar:`WEBLATE_ALLOWED_HOSTS`.

.. seealso::

   * :ref:`production-site`
   * :ref:`production-hosts`
   * :ref:`production-ssl`
   * :envvar:`WEBLATE_SITE_DOMAIN`
   * :setting:`ENABLE_HTTPS`

.. setting:: SITE_TITLE

SITE_TITLE
----------

Site title to be used for the website and sent e-mails.

.. setting:: SPECIAL_CHARS

SPECIAL_CHARS
-------------

Additional characters to include in the visual keyboard, :ref:`visual-keyboard`.

The default value is:

.. code-block:: python

    SPECIAL_CHARS = ("\t", "\n", "\u00a0", "…")

.. setting:: SINGLE_PROJECT

SINGLE_PROJECT
--------------

Redirects users directly to a project or component instead of showing
the dashboard. You can either set it to ``True`` so it only works
if there is actually only single project in Weblate. Alternatively, set
the project slug, and it will redirect unconditionally to this project.

Example:

.. code-block:: python

    SINGLE_PROJECT = "test"

.. setting:: SSH_EXTRA_ARGS

SSH_EXTRA_ARGS
--------------

.. versionadded:: 4.9

Allows adding custom parameters when Weblate is invoking SSH.
Useful when connecting to servers using legacy encryption or other non-standard features.

For example when SSH connection in Weblate fails with `Unable to negotiate with legacyhost: no matching key exchange method found.
Their offer: diffie-hellman-group1-sha1`, you can turn that on using:

.. code-block:: python

   SSH_EXTRA_ARGS = "-oKexAlgorithms=+diffie-hellman-group1-sha1"

.. hint::

   The string is evaluated by the shell, so ensure any whitespace and
   special characters is quoted.

.. warning::

   This is trusted administrator-controlled configuration. Arbitrary SSH
   options can alter connection routing and override the address pinning
   provided by :setting:`VCS_RESTRICT_PRIVATE`. Administrators are responsible
   for the security and compatibility impact of all configured arguments.

.. seealso::

   `OpenSSH Legacy Options <https://www.openssh.org/legacy.html>`_

.. setting:: STATUS_URL

STATUS_URL
----------

The URL where your Weblate instance reports its status.

.. setting:: SUPPORT_STATUS_CHECK

SUPPORT_STATUS_CHECK
--------------------

.. versionadded:: 5.5

Defaults to ``True``. When enabled, superusers without integrated support are
redirected after login to a page offering professional support, at most once
every 180 days per account. The reminder starts once the installation has a
change older than 14 days and waits for an HTML page navigation. A
:guilabel:`Continue to Weblate` action returns to the intended page.

Set this to ``False`` to disable the redirect. This does not hide support or
donation links elsewhere in the interface.

.. hint::

   Improve your Weblate experience by purchasing a support subscription and boosting Weblate progress instead of turning this off.

.. setting:: TRANSLATION_MAX_SIZE

TRANSLATION_MAX_SIZE
--------------------

.. versionadded:: 2026.11.2

Maximum size, in bytes, of a translation file before parsing. Applies to all
formats and to repository files as well as uploads and translation-memory
imports, including source templates and intermediate files. For directory-based
formats, the limit applies to each metadata file. When unset or ``None``, uses
:setting:`TRANSLATION_UPLOAD_MAX_SIZE`
(50 MB by default). An explicit value overrides this fallback.

Uploads must also satisfy :setting:`TRANSLATION_UPLOAD_MAX_SIZE`, even when
``TRANSLATION_MAX_SIZE`` is higher. This byte limit does not bound decompression
or other expansion performed by a parser.
For TMX translation-memory imports, the combined source, target, and context
text of expanded source-target pairs is also limited to this many UTF-8 bytes.
It also limits files generated by ``msgmerge`` when updating PO files against
a POT template. PO files containing a ``Plural-Forms`` value with more than 10
forms are rejected before running ``msgmerge``.
Updating translations from a POT template has a five-minute total merge limit.
If the limit is reached, the uploaded template and its merged translation files
are left unchanged.

Translation files must also satisfy :setting:`TRANSLATION_MAX_UNITS`.

In Docker, configure this using :envvar:`WEBLATE_TRANSLATION_MAX_SIZE`.

.. setting:: TRANSLATION_MAX_UNITS

TRANSLATION_MAX_UNITS
---------------------

.. versionadded:: 2026.12

Maximum number of logical content strings in a translation file before
database synchronization or import. Set this to a positive integer. Defaults
to 200,000.

The limit also applies while parsing JSON and Flat XML translation files,
to data rows while parsing :ref:`CSV files <csv>`,
worksheet rows while reading :ref:`XLSX files <xlsx>`, and entries in
:doc:`translation-memory imports </admin/memory>`. File size, compressed
format extraction, and suggestion uploads have separate limits.

In Docker, configure this using :envvar:`WEBLATE_TRANSLATION_MAX_UNITS`.

.. setting:: TRANSLATION_UPLOAD_MAX_SIZE

TRANSLATION_UPLOAD_MAX_SIZE
---------------------------

.. versionadded:: 5.17.1

Configures the maximum size, in bytes, for uploaded translation files. Defaults
to 50 MB.

Uploads must also satisfy :setting:`TRANSLATION_MAX_SIZE`.

Suggestion uploads are additionally limited to 20,000 content strings. See
:ref:`upload` for upload processing and rate limits.

In Docker, configure this using the ``WEBLATE_TRANSLATION_UPLOAD_MAX_SIZE``
environment variable.

.. setting:: UNUSED_ALERT_DAYS

UNUSED_ALERT_DAYS
-----------------

.. versionadded:: 4.17

Configures when the :guilabel:`Component seems unused` alert is triggered.

Defaults to 365 days, set to 0 to turn it off.

.. setting:: UPDATE_LANGUAGES

UPDATE_LANGUAGES
----------------

.. versionadded:: 4.3.2

Controls whether languages database should be updated when running database
migration and is on by default. This setting has no effect on invocation
of :wladmin:`setuplang`.

.. warning::

   The languages display might become inconsistent with this. Weblate language
   definitions expand over time and it will not display language code for
   the defined languages.

.. seealso::

    :ref:`included-languages`

.. setting:: URL_PREFIX

URL_PREFIX
----------

This setting allows you to run Weblate under some path (otherwise it relies on
being run from the webserver root).

.. note::

    To use this setting, you also need to configure your server to strip this prefix.
    For example with WSGI, this can be achieved by setting ``WSGIScriptAlias``.

.. hint::

    The prefix should start with a ``/``.

Example:

.. code-block:: python

   URL_PREFIX = "/translations"

.. note::

    This setting does not work with Django's built-in server, you would have to
    adjust :file:`urls.py` to contain this prefix.

When using a URL prefix, expose Weblate's prefixed ``robots.txt`` at the origin's
``/robots.txt`` through your reverse proxy. Its crawl rules and sitemap URL
include the configured prefix. If other applications share the origin, merge
their crawl rules in the proxy-served document as appropriate.

The default rules allow Weblate's ``/static/`` directory. If you serve static
assets from a custom path or a separate origin, allow the asset path in the
``robots.txt`` served by that origin so crawlers can render public pages.

.. setting:: VCS_ALLOW_HOSTS

VCS_ALLOW_HOSTS
---------------

.. versionadded:: 5.15

A set of hosts to allow when configuring VCS URL. Defaults to an empty set,
which does no filtering at all.

When :setting:`VCS_RESTRICT_PRIVATE` is enabled, matching hosts are also exempt
from the private-target restriction. This exemption is also needed for VCS
backends which cannot bind the client connection to the address validated by
Weblate, such as Mercurial and Subversion.

Use :setting:`VCS_PRIVATE_ALLOWLIST` instead when hosts should be exempt from
the private-target restriction without filtering access to other public hosts.

.. setting:: VCS_PRIVATE_ALLOWLIST

VCS_PRIVATE_ALLOWLIST
---------------------

.. versionadded:: 2026.9

Defines hostnames or domains exempt from :setting:`VCS_RESTRICT_PRIVATE`.
Unlike :setting:`VCS_ALLOW_HOSTS`, this setting does not filter access to other
hosts. Entries follow Django host matching semantics, so values such as
``vcs.internal.example`` or ``.internal.example`` can be used.

The exemption is needed for VCS backends which cannot bind the client
connection to the address validated by Weblate, such as Mercurial and
Subversion. It can also be used to allow private Git repository hosts.

When :setting:`VCS_ALLOW_HOSTS` is non-empty, its host filter still applies and
takes precedence over this allowlist.

Default configuration:

.. code-block:: python

   VCS_PRIVATE_ALLOWLIST = []

.. seealso::

   * :setting:`VCS_ALLOW_HOSTS`
   * :setting:`VCS_RESTRICT_PRIVATE`

.. setting:: VCS_ALLOW_SCHEMES

VCS_ALLOW_SCHEMES
-----------------

.. versionadded:: 5.15

A set of URL schemes to allow when configuring VCS URL. Only ``https`` and
``ssh`` are allowed by default.

Weblate also applies this setting when launching Git. Restart the Weblate
services after changing it.

The ``file`` scheme and bare filesystem paths are disabled for security reasons
because they could allow component editors to access repositories on the server
filesystem. Including ``file`` in this setting prevents Weblate from starting
with an ``ImproperlyConfigured`` error.

.. setting:: VCS_RESTRICT_PRIVATE

VCS_RESTRICT_PRIVATE
--------------------

.. versionadded:: 5.17

Reject VCS repository URLs pointing to internal or non-public addresses unless
the target host is included in :setting:`VCS_ALLOW_HOSTS` or matches
:setting:`VCS_PRIVATE_ALLOWLIST`. On by default.

When enabled, hostnames that cannot be resolved during validation are rejected
unless they are trusted by :setting:`VCS_ALLOW_HOSTS` or
:setting:`VCS_PRIVATE_ALLOWLIST`.

For Git repositories accessed over HTTPS or SSH, Weblate binds each VCS command
to the addresses approved during runtime validation for direct connections.
Configured HTTP proxies are trusted infrastructure and resolve repository
hostnames instead. Automatic redirect following remains disabled. Permanent
same-host HTTP redirects are probed separately through the same outbound route,
validated, and stored as the canonical component repository URL. Cross-host
redirects have to be configured manually. Mercurial, Subversion, custom VCS
backends, and additional URL schemes are rejected unless the target host is
trusted by :setting:`VCS_ALLOW_HOSTS` or :setting:`VCS_PRIVATE_ALLOWLIST`.

Hosting API requests, including GitHub App manifest-code and OAuth exchanges,
redirects, and pagination URLs, apply the same private-target restrictions and
trusted-host exemptions. Direct API connections are bound to validated addresses
and their connected peers are checked.

Network-level egress filtering which blocks internal, loopback, link-local,
reserved, and cloud metadata address ranges is recommended as defense in depth,
especially for custom integrations and administrator-installed extensions.

.. setting:: VCS_API_DELAY

VCS_API_DELAY
-------------

.. versionadded:: 4.15.1

Configures minimal delay in seconds between third-party API calls in
:ref:`code-hosting-github-pull-requests`,
:ref:`code-hosting-gitlab-merge-requests`,
:ref:`code-hosting-gitea-pull-requests`,
:ref:`code-hosting-pagure-merge-requests`, and
:ref:`code-hosting-azure-devops-pull-requests`.

This rate-limits API calls from Weblate to these services to avoid overloading them.

If you are being limited by secondary rate-limiter at GitHub, increasing this might help.

The default value is 10.

.. setting:: VCS_API_TIMEOUT

VCS_API_TIMEOUT
---------------

.. versionadded:: 5.15

Configures timeout in seconds for third-party API calls such as forking or
creating merge requests in :ref:`code-hosting-github-pull-requests`,
:ref:`code-hosting-gitlab-merge-requests`,
:ref:`code-hosting-gitea-pull-requests`,
:ref:`code-hosting-pagure-merge-requests`, and
:ref:`code-hosting-azure-devops-pull-requests`.

The default value is 10.

.. setting:: VCS_BACKENDS

VCS_BACKENDS
------------

Configuration of available VCS backends.

.. note::

    Weblate offers configured backends when their required commands are
    available. Exact command versions are validated by the deployment and
    periodic configuration health checks.

.. hint::

    You can limit choices or add custom VCS back-ends by using this.

.. code-block:: python

   VCS_BACKENDS = ("weblate.vcs.git.GitRepository",)

.. seealso::

   :ref:`vcs`

.. setting:: VCS_CLONE_DEPTH

VCS_CLONE_DEPTH
---------------

Configures how deep cloning of repositories Weblate should do.

.. note::

    Currently this is only supported in :ref:`vcs-git`. By default Weblate does shallow clones of the
    repositories to make cloning faster and save disk space. Depending on your usage
    (for example when using custom :ref:`addons`), you might want to increase
    the depth or turn off shallow clones completely by setting this to 0.

.. hint::

    In case you get ``fatal: protocol error: expected old/new/ref, got 'shallow
    <commit hash>'`` error when pushing from Weblate, turn off shallow clones completely by setting:

.. code-block:: python

   VCS_CLONE_DEPTH = 0

.. setting:: WEBLATE_ADDONS

WEBLATE_ADDONS
--------------

List of add-ons available for use. To use them, they have to be enabled for
a given translation component. By default this includes all built-in add-ons, when
extending the list you will probably want to keep existing ones enabled, for
example:


.. code-block:: python

    WEBLATE_ADDONS = (
        # Built-in add-ons
        "weblate.addons.gettext.GenerateMoAddon",
        "weblate.addons.gettext.UpdateLinguasAddon",
        "weblate.addons.gettext.UpdateConfigureAddon",
        "weblate.addons.gettext.MsgmergeAddon",
        "weblate.addons.cleanup.CleanupAddon",
        "weblate.addons.consistency.LanguageConsistencyAddon",
        "weblate.addons.discovery.DiscoveryAddon",
        "weblate.addons.discovery.BranchDiscoveryAddon",
        "weblate.addons.flags.SourceEditAddon",
        "weblate.addons.flags.TargetEditAddon",
        "weblate.addons.flags.SameEditAddon",
        "weblate.addons.flags.BulkEditAddon",
        "weblate.addons.generate.GenerateFileAddon",
        "weblate.addons.properties.PropertiesSortAddon",
        "weblate.addons.git.GitSquashAddon",
        "weblate.addons.removal.RemoveComments",
        "weblate.addons.removal.RemoveSuggestions",
        "weblate.addons.resx.ResxUpdateAddon",
        "weblate.addons.autotranslate.AutoTranslateAddon",
        "weblate.addons.cdn.CDNJSAddon",
        # Add-on you want to include
        "weblate.addons.example.ExampleAddon",
    )

.. note::

    Removing the add-on from the list does not uninstall it from the components.
    Weblate will crash in that case. Please uninstall the add-on from all components
    prior to removing it from this list.

.. seealso::

   * :ref:`addons`
   * :ref:`custom-modules`
   * :setting:`DEFAULT_ADDONS`
   * :setting:`ADDON_ACTIVITY_LOG_EXPIRY`

.. setting:: ADDON_ACTIVITY_LOG_EXPIRY

ADDON_ACTIVITY_LOG_EXPIRY
-------------------------

.. versionadded:: 5.6

Configures how long activity logs for add-ons are kept. Defaults to 180 days.

.. setting:: WEBLATE_EXPORTERS

WEBLATE_EXPORTERS
-----------------

.. versionadded:: 4.2

List of available exporters offering translation downloads
or glossaries in various file formats.

.. seealso::

    :ref:`formats`

.. setting:: WEBLATE_FORMATS

WEBLATE_FORMATS
---------------

List of file formats available for use.

.. note::

    The default list already has the common formats.

.. seealso::

    :ref:`formats`


.. setting:: MACHINERY_ERROR_KEEP_DAYS

MACHINERY_ERROR_KEEP_DAYS
-------------------------

.. versionadded:: 2026.11

Configures how long :ref:`translation service error logs <machinery-error-log>`
are kept, in days. Defaults to 30. A daily background task removes older entries.

.. setting:: WEBLATE_MACHINERY

WEBLATE_MACHINERY
-----------------

.. versionadded:: 4.13

List of translation services available for use.

.. seealso::

   * :doc:`/admin/machine`
   * :ref:`custom-machinery`
   * :ref:`custom-modules`

.. setting:: WEBLATE_GPG_IDENTITY

WEBLATE_GPG_IDENTITY
--------------------

Identity used by Weblate to sign Git commits, for example:

.. code-block:: python

    WEBLATE_GPG_IDENTITY = "Weblate <weblate@example.com>"

The Weblate GPG keyring is searched for a matching key (:file:`home/.gnupg` under
:setting:`DATA_DIR`). If not found, a key is generated, please check
:ref:`gpg-sign` for more details.

.. seealso::

    :ref:`gpg-sign`

.. setting:: WEBSITE_REQUIRED

WEBSITE_REQUIRED
----------------

Defines whether :ref:`project-web` has to be specified when creating a project.
On by default, as that suits public server setups.

.. setting:: WEBSITE_ALERTS_ENABLED

WEBSITE_ALERTS_ENABLED
----------------------

.. versionadded:: 5.17

Default: ``True``

Defines whether Weblate should check project website availability and show
alerts for unreachable project websites.

When set to ``False``, Weblate will skip website availability checks and
will not generate project website alerts. This is useful when:

- Your websites are behind firewalls that block Weblate's requests
- You want to avoid 403/503-type errors from bot protection
- Project website availability is not a concern for your installation

.. seealso::

   :setting:`WEBSITE_REQUIRED`

.. _settings-credentials:

Configuring version control credentials
---------------------------------------

.. hint::

   This section describes VCS credential variables as
   :setting:`GITHUB_CREDENTIALS`, :setting:`GITLAB_CREDENTIALS`,
   :setting:`GITEA_CREDENTIALS`, :setting:`PAGURE_CREDENTIALS`,
   :setting:`BITBUCKETSERVER_CREDENTIALS`.

The configuration dictionary consists of credentials defined for each API host.
The API host might be different from what you use in the web browser, for
example GitHub API is accessed as ``api.github.com``.

The credentials can also be overridden in :ref:`component-push` or
:ref:`component-repo` (if push URL is not configured), these take precedence
over the ones specified in the configuration file.

The following configuration is available for each host:

``username``
   API user, required.
``token``
   API token for the API user, required.
``scheme``
   .. versionadded:: 4.18

   Scheme override. Weblate attempts to parse scheme from the repository URL
   and falls backs to ``https``. If you are running the API server internally,
   you might want to use ``http`` instead, but consider security.

.. hint::

   In the Docker container, the credentials can be configured using environment variables,
   see :ref:`docker-vcs-config`.

.. _bot-protection:

Anonymous bot protection
------------------------

.. versionadded:: 2026.11

.. warning::

   This feature is a technology preview for evaluating application-aware bot
   protection as an alternative to Anubis. Its configuration and behavior may
   change, and it may be removed if it does not prove sufficiently useful.
   Long-term maintenance is not guaranteed.

While verification runs automatically, visitors see a randomly selected tip
about Weblate features.

.. image:: /screenshots/bot-protection.webp
   :alt: Weblate browser verification page with a feature tip about keyboard shortcuts.

.. setting:: BOT_PROTECTION_ENABLED

``BOT_PROTECTION_ENABLED``
++++++++++++++++++++++++++

Default: ``False``. Enable self-hosted, proactive proof of work for anonymous
visitors. Place ``weblate.utils.bot_protection.BotProtectionMiddleware`` after
Django's session middleware and before Weblate's authentication middleware,
following the example settings. Authenticated users bypass protection, including
when no proof-of-work cookie exists. Existing authentication and API rate limits
remain in effect. Proof of work never grants authentication or permissions.

Anonymous HTML GET requests receive an automatic challenge. HEAD and unsafe
methods receive HTTP 403 without challenge HTML; request bodies are never
replayed. REST API requests without an explicit HTML Accept media type are
exempt. HTML API browsing requires verification. Changing Accept on a regular
page route does not exempt it. Account routes under ``/accounts/`` are exempt so
sign-in flows and redirects to login work without verification. Hooks, widget
images (including legacy image redirects), feeds, OIDC provider routes under
``/oidc/``, static files, health, robots, and well-known routes are exempt.
Hosted integration API routes under ``/hosted/api/`` are exempt when
``wlhosted.integrations`` is installed; their signed-payload authentication
remains in effect.
GET and HEAD requests to Engage pages skip the proof-of-work challenge. The
configured unwanted-agent denial policy still applies. Widget configuration
pages remain protected. Public assets, including custom CSS, manifests, icons,
and Open Graph images, are exempt. The JavaScript translation catalog and
:ref:`git-exporter` protocol routes, including clone redirects, are also exempt
so they can use their existing localization and authentication. Login exemptions
and bot exemptions are independent; making a view public does not automatically
bypass bot protection.

.. setting:: BOT_PROTECTION_DIFFICULTY

``BOT_PROTECTION_DIFFICULTY``
+++++++++++++++++++++++++++++

Default: ``4``. Number of leading hexadecimal zeroes required, from 1 to 6.
Four zeroes require an average of 65,536 SHA-256 attempts. ALTCHA v2 runs with
SHA-256 and cost 1: challenge generation performs no candidate hashing and
verification performs one candidate hash, independent of difficulty. Registration
and other form CAPTCHAs retain their existing Argon2id configuration.

.. setting:: BOT_PROTECTION_CHALLENGE_AGE
.. setting:: BOT_PROTECTION_COOKIE_AGE

Challenge and clearance lifetime
++++++++++++++++++++++++++++++++

``BOT_PROTECTION_CHALLENGE_AGE`` defaults to 300 seconds (allowed: 1–3600).
``BOT_PROTECTION_COOKIE_AGE`` defaults to 3600 seconds (allowed: 1–86400).
Clearance has a fixed expiry and is bound to the client IP and deployment.
Cookies are host-only, Secure, HttpOnly, and SameSite=Lax. HTTPS is required.
Network changes require another challenge. Shared NAT clients can share copied
clearance; PoW increases harvesting cost but does not prevent capable solvers.

The challenge uses a separate CSRF cookie and Django's token and origin checks,
without creating an application session. After solving a challenge, the browser checks its clearance cookie through
``/-/pow/check/`` before navigating, without invoking the destination view. An
expired challenge is refreshed automatically once; repeated expiry and other
failures leave Retry and sign-in available. Failure messages distinguish invalid
verification, replay, cookie/CSRF problems, and service unavailability.

Browser workers calculate the solution
without blocking the main thread. Visitors without JavaScript or workers can
sign in instead. Challenge assets must be available from the same origin.

.. setting:: BOT_PROTECTION_CACHE_ALIAS

``BOT_PROTECTION_CACHE_ALIAS``
++++++++++++++++++++++++++++++

Default: ``"default"``. Shared Redis or Memcached cache used to atomically consume
valid solutions once. No replay entries are created for unsolved challenges.
Cache failures reject verification with HTTP 503. Ordinary clearance checks do
not access the database or shared cache. Sessionless challenge generation only
accesses the shared cache to increment a best-effort issued-challenge counter.
Keep the replay cache available and sized to retain entries through challenge
expiry: eviction or cache loss can permit reuse of otherwise valid solutions.
Normal Django session validation still accesses the configured session backend.

The management :guilabel:`Performance report` shows issued challenges and
verification outcomes for the current hour and the previous 24 completed hours.
It also shows requests rejected with ``pow_required`` without issuing a challenge
because of their method or Accept header. These counts exclude explicit
``bot_denied`` policy denials and exempt requests, and count requests rather than
unique clients.
Hours are aligned to UTC. Hourly buckets in the PoW cache expire after 25 hours;
eviction and outages can lose counts. Counter failures never change challenge
or verification responses. Following an upgrade from minute buckets, totals
populate as new events occur.

These counts are also available from :http:get:`/api/metrics/`. Issued challenges
and verification outcomes indicate relative volumes, not an exact count of
unattempted challenges: verification requests can include retries, replays, and
malformed submissions.

The ``weblate.bot_protection`` logger emits structured verification events with
``event``, ``reason``, ``status``, and ``count`` fields, without proof payloads or
client identifiers. Configure a log handler that retains these fields for
diagnosis during cache outages. Clearance checks remain independent of the
cache; issued-challenge, ``pow_required``, and verification outcome counters use it.

.. setting:: BOT_PROTECTION_EXEMPT_PATHS

``BOT_PROTECTION_EXEMPT_PATHS``
+++++++++++++++++++++++++++++++

Default: ``[]``. Additional paths relative to the Weblate deployment prefix.
A trailing slash exempts that entire path prefix; other entries match exactly.
Use narrow exceptions for integrations that cannot solve challenges.

.. setting:: BOT_PROTECTION_EXEMPT_AGENTS

``BOT_PROTECTION_EXEMPT_AGENTS``
++++++++++++++++++++++++++++++++

Default: ``[]``. Case-insensitive User-Agent regular expressions that bypass bot
protection for all HTTP methods and paths. Patterns use search matching against
the first 1,024 characters of the header. Invalid expressions prevent startup
when bot protection is enabled.

Use this for uptime monitoring of application pages, such as measuring latency
on ``/``. Simple health checks on ``/healthz/`` are already exempt.

For a monitor configured to send the User-Agent ``Weblate-Uptime/1.0``:

.. code-block:: python

   BOT_PROTECTION_EXEMPT_AGENTS = [r"^Weblate-Uptime/1\.0$"]

These exemptions trust a client-supplied, spoofable header. They override
unwanted-agent denial and do not depend on crawler verification or robots.txt.
They bypass only bot protection: authentication, permissions, and existing rate
limits still apply. The proof-of-work verification endpoint retains its normal
validation.

.. setting:: BOT_PROTECTION_CRAWLER_FILE
.. setting:: BOT_PROTECTION_CRAWLER_RULES

Verified crawler configuration
++++++++++++++++++++++++++++++

``BOT_PROTECTION_CRAWLER_FILE`` defaults to an empty string, selecting the packaged
IP snapshot. The initial set follows Anubis's IP-based allowed-crawler definitions
and adds SeznamBot:

* Googlebot, Bingbot, Applebot, DuckDuckBot, QwantBot, MojeekBot, Marginalia,
  Common Crawl (CCBot), Arquivo.pt, and SeznamBot use official address feeds.
* KagiBot, Internet Archive, and Wikimedia's Citoid and Zotero translation
  services use reviewed bundled ranges, maintained with Weblate releases.

Verification requires a matching User-Agent and source IP. Verified crawlers
bypass protection only for GET and HEAD requests to URLs allowed by the shared
robots.txt crawl policy, including paginated sitemap documents. Other requests
follow the normal challenge or deny policy. Explicit endpoint exemptions,
configured exempt paths, valid clearance, and authenticated sessions still take
precedence.
Internet Archive and Arquivo.pt deliberately allow their listed networks regardless of User-Agent,
following Anubis so that browser-like archival requests work. These exceptions
trust the service networks, not individual crawler processes. No crawler bypass
grants authentication or access to private content.

Set an absolute writable filename and run ``weblate update_crawler_ranges`` daily
using an operator-managed scheduler, then restart all application workers to
load the updated snapshot. It downloads bounded datasets only from
fixed official HTTPS sources and publishes validated updates atomically. A failed
provider retains its previous ranges and retrieval time; successful providers
still update. The command exits unsuccessfully and lists failed providers, so
monitor its exit status. Administrator-defined entries are preserved.
HTTP requests never download ranges or perform DNS lookups.

Crawler snapshots are loaded once during application startup. Requests use
parsed networks in memory without checking file freshness or retrieval age.
Ranges remain active until restart; packaged snapshots are updated through
Weblate releases. Custom snapshot updates also require restarting application
workers. Retrieval timestamps are metadata and do not expire ranges.

``BOT_PROTECTION_CRAWLER_RULES`` defaults to ``{}`` and extends or overrides the
mapping from provider identifiers to User-Agent regular expressions. Built-in
identifiers are ``googlebot``, ``bingbot``, ``applebot``, ``duckduckbot``,
``qwantbot``, ``mojeekbot``, ``marginalia``, ``commoncrawl``, ``arquivo-pt``,
``seznambot``, ``kagibot``, ``internet-archive``, and ``wikimedia-citoid``.
Custom providers must also have verified CIDRs in the local snapshot's ``ranges``
mapping and a Unix retrieval timestamp in its ``refreshed_at`` mapping, both keyed
by provider identifier. Record official sources when maintaining custom ranges.

.. setting:: BOT_PROTECTION_UNWANTED_AGENTS
.. setting:: BOT_PROTECTION_UNWANTED_ACTION

Unwanted crawler configuration
++++++++++++++++++++++++++++++

``BOT_PROTECTION_UNWANTED_AGENTS`` defaults to ``[]`` and accepts User-Agent
regular expressions. ``BOT_PROTECTION_UNWANTED_ACTION`` defaults to
``"challenge"``; use ``"deny"`` to return HTTP 403 instead. Valid clearance and
session authentication take precedence. These rules are an administrative
policy, not verified identity. No GeoIP, fingerprinting, or behavioral scoring
is performed.

Deploy behind HTTPS and configure :ref:`reverse-proxy` client-IP handling
correctly. Do not trust client-supplied forwarding headers. Disable shared proxy
caching for protected application routes and preserve no-store responses and
cookies. Apply proxy body-size and connection limits: application PoW does not
protect against volumetric network attacks.

Benchmarking
++++++++++++

Use a disposable HTTPS deployment with production-like data and proxy caching
disabled. Copy Cookie headers for an authenticated browser and a cleared anonymous
browser into separate private files. Run the following command, supplying all
application worker process IDs with repeated ``--server-pid`` arguments::

    .venv/bin/python scripts/benchmark-bot-protection.py https://test.example/projects/ \
        --authenticated-cookie-file /tmp/auth-cookie \
        --clearance-cookie-file /tmp/pow-cookie --server-pid 1234

The script reports requests per second, worker CPU seconds, resident memory,
status counts, and p50/p95/p99 latency at concurrency 1, 32, and 128. It compares
authenticated, cleared anonymous, new anonymous, and repeated unsolved requests.
Distinct anonymous cookie states simulate many visitors without creating Django
sessions; to measure distinct source IPs, run load generators on multiple hosts.
Supply process IDs for the shared cache as well when measuring its CPU cost.
Cookie files contain credentials: remove them after the benchmark. Record machine
specifications, worker counts, page data, proxy configuration, and cache setup
alongside results. Check status counts to catch expired cookies during a run.
