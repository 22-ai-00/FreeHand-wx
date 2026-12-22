"""A broken browser should fail before an entire shard, without leaving child processes behind."""
from contextlib import closing
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest

import test_web_e2e as e2e


def test_browser_connects(chrome_binary):
    page = e2e.CDPPage(chrome_binary)
    try:
        print('Browser version:', page.call('Browser.getVersion')['product'])
        pages = [t for t in page.call('Target.getTargets')['targetInfos'] if t['type'] == 'page']
        assert len(pages) == 1
        assert page.eval("location.href === 'about:blank' && document.readyState === 'complete'")
        assert page.eval('1 + 1') == 2
    finally:
        page.close()


@pytest.mark.parametrize('failed', ['connect', 'Runtime.enable', 'Page.enable', 'Log.enable', 'Emulation.setEmulatedMedia'])
def test_initialization_failures_close_browser_and_remove_profile(tmp_path, monkeypatch, failed):
    profile = tmp_path / 'profile'
    profile.mkdir()
    proc, ws = Mock(), Mock()
    monkeypatch.setattr(e2e.tempfile, 'mkdtemp', lambda **kwargs: str(profile))
    monkeypatch.setattr(e2e.subprocess, 'Popen', lambda *args, **kwargs: proc)
    monkeypatch.setattr(e2e.CDPPage, '_wait_ws_url', lambda self: 'ws://fake')

    def connect(*args, **kwargs):
        if failed == 'connect':
            raise TimeoutError('connection failed')
        return ws

    def call(self, method, params=None):
        if method == failed:
            raise TimeoutError('initialization failed')

    monkeypatch.setattr(e2e, 'wsclient', SimpleNamespace(WebSocket=connect))
    monkeypatch.setattr(e2e.CDPPage, 'call', call)
    page = object.__new__(e2e.CDPPage)
    with pytest.raises(TimeoutError):
        page.__init__('/fake/chrome')
    proc.terminate.assert_called_once()
    proc.wait.assert_called_once_with(timeout=5)
    if failed != 'connect':
        ws.close.assert_called_once()
    assert not profile.exists() and page not in e2e.CDPPage.live


def test_driver_creates_one_blank_tab_without_waiting_for_a_startup_window(tmp_path, monkeypatch):
    import io

    page = object.__new__(e2e.CDPPage)
    page.user_dir = str(tmp_path)
    (tmp_path / 'DevToolsActivePort').write_text('1234\n')
    page.proc = Mock()
    urlopen = Mock(return_value=io.BytesIO(b'{"webSocketDebuggerUrl": "ws://test"}'))
    monkeypatch.setattr(e2e.urllib.request, 'urlopen', urlopen)
    assert page._wait_ws_url() == 'ws://test'
    urlopen.assert_called_once()
    request = urlopen.call_args.args[0]
    assert request.get_method() == 'PUT'
    assert request.full_url == 'http://127.0.0.1:1234/json/new?about:blank'


@pytest.mark.parametrize('status', [200, 204])
def test_first_navigation_is_not_replayed(chrome_binary, status):
    calls = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.path == '/':
                calls.append(self.path)
            self.send_response(status)
            self.send_header('Content-Type', 'text/html')
            self.end_headers()
            if status == 200:
                self.wfile.write(b'<main id="app">loaded</main>')

    with closing(e2e.CDPPage(chrome_binary)) as page, ThreadingHTTPServer(('127.0.0.1', 0), Handler) as httpd:
        worker = Thread(target=httpd.serve_forever, daemon=True)
        worker.start()
        try:
            url = f'http://127.0.0.1:{httpd.server_port}/'
            if status == 204:
                # A server response can also yield ERR_ABORTED. Never hide it behind a retry.
                with pytest.raises(AssertionError, match='net::ERR_ABORTED'):
                    page.navigate(url)
            else:
                page.navigate(url)
                assert page.eval('document.body.textContent') == 'loaded'
        finally:
            httpd.shutdown()
            worker.join()
    assert calls == ['/']


def test_navigation_error_is_reported_before_waiting_for_the_app():
    page = object.__new__(e2e.CDPPage)
    page.call = Mock(return_value={'errorText': 'net::ERR_ABORTED'})
    page.wait_for = Mock()
    with pytest.raises(AssertionError, match='net::ERR_ABORTED'):
        page.navigate('http://127.0.0.1/')
    page.wait_for.assert_not_called()
