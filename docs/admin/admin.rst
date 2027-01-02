.. _management-interface:

Management interface
====================

The management interface offers administration settings under the
:file:`/manage/` URL. It is available for users signed in with admin
privileges, accessible by using the wrench icon top right:

.. image:: /screenshots/support.webp

The sidebar groups pages by task and shows the options available to your account.
If an arrow appears next to a menu item, select it to show additional pages.
On smaller screens, select :guilabel:`Management menu` to open the sidebar.

The management interface includes:

* Support status, see :doc:`support`.
* Backups, see :doc:`backup`.
* Shared translation memory, see :doc:`memory`.
* :ref:`manage-performance` to review Weblate health and length of Celery queues.
* SSH keys management, see :ref:`ssh-repos`.
* Alerts overview for all components, see :ref:`alerts`.
* Users and teams, see :ref:`custom-acl`; site administrators can also
  :ref:`clean up user contributions <cleanup-user-contributions>`.
* :ref:`manage-appearance`.
* Configure :ref:`machine-translation-setup`.
* Configure site-wide addons, see :ref:`addons`.

.. _account-removal-diagnostics:

Investigating account removal
+++++++++++++++++++++++++++++

In the management interface, open :guilabel:`Users` and replace the default
``is:active`` search with the full former username or primary e-mail address.
If someone reused the identity, check the account ID and removal date.
Use ``is:pending-removal`` to check upcoming removals.

If you can edit users, open the account’s :guilabel:`Audit log` after verifying your identity.
For automatic removals, compare the inactivity cutoff with the last sign-in,
recorded activity, and last change performed. A change authored by the user
can have been made by someone else. The recorded activity can include
the last performed change.

The timeline shows when Weblate queued each notice. Check the mail server
logs for delivery problems. Older records can lack the former username,
decision details, or notice timestamps. Removal records expire according to
:setting:`AUDITLOG_EXPIRY`.

.. _manage-performance:

Performance report
++++++++++++++++++

This page provides an overview of Weblate configuration and performance status.

:guilabel:`Configuration errors` indicate issues present in your environment.
It covers missing optional dependencies (see :ref:`python-deps`), configuration
issues or delayed processing of background tasks (see :ref:`celery`).

:guilabel:`System checks` lists possible configuration issues. These can be
silenced using :setting:`django:SILENCED_SYSTEM_CHECKS`, see also
:doc:`django:howto/deployment/checklist`.

:guilabel:`Celery queues` provides overview of Celery queues. These typically
should be close to zero. The same can be obtained on the command line using
:wladmin:`celery_queues`.

:guilabel:`HTTP environment` allows you to see HTTP environment observed by
Weblate. This is useful when debugging reverse proxy configuration, see
:ref:`reverse-proxy`. :guilabel:`HTTP headers` shows complete HTTP request headers to provide additional information.

:guilabel:`System encoding` should list ``UTF-8`` encoding in all processes.
This needs to be configured in your system, see :ref:`production-encoding`.

:guilabel:`Connectivity` shows latencies to the database, cache, Celery, and
the filesystems used for data and cache directories. This might be useful to
diagnose connectivity and storage performance issues.

.. image:: /screenshots/performance-report.webp

.. _manage-appearance:

Appearance customization
++++++++++++++++++++++++

.. versionadded:: 4.4

.. note::

   The colors are currently used in both dark and light theme, so be careful
   when choosing them.

Colors, fonts, and page appearance can be customized here.

.. image:: /screenshots/appearance-settings.webp

If you are looking for more customization, see :doc:`/admin/customize`.

.. _admin-interface:

The Django admin interface
++++++++++++++++++++++++++

.. warning::

   Use with caution as this is a low level interface. You should not need it
   in most cases as most things are comfortably approachable through Weblate UI or API.

Here you can manage objects stored in the database, such as users, translations
and other settings.

Access to this interface requires recent identity verification. Weblate requests
a second factor when configured, or an existing sign-in credential otherwise.
It prompts you again when verification expires.

Use the search box to find users by team name or by the name or slug of the
team's defining project, or by the workspace name. Team searches also match
their defining project or workspace. Project, component, and workspace relations
use search instead of listing every object in sidebar filters; large editable
relations provide autocomplete controls.

In the :guilabel:`Reports` section, you can check the status of your site, tweak
it for :ref:`production`, or manage SSH keys used to access :ref:`vcs-repos`.

Use the Weblate UI or API for normal operations such as creating projects,
creating components, managing users, or posting announcements.

.. _bilingual:
.. _monolingual:

Project and component creation
------------------------------

Projects and components are created from the regular Weblate UI. Projects serve
as containers for translation components, and components can use bilingual or
monolingual translation files. See :ref:`project` and :ref:`component` for the
available settings, and :ref:`bimono` for how bilingual and monolingual
formats differ.

.. seealso::

   * :ref:`adding-projects`
   * :ref:`project`
   * :ref:`component`
   * :ref:`bimono`
