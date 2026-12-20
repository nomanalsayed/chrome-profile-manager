// Turns an exported cookie into the argument for chrome.cookies.set().
function toSetDetails(c) {
  const host = c.domain.replace(/^\./, "");
  const details = {
    url: `${c.secure ? "https" : "http"}://${host}${c.path}`,
    name: c.name,
    value: c.value,
    path: c.path,
    secure: c.secure,
    httpOnly: c.httpOnly,
  };
  // Host-only cookies must omit `domain`, or they become visible to subdomains.
  if (c.domain.startsWith(".")) details.domain = c.domain;
  if (c.sameSite && (c.sameSite !== "no_restriction" || c.secure)) details.sameSite = c.sameSite;
  if (c.expirationDate) details.expirationDate = c.expirationDate;
  if (c.partitionKey) details.partitionKey = c.partitionKey;
  return details;
}
