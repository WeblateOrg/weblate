.. _subtitles:

Subtitle files
--------------

Weblate can translate various subtitle files:

* SubRip subtitle file (``*.srt``)
* MicroDVD subtitle file (``*.sub``)
* Advanced Substation Alpha subtitles file (``*.ass``)
* Substation Alpha subtitle file (``*.ssa``)

Line endings in translated text are normalized when saving subtitle files.
SubRip translations cannot contain timing lines, and empty text lines are
removed to keep the translation within its cue.

.. seealso::

   :doc:`tt:formats/subtitles`

.. include:: /snippets/format-features/srt-features.rst

Weblate configuration
+++++++++++++++++++++

+--------------------------------+-------------------------------------+
| Typical Weblate :ref:`component`                                     |
+================================+=====================================+
| File mask                      | ``path/*.srt``                      |
+--------------------------------+-------------------------------------+
| Monolingual base language file | ``path/en.srt``                     |
+--------------------------------+-------------------------------------+
| Template for new translations  | ``path/en.srt``                     |
+--------------------------------+-------------------------------------+
| File format                    | `SubRip subtitle file`              |
+--------------------------------+-------------------------------------+
