.. _manage:

Management commands
===================

.. note::

    Running management commands under a different user than the one running your
    webserver can result in files getting wrong permissions, please check
    :ref:`file-permissions` for more details.

You will find basic management commands (available as :file:`./manage.py` in the Django sources,
or as an extended set in a script called :command:`weblate` installable atop Weblate).

.. _invoke-manage:

Invoking management commands
----------------------------

As mentioned before, invocation depends on how you installed Weblate.

If using a Python environment for Weblate, you can either specify the full path to
:command:`weblate`, or activate the Python environment prior to invoking it:

.. code-block:: sh

   # Direct invocation
   ~/weblate-env/bin/weblate

   # Activating Python environment adds it to search path
   . ~/weblate-env/bin/activate
   weblate

If you are using source code directly (either from a tarball or Git checkout), the
management script is :file:`./manage.py` available in the Weblate sources.
To run it:

.. code-block:: sh

    python ./manage.py list_versions

If you've installed Weblate using the pip installer, or by using the :file:`./setup.py`
script, the :command:`weblate` is installed to your path (or Python environment path),
from where you can use it to control Weblate:

.. code-block:: sh

    weblate list_versions

For the Docker image, the script is installed like above, and you can run it
using :command:`docker exec`:

.. code-block:: sh

    docker exec --user weblate <container> weblate list_versions

For :program:`docker-compose-plugin` the process is similar, you just have to use
:command:`docker compose exec`:

.. code-block:: sh

    docker compose exec --user weblate weblate weblate list_versions

In case you need to pass it a file, you can temporary add a volume:

.. code-block:: sh

    docker compose exec --user weblate /tmp:/tmp weblate weblate importusers /tmp/users.json

.. seealso::

   * :doc:`install/docker`
   * :doc:`install/venv-debian`
   * :doc:`install/venv-suse`
   * :doc:`install/venv-redhat`
   * :doc:`install/source`


add_suggestions
---------------

.. weblate-admin:: add_suggestions --user USERNAME <project> <component> <language> <file>

Imports a translation from the file to use as a suggestion for the given translation.
It skips duplicated translations; only different ones are added.

.. weblate-admin-option:: --user USERNAME

    Existing user to record as the import actor in history. This is independent of
    the suggestion author selected with ``--author``.

.. weblate-admin-option:: --author USER@EXAMPLE.COM

    E-mail of author for the suggestions. This user has to exist prior to importing
    (you can create one in the admin interface if needed).

Example:

.. code-block:: sh

    weblate add_suggestions --user admin --author michal@cihar.com weblate application cs /tmp/suggestions-cs.po


analyze_translator_work
-----------------------

.. weblate-admin:: analyze_translator_work

Analyzes change history to estimate realistic translator throughput per day.
The command includes only active human users and unit-backed manual translation
changes, and applies daily minimum and maximum thresholds to skip obvious outliers,
bots, bulk imports, uploads, and other events that would pollute the result.

.. weblate-admin-option:: --days DAYS

    Number of recent days to analyze when ``--since`` is not specified.

.. weblate-admin-option:: --since YYYY-MM-DD

    Start date for the analysis.

.. weblate-admin-option:: --until YYYY-MM-DD

    End date for the analysis.

.. weblate-admin-option:: --project PROJECT

    Limit the analysis to a project slug.

.. weblate-admin-option:: --component PROJECT/COMPONENT

    Limit the analysis to a component.

.. weblate-admin-option:: --language LANGUAGE

    Limit the analysis to a language code.

.. weblate-admin-option:: --min-changes COUNT

    Minimum translated strings per user day to include.

.. weblate-admin-option:: --max-changes COUNT

    Maximum translated strings per user day to include.

.. weblate-admin-option:: --max-words COUNT

    Maximum translated source words per user day to include.

Example:

.. code-block:: sh

    weblate analyze_translator_work --project weblate --since 2026-01-01


auto_translate
--------------

.. weblate-admin:: auto_translate <project> <component> <language>

.. versionchanged:: 4.6

    Added parameter for translation mode.

Performs automatic translation based on other component translations.

.. weblate-admin-option:: --source PROJECT/COMPONENT

    Specifies the component to use as source available for translation.
    If not specified all components in the project are used.

.. weblate-admin-option:: --user USERNAME

    Specify username listed as author of the translations.
    "Anonymous user" is used if not specified.

.. weblate-admin-option:: --overwrite

    Whether to overwrite existing translations.

.. weblate-admin-option:: --inconsistent

    Whether to overwrite existing translations that are inconsistent (see
    :ref:`check-inconsistent`).

.. weblate-admin-option:: --add

    Automatically add language if a given translation does not exist.

.. weblate-admin-option:: --mt MT

    Use machine translation instead of other components as machine translations.
    Select an installed service with its name, ``service:id``, or ``service:slug``
    as described in :ref:`machine-translation-setup`.

.. weblate-admin-option:: --threshold THRESHOLD

    Similarity threshold for machine translation, defaults to 80.

.. weblate-admin-option:: --mode MODE

    Specify translation mode, default is ``translate`` but ``fuzzy`` or ``suggest``
    can be used.

Example:

.. code-block:: sh

    weblate auto_translate --user nijel --inconsistent --source weblate/application weblate website cs

.. seealso::

   :ref:`auto-translation`

.. _backup-management-command:

backup
------

.. weblate-admin:: backup

Runs configured backups synchronously, without using Celery. It first updates
the settings and database backup dumps in :setting:`DATA_DIR`, then runs the
selected Borg backup service or services.

.. weblate-admin-option:: --list

    Lists configured backup service IDs.

.. weblate-admin-option:: --service ID

    Runs one backup service by ID.

.. weblate-admin-option:: --all

    Runs all enabled backup services.

Use Django's standard ``--verbosity 2`` option to show backup service output.
Failed backup service output is shown even without increased verbosity.

Examples:

.. code-block:: sh

    weblate backup --list
    weblate backup --service 1 --verbosity 2
    weblate backup --all

For Docker Compose deployments, you can stop the regular Weblate container and
run the command in a one-off container using :command:`docker compose run`. The
database and configured backup storage still need to be available.

.. code-block:: sh

    docker compose stop weblate
    docker compose run --rm --user weblate weblate weblate backup --list
    docker compose run --rm --user weblate weblate weblate backup --service 1 --verbosity 2

.. seealso::

   :ref:`automated-backup`

benchmark
---------

.. weblate-admin:: benchmark

Imports given content into Weblate, useful for benchmarking.

.. code-block:: sh
   :caption: Example of performance profiling

   # Run benchmark with a profiling
   python -m cProfile -o benchmark.prof ./manage.py benchmark --project benchmark --filemask '*.tbx' --format tbx --zipfile /tmp/MicrosoftTermCollection2.zip

   # Convert to SVG for visualization
   uvx gprof2dot -f pstats benchmark.prof | dot -Tsvg -o benchmark.svg

   # Display SVG
   firefox ./benchmark.svg

.. code-block:: sh
   :caption: Example of memory profiling

   # Run benchmark under memray
   uvx memray run ./manage.py benchmark --project benchmark --filemask '*.tbx' --format tbx --zipfile /tmp/MicrosoftTermCollection2.zip

   # Render the profile
   uvx memray flamegraph ./memray-manage.py.2554179.bin

   # Display it
   fixefox memray-flamegraph-manage.py.2554179.html

billing_demo
------------

.. weblate-admin:: billing_demo

.. versionadded:: 5.15

Creates a demo billing project. Can be executed multiple times to add
additional invoices and billing events.

This can be useful when developing Weblate. Needs :ref:`billing` installed.

.. seealso::

   * :wladmin:`import_demo`
   * :ref:`devel-demo`


celery_queues
-------------

.. weblate-admin:: celery_queues

Displays length of Celery task queues.

.. seealso::

   :ref:`background-tasks-internals`

checkgit
--------

.. weblate-admin:: checkgit <project|project/component>

Prints current state of the back-end Git repository.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

commitgit
---------

.. weblate-admin:: commitgit <project|project/component>

Commits any possible pending changes to the back-end Git repository.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components,
or use ``--file-format`` to filter based on the file format.

commit_pending
--------------

.. weblate-admin:: commit_pending <project|project/component>

Commits pending changes older than a given age.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. weblate-admin-option:: --age HOURS

    Age in hours for committing. If not specified the value configured in
    :ref:`component` is used.

.. note::

   This is automatically performed in the background by Weblate, so there no
   real need to invoke this manually, besides forcing an earlier commit than
   specified by :ref:`component`.

.. seealso::

   * :ref:`production-cron`
   * :setting:`COMMIT_PENDING_HOURS`

cleanuptrans
------------

.. weblate-admin:: cleanuptrans

Cleans up orphaned checks and translation suggestions. There is normally no need to run this
manually, as the cleanups happen automatically in the background.

.. seealso::

   :ref:`production-cron`


cleanup_memory
--------------

.. weblate-admin:: cleanup_memory

.. versionadded:: 5.13

Removes all obsolete entries with pending status from the translation memory.


cleanup_ssh_keys
----------------

.. weblate-admin:: cleanup_ssh_keys

.. versionadded:: 4.9.1

Performs cleanup of stored SSH host keys:

* Removes deprecated RSA keys for GitHub which might cause issues connecting to GitHub.
* Removes duplicate entries in host keys.

.. seealso::

   :ref:`ssh-repos`

createadmin
-----------

.. weblate-admin:: createadmin

Creates an ``admin`` account with a random password, unless it is specified.

.. weblate-admin-option:: --password PASSWORD

    Provides a password on the command-line, to not generate a random one.

.. weblate-admin-option:: --no-password

    Do not set password, this can be useful with `--update`.

.. weblate-admin-option:: --username USERNAME

    Use the given name instead of ``admin``.

.. weblate-admin-option:: --email USER@EXAMPLE.COM

    Specify the admin e-mail address.

.. weblate-admin-option:: --name

    Specify the admin name (visible).

.. weblate-admin-option:: --update

    Update the existing user (you can use this to change passwords).

dump_memory
-----------

.. weblate-admin:: dump_memory

Export a JSON file containing Weblate Translation Memory content.

.. seealso::

   * :ref:`translation-memory`
   * :ref:`schema-memory`

dumpuserdata
------------

.. weblate-admin:: dumpuserdata <file.json>

Dumps userdata to a file for later use by :wladmin:`importuserdata`.

.. hint::

   This comes in handy when migrating or merging Weblate instances.

import_demo
-----------

.. weblate-admin:: import_demo --user USERNAME

.. versionadded:: 4.1

Creates a demo project with components based on <https://github.com/WeblateOrg/demo>.
Make sure the celery tasks are running before running this command.

This can be useful when developing Weblate.

.. weblate-admin-option:: --user USERNAME

   Required. Existing account to attribute the imported components and add-on
   configuration to. Anonymous users are not accepted.

.. weblate-admin-option:: --delete

   Removes existing demo project.

.. seealso::

   * :wladmin:`billing_demo`
   * :ref:`devel-demo`


import_json
-----------

.. weblate-admin:: import_json --user USERNAME <json-file>

Batch import of components based on JSON data.

The imported JSON file structure pretty much corresponds to the component
object (see :http:get:`/api/components/(string:project)/(string:component)/`).
You have to include the ``name`` and ``filemask`` fields.

.. weblate-admin-option:: --user USERNAME

    Required. Existing account to attribute imported components and configuration
    changes to. Anonymous users are not accepted.

.. weblate-admin-option:: --project PROJECT

    Specifies where the components will be imported from.

.. weblate-admin-option:: --main-component COMPONENT

    Use the given VCS repository from this component for all of them.

.. weblate-admin-option:: --ignore

    Skip (already) imported components.

.. weblate-admin-option:: --update

    Update (already) imported components.

Example of JSON file:

.. literalinclude:: ../../weblate/trans/tests/data/components.json
   :language: json

.. seealso::

    :wladmin:`import_memory`


import_memory
-------------

.. weblate-admin:: import_memory <file>

Imports a file into the Weblate translation memory.

Supported file formats are TMX, JSON, XLIFF, PO, CSV.

Specifying a source and a target languages might be necessary
for formats other than JSON and TMX.

.. weblate-admin-option:: --language-map LANGMAP

    Allows mapping languages in the TMX to the Weblate translation memory.
    The language codes are mapped after normalization usually done by Weblate.

    ``--language-map en_US:en`` will for example import all ``en_US`` strings
    as ``en`` ones.

    This can be useful in case your TMX file locales happen not to match what you
    use in Weblate.

.. weblate-admin-option:: --source-language SOURCE_LANG

    Specifies the source language for imported translations. Typically needed for formats
    where the languages cannot be determined from the file itself.

.. weblate-admin-option:: --target-language TARGET_LANG

    Specifies the target language for imported translations. Typically needed for formats
    where the languages cannot be determined from the file itself.

.. seealso::

   * :ref:`translation-memory`
   * :ref:`schema-memory`

import_project
--------------

.. weblate-admin:: import_project --user USERNAME <project> <gitrepo> <branch> <filemask>

Batch imports components into project based on the file mask. It is based on
the :ref:`addon-weblate.discovery.discovery` add-on, so you might want to use
that instead.

`<project>` names an existing project, into which the components are to
be imported.

The `<gitrepo>` defines the Git repository URL to use, and `<branch>` signifies the
Git branch.
To import additional translation components from an existing Weblate component,
use a `weblate://<project>/<component>` URL for the `<gitrepo>`.

The `<filemask>` defines file discovery for the repository. It can be either
be made simple using wildcards, or it can use the full power of regular expressions.

The simple matching uses ``**`` for component name and ``*`` for language, for
example: ``**/*.po``

The regular expression has to contain groups named `component` and `language`,
for example: ``(?P<language>[^/]*)/(?P<component>[^-/]*)\.po``.

The import matches existing components based on files and adds the ones that
do not exist. It does not change already existing ones.

.. weblate-admin-option:: --user USERNAME

    Required. Record the import and its configuration changes as this existing
    Weblate user. Anonymous users cannot perform imports.

.. weblate-admin-option:: --name-template TEMPLATE

    Customize the name of a component using Django template syntax.

    For example: ``Documentation: {{ component }}``

.. weblate-admin-option:: --base-file-template TEMPLATE

    Customize the base file for monolingual translations.

    For example: ``{{ component }}/res/values/string.xml``

.. weblate-admin-option:: --new-base-template TEMPLATE

    Customize the base file for addition of new translations.

    For example: ``{{ component }}/ts/en.ts``

.. weblate-admin-option:: --file-format FORMAT

    You can also specify the file format to use (see :ref:`formats`), the default
    is auto-detection.

.. weblate-admin-option:: --exclude REGEX

    Exclude translation files whose entire repository-relative path matches
    the regular expression. Repeat this option to exclude multiple patterns,
    for example ``--exclude 'tests/.*' --exclude '.*/examples/.*'``.

.. weblate-admin-option:: --language-regex REGEX

    You can specify language filtering (see :ref:`component`) with this
    parameter. It has to be a valid regular expression.

.. weblate-admin-option:: --main-component

    You can specify which component will be chosen as the main one—the one actually
    containing the VCS repository.

.. weblate-admin-option:: --license NAME

    Specify the overall, project or component translation license.

.. weblate-admin-option:: --license-url URL

    Specify the URL where the translation license is to be found.

.. weblate-admin-option:: --vcs NAME

    In case you need to specify which version control system to use, you can do it
    here. The default version control is Git.

To give you some examples, let's try importing two projects.

First The Debian Handbook translations, where each language has
separate a folder with the translations of each chapter:

.. code-block:: sh

    weblate import_project --user admin \
        debian-handbook \
        https://salsa.debian.org/hertzog/debian-handbook.git \
        bullseye/main \
        '*/**.po'

Then the Tanaguru tool, where the file format needs be specified,
along with the base file template, and how all components and translations
are located in single folder:

.. code-block:: sh

    weblate import_project --user admin \
        --file-format=properties \
        --base-file-template=web-app/tgol-web-app/src/main/resources/i18n/%s-I18N.properties \
        tanaguru \
        https://github.com/Tanaguru/Tanaguru \
        master \
        web-app/tgol-web-app/src/main/resources/i18n/**-I18N_*.properties

More complex example of parsing of filenames to get the correct component and
language out of a filename like
``src/security/Numerous_security_holes_in_0.10.1.de.po``:

.. code-block:: sh

    weblate import_project --user admin \
        tails \
        git://git.tails.boum.org/tails master \
        'wiki/src/security/(?P<component>.*)\.(?P<language>[^.]*)\.po$'

Filtering only translations in a chosen language:

.. code-block:: sh

    ./manage import_project --user admin \
        --language-regex '^(cs|sk)$' \
        weblate \
        https://github.com/WeblateOrg/weblate.git \
        'weblate/locale/*/LC_MESSAGES/**.po'

Importing Sphinx documentation split to multiple files:

.. code-block:: console

    $ weblate import_project --user admin --name-template 'Documentation: %s' \
        --file-format po \
        project https://github.com/project/docs.git master \
        'docs/locale/*/LC_MESSAGES/**.po'

Importing Sphinx documentation split to multiple files and directories:

.. code-block:: console

    $ weblate import_project --user admin --name-template 'Directory 1: %s' \
        --file-format po \
        project https://github.com/project/docs.git master \
        'docs/locale/*/LC_MESSAGES/dir1/**.po'
    $ weblate import_project --user admin --name-template 'Directory 2: %s' \
        --file-format po \
        project https://github.com/project/docs.git master \
        'docs/locale/*/LC_MESSAGES/dir2/**.po'

.. seealso::

    More detailed examples can be found in the :ref:`starting` chapter,
    alternatively you might want to use :wladmin:`import_json`.

import_projectbackup
--------------------

.. weblate-admin:: import_projectbackup <project_name> <project_slug> <username> <filename>

.. versionadded:: 5.10

Imports :ref:`projectbackup`.

Use ``--skip-duplicate-translations`` to keep the first target file in scan
order when several files resolve to one destination language. Source-language
collisions and ambiguous target scan order still block import. See
:ref:`projectbackup` for how to correct these conflicts and which data is
omitted when skipping a target.

The supplied account is the importing actor. Matching other human users directly
requires a superuser account; ordinary accounts use the invitation and
authorship-consent flow described in :ref:`projectbackup`. Unmapped usernames
and pending invitations are reported as warnings.

.. hint::

   Usually it is more comfortable to import project when :ref:`adding-projects`.

importuserdata
--------------

.. weblate-admin:: importuserdata <file.json>

Imports user data from a file created by :wladmin:`dumpuserdata`.

importusers
-----------

.. weblate-admin:: importusers --check <file.json>

Imports users from JSON dump of the Django auth_users database.


.. weblate-admin-option:: --check

    With this option it will just check whether a given file can be imported and
    report possible conflicts arising from usernames or e-mails.

You can dump users from the existing Django site using:

.. code-block:: sh

    ./manage.py dumpdata auth.User > users.json

.. hint::

   Use :wladmin:`dumpuserdata` for dumping data from other Weblate server as that includes user settings as well.

.. seealso::

   :ref:`pootle-migration`

install_addon
-------------

.. weblate-admin:: install_addon --user USERNAME --addon ADDON <project|project/component>

Installs an add-on to a set of components.

.. weblate-admin-option:: --user USERNAME

   Required. Existing account to attribute add-on configuration changes to.
   Anonymous users are not accepted.

.. weblate-admin-option:: --addon ADDON

   Name of the add-on to install. For example ``weblate.gettext.customize``.

.. weblate-admin-option:: --configuration CONFIG

   JSON encoded configuration of an add-on.

.. weblate-admin-option:: --update

   Update the existing add-on configuration.

You can either define which project or component to install the add-on in (for example
``weblate/application``), or use ``--all`` to include all existing components.

To install :ref:`addon-weblate.gettext.mo` for all components:

.. code-block:: shell

   weblate install_addon --user admin --addon weblate.gettext.mo --configuration '{"fuzzy": true}' --update --all

.. seealso::

   :doc:`addons`

install_machinery
-----------------

.. versionadded:: 4.18

.. weblate-admin:: install_machinery --service SERVICE

Installs a site-wide translation service.

.. weblate-admin-option:: --service SERVICE

   Name of the service to install. For example ``deepl``.

.. weblate-admin-option:: --configuration CONFIG

   JSON encoded configuration of a service.

   For configurable services, include ``"allowed_target_languages": ["fr", "zh_Hans"]``
   in the configuration object to
   :ref:`restrict target languages <machinery-allowed-target-languages>`.
   Omit the key or use an empty array to allow all target languages the service
   supports.

.. weblate-admin-option:: --update

   Update the existing service configuration.

To install :ref:`mt-deepl`:

.. code-block:: shell

   weblate install_machinery --service deepl --configuration '{"key": "x", "url": "https://api.deepl.com/"}' --update

.. seealso::

   :doc:`machine`

inviteuser
----------

.. weblate-admin:: inviteuser --team TEAM [--superuser] [--allow-local-password] [--username USERNAME] [--name NAME] EMAIL

Queues a :ref:`site-wide invitation <invite-user>` to one e-mail address. The
recipient joins the selected team and receives any requested superuser status
after accepting the invitation. Existing accounts can accept after signing in.
New users follow the registration flow from the invitation link.

Run the command after applying database migrations and configuring
:setting:`SITE_DOMAIN`, e-mail delivery, and the background worker that sends
e-mail. To invite the first superuser on a new deployment, run:

.. code-block:: sh

   weblate inviteuser --team Users --superuser admin@example.com

The command exits with an error if the recipient already has the requested
access or has an unexpired invitation for the same team and superuser status.

.. weblate-admin-option:: --team TEAM

   Required. Give the exact name of a site-wide team.

.. weblate-admin-option:: --superuser

   Grant superuser status when the invitation is accepted.

.. weblate-admin-option:: --allow-local-password

   Let the recipient set a local password using the invitation link. Requires
   ``--superuser`` and an e-mail address that does not belong to an existing
   account. The recipient can then sign in at ``/admin/login/``.

.. weblate-admin-option:: --username USERNAME

   Suggest a username for registration.

.. weblate-admin-option:: --name NAME

   Suggest a full name for registration.

list_addons
-----------

.. weblate-admin:: list_addons

Lists add-ons in reStructuredText as a template for :doc:`/admin/addons`.

.. weblate-admin-option:: --sections {events,addons,parameters}

   Filter the generated output to just the add-on event sections, the built-in
   add-on sections, or the shared add-on parameter sections. If omitted, all
   generated sections are shown.

.. seealso::

   :doc:`/contributing/documentation`

list_automation
---------------

.. weblate-admin:: list_automation

Generates the :doc:`automation reference </admin/automation>` from the workflow
JSON Schema, including action names, parameters, and introduction versions.
With ``--output``, replaces generated blocks while preserving manual descriptions
and cookbook examples outside those blocks.

list_permissions
----------------

.. weblate-admin:: list_permissions

Lists permissions in reStructuredText as a template for :doc:`/admin/access`.

.. seealso::

   :doc:`/contributing/documentation`

list_checks
-----------

.. weblate-admin:: list_checks

Lists quality checks in reStructuredText as a template for :doc:`/admin/checks` and :doc:`/user/checks`.

.. weblate-admin-option:: --sections {checks,flags}

   Filter the generated output to just the quality check sections or the
   shared check flag sections. If omitted, all generated sections are shown.

.. note::

   Using ``--output`` requires selecting exactly one value in ``--sections`` so
   each generated snippet is written to its own file. This matches the
   :doc:`/contributing/documentation` workflow and the ``make -C docs
   update-docs`` targets.

.. seealso::

   :doc:`/contributing/documentation`


list_languages
--------------

.. weblate-admin:: list_languages <locale>

Lists supported languages in MediaWiki markup - language codes, English names
and localized names.

This is used to generate <https://www.l10n.cz/wiki/Slovn%C3%ADky/Slovn%C3%ADk_s_n%C3%A1zvy_jazyk%C5%AF/>.

list_machinery
--------------

.. weblate-admin:: list_machinery

Lists translation services in reStructuredText as a template for :doc:`/admin/machine`.

.. seealso::

   :doc:`/contributing/documentation`

list_notification_config
------------------------

.. weblate-admin:: list_notification_config

Lists notification scopes, frequencies and handlers in reStructuredText as a template for :doc:`/admin/config`.

.. seealso::

   :doc:`/contributing/documentation`

list_translators
----------------

.. weblate-admin:: list_translators <project|project/component>

Lists translators by contributed language for the given project:

.. code-block:: text

    [French]
    Jean Dupont <jean.dupont@example.com>
    [English]
    John Doe <jd@example.com>

.. weblate-admin-option:: --language-code

    List names by language code instead of language name.

You can either define which project or component to use (for example
``weblate/application``), or use ``--all`` to list translators from all existing
components.

list_versions
-------------

.. weblate-admin:: list_versions

Lists all Weblate dependencies and their versions.

list_file_format_params
-----------------------

.. weblate-admin:: list_file_format_params

Lists File format parameters.

list_change_events
------------------

.. weblate-admin:: list_change_events

Lists all possible change event types.

list_format_features
--------------------

.. weblate-admin:: list_format_features

Generates RST documentation snippets describing the supported features for every file format.

The command generates one file for every format, that can be found in the specified output directory.

.. weblate-admin-option:: --output PATH

    Directory where the format feature snippets will be written.

.. note::

    The generated documentation files are meant to be included in documentation sources such as :doc:`/formats`. See also :file:`weblate/formats/management/commands/list_format_features.py` for customization and merging logic.


loadpo
------

.. weblate-admin:: loadpo <project|project/component>

Reloads translations from disk (for example in case you have done some updates in the VCS
repository).

.. weblate-admin-option:: --force

    Force update, even if the files should be up-to-date.

.. weblate-admin-option:: --lang LANGUAGE

    Limit processing to a single language.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. note::

    You seldom need to invoke this, Weblate will automatically load changed
    files for every VCS update. This is needed in case you manually changed an
    underlying Weblate VCS repository or in some special cases following an upgrade.

lock_translation
----------------

.. weblate-admin:: lock_translation <project|project/component>

Prevents further translation of a component.

.. hint::

    Useful in case you want to do some maintenance on the underlying repository.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. seealso::

   :wladmin:`unlock_translation`

metrics
-------

.. weblate-admin:: metrics

Outputs the server metrics exposed by :http:get:`/api/metrics/`.

.. weblate-admin-option:: --format FORMAT

    Selects the output format. Supported formats are ``json``, ``csv``, and
    ``openmetrics``. The default is ``json``.

migrate
-------

.. weblate-admin:: migrate

Migrates database to current Weblate schema. The command line options are
described at Django :djadmin:`django:migrate`.

.. hint::

   In case you want to run an installation non interactively, you can use
   :samp:`weblate migrate --noinput`, and then create an admin user using
   :wladmin:`createadmin` command.

.. seealso::

   * :djadmin:`django:migrate`
   * :ref:`tables-setup`

move_language
-------------

.. weblate-admin:: move_language source target

Allows you to merge language content. This is useful when updating to a new
version which contains aliases for previously unknown languages that have been
created with the :samp:`(generated)` suffix. It moves all content from the `source`
language to the `target` one.

If both languages have a translation in the same component, or different
workflow settings or font overrides for the same scope, the move is skipped
without changing either language. Resolve the reported conflict before retrying.
Identical workflow settings and font overrides are consolidated. Automatic
language updates use the same checks and continue with other languages when a
move is skipped.

Example:

.. code-block:: sh

   weblate move_language cze cs

After moving the content, you should check whether there is anything left (this is
subject to race conditions when somebody updates the repository meanwhile) and
remove the :samp:`(generated)` language.

pushgit
-------

.. weblate-admin:: pushgit <project|project/component>

Pushes committed changes to the upstream VCS repository.

.. weblate-admin-option:: --force-commit

    Force commits any pending changes, prior to pushing.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. note::

    Weblate pushes changes automatically if :ref:`component-push_on_commit` in
    :ref:`component` is turned on, which is the default.

recovergit
----------

.. weblate-admin:: recovergit <project|project/component>

.. versionadded:: 2026.12

Queues :ref:`manage-vcs-reset-reapply` for components whose Git checkout or its
:file:`.git` directory is missing. This also covers local components whose
:file:`.git` directory contains only Weblate's recreated configuration and
an optional empty temporary directory.

You can either define which project or component to process (for example
``weblate/application``), or use ``--all`` to process all existing components.

This is useful when :setting:`DATA_DIR` is on storage that can be lost, such as
a node-local disk in Kubernetes. Run it after the data volume is mounted and
migrations are applied, for example at container startup. The Docker container
does this when :envvar:`WEBLATE_RECOVER_GIT` is set. Make sure the data
volume is actually mounted first; otherwise, recovery clones the repositories
into the wrong place.

refresh_github_repositories
---------------------------

.. weblate-admin:: refresh_github_repositories

.. versionadded:: 2026.10.1

Refreshes the repository list of all connected GitHub accounts and retargets
components whose repository was renamed or transferred on GitHub.

.. seealso::

   :ref:`code-hosting-github-app-webhook`

register_support
----------------

.. weblate-admin:: register_support <token>

.. versionadded:: 2027.1.0

Registers a :ref:`support package <activate-support>` using its activation token.
This sends :ref:`instance information <support-data>` to Weblate.
Using the same token refreshes the registration. A different token replaces
the current registration.

Pass ``-`` to read the token from standard input so it stays out of the process list.

.. weblate-admin-option:: --enable-backup

    Enable :ref:`cloudbackup` if registration creates a backup service.
    New services are disabled by default. Existing services keep their settings.
    This does not start a backup immediately.

.. code-block:: sh

    weblate register_support - --enable-backup < /run/secrets/weblate-support-token

After enabling backups, save your :ref:`Borg credentials <borg-keys>`.

unlock_translation
------------------

.. weblate-admin:: unlock_translation <project|project/component>

Unlocks a given component, making it available for translation.

.. hint::

    Useful in case you want to do some maintenance on the underlying repository.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. seealso::

   :wladmin:`lock_translation`

setupgroups
-----------

.. weblate-admin:: setupgroups

Configures default groups and optionally assigns all users to that default group.

.. weblate-admin-option:: --no-privs-update

    Turns off automatic updating of existing groups (only adds new ones).

.. weblate-admin-option:: --no-projects-update

    Prevents automatic updates of groups for existing projects. This allows adding newly
    added groups to existing projects, see :ref:`acl`.

.. seealso::

   :ref:`privileges`

setuplang
---------

.. weblate-admin:: setuplang

Updates list of defined languages in Weblate.

.. weblate-admin-option:: --no-update

    Turns off automatic updates of existing languages (only adds new ones).

updatechecks
------------

.. weblate-admin:: updatechecks <project|project/component>

Updates all checks for all strings.

.. hint::

    Useful for upgrades which do major changes to checks.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. note::

   Checks are recalculated regularly by Weblate in the background, the frequency
   can be configured via :setting:`BACKGROUND_TASKS`.

updategit
---------

.. weblate-admin:: updategit <project|project/component>

Fetches remote VCS repositories and updates the internal cache.

You can either define which project or component to update (for example
``weblate/application``), or use ``--all`` to update all existing components.

.. note::

    Usually it is better to configure hooks in the repository to trigger
    :ref:`hooks`, instead of regular triggering the updates by :wladmin:`updategit`.
