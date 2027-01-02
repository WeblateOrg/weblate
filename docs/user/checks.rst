Checks and fixups
=================

The quality checks help catch common translator errors, ensuring the
translation is in good shape. The checks can be ignored in case of false positives.
For practical translation guidance around placeholders, markup, punctuation,
and plural forms, see :ref:`translating-special-text`.

Once submitting a translation with a failing check, this is immediately shown to
the user:

.. image:: /screenshots/checks.webp

Checks on the edited string update immediately. Related warnings for
:ref:`inconsistent translations <check-inconsistent>` and
:ref:`reused translations <check-reused>` update in the background, so warnings
and statistics on other strings can briefly reflect the previous translation.

Built-in format matching uses a 0.3-second regular-expression timeout as a
fallback to the format-specific scanners. A timeout reports that matching
exceeded its time limit instead of treating an incomplete scan as successful.
Markdown syntax checks also report matching timeouts as failures.
Syntax highlighting discards incomplete matches when this timeout is reached.


.. _autofix:

Automatic fixups
----------------

In addition to :ref:`checks`, Weblate can fix some common
errors in translated strings automatically. Use it with caution to not have
it add errors.
Output that exceeds the translation length limit and more than doubles the
submitted text is rejected.

.. seealso::

   :setting:`AUTOFIX_LIST`

Trailing ellipsis replacer
~~~~~~~~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.chars.ReplaceTrailingDotsWithEllipsis``

Replace trailing dots (``...``) with an ellipsis (``…``) to make it consistent with the source string.


Zero-width space removal
~~~~~~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.chars.RemoveZeroSpace``

Zero width space is typically not desired in the translation. This fix will
remove it unless it is present in the source string as well.

Control characters removal
~~~~~~~~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.chars.RemoveControlChars``

Removes control characters if the source does not contain any.

Devanagari danda
~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.chars.DevanagariDanda``

Replaces sentence full stop in Bangla by the Devanagari danda character (``।``).

.. _autofix-punctuation-spacing:

Punctuation spacing
~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.chars.PunctuationSpacing``

.. versionadded:: 5.3

Ensures French uses correct punctuation spacing.

This fixup can be disabled via ``ignore-punctuation-spacing`` flag (which also
disables :ref:`check-punctuation-spacing`).

.. _autofix-html:

Unsafe HTML cleanup
~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.html.BleachHTML``

Removes unsafe HTML markup from strings flagged as ``safe-html``. Markup with
too many unclosed formatting elements is escaped instead of parsed.

.. seealso::

   :ref:`check-safe-html`

Trailing and leading whitespace fixer
~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~~

:Class name: ``weblate.trans.autofixes.whitespace.SameBookendingWhitespace``

Makes leading and trailing whitespace consistent with the source string. The
behavior can be fine-tuned using ``ignore-begin-space`` and
``ignore-end-space`` flags to skip processing parts of the string.

.. _checks:

Quality checks
--------------

Weblate employs a wide range of quality checks on strings. The following section
describes them all in further detail. There are also language specific checks.
Please file a bug if anything is reported in error.

.. seealso::

   * :setting:`CHECK_LIST`
   * :ref:`custom-checks`


AI quality checks are populated asynchronously by the
:ref:`AI quality evaluation add-on <addon-weblate.ai.quality>`. Each category groups
the evaluator's findings, including their severity and explanation, and uses the
same filtering and ignore controls as other checks. AI evaluation runs only
during add-on runs, according to its configured triggers. Regular quality check
processing does not contact the evaluator or create new AI findings; it only
retains existing findings or removes them when the source or translation changes.

When source plural forms use different placeholders and the number of forms
in each language matches its plural rules, the ``placeholders`` check maps each
translation to a source form. Ambiguous matches use the last source form.
If the first source form has no placeholders, a translation mapped to it
can use the last form’s placeholders when Weblate allows omission based
on the target form’s plural examples.
If the form counts do not match the rules, the check uses the first source
form for all translations, or the last if the first has no placeholders.

The :ref:`check-source-issue` check tracks unresolved :ref:`source issue reports <source-reviews>`.
Dismissing the check keeps the comments open. A new report makes the check
visible again.

The :ref:`check-save-failed` check records errors encountered when writing a
string to its translation file, including invalid syntax and missing strings.
It retains the latest error until the string content changes or the pending edit
is successfully written. Regular check processing does not attempt another write.
Ignoring the check does not discard the pending edit or change its retry schedule.

Each failed pending edit is retried at most once every seven days. Repository
updates and Weblate upgrades do not bypass this delay. A corrected edit can be
written immediately unless an earlier missing-string or identity failure blocks
it. The first failure of each pending edit is recorded in history when its
initiating account is known. Later failures update the check when the failed
edit still matches the current string.

.. include:: /snippets/checks-autogenerated.rst
