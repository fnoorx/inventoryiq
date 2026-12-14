const button = document.querySelector("#sign-out");
const status = document.querySelector("#sign-out-status");

button.addEventListener("click", async () => {
  button.disabled = true;
  status.hidden = true;
  try {
    const response = await fetch("/logout", {
      method: "POST", credentials: "same-origin", headers: { "X-Scan-Request": "1" },
    });
    if (!response.ok || (await response.json())?.signed_out !== true) {
      throw new Error("Sign-out failed.");
    }
    location.assign("/signed-out");
  } catch {
    status.textContent = "Couldn't sign out. Try again.";
    status.hidden = false;
    button.disabled = false;
  }
});
