Downloading and uploading translations
======================================

You can export files from a translation, make changes, and import them again. This allows
working offline, and then merging changes back into the existing translation.
This works even if it has been changed in the meantime.

.. note::

    Available options might be limited by
    :ref:`access control <access-control>` settings.

.. _download:

Downloading translations
------------------------

From the project or component dashboard, translatable files can be downloaded
in the :guilabel:`Files` menu.

The first option is to download the file in the original format as it is stored in the
repository. In this case, any pending changes in the translation are getting committed
and the up-to-date file is yield without any conversions.

You can also download the translation converted into one of the widely used
localization formats. The converted files will be enriched with data provided
in Weblate; such as additional context, comments or flags.

.. note::

   Format conversion changes the localization file representation, but does
   not translate between runtime message syntaxes such as ICU MessageFormat
   and C ``printf`` formatting. Use application-specific tooling when consumers
   need different placeholder syntaxes or a compiled resource format not
   offered by Weblate.

Several file formats are available via the :guilabel:`Files` ↓
:guilabel:`Customize download` menu:

* gettext PO (``po``)
* XLIFF 1.1 with gettext extensions (``xliff``)
* XLIFF 1.1 (``xliff11``)
* XLIFF 1.1 (plain text) (``xliff11-plain``)
* TermBase eXchange (``tbx``)
* Translation Memory eXchange (``tmx``)
* gettext MO (only available when translation is using gettext PO) (``mo``)
* CSV (``csv``)
* Excel Open XML (``xlsx``)
* JSON (only available for monolingual translations) (``json``)
* JSON nested structure file (only available for monolingual translations) (``json-nested``)
* Android String Resource (only available for monolingual translations) (``aresource``)
* iOS strings (only available for monolingual translations) (``strings``)

Choose :guilabel:`XLIFF 1.1 (plain text)` to edit markup as text in another
translation tool. For example, a link such as ``<a href="/">Home</a>`` appears
as editable text in the tool. Keep the tags when translating, then upload the
edited ``.xlf`` file to your gettext PO or plain-text XLIFF component.
For XLIFF components configured to support placeables, choose :guilabel:`XLIFF 1.1`
to preserve inline elements when uploading the edited file.

Android String Resource exports preserve valid resource names. Empty keys and
keys that are not valid Android resource names are replaced with identifiers
based on the string checksum, with numeric suffixes added to avoid collisions.
This changes only the exported identifiers, not the keys stored in Weblate.

New keys in JSON nested structure files can have up to 32 path levels and
leave at most 10,000 empty list positions in total across new keys in one
operation. Existing dense lists can still be appended to, regardless of their
length.

JSON nested structure file exports turn keys such as ``app.items[2]`` into
nested objects and lists. Keys nested more than 32 levels deep, and keys whose
list indexes would exhaust the file-wide budget of 10,000 unused list
positions, are stored as plain top-level keys, the same way as in the JSON
export. If the root is a list and any key is stored literally, the entire file
is exported as flat JSON to preserve all its keys.

.. hint::

   The content available in the converted files differs based on file format
   features, you can find overview in :ref:`fmt_capabs`.

.. image:: /screenshots/file-download.webp

.. seealso::

   * :http:get:`/api/translations/(string:project)/(string:component)/(string:language)/file/`
   * :setting:`WEBLATE_EXPORTERS`

.. _download-multi:

Downloading components, categories or projects
----------------------------------------------

Translation files for a component, category or project can be downloaded at
once via the :guilabel:`Files` menu. The download is always served as a ZIP
file, and you can choose original or converted formats similarly as in
:ref:`download`.

.. seealso::

   :http:get:`/api/components/(string:project)/(string:component)/file/`

.. _upload:

Uploading translations
----------------------

When you have made your changes, use :guilabel:`Upload translation`
in the :guilabel:`Files` menu.

You must be logged in to upload translations, even if upload permissions have
been assigned to the Guests team.

Uploads are processed in the background, with progress and results shown in the
notification. You can have one upload queued or running at a time through the
web interface.
Suggestion uploads are limited to 20,000 content strings present in the uploaded
file, including strings which are skipped or do not match. Source-template
strings absent from the upload do not count toward this limit. Split larger
suggestion files before uploading.
Other upload methods use the general :setting:`TRANSLATION_MAX_UNITS` limit.
For translation uploads, when several uploaded entries match the same string,
Weblate applies only one.
An exact context match takes precedence. Among equally matched entries, the
first is used unless the upload replaces existing translations, when the last
is used.

In the web interface, translation uploads and translation-memory imports share
the per-user :setting:`RATELIMIT_UPLOAD_ATTEMPTS` budget. The API supports
multiple outstanding uploads.

.. image:: /screenshots/file-upload.webp

.. _upload-file:

Supported file formats
++++++++++++++++++++++

Any file in a supported file format can be uploaded, but it is still
recommended to use the same file format as the one used for translation, otherwise some
features might not be translated properly.

.. seealso::

   * :ref:`formats`
   * :doc:`/user/files`

.. _upload-string-length:

String length limits
++++++++++++++++++++

Translations merged into existing strings use the same limit as the
translation editor, which depends on the ``max-length`` flag and the source
string length. When adding new strings or replacing the file, each source
string, translation, and string metadata value stored from the file is limited
to 101,000 characters. Text which Weblate already stores, for example from the
template file in the repository, is not limited.

An upload containing a string that is too long is rejected as a whole, and
nothing from the file is imported. When adding suggestions, strings that are
too long are skipped instead and counted as skipped in the upload result.

The size of the whole file is limited separately by
:setting:`TRANSLATION_UPLOAD_MAX_SIZE`.

.. _upload-ignore_language:

Language checking
+++++++++++++++++

Weblate checks language metadata declared in uploaded files when the format
provides it, including PO, XLIFF, Qt Linguist, and ARB files. Uploads declaring
a different language are rejected. Known language aliases and variants sharing
a base language are accepted, for example Portuguese and Brazilian Portuguese.
Files without recognized language metadata can still be uploaded. Weblate does
not infer the language from the filename or translated text.

Select :guilabel:`Ignore language mismatch` to upload a file despite a language
mismatch. This does not bypass other upload checks or permissions. When updating
source strings, Weblate checks the declared source language instead of the target
language.

.. _upload-method:

Import methods
++++++++++++++

These are the choices presented when uploading translation files:

.. image:: /screenshots/file-import-methods.webp

Add as translation (``translate``)
    Imported strings are added as translations to existing strings. This is the most common usecase, and
    the default behavior.

    Only translations are used from the uploaded file and no additional content.

    This option is available only if the user has the :ref:`"Edit strings" permission <privileges>`.
Add as suggestion (``suggest``)
    Imported strings are added as suggestions. Do this when you want to have your
    uploaded strings reviewed.

    Only translations are used from the uploaded file and no additional content.

    This option is available only if the user has the :ref:`"Add suggestion" permission <privileges>`.
Add as approved translation (``approve``)
    Imported strings are added as approved translations. Do this when you already
    reviewed your translations before uploading them.

    Only translations are used from the uploaded file and no additional content.

    This option is available only if the user has the :ref:`"Review strings" permission <privileges>`.
Add as translation needing edit (``fuzzy``)
    Imported strings are added as translations needing edit. This can be useful
    when you want translations to be used, but also reviewed.

    Only translations are used from the uploaded file and no additional content.

    This option is available only if the user has the :ref:`"Edit strings" permission <privileges>`.
Replace existing translation file (``replace``)
    Existing file is replaced with new content. This can lead to loss of existing
    translations, use with caution.

    This option is available only if the user has the
    :ref:`"Edit component settings" permission or "Add new string", "Remove a string" and "Edit strings" permissions <privileges>`.
    When reviews are enabled, the :ref:`"Review strings" permission <privileges>`
    is also required because the file can contain approved strings.
Update source strings (``source``)
    Updates source strings in bilingual translation file. This is similar to
    what :ref:`addon-weblate.gettext.msgmerge` does.

    This option is available only for some file formats and only if the user has the
    :ref:`"Upload translations" permission <privileges>`.
Add new strings (``add``)
    Adds new strings to the translation. It skips the ones which already exist.

    In case you want to both add new strings and update existing translations,
    upload the file second time with :guilabel:`Add as translation`.

    Only source, translation and key (context) are used from the uploaded file.

    The upload is rejected if the file format does not accept a new key, for
    example when it conflicts with an existing key in a nested file.

    This option is available only with :ref:`component-manage_units` turned on
    and only if the user has the :ref:`"Add new string" permission <privileges>`.

.. seealso::

   :http:post:`/api/translations/(string:project)/(string:component)/(string:language)/file/`

.. _upload-conflicts:

Conflicts handling
++++++++++++++++++

Defines how to deal with uploaded strings which are already translated:

Change only untranslated strings (``ignore``)
   Ignore uploaded translations which are already translated.
Change translated strings (``replace-translated``)
   Replace existing translations with uploaded ones, but keep approved ones.
Change translated and approved strings (``replace-approved``)
   Replace existing translations with uploaded ones, including approved ones.

.. _upload-fuzzy:

Strings needing edit
++++++++++++++++++++

There is also an option for how to handle strings needing edit in the imported
file. Such strings can be handle in one of the three following ways: "Do not
import", "Import as string needing edit", or "Import as translated".

.. _upload-author-name:
.. _upload-author-email:

Overriding authorship
+++++++++++++++++++++

With admin permissions, you can also specify authorship of uploaded file. This
can be useful in case you've received the file in another way and want to merge
it into existing translations while properly crediting the actual author.
