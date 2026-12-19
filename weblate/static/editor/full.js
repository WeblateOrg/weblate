// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

(() => {
  const EditorBase = WLT.Editor.Base;

  // Shared two-step keyboard sequence state.
  // Only one sequence can be pending at a time — starting a new one cancels
  // the previous.
  const _seqState = { name: null, timer: null };

  function _seqStart(name) {
    clearTimeout(_seqState.timer);
    _seqState.name = name;
    _seqState.timer = setTimeout(() => {
      _seqState.name = null;
    }, 2000);
  }

  function _seqMatch(name) {
    if (_seqState.name === name) {
      clearTimeout(_seqState.timer);
      _seqState.name = null;
      return true;
    }
    return false;
  }

  // Machinery rows store their raw payload as JSON in a data attribute so that
  // it survives DOM operations without relying on jQuery's data cache.
  function setRawData(row, data) {
    row.dataset.raw = JSON.stringify(data);
  }

  function getRawData(row) {
    return row?.dataset.raw ? JSON.parse(row.dataset.raw) : undefined;
  }

  const DETAILS_STORAGE_KEY = "translate-details";

  function machineryRows(el) {
    return Array.from(el.children).filter((child) =>
      child.matches(".machinery-row"),
    );
  }

  function FullEditor() {
    EditorBase.call(this);

    this.csrfToken = document.querySelector("#link-post input")?.value;

    this.initTranslationForm();
    this.initTabs();
    this.initDetails();
    this.initChecks();
    this.initGlossary();
    this.initSuggestions();

    const copyMachinery = (row, mark) => {
      const raw = getRawData(row);
      if (!raw) {
        return;
      }
      if (raw.multivalue) {
        WLT.Editor.insertEditor(raw.text, row, true);
      } else {
        for (const pluralForm of raw.plural_forms) {
          const area = this.translationArea[pluralForm];
          if (area) {
            replaceValue(area, raw.text);
          }
        }
      }
      mark(this.translationForm);
    };

    /* Copy machinery results */
    delegate(this.editors, "click", ".js-copy-machinery", (e) => {
      copyMachinery(e.target.closest(".machinery-row"), WLT.Utils.markFuzzy);
    });

    /* Copy and save machinery results */
    delegate(this.editors, "click", ".js-copy-save-machinery", (e) => {
      copyMachinery(
        e.target.closest(".machinery-row"),
        WLT.Utils.markTranslated,
      );
      submitForm({ target: this.translationArea[0] });
    });

    /* Copy, approve and save machinery results */
    delegate(this.editors, "click", ".js-copy-approve-save-machinery", (e) => {
      copyMachinery(e.target.closest(".machinery-row"), WLT.Utils.markApproved);
      submitForm({ target: this.translationArea[0] });
    });

    this.initMachineryDeleteDialog();

    hotkeys("alt+end", () => {
      const button = document.getElementById("button-end");
      if (button?.href) {
        window.location = button.href;
      }
      return false;
    });
    hotkeys("alt+pagedown,ctrl+down,command+down,alt+down", () => {
      const button = document.getElementById("button-next");
      if (button?.href) {
        window.location = button.href;
      }
      return false;
    });
    hotkeys("alt+pageup,ctrl+up,command+up,alt+up", () => {
      const button = document.getElementById("button-prev");
      if (button?.href) {
        window.location = button.href;
      }
      return false;
    });
    hotkeys("alt+home", () => {
      const button = document.getElementById("button-first");
      if (button?.href) {
        window.location = button.href;
      }
      return false;
    });
    hotkeys("ctrl+o,command+o", () => {
      document
        .querySelector(".source-language-group [data-clone-value]")
        ?.click();
      return false;
    });
    hotkeys("ctrl+y,command+y", () => {
      document.querySelector('input[name="fuzzy"]')?.click();
      return false;
    });
    hotkeys("ctrl+shift+enter,command+shift+enter", (e) => {
      const fuzzy = document.querySelector('input[name="fuzzy"]');
      if (fuzzy) fuzzy.checked = false;
      return submitForm(e);
    });
    hotkeys("ctrl+alt+enter,command+alt+enter", (e) => {
      const approved = this.translationForm?.querySelector(
        'input[type="radio"][name="review"][value="30"]',
      );
      const save = this.translationForm?.querySelector('button[name="save"]');
      if (
        !e.repeat &&
        approved &&
        !approved.matches(":disabled") &&
        save &&
        !save.matches(":disabled")
      ) {
        approved.click();
        save.click();
      }
      return false;
    });
    hotkeys("alt+enter", (e) => {
      return submitForm(e, null, 'button[name="suggest"]');
    });
    hotkeys("ctrl+e,command+e", () => {
      this.translationArea[0]?.focus();
      return false;
    });
    hotkeys("ctrl+s,command+s", () => {
      document.getElementById("search-dropdown")?.click();
      document.querySelector('textarea[name="q"]')?.focus();
      return false;
    });
    hotkeys("ctrl+u,command+u", () => {
      document.querySelector('.nav [data-bs-target="#comments"]')?.click();
      document.querySelector('textarea[name="comment"]')?.focus();
      return false;
    });
    hotkeys("ctrl+j,command+j", () => {
      document.querySelector('.nav [data-bs-target="#nearby"]')?.click();
      return false;
    });
    hotkeys("ctrl+m,command+m", () => {
      document.querySelector('.nav [data-bs-target="#machinery"]')?.click();
      return false;
    });
  }
  FullEditor.prototype = Object.create(EditorBase.prototype);
  FullEditor.prototype.constructor = FullEditor;

  FullEditor.prototype.initTranslationForm = function () {
    this.translationForm = document.querySelector(".translation-form");

    /* Report source bug */
    delegate(this.translationForm, "click", ".bug-comment", () => {
      bootstrap.Tab.getOrCreateInstance(
        document.querySelector(
          '.translation-tabs a[data-bs-target="#comments"]',
        ),
      ).show();
      const scope = document.getElementById("id_scope");
      if (scope) {
        scope.value = "report";
      }
      document
        .getElementById("comment-form")
        ?.scrollIntoView({ behavior: "smooth" });
      document.getElementById("id_comment")?.focus();
    });

    delegate(this.translationForm, "click", ".add-alternative-post", (e) => {
      e.preventDefault();
      const elm = document.createElement("input");
      elm.type = "hidden";
      elm.name = "add_alternative";
      elm.value = "1";
      this.translationForm.append(elm);
      this.translationForm.requestSubmit();
    });

    /* Form persistence. Restores translation form upon comment submission */
    const restoreKey = "translation_autosave";
    const stateSelector =
      'input[name="fuzzy"], input[name="review"], [name="explanation"]';
    const restoreValue = localStorage.getItem(restoreKey);
    if (restoreValue !== null) {
      const restored = JSON.parse(restoreValue);
      const areas = Array.isArray(restored) ? restored : restored.areas;
      const state = Array.isArray(restored) ? [] : restored.state;

      areas.forEach((restoreArea) => {
        const target = document.getElementById(restoreArea.id);
        if (target) {
          target.value = restoreArea.value;
          target.dispatchEvent(new Event("input", { bubbles: true }));
        }
      });
      state.forEach((restoreField) => {
        const target = document.getElementById(restoreField.id);
        if (target === null) {
          return;
        }
        if (target.type === "checkbox" || target.type === "radio") {
          target.checked = restoreField.checked;
        } else {
          target.value = restoreField.value;
        }
      });
      localStorage.removeItem(restoreKey);
    }

    delegate(this.editors, "submit", ".auto-save-translation", () => {
      const data = {
        areas: Array.from(this.translationArea, (area) => ({
          id: area.id,
          value: area.value,
        })),
        state: Array.from(
          this.translationForm?.querySelectorAll(stateSelector) ?? [],
          (field) => ({
            id: field.id,
            value: field.value,
            checked: field.checked,
          }),
        ),
      };

      localStorage.setItem(restoreKey, JSON.stringify(data));
    });
  };

  FullEditor.prototype.initTabs = function () {
    /* Store active tab in a local storage */
    for (const tab of document.querySelectorAll(
      '.translation-tabs a[data-bs-toggle="tab"]',
    )) {
      tab.addEventListener("shown.bs.tab", function () {
        const current = localStorage.getItem("translate-tab");
        const desired = this.getAttribute("data-bs-target");

        if (current !== desired) {
          localStorage.setItem("translate-tab", desired);
        }
      });
    }

    /* Machinery */
    this.isMachineryLoaded = false;
    delegate(this.editors, "show.bs.tab", '[data-load="machinery"]', () => {
      if (this.isMachineryLoaded) {
        return;
      }
      this.initMachinery();
    });

    /* The active tab is restored before the listener above is registered, load it now in that case. */
    const machineryTab = document.querySelector('[data-load="machinery"]');
    if (machineryTab?.classList.contains("active")) {
      if (this.isMachineryLoaded) {
        return;
      }
      this.initMachinery();
    }
  };

  FullEditor.prototype.initDetails = () => {
    /* Keep the string details open across strings once the user opens them */
    const details = document.querySelector(
      '.accordion-collapse[id^="string-info-details-"]',
    );
    if (details === null) {
      return;
    }

    let shown = false;
    try {
      shown = localStorage.getItem(DETAILS_STORAGE_KEY) === "shown";
    } catch (_error) {
      /* Local storage can be unavailable, keep the details collapsed */
    }
    if (shown) {
      /* Set before Bootstrap creates the collapse, so it does not animate */
      details.classList.add("show");
      for (const button of document.querySelectorAll(
        `[data-bs-target="#${details.id}"]`,
      )) {
        button.classList.remove("collapsed");
        button.setAttribute("aria-expanded", "true");
      }
    }

    const store = (event, value) => {
      if (event.target !== details) {
        return;
      }
      try {
        localStorage.setItem(DETAILS_STORAGE_KEY, value);
      } catch (_error) {
        /* Ignore, the details still open and close on this page */
      }
    };
    details.addEventListener("shown.bs.collapse", (event) =>
      store(event, "shown"),
    );
    details.addEventListener("hidden.bs.collapse", (event) =>
      store(event, "hidden"),
    );
  };

  FullEditor.prototype.initMachinery = function () {
    this.isMachineryLoaded = true;
    this.machinery = new Machinery();
    this.machineryPending = 0;
    this.initMachineryHotkeys();

    const services = JSON.parse(
      document.getElementById("js-translate").dataset.services,
    );
    services.forEach((serviceName) => {
      this.startMachineryRequest();
      this.fetchMachinery(serviceName);
    });
    /* Show the empty state right away when there is no service to wait for */
    this.updateMachineryEmpty();

    delegate(this.editors, "submit", "#memory-search", (e) => {
      const form = e.target.closest("#memory-search");
      e.preventDefault();

      this.startMachineryRequest();
      this.machinery.setState({
        translations: [],
        weblateTranslationMemory: new Set(),
      });
      document.getElementById("machinery-translations").replaceChildren();
      fetch(form.getAttribute("action"), {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: new URLSearchParams(new FormData(form)),
      })
        .then((response) => response.json())
        .then((data) => {
          this.processMachineryResults(data);
        })
        .catch((error) => {
          this.processMachineryError(error);
        });
      return false;
    });
  };

  FullEditor.prototype.initMachineryHotkeys = () => {
    const toggleMachineryNumbers = (shown) => {
      document
        .getElementById("machinery-translations")
        ?.classList.toggle("show-machinery-numbers", shown);
    };
    document.addEventListener("keydown", (e) => {
      if (e.key === "Control" || e.key === "Meta") {
        toggleMachineryNumbers(true);
      }
    });
    document.addEventListener("keyup", (e) => {
      if (e.key === "Control" || e.key === "Meta") {
        toggleMachineryNumbers(false);
      }
    });

    hotkeys("ctrl+m,command+m", () => {
      _seqStart("machinery");
      return false;
    });

    hotkeys("1,2,3,4,5,6,7,8,9,0", (e) => {
      if (!_seqMatch("machinery")) {
        return;
      }

      const rows = machineryRows(
        document.getElementById("machinery-translations"),
      );
      for (const row of rows) {
        if (row.dataset.machineryKey === e.key) {
          const copyButton = row.querySelector(".js-copy-machinery");
          if (copyButton) {
            copyButton.click();
            return false;
          }
          break;
        }
      }
    });
  };

  FullEditor.prototype.initMachineryDeleteDialog = function () {
    const dialog = document.getElementById("delete-url-modal");
    if (!dialog) {
      return;
    }
    let result = null;
    dialog.addEventListener("show.bs.modal", (event) => {
      result = getRawData(event.relatedTarget?.closest(".machinery-row"));
      if (!result) {
        event.preventDefault();
        return;
      }
      dialog
        .querySelector(".modal-body")
        .replaceChildren(this.machinery.renderDeleteUrls(result));
    });
    dialog.addEventListener("hidden.bs.modal", () => {
      if (!result) {
        return;
      }
      const rows = machineryRows(
        document.getElementById("machinery-translations"),
      );
      const row = rows.find((row) =>
        this.machinery.matchesResult(getRawData(row), result),
      );
      const toggle = row?.querySelector(
        ".machinery-more-actions:not([hidden]) .dropdown-toggle",
      );
      (toggle ?? document.getElementById("memory-search-input"))?.focus();
      result = null;
    });
    dialog.closest("form").addEventListener("submit", (event) => {
      event.preventDefault();
      if (!result) {
        return;
      }
      const selected = dialog.querySelectorAll(".form-check-input:checked");
      bootstrap.Modal.getInstance(dialog).hide();
      for (const entry of selected) {
        this.removeTranslationEntry(entry.value);
      }
    });
  };

  FullEditor.prototype.removeTranslationEntry = function (deleteUrl) {
    fetch(deleteUrl, {
      method: "DELETE",
      credentials: "same-origin",
      headers: { "X-CSRFToken": this.csrfToken },
    })
      .then((response) => {
        if (!response.ok) {
          throw new Error(`HTTP ${response.status}`);
        }
        addAlert(gettext("Translation memory entry removed."), "success");
      })
      .catch((error) => {
        addAlert(error.message);
      });
  };

  FullEditor.prototype.fetchMachinery = function (serviceName) {
    const url = document
      .getElementById("js-translate")
      .getAttribute("href")
      .replace("__service__", serviceName);
    fetch(url, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        Accept: "application/json",
      },
      body: new URLSearchParams({ csrfmiddlewaretoken: this.csrfToken }),
    })
      .then((response) => response.json())
      .then((data) => {
        this.processMachineryResults(data);
      })
      .catch((error) => {
        this.processMachineryError(error);
      });
  };

  FullEditor.prototype.startMachineryRequest = function () {
    this.machineryPending += 1;
    increaseLoading("machinery");
    document.getElementById("machinery-empty").hidden = true;
  };

  FullEditor.prototype.updateMachineryEmpty = function () {
    const translationsEl = document.getElementById("machinery-translations");
    document.getElementById("machinery-empty").hidden =
      this.machineryPending > 0 || machineryRows(translationsEl).length > 0;
  };

  FullEditor.prototype.finishMachineryRequest = function () {
    decreaseLoading("machinery");
    this.machineryPending = Math.max(this.machineryPending - 1, 0);
    this.updateMachineryEmpty();
  };

  FullEditor.prototype.processMachineryError = function (error) {
    this.finishMachineryRequest();
    addAlert(
      `${gettext("The request for machine translation has failed:")} ${
        error.message
      }`,
    );
  };

  FullEditor.prototype.processMachineryResults = function (data) {
    if (data.responseStatus !== 200) {
      this.finishMachineryRequest();
      const msg = interpolate(
        gettext("The request for machine translation using %s has failed:"),
        [data.service],
      );
      addAlert(`${msg} ${data.responseDetails}`);

      return;
    }

    this.machinery.setState({
      translations: [
        ...this.machinery.state.translations,
        ...data.translations,
      ],
      lang: data.lang,
      dir: data.dir,
    });
    this.machinery.render(data.translations);

    const translationRows = machineryRows(
      document.getElementById("machinery-translations"),
    );

    translationRows.forEach((row, idx) => {
      const numberEl = row.querySelector(".machinery-number");
      if (idx < 10) {
        const key = String(WLT.Utils.getNumericKey(idx));

        let title;
        if (WLT.Config.IS_MAC) {
          title = interpolate(gettext("Cmd+M then %s"), [key]);
        } else {
          title = interpolate(gettext("Ctrl+M then %s"), [key]);
        }
        row.setAttribute("data-machinery-key", key);
        if (numberEl) {
          const kbd = document.createElement("kbd");
          kbd.setAttribute("title", title);
          kbd.textContent = key;
          numberEl.replaceChildren(kbd);
        }
      } else {
        row.removeAttribute("data-machinery-key");
        if (numberEl) {
          numberEl.replaceChildren();
        }
      }
    });

    this.finishMachineryRequest();
  };

  FullEditor.prototype.initChecks = function () {
    /* Clicking links (e.g. comments, suggestions)
     * This is inside things to checks, but not a check-item */
    delegate(this.editors, "click", ".check [data-tab-target]", () => {
      const tabs = document.querySelector(".translation-tabs");
      if (tabs) {
        window.scrollTo(0, tabs.getBoundingClientRect().top + window.scrollY);
      }
    });

    const checks = document.querySelectorAll(".check-item");
    if (checks.length === 0) {
      return;
    }

    /* Check ignoring */
    delegate(this.editors, "click", ".check-dismiss", (e) => {
      e.preventDefault();
      const el = e.target.closest(".check-dismiss");
      let url = el.getAttribute("href");
      const check = el.closest(".check");
      const dismissAll = check.querySelector("input")?.checked;
      if (dismissAll) {
        url = el.dataset.dismissAll;
      }

      fetch(url, {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: new URLSearchParams({ csrfmiddlewaretoken: this.csrfToken }),
      })
        .then(async (response) => {
          if (response.status === 400 && dismissAll) {
            const data = await response.json();
            throw new Error(data.error);
          }
          if (!response.ok) {
            throw new Error(`HTTP ${response.status}`);
          }
          return response.json();
        })
        .then((data) => {
          if (dismissAll) {
            check.remove();
            const { extra_flags, all_flags } = data;
            const extraFlags = document.getElementById("id_source_flags");
            if (extraFlags) {
              extraFlags.value = extra_flags;
              extraFlags.dispatchEvent(new Event("change", { bubbles: true }));
            }
            const allFlags = document.getElementById("unit_all_flags");
            if (allFlags) {
              allFlags.textContent = all_flags;
              allFlags.classList.add("flags-updated");
            }
          }
        })
        .catch((error) => {
          addAlert(error.message);
        });
      if (!dismissAll) {
        check.classList.toggle("check-dismissed");
      }
    });

    /* Automatically translated dismissal */
    delegate(
      this.editors,
      "click",
      ".dismiss-automatically-translated",
      (e) => {
        e.preventDefault();
        const el = e.target.closest(".dismiss-automatically-translated");
        const url = el.getAttribute("href");
        const check = el.closest(".check");

        fetch(url, {
          method: "POST",
          credentials: "same-origin",
          headers: {
            "X-Requested-With": "XMLHttpRequest",
            Accept: "application/json",
          },
          body: new URLSearchParams({ csrfmiddlewaretoken: this.csrfToken }),
        })
          .then((response) => {
            if (!response.ok) {
              throw new Error(`HTTP ${response.status}`);
            }
            const listGroup = check.closest(".list-group");
            check.remove();

            // Hide the entire "Things to check" panel if no checks remain
            if (
              listGroup &&
              listGroup.querySelectorAll(".list-group-item").length === 0
            ) {
              listGroup.closest(".panel")?.remove();
            }
          })
          .catch((error) => {
            addAlert(error.message);
          });
      },
    );

    /* Check fix */
    delegate(this.editors, "click", "[data-check-fixup]", (e) => {
      const el = e.target.closest("[data-check-fixup]");
      const fixups = JSON.parse(el.dataset.checkFixup);
      this.translationArea.forEach((area, plural) => {
        for (const value of fixups) {
          if (value[0] === "regex") {
            const re = new RegExp(value[1], value[3]);
            replaceValue(area, area.value.replace(re, value[2]));
          } else if (value[0] === "plurals") {
            replaceValue(area, value[1][plural]);
          } else {
            addAlert(`Unknown fixup: ${value}`);
          }
        }
      });
      return false;
    });

    /* Keyboard shortcuts */
    // Two-step sequence: Ctrl/Cmd+I then a digit key dismisses a check
    const checkActions = {};

    checks.forEach((check, idx) => {
      const numberEl = check.querySelector(".check-number");

      if (idx < 10) {
        if (!numberEl) {
          return;
        }
        const key = WLT.Utils.getNumericKey(idx);

        let title;
        if (WLT.Config.IS_MAC) {
          title = interpolate(gettext("Press Cmd+I then %s to dismiss this."), [
            key,
          ]);
        } else {
          title = interpolate(
            gettext("Press Ctrl+I then %s to dismiss this."),
            [key],
          );
        }
        const kbd = document.createElement("kbd");
        kbd.title = title;
        kbd.textContent = key;
        numberEl.replaceChildren(kbd);

        checkActions[key] = () => {
          check.querySelector(".check-dismiss-single")?.click();
        };
      } else {
        if (numberEl) numberEl.textContent = "";
      }
    });

    hotkeys("ctrl+i,command+i", () => {
      _seqStart("checks");
      return false;
    });

    hotkeys("1,2,3,4,5,6,7,8,9,0", (e) => {
      if (_seqMatch("checks") && checkActions[e.key]) {
        checkActions[e.key]();
        return false;
      }
    });
  };

  FullEditor.prototype.initGlossary = function () {
    delegate(this.editors, "click", ".glossary-copy", (e) => {
      const button = e.target.closest(".glossary-copy");
      if (!button.disabled) {
        WLT.Editor.insertEditor(button.dataset.glossaryText, button);
      }
    });

    /* Copy from glossary */
    delegate(this.editors, "click", ".glossary-embed", (e) => {
      const currentTarget = e.target.closest(".glossary-embed");
      /* Avoid copy when clicked on a link */
      const link = e.target.closest("a");
      if (link && link !== currentTarget) {
        return;
      }

      let text = currentTarget.querySelector(".target")?.textContent ?? "";
      if (currentTarget.classList.contains("warning")) {
        text = currentTarget.querySelector(".source")?.textContent ?? "";
      }

      this.insertIntoTranslation(text.trim());
      e.preventDefault();
    });

    /* Glossary dialog */
    const glossaryDialog = document.getElementById("add-glossary-form");
    glossaryDialog?.addEventListener("show.bs.modal", (e) => {
      /* Prefill adding to glossary with current string */
      if (e.target.hasAttribute("data-shown")) {
        return;
      }
      /* Relies on clone source implementation */
      const cloneElement = document.querySelector(
        ".source-language-group [data-clone-value]",
      );
      const source = cloneElement?.getAttribute("data-clone-value");
      if (source && source.length < 200) {
        const termSource = document
          .getElementById("div_id_add_term_source")
          ?.querySelector("textarea");
        const termTarget = document
          .getElementById("div_id_add_term_target")
          ?.querySelector("textarea");
        if (termSource) {
          termSource.value = source;
          termSource.dispatchEvent(new Event("input"));
        }
        if (termTarget) {
          termTarget.value =
            document.querySelector(".translation-editor")?.value ?? "";
          termTarget.dispatchEvent(new Event("input"));
        }
      }
      e.target.setAttribute("data-shown", true);
    });
    delegate(this.editors, "hidden.bs.modal", "#add-glossary-form", () => {
      this.translationArea[0]?.focus();
    });

    /* Inline glossary adding */
    delegate(document, "submit", ".add-dict-inline", (e) => {
      e.preventDefault();
      const form = e.target.closest(".add-dict-inline");
      if (form.dataset.submitting) {
        return;
      }
      form.dataset.submitting = "true";
      increaseLoading("glossary-add");
      const feedback = document.getElementById("glossary-add-feedback");
      fetch(form.getAttribute("action"), {
        method: "POST",
        credentials: "same-origin",
        headers: {
          "X-Requested-With": "XMLHttpRequest",
          Accept: "application/json",
        },
        body: new URLSearchParams(new FormData(form, e.submitter)),
      })
        .then((response) => response.json())
        .then((data) => {
          if (data.responseCode === 200) {
            bootstrap.Modal.getOrCreateInstance(glossaryDialog).hide();
            feedback.replaceChildren();
            const terms = document.getElementById("glossary-terms");
            if (terms) {
              terms.innerHTML = data.results;
            }
            const termsInput = form.querySelector("[name=terms]");
            if (termsInput) {
              termsInput.setAttribute("value", data.terms);
            }
            form.reset();
          } else {
            if (data.feedback) {
              feedback.innerHTML = data.feedback;
            } else {
              feedback.textContent = data.responseDetails;
            }
            feedback.focus();
          }
        })
        .catch((error) => {
          feedback.textContent = error.message;
          feedback.focus();
        })
        .finally(() => {
          delete form.dataset.submitting;
          decreaseLoading("glossary-add");
        });
    });
  };

  FullEditor.prototype.initSuggestions = function () {
    /* Clone suggestion to translation */
    delegate(this.editors, "click", ".js-copy-suggestion", (e) => {
      e.preventDefault();
      const btn = e.target.closest(".js-copy-suggestion");
      WLT.Utils.copySuggestion(btn, this.translationArea);
    });
  };

  FullEditor.prototype.insertIntoTranslation = function (text) {
    for (const area of this.translationArea) {
      insertAtCaret(area, text.trim());
    }
  };

  /* Number of origins listed per service before collapsing the rest */
  const MACHINERY_VISIBLE_ORIGINS = 5;

  class Machinery {
    constructor(_initialState = {}) {
      this.state = {
        translations: [],
        weblateTranslationMemory: new Set(),
        lang: null,
        dir: null,
      };
    }

    setState(newState) {
      this.state = { ...this.state, ...newState };
    }

    cloneTemplate(id) {
      return document
        .getElementById(id)
        .content.firstElementChild.cloneNode(true);
    }

    renderActions(el) {
      const actions = this.cloneTemplate("machinery-actions");
      if (!WLT.Config.HAS_REVIEW_WORKFLOW) {
        actions.querySelector(".js-copy-approve-save-machinery").remove();
      }
      this.updateDeleteAction(actions, el);
      return actions;
    }

    renderTranslation(el, service = null) {
      /* These accumulate while merging, they might be already filled in by it */
      if (typeof el.plural_forms === "undefined") {
        el.plural_forms = [el.plural_form];
      }
      if (typeof el.contexts === "undefined") {
        el.contexts = el.context ? [el.context] : [];
      }
      if (typeof el.origins === "undefined") {
        el.origins = [this.originEntry(el)];
      }
      const row = this.cloneTemplate("machinery-row");
      setRawData(row, el);

      const target = row.querySelector(".machinery-target");
      target.setAttribute("lang", this.state.lang);
      target.setAttribute("dir", this.state.dir);
      target.innerHTML = el.html;

      row.querySelector(".machinery-diff").innerHTML = el.diff;
      row.querySelector(".machinery-source").innerHTML = el.source_diff;

      let origin = service;
      if (origin === null) {
        origin = document.createElement("div");
        origin.classList.add("machinery-origin");
      }
      row.querySelector(".machinery-number").before(origin);

      this.renderOrigins(row, el.origins);
      this.renderContext(row, el.contexts);

      row.querySelector(".history-data").append(this.renderActions(el));

      return row;
    }

    renderContext(row, contexts) {
      const context = row.querySelector(".machinery-context");
      context.replaceChildren(
        ...contexts.map((value) => {
          const item = document.createElement("code");
          item.classList.add("list-group-item");
          item.textContent = value;
          return item;
        }),
      );
      const hidden = contexts.length === 0;
      context.hidden = hidden;
      row.querySelector(".machinery-context-label").hidden = hidden;
    }

    originEntry(el) {
      return {
        service: el.service,
        quality: el.quality,
        show_quality: el.show_quality,
        origin: el.origin,
        origin_detail: el.origin_detail,
        origin_url: el.origin_url,
        installation_slug: el.installation_slug,
      };
    }

    renderOrigin(el) {
      if (typeof el.origin_detail !== "undefined") {
        const origin = document.createElement("abbr");
        origin.textContent = el.origin;
        origin.setAttribute("title", el.origin_detail);
        return origin;
      }
      if (typeof el.origin_url !== "undefined") {
        const originUrl = WLT.URLs.getHttpUrl(el.origin_url);
        if (originUrl !== null) {
          const origin = document.createElement("a");
          origin.textContent = el.origin;
          origin.setAttribute("href", originUrl);
          return origin;
        }
      }
      return document.createTextNode(String(el.origin));
    }

    formatQuality(quality) {
      /* Translation memory scores a source match whose context matches too above 100 */
      if (quality > 100) {
        return `100% · ${gettext("Context match")}`;
      }
      return `${quality}%`;
    }

    renderOriginDetail(el) {
      const detail = document.createElement("div");
      detail.classList.add("machinery-origin-detail", "text-muted");
      if (typeof el.origin !== "undefined") {
        detail.append(this.renderOrigin(el));
      }
      if (el.installation_slug) {
        if (typeof el.origin !== "undefined") {
          detail.append(" · ");
        }
        detail.append(`${gettext("Slug")}: ${el.installation_slug}`);
      }
      if (el.show_quality) {
        detail.append(` (${this.formatQuality(el.quality)})`);
      }
      return detail;
    }

    renderServiceEntry(serviceName, entries, expanded) {
      const entry = document.createElement("div");
      entry.classList.add("machinery-service");

      /* The score of results without an origin or slug stays with the service name */
      const scores = entries
        .filter(
          (el) =>
            typeof el.origin === "undefined" &&
            !el.installation_slug &&
            el.show_quality,
        )
        .map((el) => el.quality);
      const name = document.createElement("strong");
      name.classList.add("machinery-service-name");
      name.textContent =
        scores.length > 0
          ? `${serviceName} (${this.formatQuality(Math.max(...scores))})`
          : serviceName;
      entry.append(name);

      /* List each origin once, the best matching ones first */
      const seen = new Set();
      const origins = entries
        .filter((el) => {
          if (typeof el.origin === "undefined" && !el.installation_slug) {
            return false;
          }
          const key = JSON.stringify(el);
          if (seen.has(key)) {
            return false;
          }
          seen.add(key);
          return true;
        })
        .sort((a, b) => b.quality - a.quality)
        .map((el) => this.renderOriginDetail(el));

      entry.append(...origins.slice(0, MACHINERY_VISIBLE_ORIGINS));
      if (origins.length > MACHINERY_VISIBLE_ORIGINS) {
        const hidden = origins.slice(MACHINERY_VISIBLE_ORIGINS);
        const details = document.createElement("details");
        details.classList.add("machinery-origin-more");
        details.open = expanded;
        const summary = document.createElement("summary");
        summary.classList.add("machinery-origin-detail", "text-muted");
        summary.textContent = interpolate(
          ngettext("%s more origin", "%s more origins", hidden.length),
          [hidden.length],
        );
        details.append(summary, ...hidden);
        entry.append(details);
      }
      return entry;
    }

    renderOrigins(row, origins) {
      const container = row.querySelector(".machinery-origin");

      const expanded = new Set(
        Array.from(
          container.querySelectorAll(".machinery-origin-more[open]"),
          (details) => details.closest(".machinery-service").dataset.service,
        ),
      );

      const services = new Map();
      for (const el of origins) {
        if (!services.has(el.service)) {
          services.set(el.service, []);
        }
        services.get(el.service).push(el);
      }
      const bestQuality = (entries) =>
        Math.max(...entries.map((el) => el.quality));

      container.replaceChildren(
        ...Array.from(services)
          .sort((a, b) => bestQuality(b[1]) - bestQuality(a[1]))
          .map(([serviceName, entries]) => {
            const entry = this.renderServiceEntry(
              serviceName,
              entries,
              expanded.has(serviceName),
            );
            entry.dataset.service = serviceName;
            return entry;
          }),
      );
    }

    resultKey(el) {
      return JSON.stringify([el.text, el.source]);
    }

    matchesResult(el, other) {
      return el.text === other.text && el.source === other.source;
    }

    updateDeleteAction(row, el) {
      row.querySelector(".machinery-more-actions").hidden =
        !this.state.weblateTranslationMemory.has(this.resultKey(el));
    }

    renderDeleteUrls(result) {
      const options = document.createDocumentFragment();
      const seen = new Set();
      for (const translation of this.state.translations) {
        const url = translation.delete_url;
        if (!url || seen.has(url) || !this.matchesResult(translation, result)) {
          continue;
        }
        seen.add(url);
        const input = document.createElement("input");
        input.className = "form-check-input";
        input.type = "checkbox";
        input.value = url;
        input.checked = true;
        const label = document.createElement("label");
        label.className = "form-check d-block";
        label.append(
          input,
          document.createTextNode(translation.origin ?? translation.service),
        );
        options.append(label);
      }
      return options;
    }

    render(translations) {
      const translationsEl = document.getElementById("machinery-translations");
      translations.forEach((translation) => {
        if (translation.delete_url) {
          this.state.weblateTranslationMemory.add(this.resultKey(translation));
        }
        const origin = this.originEntry(translation);
        let service = null;
        let insertBefore = null;
        let done = false;
        let previousActions = null;
        let focusedAction = null;
        let recreateMenu = false;

        /* This is the merging and insert sort logic */
        for (const row of machineryRows(translationsEl)) {
          const base = getRawData(row);
          if (this.matchesResult(base, translation)) {
            // Add plural
            if (!base.plural_forms.includes(translation.plural_form)) {
              base.plural_forms.push(translation.plural_form);
            }
            // Add context, only some of the merged results carry one
            if (
              translation.context &&
              !base.contexts.includes(translation.context)
            ) {
              base.contexts.push(translation.context);
            }
            // Add origin to current ones
            base.origins.push(origin);
            if (base.quality < translation.quality) {
              translation.plural_forms = base.plural_forms;
              translation.contexts = base.contexts;
              translation.origins = base.origins;
              // Reuse the origin column to keep its expanded state
              service = row.querySelector(".machinery-origin");
              if (!insertBefore) {
                insertBefore = row.nextElementSibling;
              }
              previousActions = row.querySelector(".content-actions");
              const active = document.activeElement;
              if (previousActions.contains(active)) {
                focusedAction = active;
                recreateMenu = active.closest(".dropdown-menu") !== null;
              }
              bootstrap.Dropdown.getInstance(
                previousActions.querySelector(".dropdown-toggle"),
              )?.hide();
              row.remove();
              break;
            }
            setRawData(row, base);
            this.renderOrigins(row, base.origins);
            this.renderContext(row, base.contexts);
            this.updateDeleteAction(row, base);
            done = true;
            break;
          }
          if (base.quality <= translation.quality && !insertBefore) {
            // Insert match before lower quality one
            insertBefore = row;
          }
        }

        if (!done) {
          const newRow = this.renderTranslation(translation, service);
          if (previousActions) {
            newRow
              .querySelector(".content-actions")
              .replaceWith(previousActions);
            this.updateDeleteAction(previousActions, translation);
          }
          if (insertBefore) {
            insertBefore.before(newRow);
          } else {
            translationsEl.append(newRow);
          }
          if (recreateMenu) {
            bootstrap.Dropdown.getOrCreateInstance(
              previousActions.querySelector(".dropdown-toggle"),
            ).show();
          }
          focusedAction?.focus();
        }
      });
    }
  }

  document.addEventListener("DOMContentLoaded", () => {
    new FullEditor();
  });
})();
