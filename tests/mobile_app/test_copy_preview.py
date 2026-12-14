import json
import os
import time

import pytest

from mobile_app.copy_preview import build_app, checked_directory, clear_provider_environment
from mobile_app.isolated_sheet_intake import FIELDS
from mobile_app.rehearsal import OriginHolder
from services.phone_inventory import PhoneInventoryRepository
from services.sheets import SHEET_FIELD_HEADERS


def copied_files(tmp_path):
    root = tmp_path / 'copies'
    directory = root / 'dated-copy'
    directory.mkdir(parents=True)
    repository = PhoneInventoryRepository(directory / 'inventory.sqlite3')
    repository.engine.dispose()
    headers = [SHEET_FIELD_HEADERS[field] for field in FIELDS]
    headers += ['Sale Date', 'Platform', 'Payout', 'Order Number', 'Profit', 'Margin', 'Floor Override']
    (directory / 'copied-sales.json').write_text(json.dumps([headers]), encoding='utf-8')
    return root, directory


def test_copy_preview_uses_only_explicit_files_and_exposes_test_workflows(tmp_path):
    root, directory = copied_files(tmp_path)
    assert checked_directory(directory, root=root) == directory.resolve()
    holder = OriginHolder(False)
    holder.port = 8765
    app, inventory, workflows = build_app(directory, '123456', holder)
    try:
        assert inventory.repository.database_path == directory / 'inventory.sqlite3'
        assert workflows['sheet']._path == directory / 'copied-sales.json'
        client = app.test_client()
        with client.session_transaction(base_url='http://127.0.0.1:8765') as session:
            session['authenticated_at'] = time.time()
        page = client.get('/stock', base_url='http://127.0.0.1:8765')
        assert b'COPY PREVIEW' in page.data
        config = client.get('/api/cartons/config', base_url='http://127.0.0.1:8765',
                            headers={'X-Scan-Request': '1'})
        assert config.get_json()['scope'] == 'isolated_test'
        assert config.get_json()['enabled'] is True
        assert client.get('/api/cartons/config', base_url='http://evil.example',
                          headers={'X-Scan-Request': '1'}).status_code == 403
    finally:
        workflows['engine'].dispose()
        inventory.repository.engine.dispose()


def test_copy_preview_refuses_missing_or_outside_files(tmp_path):
    root, directory = copied_files(tmp_path)
    with pytest.raises(ValueError):
        checked_directory(directory, root=tmp_path / 'other')
    incomplete = root / 'incomplete'
    incomplete.mkdir()
    with pytest.raises(ValueError):
        checked_directory(incomplete, root=root)


def test_provider_environment_is_cleared(monkeypatch):
    monkeypatch.setattr(os, 'environ', {'DATABASE_URL': 'postgresql://production',
                                      'SHEET_ID': 'live', 'STOCKX_API_KEY': 'secret'})
    clear_provider_environment()
    assert 'DATABASE_URL' not in os.environ
    assert 'SHEET_ID' not in os.environ
    assert 'STOCKX_API_KEY' not in os.environ
    assert os.environ['PYTHON_DOTENV_DISABLED'] == '1'
