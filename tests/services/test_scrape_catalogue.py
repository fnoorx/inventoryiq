from services import scrape_catalogue
import json
import pytest
from selenium.common.exceptions import NoSuchElementException, StaleElementReferenceException


class FakeElement:
    def __init__(self, text, span_texts=None):
        self.text = text
        self.span_texts = span_texts or []

    def find_elements(self, _by, _selector):
        return [FakeElement(text) for text in self.span_texts]

    def get_attribute(self, attribute):
        if attribute == "textContent":
            return self.text
        return ""


class FakeCard:
    def __init__(self, elements):
        self.elements = elements

    def find_elements(self, _by, _selector):
        return self.elements


def test_extract_price_ignores_non_money_text_and_returns_displayed_price():
    card = FakeCard([FakeElement("Men's 10"), FakeElement("CAD $129.99"), FakeElement("Add to bag")])

    assert scrape_catalogue.extract_price(card) == "CAD $129.99"


def test_extract_price_joins_split_currency_dollars_decimal_and_cents_spans():
    card = FakeCard([FakeElement("$24.40", span_texts=["$", "24", ".", "40"])])

    assert scrape_catalogue.extract_price(card) == "$24.40"


def test_build_snapshot_persists_price_for_later_catalogue_checks():
    snapshot = scrape_catalogue.build_snapshot(
        [
            {
                "product": "Brand Test Shoe",
                "link": "https://example.com/test.html",
                "style_codes": ["TEST-001"],
                "price": "$120.00",
            }
        ]
    )

    assert snapshot["https://example.com/test"]["price"] == "$120.00"


@pytest.mark.parametrize("old,new,changed", [
    ("$100", "$70.00", True),
    ("$70", "$100", True),
    ("CAD $1,000.00", "$1000", False),
    ("", "$70", False),
    ("$100", "", False),
    ("$100", "NaN", False),
])
def test_price_change_detection(old, new, changed):
    product = {"link": "https://example.com/shoe.html", "price": old}
    previous = scrape_catalogue.build_snapshot([product])
    current = [{**product, "price": new}]
    assert scrape_catalogue.find_new_products(previous, current) == []
    changes = scrape_catalogue.find_price_changes(previous, current)
    assert bool(changes) is changed
    if changed:
        assert changes[0]["old_price"] == old
        assert changes[0]["price"] == new


def test_snapshot_separates_new_items_and_changes_and_avoids_repeat_alert(tmp_path):
    old = {"link": "https://example.com/shoe", "price": "$100"}
    updated = {**old, "price": "$70"}
    new = {"link": "https://example.com/new", "price": "$50"}
    previous = scrape_catalogue.build_snapshot([old])
    current = [updated, new]
    new_items = scrape_catalogue.find_new_products(previous, current)
    changes = scrape_catalogue.find_price_changes(previous, current)
    assert new_items == [new]
    assert len(changes) == 1
    snapshot_path = tmp_path / "snapshot.json"
    changes_path = tmp_path / "changes.json"
    scrape_catalogue.save_snapshot(current, new_items, snapshot_path, changes_path, price_changes=changes)
    saved_changes = json.loads(changes_path.read_text())
    assert list(saved_changes["new_products"]) == [new["link"]]
    assert saved_changes["price_changes"][0]["old_price"] == "$100"
    saved = scrape_catalogue.load_snapshot(snapshot_path)
    assert scrape_catalogue.find_price_changes(saved, current) == []
    assert scrape_catalogue.find_new_products(saved, current) == []


def test_snapshot_replacement_stages_pair_and_preserves_previous_files(tmp_path):
    snapshot = tmp_path / "catalogue_snapshot.json"
    changes = tmp_path / "new_products.json"
    first = [{"product": "Old", "link": "https://ca.feed.store.example.test/old", "price": "$20"}]
    second = [{"product": "New", "link": "https://ca.feed.store.example.test/new", "price": "$30"}]

    scrape_catalogue.save_snapshot(first, first, snapshot, changes)
    prior = (snapshot.read_bytes(), changes.read_bytes())
    scrape_catalogue.save_snapshot(second, second, snapshot, changes)

    saved_snapshot = json.loads(snapshot.read_text(encoding="utf-8"))
    saved_changes = json.loads(changes.read_text(encoding="utf-8"))
    assert saved_snapshot["saved_at"] == saved_changes["saved_at"]
    backups = list((tmp_path / "feed-backups").iterdir())
    assert len(backups) == 1
    assert ((backups[0] / snapshot.name).read_bytes(),
            (backups[0] / changes.name).read_bytes()) == prior
    assert not list(tmp_path.glob("*.pending"))


class Element:
    """A Selenium WebElement stand-in: CSS selector -> children, plus attributes."""

    def __init__(self, attrs=None, children=None):
        self.attrs = attrs or {}
        self.children = children or {}

    def get_attribute(self, name):
        return self.attrs.get(name)

    def find_elements(self, by, selector):
        return self.children.get(selector, [])


def test_style_codes_come_from_tile_images_that_match_the_product_link():
    image = Element(attrs={
        "src": "https://cdn/x/ZZ0020_903_A_PREM.jpg",
        "srcset": "https://cdn/x/ZZ0020-903-B.jpg 1x, https://cdn/x/ZZ0039-901-C.jpg 2x",
    })
    card = Element(children={"img[class*='item-image'], picture source": [image]})
    # Another product's image (ZZ0039-901) is ignored.
    assert scrape_catalogue.extract_style_codes(
        card, href="https://ca.feed.store.example.test/zz0020-trainer.html"
    ) == "ZZ0020_903, ZZ0020-903"


def test_style_codes_fall_back_to_the_tile_html():
    card = Element(attrs={"innerHTML": '<img srcset="/a/ZZ0032_921_A.png 1x">'})
    assert scrape_catalogue.extract_style_codes(card) == "ZZ0032-921"


def test_missing_credentials_name_the_setting_and_never_show_a_value():
    with pytest.raises(ValueError) as error:
        scrape_catalogue.require_credentials("staff@example.com", None)
    assert str(error.value) == "Missing CATALOG_PASSWORD in .env"
    with pytest.raises(ValueError) as error:
        scrape_catalogue.require_credentials("", "s3cret-pass")
    assert str(error.value) == "Missing CATALOG_USERNAME in .env"
    assert scrape_catalogue.require_credentials("u", "p") == ("u", "p")


def test_main_checks_credentials_before_installing_abort_handler(monkeypatch):
    monkeypatch.delenv("CATALOG_USERNAME", raising=False)
    monkeypatch.delenv("CATALOG_PASSWORD", raising=False)
    monkeypatch.setattr(scrape_catalogue, "setup_abort_event", lambda: pytest.fail("must not install handler"))
    with pytest.raises(ValueError, match="CATALOG_USERNAME"):
        scrape_catalogue.main()


def test_interrupted_scrape_does_not_return_partial_results():
    import threading

    class Driver:
        def get(self, _url):
            pass

    abort = threading.Event()
    abort.set()
    with pytest.raises(RuntimeError, match="interrupted"):
        scrape_catalogue.scrape(Driver(), abort)


@pytest.mark.parametrize("page_sizes, last_range, next_state, repeat_page, error", [
    ([24] * 8 + [7], "Showing 193 – 199 of 199", "missing", False, None),
    ([2], "Showing 1 - 2 of 2", "missing", False, None),
    ([2, 2], "Showing 3 - 4 of 5", "missing", False, "FEED showed 5 products"),
    ([2, 2], "Showing 1 - 4 of 4", "disabled", False, "could not verify the final range"),
    ([2, 2], "", "disabled", False, "did not show one catalogue total"),
    ([2, 2], "Showing 3 - 4 of 4", "disabled", True, "2 unique products"),
    ([2, 2], "Showing 3 - 4 of 4", "blocked", False, "finding the next-page button"),
])
def test_snapshot_replacement_depends_on_catalogue_completeness(
    monkeypatch, tmp_path, page_sizes, last_range, next_state, repeat_page, error,
):
    snapshot = tmp_path / "catalogue_snapshot.json"
    changes = tmp_path / "new_products.json"
    old_products = [
        {"product": f"Shoe {index}", "link": f"https://ca.feed.store.example.test/{index}", "price": "$20"}
        for index in range(250)
    ]
    scrape_catalogue.save_snapshot(old_products, [], snapshot, changes)
    before = (snapshot.read_bytes(), changes.read_bytes())

    monkeypatch.setenv("CATALOG_USERNAME", "synthetic")
    monkeypatch.setenv("CATALOG_PASSWORD", "synthetic")
    driver = _paged_driver(monkeypatch, page_sizes, last_range=last_range,
                           next_state=next_state, repeat_page=repeat_page)
    monkeypatch.setattr(scrape_catalogue, "create_driver", lambda: driver)
    monkeypatch.setattr(scrape_catalogue, "login", lambda *_: None)
    monkeypatch.setattr(scrape_catalogue, "wait_for_home", lambda *_1, **_2: None)
    if error:
        with pytest.raises(RuntimeError, match=error):
            scrape_catalogue.main(snapshot_path=snapshot, new_products_path=changes)
        assert (snapshot.read_bytes(), changes.read_bytes()) == before
        assert not (tmp_path / "feed-backups").exists()
    else:
        scrape_catalogue.main(snapshot_path=snapshot, new_products_path=changes)
        assert len(scrape_catalogue.load_snapshot(snapshot)) == sum(page_sizes)
        backup, = (tmp_path / "feed-backups").iterdir()
        assert ((backup / snapshot.name).read_bytes(), (backup / changes.name).read_bytes()) == before


def _paged_driver(monkeypatch, page_sizes, *, last_range=None, next_state="disabled", repeat_page=False):
    """A fake driver whose product tiles go stale when Next is clicked."""
    state = {"page": 0}
    if last_range is None:
        total = sum(page_sizes)
        last_range = f"Showing {total - page_sizes[-1] + 1} - {total} of {total}"

    class Tile:
        text = "Shoe"

        def __init__(self, index):
            self.index = index
            self.page = state["page"]

        def get_attribute(self, _name):
            return f"https://ca.feed.store.example.test/{self.index}.html"

        def find_element(self, *_):
            return self

        def is_enabled(self):
            if self.page != state["page"]:
                raise StaleElementReferenceException()
            return True

    class Button:
        def get_attribute(self, _name):
            return "true" if state["page"] == len(page_sizes) - 1 and next_state == "disabled" else None

        def is_enabled(self):
            return self.get_attribute("disabled") is None

        def is_displayed(self):
            return state["page"] < len(page_sizes) - 1 or next_state != "blocked"

    class Driver:
        def get(self, _url):
            pass

        def quit(self):
            pass

        def find_elements(self, _by, selector):
            page = state["page"]
            if selector == scrape_catalogue.NEXT_SEL:
                return [] if page == len(page_sizes) - 1 and next_state == "missing" else [Button()]
            assert selector == scrape_catalogue.PRODUCT_SEL
            first = 0 if repeat_page else sum(page_sizes[:page])
            return [Tile(index) for index in range(first, first + page_sizes[page])]

        def find_element(self, by, selector):
            elements = self.find_elements(by, selector)
            if not elements:
                raise NoSuchElementException()
            return elements[0]

        def execute_script(self, script, *_):
            if script == "return document.body.innerText":
                return last_range

    class Wait:
        def __init__(self, driver, _timeout):
            self.driver = driver

        def until(self, condition):
            try:
                result = condition(self.driver)
                if result:
                    return result
            except NoSuchElementException:
                pass
            raise scrape_catalogue.TimeoutException()

    monkeypatch.setattr(scrape_catalogue, "load_page", lambda *_1, **_2: None)
    monkeypatch.setattr(scrape_catalogue, "clear_overlay_if_present", lambda *_: None)
    monkeypatch.setattr(scrape_catalogue, "extract_style_codes", lambda *_1, **_2: "AB1234-001")
    monkeypatch.setattr(scrape_catalogue, "extract_price", lambda *_: "$20")
    monkeypatch.setattr(scrape_catalogue, "click_next_safely", lambda *_: state.update(page=state["page"] + 1))
    monkeypatch.setattr(scrape_catalogue, "WebDriverWait", Wait)
    monkeypatch.setattr(scrape_catalogue.time, "sleep", lambda *_: None)
    return Driver()


def test_scrape_reports_page_and_product_progress_and_a_failing_callback_changes_nothing(monkeypatch):
    import threading

    seen = []
    products = scrape_catalogue.scrape(_paged_driver(monkeypatch, [2, 2, 2]), threading.Event(),
                                       lambda pages, count: seen.append((pages, count)))
    assert len(products) == 6
    assert seen == [(1, 2), (2, 4), (3, 6)]

    def broken(_pages, _count):
        raise RuntimeError("callback bug")

    assert len(scrape_catalogue.scrape(_paged_driver(monkeypatch, [2, 2]), threading.Event(), broken)) == 4
    assert len(scrape_catalogue.scrape(_paged_driver(monkeypatch, [2, 2]), threading.Event())) == 4
