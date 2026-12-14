.. index::
    single: REST
    single: API

.. _api:

Weblate's REST API
==================

The API is accessible on the ``/api/`` URL and it is based on
`Django REST framework <https://www.django-rest-framework.org/>`_.
You can use it directly or by :ref:`wlc`.
See :doc:`devel/libraries` for official tools and community-maintained integrations.

The OpenAPI 3.1 schema is available at ``/api/schema/``. Browse the endpoints
and request fields at ``/api/docs/``. Data endpoints no longer provide HTML
forms or support ``?format=api``.

.. _api-generic:

Authentication and generic parameters
+++++++++++++++++++++++++++++++++++++

The read-only API is available without authentication unless
:setting:`REQUIRE_LOGIN` is turned on. Unauthenticated requests are heavily
throttled (by default to 100 requests per day), so it is recommended to use
authentication.

The authentication uses a token, which you can get in your profile. Use it in
the ``Authorization`` header with the ``Token`` or ``Bearer`` scheme.
Unsupported schemes, such as ``Basic``, return :http:statuscode:`401`, even
for public endpoints or when you are signed in using a browser session.

Requests authenticated by a browser session need :ref:`recent identity
verification <sensitive-action-verification>` for sensitive operations.
Verify your identity in Weblate before retrying a request denied for this
reason. Add-on lists omit private webhook, CDN, and Fedora Messaging
configuration fields until the browser session has been verified.

.. http:any:: /

    Generic request behaviour for the API, the headers, status codes and
    parameters here apply to all endpoints as well.

    :query format: Response format (overrides :http:header:`Accept`).
                   The default formats are ``json`` and ``csv``. Individual
                   endpoints may provide additional formats.
    :query page: Page number for endpoints that use numbered pages. See :ref:`api-pagination`.
    :query page_size: Return the given number of items per request.
                      The default is 50 and the maximum is 1000.
                      For the `units` endpoints the default is 100 with
                      a maximum of 10000. The default value is also
                      configurable using the `PAGE_SIZE` setting.
    :reqheader Accept: the response content type depends on
                       :http:header:`Accept` header
    :reqheader Authorization: optional token to authenticate as
                              ``Authorization: Token YOUR-TOKEN``
    :resheader Content-Type: this depends on :http:header:`Accept`
                             header of request
    :resheader Allow: list of allowed HTTP methods on object
    :>json string detail: verbose description of the result (for HTTP status codes other than :http:statuscode:`200`)
    :>json int count: total item count, when provided
    :>json string next: next page URL for object lists
    :>json string previous: previous page URL for object lists
    :>json array results: results for object lists
    :>json string url: URL to access this resource using the API
    :>json string web_url: URL to access this resource using web browser
    :status 200: when request was correctly handled
    :status 201: when a new object was created successfully
    :status 204: when an object was deleted successfully
    :status 400: when form parameters are missing
    :status 401: when authentication credentials are invalid or the authentication scheme is unsupported
    :status 403: when access is denied
    :status 429: when throttling is in place

.. _api-pagination:

Navigating paginated results
~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Read the items from ``results`` and request the URL in ``next`` until its value
is ``null``. Use ``previous`` the same way to go back. Follow these URLs as
returned, including their query parameters.

Weblate plans to switch paginated lists to cursor pagination in 2027.1.
Clients must handle responses that omit ``count``. Avoid calculating the last
page or constructing URLs to jump to an arbitrary page number.

.. _api-background-operations:

Migrating to background operations
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Weblate 2027.1 will switch the following operations to background tasks.
In 2026.12, opt in with ``background=true`` and update clients to handle
:http:statuscode:`202` before upgrading.

* For repository operations on projects, components, and translations, send
  ``background`` in the request body. See :http:post:`/api/projects/(string:project)/repository/`.
* For automatic translation and for creating a translation in a component,
  send ``background`` in the request body.
* For translation file uploads (POST or PUT), send a multipart ``background``
  field or use the query parameter with raw uploads.
* For translation, component, and category deletion, use the query parameter
  ``?background=true``. Component and category deletion already run in the
  background and return ``204 No Content`` by default, even while deletion
  is pending. Translation deletion finishes before returning by default.
  Poll the returned task URL after a ``202 Accepted`` response.
  With eager task execution, deletion finishes immediately and returns
  ``204 No Content`` with no task URL.

A queued response includes ``task_url``. Poll that URL with the same credentials
until ``completed`` is true, then inspect ``result`` for the operation's outcome.
For example, a client creating a translation can handle both the queued
response and the immediate response from an installation using eager tasks:

.. code-block:: python

    import time

    response = session.post(
        component["translations_url"], json={"language_code": "cs", "background": True}
    )
    response.raise_for_status()
    if response.status_code == 202:
        task_url = response.json()["task_url"]
        while True:
            status = session.get(task_url)
            status.raise_for_status()
            task = status.json()
            if task["completed"]:
                break
            time.sleep(1)
        result = task["result"]
        if not isinstance(result, dict) or "url" not in result:
            raise RuntimeError(result)
        translation_url = result["url"]
    else:
        translation_url = response.json()["data"]["url"]

Successful deletion tasks return ``null``. Repository operations return a
``result`` flag, automatic translation reports ``errors``, and file uploads
return import counts or an error detail. See :ref:`api-tasks`.

.. _api-tokens:

Authentication tokens
~~~~~~~~~~~~~~~~~~~~~

.. versionchanged:: 4.10

   Project scoped tokens were introduced in the 4.10 release.

.. versionchanged:: 2026.12

   Site-wide API tokens were introduced in the 2026.12 release.

Each user has a personal access token which can be obtained in the user
profile. Newly generated user tokens have the ``wlu_`` prefix.

It is possible to create project scoped tokens for API access to given project
only. These tokens can be identified by the ``wlp_`` prefix.

Site administrators can create site-wide tokens in the management interface.
These tokens have the ``wls_`` prefix, must belong to at least one site-wide
team, and are unavailable on Hosted Weblate. For metrics-only monitoring, assign
the token to a site-wide team with no roles.

.. seealso::

   * :doc:`/user/profile`
   * :ref:`project-api`
   * :ref:`site-api-tokens`
   * :ref:`acl`

Authentication examples
~~~~~~~~~~~~~~~~~~~~~~~

**Example request:**

.. code-block:: http

      GET /api/ HTTP/1.1
      Host: example.com
      Accept: application/json, text/javascript
      Authorization: Token YOUR-TOKEN

**Example response:**

.. code-block:: http

    HTTP/1.0 200 OK
    Date: Fri, 25 Mar 2016 09:46:12 GMT
    Server: WSGIServer/0.1 Python/2.7.11+
    Vary: Accept, Accept-Language, Cookie
    X-Frame-Options: SAMEORIGIN
    Content-Type: application/json
    Content-Language: en
    Allow: GET, HEAD, OPTIONS

    {
        "projects":"http://example.com/api/projects/",
        "components":"http://example.com/api/components/",
        "translations":"http://example.com/api/translations/",
        "languages":"http://example.com/api/languages/"
    }

**CURL example:**

.. code-block:: sh

    curl \
        -H "Authorization: Token TOKEN" \
        https://example.com/api/

Passing Parameters Examples
~~~~~~~~~~~~~~~~~~~~~~~~~~~

For the :http:method:`POST` method the parameters can be specified either as
form submission (:mimetype:`application/x-www-form-urlencoded`) or as JSON
(:mimetype:`application/json`).

**Form request example:**

.. sourcecode:: http

    POST /api/projects/hello/repository/ HTTP/1.1
    Host: example.com
    Accept: application/json
    Content-Type: application/x-www-form-urlencoded
    Authorization: Token TOKEN

    operation=pull

**JSON request example:**

.. sourcecode:: http

    POST /api/projects/hello/repository/ HTTP/1.1
    Host: example.com
    Accept: application/json
    Content-Type: application/json
    Authorization: Token TOKEN
    Content-Length: 20

    {"operation":"pull"}

**CURL example:**

.. code-block:: sh

    curl \
        -d operation=pull \
        -H "Authorization: Token TOKEN" \
        http://example.com/api/components/hello/weblate/repository/

**CURL JSON example:**

.. code-block:: sh

    curl \
        --data-binary '{"operation":"pull"}' \
        -H "Content-Type: application/json" \
        -H "Authorization: Token TOKEN" \
        http://example.com/api/components/hello/weblate/repository/

.. _api-category:

Components and categories
~~~~~~~~~~~~~~~~~~~~~~~~~

To access a component which is nested inside a :ref:`category`, you need to URL
encode the category name into a component name separated with a slash. For
example ``usage`` placed in a ``docs`` category needs to be used as
``docs%252Fusage``. Full URL in this case would be for example
``https://example.com/api/components/hello/docs%252Fusage/repository/``.

.. _api-rate:

API rate limiting
~~~~~~~~~~~~~~~~~

The API requests are rate limited; the default configuration limits it to 100
requests per day for anonymous users and 5000 requests per hour for authenticated
users.

Configure the default limits in :file:`settings.py` using
:setting:`API_RATELIMIT_ANON` and :setting:`API_RATELIMIT_USER`.

In the Docker container this can be configured using
:envvar:`WEBLATE_API_RATELIMIT_ANON` and :envvar:`WEBLATE_API_RATELIMIT_USER`.

Use :setting:`API_RATELIMIT_USER_OVERRIDES` to give an automation account a
different limit. Use :setting:`API_RATELIMIT_IP_OVERRIDES` for individual IP
addresses or networks, including anonymous CI clients:

.. code-block:: python

    API_RATELIMIT_USER_OVERRIDES = {"automation": "20000/hour"}
    API_RATELIMIT_IP_OVERRIDES = {
        "192.0.2.42": None,
        "198.51.100.0/24": "10000/hour",
        "2001:db8::/48": "10000/hour",
    }

An explicit username override takes precedence over IP rules. Otherwise, the
most specific matching network applies; an individual address is equivalent to
a single-address network. A value of ``None`` exempts matching requests from API
rate limits, including the anonymous limit. Authentication and permissions still
apply: an exemption does not grant access to private projects or write operations.

Limits are counted per authenticated user, or per client IP for anonymous
requests. Clients within a network do not share a single budget. Each override
rule and rate has a separate budget, so changing a rule or rate starts a new
budget. Requests without an override use the default limits.

IP rules use the client address resolved by Weblate. Behind a reverse proxy,
configure :setting:`IP_BEHIND_REVERSE_PROXY`, :setting:`IP_PROXY_HEADER`, and
:setting:`IP_PROXY_OFFSET` correctly. The trusted proxy must supply the client
address, and untrusted clients must not be able to bypass it. Exempting a shared
proxy address can exempt all clients using that proxy.

In Docker, configure the equivalent JSON mappings using
:envvar:`WEBLATE_API_RATELIMIT_USER_OVERRIDES` and
:envvar:`WEBLATE_API_RATELIMIT_IP_OVERRIDES`. Use JSON ``null`` for exemptions.

The status of rate limiting is reported in following headers:

+---------------------------+------------------------------------------------------+
| ``X-RateLimit-Limit``     | Allowed number of requests to perform                |
+---------------------------+------------------------------------------------------+
| ``X-RateLimit-Remaining`` | Remaining number of requests to perform              |
+---------------------------+------------------------------------------------------+
| ``X-RateLimit-Reset``     | Number of seconds until the rate-limit window resets |
+---------------------------+------------------------------------------------------+

Requests exempt from rate limiting do not include these headers.

.. versionchanged:: 4.1

    Added ratelimiting status headers.

.. seealso::

   * :ref:`rate-limit`
   * :ref:`user-rate`
   * :envvar:`WEBLATE_API_RATELIMIT_ANON`
   * :envvar:`WEBLATE_API_RATELIMIT_USER`

.. _api-errors:

Error responses
~~~~~~~~~~~~~~~

.. versionchanged:: 5.10

   Error responses were endpoint specific before this release.

Weblate error responses are formatted based on :doc:`drf-standardized-error:error_response`.


API Entry Point
+++++++++++++++

.. http:get:: /api/

    Returns a map of resource names to their list URLs. The keys depend on
    which resources provide list endpoints.

    **Example request:**

    .. code-block:: http

          GET /api/ HTTP/1.1
          Host: example.com
          Accept: application/json
          Authorization: Token YOUR-TOKEN

    **Example response:**

    .. code-block:: http

        HTTP/1.1 200 OK
        Content-Type: application/json

        {
            "projects":"http://example.com/api/projects/",
            "components":"http://example.com/api/components/",
            "translations":"http://example.com/api/translations/",
            "languages":"http://example.com/api/languages/"
        }

.. _api-users:

Users
+++++

.. versionadded:: 4.0

.. http:get:: /api/users/

    Returns no results to unauthenticated users. Authenticated users without the
    global ``user.view`` or ``user.edit`` permission see only their own basic
    details when listing without a username filter. They can search for other
    users by supplying a username prefix of at least two characters after
    trimming surrounding whitespace; these searches return the user ID,
    username, and full name of matching non-bot users. Users with either
    permission can list all users and receive detailed information.

    Without ``user.browse``, discovery requires a resource-bounded ``q`` query
    or accessible ``unit`` context. Generic filters cannot expand that scope.
    Scoped REST discovery does not require ``user.search`` or ``user.profile``.
    Self and administrative access remain available. See :doc:`admin/privacy`.

    :query string q: User search query, such as ``contributes:project`` or ``contributes:project/component``. Every matching Boolean branch must have a positive resource scope in restricted directory modes.
    :query int unit: Rank contributors to this string first. Requires contributor identity access to the string, independently of directory privileges. In restricted directory modes, results are limited to contributors to its translation.
    :query string username: Username prefix to search for. At least two characters after trimming surrounding whitespace are required for users without the global ``user.view`` or ``user.edit`` permission.
    :query int id: User ID to search for
    :query string email: Email to search for (case-insensitive, exact match). Requires ``user.view`` or ``user.edit`` permission; the parameter is ignored for unprivileged users.

    Username searches by users without the global ``user.view`` or ``user.edit``
    permission exclude bot accounts other than the caller's own account.
    This restriction does not apply to direct lookups by exact username;
    bot accounts follow the profile access rules at
    :http:get:`/api/users/(str:username)/`.

    .. seealso::

        Users object attributes are documented at :http:get:`/api/users/(str:username)/`.

.. http:post:: /api/users/

    Creates a new user.

    Requires the global ``user.edit`` permission. See
    :ref:`access-control` for the user management permission model.

    :param username: Username
    :type username: string
    :param full_name: User full name
    :type full_name: string
    :param email: User email
    :type email: string
    :param is_superuser: Is user superuser? (optional)
    :type is_superuser: boolean
    :param is_active: Is user active? (optional)
    :type is_active: boolean
    :param is_bot: Is user bot? (optional) (used for project scoped tokens)
    :type is_bot: boolean

.. http:get:: /api/users/(str:username)/

    Access follows the global ``user.profile`` permission. Restricted profiles
    return HTTP 404; self access and global administrative access are retained.

    Returns information about users.

    :param username: User's username
    :type username: string
    :>json string username: username of a user
    :>json string full_name: full name of a user
    :>json string email: email of a user
    :>json boolean is_superuser: whether the user is a super user
    :>json boolean is_active: whether the user is active
    :>json boolean is_bot: whether the user is bot (used for project scoped tokens)
    :>json string date_joined: date the user is created
    :>json string last_login: date the user last signed in
    :>json array groups: link to associated groups; see :http:get:`/api/groups/(int:id)/`
    :>json object profile: user profile preferences; see :ref:`api-user-profile`. Returned only with the ``user.view`` or ``user.edit`` permission.

    **Example JSON data:**

    .. code-block:: json

        {
            "email": "user@example.com",
            "full_name": "Example User",
            "username": "exampleusername",
            "groups": [
                "http://example.com/api/groups/2/",
                "http://example.com/api/groups/3/"
            ],
            "profile": {
                "language": "en",
                "languages": [
                    "http://example.com/api/languages/cs/"
                ],
                "secondary_languages": [],
                "translated": 42,
                "suggested": 3,
                "uploaded": 1,
                "commented": 5,
                "theme": "auto",
                "hide_completed": false,
                "secondary_in_zen": true,
                "hide_source_secondary": false,
                "wide_tables": false,
                "listing_columns": ["untranslated", "untranslated_words", "untranslated_chars", "nottranslated", "checks", "suggestions", "comments"],
                "editor_link": "",
                "translate_mode": 0,
                "zen_mode": 0,
                "special_chars": "",
                "nearby_strings": 10,
                "auto_watch": true,
                "contribute_personal_tm": true,
                "dashboard_view": 1,
                "dashboard_component_list": null,
                "watched": [],
                "website": "https://example.com/",
                "contact": "",
                "liberapay": "",
                "fediverse": "",
                "codesite": "",
                "github": "",
                "twitter": "",
                "linkedin": "",
                "location": "",
                "company": "",
                "public_email": "",
                "commit_email": "",
                "commit_name": 0,
                "last_2fa": ""
            },
            "is_superuser": true,
            "is_active": true,
            "is_bot": false,
            "date_joined": "2020-03-29T18:42:42.617681Z",
            "url": "http://example.com/api/users/exampleusername/",
            "contributions_url": "http://example.com/api/users/exampleusername/contributions/",
            "statistics_url": "http://example.com/api/users/exampleusername/statistics/"
        }

.. http:put:: /api/users/(str:username)/

    Changes the user parameters.

    The permission and field restrictions are the same as for
    :http:patch:`/api/users/(str:username)/`.

    :param username: User's username
    :type username: string
    :>json string username: username of a user
    :>json string full_name: full name of a user
    :>json string email: email of a user
    :>json boolean is_superuser: whether the user is a super user
    :>json boolean is_active: whether the user is active
    :>json boolean is_bot: whether the user is bot (used for project scoped tokens)
    :>json string date_joined: date the user is created
    :>json object profile: updated profile preferences when included in the request; see :ref:`api-user-profile`

.. http:patch:: /api/users/(str:username)/

    Changes the user parameters.

    Requires the global ``user.edit`` permission unless a human user is updating
    their own account or profile fields. Bot accounts cannot edit themselves,
    even with ``user.edit``. The ``username``, ``email``, and ``is_bot`` fields
    of generated API token accounts are read-only. See :ref:`access-control`
    for the user management permission model.

    :param username: User's username
    :type username: string
    :>json string username: username of a user
    :>json string full_name: full name of a user
    :>json string email: email of a user
    :>json boolean is_superuser: whether the user is a super user
    :>json boolean is_active: whether the user is active
    :>json boolean is_bot: whether the user is bot (used for project scoped tokens)
    :>json string date_joined: date the user is created
    :>json object profile: updated profile preferences when included in the request; see :ref:`api-user-profile`

.. http:delete:: /api/users/(str:username)/

    Deletes all user information and marks the user inactive.

    Requires the global ``user.edit`` permission. Bot accounts cannot delete
    themselves. See
    :ref:`access-control` for the user management permission model.

    :param username: User's username
    :type username: string

.. http:post:: /api/users/(str:username)/groups/

    Associate groups with a user.

    Bot accounts cannot change their own team memberships.

    Requires the global ``user.edit`` permission. See
    :ref:`access-control` for the user management permission model.
    This permission authorizes membership changes for every team, including
    project and workspace teams; no separate permission over the target team is
    required.

    :param username: User's username
    :type username: string
    :form string group_id: The unique group ID

.. http:delete:: /api/users/(str:username)/groups/

    .. versionadded:: 4.13.1

    Remove user from a group.

    Bot accounts cannot change their own team memberships.

    Requires the global ``user.edit`` permission. See
    :ref:`access-control` for the user management permission model.
    This permission authorizes membership changes for every team, including
    project and workspace teams; no separate permission over the target team is
    required.

    :param username: User's username
    :type username: string
    :form string group_id: The unique group ID

.. http:get:: /api/users/(str:username)/statistics/

    List statistics of a user.

    :param username: User's username
    :type username: string
    :>json int translated: Number of translations by user
    :>json int suggested: Number of suggestions by user
    :>json int uploaded: Number of uploads by user
    :>json int commented: Number of comments by user
    :>json int languages: Number of languages user can translate

.. http:get:: /api/users/(str:username)/contributions/

    List translations with contributions from a user.

    :param username: User's username
    :type username: string
    :>json array results: translations on this page; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/`

.. http:get:: /api/users/(str:username)/notifications/

    List subscriptions of a user.

    :param username: User's username
    :type username: string
    :>json string project: Link to the project, or ``null`` for other scopes
    :>json string component: Link to the component, or ``null`` for other scopes

.. http:post:: /api/users/(str:username)/notifications/

    Associate subscriptions with a user.

    Bot accounts cannot create, edit, or delete their own subscriptions.

    :param username: User's username
    :type username: string
    :<json string notification: Name of notification registered
    :<json int scope: Scope of notification from the available choices
    :<json int frequency: Frequency choices for notifications

.. http:get:: /api/users/(str:username)/notifications/(int:subscription_id)/

    Get a subscription associated with a user.

    :param username: User's username
    :type username: string
    :param subscription_id: ID of notification registered
    :type subscription_id: int
    :>json string project: Link to the project, or ``null`` for other scopes
    :>json string component: Link to the component, or ``null`` for other scopes

.. http:put:: /api/users/(str:username)/notifications/(int:subscription_id)/

    Edit a subscription associated with a user.

    :param username: User's username
    :type username: string
    :param subscription_id: ID of notification registered
    :type subscription_id: int
    :<json string notification: Name of notification registered
    :<json int scope: Scope of notification from the available choices
    :<json int frequency: Frequency choices for notifications

.. http:patch:: /api/users/(str:username)/notifications/(int:subscription_id)/

    Edit a subscription associated with a user.

    :param username: User's username
    :type username: string
    :param subscription_id: ID of notification registered
    :type subscription_id: int
    :<json string notification: Name of notification registered
    :<json int scope: Scope of notification from the available choices
    :<json int frequency: Frequency choices for notifications

.. http:delete:: /api/users/(str:username)/notifications/(int:subscription_id)/

    Delete a subscription associated with a user.

    :param username: User's username
    :type username: string
    :param subscription_id: Name of notification registered
    :param subscription_id: int

.. _api-user-profile:

User profile
++++++++++++

.. versionadded:: 2026.8

The user API exposes profile preferences in a nested ``profile`` object. The
object is returned on :http:get:`/api/users/(str:username)/` only for callers
with the ``user.view`` or ``user.edit`` permission. Human users without those
permissions can still update their own profile through
:http:patch:`/api/users/(str:username)/`; the response then includes the updated
``profile`` object.

Profile fields mirror the settings described in :ref:`user-profile`.


Groups
++++++

.. versionadded:: 4.0

Changing a site-wide group's access scope requires the global ``group.edit``
permission. This trusted administrative permission is not limited by the
caller's project access: project and component association endpoints can grant
team members access to private projects the caller cannot access directly. See
:ref:`site-wide-team-management` for the permission model and narrower
delegation options.

.. http:get:: /api/groups/

    Returns a list of groups if you have permissions to see manage groups. If not, then you get to see
    only the groups the user is a part of.

    .. seealso::

        Group object attributes are documented at :http:get:`/api/groups/(int:id)/`.

.. http:post:: /api/groups/

    Creates a new group.

    :param name: Group name
    :type name: string
    :param project_selection: Group of project selection from given options
    :type project_selection: int
    :param language_selection: Group of languages selected from given options
    :type language_selection: int
    :param defining_project: link to the defining project, used for :ref:`manage-acl`; see :http:get:`/api/projects/(string:project)/`
    :type defining_project: str

.. http:get:: /api/groups/(int:id)/

    Returns information about the group.

    :param id: Group's ID
    :type id: int
    :>json string name: name of a group
    :>json int project_selection: integer corresponding to group of projects
    :>json int language_selection: integer corresponding to group of languages
    :>json array roles: link to associated roles; see :http:get:`/api/roles/(int:id)/`
    :>json array projects: link to associated projects; see :http:get:`/api/projects/(string:project)/`
    :>json array components: link to associated components; see :http:get:`/api/components/(string:project)/(string:component)/`
    :>json array componentlists: link to associated componentlist; see :http:get:`/api/component-lists/(str:slug)/`
    :>json str defining_project: link to the defining project, used for :ref:`manage-acl`; see :http:get:`/api/projects/(string:project)/`
    :>json array admins: link to associated administrators; see :http:get:`/api/users/(str:username)/`

    **Example JSON data:**

    .. code-block:: json

        {
            "name": "Guests",
            "defining_project": null,
            "project_selection": 3,
            "language_selection": 1,
            "url": "http://example.com/api/groups/1/",
            "roles": [
                "http://example.com/api/roles/1/",
                "http://example.com/api/roles/2/"
            ],
            "languages": [
                "http://example.com/api/languages/en/",
                "http://example.com/api/languages/cs/",
            ],
            "projects": [
                "http://example.com/api/projects/demo1/",
                "http://example.com/api/projects/demo/"
            ],
            "componentlist": "http://example.com/api/component-lists/new/",
            "components": [
                "http://example.com/api/components/demo/weblate/"
            ],
            "admins": [
                "http://example.com/api/users/exampleusername/"
            ]
        }

.. http:put:: /api/groups/(int:id)/

    Changes the group parameters.

    :param id: Group's ID
    :type id: int
    :>json string name: name of a group
    :>json int project_selection: integer corresponding to group of projects
    :>json int language_selection: integer corresponding to group of languages

.. http:patch:: /api/groups/(int:id)/

    Changes the group parameters.

    :param id: Group's ID
    :type id: int
    :>json string name: name of a group
    :>json int project_selection: integer corresponding to group of projects
    :>json int language_selection: integer corresponding to group of languages

.. http:delete:: /api/groups/(int:id)/

    Deletes the group.

    :param id: Group's ID
    :type id: int

.. http:post:: /api/groups/(int:id)/roles/

    Associate roles with a group.

    :param id: Group's ID
    :type id: int
    :form string role_id: The unique role ID

.. http:delete:: /api/groups/(int:id)/roles/(int:role_id)

    Delete role from a group.

    :param id: Group's ID
    :type id: int
    :param role_id: The unique role ID
    :type role_id: int

.. http:post:: /api/groups/(int:id)/components/

    Associate components with a group.

    :param id: Group's ID
    :type id: int
    :form string component_id: The unique component ID

.. http:delete:: /api/groups/(int:id)/components/(int:component_id)

    Delete component from a group.

    :param id: Group's ID
    :type id: int
    :param component_id: The unique component ID
    :type component_id: int

.. http:post:: /api/groups/(int:id)/projects/

    Associate projects with a group.

    :param id: Group's ID
    :type id: int
    :form string project_id: The unique project ID

.. http:delete:: /api/groups/(int:id)/projects/(int:project_id)

    Delete project from a group.

    :param id: Group's ID
    :type id: int
    :param project_id: The unique project ID
    :type project_id: int

.. http:post:: /api/groups/(int:id)/languages/

    Associate languages with a group.

    :param id: Group's ID
    :type id: int
    :form string language_code: The unique language code

.. http:delete:: /api/groups/(int:id)/languages/(string:language_code)

    Delete language from a group.

    :param id: Group's ID
    :type id: int
    :param language_code: The unique language code
    :type language_code: string

.. http:post:: /api/groups/(int:id)/componentlists/

    Associate componentlists with a group.

    :param id: Group's ID
    :type id: int
    :form string component_list_id: The unique componentlist ID

.. http:delete:: /api/groups/(int:id)/componentlists/(int:component_list_id)

    Delete componentlist from a group.

    :param id: Group's ID
    :type id: int
    :param component_list_id: The unique componentlist ID
    :type component_list_id: int

.. http:post:: /api/groups/(int:id)/admins/

    .. versionadded:: 5.5

    Add user to team admins.

    :param id: Group's ID
    :type id: int
    :form string user_id: The user's ID

.. http:delete:: /api/groups/(int:id)/admins/(int:user_id)

    .. versionadded:: 5.5

    Delete user from team admins.

    :param id: Group's ID
    :type id: int
    :param user_id: The user's ID
    :type user_id: integer



Roles
+++++

.. http:get:: /api/roles/

    Returns a list of all roles associated with user. If user is superuser, then list of all
    existing roles is returned.

    .. seealso::

        Roles object attributes are documented at :http:get:`/api/roles/(int:id)/`.

.. http:post:: /api/roles/

    Creates a new role.

    :param name: Role name
    :type name: string
    :param permissions: List of codenames of permissions
    :type permissions: array

.. http:get:: /api/roles/(int:id)/

    Returns information about the role.

    :param id: Role's ID
    :type id: int
    :>json string name: Role name
    :>json array permissions: list of codenames of permissions
    :>json boolean is_builtin: whether this is a built-in role (read-only)
    :>json boolean is_customized: whether a built-in role differs from current defaults (read-only)

    **Example JSON data:**

    .. code-block:: json

        {
            "name": "Access repository",
            "permissions": [
                "vcs.access",
                "vcs.view"
            ],
            "url": "http://example.com/api/roles/1/",
        }

.. http:put:: /api/roles/(int:id)/

    Changes the role parameters. Built-in role names cannot be changed.

    :param id: Role's ID
    :type id: int
    :>json string name: Role name
    :>json array permissions: list of codenames of permissions

.. http:patch:: /api/roles/(int:id)/

    Changes the role parameters. Built-in role names cannot be changed.

    When supplied, ``permissions`` replaces the role's complete permission set.
    Omit it to keep the existing permissions unchanged, or pass an empty list to
    remove all permissions.

    :param id: Role's ID
    :type id: int
    :>json string name: Role name
    :>json array permissions: list of codenames of permissions

.. http:delete:: /api/roles/(int:id)/

    Deletes a custom role. Built-in roles cannot be deleted.

    :param id: Role's ID
    :type id: int


.. http:post:: /api/roles/(int:id)/reset/

    Resets a built-in role to current upstream permission defaults and returns
    the updated role. Requires the same role-management permission as editing.
    Custom roles cannot be reset.

    :param id: Role's ID
    :type id: int


Languages
+++++++++

.. http:get:: /api/languages/

    Returns a list of all languages.

    .. seealso::

        Language object attributes are documented at :http:get:`/api/languages/(string:language)/`.

.. http:post:: /api/languages/

    Creates a new language.

    Requires the site-wide ``language.add`` permission.

    :param code: Language name
    :type code: string
    :param name: Language name
    :type name: string
    :param direction: Text direction
    :type direction: string
    :param population: Number of speakers
    :type population: int
    :param plural: Language plural formula and number
    :type plural: object

.. http:get:: /api/languages/(string:language)/

    Returns information about the language.

    :param language: Language code
    :type language: string
    :>json string code: Language code
    :>json string direction: Text direction
    :>json int population: Number of speakers
    :>json object plural: Object of language plural information
    :>json array aliases: Array of aliases for language

    **Example JSON data:**

    .. code-block:: json

        {
            "code": "en",
            "direction": "ltr",
            "name": "English",
            "population": 159034349015,
            "plural": {
                "id": 75,
                "source": 0,
                "number": 2,
                "formula": "n != 1",
                "type": 1
            },
            "aliases": [
                "english",
                "en_en",
                "base",
                "source",
                "eng"
            ],
            "url": "http://example.com/api/languages/en/",
            "web_url": "http://example.com/languages/en/",
            "statistics_url": "http://example.com/api/languages/en/statistics/"
        }

.. http:put:: /api/languages/(string:language)/

    Changes the language parameters.

    :param language: Language's code
    :type language: string
    :<json string name: Language name
    :<json string direction: Text direction
    :<json int population: Number of speakers

    The ``plural`` field can only be set when creating a language and is
    rejected on updates.

.. http:patch:: /api/languages/(string:language)/

    Changes the language parameters.

    :param language: Language's code
    :type language: string
    :<json string name: Language name
    :<json string direction: Text direction
    :<json int population: Number of speakers

    The ``plural`` field can only be set when creating a language and is
    rejected on updates.

.. http:delete:: /api/languages/(string:language)/

    Deletes the language.

    :param language: Language's code
    :type language: string
    :statuscode 400: The language is the last language of a team member or invitation language limit. Remove it from the limit or add another language first.

.. http:get:: /api/languages/(string:language)/statistics/

    Returns statistics for a language.

    :param language: Language code
    :type language: string

    .. seealso::

       Returned attributes are described in :ref:`api-statistics`.


Projects
++++++++

.. http:get:: /api/projects/

    Returns a list of all projects.

    .. seealso::

        Project object attributes are documented at :http:get:`/api/projects/(string:project)/`.

.. http:post:: /api/projects/

    Creates a new project.

    :param name: Project name
    :type name: string
    :param slug: Project slug
    :type slug: string
    :param web: Project website
    :type web: string
    :param workspace: Optional workspace UUID. Creating a project in a workspace
                       requires :guilabel:`Add projects to workspace` permission
                       for that workspace. When omitted, Weblate can use the
                       only eligible workspace. Creating a project without an
                       eligible workspace requires the site-wide
                       :guilabel:`Add new projects` permission. See
                       :ref:`workspace-project-creation`. A missing or inaccessible
                       workspace UUID returns HTTP 403.
    :type workspace: string
    :param access_control: :ref:`project-access_control`
    :type access_control: integer
    :param public_sharing: :ref:`project-public_sharing`
    :type public_sharing: boolean
    :param use_shared_tm: :ref:`project-use_shared_tm`
    :type use_shared_tm: boolean
    :param contribute_shared_tm: :ref:`project-contribute_shared_tm`
    :type contribute_shared_tm: boolean
    :param use_workspace_tm: :ref:`project-use-workspace-tm`
    :type use_workspace_tm: boolean
    :param contribute_workspace_tm: :ref:`project-contribute-workspace-tm`
    :type contribute_workspace_tm: boolean
    :param autoclean_tm: :ref:`project-autoclean_tm`
    :type autoclean_tm: boolean

    Omit ``access_control`` to use the configured default. Explicit non-default
    access control requires a superuser unless a billing plan determines the
    value. On Hosted Weblate, Custom access control is unavailable and each
    translation-memory contribution setting is forced to match its
    corresponding usage setting.

.. http:get:: /api/projects/(string:project)/

    Returns information about the project.

    :param project: Project URL slug
    :type project: string
    :>json string name: project name
    :>json string slug: project slug
    :>json string web: project website
    :>json string components_list_url: URL to components list; see :http:get:`/api/projects/(string:project)/components/`
    :>json string repository_url: URL to repository status; see :http:get:`/api/projects/(string:project)/repository/`
    :>json string changes_list_url: URL to changes list; see :http:get:`/api/projects/(string:project)/changes/`
    :>json string reports_url: URL to list or generate scoped reports; see :http:get:`/api/projects/(string:project)/reports/`
    :>json boolean translation_review: :ref:`project-translation_review`
    :>json boolean source_review: :ref:`project-source_review`
    :>json boolean enable_hooks: :ref:`project-enable_hooks`
    :>json integer branch_discovery_component: Component ID used as
                                               :ref:`project-branch_discovery_component`,
                                               or ``null`` when disabled
    :>json string branch_discovery_exclude: :ref:`project-branch_discovery_exclude`
    :>json string workspace: workspace UUID, or ``null`` when the project is not
                            assigned to a workspace
    :>json string instructions: :ref:`project-instructions`
    :>json string language_aliases: :ref:`project-language_aliases`
    :>json string license: :ref:`project-license`
    :>json array enforced_checks: Locally configured :ref:`enforced checks <component-enforced_checks>`.
    :>json boolean inherit_enforced_checks: Whether enforced checks are inherited from the workspace.
    :>json array effective_enforced_checks: Enforced checks currently applied to the project (read-only).
    :>json integer access_control: :ref:`project-access_control`
    :>json boolean public_sharing: :ref:`project-public_sharing`
    :>json boolean use_shared_tm: :ref:`project-use_shared_tm`
    :>json boolean contribute_shared_tm: :ref:`project-contribute_shared_tm`
    :>json boolean use_workspace_tm: :ref:`project-use-workspace-tm`
    :>json boolean contribute_workspace_tm: :ref:`project-contribute-workspace-tm`
    :>json boolean autoclean_tm: :ref:`project-autoclean_tm`
    :>json string announcements_url: URL to announcements; see :http:get:`/api/projects/(string:project)/announcements/`

    **Example JSON data:**

    .. code-block:: json

        {
            "name": "Hello",
            "slug": "hello",
            "url": "http://example.com/api/projects/hello/",
            "web": "https://weblate.org/",
            "web_url": "http://example.com/projects/hello/"
        }

.. http:get:: /api/projects/(string:project)/languages/(string:language)/workflow/

    Return project-language workflow settings. When no project override exists,
    return inherited site-wide workflow settings, or defaults when none exist,
    without creating an override. Reviews remain disabled when both project
    review settings are disabled. The language is identified by its code.
    Access to the project is required.

    :>json string language: Language code (read-only)
    :>json string source_language: Custom source language code, or null for the component source; see :ref:`workflow-source-language`
    :>json boolean translation_review: Enable translation review
    :>json boolean enable_suggestions: Enable suggestions
    :>json boolean restrict_direct_editing: Require suggestions instead of direct editing
    :>json boolean suggestion_voting: Enable voting on suggestions
    :>json integer suggestion_autoaccept: Number of votes required to accept suggestions, or 0 to disable

.. http:patch:: /api/projects/(string:project)/languages/(string:language)/workflow/

    Create or update a project-language workflow override. Requires permission
    to edit the project. Accepts the writable fields returned by
    :http:get:`/api/projects/(string:project)/languages/(string:language)/workflow/`.
    Omitted fields retain their values, including inherited workflow settings
    when creating an override. Enabling reviews requires source or translation
    reviews to be enabled on the project. Set ``source_language`` to null to use
    the component source. Source languages must exist in the project and must
    not form a dependency cycle. Changes reconcile affected units before the
    request completes.

.. http:delete:: /api/projects/(string:project)/languages/(string:language)/workflow/

    Remove the project-language workflow override, restoring inherited settings.
    Requires permission to edit the project. Returns HTTP 204, including when
    no override exists.

    All three methods return HTTP 409 if legacy data contains multiple workflow
    overrides for the same project and language. Resolve the duplicate settings
    before using this endpoint; the API does not choose or delete them implicitly.

.. http:patch:: /api/projects/(string:project)/

    .. versionadded:: 4.3

    Edit a project by a :http:method:`PATCH` request.

    The ``project`` value is the project slug. To avoid using a wrong
    identifier, use the project ``url`` returned by :http:get:`/api/projects/`
    or :http:get:`/api/projects/(string:project)/`.

    The request body accepts project fields such as ``instructions``,
    ``license``, ``access_control``, and translation-memory settings.

    **Example JSON data:**

    .. code-block:: json

        {
            "instructions": "Translate consistently.",
            "license": "MIT",
            "use_shared_tm": true,
            "access_control": 100
        }

    Changing ``access_control`` or ``public_sharing`` requires permission to
    manage project access.
    Making a project publicly accessible can require licenses on its components
    when :setting:`LICENSE_REQUIRED` is enabled. On Hosted Weblate, Custom
    access control is unavailable and each translation-memory contribution
    setting is forced to match its corresponding usage setting.

    Changing ``workspace`` moves the project. Moving a project requires
    permission to edit the project and the :guilabel:`Edit workspace settings`
    permission for the source and target workspace. The target workspace also
    requires the :guilabel:`Add projects to workspace` permission. Moving a
    project out of a workspace also requires the site-wide :guilabel:`Add new
    projects` permission. See :ref:`workspace-project-creation`.

    :param project: Project URL slug
    :type project: string
    :param instructions: :ref:`project-instructions`
    :type instructions: string
    :param license: :ref:`project-license`
    :type license: string
    :param access_control: :ref:`project-access_control`
    :type access_control: integer
    :param public_sharing: :ref:`project-public_sharing`
    :type public_sharing: boolean
    :param use_shared_tm: :ref:`project-use_shared_tm`
    :type use_shared_tm: boolean
    :param contribute_shared_tm: :ref:`project-contribute_shared_tm`
    :type contribute_shared_tm: boolean
    :param use_workspace_tm: :ref:`project-use-workspace-tm`
    :type use_workspace_tm: boolean
    :param contribute_workspace_tm: :ref:`project-contribute-workspace-tm`
    :type contribute_workspace_tm: boolean
    :param autoclean_tm: :ref:`project-autoclean_tm`
    :type autoclean_tm: boolean
    :param branch_discovery_component: Component ID used as
                                       :ref:`project-branch_discovery_component`,
                                       or ``null`` to disable discovery
    :type branch_discovery_component: integer
    :param branch_discovery_exclude: :ref:`project-branch_discovery_exclude`
    :type branch_discovery_exclude: string
    :param workspace: Optional workspace UUID, or ``null`` to move the project
                       out of a workspace. A missing or inaccessible
                       destination workspace UUID returns HTTP 403.
    :type workspace: string

.. http:put:: /api/projects/(string:project)/

    .. versionadded:: 4.3

    Edit a project by a :http:method:`PUT` request.

    Changing ``workspace`` follows the same permission checks as
    :http:patch:`/api/projects/(string:project)/`.

    :param project: Project URL slug
    :type project: string
    :param instructions: :ref:`project-instructions`
    :type instructions: string
    :param license: :ref:`project-license`
    :type license: string
    :param access_control: :ref:`project-access_control`
    :type access_control: integer
    :param public_sharing: :ref:`project-public_sharing`
    :type public_sharing: boolean
    :param use_shared_tm: :ref:`project-use_shared_tm`
    :type use_shared_tm: boolean
    :param contribute_shared_tm: :ref:`project-contribute_shared_tm`
    :type contribute_shared_tm: boolean
    :param use_workspace_tm: :ref:`project-use-workspace-tm`
    :type use_workspace_tm: boolean
    :param contribute_workspace_tm: :ref:`project-contribute-workspace-tm`
    :type contribute_workspace_tm: boolean
    :param autoclean_tm: :ref:`project-autoclean_tm`
    :type autoclean_tm: boolean
    :param branch_discovery_component: Component ID used as
                                       :ref:`project-branch_discovery_component`,
                                       or ``null`` to disable discovery
    :type branch_discovery_component: integer
    :param branch_discovery_exclude: :ref:`project-branch_discovery_exclude`
    :type branch_discovery_exclude: string

.. http:delete:: /api/projects/(string:project)/

    Deletes a project.

    :param project: Project URL slug
    :type project: string

.. http:get:: /api/projects/(string:project)/changes/

    Returns a list of project changes. This is essentially a project scoped
    :http:get:`/api/changes/` accepting same params.

    :param project: Project URL slug
    :type project: string
    :>json array results: array of component objects; see :http:get:`/api/changes/(int:id)/`

.. http:get:: /api/projects/(string:project)/file/

    .. versionadded:: 5.5

    Downloads translations associated with the project as an archive file using the requested format and language. The archive includes only translations for which the user has download permission. Component restrictions and language limits are evaluated for each translation.

    :param project: Project URL slug
    :type project: string

    :query string format: The archive format to use; If not specified, defaults to ``zip``; Supported formats: ``zip`` and ``zip:CONVERSION`` where ``CONVERSION`` is one of converters listed at :ref:`download`.
    :query string language_code: The language code to download; If not specified, all languages are included.

.. http:get:: /api/projects/(string:project)/repository/

    Returns information about the VCS repository status. This endpoint contains
    only an overall summary for all repositories for the project. To get more detailed
    status use :http:get:`/api/components/(string:project)/(string:component)/repository/`.

    Repository status includes repositories where the user has a VCS permission
    on the component owning that repository. Repositories whose owners do not
    grant this permission are omitted and reported separately.

    :param project: Project URL slug
    :type project: string
    :>json boolean needs_commit: whether there are any pending changes to commit
    :>json boolean needs_merge: whether there are any upstream changes to merge
    :>json boolean needs_push: whether there are any local changes to push
    :>json array included_components: full paths of project components included in the status
    :>json array skipped_components: full paths of project components omitted from the status
    :>json array permission_blockers: full paths of components preventing access to omitted repositories

    **Example JSON data:**

    .. code-block:: json

        {
            "included_components": ["hello/app"],
            "needs_commit": true,
            "needs_merge": false,
            "needs_push": true,
            "permission_blockers": ["shared/glossary"],
            "skipped_components": ["hello/glossary"]
        }


.. http:post:: /api/projects/(string:project)/repository/

    Performs given operation on the VCS repository.

    Repository operations process repositories where the user has the requested
    VCS permission on the component owning that repository. Repositories
    whose owners do not grant this permission are skipped. The request is
    denied when no repository is eligible for the operation.

    :param project: Project URL slug
    :type project: string
    :<json string operation: Operation to perform: one of ``push``, ``pull``, ``commit``, ``reset``, ``cleanup``, ``file-sync``, ``file-scan``
    :<json boolean background: Schedule the operation as a background task instead of waiting for it to finish. Defaults to ``false``.
    :>json boolean result: result of a synchronous operation
    :>json array included_components: full paths of project components included in the operation
    :>json array skipped_components: full paths of project components omitted from the operation
    :>json array permission_blockers: full paths of components preventing access to omitted repositories
    :>json string detail: Status of a background operation
    :>json string task_url: URL for tracking a background operation; see :http:get:`/api/tasks/(str:uuid)/`

    With ``background`` set to ``true``, the endpoint returns ``202 Accepted``.
    Repeating an identical queued operation returns the existing task URL. A
    conflicting operation returns ``423 Locked`` and the active task URL when
    available. Eligible project repositories are processed sequentially in one
    task.

    **CURL example:**

    .. code-block:: sh

        curl \
            -d operation=pull \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/projects/hello/repository/

    **JSON request example:**

    .. sourcecode:: http

        POST /api/projects/hello/repository/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {"operation":"pull"}

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 200 OK
        Date: Tue, 12 Apr 2016 09:32:50 GMT
        Server: WSGIServer/0.1 Python/2.7.11+
        Vary: Accept, Accept-Language, Cookie
        X-Frame-Options: SAMEORIGIN
        Content-Type: application/json
        Content-Language: en
        Allow: GET, POST, HEAD, OPTIONS

        {
            "included_components": ["hello/app"],
            "permission_blockers": ["shared/glossary"],
            "result": true,
            "skipped_components": ["hello/glossary"]
        }

    **Background JSON request example:**

    .. sourcecode:: http

        POST /api/projects/hello/repository/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN

        {"operation":"pull","background":true}

    **Background JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 202 Accepted
        Content-Type: application/json

        {
            "detail": "Repository operation has been queued.",
            "included_components": ["hello/app"],
            "permission_blockers": ["shared/glossary"],
            "skipped_components": ["hello/glossary"],
            "task_url": "https://example.com/api/tasks/01234567-89ab-cdef-0123-456789abcdef/"
        }


.. http:get:: /api/projects/(string:project)/components/

    Returns a list of translation components in the given project.

    :param project: Project URL slug
    :type project: string
    :>json array results: array of component objects; see :http:get:`/api/components/(string:project)/(string:component)/`

.. http:post:: /api/projects/(string:project)/components/

    .. versionchanged:: 4.3

       The ``zipfile`` and ``docfile`` parameters are now accepted for VCS-less components, see :ref:`vcs-local`.

    .. versionchanged:: 4.6

       The cloned repositories are now automatically shared within a project using :ref:`internal-urls`. Use ``disable_autoshare`` to turn off this.

    Creates translation components in the given project.

    .. hint::

       Use :ref:`internal-urls` when creating multiple components from a single VCS repository.

    .. note::

        Most of the component creation happens in the background. Check the
        ``task_url`` attribute of created component and follow the progress
        there.

    :param project: Project URL slug
    :type project: string
    :form file zipfile: ZIP file to upload into Weblate for translations initialization
    :form file docfile: Document to translate
    :form string from_component: Optional source component reference used to duplicate the new component. Accepts either a numeric component ID or a full Weblate component path. When provided, the new component inherits the source component configuration and translations into a new local repository. Repository fields such as ``repo``, ``vcs``, ``branch``, ``push``, and ``push_branch`` can not be combined with this option.
    :form boolean disable_autoshare: Disables automatic repository sharing via :ref:`internal-urls`.
    :resheader Location: URL of the created component.
    :statuscode 201: The response body is the created component object.

    See :http:get:`/api/components/(string:project)/(string:component)/` for
    component settings.

    JSON can not be used when uploading the files using the ``zipfile`` and
    ``docfile`` parameters. The data has to be uploaded as
    :mimetype:`multipart/form-data`.

    **CURL form request example:**

    .. code-block:: sh

        curl \
            --form docfile=@strings.html \
            --form name=Weblate \
            --form slug=weblate \
            --form file_format=html \
            --form new_lang=add \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/projects/hello/components/

    **CURL JSON request example:**

    .. code-block:: sh

        curl \
            --data-binary '{
                "branch": "main",
                "file_format": "po",
                "file_format_params": {
                    "po_line_wrap": 65535,
                    "po_no_location": true
                },
                "filemask": "po/*.po",
                "name": "Weblate",
                "slug": "weblate",
                "repo": "https://github.com/WeblateOrg/hello.git",
                "template": "",
                "new_base": "po/hello.pot",
                "vcs": "git"
            }' \
            -H "Content-Type: application/json" \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/projects/hello/components/

    **JSON request to create a new component from Git:**

    .. sourcecode:: http

        POST /api/projects/hello/components/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {
            "branch": "main",
            "file_format": "po",
            "file_format_params": {
                "po_line_wrap": 65535,
                "po_no_location": true
            },
            "filemask": "po/*.po",
            "name": "Weblate",
            "slug": "weblate",
            "repo": "https://github.com/WeblateOrg/hello.git",
            "template": "",
            "new_base": "po/hello.pot",
            "vcs": "git"
        }

    **JSON request to create a new component from another one:**

    .. sourcecode:: http

        POST /api/projects/hello/components/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {
            "from_component": "hello/weblate",
            "name": "Weblate",
            "slug": "weblate"
        }

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.1 201 Created
        Location: https://example.com/api/components/hello/weblate/
        Content-Type: application/json
        Allow: GET, POST, HEAD, OPTIONS

        {
            "branch": "main",
            "file_format": "po",
            "file_format_params": {
                "po_line_wrap": 65535,
                "po_no_location": true
            },
            "filemask": "po/*.po",
            "git_export": "",
            "license": "",
            "license_url": "",
            "name": "Weblate",
            "slug": "weblate",
            "project": {
                "name": "Hello",
                "slug": "hello",
                "source_language": {
                    "code": "en",
                    "direction": "ltr",
                     "population": 159034349015,
                    "name": "English",
                    "url": "http://example.com/api/languages/en/",
                    "web_url": "http://example.com/languages/en/"
                },
                "url": "http://example.com/api/projects/hello/",
                "web": "https://weblate.org/",
                "web_url": "http://example.com/projects/hello/"
            },
            "repo": "https://github.com/WeblateOrg/hello.git",
            "template": "",
            "new_base": "",
            "url": "http://example.com/api/components/hello/weblate/",
            "vcs": "git",
            "web_url": "http://example.com/projects/hello/weblate/"
        }

.. http:get:: /api/projects/(string:project)/languages/

    Returns an array of statistics objects for all languages within a project.

    :param project: Project URL slug
    :type project: string
    :>json string language: language name
    :>json string code: language code
    :>json int total: total number of strings
    :>json int translated: number of translated strings
    :>json float translated_percent: percentage of translated strings
    :>json int total_words: total number of words
    :>json int translated_words: number of translated words
    :>json float words_percent: percentage of translated words

.. http:get:: /api/projects/(string:project)/statistics/

    Returns statistics for a project.

    :param project: Project URL slug
    :type project: string

    .. seealso::

       Returned attributes are described in :ref:`api-statistics`.

.. http:get:: /api/projects/(string:project)/metrics/

    .. versionadded:: 2026.8

    Returns translation metrics for the project components visible to the
    caller. Components are identified by their project-relative path and the
    result is grouped by component and language. When multiple components have
    the same project-relative path, ``@`` and the component ID are appended to
    each colliding path.

    The OpenMetrics representation exposes ``weblate_translation_info`` and
    ``weblate_*`` gauges compatible with the project translation statistics.
    Strings containing suggestions use
    ``weblate_strings_with_suggestions`` to distinguish them from the
    server-wide ``weblate_suggestions`` object count.
    The CSV representation contains one row for each component, language, and
    numeric metric.

    :param project: Project URL slug
    :type project: string
    :query string format: Response format; use ``openmetrics`` or ``csv`` for
       monitoring and tabular output.

.. http:get:: /api/projects/(string:project)/categories/

   .. versionadded:: 5.0

    Returns categories for a project. See :http:get:`/api/categories/(int:id)/` for field definitions.

    :param project: Project URL slug
    :type project: string

.. http:get:: /api/projects/(string:project)/labels/

   .. versionadded:: 5.3

    Returns labels for a project.

    :param project: Project URL slug
    :type project: string
    :>json int id: ID of the label
    :>json string name: name of the label
    :>json string color: color of the label

.. http:post:: /api/projects/(string:project)/labels/

   .. versionadded:: 5.3

    Creates a label for a project. The label color is required.

    :param project: Project URL slug
    :type project: string
    :<json string name: name of the label
    :<json string color: color of the label

.. http:delete:: /api/projects/(string:project)/labels/(int:label_id)/

   .. versionadded:: 5.14

    Deletes a label from a project.

    :param project: Project URL slug
    :type project: string
    :param label_id: ID of the label to delete
    :type label_id: integer

.. http:get:: /api/projects/(string:project)/saved-searches/

   .. versionadded:: 2026.11

    Returns :ref:`saved searches <saved-searches>` for a project.

    :param project: Project URL slug
    :type project: string
    :>json int id: ID of the saved search
    :>json string name: name of the saved search
    :>json string query: :doc:`search query </user/search>`
    :>json string description: description of the saved search

.. http:post:: /api/projects/(string:project)/saved-searches/

   .. versionadded:: 2026.11

    Creates a saved search for a project.
    Each project can have up to 50 saved searches.

    :param project: Project URL slug
    :type project: string
    :<json string name: name of the saved search, unique within the project
    :<json string query: :doc:`search query </user/search>`
    :<json string description: description of the saved search (optional)

.. http:delete:: /api/projects/(string:project)/saved-searches/(int:saved_search_id)/

   .. versionadded:: 2026.11

    Deletes a saved search from a project.

    :param project: Project URL slug
    :type project: string
    :param saved_search_id: ID of the saved search to delete
    :type saved_search_id: integer

.. http:get:: /api/projects/(string:project)/reports/

    Lists accessible reports generated directly for a project.

.. http:post:: /api/projects/(string:project)/reports/

    Schedules a report using the project as its scope. The request and response
    match :http:post:`/api/reports/`; scope fields must be omitted.


.. http:get:: /api/projects/(string:project)/translation-services/

    .. versionadded:: 5.9

    Returns a list of translation service installations configured directly on
    the project. Each entry has an ``id``, ``selector``, ``engine``, optional
    ``slug``, ``configuration``, ``enabled`` state, and scope fields. The
    configuration can contain credentials and is returned only to users who
    can edit the installation's scope.

    Browser sessions require :ref:`recent credential verification <2fa>` to read
    or change installations through either the project or site-wide API, and to
    change exclusions. If a request returns HTTP 403 with
    ``Recent credential verification required.``, open the translation service's
    configuration in the same browser, confirm your identity, and retry the
    request. API token clients continue to use their token.

    :param project: Project URL slug
    :type project: string
    :>json array installations: Project installations.


.. http:post:: /api/projects/(string:project)/translation-services/

    .. versionadded:: 5.9

    Create a translation service installation for a project. Use
    ``/api/translation-services/(int:id)/`` to update or remove one. The
    ``/api/translation-service-exclusions/`` endpoint manages inherited installations
    excluded by a workspace or project. An installation's service cannot be
    changed after creation; create another installation to use a different
    service. An exclusion's scope and target cannot be changed after creation;
    remove it and create another exclusion to select a different target.

    :param project: Project URL slug
    :type project: string
    :form string engine: Service name
    :form string slug: Optional installation slug
    :form string configuration: Service configuration in JSON

.. http:get:: /api/projects/(string:project)/machinery_settings/

    .. versionremoved:: 2026.11

       Use :http:get:`/api/projects/(string:project)/translation-services/` instead.

.. http:post:: /api/projects/(string:project)/machinery_settings/

    .. versionremoved:: 2026.11

       Use :http:post:`/api/projects/(string:project)/translation-services/` instead.

.. http:get:: /api/projects/(string:project)/languages/(string:language_code)/file/

    .. versionchanged:: 5.15.1

       Added ability to download ZIP file of all components translations in a project for 1 specific language.

    Download a ZIP file of permitted translation files for a specified ``language_code`` across the components of a given ``project`` rather than downloading individual translated files and manually zipping them. The archive is named `{project-slug}-{language-code}.zip` and organized by component paths (e.g., `component-slug/po/lang.po`). Component restrictions and download permission are evaluated for each translation.

    :param project: Project URL slug
    :type project: string
    :param language_code: Language code
    :type language_code: string
    :query string filter: Optional case-insensitive substring to filter components by slug (e.g., ``?filter=core`` will match components with 'core' anywhere in their slug); only components whose slugs contain the substring will be included in the download.
    :query string format: The archive format to use; If not specified, defaults to ``zip``; Supported formats: ``zip`` and ``zip:CONVERSION`` where ``CONVERSION`` is one of converters listed at :ref:`download`.

    .. note::

        Possible responses:

        - ``200 OK`` with the permitted translations for the specified language. If no components have translations for the specified language, an empty ZIP file will be returned.
        - ``403 Forbidden`` if matching translations exist but the user cannot download any of them.
        - ``404 Not Found`` if the project slug or language code does not exist.

.. http:get:: /api/projects/(string:project)/languages/(string:language_code)/announcements/

   .. versionadded:: 2026.6

    Returns announcements for a specified ``language_code`` in a project.

    :param project: Project URL slug
    :type project: string
    :param language_code: Language code
    :type language_code: string
    :>json int id: ID of the announcement
    :>json string message: announcement text
    :>json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :>json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :>json bool notify: send notification to subscribed users? (optional)

.. http:post:: /api/projects/(string:project)/languages/(string:language_code)/announcements/

   .. versionadded:: 2026.6

    Creates an announcement for a specified ``language_code`` in a project.

    :param project: Project URL slug
    :type project: string
    :param language_code: Language code
    :type language_code: string
    :<json string message: announcement text
    :<json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :<json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :<json bool notify: send notification to subscribed users? (optional)

.. http:delete:: /api/projects/(string:project)/languages/(string:language_code)/announcements/(int:announcement_id)/

   .. versionadded:: 2026.6

    Deletes an announcement from a specified ``language_code`` in a project.

    :param project: Project URL slug
    :type project: string
    :param language_code: Language code
    :type language_code: string
    :param announcement_id: ID of the announcement to delete
    :type announcement_id: integer

.. http:get:: /api/projects/(string:project)/announcements/

   .. versionadded:: 5.17

    Returns announcements for a project.

    :param project: Project URL slug
    :type project: string
    :>json int id: ID of the announcement
    :>json string message: announcement text
    :>json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :>json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :>json bool notify: send notification to subscribed users? (optional)

.. http:post:: /api/projects/(string:project)/announcements/

   .. versionadded:: 5.17

    Creates an announcement for a project.

    :param project: Project URL slug
    :type project: string
    :<json string message: announcement text
    :<json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :<json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :<json bool notify: send notification to subscribed users? (optional)

.. http:delete:: /api/projects/(string:project)/announcements/(int:announcement_id)/

   .. versionadded:: 5.17

    Deletes an announcement from a project.

    :param project: Project URL slug
    :type project: string
    :param announcement_id: ID of the announcement to delete
    :type announcement_id: integer

.. http:get:: /api/projects/(string:project)/backups/

   .. versionadded:: 2026.7

    Returns a list of :ref:`projectbackup` archives. Project backups contain all
    project components, including restricted components, and require
    :guilabel:`Edit project settings`.

    :param project: Project URL slug
    :type project: string
    :>json string name: Backup file name, for example ``1718803200.zip``
    :>json string timestamp: Backup creation time in ISO 8601 format
    :>json int size: Backup file size in bytes

.. http:post:: /api/projects/(string:project)/backups/

   .. versionadded:: 2026.7

    Schedules creation of a new :ref:`projectbackup` archive. Once ready, the backup appears in
    :http:get:`/api/projects/(string:project)/backups/`.

    :param project: Project URL slug
    :type project: string
    :>json string detail: Result message
    :>json string task_url: URL to check backup creation progress
    :statuscode 202: Backup creation was scheduled.

.. http:get:: /api/projects/(string:project)/backups/(string:backup)/

   .. versionadded:: 2026.7

    Downloads a :ref:`projectbackup` archive containing all project components,
    including restricted components. This requires :guilabel:`Edit project
    settings`.

    :param project: Project URL slug
    :type project: string
    :param backup: Backup file name, e.g. ``1718803200.zip``
    :type backup: string

Components
++++++++++

.. hint::

   Use :http:post:`/api/projects/(string:project)/components/` to create new components.

.. http:get:: /api/components/

    Returns a list of translation components.

    .. seealso::

        Component object attributes are documented at :http:get:`/api/components/(string:project)/(string:component)/`.

.. http:get:: /api/components/(string:project)/(string:component)/

    Returns information about the translation component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json object project: the translation project; see :http:get:`/api/projects/(string:project)/`
    :>json string name: :ref:`component-name`
    :>json string slug: :ref:`component-slug`
    :>json string vcs: :ref:`component-vcs`
    :>json object vcs_params: :ref:`component-vcs_params`
    :>json string linked_component: component whose repository is linked via :ref:`internal-urls`
    :>json string repo: :ref:`component-repo`, this is the actual repository URL even when :ref:`internal-urls` are used, use ``linked_component`` to detect this situation
    :>json string git_export: :ref:`component-git_export`
    :>json string branch: :ref:`component-branch`, this is the actual repository branch even when :ref:`internal-urls` are used
    :>json string push: :ref:`component-push`, this is the actual repository URL even when :ref:`internal-urls` are used
    :>json string push_branch: :ref:`component-push_branch`, this is the actual repository branch even when :ref:`internal-urls` are used
    :>json string filemask: :ref:`component-filemask`
    :>json string template: :ref:`component-template`
    :>json string edit_template: :ref:`component-edit_template`
    :>json string intermediate: :ref:`component-intermediate`
    :>json string new_base: :ref:`component-new_base`
    :>json string file_format: :ref:`component-file_format`
    :>json object file_format_params: :ref:`component-file_format_params`
    :>json string license: :ref:`component-license`
    :>json string agreement: :ref:`component-agreement`
    :>json string new_lang: :ref:`component-new_lang`
    :>json string language_code_style: :ref:`component-language_code_style`
    :>json object source_language: source language object; see :http:get:`/api/languages/(string:language)/`
    :>json string check_flags: :ref:`component-check_flags`
    :>json string priority: :ref:`component-priority`
    :>json array enforced_checks: Locally configured :ref:`enforced checks <component-enforced_checks>`.
    :>json boolean inherit_enforced_checks: Whether enforced checks are inherited from the category, project, or workspace.
    :>json array effective_enforced_checks: Enforced checks currently applied to the component (read-only).
    :>json string restricted: :ref:`component-restricted`
    :>json string repoweb: :ref:`component-repoweb`
    :>json string repoweb_translations: :ref:`component-repoweb-translations`
    :>json string report_source_bugs: :ref:`component-report_source_bugs`
    :>json string merge_style: :ref:`component-merge_style`
    :>json string commit_message: :ref:`component-commit_message`
    :>json string add_message: :ref:`component-add_message`
    :>json string delete_message: :ref:`component-delete_message`
    :>json string merge_message: :ref:`component-merge_message`
    :>json string addon_message: :ref:`component-addon_message`
    :>json string pull_message: :ref:`component-pull_message`
    :>json string allow_translation_propagation: :ref:`component-allow_translation_propagation`
    :>json boolean hide_glossary_matches: :ref:`component-hide_glossary_matches`
    :>json boolean contribute_project_tm: :ref:`component-contribute_project_tm`
    :>json string enable_suggestions: :ref:`component-enable_suggestions`
    :>json string suggestion_voting: :ref:`component-suggestion_voting`
    :>json string suggestion_autoaccept: :ref:`component-suggestion_autoaccept`
    :>json boolean push_on_commit: :ref:`component-push_on_commit`; linked repositories expose the effective value from the linked component
    :>json boolean push_on_update: :ref:`component-push_on_update`; linked repositories expose the effective value from the linked component
    :>json bool locked: Whether component is locked, this field is read-only; see :http:get:`/api/components/(string:project)/(string:component)/lock/`
    :>json integer commit_pending_age: :ref:`component-commit_pending_age`; linked repositories expose the effective value from the linked component
    :>json boolean auto_lock_error: :ref:`component-auto_lock_error`; linked repositories expose the effective value from the linked component
    :>json string language_regex: :ref:`component-language_regex`
    :>json string variant_regex: :ref:`component-variant_regex`
    :>json bool is_glossary: :ref:`component-is_glossary`
    :>json string glossary_color: :ref:`component-glossary_color`
    :>json string repository_url: URL to repository status; see :http:get:`/api/components/(string:project)/(string:component)/repository/`
    :>json string translations_url: URL to translations list; see :http:get:`/api/components/(string:project)/(string:component)/translations/`
    :>json string lock_url: URL to lock status; see :http:get:`/api/components/(string:project)/(string:component)/lock/`
    :>json string changes_list_url: URL to changes list; see :http:get:`/api/components/(string:project)/(string:component)/changes/`
    :>json string task_url: URL to a background task (if any); see :http:get:`/api/tasks/(str:uuid)/`
    :>json string reports_url: URL to list or generate scoped reports; see :http:get:`/api/components/(string:project)/(string:component)/reports/`
    :>json string announcements_url: URL to announcements; see :http:get:`/api/components/(string:project)/(string:component)/announcements/`

    Repository fields, including ``linked_component``, are returned only with
    the :guilabel:`View upstream repository location` permission.

    **Example JSON data:**

    .. code-block:: json

        {
            "branch": "main",
            "file_format": "po",
            "file_format_params": {
                "po_line_wrap": 65535,
                "po_no_location": true
            },
            "filemask": "po/*.po",
            "git_export": "",
            "license": "",
            "license_url": "",
            "name": "Weblate",
            "slug": "weblate",
            "project": {
                "name": "Hello",
                "slug": "hello",
                "source_language": {
                    "code": "en",
                    "direction": "ltr",
                     "population": 159034349015,
                    "name": "English",
                    "url": "http://example.com/api/languages/en/",
                    "web_url": "http://example.com/languages/en/"
                },
                "url": "http://example.com/api/projects/hello/",
                "web": "https://weblate.org/",
                "web_url": "http://example.com/projects/hello/"
            },
            "source_language": {
                "code": "en",
                "direction": "ltr",
                "population": 159034349015,
                "name": "English",
                "url": "http://example.com/api/languages/en/",
                "web_url": "http://example.com/languages/en/"
            },
            "repo": "https://github.com/WeblateOrg/hello.git",
            "template": "",
            "new_base": "",
            "url": "http://example.com/api/components/hello/weblate/",
            "vcs": "git",
            "web_url": "http://example.com/projects/hello/weblate/"
        }

.. http:patch:: /api/components/(string:project)/(string:component)/

    Edit a component by a :http:method:`PATCH` request.

    Changing the component slug or category requires both ``component.edit``
    on the component and ``project.edit`` on its project. The same permissions
    apply to :http:method:`PUT` requests.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param source_language: Project source language code (optional)
    :type source_language: string
    :<json string name: name of component
    :<json string slug: slug of component
    :<json string repo: VCS repository URL
    :<json boolean hide_glossary_matches: :ref:`component-hide_glossary_matches`
    :<json boolean contribute_project_tm: :ref:`component-contribute_project_tm`

    Linking to another Weblate component using an :ref:`internal URL
    <internal-urls>` requires permission to edit the referenced component.
    Changing :ref:`component-restricted` follows the same direct
    component-access restrictions as the web interface.

    **CURL example:**

    .. code-block:: sh

        curl \
            --data-binary '{"name": "new name"}' \
            -H "Content-Type: application/json" \
            -H "Authorization: Token TOKEN" \
            PATCH http://example.com/api/projects/hello/components/

    **JSON request example:**

    .. sourcecode:: http

        PATCH /api/projects/hello/components/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {
            "name": "new name"
        }

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 200 OK
        Date: Tue, 12 Apr 2016 09:32:50 GMT
        Server: WSGIServer/0.1 Python/2.7.11+
        Vary: Accept, Accept-Language, Cookie
        X-Frame-Options: SAMEORIGIN
        Content-Type: application/json
        Content-Language: en
        Allow: GET, POST, HEAD, OPTIONS

        {
            "branch": "main",
            "file_format": "po",
            "file_format_params": {
                "po_line_wrap": 65535,
                "po_no_location": true
            },
            "filemask": "po/*.po",
            "git_export": "",
            "license": "",
            "license_url": "",
            "name": "new name",
            "slug": "weblate",
            "project": {
                "name": "Hello",
                "slug": "hello",
                "source_language": {
                    "code": "en",
                    "direction": "ltr",
                    "population": 159034349015,
                    "name": "English",
                    "url": "http://example.com/api/languages/en/",
                    "web_url": "http://example.com/languages/en/"
                },
                "url": "http://example.com/api/projects/hello/",
                "web": "https://weblate.org/",
                "web_url": "http://example.com/projects/hello/"
            },
            "repo": "https://github.com/WeblateOrg/hello.git",
            "template": "",
            "new_base": "",
            "url": "http://example.com/api/components/hello/weblate/",
            "vcs": "git",
            "web_url": "http://example.com/projects/hello/weblate/"
        }

.. http:put:: /api/components/(string:project)/(string:component)/

    Edit a component by a :http:method:`PUT` request.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :<json string branch: VCS repository branch
    :<json string file_format: file format of translations
    :<json object file_format_params: parameters related to the file
    :<json string filemask: mask of translation files in the repository
    :<json string name: name of component
    :<json string slug: slug of component
    :<json string repo: VCS repository URL
    :<json string template: base file for monolingual translations
    :<json string new_base: base file for adding new translations
    :<json string vcs: version control system
    :<json object vcs_params: :ref:`component-vcs_params`
    :<json boolean hide_glossary_matches: :ref:`component-hide_glossary_matches`
    :<json boolean contribute_project_tm: :ref:`component-contribute_project_tm`

.. http:delete:: /api/components/(string:project)/(string:component)/

    Deletes a component.

    :query boolean background: Deletion always runs as a task. By default (``false``), the response is ``204 No Content`` even while deletion is pending. Set to ``true`` to receive ``202 Accepted`` and a ``task_url`` for queued work. Eager execution returns ``204 No Content``. See :ref:`api-background-operations`.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string

.. http:get:: /api/components/(string:project)/(string:component)/changes/

    Returns a list of component changes. This is essentially a component scoped
    :http:get:`/api/changes/` accepting same params.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json array results: array of component objects; see :http:get:`/api/changes/(int:id)/`

.. http:get:: /api/components/(string:project)/(string:component)/file/


    .. versionadded:: 4.9

    Downloads all available translations associated with the component as an archive file using the requested format.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string

    :query string format: The archive format to use; If not specified, defaults to ``zip``; Supported formats: ``zip`` and ``zip:CONVERSION`` where ``CONVERSION`` is one of converters listed at :ref:`download`.

.. http:get:: /api/components/(string:project)/(string:component)/screenshots/

    Returns a list of component screenshots.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json array results: array of component screenshots; see :http:get:`/api/screenshots/(int:id)/`


.. http:get:: /api/components/(string:project)/(string:component)/lock/

    Returns component lock status.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json boolean locked: whether component is locked for updates

    **Example JSON data:**

    .. code-block:: json

        {
            "locked": false
        }


.. http:post:: /api/components/(string:project)/(string:component)/lock/

    Sets component lock status.

    Response is same as :http:get:`/api/components/(string:project)/(string:component)/lock/`.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :<json lock: Boolean whether to lock or not.

    **CURL example:**

    .. code-block:: sh

        curl \
            -d lock=true \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/components/hello/weblate/repository/

    **JSON request example:**

    .. sourcecode:: http

        POST /api/components/hello/weblate/repository/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {"lock": true}

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 200 OK
        Date: Tue, 12 Apr 2016 09:32:50 GMT
        Server: WSGIServer/0.1 Python/2.7.11+
        Vary: Accept, Accept-Language, Cookie
        X-Frame-Options: SAMEORIGIN
        Content-Type: application/json
        Content-Language: en
        Allow: GET, POST, HEAD, OPTIONS

        {"locked":true}

.. http:get:: /api/components/(string:project)/(string:component)/repository/

    Returns information about the VCS repository status.

    The response is same as for :http:get:`/api/projects/(string:project)/repository/`.

    Repository status requires component-wide permission on the component that
    owns the repository, including when accessing it through a linked component
    in another project.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json boolean needs_commit: whether there are any pending changes to commit
    :>json boolean needs_merge: whether there are any upstream changes to merge
    :>json boolean needs_push: whether there are any local changes to push
    :>json string remote_commit: Remote commit information
    :>json string status: VCS repository status as reported by VCS
    :>json merge_failure: Text describing merge failure or null if there is none

.. http:post:: /api/components/(string:project)/(string:component)/repository/

    Performs the given operation on a VCS repository.

    See :http:post:`/api/projects/(string:project)/repository/` for documentation.

    Repository operations require component-wide permission on the component
    that owns the repository, including when accessing it through a linked
    component in another project.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :<json string operation: Operation to perform: one of ``push``, ``pull``, ``commit``, ``reset``, ``cleanup``
    :>json boolean result: result of the operation

    **CURL example:**

    .. code-block:: sh

        curl \
            -d operation=pull \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/components/hello/weblate/repository/

    **JSON request example:**

    .. sourcecode:: http

        POST /api/components/hello/weblate/repository/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN
        Content-Length: 20

        {"operation":"pull"}

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 200 OK
        Date: Tue, 12 Apr 2016 09:32:50 GMT
        Server: WSGIServer/0.1 Python/2.7.11+
        Vary: Accept, Accept-Language, Cookie
        X-Frame-Options: SAMEORIGIN
        Content-Type: application/json
        Content-Language: en
        Allow: GET, POST, HEAD, OPTIONS

        {"result":true}

.. http:get:: /api/components/(string:project)/(string:component)/monolingual_base/

    Downloads base file for monolingual translations.

    Requires ``translation.download`` and ``contribution.view_author``
    permissions, see :ref:`confidential-collaboration`.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string

.. http:get:: /api/components/(string:project)/(string:component)/new_template/

    Downloads template file for new translations.

    Requires ``translation.download`` and ``contribution.view_author``
    permissions, see :ref:`confidential-collaboration`.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string

.. http:get:: /api/components/(string:project)/(string:component)/translations/

    Returns a list of translation objects in the given component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json array results: array of translation objects; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/`

.. http:post:: /api/components/(string:project)/(string:component)/translations/

    Creates new translation in the given component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :<json string language_code: translation language code; see :http:get:`/api/languages/(string:language)/`
    :<json array from_component: optional ordered list of up to 100 source component references used for automatic translation. Accepts numeric component IDs or full Weblate component paths. For form submissions this field can be provided multiple times.
    :<json boolean background: Queue creation and optional automatic translation (defaults to ``false``). See :ref:`api-background-operations`.
    :>json object data: New translation for an immediate response
    :>json string task_url: Task URL for a queued response

    **CURL example:**

    .. code-block:: sh

        curl \
            -d language_code=cs \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/components/hello/weblate/translations/

    **JSON request example:**

    .. sourcecode:: http

        POST /api/components/hello/weblate/translations/ HTTP/1.1
        Host: example.com
        Accept: application/json
        Content-Type: application/json
        Authorization: Token TOKEN

        {
            "language_code": "cs",
            "from_component": ["hello/source", 123]
        }

    **JSON response example:**

    .. sourcecode:: http

        HTTP/1.0 201 Created
        Date: Tue, 12 Apr 2016 09:32:50 GMT
        Server: WSGIServer/0.1 Python/2.7.11+
        Vary: Accept, Accept-Language, Cookie
        X-Frame-Options: SAMEORIGIN
        Content-Type: application/json
        Content-Language: en
        Allow: GET, POST, HEAD, OPTIONS

        {
            "data": {
                "failing_checks": 0,
                "failing_checks_percent": 0,
                "failing_checks_words": 0,
                "filename": "po/cs.po",
                "fuzzy": 0,
                "fuzzy_percent": 0.0,
                "fuzzy_words": 0,
                "have_comment": 0,
                "have_suggestion": 0,
                "is_template": false,
                "is_source": false,
                "language": {
                    "code": "cs",
                    "direction": "ltr",
                    "population": 1303174280,
                    "name": "Czech",
                    "url": "http://example.com/api/languages/cs/",
                    "web_url": "http://example.com/languages/cs/"
                },
                "language_code": "cs",
                "id": 125,
                "last_author": null,
                "last_change": null,
                "share_url": "http://example.com/engage/hello/cs/",
                "total": 4,
                "total_words": 15,
                "translate_url": "http://example.com/translate/hello/weblate/cs/",
                "translated": 0,
                "translated_percent": 0.0,
                "translated_words": 0,
                "url": "http://example.com/api/translations/hello/weblate/cs/",
                "web_url": "http://example.com/projects/hello/weblate/cs/"
            }
        }

.. http:get:: /api/components/(string:project)/(string:component)/statistics/

    Returns paginated statistics for all translations within component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string

    .. seealso::

       Returned attributes are described in :ref:`api-statistics`.

.. http:get:: /api/components/(string:project)/(string:component)/links/

    Returns projects linked with a component.

    Component managers see every linked project. Other callers see only linked
    projects they can access.

    .. versionadded:: 4.5

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json array results: associated projects on this page; see :http:get:`/api/projects/(string:project)/`

.. http:post:: /api/components/(string:project)/(string:component)/links/

    Associate project with a component.

    This requires permission to edit the component and the target project.

    .. versionadded:: 4.5
    .. versionchanged:: 5.17

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :form string project_slug: Project slug
    :form int category_id: Category ID in the target project (optional).
        The category must belong to the specified project.

.. http:delete:: /api/components/(string:project)/(string:component)/links/(string:project_slug)/

    Remove association of a project with a component.

    .. versionadded:: 4.5

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param project_slug: Slug of the project to remove
    :type project_slug: string

.. http:get:: /api/components/(string:project)/(string:component)/reports/

    Lists accessible reports generated directly for a component.

.. http:post:: /api/components/(string:project)/(string:component)/reports/

    Schedules a report using the component as its scope. The request and response
    match :http:post:`/api/reports/`; scope fields must be omitted.

.. http:get:: /api/components/(string:project)/(string:component)/announcements/

   .. versionadded:: 5.17

    Returns announcements for a component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :>json int id: ID of the announcement
    :>json string message: announcement text
    :>json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :>json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :>json bool notify: send notification to subscribed users? (optional)

.. http:post:: /api/components/(string:project)/(string:component)/announcements/

   .. versionadded:: 5.17

    Creates an announcement for a component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :<json string message: announcement text
    :<json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :<json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :<json bool notify: send notification to subscribed users? (optional)

.. http:delete:: /api/components/(string:project)/(string:component)/announcements/(int:announcement_id)/

   .. versionadded:: 5.17

    Deletes an announcement from a component.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param announcement_id: ID of the announcement to delete
    :type announcement_id: integer


Translations
++++++++++++

.. http:get:: /api/translations/

    Returns a list of translations.

    .. seealso::

        Translation object attributes are documented at :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/`.

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/

    Returns information about the translation.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :>json object component: component object; see :http:get:`/api/components/(string:project)/(string:component)/`
    :>json int failing_checks: number of strings failing checks
    :>json float failing_checks_percent: percentage of strings failing checks
    :>json int failing_checks_words: number of words with failing checks
    :>json string filename: translation filename
    :>json int fuzzy: number of fuzzy (marked for edit) strings
    :>json float fuzzy_percent: percentage of fuzzy (marked for edit) strings
    :>json int fuzzy_words: number of words in fuzzy (marked for edit) strings
    :>json int have_comment: number of strings with comment
    :>json int have_suggestion: number of strings with suggestion
    :>json boolean is_template: whether the translation has a monolingual base
    :>json object language: source language object; see :http:get:`/api/languages/(string:language)/`
    :>json string language_code: language code used in the repository; this can be different from language code in the language object
    :>json string last_author: name of last author
    :>json timestamp last_change: last change timestamp
    :>json string revision: revision hash for the file
    :>json string share_url: URL for sharing leading to engagement page
    :>json int total: total number of strings
    :>json int total_words: total number of words
    :>json string translate_url: URL for translating
    :>json int translated: number of translated strings
    :>json float translated_percent: percentage of translated strings
    :>json int translated_words: number of translated words
    :>json string repository_url: URL to repository status; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/repository/`
    :>json string file_url: URL to file object; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/file/`
    :>json string changes_list_url: URL to changes list; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/changes/`
    :>json string units_list_url: URL to strings list; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/units/`
    :>json string announcements_url: URL to announcements; see :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/announcements/`

    **Example JSON data:**

    .. code-block:: json

        {
            "component": {
                "branch": "main",
                "file_format": "po",
                "file_format_params": {
                    "po_line_wrap": 65535,
                    "po_no_location": true
                },
                "filemask": "po/*.po",
                "git_export": "",
                "license": "",
                "license_url": "",
                "name": "Weblate",
                "new_base": "",
                "project": {
                    "name": "Hello",
                    "slug": "hello",
                    "source_language": {
                        "code": "en",
                        "direction": "ltr",
                        "population": 159034349015,
                        "name": "English",
                        "url": "http://example.com/api/languages/en/",
                        "web_url": "http://example.com/languages/en/"
                    },
                    "url": "http://example.com/api/projects/hello/",
                    "web": "https://weblate.org/",
                    "web_url": "http://example.com/projects/hello/"
                },
                "repo": "https://github.com/WeblateOrg/hello.git",
                "slug": "weblate",
                "template": "",
                "url": "http://example.com/api/components/hello/weblate/",
                "vcs": "git",
                "web_url": "http://example.com/projects/hello/weblate/"
            },
            "failing_checks": 3,
            "failing_checks_percent": 75.0,
            "failing_checks_words": 11,
            "filename": "po/cs.po",
            "fuzzy": 0,
            "fuzzy_percent": 0.0,
            "fuzzy_words": 0,
            "have_comment": 0,
            "have_suggestion": 0,
            "is_template": false,
            "language": {
                "code": "cs",
                "direction": "ltr",
                "population": 1303174280
                "name": "Czech",
                "url": "http://example.com/api/languages/cs/",
                "web_url": "http://example.com/languages/cs/"
            },
            "language_code": "cs",
            "last_author": "Weblate Admin",
            "last_change": "2016-03-07T10:20:05.499",
            "revision": "7ddfafe6daaf57fc8654cc852ea6be212b015792",
            "share_url": "http://example.com/engage/hello/cs/",
            "total": 4,
            "total_words": 15,
            "translate_url": "http://example.com/translate/hello/weblate/cs/",
            "translated": 4,
            "translated_percent": 100.0,
            "translated_words": 15,
            "url": "http://example.com/api/translations/hello/weblate/cs/",
            "web_url": "http://example.com/projects/hello/weblate/cs/"
        }


.. http:delete:: /api/translations/(string:project)/(string:component)/(string:language)/

    Deletes a translation.

    :query boolean background: By default (``false``), delete the translation before returning ``204 No Content``. Set to ``true`` to queue deletion and receive ``202 Accepted`` and a ``task_url``. Eager execution returns ``204 No Content``. See :ref:`api-background-operations`.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/changes/

    Returns a list of translation changes. This is essentially a translations-scoped
    :http:get:`/api/changes/` accepting the same parameters.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :>json array results: array of component objects; see :http:get:`/api/changes/(int:id)/`


.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/units/

    Returns a list of translation units.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :param q: Search query string :doc:`/user/search` (optional)
    :type q: string
    :>json array results: array of component objects; see :http:get:`/api/units/(int:id)/`

.. http:post:: /api/translations/(string:project)/(string:component)/(string:language)/units/

    Add new unit.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :<json string key: *Monolingual translations:* Key of translation unit
    :<json array value: *Monolingual translations:* Source strings (use single string if not creating plural)
    :<json string context: *Bilingual translations:* Context of a translation unit
    :<json array source: *Bilingual translations:* Source strings (use single string if not creating plural)
    :<json array target: *Bilingual translations:* Target strings (use single string if not creating plural)
    :<json int state: String state; see :http:get:`/api/units/(int:id)/`
    :statuscode 200: Returns the newly created unit in the format documented at :http:get:`/api/units/(int:id)/`.

    Creating a unit in the approved state requires permission to review strings.

    Adding a unit with a target to the source language of a bilingual
    component stores the target in all translations and requires permission
    to add strings in each of them. Approved targets also require review
    permission in each translation.

    .. seealso::

       * :ref:`component-manage_units`
       * :ref:`adding-new-strings`

.. http:post:: /api/translations/(string:project)/(string:component)/(string:language)/autotranslate/

    .. versionchanged:: 5.13

       The ``filter_type`` parameter is no longer supported and filtering is done by the ``q`` parameter.

    .. versionchanged:: 2026.10

       Added the ``background`` parameter.

    Trigger automatic translation.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :<json string mode: Automatic translation mode; one of ``suggest``, ``translate``, ``fuzzy``, ``approved``
    :<json string q: Automatic translation search string, see :ref:`search-strings`.
    :<json string auto_source: Automatic translation source - ``mt`` or ``others``
    :<json string component: Component ID (always accepted); when the project has 30 or more eligible source components, a component slug or ``project/component`` path is also accepted; leave blank to use all components in the project
    :<json array engines: Translation services to use when ``auto_source`` is ``mt``
    :<json int threshold: Score threshold for machine translation (1–100)
    :<json boolean background: Schedule automatic translation as a background task instead of waiting for it to finish. Defaults to ``false``.
    :>json string details: Human-readable summary of the translation result, or status of a background task
    :>json array errors: Errors encountered during automatic translation; an empty array when completed without errors. Omitted while a background task is queued.
    :>json string task_url: URL for tracking a background task; see :http:get:`/api/tasks/(str:uuid)/`

    With ``background`` set to ``true``, the endpoint returns ``202 Accepted``
    once the task is scheduled. Validation and permission errors are still
    reported immediately.

    Completed requests return ``200 OK``, including when some or all translation
    service batches fail. Successful translations are retained. Check ``errors``
    to distinguish provider failures from a run with nothing to update. Error
    details follow the diagnostic permissions described in :ref:`api-tasks`;
    other readers receive a generic error explanation.

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/file/

    Download current translation file as it is stored in the VCS (without the ``format``
    parameter) or converted to another format (see :ref:`download`).

    .. note::

        This API endpoint uses different logic for output than rest of API as
        it operates on whole file rather than on data. Set of accepted ``format``
        parameter differs and without such parameter you get translation file
        as stored in VCS.

    :resheader Last-Modified: Last modification time as an HTTP date.
    :reqheader If-Modified-Since: Returns 304 if the translation is unchanged since this HTTP date.
    :statuscode 304: The translation is unchanged. The response has no body.

    :query format: File format to use; if not specified no format conversion happens; see :ref:`download` for supported formats
    :query string q: Filter downloaded strings, see :ref:`search`, only applicable when conversion is in place (``format`` is specified).

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string

.. http:post:: /api/translations/(string:project)/(string:component)/(string:language)/file/

    Upload new file with translations.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :form boolean ignore_language: Ignore a mismatch between the declared file language and the translation language (defaults to ``false``), see :ref:`upload-ignore_language`
    :form boolean background: Process the upload in the background (defaults to ``false``). This temporary field will be removed in 2027.1, when only background processing will be supported.
    :form string conflicts: How to deal with conflicts (``ignore``, ``replace-translated`` or ``replace-approved``), see :ref:`upload-conflicts`
    :form file file: Uploaded file or file content sent as a form field without a filename
    :form string author_email: Author e-mail
    :form string author_name: Author name
    :form string method: Upload method (``translate``, ``approve``, ``suggest``, ``fuzzy``, ``replace``, ``source``, ``add``), see :ref:`upload-method`
    :form string fuzzy: Fuzzy (marked for edit) strings processing (*empty*, ``process``, ``approve``)

    With ``background=true``, returns ``202 Accepted`` with ``detail`` and
    ``task_url``. Poll :http:get:`/api/tasks/(str:uuid)/` for completion. Its
    ``result`` contains the usual ``not_found``, ``skipped``, ``accepted``,
    ``total``, ``result``, and ``count`` fields on success, or ``detail`` on
    failure. File parsing and import errors are reported by the task.
    Results also include ``upload_warnings`` and a ``completion_message``.

    The same behavior is available with ``PUT``. For a raw file body, send
    :mimetype:`application/octet-stream` and include a filename in
    :http:header:`Content-Disposition`. Supply
    ``background=true`` as a query parameter. A multipart ``background`` field
    takes precedence over the query parameter.

    Switch clients to background processing before upgrading to 2027.1. That
    release will remove the ``background`` option and synchronous processing.

    Suggestion uploads accept at most 20,000 content strings. API uploads have
    no per-user outstanding-task restriction. Existing byte and general
    string-count limits still apply.

    **CURL example:**

    .. code-block:: sh

        curl -X POST \
            -F file=@strings.xml \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/translations/hello/android/cs/file/

    The ``file`` field can also be sent as form content without a filename, for
    example when piping data from another command:

    .. code-block:: sh

        curl -X POST \
            -F 'file=<strings.xml' \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/translations/hello/android/cs/file/

    The content is used as submitted, byte for byte, so any file encoding works.

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/repository/

    Returns information about the VCS repository status.

    The response is same as for :http:get:`/api/components/(string:project)/(string:component)/repository/`.

    Repository status requires component-wide permission on the component that
    owns the repository, including when accessing it through a linked component
    in another project. A permission limited to the requested language is not
    sufficient.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string

.. http:post:: /api/translations/(string:project)/(string:component)/(string:language)/repository/

    Performs given operation on the VCS repository.

    See :http:post:`/api/projects/(string:project)/repository/` for documentation.

    Repository operations require component-wide permission on the component
    that owns the repository, including when accessing it through a linked
    component in another project. A permission limited to the requested
    language is not sufficient.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :<json string operation: Operation to perform: one of ``push``, ``pull``, ``commit``, ``reset``, ``cleanup``
    :>json boolean result: result of the operation

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/statistics/

    Returns detailed translation statistics.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string

    .. seealso::

       Returned attributes are described in :ref:`api-statistics`.

.. http:get:: /api/translations/(string:project)/(string:component)/(string:language)/announcements/

   .. versionadded:: 5.17

    Returns announcements for a translation.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :>json int id: ID of the announcement
    :>json string message: announcement text
    :>json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :>json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :>json bool notify: send notification to subscribed users? (optional)

.. http:post:: /api/translations/(string:project)/(string:component)/(string:language)/announcements/

   .. versionadded:: 5.17

    Creates an announcement for a translation.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :<json string message: announcement text
    :<json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :<json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :<json bool notify: send notification to subscribed users? (optional)

.. http:delete:: /api/translations/(string:project)/(string:component)/(string:language)/announcements/(int:announcement_id)/

   .. versionadded:: 5.17

    Deletes an announcement from a translation.

    :param project: Project URL slug
    :type project: string
    :param component: Component URL slug
    :type component: string
    :param language: Translation language code
    :type language: string
    :param announcement_id: ID of the announcement to delete
    :type announcement_id: integer


.. _api-memory:

Memory
++++++

.. versionadded:: 4.14

.. http:get:: /api/memory/

    Returns a paginated list of memory results visible to the authenticated
    user. When no source filter is supplied, the response enumerates all visible
    entries, including the global shared translation memory. Shared entries
    contain their source string, translation, and project and component origin.
    Project access control does not restrict entries explicitly published to
    shared translation memory; see :ref:`shared-tm`.

    :query source: Case-insensitive substring filter on source text (optional)
    :type source: string
    :query source_language: Source language code filter (optional)
    :type source_language: string
    :query target_language: Target language code filter (optional)
    :type target_language: string
    :query project: Project slug filter (optional)
    :type project: string

.. http:post:: /api/memory/lookup/

    Looks up translation memory matches for the provided source strings.
    Returns an array in input order. Each entry contains the source string in
    ``query`` and the best match in ``match``. If no match was found, ``match`` is
    ``null``.

    :query source_language: Source language code
    :type source_language: string
    :query target_language: Target language code
    :type target_language: string
    :query project: Project slug filter (optional)
    :type project: string
    :query exact: Return exact matches only and skip fuzzy matching (optional)
    :type exact: boolean
    :<json array strings: List of source strings to look up

.. http:delete:: /api/memory/(int:memory_object_id)/

    Deletes a memory object

    :param memory_object_id: Memory Object ID
    :type project: int


Units
+++++

A `unit` is a single piece of a translation which pairs a source string with a
corresponding translated string and also contains some related metadata. The
term is derived from the :py:class:`tt:translate.storage.base.TranslationUnit` in Translate Toolkit
and XLIFF.

.. http:get:: /api/units/

    Returns a list of translation units.

    :param q: Search query string :doc:`/user/search` (optional)
    :type q: string

    .. seealso::

        Unit object attributes are documented at :http:get:`/api/units/(int:id)/`.

.. http:get:: /api/units/(int:id)/

    .. versionchanged:: 4.3

       The ``target`` and ``source`` are now arrays to properly handle plural
       strings.

    .. versionchanged:: 5.6

       The ``last_updated`` attribute is now exposed.

    .. versionchanged:: 2026.10

       The ``screenshots_url`` attribute is now exposed.

    Returns information about the translation unit.

    :param id: Unit ID
    :type id: int
    :>json string translation: URL of a related translation object
    :>json array source: source string
    :>json string previous_source: previous source string used for fuzzy matching
    :>json array target: target string
    :>json string id_hash: unique identifier of the unit
    :>json string content_hash: unique identifier of the source string
    :>json string location: location of the unit in source code
    :>json string context: translation unit context
    :>json string note: translation unit note
    :>json string flags: translation unit flags
    :>json array labels: translation unit labels, available on source units
    :>json int state: unit state, 0 - untranslated, 10 - needs editing, 20 - translated, 30 - approved, 100 - read-only
    :>json boolean fuzzy: whether the unit is fuzzy or marked for review
    :>json boolean translated: whether the unit is translated
    :>json boolean approved: whether the translation is approved
    :>json int position: unit position in translation file
    :>json int line_number: read-only line in the translation file, or null when the format does not provide one
    :>json boolean has_suggestion: whether the unit has suggestions
    :>json boolean has_comment: whether the unit has comments
    :>json boolean has_failing_check: whether the unit has failing checks
    :>json int num_words: number of source words
    :>json int priority: translation priority; 100 is default
    :>json int id: unit identifier
    :>json object tbx_terms: Read-only TBX metadata with source and target alternative lists. Each record contains text, optional ID, administrative status, and notes with text, origin, category, and scope (concept, language, or term). Empty for other formats.
    :>json string explanation: String explanation, available on source units, see :ref:`additional`
    :>json string extra_flags: Additional flags for this unit; source flags apply to all languages and translation flags apply only to that language, see :ref:`additional-flags`
    :>json string web_url: URL where the unit can be edited
    :>json string source_unit: Source unit link; see :http:get:`/api/units/(int:id)/`
    :>json string screenshots_url: URL to list and manage associated screenshots; see :http:get:`/api/units/(int:id)/screenshots/`
    :>json string translation_parent: Read-only link to the configured parent unit, or null when using the component source or the configured parent is missing; see :ref:`workflow-source-language`
    :>json array effective_source: Read-only source text used for translation, including plural forms. The existing ``source`` field continues to contain the canonical file source.
    :>json array effective_previous_source: Read-only previous source text shown before an effective-source change, including plural forms. The existing ``previous_source`` field retains the canonical file-source value.
    :>json string effective_source_language: Read-only language code of the effective source, retaining the configured language when its source is missing
    :>json boolean pending: whether the unit is pending for write
    :>json timestamp timestamp: string age
    :>json timestamp last_updated: last string update

.. http:patch:: /api/units/(int:id)/

    .. versionadded:: 4.3

    Performs partial update on translation unit.

    :param id: Unit ID
    :type id: int
    :<json int state: unit state, 0 - untranslated, 10 - needs editing, 20 - translated, 30 - approved (need review workflow enabled, see :ref:`reviews`)
    :<json array target: target string
    :<json string explanation: String explanation, available on source units, see :ref:`additional`
    :<json string extra_flags: Additional flags for this unit; source flags apply to all languages and translation flags apply only to that language, see :ref:`additional-flags`
    :<json array labels: labels, available on source units

.. http:put:: /api/units/(int:id)/

    .. versionadded:: 4.3

    Performs full update on translation unit.

    :param id: Unit ID
    :type id: int
    :<json int state: unit state, 0 - untranslated, 10 - needs editing, 20 - translated, 30 - approved (need review workflow enabled, see :ref:`reviews`)
    :<json array target: target string
    :<json string explanation: String explanation, available on source units, see :ref:`additional`
    :<json string extra_flags: Additional flags for this unit; source flags apply to all languages and translation flags apply only to that language, see :ref:`additional-flags`
    :<json array labels: labels, available on source units

.. http:post:: /api/units/(int:id)/source/

    Edit the source string associated with a unit, updating its existing
    translations within the component. Requires source-editing permission and
    :ref:`component-manage_units`. See :ref:`edit-source` for format support
    and restrictions.

    :param int id: unit ID in any language
    :<json integer content_hash: current content hash of the source unit, required to detect stale edits
    :<json array source: replacement source forms, preserving the existing number of forms; optional
    :<json string context: replacement key or context; optional
    :<json string explanation: source explanation; optional
    :>json object: updated source unit, in the same format as :http:get:`/api/units/(int:id)/`
    :statuscode 200: source updated, or the request made no changes
    :statuscode 400: invalid edit, conflicting key, unsupported operation, or stale content hash
    :statuscode 403: editing is not permitted
    :statuscode 423: component is busy; retry later

    Omitted fields remain unchanged. Translation text and associated history
    are retained. Source-text changes mark translations as needing editing;
    key-only changes preserve translation states. Files are updated by the
    normal pending-change queue, respecting the project's commit policy.

.. http:delete:: /api/units/(int:id)/

    .. versionadded:: 4.3

    Deletes a translation unit.

    :param id: Unit ID
    :type id: int

.. http:get:: /api/units/(int:id)/translations/

   .. versionadded:: 5.11

   Returns a list of all target translation units for the given source translation unit.

.. http:get:: /api/units/(int:id)/screenshots/

   .. versionadded:: 2026.10

   Returns a paginated list of screenshots associated with the unit.

   :param id: Unit ID
   :type id: int

   .. seealso::

       Screenshot object attributes are documented at :http:get:`/api/screenshots/(int:id)/`.

.. http:post:: /api/units/(int:id)/screenshots/

   .. versionadded:: 2026.10

   Associate screenshot with unit.

   :param id: Unit ID
   :type id: int
   :form string screenshot_id: Screenshot ID; the screenshot must belong to the
       same component and language as the unit

   .. seealso::

       Returns the associated screenshot; see :http:get:`/api/screenshots/(int:id)/`.

.. http:delete:: /api/units/(int:id)/screenshots/(int:screenshot_id)

   .. versionadded:: 2026.10

   Remove screenshot association with unit.

   :param id: Unit ID
   :type id: int
   :param screenshot_id: Screenshot ID
   :type screenshot_id: int

.. http:post:: /api/units/(int:id)/comments/

    .. versionadded:: 5.12

    Create a new comment on the given translation unit.

    :param id: Unit ID
    :type id: int
    :<json string scope: comment scope - global, translation (available on all non-source units), report (need review workflow enabled, see :ref:`reviews`)
    :<json string comment: content of the new comment, you can use Markdown and mention users by @username.
    :<json string user_email: commenter's email, can be set only by project admins and defaults to the authenticated user.
    :<json string timestamp: creation timestamp of the comment, can be set only by project admins and defaults to now.
    :>json int id: comment identifier
    :>json string comment: content of the new comment
    :>json string user: URL of the commenter's object
    :>json string timestamp: creation timestamp of the comment

.. http:get:: /api/units/(int:id)/comments/

    .. versionadded:: 5.15

    Returns a list of comments on a given translation unit

    :param id: Unit ID
    :type id: int
    :>json int id: comment identifier
    :>json string comment: content of the comment
    :>json string timestamp: creation timestamp of the comment
    :>json string user: URL of the commenter's object

.. http:post:: /api/units/(int:id)/suggestions/

    .. versionadded:: 2026.8

    Create a new suggestion on the given translation unit.

    Requires authentication and the :guilabel:`Add suggestion` permission on the
    translation. Suggestions must be enabled on the translation, the translation
    must not be read-only, and the user must have signed any required contributor
    agreement.

    :param id: Unit ID
    :type id: int
    :<json array target: suggested translation text as a list of plural forms; use a single-element array for non-plural strings
    :>json int id: suggestion identifier
    :>json array target: suggested translation text as a list of plural forms
    :>json string unit: URL of the related unit object
    :>json string user: URL of the suggester's object
    :>json string timestamp: creation timestamp of the suggestion
    :>json int votes: net vote count for the suggestion

    Users who also have the :guilabel:`Vote on suggestion` permission
    automatically upvote their suggestion when it is created.

    When the same suggestion already exists from another user and the caller has
    the :guilabel:`Vote on suggestion` permission, the existing suggestion is
    upvoted instead and the response uses the same format as
    :http:post:`/api/suggestions/(int:id)/vote/` (HTTP status 200 instead of 201).

.. http:get:: /api/units/(int:id)/suggestions/

    .. versionadded:: 2026.8

    Returns a paginated list of suggestions on a given translation unit.

    :param id: Unit ID
    :type id: int
    :>json array results: array of suggestion objects; see :http:get:`/api/suggestions/(int:id)/`

Suggestions
+++++++++++

.. http:get:: /api/suggestions/

    .. versionadded:: 2026.8

    Returns a paginated list of suggestions the user has access to, ordered by
    creation time (most recent first).

    .. seealso::

        Suggestion object attributes are documented at :http:get:`/api/suggestions/(int:id)/`.

    :>json array results: array of suggestion objects; see :http:get:`/api/suggestions/(int:id)/`

.. http:get:: /api/suggestions/(int:id)/

    .. versionadded:: 2026.8

    Returns information about a suggestion.

    :param id: Suggestion ID
    :type id: int
    :>json int id: suggestion identifier
    :>json array target: suggested translation text as a list of plural forms
    :>json string unit: URL of the related unit object
    :>json string user: URL of the suggester's object, or ``null`` for anonymous suggestions
    :>json string timestamp: creation timestamp of the suggestion
    :>json int votes: net vote count for the suggestion

.. http:delete:: /api/suggestions/(int:id)/

    .. versionadded:: 2026.8

    Delete or reject a suggestion.

    Requires the :guilabel:`Delete suggestion` permission on the related
    translation, or ownership of the suggestion.

    :param id: Suggestion ID
    :type id: int
    :<json string rejection_reason: optional reason for rejecting the suggestion
    :<json boolean is_spam: whether to report the suggestion as spam

    The request body is optional. When ``is_spam`` is ``true``, the suggestion
    content is reported to the antispam service.

.. http:post:: /api/suggestions/(int:id)/accept/

    .. versionadded:: 2026.8

    Accept a suggestion and apply it to the translation unit.

    Requires the :guilabel:`Accept suggestion` permission on the related
    translation unit.

    :param id: Suggestion ID
    :type id: int
    :<json boolean approve: whether to mark the translation as approved after accepting; requires the :guilabel:`Review strings` permission and review workflow enabled (see :ref:`reviews`)
    :>json string result: ``accepted`` when the suggestion was accepted

.. http:post:: /api/suggestions/(int:id)/vote/

    .. versionadded:: 2026.8

    Vote for or against a suggestion.

    Requires the :guilabel:`Vote on suggestion` permission and voting enabled
    on the related translation (see :ref:`voting`).

    :param id: Suggestion ID
    :type id: int
    :<json int value: ``1`` to vote for the suggestion or ``-1`` to vote against it
    :>json string result: ``voted`` when the suggestion remains open; ``accepted`` when auto-accept applied it
    :>json object suggestion: updated suggestion object when ``result`` is ``voted``; ``null`` when ``result`` is ``accepted``

Changes
+++++++

.. http:get:: /api/changes/

    .. versionchanged:: 4.1

       Filtering of changes was introduced in the 4.1 release.

    Returns a list of translation changes.

    .. seealso::

        Change object attributes are documented at :http:get:`/api/changes/(int:id)/`.

    :query string user: Username of the user to filter by
    :query int action: Action to filter, can be used several times; see
                       :ref:`change-actions` for available values
    :query timestamp timestamp_after: ISO 8601 formatted timestamp to list changes after
    :query timestamp timestamp_before: ISO 8601 formatted timestamp to list changes before

.. http:get:: /api/changes/(int:id)/

    Returns information about the translation change.

    :param id: Change ID
    :type id: int
    :>json string unit: URL of a related unit object
    :>json string translation: URL of a related translation object
    :>json string component: URL of a related component object
    :>json string user: URL of a related user object
    :>json string author: URL of a related author object
    :>json timestamp timestamp: event timestamp
    :>json int action: numeric identification of action
    :>json string action_name: text description of action
    :>json string target: event changed text
    :>json string old: previous text
    :>json object details: additional details about the change
    :>json int id: change identifier

    When an IP address is recorded for an anonymous change, the ``ip_address``
    attribute in ``details`` is included only for superusers.
    Invitation e-mail addresses in ``details`` are masked for all users.

    New changes include a ``change_origin`` object in ``details``, for example
    ``{"change_origin": {"scope": "api"}}``. The scope is ``ui`` for browser sessions,
    including session-authenticated API requests, or ``api`` for successful
    Token or Bearer authentication. Repository string imports use ``repository``,
    including imports triggered through the UI or API. Uploads retain their
    UI or API origin. Changes without request or inherited background-task
    attribution use ``system``. Background tasks inherit their initiating origin.

    Changes made by :ref:`automation <automation-reference>` use the ``automation`` scope and identify
    both the installed add-on and its execution log, for example
    ``{"change_origin": {"scope": "automation", "automation": {"addon_id": 12, "activity_id": 34}}}``.
    This attribution also applies to background work and repository processing
    initiated by the automation. The identifiers remain in change history after
    the add-on or execution log is deleted. Workflow settings are not included.

    Historical changes can omit ``change_origin``. The separate ``origin`` field
    on component creation events describes how the component was created.
    Clients should allow additional scopes and origin attributes. Token
    credentials are never included.

Screenshots
+++++++++++

.. http:get:: /api/screenshots/

    Returns a list of screenshots.

    .. seealso::

        Screenshot object attributes are documented at :http:get:`/api/screenshots/(int:id)/`.

.. http:get:: /api/screenshots/(int:id)/

    Returns information about the screenshot.

    :param id: Screenshot ID
    :type id: int
    :>json string name: name of a screenshot
    :>json string repository_filename: repository path used to match repository-based screenshot updates
    :>json string translation: URL of a related translation object
    :>json string file_url: URL to download a file; see :http:get:`/api/screenshots/(int:id)/file/`
    :>json array units: link to associated source string information; see :http:get:`/api/units/(int:id)/`

.. http:get:: /api/screenshots/(int:id)/file/

    Download the screenshot image.

    :param id: Screenshot ID
    :type id: int

.. http:post:: /api/screenshots/(int:id)/file/

    Replace screenshot image.

    :param id: Screenshot ID
    :type id: int
    :form file image: Uploaded file

    **CURL example:**

    .. code-block:: sh

        curl -X POST \
            -F image=@image.png \
            -H "Authorization: Token TOKEN" \
            http://example.com/api/screenshots/1/file/

.. http:post:: /api/screenshots/(int:id)/units/

    Associate source string with screenshot.

    :param id: Screenshot ID
    :type id: int
    :form string unit_id: Unit ID
    :>json string name: name of a screenshot
    :>json string translation: URL of a related translation object
    :>json string file_url: URL to download a file; see :http:get:`/api/screenshots/(int:id)/file/`
    :>json array units: link to associated source string information; see :http:get:`/api/units/(int:id)/`

.. http:delete:: /api/screenshots/(int:id)/units/(int:unit_id)

    Remove source string association with screenshot.

    :param id: Screenshot ID
    :type id: int
    :param unit_id: Source string unit ID
    :type id: int

.. http:post:: /api/screenshots/

    Creates a new screenshot.

    Setting a repository path requires access to the component that owns the
    repository and ``vcs.access`` on it, in addition to ``screenshot.add``.

    :form file image: Uploaded file
    :form string name: Screenshot name
    :form string project_slug: Project slug
    :form string component_slug: Component slug
    :form string language_code: Language code
    :form string repository_filename: Optional repository path used to associate later repository updates
    :>json string name: name of a screenshot
    :>json string repository_filename: repository path used to match repository-based screenshot updates
    :>json string translation: URL of a related translation object
    :>json string file_url: URL to download a file; see :http:get:`/api/screenshots/(int:id)/file/`
    :>json array units: link to associated source string information; see :http:get:`/api/units/(int:id)/`

.. http:patch:: /api/screenshots/(int:id)/

    Edit partial information about screenshot.

    Setting a different nonempty ``repository_filename`` requires ``vcs.access``
    on the component that owns the repository. With ``screenshot.edit``, you
    can also omit the path, submit the current value, or clear it with an empty string.

    :param id: Screenshot ID
    :type id: int
    :>json string name: name of a screenshot
    :>json string repository_filename: repository path used to match repository-based screenshot updates
    :>json string translation: URL of a related translation object
    :>json string file_url: URL to download a file; see :http:get:`/api/screenshots/(int:id)/file/`
    :>json array units: link to associated source string information; see :http:get:`/api/units/(int:id)/`

.. http:put:: /api/screenshots/(int:id)/

    Edit full information about screenshot.

    The same repository path permissions apply as for
    :http:patch:`/api/screenshots/(int:id)/`.

    :param id: Screenshot ID
    :type id: int
    :>json string name: name of a screenshot
    :>json string repository_filename: repository path used to match repository-based screenshot updates
    :>json string translation: URL of a related translation object
    :>json string file_url: URL to download a file; see :http:get:`/api/screenshots/(int:id)/file/`
    :>json array units: link to associated source string information; see :http:get:`/api/units/(int:id)/`

.. http:delete:: /api/screenshots/(int:id)/

    Delete screenshot.

    :param id: Screenshot ID
    :type id: int

.. _kotlin-sdk-build-api:

Kotlin SDK builds
+++++++++++++++++

.. warning::

   The Kotlin SDK is available as an alpha release. No compatibility is
   guaranteed until the final Kotlin SDK is released. Endpoints, build metadata, CDN manifests, and
   generated resource formats may change without backward compatibility.

The API contract is also documented in the OpenAPI schema at ``/api/schema/``.
The registration metadata has a :download:`JSON Schema
</specs/schemas/weblate-kotlin-sdk-build.schema.json>`.
See :ref:`addon-weblate.cdn.kotlin` for add-on installation, lifecycle settings, and the
CDN manifest contract.

.. http:post:: /api/components/(string:project)/(string:component)/addons/kotlin-sdk/builds/

    Register resource IDs for :ref:`addon-weblate.cdn.kotlin`. Requires the
    :guilabel:`Kotlin SDK CDN` add-on (``weblate.cdn.kotlin``) installed directly
    on the component and ``component.edit`` permission. Send JSON with:

    :<json integer schemaVersion: Metadata version, currently 1; defaults to 1.
    :<json string packageName: Android application package name, at most 127 characters.
    :<json integer versionCode: Android version code between 1 and 2100000000.
    :<json object strings: String resource names mapped to hexadecimal IDs, such as ``0x7f090003``; defaults to an empty object.
    :<json object plurals: Plural resource names mapped to hexadecimal IDs; defaults to an empty object. Quantities and translated values come from Weblate.

    Include at least one resource across the two maps. The request limit is
    5 MiB and 100000 combined resources. IDs must belong to application package
    ``0x7f`` and use one distinct type ID per resource kind. Duplicate IDs,
    invalid names, unknown fields, and unsupported schema versions are rejected.
    The same name can occur in both maps with different IDs.

    A new registration returns 202; an identical existing registration returns
    200. Conflicting metadata for an existing package/version returns 409.
    The response includes ``packageName``, ``versionCode``, ``status``, ``error``,
    ``status_url``, and ``manifest_url``. Publication is asynchronous; the manifest
    need not exist when registration returns.

.. http:get:: /api/components/(string:project)/(string:component)/addons/kotlin-sdk/builds/(string:package)/(int:version)/

    Return the registration response fields for an existing build. Requires the
    :guilabel:`Kotlin SDK CDN` add-on (``weblate.cdn.kotlin``) installed directly
    on the component and ``component.edit`` permission. Status is ``pending``,
    ``published``, ``failed``, or ``retired``. A failed replacement may still have
    a previous successful manifest. Missing installations or registrations
    return 404.

.. _addons-api:

Add-ons
+++++++

.. versionadded:: 4.4.1

.. http:get:: /api/addons/

    Returns a list of add-ons the caller can manage. Site-wide add-on managers
    can access site-wide add-ons without gaining access to project or component
    add-on configuration.

    .. seealso::

        Add-on object attributes are documented at :http:get:`/api/addons/(int:id)/`.

.. http:get:: /api/addons/(int:id)/

    Returns information about add-on information.

    :param id: Add-on ID
    :type id: int
    :>json string name: name of an add-on
    :>json string component: URL of a related component object
    :>json object configuration: Optional add-on configuration

    .. seealso::

       :doc:`/admin/addons`

.. http:post:: /api/components/(string:project)/(string:component)/addons/

    Creates a new add-on.

    The xgettext and Meson extraction add-ons accept ``data_dirs`` in
    ``configuration`` as an ordered list of repository-relative ITS data
    directories, for example ``{"data_dirs": ["po"]}``. Each directory must
    contain an :file:`its/` subdirectory. See
    :ref:`addon-weblate.gettext.xgettext` for supported formats and validation.

    :param string project: Project slug
    :param string component: Component slug
    :<json string name: name of an add-on
    :<json object configuration: Optional add-on configuration

.. http:patch:: /api/addons/(int:id)/

    Edit partial information about add-on.

    :ref:`Fedora Messaging <addon-weblate.fedora_messaging.publish>` accepts
    ``connection_timeout`` in ``configuration`` (1–60 seconds, default 5).
    It bounds setup per attempt, separately from ``publish_timeout`` for
    sending and acknowledgement. Managing this site-wide add-on requires
    site-wide add-on management permission.

    :param id: Add-on ID
    :type id: int
    :>json object configuration: Optional add-on configuration

.. http:put:: /api/addons/(int:id)/

    Edit full information about add-on.

    :param id: Add-on ID
    :type id: int
    :>json object configuration: Optional add-on configuration

.. http:delete:: /api/addons/(int:id)/

    Delete add-on.

    :param id: Add-on ID
    :type id: int

.. http:post:: /api/addons/(int:id)/trigger/

    Trigger a manual run of an add-on that supports manual triggering.

    .. versionadded:: 5.17.1

    :param id: Add-on ID
    :type id: int
    :json int component: For automations, the target component ID. Required for inherited installations; defaults to the installed component otherwise.
    :json int change: For automations, a change in the target component matching a configured change subscription. Required for change-only workflows.

    Automations execute their saved workflow for one component using the supplied
    context. Trigger-scoped actions require a change containing a string.
    Invalid context returns HTTP 400 before scheduling. Other add-ons retain
    their existing manual execution behavior and do not use these fields.

.. http:post:: /api/addons/(int:id)/preview/

    Preview an :ref:`automation-workflows` definition without executing actions.
    Requires the same management permission as configuring the add-on. Other
    built-in add-on types reject this operation. Custom preview providers require
    an explicit workflow and component ID.

    :param id: Add-on ID.
    :json object workflow: Workflow definition, using the same structure as configuration. Required for custom preview providers; automations default to the saved workflow.
    :json int component: Component ID within the installed add-on's scope. Required for custom preview providers and inherited automations; component-level automations default to the installed component.
    :json int change: Change ID belonging to that component and matching a configured change subscription. Required for change-only workflows.

    Preview validates context using the same rules as manual execution, including
    requiring a change containing a string for trigger-scoped actions.

    Returns ``workflow``, execution ``context``, a ``trace`` of evaluated conditions
    and planned or conditional actions, and ``preview: true``. Configuration and
    scope errors return HTTP 400. Preview does not save configuration or create an
    activity log.




Component lists
+++++++++++++++

.. versionadded:: 4.0

.. http:get:: /api/component-lists/

    Returns a list of component lists.

    .. seealso::

        Component list object attributes are documented at :http:get:`/api/component-lists/(str:slug)/`.

.. http:get:: /api/component-lists/(str:slug)/

    Returns information about component list.

    :param slug: Component list slug
    :type slug: string
    :>json string name: name of a component list
    :>json string slug: slug of a component list
    :>json boolean show_dashboard: whether to show it on a dashboard
    :>json array components: link to associated components; see :http:get:`/api/components/(string:project)/(string:component)/`
    :>json array auto_assign: automatic assignment rules

.. http:put:: /api/component-lists/(str:slug)/

    Changes the component list parameters.

    :param slug: Component list slug
    :type slug: string
    :<json string name: name of a component list
    :<json string slug: slug of a component list
    :<json boolean show_dashboard: whether to show it on a dashboard

.. http:patch:: /api/component-lists/(str:slug)/

    Changes the component list parameters.

    :param slug: Component list slug
    :type slug: string
    :<json string name: name of a component list
    :<json string slug: slug of a component list
    :<json boolean show_dashboard: whether to show it on a dashboard

.. http:delete:: /api/component-lists/(str:slug)/

    Deletes the component list.

    :param slug: Component list slug
    :type slug: string
    :statuscode 400: The list is the last component list assigned to a team. Remove the assignment or assign another list first.

.. http:get:: /api/component-lists/(str:slug)/components/

   .. versionadded:: 5.0.1

    List components in a component list.

    :param slug: Component list slug
    :type slug: string
    :>json array results: array of component objects; see :http:get:`/api/components/(string:project)/(string:component)/`

.. http:post:: /api/component-lists/(str:slug)/components/

    Associate component with a component list.

    :param slug: Component list slug
    :type slug: string
    :form string component_id: Component ID

.. http:delete:: /api/component-lists/(str:slug)/components/(str:component_slug)

    Disassociate a component from the component list.

    :param slug: Component list slug
    :type slug: string
    :param component_slug: Component slug
    :type component_slug: string

Glossary
++++++++

.. versionchanged:: 4.5

   Glossaries are now stored as regular components, translations and strings,
   please use respective API instead.

Reports
+++++++

.. http:get:: /api/reports/

    Lists stored reports accessible to the authenticated user. The optional
    ``kind``, ``workspace``, ``project``, ``category``, and ``component`` query
    parameters filter the result. The :guilabel:`Manage reports` permission is
    authoritative for the selected scope and includes reports containing data
    from private projects and restricted components below that scope.

.. http:post:: /api/reports/

    Schedules report generation and returns ``202 Accepted`` with a ``task_url``.
    The task result links to the created report. The ``kind`` is one of
    ``credits``, ``contributor_stats``, ``cost_estimate``, or ``translator_work``.
    Specify at most one of ``workspace``, ``project``, ``category``, or
    ``component``; omitting all of them creates a global report. Contribution
    reports require ``start`` and ``end`` ISO 8601 timestamps. A workspace can
    be selected when the user has :guilabel:`Manage reports` for it, even without
    access to the regular workspace page.

.. http:get:: /api/reports/(int:id)/

    Returns report metadata, generation parameters, stored JSON ``data``, and
    links to the JSON, HTML, and reStructuredText renderings.

.. http:get:: /api/reports/(int:id)/json/

    Downloads only the stored report data without metadata.

.. http:get:: /api/reports/(int:id)/html/

    Downloads an HTML rendering of the stored report.

.. http:get:: /api/reports/(int:id)/rst/

    Downloads a reStructuredText rendering of the stored report.

.. _api-tasks:

Tasks
+++++

.. versionadded:: 4.4

.. http:get:: /api/tasks/

    Listing of the tasks is currently not available.

.. http:get:: /api/tasks/(str:uuid)/

    Returns information about a task.

    Authentication is required.

    :param uuid: Task UUID
    :type uuid: string
    :>json boolean completed: Whether the task has completed
    :>json int progress: Task progress in percent
    :>json object result: Task result or progress details
    :>json string log: Task log
    :>json boolean cancellable: Whether the task can be cancelled

    Log entries are limited to components you can access. Sensitive diagnostics
    additionally require the :guilabel:`View upstream repository location`
    permission on the repository-owning component and access to all components
    referenced by the entry. General progress and failure messages remain
    available without this permission. Repository operations report start and
    completion summaries under the linked components included in the task, even
    when the repository-owning component is inaccessible. Failure results contain a summary;
    authorized users can find the detailed explanation in the task log.
    Automatic translation warnings identify source components only when you can
    access them. Other readers receive a general explanation of the warning.
    Completed automatic translation results include an ``errors`` array, with
    one entry per failed batch or operation. Provider diagnostics require the
    same permissions as sensitive task log entries. Other readers receive a
    generic error explanation. Completion summaries report errors alongside
    the number of updated strings, including when some translations succeeded.
    Normal task outcomes, including unsuccessful bulk suggestion acceptance,
    retain their outcome messages. Backend failures use generic summaries.
    Aggregate automatic translation backend failures without component provenance retain
    cleaned failure diagnostics for the initiating user only.

.. http:delete:: /api/tasks/(str:uuid)/

    Cancels a running task when its ``cancellable`` property is ``true``.
    Requires :guilabel:`Edit component settings` permission on every component
    associated with the task.
    Repository operation tasks cannot be cancelled because interruption can
    leave a repository operation incomplete.

.. _api-statistics:

Statistics
++++++++++


.. http:get:: /api/(str:object)/statistics/

   There are several statistics endpoints for objects and all of them contain same structure.

   :param object: URL path
   :type object: string
   :>json int total: total number of strings
   :>json int total_words: total number of words
   :>json int total_chars: total number of characters
   :>json timestamp last_change: date of last change
   :>json int translated: number of translated strings
   :>json float translated_percent: percentage of translated strings
   :>json int translated_words: number of translated words
   :>json float translated_words_percent: percentage of translated words
   :>json int translated_chars: number of translated characters
   :>json float translated_chars_percent: percentage of translated characters
   :>json int fuzzy: number of fuzzy (marked for edit) strings
   :>json int fuzzy_words: number of fuzzy (marked for edit) words
   :>json int fuzzy_chars: number of fuzzy (marked for edit) characters
   :>json float fuzzy_percent: percentage of fuzzy (marked for edit) strings
   :>json float fuzzy_words_percent: percentage of fuzzy (marked for edit) words
   :>json float fuzzy_chars_percent: percentage of fuzzy (marked for edit) characters
   :>json int failing: number of failing checks
   :>json float failing_percent: percentage of failing checks
   :>json int approved: number of approved strings
   :>json int approved_words: number of approved words
   :>json int approved_chars: number of approved characters
   :>json float approved_percent: percentage of approved strings
   :>json float approved_words_percent: percentage of approved words
   :>json float approved_chars_percent: percentage of approved characters
   :>json int readonly: number of read-only strings
   :>json int readonly_words: number of read-only words
   :>json int readonly: number of read-only characters
   :>json float readonly_percent: percentage of read-only strings
   :>json float readonly_words_percent: percentage of read-only words
   :>json float readonly_char_percent: percentage of read-only characters
   :>json int suggestions: number of strings with suggestions
   :>json int comments: number of strings with comments
   :>json string name: object name
   :>json string url: URL to access the object (if applicable)
   :>json string url_translate: URL to access the translation (if applicable)
   :>json string code: language code (if applicable)

   .. seealso::

      * :http:get:`/api/languages/(string:language)/statistics/`
      * :http:get:`/api/projects/(string:project)/statistics/`
      * :http:get:`/api/categories/(int:id)/statistics/`
      * :http:get:`/api/components/(string:project)/(string:component)/statistics/`
      * :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/statistics/`

Metrics
+++++++

.. http:get:: /api/activity/

    Returns global daily activity and up to ten recently active projects visible
    to the authenticated user. Authentication is required.

    ``daily_activity`` contains 52 daily translation-change counts, oldest first,
    ending today. ``projects`` contains project statistics with positive
    ``recent_changes`` and a non-null ``last_change``, ordered by newest change
    first, with project ID breaking ties. Fewer than ten projects can be returned.
    The global totals retain the same instance-wide scope as the former
    ``/activity/month.json`` endpoint, which has been removed.

.. http:get:: /api/metrics/

    Returns server metrics.

    .. versionchanged:: 5.6.1

       Metrics can now be exposed in OpenMetrics compatible format with ``?format=openmetrics``.

    .. versionchanged:: 2026.8

       OpenMetrics responses now include ``HELP`` and ``TYPE`` metadata and use
       the versioned OpenMetrics content type.

    :>json int units: Number of units
    :>json int units_translated: Number of translated units
    :>json int users: Number of users
    :>json int changes: Number of changes
    :>json int projects: Number of projects
    :>json int components: Number of components
    :>json int translations: Number of translations
    :>json int languages: Number of used languages
    :>json int checks: Number of triggered quality checks
    :>json int configuration_errors: Number of configuration errors
    :>json int suggestions: Number of pending suggestions
    :>json object celery_queues: Lengths of Celery queues, see :ref:`celery`
    :>json object bot_protection: Best-effort hourly bot protection counts, or null when disabled or unavailable
    :>json string name: Configured server name
    :>json string version: Running Weblate version, included when :setting:`VERSION_DISPLAY` is ``show`` or ``soft``

    In OpenMetrics format, the version is exposed as ``weblate_info{version="..."} 1``
    when :setting:`VERSION_DISPLAY` is ``show`` or ``soft``. All metrics are
    exposed as gauges.

    ``bot_protection`` contains ``current_hour`` and ``previous_24_hours``
    objects. The latter covers the previous 24 completed hours, excluding the
    current hour. Each contains integer counts for ``issued``, ``pow_required``, ``success``,
    ``expired_challenge``, ``invalid_solution``, ``replayed_challenge``,
    ``csrf_failed``, and ``verification_unavailable``. Hours are UTC-aligned;
    counts can be lost through cache eviction or outages. The ``pow_required``
    count covers requests rejected without issuing a challenge because of their
    method or Accept header. It excludes explicit ``bot_denied`` policy denials
    and exempt requests, and counts requests rather than unique clients.

    CSV responses flatten these objects into columns. OpenMetrics exposes
    ``bot_protection_events`` gauges with ``window`` and ``event`` labels,
    omitting these samples when protection is disabled or counters are unavailable.

Project metrics expose translation statistics for each visible component and
language at :http:get:`/api/projects/(string:project)/metrics/`. They include
translated, total, fuzzy, failing-check, and approved string, word, and
character counts; suggestions; comments; and translated and approved
percentages.

Search
++++++

.. http:get:: /api/search/

   .. versionadded:: 4.18

   Returns site-wide search results as a list. There is no pagination on the
   result set, only first few matches are returned for each category.

   The search looks for:

   - Projects
   - Categories
   - Components
   - Languages
   - Users

   :param q: Search query string
   :>json str name: Name of the matched item.
   :>json str url: Web URL of the matched item.
   :>json str category: Category of the matched item.

Categories
++++++++++

.. http:get:: /api/categories/

   .. versionadded:: 5.0

   Lists available categories. See :http:get:`/api/categories/(int:id)/` for field definitions.

.. http:post:: /api/categories/

   .. versionadded:: 5.0

   Creates a new category. See :http:get:`/api/categories/(int:id)/` for field definitions.

.. http:get:: /api/categories/(int:id)/

   .. versionadded:: 5.0

   :param id: Category ID
   :type id: int
   :>json str name: Name of category.
   :>json str slug: Slug of category.
   :>json str project: Link to a project.
   :>json str category: Link to a parent category.
   :>json array enforced_checks: Locally configured :ref:`enforced checks <component-enforced_checks>`.
   :>json boolean inherit_enforced_checks: Whether enforced checks are inherited from the parent category, project, or workspace.
   :>json array effective_enforced_checks: Enforced checks currently applied to the category (read-only).
   :>json string announcements_url: URL to announcements; see :http:get:`/api/categories/(int:id)/announcements/`
   :>json string reports_url: URL to list or generate scoped reports; see :http:get:`/api/categories/(int:id)/reports/`

.. http:patch:: /api/categories/(int:id)/

   .. versionadded:: 5.0

    Edit partial information about category.

    :param id: Category ID
    :type id: int

    See :http:get:`/api/categories/(int:id)/` for category attributes.

.. http:put:: /api/categories/(int:id)/

   .. versionadded:: 5.0

    Edit full information about category.

    :param id: Category ID
    :type id: int

    See :http:get:`/api/categories/(int:id)/` for category attributes.

.. http:delete:: /api/categories/(int:id)/

    .. versionadded:: 5.0

    Delete category.

    :query boolean background: Deletion always runs as a task. By default (``false``), the response is ``204 No Content`` even while deletion is pending. Set to ``true`` to receive ``202 Accepted`` and a ``task_url`` for queued work. Eager execution returns ``204 No Content``. See :ref:`api-background-operations`.

    :param id: Category ID
    :type id: int

.. http:get:: /api/categories/(int:id)/statistics/

    .. versionadded:: 5.5

    Returns statistics for a category.

    :param id: Category ID
    :type id: int

    .. seealso::

       Returned attributes are described in :ref:`api-statistics`.

.. http:get:: /api/categories/(int:id)/reports/

    Lists accessible reports generated directly for a category.

.. http:post:: /api/categories/(int:id)/reports/

    Schedules a report using the category as its scope. The request and response
    match :http:post:`/api/reports/`; scope fields must be omitted.

.. http:get:: /api/categories/(int:id)/announcements/

   .. versionadded:: 5.17.1

    Returns announcements for a category.

    :param id: Category ID
    :type id: int
    :>json int id: ID of the announcement
    :>json string message: announcement text
    :>json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :>json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :>json bool notify: send notification to subscribed users? (optional)

.. http:post:: /api/categories/(int:id)/announcements/

   .. versionadded:: 5.17.1

    Creates an announcement for a category.

    :param id: Category ID
    :type id: int
    :<json string message: announcement text
    :<json string severity: color of the message, one of ``info`` (light blue), ``warning`` (yellow), ``danger`` (red), ``success`` (green)
    :<json date expiry: hide after this date, ISO 8601 extended format date (optional)
    :<json bool notify: send notification to subscribed users? (optional)

.. http:delete:: /api/categories/(int:id)/announcements/(int:announcement_id)/

   .. versionadded:: 5.17.1

    Deletes an announcement from a category.

    :param id: Category ID
    :type id: int
    :param announcement_id: ID of the announcement to delete
    :type announcement_id: integer

.. _hooks:

Notification hooks
++++++++++++++++++

Notification hooks allow external applications to notify Weblate that the VCS
repository has been updated. Weblate matches the delivery to components by
repository URL; see :ref:`hooks-target-matching`.

The generic hook endpoints return diagnostics intended to help configure
repository notifications. The ``match_status`` object contains:

``repository_matches``
    Number of repository-owning components whose repository URL matches the
    payload.
``branch_matches``
    Number of repository matches whose configured branch matches the payload.
    For events without a branch, every repository match is counted as a branch
    match.
``enabled_hook_matches``
    Number of branch matches whose project has hooks enabled.

A successful update response names the updated project/component slugs in
``message`` and returns their absolute API URLs in ``updated_components``. These
diagnostics include private projects and restricted components because matching
does not apply user access control. Components managed through an authenticated
integration are excluded from generic matching and diagnostics; currently this
applies to the :guilabel:`GitHub (via Weblate GitHub app)` VCS backend. When an
update event completes target matching but schedules no update, the response
uses HTTP status code 202 and retains ``match_status`` so the repository,
branch, and project hook settings can be diagnosed. Ping and ignored events
return HTTP status code 201 without matching diagnostics. These responses can
confirm that a supplied repository URL is registered, but do not grant access
to the linked API objects or expose repository content, translations, or
credentials. See :ref:`hooks-target-matching` for the security and compatibility
implications.

For a signed push announcing a new branch, the :ref:`code-hosting-github-app-webhook`
returns HTTP 202 if no existing component needs an update. A successful response
indicates that discovery was scheduled. For :ref:`addon-weblate.discovery.branch`,
check the add-on activity log for the result.

You can use repository endpoints for projects, components and translations to
update individual repositories; see
:http:post:`/api/projects/(string:project)/repository/` for documentation.

.. http:get:: /hooks/update/(string:project)/(string:component)/

   .. deprecated:: 2.6

        Please use :http:post:`/api/components/(string:project)/(string:component)/repository/`
        instead which works properly with authentication for ACL limited projects.

   .. versionremoved:: 5.14

.. http:get:: /hooks/update/(string:project)/

   .. deprecated:: 2.6

        Please use :http:post:`/api/projects/(string:project)/repository/`
        instead which works properly with authentication for ACL limited projects.

   .. versionremoved:: 5.14

.. http:post:: /hooks/github/

    Special hook for handling GitHub notifications and automatically updating
    matching components.

    .. note::

        GitHub includes direct support for notifying Weblate: enable
        Weblate service hook in repository settings and set the URL to the URL of your
        Weblate installation.

    .. seealso::

        :ref:`GitHub notifications <code-hosting-github-notifications>`
            For instruction on setting up GitHub integration
        https://docs.github.com/en/get-started/customizing-your-github-workflow/exploring-integrations/about-webhooks
            Generic information about GitHub Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/gitlab/

    Special hook for handling GitLab notifications and automatically updating
    matching components.

    .. seealso::

        :ref:`GitLab notifications <code-hosting-gitlab-notifications>`
            For instruction on setting up GitLab integration
        https://docs.gitlab.com/user/project/integrations/webhooks/
            Generic information about GitLab Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/bitbucket/

    Special hook for handling Bitbucket notifications and automatically
    updating matching components.

    .. seealso::

        :ref:`Bitbucket notifications <code-hosting-bitbucket-notifications>`
            For instruction on setting up Bitbucket integration
        https://support.atlassian.com/bitbucket-cloud/docs/manage-webhooks/
            Generic information about Bitbucket Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/pagure/

    Special hook for handling Pagure notifications and automatically
    updating matching components.

    .. seealso::

        :ref:`Pagure notifications <code-hosting-pagure-notifications>`
            For instruction on setting up Pagure integration
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/azure/

    Special hook for handling Azure DevOps notifications and automatically
    updating matching components.

    .. note::

       Please ensure that :guilabel:`Resource details to send` is set to
       *All*, otherwise Weblate will not be able to match your Azure repository.

    .. seealso::

        :ref:`Azure Repos notifications <code-hosting-azure-repos-notifications>`
            For instruction on setting up Azure integration
        https://learn.microsoft.com/en-us/azure/devops/service-hooks/services/webhooks?view=azure-devops
            Generic information about Azure DevOps Web Hooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/gitea/

    Special hook for handling Gitea Webhook notifications and automatically
    updating matching components.

    .. seealso::

        :ref:`Gitea notifications <code-hosting-gitea-notifications>`
            For instruction on setting up Gitea integration
        https://docs.gitea.com/usage/repository/webhooks
            Generic information about Gitea Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/forgejo/

    Special hook for handling Forgejo Webhook notifications and automatically
    updating matching components.

    .. seealso::

        :ref:`Forgejo notifications <code-hosting-forgejo-notifications>`
            For instruction on setting up Forgejo integration
        https://forgejo.org/docs/latest/user/webhooks/
            Generic information about Forgejo Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. http:post:: /hooks/gitee/

    Special hook for handling Gitee Webhook notifications and automatically
    updating matching components.

    .. seealso::

        :ref:`Gitee notifications <code-hosting-gitee-notifications>`
            For instruction on setting up Gitee integration
        https://help.gitee.com/webhook
            Generic information about Gitee Webhooks
        :setting:`ENABLE_HOOKS`
            For enabling hooks for whole Weblate

.. _rss:

RSS feeds
+++++++++

Changes in translations are exported in RSS feeds.

The feeds contain only changes in projects and components the requesting user
can access.

Filtered RSS feeds are available from the changes browser. These accept the same
filters as the changes page, for example ``action``, ``user``, ``exclude_user``,
and ``period``.

.. http:get:: /changes/rss/

    Retrieves RSS feed with recent changes matching changes browsing filters.

.. http:get:: /changes/rss/(string:project)/(string:component)/(string:language)/

    Retrieves RSS feed with recent changes matching changes browsing filters in a
    translation.

.. http:get:: /changes/rss/(string:project)/(string:component)/

    Retrieves RSS feed with recent changes matching changes browsing filters in a
    component.

.. http:get:: /changes/rss/(string:project)/-/(string:language)/

    Retrieves RSS feed with recent changes matching changes browsing filters in a
    project language.

.. http:get:: /changes/rss/-/-/(string:language)/

    Retrieves RSS feed with recent changes matching changes browsing filters in a
    language.

.. http:get:: /exports/rss/(string:project)/(string:component)/(string:language)/

    Retrieves RSS feed with recent changes for a translation.

.. http:get:: /exports/rss/(string:project)/(string:component)/

    Retrieves RSS feed with recent changes for a component.

.. http:get:: /exports/rss/(string:project)/

    Retrieves RSS feed with recent changes for a project.

.. http:get:: /exports/rss/language/(string:language)/

    Retrieves RSS feed with recent changes for a language.

.. http:get:: /exports/rss/

    Retrieves RSS feed with recent changes for Weblate instance.

.. seealso::

   `RSS on Wikipedia <https://en.wikipedia.org/wiki/RSS>`_
