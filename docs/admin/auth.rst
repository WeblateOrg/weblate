Authentication
==============

User registration
-----------------

The default setup for Weblate is to use python-social-auth, a form on the website
to handle registration of new users. After confirming their e-mail a new user can
contribute or authenticate by using one of the third party services.

You can also turn off registration of new users using
:setting:`REGISTRATION_OPEN`.

The authentication attempts are subject to :ref:`rate-limit`.


Authentication backends
-----------------------

Weblate relies on Django for the authentication. This includes built-in
password-based authentication, social authentication, and third-party
authentication backends for Django.

Using Django's built-in authentication means you can import the user database
of other Django-based projects (see :ref:`pootle-migration`).

.. seealso::

   :ref:`docker-auth` describes how to configure authentication in the official
   Docker image.

.. _sso-team-sync:

Teams from identity providers
-----------------------------

.. versionadded:: 2026.10.1

Weblate can synchronize selected teams from external group memberships or
application roles during social authentication.
The default native and Docker pipelines include synchronization after
authentication checks and two-factor authentication. Extraction and assignment
are disabled until configured. If you use a custom authentication pipeline,
place ``social_core.pipeline.user.sync_groups`` after all authentication checks,
including ``weblate.legal.pipeline.tos_confirm`` when terms acceptance is enabled.

Map external identifiers to lists of existing Weblate team IDs. Find team IDs
in the administration interface URL or the teams REST API. Names can repeat
across project and workspace scopes, so they are not used as mapping targets.

For Microsoft Entra ID, prefer application roles::

    SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_GROUPS_KEY = "roles"
    SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_GROUPS_MAP = {
        "Weblate.Translator": [42],
        "Weblate.Reviewer": [43],
    }

Configure the provider to issue these roles. Group identifiers can instead be
selected with ``GROUPS_KEY = "groups"``. Group overage causes authentication
to fail; Weblate does not retrieve memberships from Microsoft Graph. Restrict
the trusted tenant and issuer before granting permissions, especially when
using a common Azure endpoint.

For generic OpenID Connect or Keycloak, configure a literal claim name::

    SOCIAL_AUTH_OIDC_GROUPS_KEY = "groups"
    SOCIAL_AUTH_OIDC_GROUPS_MAP = {"translators": [42]}

    SOCIAL_AUTH_KEYCLOAK_GROUPS_KEY = "groups"
    SOCIAL_AUTH_KEYCLOAK_GROUPS_MAP = {"/organization/reviewers": [43]}

For GitLab, explicitly enable membership retrieval::

    SOCIAL_AUTH_GITLAB_GROUPS_ENABLED = True
    SOCIAL_AUTH_GITLAB_GROUPS_MAP = {"organization/translators": [42]}

Enabling retrieval automatically requests ``read_api`` unless ``read_api`` or
``api`` is already requested. Enable the corresponding permission in the GitLab
OAuth application settings alongside ``read_user``.

GitLab uses full group paths by default. Use stable numeric group IDs instead
when paths might change or be reused::

    SOCIAL_AUTH_GITLAB_GROUPS_IDENTIFIER = "id"
    SOCIAL_AUTH_GITLAB_GROUPS_MAP = {"12345": [42]}

For SAML, add the group attribute and mapping to each existing entry in
``SOCIAL_AUTH_SAML_ENABLED_IDPS``::

    SOCIAL_AUTH_SAML_ENABLED_IDPS["company"].update(
        {
            "attr_groups": "https://example.com/claims/groups",
            "groups_map": {"translators": [42]},
            "allow_groups": ["translators", "reviewers"],
        }
    )

All targets in a mapping become provider-managed teams. Authentication adds
desired memberships and removes obsolete managed memberships. Unrelated
teams and existing membership language restrictions are preserved. Changes
are recorded in the audit log. Manual membership in a managed team is subject
to replacement at the next authentication. A team may be managed by only one
configured provider or SAML IdP; conflicting mappings and nonexistent teams
cause errors before memberships change. No teams are created automatically.

A missing configured claim fails authentication. When a provider omits claims
for users without assignments, explicitly enable its
``SOCIAL_AUTH_<BACKEND>_GROUPS_MISSING_AS_EMPTY`` setting. SAML uses
``groups_missing_as_empty`` in the IdP entry. An empty membership list removes
all provider-managed memberships. An empty ``GROUPS_MAP`` disables assignment.

Login restrictions are independent of assignment. Configure
``SOCIAL_AUTH_<BACKEND>_ALLOW_GROUPS`` to require membership in any listed
external group or role. Unknown identifiers grant nothing, but do not reject
login unless an allow list is configured. Existing CAS allow lists require no
new settings or pipeline entries.

Synchronization applies to login, registration, and authentication-method
linking. Password reset and account removal do not synchronize teams. Updates
occur only during authentication; this does not deactivate accounts or revoke
access in the background. Synchronization does not store external membership
snapshots.

In Docker installations, use :ref:`docker-custom-config` to supply these Python
settings; there are no dedicated environment variables for team mappings.

.. seealso::

   :doc:`psa:groups`

Social authentication
---------------------

Thanks to :doc:`psa:index`, Weblate support authentication using many third
party services such as GitLab, Ubuntu, Fedora, etc.

Please check their documentation for generic configuration instructions
in :doc:`psa:configuration/django`.

.. note::

    By default, Weblate relies on third-party authentication services to
    provide a validated e-mail address. If some of the services you want to use
    don't support this, please enforce e-mail validation on the Weblate side
    by configuring FORCE_EMAIL_VALIDATION for them. For example:

    .. code-block:: python

        SOCIAL_AUTH_OPENSUSE_FORCE_EMAIL_VALIDATION = True

    If a linked provider later reports a different address, Weblate asks the
    user to confirm the new address before treating it as verified.

    .. seealso::

       :doc:`psa:pipeline`

If you customize ``SOCIAL_AUTH_PIPELINE``, include
``weblate.accounts.pipeline.bind_identity`` immediately after both
``social_core.pipeline.social_auth.social_user`` and
``social_core.pipeline.social_auth.associate_user``. These checks bind a
paused sign-in to the account and identity that started it. Remove
``weblate.accounts.pipeline.cycle_session`` from custom
``SOCIAL_AUTH_DISCONNECT_PIPELINE`` configurations. Weblate now revokes
other sessions when the identity removal succeeds.

Provider names are normalized by Python Social Auth's ``social_names`` pipeline
step before Weblate initializes an empty full name. Existing full names are
preserved. Weblate cleans and limits the resulting name and falls back to the
username when the provider name is missing or invalid.

``SOCIAL_AUTH_FIRSTLAST_FROM_FULL`` and ``SOCIAL_AUTH_FULL_FROM_FIRSTLAST``
control name conversion and both default to ``True``. Backend-specific settings
are supported, for example ``SOCIAL_AUTH_SAML_FULL_FROM_FIRSTLAST = False``.
See :ref:`psa:name-normalization` for the conversion rules. Custom
``SOCIAL_AUTH_PIPELINE`` configurations should include
``social_core.pipeline.social_auth.social_names`` after ``social_details``.

When :setting:`SOCIAL_AUTH_SYNC_USERNAME` is enabled, Weblate updates the
username on every sign-in through an already linked account. For example,
SUSEID supplies ``preferred_username``. The provider account identifier stays
the same. Linking a new account does not rename the user.

A local username edit can be overwritten at the next sign-in. Weblate applies
the same username cleanup as during registration. If the provider omits the
username or the result is invalid or already taken, Weblate keeps the current
username and sign-in continues. Successful changes appear in the account
audit log.

Adding or removing providers can change the automatic default. If you use
multiple providers, choose one to manage usernames to avoid alternating
between different names. In a custom ``SOCIAL_AUTH_PIPELINE``, place
``weblate.accounts.pipeline.sync_username`` immediately after
``weblate.accounts.pipeline.second_factor``.

Enabling individual backends is quite easy, it's just a matter of adding an entry to
the :setting:`django:AUTHENTICATION_BACKENDS` setting and possibly adding keys needed for a given
authentication method. Please note that some backends do not provide user e-mail by
default, you have to request it explicitly, otherwise Weblate will not be able
to properly credit contributions users make.

.. hint::

   Most of the authentication backends require HTTPS. Once HTTPS is enabled in your web server
   please configure Weblate to report it properly using :setting:`ENABLE_HTTPS`, or by
   :envvar:`WEBLATE_ENABLE_HTTPS` in the Docker container.

.. seealso::

    :doc:`Python Social Auth backend <psa:backends/index>`

.. _idp-launch:

Sign in from an identity provider
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2027.1

Users can start signing in to Weblate from an application tile in their
identity provider (IdP) portal. First configure an OpenID Connect backend
that supplies an HTTPS issuer, such as :doc:`psa:backends/oidc`.
IdP-initiated sign-in is disabled by default.

For a native installation, enable :setting:`SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES`
in :file:`settings.py`::

    SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES = ["idp_launch"]

For Docker, set :envvar:`WEBLATE_SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES` in the
Weblate service configuration:

.. code-block:: yaml

    environment:
      WEBLATE_SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES: idp_launch

Set the login initiation URL in your provider to
``https://weblate.example.com/accounts/idp-launch/oidc/``.
Keep the existing callback URL, for example
``https://weblate.example.com/accounts/complete/oidc/``.
In both URLs, replace ``oidc`` with your backend name and include any Weblate
URL prefix before ``/accounts/``.

The provider must send its exact issuer URL in the ``iss`` query parameter.
It can also send a destination in ``target_link_uri``. For example, a portal
link can open the projects page after sign-in:

.. code-block:: text

    https://weblate.example.com/accounts/idp-launch/oidc/?iss=https%3A%2F%2Fid.example.com&target_link_uri=%2Fprojects%2F

Weblate discards unsafe destinations. Users who are already signed in go
directly to the destination or the default page. Other users continue
through the usual sign-in flow. If the browser cannot submit the form
automatically, select :guilabel:`Continue`.

.. seealso::

   `Python Social Auth IdP launch <https://python-social-auth.readthedocs.io/en/latest/configuration/django.html#idp-launch-idp-launch>`_

.. _authentication-storage-cleanup:

Authentication storage cleanup
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Weblate removes expired OpenID protocol associations and OpenID Connect login
nonces in its hourly authentication cleanup task. OIDC login attempts have a
30-minute nonce lifetime by default; expiry is enforced during login even before
the next cleanup runs. Linked accounts are preserved.

Verification codes expire after
:setting:`SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD`. Paused
authentication flows expire seven days after they first pause by default.
Python Social Auth uses the same lifetime at resume time and during hourly
cleanup. To set a different lifetime in seconds, use
``SOCIAL_AUTH_PARTIAL_PIPELINE_EXPIRED_THRESHOLD`` or a backend-specific
setting such as ``SOCIAL_AUTH_GITHUB_PARTIAL_PIPELINE_EXPIRED_THRESHOLD``.
Set the threshold to ``0`` or ``None`` to disable partial expiry.

A confirmation link requires both a valid code and a valid paused flow.
The e-mail and the :guilabel:`Check your e-mail` page show the shorter enabled lifetime.
A flow that paused before the code was issued can expire sooner.

If a confirmation link issued before the upgrade fails, start the affected
action again to request a fresh link. Verification codes are now bound to the
flow that issued them.

The social-auth database migration gives existing undated OIDC nonces a
30-minute grace period from upgrade. Follow the usual upgrade procedure with
old login-serving processes stopped while applying migrations. For backend
configuration, see :doc:`psa:backends/oidc`.

OpenID authentication
~~~~~~~~~~~~~~~~~~~~~

For OpenID-based services it's usually just a matter of enabling them. The following
section enables legacy OpenID authentication for openSUSE, Fedora and Ubuntu:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.email.EmailAuth",
        "social_core.backends.suse.OpenSUSEOpenId",
        "social_core.backends.ubuntu.UbuntuOpenId",
        "social_core.backends.fedora.FedoraOpenId",
        "weblate.accounts.auth.WeblateUserBackend",
    )

.. seealso::

   :doc:`psa:backends/openid`

.. _opensuse-auth:

openSUSE OpenID Connect
~~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2026.12.2

Register a confidential OpenID Connect client with SUSEID. The backend expects
ID tokens signed with ``ES256`` by default. Register your Weblate installation's
exact HTTPS callback URL, for example
``https://weblate.example.com/accounts/complete/opensuse-oidc/``. Include the
:setting:`URL_PREFIX` in the callback URL if Weblate runs under a URL prefix.

Add the backend alongside your existing Weblate authentication backends and
configure the client credentials and discovery endpoint:

.. code-block:: python

    AUTHENTICATION_BACKENDS = (
        "social_core.backends.email.EmailAuth",
        "social_core.backends.suse.OpenSUSEOpenIdConnect",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    SOCIAL_AUTH_OPENSUSE_OIDC_KEY = "Client ID"
    SOCIAL_AUTH_OPENSUSE_OIDC_SECRET = "Client secret"
    SOCIAL_AUTH_OPENSUSE_OIDC_OIDC_ENDPOINT = (
        "https://id.suse.com/application/o/<application_slug>"
    )

Use the discovery URL issued for your SUSEID application and remove the
``/.well-known/openid-configuration`` suffix.

Weblate links SUSEID accounts using the validated OpenID Connect subject
(``sub``) under the ``opensuse-oidc`` backend. Existing ``opensuse``
associations use a separate backend. Keep a working sign-in method available
for users during the transition so they can sign in to their existing Weblate
account. In the :ref:`profile-security` tab, choose
:guilabel:`Add sign-in method` and select :guilabel:`openSUSE` to link SUSEID.
If the legacy provider appears with the same label during the transition, use
``SOCIAL_AUTH_OPENSUSE_OIDC_TITLE`` or, in Docker,
:envvar:`WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_TITLE` to give the new method a
distinct name.

.. seealso::

   * :ref:`docker-opensuse-auth`
   * :doc:`psa:backends/suse`

.. _keycloak_auth:

Keycloak authentication
~~~~~~~~~~~~~~~~~~~~~~~

Register a client in Keycloak with the callback URL
``https://WEBLATE SERVER/accounts/complete/keycloak/``. Follow
:doc:`psa:backends/keycloak` for the client credentials, signing key, audience,
and endpoint configuration. Add
``social_core.backends.keycloak.KeycloakOAuth2`` to
:setting:`django:AUTHENTICATION_BACKENDS` alongside the Weblate backends.

Use the stable subject claim to identify accounts::

    SOCIAL_AUTH_KEYCLOAK_ID_KEY = "sub"
    SOCIAL_AUTH_KEYCLOAK_LEGACY_ID_KEYS = ["email"]
    SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION = False

Docker also uses ``sub`` with historical e-mail lookup, but enables compatibility
migration when no identifier is explicitly configured, as described below. See the
:envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_KEY` configuration variables.

.. warning::

   E-mail addresses and usernames can change or be reassigned to another
   Keycloak account. Using either as ``ID_KEY`` can let the new owner access
   an existing Weblate account. E-mail verification does not prevent this
   reassignment risk.

Weblate relies on the provider to validate e-mail addresses, as described in
`Social authentication`_. If the realm does not enforce validation, configure
``SOCIAL_AUTH_KEYCLOAK_FORCE_EMAIL_VALIDATION = True``. This controls e-mail
validation and does not replace the stable account identifier.

Upgrading existing Keycloak associations
^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^^

Earlier Docker configurations defaulted to ``email``. Python Social Auth
migrates existing associations to ``sub`` on the next successful login.
When :envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ID_KEY` is unset, Docker enables
``SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION`` so that
associations without a saved subject can migrate using their historical e-mail
address or username. An explicit identifier disables this compatibility default,
including an explicit ``sub``. You can override the policy using
:envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION`.
After migration, authentication matches the subject instead of the historical
identifier. Conflicting saved subject evidence still stops authentication.

.. warning::

   Until an association migrates, its historical e-mail address or username
   remains sufficient to claim it. A different Keycloak account assigned that
   identifier could take over the association during migration. Once migrated,
   the association is bound to the subject and this fallback no longer applies.

To require saved subject evidence instead, set
``SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION = False`` in your
Django settings, or set
:envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION`
to ``0`` in Docker. Associations without this evidence then require recovery
through another login method, removal of the stale association, and linking the
identity again, or administrative repair using independently verified Keycloak
records.

Before applying the Python Social Auth historical-key backfill migration,
configure ``SOCIAL_AUTH_OLD_ID_KEYS`` with the identifier that actually created
the associations. For example, for the historical Docker default::

    SOCIAL_AUTH_OLD_ID_KEYS = {"keycloak": "email"}

Docker sets this mapping to ``email`` unless
:envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ID_KEY` is explicitly configured, in which
case it assumes that value also created the historical associations. This
historical default is ``email`` even though the new active default is ``sub``.
If you change this variable during the upgrade,
override the historical mapping separately using
:ref:`docker-settings-override`. In particular, retain the historical ``sub``
mapping for deployments that already used subjects. Never infer the historical
key from the identifier value alone.

If the migration has already assigned incorrect keys, changing
``SOCIAL_AUTH_OLD_ID_KEYS`` does not repair them. Audit and correct affected
associations against trusted provider records. See
:doc:`psa:configuration/identifier-migration` for evidence requirements and
backfill details. Explicit mutable identifier overrides remain supported, but
must be changed to ``sub`` to obtain the protection described here.

.. _github_auth:

GitHub authentication
~~~~~~~~~~~~~~~~~~~~~

You need to register an OAuth application on GitHub and then tell Weblate all its secrets:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.github.GithubOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_GITHUB_KEY = "GitHub Client ID"
    SOCIAL_AUTH_GITHUB_SECRET = "GitHub Client Secret"
    SOCIAL_AUTH_GITHUB_SCOPE = ["user:email"]

The GitHub should be configured to have callback URL as
``https://WEBLATE SERVER/accounts/complete/github/``.

There are similar authentication backends for GitHub for Organizations and
GitHub for Teams. Their settings are named ``SOCIAL_AUTH_GITHUB_ORG_*`` and
``SOCIAL_AUTH_GITHUB_TEAM_*``, and they require additional setting of the scope
- ``SOCIAL_AUTH_GITHUB_ORG_NAME`` or ``SOCIAL_AUTH_GITHUB_TEAM_ID``. Their
callback URLs are ``https://WEBLATE SERVER/accounts/complete/github-org/`` and
``https://WEBLATE SERVER/accounts/complete/github-teams/``.

.. include:: /snippets/oauth-site.rst

.. seealso::

    :doc:`psa:backends/github`

.. _github_ee_auth:

GitHub EE authentication
~~~~~~~~~~~~~~~~~~~~~~~~

You need to register an OAuth App on GitHub EE and then tell Weblate all its secrets:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.github_enterprise.GithubEnterpriseOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_GITHUB_ENTERPRISE_KEY = "GitHub OAuth App Client ID"
    SOCIAL_AUTH_GITHUB_ENTERPRISE_SECRET = "GitHub OAuth App Client Secret"
    SOCIAL_AUTH_GITHUB_ENTERPRISE_URL = "https://git.example.com/"
    SOCIAL_AUTH_GITHUB_ENTERPRISE_API_URL = "https://git.example.com/api/v3/"
    SOCIAL_AUTH_GITHUB_ENTERPRISE_SCOPE = ["user:email"]

The GitHub OAuth App should be configured to have callback URL as
``https://WEBLATE SERVER/accounts/complete/github-enterprise/``.

Instead GitHub OAuth App, GitHub App can also be used. With GitHub App
permissions can be granted on repositories, organisation and/or user level. If
you decide to use GitHub App, you need to enable `Access: Read-only` permission
for Users - <Email addresses> and Organisation - <Members>.

.. include:: /snippets/oauth-site.rst

.. seealso::

    :doc:`psa:backends/github_enterprise`

.. _bitbucket_auth:

Bitbucket authentication
~~~~~~~~~~~~~~~~~~~~~~~~

You need to register an application on Bitbucket and then tell Weblate all its secrets:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.bitbucket.BitbucketOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_BITBUCKET_OAUTH2_KEY = "Bitbucket Client ID"
    SOCIAL_AUTH_BITBUCKET_OAUTH2_SECRET = "Bitbucket Client Secret"
    SOCIAL_AUTH_BITBUCKET_OAUTH2_VERIFIED_EMAILS_ONLY = True

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/bitbucket`

.. _google_auth:

Google OAuth 2
~~~~~~~~~~~~~~

To use Google OAuth 2, you need to register an OAuth application at
<https://console.developers.google.com/>.

The redirect URL is ``https://WEBLATE SERVER/accounts/complete/google-oauth2/``.

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.google.GoogleOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_GOOGLE_OAUTH2_KEY = "Client ID"
    SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET = "Client secret"

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/google`

.. _facebook_auth:

Facebook OAuth 2
~~~~~~~~~~~~~~~~

As per usual with OAuth 2 services, you need to register your application with
Facebook. Once this is done, you can set up Weblate to use it:

The redirect URL is ``https://WEBLATE SERVER/accounts/complete/facebook/``.

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.facebook.FacebookOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_FACEBOOK_KEY = "key"
    SOCIAL_AUTH_FACEBOOK_SECRET = "secret"
    SOCIAL_AUTH_FACEBOOK_SCOPE = ["email", "public_profile"]

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/facebook`


.. _gitlab_auth:

GitLab OAuth 2
~~~~~~~~~~~~~~

For using GitLab OAuth 2, you need to register an application at
<https://gitlab.com/profile/applications>.

The redirect URL is ``https://WEBLATE SERVER/accounts/complete/gitlab/`` and
ensure you mark the `read_user` scope.

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.gitlab.GitLabOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_GITLAB_KEY = "Application ID"
    SOCIAL_AUTH_GITLAB_SECRET = "Secret"
    SOCIAL_AUTH_GITLAB_SCOPE = ["read_user"]

    # If you are using your own GitLab
    # SOCIAL_AUTH_GITLAB_API_URL = 'https://gitlab.example.com/'

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/gitlab`

.. _gitea_auth:

Gitea OAuth 2
~~~~~~~~~~~~~

For using Gitea OAuth 2, you need to register an application at
``https://GITEA SERVER/user/settings/applications``.

The redirect URL is ``https://WEBLATE SERVER/accounts/complete/gitea/``.

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.gitea.GiteaOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_GITEA_KEY = ""
    SOCIAL_AUTH_GITEA_SECRET = ""

    # If you are using your own Gitea
    SOCIAL_AUTH_GITEA_API_URL = "https://gitea.example.com/"

.. include:: /snippets/oauth-site.rst

.. note::

   The configuration above also works with Forgejo;
   for an example of production deployment with Forgejo,
   see `Codeberg Translate <https://translate.codeberg.org>`_.

When the provider returns verified e-mail addresses during sign-in, they are
stored for account and commit e-mail selection the same way as for GitHub.

.. seealso::

   :doc:`psa:backends/gitea`

.. _azure-auth:
.. _entra-auth:

Microsoft Entra ID
~~~~~~~~~~~~~~~~~~

Azure Active Directory (Azure AD) is now Microsoft Entra ID. Weblate keeps the
``azuread-oauth2`` and ``azuread-tenant-oauth2`` backend names for
compatibility with the underlying Python Social Auth backends and existing
deployments.

Weblate can be configured to use common or specific tenants for authentication.

Use ``https://WEBLATE SERVER/accounts/complete/azuread-oauth2/`` as the
redirect URL for the ``azuread-oauth2`` backend. Use
``https://WEBLATE SERVER/accounts/complete/azuread-tenant-oauth2/`` for
``azuread-tenant-oauth2``.

You will need following:

* *Application (client) ID* is available on the app registration overview in the
  Microsoft Entra admin center. *Object ID* is not used in Weblate.
* *Directory (tenant) ID* is needed for tenant scoped authentication, what is usually desired.
* *Secret value* is displayed once you create a client secret for the app
  registration. *Secret ID* is not used in Weblate.

.. code-block:: python

    # Microsoft Entra ID common

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.azuread.AzureADOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # OAuth2 keys
    SOCIAL_AUTH_AZUREAD_OAUTH2_KEY = ""
    SOCIAL_AUTH_AZUREAD_OAUTH2_SECRET = ""

.. code-block:: python

    # Microsoft Entra ID with Tenant

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.azuread_tenant.AzureADTenantOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Application (client) ID
    SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_KEY = ""
    # Secret value
    SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_SECRET = ""
    # Directory (tenant) ID
    SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_TENANT_ID = ""

For ``azuread-tenant-oauth2``, set
``SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_TENANT_ID`` to the directory GUID to
restrict sign-in to one tenant. Use ``common`` for the common authority or
``organizations`` for the multi-tenant authority limited to organizational
accounts.

When upgrading a deployment that uses a multi-tenant authority, configure
trusted directory GUIDs for each policy you use. Use the settings for your
backend.

* With ``azuread-oauth2``, set ``SOCIAL_AUTH_AZUREAD_OAUTH2_EMAIL_TENANT_IDS``
  and ``SOCIAL_AUTH_AZUREAD_OAUTH2_GROUPS_TENANT_IDS`` as applicable.
* With ``azuread-tenant-oauth2``, set
  ``SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_EMAIL_TENANT_IDS`` and
  ``SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_GROUPS_TENANT_IDS`` as applicable.

An e-mail or domain allowlist requires the ``EMAIL_TENANT_IDS`` setting.
Group and role checks, including :ref:`sso-team-sync`, require the
``GROUPS_TENANT_IDS`` setting. On a multi-tenant authority, sign-in fails if
an enabled policy needs a list that is unset. For group and role checks
only, you can set ``GROUPS_ALLOW_ANY_TENANT`` with the same backend prefix
to ``True`` to trust assignments from any tenant accepted by the authority.

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/azuread`

.. _slack-auth:

Slack
~~~~~

For using Slack OAuth 2, you need to register an application at
<https://api.slack.com/apps>.

The redirect URL is ``https://WEBLATE SERVER/accounts/complete/slack/``.

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.slack.SlackOAuth2",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_SLACK_KEY = ""
    SOCIAL_AUTH_SLACK_SECRET = ""

.. include:: /snippets/oauth-site.rst

.. seealso::

   :doc:`psa:backends/slack`


.. _weblate-auth:

Weblate OpenID Connect
~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2026.11

To sign in through Hosted Weblate or another Weblate installation, register a
confidential authorization-code client with RSA SHA-256 signing on its
:ref:`oidc-provider`. Register this installation's exact HTTPS callback URL,
for example ``https://weblate.example.com/accounts/complete/weblate/``.

Add the backend and client credentials to your settings:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.weblate.WeblateOpenIdConnect",
        "social_core.backends.email.EmailAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_WEBLATE_KEY = "Client ID"
    SOCIAL_AUTH_WEBLATE_SECRET = "Client secret"

The default issuer is ``https://hosted.weblate.org/oidc``. To authenticate
against another installation, configure its issuer URL, including any
deployment prefix:

.. code-block:: python

    SOCIAL_AUTH_WEBLATE_OIDC_ENDPOINT = "https://example.com/translations/oidc"

Do not append ``/.well-known/openid-configuration``. The backend discovers the
provider endpoints and requests the ``openid profile email`` scopes. Keep
PKCE enabled; Weblate requires it.

The sign-in label is :guilabel:`Hosted Weblate` for Hosted Weblate and
:guilabel:`Weblate` for other installations. Override the label or icon with
``SOCIAL_AUTH_WEBLATE_TITLE`` or ``SOCIAL_AUTH_WEBLATE_IMAGE``.

Changing the issuer requires an explicit migration of existing account
associations: the same subject identifier on different servers can refer to
different people.

.. include:: /snippets/oauth-site.rst

.. seealso::

   * :ref:`docker-weblate-auth`
   * :doc:`psa:backends/weblate`


Overriding authentication method names and icons
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Display names and bundled icons come from python-social-auth backend metadata.
Weblate retains translated labels and local icons for its password and e-mail
methods, and supplies its own fallback icon for providers without a logo.
Add ``social_django.finders.SocialAuthIconFinder`` after the standard finders in
``STATICFILES_FINDERS`` to collect the provider icons from social-auth-core.
The example and Docker settings include this finder. Run
:samp:`weblate collectstatic --noinput` after upgrading.

You can override the authentication method display name and icon using settings as
``SOCIAL_AUTH_<NAME>_IMAGE`` and ``SOCIAL_AUTH_<NAME>_TITLE``. For example
overriding naming for Auth0 would look like:

.. code-block:: python

   SOCIAL_AUTH_AUTH0_IMAGE = "custom.svg"
   SOCIAL_AUTH_AUTH0_TITLE = "Custom auth"

Relative image names retain the ``auth/`` static directory convention. Existing
bundled filenames, such as ``auth0.svg``, also resolve to the shared
``social_auth/icons/`` directory when no local override exists. Full HTTP URLs
and data URLs continue to work.

.. _disable-email-auth:

Turning off password authentication
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

E-mail and password authentication can be turned off by removing
``social_core.backends.email.EmailAuth`` from
:setting:`django:AUTHENTICATION_BACKENDS`. Always keep
``weblate.accounts.auth.WeblateUserBackend`` there, it is needed for core
Weblate functionality.

Disabling e-mail authentication disables standard e-mail registration and
password reset. Users still confirm :ref:`account removal <profile-account>`
by e-mail. :ref:`Invitations to new superusers <invite-user>` can explicitly
enable local password setup using the invitation link.

.. tip::

   Superusers with a local password can sign in to the administration interface
   at ``/admin/login/``.

For example, to allow sign-in only through SUSEID, configure
:ref:`opensuse-auth` and use the following backends:

.. code-block:: python

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.suse.OpenSUSEOpenIdConnect",
        "weblate.accounts.auth.WeblateUserBackend",
    )

.. _password-authentication:

Password authentication
-----------------------

The default :file:`settings.py` comes with a reasonable set of
:setting:`django:AUTH_PASSWORD_VALIDATORS` that ensures that weak passwords are
not allowed. You can customize this setting to match your password policy.

Additionally you can also install
`django-zxcvbn-password-validator <https://github.com/Pierre-Sassoulas/django-zxcvbn-password-validator>`_
which gives quite realistic estimates of password difficulty and allows rejecting
passwords below a certain threshold.

.. seealso::

   * :setting:`PASSWORD_MINIMAL_STRENGTH`
   * :envvar:`WEBLATE_MIN_PASSWORD_SCORE`
   * :doc:`/security/passwords`


.. _oidc-provider:

OpenID Connect identity provider
--------------------------------

.. versionadded:: 2026.11

Weblate can act as an optional OpenID Connect (OIDC) identity provider for
other applications. This is separate from signing in to Weblate using an
external OIDC provider.

Install the ``oidc`` extra (``uv pip install Weblate[oidc]``). Generate a
signing key and keep it outside version control:

.. code-block:: sh

   openssl genrsa -out /path/to/oidc.key 4096

Enable :setting:`OIDC_PROVIDER_ENABLED`, add the optional applications, and
configure :setting:`OAUTH2_PROVIDER` in your settings:

.. code-block:: python

   from pathlib import Path

   OIDC_PROVIDER_ENABLED = True
   INSTALLED_APPS += ["weblate.oidc", "oauth2_provider"]
   OAUTH2_PROVIDER = {
       "OIDC_RSA_PRIVATE_KEY": Path("/path/to/oidc.key").read_text(encoding="utf-8"),
   }

Run :wladmin:`migrate` before starting Weblate and its workers. Disabled
installations do not need these applications, dependencies, or database tables.
For Docker, see :envvar:`WEBLATE_OIDC_PROVIDER_ENABLED`.

Register each client in :guilabel:`Django administration` under
:guilabel:`Applications`. Select :guilabel:`Authorization code` and
:guilabel:`RSA with SHA-256`. For clients supporting a secret, select
:guilabel:`Confidential` and securely copy the generated client ID and secret.
Secrets are hashed when saved. For clients without a secret, select
:guilabel:`Public`; S256 PKCE is required for both client types. Register the
client's exact HTTPS callback URL. Only select
:guilabel:`Skip authorization` for trusted clients; other clients require user
consent before accessing identity information.

The issuer is the canonical Weblate site URL followed by ``/oidc``, including
any :setting:`URL_PREFIX`. The discovery URL is the issuer followed by
``/.well-known/openid-configuration``. Configure clients to use this discovery
URL, authorization code flow, S256 PKCE, and scopes ``openid profile email``.
Confidential-client authentication supports HTTP Basic or a form-encoded
client secret. For Zammad, register a public client, set its issuer to the
Weblate issuer URL, select ``sub`` as the UID field, request
``openid profile email``, and enable PKCE. Its callback is
``https://zammad.example.com/auth/openid_connect/callback``. Nextcloud's
``user_oidc`` app can use a confidential client with the discovery URL.
Shared logout and automatic client registration are not provided.

Authorization requests can use GET or form-encoded POST. Clients exchange tokens
and fetch UserInfo through their servers.

Clients can request fresh authentication using ``prompt=login`` or limit the
age of the existing authentication using ``max_age`` in seconds. The limit
also applies when submitting consent. ``max_age=0`` always requires a new login.
With ``prompt=none``, Weblate returns ``login_required`` or ``consent_required``
when authentication or consent needs user interaction.

Federated sign-in can reuse an upstream session without revealing its
authentication time. These sign-ins omit ``auth_time`` from ID tokens and
cannot satisfy ``prompt=login`` or ``max_age`` requests; Weblate returns
``login_required`` instead. Use a password-based sign-in or e-mail verification
when fresh authentication is required. A failed freshness request does not
prevent later ordinary federated sign-ins.

The ``sub`` claim is the Weblate user ID as a string, stable across username
and e-mail changes. The ``profile`` scope adds ``preferred_username``, ``name``,
and ``family_name``; both name claims contain Weblate's full name. The ``email``
scope adds ``email`` and ``email_verified``. Verification is reported only when
the current address has a recorded verification. Claims are available in
ID tokens and from ``/oidc/userinfo/`` using an access token.

When :ref:`legal` is installed, clients can additionally request the optional
``weblate:legal`` scope. It adds ``weblate_tos_version`` to ID tokens and
UserInfo, containing the version the user actually accepted as an ISO date,
for example ``"2026-09-01"``. Older accepted versions are returned unchanged;
the claim is omitted when no acceptance is recorded. Reading it does not
record consent or expose the acceptance timestamp, IP address, or user agent.
Without the legal module, this scope is unavailable.

Receiving servers using the same legal package, such as ``wllegal``, can use
this date to match their legal version. They must explicitly trust the issuer
and match the accepted version to their own documents before suppressing
local confirmation. This provider only exposes the information; accepting
shared consent on receiving Weblate servers requires separate integration.

New browser sessions created for OIDC sign-in expire after 60 seconds,
including when sign-in requires :ref:`2fa`. Existing browser sessions keep
their expiry policy. Sessions created before the provider recorded an
authentication time require a fresh sign-in before authorizing a client.
If the browser session expires while the consent page is open, submitting
the form restarts sign-in and displays a new consent page. The earlier
approval or denial is discarded; the user must submit the new form.
Concurrent authorization attempts are tracked separately. Pending attempts
expire after 15 minutes; starting more than 16 discards the oldest attempt.

Access and ID tokens last one hour. Refresh tokens rotate
on use and expire after 30 days of inactivity beyond their associated access
token's expiry. ID tokens retain the original authentication time across
refreshes, including its absence for federated sign-ins, even when the user
signs in again elsewhere. Reusing an already
rotated refresh token revokes its token
family. Tokens work independently of the browser session and do not authorize
Weblate REST API access. Account removal deletes provider credentials, and
inactive accounts cannot authorize or use provider tokens. Celery periodically
cleans expired credentials.

To rotate signing keys, replace ``OIDC_RSA_PRIVATE_KEY`` and retain old private
keys in ``OIDC_RSA_PRIVATE_KEYS_INACTIVE`` until outstanding ID tokens and
cached key sets have expired. Only public key material is published by JWKS.

When migrating a client from SAML, explicitly map its existing identities to
the OIDC issuer and subject. Do not assume SAML NameIDs equal OIDC subjects,
or link accounts solely by matching e-mail addresses. For weblate.org, existing
accounts are linked by persistent SAML provider/identity pairs; its client
integration and identity mapping require a separate migration.

.. _saml-auth:

SAML authentication
-------------------

.. versionadded:: 4.1.1

.. versionchanged:: 5.12

   The dependencies for SAML authentication are no longer included in the
   default ``all`` extras. You need to include ``saml`` while installing the
   Weblate package using pip (``uv pip install Weblate[all,saml]``).

Please follow the Python Social Auth instructions for configuration. Notable differences:

* Weblate supports single IDP which has to be called ``weblate`` in
  ``SOCIAL_AUTH_SAML_ENABLED_IDPS``.
* The SAML XML metadata URL is ``/accounts/metadata/saml/``, which is also an entity ID.
* The sign-in URL is ``/accounts/complete/saml/`` (also known as ACS URL).
* Following settings are automatically filled in:
  ``SOCIAL_AUTH_SAML_SP_ENTITY_ID``, ``SOCIAL_AUTH_SAML_TECHNICAL_CONTACT``,
  ``SOCIAL_AUTH_SAML_SUPPORT_CONTACT``

If you rely on default SAML identifier selection, verify sign-in with existing
linked accounts when upgrading. Python Social Auth now prefers a persistent
NameID over the login name. It migrates a legacy login-name association to
the persistent NameID only when the saved NameID matches. If the saved
identity is missing or conflicts, use an existing sign-in or account recovery
method to recover access.

Example configuration:

.. code-block::

    # Authentication configuration
    AUTHENTICATION_BACKENDS = (
        "social_core.backends.email.EmailAuth",
        "social_core.backends.saml.SAMLAuth",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # Social auth backends setup
    SOCIAL_AUTH_SAML_SP_ENTITY_ID = f"https://{SITE_DOMAIN}/accounts/metadata/saml/"
    SOCIAL_AUTH_SAML_SP_PUBLIC_CERT = "-----BEGIN CERTIFICATE-----"
    SOCIAL_AUTH_SAML_SP_PRIVATE_KEY = "-----BEGIN PRIVATE KEY-----"
    SOCIAL_AUTH_SAML_ENABLED_IDPS = {
        "weblate": {
            "entity_id": "https://idp.testshib.org/idp/shibboleth",
            "url": "https://idp.testshib.org/idp/profile/SAML2/Redirect/SSO",
            "x509cert": "MIIEDjCCAvagAwIBAgIBADA ... 8Bbnl+ev0peYzxFyF5sQA==",
        }
    }
    SOCIAL_AUTH_SAML_ORG_INFO = {
        "en-US": {
            "name": "example",
            "displayname": "Example Inc.",
            "url": "http://example.com"
        }
    }
    SOCIAL_AUTH_SAML_TECHNICAL_CONTACT = {
        "givenName": "Tech Gal",
        "emailAddress": "technical@example.com"
    }
    SOCIAL_AUTH_SAML_SUPPORT_CONTACT = {
        "givenName": "Support Guy",
        "emailAddress": "support@example.com"
    }

You can generate a new pair of keys using:

.. code-block:: sh

   openssl req -newkey rsa:4096 -new -x509 -days 3652 -nodes -out saml.crt -keyout saml.key

The default configuration extracts user details from following attributes,
configure your IdP to provide them:

+--------------+-----------------------------------------+
| Attribute    | SAML URI reference                      |
+==============+=========================================+
| Full name    | ``urn:oid:2.5.4.3``                     |
+--------------+-----------------------------------------+
| First name   | ``urn:oid:2.5.4.42``                    |
+--------------+-----------------------------------------+
| Last name    | ``urn:oid:2.5.4.4``                     |
+--------------+-----------------------------------------+
| E-mail       | ``urn:oid:0.9.2342.19200300.100.1.3``   |
+--------------+-----------------------------------------+
| Username     | ``urn:oid:0.9.2342.19200300.100.1.1``   |
+--------------+-----------------------------------------+

When configuring Weblate SP in your IdP, it is recommended to choose persistent
:guilabel:`Name ID format`.

.. hint::

   Some identity providers (such as Microsoft Entra ID with multi-factor
   authentication) require disabling the default ``requestedAuthnContext``
   in the SAML security configuration:

   .. code-block:: python

      SOCIAL_AUTH_SAML_SECURITY_CONFIG = {"requestedAuthnContext": False}

   In Docker, set :envvar:`WEBLATE_SAML_SECURITY_CONFIG` instead.

.. hint::

   The example above and the Docker image define an IdP called ``weblate``.
   You might need to configure this string as :guilabel:`Relay` in your IdP.

.. note::

   Weblate authentication relies on the ``RelayState`` parameter to be passed
   through the authentication process. This needs to be configured with some
   identity providers:

   * `How to Send a Custom RelayState with Okta`_

.. _How to Send a Custom RelayState with Okta: https://support.okta.com/help/s/article/How-to-send-a-custom-relaystate-to-application-through-idp-initiated-authentication-urls

.. seealso::

   * :ref:`Configuring SAML in Docker <docker-saml>`
   * :doc:`psa:backends/saml`

.. _ldap-auth:

LDAP authentication
-------------------

LDAP authentication can be best achieved using the `django-auth-ldap` package. You
can install it via usual means:

.. code-block:: sh

    # Using PyPI
    uv pip install 'django-auth-ldap>=1.3.0'

    # Using apt-get
    apt-get install python-django-auth-ldap

.. hint::

   This package is included in the Docker container, see :doc:`/admin/install/docker`.

.. note::

   There are some incompatibilities in the Python LDAP 3.1.0 module, which might
   prevent you from using that version. If you get error `AttributeError:
   'module' object has no attribute '_trace_level'
   <https://github.com/python-ldap/python-ldap/issues/226>`_, downgrading
   python-ldap to 3.0.0 might help.

Once you have the package installed, you can hook it into the Django authentication:

.. code-block:: python

    # Add LDAP backed, keep Django one if you want to be able to sign in
    # even without LDAP for admin account
    AUTHENTICATION_BACKENDS = (
        "django_auth_ldap.backend.LDAPBackend",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # LDAP server address
    AUTH_LDAP_SERVER_URI = "ldaps://ldap.example.net"

    # DN to use for authentication
    AUTH_LDAP_USER_DN_TEMPLATE = "cn=%(user)s,o=Example"
    # Depending on your LDAP server, you might use a different DN
    # like:
    # AUTH_LDAP_USER_DN_TEMPLATE = 'ou=users,dc=example,dc=com'

    # List of attributes to import from LDAP upon sign in
    # Weblate stores full name of the user in the full_name attribute
    AUTH_LDAP_USER_ATTR_MAP = {
        "full_name": "name",
        # Use the following if your LDAP server does not have full name
        # Weblate will merge them later
        # 'first_name': 'givenName',
        # 'last_name': 'sn',
        # Email is required for Weblate (used in VCS commits)
        "email": "mail",
    }
    # Optional: route "Forgot your password?" to your LDAP self-service page
    PASSWORD_RESET_URL = "https://id.example.net/password-reset/"


    # Hide the registration form
    REGISTRATION_OPEN = False

.. note::

    You should remove ``'social_core.backends.email.EmailAuth'`` from the
    :setting:`django:AUTHENTICATION_BACKENDS` setting, otherwise users will be able to set
    their password in Weblate, and authenticate using that. Keeping
    ``'weblate.accounts.auth.WeblateUserBackend'`` is still needed in order to
    make permissions and facilitate anonymous users. It will also allow you
    to sign in using a local admin account, if you have created it (e.g. by using
    :wladmin:`createadmin`).

Using bind password
~~~~~~~~~~~~~~~~~~~

If you can not use direct bind for authentication, you will need to use search,
and provide a user to bind for the search. For example:

.. code-block:: python

   import ldap
   from django_auth_ldap.config import LDAPSearch

   AUTH_LDAP_BIND_DN = ""
   AUTH_LDAP_BIND_PASSWORD = ""
   AUTH_LDAP_USER_SEARCH = LDAPSearch(
       "ou=users,dc=example,dc=com", ldap.SCOPE_SUBTREE, "(uid=%(user)s)"
   )

Active Directory integration
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. code-block:: python

    import ldap
    from django_auth_ldap.config import LDAPSearch, NestedActiveDirectoryGroupType

    AUTH_LDAP_BIND_DN = "CN=ldap,CN=Users,DC=example,DC=com"
    AUTH_LDAP_BIND_PASSWORD = "password"

    # User and group search objects and types
    AUTH_LDAP_USER_SEARCH = LDAPSearch(
        "CN=Users,DC=example,DC=com", ldap.SCOPE_SUBTREE, "(sAMAccountName=%(user)s)"
    )

    # Make selected group a superuser in Weblate
    AUTH_LDAP_USER_FLAGS_BY_GROUP = {
        # is_superuser means user has all permissions
        "is_superuser": "CN=weblate_AdminUsers,OU=Groups,DC=example,DC=com",
    }

    # Map groups from AD to Weblate
    AUTH_LDAP_GROUP_SEARCH = LDAPSearch(
        "OU=Groups,DC=example,DC=com", ldap.SCOPE_SUBTREE, "(objectClass=group)"
    )
    AUTH_LDAP_GROUP_TYPE = NestedActiveDirectoryGroupType()
    AUTH_LDAP_FIND_GROUP_PERMS = True

    # Optionally enable group mirroring from LDAP to Weblate
    # AUTH_LDAP_MIRROR_GROUPS = True

.. seealso::

   * :doc:`ldap:index`
   * :doc:`ldap:authentication`


.. _cas-auth:


CAS authentication
------------------

CAS authentication can be achieved using a package such as `Django CAS NG`_.

Step one is disclosing the e-mail field of the user via CAS. This has to be
configured on the CAS server itself, and requires you run at least CAS v2 since
CAS v1 doesn't support attributes at all.

Step two is updating Weblate to use your CAS server and attributes.

To install `Django CAS NG`_:

.. code-block:: sh

    uv pip install django-cas-ng

Once you have the package installed you can hook it up to the Django
authentication system by modifying the :file:`settings.py` file:

.. code-block:: python

    # Add CAS backed, keep the Django one if you want to be able to sign in
    # even without LDAP for the admin account
    AUTHENTICATION_BACKENDS = (
        "django_cas_ng.backends.CASBackend",
        "weblate.accounts.auth.WeblateUserBackend",
    )

    # CAS server address
    CAS_SERVER_URL = "https://cas.example.net/cas/"

    # Add django_cas_ng somewhere in the list of INSTALLED_APPS
    INSTALLED_APPS = (..., "django_cas_ng")

Finally, a signal can be used to map the e-mail field to the user object. For
this to work you have to import the signal from the `django-cas-ng` package and
connect your code with this signal. Doing this in settings file can
cause problems, therefore it's suggested to put it:

- In your app config's :py:meth:`django:django.apps.AppConfig.ready` method
- In the project's :file:`urls.py` file (when no models exist)

.. code-block:: python

    from django_cas_ng.signals import cas_user_authenticated
    from django.dispatch import receiver


    @receiver(cas_user_authenticated)
    def update_user_email_address(sender, user=None, attributes=None, **kwargs):
        # If your CAS server does not always include the email attribute
        # you can wrap the next two lines of code in a try/catch block.
        user.email = attributes["email"]
        user.save()

.. _Django CAS NG: https://github.com/django-cas-ng/django-cas-ng

Configuring third party Django authentication
---------------------------------------------

Generally any Django authentication plugin should work with Weblate. Just
follow the instructions for the plugin, just remember to keep the Weblate user backend
installed.

.. seealso::

   * :ref:`ldap-auth`
   * :ref:`cas-auth`

Typically the installation will consist of adding an authentication backend to
:setting:`django:AUTHENTICATION_BACKENDS` and installing an authentication app (if
there is any) into :setting:`django:INSTALLED_APPS`:

.. code-block:: python

    AUTHENTICATION_BACKENDS = (
        # Add authentication backend here
        "weblate.accounts.auth.WeblateUserBackend",
    )

    INSTALLED_APPS += (
        # Install authentication app here
    )


.. _2fa:

Two-factor authentication
=========================

.. versionadded:: 5.7

.. hint::

   Two-factor authentication adds another layer of security to your account by requiring more than just a password to sign in.

Weblate supports the following second factors:

Security keys (WebAuthn)
   Both, Passkeys and security keys are supported.

   Passkeys validate your identity using touch, facial recognition, a device password, or a PIN as they include user verification.

   Security keys are WebAuthn credentials that can only be used as a second factor of authentication, and these only validate user presence.

   When signing in on a new computer or in a different browser, your passkey
   might not be available. Use a device where the passkey is available, or
   connect your registered security key. A verification error can mean that
   the request timed out, was canceled, or that the credential is unavailable;
   it does not identify the exact cause.

   You can also select another configured verification method on the sign-in
   page, such as :guilabel:`Use recovery codes`. If you cannot use any configured
   method, contact the site administrator for help.

Authenticator apps (TOTP)
   Authenticator apps and browser extensions like Aegis, Bitwarden, Google Authenticator,
   1Password, Authy, Microsoft Authenticator, etc. generate time-based one-time passwords
   that are used as a second factor to verify your identity when prompted
   during sign-in.

   Registration becomes active only after you verify a code from the app.
   Complete registration within 10 minutes of confirming your sign-in method;
   otherwise confirm it again and use the new QR code. Each registration can be
   completed only once. After registering, wait for the next code before using
   the app to sign in.

   Only one registration can be pending per account. Confirming your sign-in
   method in another browser session invalidates the pending QR code and starts
   a new registration.

   If you have more than one registered authenticator app, select the app
   you are using when entering its code during sign-in.

Recovery codes
   Recovery codes can be used to access your account if you lose access to your device and cannot receive two-factor authentication codes.

   Keep your recovery codes as safe as your password. We recommend saving them with a password manager such as Bitwarden, 1Password, Authy, or Keeper.

Each user can configure this in :ref:`profile-security` and second factor will
be required to sign in addition to the existing authentication method.

Before registering the first authenticator app or security key, confirm your
existing sign-in method. Enter your current password, including one verified
by a configured Django authentication backend such as LDAP, or sign in again
through an already connected provider. If neither method is available, contact
an administrator to recover access. Registering a new factor does not count as a
recent second-factor verification for other sensitive actions, such as creating
a project token; complete a separate second-factor challenge for those actions.

.. _sensitive-action-verification:

Viewing the personal API key and changing credentials, access permissions, or
account status requires credential verification from the last 10 minutes in a
browser session. This includes managing project members and tokens, teams,
roles, user accounts, project and component visibility, and moves between
projects. The check also applies to corresponding operations in Django
administration and requests authenticated with a browser session in the API.
Opening a :ref:`translation service installation <machine-translation-setup>`
or changing its exclusions also requires recent verification.

Weblate also verifies your identity before showing SSH private keys, backup
passphrases, GitHub App credentials, or full settings for webhook, CDN, and
Fedora Messaging add-ons.
Changing SSH host trust, managing site backups, registering or removing GitHub
Apps, disconnecting installations, and installing, configuring, or removing
those add-ons require verification. Downloading project backups and exporting
personal data also require verification.

Weblate prompts for a second factor when one is configured. Otherwise, enter your current password,
verify through a configured Django authentication backend, or sign in again through
an already connected provider. Weblate holds supported form submissions for
up to ten minutes and completes them automatically after successful
verification. This includes uploads on the leaked-password report page.
Some actions require another submission after verification, including Django
administration forms and personal data exports. If verification expires
during GitHub App registration, start the registration again.

Account deletion still requires confirmation through a link sent to your
e-mail address. API token requests continue to use token authentication.

This can be enforced for users at the project (see :ref:`project-enforced_2fa`)
or team level. In site-wide deployments, this can also be used to enforce
two-factor authentication for all users by enabling it on the default
:guilabel:`Users` team, which is assigned automatically to new users by
:ref:`automatic team assignment <autoteam>`.

The permissions of a team with enforced two-factor authentication won't be applied to users who do not have it configured.
