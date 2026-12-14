# InventoryIQ v2

I started with a Discord bot for checking sneaker prices. Typing a command was easy enough. Typing one for every box in a stack got old pretty quickly.

So I built a standalone app I could use with my phone in one hand and a shoebox in the other.

![Scan a Yeezy Boost 350 V2 Zebra box, check the photo and size, then start a purchase.](assets/demos/intake.gif)

*The shoes and stores are real. The purchases and sales are fictional, and the camera feed is simulated.*

## Which pair did I sell?

Six pairs of the same shoe can have six different costs. Each gets its own ID, so I can go from a style search to the exact pair, what I paid, and the receipt it came from.

![Find six Balenciaga Triple S pairs alongside a Champion hoodie and check the cost of the size 11 pair.](assets/demos/inventory.gif)

## What’s a size 10 going for?

I want to know how many sold, what they averaged, and what the last pair sold for. One tap shows me how that’s changed month to month.

![An adidas Samba OG price check with recent sales and monthly averages.](assets/demos/research.gif)

## Back when it lived in Discord

The scraper watched for new products and sent a message when it found something. I kept that part. The results now live in the Research tab.

![The original catalogue scraper sending a product alert to Discord.](docs/scraper-demo.gif)

## Try a scan

From the project folder, run these commands in a fresh Python 3.13 environment.

```sh
python -m pip install -r requirements-dev.txt
python demo.py
```

Open `localhost:8765` and choose **Enter barcode manually**. Paste `2000000000015` and tap **Review**. The terminal prints three more codes to try.

The local preview uses a small sample catalog. You don’t need an account or API keys. The inventory and market demos above use separate test data.

<details>
<summary><strong>How it’s built</strong></summary>

```mermaid
flowchart TD
    App["Phone or desktop"] --> API["Flask API"]
    API --> Inventory["Inventory services"]
    Workers["Background workers"] --> Inventory
    Inventory --> DB[("SQLite or PostgreSQL")]
    Inventory -->|Sync| Sheets["Google Sheets"]
    Sheets -->|Review edits by inventory ID| Inventory
    classDef core fill:#103c32,color:#fffef4,stroke:#74ad96
    class Inventory core
```

The phone and desktop views share a Flask API. JavaScript handles the camera and purchase forms. Background workers run catalogue scans and sync orders while you keep using the app.

- **Inventory** lives in SQLite locally or PostgreSQL in production. Sheet edits go through a review step that matches each row by inventory ID.
- **Pricing** uses decimal arithmetic for fees and minimum payouts. Shadow mode lets me see what the repricer would change without touching a listing.
- **Fulfillment** covers receiving, packing, and tracking shipments. Each carton keeps a record of the units inside.

Retail hosts under `example.test` are placeholders. Keep credentials and exports outside version control.

</details>

<details>
<summary><strong>Tests and benchmarks</strong></summary>

Run the suites with Python and Node.js. PostgreSQL integration tests need a disposable local database.

```sh
python -m pytest -q tests -p no:cacheprovider --basetemp=tmp/codex-pytest
node --test mobile_app/tests/*.test.mjs
python -m scripts.benchmark_inventory --repeats 3
```

On a synthetic run with 1,000 unchanged items, daily sync went from **1.09 seconds to 92 milliseconds**. The biggest win was skipping 1,000 unnecessary database writes. I wrote up the changes, including one case that got slower, in `PERFORMANCE_RESULTS.txt`.

</details>
