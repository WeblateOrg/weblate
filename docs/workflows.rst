.. _workflows:

Translation workflows
=====================

Using Weblate raises quality, reduces manual work, and brings everyone
involved in the localization process closer to each other.
It is up to you to decide how many of Weblate features you want to make use of.

The following is not a complete list of ways to configure Weblate.
You can base other workflows on the examples listed here.

.. index:: ! workflow settings

.. _workflow-customization:

Per-language workflow settings
------------------------------

In addition to configuration at :ref:`project` and :ref:`component` (as
:ref:`project-translation_review`, :ref:`component-enable_suggestions`,
:ref:`component-suggestion_voting`, and
:ref:`component-suggestion_autoaccept`), the translation workflow can be
customized per language.

Site-wide workflow customization can be done while :ref:`changing-languages`.

To change workflow settings for one language in a project, open the target
language's page in the project, choose :guilabel:`Settings`, and enable
:guilabel:`Customize translation workflow for this language in this project`.
This requires permission to edit project settings.

Review and suggestion settings can be overridden, the only limitation is that
:ref:`project-translation_review` needs to be turned on and can only be
disabled in the per-language customization.

The first existing setting applies:

1. Project-language customization
2. Language customization
3. The project/component settings

.. note::

   Please be careful when using site-wide override as that applies to all
   projects (unless they have own overrides for a given language).

.. index:: ! custom source language

.. _workflow-source-language:

Custom source language
++++++++++++++++++++++

.. versionadded:: 2026.10

Select :guilabel:`Source language` in a project's language workflow settings to
translate from another language in the same project. For example, you can
translate a regional language variant from its parent language. Leave the
selection empty to use the component's source language.

The selected language's translation is displayed as the source in the editor
and used for translation checks, automatic translation, and translation memory.
The original source strings and file identifiers remain unchanged.

Changing a parent translation marks its translated children as needing editing.
Children are read-only while their parent is untranslated or needs editing,
including when reviews are disabled. A parent that is translated (waiting for
review) or approved permits editing. This restriction also applies through
multiple levels of parent languages. Languages cannot depend on themselves or
form a cycle.

If a component lacks the selected language or a matching string, its children
are read-only until that source becomes available. Weblate preserves their
translations and the configured source language; it does not fall back to the
component source. Clearing the setting or selecting the component source language
restores the canonical source. Moving a component applies the destination
project's workflow settings. Changing workflow settings updates affected strings
and their editing restrictions before returning; on large projects, this can
delay translation edits. Expensive quality checks run in background batches
after the settings are saved. Their warnings and check statistics can take
longer to reflect the new source language.

Languages selected as custom sources cannot be deleted until these workflow
settings are cleared or changed to another language.

This setting can only be configured per project and language. Existing
:ref:`intermediate language <component-intermediate>` configuration continues to
control the component source.

Workflow changes affect new translation-memory updates. Previously stored source
and target pairs remain subject to the existing translation-memory retention
and cleanup settings. A missing source does not create an active memory entry.

.. _workflow-language-restrictions:

Limiting translation languages
++++++++++++++++++++++++++++++

Several settings can limit translation languages. They address different
stages of the translation lifecycle and can be combined:

Control requests for languages that do not exist yet
    Configure :ref:`project-new-lang` at workspace, project, category, or
    component level. Categories and components can inherit this setting; see
    :ref:`workspace-inherited-settings`. You can let users contact maintainers,
    point them to translation instructions, create the language file
    automatically, or disable adding new translations.

    Project admins can still add a translation when Weblate can create its
    file. For components that do not inherit the project setting, change
    :ref:`component-new_lang` individually or automate the changes using
    :http:patch:`/api/components/(string:project)/(string:component)/`.

    To allow existing project languages while requesting approval for new ones,
    select :guilabel:`Create existing project languages; contact maintainers for new languages`.
    A language qualifies when any non-glossary component in the project has a
    target translation for it, even with no translated strings. Source-only
    languages and glossary translations do not qualify. This applies across
    categories, including shared components and components the contributor cannot
    access.

    Maintainers approve a language by creating its first target translation.
    Removing the last qualifying translation removes eligibility. Component
    overrides that allow unrestricted language creation can also introduce an
    eligible language. Project and category submissions use the languages present
    at the start of the operation, so component processing order does not affect
    the result.

    Project and category submissions modify only components owned by that project
    or category. To add a language to a shared component, use its own language
    creation page; the owning project's eligibility and permissions apply there.

    The REST translation creation endpoint returns HTTP 403 for languages requiring
    approval; submit these requests through the web interface. The permission to
    add several languages does not bypass this policy. Maintainers and trusted
    add-ons retain their existing creation permissions, and repository file
    discovery is unaffected.

    Disabling new translations controls user requests. It does not stop
    discovery of translation files added to the repository or
    :ref:`automatic glossary language synchronization <glossary-language-sync>`.

Limit which translation files Weblate discovers or creates
    Configure :ref:`component-language_regex` on each component. For example,
    ``^(de|en|fr)$`` limits the component to translation files whose language
    code is ``de``, ``en``, or ``fr``. The filter applies while scanning the
    component file mask and when creating a new translation file; it does not
    change permissions for translations that are already present.

    Language filters are configured per component, with no project-wide
    language allowlist. To apply a filter across many components, automate the
    changes using
    :http:patch:`/api/components/(string:project)/(string:component)/`.

Grant translation access only for selected languages
    Use :ref:`language-scoped teams <custom-acl>` when different users should be
    able to translate different languages. A team can only grant permissions,
    so remove any broader translation permission that would otherwise apply to
    the same users.

Restrict direct editing of an existing language
    Open the language settings in the project, enable
    :guilabel:`Customize translation workflow for this language in this project`,
    and turn on :guilabel:`Restrict direct editing`.

    Users with the :guilabel:`Edit string when suggestions are enforced`
    permission can continue editing directly. Other users can add suggestions
    when :guilabel:`Turn on suggestions` is enabled. Turn off suggestions as
    well to make the language editable only by privileged users.

    The restriction can also be configured site-wide while
    :ref:`changing-languages`. A project-language customization takes
    precedence over the site-wide language setting.

Use suggestion voting
    Turn on :guilabel:`Suggestion voting` to let users vote on suggestions.
    Voting alone does not restrict direct editing. A positive
    :guilabel:`Automatically accept suggestions` threshold also requires users
    without the :guilabel:`Edit string when suggestions are enforced`
    permission to submit suggestions. Use :guilabel:`Restrict direct editing`
    when this restriction should not depend on automatic acceptance.

.. seealso::

   * :ref:`component-new_lang`
   * :ref:`component-language_regex`
   * :ref:`custom-acl`

Translation access
------------------

The :ref:`access control <access-control>` is not discussed in detail as a whole in
the workflows, as most of its options can be applied to any workflow.
Please consult the respective documentation on how to manage access to
translations.

In the following chapters, *any user* means a user who has access to the
translation. It can be any authenticated user if the project is public, or a user
with :guilabel:`Translate` permission to the project.

.. _states:

Translation states
------------------

Each translated string can be in one of the following states:

Untranslated
    Translation is empty, it might or not be stored in the file, depending
    on the file format.
Needs editing
    Translation needs editing, this is usually the result of fuzzy matching or translator action.
    Depending on the file format it might be marked as needing edit (for example as it gets a ``fuzzy`` flag in the gettext file).
Needs rewriting
   Translation needs to be rewritten because of a source string change.
Needs checking
   State used for source/template strings that need developer review. It is
   typically set for new source strings imported from the VCS when the
   Source edit addon is enabled, or when the :ref:`check-source-issue` check
   is enforced on a writable source string.
Translated / Waiting for review
    Translation is made. The translated state is shown as "Waiting for review" if reviews are enabled.
Approved
    Translation has been approved in the review. It can no longer be changed by
    translators, but only by reviewers. Translators can only add suggestions to
    it.

    This state is only available when reviews are enabled.
Read-only
    String is read-only as a result of having ``read-only`` :ref:`flag
    <custom-checks>`, being a non-editable source string, or marked such in the
    translation file.
Suggestions
    Suggestions are stored in Weblate only and not in the translation file.

The states are represented in the translation files when possible. A state
change only rewrites the file when the format can represent the change or when
it makes pending content eligible for commit under the :ref:`project-commit_policy`.

.. hint::

   If the file format you use does not support storing states, you might want
   to use the :ref:`addon-weblate.flags.same_edit` add-on to flag unchanged strings
   as needing rewriting.

.. note::

   The :ref:`project-commit_policy` determines which translation states are stored in the file.

.. seealso::

   * :ref:`fmt_capabs`
   * :ref:`workflows`


Direct translation
------------------
The most common setup for smaller teams, where anybody can translate directly.
This is also the default setup in Weblate.

* *Any user* can edit translations.
* Suggestions are optional ways to suggest changes, when translators are not
  sure about the change.

+----------------------------------+-------------+------------------------------------+
| Setting                          | Value       | Note                               |
+==================================+=============+====================================+
| Enable reviews                   | off         | Configured at project level.       |
+----------------------------------+-------------+------------------------------------+
| Enable suggestions               | on          | Useful for users to be able        |
|                                  |             | to suggest when they are not sure. |
+----------------------------------+-------------+------------------------------------+
| Suggestion voting                | off         |                                    |
+----------------------------------+-------------+------------------------------------+
| Automatically accept suggestions | 0           |                                    |
+----------------------------------+-------------+------------------------------------+
| Translators group                | `Users`     | Or `Translate` with                |
|                                  |             | :ref:`per-project access control   |
|                                  |             | <manage-acl>`.                     |
+----------------------------------+-------------+------------------------------------+
| Reviewers group                  | N/A         | Not used.                          |
+----------------------------------+-------------+------------------------------------+


.. _peer-review:

Peer review
-----------

With this workflow, anybody can add a suggestion, which needs approval
from additional members before it is accepted as a translation.

* *Any user* can add suggestions.
* *Any user* can vote for suggestions.
* Suggestions become translations when given a predetermined number of votes.

+---------------------------------+-------------+------------------------------------+
| Setting                         | Value       | Note                               |
+=================================+=============+====================================+
| Enable reviews                  | off         | Configured at project level.       |
+---------------------------------+-------------+------------------------------------+
| Enable suggestions              | on          |                                    |
+---------------------------------+-------------+------------------------------------+
| Suggestion voting               | on          |                                    |
+---------------------------------+-------------+------------------------------------+
| Automatically accept suggestions| 2           | You can set higher value to        |
|                                 |             | require more peer reviews.         |
+---------------------------------+-------------+------------------------------------+
| Translators group               | `Users`     | Or `Translate` with                |
|                                 |             | :ref:`per-project access control   |
|                                 |             | <manage-acl>`.                     |
+---------------------------------+-------------+------------------------------------+
| Reviewers group                 | N/A         | Not used, all translators review.  |
+---------------------------------+-------------+------------------------------------+

.. _reviews:

Dedicated reviewers
-------------------

With dedicated reviewers you have two groups of users, one able to submit
translations, and one able to review them to ensure translations are
consistent and that the quality is good.

* *Any user* can edit unapproved translations.
* *Reviewer* can approve / unapprove strings.
* *Reviewer* can edit all translations (including approved ones).
* Suggestions can also be used to suggest changes for approved strings.

+---------------------------------+-------------+------------------------------------+
| Setting                         | Value       | Note                               |
+=================================+=============+====================================+
| Enable reviews                  | on          | Configured at project level.       |
+---------------------------------+-------------+------------------------------------+
| Enable suggestions              | on          | Useful for users to be able        |
|                                 |             | to suggest when they are not sure. |
+---------------------------------+-------------+------------------------------------+
| Suggestion voting               | off         |                                    |
+---------------------------------+-------------+------------------------------------+
| Automatically accept suggestions| 0           |                                    |
+---------------------------------+-------------+------------------------------------+
| Translators group               | `Users`     | Or `Translate` with                |
|                                 |             | :ref:`per-project access control   |
|                                 |             | <manage-acl>`.                     |
+---------------------------------+-------------+------------------------------------+
| Reviewers group                 | `Reviewers` | Or `Review` with                   |
|                                 |             | :ref:`per-project access control   |
|                                 |             | <manage-acl>`.                     |
+---------------------------------+-------------+------------------------------------+

Turning on reviews
------------------

Reviews can be turned on in the project configuration, from the
:guilabel:`Workflow` subpage of project settings (to be found in the
:guilabel:`Operations` → :guilabel:`Settings` menu):

.. image:: /screenshots/project-workflow.webp

Per-language reviews
++++++++++++++++++++

To require review only for selected languages, first turn on
:ref:`project-translation_review` for the whole project. Then open each
project language page that should use different behavior, enable
:guilabel:`Customize translation workflow for this language in this project`,
and turn :guilabel:`Enable reviews` off for languages that should not require
review.

Reviewers also need review access for the same language. Add them to a team
whose roles include :guilabel:`Review strings`, and limit that team or the
user membership to the language they should review. See :ref:`manage-acl` and
:ref:`custom-acl` for language-scoped access setup.

If approval buttons are not visible, check both parts of the setup: reviews
have to be enabled for that translation, and the signed-in user has to have
review permission for that language.

.. _machine-translation-workflows:

Machine translation and LLM workflows
-------------------------------------

Machine translation services, including large language model (LLM) services,
can assist human translators or generate translations for them to edit or
approve. Choose a workflow based on when humans should check the generated
text and when it should reach the repository.

First, configure the services under :guilabel:`Translation services` in the
project settings or site administration; see :ref:`machine-translation-setup`.
For LLM services, see :ref:`llm-translation-context` for the context and
instructions used to guide translation.

To process strings in bulk, run :ref:`auto-translation`, select
:guilabel:`Machine translation` as the source, and choose the services to use.
For ongoing automation, configure the
:ref:`addon-weblate.autotranslate.autotranslate` add-on on the component with
the same source and desired mode. Use the query ``state:empty`` to fill empty
translations without replacing existing human work; see :ref:`search-strings`.

Human translation assisted by services
++++++++++++++++++++++++++++++++++++++

Use this workflow when translators should choose when to use machine
translation for each string.

Translators consult the :ref:`machine-translation` tab in the editor, choose a
service result, edit it as needed, and save the translation. These service
results are distinct from stored suggestions awaiting acceptance: a human
decides what to save. This workflow does not require the Automatic translation
add-on and can be combined with :ref:`reviews`.

Service translation with human editing
++++++++++++++++++++++++++++++++++++++

Use this workflow to fill translations automatically and let humans improve
them directly.

* Select :guilabel:`Add as translation` as the automatic translation mode.
* Turn off :ref:`project-translation_review` and allow translators to edit
  directly, as in the direct translation workflow.
* Set :ref:`project-commit_policy` to
  :guilabel:`Commit all translations regardless of quality`.

The service output becomes a translation that humans can edit in the usual
editor. It can be committed to the repository without human approval.

For machine drafts that should remain visibly unfinished, choose
:guilabel:`Add as "Needing edit"` instead. Humans edit these drafts and clear
the :guilabel:`Needs editing` state when finished. To keep unfinished drafts
out of repository commits, set :ref:`project-commit_policy` to
:guilabel:`Skip translations marked as needing editing`.

Service suggestions with human acceptance
+++++++++++++++++++++++++++++++++++++++++

Use this workflow when humans should check service output before it becomes
a translation.

* Select :guilabel:`Add as suggestion` as the automatic translation mode.
* Turn on :ref:`component-enable_suggestions`, turn off
  :ref:`component-suggestion_voting`, and set
  :ref:`component-suggestion_autoaccept` to ``0``.
* Leave :ref:`project-translation_review` off for a single acceptance step.
  Give the people checking suggestions permission to accept them; see
  :ref:`manage-acl`.

Humans check the stored suggestions and accept suitable ones, or edit the
proposed text before saving a translation. Suggestions are stored only in
Weblate and do not enter translation files until accepted as translations.
Accepting a suggestion is separate from approving a translation in the
:ref:`dedicated review workflow <reviews>`.

Service translation with review and a quality gateway
+++++++++++++++++++++++++++++++++++++++++++++++++++++

Use this workflow when humans should edit machine translations in Weblate,
but only reviewer-approved translations should reach the repository.

* Select :guilabel:`Add as translation` as the automatic translation mode.
* Turn on :ref:`project-translation_review` and assign translators and
  reviewers as described in :ref:`reviews`.
* Set :ref:`project-commit_policy` to
  :guilabel:`Only include approved translations`.

Generated translations appear as :guilabel:`Waiting for review`. Translators
can edit them, and reviewers check and approve the finished translations.
Only after approval are these translations eligible for repository commits.
Translators can suggest further changes to approved strings, while reviewers
can edit them directly.

Enabling reviews alone does not keep unapproved translations out of commits.
The translation quality filter provides that gateway. Keep reviews enabled
for every language that should follow this workflow; check any
:ref:`workflow customization <workflow-customization>` overrides.

AI-assisted quality evaluation
++++++++++++++++++++++++++++++

Use the :ref:`addon-weblate.ai.quality` add-on to check existing human or
machine translations for accuracy, fluency, terminology, style, and formatting.
It records quality checks without editing translations or approving them.

Configure an LLM service under :guilabel:`Translation services`, then install
:guilabel:`AI quality evaluation` and select the :guilabel:`Evaluation service`.
Choose a query to limit the translations evaluated. Run the add-on manually,
choose an :guilabel:`Evaluation frequency`, or enable evaluation after
translation changes or repository updates. Installation does not run evaluation.
See the add-on documentation for provider costs and the data sent to the service.

Translators and reviewers can inspect the findings in the editor or search for
checks such as ``check:ai_accuracy``. Correct the translation or ignore a finding
when appropriate. Combine this with :ref:`reviews` when human approval is
required; AI evaluation does not replace approval or change the translation
quality filter used for repository commits.

The component's :guilabel:`Diagnostics` recommends the add-on when an LLM service
is configured. If the selected service becomes unavailable, an error diagnostic
links maintainers to the installed add-on's configuration.

The add-on activity log shows failure reasons and counts the translation units
in failed batches. If the service fails before any batch starts, the activity
shows an error with zero failed units. The Weblate system log records details
for each failure, such as the HTTP status returned by the service.

.. _translation-reuse-workflow:

Reusing existing translations
-----------------------------

Use existing translations to bootstrap a new language or component, then
have humans adapt matches and fill the remaining gaps.

Run :ref:`auto-translation` with :guilabel:`Other translation components`
as the source, or select the :ref:`translation-memory` service under
:guilabel:`Machine translation`. Choose whether matches become translations,
drafts needing editing, or suggestions using the modes described above. Use
``state:empty`` to preserve existing translations. The
:ref:`addon-weblate.autotranslate.autotranslate` add-on can apply this reuse
automatically as strings arrive.

For ongoing consistency, :ref:`translation-propagation` can copy edits to
matching strings across components in the same project. Propagation happens
while translating; it does not copy translations merely loaded from the
repository. See :ref:`translation-consistency` for its requirements and for
checks that help humans resolve differences.

.. _source-quality-gateway:

Quality gateway for the source strings
--------------------------------------

The original source language strings usually come from developers, since they
write the code and provide the initial strings. However, developers are often
not native speakers of the source language and do not provide the desired
quality of the source strings. The intermediate translation can help you
address this - there is an additional quality gateway for the strings between
developers and translators.

By setting the :ref:`component-intermediate`, this file is used for translating
strings to the source language by translators/editors while it is owned by the
developers (often using arbitrary languages such as ``en_devel``). Once this
stage is done, strings are available for translations to target languages,
based on what is now a polished source language stored in the
:ref:`component-template`.

.. graphviz::

    digraph translations {
        graph [fontname = "sans-serif", fontsize=10];
        node [fontname = "sans-serif", fontsize=10, margin=0.1, height=0, style=filled, fillcolor=white, shape=note];
        edge [fontname = "sans-serif", fontsize=10];

        subgraph cluster_dev {
            style=filled;
            color=lightgrey;

            label = "Development process";

            "Developers" [shape=box, fillcolor="#144d3f", fontcolor=white];
            "Developers" -> "Intermediate file";
        }

        subgraph cluster_l10n {
            style=filled;
            color=lightgrey;

            label = "Localization process";

            "Translators" [shape=box, fillcolor="#144d3f", fontcolor=white];
            "Editors" [shape=box, fillcolor="#144d3f", fontcolor=white];

            "Editors" -> "Monolingual base language file";
            "Translators" -> "Translation language file";
        }



        "Intermediate file" -> "Monolingual base language file" [constraint=false];
        "Monolingual base language file" -> "Translation language file" [constraint=false];

    }

.. seealso::

   * :ref:`component-intermediate`
   * :ref:`component-template`
   * :ref:`bimono`

.. _secondary-language-workflow:

String consolidation using secondary language
---------------------------------------------

When :ref:`component-intermediate` cannot be used to consolidate the strings,
you can choose one of the translations to act as a secondary language. The
language can be configured in a project (:ref:`project-secondary_language`) or in a
component (:ref:`component-secondary_language`). It is then shown to the
translators while translating (see :ref:`secondary-languages`) and can be
optionally used as a source for machine translations (see
:ref:`mt-sources`).

This setup can be useful with mixed language source strings and consolidating
them into a single translation, which is then used as a baseline for other work.

.. _source-reviews:

Source strings reviews
----------------------

With :ref:`project-source_review` enabled, choose :guilabel:`Report issue with the source string`
when adding a comment. Weblate records the report on the source string used
for your translation, including an intermediate source language if configured.

For both monolingual and bilingual formats, search for ``check:source_issue``
to find strings with the :ref:`check-source-issue` check. Review the comments
and correct the source in Weblate or in the upstream repository.
Resolve each report when you have addressed it. Resolving or deleting the
last open report clears the check. Editing the text alone keeps the report open.

Reporting an issue preserves approval by default. To reopen editable strings
automatically, add :guilabel:`Reported source issue` to
:ref:`component-enforced_checks`. Reviewers must approve these strings again
after resolving the reports.

.. seealso::

   * :ref:`bimono`
   * :ref:`reviews`
   * :ref:`labels`
   * :ref:`user-comments`
