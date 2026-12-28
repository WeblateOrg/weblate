.. _glossary:

Glossary
========

Each project can include one or more glossaries for storing terms and their
preferred translations. Glossaries help keep translations consistent by showing
matching terms in the translation editor.

Glossaries are regular translation components with special behavior. The source
language stores the terms Weblate searches for in source strings. Each glossary
translation stores the preferred term, forbidden term, or untranslatable entry
for one target language.

Terms from the glossary containing words from the currently translated source
string are displayed in the sidebar of the translation editor.

.. hint::

   The glossary terms are not used in quality checks unless you enable that,
   see :ref:`check-check-glossary` for more information.

How glossary matching works
---------------------------

When you translate a regular component, Weblate searches the source string for
terms from the source language of the project glossaries. When a term matches,
Weblate looks up the corresponding glossary entry for the language currently
being translated and shows it in the editor.

This means glossary entries need to exist in the target glossary language to be
shown while translating that target language. A source-language-only glossary
can still store definitions and context, but it will not provide target-language
matches for languages that do not have glossary entries.

If you want a term to be present in every glossary language, mark the source
entry as :ref:`glossary-terminology`. If the term should stay unchanged in every
language, use :ref:`glossary-untranslatable`; combine it with terminology only
when you want Weblate to create and maintain entries for all glossary languages.

Managing glossaries
-------------------

.. versionchanged:: 4.5

   Glossaries are now regular translation components and you can use all
   Weblate features on them — commenting, storing in a remote repository, or
   adding explanations.

Use any component as a glossary by turning on :ref:`component-is_glossary`.
You can create multiple glossaries for one project.

Restricted components are not used as glossaries. Their terms are not shown in
other components, included in glossary quality checks, synchronized as
terminology, or sent to translation services. Weblate displays a diagnostic
when both :ref:`component-restricted` and :ref:`component-is_glossary` are
enabled. Remove restricted access to use the glossary project-wide, or disable
:guilabel:`Use as a glossary` to keep an ordinary restricted component.

An empty glossary for a given project is automatically created with the
project. Glossaries are shared among all components of the same project, and
optionally with other projects using :ref:`component-links` from the respective
glossary component.

The glossary component looks like any other component in Weblate with added
colored label:

.. image:: /screenshots/glossary-component.webp

You can browse all glossary terms:

.. image:: /screenshots/glossary-browse.webp

or edit them as any translations.

Glossary terms
--------------

Glossary terms are translated the same way regular strings are. You can
toggle additional features using the :guilabel:`Tools` menu for each term.

Actions under :guilabel:`This translation` affect the entry in the language you
are editing. Actions under :guilabel:`All languages` affect the source entry and
apply across the glossary. To remove a term from every language, open its
source entry and choose :guilabel:`Delete this string in all languages`. To
remove an entry from one language, open that translation and choose
:guilabel:`Delete this string in this language` when available.

.. image:: /screenshots/glossary-tools.webp

.. seealso::

   :ref:`adding-strings`

.. list-table:: Glossary entry types
   :header-rows: 1

   * - Type
     - Purpose

   * - Regular glossary term
     - Preferred translation or explanation for a term in one or more
       languages.

   * - :ref:`glossary-terminology`
     - Source term Weblate keeps present in every glossary language so missing
       translations can be tracked and filled.

   * - :ref:`glossary-untranslatable`
     - Term that should stay unchanged or should not be translated.

   * - :ref:`glossary-forbidden`
     - Translation that should not be used for the source term.

   * - :ref:`glossary-variants`
     - Alternative wording, abbreviation, or shorter form grouped with another
       glossary term.

.. _glossary-choosing-terms:

Choosing glossary terms
+++++++++++++++++++++++

Choose glossary terms for meaning and audience, not only for literal word
shape. If a source term is ambiguous, add an explanation so translators know
which meaning applies in the project.

Glossary entries are especially useful for brand names, acronyms, product
features, technical terms, and newly coined or transliterated words. Use
variants for abbreviations or shorter wording, mark important cross-language
terms as :ref:`glossary-terminology`, mark terms that should stay unchanged as
:ref:`glossary-untranslatable`, and mark misleading translations as
:ref:`glossary-forbidden`.

.. _glossary-term-review:

Adding and proposing terms
++++++++++++++++++++++++++

When the same source term already exists in the glossary, Weblate shows
matching entries before creating another one. Open an existing entry to
translate it or suggest a translation. If the word has a different meaning,
enter a distinct context and explanation, then choose :guilabel:`Add another
meaning`.

If the glossary uses :ref:`component-glossary_term_review`, choose
:guilabel:`Propose a glossary term` from the glossary or the translation editor.
You can include a suggested translation when proposing from a target language.
Reviewers can open :guilabel:`Review glossary proposals` in the source glossary
to approve or reject terms. Approval adds the source term to every glossary
language and submits the optional translation as a regular suggestion.

.. _glossary-untranslatable:

Untranslatable terms
++++++++++++++++++++

.. versionadded:: 4.5

Flagging certain glossary term translations ``read-only`` by bulk-editing,
typing in the flag, or by using :guilabel:`Tools` ↓
:guilabel:`Mark this translation as untranslatable` means they cannot be translated. Use this
for brand names, product names, domains, technology names, or other terms that
should not be changed in other languages. Such terms are visually highlighted
in the glossary sidebar.

The editor shows an :guilabel:`Untranslatable term` badge for these entries,
including source strings whose editing is already disabled. The editor shows
edit restrictions separately.

To keep a term unchanged in every language, use
:guilabel:`Mark as untranslatable for all languages`. If the current translation
is already untranslatable, :guilabel:`Make untranslatable apply to all languages`
moves that flag to the source. Terminology applies to all languages.

The :guilabel:`Tools` menu prevents marking an entry as both untranslatable and
forbidden in the same language. An action for all languages is unavailable if
it would create a conflict in any language. Unmark the conflicting flag in its
own scope before applying the new flag. Adding a term follows the same rule,
also when the term already exists and the new flags would be combined with its
current ones.

The ``read-only`` flag is enough when the glossary entry already exists in the
languages where it should be shown. Add the :ref:`glossary-terminology` flag as
well only when Weblate should create and maintain the untranslatable entry in
every glossary language.

.. seealso::

   :ref:`custom-checks`

.. _glossary-forbidden:

Forbidden translations
++++++++++++++++++++++

.. versionadded:: 4.5

Flagging certain glossary term translations as ``forbidden`` by bulk-editing,
typing in the flag, or by using :guilabel:`Tools` ↓
:guilabel:`Mark this translation as forbidden` means they are **not** to be used.
Use this to clarify translation when some words are ambiguous or could have
unexpected meanings. To apply the flag across the glossary, open the source
entry and choose :guilabel:`Mark as forbidden for all languages`.

Use forbidden entries for translations that should be avoided. Use regular
glossary entries for preferred translations.

.. seealso::

   :ref:`custom-checks`

.. _glossary-terminology:

Terminology
+++++++++++

.. versionadded:: 4.5

Flagging certain source-language glossary terms as ``terminology`` by
bulk-editing, typing in the flag, or by using :guilabel:`Tools` ↓
:guilabel:`Mark as terminology for all languages` adds entries for them to all languages in the
glossary. Use this for important terms that should be well thought out, and
retain a consistent meaning across all languages.

Adding terminology through forms, flag edits, bulk edits, or uploaded files
requires the :guilabel:`Add glossary terminology` permission.

Enable :ref:`component-manage_units` on the glossary component to synchronize
terminology. When it is disabled, Weblate does not create missing language
entries, even for terms marked as terminology.

Weblate shows a dismissible :ref:`diagnostic <alerts>` when string management is
disabled for a glossary with no remote repository, or for another glossary that
contains terminology. Enable string management to add terms directly in Weblate
and synchronize terminology, or dismiss the warning if you maintain the glossary
files separately.

The terminology flag is ongoing state, not just a one-time action. While the
flag remains on the source term, Weblate treats it as terminology and keeps an
entry for it in every glossary language. If a language entry is removed, the
next glossary synchronization creates it again.

Removing the ``terminology`` flag stops this automatic maintenance, but it does
not remove or otherwise revert entries that were already created. They remain
regular glossary entries.

A regular glossary term can also have translations in every language. The
difference is that Weblate does not recreate missing language entries for a
regular term after they are removed.

.. seealso::

   :ref:`custom-checks`

.. _glossary-variants:

Variants
++++++++

Variants are a generic way to group strings together. All term variants are
listed in the glossary sidebar when translating.

.. hint::

   You can use this to add abbreviations or shorter expressions for a term.

.. seealso::

   :ref:`variants`

Glossary import
---------------

Similar to regular translation components, you can upload existing glossaries
to Weblate. Formats like :doc:`/formats/csv` or :doc:`/formats/tbx` are
supported and can be uploaded, see :ref:`upload`.

TBX files can include explanations, read-only metadata, and glossary flags; see
:ref:`tbx` for the exact metadata mapping.

Even though TBX can contain multiple languages, Weblate still maps component
files to languages using the component file mask and language settings. For a
TBX glossary component, keep the component source language as the source term
language and name translation files for the target language they represent.
Avoid naming a translation file with the same language as the component source
language, because the source language already exists in Weblate and this can
lead to duplicate language detection.

.. seealso::

   * :ref:`project-language_aliases`
   * :ref:`component-language_regex`

.. _glossary-language-sync:

Language files and synchronization
----------------------------------

Glossary components follow the languages used by the regular components in the
same project. When a language is added to a regular component, Weblate adds the
missing glossary language as well so glossary matches can be shown for that
language.

This automatic language synchronization is intentional. Filtering glossary
language files with :ref:`component-language_regex` can reduce the number of
managed files, but it also means Weblate has no glossary entries to show for
filtered-out target languages.

If the project owns only glossary components, use :guilabel:`Start new translation`
in the project's language list to add a language. This uses the glossary
components' language addition settings and the usual permissions.

Terminology entries are also synchronized. When a source glossary term is marked
as terminology, Weblate creates missing entries in all glossary languages and
recreates them if they are removed while the flag is still set.

Weblate can clean up stale glossary translations only for Weblate-managed
glossaries, only when no regular component in the project still uses that
language, and only when the stale glossary translation has no translated terms.
If the stale glossary language still contains terms, Weblate keeps it and
reports it as an unused glossary language.

Common setup patterns
---------------------

English-only explanatory glossary
    Add source-language glossary terms with explanations. This works as a
    maintained term list, but it will not show target-language glossary matches
    unless you also create entries in the target glossary languages.

Required terminology
    Add terms in the source glossary language, mark them as
    :ref:`glossary-terminology`, and let translators fill the created entries
    in each target language. Use explanations to document the intended meaning.

Non-translatable terms
    Mark terms as :ref:`glossary-untranslatable` when they should stay
    unchanged. Add :ref:`glossary-terminology` only when the term should be
    present in every glossary language for matching and review.

Forbidden translations
    Add the misleading translation as a :ref:`glossary-forbidden` entry. Add
    the preferred wording as a separate regular glossary entry when translators
    should use a specific translation instead.

.. _glossary-mt:

Glossaries in translation services
----------------------------------

.. versionadded:: 5.3

Some translation services utilize glossaries during the translation,
please consult their documentation in :doc:`/admin/machine` to see the support.

The glossary is processed before exposed to the service:

* Duplicate source entries are skipped for services that require unique source
  terms. LLM-based services can receive duplicates with explanations to
  disambiguate them.
* Any control characters and leading and trailing whitespace are stripped.
* :ref:`glossary-forbidden` are skipped.

.. note::

   Many services store glossaries server-side and enforce limit on the number
   of saved glossaries. Weblate always deletes the oldest glossary if it runs out of
   space.
