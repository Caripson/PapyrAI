const button = document.querySelector(".copy-button");
const commands = document.querySelector("#quick-start-commands");
const status = document.querySelector("#copy-status");

if (navigator.clipboard?.writeText) {
  let resetLabel;
  button.hidden = false;

  button.addEventListener("click", async () => {
    window.clearTimeout(resetLabel);
    status.textContent = "";

    try {
      await navigator.clipboard.writeText(commands.textContent);
      button.textContent = "Copied";
      status.textContent = "Commands copied to clipboard.";
    } catch {
      const selection = window.getSelection();
      const range = document.createRange();
      range.selectNodeContents(commands);
      selection.removeAllRanges();
      selection.addRange(range);
      commands.parentElement.focus();
      button.textContent = "Copy";
      status.textContent = "Commands selected. Use your keyboard to copy them.";
    }

    resetLabel = window.setTimeout(() => {
      button.textContent = "Copy";
    }, 2500);
  });
}
