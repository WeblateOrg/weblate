Installing using Docker
=======================

With dockerized Weblate deployment you can get your personal Weblate instance
up and running in seconds. All of Weblate's dependencies are already included.
PostgreSQL is set up as the default database and Valkey as a caching backend.

.. include:: steps/hw.rst

.. _docker-deploy:

Installation
------------

.. hint::

   The following examples assume you have a working Docker environment, with
   ``docker-compose-plugin`` installed. Please check the Docker documentation
   for instructions.

This creates a Weblate deployment server via HTTP, so you should place it
behind HTTPS terminating proxy. You can also deploy with a HTTPS proxy, see
:ref:`docker-https-portal`. For larger setups, please see
:ref:`docker-scaling`.

1. Clone the weblate-docker repo:

   .. code-block:: sh

        git clone https://github.com/WeblateOrg/docker-compose.git weblate-docker
        cd weblate-docker

   .. note::

      The Docker Compose files are example deployment configurations. Operators
      typically customize them for their own deployment and maintain those local
      changes. Weblate application updates are delivered through Docker image
      tags; there is no release-bound update path for customized Compose files.

2. Create a :file:`docker-compose.override.yml` file with your settings.
   See :ref:`docker-environment` for full list of environment variables.

   .. literalinclude:: ../../../weblate/examples/docker-compose.yml
      :language: yaml

   .. note::

        If :envvar:`WEBLATE_ADMIN_PASSWORD` is not set, the admin user is created with
        a random password shown on first startup.

        The provided example makes Weblate listen on port 80, edit the port
        mapping in the :file:`docker-compose.override.yml` file to change it.

3. Start Weblate containers:

   .. code-block:: sh

        docker compose up

Enjoy your Weblate deployment, it's accessible on port 80 of the ``weblate`` container.

.. seealso::

   :ref:`invoke-manage`

Choosing Docker image registry
------------------------------

Weblate containers are published to following registries:

* Docker Hub, see https://hub.docker.com/r/weblate/weblate
* GitHub Packages registry, see https://github.com/WeblateOrg/docker/pkgs/container/weblate

.. note::

   All examples currently fetch images from Docker Hub, please adjust the
   configuration accordingly to use a different registry.

Choosing Docker image tag
-------------------------

Please choose a tag that matches your environment and expectations:

+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
| Tag name                                | Description                                                                                                | Use case                                                                    |
+=========================================+============================================================================================================+=============================================================================+
|``latest``                               | Weblate stable release, matches latest tagged release                                                      | Rolling updates in a production environment                                 |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``<YEAR>``                               | Weblate stable release                                                                                     | Rolling updates within a calendar year in a production environment          |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``<YEAR>.<MONTH>``                       | Weblate stable release                                                                                     | Rolling updates within a monthly release in a production environment        |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``<YEAR>.<MONTH>.<PATCH>.<BUILD>``       | Weblate stable release                                                                                     | Well defined deploy in a production environment                             |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``edge``                                 | Weblate stable release with development changes in the Docker container (for example updated dependencies) | Rolling updates in a staging environment                                    |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``edge-<DATE>-<SHA>``                    | Weblate stable release with development changes in the Docker container (for example updated dependencies) | Well defined deploy in a staging environment                                |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``bleeding``                             | Development version Weblate from Git                                                                       | Rolling updates to test upcoming Weblate features                           |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+
|``bleeding-<DATE>-<SHA>``                | Development version Weblate from Git                                                                       | Well defined deploy to test upcoming Weblate features                       |
+-----------------------------------------+------------------------------------------------------------------------------------------------------------+-----------------------------------------------------------------------------+

Every image is tested by our CI before it gets published, so even the `bleeding` version should be quite safe to use.

Full list of published tags can be found at `GitHub Packages`_

.. _GitHub Packages: https://github.com/WeblateOrg/docker/pkgs/container/weblate/versions?filters%5Bversion_type%5D=tagged

.. _docker-ssl:

Docker container with HTTPS support
-----------------------------------

Please see :ref:`docker-deploy` for generic deployment instructions, this
section only mentions differences compared to it.


.. _docker-ssl-proxy:

SSL terminating proxy
+++++++++++++++++++++

SSL can be terminated outside Weblate container. To make this work well
together, several headers need to be passed to the container so that it is
aware of its actual environment. In more detail, these headers are described in
:ref:`reverse-proxy`.

.. code-block:: nginx
   :caption: Example nginx reverse proxy configuration for a Docker container.

   location / {
       proxy_pass http://127.0.0.1:8080;
       proxy_read_timeout 3600s;
       proxy_set_header Host $host;
       proxy_set_header X-Forwarded-Proto https;
       proxy_set_header X-Real-IP $remote_addr;
       proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
       proxy_set_header X-Forwarded-Host $server_name;
   }

.. code-block:: sh
   :caption: Docker container environment for external SSL termination.

   WEBLATE_ENABLE_HTTPS=1
   WEBLATE_IP_PROXY_HEADER=HTTP_X_FORWARDED_FOR
   WEBLATE_TRUSTED_PROXY_ADDRESSES=192.0.2.10

Replace the example trusted proxy address with the address or network of the
reverse proxy as seen by the Weblate container. Make sure that untrusted
clients cannot reach a published container port by bypassing the reverse
proxy.

If the reverse proxy runs on the Docker host, you can give the host gateway a
persistent name in :file:`docker-compose.override.yml` and trust that name:

.. code-block:: yaml

   services:
     weblate:
       extra_hosts:
         - "host.docker.internal:host-gateway"
       environment:
         WEBLATE_TRUSTED_PROXY_ADDRESSES: host.docker.internal

Using own SSL certificates
++++++++++++++++++++++++++

In case you have own SSL certificate you want to use, simply place the files
into the Weblate data volume (see :ref:`docker-volume`):

* :file:`ssl/fullchain.pem` containing the certificate including any needed CA certificates
* :file:`ssl/privkey.pem` containing the private key

Both of these files must be owned by the same user as the one starting the docker container and have file mask set to ``600`` (readable and writable only by the owning user).

Additionally, Weblate container will now accept SSL connections on port 4443,
you will want to include the port forwarding for HTTPS in docker compose override:

.. code-block:: yaml

     version: '3'
     services:
       weblate:
         ports:
           - 80:8080
           - 443:4443

If you already host other sites on the same server, it is likely ports ``80`` and ``443`` are used by a reverse proxy, such as NGINX. To pass the HTTPS connection from NGINX to the docker container, you can use the following configuration:

.. code-block:: nginx

    server {
        listen 443 ssl;
        listen [::]:443 ssl;

        server_name <SITE_URL>;
        ssl_certificate /etc/letsencrypt/live/<SITE>/fullchain.pem;
        ssl_certificate_key /etc/letsencrypt/live/<SITE>/privkey.pem;

        location / {
                proxy_set_header HOST $host;
                proxy_set_header X-Forwarded-Proto https;
                proxy_set_header X-Real-IP $remote_addr;
                proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
                proxy_set_header X-Forwarded-Host $server_name;
                proxy_pass https://127.0.0.1:<EXPOSED_DOCKER_PORT>;
        }
    }

Replace ``<SITE_URL>``, ``<SITE>`` and ``<EXPOSED_DOCKER_PORT>`` with actual values from your environment.


.. _docker-custom-ca:

Trusting custom CA certificates
+++++++++++++++++++++++++++++++

.. versionadded:: 2026.11

When Weblate connects to services secured by certificates issued by a private
certificate authority (for example an internal SMTP, LDAP, or Git server),
place the CA certificates into the Weblate data volume (see :ref:`docker-volume`):

* :file:`ssl/ca-certificates/` containing one or more ``.crt`` files in PEM format

On every container start, the certificates are combined with the system CA
bundle and made available to Python (``requests``), OpenSSL, libcurl, and Git
via ``REQUESTS_CA_BUNDLE``, ``SSL_CERT_FILE``, ``CURL_CA_BUNDLE``, and
``GIT_SSL_CAINFO``. The system trust store is not modified, and removing a
``.crt`` file from the directory removes it from the bundle on the next
start.

.. note::

   Only files with the ``.crt`` extension are picked up.

.. note::

   Weblate runs repository operations (clone, fetch, push) with a cleaned-up
   environment, but passes the CA certificate variables (``SSL_CERT_FILE``,
   ``SSL_CERT_DIR``, ``GIT_SSL_CAINFO``, ``GIT_SSL_CAPATH``,
   ``REQUESTS_CA_BUNDLE`` and ``CURL_CA_BUNDLE``) through to Git and other
   subprocesses, so HTTPS Git remotes trust the CA as well.


.. _docker-https-portal:

Automatic SSL certificates using Let’s Encrypt
++++++++++++++++++++++++++++++++++++++++++++++

In case you want to use `Let’s Encrypt <https://letsencrypt.org/>`_
automatically generated SSL certificates on public installation, you need to
add a reverse HTTPS proxy an additional Docker container, `https-portal
<https://hub.docker.com/r/steveltn/https-portal/>`_ will be used for that.
This is made use of in the :file:`docker-compose-https.yml` file. Then create
a :file:`docker-compose-https.override.yml` file with your settings:

.. code-block:: yaml

    version: '3'
    services:
      weblate:
        environment:
          WEBLATE_EMAIL_HOST: smtp.example.com
          WEBLATE_EMAIL_HOST_USER: user
          WEBLATE_EMAIL_HOST_PASSWORD: pass
          WEBLATE_SITE_DOMAIN: weblate.example.com
          WEBLATE_ADMIN_PASSWORD: password for admin user
      https-portal:
        environment:
          DOMAINS: 'weblate.example.com -> http://weblate:8080'

Whenever invoking :program:`docker compose` you need to pass both files to it,
and then do:

.. code-block:: console

    docker compose -f docker-compose-https.yml -f docker-compose-https.override.yml build
    docker compose -f docker-compose-https.yml -f docker-compose-https.override.yml up

.. _upgrading-docker:

Upgrading the Docker container
------------------------------

Usually it is good idea to only update the Weblate container and keep the PostgreSQL
container at the version you have, as upgrading PostgreSQL is quite painful and in most
cases does not bring many benefits.

You can do this by sticking with the existing docker-compose and just pull
the latest images and then restart:

.. code-block:: sh

   # Fetch latest versions of the images
   docker compose pull
   # Stop and destroy the containers
   docker compose down
   # Spawn new containers in the background
   docker compose up -d
   # Follow the logs during upgrade
   docker compose logs -f

The Weblate database should be automatically migrated on first startup, and there
should be no need for additional manual actions.

.. note::

    Direct upgrades are only supported for releases from the current or previous
    calendar year. If you need to upgrade from an older release, upgrade first
    to an intermediate version listed in :ref:`version-specific-instructions`.

If you use the example Compose files without local changes, you can also
review updates in the ``docker-compose`` repository, though this is not needed
for most Weblate upgrades. Customized Compose files need to be maintained as
part of your deployment. See :ref:`docker-postgres-upgrade` for upgrading the
PostgreSQL server.

.. _docker-postgres-upgrade:

Upgrading PostgreSQL container
++++++++++++++++++++++++++++++

.. note::

   PostgreSQL 18 changed the default data directory inside the container. A
   common older setup mounted the database volume at
   ``/var/lib/postgresql/data``, while PostgreSQL 18 now uses
   ``/var/lib/postgresql`` by default.

   If you are upgrading from an older version, either update the mount target
   in your Docker configuration to the new path, or keep the old mount target
   and set ``PGDATA`` accordingly.

   Leaving the old mount target unchanged without setting ``PGDATA`` can cause
   PostgreSQL to write its data outside the persisted volume.

   See `PGDATA documentation <https://hub.docker.com/_/postgres#pgdata>`_ for
   more information.

PostgreSQL containers do not support automatic upgrading between version, you
need to perform the upgrade manually. Following steps show one of the options
of upgrading.

.. seealso::

   https://github.com/docker-library/postgres/issues/37

1. Stop Weblate container:

   .. code-block:: shell

      docker compose stop weblate cache

2. Backup the database:

   .. code-block:: shell

      docker compose exec database pg_dumpall --clean --if-exists --username weblate > backup.sql

3. Stop the database container:

   .. code-block:: shell

      docker compose stop database

4. Remove the PostgreSQL volume:

   .. code-block:: shell

      docker compose rm -v database
      docker volume remove weblate-docker_postgres-data

   .. hint::

      The volume name contains name of the Docker Compose project, which is by
      default the directory name what is ``weblate-docker`` in this documentation.

5. Adjust :file:`docker-compose.yml` to use new PostgreSQL version.

6. Start the database container:

   .. code-block:: shell

      docker compose up -d database

7. Restore the database from the backup:

   .. code-block:: shell

      cat backup.sql | docker compose exec -T database psql --username weblate --dbname weblate

   .. hint::

      Please check that the database name matches :envvar:`POSTGRES_DB`.

8. (Optional) Update password for the Weblate user. This might be needed when migrating to PostgreSQL 14 or 15 as way of storing passwords has been changed:

   .. code-block:: shell

      docker compose exec -T database psql --username weblate --dbname weblate -c "ALTER USER weblate WITH PASSWORD 'weblate'"

   .. hint::

      Please check that the database name matches :envvar:`POSTGRES_DB`.

9. Start all remaining containers:

   .. code-block:: shell

      docker compose up -d

.. _docker-admin-login:

Admin sign in
-------------

After container setup, you can sign in as `admin` user with password provided
in :envvar:`WEBLATE_ADMIN_PASSWORD`, or a random password generated on first
start if that was not set.

To reset `admin` password, restart the container with
:envvar:`WEBLATE_ADMIN_PASSWORD` set to new password.

.. seealso::

   * :envvar:`WEBLATE_ADMIN_PASSWORD`
   * :envvar:`WEBLATE_ADMIN_NAME`
   * :envvar:`WEBLATE_ADMIN_EMAIL`

Number of processes and memory consumption
------------------------------------------

The number of worker processes for both the web application and Celery is
determined automatically based on number of CPUs. This works well for most
cloud virtual machines as these typically have few CPUs and good amount of
memory.

By default, one combined Celery worker handles all task queues using a prefork
pool with three times :envvar:`WEBLATE_WORKERS` processes. Sharing the initial
application memory between all Celery workers reduces memory usage while the
higher process count increases task throughput.

In case you have a lot of CPU cores and hit out of memory issues, try reducing
number of workers:

.. code-block:: yaml

    environment:
      WEBLATE_WORKERS: 2

You can fine-tune the combined worker:

.. code-block:: yaml

    environment:
      CELERY_COMBINED_OPTIONS: --concurrency 12 --prefetch-multiplier 1

Alternatively, use the split mode to run and fine-tune individual worker
categories:

.. code-block:: yaml

    environment:
      CELERY_WORKER_MODE: split
      WEB_WORKERS: 4
      WEB_BLOCKING_THREADS: 4
      CELERY_MAIN_OPTIONS: --concurrency 2 --prefetch-multiplier 1
      CELERY_NOTIFY_OPTIONS: --concurrency 1 --prefetch-multiplier 4
      CELERY_MEMORY_OPTIONS: --concurrency 1 --prefetch-multiplier 1
      CELERY_TRANSLATE_OPTIONS: --concurrency 1 --prefetch-multiplier 1
      CELERY_BACKUP_OPTIONS: --concurrency 1 --prefetch-multiplier 1

The prefetch multiplier controls how many tasks each worker execution slot can
reserve. The default of one avoids reserving additional long-running or
payload-heavy tasks. The notification worker uses four in this example because
its short tasks can benefit from buffering. Increase the value only after
measuring queue latency and worker memory usage.

Memory usage can be further reduced by running Celery in a single process:

.. code-block:: yaml

    environment:
      CELERY_WORKER_MODE: single

.. seealso::

   * :envvar:`WEBLATE_WORKERS`
   * :envvar:`CELERY_WORKER_MODE`
   * :envvar:`CELERY_COMBINED_OPTIONS`
   * :envvar:`CELERY_MAIN_OPTIONS`
   * :envvar:`CELERY_NOTIFY_OPTIONS`
   * :envvar:`CELERY_MEMORY_OPTIONS`
   * :envvar:`CELERY_TRANSLATE_OPTIONS`
   * :envvar:`CELERY_BACKUP_OPTIONS`
   * :envvar:`CELERY_BEAT_OPTIONS`
   * :envvar:`CELERY_SINGLE_OPTIONS`
   * :envvar:`WEBLATE_ASGI`
   * :envvar:`WEB_WORKERS`
   * :envvar:`WEB_BLOCKING_THREADS`

.. _docker-scaling:

Scaling horizontally
--------------------

.. versionadded:: 4.6

You can run multiple Weblate containers to scale the service horizontally. The
:file:`/app/data` volume has to be shared by all containers, it is recommended
to use cluster filesystem such as GlusterFS for this. The :file:`/app/cache`
volume should be separate for each container.

Each Weblate container has defined role using :envvar:`WEBLATE_SERVICE`
environment variable. Please follow carefully the documentation as some of the
services should be running just once in the cluster, and the order of the
services matters as well.

You can find example setup in the ``docker-compose`` repo as
`docker-compose-split.yml
<https://github.com/WeblateOrg/docker-compose/blob/main/docker-compose-split.yml>`__.

.. _docker-startup-warnings:

Startup configuration warnings
------------------------------

The Docker container records actionable configuration warnings from startup
in the shared :file:`/app/data` volume. They are shown by
:command:`weblate check --deploy` and in the :ref:`manage-performance`
management interface, in addition to being written to the container log.

Each container reports its warnings separately. This keeps warnings from
containers with different :envvar:`WEBLATE_SERVICE` roles visible in a
horizontally scaled deployment. Reports are refreshed while their container is
running and are removed during an orderly container shutdown. Reports left by
an abrupt shutdown expire after five minutes, and stale report files are
cleaned up automatically by later container startups.

.. _docker-environment:

Docker environment variables
----------------------------

Many of Weblate's :ref:`config` can be set in the Docker container using
the environment variables described below.

If you need to define a setting not exposed through Docker environment
variables, see :ref:`docker-custom-config`.

.. _docker-secrets:

Passing secrets
+++++++++++++++

.. versionadded:: 5.0

Weblate container supports passing secrets as files. To utilize that, append
``_FILE`` suffix to the environment variable and pass secret file via Docker.

Related :file:`docker-compose.yml` might look like:

.. code-block:: yaml

   services:
      weblate:
         environment:
            POSTGRES_PASSWORD_FILE: /run/secrets/db_password
         secrets:
            - db_password
      database:
         environment:
            POSTGRES_PASSWORD_FILE: /run/secrets/db_password
         secrets:
            - db_password


   secrets:
      db_password:
        file: db_password.txt

.. seealso::

   `How to use secrets in Docker Compose <https://docs.docker.com/compose/how-tos/use-secrets/>`_

Generic settings
++++++++++++++++

.. envvar:: WEBLATE_SECRET_KEY

   .. versionadded:: 2026.12

   Configures Django's :setting:`SECRET_KEY`. You can provide the key directly
   or use ``WEBLATE_SECRET_KEY_FILE`` to read it from a mounted secret file:

   .. code-block:: yaml

      environment:
        WEBLATE_SECRET_KEY_FILE: /run/secrets/weblate_secret_key

   The file variant takes precedence over the direct value. If the resolved key
   is empty or neither variable is configured, Weblate reads :file:`/app/data/secret`.
   An unreadable file configured through ``WEBLATE_SECRET_KEY_FILE`` causes a
   configuration error.

   Keep the key stable across container restarts and use the same key for all
   containers in the deployment to preserve sessions and signed links.

   .. seealso::

      :ref:`docker-secrets`

.. envvar:: WEBLATE_DEBUG

    Configures Django debug mode using :setting:`DEBUG`.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_DEBUG: 1

    .. seealso::

            :ref:`production-debug`

.. envvar:: WEBLATE_LOGLEVEL

    Configures the logging verbosity. Set this to ``DEBUG`` to get more detailed logs.

    Defaults to ``INFO`` when :envvar:`WEBLATE_DEBUG` is turned off, ``DEBUG`` is used when debug mode is turned on.

    For more silent logging use ``ERROR`` or ``WARNING``.

.. envvar:: WEBLATE_LOGLEVEL_DATABASE

    Configures the logging of the database queries verbosity.

.. envvar:: WEBLATE_LOG_GELF_HOST

   .. versionadded:: 5.9

   Configures remote logging using GELF TCP connection. Can be used to integrate with Graylog.

.. envvar:: WEBLATE_LOG_GELF_PORT

   .. versionadded:: 5.9

   Use custom port for :envvar:`WEBLATE_LOG_GELF_HOST`, defaults to 12201.

.. envvar:: WEBLATE_SITE_TITLE

    Changes the site-title shown in the header of all pages.

.. envvar:: WEBLATE_SITE_DOMAIN

   Configures the site domain. This parameter is required and accepts a
   hostname or IPv4 address.

   Include a port between 1 and 65535 if using a non-standard one. IPv6
   addresses are not currently supported.

   **Example:**

   .. code-block:: yaml

      environment:
        WEBLATE_SITE_DOMAIN: example.com:8080

   .. seealso::

      * :ref:`production-site`
      * :setting:`SITE_DOMAIN`

.. envvar:: WEBLATE_INACTIVE_ACCOUNT_EXPIRY

   Configures :setting:`INACTIVE_ACCOUNT_EXPIRY` in days. The default of ``0``
   disables automatic account removal.

.. envvar:: WEBLATE_ADMIN_NAME
.. envvar:: WEBLATE_ADMIN_EMAIL

    Configures the site-admin's name and e-mail. It is used for both
    :setting:`ADMINS` setting and creating `admin` user (see
    :envvar:`WEBLATE_ADMIN_PASSWORD` for more info on that).

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_ADMIN_NAME: Weblate admin
          WEBLATE_ADMIN_EMAIL: noreply@example.com

    .. seealso::

       * :ref:`docker-admin-login`
       * :ref:`production-admins`
       * :setting:`ADMINS`

.. envvar:: WEBLATE_ADMIN_PASSWORD

    Sets the password for the `admin` user.

    * If not set and `admin` user does not exist, it is created with a random
      password shown on first container startup.
    * If not set and `admin` user exists, no action is performed.
    * If set the `admin` user is adjusted on every container startup to match
      :envvar:`WEBLATE_ADMIN_PASSWORD`, :envvar:`WEBLATE_ADMIN_NAME` and
      :envvar:`WEBLATE_ADMIN_EMAIL`.

    .. warning::

        It might be a security risk to store password in the configuration
        file. Consider using this variable only for initial setup (or let
        Weblate generate random password on initial startup) or for password
        recovery.

    .. seealso::

        * :ref:`docker-admin-login`
        * :ref:`docker-secrets`
        * :envvar:`WEBLATE_ADMIN_PASSWORD`
        * :envvar:`WEBLATE_ADMIN_NAME`
        * :envvar:`WEBLATE_ADMIN_EMAIL`

.. envvar:: WEBLATE_ADMIN_NOTIFY_ERROR

   Whether to send e-mail to admins upon server error. Turned on by default.

   You might want to use other error collection like Sentry or Rollbar and turn this off.

   .. seealso::

      * :ref:`django:logging-security-implications`
      * :envvar:`ROLLBAR_KEY`
      * :envvar:`SENTRY_DSN`

.. envvar:: WEBLATE_SERVER_EMAIL

    The email address that error messages are sent from.

    .. seealso::

       * :std:setting:`django:SERVER_EMAIL`
       * :ref:`production-email`

.. envvar:: WEBLATE_DEFAULT_FROM_EMAIL

    Configures the address for outgoing e-mails.

    .. seealso::

       * :std:setting:`django:DEFAULT_FROM_EMAIL`
       * :ref:`production-email`

.. envvar:: WEBLATE_ADMINS_CONTACT

   Configures :setting:`ADMINS_CONTACT`.

.. envvar:: WEBLATE_CONTACT_FORM

     Configures contact form behavior, see :setting:`CONTACT_FORM`.

.. envvar:: WEBLATE_ALLOWED_HOSTS

    Configures allowed HTTP hostnames using :setting:`ALLOWED_HOSTS`.

    Defaults to ``*`` which allows all hostnames.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_ALLOWED_HOSTS: weblate.example.com,example.com

    .. seealso::

        * :setting:`ALLOWED_HOSTS`
        * :ref:`production-hosts`
        * :ref:`production-site`

.. envvar:: WEBLATE_REGISTRATION_OPEN

    Configures whether registrations are open by toggling :std:setting:`REGISTRATION_OPEN`.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_REGISTRATION_OPEN: 0

.. envvar:: WEBLATE_REGISTRATION_CAPTCHA

   .. versionadded:: 5.10

   Configures whether captcha is used for registration and other unauthenticated actions, see :std:setting:`REGISTRATION_CAPTCHA`.

   **Example:**

   .. code-block:: yaml

      environment:
        WEBLATE_REGISTRATION_CAPTCHA: 0

.. envvar:: WEBLATE_REGISTRATION_ALLOW_BACKENDS

   Configure which authentication methods can be used to create new account via
   :setting:`REGISTRATION_ALLOW_BACKENDS`.

   **Example:**

   .. code-block:: yaml

        environment:
          WEBLATE_REGISTRATION_OPEN: 0
          WEBLATE_REGISTRATION_ALLOW_BACKENDS: azuread-oauth2,azuread-tenant-oauth2


.. envvar:: WEBLATE_REGISTRATION_REBIND

   .. versionadded:: 4.16

   Configures :std:setting:`REGISTRATION_REBIND`.

.. envvar:: WEBLATE_REGISTRATION_ALLOW_DISPOSABLE_EMAILS

   .. versionadded:: 5.16.1

   Configures :setting:`REGISTRATION_ALLOW_DISPOSABLE_EMAILS`.

   **Example:**

   .. code-block:: yaml

      environment:
        WEBLATE_REGISTRATION_ALLOW_DISPOSABLE_EMAILS: 1

.. envvar:: WEBLATE_PROJECT_WEB_RESTRICT_PRIVATE

   .. versionadded:: 5.17

   Configures :setting:`PROJECT_WEB_RESTRICT_PRIVATE`.

   Defaults to enabled.

.. envvar:: WEBLATE_PROJECT_WEB_RESTRICT_ALLOWLIST

   .. versionadded:: 5.17

   Configures :setting:`PROJECT_WEB_RESTRICT_ALLOWLIST`.

   Expects a comma-separated list of trusted project slugs.

.. envvar:: WEBLATE_WEBHOOK_RESTRICT_PRIVATE

   .. versionadded:: 5.17

   Configures :setting:`WEBHOOK_RESTRICT_PRIVATE`.

   Defaults to enabled.

.. envvar:: WEBLATE_WEBHOOK_PRIVATE_ALLOWLIST

   .. versionadded:: 5.17

   Configures :setting:`WEBHOOK_PRIVATE_ALLOWLIST`.

   Expects a comma-separated list of trusted hostnames or domains.

.. envvar:: WEBLATE_ALLOWED_ASSET_SIZE

   .. versionadded:: 2025.7

   Configures :setting:`ALLOWED_ASSET_SIZE`.

.. envvar:: WEBLATE_ASSET_RESTRICT_PRIVATE

   .. versionadded:: 2025.5

   Configures :setting:`ASSET_RESTRICT_PRIVATE`.

   Defaults to enabled.

.. envvar:: WEBLATE_ASSET_PRIVATE_ALLOWLIST

   .. versionadded:: 2025.5

   Configures :setting:`ASSET_PRIVATE_ALLOWLIST`.

   Expects a comma-separated list of trusted hostnames or domains.

.. envvar:: WEBLATE_TIME_ZONE

    Configures the used time zone in Weblate, see :std:setting:`django:TIME_ZONE`.

    .. note::

       To change the time zone of the Docker container itself, use the ``TZ``
       environment variable.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_TIME_ZONE: Europe/Prague

.. envvar:: WEBLATE_ENABLE_HTTPS

    Makes Weblate assume it is operated behind a reverse HTTPS proxy, it makes
    Weblate use HTTPS in e-mail and API links or set secure flags on cookies.

    .. hint::

        Please see :setting:`ENABLE_HTTPS` documentation for possible caveats.

    .. note::

        This does not make the Weblate container accept HTTPS connections, you
        need to configure that as well, see :ref:`docker-ssl` for examples.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_ENABLE_HTTPS: 1

    .. seealso::

       * :setting:`ENABLE_HTTPS`
       * :ref:`production-site`
       * :envvar:`WEBLATE_SECURE_PROXY_SSL_HEADER`

.. envvar:: WEBLATE_NGINX_IPV6

   .. versionadded:: 5.17

   Controls whether the bundled NGINX listens on IPv6 addresses.

   Supported values are:

   * ``auto`` to enable IPv6 listeners only when IPv6 is available in the
     container runtime. This is the default.
   * ``on`` to always enable IPv6 listeners.
   * ``off`` to disable IPv6 listeners.

   **Example:**

   .. code-block:: yaml

      environment:
        WEBLATE_NGINX_IPV6: auto

.. envvar:: WEBLATE_IP_PROXY_HEADER

    Lets Weblate fetch the IP address from any given HTTP header. Use this when using
    a reverse proxy in front of the Weblate container.

    Enables :setting:`IP_BEHIND_REVERSE_PROXY` and sets :setting:`IP_PROXY_HEADER`.

    When set to ``HTTP_X_FORWARDED_FOR``, the bundled nginx resolves the client
    address using :envvar:`WEBLATE_TRUSTED_PROXY_ADDRESSES`, uses that address
    in its logs, and forwards one normalized address to Weblate.

    .. versionchanged:: 2026.9

       The bundled nginx no longer trusts ``X-Forwarded-For`` from all network
       addresses. Trusted proxy addresses have to be configured explicitly.

    .. note::

        The format must conform to Django's expectations. Django
        `transforms <https://docs.djangoproject.com/en/2.2/ref/request-response/#django.http.HttpRequest.META>`_
        raw HTTP header names as follows:

        - converts all characters to uppercase
        - replaces any hyphens with underscores
        - prepends ``HTTP_`` prefix

        So ``X-Forwarded-For`` would be mapped to ``HTTP_X_FORWARDED_FOR``.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_IP_PROXY_HEADER: HTTP_X_FORWARDED_FOR
          WEBLATE_TRUSTED_PROXY_ADDRESSES: "192.0.2.10 2001:db8::/64 proxy"

.. envvar:: WEBLATE_TRUSTED_PROXY_ADDRESSES

    .. versionadded:: 2026.9

    Configures the IPv4 or IPv6 addresses, networks, or hostnames of reverse
    proxies trusted by the bundled nginx to supply ``X-Forwarded-For``. Separate
    multiple values by whitespace.

    This setting is used only when :envvar:`WEBLATE_IP_PROXY_HEADER` is
    ``HTTP_X_FORWARDED_FOR``. If the list is empty, nginx uses the immediate TCP
    peer in its logs and forwards that address to Weblate.

    Only list proxies under your control, and do not expose the Weblate
    container through a path which bypasses them.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_IP_PROXY_HEADER: HTTP_X_FORWARDED_FOR
          WEBLATE_TRUSTED_PROXY_ADDRESSES: "192.0.2.10 2001:db8::/64 proxy"

.. envvar:: WEBLATE_IP_PROXY_OFFSET

    .. versionadded:: 5.0.1

    Configures :setting:`IP_PROXY_OFFSET`.

    When :envvar:`WEBLATE_IP_PROXY_HEADER` is ``HTTP_X_FORWARDED_FOR``, the
    bundled nginx forwards one normalized address and the container uses an
    effective offset of ``0``.

.. envvar:: WEBLATE_USE_X_FORWARDED_PORT

    .. versionadded:: 5.0.1

    A boolean that specifies whether to use the :http:header:`X-Forwarded-Port` header in
    preference to the SERVER_PORT META variable. This should only be enabled
    if a proxy which sets this header is in use.

    .. seealso::

        :setting:`django:USE_X_FORWARDED_PORT`

    .. note:: This is a boolean setting (use ``"true"`` or ``"false"``).

.. envvar:: WEBLATE_SECURE_PROXY_SSL_HEADER

    A tuple representing an HTTP header/value combination that signifies a
    request is secure. This is needed when Weblate is running behind a reverse
    proxy doing SSL termination which does not pass standard HTTPS headers.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_SECURE_PROXY_SSL_HEADER: HTTP_X_FORWARDED_PROTO,https

    .. seealso::

       * :ref:`reverse-proxy`
       * :setting:`django:SECURE_PROXY_SSL_HEADER`

.. envvar:: WEBLATE_REQUIRE_LOGIN

    Enables :setting:`REQUIRE_LOGIN` to enforce authentication on whole Weblate.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_REQUIRE_LOGIN: 1

.. envvar:: WEBLATE_LEGAL_INTEGRATION

    Enables the :ref:`legal` module in Docker deployments.
    By default, the integration is disabled; leave this variable unset or empty to disable it.

    Supported values are:

    * ``tos-confirm`` to enable the legal module and enforce legal document
      confirmation during social authentication and for signed-in users.
    * ``wllegal`` to enable the same integration and additionally load the
      hosted legal document templates from ``wllegal``. These templates are
      used by services operated by Weblate s.r.o. and are not intended for
      general use.

    To provide your own legal documents in Docker, override the templates in
    :file:`/app/data/python/customize/templates/legal/documents`, see
    :ref:`docker-static-override`.

    Recreate the Docker container after changing this environment variable,
    for example using :program:`docker compose up -d`. Restarting an existing
    container does not apply changed environment values.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_LEGAL_INTEGRATION: tos-confirm

    .. seealso::

       * :ref:`legal`
       * :ref:`docker-static-override`

.. envvar:: WEBLATE_LEGAL_DOCUMENT_CSS_CLASS

    Configures :setting:`LEGAL_DOCUMENT_CSS_CLASS` in Docker deployments with
    :envvar:`WEBLATE_LEGAL_INTEGRATION` enabled.

    Set this to the class targeted by your custom legal stylesheet. Set it to
    an empty string to render legal documents without a wrapper class.

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_LEGAL_DOCUMENT_CSS_CLASS: ""

.. envvar:: WEBLATE_LEGAL_HIDDEN_DOCUMENTS

    Configures :setting:`LEGAL_HIDDEN_DOCUMENTS` in Docker deployments with
    :envvar:`WEBLATE_LEGAL_INTEGRATION` enabled.

    Provide a comma-separated list of legal document page identifiers.

    External legal document URLs take priority over internal page links. The
    following configuration hides the internal pages, links both documents
    externally, and requires one agreement covering both:

    **Example:**

    .. code-block:: yaml

        environment:
          WEBLATE_LEGAL_INTEGRATION: tos-confirm
          WEBLATE_LEGAL_HIDDEN_DOCUMENTS: terms,privacy
          WEBLATE_LEGAL_URL: https://example.com/terms/
          WEBLATE_PRIVACY_URL: https://example.com/privacy/

.. envvar:: WEBLATE_PUBLIC_ENGAGE

   Enables :setting:`PUBLIC_ENGAGE`.

.. envvar:: WEBLATE_GOOGLE_ANALYTICS_ID

    Configures ID for Google Analytics by changing :setting:`GOOGLE_ANALYTICS_ID`.

.. envvar:: WEBLATE_DEFAULT_PULL_MESSAGE

    Configures the default title and message for pull requests via API by changing
    :setting:`DEFAULT_PULL_MESSAGE`.

    .. seealso::

       :ref:`config-pull-message`

.. envvar:: WEBLATE_SIMPLIFY_LANGUAGES

    Configures the language simplification policy, see :setting:`SIMPLIFY_LANGUAGES`.

.. envvar:: WEBLATE_HIDE_SHARED_GLOSSARY_COMPONENTS

    Hides glossary components when shared to other projects, see :setting:`HIDE_SHARED_GLOSSARY_COMPONENTS`.

.. envvar:: WEBLATE_DEFAULT_ACCESS_CONTROL

    Configures the default :ref:`project-access_control` for new projects, see :setting:`DEFAULT_ACCESS_CONTROL`.

.. envvar:: WEBLATE_DEFAULT_TRANSLATION_REVIEW

   .. versionadded:: 5.16

   Configures the default value for :ref:`project-translation_review`, turned off by default.

.. envvar:: WEBLATE_DEFAULT_SOURCE_REVIEW

   .. versionadded:: 5.16

   Configures the default value for :ref:`project-source_review`, turned off by default.

.. envvar:: WEBLATE_DEFAULT_RESTRICTED_COMPONENT

    Configures the default value for :ref:`component-restricted` for new components, see :setting:`DEFAULT_RESTRICTED_COMPONENT`.

.. envvar:: WEBLATE_DEFAULT_TRANSLATION_PROPAGATION

    Configures the default value for :ref:`component-allow_translation_propagation` for new components, see :setting:`DEFAULT_TRANSLATION_PROPAGATION`.

.. envvar:: WEBLATE_DEFAULT_COMMITER_EMAIL

    Configures :setting:`DEFAULT_COMMITER_EMAIL`.

.. envvar:: WEBLATE_DEFAULT_COMMITER_NAME

    Configures :setting:`DEFAULT_COMMITER_NAME`.

.. envvar:: WEBLATE_DEFAULT_SHARED_TM

   Configures :setting:`DEFAULT_SHARED_TM`.

.. envvar:: WEBLATE_DEFAULT_WORKSPACE_TM

   Configures :setting:`DEFAULT_WORKSPACE_TM`.

.. envvar:: WEBLATE_DEFAULT_AUTOCLEAN_TM

   Configures :setting:`DEFAULT_AUTOCLEAN_TM`.

.. envvar:: WEBLATE_COMMIT_PENDING_HOURS

   Configures the default value for :ref:`component-commit_pending_age` for new components, see :setting:`COMMIT_PENDING_HOURS`.

.. envvar:: WEBLATE_GPG_IDENTITY

   Configures GPG signing of commits, see :setting:`WEBLATE_GPG_IDENTITY`.

   .. seealso::

       :ref:`gpg-sign`

.. envvar:: WEBLATE_URL_PREFIX

   Configures URL prefix where Weblate is running, see :setting:`URL_PREFIX`.
   Leave it empty to serve Weblate at the root, or use slash-separated path
   segments starting with a slash, for example ``/translations`` or
   ``/tools/translations``. Each segment can contain ASCII letters, digits,
   ``_``, and ``-``.

.. envvar:: WEBLATE_STATIC_URL

   Configures URL prefix for static files served from :setting:`CACHE_DIR`.

.. envvar:: WEBLATE_SILENCED_SYSTEM_CHECKS

   Configures checks which you do not want to be displayed, see
   :setting:`django:SILENCED_SYSTEM_CHECKS`.

.. envvar:: WEBLATE_MEDIA_STORAGE_BACKEND
.. envvar:: WEBLATE_MEDIA_STORAGE_OPTIONS

   .. versionadded:: 2026.12

   Configures storage for uploaded files, which are stored in the
   :file:`data` volume by default. This currently covers screenshots; fonts
   are configured by :envvar:`WEBLATE_FONTS_STORAGE_BACKEND`. Set :envvar:`WEBLATE_MEDIA_STORAGE_BACKEND`
   to the storage class and :envvar:`WEBLATE_MEDIA_STORAGE_OPTIONS` to its
   options as a JSON object; they configure ``default`` in
   :setting:`django:STORAGES`. The image includes :pypi:`django-storages` with
   the Amazon S3 and Google Cloud Storage backends.

   For example, to use Amazon S3 or an S3-compatible service with credentials
   from the ``AWS_ACCESS_KEY_ID`` and ``AWS_SECRET_ACCESS_KEY`` environment
   variables:

   .. code-block:: yaml

      environment:
        WEBLATE_MEDIA_STORAGE_BACKEND: storages.backends.s3.S3Storage
        WEBLATE_MEDIA_STORAGE_OPTIONS: '{"bucket_name": "weblate-media", "endpoint_url": "https://s3.example.com", "file_overwrite": false}'

   Use ``WEBLATE_MEDIA_STORAGE_OPTIONS_FILE`` to pass options containing
   credentials as a secret, see :ref:`docker-secrets`.

   .. seealso::

      :ref:`screenshot-storage`

.. envvar:: WEBLATE_FONTS_STORAGE_BACKEND
.. envvar:: WEBLATE_FONTS_STORAGE_OPTIONS

   .. versionadded:: 2026.12

   Configures storage for uploaded fonts, which are stored in the :file:`data`
   volume by default. They configure ``fonts`` in :setting:`django:STORAGES`
   the same way as :envvar:`WEBLATE_MEDIA_STORAGE_BACKEND` and
   :envvar:`WEBLATE_MEDIA_STORAGE_OPTIONS` configure ``default``.

   For example, to store fonts in the same bucket as screenshots under a
   separate prefix:

   .. code-block:: yaml

      environment:
        WEBLATE_FONTS_STORAGE_BACKEND: storages.backends.s3.S3Storage
        WEBLATE_FONTS_STORAGE_OPTIONS: '{"bucket_name": "weblate-media", "location": "fonts", "endpoint_url": "https://s3.example.com", "file_overwrite": false}'

   Use ``WEBLATE_FONTS_STORAGE_OPTIONS_FILE`` to pass options containing
   credentials as a secret, see :ref:`docker-secrets`.

   .. seealso::

      :ref:`font-storage`

.. envvar:: WEBLATE_CSP_SCRIPT_SRC
.. envvar:: WEBLATE_CSP_IMG_SRC
.. envvar:: WEBLATE_CSP_CONNECT_SRC
.. envvar:: WEBLATE_CSP_STYLE_SRC
.. envvar:: WEBLATE_CSP_FONT_SRC
.. envvar:: WEBLATE_CSP_FORM_SRC

    Allows to customize :http:header:`Content-Security-Policy` HTTP header.

    .. seealso::

       * :ref:`csp`
       * :setting:`CSP_SCRIPT_SRC`
       * :setting:`CSP_IMG_SRC`
       * :setting:`CSP_CONNECT_SRC`
       * :setting:`CSP_STYLE_SRC`
       * :setting:`CSP_FONT_SRC`
       * :setting:`CSP_FORM_SRC`

.. envvar:: WEBLATE_LICENSE_FILTER

    Configures :setting:`LICENSE_FILTER`.

.. envvar:: WEBLATE_LICENSE_REQUIRED

   Configures :setting:`LICENSE_REQUIRED`.

.. envvar:: WEBLATE_WEBSITE_REQUIRED

   Configures :setting:`WEBSITE_REQUIRED`.

.. envvar:: WEBLATE_VERSION_DISPLAY

    Configures :setting:`VERSION_DISPLAY`.

.. envvar:: WEBLATE_HIDE_VERSION

    Configures :setting:`HIDE_VERSION`.

.. envvar:: WEBLATE_BASIC_LANGUAGES

    Configures :setting:`BASIC_LANGUAGES`.

.. envvar:: WEBLATE_DEFAULT_AUTO_WATCH

   Configures :setting:`DEFAULT_AUTO_WATCH`.

.. envvar:: WEBLATE_DEFAULT_NOTIFICATIONS

   .. versionadded:: 2026.10.1

   Configures :setting:`DEFAULT_NOTIFICATIONS`.

   **Example:**

   .. code-block:: yaml

       environment:
         WEBLATE_DEFAULT_NOTIFICATIONS: 0:1:MentionCommentNotificaton,10:1:LastAuthorCommentNotificaton

.. envvar:: WEBLATE_RATELIMIT_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_LOCKOUT
.. envvar:: WEBLATE_RATELIMIT_WINDOW
.. envvar:: WEBLATE_RATELIMIT_OCR_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_OCR_WINDOW
.. envvar:: WEBLATE_RATELIMIT_OCR_LOCKOUT
.. envvar:: WEBLATE_RATELIMIT_BULK_EDIT_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_BULK_EDIT_WINDOW
.. envvar:: WEBLATE_RATELIMIT_BULK_EDIT_LOCKOUT
.. envvar:: WEBLATE_RATELIMIT_UPLOAD_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_UPLOAD_WINDOW
.. envvar:: WEBLATE_RATELIMIT_UPLOAD_LOCKOUT
.. envvar:: WEBLATE_RATELIMIT_MACHINERY_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_MACHINERY_WINDOW
.. envvar:: WEBLATE_RATELIMIT_MACHINERY_LOCKOUT
.. envvar:: WEBLATE_RATELIMIT_TRANSLATE_ATTEMPTS
.. envvar:: WEBLATE_RATELIMIT_TRANSLATE_WINDOW
.. envvar:: WEBLATE_RATELIMIT_TRANSLATE_LOCKOUT

   .. versionadded:: 4.6

   Configures rate limiter.

   .. hint::

      You can set configuration for any rate limiter scopes. To do that add ``WEBLATE_`` prefix to
      any of setting described in :ref:`rate-limit`.

   .. seealso::

      * :ref:`rate-limit`
      * :setting:`RATELIMIT_ATTEMPTS`
      * :setting:`RATELIMIT_WINDOW`
      * :setting:`RATELIMIT_LOCKOUT`
      * :setting:`RATELIMIT_OCR_ATTEMPTS`
      * :setting:`RATELIMIT_OCR_WINDOW`
      * :setting:`RATELIMIT_OCR_LOCKOUT`
      * :setting:`RATELIMIT_BULK_EDIT_ATTEMPTS`
      * :setting:`RATELIMIT_BULK_EDIT_WINDOW`
      * :setting:`RATELIMIT_BULK_EDIT_LOCKOUT`
      * :setting:`RATELIMIT_UPLOAD_ATTEMPTS`
      * :setting:`RATELIMIT_UPLOAD_WINDOW`
      * :setting:`RATELIMIT_UPLOAD_LOCKOUT`
      * :setting:`RATELIMIT_MACHINERY_ATTEMPTS`
      * :setting:`RATELIMIT_MACHINERY_WINDOW`
      * :setting:`RATELIMIT_MACHINERY_LOCKOUT`
      * :setting:`RATELIMIT_TRANSLATE_ATTEMPTS`
      * :setting:`RATELIMIT_TRANSLATE_WINDOW`
      * :setting:`RATELIMIT_TRANSLATE_LOCKOUT`

.. envvar:: WEBLATE_API_RATELIMIT_ANON
.. envvar:: WEBLATE_API_RATELIMIT_USER

   .. versionadded:: 4.11

   Configures :setting:`API_RATELIMIT_ANON` and :setting:`API_RATELIMIT_USER`.
   Defaults to ``100/day`` for anonymous and
   ``5000/hour`` for authenticated users.

   .. seealso::

      :ref:`api-rate`

.. envvar:: WEBLATE_API_RATELIMIT_USER_OVERRIDES
.. envvar:: WEBLATE_API_RATELIMIT_IP_OVERRIDES

   .. versionadded:: 2026.10

   JSON mappings configuring :setting:`API_RATELIMIT_USER_OVERRIDES` and
   :setting:`API_RATELIMIT_IP_OVERRIDES`. Both default to empty objects.
   Use JSON ``null`` to exempt a user, IP address, or network from API throttling.

   For example, in :file:`compose.override.yaml`:

   .. code-block:: yaml

      services:
        weblate:
          environment:
            WEBLATE_API_RATELIMIT_USER_OVERRIDES: '{"automation":"20000/hour"}'
            WEBLATE_API_RATELIMIT_IP_OVERRIDES: '{"192.0.2.42":null,"198.51.100.0/24":"10000/hour"}'

   Username rules take precedence over IP rules. See :ref:`api-rate` for
   counting behavior and proxy configuration requirements.

.. envvar:: WEBLATE_ENABLE_HOOKS

   .. versionadded:: 4.13

   Configures :setting:`ENABLE_HOOKS`.

.. envvar:: WEBLATE_ENABLE_AVATARS

   .. versionadded:: 4.6.1

   Configures :setting:`ENABLE_AVATARS`.

.. envvar:: WEBLATE_AVATAR_URL_PREFIX

   .. versionadded:: 4.15

   Configures :setting:`AVATAR_URL_PREFIX`.

.. envvar:: WEBLATE_AVATAR_URL_TEMPLATE

   .. versionadded:: 2026.10

   Configures :setting:`AVATAR_URL_TEMPLATE`.

.. envvar:: WEBLATE_LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH

   .. versionadded:: 4.9

   Configures :setting:`LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH`.

.. envvar:: WEBLATE_SSH_EXTRA_ARGS

   .. versionadded:: 4.9

   Configures :setting:`SSH_EXTRA_ARGS`.

.. envvar:: WEBLATE_BORG_EXTRA_ARGS

   .. versionadded:: 4.9

   Configures :setting:`BORG_EXTRA_ARGS` as a comma separated list of args.

   **Example:**

   .. code-block:: yaml

        environment:
          WEBLATE_BORG_EXTRA_ARGS: --exclude,vcs/

.. envvar:: WEBLATE_ENABLE_SHARING

   .. versionadded:: 4.14.1

   Configures :setting:`ENABLE_SHARING`.

.. envvar:: WEBLATE_SUPPORT_STATUS_CHECK

   .. versionadded:: 5.5

   Configures :setting:`SUPPORT_STATUS_CHECK`.

.. envvar:: WEBLATE_EXTRA_HTML_HEAD

   .. versionadded:: 4.15

   Configures :setting:`EXTRA_HTML_HEAD`.

.. envvar:: WEBLATE_INTERNAL_BOT_EMAIL_TEMPLATE

   .. versionadded:: 2026.7.1

   Configures :setting:`INTERNAL_BOT_EMAIL_TEMPLATE`.

.. envvar:: WEBLATE_PRIVATE_COMMIT_EMAIL_TEMPLATE

   .. versionadded:: 4.15

   Configures :setting:`PRIVATE_COMMIT_EMAIL_TEMPLATE`.

   .. seealso::

      :doc:`/admin/privacy`

.. envvar:: WEBLATE_PRIVATE_COMMIT_EMAIL_OPT_IN

   .. versionadded:: 4.15

   Configures :setting:`PRIVATE_COMMIT_EMAIL_OPT_IN`.

   .. seealso::

      :doc:`/admin/privacy`

.. envvar:: WEBLATE_PRIVATE_COMMIT_NAME_TEMPLATE

   .. versionadded:: 5.16

   Configures :setting:`PRIVATE_COMMIT_NAME_TEMPLATE`.

   .. seealso::

      :doc:`/admin/privacy`

.. envvar:: WEBLATE_PRIVATE_COMMIT_NAME_OPT_IN

   .. versionadded:: 5.16

   Configures :setting:`PRIVATE_COMMIT_NAME_OPT_IN`.

   .. seealso::

      :doc:`/admin/privacy`

   To use private commit e-mails and names by default, set both opt-in variables
   to ``False`` in :file:`docker-compose.override.yml`:

   .. code-block:: yaml

      services:
        weblate:
          environment:
            WEBLATE_PRIVATE_COMMIT_EMAIL_OPT_IN: "False"
            WEBLATE_PRIVATE_COMMIT_NAME_OPT_IN: "False"

   The default templates use the user ID for both the private e-mail and name.
   The template variables are optional customizations.
   Setting the templates alone leaves private commit identities opt-in.

   These defaults apply to new and existing users without explicit commit
   identity choices. Users can still select their account identity. Existing
   commits are unchanged.

   After changing the environment, run ``docker compose up -d`` to recreate the
   affected containers. Apply the same configuration to separately deployed
   workers so both web and worker processes use the new defaults.

.. envvar:: WEBLATE_UNUSED_ALERT_DAYS

   .. versionadded:: 4.17

   Configures :setting:`UNUSED_ALERT_DAYS`.

.. envvar:: WEBLATE_REPORT_EXPIRY

   .. versionadded:: 2026.8

   Configures :setting:`REPORT_EXPIRY`.

.. envvar:: WEBLATE_UPDATE_LANGUAGES

   .. versionadded:: 4.3.2

   Configures :setting:`UPDATE_LANGUAGES`.

.. envvar:: WEBLATE_VCS_ALLOW_HOSTS

   .. versionadded:: 5.15

   Configures :setting:`VCS_ALLOW_HOSTS`.

.. envvar:: WEBLATE_VCS_PRIVATE_ALLOWLIST

   .. versionadded:: 2026.9

   Configures :setting:`VCS_PRIVATE_ALLOWLIST`.

.. envvar:: WEBLATE_VCS_ALLOW_SCHEMES

   .. versionadded:: 5.15

   Configures :setting:`VCS_ALLOW_SCHEMES`.

   The ``file`` scheme is disabled for security reasons. Including it prevents
   Weblate from starting.

.. envvar:: WEBLATE_VCS_RESTRICT_PRIVATE

   .. versionadded:: 5.17

   Configures :setting:`VCS_RESTRICT_PRIVATE`.

.. envvar:: WEBLATE_VCS_CLONE_DEPTH

   .. versionadded:: 5.4

   Configures :setting:`VCS_CLONE_DEPTH`.

.. envvar:: WEBLATE_VCS_API_DELAY

   .. versionadded:: 5.4

   Configures :setting:`VCS_API_DELAY`.

.. envvar:: WEBLATE_VCS_API_TIMEOUT

   .. versionadded:: 5.15

   Configures :setting:`VCS_API_TIMEOUT`.

.. envvar:: WEBLATE_CORS_ALLOWED_ORIGINS

   .. versionadded:: 4.16

   Allow CORS requests to API from given origins.

   **Example:**

   .. code-block:: yaml

        environment:
          WEBLATE_CORS_ALLOWED_ORIGINS: https://example.com,https://weblate.org

.. envvar:: WEBLATE_CORS_ALLOW_ALL_ORIGINS

   .. versionadded:: 5.6.1

      Allows CORS requests to API from all origins.

.. envvar:: WEBLATE_WEBSITE_ALERTS_ENABLED

   .. versionadded:: 5.17

   Configures :setting:`WEBSITE_ALERTS_ENABLED`.

.. envvar:: CLIENT_MAX_BODY_SIZE

   .. versionadded:: 4.16.3

   Configures maximal body size accepted by the built-in web server.
   Use a non-negative integer with an optional ``k``, ``m``, or ``g`` suffix.
   The suffix is case-insensitive, and ``0`` disables the request body size
   limit.

   .. code-block:: yaml

        environment:
            CLIENT_MAX_BODY_SIZE: 200m

   .. hint::

      This variable intentionally lacks ``WEBLATE_`` prefix as it is shared
      with third-party container used in :ref:`docker-https-portal`.

.. envvar:: WEBLATE_TRANSLATION_MAX_SIZE

   Configures :setting:`TRANSLATION_MAX_SIZE` in bytes. When unset, follows
   :envvar:`WEBLATE_TRANSLATION_UPLOAD_MAX_SIZE`.

.. envvar:: WEBLATE_TRANSLATION_MAX_UNITS

   Configures :setting:`TRANSLATION_MAX_UNITS`. Defaults to 200,000.

.. envvar:: WEBLATE_TRANSLATION_UPLOAD_MAX_SIZE

   Configures :setting:`TRANSLATION_UPLOAD_MAX_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_COMPONENT_ZIP_UPLOAD_MAX_SIZE

   Configures :setting:`COMPONENT_ZIP_UPLOAD_MAX_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_PROJECT_BACKUP_UPLOAD_MAX_SIZE

   Configures :setting:`PROJECT_BACKUP_UPLOAD_MAX_SIZE`.

   The value is in bytes. Make sure :envvar:`CLIENT_MAX_BODY_SIZE` is also
   large enough for uploaded backup files.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MAX_MEMBERS

   .. versionadded:: 2026.5

   Configures :setting:`PROJECT_BACKUP_IMPORT_MAX_MEMBERS`.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE

   Configures :setting:`PROJECT_BACKUP_IMPORT_MAX_JSON_OBJECT_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE

   .. versionadded:: 2026.5

   Configures :setting:`PROJECT_BACKUP_IMPORT_MAX_TOTAL_UNCOMPRESSED_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE

   .. versionadded:: 2026.5

   Configures :setting:`PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE

   .. versionadded:: 2026.5

   Configures :setting:`PROJECT_BACKUP_IMPORT_MIN_RATIO_SIZE`.

   The value is in bytes.

.. envvar:: WEBLATE_PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO

   .. versionadded:: 2026.5

   Configures :setting:`PROJECT_BACKUP_IMPORT_MAX_COMPRESSED_ENTRY_RATIO`.


.. _docker-vcs-config:

Code-hosting sites credentials
++++++++++++++++++++++++++++++

In the Docker container, the code-hosting credentials can be configured either
in separate variables or using a Python dictionary to set them at once. The
following examples are for :ref:`code-hosting-github-pull-requests`, but apply
to all :ref:`vcs` with appropriately changed variable names.

.. important::

   All environment variable names must include the ``WEBLATE_`` prefix. For example,
   to configure GitHub credentials, use ``WEBLATE_GITHUB_USERNAME``, not ``GITHUB_USERNAME``.
   This applies whether you're configuring for pull requests or any other VCS integration.

An example configuration for GitHub pull requests might look like:

.. code-block:: shell

   WEBLATE_GITHUB_USERNAME=api-user
   WEBLATE_GITHUB_TOKEN=api-token
   WEBLATE_GITHUB_HOST=api.github.com

Will be used as:

.. code-block:: python

   GITHUB_CREDENTIALS = {
       "api.github.com": {
           "username": "api-user",
           "token": "api-token",
       }
   }

Alternatively the Python dictionary can be provided as a string:

.. code-block:: shell

   WEBLATE_GITHUB_CREDENTIALS='{ "api.github.com": { "username": "api-user", "token": "api-token", } }'

Or the path to a file containing the Python dictionary:

.. code-block:: shell

   echo '{ "api.github.com": { "username": "api-user", "token": "api-token", } }' > /path/to/github-credentials
   WEBLATE_GITHUB_CREDENTIALS_FILE='/path/to/github-credentials'

.. envvar:: WEBLATE_GITHUB_USERNAME
.. envvar:: WEBLATE_GITHUB_TOKEN
.. envvar:: WEBLATE_GITHUB_HOST
.. envvar:: WEBLATE_GITHUB_CREDENTIALS

    Configures :ref:`code-hosting-github-pull-requests` by changing
    :setting:`GITHUB_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. envvar:: WEBLATE_GITHUB_LEGACY_APP_WEBHOOK_SECRET

   .. versionadded:: 2026.8

   Configures :setting:`GITHUB_LEGACY_APP_WEBHOOK_SECRET`. The ``_FILE``
   variant can be used to load the secret from a file.

GitHub Apps registered through the in-app manifest flow are stored in the
database and do not need environment variables. See
:ref:`code-hosting-github-notifications`.

.. envvar:: WEBLATE_GITLAB_USERNAME
.. envvar:: WEBLATE_GITLAB_TOKEN
.. envvar:: WEBLATE_GITLAB_HOST
.. envvar:: WEBLATE_GITLAB_CREDENTIALS

    Configures :ref:`code-hosting-gitlab-merge-requests` by changing
    :setting:`GITLAB_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. envvar:: WEBLATE_GITEA_USERNAME
.. envvar:: WEBLATE_GITEA_TOKEN
.. envvar:: WEBLATE_GITEA_HOST
.. envvar:: WEBLATE_GITEA_CREDENTIALS

    Configures :ref:`code-hosting-gitea-pull-requests` by changing
    :setting:`GITEA_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. envvar:: WEBLATE_PAGURE_USERNAME
.. envvar:: WEBLATE_PAGURE_TOKEN
.. envvar:: WEBLATE_PAGURE_HOST
.. envvar:: WEBLATE_PAGURE_CREDENTIALS

    Configures :ref:`code-hosting-pagure-merge-requests` by changing
    :setting:`PAGURE_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. envvar:: WEBLATE_BITBUCKETSERVER_USERNAME
.. envvar:: WEBLATE_BITBUCKETSERVER_TOKEN
.. envvar:: WEBLATE_BITBUCKETSERVER_HOST
.. envvar:: WEBLATE_BITBUCKETSERVER_CREDENTIALS

    Configures :ref:`code-hosting-bitbucket-data-center-pull-requests` by
    changing :setting:`BITBUCKETSERVER_CREDENTIALS`.

.. envvar:: WEBLATE_BITBUCKETCLOUD_USERNAME
.. envvar:: WEBLATE_BITBUCKETCLOUD_WORKSPACE
.. envvar:: WEBLATE_BITBUCKETCLOUD_TOKEN
.. envvar:: WEBLATE_BITBUCKETCLOUD_HOST
.. envvar:: WEBLATE_BITBUCKETCLOUD_CREDENTIALS

    Configures :ref:`code-hosting-bitbucket-cloud-pull-requests` by changing
    :setting:`BITBUCKETCLOUD_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. envvar:: WEBLATE_AZURE_DEVOPS_USERNAME
.. envvar:: WEBLATE_AZURE_DEVOPS_ORGANIZATION
.. envvar:: WEBLATE_AZURE_DEVOPS_TOKEN
.. envvar:: WEBLATE_AZURE_DEVOPS_HOST
.. envvar:: WEBLATE_AZURE_DEVOPS_CREDENTIALS

    Configures :ref:`code-hosting-azure-devops-pull-requests` by changing
    :setting:`AZURE_DEVOPS_CREDENTIALS`.

    .. seealso::

       :ref:`Configuring code-hosting credentials in Docker <docker-vcs-config>`

.. _docker-machine:

Translation services settings
+++++++++++++++++++++++++++++

.. versionchanged:: 4.13

   Translation services are now configured in the user interface,
   see :ref:`machine-translation-setup`.

   The existing environment variables are imported during the migration to
   Weblate 4.13, but changing them will not have any further effect.

.. _docker-auth:

Authentication settings
+++++++++++++++++++++++

.. hint::

   The e-mail based authentication is turned on unless disabled by :envvar:`WEBLATE_NO_EMAIL_AUTH`.

.. envvar:: WEBLATE_SOCIAL_AUTH_SYNC_USERNAME

   .. versionadded:: 2027.1

   Sets :setting:`SOCIAL_AUTH_SYNC_USERNAME`. Leave unset for automatic
   selection, or set to ``0`` to keep local usernames. Override it per
   backend with ``WEBLATE_SOCIAL_AUTH_<BACKEND>_SYNC_USERNAME``.
   For example, to synchronize only from SUSEID:

   .. code-block:: yaml

      WEBLATE_SOCIAL_AUTH_SYNC_USERNAME: "0"
      WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_SYNC_USERNAME: "1"

.. envvar:: WEBLATE_SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD

   Sets :setting:`SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD` in seconds.
   The default is ``172800`` (two days). Set it to ``0`` to disable expiry.
   When this variable is absent, Docker also accepts ``WEBLATE_AUTH_TOKEN_VALID``
   as a fallback for upgrades.

LDAP
~~~~

.. envvar:: WEBLATE_AUTH_LDAP_SERVER_URI
.. envvar:: WEBLATE_AUTH_LDAP_USER_DN_TEMPLATE
.. envvar:: WEBLATE_AUTH_LDAP_USER_ATTR_MAP
.. envvar:: WEBLATE_AUTH_LDAP_BIND_DN
.. envvar:: WEBLATE_AUTH_LDAP_BIND_PASSWORD
.. envvar:: WEBLATE_AUTH_LDAP_CONNECTION_OPTION_REFERRALS
.. envvar:: WEBLATE_AUTH_LDAP_USER_SEARCH
.. envvar:: WEBLATE_AUTH_LDAP_USER_SEARCH_FILTER
.. envvar:: WEBLATE_AUTH_LDAP_USER_SEARCH_UNION
.. envvar:: WEBLATE_AUTH_LDAP_USER_SEARCH_UNION_DELIMITER

    LDAP authentication configuration.

    **Example for direct bind:**

    .. code-block:: yaml

        environment:
          WEBLATE_AUTH_LDAP_SERVER_URI: ldap://ldap.example.org
          WEBLATE_AUTH_LDAP_USER_DN_TEMPLATE: uid=%(user)s,ou=People,dc=example,dc=net
          # map weblate 'full_name' to ldap 'name' and weblate 'email' attribute to 'mail' ldap attribute.
          # another example that can be used with OpenLDAP: 'full_name:cn,email:mail'
          WEBLATE_AUTH_LDAP_USER_ATTR_MAP: full_name:name,email:mail

    **Example for search and bind:**

    .. code-block:: yaml

        environment:
          WEBLATE_AUTH_LDAP_SERVER_URI: ldap://ldap.example.org
          WEBLATE_AUTH_LDAP_BIND_DN: CN=ldap,CN=Users,DC=example,DC=com
          WEBLATE_AUTH_LDAP_BIND_PASSWORD: password
          WEBLATE_AUTH_LDAP_USER_ATTR_MAP: full_name:name,email:mail
          WEBLATE_AUTH_LDAP_USER_SEARCH: CN=Users,DC=example,DC=com


    **Example for union search and bind:**

    .. code-block:: yaml

        environment:
          WEBLATE_AUTH_LDAP_SERVER_URI: ldap://ldap.example.org
          WEBLATE_AUTH_LDAP_BIND_DN: CN=ldap,CN=Users,DC=example,DC=com
          WEBLATE_AUTH_LDAP_BIND_PASSWORD: password
          WEBLATE_AUTH_LDAP_USER_ATTR_MAP: full_name:name,email:mail
          WEBLATE_AUTH_LDAP_USER_SEARCH_UNION: ou=users,dc=example,dc=com|ou=otherusers,dc=example,dc=com


    **Example with search and bind against Active Directory:**

    .. code-block:: yaml

        environment:
          WEBLATE_AUTH_LDAP_BIND_DN: CN=ldap,CN=Users,DC=example,DC=com
          WEBLATE_AUTH_LDAP_BIND_PASSWORD: password
          WEBLATE_AUTH_LDAP_SERVER_URI: ldap://ldap.example.org
          WEBLATE_AUTH_LDAP_CONNECTION_OPTION_REFERRALS: 0
          WEBLATE_AUTH_LDAP_USER_ATTR_MAP: full_name:name,email:mail
          WEBLATE_AUTH_LDAP_USER_SEARCH: CN=Users,DC=example,DC=com
          WEBLATE_AUTH_LDAP_USER_SEARCH_FILTER: (sAMAccountName=%(user)s)

    .. seealso::

       * :ref:`docker-secrets`
       * :ref:`ldap-auth`

GitHub
~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ORG_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ORG_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ORG_NAME
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_TEAM_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_TEAM_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_TEAM_ID

    Enables :ref:`github_auth`.

GitHub Enterprise Edition
~~~~~~~~~~~~~~~~~~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ENTERPRISE_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ENTERPRISE_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ENTERPRISE_URL
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ENTERPRISE_API_URL
.. envvar:: WEBLATE_SOCIAL_AUTH_GITHUB_ENTERPRISE_SCOPE

    Enables :ref:`github_ee_auth`.

Bitbucket
~~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_BITBUCKET_OAUTH2_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_BITBUCKET_OAUTH2_SECRET

    Enables :ref:`bitbucket_auth`.

Facebook
~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_FACEBOOK_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_FACEBOOK_SECRET

    Enables :ref:`facebook_auth`.

Google
~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_GOOGLE_OAUTH2_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GOOGLE_OAUTH2_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GOOGLE_OAUTH2_WHITELISTED_DOMAINS
.. envvar:: WEBLATE_SOCIAL_AUTH_GOOGLE_OAUTH2_WHITELISTED_EMAILS

    Enables :ref:`google_auth`.

GitLab
~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_GITLAB_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITLAB_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_GITLAB_API_URL

    Enables :ref:`gitlab_auth`.

Gitea
~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_GITEA_API_URL
.. envvar:: WEBLATE_SOCIAL_AUTH_GITEA_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_GITEA_SECRET

   Enables Gitea authentication.

Microsoft Entra ID
~~~~~~~~~~~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_AZUREAD_OAUTH2_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_AZUREAD_OAUTH2_SECRET

    Enables Microsoft Entra ID authentication, see :ref:`entra-auth`.

Microsoft Entra ID with Tenant support
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_AZUREAD_TENANT_OAUTH2_TENANT_ID

    Enables Microsoft Entra ID authentication with Tenant support, see
    :ref:`entra-auth`.

Keycloak
~~~~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_PUBLIC_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_ALGORITHM
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_AUTHORIZATION_URL
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_ACCESS_TOKEN_URL
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_TITLE
.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_IMAGE

    Enables :ref:`keycloak_auth`.

.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_ID_KEY

    .. versionadded:: 5.17

    Configures which claim is used as the unique user identifier from Keycloak.
    Defaults to the stable subject claim, ``sub``. Explicit overrides remain
    supported, but e-mail addresses and usernames can be reassigned and are
    unsafe account identifiers. See :ref:`keycloak_auth` for migration and
    historical-key backfill requirements when upgrading from the earlier
    ``email`` default.

    .. hint::

       When Keycloak is configured to abstract third-party IDP, you will need
       to configure :envvar:`WEBLATE_CSP_FORM_SRC` for the third-party IDP domain.

       .. code-block:: yaml
          :caption: Example when Keycloak is passing authentication to Microsoft.

          environment:
            WEBLATE_CSP_FORM_SRC: login.microsoftonline.com



.. envvar:: WEBLATE_SOCIAL_AUTH_KEYCLOAK_ALLOW_UNVERIFIED_LEGACY_UID_MIGRATION

    .. versionadded:: 2026.11.2

    Allows migration of historical Keycloak associations without saved subject
    evidence. Defaults to enabled only when
    :envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ID_KEY` is unset; an explicit identifier,
    including ``sub``, defaults to disabled. Set to ``1`` or ``0`` to override
    this default. When disabled, matching saved subjects are required;
    associations without this evidence then require account recovery
    or verified administrative repair. Until migration, enabled fallback retains
    the risk of historical e-mail address or username reassignment. See
    :ref:`keycloak_auth` for upgrade guidance.


Linux vendors
~~~~~~~~~~~~~

You can enable authentication using Linux vendors authentication services by
setting following variables to any value.

.. envvar:: WEBLATE_SOCIAL_AUTH_FEDORA
.. envvar:: WEBLATE_SOCIAL_AUTH_OPENINFRA
.. envvar:: WEBLATE_SOCIAL_AUTH_UBUNTU

.. envvar:: WEBLATE_SOCIAL_AUTH_OPENSUSE

   Enables legacy openSUSE OpenID 2.0 authentication. For SUSEID, see
   :ref:`docker-opensuse-auth`.

Slack
~~~~~

.. envvar:: WEBLATE_SOCIAL_AUTH_SLACK_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_SLACK_SECRET

    Enables Slack authentication, see :ref:`slack-auth`.


OpenID Connect identity provider
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2026.11

.. envvar:: WEBLATE_OIDC_PROVIDER_ENABLED

   Enable the optional :ref:`oidc-provider`. Defaults to ``False``. The image
   must include the ``oidc`` installation extra; see :ref:`docker-custom-config`.
   Enabling the provider installs its Django applications and migrations.

.. envvar:: WEBLATE_OIDC_PROVIDER_RSA_PRIVATE_KEY_FILE

   Required when :envvar:`WEBLATE_OIDC_PROVIDER_ENABLED` is enabled. Path to
   a mounted, unencrypted RSA private key used to sign ID tokens. Generate it
   as described in :ref:`oidc-provider`. Weblate does not generate this key.
   To retain inactive keys during rotation, configure
   :setting:`OAUTH2_PROVIDER` in :file:`settings-override.py`.

OpenID Connect
~~~~~~~~~~~~~~

.. versionadded:: 4.13-1

.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_OIDC_ENDPOINT
.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_USERNAME_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_TITLE
.. envvar:: WEBLATE_SOCIAL_AUTH_OIDC_IMAGE

   Configures generic OpenID Connect integration.

   .. seealso::

      :doc:`psa:backends/oidc`

.. envvar:: WEBLATE_SOCIAL_AUTH_ENABLE_LAUNCH_BRIDGES

   .. versionadded:: 2027.1

   Set to ``idp_launch`` to allow users to :ref:`sign in from an identity
   provider <idp-launch>` with a configured OpenID Connect backend.
   Disabled by default.

.. _docker-weblate-auth:

Weblate OpenID Connect
~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2026.11

.. envvar:: WEBLATE_SOCIAL_AUTH_WEBLATE_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_WEBLATE_SECRET

   Enable authentication through Hosted Weblate or another Weblate installation
   (see :ref:`weblate-auth`) using the client ID and client secret registered with its
   :ref:`oidc-provider`. Register the exact HTTPS callback URL of this
   installation, for example
   ``https://weblate.example.com/accounts/complete/weblate/``.

   .. code-block:: yaml

      environment:
        WEBLATE_SOCIAL_AUTH_WEBLATE_KEY: your-client-id
        WEBLATE_SOCIAL_AUTH_WEBLATE_SECRET_FILE: /run/secrets/weblate-client-secret

.. envvar:: WEBLATE_SOCIAL_AUTH_WEBLATE_OIDC_ENDPOINT

   Optional issuer URL. Defaults to ``https://hosted.weblate.org/oidc``.
   For another installation, use its base URL followed by ``/oidc``, including
   any deployment prefix, for example
   ``https://example.com/translations/oidc``. Do not append
   ``/.well-known/openid-configuration``.

   Changing the issuer requires an explicit migration of existing account
   associations: the same subject identifier on different servers can refer
   to different people.

.. envvar:: WEBLATE_SOCIAL_AUTH_WEBLATE_TITLE
.. envvar:: WEBLATE_SOCIAL_AUTH_WEBLATE_IMAGE

   Optional sign-in label and icon overrides. By default, the label is
   :guilabel:`Hosted Weblate` for Hosted Weblate and :guilabel:`Weblate` for
   other installations; both use the Weblate icon.

.. seealso::

   :doc:`psa:backends/weblate`

Fedora OpenID Connect
~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 5.15

.. envvar:: WEBLATE_SOCIAL_AUTH_FEDORA_OIDC_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_FEDORA_OIDC_SECRET

   Configures Fedora OpenID Connect integration.

   .. seealso::

      :doc:`psa:backends/fedora`

.. _docker-opensuse-auth:

openSUSE OpenID Connect
~~~~~~~~~~~~~~~~~~~~~~~

.. versionadded:: 2026.12.2

.. envvar:: WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_KEY
.. envvar:: WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_SECRET
.. envvar:: WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_OIDC_ENDPOINT

   Set the client ID to enable SUSEID sign-in. The client secret and the
   application's HTTPS discovery endpoint base are required. Follow
   :ref:`opensuse-auth` for callback registration and account linking.

   .. code-block:: yaml

      environment:
        WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_KEY: your-client-id
        WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_SECRET_FILE: /run/secrets/suseid-client-secret
        WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_OIDC_ENDPOINT: https://id.suse.com/application/o/your-application-slug

.. envvar:: WEBLATE_SOCIAL_AUTH_OPENSUSE_OIDC_TITLE

   Optional sign-in label. Defaults to :guilabel:`openSUSE`. Set this to a
   distinct label such as :guilabel:`SUSEID` if you also enable legacy openSUSE
   authentication.

.. _docker-saml:

SAML
~~~~

Self-signed SAML keys are automatically generated on first container startup.
In case you want to use own keys, place the certificate and private key in
:file:`/app/data/ssl/saml.crt` and :file:`/app/data/ssl/saml.key`.

.. envvar:: WEBLATE_SAML_IDP_ENTITY_ID
.. envvar:: WEBLATE_SAML_IDP_URL
.. envvar:: WEBLATE_SAML_IDP_X509CERT
.. envvar:: WEBLATE_SAML_IDP_IMAGE
.. envvar:: WEBLATE_SAML_IDP_TITLE

    SAML Identity Provider settings, see :ref:`saml-auth`.

.. envvar:: WEBLATE_SAML_SECURITY_CONFIG

    .. versionadded:: 2026.6

    SAML security configuration as a JSON object, passed to
    ``SOCIAL_AUTH_SAML_SECURITY_CONFIG``. For example, to disable the
    ``requestedAuthnContext`` (needed for some identity providers such as
    Microsoft Entra ID with multi-factor authentication):

    .. code-block:: yaml

        environment:
          WEBLATE_SAML_SECURITY_CONFIG: '{"requestedAuthnContext": false}'

    .. seealso::

       `python3-saml security settings <https://github.com/SAML-Toolkits/python3-saml#settings>`_

.. envvar:: WEBLATE_SAML_ID_ATTR_FULL_NAME
.. envvar:: WEBLATE_SAML_ID_ATTR_FIRST_NAME
.. envvar:: WEBLATE_SAML_ID_ATTR_LAST_NAME
.. envvar:: WEBLATE_SAML_ID_ATTR_USERNAME
.. envvar:: WEBLATE_SAML_ID_ATTR_EMAIL
.. envvar:: WEBLATE_SAML_ID_ATTR_USER_PERMANENT_ID

   .. versionadded:: 4.18

   SAML attributes mapping.


Other authentication settings
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

.. envvar:: WEBLATE_NO_EMAIL_AUTH

    Disables e-mail authentication when set to any value. See
    :ref:`disable-email-auth`.


.. envvar:: WEBLATE_MIN_PASSWORD_SCORE

   Minimal password score as evaluated by the `zxcvbn
   <https://github.com/dwolfhub/zxcvbn-python>`_ password strength estimator.
   Defaults to 3, set to 0 to disable strength checking.

   .. seealso::

      * :ref:`password-authentication`
      * :setting:`PASSWORD_MINIMAL_STRENGTH`


PostgreSQL database setup
+++++++++++++++++++++++++

The database is created by :file:`docker-compose.yml`, so these settings affect
both Weblate and PostgreSQL containers.

.. seealso::

   :ref:`database-setup`

.. envvar:: POSTGRES_PASSWORD

    PostgreSQL password.

    .. seealso::

         :ref:`docker-secrets`

.. envvar:: POSTGRES_USER

    PostgreSQL username.

.. envvar:: POSTGRES_DB

    PostgreSQL database name.

.. envvar:: POSTGRES_HOST

    PostgreSQL server hostname or IP address. Defaults to ``database``.

.. envvar:: POSTGRES_PORT

    PostgreSQL server port. Defaults to none (uses the default value).

.. envvar:: POSTGRES_SSL_MODE

   Configure how PostgreSQL handles SSL in connection to the server, for possible choices see
   `SSL Mode Descriptions <https://www.postgresql.org/docs/11/libpq-ssl.html#LIBPQ-SSL-SSLMODE-STATEMENTS>`_.

.. envvar:: POSTGRES_ALTER_ROLE

    Configures name of the PostgreSQL role to alter during the database migration, see :ref:`config-postgresql`.

    Defaults to :envvar:`POSTGRES_USER`.

.. envvar:: POSTGRES_CONN_MAX_AGE

   .. versionadded:: 4.8.1

   The lifetime of a database connection, as an integer of seconds. Use 0 to
   close database connections at the end of each request.

   .. versionchanged:: 5.1

      The default behavior is to have unlimited persistent database connections.

   Enabling connection persistence will typically, cause more open connection
   to the database. Please adjust your database configuration prior enabling.

   Example configuration:

   .. code-block:: yaml

       environment:
           POSTGRES_CONN_MAX_AGE: 3600

   .. seealso::

      * :setting:`django:CONN_MAX_AGE`
      * :ref:`django:persistent-database-connections`

.. envvar:: POSTGRES_DISABLE_SERVER_SIDE_CURSORS

   .. versionadded:: 4.9.1

   Disable server side cursors in the database. This is necessary in some
   :command:`pgbouncer` setups.

   Example configuration:

   .. code-block:: yaml

       environment:
           POSTGRES_DISABLE_SERVER_SIDE_CURSORS: 1

   .. seealso::

      * :setting:`DISABLE_SERVER_SIDE_CURSORS <django:DATABASE-DISABLE_SERVER_SIDE_CURSORS>`
      * :ref:`django:transaction-pooling-server-side-cursors`

.. envvar:: WEBLATE_DATABASES

   .. versionadded:: 5.1

   Set to false to disable environment based configuration of the database
   connection. Use :ref:`docker-settings-override` to configure the database
   connection manually.

Database backup settings
++++++++++++++++++++++++

.. seealso::
    :ref:`backup-dumps`

.. envvar:: WEBLATE_DATABASE_BACKUP

    Configures the daily database dump using :setting:`DATABASE_BACKUP`. Defaults to ``plain``.


Datastore server setup
++++++++++++++++++++++

Using Valkey or Redis is required by the Weblate container and you have to
provide a connection parameters when running Weblate in Docker.

The datastore and any proxy must support RESP3.

.. seealso::

   :ref:`production-cache` for version requirements and troubleshooting
   ``unknown command HELLO`` errors.

.. envvar:: REDIS_HOST

   The datastore server hostname or IP address. Defaults to ``cache``.

.. envvar:: REDIS_PORT

    The datastore server port. Defaults to ``6379``.

.. envvar:: REDIS_DB

    The datastore database number, defaults to ``1``.

.. envvar:: REDIS_USER

   .. versionadded:: 5.13

    The datastore database user, not used by default.

.. envvar:: REDIS_PASSWORD

    The datastore server password, not used by default.

    .. seealso::

         :ref:`docker-secrets`

.. envvar:: REDIS_TLS

    Enables using SSL for the datastore connection.

.. envvar:: REDIS_VERIFY_SSL

    Can be used to disable SSL certificate verification for the datastore connection.

.. _docker-mail:

Email server setup
++++++++++++++++++

To make outgoing e-mail work, you need to provide a mail server.

Example TLS configuration:

.. code-block:: yaml

    environment:
        WEBLATE_EMAIL_HOST: smtp.example.com
        WEBLATE_EMAIL_HOST_USER: user
        WEBLATE_EMAIL_HOST_PASSWORD: pass

Example SSL configuration:

.. code-block:: yaml

    environment:
        WEBLATE_EMAIL_HOST: smtp.example.com
        WEBLATE_EMAIL_PORT: 465
        WEBLATE_EMAIL_HOST_USER: user
        WEBLATE_EMAIL_HOST_PASSWORD: pass
        WEBLATE_EMAIL_USE_TLS: 0
        WEBLATE_EMAIL_USE_SSL: 1


.. seealso::

   :ref:`out-mail`

.. envvar:: WEBLATE_EMAIL_HOST

    Mail server hostname or IP address.

    .. seealso::

       * :envvar:`WEBLATE_EMAIL_PORT`
       * :envvar:`WEBLATE_EMAIL_USE_SSL`
       * :envvar:`WEBLATE_EMAIL_USE_TLS`
       * :setting:`django:EMAIL_HOST`

.. envvar:: WEBLATE_EMAIL_PORT

    Mail server port, defaults to 25.

    .. seealso::

       :setting:`django:EMAIL_PORT`

.. envvar:: WEBLATE_EMAIL_HOST_USER

    E-mail authentication user.

    .. seealso::

       :setting:`django:EMAIL_HOST_USER`

.. envvar:: WEBLATE_EMAIL_HOST_PASSWORD

    E-mail authentication password.

    .. seealso::

       * :ref:`docker-secrets`
       * :setting:`django:EMAIL_HOST_PASSWORD`

.. envvar:: WEBLATE_EMAIL_USE_SSL

    Whether to use an implicit TLS (secure) connection when talking to the SMTP
    server. In most e-mail documentation, this type of TLS connection is referred
    to as SSL. It is generally used on port 465. If you are experiencing
    problems, see the explicit TLS setting :envvar:`WEBLATE_EMAIL_USE_TLS`.

    .. versionchanged:: 4.11

       The SSL/TLS support is automatically enabled based on the
       :envvar:`WEBLATE_EMAIL_PORT`.

    .. seealso::

       * :envvar:`WEBLATE_EMAIL_PORT`
       * :envvar:`WEBLATE_EMAIL_USE_TLS`
       * :setting:`django:EMAIL_USE_SSL`

.. envvar:: WEBLATE_EMAIL_USE_TLS

    Whether to use a TLS (secure) connection when talking to the SMTP server.
    This is used for explicit TLS connections, generally on port 587 or 25. If
    you are experiencing connections that hang, see the implicit TLS setting
    :envvar:`WEBLATE_EMAIL_USE_SSL`.

    .. versionchanged:: 4.11

       The SSL/TLS support is automatically enabled based on the
       :envvar:`WEBLATE_EMAIL_PORT`.

    .. seealso::

       * :envvar:`WEBLATE_EMAIL_PORT`
       * :envvar:`WEBLATE_EMAIL_USE_SSL`
       * :setting:`django:EMAIL_USE_TLS`

.. envvar:: WEBLATE_EMAIL_BACKEND

    Configures Django back-end to use for sending e-mails.

    Set to ``django_ses.SESBackend`` to use AWS SES.

    .. seealso::

       * :ref:`production-email`
       * :setting:`django:EMAIL_BACKEND`

.. envvar:: WEBLATE_AWS_SES_REGION_NAME

    AWS region for SES (e.g. ``us-east-1``). Sets
    ``AWS_SES_REGION_NAME`` and derives
    :envvar:`WEBLATE_AWS_SES_REGION_ENDPOINT` automatically unless
    that variable is set explicitly. If not set, the region must be
    available through the standard boto3 credential chain (e.g.
    ``AWS_DEFAULT_REGION`` or an AWS profile).

.. envvar:: WEBLATE_AWS_SES_REGION_ENDPOINT

    SES endpoint hostname. When set, it is passed to django-ses
    directly regardless of :envvar:`WEBLATE_AWS_SES_REGION_NAME`.
    When not set but :envvar:`WEBLATE_AWS_SES_REGION_NAME` is
    provided, defaults to ``email.<region>.amazonaws.com``. Override
    when using a VPC or custom endpoint.

.. envvar:: WEBLATE_USE_SES_V2

    Set to ``true`` to use the SES v2 API (``SendEmail``) instead of
    the legacy ``SendRawEmail`` call. Boolean setting (use ``"true"``
    or ``"false"``).

.. envvar:: WEBLATE_AUTO_UPDATE

    Configures if and how Weblate should update repositories.

    The default, ``"false"``, fetches remote changes daily without merging them
    into the working copy; it does not disable daily updates. Set to ``"true"``
    to also merge remote changes into the working copy.

    .. seealso::

        :setting:`AUTO_UPDATE` for details on how updates are scheduled throughout
        the day.

    .. note:: This is a Boolean setting (use ``"true"`` or ``"false"``).

Site integration
++++++++++++++++

.. envvar:: WEBLATE_GET_HELP_URL

   Configures :setting:`GET_HELP_URL`.

.. envvar:: WEBLATE_STATUS_URL

   Configures :setting:`STATUS_URL`.

.. envvar:: WEBLATE_LEGAL_URL

   Configures :setting:`LEGAL_URL`.

.. envvar:: WEBLATE_PRIVACY_URL

   Configures :setting:`PRIVACY_URL`.

.. envvar:: WEBLATE_PASSWORD_RESET_URL

   Configures :setting:`PASSWORD_RESET_URL`.

Collecting error reports and monitoring performance
+++++++++++++++++++++++++++++++++++++++++++++++++++

It is recommended to collect errors from the installation systematically,
see :ref:`collecting-errors`.

To enable support for Rollbar, set the following:

.. envvar:: ROLLBAR_KEY

    Your Rollbar post server access token.

.. envvar:: ROLLBAR_ENVIRONMENT

    Your Rollbar environment, defaults to ``production``.

To enable support for Sentry, set following:

.. envvar:: SENTRY_DSN

    Your Sentry DSN, see :setting:`SENTRY_DSN`.

.. envvar:: SENTRY_ENVIRONMENT

    Your Sentry Environment (optional), defaults to :envvar:`WEBLATE_SITE_DOMAIN`.

.. envvar:: SENTRY_MONITOR_BEAT_TASKS

    Selects which Celery Beat tasks to monitor with Sentry. Use ``none``,
    ``heartbeat`` (default), or ``all``. Existing ``true``, ``yes``, and ``1``
    values select ``all``. Existing ``false``, ``no``, ``0``, and empty values
    select ``none``. See :setting:`SENTRY_MONITOR_BEAT_TASKS`.

.. envvar:: SENTRY_TRACES_SAMPLE_RATE

   Configures :setting:`SENTRY_TRACES_SAMPLE_RATE`.

   **Example:**

   .. code-block:: yaml

       environment:
         SENTRY_TRACES_SAMPLE_RATE: 0.5

.. envvar:: SENTRY_PROFILES_SAMPLE_RATE

   Configures :setting:`SENTRY_PROFILES_SAMPLE_RATE`.
   The default ``1`` profiles sampled traces. Fractional values select
   profiler sessions when the SDK initializes.

   **Example:**

   .. code-block:: yaml

       environment:
         SENTRY_PROFILES_SAMPLE_RATE: 0.5

.. envvar:: SENTRY_SEND_PII

   Configures :setting:`SENTRY_SEND_PII`.

To enable support for Google Cloud Error Reporting, set following:

.. envvar:: GOOGLE_CLOUD_ERROR_REPORTING_ENABLED

   Enables :setting:`GOOGLE_CLOUD_ERROR_REPORTING`, defaults to ``False``.

.. envvar:: GOOGLE_CLOUD_ERROR_REPORTING_PROJECT

   Google Cloud project to report errors to. If omitted, the Google client uses
   application default credentials to detect the project.

.. envvar:: GOOGLE_CLOUD_ERROR_REPORTING_SERVICE

   Service name to use in Google Cloud Error Reporting, defaults to ``weblate``.

To enable support for OpenTelemetry tracing, set following:

.. envvar:: OPENTELEMETRY_ENABLED

   Enables :setting:`OPENTELEMETRY_ENABLED`, defaults to ``False``.

.. envvar:: OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT

   Configures :setting:`OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT`.

   **Example:**

   .. code-block:: yaml

       environment:
         OPENTELEMETRY_ENABLED: true
         OPENTELEMETRY_EXPORTER_OTLP_ENDPOINT: https://collector.example.com/v1/traces
         OPENTELEMETRY_TRACES_SAMPLE_RATE: 0.1

.. envvar:: OPENTELEMETRY_EXPORTER_OTLP_HEADERS

   Configures :setting:`OPENTELEMETRY_EXPORTER_OTLP_HEADERS` as a comma-separated
   ``name:value`` mapping.

.. envvar:: OPENTELEMETRY_EXTRA_RESOURCE_ATTRIBUTES

   Configures :setting:`OPENTELEMETRY_EXTRA_RESOURCE_ATTRIBUTES` as a
   comma-separated ``name:value`` mapping.

.. envvar:: OPENTELEMETRY_SERVICE_NAME

   Configures :setting:`OPENTELEMETRY_SERVICE_NAME`.

.. envvar:: OPENTELEMETRY_TRACES_SAMPLE_RATE

   Configures :setting:`OPENTELEMETRY_TRACES_SAMPLE_RATE`.

Localization CDN
++++++++++++++++

.. envvar:: WEBLATE_LOCALIZE_CDN_URL
.. envvar:: WEBLATE_LOCALIZE_CDN_PATH

    .. versionadded:: 4.2.1

    Configuration for CDN add-ons, including :ref:`addon-weblate.cdn.cdnjs`
    and :ref:`addon-weblate.cdn.files`.

    The :envvar:`WEBLATE_LOCALIZE_CDN_PATH` is path within the container. It
    should be stored on the persistent volume and not in the transient storage.

    One of possibilities is storing that inside the Weblate data dir:

    .. code-block:: yaml

        environment:
          WEBLATE_LOCALIZE_CDN_URL: https://cdn.example.com/
          WEBLATE_LOCALIZE_CDN_PATH: /app/data/l10n-cdn

    .. note::

       You are responsible for setting up serving of the files generated by
       Weblate, it only stores the files in configured location. See
       :ref:`cdn-server-security` for secure serving guidance.

    .. seealso::

       * :ref:`weblate-cdn`
       * :setting:`LOCALIZE_CDN_URL`
       * :setting:`LOCALIZE_CDN_PATH`


Changing enabled apps, checks, formats, add-ons, translation services, or autofixes
+++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

The built-in configuration of enabled checks, file formats, add-ons,
translation services, or autofixes can be adjusted by the following variables:

.. envvar:: WEBLATE_ADD_APPS
.. envvar:: WEBLATE_REMOVE_APPS
.. envvar:: WEBLATE_ADD_CHECK
.. envvar:: WEBLATE_REMOVE_CHECK
.. envvar:: WEBLATE_ADD_AUTOFIX
.. envvar:: WEBLATE_REMOVE_AUTOFIX
.. envvar:: WEBLATE_ADD_FORMATS
.. envvar:: WEBLATE_REMOVE_FORMATS
.. envvar:: WEBLATE_ADD_ADDONS
.. envvar:: WEBLATE_REMOVE_ADDONS
.. envvar:: WEBLATE_ADD_MACHINERY

   .. versionadded:: 5.6.1

.. envvar:: WEBLATE_REMOVE_MACHINERY

   .. versionadded:: 5.6.1

**Example:**

.. code-block:: yaml

    environment:
      WEBLATE_REMOVE_AUTOFIX: weblate.trans.autofixes.whitespace.SameBookendingWhitespace
      WEBLATE_REMOVE_FORMATS: weblate.formats.ttkit.PoFormat
      WEBLATE_ADD_ADDONS: customize.addons.MyAddon,customize.addons.OtherAddon

.. seealso::

   * :setting:`CHECK_LIST`
   * :setting:`AUTOFIX_LIST`
   * :setting:`WEBLATE_FORMATS`
   * :setting:`WEBLATE_ADDONS`
   * :setting:`django:INSTALLED_APPS`
   * :setting:`WEBLATE_MACHINERY`

Container settings
++++++++++++++++++

.. envvar:: WEBLATE_WORKERS

   .. versionadded:: 4.6.1

   Base number of worker processes running in the container. When not set it is
   determined automatically on container startup based on number of CPU cores
   available.

   It is used to determine :envvar:`CELERY_MAIN_OPTIONS`,
   :envvar:`CELERY_COMBINED_OPTIONS`,
   :envvar:`CELERY_NOTIFY_OPTIONS`, :envvar:`CELERY_MEMORY_OPTIONS`,
   :envvar:`CELERY_TRANSLATE_OPTIONS`, :envvar:`CELERY_BACKUP_OPTIONS`,
   :envvar:`WEB_WORKERS`, and :envvar:`WEB_BLOCKING_THREADS`. You can use these
   settings to fine-tune.

.. envvar:: CELERY_WORKER_MODE

   .. versionadded:: 2026.9.1

   Selects how Celery workers are run in the container. Supported modes are:

   ``combined``
      Runs one prefork worker for all queues. This is the default and reduces
      memory usage by sharing the application startup memory. Its concurrency
      defaults to three times :envvar:`WEBLATE_WORKERS`, and its prefetch
      multiplier defaults to one.
   ``split``
      Runs a separate prefork worker for each queue. This matches the behavior
      of container versions before 2026.9.1 and allows each queue to be tuned
      independently.
   ``single``
      Runs all queues in one process using the solo pool. This minimizes memory
      usage, but noticeably reduces task throughput.

   Explicit :envvar:`WEBLATE_SERVICE` selection takes precedence over this
   setting in horizontally scaled deployments.

.. envvar:: CELERY_COMBINED_OPTIONS

   .. versionadded:: 2026.9.1

   Configures the worker used by ``CELERY_WORKER_MODE=combined``. By default,
   its concurrency is three times :envvar:`WEBLATE_WORKERS`. The worker uses a
   prefetch multiplier of one unless overridden here.

   .. code-block:: yaml

       environment:
         CELERY_COMBINED_OPTIONS: --concurrency 12 --prefetch-multiplier 1

   .. seealso::

      * :doc:`Celery worker options <celery:reference/celery.bin.worker>`
      * :ref:`celery`

.. envvar:: CELERY_MAIN_OPTIONS
.. envvar:: CELERY_NOTIFY_OPTIONS
.. envvar:: CELERY_MEMORY_OPTIONS
.. envvar:: CELERY_TRANSLATE_OPTIONS
.. envvar:: CELERY_BACKUP_OPTIONS

    These variables allow you to adjust Celery worker options in
    ``CELERY_WORKER_MODE=split``. It can be useful to adjust concurrency
    (``--concurrency 16``), prefetching
    (``--prefetch-multiplier 4``), or use different pool implementation
    (``--pool=gevent``). Command-line options take precedence over corresponding
    Celery settings, allowing each worker category to use a different prefetch
    multiplier. When any of these variables is set in ``combined`` or
    ``single`` mode, the container logs a startup warning that it is ignored.

    By default, the number of concurrent workers is based on :envvar:`WEBLATE_WORKERS`.

    **Example:**

    .. code-block:: yaml

        environment:
          CELERY_MAIN_OPTIONS: --concurrency 16 --prefetch-multiplier 1

    .. seealso::

       * :doc:`Celery worker options <celery:reference/celery.bin.worker>`
       * :ref:`celery`

.. envvar:: CELERY_BEAT_OPTIONS

   Configures the Celery beat scheduler in all worker modes.

.. envvar:: CELERY_SINGLE_OPTIONS

   Configures the worker used by ``CELERY_WORKER_MODE=single``.

   .. seealso::

      * :doc:`Celery worker options <celery:reference/celery.bin.worker>`
      * :ref:`minimal-celery`

.. envvar:: CELERY_SINGLE_PROCESS

   .. versionadded:: 5.7.1
   .. deprecated:: 2026.9.1

   Compatibility alias for ``CELERY_WORKER_MODE=single``. When set to ``1``
   without :envvar:`CELERY_WORKER_MODE`, the container starts in ``single``
   mode and logs a warning asking you to update the setting. If both variables
   are set, :envvar:`CELERY_WORKER_MODE` takes precedence.

   .. seealso::

      :ref:`minimal-celery`

.. envvar:: WEBLATE_ASGI

   .. versionadded:: 2026.8

   Set to ``1`` to run the web application using ASGI instead of WSGI. This is
   an opt-in setting intended for testing the transition to ASGI. WSGI remains
   the default for now, but a future release will run ASGI only and remove this
   setting.

   .. code-block:: yaml

       environment:
         WEBLATE_ASGI: 1

   .. seealso::

      :ref:`running-granian-asgi`

.. envvar:: WEB_WORKERS

    Configure how many web application workers should be executed.

    It defaults to half of :envvar:`WEBLATE_WORKERS`, but is always at least 2.

    **Example:**

    .. code-block:: yaml

        environment:
          WEB_WORKERS: 4

   .. versionchanged:: 5.13

      :envvar:`WEB_WORKERS` configures how many worker processes will be used by :program:`granian`.

.. envvar:: WEB_BLOCKING_THREADS

   Configure how many blocking WSGI threads each :program:`granian` worker can
   use. It defaults to twice :envvar:`WEBLATE_WORKERS` and is ignored when
   :envvar:`WEBLATE_ASGI` is enabled.

   The maximum number of simultaneous WSGI requests is approximately
   :envvar:`WEB_WORKERS` multiplied by :envvar:`WEB_BLOCKING_THREADS`. Each
   thread can hold its own database connection, so keep the resulting total
   within the database connection limit.

   **Example:**

   .. code-block:: yaml

       environment:
         WEB_WORKERS: 2
         WEB_BLOCKING_THREADS: 8

.. envvar:: WEBLATE_SERVICE

   Defines which services should be executed inside the container. Use this for :ref:`docker-scaling`.

   Following services are defined:

   ``celery-beat``
      Celery task scheduler, only one instance should be running.
      This container is also responsible for the database structure migrations
      and it should be started prior others.
   ``celery-backup``
      Celery worker for backups, only one instance should be running.
   ``celery-combined``
      Combined Celery worker for all task queues.
   ``celery-celery``
      Generic Celery worker.
   ``celery-memory``
      Translation memory Celery worker.
   ``celery-notify``
      Notifications Celery worker.
   ``celery-single``
      Single-process Celery worker for all task queues.
   ``celery-translate``
      Automatic translation Celery worker.
   ``web``
      Web server.

   .. seealso::

      :ref:`background-tasks-internals`

.. envvar:: WEBLATE_RECOVER_GIT

   .. versionadded:: 2026.12

   Set to ``1`` to run :wladmin:`recovergit` for all components on every
   container start, after the database migrations. This queues rebuilding the
   repository checkouts missing from the data volume, which is useful when the
   volume can be lost, see :ref:`kubernetes-recovery`. Defaults to ``0``.

   Like the database migrations, it runs only in the container that applies
   them, see :envvar:`WEBLATE_SERVICE`.

.. envvar:: WEBLATE_ANUBIS_URL

   .. versionadded:: 5.11.4

   URL of `Anubis`_ server to handle subrequest authentication. This can be
   useful to filter incoming HTTP requests using proof-of-work to stop AI
   crawlers. You need to configure `Anubis for Subrequest Authentication`_ to
   make it work.

   Use an ``http://`` or ``https://`` URL with a valid hostname or IPv4 address.
   The URL can include a port and a simple slash-separated path using ASCII
   letters, digits, ``_``, and ``-``. Credentials, queries, fragments, and IPv6
   addresses are not supported.

   .. seealso::

      * :ref:`docker-anubis`
      * `Anubis`_

.. _Anubis: https://anubis.techaro.lol/
.. _Anubis for Subrequest Authentication: https://anubis.techaro.lol/docs/admin/configuration/subrequest-auth

.. _docker-volume:

Docker container volumes
------------------------

There are two volumes (:file:`data` and :file:`cache`) exported by the Weblate
container.

.. note::

   The other service containers (such as PostgreSQL or Valkey) have their data
   volumes as well and are required to maintain Weblate persistence.

   The PostgreSQL container stores the database in the
   :file:`/var/lib/postgresql` volume and Valkey in the :file:`/data` volume.
   Valkey container does not save the data by default and needs additional
   configuration to enable persistence.

   Base your configuration on Weblate-provided examples or consult their
   documentation for more information.

The :file:`data` volume is mounted as :file:`/app/data` and is used to store
Weblate persistent data such as cloned repositories or to customize Weblate
installation. :setting:`DATA_DIR` describes in more detail what is stored here.
Screenshots and fonts can be stored outside of this volume, see
:envvar:`WEBLATE_MEDIA_STORAGE_BACKEND` and
:envvar:`WEBLATE_FONTS_STORAGE_BACKEND`.

The :file:`data` volume is also place to store Weblate customization such as
:ref:`docker-settings-override`, :ref:`docker-static-override` or
:ref:`docker-python-override`.

The placement of the Docker volume on host system depends on your Docker
configuration, but usually it is stored in
:file:`/var/lib/docker/volumes/weblate-docker_weblate-data/_data/` (the path
consist of name of your docker-compose directory, container, and volume names).

The :file:`cache` volume is mounted as :file:`/app/cache` and is used to store static
files and :setting:`CACHE_DIR`. Its content is recreated on container startup
and the volume can be mounted using ephemeral filesystem such as `tmpfs`, but
the mount has to allow execution because Weblate stores generated helper files
there.

When mounting :file:`/app/cache` explicitly as ``tmpfs`` in Docker Compose,
enable execution:

.. code-block:: yaml

   tmpfs:
     - /app/cache:exec

When also setting ownership options, keep the ``exec`` option:

.. code-block:: yaml

   tmpfs:
     - /app/cache:exec,uid=1000,gid=1000

When creating the volumes manually, the directories should be owned by UID 1000
as that is user used inside the container.

Weblate container can also be executed with a read-only root file system. In
this case, two additional ``tmpfs`` volumes should be mounted: :file:`/tmp` and
:file:`/run`.


.. seealso::

   * `Docker volumes documentation <https://docs.docker.com/engine/storage/volumes/>`_
   * :setting:`DATA_DIR`
   * :setting:`CACHE_DIR`

Read-only root filesystem
+++++++++++++++++++++++++

.. versionadded:: 4.18

When running the container with a read-only root filesystem, two additional
`tmpfs` volumes are required - :file:`/tmp` and :file:`/run`.


.. _docker-custom-config:

Configuration beyond environment variables
------------------------------------------

:ref:`Docker environment variables <docker-environment>` are intended to expose
most :ref:`configuration settings <config>` of relevance for Weblate
installations.

If you find a setting that is not exposed as an environment variable, and you
believe that it should be, feel free to :ref:`ask for it to be exposed in a
future version of Weblate <report-issue>`.

If you need to modify a setting that is not exposed as a Docker environment
variable, you can still do so, either :ref:`from the data volume
<docker-settings-override>` or :ref:`extending the Docker image
<docker-custom-settings>`.

.. seealso::

   :doc:`../customize`

.. _docker-settings-override:

Overriding settings from the data volume
++++++++++++++++++++++++++++++++++++++++

You can create a file at :file:`/app/data/settings-override.py`, i.e. at the
root of the :ref:`data volume <docker-volume>`, to extend or override settings
defined through environment variables.


.. _docker-custom-settings:

Overriding settings by extending the Docker image
+++++++++++++++++++++++++++++++++++++++++++++++++

To override settings at the Docker image level instead of from the data volume:

#. :ref:`Create a custom Python package <custom-module>`.

#. Add a module to your package that imports all settings from
   ``weblate.settings_docker``.

   For example, within the example package structure defined at
   :ref:`custom-module`, you could create a file at
   ``weblate_customization/weblate_customization/settings.py`` with the
   following initial code:

   .. code-block:: python

       from weblate.settings_docker import *

#. Create a custom ``Dockerfile`` that inherits from the official Weblate
   Docker image, and then installs your package and points the
   ``DJANGO_SETTINGS_MODULE`` environment variable to your settings module:

   .. code-block:: docker

       FROM weblate/weblate

       USER root

       COPY weblate_customization /usr/src/weblate_customization
       RUN source /app/venv/bin/activate && uv pip install --no-cache-dir /usr/src/weblate_customization
       ENV DJANGO_SETTINGS_MODULE=weblate_customization.settings

       USER 1000

#. Instead of using the official Weblate Docker image, build a custom image
   from this ``Dockerfile`` file.

   There is `no clean way <https://github.com/docker/compose/issues/7231>`__
   to do this with ``docker-compose.override.yml``. You *could* add
   ``build: .`` to the ``weblate`` node in that file, but then your custom
   image will be tagged as ``weblate/weblate`` in your system, which could be
   problematic.

   So, instead of using the ``docker-compose.yml`` straight from the `official
   repository <https://github.com/WeblateOrg/docker-compose>`__, unmodified,
   and extending it through ``docker-compose.override.yml``, you may want to
   make a copy of the official ``docker-compose.yml`` file, and edit your copy
   to replace ``image: weblate/weblate`` with ``build: .``.

   See the `Compose file build reference`_ for details on building images from
   source when using ``docker-compose``.

   .. _Compose file build reference: https://docs.docker.com/reference/compose-file/build/

#. Extend your custom settings module to define or redefine settings.

   You can define settings before or after the import statement above to
   determine which settings take precedence. Settings defined before the
   import statement can be overridden by environment variables and setting
   overrides defined in the data volume. Setting defined after the import
   statement cannot be overridden.

   You can also go further. For example, you can reproduce some of the things
   that ``weblate.docker_settings`` `does
   <https://github.com/WeblateOrg/weblate/blob/main/weblate/settings_docker.py>`__,
   such as exposing settings as environment variables, or allow overriding
   settings from Python files in the data volume.

.. _docker-static-override:

Replacing logo and other static files
+++++++++++++++++++++++++++++++++++++

The static files coming with Weblate can be overridden by placing into
:file:`/app/data/python/customize/static` (see :ref:`docker-volume`). For
example creating :file:`/app/data/python/customize/static/favicon.ico` will
replace the favicon.

.. hint::

   The files are copied to the corresponding location upon container startup, so
   a restart of Weblate is needed after changing the content of the volume.

This approach can be also used to override Weblate templates. For example,
custom :ref:`legal` documents and styles can be provided as described in
:ref:`legal-customization`.

Alternatively you can also include own module (see :doc:`../customize`) and add
it as separate volume to the Docker container, for example:

.. code-block:: yaml

  weblate:
    volumes:
      - weblate-data:/app/data
      - ./weblate_customization/weblate_customization:/app/data/python/weblate_customization
    environment:
      WEBLATE_ADD_APPS: weblate_customization

.. _docker-python-override:

Customizing code
++++++++++++++++

.. note::

   The internal Weblate API may vary significantly between releases and is not
   meant to be stable. Please review your custom code interacting with Weblate
   internals on each upgrade.

You can place additional Python code into :file:`/app/data/python/customize`
(see :ref:`docker-volume`). It is already installed as a Django application
inside Weblate (this is used for customizing templates and static files as
described above).

This can be used to place any code (for example :ref:`own-checks`) or to add
custom maintenance tasks to the Celery task scheduler.

.. literalinclude:: ../../../weblate/examples/custom_tasks.py
   :language: python
   :caption: An example of custom scheduled tasks in :file:`/app/data/python/customize/tasks.py`.

Integrating third-party containers
----------------------------------

The Weblate Docker setup can be extended with additional containers to provide
complementary services such as machine translation, spell checking, or other
tools that enhance the translation workflow. These services can be integrated
into your Docker Compose configuration and work alongside Weblate.

When adding third-party containers, consider the following:

* **Network connectivity**: Ensure containers can communicate with each other by placing them on the same Docker network
* **Data persistence**: Use volumes for services that need to persist data
* **Security**: Configure appropriate access controls and avoid exposing unnecessary ports

.. _docker-libretranslate:

LibreTranslate Docker container integration
+++++++++++++++++++++++++++++++++++++++++++

`LibreTranslate <https://libretranslate.com/>`_ is a free and open-source machine
translation service that can be self-hosted. Integrating it with Weblate provides
offline machine translation capabilities without relying on external services.

You can incorporate the LibreTranslate service into your Weblate deployment by including it in a :file:`docker-compose.override.yml` file. Since it runs within the Docker network, it's only accessible to Weblate and not exposed to the public internet.

Basic setup using :file:`docker-compose.override.yml`:

.. code-block:: yaml

   services:
     libretranslate:
       image: libretranslate/libretranslate:latest
       command: --disable-web-ui
       restart: unless-stopped
       environment:
         LT_UPDATE_MODELS: true
       volumes:
         - libretranslate_models:/home/libretranslate/.local:rw
       healthcheck:
         test: ['CMD-SHELL', './venv/bin/python scripts/healthcheck.py']
         interval: 10s
         timeout: 4s
         retries: 4
         start_period: 5s

   volumes:
     libretranslate_models:

For GPU-accelerated translation (if you have NVIDIA GPU available):

.. code-block:: yaml

   services:
     libretranslate:
       image: libretranslate/libretranslate:latest-cuda
       command: --disable-web-ui
       restart: unless-stopped
       environment:
         LT_UPDATE_MODELS: true
         PUID: root
       volumes:
         - libretranslate_models:/home/libretranslate/.local:rw
       healthcheck:
         test: ['CMD-SHELL', './venv/bin/python scripts/healthcheck.py']
         interval: 10s
         timeout: 4s
         retries: 4
         start_period: 5s
       deploy:
         resources:
           reservations:
             devices:
               - driver: nvidia
                 count: 1
                 capabilities: [gpu]

   volumes:
     libretranslate_models:

After starting the services with ``docker compose down && docker compose up -d``,
configure LibreTranslate in Weblate:

1. Access the Weblate admin interface
2. Navigate to :guilabel:`Manage` → :guilabel:`Translation services`
3. Add a new LibreTranslate service with:

   :Service: LibreTranslate
   :API URL: ``http://libretranslate:5000``
   :API key: Leave empty

LibreTranslate is now configured and available for machine translation in Weblate.

.. note::

   * The LibreTranslate service runs without the web UI (``--disable-web-ui``) and is only accessible via the API within the Docker network.
   * Models are automatically updated when the container starts. (``LT_UPDATE_MODELS: true``)
   * Data is persisted using Docker volumes for optimal performance and data safety.
   * Health checks ensure that the Docker engine properly observes the state of the service.
   * For GPU acceleration, use the CUDA image variant and ensure your system has NVIDIA Docker support. This container runs as a privileged user to be able to use the GPU.
   * No external ports are exposed, making the setup secure by default.

.. seealso::

   * :ref:`mt-libretranslate`
   * `LibreTranslate Docker documentation`_
   * :ref:`machine-translation-setup`

.. _LibreTranslate Docker documentation: https://docs.libretranslate.com/guides/installation/#with-docker

.. _docker-anubis:

Anubis Docker container integration
+++++++++++++++++++++++++++++++++++

`Anubis`_ is a web AI firewall utility to block AI scrapers and other disruptive
traffic on the server. It is typically needed for publicly open Weblate
installations to avoid excessive load caused by scraping.

Anubis can be deployed using Docker Compose:

.. code-block:: yaml

   anubis:
      image: ghcr.io/techarohq/anubis:latest
      environment:
         BIND: ":8923"
         DIFFICULTY: "4"
         METRICS_BIND: ":9090"
         SERVE_ROBOTS_TXT: "false"
         OG_PASSTHROUGH: "false"
         # The single space in TARGET enables subrequest authentication
         TARGET: " "
         # The redirect domain has to match WEBLATE_SITE_DOMAIN
         REDIRECT_DOMAINS: weblate.example.com
         # Generate a random private key using: openssl rand -hex 32
         ED25519_PRIVATE_KEY_HEX: "..."
         # Customize your Anubis policy
         POLICY_FNAME: /data/botPolicies.yaml
      healthcheck:
         test: ["CMD", "anubis", "--healthcheck"]
         interval: 5s
         timeout: 30s
         retries: 5
         start_period: 500ms
      volumes:
         - anubis-data:/data

   volumes:
      anubis-data:

.. note::

   The ``anubis-data`` volume in the above configuration is expected to contain
   :file:`botPolicies.yaml` with a bot policy configured to your needs.

   At minimum, you need to adjust status codes as described in
   https://anubis.techaro.lol/docs/admin/configuration/subrequest-auth.

   It is also recommended to configure persistent storage backend as described in
   https://anubis.techaro.lol/docs/admin/policies/#storage-backends.


Restrict Anubis's ``REDIRECT_DOMAINS`` to your intended public hostnames, matching
:envvar:`WEBLATE_SITE_DOMAIN` as shown above.

Challenge redirects and their return destinations use :envvar:`WEBLATE_SITE_DOMAIN`,
including when a request arrives through an alias. Set :envvar:`WEBLATE_ENABLE_HTTPS`
to ``1`` when a reverse proxy terminates TLS so these redirects use the public
HTTPS origin. Built-in TLS also selects HTTPS automatically. Include any public
nonstandard port in :envvar:`WEBLATE_SITE_DOMAIN`.

You can then turn on the Anubis usage in Weblate using:

.. code-block:: yaml

   environment:
      WEBLATE_ANUBIS_URL: http://anubis:8923

.. seealso::

   :envvar:`WEBLATE_ANUBIS_URL`

Application-aware proof of work
+++++++++++++++++++++++++++++++

.. versionadded:: 2026.11

This integration is a technology preview. See :ref:`bot-protection` for its
stability and maintenance policy.

.. envvar:: WEBLATE_BOT_PROTECTION_ENABLED
.. envvar:: WEBLATE_BOT_PROTECTION_DIFFICULTY
.. envvar:: WEBLATE_BOT_PROTECTION_CHALLENGE_AGE
.. envvar:: WEBLATE_BOT_PROTECTION_COOKIE_AGE
.. envvar:: WEBLATE_BOT_PROTECTION_CACHE_ALIAS
.. envvar:: WEBLATE_BOT_PROTECTION_EXEMPT_PATHS
.. envvar:: WEBLATE_BOT_PROTECTION_EXEMPT_AGENTS
.. envvar:: WEBLATE_BOT_PROTECTION_CRAWLER_FILE
.. envvar:: WEBLATE_BOT_PROTECTION_CRAWLER_RULES
.. envvar:: WEBLATE_BOT_PROTECTION_UNWANTED_AGENTS
.. envvar:: WEBLATE_BOT_PROTECTION_UNWANTED_ACTION

Enable :ref:`bot-protection` with :envvar:`WEBLATE_BOT_PROTECTION_ENABLED` set to
``1``. The Django gate works without an Anubis container. During migration,
remove ``WEBLATE_ANUBIS_URL`` from the container environment and recreate the
container to remove the NGINX Anubis subrequest gate. Keeping both enabled can
produce two challenges; application authentication cannot bypass an upstream
Anubis challenge. Existing Anubis configuration and cookies are not modified or
trusted by the application gate.

Every ``BOT_PROTECTION_*`` setting has a matching ``WEBLATE_BOT_PROTECTION_*``
environment variable: ``DIFFICULTY`` (4), ``CHALLENGE_AGE`` (300), ``COOKIE_AGE``
(3600), ``CACHE_ALIAS`` (default), ``EXEMPT_PATHS`` (empty list),
``EXEMPT_AGENTS`` (empty list), ``CRAWLER_FILE`` (empty), ``CRAWLER_RULES`` (empty
JSON object), ``UNWANTED_AGENTS`` (empty list), and ``UNWANTED_ACTION`` (challenge). Lists use the standard comma-separated
Docker setting syntax. Configure a persistent writable crawler snapshot and run
``weblate update_crawler_ranges`` daily from an external scheduler; application
workers do not perform refreshes. Restart application workers after updating
the snapshot; ranges are loaded only at startup and do not expire by age. Use
the existing shared cache for replay protection and best-effort verification
counters, shown in the management overview.

Set :envvar:`WEBLATE_BOT_PROTECTION_EXEMPT_AGENTS` to comma-separated,
case-insensitive User-Agent regular expressions for monitoring exemptions.
For example, ``^Weblate-Uptime/1\.0$`` exempts a monitor using that exact agent.
Matching requests bypass bot protection for all methods and paths, including
unwanted-agent denial. This trusts a spoofable header and does not grant
application access; see :setting:`BOT_PROTECTION_EXEMPT_AGENTS`.

HTTPS, trusted proxy IP handling, same-origin challenge assets, and bypassing
shared proxy caches for protected application routes are required. Deployments
with CDN-hosted static files must provide these challenge assets at the same
origin as Weblate.

Configuring PostgreSQL server
-----------------------------

The PostgreSQL container uses default PostgreSQL configuration and it won't
effectively utilize your CPU cores or memory. It is recommended to customize
the configuration to improve the performance.

The configuration can be adjusted as described in `Database Configuration` at
https://hub.docker.com/_/postgres. The configuration matching your environment
can be generated using https://pgtune.leopard.in.ua/.

Container internals
-------------------

The container is using :program:`supervisor` to start individual services. In
case of :ref:`docker-scaling`, it only starts single service in a container.

To check the services status use:

.. code-block:: sh

    docker compose exec --user weblate weblate supervisorctl status

The Celery services depend on :envvar:`CELERY_WORKER_MODE`. The default
``combined`` mode runs ``celery-combined``, while ``single`` mode runs
``celery-single``. You can stop all task processing in the default mode using:

.. code-block:: sh

    docker compose exec --user weblate weblate supervisorctl stop celery-combined

The ``split`` mode runs an individual service for each Celery queue (see
:ref:`celery` for details). In this mode, you can stop processing some tasks by
stopping the appropriate worker:

.. code-block:: sh

    docker compose exec --user weblate weblate supervisorctl stop celery-translate
