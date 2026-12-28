Releases and supported versions
===============================

This page summarizes the public release, security-update, and upgrade support
policies for Weblate. For maintainer release steps, see
:doc:`/contributing/release`. For upgrade commands, see :doc:`/admin/upgrade`.
For published release artifacts, SBOMs, signatures, and provenance
attestations, see :doc:`release-artifacts`.

.. _release-cycle:

Release cycle
-------------

Weblate uses calendar versioning with monthly releases. The version format is
``<YEAR>.<MONTH>.<PATCH>`` with a numeric, non-zero-padded month. Starting with
2027, the first release in a month includes the ``0`` patch, for example
``2027.1.0``. Later releases in the same month increment ``<PATCH>``, for
example ``2027.1.1``.

Monthly releases are usually published at the beginning of the month. Patch
releases include bug fixes, security fixes, and dependency updates which should
not wait for the next monthly release.

The Docker container includes an additional version component to track changes
in the container itself, such as dependencies. Fixed Docker image tags include
the patch component together with this build component. For 2026 releases that
omitted a ``0`` patch component, the Docker tag still included that patch, for
example ``2026.5.0.0`` for Weblate ``2026.5``. These updates may include
security updates.

.. _security-updates:

Security updates
----------------

Weblate provides security updates to address vulnerabilities and enhance the
application's security posture. Only the latest release is guaranteed to
receive security updates. Users are encouraged to keep Weblate up to date to
benefit from the latest security improvements.

Security update coverage and direct upgrade support are separate policies.

.. list-table::
   :header-rows: 1

   * - Version
     - Security update coverage
     - End of guaranteed security updates
     - Direct upgrade support
   * - Latest Weblate release
     - Guaranteed.
     - When the next Weblate release is published, normally the following
       month.
     - Supported.
   * - Older releases from the current or previous calendar year
     - Not guaranteed. Upgrade to the latest release to receive guaranteed
       security updates.
     - Ended when a newer Weblate release was published.
     - Direct upgrades are supported.
   * - Older releases
     - Not guaranteed.
     - Ended when a newer Weblate release was published.
     - Upgrade through the intermediate versions listed in
       :ref:`version-specific-instructions`.

Direct upgrades are supported from releases in the current or previous calendar
year. The first release in a new year drops direct upgrade support for releases
from the year before the previous year.
