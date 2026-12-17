"""HTTP/2 socket ownership and TLS multiplexing regressions.

Run: python3 -m pytest -q tests/http2_tls_test.py
"""
from __future__ import annotations

import json
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections import defaultdict
from pathlib import Path

import h2.events
import h2.settings
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from slop_churner import web  # noqa: E402
from http2_smoke import H2Client, _open_sse_stream  # noqa: E402


def _wait_until(predicate, seconds=5):
    deadline = time.monotonic() + seconds
    while not predicate():
        assert time.monotonic() < deadline, "timed out waiting for stream cleanup"
        threading.Event().wait(0.01)


def test_socket_io_has_one_owner(tmp_path, monkeypatch):
    """Catch concurrent readers/writers without risking an OpenSSL crash."""
    server, client = socket.socketpair()
    owners = set()

    class ObservedSocket:
        def __getattr__(self, name):
            attr = getattr(server, name)
            if name not in ("recv", "send", "sendall"):
                return attr

            def call(*args, **kwargs):
                owners.add(threading.get_ident())
                if name == "send":
                    # Force partial writes even for a tiny health response.
                    args = (args[0][:17],) + args[1:]
                return attr(*args, **kwargs)
            return call

    ctx = web.ServerContext(tmp_path / "ownership.db")
    monkeypatch.setattr(web.Handler, "ctx", ctx, raising=False)
    session = web._H2Session(ObservedSocket(), b"", ctx)
    owner = threading.Thread(target=session.run, daemon=True)
    owner.start()
    try:
        cl = H2Client(client)
        cl.conn.send_headers(1, [
            (":method", "GET"), (":scheme", "http"),
            (":authority", "localhost"), (":path", "/api/health"),
        ], end_stream=True)
        client.sendall(cl.conn.data_to_send())
        status, _, body = cl._read_response(1)
        assert status == 200 and json.loads(body)["ok"]
        assert owners == {owner.ident}, "workers accessed the connection socket"
    finally:
        client.close()
        owner.join(5)
        server.close()
        ctx.store.close()
    assert not owner.is_alive()


@pytest.fixture
def tls_server(tmp_path, monkeypatch):
    cert, key = tmp_path / "cert.pem", tmp_path / "key.pem"
    subprocess.run([
        "openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
        "-keyout", str(key), "-out", str(cert), "-days", "1",
        "-subj", "/CN=localhost",
    ], check=True, capture_output=True)
    owners = defaultdict(set)
    lock = threading.Lock()

    class ObservedSSLSocket(ssl.SSLSocket):
        def send(self, *args, **kwargs):
            with lock:
                owners[self].add(threading.get_ident())
            if not hasattr(self, "_retry_data"):
                # Exercise TLS write retries without relying on OS timing.
                self._retry_data = args[0]
                raise ssl.SSLWantWriteError()
            if self._retry_data is not None:
                assert args[0] == self._retry_data, "TLS retry changed the buffer"
            try:
                n = super().send(*args, **kwargs)
            except ssl.SSLWantWriteError:
                self._retry_data = args[0]
                raise
            else:
                self._retry_data = None
                return n

        def recv(self, *args, **kwargs):
            with lock:
                owners[self].add(threading.get_ident())
            assert getattr(self, "_retry_data", None) is None, "read during TLS write retry"
            return super().recv(*args, **kwargs)

    ctx = web.ServerContext(tmp_path / "tls.db")
    monkeypatch.setattr(web.Handler, "ctx", ctx, raising=False)
    httpd = web._ThreadingTCPServer(("127.0.0.1", 0), web._DualRequestHandler)
    httpd.ssl_ctx = web._make_tls_context(cert, key, offer_h2=True)
    httpd.ssl_ctx.sslsocket_class = ObservedSSLSocket
    thread = threading.Thread(target=httpd.serve_forever, daemon=True)
    thread.start()
    client_ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    client_ctx.check_hostname = False
    client_ctx.verify_mode = ssl.CERT_NONE
    client_ctx.set_alpn_protocols(["h2"])

    def connect():
        raw = socket.create_connection(httpd.server_address, timeout=5)
        sock = client_ctx.wrap_socket(raw, server_hostname="localhost")
        assert sock.selected_alpn_protocol() == "h2"
        return H2Client(sock)

    try:
        yield ctx, connect, owners
    finally:
        httpd.shutdown()
        httpd.server_close()
        thread.join(5)
        ctx.store.close()


def _subscriber_count(ctx, run_id):
    with ctx.hub._lock:
        return len(ctx.hub._subs.get(run_id, ()))


def test_tls_sse_and_requests_share_connection(tls_server):
    ctx, connect, owners = tls_server
    run_id = ctx.store.create_run("/tmp", "TLS multiplexing", {})
    cl = connect()
    try:
        streams = [_open_sse_stream(cl, run_id) for _ in range(4)]
        _wait_until(lambda: _subscriber_count(ctx, run_id) == len(streams))
        requests = []
        for _ in range(40):
            sid = cl._stream
            cl._stream += 2
            requests.append(sid)
            cl.conn.send_headers(sid, [
                (":method", "GET"), (":scheme", "https"),
                (":authority", "localhost"), (":path", "/api/health"),
            ], end_stream=True)
        cl.sock.sendall(cl.conn.data_to_send())
        event = {"name": "big", "data": {"blob": "x" * 300_000}}
        expected = ("data: " + json.dumps(event) + "\n\n").encode()
        ctx.hub.publish(run_id, event)
        bodies = defaultdict(bytearray)
        statuses = {}
        ended = set()
        deadline = time.monotonic() + 15
        while not (all(expected in bodies[sid] for sid in streams)
                   and all(sid in ended for sid in requests)):
            assert time.monotonic() < deadline, "TLS multiplexing stalled"
            data = cl.sock.recv(65536)
            assert data, "connection dropped during concurrent responses"
            for ev in cl.conn.receive_data(data):
                if isinstance(ev, h2.events.ResponseReceived):
                    statuses[ev.stream_id] = dict(ev.headers)[":status"]
                elif isinstance(ev, h2.events.DataReceived):
                    bodies[ev.stream_id].extend(ev.data)
                    cl.conn.acknowledge_received_data(
                        ev.flow_controlled_length, ev.stream_id)
                elif isinstance(ev, h2.events.StreamEnded):
                    ended.add(ev.stream_id)
            cl.sock.sendall(cl.conn.data_to_send())
        assert all(statuses[sid] == "200" for sid in streams + requests)
        assert all(json.loads(bodies[sid])["ok"] for sid in requests)
        assert len(owners) == 1
        assert all(len(threads) == 1 for threads in owners.values())
    finally:
        cl.sock.close()
        # Wake SSE queue readers immediately instead of waiting for pings.
        def unsubscribed():
            ctx.hub.publish(run_id, {"name": "cleanup", "data": {}})
            return _subscriber_count(ctx, run_id) == 0
        _wait_until(unsubscribed)


def test_tls_reset_and_disconnect_wake_blocked_streams(tls_server, capsys):
    ctx, connect, owners = tls_server
    run_id = ctx.store.create_run("/tmp", "TLS resets", {})
    cl = connect()
    try:
        for disconnect in (False, True):
            # No DATA can be sent; the SSE worker must wait for flow control.
            cl.conn.update_settings({h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 0})
            sid = _open_sse_stream(cl, run_id)
            _wait_until(lambda: _subscriber_count(ctx, run_id) == 1)
            ctx.hub.publish(run_id, {"name": "blocked", "data": {}})
            if disconnect:
                cl.sock.close()
            else:
                cl.conn.reset_stream(sid, error_code=8)  # CANCEL
                cl.conn.update_settings({
                    h2.settings.SettingCodes.INITIAL_WINDOW_SIZE: 65535,
                })
                cl.sock.sendall(cl.conn.data_to_send())
                status, _, body = cl.request("GET", "/api/health")
                assert status == 200 and json.loads(body)["ok"]
            _wait_until(lambda: _subscriber_count(ctx, run_id) == 0)
        assert all(len(threads) == 1 for threads in owners.values())
        assert "SSE stream" not in capsys.readouterr().err
    finally:
        cl.sock.close()


if __name__ == "__main__":
    # pytest-native (fixtures like `tls_server`/`capsys`, `pytest.raises`): see
    # tests/isolation_test.py for why running this file hands it to pytest.
    raise SystemExit(pytest.main([__file__, "-q"]))
