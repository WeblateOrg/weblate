// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

(() => {
  const EditorBase = WLT.Editor.Base;

  function ZenEditor() {
    EditorBase.call(this);

    window.addEventListener("scroll", () => {
      const loadingNext = document.getElementById("loading-next");
      const loader = document.getElementById("zen-load");
      if (loadingNext === null || loader === null) {
        return;
      }

      if (
        window.scrollY >=
        document.documentElement.scrollHeight - 2 * window.innerHeight
      ) {
        if (
          document.getElementById("last-section") !== null ||
          getComputedStyle(loadingNext).display !== "none"
        ) {
          return;
        }
        loadingNext.style.display = "";

        const newOffset = 20 + Number.parseInt(loader.dataset.offset, 10);
        loader.dataset.offset = String(newOffset);

        fetch(`${loader.getAttribute("href")}&offset=${newOffset}`, {
          credentials: "same-origin",
          headers: { "X-Requested-With": "XMLHttpRequest" },
        })
          .then((response) => {
            if (response.status === 409) {
              loader.remove();
              loadingNext.style.display = "none";
              addAlert(
                gettext(
                  "Your previous search results are no longer available. Refresh results to continue.",
                ),
                "info",
              );
              return null;
            }
            if (!response.ok) {
              throw new Error(`HTTP ${response.status}`);
            }
            return response.text();
          })
          .then((data) => {
            if (data === null) {
              return;
            }
            loadingNext.style.display = "none";

            const tfoot = document.querySelector(".zen tfoot");
            if (!tfoot) {
              return;
            }
            const previous = tfoot.previousElementSibling;
            tfoot.insertAdjacentHTML("beforebegin", data);
            for (
              let row = tfoot.previousElementSibling;
              row && row !== previous;
              row = row.previousElementSibling
            ) {
              if (row.matches(".zen-unit")) {
                WLT.Editor.initHighlightControls(row);
              }
            }

            this.init();
            initHighlight(document);
            syncSuggestionIndicators();
          })
          .catch((err) => {
            loadingNext.style.display = "none";
            addAlert(err.message);
          });
      }
    });

    /*
     * Ensure current editor is reasonably located in the window
     * - show whole element if moving back
     * - scroll down if in bottom half of the window
     */
    delegate(document, "focusin", ".zen .translation-editor", function () {
      const container = this.closest(".translator")?.closest("tr");
      const current = window.scrollY;
      const tbody = this.closest("tbody");
      if (!tbody) {
        return;
      }
      const rowOffset = tbody.getBoundingClientRect().top + window.scrollY;
      if (rowOffset < current || rowOffset - current > window.innerHeight / 2) {
        // Scroll to view source string
        window.scrollTo({ top: rowOffset, behavior: "smooth" });
        // Stick the editor to the bottom of the screen when out of view
        for (const el of document.querySelectorAll(".sticky-bottom")) {
          el.classList.remove("sticky-bottom"); // Hide previous
        }
        if (container) {
          container.classList.add("sticky-bottom");
          for (const hide of container.querySelectorAll(".hide-sticky")) {
            hide.addEventListener("click", () => {
              container.classList.remove("sticky-bottom");
            });
          }
        }
      }
    });

    hotkeys("ctrl+end,command+end", () => {
      const units = document.querySelectorAll(".zen-unit");
      units[units.length - 1]?.querySelector(".translation-editor")?.focus();
      return false;
    });
    hotkeys("ctrl+home,command+home", () => {
      document
        .querySelector(".zen-unit")
        ?.querySelector(".translation-editor")
        ?.focus();
      return false;
    });
    hotkeys("ctrl+pagedown,command+pagedown", () => {
      const focus = document.activeElement;
      if (!focus || focus === document.body) {
        document
          .querySelector(".zen-unit")
          ?.querySelector(".translation-editor")
          ?.focus();
      } else {
        focus
          .closest(".zen-unit")
          ?.nextElementSibling?.querySelector(".translation-editor")
          ?.focus();
      }
      return false;
    });
    hotkeys("ctrl+pageup,command+pageup", () => {
      const focus = document.activeElement;
      if (!focus || focus === document.body) {
        const units = document.querySelectorAll(".zen-unit");
        units[units.length - 1]?.querySelector(".translation-editor")?.focus();
      } else {
        focus
          .closest(".zen-unit")
          ?.previousElementSibling?.querySelector(".translation-editor")
          ?.focus();
      }
      return false;
    });

    window.addEventListener("beforeunload", (e) => {
      if (document.querySelector(".translation-modified") !== null) {
        e.preventDefault();
        e.returnValue = gettext(
          "There are some unsaved changes, are you sure you want to leave?",
        );
      }
    });
  }
  ZenEditor.prototype = Object.create(EditorBase.prototype);
  ZenEditor.prototype.constructor = ZenEditor;

  ZenEditor.prototype.init = function () {
    EditorBase.prototype.init.call(this);

    /* Minimal height for side-by-side editor */
    const getContentHeight = (el) =>
      Number.parseFloat(getComputedStyle(el).height) || 0;
    for (const translator of document.querySelectorAll(
      ".zen-horizontal .translator",
    )) {
      const tdHeight = getContentHeight(translator);
      const form = translator.querySelector("form");
      const contentHeight = form ? getContentHeight(form) : 0;
      const editors = translator.querySelectorAll(".translation-editor");
      let editorHeight = 0;
      for (const editor of editors) {
        editorHeight += getContentHeight(editor);
      }
      /* There is 10px padding */
      const minHeight =
        (tdHeight - (contentHeight - editorHeight - 10)) / editors.length;
      for (const editor of editors) {
        editor.style.minHeight = `${minHeight}px`;
      }
    }
  };

  /* Handlers */

  const getStatusCell = (root, checksum) =>
    root?.querySelector(`[id="status-${checksum}"]`) ?? null;

  function syncReviewState(form, state, syncControl = true) {
    const initialState = form.querySelector("input[name=initial_state]");
    if (initialState) {
      initialState.value = state;
    }
    if (!syncControl) {
      return;
    }
    const hiddenReview = form.querySelector(
      'input[name=review][type="hidden"]',
    );
    if (hiddenReview) {
      hiddenReview.value = state;
    } else {
      const review = form.querySelector(`input[name=review][value="${state}"]`);
      if (review) {
        review.checked = true;
      }
    }
  }

  delegate(document, "focusin", ".translation-editor", function () {
    const row = this.closest("tr");
    if (!row) {
      return;
    }
    const checksum = row.querySelector("[name=checksum]")?.value;
    const statusdiv = getStatusCell(row, checksum);
    const focusTimeout = row._focusTimer;
    // Focus returned quickly; cancel pending save
    if (focusTimeout) {
      statusdiv?.classList.remove("unit-state-save-timeout");
      clearTimeout(focusTimeout);
      row._focusTimer = undefined;
    }
  });

  delegate(document, "focusout", ".translation-editor", function () {
    const row = this.closest("tr");
    if (!row) {
      return;
    }
    const checksum = row.querySelector("[name=checksum]")?.value;
    const statusdiv = getStatusCell(row, checksum);
    // Editor lost focus and has changes
    if (this.classList.contains("has-changes")) {
      statusdiv?.classList.add("unit-state-save-timeout");
      const focusTimeout = setTimeout(() => {
        row._focusTimer = undefined;
        handleTranslationChange.call(this);
      }, 1000); // Grace period before saving
      row._focusTimer = focusTimeout;
    }
  });

  // Allow immediate saves for checkbox/radio changes
  delegate(document, "change", ".fuzzy_checkbox", function () {
    handleTranslationChange.call(this);
  });
  delegate(document, "change", ".review_radio", function () {
    handleTranslationChange.call(this);
  });

  function handleTranslationChange() {
    const row = this.closest("tr");
    if (!row) {
      return;
    }
    const checksum = row.querySelector("[name=checksum]")?.value;
    const statusdiv = getStatusCell(row, checksum);
    const form = row.querySelector(".translator form");
    if (!form || !statusdiv) {
      return;
    }
    const submittedData = new URLSearchParams(new FormData(form));
    const payload = submittedData.toString();
    const lastPayload = statusdiv._lastPayload;

    // Guard: skip if a save is already happening
    if (statusdiv.classList.contains("unit-state-saving")) {
      setTimeout(() => {
        handleTranslationChange.call(this); // Reinvoke
      }, 100);
      return;
    }

    // First save
    if (lastPayload === undefined) {
      statusdiv._lastPayload = payload;
    }
    // Guard: skip if nothing has changed
    if (payload === lastPayload) {
      statusdiv.classList.remove("unit-state-save-timeout");
      return;
    }

    row.classList.add("translation-modified");
    statusdiv.classList.add("unit-state-saving");
    statusdiv._lastPayload = payload;
    bumpUnitVersion(row.closest(".zen-unit"));

    fetch(form.getAttribute("action"), {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
      body: payload,
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        return response.json();
      })
      .then((data) => {
        for (const val of data.messages) {
          addAlert(val.text, val.kind);
        }

        if (data.unit_state_class === undefined) {
          statusdiv._lastPayload = undefined;
          row.classList.remove("translation-saved");
          return;
        }
        statusdiv.setAttribute(
          "class",
          `unit-state-cell ${data.unit_state_class}`,
        );
        statusdiv.setAttribute("title", data.unit_state_title);
        updateZenChecks(row.closest(".zen-unit"), data.checks_html);

        if (data.translationsum === "") {
          row.classList.remove("translation-saved");
          return;
        }

        const currentData = new URLSearchParams(new FormData(form));
        const unchanged = currentData.toString() === payload;
        if (unchanged) {
          row.classList.remove("translation-modified");
          row.classList.add("translation-saved");
          row.querySelector("#unsaved-label")?.remove();
          for (const el of row.querySelectorAll(".translation-editor")) {
            el.classList.remove("has-changes");
          }
        } else {
          row.classList.remove("translation-saved");
        }

        const sum = row.querySelector("input[name=translationsum]");
        if (sum) {
          sum.value = data.translationsum;
        }
        syncReviewState(
          form,
          data.initial_state,
          currentData.get("review") === submittedData.get("review"),
        );

        // Suggestion diffs are against the saved target
        if ("has_suggestions" in data) {
          updateZenSuggestions(row.closest(".zen-unit"), data);
        }
      })
      .catch((err) => {
        addAlert(err.message);
      })
      .finally(() => {
        bumpUnitVersion(row.closest(".zen-unit"));
        statusdiv.classList.remove("unit-state-saving");
        statusdiv.classList.remove("unit-state-save-timeout");
        row._saveTimer = undefined;
      });
  }

  /* Checks */

  /* Replace the checks of a Zen row with the rendered ones */
  function updateZenChecks(unit, html) {
    const container = unit.querySelector(".zen-checks");
    const focused = container.contains(document.activeElement)
      ? document.activeElement.closest(".check")
      : null;
    const index = [...container.children].indexOf(focused);
    const selector = document.activeElement.matches(".check-dismiss")
      ? ".check-dismiss"
      : "a";
    container.innerHTML = html;
    // Keep the keyboard on the check now at that place, or in the editor
    if (focused) {
      (
        container.children[index]?.querySelector(selector) ??
        getUnitEditors(unit)[0]
      )?.focus();
    }
  }

  delegate(document, "click", ".zen-checks .check-dismiss", function (e) {
    e.preventDefault();
    const container = this.closest(".zen-checks");
    fetch(this.getAttribute("href"), {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
      body: new URLSearchParams({
        csrfmiddlewaretoken: document.querySelector("#link-post input").value,
      }),
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        // Discard a refresh already on its way, which still lists the check
        bumpUnitVersion(container.closest(".zen-unit"));
        return fetchZenUnit(container);
      })
      .catch((err) => {
        addAlert(err.message);
      });
  });

  /* Suggestions */

  const ACCEPT_MODES = new Set(["accept", "accept_edit", "accept_approve"]);

  const getUnitEditors = (unit) =>
    unit.querySelectorAll(".translator .translation-editor");

  const unitHasChanges = (unit) =>
    unit.querySelector(".translator .translation-editor.has-changes") !== null;

  /* Bumped whenever a unit is being changed, to discard outdated refreshes */
  const bumpUnitVersion = (unit) => {
    if (unit) {
      unit._zenVersion = (unit._zenVersion ?? 0) + 1;
    }
  };
  const getUnitVersion = (unit) => unit?._zenVersion ?? 0;

  const suggestionKey = (el) =>
    el.closest("[data-suggestion-id]")?.dataset.suggestionId;

  /* Clone suggestion into the editor of the same unit */
  delegate(
    document,
    "click",
    ".zen-suggestions .js-copy-suggestion",
    function (e) {
      e.preventDefault();
      const unit = this.closest(".zen-unit");
      const editors = unit ? getUnitEditors(unit) : [];
      if (editors.length) {
        WLT.Utils.copySuggestion(this, editors);
      }
    },
  );

  delegate(document, "submit", ".zen-suggestion-form", function (e) {
    e.preventDefault();
    handleSuggestionAction(this, e.submitter);
  });

  function handleSuggestionAction(form, button) {
    if (!button?.name) {
      return;
    }
    const mode = button.name;
    const unit = form.closest(".zen-unit");
    const checksum = form.querySelector("[name=checksum]")?.value;
    const statusdiv = getStatusCell(unit, checksum);
    if (!unit || !statusdiv) {
      return;
    }

    // Guard: wait for a running save to finish
    if (statusdiv.classList.contains("unit-state-saving")) {
      setTimeout(() => {
        handleSuggestionAction(form, button); // Reinvoke
      }, 100);
      return;
    }

    // Guard: accepting overwrites the editor, do not lose pending edits
    if (ACCEPT_MODES.has(mode) && unitHasChanges(unit)) {
      addAlert(
        gettext("Save or discard your changes before accepting a suggestion."),
        "warning",
      );
      return;
    }

    const payload = new URLSearchParams();
    payload.append(
      "csrfmiddlewaretoken",
      form.querySelector("[name=csrfmiddlewaretoken]")?.value ?? "",
    );
    payload.append(
      "unit_id",
      form.querySelector("[name=unit_id]")?.value ?? "",
    );
    payload.append("checksum", checksum);
    payload.append(mode, button.value);
    if (mode === "delete" || mode === "spam") {
      const rejection = form.elements.namedItem("rejection");
      payload.append("rejection", rejection?.value ?? "");
    }

    statusdiv.classList.add("unit-state-saving");
    bumpUnitVersion(unit);

    fetch(form.getAttribute("action"), {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "Content-Type": "application/x-www-form-urlencoded",
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
      body: payload.toString(),
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        return response.json();
      })
      .then((data) => {
        applyZenUnitData(unit, data);
      })
      .catch((err) => {
        addAlert(err.message);
      })
      .finally(() => {
        bumpUnitVersion(unit);
        statusdiv.classList.remove("unit-state-saving");
      });
  }

  /* Remember the focused suggestion action before the block is re-rendered */
  function getSuggestionFocus(container) {
    const active = container?.contains(document.activeElement)
      ? document.activeElement
      : null;
    const row = active?.closest(".history-row");
    if (!row) {
      return null;
    }
    const rows = [...container.querySelectorAll(".history-row")];
    const name = active.getAttribute("name");
    const action = active.dataset.suggestionAction;
    return {
      key: suggestionKey(active),
      selector: name
        ? `[name="${CSS.escape(name)}"]`
        : action
          ? `[data-suggestion-action="${CSS.escape(action)}"]`
          : ".dropdown-toggle",
      index: rows.indexOf(row),
      inMenu: active.closest(".dropdown-menu") !== null,
    };
  }

  /* Keep the keyboard in the suggestions, even when the focused one is gone */
  function restoreSuggestionFocus(unit, container, focus) {
    if (!focus) {
      return;
    }
    const rows = container
      ? [...container.querySelectorAll(".history-row")]
      : [];
    const previousRow = rows.find(
      (row) => row.dataset.suggestionId === focus.key,
    );
    const row = previousRow ?? rows[Math.min(focus.index, rows.length - 1)];
    const toggle = row?.querySelector(".dropdown-toggle");
    const previousAction = previousRow?.querySelector(focus.selector);
    if (
      previousAction &&
      focus.inMenu &&
      previousAction.closest(".dropdown-menu")
    ) {
      bootstrap.Dropdown.getOrCreateInstance(toggle).show();
    }
    const target =
      previousAction ??
      row?.querySelector(".content-actions > button") ??
      toggle ??
      getUnitEditors(unit)[0];
    target?.focus();
  }

  /* Replace the suggestions block of a Zen row with the rendered one */
  function updateZenSuggestions(unit, data) {
    if (!unit) {
      return;
    }
    const container = unit.querySelector(".zen-suggestions-container");
    const focus = getSuggestionFocus(container);
    if (data.has_suggestions) {
      if (container) {
        const rejections = new Map();
        for (const input of container.querySelectorAll(
          "input[name=rejection]",
        )) {
          if (input.value) {
            rejections.set(suggestionKey(input), input.value);
          }
        }

        disposeSuggestionMenus(container);
        container.innerHTML = data.suggestions_html;
        WLT.Editor.initHighlightControls(unit);
        initHighlight(container);

        for (const input of container.querySelectorAll(
          "input[name=rejection]",
        )) {
          const value = rejections.get(suggestionKey(input));
          if (value !== undefined) {
            input.value = value;
          }
        }
        restoreSuggestionFocus(unit, container, focus);
      }
    } else {
      disposeSuggestionMenus(container);
      unit.querySelector(".zen-suggestions-row")?.remove();
      restoreSuggestionFocus(unit, null, focus);
    }
    updateSuggestionsIndicator(unit, data.has_suggestions ? container : null);
  }

  function disposeSuggestionMenus(container) {
    for (const toggle of container?.querySelectorAll(".dropdown-toggle") ??
      []) {
      const dropdown = bootstrap.Dropdown.getInstance(toggle);
      dropdown?.hide();
      dropdown?.dispose();
    }
  }

  /* Keep the per-string suggestion count in sync */
  function updateSuggestionsIndicator(unit, container) {
    const indicator = unit.querySelector(".zen-suggestions-indicator");
    if (!indicator) {
      return;
    }
    const count = container
      ? container.querySelectorAll(".history-row").length
      : 0;
    if (count === 0) {
      indicator.remove();
      return;
    }
    const text = interpolate(
      ngettext("%s suggestion", "%s suggestions", count),
      [count],
    );
    indicator.querySelector(".zen-suggestions-count").textContent = count;
    for (const label of indicator.querySelectorAll(".zen-suggestions-label")) {
      label.textContent = text;
    }
  }

  /* Resync a Zen row from the JSON payload of the zen unit endpoints */
  function applyZenUnitData(unit, data) {
    for (const val of data.messages) {
      addAlert(val.text, val.kind);
    }

    const checksum = data.checksum;

    updateZenSuggestions(unit, data);
    updateZenChecks(unit, data.checks_html);

    // State cell
    const statusdiv = getStatusCell(unit, checksum);
    if (statusdiv) {
      statusdiv.setAttribute(
        "class",
        `unit-state-cell ${data.unit_state_class}`,
      );
      statusdiv.setAttribute("title", data.unit_state_title);
    }

    // Editor content, only when the target has changed
    if (data.target === null) {
      return;
    }
    const form = unit.querySelector(".translator form");
    const editors = getUnitEditors(unit);
    if (unitHasChanges(unit)) {
      const sum = form?.querySelector("input[name=translationsum]");
      const initialState = form?.querySelector("input[name=initial_state]");
      if (
        (sum && sum.value !== data.translationsum) ||
        (initialState && initialState.value !== String(data.initial_state))
      ) {
        addAlert(
          gettext(
            "The translation was changed while you were editing it, your unsaved changes were kept.",
          ),
          "warning",
        );
      }
      return;
    }
    editors.forEach((el, i) => {
      if (i < data.target.length) {
        replaceValue(el, data.target[i]);
      }
    });
    if (form) {
      syncReviewState(form, data.initial_state);
      const fuzzy = form.querySelector("input[name=fuzzy]");
      if (fuzzy) {
        fuzzy.checked = data.fuzzy;
      }
      const sum = form.querySelector("input[name=translationsum]");
      if (sum) {
        sum.value = data.translationsum;
      }
    }
    for (const el of editors) {
      el.classList.remove("has-changes");
    }
    for (const label of unit.querySelectorAll("#unsaved-label")) {
      label.remove();
    }
    form?.closest("tr")?.classList.remove("translation-modified");
    if (form && statusdiv) {
      statusdiv._lastPayload = new URLSearchParams(
        new FormData(form),
      ).toString();
    }
    if (data.mode === "accept_edit") {
      editors[0]?.focus();
    }
  }

  function fetchZenUnit(list) {
    const unit = list.closest(".zen-unit");
    const { unitUrl: url, checksum, unitId } = list.dataset;
    if (!unit || !url) {
      return Promise.resolve();
    }
    const statusdiv = getStatusCell(unit, checksum);
    // Guard: a running save would make the response outdated on arrival
    if (statusdiv?.classList.contains("unit-state-saving")) {
      return new Promise((resolve) => {
        setTimeout(() => {
          resolve(fetchZenUnit(list)); // Reinvoke
        }, 100);
      });
    }
    const params = new URLSearchParams({
      checksum,
      unit_id: unitId,
    });
    const version = getUnitVersion(unit);
    return fetch(`${url}?${params}`, {
      credentials: "same-origin",
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        return response.json();
      })
      .then((data) => {
        // Discard: the unit was changed while the refresh was in flight
        if (getUnitVersion(unit) !== version) {
          return;
        }
        applyZenUnitData(unit, data);
      })
      .catch((err) => {
        addAlert(err.message);
      });
  }

  function refreshZenSuggestions() {
    const [first, ...rest] = document.querySelectorAll(".zen-suggestion-list");
    if (!first) {
      return;
    }
    fetchZenUnit(first).then(() => {
      for (const list of rest) {
        fetchZenUnit(list);
      }
    });
  }

  document.addEventListener("weblate:suggestions-changed", () => {
    refreshZenSuggestions();
  });

  /* Suggestions visibility toggle, remembered in local storage */

  const SUGGESTIONS_STORAGE_KEY = "zen-suggestions";

  /* Expose the suggestions visibility on the per-string counts */
  function syncSuggestionIndicators() {
    const expanded = !document
      .querySelector("table.zen")
      ?.classList.contains("zen-hide-suggestions");
    for (const indicator of document.querySelectorAll(
      ".zen-suggestions-indicator",
    )) {
      indicator.setAttribute("aria-expanded", String(expanded));
    }
  }

  function initSuggestionsToggle() {
    const button = document.getElementById("zen-toggle-suggestions");
    const label = document.getElementById("zen-toggle-suggestions-label");
    const table = document.querySelector("table.zen");
    if (!button || !label || !table) {
      return;
    }

    const apply = (visible) => {
      table.classList.toggle("zen-hide-suggestions", !visible);
      syncSuggestionIndicators();
      const text = visible
        ? gettext("Hide suggestions")
        : gettext("Show suggestions");
      label.textContent = text;
      button.title = text;
      button.setAttribute("aria-label", text);
    };

    let visible = false;
    try {
      visible = localStorage.getItem(SUGGESTIONS_STORAGE_KEY) === "shown";
    } catch (_error) {
      /* Local storage can be unavailable, keep suggestions hidden */
    }
    apply(visible);

    const setVisible = (value) => {
      visible = value;
      apply(visible);
      try {
        localStorage.setItem(
          SUGGESTIONS_STORAGE_KEY,
          visible ? "shown" : "hidden",
        );
      } catch (_error) {
        /* Ignore, the toggle still works for this page */
      }
    };

    button.addEventListener("click", () => {
      setVisible(!visible);
    });

    // The per-string count toggles suggestions, moving to those of the string
    // when showing them
    delegate(document, "click", ".zen-suggestions-indicator", function () {
      if (visible) {
        setVisible(false);
        return;
      }
      setVisible(true);
      const container = this.closest(".zen-unit")?.querySelector(
        ".zen-suggestions-container",
      );
      if (container) {
        container.tabIndex = -1;
        container.focus({ preventScroll: true });
        container.scrollIntoView({ block: "nearest" });
      }
    });
  }

  document.addEventListener("DOMContentLoaded", () => {
    new ZenEditor();
    initSuggestionsToggle();
  });
})();
