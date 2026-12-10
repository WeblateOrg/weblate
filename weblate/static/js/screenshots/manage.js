// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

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

onReady(() => {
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
});
