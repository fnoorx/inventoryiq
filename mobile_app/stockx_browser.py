"""Local preview transport using an app-owned Orca tab, without exporting cookies.

This is not an AWS hosting dependency. Business mode and the standalone scanner
do not enable it. The browser's existing site session stays inside that browser.
"""

import base64
import json
import os
from pathlib import Path
import shutil
import subprocess
from urllib.parse import urlsplit

from services.stockx_market_history import MarketHistoryError, _identifier


ROOT = Path(__file__).resolve().parent.parent
SCRIPT = Path(__file__).with_name("stockx-market-browser.js")


def market_expression(product_id, variant_id, *, deadline_ms=None):
    """Run the same fixed market function in every supported browser transport."""
    input_value = {"product_id": product_id, "variant_id": variant_id}
    if deadline_ms is not None:
        input_value["deadline_ms"] = deadline_ms
    return "(" + SCRIPT.read_text(encoding="utf-8") + ")(" + json.dumps(input_value) + ")"


def product_page_url(value):
    import re
    try:
        url = urlsplit(value)
        if (url.scheme != "https" or url.netloc != "stockx.com" or url.query or url.fragment
                or not re.fullmatch(r"/[a-z0-9][a-z0-9-]{1,200}", url.path)
                or url.path in {"/search", "/login", "/settings"}):
            raise ValueError
    except (TypeError, ValueError, AttributeError):
        raise MarketHistoryError("A direct matched StockX product page is required.") from None
    return value


class OrcaStockxBrowser:
    def __init__(self, *, command=None, run=subprocess.run):
        # Resolve the same executable selection as the Orca CLI skill. No
        # fallback to another Orca build if the chosen executable fails.
        name = command or os.environ.get("ORCA_CLI_COMMAND") or (
            "orca-dev" if os.environ.get("ORCA_DEV_REPO_ROOT") else "orca")
        self.command = shutil.which(name) or name
        self.run = run
        self.page_id = None
        self.page_url = None

    def _call(self, *arguments, timeout=12):
        try:
            result = self.run([self.command, *arguments, "--json"], cwd=ROOT, capture_output=True,
                              text=True, encoding="utf-8", timeout=timeout,
                              creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            if len(result.stdout) > 2200000:
                raise ValueError
            payload = json.loads(result.stdout)
            if result.returncode or payload.get("ok") is not True:
                raise ValueError
            return payload["result"]
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            raise MarketHistoryError("The local Orca browser could not read StockX. Keep Orca open and retry.") from None

    def _eval(self, expression, *, timeout=12):
        # Base64 passes trusted code through Windows argv intact. User/page text
        # is never interpolated as executable code or sent through a shell.
        encoded = base64.b64encode(expression.encode("utf-8")).decode("ascii")
        return self._call("eval", "--page", self.page_id, "--expression", f"eval(atob('{encoded}'))", timeout=timeout)["result"]

    def read(self, product, scope):
        product_id = _identifier(product.get("product_id"))
        variant_id = _identifier(product.get("variant_id")) if scope == "size" else None
        if scope not in {"product", "size"}:
            raise MarketHistoryError("Choose product or size market data.")
        url = product_page_url(product.get("stockx_url"))
        if self.page_id is not None:
            tabs = self._call("tab", "list").get("tabs")
            if not isinstance(tabs, list):
                raise MarketHistoryError("The local Orca browser could not confirm its StockX tab. Retry shortly.")
            if not any(isinstance(tab, dict) and tab.get("browserPageId") == self.page_id for tab in tabs):
                self.page_id = self.page_url = None
        if self.page_id is None:
            self.page_id = self._call("tab", "create", "--url", url)["browserPageId"]
            self.page_url = url
        elif self.page_url != url:
            self._call("goto", "--page", self.page_id, "--url", url)
            self.page_url = url
        # Wait for the normal product markup, rather than attempting to solve
        # challenges or navigate login/checkout pages.
        self._call("wait", "--page", self.page_id, "--fn",
                   "Array.from(document.scripts).some(s=>s.type==='application/ld+json')", "--timeout", "12000", timeout=15)
        expression = market_expression(product_id, variant_id)
        try:
            return json.loads(self._eval(expression, timeout=32))
        except (ValueError, TypeError, KeyError):
            raise MarketHistoryError("StockX returned an unreadable seller-market response.") from None

    def close(self):
        # Only close the tab this adapter created, never a user's existing tab.
        if self.page_id is not None:
            self._call("tab", "close", "--page", self.page_id)
            self.page_id = self.page_url = None
