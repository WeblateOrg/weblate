Translation projects
====================

Translation organization
------------------------

Weblate organizes translatable VCS content of project/components into a
tree-like structure. You can additionally organize components within a project
using categories.

* The bottom level object is :ref:`project`, which should hold all translations belonging
  together (for example translation of an application in several versions
  and/or accompanying documentation).

* The middle level is optionally created by :ref:`category`. The categories can
  be nested to achieve more complex structure.

* On the level above, :ref:`component`, which is
  actually the component to translate, you define the VCS repository to use, and
  the mask of files to translate.

* Above :ref:`component` there are individual translations, handled automatically by Weblate as translation
  files (which match :ref:`component-filemask` defined in :ref:`component`) appear in the VCS repository.

* Each target language in a project has :ref:`workflow settings <workflow-customization>`
  for reviews and suggestions. You can also choose a
  :ref:`custom source language <workflow-source-language>` for that target language.

Weblate supports a wide range of translation formats (both bilingual and
monolingual ones) supported by Translate Toolkit, see :ref:`formats`.

.. note::

    You can share cloned VCS repositories using :ref:`internal-urls`.
    Using this feature is highly recommended when you have many
    components sharing the same VCS. It improves performance and decreases
    required disk space.

.. _adding-projects:

Adding translation projects and components
------------------------------------------

Based on your permissions, new translation projects and components can be
created. It is always permitted for users with the :guilabel:`Add new projects`
permission, and if your instance uses billing (e.g. like
https://hosted.weblate.org/ see :ref:`billing`), you can also create those
based on your plans allowance from the user account that manages billing.
Projects can also be created in a workspace by users who have the
:guilabel:`Add projects to workspace` permission in that workspace. Creating a
project without selecting a workspace requires the site-wide
:guilabel:`Add new projects` permission. See
:ref:`workspace-project-creation` for details.

.. hint::

   To grant every user permission to create new projects create new
   :ref:`autoteam` for the :guilabel:`Project creators` team.

You can view your current billing plan on a separate page:

.. image:: /screenshots/user-billing.webp

The project creation can be initiated from there, or using the menu in the navigation
bar, filling in basic info about the translation project to complete addition of it:

.. image:: /screenshots/user-add-project.webp

After creating the project, you are taken directly to the project page:

.. image:: /screenshots/user-add-project-done.webp

.. _adding-components:

Creating a new translation component can be initiated via a single click there.
The process of creating a component is multi-staged and automatically detects most
translation parameters. There are several approaches to creating component:

From version control
    Creates component from remote version control repository.
From existing component
    Creates additional component to existing one by choosing different files.
Additional branch
    Creates additional component to existing one, just for different branch.
    Select a component to load its available remote branches. If loading fails,
    use :guilabel:`Retry` to try again.
Upload translations files
    Upload translation files to Weblate in case you do not have version control
    or do not want to integrate it with Weblate. You can later update the
    content using the web interface or :ref:`api`.
Translate document
    Upload single document or translation file and translate that.
Start from scratch
    Create blank translation project and add strings manually.

Once you have existing translation components, you can also easily add new ones
for additional files or branches using same repository.

First you need to fill in name and repository location:

.. image:: /screenshots/user-add-component-init.webp

On the next page, you are presented with a list of discovered translatable resources:

.. image:: /screenshots/user-add-component-discovery.webp

If discovery reaches a resource limit, Weblate warns that the list might be
incomplete. You can configure missing translation files manually.

As a last step, you review the translation component info and fill in optional details:

.. image:: /screenshots/user-add-component.webp

.. seealso::

   * :ref:`admin-interface`
   * :ref:`project`
   * :ref:`component`

.. _project:

Project configuration
---------------------

Create a translation project and then add a new component for translation in it.
The project is like a shelf, in which real translations are stacked. All
components in the same project share suggestions and their dictionary; the
translations are also automatically propagated through all components in a single
project (unless turned off in the component configuration), see :ref:`memory`.

.. seealso::

   :doc:`/devel/integration`

These basic attributes set up and inform translators of a project:

.. _project-name:

Project name
++++++++++++

Verbose project name, used to display the project name.

.. seealso::

   :setting:`PROJECT_NAME_RESTRICT_RE`

.. _project-slug:

URL slug
++++++++

Project name suitable for URLs.

Project slugs are case-insensitively unique across the instance.

.. _project-web:

Project website
+++++++++++++++

URL where translators can find more info about the project.

This is a required parameter unless turned off by :setting:`WEBSITE_REQUIRED`.

Weblate checks the website with a 10-second HTTP timeout across redirects. It
raises an alert for timeouts and HTTP 5xx responses after three days of repeated
failures. Set :setting:`WEBSITE_ALERTS_ENABLED` to ``False`` to disable project
website checks.

.. seealso::

   * :setting:`PROJECT_WEB_RESTRICT_HOST`
   * :setting:`PROJECT_WEB_RESTRICT_ALLOWLIST`
   * :setting:`PROJECT_WEB_RESTRICT_NUMERIC`
   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`
   * :setting:`PROJECT_WEB_RESTRICT_RE`

.. _project-instructions:

Translation instructions
++++++++++++++++++++++++

Text describing localization process in the project, and any other information
useful for translators. Markdown can be used for text formatting or inserting links.

Good translation instructions explain how contributors should submit
translations, what review they should expect, how they can report problems with
source strings, and where translations can be tested or when they are released.

.. _project-license:

Translation license
+++++++++++++++++++

Default translation license for components in this project.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-license`

.. _project-agreement:

Contributor license agreement
+++++++++++++++++++++++++++++

Default contributor license agreement for components in this project. Markdown
can be used for text formatting or inserting links.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-agreement`

.. _project-use_shared_tm:

Use shared translation memory
+++++++++++++++++++++++++++++

Whether to use shared translation memory, see :ref:`shared-tm` for more details.

The default value can be changed by :setting:`DEFAULT_SHARED_TM`.

.. _project-contribute_shared_tm:

Contribute to shared translation memory
+++++++++++++++++++++++++++++++++++++++

Whether to contribute to shared translation memory, see :ref:`shared-tm` for more details.

This also affects whether the project can be used as source for :ref:`automatic-translation`.

The default value can be changed by :setting:`DEFAULT_SHARED_TM`.

.. note::

    This option is unavailable on Hosted Weblate, it is toggled together with :ref:`project-use_shared_tm`.

.. _project-use-workspace-tm:

Use workspace translation memory
++++++++++++++++++++++++++++++++

Whether to use translation memory shared by projects in the same workspace,
see :ref:`memory-scopes` for more details. The workspace has to allow workspace
translation memory as well.

The default value can be changed by :setting:`DEFAULT_WORKSPACE_TM`.

.. _project-contribute-workspace-tm:

Contribute to workspace translation memory
++++++++++++++++++++++++++++++++++++++++++

Whether to contribute translations to the translation memory shared by
projects in the same workspace. The workspace has to allow contribution as
well.

The default value can be changed by :setting:`DEFAULT_WORKSPACE_TM`.

.. note::

    This option is unavailable on Hosted Weblate, it is toggled together with :ref:`project-use-workspace-tm`.

.. _project-autoclean_tm:

Autoclean translation memory
++++++++++++++++++++++++++++

.. versionadded:: 5.13

Whether to replace older automatically created translation memory entries when a
translation becomes active.

Matching is based on the same source string, component, context, and
source/target language pair. Uploaded translation memory files are not
affected.

.. seealso::

   * :ref:`memory-status`
   * :ref:`autoclean-tm`

.. _project-access_control:

Access control
++++++++++++++

Configure per project access control, see :ref:`acl` for more details.

The default value can be changed by :setting:`DEFAULT_ACCESS_CONTROL`.

.. _project-public_sharing:

Public sharing
++++++++++++++

Allow anonymous access to the project's engage pages and rendered status
widgets. This setting applies to :guilabel:`Private` and :guilabel:`Custom`
projects; :guilabel:`Public` and :guilabel:`Protected` projects are always
publicly shareable.

Public sharing exposes project and component names, including restricted
components, together with translation statistics, languages, and progress. It
does not grant access to project pages, translations, repositories, or the API.

Changing this setting has no immediate effect while the project is
:guilabel:`Public` or :guilabel:`Protected`, but the stored value is retained
and applies if the project is later changed to :guilabel:`Private` or
:guilabel:`Custom`. Sitemaps for project, component, and translation pages only
include pages that are directly accessible anonymously. Engage sitemaps follow
the public sharing setting.

Changing this setting requires the :guilabel:`Manage project access`
permission. The status widget configuration page continues to use normal
project access control.

When :setting:`REQUIRE_LOGIN` is enabled, :setting:`PUBLIC_ENGAGE` must also be
enabled for anonymous access to engage pages and sitemaps.

.. _project-enforced_2fa:

Enforced two-factor authentication
++++++++++++++++++++++++++++++++++

.. versionadded:: 5.7

Enforce :ref:`2fa` for all contributors. Users won’t be allowed
to perform any operations within the project without having it configured.
This also excludes the project from component creation, move, and sharing
targets, including GitHub App imports. Site administrators and bot accounts
retain their existing exemptions.

.. _project-translation_review:

Enable reviews
++++++++++++++

Enable review workflow for translations, see :ref:`reviews`.

.. seealso::

   * :setting:`DEFAULT_TRANSLATION_REVIEW`
   * :ref:`workflow-customization`

.. _project-source_review:

Enable source reviews
+++++++++++++++++++++

Enable review workflow for source strings, see :ref:`source-reviews`.

.. seealso::

   * :setting:`DEFAULT_SOURCE_REVIEW`
   * :ref:`report-source`
   * :ref:`user-comments`

.. _project-commit_policy:

Translation quality filter
++++++++++++++++++++++++++

.. versionadded:: 5.13

The commit policy determines which translations are included when committing changes
to the version control system. This setting is available at the project level and
supports the following options:

* **Commit all translations regardless of quality**: All translations will be committed,
  including those marked as needing editing or not reviewed.
* **Skip translations marked as needing editing**: Only translations that don't have the
  "needs editing", "needs rewriting" or "needs checking" state will be committed.
* **Only include approved translations**: Only translations that have been approved by a
  reviewer will be committed. This option requires :ref:`project-translation_review`
  to be enabled.

The approved-only policy applies only to translations with reviews enabled.
Languages with reviews disabled through :ref:`workflow-customization` commit all
translations, including those marked as needing editing. Source strings follow
the same rule using :ref:`project-source_review`.

Components linked to a repository in another project follow their own project's
commit policy.

If the editor shows “Only approved translations are written to the translation
file.” or “Approval is required before this translation can be written to the
translation file.”, the quality filter prevents writing the translation to the
file until it is approved. This notice does not confirm that your current edit
was saved; resolve any validation errors before leaving the editor. The project
policy description qualifies this as “For languages with reviews enabled, only
approved translations are written to the translation file.” Having permission
to approve translations does not automatically approve your edits.

For a language that does not use reviews, open its page in the project and
choose :guilabel:`Settings`. Enable :guilabel:`Customize translation workflow for
this language in this project`, then turn :guilabel:`Enable reviews` off. This
requires permission to edit project settings. See :ref:`workflow-customization`.
With the approved-only policy, this makes all translation states eligible for
writing to files for that language, including those needing editing.

If reviews are needed, users with both review and bulk-edit permissions can use
:ref:`bulk-edit` to approve existing translations they have reviewed. Eligibility
for writing to a translation file does not mean the change is immediately
committed or pushed; see :ref:`lazy-commit` and :ref:`component-push_on_commit`.


.. _project-enable_hooks:

Enable hooks
++++++++++++

Whether unauthenticated :ref:`hooks` are to be used for this repository.

.. seealso::

   * :ref:`component-intermediate`
   * :ref:`source-quality-gateway`
   * :ref:`bimono`
   * :ref:`languages`

.. _project-branch_discovery_component:

Branch discovery source
+++++++++++++++++++++++

Automatically creates a component when a signed GitHub App webhook reports a
new branch. The selected component supplies the repository, component settings,
eligible component add-ons, and manually maintained component lists for each
discovered branch. Leave this empty to disable project-level discovery.
You can also configure branch creation per component with :ref:`addon-weblate.discovery.branch`.

The source component has to belong to this project and use the GitHub App
version control system with its own repository, and the project has to have
:ref:`project-enable_hooks` turned on. The following pushes are ignored:

* Pushes to tags and branch deletions.
* Branches that already have a component in the project.
* Branches Weblate pushes translations to, see :ref:`component-push_branch`.
* Branches matching :ref:`project-branch_discovery_exclude`.

Components for deleted branches are not removed automatically.

.. _project-branch_discovery_exclude:

Excluded branches
+++++++++++++++++

Optional regular expression matching branch names excluded from both project
discovery and :ref:`addon-weblate.discovery.branch`. The expression is matched
from the start of the branch name, so ``release/`` excludes all branches below
``release/``.

.. _project-language_aliases:

Language aliases
++++++++++++++++

Define language codes mapping when importing translations into Weblate. Use
this when language codes are inconsistent in your repositories and you want to
get a consistent view in Weblate or in case you want to use non-standard naming
of your translation files.

The typical use case might be mapping American English to English: ``en_US:en``

Multiple mappings to be separated by comma: ``en_GB:en,en_US:en``

Using non standard code: ``ia_FOO:ia``

The mapped language code must resolve to an existing language or be a valid
code for a new language. The source code can use non-standard naming from the
translation files.

.. hint::

   The language codes are mapped when matching the translation files and the
   matches are case sensitive, so ensure you use the source language codes
   in same form as used in the filenames.

.. seealso::

   * :ref:`adding-translation`
   * :ref:`language-code`
   * :ref:`language-parsing-codes`

.. _project-new-lang:

Adding new translation
++++++++++++++++++++++

Default behavior for requests to create new translations in components in this
project.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-new_lang`
   * :ref:`workflow-language-restrictions`

.. _project-language-code-style:

Language code style
+++++++++++++++++++

Default language code style for translations created by Weblate in components
in this project.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`component-language_code_style`

.. _project-secondary_language:

Secondary language
++++++++++++++++++

.. versionadded:: 5.11

Additional language to show together with the source language while translating.

Optionally, it can be also used as a source for the machine translation.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`secondary-languages`
   * :ref:`mt-sources`

.. _project-check_flags:

Translation flags
+++++++++++++++++

.. versionadded:: 5.11

Customization of quality checks and other Weblate behavior, see :ref:`custom-checks`.

Workspace, project, component, and translation flags are merged.

.. seealso::

   * :ref:`workspace-inherited-settings`

.. _project-commit-message:
.. _project-add-message:
.. _project-delete-message:
.. _project-merge-message:
.. _project-addon-message:
.. _project-pull-message:

Commit, add, delete, merge, add-on, and merge request messages
++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

Default commit and merge request message templates for components in this
project.

The default values can be changed by :setting:`DEFAULT_ADD_MESSAGE`,
:setting:`DEFAULT_ADDON_MESSAGE`, :setting:`DEFAULT_COMMIT_MESSAGE`,
:setting:`DEFAULT_DELETE_MESSAGE`, :setting:`DEFAULT_MERGE_MESSAGE`,
:setting:`DEFAULT_PULL_MESSAGE`.

The built-in defaults follow Conventional Commits and include
Weblate links where available. Use :guilabel:`Restore site default` next to a
message editor to restore the current installation default for that message;
for inherited values, this also disables inheritance for that message.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`markup`


.. _component:

Component configuration
-----------------------

A component is a grouping of something for translation. You enter a VCS repository location
and file mask for which files you want translated, and Weblate automatically fetches from this VCS,
and finds all matching translatable files.

.. seealso::

   :doc:`/devel/integration`

You can find some examples of typical configurations in the :ref:`formats`.

.. note::

    It is recommended to keep translation components to a reasonable size - split
    the translation by anything that makes sense in your case (individual
    apps or add-ons, book chapters or websites).

    Weblate easily handles translations with 10000s of strings, but it is harder
    to split work and coordinate among translators with such large translation components.

Should the language definition for a translation be missing, an empty definition is
created and named as "cs_CZ (generated)". You should adjust the definition and
report this back to the Weblate authors, so that the missing languages can be included in
next release.

The component contains all important parameters for working with the VCS, and
for getting translations out of it:

.. _component-name:

Component name
++++++++++++++

Verbose component name, used to display the component name.

.. _component-slug:

Component slug
++++++++++++++

Component name suitable for URLs.

The slug is case-insensitively unique among components in the same category or
at the top level of the same project. Different projects and categories may reuse
the same component slug.

.. _component-project:

Component project
+++++++++++++++++

:ref:`project` where the component belongs.

.. _component-vcs:

Version control system
++++++++++++++++++++++

VCS to use, see :ref:`vcs` for details.

After creating a component, you can switch only between compatible backends
offered in the settings form. Switching to another VCS family requires
recreating the component. Backends managed by an authenticated integration are
available through their provider import flow, not generic component creation.

.. seealso::

   :ref:`code-hosting-push-options`

.. _component-vcs_params:

Version control parameters
++++++++++++++++++++++++++

Parameters tuning how Weblate interacts with the repository, for example
whether to force push or to open pull requests. Only parameters applicable to
the selected :ref:`component-vcs` are shown, see also :ref:`vcs_params`.

.. note::

   The settings form silently drops parameters which do not apply to the
   selected version control system, but the REST API rejects them. When
   changing :ref:`component-vcs` over the API, clear or replace ``vcs_params``
   in the same request. The same applies to
   :ref:`component-file_format_params` and :ref:`component-file_format`.

.. _component-repo:

Source code repository
++++++++++++++++++++++

VCS repository used to pull changes.

.. seealso::

    See :ref:`vcs-repos` for more details on specifying URLs.

.. hint::

    This can either be a real VCS URL or ``weblate://project/component``
    indicating that the repository should be shared with another component.
    See :ref:`internal-urls` for more details.

Creating a repository link requires access to the referenced component and
permission to edit it. Missing components and components you cannot access
produce the same validation error.

.. _component-push:

Repository push URL
+++++++++++++++++++

Repository URL used for pushing. The behavior of this depends on
:ref:`component-vcs`, and this is in more detail covered in
:ref:`code-hosting-push-options`.

For linked repositories, this is not used and setting from linked component applies.

.. seealso::

   See :ref:`vcs-repos` for more details on how to specify a repository URL and
   :ref:`code-hosting-push-options` for more details on pushing changes from
   Weblate.

.. _component-repoweb:

Repository browser
++++++++++++++++++

URL of repository browser used to display source files (location of used messages).
When empty, no such links will be generated. You can use :ref:`markup`.

Weblate checks source and translation file links with a 10-second HTTP timeout
across redirects. It raises an alert for timeouts and HTTP 5xx responses after
three days of repeated failures.

For example on GitHub, use something like:
``https://github.com/WeblateOrg/hello/blob/{{branch}}/{{filename}}#L{{line}}``

In case your paths are relative to different folder (path contains ``..``), you
might want to strip leading directory by ``parentdir`` filter (see
:ref:`markup`):
``https://github.com/WeblateOrg/hello/blob/{{branch}}/{{filename|parentdir}}#L{{line}}``

.. seealso::

   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`

.. _component-repoweb-translations:

Repository browser for translations
+++++++++++++++++++++++++++++++++++

URL of repository browser used to display translation files. When empty, the
:ref:`component-repoweb` URL will be used as a fallback. This is useful when
source-code files and translation files are hosted in different repositories.
It applies to all translation files, including source-language, intermediate,
template, and target files. You can use :ref:`markup`.

For example on GitHub, use something like:
``https://github.com/WeblateOrg/translations/blob/{{branch}}/{{filename}}#L{{line}}``

.. seealso::

   * :setting:`PROJECT_WEB_RESTRICT_PRIVATE`

.. _component-git_export:

Exported repository URL
+++++++++++++++++++++++

URL where changes made by Weblate are exported. This is important when
:ref:`continuous-translation` is not used, or when there is a need to manually
merge changes. You can use :ref:`git-exporter` to automate this for Git
repositories.

.. _component-branch:

Repository branch
+++++++++++++++++

Which branch to checkout from the VCS, and where to look for translations.

.. include:: /snippets/linked-repository-setting.rst

.. _component-push_branch:

Push branch
+++++++++++

Branch for pushing changes, leave empty to use :ref:`component-branch`.

.. include:: /snippets/linked-repository-setting.rst

.. note::

   This setting is ignored for Mercurial and Subversion.

   For Gerrit, this selects the target branch for the review request. Leave it
   empty to review against :ref:`component-branch`. Use the short branch name,
   not ``refs/heads/<branch>`` or ``refs/for/<branch>``. Gerrit push options
   can be appended after ``%`` in either setting, for example
   ``main%topic=l10n``; Gerrit interprets them as the configured Weblate Gerrit
   account.

.. seealso::

   :ref:`code-hosting-push-options`

.. _component-filemask:

File mask
+++++++++

Mask of files to translate, including path. It should include one "*"
replacing language code (see :ref:`languages` for info on how this is
processed). In case your repository contains more than one translation
file (e.g. more gettext domains), you need to create a component for
each of them.

For example ``po/*.po`` or ``locale/*/LC_MESSAGES/django.po``.

In case your filename contains special characters such as ``[``, ``]``, these need
to be escaped as ``[[]`` or ``[]]``.

File-mask scans are limited to 100,000 traversal work units and five seconds,
including processing the matches. Each visited traversal state and examined
directory entry counts toward the work limit, even when it does not match.
Exceeding either limit fails the scan without using partial results. Narrow the
mask to the relevant directories if a scan exceeds these limits.

Directory symlinks within the repository are supported. Scans skip links outside
the repository, links to managed VCS metadata, and directory cycles. The time
limit is checked between filesystem operations; it cannot interrupt an operation
blocked on storage.

.. seealso::

   * :ref:`bimono`
   * :ref:`faq-duplicate-files`

.. _component-screenshot_filemask:

Screenshot file mask
++++++++++++++++++++

This feature allows the discovery and updating of screenshots through screenshot file masks, using paths from the VCS repository.
This operates at the component level and necessitates the use of an asterisk "*" to replace the screenshot file name.

Allowed formats are WebP, JPEG, PNG, APNG and GIF.

Note:

1. The file mask and screenshot file mask are not related. Configure them separately.
2. It is a manual job to link a discovered screenshot in a component to a specific translation key.

For example:

Let's assume your VCS repository has a structure like this:

.. code-block:: text

    component_A
    └── docs
        ├── image1.png
        └── image2.jpg

For component_A, you want to allow discovery and updates of PNG screenshots.
You'd set the screenshot file mask for component_A as ``component_A/docs/*.png``.
This means any PNG images under docs in component_A can be discovered and updated.
So, if you want to update ``image1.png``, the new screenshot you provide should be named ``image1.png``,
matching the existing ``filename``, and stored under ``component_A/docs/``.

For Android projects using Fastlane metadata, a source-language screenshot mask
can point to the metadata screenshot folder, for example
``fastlane/metadata/android/en-US/images/phoneScreenshots/*.png``. Weblate will
discover matching screenshots on repository update. The discovered screenshots
still need to be associated with source strings in the screenshot management
interface; use image text recognition or source string search there to assign them in bulk.

.. _component-template:

Monolingual base language file
++++++++++++++++++++++++++++++

Base file containing string definitions for :ref:`monolingual`.

.. seealso::

   * :ref:`bimono`
   * :ref:`faq-duplicate-files`

.. _component-edit_template:

Edit base file
++++++++++++++

Whether to allow editing strings in the :ref:`component-template`.

.. seealso::

   * :ref:`bimono`
   * :ref:`monolingual`
   * :ref:`faq-duplicate-files`
   * :ref:`component-manage_units`

.. _component-intermediate:

Intermediate language file
++++++++++++++++++++++++++

Intermediate language file for :ref:`monolingual`. In most cases this is a
translation file provided by developers and is used when creating actual source
strings.

When set, the source strings are based on this file, but all other languages
are based on :ref:`component-template`. In case the string is not translated
into the source language, translating to other languages is prohibited. This
provides :ref:`source-quality-gateway`.

The intermediate file can match an existing language file. While it is configured
as intermediate, Weblate does not list it as a regular language in the component
language list. Clearing this setting makes the file appear as a regular language
again on the next component scan.

Target strings can become read-only while the intermediate file is configured.
This happens for strings where the matching source string in the
:ref:`component-template` is not translated yet.

.. seealso::

   * :ref:`source-quality-gateway`
   * :ref:`bimono`
   * :ref:`faq-duplicate-files`

.. _component-new_base:

Template for new translations
+++++++++++++++++++++++++++++

Base file used to generate new translations.

* Keep this field empty for most of the monoligual formats. Those are typically able to start from an empty file.
* Choose ``.pot`` file with GNU gettext PO files.
* Choose blank file without translations, if you have one.
* Choose :ref:`component-template` for monolingual formats that need a full set of keys present.
* Choose :ref:`component-template` for document translations.
* Choose any translation file for others.
* Template file can be the same as the base file in most cases.

.. hint::

   In many monolingual formats Weblate starts with empty file by default. Use
   this in case you want to have all strings present with empty value when
   creating new translation.

.. seealso::

   * :ref:`adding-translation`
   * :ref:`component-new_lang`
   * :ref:`bimono`
   * :ref:`faq-duplicate-files`

.. _component-file_format:

File format
+++++++++++

Translation file format, see also :ref:`formats`.

.. _component-file_format_params:

File format parameters
++++++++++++++++++++++

Parameters used to configure how translation files are processed, see also :ref:`file_format_params`.

.. _component-report_source_bugs:

Source string bug reporting address
+++++++++++++++++++++++++++++++++++

Email address used for reporting upstream bugs. This address will also receive
notification about any source string comments made in Weblate.

With the :ref:`gettext` format, this address is also saved by Weblate in the
:mailheader:`Report-Msgid-Bugs-To` header of the file.

.. _component-hide_glossary_matches:

Do not show glossary matches
++++++++++++++++++++++++++++

Hides the glossary panel and its matches in the translation editor for this component.
When enabled, glossary suggestions for this component are not computed, and the Glossary
panel (including its “Add term to glossary” action) is hidden in the editor.

.. note::

   Glossary self-references are always excluded from matches even when this option is disabled.

.. seealso::

   * :ref:`glossary`
   * :ref:`component-is_glossary`

.. _component-contribute_project_tm:

Contribute to project translation memory
++++++++++++++++++++++++++++++++++++++++

Controls whether translations from this component are added to the project
translation memory.

.. seealso::

   :doc:`memory`

.. _component-allow_translation_propagation:

Allow translation propagation
+++++++++++++++++++++++++++++

You can turn off propagation of translations to this component from other
components within the configured
:ref:`workspace propagation scope <workspace-propagation-scope>`. By default,
propagation stays within the same project. This depends on what you are
translating; sometimes it is desirable to reuse a translation more than once.

It's usually a good idea to turn this off for monolingual translations, unless
you are using the same IDs across the whole project.

The default value can be changed by :setting:`DEFAULT_TRANSLATION_PROPAGATION`.

.. seealso::

   :ref:`translation-consistency`

.. _component-enable_suggestions:

Enable suggestions
++++++++++++++++++

Whether translation suggestions are accepted for this component.

.. seealso::

   :ref:`workflow-customization`

.. _component-suggestion_voting:

Suggestion voting
+++++++++++++++++

Turns on vote casting for suggestions, see :ref:`voting`.

.. seealso::

   :ref:`workflow-customization`

.. _component-suggestion_autoaccept:

Automatically accept suggestions
++++++++++++++++++++++++++++++++

Automatically accept voted suggestions, see :ref:`voting`.

When the vote threshold is reached, the suggestion can replace an approved
translation even if the voters cannot review translations. A replacement
returns to the waiting-for-review state when reviews are enabled.
Use this setting only when voting should authorize this change.

Read-only strings remain unchanged. Votes are recorded and the suggestion stays
pending for a later permitted acceptance.

.. seealso::

   :ref:`workflow-customization`

.. _component-check_flags:

Translation flags
+++++++++++++++++

Customization of quality checks and other Weblate behavior, see :ref:`custom-checks`.

Workspace, project, component, and translation flags are merged.

.. seealso::

   * :ref:`workspace-inherited-settings`

.. _component-enforced_checks:

Enforced checks
+++++++++++++++

List of checks which can not be dismissed.

This setting can be inherited from the workspace, project, or category (see
:ref:`workspace-inherited-settings`). When a new enforced check is inherited,
existing failing translations are reverted to the :guilabel:`Needs editing`
state in the background.

.. seealso::

   :ref:`enforcing-checks`

.. _component-license:

Translation license
+++++++++++++++++++

License of the translation (does not need to be the same as the source code license).

.. seealso::

   * :ref:`workspace-inherited-settings`

.. _component-agreement:

Contributor license agreement
+++++++++++++++++++++++++++++

Contributor license agreement which needs to be approved before a user can
translate this component.

Markdown can be used for text formatting or inserting links.

.. seealso::

   * :ref:`workspace-inherited-settings`

.. _component-new_lang:

Adding new translation
++++++++++++++++++++++

How to handle requests for creation of new languages. Available options:

Contact maintainers
    User can select desired language and the project maintainers will receive a
    notification about this. It is up to them to add (or not) the language to the
    repository.
Point to translation instructions URL
    User is presented a link to page which describes process of starting new
    translations. Use this in case more formal process is desired (for example
    forming a team of people before starting actual translation).
Create new language file
    User can select language and Weblate automatically creates the file for it
    and translation can begin.
Create existing project languages; contact maintainers for new languages
    Users can create translations for languages already used as target languages
    in another non-glossary component in the project. Other languages are requested
    from maintainers, who approve them by creating the first target translation.
    See :ref:`workflow-language-restrictions` for eligibility and API behavior.
Disable adding new translations
    There will be no option for user to start new translation.

.. hint::

   The project admins can add new translations even if it is disabled here when
   it is possible (either :ref:`component-new_base` or the file format supports
   starting from an empty file).

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`adding-translation`
   * :ref:`component-new_base`
   * :ref:`workflow-language-restrictions`

.. _component-manage_units:

Manage strings
++++++++++++++

.. versionadded:: 4.5

Configures whether users in Weblate will be allowed to add new strings and
remove existing ones. It also enables :ref:`editing source strings and keys
<edit-source>` in supported formats. Adjust this to match your localization
workflow — how strings are introduced and maintained.

For bilingual formats, the strings are typically extracted from the source code
(for example by using :program:`xgettext`) and adding new strings in Weblate
should be disabled (they would be discarded next time you update the
translation files). In Weblate you can manage strings for every translation and
it does not enforce the strings in all translations to be consistent.

For monolingual formats, the strings are managed only on source language and
are automatically added or removed in the translations. The strings appear in
the translation files once they are translated.

.. hint::

   You might want to turn on :ref:`component-edit_template` together with
   :guilabel:`Manage strings` for monolingual formats.

.. seealso::

   * :ref:`bimono`
   * :ref:`adding-new-strings`
   * :http:post:`/api/translations/(string:project)/(string:component)/(string:language)/units/`

.. _component-language_code_style:

Language code style
+++++++++++++++++++

Customize language code used to generate the filename for translations
created by Weblate.

.. note::

   Weblate recognizes any of the language codes when parsing translation files,
   following settings only influences how new files are created.

Default based on the file format
   Dependent on file format, for most of them POSIX is used.
POSIX style using underscore as a separator
   Typically used by gettext and related tools, produces language codes like
   ``pt_BR``.
POSIX style using underscore as a separator, lower cased
   Typically used by gettext and related tools, produces language codes like
   ``pt_BR``.
POSIX style using underscore as a separator, including country code
   POSIX style language code including the country code even when not necessary
   (for example ``cs_CZ``).
POSIX style using underscore as a separator, including country code, lower cased
   POSIX style language code including the country code even when not necessary (lowercase)
   (for example ``cs_cz``).
BCP style using hyphen as a separator
   Typically used on web platforms, produces language codes like
   ``pt-BR``.
BCP style using hyphen as a separator, including country code
   BCP style language code including the country code even when not necessary
   (for example ``cs-CZ``).
BCP style using hyphen as a separator, legacy language codes
   Uses legacy codes for Chinese and BCP style notation.
BCP style using hyphen as a separator, lower cased
   BCP style notation, all in lower case (for example ``cs-cz``).
Apple App Store metadata style
   Style suitable for uploading metadata to Apple App Store.
Google Play metadata style
   Style suitable for uploading metadata to Google Play Store.
Android style
   Only used in Android apps, produces language codes like
   ``pt-rBR``.
Linux style
   Locales as used by Linux, uses legacy codes for Chinese and POSIX style notation.
Linux style, lower cased
   Locales as used by Linux, uses legacy codes for Chinese and POSIX style notation. Lower cased.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`adding-translation`
   * :ref:`language-code`
   * :ref:`language-parsing-codes`
   * :ref:`project-language_aliases`

.. _component-merge_style:

Merge style
+++++++++++

You can configure how updates from the upstream repository are handled.
The actual implementation depends on VCS, see :doc:`/vcs`.

Rebase
   Rebases Weblate commits on top of upstream repository on update. This
   provides clean history without extra merge commits.

   Rebasing can cause you trouble in case of complicated merges, so carefully
   consider whether or not you want to enable them.

   You might need to turn on :ref:`force pushing <vcs-git-force-push>` in
   :ref:`component-vcs_params`, especially when pushing to a different branch.

Merge
   Upstream repository changes are merged into Weblate one. This setting utilizes
   fast-forward when possible. This is the safest way, but might produce a lot
   of merge commits.

Merge without fast-forward
   Upstream repository changes are merged into Weblate one with doing a merge
   commit every time (even when fast-forward would be possible). Every Weblate
   change will appear as a merge commit in Weblate repository.

The default value can be changed by :setting:`DEFAULT_MERGE_STYLE`.

.. _component-commit_message:
.. _component-add_message:
.. _component-delete_message:
.. _component-merge_message:
.. _component-addon_message:
.. _component-pull_message:

Commit, add, delete, merge, add-on, and merge request messages
++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++++

Message used when committing a translation, see :ref:`markup`.

The default value can be changed by :setting:`DEFAULT_ADD_MESSAGE`,
:setting:`DEFAULT_ADDON_MESSAGE`, :setting:`DEFAULT_COMMIT_MESSAGE`,
:setting:`DEFAULT_DELETE_MESSAGE`, :setting:`DEFAULT_MERGE_MESSAGE`,
:setting:`DEFAULT_PULL_MESSAGE`.

The built-in defaults follow Conventional Commits and include
Weblate links where available. Use :guilabel:`Restore site default` next to a
message editor to restore the current installation default for that message;
for inherited values, this also disables inheritance for that message.

.. seealso::

   * :ref:`workspace-inherited-settings`

.. _component-push_on_commit:

Push on commit
++++++++++++++

Whether committed changes should be automatically pushed to the upstream
repository. When enabled, the push is initiated once Weblate commits
changes to its underlying repository (see :ref:`lazy-commit`). To actually
enable pushing :guilabel:`Repository push URL` has to be configured as
well.

.. include:: /snippets/linked-repository-setting.rst

.. _component-push_on_update:

Push on update
++++++++++++++

.. versionadded:: 2026.10

Whether Weblate pushes after updating the repository from upstream, even when
the update did not commit any translations. This applies only when
:ref:`component-push_on_commit` is enabled.

Turn this off to avoid pushes, and the CI runs they trigger, caused only by
upstream changes. This is useful when Weblate's pull requests are
squash-merged, so its commits never appear upstream. Translations committed
during the update are still pushed.

Commits made by the update, such as merge commits with the
:ref:`component-merge_style` set to merge, are then pushed with the next
translation commit. On quiet projects they can trigger the :ref:`repository
diagnostic <alerts>` if they wait to be pushed for at least three days. Using
rebase avoids most of these merge commits.

.. include:: /snippets/linked-repository-setting.rst

.. _component-commit_pending_age:

Age of changes to commit
++++++++++++++++++++++++

Sets how old (in hours) changes have to be before they are committed by
background task or the :wladmin:`commit_pending` management command. All
changes in a component are committed once there is at least one change
older than this period.

.. include:: /snippets/linked-repository-setting.rst

The default value can be changed by :setting:`COMMIT_PENDING_HOURS`.

.. hint::

   There are other situations where pending changes might be committed, see
   :ref:`lazy-commit`.

.. _component-auto_lock_error:

Lock on error
+++++++++++++

Locks the component (and linked components, see :ref:`internal-urls`)
upon the first failed push or merge into its upstream repository, or pull from it.
This avoids adding another conflicts, which would have to be resolved manually.

The component will be automatically unlocked once there are no repository
errors left.

.. include:: /snippets/linked-repository-setting.rst

.. _component-source_language:

Source language
+++++++++++++++

Language used for source strings. Change this if you are translating from
something else than English.

.. hint::

   In case you are translating bilingual files from English, but want to be
   able to do fixes in the English translation as well, choose
   :guilabel:`English (Developer)` as a source language to avoid conflict
   between the name of the source language and the existing translation.

   For monolingual translations, you can use intermediate translation in this
   case, see :ref:`component-intermediate`.


.. _component-language_regex:

Language filter
+++++++++++++++

Regular expression used to filter the translation when scanning for file mask.
It can be used to limit the list of languages managed by Weblate.

The filter also applies when creating a new translation file. In this case,
it checks the language code generated according to
:ref:`component-language_code_style`.

.. note::

    You need to list language codes as they appear in the filename.

Some examples of filtering:

+-------------------------------+-----------------------+
| Filter description            | Regular expression    |
+===============================+=======================+
| Selected languages only       | ``^(cs|de|es)$``      |
+-------------------------------+-----------------------+
| Exclude languages             | ``^(?!(it|fr)$).+$``  |
+-------------------------------+-----------------------+
| Filter two letter codes only  | ``^..$``              |
+-------------------------------+-----------------------+
| Exclude non language files    | ``^(?!(blank)$).+$``  |
+-------------------------------+-----------------------+
| Include all files (default)   | ``^[^.]+$``           |
+-------------------------------+-----------------------+

.. seealso::

   :ref:`workflow-language-restrictions`


.. _component-key_filter:

Key filter
++++++++++

.. versionadded:: 5.8

A regular expression that is used to filter units by their keys. It displays only
those units whose keys match the regular expression that was set
as the value of this field.

Some examples of filtering:

+-------------------------------+----------------------------+
| Filter description            | Regular expression         |
+===============================+============================+
| Selected keys only            | ``^(one|two|other)$``      |
+-------------------------------+----------------------------+
| Exclude app store changelogs  | ``^(?!changelogs/.*$).+$`` |
+-------------------------------+----------------------------+
| Filter prefixed strings       | ``^translatable``          |
+-------------------------------+----------------------------+

.. note::

    This filter is only available for components with monolingual file formats.


.. _component-variant_regex:

Variants regular expression
+++++++++++++++++++++++++++

Regular expression used to determine the variants of a string, see
:ref:`variants`.

Matching and variant-key extraction run in PostgreSQL. New and changed
expressions accept literal text, parentheses and ``|`` for non-overlapping
alternatives, and optional ``^`` and ``$`` anchors at the beginning and end.
For example, ``(Min|Short)$`` matches two suffixes. Wildcards, character
classes, quantifiers, escapes, and lookarounds are not accepted. Existing
expressions using those features must be changed to the supported syntax
before their variant links can be updated.

.. note::

    Most of the fields can be edited by project owners or administrators, in the
    Weblate interface.

.. seealso::

   * :ref:`faq-vcs`
   * :ref:`alerts`

.. _component-secondary_language:

Secondary language
++++++++++++++++++

.. versionadded:: 5.11

Additional language to show together with the source language while translating.

Optionally, it can be also used as a source for the machine translation.

.. note::

   This setting can be inherited from the project.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`secondary-languages`
   * :ref:`mt-sources`

.. _component-priority:

Priority
++++++++

Components with higher priority are offered first to translators.

.. versionchanged:: 4.15

   This now also affects ordering of matched glossary terms.

.. _component-restricted:

Restricted access
+++++++++++++++++

.. note::

   On Hosted Weblate, this requires a billing plan which permits private
   projects.

By default the component is visible to anybody who has access to the project,
even if the person can not perform any changes in the component. This makes it
easier to keep translation consistency within the project.

Restricting access at a component or component-list level requires an explicit
grant for ordinary users, regardless of their project-level permissions.
Grant access by creating a user group and adding users to it, or by using the
default `custom` or `private` access control groups.

The default value can be changed in :setting:`DEFAULT_RESTRICTED_COMPONENT`.

Changing this setting in a browser session requires recent credential
verification, see :ref:`2fa`.

Restricted access controls visibility of component pages, translations, API
reads, and translation memory for users without component access or
:guilabel:`Edit project settings` permission. Project administrators with that
permission can open and manage every component in their project, including
restricted ones. Editing strings, reviewing translations, downloading files,
and other actions still require their respective permissions from a team scoped
to the component or a component list containing it. Project-scoped action
permissions do not apply to restricted components, including for project
administrators.

Administrative features can access restricted components within their
documented scope. Project backups contain all project components. Project and
category add-ons process restricted components in their configured scope.
Component add-ons can also use cross-component inputs documented by the
add-on. Grant management permissions only to users trusted with these effects.
See :ref:`perm-check` and :ref:`addons`.

.. hint::

   Project administrators with :guilabel:`Edit project settings` permission
   retain access after restricting a component. Other users need an explicit
   component grant to keep direct access.

Restricted components do not contribute new entries to :ref:`shared-tm`.
Project and workspace translation memory entries attributed to an existing
restricted component follow the component restriction. Unattributed legacy
entries follow the access rules of their translation memory scope. On Hosted
Weblate, shared translation memory and restricted components can not be enabled
in the same project.

.. _component-links:

Share in projects
+++++++++++++++++

You can choose additional projects where the component will be visible.
Useful for shared libraries which you use in several projects.

Sharing a component into a project, and choosing or changing its category
there, requires permission to manage that project. Removing the share only
requires permission to manage the component.

.. note::

   Sharing a component doesn't change its access control. It only makes it
   visible when browsing other projects. Users still need access to the
   actual component to browse or translate it.


.. _component-is_glossary:

Use as a glossary
+++++++++++++++++

.. versionadded:: 4.5

Allows using this component as a glossary. Use when you want to manage
terminology separately from normal translations.

Glossaries are best for:

- Ensuring consistent use of terms (e.g., UI labels, product names).
- Sharing preferred translations across multiple components or projects.
- Supporting translators with definitions and context.

.. note::

   Glossaries are not for regular translations—they are for managing terms only.

Weblate automatically adds missing glossary languages for languages used in the
project. See :ref:`glossary-language-sync` for details.

You can configure how it will be listed using :ref:`component-glossary_color`.

The glossary will be accessible in all projects defined by :ref:`component-links`.

A restricted component is not used as a glossary in its own project or in
projects where it is shared. Weblate displays a diagnostic when both settings
are enabled so that you can either remove restricted access or disable
:guilabel:`Use as a glossary` without changing the component automatically.

It is recommended to enable :ref:`component-manage_units` on glossaries in
order to allow adding new words to them.

.. seealso::

   :ref:`glossary`

.. _component-glossary_color:

Glossary color
++++++++++++++

Color used when displaying terms from this glossary. Useful to distinguish glossaries when using more of them.

.. seealso::

   :ref:`glossary`

.. _category:

Category
--------

Categories are there to give structure to components within a project. You can
nest them to achieve a more complex structure.

.. _category-settings:

Category settings
+++++++++++++++++

Categories can override the same inherited settings as projects and components,
including translation license, contributor agreement, adding new translations,
secondary language, translation flags, and commit messages.

Nested categories inherit from their parent category by default. Top-level
categories inherit from the project. Components in a category inherit from that
category by default.

.. seealso::

   * :ref:`workspace-inherited-settings`
   * :ref:`project-license`
   * :ref:`component-license`

.. _markup:

Template markup
---------------

Weblate uses simple markup language in several places where text rendering is
needed. It is based on :doc:`django:ref/templates/language`, so it can be quite
powerful.

Currently it is used in:

* Commit message formatting, see :ref:`component`
* Several add-ons
    * :ref:`addon-weblate.discovery.discovery`
    * :ref:`addon-weblate.generate.generate`
    * :ref:`addon-script`

Template source is limited to 64 KiB of UTF-8 text. A render may execute at most
10,000 loop iterations in total, including nested loops, and produce at most
1 MiB of UTF-8 output. Expanding filters and intermediate values are also
bounded. These limits apply both when validating settings and when rendering
saved templates. Exceeding a limit fails the render without returning partial
output or replacing a generated file.

Template parsing is limited to 1,024 tokens, 2,048 bytes per token, 32 levels
of nesting, and 64 terms per condition. Parsing work is limited to 8,388,608
units, calculated as the sum of the squared UTF-8 byte lengths of token contents.
Rendering also limits evaluated
operations to 8,192, filter applications to 1,024, and cumulative processing
work to an 8 MiB budget. These budgets count
repeated operations even inside conditions that produce no output. A five-second
deadline provides an additional guard. Exceeding any limit fails the render.
Errors identify the failed limit or unsupported operation and the relevant filter
or tag when available. Multiline parsing and evaluation errors also include
the source line number. Validation can quote parts of the submitted template
to help you find the error. Runtime diagnostics omit raw template fragments
and context values.

If a saved repository browser or editor link template fails to render, Weblate
displays the filename without a link. The links to all source string locations
displayed on a page or in a notification share the work budget and deadline of
a single render; the remaining locations are displayed without a link once it
is exhausted. Failed commit, merge, and pull request
message templates stop the operation with an error. A failure in the
:ref:`delete message <component-delete_message>` template stops translation
deletion. Correct the template before retrying the operation.
Discovery template failures stop component creation and removal. Add-on template
failures appear in the add-on activity log.

Contexts support scalar substitutions, dictionary lookups such as
``{{ stats.translated }}``, and list or string indexing such as
``{{ translations.0.language_code }}``. Dictionaries expose read-only ``items``,
``keys``, and ``values`` views; stored keys with these names take precedence.
General attribute access and method calls are not supported.

Supported filters are:

* Strings and paths: ``parentdir``, ``dirname``, ``stripext``, ``lower``, ``upper``,
  ``capfirst``, ``title``, ``urlencode``, ``iriencode``, ``cut``, ``addslashes``,
  ``escape``, ``force_escape``, ``escapejs``, ``linenumbers``, ``slugify``,
  ``truncatechars``, ``truncatewords``, ``wordcount``, ``wordwrap``, ``linebreaks``,
  ``linebreaksbr``, ``safe``, and ``phone2numeric``.
* Sequences: ``slice``, ``length``, ``first``, ``last``, ``join``, ``make_list``,
  ``random``, ``safeseq``, and ``escapeseq``. Joining requires strings; sequence
  escaping requires scalar elements.
* Values and numbers: ``default``, ``default_if_none``, ``yesno``, ``add``,
  ``get_digit``, ``divisibleby``, ``filesizeformat``, and ``pluralize``.
* Formatting: ``center``, ``ljust``, ``rjust``, ``floatformat``, and
  ``stringformat``. Padding checks its width before allocation. Numeric
  conversions are bounded; formatting precision is limited to 1,000 places.
  ``stringformat`` accepts a single conversion with literal flags, width, and
  precision, without mapping keys or dynamic widths.
* Dates: ``date``, ``time``, ``timesince``, and ``timeuntil``, with bounded format
  strings and the current time zone.
* Serialization: ``json`` produces JSON text, and ``python`` produces Python
  literals using JSON-compatible value conversions. Serialized results are
  subject to the intermediate-value and output limits.

The ``default``, ``default_if_none``, and ``yesno`` filters also accept containers.
Defaults can select containers for subsequent iteration, filtering, or serialization;
containers cannot be rendered directly as text.

Django string filters convert bounded scalar data to strings; custom filename
filters require strings. Unicode normalization counts combining-character
sequences against the work budget. Allocation and work guards can reject an
operation even when its final result would fit the output limit.

Supported tags are ``if`` / ``elif`` / ``else``, ``for`` / ``empty``, and
``replace``, including replacement assignment with ``as``. Conditions support
truth tests, ``and``, ``or``, ``not``, scalar comparisons, and identity checks
against ``None``, ``True``, or ``False``. Membership tests and container comparisons
are not supported. Loops support lists, strings, dictionaries, dictionary views, unpacking,
``reversed``, and Django's ``forloop`` metadata. This covers the default
pull-request message, including linked components. Conditions cannot suppress
resource-limit errors.

The following Django filters are not supported: ``urlize``, ``urlizetrunc``,
``striptags``, ``truncatechars_html``, ``truncatewords_html``, ``dictsort``,
``dictsortreversed``, ``unordered_list``, ``pprint``, and ``json_script``.
Unsupported filters fail validation even in untaken branches.

Before evaluation, the complete context is validated and copied as plain data,
including unused values. Context data is limited to an 8 MiB budget and 32 levels
of nesting. Application objects must be expanded into supported data before
rendering. Add-on commit messages use the English add-on name regardless of the
active interface language. Rendered templates return plain text; HTML sinks must
escape it.

The following variables are available in the component templates:

``{{ language_code }}``
    Language code
``{{ language_name }}``
    Language name
``{{ component_name }}``
    Component name
``{{ component_full_name }}``
    Component name prefixed with the project and all parent categories, separated
    by ``/``. Built-in message defaults use this value; existing saved templates
    are unchanged.
``{{ component_linked_children }}``
    Linked repository components. Each entry provides ``full_name`` (including
    project and categories), ``project_name``, ``name``, and ``url``. This list
    is empty in repository browser links.
``{{ component_slug }}``
    Component slug
``{{ project_name }}``
    Project name
``{{ project_slug }}``
    Project slug
``{{ url }}``
    Translation URL
``{{ filename }}``
    Translation filename
``{{ stats }}``
    Translation stats, this has further attributes, examples below.
``{{ stats.all }}``
    Total strings count
``{{ stats.fuzzy }}``
    Count of strings needing review
``{{ stats.fuzzy_percent }}``
    Percent of strings needing review
``{{ stats.translated }}``
    Translated strings count
``{{ stats.translated_percent }}``
    Translated strings percent
``{{ stats.allchecks }}``
    Number of strings with failing checks
``{{ stats.allchecks_percent }}``
    Percent of strings with failing checks
``{{ author }}``
    Author of current commit, available only in the commit scope.
``{{ addon_name }}``
    Name of currently executed add-on, available only in the add-on commit message.

The :ref:`Statistics generator <addon-weblate.generate.generate>` additionally
supports a collection of languages and their statistics in component mode.
Use the ``json`` or ``python`` filter to serialize template values into JSON or
Python literals, including the necessary quoting and escaping.

The following variables are available in the repository browser or editor templates:

``{{branch}}``
   current branch
``{{line}}``
   line in file
``{{filename}}``
   filename, you can also strip leading parts using the ``parentdir`` filter, for example ``{{filename|parentdir}}``

.. hint::

   In some places additional variables can be available, see :ref:`addon-weblate.discovery.discovery`.

You can combine them with filters:

.. code-block:: django

    {{ component|title }}

You can use conditions:

.. code-block:: django

    {% if stats.translated_percent > 80 %}Well translated!{% endif %}

There is additional tag available for replacing characters:

.. code-block:: django

    {% replace component "-" " " %}

You can combine it with filters:

.. code-block:: django

    {% replace component|capfirst "-" " " %}

There are also additional filter to manipulate with filenames:

.. code-block:: django

    Directory of a file: {{ filename|dirname }}
    File without extension: {{ filename|stripext }}
    File in parent dir: {{ filename|parentdir }}
    It can be used multiple times: {{ filename|parentdir|parentdir }}

…and other Django template features.

.. _import-speed:

Importing speed
---------------

Fetching VCS repository and importing translations to Weblate can be a lengthy
process, depending on size of your translations. Here are some tips:

Optimize configuration
++++++++++++++++++++++

The default configuration is useful for testing and debugging Weblate, while
for a production setup, you should do some adjustments. Many of them have quite
a big impact on performance. Please check :ref:`production` for more details,
especially:

* Configure Celery for executing background tasks (see :ref:`celery`)
* :ref:`production-cache`
* :ref:`production-database`
* :ref:`production-debug`

Check resource limits
+++++++++++++++++++++

If you are importing huge translations or repositories, you might be hit by
resource limitations of your server.

* Check the amount of free memory, having translation files cached by the operating system will greatly improve performance.
* Disk operations might be bottleneck if there is a lot of strings to process—the disk is pushed by both Weblate and the database.
* Additional CPU cores might help improve performance of background tasks (see :ref:`celery`).

Disable unneeded checks
+++++++++++++++++++++++

Some quality checks can be quite expensive, and if not needed,
can save you some time during import if omitted. See :setting:`CHECK_LIST` for
info on configuration.

.. _autocreate:

Automatic creation of components
--------------------------------

In case your project has dozen of translation files (e.g. for different
gettext domains, or parts of Android apps), you might want to import them
automatically. This can either be achieved from the command-line by using
:wladmin:`import_project` or :wladmin:`import_json`, or by installing the
:ref:`addon-weblate.discovery.discovery` add-on.

To use the add-on, you first need to create a component for one translation
file (choose the one that is the least likely to be renamed or removed in future),
and install the add-on on this component.

For the management commands, you need to create a project which will contain all
components and then run :wladmin:`import_project` or
:wladmin:`import_json`.

.. seealso::

   * :ref:`manage`
   * :ref:`addon-weblate.discovery.discovery`
