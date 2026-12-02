"""The dashboard listens on this machine only, and a web page on another site
must not be able to use the browser to reach it.

The promise covers every route, including ones added later: a request whose
Host does not name this machine is refused, and a request that changes
something, or goes to the API at all, is refused unless the dashboard's own
pages sent it.

Nothing here calls a real route. The check is one layer around the whole
application, so the tests prove two things instead: that the layer refuses
before it hands a request on (against a stand-in application), and that it is
the outermost layer of the real one (probed on a path no route owns). If the
layer were removed, a sweep over the real write routes would run them.
"""

import pytest
from missioncache_dashboard import server
from starlette.applications import Starlette
from starlette.responses import PlainTextResponse
from starlette.routing import Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

FOREIGN_PAGE = {"origin": "http://evil.example", "sec-fetch-site": "cross-site"}
NO_ROUTE = "/api/no-such-route"
WRITES = ["POST", "PUT", "PATCH", "DELETE"]


def _rebound(host):
    """What a browser sends from a page whose own domain points at 127.0.0.1."""
    return {"host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"}


@pytest.fixture
def stand_in():
    """The guard around an application that records every request it gets."""
    reached = []

    async def handler(request):
        reached.append(f"{request.method} {request.url.path}")
        return PlainTextResponse("ok")

    async def socket(websocket):
        reached.append("WS")
        await websocket.accept()
        await websocket.close()

    methods = ["GET", *WRITES]
    inner = Starlette(routes=[
        Route("/page", handler, methods=methods),
        Route("/api/thing", handler, methods=methods),
        WebSocketRoute("/ws", socket),
    ])
    client = TestClient(server._LocalRequestsOnly(inner), base_url="http://localhost:8787")
    return client, reached


@pytest.mark.parametrize("method", WRITES)
@pytest.mark.parametrize("path", ["/page", "/api/thing"])
def test_a_page_on_another_site_cannot_send_a_write(stand_in, method, path):
    client, reached = stand_in
    response = client.request(method, path, headers=FOREIGN_PAGE)
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "CROSS_ORIGIN"
    assert reached == [], "the write must be refused before it runs"


@pytest.mark.parametrize("method", ["GET", *WRITES])
@pytest.mark.parametrize("host", [
    "evil.example:8787",
    "localhost.evil.example:8787",      # a local name is only the start of it
    "evil-localhost:8787",
    "127.0.0.1.evil.example:8787",
    "localhost:8787@evil.example",      # the port part is not a number
    "localhost:evil.example",
    "[::1]:8787",
    "",
])
def test_a_host_header_that_is_not_this_machine_is_refused(stand_in, method, host):
    """DNS rebinding: the page's own domain resolves to 127.0.0.1, so the
    browser sees one origin and sends no cross-site signal at all."""
    client, reached = stand_in
    response = client.request(method, "/api/thing", headers=_rebound(host))
    assert response.status_code == 403
    assert response.json()["detail"]["code"] == "BAD_HOST"
    assert reached == []


@pytest.mark.parametrize("headers", [
    {"origin": "http://localhost:3000", "sec-fetch-site": "same-site"},
    {"origin": "http://localhost:3000"},     # an older browser: the port alone tells
    {"origin": "http://evil.example"},
    {"origin": "https://localhost:8787"},
    {"origin": "null"},
])
def test_another_origin_cannot_send_a_write(stand_in, headers):
    """A page served from another local port is a different origin."""
    client, reached = stand_in
    assert client.post("/api/thing", headers=headers).status_code == 403
    assert reached == []


def test_a_page_on_another_site_cannot_make_the_api_do_work(stand_in):
    """A read needs no CORS preflight either, and some reads do work (the
    agenda runs the user's calendar command), so an <img> must not reach one."""
    client, reached = stand_in
    assert client.get("/api/thing", headers={"sec-fetch-site": "cross-site"}).status_code == 403
    assert client.get("/api/thing", headers={"origin": "http://evil.example"}).status_code == 403
    assert reached == []


def test_a_link_on_another_site_can_still_open_the_dashboard(stand_in):
    """Pages are not the API: following a link to the dashboard is fine."""
    client, reached = stand_in
    assert client.get("/page", headers={"sec-fetch-site": "cross-site"}).status_code == 200
    assert reached == ["GET /page"]


@pytest.mark.parametrize("host", ["localhost:8787", "127.0.0.1:8787", "localhost:9999", "LOCALHOST:8787", "localhost"])
def test_the_dashboard_s_own_pages_can_read_and_write_on_any_port(stand_in, host):
    client, reached = stand_in
    write = {"host": host, "origin": f"http://{host}", "sec-fetch-site": "same-origin"}
    read = {"host": host, "sec-fetch-site": "same-origin"}
    assert client.post("/api/thing", headers=write).status_code == 200
    assert client.get("/api/thing", headers=read).status_code == 200
    assert reached == ["POST /api/thing", "GET /api/thing"]


def test_hooks_and_scripts_can_read_and_write(stand_in):
    """The hooks, the statusline and curl send neither browser header."""
    client, reached = stand_in
    assert client.post("/api/thing").status_code == 200
    assert client.get("/api/thing").status_code == 200
    assert reached == ["POST /api/thing", "GET /api/thing"]


# The test client names its own host on a WebSocket, so these say it outright.
OWN_HOST = {"host": "localhost:8787"}


class TestWebSockets:
    """A WebSocket gets no CORS check from the browser at all."""

    def test_another_site_is_refused(self, stand_in):
        client, reached = stand_in
        refused = pytest.raises(WebSocketDisconnect)
        with refused, client.websocket_connect("/ws", headers={**OWN_HOST, "origin": "http://evil.example"}):
            pass
        assert reached == []

    def test_a_host_that_is_not_this_machine_is_refused(self, stand_in):
        client, reached = stand_in
        refused = pytest.raises(WebSocketDisconnect)
        with refused, client.websocket_connect("/ws", headers=_rebound("evil.example:8787")):
            pass
        assert reached == []

    def test_the_dashboard_s_own_pages_connect(self, stand_in):
        client, reached = stand_in
        with client.websocket_connect("/ws", headers={**OWN_HOST, "origin": "http://localhost:8787"}):
            pass
        assert reached == ["WS"]


class TestFraming:
    """A page inside another site's frame runs as the dashboard: its own
    requests pass every check above, and its buttons can be put under a
    visitor's click. So no other site may frame it."""

    def test_every_answer_refuses_to_be_framed_by_another_site(self, stand_in):
        client, _ = stand_in
        for response in (client.get("/page"), client.get("/api/thing"), client.post("/api/thing")):
            assert response.headers["x-frame-options"] == "SAMEORIGIN"
            assert response.headers["content-security-policy"] == "frame-ancestors 'self'"

    def test_a_link_from_another_site_gets_the_page_with_that_refusal(self, stand_in):
        """The document itself is served, so the browser is what blocks the frame."""
        client, _ = stand_in
        response = client.get("/page", headers={"sec-fetch-site": "cross-site", "sec-fetch-dest": "iframe"})
        assert response.status_code == 200
        assert response.headers["x-frame-options"] == "SAMEORIGIN"


class TestTheRealApplication:
    """Probed on a path no route owns, so no handler can run."""

    @pytest.fixture
    def client(self):
        # No `with`: the lifespan (database boot, background sync) stays off.
        return TestClient(server.app, base_url="http://localhost:8787")

    def test_the_guard_is_the_outermost_layer(self):
        """Every route sits behind it, whichever is added next."""
        assert server.app.user_middleware[0].cls is server._LocalRequestsOnly

    def test_a_foreign_write_is_refused_before_routing(self, client):
        response = client.post(NO_ROUTE, headers=FOREIGN_PAGE)
        assert response.status_code == 403, "a 404 here means the router saw the request"

    def test_a_foreign_read_of_the_api_is_refused_before_routing(self, client):
        assert client.get(NO_ROUTE, headers={"sec-fetch-site": "cross-site"}).status_code == 403

    def test_a_foreign_host_is_refused_before_routing(self, client):
        assert client.get(NO_ROUTE, headers=_rebound("evil.example:8787")).status_code == 403

    def test_this_machine_gets_through_to_the_router(self, client):
        assert client.post(NO_ROUTE).status_code == 404
        assert client.get(NO_ROUTE, headers={"host": "127.0.0.1:9999"}).status_code == 404

    def test_its_answers_refuse_to_be_framed_by_another_site(self, client):
        assert client.get(NO_ROUTE).headers["x-frame-options"] == "SAMEORIGIN"

    def test_a_save_over_a_settings_file_that_cannot_be_read_is_a_409(self):
        """The handler alone, so no settings route runs against a real file."""
        import asyncio
        import json

        from missioncache_dashboard.lib import config

        answer = asyncio.run(server._config_unreadable(None, config.ConfigUnreadable("the file is not JSON")))
        assert answer.status_code == 409
        assert json.loads(answer.body)["detail"]["code"] == "CONFIG_UNREADABLE"
