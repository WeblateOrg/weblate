// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

for (const toggle of document.querySelectorAll(
  "[data-workspace-name-toggle]",
)) {
  const name = toggle.form.querySelector("[data-workspace-name]");
  const updateNameInput = () => {
    name.disabled = toggle.checked;
  };
  toggle.addEventListener("change", updateNameInput);
  updateNameInput();
}
