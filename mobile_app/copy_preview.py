"""Protected, isolated preview of explicitly supplied local inventory copies.

The directory must contain inventory.sqlite3 and copied-sales.json. Both are
working copies and will be changed by reviewed actions. This launcher never
downloads data, creates the copies, or connects to production providers.
"""
from __future__ import annotations

import argparse
import os
from pathlib import Path
import threading


COPIES_ROOT = Path(__file__).resolve().parent / '.local' / 'copies'


def checked_directory(directory, *, root=None):
    root = Path(root or COPIES_ROOT).resolve()
    supplied = Path(directory).absolute()
    resolved = supplied.resolve()
    if supplied != resolved or resolved.parent != root or not resolved.is_dir():
        raise ValueError('Choose a real, direct child directory of mobile_app/.local/copies.')
    for name in ('inventory.sqlite3', 'copied-sales.json'):
        path = resolved / name
        if path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1:
            raise ValueError(f'{name} must be an existing independent regular file in the copy directory.')
    return resolved


def clear_provider_environment():
    """Do not let inherited settings or credentials select external adapters."""
    keep = {'SYSTEMROOT', 'WINDIR', 'TEMP', 'TMP', 'PATH', 'PATHEXT', 'COMSPEC'}
    for key in list(os.environ):
        if key.upper() not in keep:
            os.environ.pop(key, None)
    os.environ['PYTHON_DOTENV_DISABLED'] = '1'


class UnavailableCatalog:
    def lookup(self, *_args, **_kwargs):
        from mobile_app.catalog import CatalogError
        raise CatalogError('Catalog lookup is unavailable in the copied-data preview. Use manual entry.')


def build_app(directory, password, holder):
    from mobile_app.activity import ActivityBrowser
    from mobile_app.inventory import LocalInventory
    from mobile_app.operations import OperationsBrowser
    from mobile_app.preview import isolated_workflows
    from mobile_app.preview_auth import protect_preview
    from mobile_app.rehearsal import RehearsalOrigin
    from mobile_app.server import create_app
    import re

    inventory = LocalInventory(directory / 'inventory.sqlite3')
    workflows = isolated_workflows(inventory, sheet_path=directory / 'copied-sales.json')
    app = create_app(trust_preview_proxy=True, catalog=UnavailableCatalog(),
                     inventory=inventory, inventory_browser=inventory,
                     activity_browser=ActivityBrowser(workflows['engine']),
                     operations_browser=OperationsBrowser(workflows['engine']),
                     **{key: workflows[key] for key in ('receiving', 'direct_sales', 'carton_packing',
                        'shipments', 'sheet_retry', 'listing_links', 'reconcile_apply',
                        'inventory_edits', 'inventory_lifecycle')})
    protect_preview(app, password)
    if not holder.phone:
        app.config.update(SESSION_COOKIE_NAME='inventoryiq-copy-preview', SESSION_COOKIE_SECURE=False)

    @app.after_request
    def copy_banner(response):
        if response.status_code == 200 and response.mimetype == 'text/html':
            response.direct_passthrough = False
            page = response.get_data(as_text=True)
            banner = ('<div class="rehearsal-banner" role="status"><strong>COPY PREVIEW</strong>'
                      '<span>Changes affect only this local copy. Catalog, live listing checks '
                      'and business controls are unavailable.</span></div>')
            page, count = re.subn(r'(<body[^>]*>)', lambda match: match.group(1) + banner, page, count=1)
            response.set_data(page if count else banner + page)
        return response

    app.wsgi_app = RehearsalOrigin(app.wsgi_app, holder)
    return app, inventory, workflows


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--directory', required=True)
    parser.add_argument('--port', type=int, default=8765)
    parser.add_argument('--phone', action='store_true', help='Start a protected Cloudflare quick tunnel')
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error('Port must be between 1 and 65535.')
    try:
        directory = checked_directory(args.directory)
        clear_provider_environment()
        from werkzeug.serving import make_server
        from mobile_app.preview import ensure_cloudflared, load_password, preview_owner_lock
        from mobile_app.rehearsal import OriginHolder, run_tunnel
        password = load_password(directory)
        holder = OriginHolder(args.phone)
        stop = threading.Event()
        with preview_owner_lock(directory / 'preview-owner.lock'):
            app, inventory, workflows = build_app(directory, password, holder)
            server = make_server('127.0.0.1', args.port, app, threaded=True)
            holder.port = server.server_port
            thread = threading.Thread(target=server.serve_forever, daemon=True)
            thread.start()
            try:
                print('COPY PREVIEW: all changes stay in this local copy; live services are disabled.', flush=True)
                print(f'Password file: {directory / "preview-password.txt"}', flush=True)
                if args.phone:
                    class Starter:
                        def __init__(self, holder): self.holder = holder
                        def bind_public_url(self, url): self.holder.public_url = url
                    run_tunnel(ensure_cloudflared(), Starter(holder), stop)
                else:
                    print(f'Open http://127.0.0.1:{holder.port}/ on this computer. Ctrl+C stops it.', flush=True)
                    while not stop.wait(0.5):
                        pass
            finally:
                stop.set()
                server.shutdown()
                server.server_close()
                thread.join(timeout=5)
                workflows['engine'].dispose()
                inventory.repository.engine.dispose()
    except KeyboardInterrupt:
        print('Copy preview stopped.', flush=True)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.exit(1, f'Copy preview could not start: {exc}\n')


if __name__ == '__main__':
    main()
