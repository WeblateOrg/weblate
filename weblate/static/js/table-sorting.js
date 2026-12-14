// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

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

document.addEventListener("DOMContentLoaded", () => {
  /* Table sorting */
  loadTableSorting();
});
