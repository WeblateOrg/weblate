// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

(() => {
  // Auto-resize a textarea to fit its content.
  // CSS `field-sizing: content` would be cleaner but Firefox doesn't implement it yet
  function autosizeTextarea(el) {
    const resize = () => {
      // Reset to 0 so the textarea collapses past any `rows` attribute default
      el.style.height = "0px";
      el.style.height = `${el.scrollHeight}px`;
    };
    el.addEventListener("input", resize);
    resize();
  }

  Prism.util.encode = function encode(tokens) {
    if (tokens instanceof Prism.Token) {
      return new Prism.Token(tokens.type, encode(tokens.content), tokens.alias);
    }
    if (Array.isArray(tokens)) {
      return tokens.map(encode);
    }
    return tokens.replace(/&/g, "&amp;").replace(/</g, "&lt;");
  };

  // Prism has already located real tags in the current target, including HTML
  // embedded in Markdown. Preserve its nested tokens (entities, format arguments,
  // and whitespace) when marking the fixed portions of each tag.
  function highlightHtmlPlaceables(output, policy) {
    for (const name of output.querySelectorAll(".token.tag > .token.tag")) {
      const tag = name.parentElement;
      const tagName = name.textContent.replace(/^<\/?/, "").toLowerCase();
      if (!Array.isArray(policy.tags[tagName]) || tag.closest(".token.code")) {
        continue;
      }

      const attributes = new Map();
      for (const value of tag.querySelectorAll(":scope > .attr-value")) {
        const key = value.previousElementSibling?.textContent.toLowerCase();
        attributes.set(key, value);
      }
      let editable = policy.tags[tagName];
      if (tagName === "meta") {
        const metadata = (key) =>
          attributes
            .get(key)
            ?.textContent.replace(/^=\s*["']?|["']$/g, "")
            .toLowerCase();
        if (
          policy.metadata.includes(metadata("name") || metadata("property"))
        ) {
          editable = ["content"];
        }
      }
      const values = new Set(
        editable
          .map((key) => attributes.get(key))
          .filter((value) => value && /^=\s*["']/.test(value.textContent)),
      );
      if (!values.size) {
        tag.classList.add("placeable");
        continue;
      }

      const parts = document.createDocumentFragment();
      let fixed;
      const appendFixed = (node) => {
        if (!fixed) {
          fixed = document.createElement("span");
          fixed.className = "token placeable";
          parts.append(fixed);
        }
        fixed.append(node);
      };
      for (const child of [...tag.childNodes]) {
        if (!values.has(child)) {
          appendFixed(child);
          continue;
        }
        // Prism tokenizes the equals sign and surrounding quotes as punctuation.
        let inValue = false;
        for (const item of [...child.childNodes]) {
          if (item.classList?.contains("punctuation")) {
            appendFixed(item);
            if (/^["']$/.test(item.textContent)) {
              inValue = !inValue;
            }
          } else if (inValue) {
            fixed = null;
            parts.append(item);
          } else {
            appendFixed(item);
          }
        }
      }
      tag.replaceChildren(parts);
    }
  }

  // Initialize on first use to preserve the loader's highlighting order.
  let grammarInitialized = false;

  function initializeGrammar() {
    if (grammarInitialized) {
      return;
    }
    Prism.languages.none = {};
    const icuXml = Prism.util.clone(Prism.languages["icu-message-format"]);
    icuXml.tag = Prism.util.clone(Prism.languages.markup.tag);
    icuXml.tag.pattern = /<\/?[a-z][^\s{}#'<>/,]*\s*\/?>/i;
    icuXml.entity = Prism.util.clone(Prism.languages.markup.entity);
    icuXml.string.pattern = /'[{}:=,<](?:[^']|'')*'(?!')/;
    Prism.languages["icu-message-format-xml"] = icuXml;
    grammarInitialized = true;
  }

  function initHighlight(root) {
    initializeGrammar();
    if (typeof ResizeObserver === "undefined") {
      return;
    }
    root.querySelectorAll("textarea[name='q']").forEach((input) => {
      const parent = input.parentElement;
      if (parent.classList.contains("editor-wrap")) {
        return;
      }

      input.addEventListener("keydown", (event) => {
        if (event.key === "Enter") {
          if (!event.repeat) {
            const form = event.target.form;
            const refresh = form.querySelector('button[name="refresh"]');
            if (refresh !== null) {
              form.requestSubmit(refresh);
            } else {
              form.requestSubmit();
            }
          }
          event.preventDefault();
        }
      });

      /* Create wrapper element */
      const wrapper = document.createElement("div");
      wrapper.setAttribute("class", "editor-wrap");

      /* Inject wrapper */
      parent.replaceChild(wrapper, input);

      /* Create highlighter */
      const highlight = document.createElement("div");
      highlight.setAttribute("class", "highlighted-output");
      highlight.setAttribute("role", "status");
      wrapper.appendChild(highlight);

      /* Add input to wrapper */
      wrapper.appendChild(input);

      const syncContent = () => {
        highlight.innerHTML = Prism.highlight(
          input.value,
          Prism.languages.weblatesearch,
          "weblatesearch",
        );
      };
      syncContent();
      input.addEventListener("input", syncContent);

      /* Handle scrolling */
      input.addEventListener("scroll", (_event) => {
        highlight.scrollTop = input.scrollTop;
        highlight.scrollLeft = input.scrollLeft;
      });

      /* Handle resizing */
      const resizeObserver = new ResizeObserver((entries) => {
        for (const entry of entries) {
          if (entry.target === input) {
            const rect = input.getBoundingClientRect();
            highlight.style.height = `${rect.height}px`;
            highlight.style.width = `${rect.width}px`;
          }
        }
      });

      resizeObserver.observe(input);
    });
    const translationHighlightLimit = 16_384;
    root.querySelectorAll(".highlight-editor").forEach((editor) => {
      const parent = editor.parentElement;
      const hasFocus = editor === document.activeElement;

      if (parent.classList.contains("editor-wrap")) {
        return;
      }

      const mode = editor.getAttribute("data-mode");
      const isTranslationEditor =
        editor.classList.contains("translation-editor");
      const htmlPolicy = JSON.parse(editor.dataset.htmlPlaceables || "null");

      /* Create wrapper element */
      const wrapper = document.createElement("div");
      wrapper.setAttribute("class", "editor-wrap");

      /* Inject wrapper */
      parent.replaceChild(wrapper, editor);

      /* Create highlighter */
      const highlight = document.createElement("div");
      highlight.setAttribute("class", "highlighted-output");
      if (editor.readOnly) {
        highlight.classList.add("readonly");
      }
      if (editor.disabled) {
        highlight.classList.add("disabled");
      }
      if (editor.classList.contains("font-monospace")) {
        highlight.classList.add("font-monospace");
      }
      highlight.setAttribute("role", "status");
      if (editor.hasAttribute("dir")) {
        highlight.setAttribute("dir", editor.getAttribute("dir"));
      }
      if (editor.hasAttribute("lang")) {
        highlight.setAttribute("lang", editor.getAttribute("lang"));
      }
      wrapper.appendChild(highlight);

      /* Add editor to wrapper */
      wrapper.appendChild(editor);
      if (hasFocus) {
        editor.focus();
      }

      /* Content synchronisation and highlighting */
      const getLanguageMode = () => {
        const languageMode = Prism.languages[mode];
        if (!isTranslationEditor) {
          return languageMode;
        }
        const placeables = editor.getAttribute("data-placeables");
        /* This should match WHITESPACE_REGEX in weblate/trans/formatting.py */
        const whitespaceRegex = new RegExp(
          [
            "  +|(^) +| +(?=$)| +\n|\n +|\t|",
            "\u00AD|\u1680|\u2000|\u2001|",
            "\u2002|\u2003|\u2004|\u2005|",
            "\u2006|\u2007|\u2008|\u2009|",
            "\u200A|\u202F|\u205F|\u3000",
          ].join(""),
        );
        const newlineRegex = /\n/;
        const nonBreakingSpaceRegex = /\u00A0+/;
        const nbspToken = {
          pattern: nonBreakingSpaceRegex,
          alias: "hlspace",
          inside: {
            "space-nbsp": /\u00A0/,
          },
        };
        const extension = {
          hlspace: {
            pattern: whitespaceRegex,
            lookbehind: true,
            inside: {
              "space-tab": /\t/,
              "space-nbsp": /\u2007/,
              "space-thin": /\u2009/,
              "space-narrow-nbsp": /\u202F/,
              "space-space":
                /[ \u00AD\u1680\u2000-\u2006\u2008\u200A\u205F\u3000]/,
            },
          },
          newline: {
            pattern: newlineRegex,
          },
          nbsp: nbspToken,
        };
        if (placeables) {
          extension.placeable = new RegExp(placeables);
        }
        const nestedTokens = {
          newline: { pattern: newlineRegex },
          nbsp: nbspToken,
        };
        if (placeables) {
          nestedTokens.placeable = {
            pattern: new RegExp(placeables),
            greedy: true,
          };
        }
        const injectNestedTokens = (grammar, visited) => {
          if (visited.has(grammar)) {
            return;
          }
          visited.add(grammar);
          for (const key in grammar) {
            // biome-ignore lint/suspicious/noPrototypeBuiltins: Firefox < 92 compatibility, Object.hasOwn(grammar, key) should be used instead
            if (grammar.hasOwnProperty(key)) {
              const value = grammar[key];
              const patterns = Array.isArray(value) ? value : [value];
              patterns.forEach((pattern) => {
                if (pattern?.inside) {
                  injectNestedTokens(pattern.inside, visited);
                  Object.assign(pattern.inside, nestedTokens);
                }
              });
            }
          }
        };
        /*
         * We can not use Prism.extend here as we want whitespace highlighting
         * to apply first. The code is borrowed from Prism.util.clone.
         */
        for (const key in languageMode) {
          // biome-ignore lint/suspicious/noPrototypeBuiltins: Firefox < 92 compatibility, Object.hasOwn(languageMode, key) should be used instead
          if (languageMode.hasOwnProperty(key)) {
            extension[key] = Prism.util.clone(languageMode[key]);
          }
        }
        if (htmlPolicy && !extension.tag) {
          extension.tag = Prism.util.clone(Prism.languages.markup.tag);
        }
        injectNestedTokens(extension, new Set());
        return extension;
      };
      let languageMode;
      const syncContent = () => {
        const plain =
          isTranslationEditor &&
          editor.value.length >= translationHighlightLimit;
        const wasPlain = highlight.hidden;
        if (plain !== wasPlain) {
          wrapper.classList.toggle("editor-wrap-plain", plain);
          highlight.hidden = plain;
          if (plain) {
            highlight.replaceChildren();
          }
        }
        if (plain) {
          return;
        }
        languageMode ??= getLanguageMode();
        highlight.innerHTML = Prism.highlight(editor.value, languageMode, mode);
        if (htmlPolicy) {
          highlightHtmlPlaceables(highlight, htmlPolicy);
        }
        if (wasPlain) {
          highlight.scrollTop = editor.scrollTop;
          highlight.scrollLeft = editor.scrollLeft;
        }
      };
      syncContent();
      editor.addEventListener("input", syncContent);

      /* Handle scrolling */
      editor.addEventListener("scroll", (_event) => {
        if (highlight.hidden) {
          return;
        }
        highlight.scrollTop = editor.scrollTop;
        highlight.scrollLeft = editor.scrollLeft;
      });

      /* Handle resizing */
      const resizeObserver = new ResizeObserver((entries) => {
        for (const entry of entries) {
          if (entry.target === editor) {
            const rect = editor.getBoundingClientRect();
            highlight.style.height = `${rect.height}px`;
            highlight.style.width = `${rect.width}px`;
          }
        }
      });

      resizeObserver.observe(editor);
      autosizeTextarea(editor);
    });
  }

  window.initHighlight = initHighlight;
})();
