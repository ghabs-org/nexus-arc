"""Probes, caching, disconnects and input types on the Studio HTTP server."""

import gzip
import http.client
import json
import socket
import struct
import threading
import time
from http.server import ThreadingHTTPServer

import pytest

from nexus.core.studio import StudioService
from nexus.studio import make_studio_handler


@pytest.fixture
def server(tmp_path):
    service = StudioService(tmp_path / "project", state_dir=tmp_path / "state")
    httpd = ThreadingHTTPServer(("127.0.0.1", 0), make_studio_handler(service, "token"))
    httpd.errors = []
    httpd.handle_error = lambda *args: httpd.errors.append(args)
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    yield service, httpd
    httpd.shutdown()
    httpd.server_close()
    service.close()


def request(httpd, method, path, body=None, **headers):
    connection = http.client.HTTPConnection("127.0.0.1", httpd.server_port, timeout=10)
    headers = {name.replace("_", "-"): value for name, value in headers.items()}
    if body is not None:
        headers |= {"Content-Type": "application/json", "X-Nexus-Studio-Token": "token"}
        body = json.dumps(body)
    connection.request(method, path, body, headers)
    response = connection.getresponse()
    content = response.read()
    connection.close()
    return response, content


def test_health_answers_any_host_and_reports_shutdown(server):
    service, httpd = server
    response, body = request(httpd, "GET", "/healthz", Host="proxy.example")
    assert response.status == 200 and json.loads(body) == {"status": "ok"}
    assert request(httpd, "HEAD", "/healthz")[1] == b""
    service.closing = True
    assert request(httpd, "GET", "/healthz")[0].status == 503
    service.closing = False


def test_assets_are_compressed_and_revalidated(server):
    _, httpd = server
    plain, body = request(httpd, "GET", "/studio.js")
    packed, compressed = request(httpd, "GET", "/studio.js", Accept_Encoding="gzip, br")
    assert plain.getheader("Content-Encoding") is None
    assert packed.getheader("Content-Encoding") == "gzip"
    assert gzip.decompress(compressed) == body and len(compressed) < len(body) / 2
    assert packed.getheader("Cache-Control") == "no-cache"
    tag = packed.getheader("ETag")
    assert tag != plain.getheader("ETag")
    again, empty = request(
        httpd, "GET", "/studio.js", Accept_Encoding="gzip", If_None_Match=tag
    )
    assert again.status == 304 and empty == b""
    refused, _ = request(httpd, "GET", "/studio.js", Accept_Encoding="gzip;q=0")
    assert refused.getheader("Content-Encoding") is None
    assert request(httpd, "GET", "/api/bootstrap")[0].getheader("Cache-Control") == "no-store"


def test_head_and_options(server):
    _, httpd = server
    head, body = request(httpd, "HEAD", "/studio.css")
    assert head.status == 200 and body == b"" and int(head.getheader("Content-Length")) > 0
    assert request(httpd, "HEAD", "/api/runs")[0].status == 405
    options, _ = request(httpd, "OPTIONS", "/api/runs")
    assert options.status == 204 and "POST" in options.getheader("Allow")
    assert options.getheader("Access-Control-Allow-Origin") is None
    assert request(httpd, "OPTIONS", "/", Host="other.example")[0].status == 403


def test_client_that_disconnects_is_not_an_error(server):
    _, httpd = server
    for _ in range(3):
        client = socket.create_connection(("127.0.0.1", httpd.server_port))
        client.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
        client.sendall(b"GET /studio.js HTTP/1.0\r\nHost: 127.0.0.1:%d\r\n\r\n" % httpd.server_port)
        client.close()
    time.sleep(0.5)
    assert httpd.errors == []
    assert request(httpd, "GET", "/healthz")[0].status == 200


def test_silent_connection_is_dropped(server):
    _, httpd = server
    httpd.RequestHandlerClass.timeout = 0.2
    with socket.create_connection(("127.0.0.1", httpd.server_port), timeout=5) as client:
        assert client.recv(1) == b""
    assert httpd.errors == []


def test_wrong_types_are_explained(server):
    _, httpd = server
    response, body = request(httpd, "POST", "/api/runs", {"kind": [], "task": "x"})
    assert response.status == 400 and json.loads(body)["error"] == "Unknown run kind"
    response, body = request(httpd, "POST", "/api/agents", {"name": ["a"]})
    assert response.status == 400 and json.loads(body)["error"] == "Name must be text"
