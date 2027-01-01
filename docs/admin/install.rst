.. _install:

Configuration instructions
==========================

Installing Weblate
------------------

.. toctree::
    :caption: Quick setup guide
    :maxdepth: 1
    :hidden:

    install/docker
    install/venv-debian
    install/venv-suse
    install/venv-redhat
    install/venv-macos
    install/source
    install/openshift
    install/kubernetes

Depending on your setup and experience, choose an appropriate installation method for you:

* :doc:`install/docker`, recommended for production setups.

* Virtualenv installation, recommended for production setups:

  * :doc:`install/venv-debian`
  * :doc:`install/venv-suse`
  * :doc:`install/venv-redhat`
  * :doc:`install/venv-macos`

* :doc:`install/source`, recommended for development.

* :doc:`install/openshift`
* :doc:`install/kubernetes`


.. _architecture:

Architecture overview
---------------------

.. graphviz::

   digraph architecture {
      graph [fontname="sans-serif",
         fontsize=10,
         newrank=true,
         rankdir=LR,
         splines=ortho
      ];
      node [fontname="sans-serif",
         fontsize=10,
         height=0,
         margin=.15,
         shape=box
      ];
      edge [fontname="sans-serif",
         fontsize=10
      ];
      subgraph cluster_thirdparty {
         graph [color=lightgrey,
            label="Third-party services",
            style=filled
         ];
         mt [label="Machine translation",
            style=dotted];
         sentry [label="Sentry\nError collection",
            style=dotted];
         graylog [label="Graylog\nLog collection",
            style=dotted];
         mail [label="E-mail server"];
         auth [label="SSO\nAuthentication provider",
            style=dotted];
      }
      subgraph cluster_ingress {
         graph [color=lightgrey,
            label=Ingress,
            style=filled
         ];
         web [label="Web server",
            shape=hexagon];
      }
      subgraph cluster_weblate {
         graph [color=lightgrey,
            label="Weblate code-base",
            style=filled
         ];
         celery [fillcolor="#144d3f",
            fontcolor=white,
            label="Celery workers",
            style=filled];
         wsgi [fillcolor="#144d3f",
            fontcolor=white,
            label="WSGI or ASGI server",
            style=filled];
      }
      subgraph cluster_services {
         graph [color=lightgrey,
            label=Services,
            style=filled
         ];
         redis [label="Datastore\nTask queue\nCache",
            shape=cylinder];
         db [label="PostgreSQL\nDatabase",
            shape=cylinder];
         fs [label=Filesystem,
            shape=cylinder];
      }
      web -> wsgi;
      web -> fs;
      celery -> mt [style=dotted];
      celery -> sentry [style=dotted];
      celery -> graylog [style=dotted];
      celery -> mail;
      celery -> redis;
      celery -> db;
      celery -> fs;
      wsgi -> mt [style=dotted];
      wsgi -> sentry [style=dotted];
      wsgi -> graylog [style=dotted];
      wsgi -> auth [style=dotted];
      wsgi -> redis;
      wsgi -> db;
      wsgi -> fs;
   }

Web server
   Handling incoming HTTP requests, :ref:`static-files`.
Celery workers
   :ref:`celery` are executed here.

   Depending on your workload, you might want to customize the number of workers.

   Use dedicated node when scaling Weblate horizontally.
Application server
   A WSGI or ASGI server serving web pages to users.

   Use dedicated node when scaling Weblate horizontally.
Database
   PostgreSQL database server for storing all the content, see :ref:`database-setup`.

   Use dedicated database node for sites with hundreds of millions of hosted words.
Datastore
   Key/value datastore such as Valkey or Redis server for cache and tasks queue, see :ref:`celery`.

   Use dedicated node when scaling Weblate horizontally.
File system
   File system storage for storing VCS repositories and uploaded user data. This is shared by all the processes.

   Use networked storage when scaling Weblate horizontally.
E-mail server
   SMTP server for outgoing e-mail, see :ref:`out-mail`. It can be provided externally.

.. hint::

   :doc:`/admin/install/docker` includes PostgreSQL and Valkey, making the installation easier.

.. _requirements:

Software requirements
---------------------

Operating system
++++++++++++++++

Weblate is known to work on Linux, FreeBSD and macOS. Other Unix like systems
will most likely work too.

Weblate is not supported on Windows. But it may still work and patches are
happily accepted.

.. seealso::

   :ref:`architecture` describes overall Weblate architecture and required services.

.. _python-deps:

Python dependencies
+++++++++++++++++++

Weblate is written in `Python <https://www.python.org/>`_ and supports Python
3.12 or newer. You can install dependencies using pip or from your
distribution packages, full list is available in :file:`requirements.txt`.

Most notable dependencies:

Django
    https://www.djangoproject.com/
Celery
    https://docs.celeryq.dev/
Translate Toolkit
    https://toolkit.translatehouse.org/
translation-finder
    https://github.com/WeblateOrg/translation-finder
Python Social Auth
    https://python-social-auth.readthedocs.io/
Django REST Framework
    https://www.django-rest-framework.org/

.. Table is generated using scripts/show-extras.py

.. list-table:: Optional dependencies
     :header-rows: 1

     * - Optional dependency specifier
       - Python packages
       - Weblate feature

     * - ``amazon``
       - | :pypi:`boto3`
         | :pypi:`django-ses`
       - :ref:`mt-aws`, AWS SES e-mail backend

     * - ``argos``
       - | :pypi:`argostranslate`
       - :ref:`mt-argos-translate`

     * - ``asgi``
       - | :pypi:`granian`
       - ASGI server for Weblate

     * - ``gelf``
       - | :pypi:`logging-gelf`
       - :ref:`graylog`

     * - ``gerrit``
       - | :pypi:`git-review`
       - :ref:`code-hosting-gerrit`

     * - ``google``
       - | :pypi:`google-cloud-storage`
         | :pypi:`google-cloud-translate`
       - :ref:`mt-google-translate-api-v3` with glossary support

     * - ``google-errors``
       - | :pypi:`google-cloud-error-reporting`
       - :ref:`collecting-errors`

     * - ``ldap``
       - | :pypi:`django-auth-ldap`
       - :ref:`ldap-auth`

     * - ``mercurial``
       - | :pypi:`mercurial`
       - :ref:`vcs-mercurial`

     * - ``oidc``
       - | :pypi:`django-oauth-toolkit`
       - :ref:`oidc-provider`

     * - ``rollbar``
       - | :pypi:`rollbar`
       - :ref:`collecting-errors`

     * - ``saml``
       - | :pypi:`python3-saml`
         | :pypi:`xmlsec`
       - :ref:`saml-auth`

     * - ``sphinx``
       - | :pypi:`Sphinx`
       - Needed for :ref:`addon-weblate.gettext.sphinx`

     * - ``storage``
       - | :pypi:`django-storages`
       - :ref:`screenshot-storage`, :ref:`font-storage`

     * - ``wllegal``
       - | :pypi:`wllegal`
       - Hosted Weblate integration

     * - ``wsgi``
       - | :pypi:`granian`
       - WSGI server for Weblate

     * - ``zxcvbn``
       - | :pypi:`django-zxcvbn-password-validator`
       - :ref:`password-authentication`

When installing using pip, you can directly specify desired features when installing:

.. code-block:: sh

   uv pip install "weblate[Postgres,Amazon,SAML]"

Or you can install Weblate with all optional features:

.. code-block:: sh

   uv pip install "weblate[all]"

Or you can install Weblate without any optional features:

.. code-block:: sh

   uv pip install weblate

.. _troubleshoot-pip-install:

Troubleshooting pip install
+++++++++++++++++++++++++++

``ffi_prep_closure(): bad user_data (it seems that the version of the libffi library seen at runtime is different from the 'ffi.h' file seen at compile-time)``
   This is caused by incompatibility of binary packages distributed via PyPI
   with the distribution. To address this, you need to rebuild the package
   on your system:

   .. code-block:: sh

      uv pip install --force-reinstall --no-binary :all: cffi

``error: ‘xmlSecKeyDataFormatEngine’ undeclared (first use in this function); did you mean ‘xmlSecKeyDataFormat’?``
   This is a known issue of the xmlsec package, please see https://github.com/xmlsec/python-xmlsec/issues/314.

``lxml & xmlsec libxml2 library version mismatch``
   The ``lxml`` and ``xmlsec`` packages have to be built against one ``libxml2``. You should build them locally to avoid this issue:

   .. code-block:: sh

      uv pip install --force-reinstall --no-binary xmlsec --no-binary lxml lxml xmlsec

Other system requirements
+++++++++++++++++++++++++

The following dependencies have to be installed on the system:

``Git``
    https://git-scm.com/
``git-review`` (optional for Gerrit support)
    :pypi:`git-review`
``git-svn`` (optional for Subversion support)
    https://git-scm.com/docs/git-svn
``tesseract`` (needed only if :program:`tesserocr` binary wheels are not available for your system)
    https://github.com/tesseract-ocr/tesseract

Build-time dependencies
+++++++++++++++++++++++

To build some of the :ref:`python-deps` you might need to install their
dependencies. This depends on how you install them, so please consult
individual packages for documentation. You won't need those if using prebuilt
``Wheels`` while installing using ``pip`` or when you use distribution packages.

.. _hardware:

.. include:: install/steps/hw.rst

Verifying release artifacts
---------------------------

Release archives can be verified using the signatures, attestations, and SBOMs
published with GitHub release assets. See :ref:`verify`.

.. _file-permissions:

Filesystem permissions
----------------------

The Weblate process needs to be able to read and write to the directory where
it keeps data - :setting:`DATA_DIR`. All files within this directory should be
owned and writable by the user running all Weblate processes (typically WSGI and Celery, see :ref:`server` and :ref:`celery`).

The default configuration places them in the same tree as the Weblate sources, however
you might prefer to move these to a better location such as:
:file:`/var/lib/weblate`.

Weblate tries to create these directories automatically, but it will fail
when it does not have permissions to do so.

The configured :setting:`CACHE_DIR` also has to be writable by the Weblate
process and has to allow executing generated helper files. Do not mount
:setting:`CACHE_DIR` with the ``noexec`` option.

You should also take care when running :ref:`manage`, as they should be ran
under the same user as Weblate itself is running, otherwise permissions on some
files might be wrong.

In the Docker container, all files in the :file:`/app/data` volume have to be
owned by the ``weblate`` user inside the container (UID 1000).

.. seealso::

   :ref:`static-files`

.. _database-setup:

Database setup for Weblate
--------------------------

Weblate requires PostgreSQL 15 or later.

.. seealso::

   * :ref:`production-database`
   * :doc:`django:ref/databases`
   * :ref:`database-migration`

.. _db-connections:

Database connections
++++++++++++++++++++

In the default configuration, each Weblate process keeps a persistent
connection to the database. Persistent connections improve Weblate
responsiveness, but might require more resources for the database server.
Please consult :setting:`django:CONN_MAX_AGE` and
:ref:`django:persistent-database-connections` for more info.

Weblate needs at least the following number of connections:

* :math:`(4 \times \mathit{nCPUs}) + 2` for Celery processes
* :math:`\mathit{nCPUs} + 1` for WSGI workers

This applies to Docker container defaults and example configurations provided
in this documentation, but the numbers will change once you customize the amount of
WSGI workers or adjust parallelism of Celery.

The actual limit for the number of database connections needs to be higher to
account for the following situations:

* :ref:`manage` need their connection as well.
* If a process is killed (for example by OOM killer), it might block the existing connection until timeout.

.. seealso::
   :ref:`celery`,
   :ref:`uwsgi`,
   :envvar:`WEBLATE_WORKERS`

.. _postgresql:

PostgreSQL
++++++++++

PostgreSQL is usually the best choice for Django-based sites. It's the reference
database used for implementing Django database layer.

.. note::

   Weblate uses trigram extension which has to be installed separately in some
   cases. Look for ``postgresql-contrib`` or a similarly named package.

.. seealso::

    :ref:`django:postgresql-notes`

.. _dbsetup-postgres:

Creating a database in PostgreSQL
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

It is usually a good idea to run Weblate in a separate database, and separate user account:

.. code-block:: sh

    # If PostgreSQL was not installed before, set the main password
    sudo -u postgres psql postgres -c "\password postgres"

    # Create a database user called "weblate"
    sudo -u postgres createuser --superuser --pwprompt weblate

    # Create the database "weblate" owned by "weblate"
    sudo -u postgres createdb -E UTF8 -O weblate weblate

.. hint::

   If you don't want to make the Weblate user a superuser in PostgreSQL, you can
   omit that. In that case you will have to perform some of the migration steps
   manually as a PostgreSQL superuser in schema Weblate will use:

   .. code-block:: postgres

        CREATE EXTENSION IF NOT EXISTS pg_trgm;
        CREATE EXTENSION IF NOT EXISTS btree_gin;
        CREATE EXTENSION IF NOT EXISTS btree_gist;

.. _config-postgresql:

Configuring Weblate to use PostgreSQL
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

Weblate uses PostgreSQL advisory locks to coordinate requests and background workers.
Connect directly to PostgreSQL or configure your connection pooler for session pooling.
Long-running repository and provider operations must keep their database session alive
until they finish.

When upgrading from a release that uses Redis or file-based locks, drain web requests
and background workers before starting any process running the new release.

The :file:`settings.py` snippet for PostgreSQL:

.. code-block:: python

    DATABASES = {
        "default": {
            # Database engine
            "ENGINE": "django.db.backends.postgresql",
            # Database name
            "NAME": "weblate",
            # Database user
            "USER": "weblate",
            # Configures name of the PostgreSQL role to alter during the database migration
            # "ALTER_ROLE": "weblate",
            # Database password
            "PASSWORD": "password",
            # Set to empty string for localhost
            "HOST": "database.example.com",
            # Set to empty string for default
            "PORT": "",
            # Persistent connections
            "CONN_MAX_AGE": None,
            "CONN_HEALTH_CHECKS": True,
        }
    }

The database migration performs `ALTER ROLE
<https://www.postgresql.org/docs/16/sql-alterrole.html>`_ on the database role used
by Weblate. In most cases, the name of the role matches the username. In more
complex setups the role name is different from the username, and you will get an error
about non-existing role during the database migration
(``psycopg2.errors.UndefinedObject: role "weblate@hostname" does not exist``).
This is known to happen with Azure Database for PostgreSQL, but it's not
limited to this environment. Please set ``ALTER_ROLE`` to change the name of the
role Weblate should alter during the database migration.

.. seealso::

   :ref:`db-connections`

Other configurations
--------------------

.. _out-mail:

Configuring outgoing e-mail
+++++++++++++++++++++++++++

Weblate sends out e-mails on various occasions - for account activation and on
various notifications configured by users. For this it needs access to an SMTP
server.

The mail server setup is configured using these settings:
:setting:`django:EMAIL_HOST`, :setting:`django:EMAIL_HOST_PASSWORD`,
:setting:`django:EMAIL_USE_TLS`, :setting:`django:EMAIL_USE_SSL`,
:setting:`django:EMAIL_HOST_USER` and :setting:`django:EMAIL_PORT`. Their
names are quite self-explanatory, but you can find more info in the
Django documentation.

.. hint::

    In case you get error about not supported authentication (for example
    :samp:`SMTP AUTH extension not supported by server`), it is most likely caused
    by using insecure connection and server refuses to authenticate this way.
    Try enabling :setting:`django:EMAIL_USE_TLS` in such case.

.. seealso::

   * :ref:`debug-mails`
   * :ref:`Configuring outgoing e-mail in Docker container <docker-mail>`

.. _reverse-proxy:

Running behind reverse proxy
++++++++++++++++++++++++++++

Several features in Weblate rely on correct HTTP headers being passed to
Weblate. When using reverse proxy, please make sure that the needed information
is correctly passed.

To debug this configuration, you can look at :guilabel:`HTTP environment` in
:ref:`manage-performance`.

Client IP address
   This is needed for :ref:`rate-limit` or :ref:`audit-log`.

   Weblate parses IP address from the ``REMOTE_ADDR``, which is set by the WSGI
   handler. This might be empty (when using socket for WSGI) or contain a
   reverse proxy address, so Weblate needs an additional HTTP header with
   a client IP address.

   Enabling :setting:`IP_BEHIND_REVERSE_PROXY` should be sufficient for the most
   usual setups, but you might need to adjust :setting:`IP_PROXY_HEADER` and
   :setting:`IP_PROXY_OFFSET` as well (use :envvar:`WEBLATE_IP_PROXY_HEADER`
   and :envvar:`WEBLATE_IP_PROXY_OFFSET` in the Docker container).

   The reverse proxy which connects to Weblate must overwrite the configured
   header or append a verified peer address at the position selected by
   :setting:`IP_PROXY_OFFSET`. Do not select a client-supplied address, and do
   not expose the application server through a path which bypasses the trusted
   proxy.

   When using ``X-Forwarded-For`` with the Docker container, configure
   :envvar:`WEBLATE_TRUSTED_PROXY_ADDRESSES` with the reverse proxies allowed
   to supply client addresses.

   .. hint::

      This configuration cannot be turned on by default, because it would allow IP
      address spoofing on installations that don't have a properly configured
      reverse proxy.

Server host name
   The :http:header:`Host` header should match to whatever is configured as
   :setting:`SITE_DOMAIN`. Additional configuration might be needed in your
   reverse proxy (for example use ``ProxyPreserveHost On`` for Apache or
   ``proxy_set_header Host $host;`` with nginx).

   .. hint::

      CSRF verification failed errors are often caused by a mismatch between
      the :http:header:`Host` header and configured :setting:`SITE_DOMAIN`.

Client protocol
   Not passing correct protocol may cause Weblate to end up in redirection
   loop trying to upgrade client to HTTPS. Make sure it is correctly exposed by
   the reverse proxy as :http:header:`X-Forwarded-Proto`.

   This header then needs to be configured in
   :setting:`django:SECURE_PROXY_SSL_HEADER` (:file:`settings.py`) or
   :envvar:`WEBLATE_SECURE_PROXY_SSL_HEADER` (Docker environment).

   .. important::

      The header value is case-sensitive in the configuration, so
      ``WEBLATE_SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,https`` and
      ``WEBLATE_SECURE_PROXY_SSL_HEADER=HTTP_X_FORWARDED_PROTO,HTTPS`` are not
      interchangeable.

   .. hint::

      If you are getting a "Too many redirects" error from the browser, this is
      most likely caused by mismatch between the actual protocol (HTTPS) and
      what is observed by Weblate.

   .. versionchanged:: 5.13

      The protocol proxy headers are automatically handled by
      :program:`gunicorn` in the default configuration, but other WSGI servers
      have more secure configuration and require explicit setting of this.

      Since Weblate 5.13 the Docker container is using :program:`granian` and
      it now requires the explicit configuration of
      :envvar:`WEBLATE_SECURE_PROXY_SSL_HEADER`.

.. seealso::

   * :ref:`docker-ssl-proxy`
   * :ref:`rate-limit`
   * :ref:`audit-log`
   * :ref:`nginx-granian`
   * :ref:`nginx-gunicorn`
   * :ref:`uwsgi`
   * :ref:`apache`
   * :ref:`apache-gunicorn`
   * :setting:`IP_BEHIND_REVERSE_PROXY`
   * :setting:`IP_PROXY_HEADER`
   * :setting:`IP_PROXY_OFFSET`
   * :setting:`django:SECURE_PROXY_SSL_HEADER`
   * :envvar:`WEBLATE_IP_PROXY_HEADER`
   * :envvar:`WEBLATE_TRUSTED_PROXY_ADDRESSES`
   * :envvar:`WEBLATE_IP_PROXY_OFFSET`

.. _http-proxy:

HTTP proxy
++++++++++

Weblate supports per-protocol HTTP proxy configuration for outbound HTTP
requests and Git repositories. Define the proxy environment variables in
:file:`settings.py`:

.. code-block:: python

   import os

   os.environ["http_proxy"] = "http://proxy.example.com:8080"
   os.environ["https_proxy"] = "http://proxy.example.com:8080"

Only ``http_proxy`` and ``https_proxy`` are supported, together with
``no_proxy`` listing hosts that are connected to directly. Generic variables
such as ``all_proxy``, operating-system proxy configuration, and VCS-specific
proxy configuration are not supported.

``no_proxy`` is a comma-separated list of host names (also matching their
subdomains) or IP addresses, optionally with a port, and IP networks in CIDR
notation; ``*`` bypasses the proxy for all hosts. Internationalized domain names
match in either their Unicode or ASCII (punycode) form. Hosts reached directly are subject to
private-address restrictions such as :setting:`VCS_RESTRICT_PRIVATE`.

.. seealso::

   `Proxy environment variables <https://everything.curl.dev/usingcurl/proxies/env.html>`_

.. _outbound-http-limits:

HTTP response limits
++++++++++++++++++++

Weblate's shared HTTP client limits response bodies before buffering them.
The limits count decoded bytes, including decompression, and apply even when
the server omits or misstates ``Content-Length``. An oversized response fails
as an HTTP download error; it is not truncated or returned as partial data.
Responses declaring multiple content encodings are rejected before the body is
read, because layered decompression can consume substantial CPU before producing
any output to count against the limit.

The following limits apply to each response:

.. list-table::
   :header-rows: 1

   * - Caller
     - Maximum decoded body
   * - Translation services using the shared HTTP client
     - 1 MiB
   * - Screenshot URL uploads and remote CDN add-on HTML
     - :setting:`ALLOWED_ASSET_SIZE`
   * - Tesseract OCR language data
     - 64 MiB
   * - VCS hosting and GitHub App APIs
     - 16 MiB
   * - Avatars, PyPI, support, activation, Zammad, and site statistics
     - 2 MiB

The shared HTTP client also applies each caller's existing timeout to the
complete HTTP exchange, including connection attempts, authentication exchanges,
redirects, response headers, and body consumption. Progress does not restart
this budget. The default is five seconds; integrations that specify a longer
timeout retain it, including LLM requests and support-status refreshes.
Per-operation socket timeouts remain in effect. An explicitly disabled timeout
remains disabled; a structured HTTPX timeout uses its read timeout as the total
budget. Exceeding the total budget raises an HTTP timeout error and closes the
response. Each explicit retry by an integration starts a new budget.

Both synchronous and asynchronous callers use asynchronous network I/O.
Cancellation bounds HTTP activity, but system DNS resolution uses operating
system worker threads which cannot be forcibly cancelled. DNS completion and
event-loop shutdown can therefore delay return after the HTTP budget expires.
The timeout is not an unconditional wall-clock limit for the entire calling
function, its local processing, or third-party provider SDKs.

Requests restricted to validated addresses try at most the first 16 addresses
the system resolver returns for a host. All returned addresses are still
validated, but the remaining ones are not used for connecting.

Operator-run crawler-range updates, maintenance scripts, and Sentry deployment
use separate download paths and are outside these shared-client limits.

.. _screenshot-storage:

Storing screenshots in object storage
+++++++++++++++++++++++++++++++++++++

.. versionadded:: 2026.12

Uploaded :ref:`screenshots` are stored using the Django default file storage,
which keeps them in :setting:`DATA_DIR` ``/media`` unless configured otherwise.
To store them in an object storage service such as Amazon S3 or another
S3-compatible service, Google Cloud Storage, or Azure Blob Storage, install the
``storage`` optional dependency, which provides :pypi:`django-storages`, and
configure ``default`` in :setting:`django:STORAGES`:

.. code-block:: python

    STORAGES["default"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": "weblate-media",
            "file_overwrite": False,
        },
    }

The Amazon S3 backend also needs the ``amazon`` optional dependency, Google
Cloud Storage needs the ``google`` one, and Azure Blob Storage needs
:pypi:`azure-storage-blob`, which Weblate does not install. See the
`django-storages documentation <https://django-storages.readthedocs.io/>`_ for
backend options and how credentials are configured.

Weblate needs the following from the storage:

* Existing files must not be overwritten. Uploaded screenshots keep their file
  names, and overwriting would make screenshots with the same name replace each
  other. The Amazon S3 and Google Cloud Storage backends overwrite files by
  default, so set ``file_overwrite`` to ``False``. Weblate reports a warning in
  system checks when the storage overwrites files.
* Use a dedicated bucket or set ``location`` to a dedicated prefix. Weblate
  periodically removes files in :file:`screenshots/` that do not belong to any
  screenshot.
* The bucket does not have to be public. Weblate serves screenshots to users
  after checking their permissions.

To move existing screenshots, copy the content of :setting:`DATA_DIR`
``/media`` to the bucket, keeping the :file:`screenshots/` prefix. When
``location`` is configured, copy the files under that prefix instead. Weblate
stores relative file names, so no database changes are needed.

:ref:`projectbackup` include screenshots from object storage, but
:ref:`automated-backup` does not; use the versioning or backup features of the
storage service instead.

User-uploaded fonts are not affected by this setting, see :ref:`font-storage`.

.. seealso::

   :envvar:`WEBLATE_MEDIA_STORAGE_BACKEND`

.. _font-storage:

Storing fonts in object storage
+++++++++++++++++++++++++++++++

.. versionadded:: 2026.12

Uploaded :ref:`fonts` are stored in :setting:`DATA_DIR` ``/fonts`` unless
``fonts`` is configured in :setting:`django:STORAGES`. To store them in an
object storage service, install the ``storage`` optional dependency and
configure it the same way as :ref:`screenshot-storage`:

.. code-block:: python

    STORAGES["fonts"] = {
        "BACKEND": "storages.backends.s3.S3Storage",
        "OPTIONS": {
            "bucket_name": "weblate-fonts",
            "file_overwrite": False,
        },
    }

The storage has the same requirements as the screenshot storage: it must not
overwrite existing files, and it needs a dedicated bucket or ``location``
prefix, because Weblate periodically removes files that do not belong to any
font.

The :ref:`check-max-size` check needs fonts as local files, so Weblate
downloads each font on first use to :setting:`CACHE_DIR` ``/fonts``. Copies
that were not used for a day are removed, and downloaded again when needed.

To move existing fonts, copy the content of :setting:`DATA_DIR` ``/fonts`` to
the bucket, or under the ``location`` prefix when it is configured. Weblate
stores relative file names, so no database changes are needed.

Neither :ref:`projectbackup` nor :ref:`automated-backup` include fonts from
object storage; use the versioning or backup features of the storage service
instead.

.. seealso::

   :envvar:`WEBLATE_FONTS_STORAGE_BACKEND`

.. _configuration:

Adjusting configuration
-----------------------

.. seealso::

   :ref:`sample-configuration`

Copy :file:`weblate/settings_example.py` to :file:`weblate/settings.py` and
adjust it to match your setup. You will probably want to adjust the following
options:

.. setting:: ADMINS

``ADMINS``

    List of site administrators to receive notifications when something goes
    wrong, for example notifications on failed merges, or Django errors.

    Contact form sends e-mail on these as well unless :setting:`ADMINS_CONTACT`
    is configured.

    .. seealso::

       * :setting:`django:ADMINS`
       * :setting:`ADMINS_CONTACT`
       * :ref:`production-admins`

.. setting:: ALLOWED_HOSTS

``ALLOWED_HOSTS``

    You need to set this to list the hosts your site is supposed to serve. For
    example:

    .. code-block:: python

        ALLOWED_HOSTS = ["demo.weblate.org"]

    Alternatively you can include wildcard:

    .. code-block:: python

        ALLOWED_HOSTS = ["*"]

    .. seealso::

       * :setting:`django:ALLOWED_HOSTS`
       * :envvar:`WEBLATE_ALLOWED_HOSTS`
       * :ref:`production-hosts`

.. setting:: SESSION_ENGINE

``SESSION_ENGINE``

    Configure how your sessions will be stored. In case you keep the default
    database backend engine, you should schedule:
    :command:`weblate clearsessions` to remove stale session data from the
    database.

    If you are using Valkey or Redis as cache (see :ref:`production-cache`) it is
    recommended to use it for sessions as well:

    .. code-block:: python

         SESSION_ENGINE = "django.contrib.sessions.backends.cache"

    Weblate tracks :ref:`active-sessions` separately in its database with
    any Django session engine. The registry stores a random identifier for
    each authenticated session. It does not store Django session keys.
    Apply migrations and restart all application workers together so every
    request checks the registry.

    With signed-cookie sessions, different versions of a cookie issued
    before the upgrade can appear as separate sessions. Use
    :guilabel:`Sign out all other sessions` to revoke all older versions.

    .. seealso::

       * :ref:`django:configuring-sessions`
       * :setting:`django:SESSION_ENGINE`

.. setting:: DATABASES

``DATABASES``

    Connectivity to database server, please check Django's documentation for more
    details.

    .. seealso::

       * :ref:`database-setup`
       * :setting:`django:DATABASES`
       * :doc:`django:ref/databases`

.. setting:: DEBUG

``DEBUG``

    Disable this for any production server. With debug mode enabled, Django will
    show backtraces in case of error to users, when you disable it, errors will
    be sent per e-mail to ``ADMINS`` (see above).

    Debug mode also slows down Weblate, as Django stores much more info
    internally in this case.

    .. seealso::

       * :setting:`django:DEBUG`
       * :ref:`production-debug`

.. setting:: DEFAULT_FROM_EMAIL

``DEFAULT_FROM_EMAIL``

    E-mail sender address for outgoing e-mail, for example registration e-mails.

    .. seealso::

        :setting:`django:DEFAULT_FROM_EMAIL`

.. setting:: SECRET_KEY

``SECRET_KEY``

    Key used by Django to sign some info in cookies, see
    :ref:`production-secret` for more info.

    .. seealso::

        :setting:`django:SECRET_KEY`

.. setting:: SERVER_EMAIL

``SERVER_EMAIL``

    E-mail used as sender address for sending e-mails to the administrator, for
    example notifications on failed merges.

    .. seealso::

        :setting:`django:SERVER_EMAIL`

.. _tables-setup:

Filling up the database
-----------------------

After your configuration is ready, you can run
:wladmin:`migrate` to create the database structure. Now you should be
able to create translation projects using the admin interface.

Once you are done, you should also check the :guilabel:`Performance report` in the
admin interface, which will give you hints of potential non optimal configuration on your
site.

.. seealso::

   * :ref:`config`
   * :ref:`privileges`

.. _production:

Production setup
----------------

For a production setup you should carry out adjustments described in the following sections.
The most critical settings will trigger a warning, which is indicated by an
exclamation mark in the top bar if signed in as a superuser:

.. image:: /screenshots/admin-wrench.webp

It is also recommended to inspect checks triggered by Django (though you might not
need to fix all of them):

.. code-block:: sh

    weblate check --deploy

You can also review the very same checklist at :ref:`manage-performance` in the :ref:`management-interface`.

.. seealso::

    :doc:`django:howto/deployment/checklist`

.. _production-debug:

Disable debug mode
++++++++++++++++++

Disable Django's debug mode (:setting:`DEBUG`) by:

.. code-block:: python

    DEBUG = False

With debug mode on, Django stores all executed queries and shows users backtraces
of errors, which is not desired in a production setup.

.. seealso::

   :ref:`configuration`

.. _production-admins:

Properly configure admins
+++++++++++++++++++++++++

Set the correct admin addresses to the :setting:`ADMINS` setting to define who will receive
e-mails in case something goes wrong on the server, for example:

.. code-block:: python

    ADMINS = ('"Example.org Admin" <admin@example.org>',)

Use a bare e-mail address or enclose the display name in double quotes, as in
the example. Django's SMTP backend rejects unquoted display names containing
periods. A single malformed address can prevent the error e-mail from reaching
any administrator. Run :command:`weblate check --deploy` to check the configuration.

.. seealso::

   :ref:`configuration`

.. _production-site:

Set correct site domain
+++++++++++++++++++++++

Adjust site name and domain in the admin interface, otherwise links in RSS or
registration e-mails will not work. This is configured using
:setting:`SITE_DOMAIN` which should contain site domain name.

.. versionchanged:: 4.2

   Prior to the 4.2 release the Django sites framework was used instead, please
   see :doc:`django:ref/contrib/sites`.

.. seealso::

   * :ref:`production-hosts`
   * :ref:`production-ssl`
   * :setting:`SITE_DOMAIN`
   * :envvar:`WEBLATE_SITE_DOMAIN`
   * :setting:`ENABLE_HTTPS`

.. _production-ssl:

Correctly configure HTTPS
+++++++++++++++++++++++++

It is strongly recommended to run Weblate using the encrypted HTTPS protocol.
After enabling it, you should set :setting:`ENABLE_HTTPS` in the settings:

.. code-block:: python

   ENABLE_HTTPS = True

.. hint::

    You might want to set up HSTS as well, see
    :ref:`django:security-recommendation-ssl` for more details.

.. seealso::

   * :setting:`ENABLE_HTTPS`
   * :ref:`production-hosts`
   * :ref:`production-site`


Set properly SECURE_HSTS_SECONDS
++++++++++++++++++++++++++++++++

If your site is served over SSL, you have to consider setting a value for :setting:`django:SECURE_HSTS_SECONDS`
in the :file:`settings.py` to enable HTTP Strict Transport Security.
By default it's set to 0 as shown below.

.. code-block:: python

   SECURE_HSTS_SECONDS = 0

If set to a non-zero integer value, the :class:`django:django.middleware.security.SecurityMiddleware`
sets the :ref:`django:http-strict-transport-security` header on all responses that do not already have it.

.. warning::

    Setting this incorrectly can irreversibly (for some time) break your site. Read the
    :ref:`django:http-strict-transport-security` documentation first.


.. _production-database:

Use a powerful database engine
++++++++++++++++++++++++++++++

* Please use PostgreSQL for a production environment, see :ref:`database-setup`
  for more info.
* Use adjacent location for running the database server, otherwise the networking
  performance or reliability might ruin your Weblate experience.
* Check the database server performance or tweak its configuration, for example
  using `PGTune <https://pgtune.leopard.in.ua/>`_.
* Weblate deployment checks report non-finite PostgreSQL relation statistics.
  Run ``ANALYZE`` on the reported relations to rebuild corrupted statistics.

.. seealso::

   * :ref:`database-setup`
   * :ref:`database-migration`
   * :ref:`configuration`
   * :doc:`django:ref/databases`

.. _production-cache:

Configure cache
+++++++++++++++

Weblate requires a datastore supporting RESP3: Valkey or Redis 6.0 or later.
Use a maintained server release. Any proxy between Weblate and the datastore
must also support RESP3 and the ``HELLO`` command. This requirement applies to
both caching and the :ref:`Celery task queue <celery>`.

.. versionchanged:: 2026.11.1

   The redis-py dependency now uses RESP3 by default. Older Redis servers and
   incompatible proxies fail with an error such as
   ``unknown command HELLO, with args beginning with: 3,``.
   Upgrade the datastore or proxy to a compatible version.

   In Weblate 2026.11.1, this error can appear as
   ``weblate.C024: Could not use Matplotlib`` during startup because the font
   rendering check accesses the datastore. The cause is Redis compatibility;
   reinstalling Matplotlib does not resolve it. From Weblate 2026.11.2, the
   font rendering check no longer accesses the datastore, but other operations
   that require the datastore still fail with an incompatible server or proxy.

If possible, use Valkey or Redis from Django by adjusting the ``CACHES``
configuration variable, for example:

.. code-block:: python

    CACHES = {
        "default": {
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": "redis://127.0.0.1:6379/0",
            # If redis is running on same host as Weblate, you might
            # want to use unix sockets instead:
            # 'LOCATION': 'unix:///var/run/redis/redis.sock?db=0',
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "PARSER_CLASS": "redis.connection.HiredisParser",
            },
        }
    }

.. hint::

   In case you change settings for the cache, you might need to adjust them for
   Celery as well, see :ref:`celery`.

.. seealso::

   * :ref:`production-cache-avatar`
   * :doc:`django:topics/cache`

.. _production-cache-avatar:

Avatar caching
++++++++++++++

In addition to caching of Django, Weblate performs caching of avatars. It is
recommended to use a separate, file-backed cache for this purpose:

.. code-block:: python

    CACHES = {
        "default": {
            # Default caching backend setup, see above
            "BACKEND": "django_redis.cache.RedisCache",
            "LOCATION": "unix:///var/run/redis/redis.sock?db=0",
            "OPTIONS": {
                "CLIENT_CLASS": "django_redis.client.DefaultClient",
                "PARSER_CLASS": "redis.connection.HiredisParser",
            },
        },
        "avatar": {
            "BACKEND": "django.core.cache.backends.filebased.FileBasedCache",
            "LOCATION": os.path.join(DATA_DIR, "avatar-cache"),
            "TIMEOUT": 604800,
            "OPTIONS": {
                "MAX_ENTRIES": 1000,
            },
        },
    }

.. seealso::

   * :setting:`ENABLE_AVATARS`
   * :setting:`AVATAR_URL_PREFIX`
   * :ref:`avatars`
   * :ref:`production-cache`
   * :doc:`django:topics/cache`

.. _production-email:

Configure e-mail sending
++++++++++++++++++++++++

Weblate needs to send out e-mails on several occasions, and these e-mails should
have a correct sender address, please configure :setting:`SERVER_EMAIL` and
:setting:`DEFAULT_FROM_EMAIL` to match your environment, for example:

.. code-block:: python

    SERVER_EMAIL = "admin@example.org"
    DEFAULT_FROM_EMAIL = "weblate@example.org"


.. note::

   To disable sending e-mails by Weblate set :setting:`django:EMAIL_BACKEND`
   to ``django.core.mail.backends.dummy.EmailBackend``.

   This will disable *all* e-mail delivery including registration or password
   reset e-mails.

.. seealso::

   * :ref:`configuration`
   * :ref:`out-mail`
   * :std:setting:`django:EMAIL_BACKEND`
   * :std:setting:`django:DEFAULT_FROM_EMAIL`
   * :std:setting:`django:SERVER_EMAIL`


.. _production-hosts:

Allowed hosts setup
+++++++++++++++++++

Django requires :setting:`ALLOWED_HOSTS` to hold a list of domain names
your site is allowed to serve, leaving it empty will block any requests.

In case this is not configured to match your HTTP server, you will get errors
like :samp:`Invalid HTTP_HOST header: '1.1.1.1'. You may need to add '1.1.1.1'
to ALLOWED_HOSTS.`

.. hint::

   On Docker container, this is available as :envvar:`WEBLATE_ALLOWED_HOSTS`.

.. seealso::

   * :setting:`ALLOWED_HOSTS`
   * :envvar:`WEBLATE_ALLOWED_HOSTS`
   * :ref:`production-site`

.. _production-secret:

Django secret key
+++++++++++++++++

The :setting:`SECRET_KEY` setting is used by Django to sign cookies, and you should
really generate your own value rather than using the one from the example setup.

You can generate a new key using :program:`weblate-generate-secret-key` shipped
with Weblate.

.. seealso::

    :setting:`SECRET_KEY`

.. _production-cron:

Running maintenance tasks
+++++++++++++++++++++++++

For optimal performance, it is good idea to run some maintenance tasks in the
background. This is automatically done by :ref:`celery` and covers following tasks:

* Configuration health check (hourly).
* Committing pending changes (hourly), see :ref:`lazy-commit` and :wladmin:`commit_pending`.
* Updating component alerts (daily).
* Update remote branches (nightly), see :setting:`AUTO_UPDATE`.
* Translation memory backup to JSON (daily), see :wladmin:`dump_memory`.
* Fulltext and database maintenance tasks (daily and weekly tasks), see :wladmin:`cleanuptrans`.

.. _production-encoding:

System locales and encoding
+++++++++++++++++++++++++++

The system locales should be configured to UTF-8 capable ones. On most Linux
distributions this is the default setting. In case it is not the case on your
system, please change locales to UTF-8 variant.

For example by editing :file:`/etc/default/locale` and setting there
``LANG="C.UTF-8"``.

In some cases the individual services have separate configuration for locales.
This varies between distribution and web servers, so check documentation of
your web server packages for that.

Apache on Ubuntu uses :file:`/etc/apache2/envvars`:

.. code-block:: sh

    export LANG='en_US.UTF-8'
    export LC_ALL='en_US.UTF-8'

Apache on CentOS uses :file:`/etc/sysconfig/httpd` (or
:file:`/opt/rh/httpd24/root/etc/sysconfig/httpd`):

.. code-block:: sh

    LANG='en_US.UTF-8'

.. _production-certs:

Using custom certificate authority
++++++++++++++++++++++++++++++++++

Weblate verifies SSL certificates during HTTP requests. Requests made using
HTTPX2 use the system certificate store, so install custom certificate
authorities there.

Check your distribution documentation for more details. For example, on Debian
this can be done by placing the CA certificate into
:file:`/usr/local/share/ca-certificates/` and running
:command:`update-ca-certificates`.

.. hint::

   The Weblate container does not include it in the search path, you need to
   specify full path to execute it. For example:

   .. code-block:: sh

      docker compose exec -u root weblate /usr/sbin/update-ca-certificates

Once this is done, Weblate HTTPX2 requests and system tools, including Git, will
trust the certificate.

Some integrations, including OAuth and OpenID Connect authentication, use
Requests, which does not use the system certificate store by default. When
these integrations communicate with services using the custom certificate
authority, configure Requests to use the system CA bundle by adding the
following to :file:`settings.py` (the path is Debian-specific):

.. code-block:: python

    import os

    os.environ["REQUESTS_CA_BUNDLE"] = "/etc/ssl/certs/ca-certificates.crt"


.. _server:

Running server
--------------

.. hint::

   In case you are not experienced with services described below, you might want to try :doc:`install/docker`.

You will need several services to run Weblate, the recommended setup consists of:

* Database server (see :ref:`database-setup`)
* Cache server (see :ref:`production-cache`)
* Frontend web server for static files and SSL termination (see :ref:`static-files`)
* WSGI server for dynamic content (see :ref:`uwsgi`)
* Celery for executing background tasks (see :ref:`celery`)

.. note::

   There are some dependencies between the services, for example cache and
   database should be running when starting up Celery or uwsgi processes.

In most cases, you will run all services on single (virtual) server, but in
case your installation is heavy loaded, you can split up the services. The only
limitation on this is that Celery and Wsgi servers need access to
:setting:`DATA_DIR`.

.. note::

   The WSGI process has to be executed under the same user the Celery
   process, otherwise files in the :setting:`DATA_DIR` will be stored with
   mixed ownership, leading to runtime issues.

   See also :ref:`file-permissions` and :ref:`celery`.

Running web server
++++++++++++++++++

Running Weblate is not different from running any other Django based
program. Django is usually executed as WSGI or fcgi (see examples for
different webservers below).

.. note::

   The sample configuration files shown below are maintained in the Weblate
   source tree under :file:`weblate/examples/`. They are included in source
   distributions and in this documentation, but Python wheels only install
   runtime files. When installing Weblate from PyPI, get the matching source
   distribution or source checkout before copying these examples.

For testing purposes, you can use the built-in web server in Django:

.. code-block:: sh

    weblate runserver

.. warning::

    DO NOT USE THIS SERVER IN A PRODUCTION SETTING. It has not gone through
    security audits or performance tests. See also Django documentation on
    :djadmin:`django:runserver`.

.. hint::

   The Django built-in server serves static files only with :setting:`DEBUG`
   enabled as it is intended for development only. For production use, please
   see WSGI setups:

   * :ref:`nginx-granian`
   * :ref:`nginx-gunicorn`
   * :ref:`uwsgi`
   * :ref:`apache`
   * :ref:`apache-gunicorn`
   * :ref:`static-files`

.. _static-files:

Serving static files
++++++++++++++++++++

.. versionchanged:: 5.15.2
   :file:`/media/` is no longer used for serving screenshots.

Django needs to collect its static files in a single directory. To do so,
execute :samp:`weblate collectstatic --noinput`. This will copy the static
files into a directory specified by the :setting:`django:STATIC_ROOT` setting (this defaults to
a ``static`` directory inside :setting:`CACHE_DIR`). Production installations
use content hashes in collected filenames so that updated assets do not reuse
stale browser or proxy caches.

It is recommended to serve static files directly from your web server, you should
use that for the following paths:

:file:`/static/`
    Serves static files for Weblate and the admin interface
    (from defined by :setting:`django:STATIC_ROOT`).
:file:`/favicon.ico`
    Should be rewritten to serve :file:`/static/favicon.ico`.

.. seealso::

   * :ref:`nginx-granian`
   * :ref:`nginx-gunicorn`
   * :ref:`uwsgi`
   * :ref:`apache`
   * :ref:`apache-gunicorn`
   * :doc:`django:howto/deployment/index`
   * :doc:`django:howto/static-files/deployment`

.. _csp:

Content security policy
+++++++++++++++++++++++

The default Weblate configuration enables ``weblate.middleware.SecurityMiddleware``
middleware which sets security related HTTP headers like :http:header:`Content-Security-Policy`
or :http:header:`X-XSS-Protection`. These are by default set up to work with Weblate and its
configuration, but this might need customization for your environment.

.. seealso::

   * :setting:`CSP_SCRIPT_SRC`
   * :setting:`CSP_IMG_SRC`
   * :setting:`CSP_CONNECT_SRC`
   * :setting:`CSP_STYLE_SRC`
   * :setting:`CSP_FONT_SRC`
   * :setting:`CSP_FORM_SRC`

.. _nginx-granian:

Sample configuration for NGINX and Granian
++++++++++++++++++++++++++++++++++++++++++

The following configuration runs Weblate using Granian with the NGINX webserver:

.. literalinclude:: ../../weblate/examples/weblate.nginx.granian.conf
    :language: nginx
    :caption: weblate/examples/weblate.nginx.granian.conf

.. seealso::

   * :ref:`running-granian`
   * https://github.com/emmett-framework/granian
   * :doc:`django:howto/deployment/wsgi/index`

.. _nginx-gunicorn:

Sample configuration for NGINX and Gunicorn
+++++++++++++++++++++++++++++++++++++++++++

The following configuration runs Weblate using Gunicorn under the NGINX webserver
(:file:`weblate/examples/weblate.nginx.gunicorn.conf` in the source tree):

.. literalinclude:: ../../weblate/examples/weblate.nginx.gunicorn.conf
    :language: nginx


.. seealso::

   * :ref:`running-gunicorn`
   * :doc:`django:howto/deployment/wsgi/gunicorn`

.. _uwsgi:

Sample configuration for NGINX and uWSGI
++++++++++++++++++++++++++++++++++++++++


To run production webserver, use the WSGI wrapper installed with Weblate (when
using a Python environment it is installed as
:file:`~/weblate-env/lib/python3.14/site-packages/weblate/wsgi.py`). Don't
forget to set the Python search path to your Python environment as well (for
example using ``virtualenv = /home/user/weblate-env`` in uWSGI).

The following configuration runs Weblate as uWSGI under the NGINX webserver.

Configuration for NGINX (:file:`weblate/examples/weblate.nginx.conf` in the source tree):

.. literalinclude:: ../../weblate/examples/weblate.nginx.conf
    :language: nginx

Configuration for uWSGI (:file:`weblate/examples/weblate.uwsgi.ini` in the source tree):

.. literalinclude:: ../../weblate/examples/weblate.uwsgi.ini
    :language: ini

Set ``py-executable`` to the absolute path of :file:`bin/python` inside the
environment configured by ``virtualenv``. Weblate uses Python's
``sys.executable`` to launch helper processes, including the regular expression
worker and the SSH connection proxy used for Git repositories. With only
``virtualenv`` configured, uWSGI can still set ``sys.executable`` to its own
executable. The helpers can then fail with an error such as
``/usr/bin/uwsgi-core: invalid option -- 'I'``. Restart uWSGI after updating the
configuration.

Open the :ref:`manage-performance` to check for warning ``weblate.W055`` in the
running web process. Running :command:`weblate check --deploy` from a shell
checks the command-line process's interpreter.

.. seealso::

    :doc:`django:howto/deployment/wsgi/uwsgi`

.. _apache:

Sample configuration for Apache
+++++++++++++++++++++++++++++++

It is recommended to use prefork MPM when using WSGI with Weblate.

The following configuration runs Weblate as WSGI, you need to have enabled
``mod_wsgi`` (:file:`weblate/examples/apache.conf` in the source tree):

.. literalinclude:: ../../weblate/examples/apache.conf
    :language: apache

.. note::

    Weblate requires Python 3, so please ensure you are running Python 3
    variant of the modwsgi. Usually it is available as a separate package, for
    example ``libapache2-mod-wsgi-py3``.

    Use matching Python version to install Weblate.

.. seealso::

   * :ref:`production-encoding`
   * :doc:`django:howto/deployment/wsgi/modwsgi`

.. _apache-gunicorn:

Sample configuration for Apache and Gunicorn
++++++++++++++++++++++++++++++++++++++++++++

The following configuration runs Weblate in Gunicorn and Apache 2.4
(:file:`weblate/examples/apache.gunicorn.conf` in the source tree):

.. literalinclude:: ../../weblate/examples/apache.gunicorn.conf
    :language: apache

.. seealso::

   * :ref:`running-gunicorn`
   * :doc:`django:howto/deployment/wsgi/gunicorn`


.. _running-granian:

Sample configuration to start Granian
+++++++++++++++++++++++++++++++++++++

Weblate has `wsgi` optional dependency (see :ref:`python-deps`) that will
install everything you need to run Granian. When installing Weblate you can specify it as:

.. code-block:: shell

   uv pip install Weblate[all,wsgi]

Once you have Granian installed, you can run it. This is usually done at the
system level. The following examples show starting via systemd:

.. literalinclude:: ../../weblate/examples/granian.service
   :caption: /etc/systemd/system/granian.service
   :language: ini

Granian uses worker processes for parallel Python execution, blocking threads
for concurrent WSGI requests, and runtime threads for network I/O. The sample
uses two workers with eight blocking threads each, limits each worker to 16
concurrent connections, and leaves the runtime threads at Granian's default.
Adjust the workers and blocking threads to the available memory, CPU cores, and
database connection limit. Keep the backpressure equal to or higher than the
number of blocking threads.

.. seealso::

   * :ref:`running-granian-asgi`
   * https://github.com/emmett-framework/granian
   * :doc:`django:howto/deployment/wsgi/index`

.. _running-granian-asgi:

Sample configuration to start Granian with ASGI
+++++++++++++++++++++++++++++++++++++++++++++++

.. versionadded:: 2026.8

ASGI deployment is available as an opt-in alternative to WSGI. Install the
``asgi`` optional dependency:

.. code-block:: shell

   uv pip install Weblate[all,asgi]

The following systemd unit runs the Django ASGI application:

.. literalinclude:: ../../weblate/examples/granian-asgi.service
   :caption: /etc/systemd/system/granian-asgi.service
   :language: ini

The sample uses Granian's ASGI interface without lifespan or WebSocket support,
because Weblate currently exposes HTTP only. Weblate's middleware supports both
deployment modes and uses thread-sensitive adapters where it still relies on
synchronous Django APIs. The health check is asynchronous, but most Weblate
views remain synchronous, and CPU-intensive or long-running work should still
be handled by :ref:`celery`.

WSGI remains the default deployment mode. Docker images can opt in to ASGI by
setting :envvar:`WEBLATE_ASGI` to ``1``. Adjust the worker count and
backpressure to the available memory, CPU cores, and database connection limit.

.. seealso::

   * :ref:`running-granian`
   * https://github.com/emmett-framework/granian
   * :doc:`django:howto/deployment/asgi/index`

.. _running-gunicorn:

Sample configuration to start Gunicorn
++++++++++++++++++++++++++++++++++++++

Gunicorn has to be installed separately:

.. code-block:: shell

   uv pip install gunicorn

Once you have Gunicorn installed, you can run it. This is usually done at the
system level. The following examples show starting via systemd:

.. literalinclude:: ../../weblate/examples/gunicorn.socket
   :caption: /etc/systemd/system/gunicorn.socket
   :language: ini

.. literalinclude:: ../../weblate/examples/gunicorn.service
   :caption: /etc/systemd/system/gunicorn.service
   :language: ini

.. seealso::

    :doc:`django:howto/deployment/wsgi/gunicorn`



Running Weblate under path
++++++++++++++++++++++++++

It is recommended to use prefork MPM when using WSGI with Weblate.

A sample Apache configuration to serve Weblate under ``/weblate``. Again using
``mod_wsgi`` (:file:`weblate/examples/apache-path.conf` in the source tree):

.. literalinclude:: ../../weblate/examples/apache-path.conf
    :language: apache

Additionally, you will have to adjust :file:`weblate/settings.py`:

.. code-block:: python

    URL_PREFIX = "/weblate"

.. _celery:

Background tasks using Celery
-----------------------------

Weblate uses Celery to execute regular and background tasks. You are supposed
to run a Celery service that will execute these. For example, it is responsible
for handling following operations (this list is not complete):

* Receiving webhooks from external services (see :ref:`hooks`).
* Running regular maintenance tasks such as backups, cleanups, daily add-ons, or updates
  (see :ref:`backup`, :setting:`BACKGROUND_TASKS`, :ref:`addons`).
* Running :ref:`auto-translation`.
* Sending digest notifications.
* Offloading expensive operations from the WSGI process.
* Committing pending changes (see :ref:`lazy-commit`).

A typical setup using Valkey or Redis as a backend looks like this:

.. code-block:: python

   CELERY_TASK_ALWAYS_EAGER = False
   CELERY_BROKER_URL = "redis://localhost:6379"
   CELERY_RESULT_BACKEND = CELERY_BROKER_URL

.. seealso::

   :ref:`Redis broker configuration in Celery <celery:broker-redis-configuration>`

You should also start the Celery worker to process the tasks and start scheduled
tasks. For debugging or development, this can be done directly on the
command-line:

.. code-block:: sh

   celery --app=weblate.utils worker --beat \
       --queues=celery,notify,memory,translate,backup \
       --prefetch-multiplier=1

Running all queues in one prefork worker shares the initial application memory
between its child processes while retaining parallel task execution. Celery
determines the concurrency from the number of available CPUs by default; use
``--concurrency`` to adjust it for your workload and available memory.

To reduce startup memory usage, Celery workers do not repeat the Django system
checks. The Weblate container runs the more comprehensive
:command:`weblate check --deploy` automatically during container startup. For
other installation methods, run the command after installation, upgrades, or
configuration changes. The checks are also available in the
:ref:`management interface <manage-performance>`.

.. note::

   The Celery process has to be executed under the same user as the WSGI
   process, otherwise files in the :setting:`DATA_DIR` will be stored with
   mixed ownership, leading to runtime issues.

   See also :ref:`file-permissions` and :ref:`server`.

Executing Celery tasks in the WSGI using eager mode
+++++++++++++++++++++++++++++++++++++++++++++++++++

.. note::

   This will have severe performance impact on the web interface, and will
   break features depending on regular trigger (for example committing pending
   changes, digest notifications, or backups).

For development, you might want to use eager configuration, which does process
all tasks in place:

.. code-block:: python

   CELERY_TASK_ALWAYS_EAGER = True
   CELERY_BROKER_URL = "memory://"
   CELERY_TASK_EAGER_PROPAGATES = True

Running Celery as system service
++++++++++++++++++++++++++++++++

Most likely you will want to run Celery as a daemon and that is covered by
:doc:`celery:userguide/daemonizing`. For the most common Linux setup using
systemd, adapt the example files listed below. These examples are maintained in
the Weblate source tree under :file:`weblate/examples/`; Python wheels do not
install these deployment samples.

Systemd unit to be placed as :file:`/etc/systemd/system/celery-weblate.service`:

.. literalinclude:: ../../weblate/examples/celery-weblate.service
    :language: ini

Environment configuration to be placed as :file:`/etc/default/celery-weblate`:

.. literalinclude:: ../../weblate/examples/celery-weblate.conf
    :language: sh

Additional configuration to rotate Celery logs using :command:`logrotate` to be
placed as :file:`/etc/logrotate.d/celery`:

.. literalinclude:: ../../weblate/examples/celery-weblate.logrotate
    :language: text

Periodic tasks using Celery beat
++++++++++++++++++++++++++++++++

Weblate comes with built-in setup for scheduled tasks. The task schedule is
stored in the database and tasks are executed by the Celery beat daemon.

.. hint::

   You can define additional tasks in :file:`settings.py`, for example see
   :ref:`lazy-commit`.

.. _monitoring-celery:

Monitoring Celery status
++++++++++++++++++++++++

You can find current length of the Celery task queues in the
:ref:`management-interface` or you can use :wladmin:`celery_queues` on the
command-line. In case the queue will get too long, you will also get
configuration error in the admin interface.

.. warning::

   The Celery errors are by default only logged into Celery log and are not
   visible to user. In case you want to have overview on such failures, it is
   recommended to configure :ref:`collecting-errors`.

.. seealso::

   * :ref:`monitoring`
   * :ref:`faq-monitoring`
   * :doc:`celery:userguide/configuration`
   * :doc:`celery:userguide/workers`
   * :doc:`celery:userguide/daemonizing`
   * :doc:`celery:userguide/monitoring`
   * :ref:`background-tasks-internals`
   * :wladmin:`celery_queues`

.. _minimal-celery:

Single-process Celery setup
+++++++++++++++++++++++++++

In case you have very limited memory, you might want to reduce number of
Weblate processes. All Celery tasks can be executed in a single process using:

.. code-block:: sh

   celery --app=weblate.utils worker --beat --queues=celery,notify,memory,translate,backup --pool=solo

An installation using Docker can be configured to use a single-process Celery
setup by setting ``CELERY_WORKER_MODE=single``. See
:envvar:`CELERY_WORKER_MODE`.

.. warning::

   This will have a noticeable performance impact on Weblate.

.. _monitoring:

Monitoring Weblate
------------------

Weblate provides the ``/healthz/`` URL to be used in simple health checks, for example
using Kubernetes. The Docker container has built-in health check using this URL.

For monitoring metrics of Weblate you can use the :http:get:`/api/metrics/` API
endpoint. Monitoring tools running locally can retrieve the same metrics using
the :wladmin:`metrics` command.

.. seealso::

   * :ref:`faq-monitoring`
   * :ref:`monitoring-celery`
   * `Weblate plugin for Munin <https://github.com/WeblateOrg/munin>`_

.. _collecting-errors:

Collecting error reports and monitoring performance
---------------------------------------------------

Weblate, as any other software, can fail. In order to collect useful failure
states we recommend to use third party services to collect such information.
This is especially useful in case of failing Celery tasks, which would
otherwise only report error to the logs and you won't get notified on them.
Weblate has support for the following services:

E-mail
++++++

The default Weblate configuration instruments Django to send e-mails upon
server errors via :py:class:`django:django.utils.log.AdminEmailHandler`. This
is the least effort setup, but you should consider other options for privacy
reasons, as the error e-mails might include sensitive data. You can read more on
that in :ref:`django:logging-security-implications`.

To disable this behavior, remove ``mail_admins`` from the
:setting:`django:LOGGING` in Weblate settings, or disable
:envvar:`WEBLATE_ADMIN_NOTIFY_ERROR` in the Docker environment.

.. _sentry-integration:

Sentry
++++++

Weblate has built-in support for `Sentry <https://sentry.io/>`_. To use
it, it's enough to set :setting:`SENTRY_DSN` in the :file:`settings.py`:

.. code-block:: python

   SENTRY_DSN = "https://id@your.sentry.example.com/"

Self-hosted Sentry requires version 26.4.2 or later to ingest streamed spans
from the Python SDK.

Sentry can be also used to monitor performance of Weblate by collecting traces
and profiles for defined percentage of operations. This can be configured using
:setting:`SENTRY_TRACES_SAMPLE_RATE` and :setting:`SENTRY_PROFILES_SAMPLE_RATE`.

Distributed traces inherit their parent's sampling decision. For repository
load, update, and push, component auto-translation, check finalization, and
language consistency tasks, Weblate records the worker spans in one quarter
of sampled parent traces. A sampled HTTP request retains its request and
queue-publish spans even when Weblate skips the worker spans.

For new traces, Weblate's default sampler uses a share of
:setting:`SENTRY_TRACES_SAMPLE_RATE` depending on the operation:

* 100% for the translation editor, including Zen and machine translation requests from the editor.
* 25% for repository load, update, and push, component auto-translation,
  translation check updates and finalization, and language consistency tasks.
* 5% for suggestion cleanup, language statistics parent updates, server metrics requests, and RSS feeds.
* 2% for widget images and their redirects, avatars, JavaScript localization
  catalogs, flags, and proof-of-work verification.
* 1.25% for translation statistics parent updates.
* 20% for all other operations.

An existing ``traces_sampler`` in ``SENTRY_EXTRA_ARGS`` takes precedence over
Weblate's default sampler. Weblate adds span filters for the Celery Beat
scheduler poll and two Django database housekeeping signals to any
``ignore_spans`` rules in ``SENTRY_EXTRA_ARGS``. Exception reporting and
Celery Beat check-ins use their own settings.

Weblate redacts known credential fields, authentication headers, sensitive URL
query parameters, and tokens in invitation and callback URLs. Redaction covers
error reports and streamed spans, including exception messages, serialized
HTTP buffers, and breadcrumbs.
This also applies when :setting:`SENTRY_SEND_PII` is enabled and
after custom ``before_send`` or ``before_send_span`` callbacks run.

When upgrading custom ``SENTRY_EXTRA_ARGS`` from Python SDK 2, replace
``event_scrubber`` with ``data_collection`` or ``before_send``. Replace
``before_send_transaction`` with ``before_send_span`` for span redaction,
``ignore_spans`` to suppress matching spans, or ``traces_sampler`` to control
which traces are collected. To configure a separate callback for Celery Beat
check-ins, use ``before_send_check_in``.

Explicit ``data_collection`` entries in ``SENTRY_EXTRA_ARGS`` override
Weblate's collection defaults for those settings. Weblate applies its
credential redaction after the SDK prepares the payload.

Weblate shortens oversized exception chains before sending them to Sentry,
preserving the original cause and final exception. The report records how many
intermediate exceptions were omitted. Other oversized event data can still
exceed Sentry's payload limits.

.. seealso::

   * `Sentry Performance Monitoring <https://docs.sentry.io/product/sentry-basics/performance-monitoring/>`_
   * `Sentry Profiling <https://docs.sentry.io/product/profiling/>`_

Google Cloud Error Reporting
++++++++++++++++++++++++++++

Weblate can report handled server errors to `Google Cloud Error Reporting`_.
Install Weblate with the ``google-errors`` extra and configure
:setting:`GOOGLE_CLOUD_ERROR_REPORTING` in :file:`settings.py`:

.. code-block:: python

   GOOGLE_CLOUD_ERROR_REPORTING = {
       "project": "your-google-cloud-project",
   }

Weblate automatically reports errors under the ``weblate`` service and uses the
current Weblate version or Git revision as the reported version. These values
can be overridden by setting ``service`` or ``version`` in
:setting:`GOOGLE_CLOUD_ERROR_REPORTING`.

.. _Google Cloud Error Reporting: https://docs.cloud.google.com/error-reporting/docs/grouping-errors

OpenTelemetry
+++++++++++++

Weblate can export backend traces using `OpenTelemetry <https://opentelemetry.io/>`_.
It uses OTLP over HTTP and can send traces to an OpenTelemetry Collector or a
compatible vendor endpoint.

.. code-block:: python

   OPENTELEMETRY_ENABLED = True
   OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT = "https://collector.example.com/v1/traces"
   OPENTELEMETRY_TRACES_SAMPLE_RATE = 0.1

The integration traces Django requests, Celery tasks, Redis, outgoing HTTP
requests, database calls, and Weblate-specific spans. Configure it using
:setting:`OPENTELEMETRY_ENABLED`,
:setting:`OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT`, and
:setting:`OPENTELEMETRY_TRACES_SAMPLE_RATE`.

.. _rollbar-errors:

Rollbar
+++++++

Weblate has built-in support for `Rollbar <https://rollbar.com/>`_. To use
it, it's enough to follow instructions for `Rollbar notifier for Python <https://docs.rollbar.com/docs/python/>`_.

In short, you need to adjust :file:`settings.py`:

.. code-block:: python

    # Add rollbar as last middleware:
    MIDDLEWARE = [
        # … other middleware classes …
        "rollbar.contrib.django.middleware.RollbarNotifierMiddleware",
    ]

    # Configure client access
    ROLLBAR = {
        "access_token": "POST_SERVER_ITEM_ACCESS_TOKEN",
        "environment": "development" if DEBUG else "production",
        "branch": "main",
        "root": "/absolute/path/to/code/root",
    }

Everything else is integrated automatically, you will now collect both server
and client side errors.

.. note::

    Error logging also includes exceptions that were gracefully handled, but
    might indicate a problem - such as failed parsing of an uploaded file.

.. _graylog:

Graylog log management
++++++++++++++++++++++

.. versionadded:: 5.9

Weblate can be configured to log using the GELF TCP protocol. This was developed
for Graylog integration, but can be used with any compliant logging platform.

The configuration boilerplate is included in :ref:`sample-configuration`, for
Docker this can be configured using :envvar:`WEBLATE_LOG_GELF_HOST`.

Migrating Weblate to another server
-----------------------------------

Migrating Weblate to another server should be pretty easy, however it stores
data in few locations which you should migrate carefully. The best approach is
to stop Weblate for the migration.

Migrating database
++++++++++++++++++

The most straightforward approach is to use database native tools, as they are
usually the most effective (e.g. :command:`pg_dump`). Alternatively you can use
replication if your database supports it.

.. seealso::

   Migrating between databases described in :ref:`database-migration`.

Migrating VCS repositories
++++++++++++++++++++++++++

The VCS repositories stored under :setting:`DATA_DIR` need to be migrated as
well. You can simply copy them or use :command:`rsync` to do the migration
more effectively.

Other notes
+++++++++++

Don't forget to move other services Weblate might have been using like
Valkey, Redis, Cron jobs or custom authentication backends.
