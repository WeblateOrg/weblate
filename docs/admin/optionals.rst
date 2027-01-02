Optional Weblate modules
========================

Several optional modules are available for your setup.

.. _git-exporter:

Git exporter
------------

Provides you read-only access to the underlying Git repository using HTTP(S).
Git fetch request bodies can use gzip compression; Weblate limits the decoded
request body to 10 MiB before passing it to Git. Weblate also limits each fetch
negotiation to 8,192 packets and 64 shallow-exclusion requests. A Git backend
that stops producing output for 30 seconds is terminated; large fetches can
continue as long as the backend keeps producing output. The initial HTTP
headers must arrive within two minutes.

Installation
++++++++++++

1. Add ``weblate.gitexport`` to installed apps in :file:`settings.py`:

   .. code-block:: python

       INSTALLED_APPS += ("weblate.gitexport",)

2. Export existing repositories by migrating your database after installation:

   .. code-block:: sh

       weblate migrate

.. hint::

   Git exporter is turned on in our official Docker image. To turn it off, use:

   .. code-block:: sh

      WEBLATE_REMOVE_APPS=weblate.gitexport

Usage
+++++

The module automatically hooks into Weblate and sets the exported repository URL in
the :ref:`component`.
The repositories are accessible under the ``/git/`` part of the Weblate URL, for example
``https://example.org/git/weblate/main/``.

Repositories for publicly available projects can be cloned without authentication:

.. code-block:: sh

    git clone 'https://example.org/git/weblate/main/'

Access to browse the repositories with restricted access (with `Private`
:ref:`access control <acl>` or when :setting:`REQUIRE_LOGIN` is enabled)
requires an API token which can be obtained in your
:ref:`user profile <user-profile>`:

.. code-block:: sh

    git clone 'https://user:KEY@example.org/git/weblate/main/'

.. include:: /snippets/git-export-lfs-note.rst

.. hint::

   By default members of :guilabel:`Users` group and anonymous user have access
   to the repositories for public projects via :guilabel:`Access repository`
   and :guilabel:`Power user` roles.


.. _billing:

Billing
-------

This is used on `Hosted Weblate <https://weblate.org/hosting/>`_ to define
billing plans, track invoices and usage limits.

Installation
++++++++++++

1. Add ``weblate.billing`` to installed apps in
:file:`settings.py`:

.. code-block:: python

    INSTALLED_APPS += ("weblate.billing",)

2. Run the database migration to optionally install additional database structures for the module:

.. code-block:: sh

    weblate migrate

Billing plan creation and assignment
++++++++++++++++++++++++++++++++++++

You first need to create a billing plan to activate billing. Navigate to the `Administration` section (represented by the wrench icon) and open the `Tools` screen. From there, proceed to the `Django admin interface`.

In the Django admin interface, locate the `BILLING` section and add a billing plan. For instance, you can add a `Free` plan with no cost.

If you wish to assign a billing plan to an existing project, this can also be done within the `Django admin interface` using the `Customer billings` option.

Lastly, the `Django admin interface` provides an `Invoice` option for logging your customer payments.

.. _libre-hosting-cleanup:

Libre hosting cleanup
+++++++++++++++++++++

Hosted Weblate checks active subscriptions with zero monthly and yearly prices each day.
Cleanup covers all projects in the workspace.
Weblate warns the workspace billing contacts by e-mail after 90 days with no
components anywhere in the workspace, a missing license, or an unmet Libre
hosting condition. Persistent repository update,
push, merge, or recovery failures also qualify, as do outstanding upstream
or outgoing changes reported by the repository diagnostics. Dismissing a
diagnostic leaves the underlying issue eligible. A repository can be quiet
and still be in sync.

The management alerts page lists projects scheduled for removal. The
:guilabel:`Scheduled removal` warning on the project and billing pages lists
the issues and the date by which to resolve them. Follow :guilabel:`View affected components`
in the warning or its e-mail to see diagnostics, including dismissed ones. For
subscriptions covering several projects, this link opens workspace diagnostics.
In workspace and project diagnostics and on each component's alerts tab, the
:guilabel:`May affect Libre hosting` badge identifies issues that can trigger
a warning if they persist. Workspace and project diagnostics list these issues
first. Weblate locks all existing components in the
workspace for translation when it issues the warning. Maintainers can unlock
them at any time, including after the warning clears or the trial starts.

Fix the listed issues within 30 days to keep active Libre hosting. Moving the
project to another billing resets the warning. Once Weblate records the last
qualifying issue as resolved, refresh the page to see the warning clear.
If a listed issue persists, the subscription enters a 30-day Libre trial. Fix the Libre hosting checklist and
request approval again from the billing page. An expired trial follows the usual removal grace period
and backup process.

Externally managed payments
+++++++++++++++++++++++++++

Billing records use local invoices to determine paid validity by default.
An integration can explicitly set ``Billing.payment_mode`` to
``Billing.PaymentMode.EXTERNAL`` and supply an aware datetime in
``external_paid_until``. In this mode, local invoices remain available as
history but do not establish paid validity. An unset timestamp grants no paid
validity. Free plans and trials retain their existing behavior.

The timestamp can be extended, shortened, or cleared. Normal model saves
recalculate the paid status; bulk database updates bypass this calculation.
Payment validity includes ``BILLING_GRACE_PERIOD``, while
``check_payment_status(now=True)`` checks validity without that grace period.
Expired external billings use the existing unpaid notification and removal
schedule. Restoring validity for an active external billing cancels scheduled
removal, including removal work already queued before renewal.

Changing payment mode does not change the plan, workspace, or billing lifecycle
state. Switching back to ``Billing.PaymentMode.LOCAL`` uses local invoices again
and ignores the retained external timestamp. These integration fields are not
exposed in forms or REST APIs.

Merging billings is supported only when both use local payment mode. A merge
involving an externally managed billing is rejected without changing either
billing. External entitlement transfers require coordination by the integration.

Integrations must manage authentication, update ordering, and atomic entitlement
updates. They must explicitly activate trials or reactivate terminated billings
when appropriate, and exclude externally managed billings from local checkout
and recurring payment processing. Local recurring payment inactivity assessment
does not apply to externally managed billings.

.. _billing-policy:

Commercial billing policy
+++++++++++++++++++++++++

Leave ``BILLING_POLICY`` unset for the built-in billing workflow. An integration
can set it to the dotted path of a trusted Python module implementing policy
version 1, advertised by ``weblate.billing.models.BILLING_POLICY_VERSION``.

* ``allows_local(billing)`` must return ``True`` to permit local commercial
  changes. Weblate rechecks this decision under the billing lock before
  changes, merges, administrative writes and recurring cancellation.
* ``authority(billing)`` returns ``local``, ``reserved``, ``external`` or
  ``inconsistent``. For reserved and external billing, ``checkout_url(billing,
  user)`` returns an authorized management URL or ``None``. The integration
  must check workspace permissions and use a trusted destination.

Protected billings retain invoices and recurring references. Weblate suppresses
local payment prompts and renewal automation while continuing to enforce trial
expiry, plan limits, grace and scheduled removal. Configure the provider on all
web and worker processes before protecting a billing. Keep it configured during
checkout pauses. The integration owns payment processing and entitlement updates.

Usage
+++++

After installation you can control billing in the admin interface. Users with
billing enabled will get new :guilabel:`Billing` tab in their
:ref:`user-profile`.

Superusers can view the 20 most recent billing audit entries on the billing
detail page. Select :guilabel:`View all` in the :guilabel:`Audit log` section
to browse older entries using the pagination controls.

The billing module additionally allows users to create new projects and
components without being superusers (see :ref:`adding-projects`). This is
possible when following conditions are met:

* The billing is in its configured limits (any overusage results in blocking
  of project/component creation) and paid (if its price is non zero)
* The user has :guilabel:`Add projects to workspace` permission for the
  workspace covered by the billing plan.

When creating a project, users can choose which workspace should contain it.
Projects created in a workspace with billing count against the billing plan
assigned to that workspace. See :ref:`workspace-billing` for billing permissions
and notifications.


.. _legal:

Legal module
------------

This is used on `Hosted Weblate <https://weblate.org/hosting/>`_ to provide required
legal documents. It comes provided with blank documents, and you are expected to fill out the
following templates in the documents:

:file:`legal/documents/tos.html`
   Terms of service document
:file:`legal/documents/privacy.html`
   Privacy policy document
:file:`legal/documents/summary.html`
   Short overview of the terms of service and privacy policy
:file:`legal/documents/contracts.html`
   Subcontractor information

The legal module embeds these templates inside Weblate. Set :setting:`LEGAL_URL`
or :setting:`PRIVACY_URL` to use externally hosted documents. Configured URLs
take priority in the footer, sign-in pages, legal pages, and confirmation page.
The default terms and privacy templates link to the configured URL instead of
showing their placeholder text. Without a configured URL, Weblate links to a
visible internal legal page. Without :setting:`LEGAL_URL`, the confirmation
page embeds :file:`legal/documents/tos.html`. The privacy policy remains linked
when an external URL or a visible internal page is available.

On changing the terms of service or privacy policy, adjust
:setting:`LEGAL_TOS_DATE` when users should be forced to agree with the updated
documents.

.. note::

    Legal documents for the Hosted Weblate service operated by Weblate s.r.o.
    are available in this Git repository:
    <https://github.com/WeblateOrg/wllegal/tree/main/wllegal/templates/legal/documents>.

    The bundled terms of service and related legal documents are specific to
    services operated by Weblate s.r.o. They can serve as an implementation
    example, but should not be used as a basis for legal documents of other
    services.

Installation
++++++++++++

1. Add ``weblate.legal`` to installed apps in
:file:`settings.py`:

.. code-block:: python

    INSTALLED_APPS += ("weblate.legal",)

    # Optional:

    # Social auth pipeline to confirm TOS upon registration/subsequent sign in
    SOCIAL_AUTH_PIPELINE = list(SOCIAL_AUTH_PIPELINE)
    SOCIAL_AUTH_PIPELINE.insert(
        SOCIAL_AUTH_PIPELINE.index("weblate.accounts.pipeline.handle_invite") + 1,
        "weblate.legal.pipeline.tos_confirm",
    )

    # Middleware to enforce TOS confirmation of signed in users
    MIDDLEWARE += [
        "weblate.legal.middleware.RequireTOSMiddleware",
    ]

Insert terms confirmation after e-mail verification synchronization and invitation
handling, and before team synchronization. Invitation grants are applied before
terms confirmation; synchronization of external team memberships waits until
terms are accepted.

2. Run the database migration to optionally install additional database structures for the module:

.. code-block:: sh

    weblate migrate

3. Provide legal document templates matching your service, as described in
   :ref:`legal-customization`.

.. hint::

   In Docker deployments, enable the legal module using
   :envvar:`WEBLATE_LEGAL_INTEGRATION` instead of editing
   :file:`settings.py`. Use ``tos-confirm`` to enable the legal module and
   legal document confirmation enforcement, or ``wllegal`` to additionally
   load the hosted legal document templates used by services operated by
   Weblate s.r.o. These templates are not intended for general use. To provide
   your own templates in Docker, place them in
   :file:`/app/data/python/customize/templates/legal/documents`, see
   :ref:`docker-static-override`.

   Recreate the Docker container after changing environment variables, for
   example using :program:`docker compose up -d`. Restarting an existing
   container does not apply changed environment values.

Usage
+++++

After installation and customization, the legal documents are shown in the Weblate UI.

The legal document templates are regular Django templates. Text is translated
only when you use Django translation tags such as ``{% translate %}`` or
``{% blocktranslate %}``; plain HTML text is shown as written.

Legal pages and the sign-in and registration overview provide ``terms_url`` and
``privacy_url`` variables for linking to the terms of service and privacy
policy documents.

.. _legal-customization:

Customizing legal documents and styles
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Provide your own legal documents by overriding these templates in a
:ref:`custom-module`:

* :file:`templates/legal/documents/tos.html`
* :file:`templates/legal/documents/privacy.html`
* :file:`templates/legal/documents/summary.html`
* :file:`templates/legal/documents/contracts.html`
* :file:`templates/legal/styles.html`
* :file:`static/weblate_customization/legal.css`

Place the customization app before ``weblate.legal`` and any other app
providing legal template overrides in :setting:`django:INSTALLED_APPS` so that
Django selects its templates. Only templates you provide are overridden; the
remaining legal templates continue to use the defaults from later apps.

The :file:`legal/styles.html` template is included in the HTML head of every
legal page. Use it to load a stylesheet from your customization app:

.. code-block:: django

   {% load static %}

   <link rel="stylesheet" href="{% static 'weblate_customization/legal.css' %}" />

Run :samp:`weblate collectstatic --noinput` after adding or changing the static
file.

In Docker deployments, place document templates in
:file:`/app/data/python/customize/templates/legal/documents`,
:file:`styles.html` in
:file:`/app/data/python/customize/templates/legal/styles.html`, and the
stylesheet in :file:`/app/data/python/customize/static/legal.css`. The
stylesheet template then uses ``{% static 'legal.css' %}``. Restart the
container to apply the changes, see :ref:`docker-static-override`.

By default, legal document wrappers use the ``tos`` CSS class. Weblate does not
attach any styling to this class; target it from your custom stylesheet, or set
:setting:`LEGAL_DOCUMENT_CSS_CLASS` to another class matching your document
markup. Set the setting to an empty string if no wrapper class is needed.

Use :setting:`LEGAL_HIDDEN_DOCUMENTS` to hide legal pages from the legal menu.
Hidden pages return a 404 response when requested directly. If ``terms`` or
``privacy`` is hidden, its configured external URL remains available for links
elsewhere. Without an external URL, the link is omitted.

To use externally hosted legal documents with legal confirmation, set
:setting:`LEGAL_URL` and :setting:`PRIVACY_URL`. Hide the internal pages as well
if they should not appear in the legal menu. The confirmation page links to
the external documents and requires one agreement covering both. If ``privacy``
is hidden and no :setting:`PRIVACY_URL` is set, the confirmation covers only
the terms of service.

.. _avatars:

Avatars
-------

Avatars are downloaded and cached server-side to reduce information leaks to the sites serving them
by default. The built-in support for fetching avatars from e-mails addresses configured for it can be
turned off using :setting:`ENABLE_AVATARS`.

Weblate currently supports:

* `Gravatar <https://gravatar.com/>`_
* `Libravatar <https://www.libravatar.org/>`_

.. seealso::

   * :ref:`production-cache-avatar`
   * :setting:`AVATAR_URL_PREFIX`
   * :setting:`ENABLE_AVATARS`

.. _cdn-server-security:

Localization CDN
----------------

The :ref:`addon-weblate.cdn.cdnjs` and :ref:`addon-weblate.cdn.files` add-ons
write files to :setting:`LOCALIZE_CDN_PATH`; Weblate does not serve them.
Configure the web server or CDN serving :setting:`LOCALIZE_CDN_URL` as a
public, read-only static file host.

Treat every published CDN file as public. The add-on specific UUID in the URL
is not an access-control mechanism. Do not enable CDN add-ons for components
that contain private strings, unreleased product text, customer data, internal
URLs, API examples, repository paths, translator comments, or file-format
metadata that should not be exposed.

The :ref:`addon-weblate.cdn.files` add-on publishes raw translation files in
formats supported by Weblate. Some formats can be interpreted by browsers or
other clients as HTML, SVG, XML, JavaScript, YAML, or application-specific
configuration. Serve the CDN from a dedicated domain that is separate from
Weblate and from the application consuming the translations. Do not share
authentication cookies with the CDN domain.

The Translation files CDN skips symbolic links in translation files and their
parent directories. The next successful publication removes skipped files from
the manifest and the CDN origin. For immediate cleanup after an upgrade, remove
affected files from the origin and purge their URLs from the CDN cache. Removing
origin files cannot revoke previously downloaded copies. Rotate any exposed
credentials.

Recommended server configuration:

* Serve only the directory configured by :setting:`LOCALIZE_CDN_PATH`; do not
  expose Weblate repositories, backups, media, configuration, or the whole data
  directory.
* Disable directory listing.
* Deny access to :file:`.kotlin-sdk-staging` and all its contents. The Kotlin
  SDK add-on uses this directory for temporary preparation, not publication.
  Apply this restriction before enabling the add-on, including when a CDN
  copies files from the origin directory.
* Use HTTPS and make the CDN host read-only from the web server.
* Send :http:header:`X-Content-Type-Options` with ``nosniff``.
* Configure conservative MIME types. Serve unknown translation formats as
  :mimetype:`text/plain` or :mimetype:`application/octet-stream`; only serve
  :file:`weblate.js` as JavaScript.
* For raw translation formats that are not intended to be rendered in a
  browser, consider adding :http:header:`Content-Disposition` with
  ``attachment``.
* Configure ``Access-Control-Allow-Origin`` only for sites that need browser
  access to the files.
* Set cache lifetimes that match your update expectations, and purge CDN caches
  when stale translations must disappear quickly.

The following nginx snippet serves only the configured CDN directory and
applies conservative defaults for raw translation files:

.. literalinclude:: ../../weblate/examples/weblate.nginx.cdn.conf
   :language: nginx
   :caption: weblate/examples/weblate.nginx.cdn.conf

.. seealso::

   * :ref:`weblate-cdn`
   * :setting:`LOCALIZE_CDN_URL`
   * :setting:`LOCALIZE_CDN_PATH`

.. _gpg-sign:

Signing Git commits with GnuPG
------------------------------

All commits can be signed by the GnuPG key of the Weblate instance.

* Turn on :setting:`WEBLATE_GPG_IDENTITY`. (Weblate will generate a GnuPG
  key when needed and will use it to sign all translation commits.)

  This feature needs GnuPG 2.1 or newer installed.

  You can find the key in the :setting:`DATA_DIR` and the public key is shown
  on the "About" page:

  .. image:: /screenshots/about-gpg.webp

* Alternatively you can also import existing keys into Weblate, just set
  ``HOME=$DATA_DIR/home`` when invoking gpg.

.. hint::

   The key material is cached by Weblate for a long period. In case you let
   Weblate generate a key with :setting:`WEBLATE_GPG_IDENTITY` and then import
   key with the same identity to use an existing key, purging redis cache is
   recommended to see the effect of such change.


.. note::

   When sharing :setting:`DATA_DIR` between multiple hosts, please follow instructions
   at https://wiki.gnupg.org/NFS to make GnuPG signing work reliably.

.. seealso::

    :setting:`WEBLATE_GPG_IDENTITY`

.. _rate-limit:

Rate limiting
-------------

.. versionchanged:: 4.6

      The rate limiting no longer applies to signed in superusers.

.. versionchanged:: 2027.1

   The ``CONFIRM`` limit applies to signed-in superusers as well.
   Exceeding it during password confirmation ends the current session.

Several operations in Weblate are rate limited. Rate limits are evaluated
independently for each scope. At most :setting:`RATELIMIT_ATTEMPTS` attempts are
allowed within :setting:`RATELIMIT_WINDOW` seconds in one scope. That scope is
then blocked for :setting:`RATELIMIT_LOCKOUT`; Weblate does not turn this into a
sitewide temporary IP ban. Exceeding one scope, such as ``TRANSLATE`` or
``SEARCH``, does not by itself block unrelated scopes such as ``LOGIN`` or
``SECOND_FACTOR``. There are also settings specific to scopes, for example
``RATELIMIT_CONTACT_ATTEMPTS`` or ``RATELIMIT_TRANSLATE_ATTEMPTS``. The table
below is a full list of available scopes.

The following operations are subject to rate limiting:

+------------------------------------+------------------------+------------------+------------------+----------------+
| Name                               | Scope                  | Allowed attempts | Ratelimit window | Lockout period |
+====================================+========================+==================+==================+================+
| Registration                       | ``REGISTRATION``       | 5                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Sending message to admins          | ``MESSAGE``            | 2                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Password authentication on sign-in | ``LOGIN``              | 5                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| First-factor and password checks   | ``CONFIRM``            | 5                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Password reset                     | ``PASSWORD_RESET``     | 5                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Second-factor authentication       | ``SECOND_FACTOR``      | 5                | 300              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Sitewide search                    | ``SEARCH``             | 6                | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Screenshot image text suggestions  | ``OCR``                | 6                | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Translating                        | ``TRANSLATE``          | 60               | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Interactive machine translation    | ``MACHINERY``          | 120              | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Adding to glossary                 | ``GLOSSARY``           | 30               | 60               | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Starting translation into a new    | ``LANGUAGE``           | 2                | 300              | 600            |
| language                           |                        |                  |                  |                |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Creating new project               | ``PROJECT``            | 5                | 600              | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Connecting a GitHub account        | ``GITHUB_SETUP``       | 100              | 3600             | 600            |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Loading component branches         | ``COMPONENT_BRANCHES`` | 30               | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+
| Rendering a Markdown preview       | ``MARKDOWN_PREVIEW``   | 60               | 60               | 60             |
+------------------------------------+------------------------+------------------+------------------+----------------+

Within each scope, rate limiting is based on the user account when signed in
and on IP address if not. The ``LOGIN`` scope is always based on IP address,
because attempts can target any account.

Strict enforcement across concurrent workers requires a cache backend with
atomic increment and decrement operations. The standard :ref:`production-cache`
configuration using Valkey or Redis provides these operations.

For signed-in users, Weblate records the first rejected request during each
active scope lockout in the :ref:`audit-log`, including the scope and request
path. Repeated rejections during the same lockout do not create additional
audit-log entries.

If a user fails to sign in :setting:`AUTH_LOCK_ATTEMPTS` times, password authentication will be turned off on the account until having gone through the process of having its password reset.

The settings can be also applied in the Docker container by adding ``WEBLATE_`` prefix to the setting name, for example :setting:`RATELIMIT_ATTEMPTS` becomes :envvar:`WEBLATE_RATELIMIT_ATTEMPTS`.

The API has separate rate limiting settings, see :ref:`api-rate`.

.. seealso::

   * :ref:`user-rate`
   * :ref:`reverse-proxy`
   * :ref:`api-rate`
