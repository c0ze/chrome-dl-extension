// Tag bar inside the inline player: shows known vtag tags as toggleable chips
// and lets the user add new comma-separated tags without leaving the player.

export function createPlayerTags(doc, { onToggle, onAdd }) {
  const container = doc.createElement("div");
  container.className = "player-tags hidden";

  const list = doc.createElement("div");
  list.className = "player-tag-list";

  const form = doc.createElement("form");
  form.className = "player-tag-form";

  const input = doc.createElement("input");
  input.type = "text";
  input.className = "player-tag-input";
  input.placeholder = "Add tag…";
  input.autocomplete = "off";
  input.spellcheck = false;
  input.setAttribute("aria-label", "Add tag");

  const addButton = doc.createElement("button");
  addButton.type = "submit";
  addButton.className = "download-action-button button-muted-small";
  addButton.textContent = "+ Tag";
  addButton.title = "Add one or more comma-separated tags";

  form.append(input, addButton);
  form.addEventListener("submit", (event) => {
    event.preventDefault();
    const values = input.value
      .split(",")
      .map((part) => part.trim())
      .filter(Boolean);
    if (!values.length) {
      input.focus();
      return;
    }
    onAdd(values);
  });

  container.append(list, form);

  function render({ visible, tags = [], known = [], disabled = false }) {
    container.classList.toggle("hidden", !visible);
    if (!visible) {
      return;
    }
    const active = new Set(tags);
    const ordered = [...new Set([...known, ...tags])];
    list.textContent = "";
    for (const tag of ordered) {
      const chip = doc.createElement("button");
      chip.type = "button";
      chip.className = active.has(tag) ? "player-tag-chip active" : "player-tag-chip";
      chip.textContent = tag;
      chip.dataset.tag = tag;
      chip.disabled = disabled;
      chip.setAttribute("aria-pressed", String(active.has(tag)));
      chip.title = active.has(tag) ? `Remove tag "${tag}"` : `Add tag "${tag}"`;
      chip.addEventListener("click", () => onToggle(tag));
      list.append(chip);
    }
    input.disabled = disabled;
    addButton.disabled = disabled;
  }

  function clearInput() {
    input.value = "";
  }

  function reset() {
    container.classList.add("hidden");
    list.textContent = "";
    input.value = "";
  }

  return { element: container, render, clearInput, reset };
}
