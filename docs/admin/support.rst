Getting support for Weblate
===========================


*Weblate* is copylefted libre software with community support.
Hosting subscribers receive priority support at no extra charge.
Prepaid help packages are available for everyone, including self-hosting users.
Find info about current support offerings at https://weblate.org/support.

The :ref:`cloudbackup` service is also available separately for self-hosted
installations. It does not require a hosting or separate support subscription.
You can purchase it from the :guilabel:`Backups` page in the management interface.

.. _activate-support:

Integrating support
-------------------

Purchased support packages can optionally be integrated into your Weblate
`subscription management <https://weblate.org/user/>`_ interface, from where you will find a link to it.
Basic instance details about your installation are also reported back to Weblate this way.
Weblate refreshes the support status daily and two minutes after Celery Beat
starts so the support portal shows the running version shortly after an upgrade.

For automated deployments, use :wladmin:`register_support` with your activation token.

.. image:: /screenshots/support.webp

.. _support-data:

Info sent to the Weblate
------------------------

* Your Weblate instance URL
* Its site title
* The version you are running
* Tallies of projects, components, languages, source strings, and users
* The public SSH key of your instance
* Monthly activity summaries from the instance statistics for the last 24 completed
  months, used to monitor subscription activity and rank
  servers in Discover Weblate. Months without stored metrics are reported as zero.

Monthly activity uses the same cached summaries as the instance statistics page
at :file:`/stats/`. These are trend indicators grouped by metric collection
month. Each daily metric counts the preceding day's changes, so the September
summary covers changes from August 31 through September 29. This keeps completed
monthly summaries independent of the collection job on the first day of the
following month. Use :doc:`/devel/reporting` for reports over exact date ranges.

Additionally, if you turn on :ref:`discover-weblate`:

* List of public and protected projects (name, URL, and website).

.. hint::
   Check what *Discover* shows publicly in the :ref:`discover-weblate` description.

No other data is submitted.

Integration services
--------------------

* See if your support package is still valid
* :ref:`cloudbackup`
* :ref:`discover-weblate`
* :ref:`support-contact`

.. hint::

   Purchased support packages are already activated upon purchase and can be used without integrating them.

For installations without integrated support, the management page offers
professional support for setup, maintenance, and troubleshooting. If you have
already purchased support, link your package there so the installation can
recognize it.

Superusers also receive a support reminder after login, at most once every
180 days per account. Use :guilabel:`Continue to Weblate` to return to the page
you were opening. The reminder does not apply to ordinary translators. Set
:setting:`SUPPORT_STATUS_CHECK` to ``False`` to disable this redirect, including
on community installations that do not need professional support. Docker
installations can use :envvar:`WEBLATE_SUPPORT_STATUS_CHECK`.

.. _support-contact:

Contacting customer care
------------------------

.. hint::

   If you do not have a support package yet, please refer to the
   :doc:`/contributing/issues` section for available community resources.

Subscribers can reach Weblate Care directly through the following channels:

* Email support at care@weblate.org.
* The `customer care portal <https://care.weblate.org/>`_
* The support form is available in the Weblate management interface after :ref:`activate-support`.

A subscription ensures timely and reliable help with setup, maintenance, and troubleshooting.

.. note::

   **Sending encrypted content**

   If you want to send an encrypted content, please use the public key for
   care@weblate.org with ID ``0961 62CE 141D 7FE4 B15D A9FA 73D9 298A CB26
   03F0``.

   This public key is available on the most commonly used key servers, using
   WKD or `directly from weblate.org
   <https://weblate.org/.well-known/openpgpkey/hu/7oq6zfqsndhzsmw94xm1e5yu8me8sjsx?l=care>`_.

.. _discover-weblate:

Discover Weblate
----------------

.. versionadded:: 4.5.2

*Discover* is an opt-in service making it easier for translators to find
other Weblate instances and communities.
Users can browse registered sites and find projects to contribute to on
https://weblate.org/discover/.

Getting listed
++++++++++++++

.. versionchanged:: 2026.7.1

   Discover Weblate registration can be started directly from the management
   interface without manually copying the activation token.

.. note::

   Make sure you are OK with publishing your instance name, URL, tally of projects, components, and users,
   together with names of public and protected projects for use on *Discover*.


Use the :guilabel:`Discover Weblate` panel in the management interface to
manage the listing.
If you have an activated support package, list your server by clicking
:guilabel:`Enable discovery`.
If the instance is not connected to weblate.org yet, start the registration by
clicking :guilabel:`Enable Discover Weblate`:

.. image:: /screenshots/support-discovery.webp

This opens the registration form on weblate.org and returns to your Weblate
management interface to complete activation with discovery already enabled.
The registration flow can be used from an account that has a support
subscription, but it registers the Discover Weblate listing; activating a
purchased support package is handled by :ref:`activate-support`.
Unlinking the support package disables the Discover Weblate listing.

You can also start from **Add yours** on the Discover page and follow the link
to your instance's management interface.

.. versionchanged:: 2026.12

   Upgrade to Weblate 2026.12 or later to register a new listing. Existing
   listings can continue reporting from their current Weblate version at
   the same URL.

After you enable discovery, weblate.org checks a verification endpoint on your
instance over HTTPS. Make sure your public HTTPS address and the
``.well-known/weblate-discovery/`` path under your Weblate installation are
reachable.

.. _customize-discover:

Listing customization
+++++++++++++++++++++

You are encouraged to provide an image (570 x 260 pixels) and description of your Weblate site
at https://weblate.org/user/. This improves your instance’s visibility in the list.
