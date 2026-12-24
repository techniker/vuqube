"""Switching the dish off over HTTP, against a local server."""
import asyncio
import logging

import pytest
from aiohttp import web

from vuqube import power
from vuqube.errors import PowerSwitchFailed


def request(handler, path="/off?key=hunter2"):
    async def main():
        app = web.Application()
        app.router.add_route("*", "/{name}", handler)
        runner = web.AppRunner(app)
        await runner.setup()
        site = web.TCPSite(runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        try:
            await power.http_off(f"http://127.0.0.1:{port}{path}")
        finally:
            await runner.cleanup()
    asyncio.run(main())


def test_the_url_is_posted_to():
    seen = []

    async def handler(request):
        seen.append((request.method, request.path_qs))
        return web.Response()
    request(handler)
    assert seen == [("POST", "/off?key=hunter2")]


@pytest.mark.parametrize("status", [302, 401, 500])
def test_other_answers_are_no_confirmation_and_redirects_are_not_followed(status):
    seen = []

    async def handler(request):
        seen.append(request.path)
        return web.Response(status=status, headers={"Location": "/elsewhere"})
    with pytest.raises(PowerSwitchFailed, match=str(status)):
        request(handler)
    assert seen == ["/off"]


def test_a_slow_switch_is_given_up(monkeypatch):
    monkeypatch.setattr(power, "TIMEOUT", 0.05)

    async def handler(request):
        await asyncio.sleep(0.5)
        return web.Response()
    with pytest.raises(PowerSwitchFailed):
        request(handler)


@pytest.mark.parametrize("url", ["http://user:hunter2@127.0.0.1:1/off", "hunter2", "http://[hunter2"])
def test_an_unreachable_switch_does_not_reveal_the_url(url, caplog):
    caplog.set_level(logging.DEBUG)
    with pytest.raises(PowerSwitchFailed) as error:
        asyncio.run(power.http_off(url))
    assert "hunter2" not in str(error.value) + caplog.text
    assert error.value.__cause__ is None and error.value.__suppress_context__
