import asyncio
import http.server
import socket
import threading
import urllib.request

import httpx
import pytest
import requests

from nexus.core.studio import StudioService
from nexus.core.studio_remote import public_egress


@pytest.fixture
def local_server():
    hits = []

    class Handler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            hits.append(self.path)
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.end_headers()
            self.wfile.write(b"{}")

        def log_message(self, *args):
            pass

    server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    yield server.server_address[1], hits
    server.shutdown()
    server.server_close()


def test_dns_answer_changing_after_the_check_cannot_reach_a_private_host(
    local_server, monkeypatch, tmp_path
):
    port, hits = local_server
    original = socket.getaddrinfo
    answers = []

    def rebinding(host, *args, **kwargs):
        if host != "rebind.test":
            return original(host, *args, **kwargs)
        answers.append(host)
        address = "93.184.216.34" if len(answers) == 1 else "127.0.0.1"
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", (address, port))]

    monkeypatch.setattr(socket, "getaddrinfo", rebinding)
    studio = StudioService(tmp_path)
    try:
        with pytest.raises(ValueError):
            studio.research.request("GET", f"http://rebind.test:{port}/probe")
    finally:
        studio.close()
    assert len(answers) == 2  # vetted as public, then dialled the rebound answer
    assert hits == []


def _fetch(client, url):
    if client == "requests":
        with requests.Session() as session:
            session.trust_env = False
            session.get(url, timeout=5).raise_for_status()
    elif client == "httpx":
        with httpx.Client(trust_env=False) as session:
            session.get(url, timeout=5).raise_for_status()
    else:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
        with opener.open(url, timeout=5) as response:
            response.read()


@pytest.mark.parametrize("client", ["requests", "httpx", "urllib"])
def test_public_egress_refuses_private_connects_unless_allowed(local_server, client):
    port, hits = local_server
    url = f"http://127.0.0.1:{port}/probe"
    with public_egress(), pytest.raises(ValueError, match="Private destination"):
        _fetch(client, url)
    assert hits == []
    with public_egress(allow_private=True):
        _fetch(client, url)
    _fetch(client, url)
    assert len(hits) == 2


def test_public_egress_covers_async_clients_and_nested_allowance(local_server):
    port, hits = local_server
    url = f"http://127.0.0.1:{port}/probe"

    async def fetch():
        async with httpx.AsyncClient(trust_env=False) as session:
            (await session.get(url, timeout=5)).raise_for_status()

    async def main():
        with public_egress():
            # anyio dials in a task group, so the refusal arrives grouped.
            with pytest.raises(ExceptionGroup) as blocked:
                await fetch()
            assert blocked.group_contains(ValueError, match="Private destination")
            # An inner call with its own owner allowance follows its own policy.
            with public_egress(allow_private=True):
                await asyncio.gather(fetch())

    asyncio.run(main())
    assert len(hits) == 1
