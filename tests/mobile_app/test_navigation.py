from html.parser import HTMLParser
import time

import pytest

from mobile_app.server import create_app


class Navigation(HTMLParser):
    def __init__(self, name="Main navigation"):
        super().__init__()
        self.inside = False
        self.links = []
        self.active = []
        self.label = None
        self.name = name

    def handle_starttag(self, tag, attributes):
        attributes = dict(attributes)
        if tag == 'nav' and attributes.get('aria-label') == self.name:
            self.inside = True
        if self.inside and tag == 'a':
            self.label = ''
            self.links.append([attributes.get('href'), ''])
            if attributes.get('aria-current') == 'page':
                self.active.append(attributes.get('href'))

    def handle_data(self, value):
        if self.inside and self.label is not None:
            self.links[-1][1] += value

    def handle_endtag(self, tag):
        if tag == 'a':
            self.label = None
        if tag == 'nav':
            self.inside = False


@pytest.mark.parametrize('path,active', [
    ('/', '/'), ('/stock', '/stock'), ('/inventory', '/stock'),
    ('/stock/INV-000001', '/stock'), ('/receiving', '/stock'),
    ('/cartons', '/stock'), ('/direct-sales', '/stock'), ('/shipments', '/stock'),
    ('/research', '/research'), ('/operations', '/operations'),
    ('/repricer', '/operations'), ('/reconcile', '/operations'), ('/activity', '/activity'),
    ('/settings', '/settings'),
])
def test_pages_keep_the_same_navigation_and_highlight_the_current_section(path, active):
    response = create_app().test_client().get(path)
    assert response.status_code == 200
    navigation = Navigation()
    navigation.feed(response.get_data(as_text=True))
    assert navigation.links == [
        ['/', 'Scan a box'], ['/stock', 'Inventory'], ['/research', 'Research'],
        ['/operations', 'Operations'], ['/activity', 'Activity'], ['/settings', 'Settings'],
    ]
    assert navigation.active == [active]


def test_inventory_section_links_are_stable_and_respect_workflow_availability():
    from tests.mobile_app.test_rehearsal_workflow_routes import RehearsalShipment

    read_only = create_app(inventory_mode="business_readonly").test_client()
    view = Navigation("Inventory navigation")
    view.feed(read_only.get("/stock").get_data(as_text=True))
    assert view.links == [["/stock", "Overview"]]

    rehearsal = create_app(inventory_mode="business_readonly", business_rehearsal_workflows=True,
                           shipments=RehearsalShipment()).test_client()
    for path in ("/stock", "/shipments"):
        html = rehearsal.get(path).get_data(as_text=True)
        view = Navigation("Inventory navigation")
        view.feed(html)
        assert view.links == [["/stock", "Overview"], ["/shipments", "Shipments"]]
        assert view.active == [path]
        assert "Sign out" not in html


def test_authenticated_page_initializes_workflow_tokens_before_parallel_configs():
    from mobile_app.sync_resolution import SyncResolution
    from services.repricer_exception import RepricerException
    app = create_app(inventory_mode='business_readonly', business_rehearsal_workflows=True,
                     sync_resolution=object.__new__(SyncResolution),
                     repricer_exception=object.__new__(RepricerException))
    app.secret_key = 'test-session-key'
    client = app.test_client()
    with client.session_transaction() as session:
        session['authenticated_at'] = time.time()
    assert client.get('/operations').status_code == 200
    with client.session_transaction() as session:
        tokens = {key: session[key] for key in ('sync_resolution_csrf', 'repricer_exception_csrf')}
        assert 'business_operations_csrf' not in session
    assert all(len(value) >= 40 for value in tokens.values())
    assert client.get('/stock').status_code == 200
    with client.session_transaction() as session:
        assert {key: session[key] for key in tokens} == tokens
