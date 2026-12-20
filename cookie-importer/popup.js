const box = document.getElementById("json");
const button = document.getElementById("import");
const status = document.getElementById("status");

function parseExport(text) {
  let data;
  try {
    data = JSON.parse(text.trim());
  } catch {
    throw new Error("That isn't complete JSON. Copy the cookies again and paste.");
  }
  if (data?.format !== "chrome-profile-cookies" || !Array.isArray(data.cookies)) {
    throw new Error("That JSON isn't a cookie export from Chrome Profile Manager.");
  }
  return data;
}

button.addEventListener("click", async () => {
  button.disabled = true;
  try {
    const { cookies } = parseExport(box.value);
    let done = 0;
    const failed = [];
    for (const cookie of cookies) {
      try {
        if (!(await chrome.cookies.set(toSetDetails(cookie)))) throw new Error("rejected");
        done++;
      } catch {
        failed.push(cookie.domain);
      }
      status.textContent = `Importing… ${done + failed.length} of ${cookies.length}`;
    }
    status.textContent = `Imported ${done} of ${cookies.length} cookies. Reload any open sites.`;
    if (failed.length) status.textContent += `\nNot accepted: ${[...new Set(failed)].slice(0, 10).join(", ")}`;
    box.value = "";
  } catch (err) {
    status.textContent = err.message;
  }
  button.disabled = false;
});
