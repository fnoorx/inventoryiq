from uuid import uuid4

from flask import Flask

from mobile_app.inventory_edit_routes import register_inventory_edits
from tests.mobile_app.test_inventory_edits import editor, flow


def test_edit_route_reviews_saves_and_recovers_without_source_ids(flow, preview_workflow_headers):
    app = Flask(__name__)
    app.secret_key = 'test-only'
    register_inventory_edits(app, controller=editor(flow))
    client = app.test_client()
    origin = 'https://test.example'
    read_headers = {'X-Scan-Request': '1'}
    headers = preview_workflow_headers(client, 'inventory-edits', origin)
    body = {'scope': 'isolated_test', 'inventory_id': flow[3], 'changes': {'size': '10'}}
    review = client.post('/api/inventory-edits/review', base_url=origin, headers=headers, json=body)
    assert review.status_code == 200
    request_id = uuid4().hex
    confirmed = client.post('/api/inventory-edits/confirm', base_url=origin, headers=headers,
        json={**body, 'request_id': request_id, 'review_token': review.json['review_token']})
    assert confirmed.status_code == 200
    assert 'source_message_id' not in confirmed.json['after']
    assert client.get(f'/api/inventory-edits/requests/{request_id}', base_url=origin,
                      headers=read_headers).json == confirmed.json
