Weblate testsuite and continuous integration
--------------------------------------------

Testsuites exist for most of the current code, increase coverage by adding testcases for any new
functionality, and verify that it works.

.. _ci-tests:

Continuous integration
++++++++++++++++++++++

Weblate relies on `GitHub Actions`_ to run tests, build documentation, code
linting, and other tasks to ensure code quality.

`Codecov`_ collects the code coverage information from the tests that were run.

.. _GitHub Actions: https://github.com/WeblateOrg/weblate/actions
.. _Codecov: https://app.codecov.io/gh/WeblateOrg/weblate/
.. _GitHub repository rules: https://github.com/WeblateOrg/weblate/rules

There are several jobs to verify different aspects:

* Unit and functional tests using `pytest <https://pytest.org/>`_.
* Documentation build and external links using `Sphinx <https://www.sphinx-doc.org/>`_.
* Code linting and quality assurance using `ruff <https://docs.astral.sh/ruff/>`_ and `pylint <https://www.pylint.org/>`_.
* Code security scanning using `CodeQL <https://codeql.github.com/>`_.
* Visual changes testing is utilizing `Argos CI <https://argos-ci.com>`_.
* Code formatting using :pypi:`prek`, a faster
  third-party reimplementation of the `pre-commit <https://pre-commit.com/>`_
  framework.
* Migration testing from all supported releases
* Package builds, metadata, manifest, archive-content, and installation checks.
  The package lint tools are pinned in :file:`pyproject.toml` and resolved in
  :file:`uv.lock`; CI runs them with :command:`uv run --frozen`.
* Dependency review of pull requests.

GitHub rulesets protect ``main`` and ``stable``. They require pull requests and
passing status checks, including package build and lint checks and dependency
review. The `GitHub repository rules`_ show the current required checks and
permitted writers. Membership in the writer allowlist does not by itself
bypass the pull-request or CI requirements. Repository administrators and
organization owners have a separate bypass for maintainer operations.

The configuration for the CI is in :file:`.github/workflows` directory. It
heavily uses helper scripts stored in :file:`ci` directory. The scripts can be
also executed manually, but they require several environment variables, mostly
defining Django settings file to use and test database connection. The example
definition of that is in :file:`scripts/test-database.sh`:

The Selenium accessibility tests run :program:`axe-core` on rendered pages
and check WCAG 2.2 levels A and AA. The :ref:`devcontainer` browser test
command installs the client dependencies. For a local checkout, run:

.. code-block:: sh

   yarn --cwd client install --frozen-lockfile
   CI_SELENIUM=1 uv run pytest weblate/trans/tests/test_selenium.py -k accessibility

Failures include the affected element, the rule, and a link to its documentation.
Use ``--log-cli-level=INFO`` to see checks that need manual review.
Keep testing keyboard navigation and focus separately.

The Selenium screenshot tests in :file:`weblate/trans/tests/test_selenium.py`
serve two purposes. They generate images for visual change testing in CI, and
the same images are converted into documentation screenshots by
:command:`make -C docs update-screenshots`. Keep screenshot fixtures close to
real rendered pages so CI catches UI regressions. When a screenshot includes
volatile runtime data, prefer deterministic server-side test inputs over
post-render DOM changes.

GitHub repository URLs in these screenshots use local Git transport rewrites.
The shared Git fixture archive contains the ordinary test data and a separate,
pinned demo revision, so repository discovery shows only demo content. Regenerate
the archive with :file:`scripts/pack-test-data.sh`; update its ``DEMO_REVISION``
when intentionally refreshing the demo data. Runtime tests do not fetch GitHub
repositories or resolve their hostname. The ``TEST_REVISION`` pin controls the
ordinary Git, Mercurial, and Subversion data independently.

Selenium tests that consume the standard demo can opt in with
``@reuse_demo_fixture`` from :file:`weblate/trans/tests/selenium_fixtures.py`.
Place it outside other method decorators. It restores committed database rows
and the demo's working repositories before the test body, so call
``create_component()`` before creating additional components as usual. Create
users and other test-specific data inside the test body; restoration replaces
the database. GitHub transports and browser state remain isolated per test.
Keep creation and empty-state tests undecorated so they continue to exercise
the browser forms and generate their screenshots.

.. literalinclude:: ../../scripts/test-database.sh
   :language: sh

The simple execution can look like:

.. code-block:: sh

   source scripts/test-database.sh
   ./ci/run-migrate
   ./ci/run-test
   ./ci/run-docs

APT dependency cache
++++++++++++++++++++

The shared APT installation action caches package indexes and downloaded packages
in :file:`build/apt-cache/`. The default ``test`` profile also caches the PGDG
signing key. Package selection, repository configuration, and Git pinning are
defined in :file:`ci/apt-install`.

Installations first check that all needed packages are available locally, then
install without downloads or an index update. Missing metadata, packages, or the
signing key trigger online preparation with download retries. A failed local
preflight does not run dpkg; installation errors after preflight remain fatal.

Cache keys include the Ubuntu version, architecture, package profile, installer
hash, and UTC ISO week. Older weeks with the same compatibility prefix can be
restored. Designated jobs save caches on ``main``:

* ``test``: the Python 3.14/latest test job and the ARM lock-update job.
* ``tools``: Build release notes saves the cache for Graphviz, Pandoc, and
  Podman. Linkcheck, the Sphinx translation jobs, and the rootless Podman
  smoke test share this profile.

When a writer restores an older cache, it first installs offline, then tries to
refresh indexes and download current dependencies. If the refresh fails, the
job keeps the successful installation and a later run can retry. A new profile
or installer revision first populates its cache from upstream repositories.

Cache service failures do not prevent online installation. Cold or incomplete
caches still require upstream repositories, and runner image updates can change
which packages are needed. An incomplete exact-key cache cannot be overwritten;
online fallback remains necessary until a new weekly key is generated. This
cache covers installations on the runner. Docker builds manage their own
package installations.

OSS Scanner verification
++++++++++++++++++++++++

The development Dockerfile shares its native dependencies and tooling between
the ``development`` and ``scanner`` targets. VS Code, agent verification, and
:file:`rundev.sh` select ``development`` and retain mounted checkouts and
separate Compose services. The final ``scanner`` target includes the checkout,
locked Python dependencies, compiled assets, and local PostgreSQL and Valkey
for verification without Internet access.

Build it from the repository root and run its offline smoke test:

.. code-block:: sh

   docker build -f dev-docker/weblate-dev/Dockerfile -t weblate-oss-scanner .
   docker run --rm --init --network none --user 0 --workdir /src --entrypoint bash \
       weblate-oss-scanner .oss-scanner/smoke

To run the complete backend suite, replace ``.oss-scanner/smoke`` with
``.oss-scanner/test``. Append pytest selections or ``-n 0`` for focused tests.
No host mounts or external service containers are needed. The
:file:`.github/workflows/rundev.yml` workflow runs the focused smoke test on
amd64, alongside the existing development-container checks.

The scanner uses :doc:`/security/threat-model`. The permissive test settings
and local service authentication are test fixtures, not production deployment
defaults.

.. _local-tests:

Local testing of Weblate
++++++++++++++++++++++++

For an isolated environment with dependencies and test services already
configured, use the :ref:`development container <devcontainer>`. Its CLI can
run the same pytest and lint commands documented below in each Git worktree.

Before running tests, please ensure development dependencies are installed:

.. code-block:: sh

   uv sync --all-extras --dev

Testing using pytest
~~~~~~~~~~~~~~~~~~~~

Prior to running tests you should collect static files as some tests rely on them being present:

.. code-block:: sh

    DJANGO_SETTINGS_MODULE=weblate.settings_test uv run ./manage.py collectstatic --noinput

You can use `pytest` to run the test suite locally:

.. code-block:: sh

   uv run pytest

Property-based tests using :pypi:`hypothesis` run as part of the normal pytest
suite. They check Markdown output safety, backup archive member paths, and SSH
URL parsing with bounded generated inputs. Each property runs up to 100
generated examples deterministically, alongside explicit regression examples.
Unexpected exceptions fail the test, and Hypothesis minimizes failing inputs.
Add minimized inputs as explicit regression examples when fixing a failure.
Timing deadlines are disabled to avoid failures caused by CI load.

Running an individual test file:

.. code-block:: sh

   uv run pytest weblate/utils/tests/test_search.py

.. hint::

   You will need a database (PostgreSQL) server to be used for tests. By
   default Django creates separate database to run tests with ``test_`` prefix,
   so in case your settings is configured to use ``weblate``, the tests will
   use ``test_weblate`` database. See :ref:`database-setup` for setup
   instructions.

The :file:`weblate/settings_test.py` is used in CI environment as well (see
:ref:`ci-tests`) and can be tuned using environment variables:

.. code-block:: sh

   export CI_DB_USER=weblate
   export CI_DB_PASSWORD=weblate
   export CI_DB_HOST=127.0.0.1
   export CI_DB_PORT=60000
   export DJANGO_SETTINGS_MODULE=weblate.settings_test

.. hint::

   The tests can also be executed inside developer docker container, see :ref:`dev-docker`.

.. seealso::

    See :doc:`django:topics/testing/index` for more info on running and
    writing tests for Django.

Keep test files covered by Kingfisher secret scanning. Use dummy credentials in
tests and add ``# kingfisher:ignore`` on the same line when Kingfisher reports an
intentional test credential. Do not exclude whole test modules or directories.
For dedicated credential fixtures whose formats do not support comments, such as
JSON credentials and PEM private keys, exclude the exact file in
:file:`.pre-commit-config.yaml` instead.

Tests that repeatedly import the same component can inherit from
``ReusableComponentTestCase`` or ``ReusableViewTestCase`` in
:file:`weblate/trans/tests/test_views.py`. These bases build the initial user,
project, component, and translations once per class in ``setUpTestData()``.
Override ``create_component()`` to select a repository fixture or file format,
as with ``ComponentTestCase``. For additional shared setup, override the
``build_fixture(cls, builder)`` class method, call ``super().build_fixture(builder)``,
and use the builder's repository helpers and model instances.

Each test reloads its model instances and receives a restored copy of the working
repositories, upstream repositories used during construction, and test Git
configuration. Database changes are rolled back by Django. Clients,
authentication, and application caches are initialized per test. Snapshots are
temporary and local to each class and worker; extra components created within a
test still use the normal component factories.

API tests inheriting ``APIBaseTest`` in :file:`weblate/api/tests.py` use the same
repository restoration. The API user and initial component, including its
automatic glossary, are created once per class. Component construction callbacks
run during this shared setup. API clients, credentials, and subclass setup such
as screenshots and announcements are initialized per test.

Use the existing bases for ``TransactionTestCase`` and concurrency tests, or when
component construction itself must run under a method-specific settings override.
The reusable bases do not replay component construction signals or commit
callbacks before each test.


Local testing of Weblate modules
--------------------------------

The tests are executed using :program:`pytest`. First you need to install development dependencies:

.. code-block:: sh

   uv sync --all-extras --dev

You can then execute the testsuite in the repository checkout:

.. code-block:: sh

   uv run pytest

.. _test-data:

Testing repository
------------------

Many of the tests in the Weblate test suite use the test repository. The test
suite repository is maintained at https://github.com/WeblateOrg/test. The
script :file:`scripts/pack-test-data.sh` is then used to generate a tarball
with a repository for each of the supported version control systems. These are
stored as :file:`weblate/trans/tests/data/test-base-repo.git.tar`,
:file:`weblate/trans/tests/data/test-base-repo.hg.tar`, and
:file:`weblate/trans/tests/data/test-base-repo.svn.tar` in the Weblate
repository.

The https://github.com/WeblateOrg/test repository is tagged at the release
time, which ensures that the release tags can be used to access test data used
at the release time. The script tries to create reproducible tarballs as much
as possible.
