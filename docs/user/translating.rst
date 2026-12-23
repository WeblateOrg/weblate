Translating using Weblate
=========================

Thank you for your interest in translating with Weblate!
If you are new here, follow :ref:`translator-start` for a guided first contribution.

Generally, there are two most used modes of translation:

* Project accepts direct translations
* Project accepts the suggestions made by users.

Sometimes, anonymous suggestions are accepted as well.

There are more translation workflows detailed in :ref:`workflows`.

Projects, or the components in them are either visible to everyone,
or only to a certain group of translators.

.. seealso::

   * :ref:`access-control`
   * :ref:`workflows`

Translation projects
--------------------

Translation projects hold related components; resources for the same software, book, or project.

.. image:: /screenshots/project-overview.webp

.. _strings-to-check:

Translation links
-----------------

Having navigated to a component, a set of links lead to its actual translation.
The translation is further divided into individual checks, like
:guilabel:`Untranslated strings` or :guilabel:`Unfinished strings`.
If the whole project is already translated without any errors, :guilabel:`All strings`
is still available. Alternatively you can use the :doc:`Search </user/search>` feature
to find a specific string or term.


.. image:: /screenshots/strings-to-check.webp

.. _suggestions:

Suggestions
-----------

.. note::

    Actual permissions might vary depending on your Weblate configuration.

Anonymous users (by default) can only forward suggestions. Doing so is still
available to signed-in users, in cases where uncertainty about a translation
arises, prompting other translators to review it. Any user can clone an existing
suggestion into the translation fields, including plural forms, and use it
as the basis for a new suggestion or translation.

All suggestions are scanned on a daily basis to remove duplicates and
those matching current translations.

Quality check badges shown beside suggestions share a CPU budget for the page.
If the budget runs out, Weblate marks the remaining checks as incomplete.
Accepting suggestions still runs the full checks.

If you have the :guilabel:`Accept suggestions` permission, you can bulk accept
all suggestions from a specific user by clicking the account check icon next
to their suggestion. This is useful for quickly processing suggestions from
trusted contributors. Suggestions failing quality checks are skipped and
remain for manual review. Weblate shows the number of matching suggestions for
confirmation and processes the acceptance in the background. If you can review
the translation, you can accept and approve the suggestions in the same step.

Bulk acceptance selects suggestions from that user only for the current language
in the current component. It does not select suggestions in other languages or
components, even within the same project. For example, when translating a
component into French, bulk acceptance selects only that user's French
suggestions in that component.

.. _user-comments:

Comments
--------

Three types of comments can be posted:

* for translations
* for source strings
* for reporting source string bugs when this functionality is turned on using :ref:`project-source_review`.

Choose the suitable type for the topic you want to discuss.
Source string comments are in any event good for providing feedback on
the original string, for example that it should be rephrased, or to ask
questions about it.

Markdown syntax can be used in all comments, as well as mentioning other
users by using ``@username``. Use the :guilabel:`Preview` tab above the comment
field to see how the Markdown and mentions will render before posting. Mention a
maintainer or another translator when you need them to see a follow-up
question; they can reply in the same :guilabel:`Comments` tab.

Weblate links each mention to the account that owns the username when you
post the comment. The text stays as written, even if the user later changes
their username or removes their account. You can follow the link if you have
permission to view the profile. Unknown usernames stay as plain text.

Project backups store the comment text without the account links. When restoring
a backup, Weblate looks up the usernames again on the destination server.

To find comments again, open your :ref:`user-profile`; the comment count links
to your comment activity. To find strings with comments by a specific user, use
:doc:`/user/search`. For example, ``comment_author:USERNAME`` finds strings
with comments by that user, and ``source_comment_author:USERNAME`` finds
strings with source string comments by that user. When you are signed in, the
search filter menu also includes shortcuts for comments by you and source
comments by you.

.. seealso::

   * :ref:`report-source`
   * :ref:`source-reviews`
   * :ref:`project-source_review`

Variants
--------

Variants are used to group different-length variants of a string.
The frontend of your project can then utilize different strings
depending on the size of a screen or window.

.. seealso::

   * :ref:`variants`
   * :ref:`glossary-variants`

Labels
------

Labels are used to categorize strings within a project to further customize the
localization workflow (for example to define categories of strings).

To find strings marked as automatically translated by :ref:`auto-translation`,
search for ``is:automatically-translated``.

.. seealso::

    :ref:`labels`

.. _translating:

Translating
-----------

On the translation page, the source string and an editing area for its translation are shown.
Should the translation be plural, multiple source strings and editing areas are
shown, each described and labeled in the amount of plural forms the translated language has.

The labels include example counts for each plural form. A range such as
``10–20`` includes both endpoints. If the editor shortens the list to fit,
open the translation's :guilabel:`Overview` tab to see all the selected examples.

Special whitespace characters are marked in red and indicated with grey symbols.
Consecutive spaces are also marked in red to flag a potential formatting issue.
Long runs of spaces in displayed strings share a single outline. The editor
uses plain text for long translations and restores highlighting when the text
is shortened.

Various bits of extra info can be shown on this page, most of which coming from the project source code
(like context, comments or where the message is being used).
Translation fields for any secondary languages translators select in the preferences will be shown
(see :ref:`secondary-languages`) above the source string.

Below the translation, translators will find suggestions made by others, to be accepted (✓),
accepted with changes (✏️), bulk accepted for a specific user (👤✓),
cloned into the translation fields (📑) or deleted (🗑).

.. _translating-special-text:

Translating special text safely
+++++++++++++++++++++++++++++++

Some source strings contain text that the application interprets at runtime.
Translate the human-readable parts, but keep technical markers intact unless
the project instructions say otherwise.

Placeholders and format strings
    Keep variables such as ``%s``, ``%1$d``, ``%(name)s``, ``{count}``,
    ``{{ value }}``, or similar markers in the translation. Named placeholders
    describe the inserted value, but the names themselves are not translated.
    You can usually reorder numbered or named placeholders to fit the target
    language. Use the placeable copy shortcuts to insert them without typing
    mistakes.
Markup
    Keep HTML and XML tags, tag names, and attribute names unchanged. Translate
    the visible text between tags and any attribute value that is meant for
    users, for example alternative text or a tooltip, when it appears as part
    of the translatable string. Make sure opening and closing tags still match
    after reordering the sentence.
Program syntax
    Leave function names, commands, environment variables, spreadsheet
    functions, SQL keywords, and similar program syntax untranslated unless the
    project explicitly documents a localized form.
Punctuation and whitespace
    Preserve punctuation and spaces that affect the interface, such as
    trailing colons, ellipses, leading or trailing spaces, and punctuation next
    to placeholders. Follow the target language's typography when it differs
    from the source, and use comments when a source punctuation choice looks
    wrong.
Accelerators
    Menu labels can mark keyboard accelerators with characters such as ``&``,
    ``_``, or ``~``. When the source has an accelerator, keep one in the
    translation. Choose a readable key in the translated label and avoid
    obvious conflicts with nearby menu items or buttons.
Plural forms
    Translate each plural field Weblate shows. Do not combine forms into a
    single construction such as ``file(s)`` unless that is correct for the
    target language and project. If the source string uses an ambiguous plural,
    report it with a source string comment or review.

Weblate quality checks catch many technical mistakes in placeholders, markup,
punctuation, whitespace, and plural forms. They do not replace translator
judgment, so use :ref:`source-context`, :doc:`/user/glossary`, and
:ref:`user-comments` when the source text needs clarification.

.. seealso::

   * :doc:`/user/checks`
   * :ref:`plurals`
   * :ref:`source-context`
   * :ref:`user-comments`

.. _edit-source:

Editing source strings and keys
+++++++++++++++++++++++++++++++

When :ref:`component-manage_units` is enabled and you have permission to edit
source strings, choose :guilabel:`Tools` → :guilabel:`Edit source` in the
translation editor. You can open this dialog from any language. Changes apply
to the source string and its existing translations within the component.

The dialog lets you change the source text, supported key or context, and source
explanation. Existing translations, history, comments, labels, and suggestions
are retained. Changing source text marks existing translations as needing
editing. Changing only the key, context, or explanation preserves their states.
Renaming a key may require corresponding changes in your application code.
New and renamed keys must be representable in the file format and its encoding.
For example, PHP keys must use supported variable or array syntax, properties
keys cannot introduce additional entries, and DTD keys must be XML names.

Changes are written to translation files through the normal pending-change
queue and follow the project's commit policy. Keys used by pending edits remain
reserved until those edits are written. Weblate rejects collisions rather than
merging strings. Reload the editor if another user has changed the source since
you opened the dialog.

Source editing supports PO, TBX, plain XLIFF 1.2, XLIFF 2.0, and Apple XLIFF.
Key editing supports JSON (plain, nested, ARB, WebExtension, and i18next), YAML,
Ruby YAML, TOML, Go-i18n TOML, Java properties, GWT, PHP, DTD, Android, RESX, and
simple Fluent messages. These monolingual formats also support source-text
editing. PO contexts and TBX keys are editable; composite XLIFF keys are not.

YAML and TOML keys can be renamed within their existing mapping, but cannot be
moved between mappings or renamed inside arrays. Editing source text with
unsupported inline markup, changing the number of plural forms or terminology
alternatives, and editing components with an intermediate language file are
not supported.

.. seealso::

   * :ref:`component-manage_units`
   * :http:post:`/api/units/(int:id)/source/`

.. _plurals:

Plurals
+++++++

Words changing form to account for their numeric designation are called plurals.
Each language has its own definition of them. English, for example, supports one.
In the singular definition of an example "car", implicitly one car is referenced,
in the plural definition of "cars", two or more cars are referenced (or the concept
of cars as a noun). Languages like, for example, Czech or Arabic have more forms
of plurals, and their rules for plurals are different as well.

Weblate has full support for each of these forms, in each respective language.
Each grammatical number is translated in a separate field for a pre-defined set of
cardinal numbers specific to the translation language.
The number of fields and how they are in turn used in the translated application or
project, depends on the configured plural formula.
Weblate shows the basic information and the `Language Plural Rules`_
by the Unicode Consortium is a more detailed description.

.. _Language Plural Rules: https://unicode-org.github.io/cldr-staging/charts/37/supplemental/language_plural_rules.html

.. seealso::

   :ref:`plural-definitions`

.. image:: /screenshots/plurals.webp

.. _alternative-translations:

Alternative translations
++++++++++++++++++++++++

.. versionadded:: 4.13

.. note::

   This is currently only supported with :ref:`multivalue-csv`.

With some formats, it is possible to have more translations for a single
string. You can add more alternative translations using the :guilabel:`Tools`
menu. Any blank alternative translations will be automatically removed upon
saving.

.. _keyboard:

Keyboard shortcuts
++++++++++++++++++

The following keyboard shortcuts can be utilized during translation:

+-------------------------------------------+-----------------------------------------------------------------------+
| Keyboard shortcut                         | Description                                                           |
+===========================================+=======================================================================+
| :kbd:`?`                                  | Open available keyboard shortcuts.                                    |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Alt+Home`                           | Navigate to the first translation in the current search.              |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Alt+End`                            | Navigate to the last translation in the current search.               |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Alt+PageUp` or                      | Navigate to the previous translation in the current search.           |
|                                           |                                                                       |
| :kbd:`Ctrl+↑` or                          |                                                                       |
|                                           |                                                                       |
| :kbd:`Alt+↑` or                           |                                                                       |
|                                           |                                                                       |
| :kbd:`Cmd+↑`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Alt+PageDown` or                    | Navigate to the next translation in the current search.               |
|                                           |                                                                       |
| :kbd:`Ctrl+↓` or                          |                                                                       |
|                                           |                                                                       |
| :kbd:`Alt+↓` or                           |                                                                       |
|                                           |                                                                       |
| :kbd:`Cmd+↓`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+Enter` or                      | Submit current form; this is same as                                  |
|                                           | pressing :guilabel:`Save and continue` while editing translation.     |
| :kbd:`Cmd+Enter`                          |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+Shift+Enter` or                | Unmark translation as Needing edit and submit it.                     |
|                                           |                                                                       |
| :kbd:`Cmd+Shift+Enter`                    |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+Alt+Enter` or                  | Approve the translation and save and continue.                        |
|                                           | Only available to reviewers.                                          |
| :kbd:`Cmd+Alt+Enter`                      |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Alt+Enter` or                       | Submit the string as a suggestion; this works the same as             |
|                                           | pressing :guilabel:`Suggest` while editing translation.               |
| :kbd:`Option+Enter`                       |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+E` or                          | Focus on translation editor.                                          |
|                                           |                                                                       |
| :kbd:`Cmd+E`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+U` or                          | Focus on comment editor.                                              |
|                                           |                                                                       |
| :kbd:`Cmd+U`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+M` or                          | Shows :guilabel:`Automatic suggestions` tab,                          |
|                                           | see :ref:`machine-translation`.                                       |
| :kbd:`Cmd+M`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+1` to :kbd:`Ctrl+9` or         | Copies placeable of a given number from source string.                |
|                                           |                                                                       |
| :kbd:`Cmd+1` to :kbd:`Cmd+9`              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+M` followed by                 | Copy the machine translation of a given number to current translation.|
| :kbd:`1` to :kbd:`9` or                   |                                                                       |
|                                           |                                                                       |
| :kbd:`Cmd+M` followed by                  |                                                                       |
| :kbd:`1` to :kbd:`9`                      |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+I` followed by                 | Ignore one item in the list of failing checks.                        |
| :kbd:`1` to :kbd:`9` or                   |                                                                       |
|                                           |                                                                       |
| :kbd:`Cmd+I` followed by                  |                                                                       |
| :kbd:`1` to :kbd:`9`                      |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+J` or                          | Shows the :guilabel:`Nearby strings` tab.                             |
|                                           |                                                                       |
| :kbd:`Cmd+J`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+S` or                          | Focus on search field.                                                |
|                                           |                                                                       |
| :kbd:`Cmd+S`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+O` or                          | Copy the source string.                                               |
|                                           |                                                                       |
| :kbd:`Cmd+O`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`Ctrl+Y` or                          | Toggle the :guilabel:`Needs editing` checkbox.                        |
|                                           |                                                                       |
| :kbd:`Cmd+Y`                              |                                                                       |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`→`                                  | Browse the next translation string.                                   |
+-------------------------------------------+-----------------------------------------------------------------------+
| :kbd:`←`                                  | Browse the previous translation string.                               |
+-------------------------------------------+-----------------------------------------------------------------------+

.. _visual-keyboard:

Visual keyboard
+++++++++++++++

A small visual keyboard row is shown just above the translation field.
Its rows are specific to each language; it can be useful for local punctuation
or characters that are hard to type by hand.

The shown symbols factor into three categories:

* User configured :ref:`profile-specialchars` defined in the :ref:`user-profile`
* Per-language characters provided by Weblate (e.g. quotes or RTL-specific characters)
* Characters configured using :setting:`SPECIAL_CHARS`

.. image:: /screenshots/visual-keyboard.webp

.. _source-context:

Translation context
+++++++++++++++++++

This contextual description provides related info about the current string.

Last translator and last approver
    If you can view contributor identities, :guilabel:`String information` shows
    who last changed the translation text. For approved strings, it also shows
    who approved the current translation when the reviewer is known.
String attributes
    Things like message ID, context (``msgctxt``) or location in source code.
Translation file
    Where the string appears in the component translation file; when the format
    provides a line number, Weblate shows it and uses it for repository links
    when available. Without a line number, the string index in the file is shown.
Explanation
    Further clarification can be provided in Weblate via :ref:`additional-explanation`.
Screenshots
    Screenshots can be uploaded directly from this panel using
    :guilabel:`Upload screenshot`, or linked using :guilabel:`Add existing screenshot`
    to show where and how the string is used. Source-language
    screenshots are shown for every translation of the string, while
    translation-specific screenshots are shown only for that translation; see
    :ref:`screenshots`.
Nearby strings
    Displays neighbouring strings from the translation file.
    When the format provides a line number, neighbours are the surrounding
    strings in file order; otherwise they are the surrounding string indexes.
    These are usually also used in a similar context and prove
    useful in keeping the translation consistent.
Other occurrences
    In case a message appears in multiple places (e.g. multiple components),
    this tab shows all of them if they are found to be inconsistent (see
    :ref:`check-inconsistent`). You can choose which one to use.
Translation memory
    Look at similar strings translated in past, see :ref:`memory`.
Glossary
    Displays terms from the project glossary used in the current message.
History
    List of people whom have changed this message recently using Weblate.
Project
    Project info like instructions for translators, or a directory or link
    to the string in the version control system repository the project uses.

If you want direct links, the translation format has to support it.

.. _add-existing-screenshot:

Adding an existing screenshot
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

To link a screenshot that has already been uploaded, open the string in the
translation editor:

1. In the :guilabel:`Screenshots` panel, choose :guilabel:`Add existing screenshot`.
2. Browse the thumbnails. Screenshots with the current source phrase in their
   recognized image text appear first and show an :guilabel:`Image text match`
   badge. To filter by screenshot name or other :ref:`screenshot search fields
   <search-screenshots>`, enter a query in :guilabel:`Search screenshots` and
   choose :guilabel:`Search`. Use :guilabel:`Previous` and :guilabel:`Next` to
   browse additional results.
3. Select a screenshot by clicking its card. The card is highlighted and marked
   :guilabel:`Selected`. To select with a keyboard, press :kbd:`Tab` to reach
   the cards, use the arrow keys to move between them, and press :kbd:`Space`
   to select a card.
4. Choose :guilabel:`Add screenshot`. The editor reloads on the same string and
   displays the associated screenshot in the :guilabel:`Screenshots` panel.

.. image:: /screenshots/screenshot-picker-selected.webp
   :alt: Screenshot picker with a highlighted card marked Selected.

The picker shows screenshots from the current component in the source language
or the current translation language. A source-language screenshot is linked to
the source string and shown for every translation. A translation-language
screenshot is shown only for that language. Screenshots already linked to the
string are excluded from the picker.

This action requires the :guilabel:`Edit screenshot` permission. To upload a new
image, use :guilabel:`Upload screenshot` instead. Use :guilabel:`Manage screenshots`
for the full :ref:`screenshot management interface <screenshots>`.

.. _contributor-rankings:

Contributor rankings
++++++++++++++++++++

Open :guilabel:`Contributors` in the :guilabel:`Overview` tab to see who
contributed within that scope. Project, language, and workspace information
pages also show the ten highest-ranked translators. Both views include only
activity for translations whose contributor identities you have permission to see.

Weblate ranks people by the number of recorded translation events, including
edits, approvals, uploads, and automatic changes. Suggestions and comments
also qualify someone for the full list and do not increase their ranking.
The rankings are refreshed daily and can take time to appear after an upgrade.

.. _translation-history:

Translation history
+++++++++++++++++++

Every change is by default (unless turned-off in component settings) saved in
the database, and can be reverted.
Optionally, translations can also be reverted
in the underlying version control system.

Each change shows an origin badge next to the username:
:guilabel:`Web`, :guilabel:`API`, :guilabel:`Repository`, or
:guilabel:`System`. Changes made by :ref:`automation <automation-reference>` identify the installed
add-on and its execution log in the tooltip of an :guilabel:`Automation` origin badge.
Hover over a badge or focus it with the keyboard to see an explanation of the origin.
Session-authenticated API requests, including requests from
the editor, count as web actions. Token-authenticated requests count
as API actions. Strings imported from a repository count as repository changes,
while uploads retain their web or API origin. Background tasks
inherit the initiating origin; unrelated background work uses system.
Historical changes without recorded origin have no badge.

Origin badges are visible to anyone who can view the change. Superusers also
see an IP address badge when an address was recorded. Origin metadata is also
available through the :doc:`API </api>` to users who can access the change.

When a component is currently locked, a lock icon appears beside its path in
history. The icon disappears from its history rows when the component is unlocked.

In the changes browser, use :guilabel:`Older` and :guilabel:`Newer` to browse
history, or :guilabel:`Latest` to return to the newest matching changes.
:guilabel:`Jump to date` starts with the latest changes on or before the selected
date. You can then browse in either direction, keeping your search filters.
Use :guilabel:`Date range` to restrict results to a particular period.

CSV downloads and RSS feeds use the search filters, not your browsing position
or jump date. CSV downloads contain up to 2,000 matching changes, and RSS feeds
contain the latest 10. Old numbered page links open the latest matching changes.

Translated string length
++++++++++++++++++++++++

Weblate can limit the length of a translation in several ways to ensure the
translated string is not too long:

* The default limitation for translation is ten times longer than the source
  string. This can be modified with :setting:`LIMIT_TRANSLATION_LENGTH_BY_SOURCE_LENGTH`.
  If you are hitting this, it can also be caused by a monolingual translation being
  wrongly set up as a bilingual one, making Weblate mistaking the translation
  key for the actual source string. See :ref:`bimono` for more info.
* Maximum length in characters defined by the translation file or flag, as per
  :ref:`check-max-length`.
* Maximal rendered size in pixels as defined by flags; see :ref:`check-max-size`.

.. _machine-translation:

Automatic suggestions
---------------------

Based on configuration and your translated language, Weblate provides suggestions
from configured :ref:`translation services <machine-translation-setup>`, including
machine translation tools and :ref:`translation-memory`.
All machine translations are available in a single tab of each translation page.

You can also perform a concordance search on the :ref:`translation-memory`.

.. seealso::

   You can find the list of supported tools in :ref:`machine-translation-setup`.

.. _auto-translation:

Automatic translation
---------------------

You can use automatic translation to bootstrap translation based on external
sources. This tool is called :guilabel:`Automatic translation` accessible in
the :guilabel:`Operations` menu, once you have selected a component and a language:

.. image:: /screenshots/automatic-translation.webp

A similar operation :guilabel:`Batch automatic translation` is available if you have
selected a project language, a component or a category.

Only one automatic translation operation can process a component and language at
a time. Background operations defer busy translations and resume them later,
without repeating languages they have already completed. Synchronous API and
command-line requests report an error immediately if the translation is busy.

Two modes of operation are possible:

- Using other Weblate components as a source for translations.
- Using selected machine translation services with translations above a certain
  quality threshold.

When using other components as the source, Weblate first looks for an exact match
of both source text and context, including empty context. If none exists, it uses
a translation matching only the source text. Context matches take precedence over
source component order; component order breaks ties between equally matching
candidates.

Weblate applies translations only when plural forms are compatible. If the source
component uses different plural rules, pluralized strings are skipped and Weblate shows a warning, while
single-form strings are still translated.

You can also choose which strings are to be auto-translated.

.. warning::

    Be mindful that this will overwrite existing translations if employed with
    wide filters such as :guilabel:`All strings`.

Useful in several situations like consolidating translation between different
components (for example the application and its website) or when bootstrapping
a translation for a new component using existing translations
(translation memory).

The automatically translated strings are labelled :guilabel:`Automatically
translated`.

.. seealso::

    :ref:`translation-consistency`

.. _user-rate:

Rate limiting
-------------

To avoid abuse of the interface, rate limiting is applied to several
operations like searching, sending contact forms, or translating.
If affected by it, you are blocked for a certain period, until you can
perform the operation again.

Default limits and fine-tuning are described in the administrative manual,
see :ref:`rate-limit`.

.. _search-replace:

Search and replace
------------------

Search and replace is part of :ref:`bulk-edit`. Use it to change terminology or
fix matching translations, with literal text or regular expressions.

.. _bulk-edit:

Bulk edit
---------

Bulk editing allows performing one operation for multiple strings.
Define strings by searching for them and actions to perform on matching ones.
Flag and label changes are grouped by what they affect, with separate
:guilabel:`Add flags` and :guilabel:`Remove flags` fields for each flag group.
Supported operations:

* Change string state (for example to approve all unreviewed strings).
* Clear translations by setting the state to :guilabel:`Empty`.
* Replace text, including regular expressions and captured groups.
* Adjust source-wide or language-specific translation flags (see :ref:`custom-checks`)
* Adjust string labels (see :ref:`labels`)

Source flag and label operations affect all languages of matching strings.
Translation flag operations affect only matching translations and skip source
strings. Removing translation flags removes local values; inherited flags
remain in effect. To mark matching translations read-only, add ``read-only``
using :guilabel:`Add flags` in the :guilabel:`Translation flags` section.
This section is not shown when bulk editing the source language, as it contains
only source strings.

.. hint::

    This tool is called :guilabel:`Bulk edit`, accessible in the
    :guilabel:`Operations` menu of each project, component or translation.

Text replacement uses the strings matched by the search query or your selection.
Choose :guilabel:`Text` for case-sensitive literal replacement, or
:guilabel:`Regular expression` for a pattern. Leave :guilabel:`Search string`
empty to disable replacement. An empty :guilabel:`Replacement string` removes
matching text. Spaces and newlines in the fields are preserved, and each plural form is
processed separately. The usual translation autofixes still apply. Strings
where the replaced text would exceed the length limit of the translation editor
are left unchanged, and the preview and result report how many were skipped.

Regular expression replacements use Python syntax: ``\g<1>`` inserts the first
captured group, ``\g<name>`` inserts a named group, and ``\g<0>`` inserts the
complete match. For example, search for ``(Hello), (world)`` and replace with
``\g<2>, \g<1>`` to swap the words. Invalid patterns or references are rejected;
expressions that take too long to evaluate stop the operation.

Replacement can be combined with state, flag, and label changes. These other
operations apply to all strings matched by the query, including strings whose
text does not match the replacement pattern. Setting :guilabel:`Empty` clears
all translation plural forms and cannot be combined with replacement. Source
strings can be replaced when editable, but cannot be cleared. These operations
require bulk-edit and edit permissions and respect read-only strings.

Each selected translation is processed independently, once per operation.
Automatic propagation skips other selected translations so that their own
replacement inputs are preserved. Eligible translations outside the selection
can still receive propagated changes.

:guilabel:`Preview changes` is selected by default. The preview shows up to 250
changed strings, with checkboxes to choose which displayed strings to apply.
Edit the parameters and choose :guilabel:`Update preview` to review a different
operation. Select :guilabel:`Apply all matching strings` to process all current
matches, including those not displayed. The query and permissions are checked
again when applying changes. When applying text or state changes to the selected
displayed strings, strings whose source, translation, or state changed after the
preview are skipped, and the result reports how many were left unchanged. Source
flag and label changes affect every language of the corresponding source, even
when only one translation is selected.
Uncheck :guilabel:`Preview changes` to apply directly.

Each bulk edit is limited to 20,000 matching strings. Narrow the search query
if it exceeds this limit. This limit also applies to Automations and the bulk-edit
add-on. Browser bulk edits run in the background and show progress after submission.
The query and permissions are checked again when the task starts. The selected
strings are processed in batches; if a later batch fails, earlier batches remain
applied and the result reports the partial progress.

Regular expression replacement runs in a separate helper process with fixed
resource limits shared across the bulk operation. Patterns and replacement
strings are limited to 4096 characters each. Each plural form is limited to
1 MiB of UTF-8 input and output, and the operation can return at most 64 MiB
of replacement text, including unchanged text. Literal replacement does not
use this helper or these regex limits.

The helper has a cumulative CPU limit of 5 seconds and a 192 MiB address-space
limit. Each match operation is limited to 0.3 seconds. The application waits at
most 2 seconds per helper exchange and 10 seconds cumulatively; database work
between exchanges does not count toward this waiting limit. Validation and
replacement reuse the helper within one request, and components processed
synchronously share its budget. A separate request or queued task gets a fresh
budget.

Exceeding a limit stops regex processing and rolls back the current batch.
Changes to batches completed earlier remain applied. The preview and actual
execution enforce the same limits. On macOS the helper enforces time and output
limits but cannot enforce the address-space limit; native regex compilation or
matching can still exhaust memory there.

.. image:: /screenshots/bulk-edit.webp

.. image:: /screenshots/bulk-edit-preview.webp



.. seealso::

   :ref:`Bulk edit add-on <addon-weblate.flags.bulk>`

Matrix View
-----------

You can compare different languages efficiently using this view.
It is available on every component page, from the :guilabel:`Operations` menu.
First select all languages you want to compare, confirm your selection,
then click on any translation to open and edit it.

The matrix view is also a very good starting point to find missing
translations in different languages, and quickly add them from one view.

.. image:: /screenshots/matrix-view.webp

.. _zen-mode:

Zen Mode
--------
This mode simplifies the layout and removes additional UI elements such as
:guilabel:`Nearby strings` or the :guilabel:`Glossary`.
It is available by clicking the :guilabel:`Zen` button
on the top-right of the regular editor (translation of a string).

You can select the Zen editor as your default editor using the
:ref:`profile-preferences` tab on your :ref:`user-profile`.
You can also choose there between having translations listed
:guilabel:`Top to bottom` or :guilabel:`Side by side`,
depending on your personal preference.

.. image:: /screenshots/zen-mode.webp
