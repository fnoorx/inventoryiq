"""InventoryIQ entry points can be imported without loading a local configuration."""
import os
from pathlib import Path
import subprocess
import sys


def test_standalone_and_worker_entry_points_import_without_local_configuration():
    root = Path(__file__).resolve().parents[2]
    program = '''import mobile_app.standalone_handoff
import mobile_app.rehearsal
import mobile_app.business
import scripts.run_feed_worker
import scripts.run_catalogue_worker
import scripts.run_market_worker
'''
    environment = dict(os.environ, PYTHON_DOTENV_DISABLED="1", CREDENTIALS_BACKEND="local")
    result = subprocess.run([sys.executable, "-c", program], cwd=root,
                            env=environment, capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
