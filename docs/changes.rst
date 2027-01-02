Weblate 2027.1.0
----------------

*Not yet released.*

.. rubric:: New features

* Added :ref:`addon-weblate.discovery.branch` to create components when the registered GitHub App reports a matching new branch.
* Added :ref:`GitLab workspace connections <gitlab-integration>` for importing repositories, receiving signed push notifications, and opening merge requests.
* Added optional :ref:`IdP-initiated sign-in <idp-launch>` for OpenID Connect.

* Added an optional :ref:`commercial billing policy <billing-policy>` for integrations that manage payments externally.
* Added :ref:`active session management <active-sessions>` to the user profile.

* Added regular expression exclusions to :ref:`component discovery <addon-weblate.discovery.discovery>` and :wladmin:`import_project`.
* Added :ref:`component discovery by file format <addon-weblate.discovery.discovery>` with optional path filtering.

* Added :ref:`target language limits <machinery-allowed-target-languages>` for individual translation service installations.
* Added :wladmin:`register_support` to register support packages and optionally enable newly provisioned backups.
* Added :wladmin:`inviteuser` for sending site-wide invitations, including superuser invitations during deployment.
* Added optional :ref:`review of new glossary terms <glossary-term-review>` and made adding a second meaning an explicit action.
* Added optional :ref:`local password setup for invited new superusers <invite-user>` from the management interface or command line.

.. rubric:: Improvements

* Removing a component no longer schedules a full check run for every remaining component with translation propagation enabled; only the propagated checks are rebuilt, once per propagation boundary.
* Classify accounts as regular users, internal service bots, project or site :ref:`API tokens <api-tokens>`, or the anonymous user by kind via the ``kind`` attribute instead of inferring the type from usernames and e-mail addresses.
* Reduced :ref:`Sentry span volume <sentry-integration>` while preserving editor trace coverage.
* Reduced database work when browsing :ref:`translation history <translation-history>`.
* Reduced database queries when listing :http:get:`translation changes via the API </api/translations/(string:project)/(string:component)/(string:language)/changes/>`.
* Reduced database queries when displaying categorized components in :ref:`change history <translation-history>` and the :http:get:`project changes API </api/projects/(string:project)/changes/>`.
* Recorded changes to :ref:`string flags <additional-flags>` in history when adding a :ref:`glossary <glossary>` term extends the flags of an existing source string.
* Reduced :ref:`quality check <checks>` lock contention during statistics refreshes.
* The :ref:`check-rst-references` check now detects missing captions in Sphinx ``:ref:`` roles.

* Improved keyboard access and screen reader labels in the dashboard, translation editor, and settings.
* Grouped :ref:`management-interface` pages in a sidebar and kept navigation available when configuring site-wide add-ons and translation services.
* Keep :ref:`comment mentions <user-comments>` linked to the original account after a username change or account removal.
* Added claim names, parameter names, and recognized failure reasons to :doc:`authentication provider <admin/auth>` logs.
* Track :ref:`source issue reports <source-reviews>` with a persistent :ref:`check-source-issue` check across file formats.
* Added :ref:`account removal diagnostics <account-removal-diagnostics>` and former account lookup in the management interface.
* Cancel :setting:`automatic account removal <INACTIVE_ACCOUNT_EXPIRY>` when a user confirms a password reset.
* Raised the default :ref:`rate limits <rate-limit>` to 120 interactive translation service requests and 60 editor submissions per minute. Reduced the default submission lockout to 60 seconds.
* Refresh :ref:`support status <activate-support>` shortly after Celery Beat starts to report the deployed version.
* Improved :ref:`discovery presets <addon-weblate.discovery.discovery>` to group nested source files, suggest exclusions and include components without translations.
* Added confirmation before running destructive :ref:`repository maintenance <repository-maintenance>` actions.
* Improved :ref:`REST API <api>` list navigation performance with :ref:`cursor pagination <api-pagination>`.

.. rubric:: Security fixes

* Serialized component and category creation to prevent conflicting repository paths.
* Bound :ref:`automation <automation-workflows>` trigger approvals to the triggering text, including chained result scopes.
* Required :ref:`verified e-mail addresses <api-users>` when changing the primary address through the REST API.
* Bounded expanded translation memory text and import batch size for TMX files.
* Protected repository boundaries during Django gettext extraction, including when source directories are excluded.
* Hide private repository conflict alerts from notifications and dismissal, and suppress their external change events.
* Bounded nested key depth and list expansion in i18next, YAML, and TOML formats.
* Bounded Fluent HTML check work on repeated nested elements.
* Applied nested key limits to source strings used as identifiers in bilingual JSON files.
* Rejected HTTP responses with multiple content encodings before decoding.
* Protected approved strings when uploading an updated bilingual source file.
* Kept :ref:`translation propagation <translation-propagation>` from restricted components within the originating component.
* Bounded line wrapping work in multi-line :ref:`font checks <fonts>`.
* Bounded the cost of matching closing tags in the MDX quality check.
* Scoped user edit reverts to the project that currently owns the string.
* Limited nesting and grouping in search queries to bound parsing work.
* Shared one diff-rendering time budget across all forms of a translation.
* Enforced public-only billing plans when moving categories through the REST API.
* Applied repository validation deadlines to hostname resolution.
* Bounded replacement expansion in maximum length and line quality checks.
* Hid inaccessible repository names in linked component tooltips.
* Hide contributor names from shared background task logs while retaining actor attribution in history.
* Prevented combining :ref:`team administration <team-admins>` with a per-member language limit.
* Bounded ITS rule namespace and attribute processing during add-on validation.
* Keep history visibility and parent details aligned with current project and workspace access.
* Bounded :ref:`reused translation check <check-reused>` work on projects and workspaces with repeated strings.
* Bounded the cost of the :ref:`inconsistent translation check <check-inconsistent>` with custom source languages.
* Prevent moving restricted components into projects with public-only billing plans.
* Hide inaccessible project and component names from personal data exports.
* Disconnecting a sign-in identity now ends all other :ref:`browser sessions <active-sessions>`, including for accounts with a password.
* Require recent identity verification to view or generate recovery codes.
* Stopped bulk suggestion accept from confirming unrelated hidden usernames.
* Bounded component discovery matching work across paths, masks, and templates.
* Bound actual bytes extracted from project backups and uploaded Git ZIP archives.
* Block removal of languages used as component source or secondary settings to preserve team scope.
* Bound complete :ref:`IDML <idml>` and :ref:`OpenDocument <odf>` archive expansion during import and save.
* Stopped author filters in the change history from revealing whether a username exists without :ref:`profile access <privacy-configuration>`.

.. rubric:: Bug fixes

* Fixed :ref:`translation upload <upload>` progress appearing in unrelated browser tabs.
* Prevented adding a :ref:`glossary <glossary>` term that would be both untranslatable and forbidden in the same language, matching the :guilabel:`Tools` menu.
* Fixed :ref:`connecting a GitHub account <code-hosting-github-app-connect>` from an organization that has an installation of a deleted GitHub App.
* Restored the Libre hosting link when creating or importing a project with an existing subscription.
* Fixed account removal when :ref:`e-mail authentication is disabled <disable-email-auth>` and hid the password field for users without a password.
* Fixed :doc:`account removal <security/privacy-compliance>` leaving personal saved searches, profile preferences, two-factor registrations, and pending invitations behind.
* Fixed file downloads loading the entire response into memory when running under :ref:`ASGI <running-granian-asgi>`.
* Kept permitted :ref:`glossary` translations available when the source matches a forbidden alternative.
* Made :ref:`glossary <glossary>` terms imported from TBX entries that contain only the source language translatable in the other languages instead of read-only.

.. rubric:: Compatibility

* The REST API now queues repository operations, automatic translation, translation uploads and creation, and translation, component, and category deletion. Update clients to :ref:`follow task URLs <api-background-operations>` when receiving ``202 Accepted``.
* Removed the undocumented ``AUTH_RESTRICT_ADMINS`` setting for the :ref:`Django admin interface <admin-interface>`.
* Existing :ref:`flag lists <custom-checks>` with more than 1,024 unquoted commas and colons in total must be shortened before upgrading. The limit applies to each saved list separately, so combined inherited flags can exceed it.
* :ref:`REST API <api>` list responses no longer include ``count``. Paginated responses include ``next`` and ``previous``; follow those URLs as returned. See :ref:`api-pagination`.

.. rubric:: Upgrading

Weblate now ignores ``AUTH_RESTRICT_ADMINS``. Before upgrading, review the
listed accounts and remove the setting. All superusers will have full Django
admin model permissions. For users who only need selected administrative
permissions, revoke superuser status and grant the appropriate
:ref:`roles through teams <access-control>`.

With a single social authentication provider, the next sign-in can overwrite
a locally chosen username. Set :setting:`SOCIAL_AUTH_SYNC_USERNAME` to
``False`` before upgrading to preserve local usernames.

Source reports now preserve approval by default. To reopen reported strings,
enforce :ref:`check-source-issue`. The upgrade converts each assignment of the
:guilabel:`Source needs review` label into a check and a system comment.
Resolve the comment after reviewing the string. Update saved searches using
that label to use ``check:source_issue``.

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2027.1.0.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/175?closed=1>`__.

Weblate 2026.12.2
-----------------

*Released on December 11th 2026.*

.. rubric:: New features

* Added :ref:`openSUSE sign-in through SUSEID <opensuse-auth>` using OpenID Connect, with Docker configuration support.
* Restored :ref:`automatic workspace naming <workspace-name-managed>` on dashboards and in workspace selectors. Weblate uses the billing customer name, the name of the workspace's sole project if it is public, or the workspace UUID, in that order. Logs and stored references use the UUID to protect private project names.

.. rubric:: Improvements

* Listed conflicting files and collapsed Git output in :ref:`merge failure alerts <merge>`. The :ref:`repository changes diagnostic <alerts>` now appears after commits have been waiting to be pushed for at least three days.
* Sped up :ref:`file mask <component-filemask>` matching when many files sit next to language directories. Reduced regular expression worker launches when validating file masks, discovering components, and checking literal placeholders.
* Reduced database work in :ref:`translation history <translation-history>`, the :http:get:`translation changes API </api/translations/(string:project)/(string:component)/(string:language)/changes/>`, and the :http:get:`project changes API </api/projects/(string:project)/changes/>`, including when displaying component category paths.
* Reduced :ref:`quality check <checks>` lock contention during statistics refreshes.
* Reduced :ref:`Sentry span volume <sentry-integration>` while preserving editor trace coverage.

.. rubric:: Security fixes

* Required recent identity verification throughout the :ref:`Django admin <admin-interface>` and the requesting account's session to confirm an :ref:`added e-mail address <profile-account>`.
* Applied the sign-in :ref:`rate limit <rate-limit>` per client IP address on the administration sign-in form, including for signed-in users. Limited :setting:`password reuse checks <AUTH_PASSWORD_DAYS>` to 16 previous passwords and rate-limited confirmed password reset submissions.
* Preserved concurrent account deactivation and password changes during self-service profile updates. Ended sessions for inactive accounts, including those signed in through :doc:`LDAP <admin/auth>`.
* Cleared contact and commit addresses when removing an account and cleaned up addresses left on previously removed accounts. Recorded account activity independently of account expiry to protect active :ref:`workspace owners <workspace-billing>` from ownership handoff when the last project is removed.
* Generated URL-safe account names for translation-file upload authors, rejected :ref:`account names <profile-account>` that Git cannot use as commit authors, and kept generated private commit e-mail addresses valid for Turkish account names when using :setting:`PRIVATE_COMMIT_EMAIL_TEMPLATE`.
* Matched e-mail addresses to their owners when adding users to projects or teams and kept member controls bound to user names. Preserved :ref:`team <perm-check>` membership language limits when a language is removed from the project.
* Removed unintended anonymous membership in custom teams named Guests or Viewers during upgrade and setup. Bounded automatic team assignment rule matching during account creation.
* Required :ref:`profile access <privacy-configuration>` to filter projects by another user's watched or managed projects. Hid inaccessible linked components and repository-owner details from :ref:`repository browser <component-repoweb>` and profile editor links.
* Rejected unsupported :ref:`OIDC provider <oidc-provider>` grants before checking user passwords.
* Rechecked project settings permissions and workspace moves after concurrent changes. Prevented concurrent :ref:`category <category>` moves from creating a parent cycle.
* Required reviewer rights to edit or delete approved :ref:`source strings <source-reviews>` and glossary translations. Skipped strings changed since a :ref:`bulk edit <bulk-edit>` preview when applying text or state changes, and bounded literal replacement before allocating expanded text.
* Kept rejected :ref:`component repository settings <component-repo>` from changing an existing checkout's remote. Scoped cached commit details to the component repository. Rejected new chains of :ref:`repository links <component-links>` and blocked repository operations on existing chains.
* Pinned Git HTTPS connections to validated addresses across URL host normalization differences. Rejected SSH repository URLs when Git would connect to a different host or port than Weblate validated.
* Preserved trusted SSH host keys during automatic scans of repository and backup hosts, and rejected repository hostnames that could inject entries into shared SSH host-key trust.
* Stopped logging access tokens from HTTP(S) merge request fork remotes. Verified ownership of Bitbucket Data Center forks before :ref:`pushing translations <code-hosting-bitbucket-data-center-pull-requests>`.
* Applied a shared 60-second deadline to repository validation commands and SSH host-key scans. Limited VCS and extraction command output and terminated child processes on timeouts.
* Streamed :ref:`Git exporter <git-exporter>` responses incrementally under ASGI.
* Stopped :ref:`vcs-mercurial` from reading repository :file:`.hgignore` files that can include files outside the checkout.
* Bounded path validation for :ref:`downloads <download>` of deeply nested translation directories and omitted symlink files from directory archives. Refused to add languages at paths already occupied by templates or other files.
* Validated :ref:`Add new strings <upload-method>` upload keys against existing nested keys and limited repeated updates of the same string during translation-file uploads. Bounded URL redaction work in :ref:`upload <upload>` errors.
* Rejected sparse and deeply nested new keys before writing :ref:`nested JSON files <json>`. Limited list gaps and nesting depth when exporting those files.
* Updated all :ref:`screenshots <screenshots>` sharing a repository path during component updates and checked image formats and dimensions before decoding uploads. Avoided duplicate joins when filtering screenshots by assigned strings and limited automatic translation from screenshot assignments to the changed string.
* Limited :ref:`saved searches <saved-searches>` to 50 per account or project and bounded their import from user data and project backups. Applied the database search time limit to :guilabel:`has:glossary` queries and bounded comment and suggestion search work while preserving same-record matching.
* Preserved :ref:`translation memory <translation-memory>` belonging to other components when reusing an old project or category path. Reduced work during :doc:`translation-memory imports <admin/memory>` by reusing language lookups and reading each TMX entry's context once.
* Restricted component variant regular expression syntax and bounded matching in PostgreSQL.
* Bounded glossary match highlighting and tooltip output in the translation editor. Applied shared :ref:`template <markup>` work and time limits across source location links on a page or notification.
* Bounded HTML parsing in the :ref:`unsafe HTML check <check-safe-html>` and :ref:`its autofixer <autofix-html>`. Handled recursive reStructuredText in :ref:`syntax <check-rst-syntax>` and :ref:`reference <check-rst-references>` checks.
* Rejected empty Fluent patterns before running checks or writing translation files, and kept decoded surrogate escapes from breaking :ref:`Fluent inner HTML check <check-fluent-target-inner-html>` descriptions.
* Avoided duplicate checks on strings with many recorded changes and limited work displaying :ref:`suggestion <suggestions>` quality checks. Bounded translation growth from automatic fixups.
* Disabled hinting for :ref:`font checks <fonts>` and rejected fonts that require hinting when uploaded or rendered.
* Bounded YAML flow nesting in :ref:`automation workflows <automation-workflows>`.
* Limited the number and size of license files inspected during component creation.
* Preserved project-wide and site-wide :ref:`add-ons <addons>` when a component's handler fails. Limited :ref:`add-on activity log <addon-activity-logging>` page size and webhook response display work, and restricted outbound HTTP and webhook response decoding to common web charsets.
* Bounded POTFILES manifest size and entry length before resolving extraction paths. Rejected newline-containing paths in the Django gettext add-on and limited ``msgmerge`` run time and output when updating PO files from templates. Bounded LINGUAS updates on repositories with many obsolete entries.
* Preserved committed translation content and complete Git author identities when :ref:`squashing commits by author <addon-weblate.git.squash>`.
* Limited text expansion in the :ref:`pseudolocale add-on <addon-weblate.generate.pseudolocale>` before allocating generated strings.
* Bounded HTML parsing and selector evaluation in the :ref:`JavaScript localization CDN add-on <addon-weblate.cdn.cdnjs>`.
* Bounded styled Android string extraction during Kotlin SDK publication.

.. rubric:: Bug fixes

* Linked to :ref:`component settings <component>` when configuration errors block a rename or move. Handled regular expression worker failures when saving component settings and warned about incorrect Python helper configuration under :ref:`uWSGI <uwsgi>`.
* Recovered broken Git update worktrees and coordinated :ref:`repository recovery <repository-maintenance>` across workers using PostgreSQL. Extended :ref:`recovery <manage-vcs-reset-reapply>` to local checkouts with only Weblate's recreated Git metadata.
* Fixed :ref:`repository pulls <repository-maintenance>` that skipped translation updates in linked components.
* Allowed crawlers to fetch paginated sitemaps and static assets, and exempted Engage page visits from :ref:`bot protection <bot-protection>`.
* Increased the HTTP timeout for :ref:`project website <project-web>` and :ref:`repository browser <component-repoweb>` checks to ten seconds. Delayed timeout alerts until failures persist for three days.
* Recorded :ref:`string flag <additional-flags>` changes in history when adding a :ref:`glossary <glossary>` term extends the flags on an existing source string.
* Sorted language choices by their displayed names in :ref:`status widgets <promotion>` and other language lists.
* Preserved omitted boolean settings when :http:post:`copying a component through the API </api/projects/(string:project)/components/>` with form data.
* Continued sending :ref:`notifications` when a link contains control characters or one recipient's e-mail fails to render.
* Fixed false :ref:`Unsafe HTML warnings <check-safe-html>` for character references such as ``&copy;``.
* Fixed false placeholder findings in :ref:`AI quality evaluation <addon-weblate.ai.quality>` and clarified severity labels.
* Kept valid :ref:`IDML <idml>` edits committable when another edit contains malformed inline placeables.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.12.2.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/181?closed=1>`__.

Weblate 2026.12.1
-----------------

*Released on December 4th 2026.*

.. rubric:: Improvements

* Showed the last recorded activity and any :setting:`scheduled inactivity removal <INACTIVE_ACCOUNT_EXPIRY>` on user account pages for administrators.
* Added confirmation before deleting a :ref:`label <labels>`.
* Reduced database work for the project-wide :ref:`inconsistent <check-inconsistent>` batch check on large projects.

.. rubric:: Security fixes

* Removed implicit access to all projects, including private ones, from the built-in :ref:`Project creators team <default-teams>`.
* Applied :ref:`project blocks <block-user>` even when an earlier block had expired, and revoked team access granted through components and component lists in blocked projects.
* Prevented deletion of the last language in a :ref:`team member limit <manage-acl>` or pending invitation.
* Preserved team access restrictions when components were skipped during a :ref:`project backup <projectbackup>` restore, and restored votes to their original suggestions when suggestions had identical text.
* Required target-project management rights to list or change categories of :ref:`shared components <component-links>`, and hid inaccessible linked components in :ref:`repository maintenance <repository-maintenance>`.
* Hid :ref:`component lists <componentlists>` containing only restricted components from dashboards and settings, and hid names of deleted private projects from site-wide change listings and feeds.
* Hid inaccessible translations in duplicate file mask alerts and language removal confirmations.
* Hid inaccessible projects and components from Libre hosting checklists in alerts and :ref:`notifications`, and checked recipients' repository permissions before including links in parse-error notifications.
* Required :ref:`contributor identity access <confidential-collaboration>` to download monolingual base files and new translation templates through the REST API.
* Required source-string permission to change shared flags or explanations when adding a glossary term to one language.
* Preserved concurrent edits and read-only flags when editing a source string in a :ref:`monolingual component <bimono>`.
* Required recent verification to connect a social sign-in identity when an earlier provider verification had already been used. Rotated the session key after :ref:`second-factor <2fa>` confirmation so only the current session gains recent verification.
* Invalidated unfinished password resets after a later password change or account lock.
* Enforced :setting:`REQUIRE_LOGIN` on :doc:`user profile <user/profile>` contact and external link warning pages.
* Rejected oversized :ref:`OpenID Connect authorization <oidc-provider>` POST parameters before building redirect URLs.
* Checked repository-owner access before redirecting linked :ref:`Git exporter <git-exporter>` requests. Ignored GET and HEAD request bodies, limited fetch negotiation work, and terminated stalled Git backends.
* Restricted :ref:`webhook credential matching <hooks-target-matching>` to credentials in the URL authority.
* Required form submission before the :ref:`component creation wizard <adding-projects>` processes repository input.
* Bounded stale Git lock detection on remote errors containing long paths.
* Limited outbound HTTP requests to the first 16 validated DNS addresses per host.
* Limited :ref:`automation workflow <automation-workflows>` validation for oversized lists and invalid schema alternatives, and prevented workflow conditions from probing server paths through time zone arguments.
* Limited validation work for invalid resource maps in :ref:`Kotlin SDK build registration <kotlin-sdk-build-api>`.
* Limited the :http:post:`translation creation API </api/components/(string:project)/(string:component)/translations/>` to 100 source component references per request.
* Deduplicated requested languages in the :doc:`matrix view <user/translating>` to prevent repeated columns.
* Applied :setting:`TRANSLATION_MAX_UNITS` when parsing JSON and Flat XML translations, and capped the JSON export indentation :ref:`parameter <file_format_params>`.
* Escaped spreadsheet formulas in every source location in downloaded :ref:`CSV files <download>`.
* Rejected translated SubRip timing lines and preserved existing :ref:`subtitle files <subtitles>` when a save failed.
* Rejected invalid character references in :ref:`Fluent inner HTML checks <check-fluent-target-inner-html>` to keep stored suggestions from breaking the editor.
* Bounded AsciiDoc passthrough, cross-reference, and inline-anchor scans in checks and highlighting, and Java and C# placeholder matching on malformed strings, including in HTML attributes.
* Validated dotted ITS locating-rule filenames and required project ITS rules to be UTF-8. Ignored ``configure`` directories and unreadable files in :ref:`addon-weblate.gettext.configure`, and bounded repeated-wildcard source patterns in the :ref:`xgettext add-on <addon-weblate.gettext.xgettext>`.
* Scoped cached :ref:`LLM translation suggestions <llm-translation-context>` to the translation and its existing text. Used the :ref:`automatic translation add-on <addon-weblate.autotranslate.autotranslate>` identity for lookups to protect the change author's personal memory and private project translations.
* Limited the length and frequency of :ref:`translation memory searches <machine-translation>` in the editor, and bounded schema validation errors from :ref:`translation memory <translation-memory>` JSON imports.
* Limited repeated placeholder expansion in :ref:`machine translation <machine-translation>` results and bounded credential redaction work when storing provider errors.
* Removed remote URL credentials from CDN add-on alerts that predated diagnostic redaction.

.. rubric:: Bug fixes

* Prevented duplicate :ref:`notifications` from one-time subscriptions in a batch.
* Cleared repository divergence alerts when switching a component to :ref:`local files <vcs-local>`.
* Fixed a :ref:`Weblate upgrade <generic-upgrade-instructions>` failure caused by a missing slug constraint after upgrading from PostgreSQL 14 or earlier.
* Fixed :ref:`Bitbucket Cloud pull request creation <code-hosting-bitbucket-cloud-pull-requests>` for repositories using ``ssh.bitbucket.org``.
* Preserved the selected project when creating a component from a :ref:`connected GitHub repository <code-hosting-github-repositories>`.
* Fixed the :ref:`C format check <check-c-format>` reading ``%lld`` as ``%ll`` followed by ``d``.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

On installations that kept the default all-projects selection, the built-in
:ref:`Project creators team <default-teams>` now has an empty project selection.
Members retain project and workspace creation permissions, but project-level
roles assigned to this team no longer apply. Assign those roles through a
project-specific team and review previous team membership if your installation
has private projects. Customized project selections are preserved.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.12.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/180?closed=1>`__.

Weblate 2026.12
---------------

*Released on December 1st 2026.*

.. rubric:: New features

* Added :ref:`site-wide API tokens <site-api-tokens>` in the management interface for instance-level automation such as :http:get:`/api/metrics/` scraping. Unavailable on Hosted Weblate.
* Added optional automatic removal of inactive accounts with advance e-mail notices. Configure it with :setting:`INACTIVE_ACCOUNT_EXPIRY`.
* Added :ref:`ranked contributor lists <contributor-rankings>` for languages, workspaces, projects, categories, components, and translations.
* Added a :ref:`plain-text XLIFF download <download>` for editing markup in external translation tools.
* Added support for storing :ref:`screenshots <screenshot-storage>` and :ref:`fonts <font-storage>` in object storage such as Amazon S3 or Google Cloud Storage. Configure the backends in Docker with :envvar:`WEBLATE_MEDIA_STORAGE_BACKEND` and :envvar:`WEBLATE_FONTS_STORAGE_BACKEND`.
* Added :wladmin:`recovergit` to rebuild missing repository checkouts. In Docker, use :envvar:`WEBLATE_RECOVER_GIT` to run it on container startup.
* Added staged :ref:`libre-hosting-cleanup` on Hosted Weblate with advance notice and a 30-day trial.
* Added :ref:`background task tracking <api-background-operations>` for creating translations and deleting translations, components, and categories through the API.
* Added :ref:`GitHub App migration tools <code-hosting-github-app-migrate>` for site administrators, project administrators, and workspace owners. Connection and repository lists are paginated, and you can select components in the migration table and return to them after migration.

.. rubric:: Improvements

* Grouped :ref:`glossary Tools actions <glossary>` by language scope, prevented conflicting Untranslatable and Forbidden flag changes from the menu, and displayed untranslatable status separately from edit restrictions.
* Added labeled, touch-friendly actions to :ref:`translation editor <translating>` history, suggestions, automatic suggestions, and comments.
* Show the last translator and approver in the :ref:`translation editor <source-context>` and preserve the original search when merging a translation from the context panel.
* Highlighted :ref:`HTML tags <check-safe-html>` in the translation editor so translators can insert complete tags and edit their attribute values. Added XML tag highlighting for :ref:`ICU MessageFormat <check-icu-message-format>` strings with XML support enabled.
* Improved performance for long strings in the :ref:`translation editor <translating>` by grouping indentation markers and editing long translations as plain text.
* Labeled suggestion counts on wider screens in :ref:`zen-mode`.
* Prioritized :ref:`screenshots <add-existing-screenshot>` whose recognized text matches the current source string. New uploads have five minutes to be assigned to strings before an unused screenshot alert appears.
* Marked locked components in :ref:`translation-history` and linked new category rename and move events to their category. Repository details now show :ref:`linked components <internal-urls>`.
* Redesigned the :ref:`translation checklist <strings-to-check>` as responsive cards with string counts and actions next to each filter. Grouped :ref:`quick downloads <download>` into cards with format links and string, word, and character counts.
* Listed :ref:`saved-searches` first in search filters, truncated long saved queries, and highlighted individual search terms in matched fields when :ref:`searching for strings <search-strings>`.
* Added an option to sort languages by translation percentage in language bar chart widgets.
* Showed inclusive ranges and representative counts in :ref:`plural form examples <plurals>`.
* Stored :ref:`format-line-number` for supported formats and used it for repository links and :guilabel:`Nearby strings` when available.
* Extracted more human-readable attributes from :ref:`HTML files <html>`, including ARIA labels and custom attributes marked with ``data-translate-attribute``.
* Preserved distinct translations for repeated text in :ref:`Markdown <markdown>`, :ref:`MDX <mdx>`, :ref:`AsciiDoc <asciidoc>`, and :ref:`text files <txt>`. When :ref:`translating Markdown front matter values <markdown-frontmatter-values>`, preserved heading translations that match the source and used older heading keys as a fallback.
* Raised the shared limit for translation strings, CSV and XLSX rows, and translation-memory entries to 200,000. Configure it with :setting:`TRANSLATION_MAX_UNITS`. :ref:`XLSX translation headers <xlsx>` are limited to the first 64 columns to bound processing of sparse worksheets.
* Recognized named placeholders in the :ref:`C# format check <check-c-sharp-format>`, including member access, alignment, and format specifiers. Doubled braces are treated as escapes.
* Showed per-string write errors as a persistent :ref:`quality check <check-save-failed>`. Failed pending edits retry at most once per week, and only the first failure is recorded in history.
* Batched propagated :ref:`quality checks <checks>` during user edit reverts, :ref:`bulk search and replace <bulk-edit>`, :ref:`translation uploads <upload>`, :ref:`enforced check updates <enforcing-checks>`, and the :ref:`prefill <addon-weblate.generate.prefill>`, :ref:`fill read-only <addon-weblate.generate.fill_read_only>`, and :ref:`pseudolocale <addon-weblate.generate.pseudolocale>` add-ons. Batched shared statistics updates after refreshing propagated checks and when reverting edits.
* Sped up :ref:`quality checks <checks>` by skipping format and markup extraction when strings lack relevant syntax. Translation imports acquire locks for :ref:`inconsistent <check-inconsistent>` and :ref:`reused translation checks <check-reused>` once per file. :ref:`workspace-propagation-scope` also reduces check contention and component settings update time.
* Reduced database work for project language :ref:`statistics <stats>`. Batched daily statistics to reduce queries and memory use on large sites with cached statistics.
* Reduced database load when polling :ref:`background tasks <api-tasks>` spanning many components.
* Sped up project and component overviews when checking :ref:`translation upload <upload>` availability.
* Scored exact source matches in :ref:`translation memory <translation-memory>` at 100%. Matches that also share the context are preferred and labeled as context matches.
* Sped up :ref:`Weblate translation suggestions <mt-weblate>` by fetching ranked candidates in batches, reusing exact-match scores, and skipping word similarity when eligible multivalue translations contain no translated strings.
* Showed supported features in the :ref:`translation service lists <machine-translation-setup>` and failure reasons in :ref:`AI quality evaluation <addon-weblate.ai.quality>` and its :ref:`automation action <automation-action-weblate.ai_quality>`.
* Passed source-file developer comments to :ref:`LLM-based machine translation <llm-translation-context>` and enabled Anthropic prompt caching to reduce the cost of repeated system prompts.
* The :ref:`addon-weblate.gettext.django` add-on can exclude source directories from POT generation. The :ref:`addon-weblate.gettext.msgmerge` add-on refreshes the ``Language-Team`` header with the current translation URL when the ``po_set_language_team`` :ref:`file format parameter <file_format_params>` is enabled.
* Improved :ref:`merge conflict guidance <merge>` in component diagnostics and documented pull request recovery. Other :ref:`diagnostics <alerts>` now link to SSH key replacement guidance for expired Azure DevOps keys and show commit counts, occurrence totals, file-format evidence, and the last translation change where available.
* Enabled connecting an :ref:`existing GitHub App installation to another workspace <code-hosting-github-app-connect>`.
* Preserved automated translation authors, allowed inheriting regional plural rules, and let importers skip duplicate target translations and their Weblate data while keeping archived repository files when :ref:`restoring a project backup <projectbackup>`.
* Warned before and after :ref:`restoring a project backup <projectbackup>` when a public-only billing plan makes the project public.
* Refreshed verified secondary e-mail addresses at sign-in for :ref:`Gitea, Forgejo, and Codeberg <gitea_auth>`. Failed sign-ins log the backend, failure stage, and available diagnostics.
* Preserved internationalized recipient domains and special characters in the subjects of e-mail :ref:`notifications`.
* Verified new :ref:`discover-weblate` listings over HTTPS.
* Upgraded the :ref:`Sentry integration <sentry-integration>` to Python SDK 3 with streamed spans, trace-linked profiling, and reduced sampling for routine requests and statistics updates. :setting:`SENTRY_MONITOR_BEAT_TASKS` now monitors the Celery heartbeat by default, with payment jobs also monitored on Hosted Weblate.
* Moved distributed locking to :ref:`PostgreSQL <database-setup>` and enabled concurrent repository reads for downloads, component copies, Kotlin SDK extraction, project backups, and Git status checks.
* Added :envvar:`WEBLATE_SECRET_KEY` support to configure Docker's Django secret key directly or from a mounted secret file.
* Honored ``no_proxy`` for outbound requests and Git operations using the :ref:`HTTP proxy <http-proxy>`.
* Expanded the :doc:`Kubernetes installation guide </admin/install/kubernetes>`.

.. rubric:: Security fixes

* Confined stale repository cleanup to managed checkouts and skipped symlinked directories (:ghsa:`hfw4-5gf8-xhq2`). Prevented API storage moves and checkout recovery from using stale paths (:ghsa:`g979-5j2x-vw8f`).
* Rejected repository paths with unresolved symlinks (:ghsa:`mxcg-c35c-9f88`) and component checkout paths that traverse symlinks in VCS storage (:ghsa:`2cqx-hmjg-rqrp`).
* Disabled automatically loaded extensions in managed :ref:`Mercurial repositories <vcs-mercurial>` (:ghsa:`j4r4-5469-xp94`). Prevented Mercurial from reusing leftover Git checkouts and cleaned up remote checkouts after failed API validation (:ghsa:`h9jh-rrm8-4r5g`).
* Prevented internal URLs from reaching local files through Mercurial (:ghsa:`vfh8-59j4-ffqw`), branch names and remote URL fragments from evaluating revsets that contact arbitrary servers (:ghsa:`3mh2-r2mm-qfw2`), and file names from being interpreted as file patterns (:ghsa:`3p2m-2m88-7v36`).
* Restricted :ref:`Git exporter <git-exporter>` requests to the managed Git repository and supported HTTP endpoints (:ghsa:`x9pv-6fm2-qx44`) and limited the size of decompressed fetch requests (:ghsa:`5x67-f429-vv38`).
* Prevented :ref:`Django gettext extraction <addon-weblate.gettext.django>` from importing repository Python modules (:ghsa:`25g2-h7vx-hf2j`) and disabled repository-controlled reStructuredText parser imports during Sphinx extraction and checks (:ghsa:`q2qw-67p8-jww4`).
* Kept the repository locked while the :ref:`statistics generator <addon-weblate.generate.generate>` writes files during installation (:ghsa:`cvx5-6w2v-q89q`). Protected translation file operations, :ref:`downloads <download>`, and :ref:`JavaScript localization CDN <addon-weblate.cdn.cdnjs>` extraction against races with repository updates.
* Confined publication by the :ref:`translation files CDN <addon-weblate.cdn.files>` to safe output names and treated App Store template directory names literally (:ghsa:`rhmr-3gp7-qwpw`). Excluded symlinked files and directories from publication.
* Validated App Store metadata destinations before saving or deleting files through symlinked directories (:ghsa:`2qwr-8wpq-2wj4`).
* Prevented component creation from writing translation templates outside the repository (:ghsa:`w87r-4g6w-x737`). Revalidated converter templates under the repository lock before adding languages or saving translations (:ghsa:`h758-37x9-44x6`).
* Prevented component API requests from switching between incompatible VCS backends or creating integration-managed components outside their provider import flow (:ghsa:`968f-wjxv-ccv4`).
* Confined code-host API requests to the repository named in the component URL (:ghsa:`75m7-cqq4-3f28`).
* Prevented Gerrit pushes from reading symlinked review configuration outside the checkout or sending credentials to repository-selected hosts (:ghsa:`hv6g-cghq-4hq5`).
* Prevented untrusted PO headers from changing the :ref:`merge driver <vcs>` fallback command when gettext tools are unavailable.
* Enforced GitHub App repository and push settings when :ref:`restoring a project backup <projectbackup>`.
* Removed the Workflows permission from :ref:`new GitHub App registrations <code-hosting-github-app-register>`. Applied :setting:`VCS_RESTRICT_PRIVATE` and trusted-host exemptions to GitHub App registration and OAuth exchanges and API requests, including redirects and pagination.
* Restricted :ref:`webhook matching <hooks-target-matching>` to repository owners so generic deliveries cannot trigger GitHub App updates through linked components. Fixed a regular expression denial of service in :ref:`Azure Repos webhooks <code-hosting-azure-repos-notifications>` (:ghsa:`2p43-6vfx-pq6w`).
* Removed credentials from automatically generated Azure DevOps browser links (:ghsa:`2w5j-5wvq-5jv2`) and redacted them in Libre hosting checklists and component alerts (:ghsa:`cw43-h3r8-2jvx`). New local component copies omit source repository credentials.
* Removed internal paths and raw command output from gettext and script :ref:`add-on alerts <alerts>`. Redacted remote source URLs in new and existing :ref:`JavaScript localization CDN <addon-weblate.cdn.cdnjs>` alerts and activity logs.
* Redacted machine translation API keys, GitHub App credentials, authentication headers, and credentials in URLs from :ref:`Sentry error reports <collecting-errors>` and performance traces.
* Stopped logging password reset links, activation links, and invitation tokens in account notification messages (:ghsa:`mg6c-fp92-jqwr`).
* Restricted Google Cloud Translation service-account token exchanges to Google's OAuth endpoint (:ghsa:`xx65-rc27-664c`).
* Required :ref:`recent identity verification <sensitive-action-verification>` to view SSH private keys or Borg passphrases, download project backups, manage GitHub App credentials, view or change translation service configurations, change exclusions, or change protected integration and access settings. Supported browser forms resume after verification.
* Bound e-mail verification codes to their issuing flow and based :ref:`authentication flow expiry <authentication-storage-cleanup>` on the original pause time. Password confirmation for adding a sign-in identity is bound to the account and identity it authorized.
* Enforced :setting:`AUTH_LOCK_ATTEMPTS` for concurrent password and :ref:`two-factor <2fa>` sign-ins.
* Required e-mail confirmation when adding an address or resetting a password for an account without a primary e-mail (:ghsa:`3jgm-jv66-g8m7`).
* Rechecked changed primary e-mail addresses from sign-in providers that require Weblate validation. Provider-reported secondary addresses still require confirmation in Weblate. Stale OAuth recovery addresses are revoked, and the :ref:`account e-mail <user-profile>` is reconciled when its last verification is removed.
* Prevented bot accounts from editing themselves and protected the generated identities of :ref:`project API tokens <project-api>`.
* Required management permission on the current project to rename a component, change its path or URL through the API, or :ref:`move it to another project <component-project>`. Prevented :ref:`case-insensitive slug conflicts <component-slug>` from blocking repository cleanup.
* Applied the destination project's :ref:`access controls <access-control>` to component history after a move and filtered site-wide change listings and feeds by workspace visibility.
* Preserved :ref:`team access restrictions <perm-check>` when deleting a component or the last component list assigned to a team.
* Required per-language add and review permissions when :http:post:`adding a translated source string </api/translations/(string:project)/(string:component)/(string:language)/units/>`. Source glossary terms leave other languages untranslated.
* Required the site-wide ``language.add`` permission to :http:post:`create a language through the REST API </api/languages/>`.
* Checked :ref:`translation memory deletion permissions <api-memory>` on the primary database to protect restricted entries when replicas lag.
* Required access to the repository owner when copying a linked component through the API or assigning a path to a :ref:`repository-linked screenshot <screenshots>`.
* Prevented disclosure of private user fields in :ref:`REST API <api>` forms and of inaccessible workspace UUIDs in project create and update requests. Kept backend errors out of :ref:`task status results <api-tasks>` when cached metadata disappears during a request.
* Escaped template syntax in notification settings help built from project and component names (:ghsa:`87j6-xrwj-hjgg`) and rendered form descriptions, workflow hints, and search controls from fixed templates.
* Switched :ref:`comment Markdown rendering <user-comments>` to markdown-it-py. Raw HTML appears as text, and links and images with disallowed destinations show only their labels. Bounded mention matching and link expansion, and limited automatic mentions to :ref:`profiles visible to the viewer <privacy-configuration>`.
* Bounded markup matching in suggestions and translation history (:ghsa:`c4fm-5gmg-5hh4`) and reference and literal highlighting for Fluent strings (:ghsa:`v6xp-fpm3-94gw`).
* Limited reStructuredText checks to bounded snippets and skipped punctuation autofix on oversized inputs (:ghsa:`99rv-fcxp-896g`). Skipped syntax highlighting for inputs that could stall the reStructuredText lexer (:ghsa:`64qp-c38c-f332`).
* Limited nesting in API component paths (:ghsa:`m2gg-9w64-rr42`), expansion of nested change-history queries (:ghsa:`69f2-q489-x2r9`), and database execution time for :ref:`search regular expressions <search-strings>` (:ghsa:`9rcj-39q5-pw5w`).
* Checked unit flag and category creation permissions before validating submitted regular expressions. Bounded compilation of regular expression flags from users and repositories in an isolated worker.
* Limited the number of in-memory objects created when :ref:`importing project backups <projectbackup>`.

.. rubric:: Bug fixes

* Included primary e-mail addresses when :ref:`searching for users <search-users>` in the management interface.
* Fixed a false review-state conflict when saving your own edit again after using the browser's Back button in the translation editor.
* Generated valid Android resource directories for Valencian using the BCP 47 ``b+ca+valencia`` qualifier.
* Showed template validation errors when :ref:`creating a component <adding-projects>`. Invalid configured :ref:`templates <markup>` preserve editor access and report failed repository and add-on operations.
* Restored Git-tracked executable bits and empty submodule directories when importing a :ref:`project backup <projectbackup>`.
* Isolated Git merges and rebases in temporary worktrees so conflicts leave the live checkout available for :ref:`repository operations <repository-maintenance>`. Reservations from terminated workers clear within minutes.
* Retried initial repository clones and Git default branch detection after :ref:`adding a first-seen SSH host key <verify-ssh>`. Repository updates that fail with temporary errors now retry with increasing delays without waiting for the next daily :setting:`AUTO_UPDATE` slot.
* Reported invalid SMTP recipient addresses in :setting:`ADMINS` during :ref:`deployment checks <production-admins>`.
* Removed the separate upload rate limit for :http:post:`REST translation uploads </api/translations/(string:project)/(string:component)/(string:language)/file/>`.
* Accepted quality check aliases in :ref:`flag settings <custom-checks>` and made them searchable in the flag editor.
* Limited repository automation :ref:`alerts <alerts>` to components that own a remote repository and skipped screenshot coverage guidance for glossaries. :ref:`Repository browser <component-repoweb>` and :ref:`project website <project-web>` alerts for HTTP 5xx responses appear after three days of failures.
* Applied changes to :setting:`VCS_ALLOW_SCHEMES`, :setting:`DEFAULT_COMMITER_NAME`, and :setting:`DEFAULT_COMMITER_EMAIL` to existing repositories after restarting Weblate.
* Applied :ref:`enforced checks <enforcing-checks>` when changing a string's state through :ref:`bulk editing <bulk-edit>`.
* Preserved draft edits and explained how to save them when submitting a :ref:`suggestion <suggestions>` with changes to a glossary explanation.
* Preserved the :ref:`category hierarchy <category>` on project and category language overviews.
* Fixed :ref:`connecting GitHub App installations <code-hosting-github-app-connect>` after repository access updates or a rejected authorization code.

* Preserved source strings backed by a file when :ref:`removing their last translation <component-manage_units>`.
* Enabled adding languages from the project language list in :ref:`glossary-only projects <glossary-language-sync>` and preserved local repositories when glossary synchronization and component setup run concurrently on shared storage.
* Fixed :ref:`AI translation suggestions <machine-translation>` when a provider omits the outer JSON array for a single translation.
* Fixed delayed database cursor cleanup in :ref:`inconsistent <check-inconsistent>` and :ref:`reused translation checks <check-reused>` with custom source languages.
* Preserved punctuation and complete messages in :ref:`project sharing <project-public_sharing>` links.
* Marked strings listed as ``### Missing:`` placeholders in :ref:`XWiki formats <xwiki-formats>` as untranslated instead of reusing the source value from the comment.
* Fixed the automatic color theme on page load and when the system theme changes while a page is open.
* Stopped the :ref:`check-rst-syntax` check from reporting errors already present in the source string, such as a trailing ``::`` whose literal block is outside the extracted message.

.. rubric:: Compatibility

* Removed the browsable :ref:`REST API <api>` renderer and its HTML forms. Browse the API documentation at ``/api/docs/``.
* Restricted :ref:`configurable templates <markup>` to documented operations with parsing, allocation, and cumulative work limits.

.. rubric:: Upcoming compatibility changes in 2027.1

* Update API clients to :ref:`request background processing and follow task URLs <api-background-operations>` for repository operations, automatic translation, uploads, translation creation, and translation, component, and category deletion.
* Review API list consumers for :ref:`cursor pagination <api-pagination>`. Handle an absent ``count`` and follow ``next`` and ``previous`` URLs as returned, without depending on their structure.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. setting:: AUTH_TOKEN_VALID

In native installations, rename ``AUTH_TOKEN_VALID`` in :file:`settings.py`
to :setting:`SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD`. The old setting
is ignored. The default remains two days. In Docker,
:envvar:`WEBLATE_SOCIAL_AUTH_EMAIL_VALIDATION_EXPIRED_THRESHOLD` takes precedence
over ``WEBLATE_AUTH_TOKEN_VALID`` when both are set. E-mailed confirmation
links can expire sooner if the
:ref:`paused authentication flow <authentication-storage-cleanup>` expires first.

If your database server runs PostgreSQL 14 or earlier, upgrade it to
:ref:`PostgreSQL 15 or later <database-setup>` before upgrading Weblate.
For Docker deployments, see :ref:`docker-postgres-upgrade`.

The upgrade checks for :ref:`project <project-slug>` and
:ref:`component <component-slug>` slugs that differ only in case. If the
migration lists conflicts, rename the listed projects or components through
Weblate on the previous release, then retry the upgrade.

If you copied or customized ``SOCIAL_AUTH_PIPELINE`` in :file:`settings.py`, move
``weblate.accounts.pipeline.handle_invite`` immediately after
``weblate.accounts.pipeline.store_email``. Remove its previous occurrence;
do not add a second invitation-handling step. E-mail verification must be
synchronized before invitations are matched to an account. The default Docker
configuration already uses the new order.

If you use terms confirmation, place ``weblate.legal.pipeline.tos_confirm``
immediately after ``handle_invite`` and before
``social_core.pipeline.user.sync_groups``. Update
any insertion code that previously placed it immediately after ``second_factor``;
see :doc:`admin/optionals`.

In-progress sign-in, e-mail verification, and password recovery flows must be
restarted after upgrading or changing the authentication pipeline. Their saved
step positions cannot safely be resumed against a different pipeline order.
If a confirmation link issued before upgrading fails, request a fresh link.
Existing authenticated sessions remain valid.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.12.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/177?closed=1>`__.

Weblate 2026.11.2
-----------------

*Released on November 12th 2026.*

.. rubric:: New features

* Added :setting:`DEFAULT_WORKSPACE_TM` to configure default workspace translation memory usage and contribution for projects.

.. rubric:: Improvements

* Improved database query performance for category :ref:`statistics <stats>`.
* Shortened oversized exception chains in :ref:`Sentry error reports <collecting-errors>` to avoid losing reports to payload limits.
* Reduced database workspace used by :ref:`automatic translation <machine-translation>` searches across ordinary and custom source languages.
* Included category paths in search results, diagnostics, notification navigation, GitHub App migration lists, gettext template headers, and default :ref:`component templates <markup>`.
* Improved peer lookup performance for :ref:`translation propagation <component-allow_translation_propagation>` and related consistency checks.
* Aligned queued :doc:`repository maintenance <admin/continuous>` with background-work authorization: later permission changes or account deactivation do not cancel accepted operations.
* Bounded :ref:`Weblate Client project configuration discovery <wlc-config>` by repository and POSIX permission boundaries, and added explicit project-file selection and configuration-free invocation.
* Extended the :ref:`development container <devcontainer>` with documentation, frontend, and OCR tooling, and isolated upgrade verification.
* Updated the :doc:`security reporting policy <security/issues>` to handle low and medium severity issues publicly on GitHub and reserve private handling and security advisories for high and critical severity vulnerabilities.
* Avoided unnecessary file edits when changing :ref:`custom source languages <workflow-source-language>` and credited required writes to the initiating user.
* Clarified e-mail addition, confirmation steps, and registration breadcrumbs in :ref:`account settings <user-profile>`.
* Processed browser :ref:`translation uploads <upload>` in the background and added an optional ``background`` mode to the :doc:`REST API <api>`.

.. rubric:: Security fixes

* Validated new and renamed :ref:`translation keys <edit-source>` against the file format, dialect, and encoding before queuing changes (:ghsa:`946j-ggg5-f8jh`).
* Cleared invalid GitHub App push settings and prevented installation credentials from being used for another host (:ghsa:`rg57-5c8r-3p43`).
* Used stable subjects for :ref:`Keycloak authentication <keycloak_auth>` in Docker, protecting new and migrated associations from e-mail reassignment (:ghsa:`r9x5-r4m9-jv4v`).
* Revoked :ref:`project-scoped tokens <project-api>` during project deletion regardless of display name, prevented automatic workspace ownership grants to bots, and repaired existing token scope violations (:ghsa:`4qxm-fh53-rj5g`).
* Escaped rendered plain-text templates when displaying repository browser links in HTML (:ghsa:`655x-rwmw-vcv8`).
* Enforced :setting:`REQUIRE_LOGIN` for Git repository exports, including anonymous clones (:ghsa:`vhp4-8r2v-8q7w`).
* Limited repository URLs in webhook deliveries to prevent excessive matching work (:ghsa:`m92w-33gf-q3mj`).
* Invalidated pending :ref:`e-mail additions <user-profile>` when the account password changes.
* Prevented bypassing confirmation and password-reset form checks through direct e-mail authentication completion requests.
* Preserved previous IP login failures after a successful sign-in to prevent rate-limit bypasses.
* Required recent credential verification for browser changes to :ref:`restricted component access <component-restricted>`, form-encoded project API updates, and access settings in the Django admin.
* Required invitation acceptance for other users' restored :ref:`project backup <projectbackup>` memberships and authorship when importing without superuser privileges.
* Applied project blocks and :ref:`enforced two-factor authentication <project-enforced_2fa>` to component creation and move targets, including GitHub App imports.
* Enforced team language selection when creating translations and required project authority for language workflow settings.
* Enforced source-language permissions for bulk source metadata and source check dismissals, component permissions for propagated dismissals, and terminology permissions across glossary flag edits and uploads.
* Restricted project-wide component locking to components the actor may manage and prevented removal of translations from locked components, including project and category language removal.
* Prevented merge and revert actions from copying read-only state, and kept votes on read-only strings from accepting suggestions automatically. Clarified :ref:`suggestion autoaccept behavior <component-suggestion_autoaccept>` for approved translations.
* Enforced add-on compatibility checks for project installations through the API.
* Enforced public-only billing plans on :ref:`project moves <workspace-project-creation>` and warned when :ref:`backup restores <projectbackup>` make restricted components public.
* Disabled :ref:`Mercurial subrepositories <vcs-mercurial>`, removed nested repository metadata from managed Mercurial checkouts and project backups, and enforced backend URL restrictions when validating backups.
* Applied :setting:`VCS_RESTRICT_PRIVATE` to hosting API requests, including redirects and pagination URLs.
* Rejected unsafe fork remote names from merge-request repository credentials before running Git commands.
* Concealed linked repository details in HTML when the source component is inaccessible or its repository location is not viewable. See :doc:`admin/access`.
* Made missing and inaccessible :ref:`repository links <internal-urls>` return the same validation error without exposing hidden repository settings.
* Hid inaccessible component names from deletion history and concealed repository conflict warnings, history signals, and counts when no conflicting component is visible to the viewer. See :ref:`diagnostics-overviews`.
* Concealed invitation e-mail addresses and prevented account e-mail discovery through self-service API updates, public history, and project filters.
* Recorded administrative team changes in a :ref:`restricted audit log <team-audit>` and concealed sensitive membership history from public viewers.
* Required contributor attribution permission before linking commit authors to Weblate accounts. Clarified repository permissions for :ref:`confidential collaboration <privacy-confidential-setup>`.
* Limited user activity searches to visible :ref:`translation history <translation-history>`.
* Excluded components shared from other projects from category :ref:`contributor stats <stats>` reports.
* Added :setting:`TRANSLATION_MAX_SIZE` to limit translation file size before parsing and limited each file to 100,000 content strings before synchronization or import.
* Limited :ref:`CSV files <csv>` to 100,000 data rows while parsing, including automatically detected CSV input, and bounded :ref:`XLSX archive expansion and conversion <xlsx>` before loading shared strings or writing oversized CSV rows.
* Required login for :ref:`translation uploads <upload>`, bounded suggestion uploads and unmatched-string diagnostics, and added a shared browser/API upload rate limit.
* Bounded :doc:`translation-memory imports <admin/memory>` by file size and entry count, batched database writes, and shared the translation-upload rate limit.
* Enforced text length limits for translation and source string edits and newly added strings, including :ref:`file uploads <upload-string-length>` and the API.
* Kept malformed :ref:`DTD files <dtd>` intact during saves, reported source-edit validation failures cleanly, and removed control characters from base-file edits before writing translation files.
* Prevented concurrent language creation from breaking Apple XLIFF and Stringsdict plural handling and repaired existing duplicate plural definitions.
* Bounded built-in :doc:`format checks and highlighting <user/checks>` with matching timeouts and made whitespace fixups linear on long input.
* Bounded :ref:`component file-mask scans <component-filemask>` and prevented cyclic directory-symlink traversal.
* Bounded :ref:`font check <fonts>` measurement, replacement expansion, and preview rendering.
* Limited interactive machine-translation request frequency and concurrent requests per service installation.
* Limited decoded :ref:`HTTP response bodies <outbound-http-limits>` before buffering and applied existing timeouts across redirects and complete downloads, with caller-specific limits for translation services, assets, OCR data, and VCS APIs.
* Limited text shown in :ref:`translation history <translation-history>` lists and added a full change view for long entries.
* Bounded :ref:`text template <markup>` source, loops, intermediate values, output, and helper resource usage during validation and execution.

.. rubric:: Bug fixes

* Fixed :ref:`project backup <projectbackup>` imports when plural rules with a separate zero form do not yet exist on the target server.
* Fixed missing plural forms in :ref:`automatic translation <machine-translation>` by comparing plural rules over shared example counts instead of capped display examples.
* Respected custom XML names when creating new translations for :ref:`flatxml` without a template.
* Improved :ref:`Fedora Messaging <addon-weblate.fedora_messaging.publish>` delivery with automatic stale-connection recovery and separate connection and publish timeouts per attempt.
* Fixed browser Content Security Policy blocking identity confirmation using an external :doc:`authentication provider <admin/auth>`.
* Restored inline terms on :ref:`legal` confirmation when no external terms URL is configured.
* Restored pending translation writes for :ref:`text files <txt>` and other database-backed formats, PHP, and XWiki, and made output of translations needing editing consistent with cleanup rebuilds.
* Generated valid resource names for incompatible keys when :doc:`exporting Android translations <user/files>`.
* Fixed concurrent initialization and language creation in local :ref:`glossary` repositories.
* Escaped multiline keys when :doc:`exporting iOS strings translations <user/files>`.
* Limited repository add-on installation to repository-owning components and showed inherited add-ons on linked components.
* Preserved approvals during concurrent translation edits, suggestion acceptance, merges, and reverts, and preserved text and approvals when dismissing automatically translated status.
* Rechecked :ref:`billing <billing>` status when creating components through the API or web wizard.
* Fixed the Matplotlib font rendering check to run without accessing the :ref:`cache <production-cache>`.
* Required contributor agreement acceptance before creating a translation file.
* Preserved independently retained :doc:`translation-memory scopes <admin/memory>` during concurrent scope deletion.
* Used the :ref:`custom source language <workflow-source-language>` text for ``unit.source`` in the :ref:`Automation execution context <automation-execution-context>`.

.. rubric:: Compatibility

* Changed the Docker :envvar:`WEBLATE_SOCIAL_AUTH_KEYCLOAK_ID_KEY` default from ``email`` to ``sub``. When the identifier is unset, existing associations migrate on login, including those without saved subjects; historical identifier reassignment remains a risk until migration. See the :ref:`Keycloak upgrade guidance <keycloak_auth>` for backfill requirements and how to require subject evidence. Explicit identifier overrides remain supported.
* Translation files are now subject to a pre-parse byte limit and a 100,000-content-string limit. See :setting:`TRANSLATION_MAX_SIZE`.
* The temporary ``background`` API option and synchronous translation upload processing will be removed in 2027.1. Switch clients to background processing before upgrading; see :doc:`api`.
* Clarified the :ref:`RESP3 datastore requirement <production-cache>` introduced in Weblate 2026.11.1, including errors from incompatible Redis servers or proxies.
* :ref:`Automation <automation-workflows>` conditions using ``unit.source`` now evaluate the custom source text, or an empty string when unavailable. Review workflows relying on canonical source text.

.. rubric:: Upgrading

* Pending e-mail additions started before this upgrade retain their existing validity and expiry behavior.

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.11.2.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/179?closed=1>`__.

Weblate 2026.11.1
-----------------

*Released on November 5th 2026.*

.. rubric:: New features

* Added :ref:`account security findings <account-security-findings>` with CSV leaked-password validation, persistent reports, and bulk password resets or dismissal.
* Added an upgrade check for legacy lookalike verified e-mail identities, with administrator cleanup in :ref:`account security findings <account-security-findings>`.
* Added authenticated :http:get:`/api/activity/` for daily activity and recently active projects.

.. rubric:: Improvements

* Improved user profiles and :doc:`administration <admin/admin>` on large installations by loading team choices on demand and using search for large admin relations.
* Reduced database queries when :ref:`committing pending translations <lazy-commit>`.
* Improved performance of :doc:`user profiles <user/profile>`, contribution lists, and author-filtered changes on large installations.
* Added XML :ref:`file format parameters <file_format_params>` for UTF-8 byte order marks, declaration encoding case, and final newlines.
* Clarified verification and account recovery guidance when adding an e-mail address in :ref:`account settings <user-profile>`.
* :ref:`Automation <automation-workflows>` condition groups and branching actions can now be edited in the visual editor.
* Removed per-event DNS lookups when reusing :ref:`fedora-messaging` publisher connections.

.. rubric:: Security fixes

* Require acceptance of invitations from :ref:`automatic team assignments <autoteam>` to project and workspace teams, including rules restored from project backups.
* Bound file-mask matching during component validation and repository updates to prevent crafted masks from exhausting workers.
* Restrict :ref:`font uploads <fonts>` to TrueType and OpenType content.
* Require review permission to replace translation or :ref:`glossary` files when reviews are enabled.
* Prevented :ref:`blocked project administrators <block-user>` from gaining workspace ownership when the last billed project is removed, and restricted new blocks and direct administrative grants that would combine those states.
* Require recent credential verification for browser changes to access rights, user accounts, and project visibility; use a password or linked sign-in provider when two-factor authentication is absent. See :ref:`2fa`.
* Prevented a removed invitation from granting access, including site-wide superuser status, when it was being accepted at the same time (:ghsa:`r6wp-8gf8-82fx`).
* Prevented excessive CPU and memory use and failed saves in the :ref:`Fluent checks <check-fluent-references>` caused by strings with many variants or deep nesting. Strings exceeding the limits now fail the check.

.. rubric:: Bug fixes

* Prevent overlapping :ref:`automatic translation <auto-translation>` operations for the same component and language.
* Use :ref:`atomic file replacement <atomic-repository-writes>` when creating translation files and updating supporting files in add-ons.
* Reduced memory use when building ZIP :ref:`downloads <download>` by storing completed archives in temporary files.
* Fixed lock contention when updating :ref:`inconsistent <check-inconsistent>` and :ref:`reused translation checks <check-reused>` concurrently.
* Preserve plural forms when :ref:`uploading translations as suggestions <upload-method>`.

.. rubric:: Compatibility

* Removed ``/activity/month.json``; use :http:get:`/api/activity/` instead.
* The updated redis-py dependency requires a :ref:`datastore supporting RESP3 <production-cache>`: Valkey or Redis 6.0 or later, including compatible proxies.

.. rubric:: Upgrading

* Upgrade incompatible Redis servers or proxies before upgrading Weblate. An ``unknown command HELLO`` error, including one reported as ``weblate.C024: Could not use Matplotlib``, indicates this compatibility issue; see :ref:`production-cache`.

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.11.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/178?closed=1>`__.

Weblate 2026.11
---------------

*Released on November 2nd 2026.*

.. rubric:: New features

* Built-in :ref:`roles <default-roles>` can be customized, with permission changes preserved across upgrades and a reset to upstream defaults.
* Added optional self-hosted :ref:`bot-protection` as a technology preview, with proactive anonymous proof of work and verified crawler exemptions following the robots.txt crawl policy.
* Added a :guilabel:`Languages` tab to :ref:`workspaces` for translation and review across projects, a contextual menu for users with multiple workspaces, and watched multi-project workspaces in :guilabel:`My workspaces`.
* Unified :ref:`bulk-edit` with search and replace, adding regular expressions and translation clearing in manual runs, Automations, and the add-on. Manual edits offer previews, with flags and labels grouped by scope and separate add and remove actions.
* Added permissions for user discovery, profile access, and resource-scoped contributor identities, including editor attribution and identity-safe exports. See :ref:`confidential-collaboration` and :doc:`admin/privacy`.
* Added :ref:`workspace translation propagation scopes <workspace-propagation-scope>` for sharing translations across projects or components with matching names.
* Added :ref:`CDN manifests <cdn-manifest>` listing available languages and translation files with checksums and sizes.
* Added an optional :ref:`OpenID Connect identity provider <oidc-provider>` for signing in to other applications with Weblate accounts.
* Added :ref:`eTranslation automatic suggestions <mt-etranslation>` with a default language domain and per-component domain mapping.
* User settings can be imported from a :ref:`user data export <schema-userdata>` on the account page.
* Added :ref:`string selection <automation-action-weblate.select>` for composing Automation actions with reusable result scopes.
* Translation services support multiple installations at site, workspace, and project scope, with optional slugs, inherited-installation exclusions, and reversible pause controls. See :ref:`machine-translation-setup`.
* Added personal and project :ref:`saved-searches` offered in the search filters.
* :ref:`Automations <automation-workflows>` offer visual and YAML editors, documented change-event identifiers, and a separate execution form with previews and change context for real runs.
* GitHub pull requests can be assigned to a configured user or the acting user's linked GitHub account, and can have configured labels added using :ref:`vcs_params`.

.. rubric:: Improvements

* :ref:`Translation services <machine-translation-setup>` have detail pages with settings, controls, :ref:`provider error logs <machinery-error-log>`, and rate limit status and reset controls. Cooldowns are per installation, support provider retry delays, and use :ref:`service-specific defaults <machinery-rate-limit-window>`.
* :doc:`Kotlin SDK integration <devel/kotlin-sdk>` now offers Translation files CDN installation and Gradle configuration for original XML downloads.
* Sped up :ref:`project backup restoration <projectbackup>` by batching label, comment, and check restoration and reducing source-string linking and author lookup queries.
* :ref:`fedora-messaging` now publishes using Kombu, removing the Twisted dependency.
* Sped up :ref:`Git export URL updates <git-export>` for projects with categorized components.
* Reduced database processing overhead for metadata-only updates during :ref:`repository synchronization <update-vcs>`.
* Sped up saving :ref:`custom source language workflows <workflow-source-language>` by batching writes, limiting reconciliation to affected translations, reducing author lookups, and running expensive quality checks in background batches.
* :ref:`Screenshots <screenshots>` recognize image text in the background and cache results, with separate image text suggestions and source string search tabs.
* :ref:`Project backup restoration <projectbackup>` validates stored parameters, reports skipped unsupported VCS and file format parameters, and corrects screenshot filename extensions using validated image contents.
* :ref:`Automatic translation <auto-translation>` reports translation service failures in task results, the API, and the user interface while preserving successful translations.
* Improved project-wide :ref:`inconsistent <check-inconsistent>` and :ref:`reused translation checks <check-reused>` by restricting database searches to eligible peer translations.
* Reduced database queries during stale repository cleanup by :wladmin:`cleanuptrans` and scheduled maintenance.
* Grouped related :ref:`add-on settings <addons>` and separated integration instructions, with setup guidance for webhooks, Slack, and Fedora Messaging.
* Reduced database expression overhead when updating :ref:`translation-memory` entry statuses.
* PyPI releases include :ref:`publish attestations <verify>` recording package provenance.
* Docker deployments can :ref:`trust custom CA certificates <docker-custom-ca>` for outgoing connections, including repository operations over HTTPS.
* Docker deployments support :ref:`signing in through Hosted Weblate or another Weblate installation <docker-weblate-auth>` using OpenID Connect.
* Project administrators with :guilabel:`Edit project settings` can directly access and manage restricted components in their project; translation and download actions keep their separate permissions.
* Sped up :ref:`string searches <search-strings>` by language code and related objects, avoiding unnecessary deduplication.
* :ref:`Component creation <adding-components>` and :ref:`discovery presets <addon-weblate.discovery.discovery>` warn when resource limits might make discovery results incomplete.
* Renamed provider configuration and selection to :ref:`Translation services <machine-translation-setup>`, while keeping the translation editor's :guilabel:`Automatic suggestions` tab.
* :ref:`Translation history <translation-history>` records change origins, distinguishing user interface, API, repository, system, and :ref:`automation <automation-reference>` activity, including automation installation and execution identifiers.
* Bounded :ref:`JSON webhook response bodies and headers <webhook-response-limits>` to limit worker memory use and activity-log growth.
* Reorganized :doc:`user profile settings <user/profile>` into clearer tabs for public profile, security, and developer access.
* :ref:`Component creation <adding-components>` loads remote branches only for the selected component, avoiding repository queries when opening the page.
* :ref:`Automation AI quality evaluation <automation-action-weblate.ai_quality>` now uses the effective add-on's service automatically, with an optional service assertion.
* Require selecting an :ref:`authenticator app <2fa>` at sign-in when multiple apps are registered, so unsuccessful checks affect only the selected app.
* Added recovery of missing Git checkouts or :file:`.git` directories, including local glossaries, through :ref:`manage-vcs-reset-reapply`, with clearer alert diagnostics and repository maintenance links.
* Sped up disk-state snapshot writes during :ref:`file reapply <manage-vcs-reset-reapply>` and cleanup during :ref:`translation commits <lazy-commit>` and :ref:`repository resets <repository-maintenance>`.
* SVG status badges now use a blurred text shadow to match the shields.io style, improving text contrast.
* The translation editor remembers whether the string details in the :ref:`translation context <source-context>` are expanded.

.. rubric:: Security fixes

* Prevented arbitrary file overwrite and remote code execution through authenticated :ref:`project backup imports <projectbackup>` (:ghsa:`8jpg-5gm2-hjp6`).
* Bounded :ref:`bulk-edit` operations to 20,000 matching strings, processed browser edits in background batches, and added submission rate limiting.
* Signed-out third-party sign-ins can link to an existing account by matching e-mail only when :setting:`REGISTRATION_REBIND` is enabled (:ghsa:`hp98-8hvc-643h`).
* Prevented linked components in the :doc:`REST API <api>` and component duplication from revealing repository settings or credentials without repository access (:ghsa:`r5p9-7834-rqr3`).
* Enforced :setting:`REGISTRATION_EMAIL_MATCH` and disposable e-mail restrictions when importing authentication-provider addresses and selecting public or commit e-mail addresses through the API.
* Protected template downloads through the :doc:`REST API <api>` against symlink races during concurrent repository updates.
* Prevented account takeover through Unicode lookalike e-mail addresses in password reset and account linking (:ghsa:`6hph-c9x9-4mcv`). See :doc:`user/profile`.
* Prevented Mercurial option values and Git revisions from being interpreted as command-line options, and rejected invalid revisions in :ref:`project backup imports <projectbackup>` (:ghsa:`6jp7-m57x-fgwq`).
* Require confirmation of an existing sign-in method before first :ref:`two-factor enrollment <2fa>` and a separate second-factor check before creating a project token afterward (:ghsa:`58m4-xqvh-78xj`).
* Require recent :ref:`two-factor verification <2fa>` for API key disclosure, credential and project token changes, member or token removal, and account deletion. Verification is bound to the signed-in account during third-party sign-in and sensitive actions (:ghsa:`hm3v-8rq2-73hw`).
* Bounded screenshot image text matching to prevent excessive web worker CPU use on large components or dense images.
* Enforced per-string edit permissions for automatic translation and review permissions for translation reverts and merges.
* Prevented translation, Zen, project-language, and category-language pages, conflict history, single-project redirects, and component settings forms from disclosing restricted component details, linked repository settings, or private component slugs.
* Bounded CPU use in interpolation, markup, Markdown link, :ref:`AngularJS <check-angularjs-format>`, :ref:`unchanged translation <check-same>`, AsciiDoc, and Java MessageFormat checks, including Java format detection and highlighting. Hardened translation sanitization and service placeholder restoration against excessive non-breaking spaces and syntax tokens.
* Bounded diff rendering and edit-distance calculations for large translations in :ref:`translation history <translation-history>`, CSV exports, and :doc:`reports <devel/reporting>`.
* Applied the :ref:`translation write rate limit <rate-limit>` to the Zen editor save endpoint.
* Prevented the :ref:`automatic translation add-on <addon-weblate.autotranslate.autotranslate>` from exposing restricted source component IDs in change history.
* Prevented :ref:`reused <check-reused>` and :ref:`inconsistent <check-inconsistent>` translation checks from exposing restricted component strings or confirming matching translations across access boundaries.
* Bounded :ref:`search query parsing and regular expression analysis <search-strings>` to prevent excessive CPU and memory use (:ghsa:`w82r-5w9m-7rhp`).
* Restricted sensitive :ref:`background task diagnostics <api-tasks>` to users allowed to view the repository location, retaining general progress and failure messages for members.
* Prevented translation service credentials in request URLs from appearing in automatic suggestion errors.
* Rejected invalid language codes from :ref:`project-language_aliases` and automatically created languages.
* Prevented unintended :ref:`workspace ownership <workspaces>` grants when removing components or translations, and revoked :ref:`project team <access-control>` access when assigned components move to another project (:ghsa:`6cgw-mvqg-c6j5`).
* Excluded projects from component creation and management destinations for :ref:`blocked users <block-user>`, including users with project administration permissions.
* Restricted contributor IP addresses in change API responses to superusers.
* Bounded :ref:`component discovery preset <addon-weblate.discovery.discovery>` detection work for repositories with many translation layouts.
* Prevented spreadsheet formulas, including those hidden behind Unicode characters, in :ref:`translation-history`, :doc:`/api`, and :ref:`download` CSV files.
* Prevented restricted glossary terms from leaking through other components or translation services, and private or restricted translations from leaking through the automatic suggestion cache.
* Prevented aggregate translation archives from bypassing restricted-component and language-scoped download permissions.
* Prevented restricted team administrators from granting access through teams covering projects where they are blocked or have not satisfied :ref:`2fa` requirements (:ghsa:`h5qc-9ccp-2jpr`).
* Require glossary editing permission when changing :ref:`glossary <glossary>` flags through the string context form or :ref:`bulk-edit`.
* Fixed role permission revocation through partial API updates.

.. rubric:: Bug fixes

* Fixed a crash when moving :doc:`components <admin/projects>` between projects with incompatible inherited settings.
* Removed stale :ref:`notification subscriptions <notifications>` through daily cleanup, including after project access changes and component moves.
* Stopped automatic sign-in retries after :doc:`authentication provider <admin/auth>` errors when only one provider is configured.
* Fixed missing :ref:`workspace <workspaces>` breadcrumbs on project administration and related pages.
* Fixed :ref:`custom source language workflows <workflow-source-language>` to display source changes, retain history for strings needing editing, and allow editing newly imported strings when an :ref:`intermediate language file <component-intermediate>` is configured.
* Fixed :ref:`projectbackup` imports rejecting strings with empty sources.
* Fixed edits to existing :ref:`subtitle cues <subtitles>` being skipped when committing translation files.
* Fixed initial installation of the :ref:`AI quality evaluation add-on <addon-weblate.ai.quality>`.
* Fixed :ref:`Sphinx POT extraction <addon-weblate.gettext.sphinx>` to respect the component's gettext line wrapping setting.
* Fixed :ref:`legal document <legal>` links to prefer configured external URLs and kept privacy policy confirmation optional when hidden without a URL.

.. rubric:: Compatibility

* The default :setting:`PRIVATE_COMMIT_EMAIL_TEMPLATE` now uses ``user-{user_id}@users.noreply.{site_domain}`` instead of the username. This changes generated addresses for users following the private e-mail default; explicitly selected addresses are preserved. Set the template to ``{username}@users.noreply.{site_domain}`` to retain the previous behavior. See :doc:`admin/privacy`.
* Custom integrations must use :ref:`acting-user-context` instead of transient model ``acting_user`` attributes; redundant actor task arguments have been removed.
* Removed the SAML identity provider integration and the ``saml2idp`` extra. Use the :ref:`OpenID Connect identity provider <oidc-provider>` for signing in to other applications with Weblate accounts. SAML sign-in to Weblate remains supported.
* :ref:`fedora-messaging` broker URLs no longer accept query strings or fragments; configure delivery timing using the add-on fields.
* :wladmin:`import_project`, :wladmin:`import_json`, :wladmin:`import_demo`, :wladmin:`add_suggestions`, and :wladmin:`install_addon` now require ``--user USERNAME`` to attribute component and configuration changes to an existing account.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* Stop task producers and schedulers, drain queued work and deferred repository follow-ups, and upgrade the application and workers together.
* Remove ``djangosaml2idp`` from ``INSTALLED_APPS`` and its configuration before upgrading if you used the removed SAML identity provider. See :ref:`oidc-provider` for its replacement.
* Update custom ``SOCIAL_AUTH_PIPELINE`` configurations in :file:`settings.py` to match :file:`weblate/settings_example.py`. The example configuration and Docker image already include these steps. See :doc:`admin/auth`.

  * Add ``weblate.accounts.pipeline.verify_first_factor_sso`` immediately after ``social_core.pipeline.social_auth.social_user`` to verify the existing sign-in method before first two-factor enrollment.
  * Replace ``social_core.pipeline.social_auth.associate_by_email`` with ``weblate.accounts.pipeline.associate_by_email`` to enforce :setting:`REGISTRATION_REBIND` for third-party sign-ins.
  * Add ``weblate.accounts.pipeline.verify_recent_second_factor`` immediately after ``weblate.accounts.pipeline.associate_by_email`` to enforce recent two-factor verification before linking a new sign-in identity.

* If you customize ``CELERY_TASK_ROUTES``, route ``weblate.trans.tasks.bulk_edit_task`` to the ``translate`` queue, following :file:`weblate/settings_example.py`.
* To enable optional :ref:`bot-protection`, add ``weblate.utils.bot_protection.BotProtectionMiddleware`` after ``django.contrib.sessions.middleware.SessionMiddleware`` and before Weblate's authentication middleware, following the example configuration.
* The upgrade repairs stored screenshot filename extensions. Screenshot storage must be accessible during migration; see :ref:`projectbackup`.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.11.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/174?closed=1>`__.

Weblate 2026.10.1
-----------------

*Released on October 9th 2026.*

.. rubric:: New features

* Added opt-in :ref:`team synchronization from identity providers <sso-team-sync>`, including GitLab group mapping and group-based login restrictions.
* Added :setting:`DEFAULT_NOTIFICATIONS` to configure :ref:`notifications` settings for new users.
* Added :ref:`component-push_on_update` to push only after committing translations, not after upstream updates.

.. rubric:: Improvements

* Improved diagnostics for failed :ref:`GitHub pull request creation <code-hosting-github-pull-requests>`.
* Added a :doc:`Kotlin SDK quickstart <devel/kotlin-sdk>` and an overview of official and third-party :doc:`libraries and SDKs <devel/libraries>`.
* Clarified the labels and consequences of reset actions in :ref:`repository-maintenance`.
* Authentication method names and icons now come from python-social-auth, including current service branding, while existing :doc:`authentication settings <admin/auth>` overrides remain supported.
* Improved full name initialization from provider names during :doc:`social authentication <admin/auth>`.
* Made unused components and glossary languages warning :ref:`diagnostics <alerts>` and enabled dismissal for them and suspected monolingual or bilingual file-format misconfiguration.
* Clarified that contributing to :ref:`shared translation memory <shared-tm>` publishes strings and their origin outside project access control.

.. rubric:: Security fixes

* Prevented :ref:`project backup imports <projectbackup>` from granting site-wide permissions through restored project teams (:ghsa:`pgmx-p3h7-7q8x`).
* Prevented :ref:`Automation workflow <automation-workflows>` configuration from disclosing references to restricted components in change history.
* Marked access-controlled :ref:`status widget <promotion>` responses as private to shared caches.
* Disallowed filesystem paths and the ``file`` scheme for :ref:`version control repository URLs <vcs-repository-url-troubleshooting>`.
* Added restrictive cache controls to authenticated HTML responses to prevent previously viewed content from being restored after logout.
* Hardened version control metadata filtering against trailing-dot and trailing-space path aliases.
* Prevented :ref:`sitemaps <project-public_sharing>` from disclosing restricted component and translation URLs.
* Restricted stale Git lock cleanup to the repository running the failed command and prevented empty file lists from committing unrelated changes.
* Enforced e-mail confirmation code expiry through Python Social Auth using :setting:`AUTH_TOKEN_VALID`, independently of scheduled cleanup.

.. rubric:: Bug fixes

* Fixed :ref:`component-key_filter` for JSON and other formats supporting both monolingual and bilingual use.
* Fixed acting-user attribution and display for administrative account changes in :doc:`audit logs <security/privacy-compliance>`.
* Removed expired OpenID associations and OIDC login nonces during hourly :doc:`authentication storage cleanup <admin/auth>`.
* Fixed :ref:`projectbackup` restoration of translation file language aliases and duplicate team names, and improved validation error formatting.
* Prevented concurrent creation of duplicate project team names and preserved custom teams when enabling features that require conflicting :ref:`built-in team names <project-access_control>`.
* Prevented duplicate initiation of :doc:`provider authentication <admin/auth>` and improved recovery guidance for authentication failures and token errors.
* Components using the GitHub App now follow renamed or transferred repositories; existing Apps need to subscribe to the ``Repository`` event, see :ref:`code-hosting-github-app-webhook`.

.. rubric:: Compatibility

* The ``file`` scheme is disabled for security reasons and can no longer be included in :setting:`VCS_ALLOW_SCHEMES`. Weblate now fails to start until it is removed from the setting and existing components are migrated to supported repository URLs.

.. rubric:: Upgrading

Authentication names and provider logos now come from python-social-auth.
Add ``social_django.finders.SocialAuthIconFinder`` after the standard finders in
``STATICFILES_FINDERS`` in :file:`settings.py`, then run
:samp:`weblate collectstatic --noinput`. The example configuration and Docker
image already include the finder. Existing authentication name and image
settings remain supported. See :doc:`admin/auth` for details.

If you maintain a custom ``SOCIAL_AUTH_PIPELINE`` in :file:`settings.py`, add
``social_core.pipeline.social_auth.social_names`` immediately after
``social_core.pipeline.social_auth.social_details``. Name conversion now runs
in this shared step, and Weblate no longer joins provider first and last names
itself. Existing full names are preserved. The example configuration and Docker
image already include the new step. See :doc:`admin/auth` for details.

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.10.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/176?closed=1>`__.

Weblate 2026.10
---------------

*Released on October 1st 2026.*

.. rubric:: New features

* Added :ref:`enforced-check inheritance <component-enforced_checks>` at workspace, project, category, and component level.
* DeepL automatic suggestions can include a rephrased version of an existing translation via the DeepL Write API (Pro plans and supported languages only). See :ref:`mt-deepl-rephrase`.
* Added the :ref:`Automation add-on <addon-weblate.automation.automation>` for conditional translation and editing workflows. See :doc:`admin/automation`.
* Source strings and translation keys can now be :ref:`edited <edit-source>` in the editor and REST API while preserving translations and history.
* Added an :ref:`AI quality evaluation add-on <addon-weblate.ai.quality>` that records quality checks for existing translations.
* Added language-specific :ref:`string flags <additional-flags>` to the editor, Tools menu, bulk editing, and REST API.
* Added an inherited :ref:`language creation policy <workflow-language-restrictions>` that allows existing project target languages and requires approval for new ones.
* Added a guided :ref:`first translation <translator-start>` and advice for :doc:`building a translators community <devel/community>`.
* Added :ref:`custom source languages <workflow-source-language>` to project-language workflows.
* Added configurable per-user and IP/network :ref:`API rate limits and exemptions <api-rate>`, including Docker configuration.
* Added :ref:`component-mounted add-on APIs <component-addon-api>`.
* The :ref:`Statistics generator <addon-weblate.generate.generate>` can now produce component-wide locale lists with native language names, text direction, and translation statistics.
* Added a testing version of :ref:`addon-weblate.cdn.kotlin`.
* Added :ref:`SPDX contributor comments <gettext-contributor-comments>` as a PO file format parameter, replacing the contributor comments add-on.
* Added the ``xml_whitespace_handling`` :ref:`file_format_params` for :ref:`xliff` to follow ``xml:space``, always preserve, or always normalize whitespace.
* Added the ``xliff_placeables`` :ref:`file_format_params` for :ref:`xliff` and :doc:`/formats/xliff2` to choose between plain text and placeables handling.
* Added a configurable :setting:`AVATAR_URL_TEMPLATE` to support alternative avatar providers, such as fetching by username instead of e-mail hash.
* Added selecting individual strings from the :ref:`string list <search-strings>` for :ref:`bulk-edit`.

.. rubric:: Improvements

* Component configuration errors are reported before fetching the repository when repository files are not needed for validation.
* Clarified that site-wide team management can grant access to private projects independently of the team manager's own project access.
* Improved checks, automatic fixes, glossary matching, and machine translation for :ref:`independent alternatives in multivalue formats <format-multivalue>`.

* Added a thumbnail picker to associate existing :ref:`screenshots <add-existing-screenshot>` with a string from the translation editor.
* :ref:`Repository maintenance <repository-maintenance>` now checks permissions on the repository-owning component and explains where missing permissions are required.

* :ref:`Automatic translation <auto-translation>` using other components now prefers translations with matching source text and context.
* Aligned :ref:`string search filters <search-strings>` with the status overview's order and colors, and added an :guilabel:`All strings` option to clear the query.
* Added monthly instance activity to the :ref:`data sent with support integration <support-data>` for activity monitoring and discovery ranking.
* Improved :ref:`repository maintenance <repository-maintenance>` with disabled push controls when push configuration is missing and direct links to component VCS settings.
* The :ref:`automatic translation add-on <addon-weblate.autotranslate.autotranslate>` can create approved strings, falling back to translated strings when reviews are disabled for the target language.
* Added independent term alternatives and scoped metadata to :ref:`TBX glossaries <tbx>`, including metadata-preserving TBX exports.

* Whitespace characters are now rendered consistently in the source string display and the translation editor, and different kinds of whitespace are now distinguishable from each other.
* Added a :ref:`font-monospace <custom-checks>` flag to display a string in the translation editor using a monospace font, useful for aligning command-line or terminal output.
* History :guilabel:`View details` and :guilabel:`Revert` actions are larger, more widely spaced, and show a hover and focus background.
* The units API now links to a unit's associated screenshots and supports listing, assigning, and removing them via :http:get:`/api/units/(int:id)/screenshots/`.
* Added a :ref:`keyboard shortcut <keyboard>` to approve a translation and save and continue.
* Clarified :ref:`translation quality filter <project-commit_policy>` explanations and effective per-language review settings, with links to workflow configuration.
* Reworked the :ref:`Automatic suggestions <machine-translation>` tab to use the same layout as suggestions, and it now shows the :ref:`translation memory <translation-memory>` context of each match.
* The :ref:`xgettext <addon-weblate.gettext.xgettext>` and :ref:`Meson <addon-weblate.gettext.meson>` extraction add-ons now bundle common XML translation rules and support project-local ITS directories for extracting mixed source formats into a shared POT.
* :ref:`Repository maintenance <repository-maintenance>` now links to the latest pull or merge request opened by Weblate.
* The project :guilabel:`Files` menu now lists translation download formats from :setting:`WEBLATE_EXPORTERS` instead of a fixed subset.
* :ref:`LLM automatic suggestions <machine-translation>` now show the model and, for custom API endpoints, the host that produced them.
* Automation actions can select strings from the triggering change or a previous action's affected units. See :doc:`admin/automation`.
* Unified browsing and :ref:`searching strings <search-strings>`, aligned search filters with the status overview, and added direct editor access to language-specific lists and an :guilabel:`All strings` filter.
* Improved :ref:`translation history <translation-history>` with faster browsing, date navigation, and clearer actions.
* Improved :ref:`screenshot assignment <add-existing-screenshot>` in the editor with a thumbnail picker, predictable ordering, and removal without reloading.
* The editor now distinguishes whitespace in source and translation strings, supports the :ref:`font-monospace <custom-checks>` flag, and accepts decimal :ref:`font-spacing <custom-checks>` values.
* Added a Markdown preview to :ref:`comments <user-comments>`, explanations, announcements, and project instructions.
* Added a :ref:`keyboard shortcut <keyboard>` to approve a translation and continue.
* Clarified :ref:`translation quality filters <project-commit_policy>` and effective per-language review settings.
* Improved :ref:`translation memory <translation-memory>` lookup performance and added match context to :ref:`automatic suggestions <machine-translation>`.
* Reduced aggregation overhead for the :ref:`inconsistent translations check <check-inconsistent>` on large projects.
* Moved related :ref:`quality check <checks>` updates to background tasks to avoid slow saves when many strings share a source or translation.
* :ref:`check-md-link` quality check now detects untranslated link titles.
* :ref:`Automatic translation <auto-translation>` across components now prefers matching source text and context. The :ref:`automatic translation add-on <addon-weblate.autotranslate.autotranslate>` can create approved strings, or translated strings when reviews are disabled.
* Improved checks, fixes, glossary matching, and machine translation for :ref:`multivalue alternatives <format-multivalue>`.
* :ref:`TBX glossaries <tbx>` now support independent term alternatives and scoped metadata, preserved on export.
* The :ref:`xgettext <addon-weblate.gettext.xgettext>` and :ref:`Meson <addon-weblate.gettext.meson>` add-ons now support bundled XML rules and project-local ITS directories.
* Added :ref:`uploaded file language checking <upload-ignore_language>` with an override in the upload form and API.
* Translation file uploads through the API accept form field content without a filename.
* :ref:`Repository maintenance <repository-maintenance>` now checks permissions on the repository-owning component, links to VCS settings, and disables unavailable push controls.
* :ref:`SSH repository connections <ssh-repos>` now try IPv4 and IPv6 addresses in a staggered sequence and report failed addresses and ports.
* Add-on error :ref:`diagnostics <alerts>` now link to the responsible add-on configuration.
* Added monthly instance activity to :ref:`support integration data <support-data>`.
* :ref:`Suggestions <suggestions>` can be shown in the :ref:`zen-mode` and accepted, rejected, or voted on in place.
* Added a separate :ref:`repository browser URL <component-repoweb-translations>` for translation files.
* Docker startup now reports invalid nginx-related environment values before attempting to start nginx.
* :ref:`addon-weblate.git.squash` now supports squashing together per author and language.
* The automatic translation API can run as a background task. See :http:post:`/api/translations/(string:project)/(string:component)/(string:language)/autotranslate/`.

.. rubric:: Security fixes

* Prevented repository URLs from injecting executable Mercurial configuration (:ghsa:`7rqp-4x64-cwch`).
* Prevented :doc:`/formats/appstore` from following symbolic links outside the component repository (:ghsa:`7q8w-w5h2-v3cq`).
* Project administrators can no longer see blocked users' account e-mail addresses without site-wide user management permission.
* Removed repositories created from rejected component ZIP and document uploads.
* Protected translation reverts against cross-site request forgery.
* Prevented client-supplied forwarded IP headers from bypassing anonymous API rate limits.
* Prevented whitespace-only username searches from listing users through :http:get:`/api/users/`.
* Prevented project access managers from assigning users to site-wide teams associated with the project.
* Invalidated outstanding password reset links after password changes regardless of e-mail address casing.
* Prevented concurrent requests from exceeding configured web action rate limits.
* Limited XLIFF language declarations in uploads and the number and size of translation alternatives to prevent resource exhaustion.
* Enforced language-scoped screenshot permissions and restricted component access in translation consistency and direct automatic translation workflows.
* Prevented :ref:`project API tokens <api-tokens>` from inheriting permissions through automatic team assignments.
* Protected Git and Mercurial metadata consistently in repository paths and downloads, and excluded known foreign VCS metadata when importing component ZIP files.
* Prevented notification subscriptions from exposing inaccessible project and component settings through the REST API and profile settings.
* Rate-limited password-reset requests for unknown e-mail addresses.

.. rubric:: Bug fixes

* :ref:`Project backups <projectbackup>` now tolerate missing or damaged repositories and preserve available files and translation data during restore.
* Project MO archive downloads now skip incompatible file formats without failing the download.
* Made eligible automatic-translation sources consistent across web, API, and Automation add-on configuration.
* Fixed :wladmin:`move_language` and automatic language alias updates to preserve language-specific settings and permission limits, and detect conflicting translations or settings before moving content.
* Suppressed OpenSSH post-quantum key exchange warnings that obscured errors from :ref:`SSH repositories <ssh-repos>`.
* Fixed the :ref:`BBCode markup check <check-bbcode>` for parameterized, nested, and multiline tags.
* Avoided commits for :ref:`translation state <states>` and metadata changes that the file format cannot store, while preserving :ref:`project-commit_policy` behavior.
* Fixed commit attribution for needs-editing changes caused by source edits.
* Improved plain-text :ref:`notification e-mails <notifications>` with readable links and tables instead of Markdown.
* Project language archive downloads in the REST API now honor language-scoped download permissions consistently with the web interface.
* Fixed authentication initialization with :ref:`running-granian-asgi` when Sentry instrumentation is enabled.
* Fixed :ref:`status widgets <promotion>` for categories, category-language pages, and workspaces, and corrected statistics for nested :ref:`categories <category>` and deleted :ref:`labels`.
* Fixed MIME nesting and reduced the size of inline branding images in :ref:`notification e-mails <notifications>`.
* :ref:`mt-anthropic` now preserves path prefixes in custom base URLs.
* Fixed false positives in the :ref:`consecutive duplicated words check <check-duplicate>` for South Asian languages and prevented the :ref:`punctuation spacing check <check-punctuation-spacing>` from inserting spaces in URLs.
* Fixed the :ref:`maximum size check <check-max-size>` preview shifting text when ``font-spacing`` is set.
* Fixed :ref:`Docker startup warning checks <docker-startup-warnings>` when the warning directory is missing or inaccessible.
* Fixed an :ref:`upgrade <generic-upgrade-instructions>` failure when migrating dismissed component alerts from releases before 2026.8.
* Fixed the :ref:`search results refresh <search-results-cache>` icon color in themes and on hover.
* Fixed truncated grouped summaries in :ref:`notification e-mails <notifications>`; the 100 entries limit now applies only to listings of individual changes.
* Fixed bilingual :ref:`glossary terms <glossary-untranslatable>` appearing as untranslatable when translating in their source language.
* Fixed :ref:`component discovery <addon-weblate.discovery.discovery>` with inherited licenses and other inherited settings.
* Backups containing legacy component formats (e.g ``plainxliff``, ``csv-utf-8``) are now correctly restored.
* Fixed switching between singular and plural forms when :ref:`adding new strings <adding-new-strings>`.

.. rubric:: Compatibility

* An explicit source-wide ``read-only`` flag now takes precedence over translation flags. Remove it from the source to allow editing.
* Existing :ref:`project API tokens <api-tokens>` lose permissions inherited from non-project teams. Assign required permissions through project-specific teams.
* API throttles now use :setting:`API_RATELIMIT_ANON` and :setting:`API_RATELIMIT_USER` instead of ``REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]``.
* :ref:`API authentication <api-generic>` now rejects unsupported authentication schemes, such as Basic, with HTTP 401, including when a valid browser session is present.
* Notification subscription API responses now expose ``project`` and ``component`` as nullable URL strings instead of nested objects.
* The former ``plainxliff`` and ``xliff2-placeables`` file formats are migrated to :ref:`xliff` / :doc:`/formats/xliff2` with the ``xliff_placeables`` :ref:`file_format_params`.
* Norwegian Bokmål now uses ``nb`` as its built-in language code while preserving ``nb_NO`` support, see :ref:`languages`.

.. rubric:: Upgrading

* Add ``weblate.automation`` to custom :setting:`django:INSTALLED_APPS` before migrating. If :setting:`WEBLATE_ADDONS` explicitly lists the automation add-on, change its import path to ``weblate.automation.addon.AutomationAddon``. The official Docker image includes the new app.
* Existing :ref:`contributor comments add-ons <addon-weblate.gettext.authors>` migrate to component file format parameters. Remove the obsolete add-on from custom :setting:`WEBLATE_ADDONS` and :setting:`DEFAULT_ADDONS` settings; new components no longer inherit it.
* Add ``weblate.api`` and ``weblate.kotlin_sdk`` to :setting:`django:INSTALLED_APPS` before migrating. The official Docker image includes both. Installing the Kotlin app does not enable :ref:`CDN publication <addon-weblate.cdn.kotlin>` on any component.
* In non-Docker settings, move the ``anon_throttle`` and ``user_throttle`` arguments from ``get_drf_settings`` and any custom ``REST_FRAMEWORK["DEFAULT_THROTTLE_RATES"]`` values to :setting:`API_RATELIMIT_ANON` and :setting:`API_RATELIMIT_USER`. Existing Docker rate-limit variables still work.

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.10.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/172?closed=1>`__.

Weblate 2026.9.1
----------------

*Released on September 8th 2026.*

.. rubric:: New features

* Added per-user :ref:`notification diagnostics <notifications>` for users and administrators, with compact explanations of matching subscriptions for object paths.

.. rubric:: Improvements

* Added explicit :ref:`search result refresh <search-results-cache>` in the translation editors and improved recovery when saved search results expire.
* :ref:`Docker development tests <dev-docker>` now automatically prepare an isolated test environment without requiring application startup or the Dev Container CLI.
* Added a :ref:`development container <devcontainer>` for tests and lint, with an optional :ref:`application QA profile <dev-docker>`, isolated storage per Git worktree, dynamically allocated localhost application and mailbox ports, and Chromium diagnostics and mandatory browser test commands.
* Improved :ref:`translation statistics <stats>` calculation performance and avoided redundant parent updates when loading check and label details.
* Added posting and displaying scoped :doc:`announcements </admin/announcements>` on category-language pages.
* Added a dismissible diagnostic for :ref:`glossaries <glossary-terminology>` with disabled string management when they use a local repository or contain terminology.
* Clarified :doc:`incident reporting </security/incident-reporting>`, reporting deadlines, and security notifications for hosted and self-hosted users.
* The :guilabel:`Manage reports` permission now consistently grants access to complete :doc:`translation reports </devel/reporting>` for the selected scope, including private projects and restricted components below it.
* Docker deployments now use a combined :ref:`Celery <celery>` worker by default, reducing memory usage while increasing task throughput. Use :envvar:`CELERY_WORKER_MODE` to select the combined, split, or single worker setup.
* Improved :ref:`Billing <billing>` detail page loading performance by batching related project, invoice, and audit log queries.
* Further reduced :ref:`Celery <celery>` worker memory usage by sharing preloaded URL configuration between worker processes and loading bitmap widget rendering dependencies only when needed.
* Docker startup configuration warnings are now available as :ref:`deployment checks <docker-startup-warnings>`, including in horizontally scaled deployments.
* Reduced peak memory use and task duration for :ref:`notification digests <notifications>` by processing recipients in bounded batches and limiting each summary to 100 entries.

.. rubric:: Security fixes

* Prevented repeated :ref:`authenticator app registration <2fa>` from creating duplicate devices and allowing reuse of one-time codes. Existing equivalent duplicate devices are merged while preserving consumed codes.
* Borg backup passphrases are now recursively scrubbed from Sentry error reports, including when a custom event scrubber is configured.
* Font overrides are now restricted to fonts uploaded to the same project.
* Engage pages and status widgets no longer disclose Private or Custom projects unless :ref:`project-public_sharing` is enabled.
* Prevented excessive CPU consumption while checking malformed Markdown and MDX syntax.

.. rubric:: Bug fixes

* Fixed the approved-only :ref:`commit policy <project-commit_policy>` blocking commits for languages with reviews disabled by workflow settings.
* Fixed the :ref:`uWSGI configuration example <uwsgi>` to use the virtual environment's Python when launching helpers for SSH repository operations.
* Fixed language context and links in change history for scoped :doc:`announcements <admin/announcements>` and other language-specific events.
* Restored :ref:`mt-deepl` API v1 translation support while retaining modern API language discovery and glossary improvements.
* REST API unit updates now enforce the same translation text length limit as the web editor.
* HTML void elements in :ref:`mdx` translations are now kept self-closing after sanitization, preventing invalid MDX output.
* The :http:post:`autotranslate API endpoint </api/translations/(string:project)/(string:component)/(string:language)/autotranslate/>` now correctly describes its accepted request body fields (``q``, ``mode``, ``auto_source``, ``component``, ``engines``, ``threshold``) in the OpenAPI schema instead of incorrectly reflecting the Translation resource.
* Links outside tab navigation now correctly activate their target tabs, fixing upload links for missing translations and new components.
* Error reporting integrations now distinguish informational messages from exceptions and reliably report the explicitly handled exception.
* The default Celery per-child memory limit now accommodates the application's baseline memory usage, avoiding unnecessary worker recycling.
* Backup services now start only after settings and database backup files are fully updated, while backups to different Borg repositories can run in parallel.

.. rubric:: Compatibility

* Anonymous access to engage pages and status widgets is now disabled by default for Private and Custom projects. Enable :ref:`project-public_sharing` to preserve existing shared links after upgrading. Public and Protected projects are unchanged.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* Authenticator app registrations started before this upgrade must be restarted. Sessions referencing a removed duplicate device may require two-factor verification again.
* Docker deployments now default to the combined Celery worker mode. If your deployment relies on separate workers for each queue or configures them using ``CELERY_MAIN_OPTIONS``, ``CELERY_NOTIFY_OPTIONS``, ``CELERY_MEMORY_OPTIONS``, ``CELERY_TRANSLATE_OPTIONS``, or ``CELERY_BACKUP_OPTIONS``, set ``CELERY_WORKER_MODE=split`` to preserve the previous behavior.
* The Docker ``CELERY_SINGLE_PROCESS`` environment variable is deprecated. Use ``CELERY_WORKER_MODE=single`` instead; the compatibility alias logs a startup warning.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.9.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/173?closed=1>`__.

Weblate 2026.9
--------------

*Released on September 3rd 2026.*

.. rubric:: New features

* :ref:`Repository maintenance actions <repository-maintenance>` now run as background tasks, avoiding request and proxy timeouts. Project-wide maintenance remains available for authorized repositories and lists components skipped because of linked-component permissions. The :http:post:`repository API </api/projects/(string:project)/repository/>` supports the same behavior using ``background: true``.
* :ref:`addon-weblate.discovery.discovery` can optionally create components from a monolingual base or new base file when no translation files exist yet.
* Added :ref:`vcs_params` to configure repository behavior per component, including force pushing, opting out of pull requests, and GitHub pull request automerge.
* Added :ref:`code-hosting-github-app-migrate` for migrating existing Git and GitHub components to the Weblate GitHub App integration.
* Added a :guilabel:`Visible columns in lists` preference to choose which statistics columns are shown in project, component, and language lists. See :ref:`profile-preferences`.

.. rubric:: Improvements

* AWS SES can now be used as the outbound e-mail transport in Docker deployments by setting :envvar:`WEBLATE_EMAIL_BACKEND` to ``django_ses.SESBackend``. Region, endpoint, and SES v2 API opt-in are configurable via :envvar:`WEBLATE_AWS_SES_REGION_NAME`, :envvar:`WEBLATE_AWS_SES_REGION_ENDPOINT`, and :envvar:`WEBLATE_USE_SES_V2`.
* Removing the final Weblate workspace connection for a GitHub account, or removing the workspace holding it, now also uninstalls the :ref:`Weblate GitHub App <code-hosting-github-app-register>` from GitHub.
* :ref:`addon-weblate.gettext.xgettext` now accepts multiple custom keywords (newline-separated) passed to xgettext via ``--keyword``, enabling extraction from different function names.
* :ref:`Screenshot images <screenshots>` are now cached in browsers to reduce repeated downloads.
* Administrators can now find removed accounts by their former e-mail address in the audit log until :setting:`AUDITLOG_EXPIRY`. See :doc:`/security/privacy-compliance`.
* Deployment diagnostics now detect slow filesystem metadata access in data and cache directories, and validate VCS command versions during configuration health checks instead of every process startup. See :ref:`manage-performance` and :setting:`VCS_BACKENDS`.
* Clarified the instance-wide impact of roles containing site-wide permissions, including :ref:`site-wide user management <site-wide-user-management>`.
* Improved translation file loading performance for metadata-only string changes.
* Reduced :ref:`Celery <celery>` worker startup memory usage by avoiding duplicate Django system checks and loading font rendering only when needed.
* :ref:`Billing <billing>` audit logs now identify users who change plans, initiate payments, or merge billings.
* Assigning languages to a team now uses an :guilabel:`All languages` toggle which disables the language choice when turned on, and a manually chosen set of languages is kept when toggling it. See :ref:`manage-acl`.
* Management notices now distinguish support package activation, status refresh, unlinking, and Discover Weblate registration.
* Clarified generic :ref:`notification hook <hooks>` matching and privacy behavior.
* Clarified that Weblate does not populate Git submodules. See :ref:`git-submodules`.
* The initial :ref:`search-replace` action is now labeled :guilabel:`Review changes` to distinguish it from confirmation.
* The :ref:`translation flags <additional-flags>` editor now supports reopening flags for editing, arrow-key navigation, and copying with :kbd:`Ctrl+C`. It also keeps commas inside quoted values intact, allowing flags such as ``regex:"^.{1,32}$"`` to be typed and pasted.
* Repository failure alerts now provide guidance matching repository URL validation errors. See :ref:`vcs-repository-url-troubleshooting`.

.. rubric:: Security fixes

* Component discovery now limits repository paths and file-mask comparisons to prevent excessive resource consumption from specially crafted repositories.
* Rejected :ref:`two-factor authentication <2fa>` attempts now apply :setting:`AUTH_LOCK_ATTEMPTS`, invalidate pending password sign-ins on lock or password change, and accept six-digit TOTP codes with leading zeroes.
* :ref:`Project backup restores <projectbackup>` now preserve all project, category, and component settings. They also allowlist repository metadata for Git, git-svn, and Mercurial to prevent archives from supplying executable configuration or repository indirection.
* Project administrators can no longer remove :ref:`API tokens <api-tokens>` belonging to other projects.
* User listings and site-wide searches no longer expose project-scoped :ref:`API tokens <api-tokens>` to users without global user viewing or editing permission.
* Project and workspace :ref:`translation memory <translation-memory>` now respects restricted component access, and restricted components no longer contribute to shared translation memory.
* Webhook target matching no longer falls back to host/path suffix matching. Component repository URLs must match a repository URL from the webhook payload. See :ref:`hooks-target-matching`.

.. rubric:: Bug fixes

* LLM-based machine translation services now report invalid provider responses more clearly, custom :ref:`mt-openai` and :ref:`mt-mistral` models no longer require a model-listing endpoint, and OpenAI automatic selection supports API keys restricted to older GPT models.
* Daily metric collection now uses independent tasks and more efficient database queries to reduce peak memory usage and avoid losing all scopes when one collection fails.
* Database dump failures are now shown in the :ref:`backups management interface <automated-backup>`.
* GitLab merge request forks now disable Git LFS to avoid missing-object push failures. See :ref:`git-lfs`.
* Notification e-mails now wrap long strings instead of overflowing, keeping the :guilabel:`View` button reachable without horizontal scrolling.
* Creating additional components for a repository imported through the :ref:`GitHub App <code-hosting-github-repositories>` no longer fails without showing any error, and component creation errors which previously could go unreported are now always displayed.

.. rubric:: Compatibility

* The ``json_sort_keys`` :ref:`file_format_params` is now a choice between ``none``, ``case_sensitive``, and ``case_insensitive`` instead of a boolean, including when reading or writing it through the component REST API; existing components are migrated automatically. See :http:get:`/api/components/(string:project)/(string:component)/`.
* The :guilabel:`Git with force push` version control system has been replaced by the ``git_force_push`` :ref:`version control parameter <vcs_params>`; existing components are migrated automatically.
* Component and category removal now preserves automatically generated translation memory by default. See :ref:`translation-memory` for the optional cleanup behavior.
* Mercurial and Subversion repository hosts can now be trusted using :setting:`VCS_PRIVATE_ALLOWLIST` without restricting Git to the same hosts through :setting:`VCS_ALLOW_HOSTS`.
* The :http:delete:`project deletion REST API endpoint </api/projects/(string:project)/>` now returns ``202 Accepted`` instead of ``204 No Content`` and contains a task URL in the response to track asynchronous deletion progress.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* Docker deployments need to configure trusted proxy addresses.
  Set :envvar:`WEBLATE_TRUSTED_PROXY_ADDRESSES` to preserve client IP addresses
  in nginx logs and Weblate when
  ``WEBLATE_IP_PROXY_HEADER=HTTP_X_FORWARDED_FOR`` is used; otherwise, the
  immediate TCP peer is used.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.9.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/168?closed=1>`__.

Weblate 2026.8.1
----------------

*Released on August 7th 2026.*

.. rubric:: New features

* Project and component APIs now expose all user-configurable settings, including access control and translation-memory settings. See :doc:`api`.
* Added the :wladmin:`metrics` command for retrieving server metrics locally in JSON, CSV, or OpenMetrics format.

.. rubric:: Bug fixes

* Task progress now requires authentication and works for aggregate automatic translation operations.
* Docker Celery worker logging no longer emits duplicate records through both Celery and Weblate log handlers.
* Component creation through the REST API now returns the background task URL in the response when creation work is queued.
* Large language model machine translation services no longer fail when the optional persona and style settings are absent from the stored configuration, as happens when the service is installed through the REST API.
* :wladmin:`import_json` now preserves the component source language for newly imported components from JSON exports.
* Repository actions now require permission on every component sharing the affected repository, including linked components in other projects.
* Legal document confirmation now explicitly covers the linked privacy policy. See :ref:`legal`.
* Add-on change history now retains only explicitly public configuration values and marks changed credential fields as redacted.
* Translator work reports with metrics can now be displayed and downloaded as HTML.
* Repository credentials are now consistently hidden from web and API output.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.8.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/171?closed=1>`__.


Weblate 2026.8
--------------

*Released on August 3rd 2026.*

.. rubric:: New features

* Added a :guilabel:`Show all columns in lists using horizontal scrolling` preference to keep all listing columns visible on narrow screens instead of hiding them.
* :ref:`Workspaces <workspaces>` now provide aggregate translation statistics and historical metrics, a permission-filtered :guilabel:`My workspaces` list, archive downloads, search and replace, upload guidance, workspace translation memory management, and :ref:`removal of empty workspaces <workspace-removal>` not associated with billing.
* Added :ref:`project-level translation metrics <monitoring-translation-progress>` in JSON, CSV, and OpenMetrics formats.
* Added opt-in :ref:`running-granian-asgi` deployment support, including :envvar:`WEBLATE_ASGI` for Docker containers and asynchronous machine translation editor, GitHub App connection, and repository refresh requests.
* Added grouped project and workspace :guilabel:`Diagnostics` views with state, severity, category, and actionable-by-user filters. Component diagnostics now track dismissal ownership, reopen after relevant changes, and notify only project maintainers who can act on warnings and errors.
* Added API endpoints for listing, adding, accepting, rejecting, and voting on translation suggestions.
* :doc:`Translation reports </devel/reporting>` are now generated in the background, stored for later download, available at workspace scope, and include translator work analysis.
* Added :guilabel:`Use keywords exclusively` option to :ref:`addon-weblate.gettext.xgettext`, allowing projects to disable xgettext default keywords and rely only on a custom keyword.
* Added API support for reading and updating :ref:`user-profile` preferences. See :ref:`api-users` endpoint.
* Added :ref:`check-max-lines` and :ref:`check-asciidoc-markup` quality checks for limiting the number of translation lines and validating AsciiDoc strings.
* Added :ref:`workflow-language-restrictions`, including per-language control for restricting direct translation editing to privileged users.
* Added support for legacy Qt Linguist TS version 1 files. See :ref:`qtling`.
* Weblate is now available in Lao language.

.. rubric:: Improvements

* Authenticated web-action rate-limit lockouts are now recorded in the :ref:`audit-log` with the affected scope and request path.
* OpenMetrics API responses now include metric metadata and a versioned content type.
* Add-on management now uses separate configuration, logs, and components tabs, while :ref:`activity logs <addon-activity-logging>` distinguish pending, successful, failed, and skipped executions and explain skipped executions.
* Expanded :ref:`change-actions` documentation with detailed event semantics and improved OpenAPI schema accuracy.
* Improved loading performance for multi-language matrix views, dashboard component lists, category histories, and shared component listings.
* Translation memory management now loads origin summaries more efficiently, shows active and pending entry counts, and reports the number of entries processed during import.
* Static assets now use content-hashed filenames, and CAPTCHA JavaScript is loaded only when needed.
* :ref:`mt-aws` machine translation now supports configuring formality, brevity, and profanity masking.
* Improved :ref:`screenshots` OCR reliability and error reporting when downloading recognition data.
* Repository failure alerts now link directly to component version control settings for users who can edit them, keep technical errors in English, and localize actionable diagnoses for each viewer, including GitHub pull request restrictions.
* Celery workers now prefetch fewer tasks by default to reduce memory usage and improve task distribution.
* Improved the recommended :ref:`running-granian` configuration and Docker container worker resilience for Weblate's WSGI workload.
* Deployment checks now detect corrupted PostgreSQL relation statistics.
* :ref:`Community diagnostics <alerts>` now show source-string screenshot coverage, recommend key translation-instruction topics, and distinguish inbound from outbound repository automation.
* User-provided links, such as those in comments, announcements, and profiles, are now underlined and use a higher contrast color.

.. rubric:: Bug fixes

* :ref:`Disabling password authentication <site-wide-user-management>` from site-wide user management now regenerates the user's personal API key by default.
* Category, project, and comment statistics now stay consistent after component topology and comment changes, and category metrics are collected correctly.
* Mercurial repository filenames beginning with a dash are now handled safely.
* URLs containing backslashes are now rejected as invalid.
* Protected outbound HTTP and Git connections now bind to validated public addresses; protected Git operations fail closed when clients cannot enforce that binding (:ghsa:`45m9-pf98-8jmq`).
* Permanent same-host Git HTTP redirects are now validated and stored as canonical component repository URLs.
* Self-service REST API e-mail changes are now restricted to verified addresses (:ghsa:`x84p-6892-473c`).
* REST API authorization now consistently protects internal accounts, restricted components, add-on configuration, component sharing, repository links, and review states.
* :ref:`Project backup imports <projectbackup>` now validate restored data before creating project state, skip repository-linked components the importer cannot access, and no longer load archive-supplied Mercurial configuration or shared-repository indirection (:ghsa:`f66g-8pcg-jm8r`, :ghsa:`327h-qqgm-qv55`).
* Rebuilding project translation memory no longer removes entries imported from files.
* Suggestion submission and rejection now reject excessively long suggestion text and rejection reasons.
* Restricted components are now available on Hosted Weblate when the billing plan permits private projects.
* Machine translation and translation memory AJAX lookups no longer disclose whether inaccessible unit IDs exist.
* :ref:`RSS feeds <rss>` no longer disclose change history from inaccessible projects or restricted components (:ghsa:`vvc6-wvqm-w5gc`).
* Authenticated legacy GitHub App webhooks can again trigger repository updates through the :ref:`generic GitHub webhook endpoint <code-hosting-github-notifications>`.

.. rubric:: Compatibility

* django-compressor is no longer used, and the ``COMPRESS_*`` settings have been removed.
* Legal document styling is now provided through an overridable template instead of Weblate's global stylesheet. See :ref:`legal-customization`.
* When :setting:`VCS_RESTRICT_PRIVATE` is enabled, Mercurial and Subversion repository hosts must be explicitly included in :setting:`VCS_ALLOW_HOSTS`; Git over HTTPS and SSH enforces connection address pinning without an allowlist entry.
* Outbound HTTP proxy configuration is limited to the per-protocol environment variables documented in :ref:`http-proxy`.
* Git SSH validates configured ``HostName`` and ``Port`` destinations before connecting; administrator SSH configuration remains trusted, and :setting:`SSH_EXTRA_ARGS` can override connection routing and address pinning.
* Git LFS object transfers are unsupported and disabled for Weblate-managed repositories; LFS-tracked files remain pointer files.
* The project and component ``credits`` REST API endpoints and their ``credits_url`` response fields have been replaced by scoped ``reports`` endpoints and ``reports_url``. Credits report generation is now asynchronous; clients need to submit a ``credits`` report, follow the returned task URL, and fetch the completed report. See :http:post:`/api/reports/`.
* The top-level ``languages`` field on user REST API responses has been removed; use ``profile.languages`` instead. See :ref:`api-user-profile`.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* There are changes in :file:`settings_example.py`, most notably the new ``STORAGES`` configuration and removal of the ``COMPRESS_*`` settings; please adjust your settings accordingly.
* Running :program:`weblate compress` is no longer necessary; :program:`weblate collectstatic --noinput` now prepares versioned static assets without clearing the static storage.
* NumPy is now a required dependency; review the updated :ref:`hardware requirements <hardware>` before upgrading.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.8.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/167?closed=1>`__.

Weblate 2026.7.1
----------------

*Released on July 10th 2026.*

.. rubric:: New features

* Added :setting:`INTERNAL_BOT_EMAIL_TEMPLATE` to customize internal bot e-mail addresses.

.. rubric:: Improvements

* Restricted components now show a status icon in component listings.
* Permission checks now reuse materialized team membership data from lightweight relation lookups.
* Documented that intermediate language files are hidden from language listings and can make target strings read-only.
* Component diagnostics now warn when regular :ref:`gettext` PO files are configured as monolingual PO files.
* Translation memory fuzzy lookups are now faster on large translation memories.
* Permission denied messages when saving translations, editing glossaries, or voting on suggestions now show more specific reasons.
* Comment notifications for strings you translated now also include strings you previously commented on or suggested translations for.
* Comments and suggestions now auto-watch the project when :guilabel:`Automatically watch projects on contribution` is enabled.
* Clarified Hosted Weblate repository access guidance in :doc:`/admin/code-hosting`.
* :ref:`search-strings` now includes filters for comments by the current user and separate source string comment lookups.
* Code-hosting account pages now consistently use :guilabel:`Code-hosting connections` and provider-neutral connected account wording.
* :ref:`discover-weblate` registration can now be started from the management interface without manually copying the activation token.
* :ref:`discover-weblate` can now be managed from a dedicated management panel, registration starts with discovery enabled, and protected projects are included in the listing.
* Updated the :ref:`mt-openai`, :ref:`mt-mistral`, and :ref:`mt-anthropic` model lists for currently supported models.

.. rubric:: Bug fixes

* Filtered translation and zen navigation now reuse a stable session result list, keeping positions and counts stable after translated strings leave the filter.
* Component priority icons are no longer shown on translation listings.
* :ref:`check-punctuation-spacing` no longer flags Markdown image markers as French punctuation and now shows which punctuation marks triggered the check.
* :ref:`addon-weblate.fedora_messaging.publish` received several reliability fixes.
* The :guilabel:`Things to check` panel no longer uses error highlighting for suggestions and other non-error translation states.
* Translation workflow customization now makes it clearer when per-language workflow settings are disabled until customization is enabled.
* Anonymous user permission caches are now isolated between requests.
* GitHub App setup now explains that a workspace is required instead of showing a permission error when no workspace exists.
* LLM automatic suggestion settings no longer show ``null`` for empty language-specific instructions.
* File format feature tables now better match actual format support, including descriptions, context, plural metadata, obsolete string removal, specialized file extensions, and merged variants.
* Accepting a project invitation now automatically adds the project to the user's watched projects.
* Dismissing a failing check no longer shows a JSON parsing error in the translation editor.
* Screenshot searches without an explicit field now match screenshot names only, and the search box links to the full screenshot search documentation.
* Anonymous and internal bot accounts can no longer be edited through generic user management.
* LLM machine translation suggestions now recover from more malformed structured JSON replies.
* Azure AI Translator settings now reject malformed region names before validating service connectivity.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* Weblate now requires the PostgreSQL ``btree_gist`` extension for translation memory lookups. The migration installs it automatically when the database user has sufficient privileges. Installations using a non-superuser database user should pre-create it before upgrading; see :ref:`dbsetup-postgres`.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.7.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/170?closed=1>`__.

Weblate 2026.7
--------------

*Released on July 1st 2026.*

.. rubric:: New features

* Added :ref:`check-safe-mdx`, :ref:`check-source-max-length`, and :ref:`check-accelerator` quality checks for :ref:`mdx` JSX expressions, source length limits, and accelerator key consistency.
* Added :ref:`mt-mistral` machinery integration for Mistral LLM automatic suggestions.
* Added :ref:`code-hosting-github-app-register` for connecting GitHub repositories through a Weblate GitHub App.
* :ref:`projectbackup` backups can now be created and downloaded via the :ref:`api`.
* Added file format parameters for translating individual YAML front matter values in :ref:`markdown` and :ref:`mdx` files and escaping formula-like values in :ref:`csv` files.
* Added an option to capitalize the text in status badge widgets.
* Added :ref:`workspace translation memory <memory-scopes>` with asynchronous scope backfill for existing translation memory entries.
* Added :wladmin:`analyze_translator_work` to estimate realistic daily translator throughput from change history.

.. rubric:: Improvements

* RTL editing and translation display now handle bidirectional text better, including Unicode isolate controls in the :ref:`visual-keyboard`.
* Management interface access control is now more fine-grained with dedicated site-wide permissions.
* Default commit and merge request message templates now use Conventional Commits, settings forms can restore installation defaults, and pull request messages use a compact language progress matrix.
* Documented :ref:`legal` customizations and added options to hide legal pages or disable document numbering.
* Expanded :doc:`security documentation </security/index>` for data residency, EU cloud sovereignty, release artifacts, supported versions, release verification, SBOMs, dependency handling, vulnerability reporting, hosted-service incident response, and self-hosted operator responsibilities.
* :ref:`addon-weblate.gettext.linguas` better detects ``LINGUAS`` file presence.
* :ref:`addon-weblate.gettext.xgettext` can now leave the xgettext language blank to let xgettext guess it from source file extensions.
* :ref:`addon-weblate.gettext.xgettext`, :ref:`addon-weblate.gettext.meson`, :ref:`addon-weblate.gettext.django`, and :ref:`addon-weblate.gettext.sphinx` can now keep source locations in generated POT files even when translated PO files omit locations.
* Add-ons installed at higher scopes are now shown on lower-scope add-on pages, and broad-scope add-ons can list affected components with compatibility details.
* :envvar:`WEBLATE_ALLOWED_ASSET_SIZE` is now available in Docker container.
* LLM automatic suggestions now use translated examples, language-specific instructions, richer glossary context, and structured placeholder context for more reliable output.
* Meta descriptions now better match single-project and self-hosted installations.
* Zen mode, filtered searches, nearby strings, translation form submissions, and add-on management pages now load more efficiently on large sites.
* Added :ref:`distribution-packaging` guidance for distribution maintainers.
* Large component imports now avoid duplicate translation-memory processing.
* :ref:`gettext` files can now be configured to remove obsolete strings on save, including during repository maintenance.
* :ref:`Bulk accepting suggestions <suggestions>` now confirms the number of affected suggestions, can approve them for reviewers, and processes the acceptance in the background.
* Committing large numbers of pending translations now queues browser requests in the background and avoids duplicate repository commit tasks.
* Change-event notification add-ons can now use presets for translation content events, all events, or selected individual events.
* :ref:`addon-weblate.fedora_messaging.publish` now validates secure broker connections and exposes delivery timing and topic prefix settings.
* Component diagnostics now sort entries by severity, color-code severity badges, and show the error count on the :guilabel:`Diagnostics` tab.
* :ref:`manage-performance` now shows PostgreSQL database disk usage next to server disk usage and warns when the database usage cannot be collected.
* :ref:`manage-performance` now shows PostgreSQL database disk usage next to server disk usage and warns when the database usage cannot be collected or there is not enough free space in the backup destination to store a database dump.
* The :ref:`search-replace` preview now keeps the search parameters editable so the query can be refined before applying replacements.

.. rubric:: Bug fixes

* :ref:`check-regex` and :ref:`check-placeholders` now enforce regular expression timeouts when evaluating source-string flags (:cve:`2026-62326`, :ghsa:`r52j-4vjp-q949`).
* Restricted component changes are no longer exposed through nested project, component, or translation API change endpoints (:cve:`2026-62249`, :ghsa:`92m8-wv36-prmx`).
* ZIP downloads, including :ref:`appstore` translation bundles, no longer follow child symbolic links outside the downloaded tree (:cve:`2026-61792`, :ghsa:`xwj4-fp82-r2rj`).
* Teams enforcing two-factor authentication now also withhold site-wide permissions from human members without 2FA configured (:cve:`2026-61790`, :ghsa:`x86c-ff69-cr2m`).
* Globally scoped HTML and AJAX object lookups no longer disclose object existence in private projects (:cve:`2026-55227`, :ghsa:`2p9g-x3cv-5hh4`).
* Team API access checks now prevent project managers from reading private-project team data or expanding scoped team assignments outside their allowed projects (:cve:`2026-55228`, :ghsa:`2q2q-jr9g-v9rf`).
* Malformed ``replacements`` flags no longer abort source length checks.
* Empty component lists are no longer exposed to users without component list management permission.
* Glossary handling no longer duplicates TBX terms or shows source-language terms in both translation columns.
* Duplicate string alerts now offer a cleanup action to remove repeated strings from translation files.
* :ref:`code-hosting-gerrit` review pushes can again include Gerrit push options in the target branch.
* Webhook target fallback matching is now stricter and reported in component diagnostics.
* Creating components linked with ``weblate://`` no longer waits on the shared repository lock during the request.
* Project and workspace translation license defaults now follow component and project licenses more closely.
* Component and category API ``PATCH`` requests no longer remove the category when the field is omitted.
* Document and translation-memory uploads now enforce :setting:`TRANSLATION_UPLOAD_MAX_SIZE`, and API document uploads validate file extensions.
* :ref:`check-rst-syntax` now detects inline roles wrapped in stray backticks.
* :ref:`check-safe-html` now efficiently detects changed placeholder-only HTML attribute values in translations.
* :ref:`check-max-size` no longer wraps text configured to fit on one line, checks source strings, and refreshes rendered previews after source edits.
* Bitmap widgets and :ref:`check-max-size` previews now use Matplotlib and no longer require Pango, Cairo, librsvg, or GObject Introspection.
* Repository reset and update history now keeps attribution, records remote update failures, and includes follow-up translation-file reconciliation.
* Updating repository URLs now validates compatible Git history without requiring an immediate successful merge.
* :ref:`auto-translation` no longer validates hidden component fields when using machine translation.
* :guilabel:`Strings marked for edit` links now include all strings needing editing, checking, or rewriting.
* Anonymous permission checks no longer fail when loading teams scoped to projects or workspaces.
* API project creation can again use the user's only eligible workspace when no explicit workspace is supplied.
* Git auto-maintenance is now disabled for Weblate-managed repositories to avoid concurrent detached maintenance jobs.
* Interrupted Git repository operations are now either recovered and recorded or surfaced as a repository alert.
* Watched translations on the dashboard now include category path segments.
* Unsupported upload levels now show an upload placeholder pointing to individual translations.
* Component API responses no longer expose repository export, push branch, or repository browser links to users without repository access.

.. rubric:: Compatibility

* :ref:`mt-deepl` now handles DeepL API versions internally, uses v3 for glossary management and language discovery, and no longer supports DeepL API v1.
* :ref:`addon-weblate.fedora_messaging.publish` topics now include category path segments, and broker settings are stored as an AMQP URL with existing host and SSL settings migrated automatically.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* There are changes in :file:`settings_example.py`, most notably in ``SOCIAL_AUTH_PIPELINE`` and ``SOCIAL_AUTH_DISCONNECT_PIPELINE``; please adjust your settings accordingly.
* Existing translation-memory entries are moved to scoped storage by a periodic Celery background task. Keep Celery running after the upgrade; translation-memory suggestions can be incomplete until the backfill finishes.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.7.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/166?closed=1>`__.

Weblate 2026.6.1
----------------

*Released on June 1st 2026.*

.. rubric:: Bug fixes

* Language-wide :doc:`/admin/announcements` no longer break language overview pages.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.6.1.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/169?closed=1>`__.

Weblate 2026.6
--------------

*Released on June 1st 2026.*

.. rubric:: New features

* :doc:`/admin/announcements` can now also be managed via the :ref:`api` for specific project languages.
* Team memberships can now be limited to selected languages for per-user translation permissions.
* Added :ref:`cost estimates <cost-estimate>` to translation reports.
* Added optional :ref:`OpenTelemetry tracing <collecting-errors>` for backend requests and tasks, and :ref:`Google Cloud Error Reporting <collecting-errors>` for handled server errors.
* Added :doc:`/admin/workspaces` to group related projects, with workspace project listings, workspace-scoped teams and project creation permissions, inherited workspace, project, and category defaults for selected component settings, and billing details when available.

.. rubric:: Improvements

* Docker containers can now configure :envvar:`WEBLATE_SAML_SECURITY_CONFIG` to customize SAML security settings, and adjust :setting:`WEBLATE_FORMATS` using :envvar:`WEBLATE_ADD_FORMATS` and :envvar:`WEBLATE_REMOVE_FORMATS`.
* Improved performance of the :ref:`check-inconsistent` check on large projects.
* Translation flag fields now use a tag-based editor with autocompletion and grouped suggestions for all known flags.
* :ref:`Contributor stats <stats>` now de-duplicate repeated work on the same string by default, with an option to count all changes.
* :doc:`/admin/code-hosting` now documents HTTPS access-token URLs and dedicated-user SSH URLs for accessing repositories, and :doc:`/admin/continuous` now explains why squash merging Weblate conflict-resolution pull requests can require a repository reset.
* :ref:`alerts` now include dismissible component diagnostics for community localization.
* :ref:`screenshots` now support bulk assignment from search or image text recognition results, make finding strings in uploaded images easier to discover, show source string coverage counts, and include advanced listing search.
* :ref:`sbom` release artifacts now include CISA 2025 document-level metadata.

.. rubric:: Bug fixes

* Outbound URL validation now rejects additional non-public targets (:cve:`2026-50127`, :ghsa:`vmfc-9982-2m45`).
* Project-language :doc:`/admin/announcements` no longer appear across the whole project.
* Hardened :http:post:`/api/screenshots/` access checks against private project enumeration.
* Registration-attempt account activity e-mails now link to password reset to help users finish account setup.
* :ref:`invite-user` links now work for signed-in users whose account owns the invited e-mail address.
* Searching for strings with content changes without a recorded author now supports ``changed_by:""``, and combined change filters now apply to the same change event.
* Gitea and Forgejo pull requests no longer reconfigure existing fork remotes to point to the source repository.
* Project and category language translation sessions now keep strings grouped by component priority and show component switch warnings reliably.
* Engage page task links now stay centered and show the target translation language.
* Gettext POT update add-ons now rescan translations after committing updated POT and PO files.
* Git repositories now update branches correctly when the remote also has a tag with the same name.
* Conflicting repository setup alerts now allow same-branch direct pushes.
* Obsolete cleanup schedules are now removed from Celery beat during upgrade.
* Translation pages for workspace projects no longer crash when workspace fields are deferred.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* There is a change in :setting:`django:INSTALLED_APPS`; ``weblate.workspaces`` should be added.
* The database migrations might take longer on larger instances.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.6.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/165?closed=1>`__.

Weblate 2026.5
--------------

*Released on May 15th 2026.*

.. rubric:: New features

* Added :ref:`mdx` support for translating Markdown text while preserving JSX syntax, with :ref:`file_format_params` shared with :ref:`markdown` for line wrapping, code blocks, front matter, and placeholder handling.
* Added extended :ref:`LLM translation context <llm-translation-context>` for automatic suggestions, covering string context, explanations, secondary-language translations, plurals, failing checks, and placeholders.
* Added a digest-only translation activity summary notification, see :ref:`notifications`.
* :ref:`CSV <csv>` and :ref:`XLSX <xlsx>` downloads in :ref:`download` now export plural strings as separate plural-form rows that can be imported back.
* Added Gettext PO and POT :ref:`file_format_params` to control whether Weblate updates the ``Language-Team``, ``Last-Translator``, ``X-Generator``, and ``Report-Msgid-Bugs-To`` headers.
* Added a :ref:`backup-management-command` to run configured backup services synchronously.
* The translation memory lookup API can now skip fuzzy matching with the ``exact`` query parameter.
* Added :ref:`addon-weblate.cdn.files` to publish translation files to the configured CDN.

.. rubric:: Improvements

* Using DOS line endings can now be configured using the ``dos_eol`` :ref:`file_format_params`.
* :ref:`mt-openai` and :ref:`mt-alibaba` no longer require their vendor Python SDKs.
* Audited project and component setting changes are now recorded in history.
* Gerrit review pushes now use :ref:`component-push_branch` as the target branch.
* Weblate now checks whether :setting:`CACHE_DIR` allows executing generated helper files.
* The :ref:`sbom` is now generated during release and published as a versioned release asset instead of being stored in the source repository.
* The translating page now separates screenshots from string information, collapses rarely used string details, and groups glossary and screenshot actions more consistently.
* Project access management now paginates users and better explains site-wide automatic team assignments.
* Added provider-oriented code-hosting documentation and Gettext-style :ref:`plural-formula` guidance.
* The Python wheel no longer ships source translation catalogs, test files, or deployment example files, reducing the installed package size.
* The engage page now highlights actionable translation task buckets for newcomers.
* :ref:`RSS feeds <rss>` can now use the same filters as the changes browsing page.
* :ref:`addon-weblate.gettext.django` now supports gettext PO files used as templates when they are excluded by the language filter.
* Reworked :doc:`/security/threat-model` into a contract-style document.

.. rubric:: Bug fixes

* Hardened search previews and :ref:`machine-translation` suggestion origins against XSS, and stopped exposing database error details in upload failures (:cve:`2026-45106` / :ghsa:`6wxc-8mgq-w26m`).
* Screenshot URL uploads, remote HTML extraction in :ref:`addon-weblate.cdn.cdnjs`, and URL health-check redirects now reject internal or non-public targets by default.
* Gerrit review pushes now reject target branches containing push options, track the target branch before invoking ``git-review``, and suggest short branch names when full refs are supplied.
* Category :doc:`/admin/announcements` no longer appear across the whole project, and translation announcement deletion now honors language-scoped permissions.
* Merge request pushes now refresh stale fork remotes after changing repository hosting.
* Plural counts parsed from translation file headers are now bounded, and plural formulas are rejected when they can evaluate outside the configured plural form range.
* :ref:`project-api` expiring today now remain valid until the end of the day.
* Malformed ALTCHA CAPTCHA submissions and repository URLs in webhook payloads no longer cause server errors.
* :ref:`check-placeholders` now merges overlapping non-nested spans from multiple flags.
* :ref:`backup` logs no longer include OpenSSH post-quantum key exchange warnings from remote Borg connections.
* Category repository paths are now handled more safely during cleanup and moves.
* Locked component pages now show an unsubscribe action after subscribing to unlock notifications.
* :ref:`projectbackup` imports now restore in the background to avoid web worker memory limits.

.. rubric:: Compatibility

* The ``dos-eol`` flag is no longer supported. Use the ``dos_eol`` :ref:`file_format_params` instead.
* The registration CAPTCHA now uses the ALTCHA widget v3 protocol with Argon2id proof-of-work.
* The ``set_language_team`` project attribute has been replaced with the ``po_set_language_team`` file format parameter at the component level; see :ref:`file_format_params`.
* Weblate now uses calendar versioning for releases, see :ref:`release-cycle`.
* Weblate now uses stricter dependency version constraints to better control runtime environment.

.. rubric:: Upgrading

Please follow :ref:`generic-upgrade-instructions` in order to perform update.

* The ``ALTCHA_MAX_NUMBER`` setting has been replaced by :setting:`ALTCHA_COST`, :setting:`ALTCHA_MEMORY_COST`, and :setting:`ALTCHA_PARALLELISM`; please adjust your settings accordingly.
* The upgrading policy was changed, and upgrades are only supported from the current or previous calendar year.
* The ``COMMENT_CLEANUP_DAYS`` and ``SUGGESTION_CLEANUP_DAYS`` settings are migrated once to site-wide :ref:`addon-weblate.removal.comments` and :ref:`addon-weblate.removal.suggestions` add-ons; configure those add-ons instead.

.. rubric:: Contributors

.. include:: /changes/contributors/2026.5.rst

`All changes in detail <https://github.com/WeblateOrg/weblate/milestone/162?closed=1>`__.
