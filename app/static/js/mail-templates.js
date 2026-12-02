document.querySelectorAll("form:has(.mail-template-body)").forEach((form) => {
  const body = form.elements.body_template;
  const label = form.querySelector("[data-button-label]");
  const target = form.querySelector("[data-button-target]");

  function insertLine(line) {
    const start = body.selectionStart;
    const end = body.selectionEnd;
    const before = start && body.value[start - 1] !== "\n" ? "\n" : "";
    const after = body.value[end] === "\n" ? "" : "\n";
    body.setRangeText(before + line + after, start, end, "end");
    body.focus();
  }

  form.querySelector("[data-insert-logo]").addEventListener("click", () => insertLine("[[logo]]"));
  form.querySelector("[data-insert-button]").addEventListener("click", () => {
    if (!label.value.trim() || /[|\]]/.test(label.value)) {
      label.setCustomValidity("Bitte einen Buttontext ohne | oder ] eingeben.");
      label.reportValidity();
      label.setCustomValidity("");
      return;
    }
    if (!target.value.trim() || /[|\]]/.test(target.value)) {
      target.setCustomValidity("Bitte ein Buttonziel ohne | oder ] eingeben.");
      target.reportValidity();
      target.setCustomValidity("");
      return;
    }
    insertLine("[[button|" + label.value.trim() + "|" + target.value.trim() + "]]");
    label.value = "";
    target.value = "";
  });
  form.addEventListener("submit", (event) => {
    if (event.submitter?.hasAttribute("data-preview")) {
      form.querySelector("iframe").hidden = false;
    }
  });
});
