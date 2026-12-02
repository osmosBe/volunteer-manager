(() => {
  const group = document.querySelector("[data-contact-selection]");
  if (!group) return;

  const boxes = Array.from(group.querySelectorAll('input[name="selected"]'));
  const count = group.querySelector("[data-selection-count]");
  function updateCount() {
    count.textContent = boxes.filter(box => box.checked).length + " von " + boxes.length + " ausgewählt";
  }
  function selectAll(checked) {
    for (const box of boxes) box.checked = checked;
    updateCount();
  }

  group.querySelector("[data-select-all]").addEventListener("click", () => selectAll(true));
  group.querySelector("[data-clear-all]").addEventListener("click", () => selectAll(false));
  group.addEventListener("change", updateCount);
  group.form.addEventListener("formdata", ({formData}) => {
    const ids = formData.getAll("selected");
    formData.delete("selected");
    formData.set("selected_ids", ids.join(","));
  });

  updateCount();
  group.querySelector("[data-selection-tools]").hidden = false;
})();
