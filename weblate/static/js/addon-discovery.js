// Copyright © Michal Čihař <michal@weblate.org>
//
// SPDX-License-Identifier: GPL-3.0-or-later

document.addEventListener("DOMContentLoaded", () => {
  const method = document.querySelector("#id_discovery_method");
  const exclusions = document.querySelector("#id_exclude");
  const form = method?.form;
  if (!form || !exclusions) {
    return;
  }
  const regexFields = [
    "match",
    "base_file_template",
    "new_base_template",
    "intermediate_template",
    "filemask_template",
    "language_regex",
  ];
  function updateMethod() {
    for (const name of [...regexFields, "include"]) {
      const input = form.elements.namedItem(name);
      const hidden = (method.value === "format") !== (name === "include");
      input.disabled = hidden;
      input.closest("#div_id_" + name).hidden = hidden;
    }
  }
  method.addEventListener("change", updateMethod);
  updateMethod();

  function addExclusions(value) {
    const lines = [...exclusions.value.split("\n"), ...value.split("\n")];
    exclusions.value = [...new Set(lines.filter(Boolean))].join("\n");
    exclusions.dispatchEvent(new Event("input", { bubbles: true }));
  }
  form.querySelectorAll("[data-exclude-path]").forEach((button) => {
    button.addEventListener("click", () => {
      const path = button.dataset.excludePath;
      addExclusions(path.replace(/[.*+?^$()|[\]\\]/g, "\\$&"));
      const confirm = form.elements.namedItem("confirm");
      if (confirm) {
        confirm.checked = false;
      }
      form.requestSubmit();
    });
  });

  const presetButtons = document.querySelectorAll(
    "[data-addon-discovery-preset]",
  );
  const presetData = document.querySelector("#addon-ui-presets");

  if (!presetButtons.length || !presetData) {
    return;
  }

  let presets;
  try {
    presets = JSON.parse(presetData.textContent);
  } catch (_error) {
    return;
  }

  const presetMap = new Map(presets.map((preset) => [preset.id, preset]));
  const presetExclusions = form.elements.namedItem("preset_exclusions");
  const fieldNames = [
    ...regexFields,
    "discovery_method",
    "include",
    "exclude",
    "file_format",
    "name_template",
  ];
  function flashChangedField(input) {
    input.classList.remove("flags-updated");
    void input.offsetWidth;
    input.classList.add("flags-updated");
    input.addEventListener(
      "animationend",
      (event) => {
        if (event.target !== input || event.animationName !== "flags-updated") {
          return;
        }
        input.classList.remove("flags-updated");
      },
      { once: true },
    );
  }

  function applyPreset(preset) {
    const values = { discovery_method: "regex", include: "", ...preset.values };
    if (presetExclusions.value || values.exclude) {
      // Only remove lines the previous preset added, including after a preview.
      const previous = new Set(presetExclusions.value.split(/\r?\n/));
      const manual = new Set(
        exclusions.value
          .split("\n")
          .filter((line) => line && !previous.has(line)),
      );
      const added = (values.exclude || "")
        .split("\n")
        .filter((line) => line && !manual.has(line));
      presetExclusions.value = added.join("\n");
      values.exclude = [...manual, ...added].join("\n");
    }
    fieldNames.forEach((name) => {
      const input = document.querySelector(`#id_${name}`);
      if (!input || !(name in values)) {
        return;
      }
      if (input.value === values[name]) {
        return;
      }
      input.value = values[name];
      input.dispatchEvent(new Event("input", { bubbles: true }));
      input.dispatchEvent(new Event("change", { bubbles: true }));
      flashChangedField(input);
    });
  }

  presetButtons.forEach((button) => {
    button.addEventListener("click", () => {
      const preset = presetMap.get(button.dataset.addonDiscoveryPreset);
      if (!preset) {
        return;
      }
      applyPreset(preset);
    });
  });
});
