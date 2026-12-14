document.querySelector("#print").addEventListener("click", async () => {
  // Wait for the actual barcode image before opening a print dialog.
  const barcode = document.querySelector(".label-paper img");
  try {
    await barcode.decode();
    window.print();
  } catch {
    document.querySelector(".small-note").textContent = "The barcode image did not load. Reload before printing.";
  }
});
