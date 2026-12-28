"""What a machine asks for over HTTPS. No Home Assistant imports.

It asks common.lgthinq.com where its servers are, fetches the CA to trust, and has a certificate of its own signed.
"""

from __future__ import annotations

import asyncio
import logging
import re
import ssl
from collections.abc import Awaitable, Callable

from aiohttp import web

from .certs import Authority, sign_request
from .const import BROKER_PORT, BROKERS, SETUP_PORT
from .protocol import UUID

_LOGGER = logging.getLogger(__name__)
LG_PORT = 443
REQUEST = re.compile(r"-----BEGIN ([A-Z ]*)REQUEST-----.+?-----END \1REQUEST-----", re.DOTALL)


class EnrollServer:
    """Listens all the time, because machines fetch the CA again after a power cut. Port 443 only during a Wi-Fi setup."""

    def __init__(self, authority: Authority, port: int, mqtt_port: int, seen: Callable[[str, str | None], None]) -> None:
        """`seen` is told about each step, with the id of the machine where it is known."""
        self._authority, self._seen = authority, seen
        self._port, self._mqtt_port = port, mqtt_port
        self.server: str | None = None  # our own name, for machines that get to know us in a Wi-Fi setup
        self.broker: str | None = None  # the name of LG's broker that redirected machines ask for
        self._runner: web.AppRunner | None = None
        self._setup: web.TCPSite | None = None

    async def start(self, context: ssl.SSLContext) -> None:
        """Raises OSError if the port is taken."""
        self._context = context
        app = web.Application(client_max_size=64 * 1024, middlewares=[self._others])
        app.add_routes([
            web.get("/route", self._route),
            web.get("/route/certificate", self._trust),
            web.post("/device/{did}/certificate", self._certificate),
        ])
        runner = web.AppRunner(app, access_log=None, shutdown_timeout=1)
        await runner.setup()
        try:
            await web.TCPSite(runner, None, self._port, ssl_context=context).start()
        except OSError:
            await runner.cleanup()
            raise
        self._runner = runner

    async def open_setup_port(self) -> None:
        """Raises OSError if the port is taken."""
        if self._setup is None and self._runner is not None:
            site = web.TCPSite(self._runner, None, SETUP_PORT, ssl_context=self._context)
            await site.start()
            self._setup = site

    async def close_setup_port(self) -> None:
        """Close it again."""
        if self._setup is not None:
            site, self._setup = self._setup, None
            await site.stop()

    async def stop(self) -> None:
        """Close the ports."""
        self._setup = None
        if self._runner is not None:
            runner, self._runner = self._runner, None
            await runner.cleanup()

    @web.middleware
    async def _others(self, request: web.Request, handler: Callable[[web.Request], Awaitable[web.StreamResponse]]) -> web.StreamResponse:
        try:
            return await handler(request)
        except web.HTTPNotFound:
            path = UUID.sub("<id>", request.path.lower())[:80]
            self._seen(f"asked for something unknown: {request.method} {path}", None)
            raise

    async def _route(self, request: web.Request) -> web.Response:
        assert request.transport is not None
        port = request.transport.get_extra_info("sockname")[1]
        host = request.host.split(":")[0].lower()
        if host.endswith(".lgthinq.com") and port != SETUP_PORT:
            # Redirected by the router: it gets the answer LG would give
            region = next((r for r in BROKERS if host.startswith(r) or self.broker == BROKERS[r]), "aic")
            answer = {
                "apiServer": f"https://{region}-common.lgthinq.com:{LG_PORT}",
                "mqttServer": f"ssl://{self.broker or BROKERS[region]}:{BROKER_PORT}",
                "httpsServer": f"https://{region}-mclip.lgthinq.com:{LG_PORT}",
            }
            self._seen("asked where its server is (redirected)", None)
        elif self.server is None:
            raise web.HTTPNotFound
        else:
            answer = {"apiServer": f"https://{self.server}:{self._port}", "mqttServer": f"ssl://{self.server}:{self._mqtt_port}"}
            self._seen("asked where its server is", None)
        return _answer(answer)

    async def _trust(self, request: web.Request) -> web.Response:
        if not request.query.get("name"):
            return _answer(["common-server", "aws-iot"])
        self._seen("fetched the certificate authority", None)
        return _answer({"certificatePem": self._authority["certificate"]})

    async def _certificate(self, request: web.Request) -> web.Response:
        text = (await request.text()).replace("\\n", "\n").replace("\\r", "").replace("\r", "")
        try:
            if (found := REQUEST.search(text)) is None:
                raise ValueError("there is none in the message")
            signed = await asyncio.to_thread(sign_request, self._authority, found[0] + "\n")
        except ValueError as err:
            _LOGGER.warning("Couldn't sign a machine's certificate request: %s", err)
            self._seen("sent a certificate request that couldn't be signed", None)
            return web.json_response({"resultCode": "9999", "result": {}}, status=400)
        self._seen("got its certificate", request.match_info["did"])
        return _answer({"certificatePem": signed})


def _answer(result: object) -> web.Response:
    return web.json_response({"resultCode": "0000", "result": result})
