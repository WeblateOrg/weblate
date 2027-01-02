Searching
=========

.. _search-results-cache:

Results while translating
+++++++++++++++++++++++++

Select a string in the search results to open it in your preferred
:guilabel:`Translation editor mode`. The :guilabel:`Translate` button uses
the same preference and keeps the search filters and sort order.

The translation editor keeps the current search results while you translate.
For example, translating an untranslated string does not remove it from the
list, so you can navigate back to it. Reloading a page with a saved position
in its URL (``offset``) keeps this list. An initial search URL without a
position runs the search again when reloaded.

Select the :guilabel:`Refresh results` icon next to the query input or press
:kbd:`Enter` in the filter field to
run the search again and start at the first matching string. This also works
in Zen mode. Changing the sort order keeps the current result list.

After 30 minutes of inactivity, the saved search results expire. Weblate
refreshes the results when you continue and displays a notice. Saving still
applies to the string you were editing, subject to the usual checks for
conflicting changes. If that string no longer matches the filters, it is kept
at the start of the refreshed list so you can return to it.
If results expire while scrolling in Zen mode, save any pending edits and
select :guilabel:`Refresh results` to continue loading strings.

Search query syntax
+++++++++++++++++++

Advanced searches support boolean operations, parentheses, field-specific
lookup, field operators, exact match, date values, and regular expressions.
The available fields depend on what kind of object is being searched.
Queries can contain up to 2,048 characters and 128 search terms. Quoted text
counts as one term. Use up to 64 parenthesized groups, nested at most
10 levels deep, and up to 16 consecutive ``NOT`` operators.

.. _search-boolean:

Boolean operators
-----------------

You can combine lookups using ``AND``, ``OR``, ``NOT`` and parentheses to
form complex queries. Boolean operators are case-insensitive, so ``and``,
``And`` and ``AND`` are equivalent.

The ``NOT`` operator has higher precedence than the ``AND`` operator; the
``AND`` operator has higher precedence than the ``OR`` operator. You can add
parenthesis to define a precedence of your own.

Omitting the operator will make the query behave like the ``AND`` operator was
used.

When combined with ``AND``, filters on the same relation can describe one
record. For example, ``comment:hello AND comment_author:alice`` matches an
unresolved comment by Alice containing ``hello``. You can combine that with
a filter on a different relation, such as ``suggestion:welcome``, to find
strings that also have a matching suggestion.

.. list-table:: Equivalent expressions

   * - ``(state:translated AND source:hello) OR source:bar``
     - Parenthesized expression to clearly show the precedence.
   * - ``state:translated AND source:hello OR source:bar``
     - The ``AND`` operator has higher precedence than the ``OR`` operator.
   * - ``state:translated source:hello OR source:bar``
     - Query using an implicit ``AND`` operator.

.. _search-operators:

Field operators
---------------

You can specify operators, ranges or partial lookups for date or numeric
searches:

``state:>=translated``
   State is ``translated`` or better (``approved``).
``changed:[2019-03-01 to 2019-04-01]``
   Changed between two given dates (inclusive).
``position:[10 to 100]``
   Strings with position between 10 and 100 (inclusive).

.. _date-search:

Searching for DATETIME fields
-----------------------------

Timestamp searching supports multiple ways to specify the value. It supports
wide range of ways to specify date and time.

* ISO 8601 formatted like :samp:`2025-09-08T12:16:55.336146+00:00`.
* English written date and time like :samp:`July 4, 2013 PST`.
* English adverbs of time like :samp:`yesterday`, :samp:`last month`, and :samp:`2 days ago`.

Whenever only the date is specified, it is always used as inclusive and covers
that date. Specify the exact timestamp if you need to override this behavior.

Examples:

``changed:>=2019-03-01``
   Changed on 1st March 2019 and later (inclusive).
``changed:>="2 weeks ago"``
   Changed 2 weeks ago from the current date and time.
``changed:>=yesterday``
   Changed starting yesterday.
``changed:2019``
   Changed in the year 2019.
``changed:[2019-03-01 to 2019-04-01]``
   Changed between two given dates (inclusive).
``changed:[20_days_ago to yesterday]``
   Changed between two relative dates (inclusive).

Exact operators
---------------

You can do an exact match query on different string fields using ``=``
operator. For example, to search for all source strings exactly matching
``hello world``, use: ``source:="hello world"``. For searching single word
expressions, you can skip quotes. For example, to search for all source strings
matching ``hello``, you can use: ``source:=hello``.

Regular expressions
-------------------

Anywhere text is accepted you can also specify a regular expression as
``r"regexp"``.

For example, to search for all source strings which contain any digit between 2
and 5, use ``source:r"[2-5]"``.

Search rejects regular expressions longer than 256 characters, nested more than
32 groups deep, or containing a counted repetition above 1,000.
Searches with regular expressions also have a database execution limit; searches
whose database execution exceeds it return an error.
The :guilabel:`has:glossary` filter uses the same limit because it builds a
regular expression from glossary terms.

.. hint::

   The regular expressions are evaluated by the database backend and might use
   different extensions, please consult the database documentation for
   more details:

   * `PostgreSQL Regular Expressions Details <https://www.postgresql.org/docs/current/functions-matching.html#POSIX-SYNTAX-DETAILS>`_

.. _search-strings:

Searching for strings
+++++++++++++++++++++

String search supports the shared query syntax above.

Browsing and searching strings use the same list. Opening a scoped list without
query parameters shows all strings in that scope. The global search page shows
the search form until you submit it. Existing browse links redirect to search.

When searching a translation, a project language, or a category language, select
:guilabel:`Translate` to open the translation editor with the current query and
sorting. Project-language and category-language searches let you review matching
strings across components.

When no field is defined, the lookup happens on source, target, and context strings.

Select :guilabel:`All strings` at the top of the :guilabel:`Filters` menu to
clear the query within the current search scope. If the form does not submit
automatically, submit it to show all strings. Shared filters follow the order
and status colors used in the strings status overview.

.. image:: /screenshots/search.webp

Simple search
-------------

Any phrase typed into the search box is split into words. Strings containing all
of them are shown. To look for an exact phrase, put "the searchphrase" into
quotes (both single (``'``) and double (``"``) quotes will work): ``"this is a quoted
string"`` or ``'another quoted string'``.

Fields
------

``source:TEXT``
   Source string case-insensitive search.
``target:TEXT``
   Target string case-insensitive search.
``context:TEXT``
   Context string case-insensitive search.
``key:TEXT``
   Key string case-insensitive search.
``note:TEXT``
   Source string description case-insensitive search.
``location:TEXT``
   Location string case-insensitive search.
``priority:NUMBER``
   String priority.
``id:NUMBER``
   String unique identifier.
``position:NUMBER``
   String position in the translation file.
``added:DATETIME``
   Timestamp for when the string was added to Weblate.
``state:TEXT``
   Search for string states (``approved``, ``translated``, ``needs-editing``, ``needs-rewriting``, ``needs-checking``, ``empty``, ``read-only``).

   This field also supports :ref:`search-operators`, so searching for completed strings can be performed as ``state:>=translated``, searching for strings needing translation as ``state:<translated``.
``source_state:TEXT``
   Search for source string states, see above for more info.
   With a :ref:`custom source language <workflow-source-language>`, this uses
   the parent translation's state. Strings whose configured source is missing
   do not match a source state.
``pending:BOOLEAN``
   String pending for flushing to VCS.
``has:TEXT``
   Search for string having attributes - ``plural``, ``context``, ``suggestion``, ``comment``, ``source-comment``, ``check``, ``dismissed-check``, ``translation``, ``variant``, ``screenshot``, ``flags``, ``explanation``, ``glossary``, ``note``, ``label``, ``location``.
``is:TEXT``
   Filters string on a condition:

   ``read-only`` or ``readonly``
      Read-only strings, same as ``state:read-only``.
   ``approved``
      Approved strings, same as ``state:approved``.
   ``needs-editing`` or ``fuzzy``
      Needing editing/checking/rewriting strings, same as ``state:needs-editing OR state:needs-rewriting OR state:needs-checking``.
   ``translated``
      Translated strings, same as ``state:>translated``.
   ``untranslated``
      Untranslated strings, same as ``state:<translated``.
   ``pending``
      Pending strings not yet committed to the file (see :ref:`lazy-commit`).
   ``automatically-translated``
      Strings that were translated automatically (see :ref:`auto-translation`).
``language:TEXT``
   String target language.
``component:TEXT``
   Component slug or name case-insensitive search, see :ref:`component-slug` and :ref:`component-name`.
``project:TEXT``
   Project slug, see :ref:`project-slug`.
``path:TEXT``
   Path to the object to limit searching inside component, category, project, or translation.
``changed_by:TEXT``
   String was changed by author with given username.
   Use ``changed_by:""`` to search for strings with at least one content change without a recorded author.
``changed:DATETIME``
   String content was changed on date, supports :ref:`search-operators` and :ref:`date-search`.
``change_time:DATETIME``
   String was changed on date, supports :ref:`search-operators` and :ref:`date-search`.

   Unlike ``changed`` this includes event which don't change content and you
   can apply custom action filtering using ``change_action``.
``change_action:TEXT``
   Filters on change action, useful together with ``change_time``. Accepts
   English name of the change action, either quoted and with spaces or
   lowercase and spaces replaced by a hyphen. See :ref:`search-changes` for
   examples.

   When combining ``changed_by``, ``changed``, ``change_time``, and
   ``change_action`` filters, the filters apply to the same change event.
``source_changed:DATETIME``
   Source string was last changed on date, supports :ref:`search-operators` and :ref:`date-search`.
``last_changed:DATETIME``
   The string was last changed on date, supports :ref:`search-operators` and :ref:`date-search`.
``check:TEXT``
   String has failing check, see :doc:`/user/checks` for check identifiers.
``dismissed_check:TEXT``
   String has dismissed check, see :doc:`/user/checks` for check identifiers.
``comment:TEXT``
   Search in unresolved user comments on the string.
``resolved_comment:TEXT``
   Search in resolved comments.
``comment_author:TEXT``
   Filter by comment author.
``source_comment:TEXT``
   Search in unresolved source string comments.
``resolved_source_comment:TEXT``
   Search in resolved source string comments.
``source_comment_author:TEXT``
   Filter by source string comment author.

   Source string comment filters match comments attached to the source string.
   When searching across languages, matching target strings sharing that source
   string can be included in the results.
``suggestion:TEXT``
   Search in suggestions.
``suggestion_author:TEXT``
   Filter by suggestion author.
``explanation:TEXT``
   Search in explanations.
``label:TEXT``
   Search in labels.
``screenshot:TEXT``
   Search in screenshots.
``labels_count:NUMBER``
   Filter by count of labels

.. _search-changes:

Searching for changes
---------------------

.. versionadded:: 4.4

Searching for history events can be done using ``change_action`` and
``change_time`` operators.

For example, searching for strings marked for edit in 2018 can be entered as
``change_time:2018 AND change_action:marked-for-edit`` or
``change_time:2018 AND change_action:"Marked for edit"``.


Predefined queries
------------------

You can select out of predefined queries on the search page, this allows you to quickly access the most frequent searches:

.. image:: /screenshots/query-dropdown.webp

.. _saved-searches:

Saved searches
--------------

.. versionadded:: 2026.11

Frequently used queries can be saved and are then offered in the :guilabel:`Filters` menu next to the predefined queries.

To save the current query, choose :guilabel:`Save search…` at the bottom of the :guilabel:`Filters` menu.

Saved searches are available in two scopes:

Personal searches
   Offered only to you, in every search. Manage them in the :guilabel:`Saved searches` tab of your :ref:`user-profile`.

Project searches
   Offered to everybody searching within the project, for example a filter for important strings. They are managed by users who can edit the project, in :guilabel:`Manage` › :guilabel:`Saved searches`, or through :http:get:`/api/projects/(string:project)/saved-searches/`.

You can keep up to 50 personal searches and 50 searches in each project.

Ordering the results
--------------------

There are many options to order the strings according to your needs:

.. image:: /screenshots/query-sort.webp

.. _search-screenshots:

Searching for screenshots
+++++++++++++++++++++++++

The screenshot listing in a component accepts advanced queries using boolean
operations, parentheses, or field specific lookup.

When no field is defined, the lookup happens on the screenshot name. Use
field-specific lookups to search repository paths, screenshot languages, or
assigned source strings.

Screenshot fields
-----------------

``name:TEXT``
   Screenshot name case-insensitive search.
``path:TEXT``
   Repository path to screenshot case-insensitive search.
``repository:TEXT``
   Repository path to screenshot case-insensitive search, same as
   ``path:TEXT``.
``language:TEXT``
   Screenshot language code or language name case-insensitive search.
``string:TEXT``
   Assigned source string case-insensitive search.
``context:TEXT``
   Assigned source string context case-insensitive search.
``location:TEXT``
   Assigned source string location case-insensitive search.
``id:NUMBER``
   Screenshot unique identifier.
``timestamp:DATETIME``
   Timestamp for when the screenshot was added to Weblate.
``strings:NUMBER``
   Number of assigned source strings.
``has:TEXT``
   Search for screenshots having attributes:

   ``string``
      Screenshot assigned to at least one source string.
   ``repository``
      Screenshot with a repository path.
   ``path``
      Screenshot with a repository path, same as ``repository``.

Screenshot search examples
--------------------------

``login``
   Search for screenshots matching ``login`` in the screenshot name.
``name:login``
   Search for screenshots with ``login`` in the screenshot name.
``language:cs``
   Search for screenshots in languages matching ``cs``.
``string:"Save changes"``
   Search for screenshots assigned to source strings matching
   ``Save changes``.
``has:string``
   Search for screenshots assigned to at least one source string.
``NOT has:string``
   Search for screenshots not assigned to any source string.
``repository:fastlane``
   Search for screenshots with ``fastlane`` in the repository path.
``strings:>2``
   Search for screenshots assigned to more than two source strings.
``has:repository AND NOT has:string``
   Search for screenshots imported from the repository that still need source
   string assignment.

Screenshot search supports the same :ref:`search-boolean`,
:ref:`search-operators`, :ref:`date-search`, exact match, and regular
expression syntax as string search.

.. _search-users:

Searching for users
+++++++++++++++++++

.. versionadded:: 4.18

The user browsing has similar search abilities:

``username:TEXT``
   Search in usernames.
``full_name:TEXT``
   Search in full names.
``language:TEXT``
   User configured translation language (see :ref:`profile-translated-languages`).
``joined:DATETIME``
   String content was changed on date, supports :ref:`search-operators`.
``translates:TEXT``
   User has contributed to a given language.

   You might want to limit contribution time by ``change_time``, for example ``change_time:>"90 days ago"``.
``contributes:TEXT``
   User has contributed to a given project or component.

   You might want to limit contribution time by ``change_time``, for example ``change_time:>"90 days ago"``.
``change_time:DATETIME``
   Same as in :ref:`search-strings`.
``change_action:TEXT``
   Same as in :ref:`search-strings`.

The contribution, language, change time, and change action filters only match
history you are allowed to view.

In the :ref:`management-interface`, entering a full e-mail address matches
primary and verified sign-in addresses, ignoring case.

After verifying your identity in the management interface, find removed accounts by
entering the full former username or primary e-mail address. The same exact,
case-insensitive matching applies to former identities in ``username:`` and
``email:`` searches. See :ref:`account-removal-diagnostics`.

Additional lookups are available in the management interface:

``is:removed``
   List accounts with a retained removal audit entry.

``is:bot``
   Search for bots (used for project scoped tokens).
``is:active``
   Search for active users.
``is:pending-removal``
   Search for accounts scheduled for
   :setting:`automatic removal due to inactivity <INACTIVE_ACCOUNT_EXPIRY>`,
   including overdue accounts awaiting removal.
``email:TEXT``
   Search for text within primary and verified sign-in e-mail addresses,
   ignoring case. For example, ``email:example.org`` finds addresses containing
   ``example.org``.
``ip:TEXT``
   Search by audit log IP address.
