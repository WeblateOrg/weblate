// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

const loading = {};

// DOM helpers replacing former jQuery usage.
function show(element) {
  if (element) {
    element.style.display = "";
  }
}
function hide(element) {
  if (element) {
    element.style.display = "none";
  }
}
function onReady(callback) {
  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", callback);
  } else {
    callback();
  }
}

// Remove some weird things from location hash
if (
  window.location.hash &&
  (window.location.hash.indexOf('"') > -1 ||
    window.location.hash.indexOf("=") > -1)
) {
  window.location.hash = "";
}

// Loading indicator handler
function increaseLoading(sel) {
  if (!(sel in loading)) {
    loading[sel] = 0;
  }
  if (loading[sel] === 0) {
    show(document.getElementById(`loading-${sel}`));
  }
  loading[sel] += 1;
}

function decreaseLoading(sel) {
  if (!(sel in loading)) {
    return;
  }
  loading[sel] -= 1;
  if (loading[sel] <= 0) {
    loading[sel] = 0;
    hide(document.getElementById(`loading-${sel}`));
  }
}

function addAlert(message, kind = "danger", delay = 3000) {
  const toasts = document.getElementById("popup-toasts");
  if (toasts === null) {
    return;
  }
  const supportedKinds = new Set([
    "danger",
    "warning",
    "info",
    "success",
    "primary",
    "secondary",
    "light",
    "dark",
  ]);
  let toastKind = kind === "error" ? "danger" : kind;
  if (!supportedKinds.has(toastKind)) {
    toastKind = "danger";
  }
  const assertiveKinds = new Set(["danger", "warning"]);
  const isAssertive = assertiveKinds.has(toastKind);
  const toast = document.createElement("div");
  toast.classList.add(
    "toast",
    "align-items-center",
    `text-${toastKind}-emphasis`,
    `bg-${toastKind}-subtle`,
    `border-${toastKind}-subtle`,
  );
  toast.setAttribute("role", isAssertive ? "alert" : "status");
  toast.setAttribute("aria-live", isAssertive ? "assertive" : "polite");
  toast.setAttribute("aria-atomic", "true");

  const content = document.createElement("div");
  content.classList.add("d-flex");

  const body = document.createElement("div");
  body.classList.add("toast-body");
  body.append(document.createTextNode(String(message)));

  const closeButton = document.createElement("button");
  closeButton.type = "button";
  closeButton.classList.add("btn-close", "me-2", "m-auto");
  closeButton.setAttribute("data-bs-dismiss", "toast");
  closeButton.setAttribute("aria-label", gettext("Close"));

  content.append(body, closeButton);
  toast.append(content);
  toast.addEventListener(
    "hidden.bs.toast",
    () => {
      bootstrap.Toast.getInstance(toast)?.dispose();
      toast.remove();
    },
    { once: true },
  );
  toasts.append(toast);

  bootstrap.Toast.getOrCreateInstance(toast, {
    autohide: Boolean(delay),
    delay,
  }).show();
}

function copyToClipboard(text, successMessage, failureMessage) {
  const success = successMessage || gettext("Text copied to clipboard.");
  const failure = failureMessage || gettext("Error copying to clipboard.");
  try {
    navigator.clipboard.writeText(text).then(
      () => {
        addAlert(success, "info");
      },
      () => {
        addAlert(failure, "danger");
      },
    );
  } catch (error) {
    addAlert(failure, "danger");
    console.log(error);
  }
}

// Need `bubbles` because some event listeners (like this
// https://github.com/WeblateOrg/weblate/blob/86d4fb308c9941f32b48f007e16e8c153b0f3fd7/weblate/static/editor/base.js#L50
// ) are attached to the parent elements.
function insertAtCaret(element, myValue) {
  if (document.selection) {
    // For browsers like Internet Explorer
    element.focus();
    const sel = document.selection.createRange();

    sel.text = myValue;
    element.focus();
  } else if (element.selectionStart || element.selectionStart === 0) {
    //For browsers like Firefox and Webkit based
    const startPos = element.selectionStart;
    const endPos = element.selectionEnd;
    const scrollTop = element.scrollTop;

    element.value =
      element.value.substring(0, startPos) +
      myValue +
      element.value.substring(endPos, element.value.length);
    element.focus();
    element.selectionStart = startPos + myValue.length;
    element.selectionEnd = startPos + myValue.length;
    element.scrollTop = scrollTop;
  } else {
    element.value += myValue;
    element.focus();
  }
  element.dispatchEvent(new Event("input", { bubbles: true }));
  element.dispatchEvent(new Event("change", { bubbles: true }));
}

function replaceValue(element, myValue) {
  element.value = myValue;
  element.dispatchEvent(new Event("input", { bubbles: true }));
  element.dispatchEvent(new Event("change", { bubbles: true }));
}

function submitForm(evt, _combo, selector) {
  let form = evt.target?.closest("form") ?? null;

  if (form === null) {
    form = document.querySelector(".translation-form");
  }
  if (form !== null) {
    if (typeof selector !== "undefined") {
      form.querySelector(selector)?.click();
    } else {
      const submit =
        form.querySelector('input[type="submit"]') ||
        form.querySelector('button[type="submit"]');
      submit?.click();
    }
  }
  return false;
}
hotkeys("ctrl+enter,command+enter", (e) => {
  return submitForm(e);
});

function screenshotActivePanel() {
  return document.querySelector("#search-results .tab-pane.active");
}

function screenshotStart(panel = screenshotActivePanel()) {
  panel?.querySelector("tbody.unit-listing-body")?.replaceChildren();
  const summary = panel?.querySelector(".screenshots-search-summary");
  if (summary) {
    summary.textContent = "";
  }
  screenshotUpdateBulkControls();
  if (panel) {
    panel.setAttribute("aria-busy", "true");
    increaseLoading(`screenshots-${panel.dataset.screenshotResults}`);
  }
}

function screenshotFailure(panel = screenshotActivePanel()) {
  screenshotLoaded({ responseCode: 500 }, panel);
}

function screenshotSelectedSources(panel = screenshotActivePanel()) {
  return Array.from(
    panel?.querySelectorAll(".screenshot-source-select:checked") ?? [],
    (element) => element.value,
  );
}

function screenshotAllSources(panel = screenshotActivePanel()) {
  return Array.from(
    panel?.querySelectorAll(".screenshot-source-select") ?? [],
    (element) => element.value,
  );
}

function screenshotUpdateBulkControls() {
  for (const panel of document.querySelectorAll("[data-screenshot-results]")) {
    const sourceCount = screenshotAllSources(panel).length;
    const selectedCount = screenshotSelectedSources(panel).length;
    const addSelected = panel.querySelector(".screenshots-add-selected");
    const selectionToggle = panel.querySelector(
      ".screenshots-toggle-selection",
    );
    if (addSelected !== null) {
      addSelected.disabled = selectedCount === 0;
    }
    if (selectionToggle instanceof HTMLInputElement) {
      selectionToggle.disabled = sourceCount === 0;
      selectionToggle.checked =
        sourceCount > 0 && selectedCount === sourceCount;
      selectionToggle.indeterminate =
        selectedCount > 0 && selectedCount < sourceCount;
    }
  }
}

function screenshotToggleSelection(checked, panel) {
  for (const checkbox of panel.querySelectorAll(".screenshot-source-select")) {
    checkbox.checked = checked;
  }
  screenshotUpdateBulkControls();
}

function screenshotRemoveSources(pks) {
  const rows = new Set();
  for (const pk of pks) {
    for (const element of document.querySelectorAll(
      "#search-results .add-string, #search-results .screenshot-source-select",
    )) {
      if (
        element.getAttribute("data-pk") === String(pk) ||
        element.getAttribute("value") === String(pk)
      ) {
        rows.add(element.closest("tr"));
      }
    }
  }
  for (const row of rows) {
    row?.remove();
  }
  screenshotUpdateBulkControls();
}

async function screenshotRefreshAssignedSources(addedPks = []) {
  const list = document.getElementById("sources-listing");
  if (list?.dataset.href === undefined) {
    return;
  }
  const response = await fetch(list.dataset.href, {
    headers: { "X-Requested-With": "XMLHttpRequest" },
  });
  if (!response.ok) {
    throw new Error(response.statusText);
  }
  const html = await response.text();
  const table = list.querySelector("table");
  if (table === null) {
    return;
  }
  const template = document.createElement("template");
  template.innerHTML = html;
  const freshTable = template.content.querySelector("table");
  const freshHead = freshTable?.querySelector("thead");
  const freshBody = freshTable?.querySelector("tbody.unit-listing-body");
  const currentHead = table.querySelector("thead");
  const currentBody = table.querySelector("tbody.unit-listing-body");
  const freshRows = new Map();
  for (const row of freshBody?.querySelectorAll("tr[data-unit-id]") ?? []) {
    freshRows.set(row.dataset.unitId, row);
  }
  if (
    freshHead === null ||
    freshHead === undefined ||
    currentHead === null ||
    currentBody === null ||
    freshRows.size === 0
  ) {
    // Nothing to preserve (for example the empty listing placeholder).
    table.outerHTML = html;
    return;
  }

  const rows = [];
  const takeRow = (unitId) => {
    const row = freshRows.get(unitId);
    if (row !== undefined) {
      freshRows.delete(unitId);
      rows.push(row);
    }
  };
  // Keep the rows currently shown in their existing order
  for (const row of currentBody.querySelectorAll("tr[data-unit-id]")) {
    takeRow(row.dataset.unitId);
  }
  // Append newly added strings in the order they were added.
  for (const pk of addedPks) {
    takeRow(String(pk));
  }
  // Anything else (for example added concurrently) goes to the end.
  for (const unitId of Array.from(freshRows.keys())) {
    takeRow(unitId);
  }
  currentHead.replaceWith(freshHead);
  currentBody.replaceChildren(...rows);
}

async function screenshotRemoveAssignedSource(form) {
  const unitId = form.closest("tr")?.dataset.unitId;
  const button = form.querySelector("button[type=submit]");
  if (button !== null) {
    button.disabled = true;
  }
  try {
    const response = await fetch(form.action, {
      method: "POST",
      body: new FormData(form),
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    let data = {};
    try {
      data = await response.json();
    } catch (_error) {}
    if (response.redirected || !response.ok || data.status !== true) {
      throw new Error(
        data.error || gettext("Could not remove the source string."),
      );
    }
    const body = document.querySelector(
      "#sources-listing tbody.unit-listing-body",
    );
    if (body !== null && unitId !== undefined) {
      body.querySelector(`tr[data-unit-id="${unitId}"]`)?.remove();
    }
    if (body !== null && body.querySelector("tr[data-unit-id]") === null) {
      // Let the server render the empty listing placeholder.
      await screenshotRefreshAssignedSources();
    }
  } catch (error) {
    addAlert(error instanceof Error ? error.message : error);
    if (button !== null) {
      button.disabled = false;
    }
  }
}

function screenshotBindAddButtons() {
  for (const button of document.querySelectorAll(
    "#search-results .add-string",
  )) {
    if (!button.dataset.screenshotBound) {
      button.addEventListener("click", screenshotAddString);
      button.dataset.screenshotBound = "1";
    }
  }
}

async function screenshotAddSources(pks) {
  if (pks.length === 0) {
    return;
  }
  const form = document.getElementById("screenshot-add-form");
  if (form === null) {
    return;
  }
  const formData = new FormData(form);
  formData.delete("source");
  for (const pk of pks) {
    formData.append("source", pk);
  }

  try {
    const response = await fetch(form.action, {
      method: "POST",
      body: formData,
      headers: { "X-Requested-With": "XMLHttpRequest" },
    });
    if (!response.ok) {
      throw new Error(response.statusText);
    }
    const data = await response.json();
    await screenshotRefreshAssignedSources(pks);
    if (data.added > 0) {
      screenshotRemoveSources(pks);
    }
    if (data.invalid > 0) {
      addAlert(gettext("Some source strings could not be assigned."));
    }
  } catch (error) {
    addAlert(error instanceof Error ? error.message : error);
  }
}

function screenshotAddString(event) {
  event.preventDefault();
  const pk = this.getAttribute("data-pk");
  if (pk !== null) {
    screenshotAddSources([pk]);
  }
}

function screenshotResultError(severity, message, panel) {
  const columnCount = panel?.querySelectorAll("thead th").length || 6;
  const body = panel?.querySelector("tbody.unit-listing-body");
  if (!body) {
    return;
  }
  const row = document.createElement("tr");
  row.classList.add(severity);
  const cell = document.createElement("td");
  cell.colSpan = columnCount;
  cell.textContent = message;
  row.append(cell);
  body.replaceChildren(row);
}

function screenshotLoaded(data, panel = screenshotActivePanel()) {
  panel?.setAttribute("aria-busy", "false");
  if (panel) decreaseLoading(`screenshots-${panel.dataset.screenshotResults}`);
  const summary = panel?.querySelector(".screenshots-search-summary");
  if (summary) {
    summary.textContent =
      data.responseCode === 200
        ? [data.summary, data.incomplete].filter(Boolean).join(" ")
        : data.error || gettext("Error loading search results!");
  }
  if (data.responseCode !== 200) {
    screenshotResultError(
      "danger",
      data.error || gettext("Error loading search results!"),
      panel,
    );
  } else if (data.count === 0) {
    screenshotResultError(
      "warning",
      data.empty || gettext("No new matching source strings found."),
      panel,
    );
  } else {
    const table = panel?.querySelector("table");
    if (table) {
      table.outerHTML = data.results;
    }
    screenshotBindAddButtons();
  }
  screenshotUpdateBulkControls();
}

function getNumber(n) {
  const parsed = Number.parseFloat(n.replace(",", "."));
  if (!Number.isNaN(parsed) && Number.isFinite(parsed)) {
    return parsed;
  }
  return null;
}

function extractText(cell) {
  const value = cell.getAttribute("data-value");
  if (value !== null) {
    return value;
  }
  return cell.textContent;
}

function _compareValues(a, b) {
  if (a === b) {
    return 0;
  }
  if (a > b) {
    return 1;
  }
  return -1;
}

function compareCells(a, b) {
  if (typeof a === "number" && typeof b === "number") {
    return _compareValues(a, b);
  }
  if (a.indexOf("%") !== -1 && b.indexOf("%") !== -1) {
    return _compareValues(
      Number.parseFloat(a.replace(",", ".")),
      Number.parseFloat(b.replace(",", ".")),
    );
  }
  const parsedA = getNumber(a);
  const parsedB = getNumber(b);
  if (parsedA !== null && parsedB !== null) {
    return _compareValues(parsedA, parsedB);
  }
  if (typeof a === "string" && typeof b === "string") {
    return _compareValues(a.toLowerCase(), b.toLowerCase());
  }
  return _compareValues(a, b);
}

function loadTableSorting() {
  document.querySelectorAll("table.sort").forEach((table) => {
    const tbody = table.querySelector("tbody");
    const thead = table.querySelector("thead");
    let thIndex = 0;

    table.querySelectorAll("thead th").forEach((th) => {
      let inverse = 1;

      // handle colspan
      if (th.getAttribute("colspan")) {
        thIndex += Number.parseInt(th.getAttribute("colspan"), 10) - 1;
      }
      // skip empty cells and cells with icon (probably already processed)
      if (
        th.textContent !== "" &&
        !th.classList.contains("sort-init") &&
        !th.classList.contains("sort-skip")
      ) {
        // Store index copy
        const myIndex = thIndex;
        // Add icon, title and class
        th.classList.add("sort-init");
        if (!th.classList.contains("sort-cell")) {
          // Skip statically initialized parts (when server side ordering is supported)
          th.setAttribute("title", gettext("Sort this column"));
          th.classList.add("sort-cell");
          if (th.classList.contains("number")) {
            const icon = document.createElement("span");
            icon.classList.add("sort-icon");
            icon.textContent = " ";
            th.prepend(icon);
          } else {
            th.insertAdjacentHTML(
              "beforeend",
              '<span class="sort-icon"></span>',
            );
          }
        }

        // Click handler
        th.addEventListener("click", function () {
          const sorted = Array.from(tbody.querySelectorAll("tr")).sort(
            (a, b) => {
              let rowA = a;
              let rowB = b;
              const parentA = a.dataset.parent;
              const parentB = b.dataset.parent;
              if (parentA) {
                rowA = tbody.querySelector(`#${CSS.escape(parentA)}`) || rowA;
              }
              if (parentB) {
                rowB = tbody.querySelector(`#${CSS.escape(parentB)}`) || rowB;
              }
              return (
                inverse *
                compareCells(
                  extractText(rowA.querySelectorAll("td,th")[myIndex]),
                  extractText(rowB.querySelectorAll("td,th")[myIndex]),
                )
              );
            },
          );
          for (const row of sorted) {
            tbody.appendChild(row);
          }
          thead.querySelectorAll(".sort-icon").forEach((icon) => {
            icon.classList.remove("sort-down", "sort-up");
          });
          const icon = this.querySelector(".sort-icon");
          if (icon) {
            icon.classList.add(inverse === 1 ? "sort-down" : "sort-up");
          }

          inverse *= -1;
        });
      }
      // Increase index
      thIndex += 1;
    });
  });
}

/* Thin wrappers for django to avoid problems when i18n js can not be loaded */
function gettext(msgid) {
  if (typeof django !== "undefined") {
    return django.gettext(msgid);
  }
  return msgid;
}
function pgettext(context, msgid) {
  if (typeof django !== "undefined") {
    return django.pgettext(context, msgid);
  }
  return msgid;
}
function interpolate(fmt, obj, named) {
  if (typeof django !== "undefined") {
    return django.interpolate(fmt, obj, named);
  }
  return fmt.replace(/%s/g, () => String(obj.shift()));
}

function loadMatrix() {
  const loadingNext = document.getElementById("loading-next");
  const loader = document.getElementById("matrix-load");
  const offset = Number.parseInt(loader.dataset.offset, 10);

  if (
    document.getElementById("last-section") !== null ||
    loadingNext === null ||
    getComputedStyle(loadingNext).display !== "none"
  ) {
    return;
  }
  show(loadingNext);

  loader.dataset.offset = 20 + offset;

  fetch(`${loader.getAttribute("href")}&offset=${offset}`, {
    headers: { "X-Requested-With": "XMLHttpRequest" },
  })
    .then((response) => response.text())
    .then((data) => {
      hide(loadingNext);
      document
        .querySelector(".matrix tbody")
        ?.insertAdjacentHTML("beforeend", data);
    });
}

function adjustColspan() {
  document.querySelectorAll("table.autocolspan").forEach((table) => {
    let numOfVisibleCols = Array.from(
      table.querySelectorAll("thead th"),
    ).filter((th) => th.getClientRects().length > 0).length;
    if (numOfVisibleCols === 0) {
      numOfVisibleCols = 3;
    }
    table.querySelectorAll("td.autocolspan").forEach((td) => {
      td.setAttribute("colspan", numOfVisibleCols - 1);
    });
  });
}

function quoteSearch(value) {
  if (value.indexOf(" ") === -1) {
    return value;
  }
  if (value.indexOf('"') === -1) {
    return `"${value}"`;
  }
  if (value.indexOf("'") === -1) {
    return `'${value}'`;
  }
  /* We should do some escaping here */
  return value;
}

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
      if (policy.metadata.includes(metadata("name") || metadata("property"))) {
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

function initHighlight(root) {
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
    const isTranslationEditor = editor.classList.contains("translation-editor");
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
        isTranslationEditor && editor.value.length >= translationHighlightLimit;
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

onReady(() => {
  /* Delegate badge tooltips so asynchronously loaded badges also work. */
  const badgeSelector =
    '.history-author [data-bs-toggle="tooltip"], .history-lock, .machinery-feature-tooltip';
  new bootstrap.Tooltip(document.body, {
    selector: badgeSelector,
    customClass: "history-tooltip",
    container: "body",
    trigger: "hover focus",
    delay: { show: 150, hide: 150 },
  });

  const badgeTooltip = (badge) =>
    document.getElementById(badge.getAttribute("aria-describedby"));

  // Keep explanations visible while the pointer is over the tooltip itself.
  document.addEventListener("hide.bs.tooltip", (event) => {
    if (!event.target.matches(badgeSelector)) return;
    const tooltip = badgeTooltip(event.target);
    if (tooltip?.matches(":hover") && !tooltip.dataset.dismissed) {
      event.preventDefault();
    }
  });
  document.addEventListener("mouseout", (event) => {
    const tooltip = event.target.closest(".history-tooltip");
    if (!tooltip || tooltip.contains(event.relatedTarget)) return;
    const badge = document.querySelector(
      `:is(${badgeSelector})[aria-describedby="${tooltip.id}"]`,
    );
    if (badge && !badge.matches(":hover, :focus")) {
      bootstrap.Tooltip.getInstance(badge)?.hide();
    }
  });
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Escape") return;
    document.querySelectorAll(badgeSelector).forEach((badge) => {
      const tooltip = badgeTooltip(badge);
      if (tooltip) tooltip.dataset.dismissed = "true";
      bootstrap.Tooltip.getInstance(badge)?.hide();
    });
  });

  adjustColspan();
  window.addEventListener("resize", adjustColspan);
  document.addEventListener("shown.bs.tab", adjustColspan);

  /* AJAX loading of tabs/pills */
  const loadTabContent = async (target, content) => {
    try {
      const response = await fetch(target.dataset.href, {
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      const text = await response.text();
      if (!response.ok) {
        throw new Error(`${response.statusText} (${response.status})`);
      }
      content.innerHTML = text;
    } catch (error) {
      const msg = gettext("Error while loading page:");
      const alert = document.createElement("div");
      alert.className = "alert alert-danger";
      alert.setAttribute("role", "alert");
      alert.textContent = `${msg} ${error.message}`;
      content.replaceChildren(alert);
    }
    target.dataset.loaded = "1";
    loadTableSorting();
  };
  document.addEventListener("show.bs.tab", (e) => {
    const target = e.target;
    if (
      !target.matches(
        '[data-bs-toggle="tab"][data-href], [data-bs-toggle="pill"][data-href]',
      )
    ) {
      return;
    }
    if (target.dataset.loaded) {
      return;
    }
    let content = document.querySelector(target.getAttribute("data-bs-target"));
    if (content === null) {
      return;
    }
    const cardBody = content.querySelector(".card-body");
    if (cardBody !== null) {
      content = cardBody;
    }
    loadTabContent(target, content);
  });

  if (document.getElementById("form-activetab") !== null) {
    document.addEventListener("show.bs.tab", (e) => {
      if (e.target.matches('[data-toggle="tab"]')) {
        document
          .getElementById("form-activetab")
          .setAttribute("value", e.target.getAttribute("href"));
      }
    });
  }

  /* Form automatic submission */
  document.querySelectorAll("form.autosubmit select").forEach((select) => {
    select.addEventListener("change", () => {
      document.querySelectorAll("form.autosubmit").forEach((form) => {
        form.requestSubmit();
      });
    });
  });

  let activeTab;

  /* Load correct tab */
  if (location.hash !== "") {
    /* From URL hash */
    const separator = location.hash.indexOf("__");
    if (separator !== -1) {
      activeTab = document.querySelector(
        `.nav [data-bs-toggle=tab][data-bs-target="${location.hash.substring(0, separator)}"]`,
      );
      if (activeTab !== null) {
        bootstrap.Tab.getOrCreateInstance(activeTab).show();
        activeTab.closest(".dropdown-menu")?.classList.remove("show");
      }
    }
    activeTab = document.querySelector(
      `.nav [data-bs-toggle=tab][data-bs-target="${location.hash}"]`,
    );
    if (activeTab !== null) {
      bootstrap.Tab.getOrCreateInstance(activeTab).show();
      activeTab.closest(".dropdown-menu")?.classList.remove("show");
      window.scrollTo(0, 0);
    } else {
      const anchor = document.getElementById(location.hash.slice(1));
      if (anchor !== null) {
        anchor.scrollIntoView();
      }
    }
  } else if (
    document.querySelector(".translation-tabs") !== null &&
    localStorage.getItem("translate-tab")
  ) {
    /* From local storage */
    activeTab = document.querySelector(
      `[data-bs-toggle=tab][data-bs-target="${localStorage.getItem("translate-tab")}"]`,
    );
    if (activeTab !== null) {
      bootstrap.Tab.getOrCreateInstance(activeTab).show();
    }
  }

  /* Add a hash to the URL when the user clicks on a tab */
  document.querySelectorAll('a[data-bs-toggle="tab"]').forEach((tab) => {
    tab.addEventListener("shown.bs.tab", function (_e) {
      history.pushState(null, null, this.getAttribute("data-bs-target"));
      /* Remove focus on rows */
      document.querySelectorAll(".selectable-row").forEach((row) => {
        row.classList.remove("active");
      });
    });
  });

  /* Activate a tab from outside the navigation */
  document.querySelectorAll("[data-tab-target]").forEach((element) => {
    element.addEventListener("click", (e) => {
      e.preventDefault();
      const trigger = document.querySelector(
        `.nav [data-bs-toggle=tab][data-bs-target="${element.getAttribute("data-tab-target")}"]`,
      );
      if (trigger !== null) {
        bootstrap.Tab.getOrCreateInstance(trigger).show();
      }
    });
  });

  /* Navigate to a tab when the history changes */
  window.addEventListener("popstate", (_e) => {
    let tab = null;
    if (location.hash !== "") {
      tab = document.querySelector(
        `[data-bs-toggle=tab][data-bs-target="${location.hash}"]`,
      );
    }
    if (tab !== null) {
      bootstrap.Tab.getOrCreateInstance(tab).show();
    } else {
      const firstNav = document.querySelector(".nav-tabs a");
      if (firstNav !== null) {
        bootstrap.Tab.getOrCreateInstance(firstNav).show();
      }
    }
  });

  /* Activate tab with error */
  const firstFormError = document.querySelector("div.has-error");
  if (firstFormError !== null) {
    const tab = firstFormError.closest("div.tab-pane");
    if (tab !== null) {
      const trigger = document.querySelector(
        `[data-bs-toggle=tab][data-bs-target="#${tab.id}"]`,
      );
      if (trigger !== null) {
        bootstrap.Tab.getOrCreateInstance(trigger).show();
      }
    }
  }

  /* Announcement discard */
  document.querySelectorAll(".alert").forEach((alertElement) => {
    alertElement.addEventListener("close.bs.alert", function () {
      const form = document.getElementById("link-post");
      const action = this.getAttribute("data-action");

      if (action) {
        const csrfInput = form?.querySelector("input");
        fetch(action, {
          method: "POST",
          headers: {
            "X-Requested-With": "XMLHttpRequest",
            "Content-Type": "application/x-www-form-urlencoded",
          },
          body: new URLSearchParams({
            csrfmiddlewaretoken: csrfInput ? csrfInput.value : "",
            id: this.getAttribute("data-id"),
          }),
        })
          .then((response) => {
            if (!response.ok) {
              addAlert(response.statusText);
            }
          })
          .catch((error) => {
            addAlert(error instanceof Error ? error.message : error);
          });
      }
    });
  });

  /* Code samples (on widgets page) */
  document.querySelectorAll(".code-example").forEach((element) => {
    element.addEventListener("focus", function () {
      this.select();
    });
  });

  /* Table sorting */
  loadTableSorting();

  /* Matrix mode handling */
  if (document.querySelector(".matrix") !== null) {
    loadMatrix();
    window.addEventListener("scroll", () => {
      if (
        window.scrollY >=
        document.documentElement.scrollHeight - 2 * window.innerHeight
      ) {
        loadMatrix();
      }
    });
  }

  /* Social auth disconnect */
  document.querySelectorAll("a.disconnect").forEach((link) => {
    link.addEventListener("click", function (e) {
      e.preventDefault();
      const form = document.getElementById("disconnect-form");
      if (form !== null) {
        form.setAttribute("action", this.getAttribute("href"));
        form.submit();
      }
    });
  });

  document.querySelectorAll(".dropdown-menu form").forEach((form) => {
    form.addEventListener("click", (e) => {
      e.stopPropagation();
    });
  });

  let authenticationPending = false;
  const authenticationInputs = [];
  function resetAuthenticationSubmission() {
    authenticationPending = false;
    document.querySelectorAll(".link-auth").forEach((link) => {
      link.removeAttribute("aria-disabled");
      link.classList.remove("disabled");
    });
    authenticationInputs.splice(0).forEach((input) => {
      input.remove();
    });
  }
  window.addEventListener("pageshow", (e) => {
    if (e.persisted) {
      resetAuthenticationSubmission();
    }
  });

  document.addEventListener("click", (e) => {
    const link = e.target.closest(".link-post");
    if (link === null) {
      return;
    }
    e.preventDefault();
    const authentication = link.classList.contains("link-auth");
    if (authentication && authenticationPending) {
      return;
    }
    const form = document.getElementById("link-post");
    const params = link.dataset.params ? JSON.parse(link.dataset.params) : {};
    const action = new URL(
      link.dataset.href ?? window.location.href,
      document.baseURI,
    );
    if (action.origin !== window.location.origin) {
      return;
    }
    if (authentication) {
      authenticationPending = true;
      document.querySelectorAll(".link-auth").forEach((control) => {
        control.setAttribute("aria-disabled", "true");
        control.classList.add("disabled");
      });
    }
    form.action = `${action.pathname}${action.search}${action.hash}`;
    for (const [name, value] of Object.entries(params)) {
      const elm = document.createElement("input");
      elm.setAttribute("type", "hidden");
      elm.setAttribute("name", name);
      elm.setAttribute("value", value);
      form.appendChild(elm);
      if (authentication) {
        authenticationInputs.push(elm);
      }
    }
    try {
      form.submit();
    } catch (error) {
      if (authentication) {
        resetAuthenticationSubmission();
      }
      throw error;
    }
  });
  document.querySelectorAll(".link-auto").forEach((link) => {
    link.click();
  });
  document.addEventListener("click", (e) => {
    const thumbnail = e.target.closest(".thumbnail");
    if (thumbnail === null) {
      return;
    }
    e.preventDefault();
    const preview = document.getElementById("imagepreview");
    if (preview !== null) {
      preview.setAttribute("src", thumbnail.getAttribute("href"));
    }
    const modalTitle = document.getElementById("screenshotModal");
    if (modalTitle !== null) {
      modalTitle.textContent = thumbnail.getAttribute("title");
    }

    const detailsLink = document.getElementById("modalDetailsLink");
    const detailsUrl = thumbnail.getAttribute("data-details-url");
    if (detailsLink !== null) {
      if (detailsUrl) {
        detailsLink.setAttribute("href", detailsUrl);
        show(detailsLink);
        if (thumbnail.getAttribute("data-can-edit")) {
          detailsLink.textContent = detailsLink.getAttribute("data-edit-text");
        }
      } else {
        // No details for generic images (static pages) — hide the button
        hide(detailsLink);
      }
    }

    const modal = document.getElementById("imagemodal");
    if (modal !== null) {
      bootstrap.Modal.getOrCreateInstance(modal).show();
    }
  });
  /* Screenshot management */
  async function screenshotLoadResults(url, form) {
    const panel = form.closest("[data-screenshot-results]");
    screenshotStart(panel);
    try {
      const response = await fetch(url, {
        method: "POST",
        body: new FormData(form),
        headers: { "X-Requested-With": "XMLHttpRequest" },
      });
      if (!response.ok) {
        screenshotFailure(panel);
        return;
      }
      screenshotLoaded(await response.json(), panel);
    } catch (_error) {
      screenshotFailure(panel);
    }
  }

  const recognitionForm = document.getElementById("screenshots-ocr-form");
  if (recognitionForm) {
    const panel = recognitionForm.closest("[data-screenshot-results]");
    const retryButton = document.getElementById(
      "screenshots-recognition-retry",
    );
    let running = false;
    async function loadImageText(retry = false) {
      if (running) return;
      running = true;
      retryButton.hidden = true;
      screenshotStart(panel);
      const deadline = Date.now() + 300000;
      let retryRequested = retry;
      let taskUrl = null;
      try {
        while (Date.now() < deadline) {
          if (taskUrl) {
            let taskResponse;
            try {
              taskResponse = await fetch(taskUrl, {
                credentials: "same-origin",
                headers: { "X-Requested-With": "XMLHttpRequest" },
              });
            } catch (_error) {
              await new Promise((resolve) => setTimeout(resolve, 1000));
              continue;
            }
            if (taskResponse.status === 404) {
              // Recheck persisted results if task metadata expired.
              taskUrl = null;
            } else if (taskResponse.status >= 500) {
              await new Promise((resolve) => setTimeout(resolve, 1000));
              continue;
            } else if (!taskResponse.ok) {
              throw new Error(
                gettext(
                  "Could not load text recognition progress. Please try again.",
                ),
              );
            } else {
              const task = await taskResponse.json();
              if (!task.completed) {
                await new Promise((resolve) => setTimeout(resolve, 1000));
                continue;
              }
            }
          }
          const body = new FormData(recognitionForm);
          if (retryRequested) body.set("retry", "1");
          retryRequested = false;
          const response = await fetch(recognitionForm.dataset.href, {
            method: "POST",
            body,
            headers: { "X-Requested-With": "XMLHttpRequest" },
          });
          if (!response.ok && response.status !== 429)
            throw new Error(
              gettext(
                "Could not load strings from the image. Please try again.",
              ),
            );
          const data = await response.json();
          if (data.responseCode !== 200) {
            screenshotLoaded(data, panel);
            retryButton.hidden = false;
            return;
          }
          if (!data.pending) {
            screenshotLoaded(data, panel);
            return;
          }
          taskUrl = data.task_url;
          screenshotResultError(
            "info",
            gettext("Finding strings in image…"),
            panel,
          );
          panel.querySelector(".screenshots-search-summary").textContent =
            gettext("Finding strings in image…");
          await new Promise((resolve) => setTimeout(resolve, 1000));
        }
        throw new Error(
          gettext(
            "Finding strings is taking longer than expected. Please try again later.",
          ),
        );
      } catch (error) {
        screenshotLoaded({ responseCode: 500, error: error.message }, panel);
        retryButton.hidden = false;
      } finally {
        panel.setAttribute("aria-busy", "false");
        running = false;
      }
    }
    recognitionForm.addEventListener("submit", (event) => {
      event.preventDefault();
      void loadImageText(true);
    });
    void loadImageText();
  }
  document
    .getElementById("screenshots-search-form")
    ?.addEventListener("submit", function (event) {
      event.preventDefault();
      const url = this.getAttribute("data-href");
      if (url === null) {
        screenshotFailure(this.closest("[data-screenshot-results]"));
        return;
      }
      void screenshotLoadResults(url, this);
    });
  document.addEventListener("change", (event) => {
    if (
      event.target instanceof Element &&
      event.target.matches("#search-results .screenshot-source-select")
    ) {
      screenshotUpdateBulkControls();
    }
    if (
      event.target instanceof HTMLInputElement &&
      event.target.matches(".screenshots-toggle-selection")
    ) {
      screenshotToggleSelection(
        event.target.checked,
        event.target.closest("[data-screenshot-results]"),
      );
    }
  });
  for (const button of document.querySelectorAll(".screenshots-add-selected")) {
    button.addEventListener("click", (event) => {
      event.preventDefault();
      screenshotAddSources(
        screenshotSelectedSources(button.closest("[data-screenshot-results]")),
      );
    });
  }
  document
    .getElementById("sources-listing")
    ?.addEventListener("submit", (event) => {
      const form = event.target;
      if (
        form instanceof HTMLFormElement &&
        form.closest("tbody.unit-listing-body") !== null
      ) {
        event.preventDefault();
        void screenshotRemoveAssignedSource(form);
      }
    });
  /* Avoid double submission of non AJAX forms */
  let submittedForms = new WeakSet();
  document.querySelectorAll("form:not(.double-submission)").forEach((form) => {
    form.addEventListener("submit", (e) => {
      if (submittedForms.has(form)) {
        // Previously submitted - don't submit again
        e.preventDefault();
      } else {
        // Mark it so that the next submit can be ignored
        submittedForms.add(form);
      }
    });
  });
  /* Reset submitted flag when leaving the page, so that it is not set when going back in history */
  window.addEventListener("pagehide", () => {
    submittedForms = new WeakSet();
  });

  /* Client side form persistence */
  const persistForms = document.querySelectorAll("[data-persist]");
  if (persistForms.length > 0 && window.localStorage) {
    /* Load from local storage */
    persistForms.forEach((form) => {
      const storedRaw = window.localStorage[form.dataset.persist];
      if (storedRaw) {
        const storedValue = JSON.parse(storedRaw);
        for (const [key, value] of Object.entries(storedValue)) {
          if (!key) {
            continue;
          }
          const selector = `[name="${CSS.escape(key)}"]`;
          form.querySelectorAll(selector).forEach((target) => {
            if (target.type === "checkbox") {
              target.checked = value;
            } else {
              target.value = value;
            }
          });
        }
      }
    });
    /* Save on submit */
    persistForms.forEach((form) => {
      form.addEventListener("submit", (_e) => {
        const data = {};
        form.querySelectorAll("input[type=checkbox]").forEach((checkbox) => {
          if (checkbox.name) {
            data[checkbox.name] = checkbox.checked;
          }
        });
        form.querySelectorAll("select").forEach((select) => {
          if (select.name) {
            data[select.name] = select.value;
          }
        });
        window.localStorage[form.dataset.persist] = JSON.stringify(data);
      });
    });
  }

  /* Focus first input in modal */
  document.addEventListener("shown.bs.modal", (event) => {
    const button = event.relatedTarget; // Button that triggered the modal
    const target = button?.dataset.focus;
    if (target) {
      /* Modal context focusing */
      document.querySelector(target)?.focus();
    } else {
      for (const input of event.target.querySelectorAll("input")) {
        if (
          !input.disabled &&
          input.offsetParent !== null &&
          !input.closest(".flag-editor-select")
        ) {
          input.focus();
          break;
        }
      }
    }
  });

  /* Copy to clipboard */
  document.addEventListener("click", (e) => {
    const element = e.target.closest("[data-clipboard-value]");
    if (element === null) {
      return;
    }
    e.preventDefault();
    copyToClipboard(
      element.getAttribute("data-clipboard-value"),
      element.getAttribute("data-clipboard-message"),
      gettext("Please press Ctrl+C to copy."),
    );
  });

  /* Auto translate source select */
  const autoSourceInputs = document.querySelectorAll(
    'input[name="auto_source"]',
  );
  if (autoSourceInputs.length > 0) {
    const updateAutoSource = () => {
      const checked = document.querySelector(
        'input[name="auto_source"]:checked',
      );
      if (checked !== null && checked.value === "others") {
        show(document.getElementById("auto_source_others"));
        hide(document.getElementById("auto_source_mt"));
      } else {
        hide(document.getElementById("auto_source_others"));
        show(document.getElementById("auto_source_mt"));
      }
    };
    autoSourceInputs.forEach((input) => {
      input.addEventListener("change", updateAutoSource);
    });
    updateAutoSource();
  }

  const findElements = (root, selector) => {
    const elements = [];
    if (root instanceof Element && root.matches(selector)) {
      elements.push(root);
    }
    elements.push(...root.querySelectorAll(selector));
    return elements;
  };

  const initializeMultipleSelects = (root = document) => {
    findElements(root, "select[multiple]").forEach((el) => {
      if (el.tomselect) {
        return;
      }
      const options = {
        plugins: ["remove_button", "checkbox_options"],
        placeholder: el.dataset.placeholder || gettext("Search…"),
        hidePlaceholder: el.dataset.hidePlaceholder === "true",
        persist: false,
        create: el.dataset.create === "true",
        allowEmptyOption: true,
      };
      if (el.dataset.maxOptions === "none") {
        options.maxOptions = null;
      }
      new TomSelect(el, options);
    });
  };

  const initializeProjectMembershipControls = (root = document) => {
    findElements(root, ".project-membership-team-toggle").forEach((el) => {
      if (el.dataset.membershipToggleInitialized === "true") {
        return;
      }
      el.dataset.membershipToggleInitialized = "true";
      const limitField = document.getElementById(el.dataset.limitTarget);
      const updateLimitField = () => {
        if (!limitField) {
          return;
        }
        limitField.disabled = !el.checked;
        if (!limitField.tomselect) {
          return;
        }
        if (el.checked) {
          limitField.tomselect.enable();
        } else {
          limitField.tomselect.disable();
        }
      };
      el.addEventListener("change", updateLimitField);
      updateLimitField();
    });
  };

  const initializeTeamSelectionControls = (root = document) => {
    /* Checkbox disabling its target field while checked */
    findElements(root, "input[data-team-selection-toggle]").forEach((el) => {
      if (el.dataset.teamSelectionInitialized === "true") {
        return;
      }
      el.dataset.teamSelectionInitialized = "true";
      const target = document.getElementById(el.dataset.teamSelectionToggle);
      if (!target) {
        return;
      }
      const updateTarget = () => {
        setControlDisabled(target, el.checked);
      };
      el.addEventListener("change", updateTarget);
      updateTarget();
    });
    /* Select enabling each mapped field only for the listed values */
    findElements(root, "select[data-team-selection-map]").forEach((el) => {
      if (el.dataset.teamSelectionInitialized === "true") {
        return;
      }
      el.dataset.teamSelectionInitialized = "true";
      const targets = JSON.parse(el.dataset.teamSelectionMap);
      const updateTargets = () => {
        const value = Number.parseInt(el.value, 10);
        Object.entries(targets).forEach(([targetId, values]) => {
          const target = document.getElementById(targetId);
          if (target) {
            setControlDisabled(target, !values.includes(value));
          }
        });
      };
      el.addEventListener("change", updateTargets);
      updateTargets();
    });
  };

  /* Searchable single selects */
  const initializeSearchableSelects = (root = document) => {
    findElements(root, "select.searchable-select").forEach((el) => {
      if (el.tomselect) {
        return;
      }
      const options = {
        placeholder: gettext("Search…"),
        hidePlaceholder: true,
        persist: false,
        create: false,
        allowEmptyOption: true,
        maxOptions: null,
      };
      if (el.dataset.searchUrl) {
        let searchController;
        Object.assign(options, {
          plugins: ["virtual_scroll"],
          valueField: "id",
          labelField: "text",
          searchField: [],
          preload: "focus",
          loadThrottle: 300,
          firstUrl(query) {
            const url = new URL(el.dataset.searchUrl, window.location.origin);
            url.searchParams.set("q", query);
            return url.href;
          },
          async load(query, callback) {
            searchController?.abort();
            const controller = new AbortController();
            searchController = controller;
            const url = this.getUrl(query);
            try {
              const response = await fetch(url, { signal: controller.signal });
              if (!response.ok) {
                throw new Error("Team lookup failed");
              }
              const data = await response.json();
              if (data.more) {
                const next = new URL(url);
                next.searchParams.set(
                  "page",
                  Number(next.searchParams.get("page") || 1) + 1,
                );
                this.setNextUrl(query, next.href);
              }
              callback(data.results);
            } catch (_error) {
              if (!controller.signal.aborted) {
                addAlert(
                  gettext("Could not load teams. Please try again."),
                  "danger",
                );
              }
              callback([]);
              delete this.loadedSearches[query];
              this.clearPagination();
            }
          },
          render: {
            loading_more(_data, escapeText) {
              return `<div class="loading-more-results">${escapeText(gettext("Loading…"))}</div>`;
            },
            no_more_results(_data, escapeText) {
              return `<div class="no-more-results">${escapeText(gettext("No more results."))}</div>`;
            },
          },
        });
      }
      new TomSelect(el, options);
    });
  };

  /* Override all multiple selects */
  initializeMultipleSelects();
  initializeSearchableSelects();

  /* Upgrade controls of markup inserted after load, such as the nodes added by
   * the automation workflow editor. */
  document.addEventListener("weblate:content-added", (event) => {
    const root = event.detail?.root ?? document;
    initializeMultipleSelects(root);
    initializeSearchableSelects(root);
  });

  const getControlValue = (control) => {
    if (control.tomselect) {
      return control.tomselect.getValue();
    }
    if (control.multiple) {
      return Array.from(control.selectedOptions, (option) => option.value);
    }
    return control.value;
  };
  const setControlValue = (control, value) => {
    let nextValue = value;
    if (control.multiple) {
      let selected = nextValue;
      if (typeof selected === "string") {
        try {
          selected = JSON.parse(selected || "[]");
        } catch {
          selected = [];
        }
      }
      nextValue = Array.isArray(selected) ? selected : [];
    }
    if (control.tomselect) {
      control.tomselect.setValue(nextValue, true);
    } else if (control.multiple) {
      Array.from(control.options).forEach((option) => {
        option.selected = nextValue.includes(option.value);
      });
    } else {
      control.value = nextValue;
    }
    control.dispatchEvent(new Event("input", { bubbles: true }));
    control.dispatchEvent(new Event("change", { bubbles: true }));
  };
  const setControlDisabled = (control, disabled) => {
    control.disabled = disabled;
    if (!control.tomselect) {
      return;
    }
    if (disabled) {
      control.tomselect.disable();
    } else {
      control.tomselect.enable();
    }
  };

  document.querySelectorAll(".site-default-field-button").forEach((button) => {
    const container = button.closest(".mb-3");
    const control = container?.querySelector("[data-site-default-value]");
    if (!control) {
      return;
    }
    button.addEventListener("click", () => {
      const inheritedSetting = button.closest("[data-inherited-setting]");
      const inheritCheckbox = inheritedSetting?.querySelector(
        ".inherited-setting-toggle input[type=checkbox]",
      );
      if (inheritCheckbox?.checked) {
        inheritCheckbox.checked = false;
        inheritCheckbox.dispatchEvent(new Event("change", { bubbles: true }));
      }
      setControlValue(control, control.dataset.siteDefaultValue || "");
    });
  });

  document.querySelectorAll("[data-inherited-setting]").forEach((el) => {
    const checkbox = el.querySelector(
      ".inherited-setting-toggle input[type=checkbox]",
    );
    const controls = Array.from(
      el.querySelectorAll(
        ".inherited-setting-field input, .inherited-setting-field select, .inherited-setting-field textarea",
      ),
    ).filter(
      (control) =>
        !(control instanceof HTMLInputElement && control.type === "hidden"),
    );
    if (!checkbox) {
      return;
    }

    const updateInheritedSetting = (syncValue) => {
      const disabled = checkbox.checked;
      el.classList.toggle("is-inherited", disabled);
      controls.forEach((control) => {
        if (syncValue) {
          if (disabled) {
            const overrideValue = getControlValue(control);
            control.dataset.overrideValue = control.multiple
              ? JSON.stringify(overrideValue)
              : overrideValue;
            setControlValue(control, control.dataset.inheritedValue || "");
          } else {
            setControlDisabled(control, false);
            setControlValue(control, control.dataset.overrideValue || "");
          }
        }
        setControlDisabled(control, disabled);
      });
    };
    checkbox.addEventListener("change", () => updateInheritedSetting(true));
    updateInheritedSetting(false);
  });

  initializeProjectMembershipControls();
  initializeTeamSelectionControls();

  const projectUserGroupsModal = document.getElementById(
    "project-user-groups-modal",
  );
  if (projectUserGroupsModal) {
    const modalBody = projectUserGroupsModal.querySelector(".modal-body");
    const modalTitle = projectUserGroupsModal.querySelector(".modal-title");
    const submitButton = projectUserGroupsModal.querySelector(
      "input[type='submit']",
    );
    const formCache = new Map();

    const renderProjectUserGroupsForm = (url, html) => {
      if (projectUserGroupsModal.dataset.activeUrl !== url) {
        return;
      }
      modalBody.innerHTML = html;
      initializeMultipleSelects(modalBody);
      initializeProjectMembershipControls(modalBody);
      submitButton.disabled = false;
    };

    projectUserGroupsModal.addEventListener("show.bs.modal", (event) => {
      const trigger = event.relatedTarget;
      const url = trigger?.dataset.href;
      if (!url) {
        return;
      }
      projectUserGroupsModal.dataset.activeUrl = url;
      modalTitle.textContent = trigger.dataset.modalTitle || "";
      submitButton.disabled = true;
      modalBody.textContent =
        modalBody.dataset.loadingText || gettext("Loading…");

      if (formCache.has(url)) {
        renderProjectUserGroupsForm(url, formCache.get(url));
        return;
      }

      fetch(url, { headers: { "X-Requested-With": "XMLHttpRequest" } })
        .then((response) => {
          if (!response.ok) {
            throw new Error(`${response.statusText} (${response.status})`);
          }
          return response.text();
        })
        .then((html) => {
          formCache.set(url, html);
          renderProjectUserGroupsForm(url, html);
        })
        .catch((error) => {
          if (projectUserGroupsModal.dataset.activeUrl !== url) {
            return;
          }
          const alert = document.createElement("div");
          alert.className = "alert alert-danger";
          alert.role = "alert";
          const errorText =
            modalBody.dataset.errorText || gettext("Error while loading form:");
          alert.textContent = `${errorText} ${error.message}`;
          modalBody.textContent = "";
          modalBody.append(alert);
        });
    });

    projectUserGroupsModal.addEventListener("hidden.bs.modal", () => {
      delete projectUserGroupsModal.dataset.activeUrl;
    });
  }

  /* Slugify name */
  slugify.extend({ ".": "-" });
  document.querySelectorAll('input[name="slug"]').forEach((slug) => {
    const form = slug.closest("form");
    form.querySelectorAll('input[name="name"]').forEach((nameInput) => {
      for (const eventName of [
        "change",
        "keypress",
        "keydown",
        "keyup",
        "paste",
      ]) {
        nameInput.addEventListener(eventName, () => {
          slug.value = slugify(nameInput.value, {
            remove: /[^\w\s-]+/g,
          }).toLowerCase();
        });
      }
    });
  });

  /* Component update progress */
  document.querySelectorAll("[data-progress-url]").forEach((progress) => {
    const pre = progress.querySelector("pre");
    const bar = progress.querySelector(".progress-bar");
    const url = progress.dataset.progressUrl;
    const linkPost = document.getElementById("link-post");

    if (pre !== null) {
      pre.scrollTop = pre.scrollHeight;
    }

    const progressCompleted = () => {
      if (bar !== null) {
        bar.style.width = "100%";
      }
      if (document.getElementById("progress-redirect")?.checked) {
        window.location = document
          .getElementById("progress-return")
          .getAttribute("href");
      }
    };

    const progressInterval = setInterval(async () => {
      try {
        const response = await fetch(url, {
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!response.ok) {
          if (response.status === 404) {
            clearInterval(progressInterval);
            progressCompleted();
          }
          return;
        }
        const data = await response.json();
        if (bar !== null) {
          bar.style.width = `${data.progress}%`;
        }
        if (pre !== null) {
          pre.textContent = data.log;
          pre.scrollTop = pre.scrollHeight;
        }
        if (data.completed) {
          clearInterval(progressInterval);
          progressCompleted();
        }
      } catch (_error) {
        /* Ignore transient network errors and retry on the next tick */
      }
    }, 1000);

    document
      .getElementById("terminate-task-button")
      ?.addEventListener("click", (e) => {
        fetch(url, {
          method: "DELETE",
          headers: {
            Accept: "application/json",
            "X-CSRFToken": linkPost.querySelector("input").value,
          },
        }).then((_data) => {
          window.location = document
            .getElementById("progress-return")
            .getAttribute("href");
        });
        e.preventDefault();
      });
  });

  /* Generic messages progress */
  const progressBars = document.querySelectorAll(".progress-bar");
  document.querySelectorAll("[data-task]").forEach((message) => {
    const bar = message.querySelector(".progress-bar");
    const messageText = message.querySelector(".task-message");
    const warnings = message.querySelector(".task-warnings");
    const errors = message.querySelector(".task-errors");
    if (bar !== null) {
      bar.setAttribute("data-completed", "0");
    }

    const progressCompleted = () => {
      if (bar !== null) {
        bar.setAttribute("data-completed", "1");
      }
      clearInterval(taskInterval);
      if (
        document.getElementById("progress-redirect")?.checked &&
        Array.from(progressBars.values()).every((element) => {
          return element.getAttribute("data-completed") === "1";
        })
      ) {
        window.location = document
          .getElementById("progress-return")
          .getAttribute("href");
      }
    };

    const taskInterval = setInterval(
      async () => {
        try {
          const response = await fetch(message.dataset.task, {
            headers: { "X-Requested-With": "XMLHttpRequest" },
          });
          if (!response.ok) {
            if (response.status === 404) {
              progressCompleted();
            }
            return;
          }
          const data = await response.json();
          if (bar !== null) {
            bar.style.width = `${data.progress}%`;
            bar.setAttribute("aria-valuenow", data.progress);
          }
          if (data.completed) {
            const result = data.result ?? {};
            const completion = result.completion_message;
            progressCompleted();
            if (completion?.text && messageText !== null) {
              messageText.textContent = completion.text;
            } else if (result.message) {
              if (messageText !== null) {
                messageText.textContent = result.message;
              }
            } else if (typeof result === "string" && result) {
              if (messageText !== null) {
                messageText.textContent = result;
              }
            }
            const completionLevel = {
              error: "danger",
              warning: "warning",
              success: "success",
              info: "info",
            }[completion?.level];
            if (completionLevel) {
              message.classList.remove(
                "alert-success",
                "alert-warning",
                "alert-danger",
                "alert-info",
              );
              message.classList.add(`alert-${completionLevel}`);
            }
            if (result.url) {
              window.location = result.url;
            }
            if (result.warnings?.length && warnings !== null) {
              warnings.replaceChildren();
              result.warnings.forEach((warning) => {
                const div = document.createElement("div");
                div.className = "text-warning mt-2";
                div.textContent = warning;
                warnings.appendChild(div);
              });
            }
            if (result.errors?.length) {
              message.classList.remove("alert-success");
              message.classList.add("alert-danger");
              if (errors !== null) {
                errors.replaceChildren();
                result.errors.forEach((error) => {
                  const div = document.createElement("div");
                  div.className = "mt-2";
                  div.textContent = interpolate(gettext("Error: %s"), [error]);
                  errors.appendChild(div);
                });
              }
            }
          }
        } catch (_error) {
          /* Ignore transient network errors and retry on the next tick */
        }
      },
      1000 * Math.max(progressBars.length / 5, 1),
    );
  });

  /* Disable invalid file format choices */
  document.querySelectorAll(".invalid-format").forEach((element) => {
    element.parentElement.querySelectorAll("input").forEach((input) => {
      input.setAttribute("disabled", "1");
    });
  });

  // Show the correct toggle button
  if (document.querySelector(".sort-field") !== null) {
    const sortLabel = document.querySelector(
      "#query-sort-dropdown span.search-label",
    );
    const sortName = sortLabel !== null ? sortLabel.textContent : "";
    const sortLink = Array.from(
      document.querySelectorAll(".sort-field li a"),
    ).find((link) => link.textContent === sortName);
    const sortDropdownValue = sortLink?.dataset.sort;
    const sortByElement = document.getElementById("id_sort_by");
    const sortValue = sortByElement !== null ? sortByElement.value : "";
    if (sortDropdownValue) {
      if (
        sortValue.replace("-", "") === sortDropdownValue.replace("-", "") &&
        sortValue !== sortDropdownValue
      ) {
        document.querySelectorAll("span.search-icon").forEach((icon) => {
          icon.classList.toggle("active");
        });
      }
    }
  }

  function updateSearchSortBy() {
    const sortByElement = document.getElementById("id_sort_by");
    const sortValue = sortByElement !== null ? sortByElement.value : "";
    const link = Array.from(document.querySelectorAll(".sort-field li a")).find(
      (element) => element.dataset.sort === sortValue,
    );
    const label = link ? link.textContent : "";
    if (label !== "") {
      const sortLabel = document.querySelector(
        "#query-sort-dropdown span.search-label",
      );
      if (sortLabel !== null) {
        sortLabel.textContent = gettext(label);
      }
    }
  }
  const sortByLabelObserver = new MutationObserver(updateSearchSortBy);
  const sortByElement = document.getElementById("id_sort_by");
  if (sortByElement !== null) {
    sortByLabelObserver.observe(sortByElement, { attributes: true });
  }

  /* Branch loading */
  document.querySelectorAll(".branch-loader").forEach((form) => {
    const componentSelect = form.querySelector("select[name=component]");
    const branchSelect = form.querySelector("select[name=branch]");
    const submit = form.querySelector("input[type=submit]");
    const status = form.querySelector(".branch-status");
    const retry = form.querySelector(".branch-retry");
    const pane = form.closest(".tab-pane");
    let controller = null;
    let requestNumber = 0;
    let loadedComponent = null;
    const reset = () => {
      branchSelect.replaceChildren();
      branchSelect.disabled = true;
      submit.disabled = true;
      retry.hidden = true;
    };
    const loadBranches = async () => {
      controller?.abort();
      controller = new AbortController();
      const number = ++requestNumber;
      const component = componentSelect.value;
      const selectedBranch = branchSelect.value;
      const retryHadFocus = document.activeElement === retry;
      loadedComponent = null;
      reset();
      if (!component) {
        form.removeAttribute("aria-busy");
        status.textContent = gettext(
          "Select a component to load repository branches.",
        );
        return;
      }
      status.textContent = gettext("Loading repository branches…");
      form.setAttribute("aria-busy", "true");
      try {
        const data = new FormData();
        data.set("component", component);
        const project = form.querySelector("input[name=project]").value;
        if (project && project !== "None") {
          data.set("project", project);
        }
        data.set(
          "csrfmiddlewaretoken",
          form.querySelector("input[name=csrfmiddlewaretoken]").value,
        );
        const response = await fetch(form.dataset.branchesUrl, {
          method: "POST",
          body: data,
          signal: controller.signal,
          headers: { "X-Requested-With": "XMLHttpRequest" },
        });
        if (!response.ok) {
          throw new Error("Branch lookup failed");
        }
        const result = await response.json();
        if (number !== requestNumber) {
          return;
        }
        for (const value of result.branches) {
          const option = document.createElement("option");
          option.value = value;
          option.textContent = value;
          branchSelect.appendChild(option);
        }
        if (result.branches.includes(selectedBranch)) {
          branchSelect.value = selectedBranch;
        }
        loadedComponent = component;
        branchSelect.disabled = result.branches.length === 0;
        submit.disabled = result.branches.length === 0;
        status.textContent = result.branches.length
          ? gettext("Repository branches loaded.")
          : gettext("No additional repository branches are available.");
        if (retryHadFocus) {
          (result.branches.length ? branchSelect : componentSelect).focus();
        }
      } catch (error) {
        if (number !== requestNumber || error.name === "AbortError") {
          return;
        }
        status.textContent = gettext(
          "Could not load repository branches. Please try again.",
        );
        retry.hidden = false;
        if (retryHadFocus) {
          retry.focus();
        }
      } finally {
        if (number === requestNumber) {
          form.removeAttribute("aria-busy");
        }
      }
    };
    branchSelect.disabled = true;
    submit.disabled = true;
    componentSelect.addEventListener("change", loadBranches);
    retry.addEventListener("click", loadBranches);
    document
      .querySelector('[data-bs-target="#branch"]')
      ?.addEventListener("shown.bs.tab", () => {
        if (loadedComponent !== componentSelect.value) {
          loadBranches();
        }
      });
    if (pane.classList.contains("active")) {
      loadBranches();
    }
  });

  /* Each position editor belongs to its own paginator or translation control. */
  document.querySelectorAll(".position-input").forEach((positionInput) => {
    const editable = positionInput.nextElementSibling;
    const input = editable?.querySelector(
      "input[name=page], input[name=offset]",
    );
    if (!input) {
      return;
    }
    const close = () => {
      show(positionInput);
      input.setAttribute("type", "hidden");
      hide(editable);
      document.removeEventListener("click", clickedOutside);
      document.removeEventListener("keyup", pressedEscape);
    };
    const clickedOutside = (event) => {
      if (
        !positionInput.contains(event.target) &&
        !editable.contains(event.target)
      ) {
        close();
      }
    };
    const pressedEscape = (event) => {
      if (event.key === "Escape") {
        close();
        positionInput.focus();
      }
    };
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        event.preventDefault();
        if (!event.repeat) {
          input.form.requestSubmit();
        }
      }
    });
    positionInput.addEventListener("click", (event) => {
      event.preventDefault();
      hide(positionInput);
      input.form?.querySelectorAll("input[name=offset]").forEach((offset) => {
        offset.disabled = false;
      });
      editable.style.display = "inline-block";
      input.setAttribute("type", "number");
      input.focus();
      input.select();
      document.addEventListener("click", clickedOutside);
      document.addEventListener("keyup", pressedEscape);
    });
  });

  /* Edit the history date inline without the numeric offset editor. */
  document.querySelectorAll(".change-date-position").forEach((position) => {
    const toggle = position.querySelector(".change-date-toggle");
    const form = position.querySelector(".change-date-form");
    const input = form.querySelector('input[type="date"]');
    const hasErrors = form.dataset.hasErrors === "true";
    const close = () => {
      if (hasErrors) {
        return;
      }
      form.hidden = true;
      toggle.hidden = false;
      toggle.setAttribute("aria-expanded", "false");
    };
    if (!hasErrors) {
      close();
    }
    toggle.addEventListener("click", () => {
      toggle.hidden = true;
      form.hidden = false;
      toggle.setAttribute("aria-expanded", "true");
      input.focus();
    });
    form.addEventListener("keydown", (event) => {
      if (event.key === "Escape" && !hasErrors) {
        event.preventDefault();
        close();
        toggle.focus();
      } else if (event.key === "Enter") {
        event.preventDefault();
        if (!event.repeat) {
          form.requestSubmit();
        }
      }
    });
    document.addEventListener("click", (event) => {
      if (!position.contains(event.target)) {
        close();
      }
    });
  });

  /* Save current search */
  document
    .querySelectorAll(".search-group a[data-save-search]")
    .forEach((link) => {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        const textarea = link
          .closest(".search-group")
          .querySelector("textarea[name=q]");
        const url = new URL(link.href, window.location.href);
        url.searchParams.set(
          "q",
          textarea !== null ? textarea.value.trim() : "",
        );
        if (link.dataset.project) {
          url.searchParams.set("project", link.dataset.project);
        }
        url.searchParams.set(
          "next",
          window.location.pathname + window.location.search,
        );
        window.location.href = url.toString();
      });
    });

  /* Advanced search */
  document
    .querySelectorAll(".search-group li a:not([data-save-search])")
    .forEach((link) => {
      link.addEventListener("click", (event) => {
        event.preventDefault();
        const group = link.closest(".search-group");
        const button = group.querySelector("button.search-field");

        if (button !== null) {
          button.setAttribute("data-field", link.dataset.field ?? "");
        }

        const title = link.querySelector("span.title");
        const text = title !== null ? title.textContent : link.textContent;
        const labelAuto = group.querySelector("span.search-label-auto");
        if (labelAuto !== null) {
          labelAuto.textContent = text;
        }

        if (group.classList.contains("sort-field")) {
          const sortByInput = group.querySelector("input[name=sort_by]");
          if (sortByInput !== null) {
            sortByInput.value = link.dataset.sort ?? "";
          }
          if (link.closest(".result-page-form") !== null) {
            link.closest("form").submit();
          }
        }

        if (group.classList.contains("query-field")) {
          const textarea = group.querySelector("textarea[name=q]");
          if (
            document.querySelector(".search-toolbar") === null &&
            link.closest(".result-page-form") !== null
          ) {
            replaceValue(textarea, link.dataset.field ?? "");
            const form = link.closest("form");
            form.querySelectorAll("input[name=offset]").forEach((input) => {
              input.disabled = true;
            });
            form.submit();
          } else if (link.dataset.filter === "all") {
            replaceValue(textarea, "");
            textarea.focus();
          } else {
            insertAtCaret(
              group.querySelector("textarea[name=q]"),
              ` ${link.dataset.field} `,
            );
          }
        }
        const dropdownToggle = link
          .closest(".dropdown, .btn-group, .query-field")
          ?.querySelector('[data-bs-toggle="dropdown"]');
        if (dropdownToggle) {
          bootstrap.Dropdown.getOrCreateInstance(dropdownToggle).hide();
        }
      });
    });
  document.querySelectorAll(".query-sort-toggle").forEach((toggle) => {
    toggle.addEventListener("click", () => {
      const input = toggle
        .closest(".search-group")
        .querySelector("input[name=sort_by]");
      const sortParams = input.value.split(",");
      sortParams.forEach((param, index) => {
        if (param.indexOf("-") !== -1) {
          sortParams[index] = param.replace("-", "");
        } else {
          sortParams[index] = `-${param}`;
        }
      });
      input.value = sortParams.join(",");
      // Toggle active class on icons
      toggle.querySelectorAll(".search-icon").forEach((icon) => {
        icon.classList.toggle("active");
      });
      // Ensure only one icon is active at a time
      const asc = toggle.querySelector(".search-icon.asc");
      const desc = toggle.querySelector(".search-icon.desc");
      if (asc !== null) {
        asc.classList.toggle("active", !desc?.classList.contains("active"));
      }
      if (desc !== null) {
        desc.classList.toggle("active", !asc?.classList.contains("active"));
      }
      if (toggle.closest(".result-page-form") !== null) {
        toggle.closest("form").submit();
      }
    });
  });
  document.querySelectorAll(".search-group input").forEach((input) => {
    if (
      [
        "id_q",
        "id_position",
        "id_term",
        "position-input-editable-input",
      ].includes(input.id)
    ) {
      return;
    }
    input.addEventListener("keydown", (event) => {
      if (event.key === "Enter") {
        input.closest(".input-group")?.querySelector(".search-add")?.click();
        event.preventDefault();
      }
    });
  });
  const idQInput = document.getElementById("id_q");
  if (idQInput !== null) {
    idQInput.addEventListener("input", () => {
      idQInput
        .closest("form")
        .querySelectorAll("input[name=offset]")
        .forEach((input) => {
          input.disabled = true;
        });
    });
  }
  document.querySelectorAll(".search-add").forEach((searchAdd) => {
    searchAdd.addEventListener("click", () => {
      const group = searchAdd.closest(".search-group");
      const button = group.querySelector("button.search-field");
      const input = group.querySelector("input");
      const idQ = document.getElementById("id_q");

      if (input === null) {
        insertAtCaret(idQ, ` ${button.getAttribute("data-field")} `);
      } else if (input.value !== "") {
        let prefix = "";
        const exact = group.querySelector("#is-exact input[type=checkbox]");
        if (exact?.checked) {
          prefix = "=";
        }
        insertAtCaret(
          idQ,
          ` ${button.getAttribute("data-field")}${prefix}${quoteSearch(input.value)} `,
        );
      }
    });
  });
  document.querySelectorAll(".search-insert").forEach((searchInsert) => {
    searchInsert.addEventListener("click", () => {
      const code = searchInsert.closest("tr").querySelector("code");
      insertAtCaret(
        document.getElementById("id_q"),
        ` ${code !== null ? code.textContent : ""} `,
      );
    });
  });

  /* Clickable rows */
  document.querySelectorAll("tr[data-href]").forEach((row) => {
    row.addEventListener("click", () => {
      window.location = row.dataset.href;
    });
  });

  /* ZIP import - autofill name and slug */
  document
    .querySelectorAll("#id_zipcreate_zipfile,#id_doccreate_docfile,#id_image")
    .forEach((fileInput) => {
      fileInput.addEventListener("change", function () {
        const form = this.closest("form");
        const target = form.querySelector("input[name=name]");
        if (this.files.length > 0 && target.value === "") {
          const name = this.files[0].name;
          target.value = name.substring(0, name.lastIndexOf("."));
          target.dispatchEvent(new Event("change", { bubbles: true }));
        }
      });
    });

  /* Alert when creating a component */
  document
    .querySelectorAll(
      "#form-create-component-branch,#form-create-component-vcs",
    )
    .forEach((form) => {
      form.addEventListener("submit", () => {
        addAlert(
          gettext("Weblate is now scanning the repository, please be patient."),
          "info",
          0,
        );
      });
    });

  /* Markdown preview tab in markdown textareas */
  document.addEventListener("show.bs.tab", (event) => {
    const toggle = event.target;
    if (!toggle.matches(".markdown-preview-toggle")) {
      return;
    }
    const pane = document.querySelector(toggle.getAttribute("data-bs-target"));
    const editor = toggle
      .closest(".markdown-editor-tabs")
      ?.querySelector("textarea.markdown-editor");
    if (!pane || !editor) {
      return;
    }
    /* Measure while the editor is still visible */
    pane.style.minHeight = `${editor.getBoundingClientRect().height}px`;
    const text = editor.value;
    if (pane.previewRendered === text) {
      return;
    }
    if (text.trim() === "") {
      const empty = document.createElement("p");
      empty.className = "text-muted";
      empty.textContent = gettext("Nothing to preview.");
      pane.replaceChildren(empty);
      pane.previewRendered = text;
      return;
    }
    pane.previewController?.abort();
    const controller = new AbortController();
    pane.previewController = controller;
    pane.setAttribute("aria-busy", "true");
    fetch(pane.dataset.previewUrl, {
      method: "POST",
      credentials: "same-origin",
      headers: {
        "X-Requested-With": "XMLHttpRequest",
        "X-CSRFToken": document.querySelector("#link-post input")?.value ?? "",
      },
      body: new URLSearchParams({ text }),
      signal: controller.signal,
    })
      .then(async (response) => {
        if (response.redirected) {
          /* Redirected to login, the session has most likely expired */
          throw new Error(gettext("Please sign in again."));
        }
        if (!response.ok) {
          const isText = response.headers
            .get("Content-Type")
            ?.startsWith("text/plain");
          const detail = isText ? (await response.text()).trim() : "";
          throw new Error(
            detail || `${response.statusText} (${response.status})`,
          );
        }
        pane.innerHTML = await response.text();
        pane.previewRendered = text;
      })
      .catch((error) => {
        if (error.name === "AbortError") {
          return;
        }
        const alert = document.createElement("div");
        alert.className = "alert alert-danger";
        alert.setAttribute("role", "alert");
        alert.textContent = `${gettext("Error while loading page:")} ${error.message}`;
        pane.replaceChildren(alert);
        pane.previewRendered = null;
      })
      .finally(() => {
        if (pane.previewController === controller) {
          pane.previewController = null;
          pane.setAttribute("aria-busy", "false");
        }
      });
  });

  document.addEventListener(
    "invalid",
    (event) => {
      const tabs = event.target.closest?.(".markdown-editor-tabs");
      const toggle = tabs?.querySelector(".markdown-write-toggle");
      if (toggle) {
        bootstrap.Tab.getOrCreateInstance(toggle).show();
      }
    },
    true,
  );

  /* Username @-mention autocompletion in markdown textareas */
  const positionMentionDropdown = (editor, list) => {
    if (!list) {
      return;
    }
    const rect = editor.getBoundingClientRect();
    const cs = getComputedStyle(editor);
    const lineHeight = Number.parseFloat(cs.lineHeight) || 20;
    const paddingTop = Number.parseFloat(cs.paddingTop) || 0;
    const before = editor.value.substring(0, editor.selectionStart);
    const linesBefore = (before.match(/\n/g) || []).length;
    const yOffset =
      paddingTop + (linesBefore + 1) * lineHeight - editor.scrollTop;
    list.style.top = `${rect.top + yOffset}px`;
    list.style.left = `${rect.left}px`;
  };
  document.querySelectorAll(".markdown-editor").forEach((editor) => {
    const mentionRegex = /(?:^|\s)@(\S+)$/;
    const mentionAutoComplete = new autoComplete({
      selector: () => editor,
      wrapper: false,
      data: {
        keys: ["full_name"],
        src: async (query) => {
          let url = `/api/users/?username=${encodeURIComponent(query)}&is_active=1`;
          const unitId = editor.closest("#comment-form")?.dataset.unitId;
          if (unitId) {
            url += `&unit=${encodeURIComponent(unitId)}`;
          } else if (document.body.dataset.contributorSearchQuery) {
            url += `&q=${encodeURIComponent(document.body.dataset.contributorSearchQuery)}`;
          }
          const response = await fetch(url);
          const data = await response.json();
          return data.results.map((user) => ({
            username: user.username,
            full_name: `${user.full_name} (${user.username})`,
          }));
        },
      },
      query: (val) => {
        const before = val.substring(0, editor.selectionStart);
        const match = before.match(mentionRegex);
        return match ? match[1] : "";
      },
      trigger: (query) => query.length >= 2,
      submit: true,
      resultsList: {
        class: "autoComplete dropdown-menu shadow mention-dropdown",
      },
      resultItem: {
        class: "autoComplete_result",
        element: (item, data) => {
          item.textContent = "";
          const child = document.createElement("a");
          child.textContent = data.value.full_name;
          child.classList.add("dropdown-item");
          item.appendChild(child);
        },
        selected: "autoComplete_selected",
        highlight: false,
      },
      events: {
        input: {
          open: () => positionMentionDropdown(editor, mentionAutoComplete.list),
          results: () =>
            positionMentionDropdown(editor, mentionAutoComplete.list),
          selection(event) {
            const username = event.detail.selection.value.username;
            const caret = editor.selectionStart;
            const before = editor.value.substring(0, caret);
            const after = editor.value.substring(caret);
            const match = before.match(/@\S*$/);
            if (!match) {
              return;
            }
            const tokenStart = caret - match[0].length;
            editor.value = `${editor.value.substring(0, tokenStart)}@${username}${after}`;
            const newCaret = tokenStart + username.length + 1;
            editor.selectionStart = editor.selectionEnd = newCaret;
            editor.focus();
            editor.dispatchEvent(new Event("input", { bubbles: true }));
          },
        },
      },
    });

    editor.addEventListener(
      "keydown",
      (event) => {
        if (!mentionAutoComplete.isOpen) {
          return;
        }
        if (event.key === "Enter" && mentionAutoComplete.cursor >= 0) {
          event.preventDefault();
          return;
        }
        if (event.key !== "Escape") {
          return;
        }
        event.stopImmediatePropagation();
        event.preventDefault();
        editor.setAttribute("aria-expanded", "false");
        editor.setAttribute("aria-activedescendant", "");
        mentionAutoComplete.list?.setAttribute("hidden", "");
        mentionAutoComplete.isOpen = false;
      },
      true,
    );
  });

  /* forset fields adding */
  document.querySelectorAll(".add-multifield").forEach((addField) => {
    addField.addEventListener("click", (event) => {
      event.preventDefault();
      const updateElementIndex = (el, prefix, ndx) => {
        const idRegex = new RegExp(`(${prefix}-(\\d+|__prefix__))`);
        const replacement = `${prefix}-${ndx}`;
        if (el.htmlFor) {
          el.htmlFor = el.htmlFor.replace(idRegex, replacement);
        }
        if (el.id) {
          el.id = el.id.replace(idRegex, replacement);
        }
        if (el.name) {
          el.name = el.name.replace(idRegex, replacement);
        }
      };
      const form = addField.closest("form");
      const prefix = addField.dataset.prefix;
      const blank = form.querySelector(".multiFieldEmpty");
      const row = blank.cloneNode(true);
      const totalForms = document.getElementById(`id_${prefix}-TOTAL_FORMS`);
      row.classList.remove("multiFieldEmpty");
      row.hidden = false;
      row.classList.add("multiField");
      row.querySelectorAll("*").forEach((el) => {
        updateElementIndex(el, prefix, totalForms.value);
      });

      blank.parentNode.insertBefore(row, blank);
      totalForms.value = Number.parseInt(totalForms.value, 10) + 1;
    });
  });

  /* Textarea highlighting */
  Prism.languages.none = {};
  const icuXml = Prism.util.clone(Prism.languages["icu-message-format"]);
  icuXml.tag = Prism.util.clone(Prism.languages.markup.tag);
  icuXml.tag.pattern = /<\/?[a-z][^\s{}#'<>/,]*\s*\/?>/i;
  icuXml.entity = Prism.util.clone(Prism.languages.markup.entity);
  icuXml.string.pattern = /'[{}:=,<](?:[^']|'')*'(?!')/;
  Prism.languages["icu-message-format-xml"] = icuXml;
  initHighlight(document);

  document
    .querySelectorAll(".replace-preview input[type='checkbox']")
    .forEach((checkbox) => {
      checkbox.addEventListener("change", function () {
        this.closest("tr").classList.toggle("warning", this.checked);
      });
    });

  /* Suggestion rejection */
  document.addEventListener("keydown", (event) => {
    if (event.key !== "Enter" || event.isComposing) {
      return;
    }
    const input = event.target.closest?.(".rejection-reason");
    if (!input) {
      return;
    }
    event.preventDefault();
    input.form.requestSubmit(input.form.elements.namedItem("delete"));
  });

  /* Notifications removal */
  document
    .querySelectorAll(".nav-pills > li > button.btn-close")
    .forEach((button) => {
      button.addEventListener("click", (_e) => {
        const link = button.parentElement.querySelector("a[data-bs-target]");
        document
          .querySelectorAll(`${link.getAttribute("data-bs-target")} select`)
          .forEach((select) => {
            select.remove();
          });
        //      document.getElementById(link.getAttribute("href").substring(1)).remove();
        /* Activate watched tab */
        const watched = document.querySelector(
          'a[data-bs-target="#notifications__1"]',
        );
        bootstrap.Tab.getOrCreateInstance(watched).show();
        link.parentElement.remove();
        watched.focus();
        addAlert(
          gettext(
            "Notification settings removed, please do not forget to save the changes.",
          ),
          "info",
          3000,
        );
      });
    });

  /* User autocomplete */
  document
    .querySelectorAll(".user-autocomplete")
    .forEach((autoCompleteInput) => {
      const autoCompleteJs = new autoComplete({
        selector: () => {
          return autoCompleteInput;
        },
        debounce: 300,
        resultsList: {
          class: "autoComplete dropdown-menu",
        },
        resultItem: {
          class: "autoComplete_result",
          element: (item, data) => {
            item.textContent = "";
            const child = document.createElement("a");
            child.textContent = data.value.full_name;
            item.appendChild(child);
          },
          selected: "autoComplete_selected",
        },
        data: {
          keys: ["username"],
          src: async (query) => {
            try {
              // Fetch Data from external Source
              let url = `/api/users/?username=${encodeURIComponent(query)}`;
              const scope = autoCompleteInput.dataset.contributorAutocomplete
                ? document.body.dataset.contributorSearchQuery
                : document.body.dataset.userSearchQuery;
              if (scope) {
                url += `&q=${encodeURIComponent(scope)}`;
              }
              const source = await fetch(url);
              // Data should be an array of `Objects` or `Strings`
              const data = await source.json();
              return data.results.map((user) => {
                return {
                  username: user.username,
                  full_name: `${user.full_name} (${user.username})`,
                };
              });
            } catch (error) {
              return error;
            }
          },
        },
        events: {
          input: {
            focus() {
              if (autoCompleteInput.value.length > 0) {
                autoCompleteJs.start();
              }
            },
            selection(event) {
              const feedback = event.detail;
              autoCompleteInput.blur();
              const selection =
                feedback.selection.value[feedback.selection.key];
              autoCompleteInput.value = selection;
              const selected = autoCompleteInput
                .closest(".modal, form")
                ?.querySelector('input[name="user_selected"]');
              if (selected) {
                selected.value = "1";
              }
            },
          },
        },
      });
      autoCompleteInput.addEventListener("input", () => {
        const selected = autoCompleteInput
          .closest(".modal, form")
          ?.querySelector('input[name="user_selected"]');
        if (selected) {
          selected.value = "";
        }
      });
    });

  /* Site-wide search */
  const siteSearch = new autoComplete({
    /*name: "sitewide-search",*/
    selector: "#sitewide-search",
    debounce: 300,
    resultsList: {
      class: "autoComplete dropdown-menu shadow",
    },
    resultItem: {
      class: "autoComplete_result",
      element: (item, data) => {
        item.textContent = "";
        const child = document.createElement("a");
        child.setAttribute("href", data.value.url);
        child.textContent = `${data.value.name} `;
        child.classList.add("dropdown-item");
        const category = document.createElement("span");
        category.setAttribute("class", "badge");
        category.classList.add("text-bg-secondary");
        category.textContent = data.value.category;
        child.appendChild(category);
        item.appendChild(child);
      },
      selected: "autoComplete_selected",
    },
    data: {
      keys: ["name"],
      src: async (query) => {
        try {
          const source = await fetch(
            `/api/search/?q=${encodeURIComponent(query)}`,
          );
          const data = await source.json();
          return data;
        } catch (error) {
          return error;
        }
      },
    },
    events: {
      input: {
        focus() {
          if (siteSearch.input.value.length > 0) {
            siteSearch.start();
          }
        },
      },
    },
  });

  /* Workflow customization form */
  document.querySelectorAll("#id_workflow-enable").forEach((enableInput) => {
    const updateWorkflowVisibility = () => {
      const target = document.getElementById("workflow-enable-target");
      const hint = document.getElementById("workflow-enable-hint");
      if (target !== null) {
        target.style.display = enableInput.checked ? "" : "none";
      }
      if (hint !== null) {
        hint.style.display = enableInput.checked ? "none" : "";
      }
    };
    enableInput.addEventListener("change", updateWorkflowVisibility);
    updateWorkflowVisibility();
  });

  /* Move current translation into the view */
  document
    .querySelectorAll('a[data-bs-toggle="tab"][data-bs-target="#nearby"]')
    .forEach((tab) => {
      tab.addEventListener("shown.bs.tab", (_e) => {
        document.querySelector("#nearby .current_translation")?.scrollIntoView({
          block: "nearest",
          inline: "nearest",
          behavior: "smooth",
        });
      });
    });

  document.querySelectorAll("[data-visibility]").forEach((toggle) => {
    toggle.addEventListener("click", (_event) => {
      document
        .querySelectorAll(toggle.getAttribute("data-visibility"))
        .forEach((element) => {
          element.classList.toggle("visible");
        });
    });
  });

  /* Date range picker for period inputs */
  document
    .querySelectorAll("input[name='period']:not([type='hidden'])")
    .forEach((input) => {
      new DateRangePicker(input);
    });

  /* Singular or plural new unit switcher */
  const setContextValue = (toSelector, fromSelector) => {
    const to = document.querySelector(`${toSelector} input[name='context']`);
    const from = document.querySelector(
      `${fromSelector} input[name='context']`,
    );
    if (to !== null && from !== null) {
      to.value = from.value;
    }
  };
  document
    .querySelectorAll("input[name='new-unit-form-type']")
    .forEach((typeInput) => {
      typeInput.addEventListener("change", function () {
        const refreshInput = (el, value) => {
          el.value = value;
          el.dispatchEvent(new CustomEvent("input"));
        };
        const transferTextareaInputs = (fromId, toId) => {
          document
            .querySelectorAll(`${toId} textarea`)
            .forEach((toTextArea) => {
              document
                .querySelectorAll(`${fromId} textarea`)
                .forEach((fromTextArea) => {
                  if (fromTextArea.name === toTextArea.name) {
                    refreshInput(toTextArea, fromTextArea.value);
                  }
                });
            });
        };
        const selected = this.value;
        if (selected !== "singular" && selected !== "plural") {
          return;
        }
        const previous = selected === "singular" ? "plural" : "singular";
        document
          .querySelectorAll("input[name='new-unit-form-type']")
          .forEach((input) => {
            input.removeAttribute("checked");
          });
        const selectedInput = document.getElementById(`show-${selected}`);
        if (selectedInput !== null) {
          selectedInput.checked = true;
        }
        setContextValue(`#new-${selected}`, `#new-${previous}`);
        transferTextareaInputs(`#new-${previous}`, `#new-${selected}`);
        const previousForm = document.getElementById(`new-${previous}`);
        if (previousForm !== null) {
          previousForm.hidden = true;
        }
        const selectedForm = document.getElementById(`new-${selected}`);
        if (selectedForm !== null) {
          selectedForm.hidden = false;
        }
      });
    });

  /* Clarify browser verification failures using the page's translated guidance. */
  document.addEventListener("otp_webauthn.verification_failed", (event) => {
    if (
      event.target.id !== "passkey-verification-button" ||
      event.detail?.fromAutofill ||
      event.detail?.error?.name !== "NotAllowedError"
    ) {
      return;
    }
    const status = document.getElementById(
      "passkey-verification-status-message",
    );
    if (status?.dataset.notAllowedMessage) {
      status.textContent = status.dataset.notAllowedMessage;
    }
  });

  /* WebAuthn registration completion */
  document.addEventListener("otp_webauthn.register_complete", (event) => {
    const id = event.detail.id;
    const deviceInput = document.querySelector(
      "input[name=passkey-device-name]",
    );
    const _csrfToken = document.querySelector(
      "input[name=csrfmiddlewaretoken]",
    );

    const action = deviceInput.getAttribute("data-href").replace("000000", id);

    const form = document.getElementById("link-post");

    form.setAttribute("action", action);
    const elm = document.createElement("input");
    elm.setAttribute("type", "hidden");
    elm.setAttribute("name", "name");
    elm.setAttribute("value", deviceInput.value);
    form.appendChild(elm);
    form.submit();
  });

  /* Allow styling of auth icons that we ship */
  document.querySelectorAll(".auth-image").forEach((el) => {
    const src = el.getAttribute("src");
    if (src !== null) {
      const filename = src.split("/").pop().split(/[?#]/)[0];
      const iconName = filename.replace(/(?:\.[a-f0-9]+)?\.svg$/, "");
      if (
        [
          "password",
          "email",
          "twitter",
          "x",
          "github",
          "opensuse",
          "stackoverflow",
        ].includes(iconName)
      ) {
        el.classList.add("auth-image-filter");
      }
    }
  });

  /* Warn users that they do not want to use developer console in most cases */
  console.log(
    "%c%s",
    "color: red; font-weight: bold; font-size: 50px; font-family: sans-serif; -webkit-text-stroke: 1px black;",
    pgettext("Alert to user when opening browser developer console", "Stop!"),
  );
  console.log(
    "%c%s",
    "font-size: 20px; font-family: sans-serif",
    gettext(
      "This is a browser feature intended for developers. If someone told you to copy-paste something here, they are likely trying to compromise your Weblate account.",
    ),
  );
  console.log(
    "%c%s",
    "font-size: 20px; font-family: sans-serif",
    gettext("See https://en.wikipedia.org/wiki/Self-XSS for more information."),
  );

  /* Display only the scoped parameters matching the selected value in Component
     forms: file format parameters follow the file format select, version
     control parameters follow the VCS one. */
  const form_auto_ids = ["id", "id_scratchcreate"];
  const scoped_param_groups = [
    {
      selector: "file_format",
      field: "file_format_params",
      paramClass: "file-format-param",
      scopeAttribute: "fileformats",
    },
    {
      selector: "vcs",
      field: "vcs_params",
      paramClass: "vcs-param",
      scopeAttribute: "vcses",
    },
  ];

  function displayRelevantScopedParams(group, form, selectedScope) {
    if (form === null) {
      return;
    }
    const fieldIds = form_auto_ids.map((id) => `#div_${id}_${group.field}`);
    let displayFieldLabel = false;
    if (selectedScope) {
      form.querySelectorAll(`.${group.paramClass}`).forEach((param) => {
        const scopes = param
          .querySelector(`.${group.paramClass}-field`)
          ?.getAttribute(group.scopeAttribute)
          ?.split(" ");
        if (
          scopes &&
          (scopes.includes(selectedScope) || scopes.includes("*"))
        ) {
          show(param);
          displayFieldLabel = true;
        } else {
          hide(param);
        }
      });
    }
    // hide the whole field when no parameter applies to the selected scope
    fieldIds.forEach((fieldId) => {
      const field = form.querySelector(fieldId);
      if (displayFieldLabel) {
        show(field);
      } else {
        hide(field);
      }
    });
  }

  scoped_param_groups.forEach((group) => {
    form_auto_ids.forEach((id) => {
      const field = document.querySelector(`#${id}_${group.selector}`);
      if (field === null) {
        return;
      }
      const scopedForm = field.closest("form");
      displayRelevantScopedParams(group, scopedForm, field.value);

      field.addEventListener("change", function () {
        displayRelevantScopedParams(group, scopedForm, this.value);
      });
    });
  });

  document.querySelector("#string-add")?.addEventListener("click", (_e) => {
    const tab = document.querySelector("[data-bs-target='#new'");
    bootstrap.Tab.getOrCreateInstance(tab).show();
    tab.closest(".dropdown-menu").classList.remove("show");
  });

  /* Datetime formatting */
  const dateFormatter = new Intl.DateTimeFormat(document.documentElement.lang, {
    timeStyle: "medium",
    dateStyle: "short",
  });
  document.querySelectorAll(".naturaltime").forEach((timespan) => {
    const timestamp = Date.parse(timespan.getAttribute("data-datetime"));
    const difference = (Date.now() - timestamp) / 1000;
    let value = "";
    if (Math.abs(difference) < 2) {
      value = gettext("just now");
    } else if (difference > 0) {
      if (difference < 60) {
        const seconds = Math.floor(difference);
        value = interpolate(
          ngettext("%s second ago", "%s seconds ago", seconds),
          [seconds],
        );
      } else if (difference < 60 * 60) {
        const minutes = Math.floor(difference / 60);
        if (minutes === 1) {
          value = gettext("a minute ago");
        } else {
          value = interpolate(
            ngettext("%s minute ago", "%s minutes ago", minutes),
            [minutes],
          );
        }
      } else if (difference < 60 * 60 * 24) {
        const hours = Math.floor(difference / (60 * 60));
        if (hours === 1) {
          value = gettext("an hour ago");
        } else {
          value = interpolate(ngettext("%s hour ago", "%s hours ago", hours), [
            hours,
          ]);
        }
      }
    }
    if (value === "") {
      value = dateFormatter.format(new Date(timestamp));
    }
    timespan.textContent = value;
  });

  /* Filter category select options based on selected project for component links */
  document.querySelectorAll("[data-link-category-select]").forEach((source) => {
    const target = document.querySelector(source.dataset.linkCategorySelect);
    if (target === null) {
      return;
    }

    let categoriesMap;
    try {
      categoriesMap = JSON.parse(
        source.getAttribute("data-link-category-map") || "{}",
      );
    } catch (e) {
      console.error("Could not parse link category map", e);
      return;
    }

    const firstOption = target.querySelector("option");
    const emptyLabel = firstOption?.textContent || "---------";

    const updateTarget = () => {
      const key = source.value;
      target.replaceChildren();
      const emptyOption = document.createElement("option");
      emptyOption.value = "";
      emptyOption.textContent = emptyLabel;
      target.appendChild(emptyOption);
      const items = categoriesMap[key] || [];
      for (const item of items) {
        const option = document.createElement("option");
        option.value = item.id;
        option.textContent = item.name;
        target.appendChild(option);
      }
    };
    source.addEventListener("change", updateTarget);

    // Filter initial state
    updateTarget();
  });
});
