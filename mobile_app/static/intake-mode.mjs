// Labels for the purchase intake in each scope. The isolated preview keeps its
// purchase wording; the signed-in business app says plainly that confirmation
// writes inventory records and updates the Google Sheet.
const TEXT = {
  local_test: {
    intro: "",
    checking: "Checking for duplicates…",
    ready: "Check the details, then save.",
    confirmButton: "Save extra pairs",
    confirmNote: "Saves to test inventory.",
    noDuplicates: "No duplicates found.",
    savedNote: "",
    scanIntro: "",
    scanFooter: "",
  },
  business: {
    intro: "",
    checking: "Checking inventory and the Sheet for duplicates…",
    ready: "Check whether these are extra pairs.",
    confirmButton: "Save extra pairs",
    confirmNote: "Saves to inventory and the Google Sheet.",
    noDuplicates: "No duplicates found.",
    savedNote: "",
    scanIntro: "",
    scanFooter: "",
  },
};

export function intakeText(mode) {
  return TEXT[mode === "business" ? "business" : "local_test"];
}

export function applyIntakeLabels(document, mode) {
  const text = intakeText(mode);
  const set = (selector, value) => { const node = document.querySelector(selector); if (node) node.textContent = value; };
  set("#intake-intro", text.intro);
  set("#confirm-purchase", text.confirmButton);
  set("#confirm-note", text.confirmNote);
  set("#saved-note", text.savedNote);
  // Receipt references are not enabled for live intake yet (the server refuses
  // a nonblank one); the app keeps the field.
  const reference = document.querySelector("#receipt-reference-label");
  if (reference) reference.hidden = mode === "business";
  return text;
}

export function applyScannerLabels(document, mode) {
  const text = intakeText(mode);
  const set = (selector, value) => { const node = document.querySelector(selector); if (node) node.textContent = value; };
  set("#scan-intro", text.scanIntro);
  set("#scan-footer-note", text.scanFooter);
  return text;
}

// The scanner page asks which intake this server offers; any failure keeps
// the default wording and never blocks scanning or market checks.
export async function bootScannerMode({ document, fetch: send }) {
  try {
    const response = await send("/api/intake/config", { credentials: "same-origin", cache: "no-store", headers: { "X-Scan-Request": "1" } });
    if (!response.ok) return null;
    const body = await response.json();
    if (body?.mode !== "business" || body.enabled !== true) return null;
    applyScannerLabels(document, "business");
    return "business";
  } catch { return null; }
}

if (typeof document !== "undefined" && document.querySelector("#scan-intro")) {
  void bootScannerMode({ document, fetch });
}
