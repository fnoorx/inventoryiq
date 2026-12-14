"""Copy the fixed Seller View function into a loadable local extension folder."""

from pathlib import Path
import shutil


ROOT = Path(__file__).resolve().parents[1]
SOURCE = ROOT / "mobile_app" / "chrome_extension"
SHARED_QUERY = ROOT / "mobile_app" / "stockx-market-browser.js"
OUTPUT = ROOT / "tmp" / "codex-stockx-extension"


def build(output=OUTPUT):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=True)
    for name in ("manifest.json", "background.js", "runner.html", "runner.js"):
        shutil.copyfile(SOURCE / name, output / name)
    shutil.copyfile(SHARED_QUERY, output / SHARED_QUERY.name)
    return output


if __name__ == "__main__":
    print("Unpacked extension prepared at " + str(build()))
