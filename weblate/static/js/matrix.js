// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

const MATRIX_RETRY_DELAY = 3000;
let matrixRetryAt = 0;

function loadMatrix() {
  const loadingNext = document.getElementById("loading-next");
  const loader = document.getElementById("matrix-load");
  const offset = Number.parseInt(loader.dataset.offset, 10);

  if (
    Date.now() < matrixRetryAt ||
    document.getElementById("last-section") !== null ||
    loadingNext === null ||
    getComputedStyle(loadingNext).display !== "none"
  ) {
    return;
  }
  show(loadingNext);

  fetch(`${loader.getAttribute("href")}&offset=${offset}`, {
    headers: { "X-Requested-With": "XMLHttpRequest" },
  })
    .then((response) => {
      if (response.redirected) {
        throw new Error(gettext("Please sign in again."));
      }
      if (!response.ok) {
        throw new Error(`${response.statusText} (${response.status})`);
      }
      return response.text();
    })
    .then((data) => {
      hide(loadingNext);
      document
        .querySelector(".matrix tbody")
        ?.insertAdjacentHTML("beforeend", data);
      loader.dataset.offset = 20 + offset;
    })
    .catch((error) => {
      hide(loadingNext);
      matrixRetryAt = Date.now() + MATRIX_RETRY_DELAY;
      addAlert(`${gettext("Error while loading page:")} ${error.message}`);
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

document.addEventListener("DOMContentLoaded", () => {
  adjustColspan();
  window.addEventListener("resize", adjustColspan);
  document.addEventListener("shown.bs.tab", adjustColspan);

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
});
