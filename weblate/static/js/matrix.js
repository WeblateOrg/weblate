// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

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
