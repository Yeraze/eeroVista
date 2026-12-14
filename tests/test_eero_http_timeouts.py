"""Tests for eero API HTTP timeout enforcement (src/eero_client/http.py)."""

import socket
import threading
import time
from unittest.mock import patch

import pytest
import requests

from src.eero_client.http import TimeoutSession, get_installed_timeout, install_http_timeouts


class TestTimeoutSession:
    def test_applies_default_timeout_when_none_given(self):
        session = TimeoutSession(timeout=(5.0, 20.0))
        with patch.object(requests.Session, "request", return_value="ok") as parent:
            session.get("https://example.invalid/x")
        assert parent.call_args.kwargs["timeout"] == (5.0, 20.0)

    def test_applies_default_when_timeout_explicitly_none(self):
        session = TimeoutSession(timeout=(1.0, 2.0))
        with patch.object(requests.Session, "request", return_value="ok") as parent:
            session.request("GET", "https://example.invalid/x", timeout=None)
        assert parent.call_args.kwargs["timeout"] == (1.0, 2.0)

    def test_respects_caller_timeout(self):
        session = TimeoutSession(timeout=(5.0, 20.0))
        with patch.object(requests.Session, "request", return_value="ok") as parent:
            session.post("https://example.invalid/x", timeout=3)
        assert parent.call_args.kwargs["timeout"] == 3

    def test_stalled_server_raises_read_timeout(self):
        """A server that accepts but never answers must not hang the caller."""
        server = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        port = server.getsockname()[1]
        accepted = []

        def accept_and_stall():
            conn, _ = server.accept()
            accepted.append(conn)  # keep open, never respond

        t = threading.Thread(target=accept_and_stall, daemon=True)
        t.start()
        try:
            session = TimeoutSession(timeout=(1.0, 0.5))
            start = time.monotonic()
            with pytest.raises(requests.exceptions.ReadTimeout):
                session.get(f"http://127.0.0.1:{port}/stall")
            assert time.monotonic() - start < 5
        finally:
            for c in accepted:
                c.close()
            server.close()


class TestInstallHttpTimeouts:
    def test_api_client_uses_timeout_session(self):
        from eero.client.api_client import APIClient

        install_http_timeouts(connect=4.0, read=11.0)
        client = APIClient()
        assert isinstance(client.session, TimeoutSession)
        assert client.session.default_timeout == (4.0, 11.0)

    def test_session_cookie_preserved(self):
        from eero.client.api_client import APIClient

        install_http_timeouts(connect=5.0, read=20.0)
        client = APIClient(session_cookie="abc123")
        assert client.session_cookie == "abc123"
        assert client.session.cookies.get("s") == "abc123"

    def test_original_init_still_runs(self):
        from eero.client.api_client import APIClient

        orig = APIClient._eerovista_orig_init
        calls = []

        def fake_orig(self, session_cookie=None):
            calls.append(session_cookie)
            orig(self, session_cookie=session_cookie)
            self.extra_attr = "set-by-library"

        with patch.object(APIClient, "_eerovista_orig_init", fake_orig):
            install_http_timeouts(connect=5.0, read=20.0)
            client = APIClient(session_cookie="tok")
        install_http_timeouts(connect=5.0, read=20.0)

        assert calls == ["tok"]
        assert client.extra_attr == "set-by-library"
        assert isinstance(client.session, TimeoutSession)
        assert client.session_cookie == "tok"

    def test_repeated_install_does_not_double_wrap(self):
        from eero.client.api_client import APIClient

        install_http_timeouts(connect=5.0, read=20.0)
        orig = APIClient._eerovista_orig_init
        calls = []

        def counting_orig(self, *args, **kwargs):
            calls.append(1)
            orig(self, *args, **kwargs)

        with patch.object(APIClient, "_eerovista_orig_init", counting_orig):
            install_http_timeouts(connect=1.0, read=2.0)
            install_http_timeouts(connect=3.0, read=4.0)
            client = APIClient()
        install_http_timeouts(connect=5.0, read=20.0)

        assert calls == [1]
        assert client.session.default_timeout == (3.0, 4.0)
        assert APIClient._eerovista_orig_init is orig
        assert get_installed_timeout() == (5.0, 20.0)

    def test_each_client_gets_its_own_session(self):
        from eero.client.api_client import APIClient

        install_http_timeouts(connect=5.0, read=20.0)
        assert APIClient().session is not APIClient().session

    def test_eero_client_requests_carry_timeout(self):
        """End-to-end through eero-client's own request path."""
        from eero import Eero

        install_http_timeouts(connect=5.0, read=20.0)
        eero = Eero()
        with patch.object(requests.Session, "request") as parent:
            parent.return_value.text = '{"meta": {"code": 200}, "data": {"user_token": "t"}}'
            eero.login("+15555550100")
        assert parent.call_args.kwargs["timeout"] == (5.0, 20.0)

    def test_defaults_come_from_settings(self, monkeypatch):
        monkeypatch.setenv("EERO_API_CONNECT_TIMEOUT", "2.5")
        monkeypatch.setenv("EERO_API_READ_TIMEOUT", "9")
        assert install_http_timeouts() == (2.5, 9.0)
        install_http_timeouts(connect=5.0, read=20.0)
