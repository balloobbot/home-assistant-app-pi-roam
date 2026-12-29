#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["aiohttp==3.13.*", "playwright==1.66.*"]
# ///
"""Install and open the app on a Home Assistant OS system, through its HTTP API only."""

import argparse
import asyncio
from datetime import datetime
import hashlib
import html
import json
import os
from pathlib import Path
import sys
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from playwright.async_api import async_playwright

APP = "pi_roam"
REPOSITORY = "https://github.com/balloobbot/home-assistant-app-pi-roam"


class HAError(Exception):
    """Home Assistant or the Supervisor refused a command."""


class HA:
    """A WebSocket and HTTP connection to Home Assistant."""

    def __init__(self, url: str, token: str, insecure: bool) -> None:
        self.url = url.rstrip("/")
        self._token = token
        self._ssl = not insecure
        self._id = 0

    async def __aenter__(self) -> "HA":
        # aiohttp's own resolver does not know .local names.
        connector = aiohttp.TCPConnector(
            resolver=aiohttp.ThreadedResolver(), ssl=self._ssl
        )
        self._session = aiohttp.ClientSession(connector=connector)
        try:
            self._ws = await self._session.ws_connect(
                f"{self.url}/api/websocket", heartbeat=30, max_msg_size=0
            )
            self.version = (await self._ws.receive_json())["ha_version"]
            await self._ws.send_json({"type": "auth", "access_token": self._token})
            if (await self._ws.receive_json())["type"] != "auth_ok":
                raise HAError("Home Assistant refused the token")
        except BaseException:
            await self._session.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._session.close()

    async def command(self, type_: str, **fields: Any) -> Any:
        """Send a WebSocket command and return its result."""
        self._id += 1
        await self._ws.send_json({"id": self._id, "type": type_, **fields})
        while True:
            message = await self._ws.receive_json()
            if message["id"] == self._id and message["type"] == "result":
                break
        if not message["success"]:
            raise HAError(f"{type_}: {message['error']['message']}")
        return message["result"]

    async def supervisor(
        self, method: str, endpoint: str, data: dict[str, Any] | None = None
    ) -> Any:
        """Call the Supervisor. A build can take many minutes, so there is no time limit."""
        fields = {"data": data} if data is not None else {}
        try:
            return await self.command(
                "supervisor/api",
                endpoint=endpoint,
                method=method,
                timeout=None,
                **fields,
            )
        except HAError as err:
            raise HAError(f"{method} {endpoint}: {err}") from None

    async def free_memory_mb(self) -> float:
        """Return the available memory of the host. Core sends it every 5 seconds."""
        await self.command("hardware/subscribe_system_status")
        subscription = self._id
        async with asyncio.timeout(15):
            while True:
                message = await self._ws.receive_json()
                if message["id"] == subscription and message["type"] == "event":
                    return message["event"]["memory_free_mb"]

    async def logs(self, path: str, lines: int) -> str:
        """Return the last lines of a log."""
        async with self._session.get(
            f"{self.url}/api/hassio/{path}/logs",
            headers={
                "Authorization": f"Bearer {self._token}",
                "Range": f"entries=:-{lines}:{lines}",
            },
        ) as response:
            text = await response.text()
            if not response.ok:
                raise HAError(f"{path}/logs: {response.status} {text}")
            return text


def repository(branch: str) -> str:
    """Return the repository address as the store keeps it."""
    return f"{REPOSITORY}#{branch}"


def repository_slug(branch: str) -> str:
    """Return the store's slug of the repository, the prefix of the app's slug."""
    return hashlib.sha1(repository(branch).lower().encode()).hexdigest()[:8]


async def info(ha: HA, args: argparse.Namespace) -> None:
    """Print the versions and the free resources of the system."""
    print(f"Home Assistant  {ha.version}")
    system = await ha.supervisor("get", "/info")
    host = await ha.supervisor("get", "/host/info")
    print(f"Supervisor      {system['supervisor']}")
    print(f"System          {host['operating_system']} on {system['machine']}")
    print(f"Architecture    {system['arch']}")
    print(f"Disk            {host['disk_free']} GB free of {host['disk_total']} GB")
    print(f"Memory          {await ha.free_memory_mb():.0f} MB available")


async def install(ha: HA, args: argparse.Namespace) -> None:
    """Install the app, or build it again, then start it and print its log."""
    app = args.app
    repositories = await ha.supervisor("get", "/store/repositories")
    if any(repo["source"] == repository(args.branch) for repo in repositories):
        await ha.supervisor("post", "/store/reload")
    else:
        print(f"Adding {repository(args.branch)}")
        await ha.supervisor(
            "post", "/store/repositories", {"repository": repository(args.branch)}
        )

    store = await ha.supervisor("get", f"/store/addons/{app}")
    try:
        if not store["installed"]:
            print(f"Installing {app} {store['version_latest']}")
            await ha.supervisor("post", f"/store/addons/{app}/install")
        elif store["update_available"]:
            print(f"Updating {app} to {store['version_latest']}")
            await ha.supervisor("post", f"/store/addons/{app}/update")
        else:
            # The Supervisor sees no update when only the image's contents changed.
            print(f"Rebuilding {app} {store['version']}")
            await ha.supervisor("post", f"/addons/{app}/rebuild")
    except HAError:
        # The build's output is only in the Supervisor's log.
        print(await ha.logs("supervisor", 100), file=sys.stderr)
        raise

    if (await ha.supervisor("get", f"/addons/{app}/info"))["state"] != "started":
        print("Starting")
        await ha.supervisor("post", f"/addons/{app}/start")
    # An app that cannot run reports "started" first and ends a few seconds later.
    await asyncio.sleep(args.settle)
    state = (await ha.supervisor("get", f"/addons/{app}/info"))["state"]
    print(await ha.logs(f"addons/{app}", 100))
    print(f"State: {state}")
    if state != "started":
        raise HAError("the app does not run")


async def open_app(ha: HA, args: argparse.Namespace) -> None:
    """Open the app in a headless browser and save what it shows and reports."""
    app = await ha.supervisor("get", f"/addons/{args.app}/info")
    if not app["ingress_url"]:
        raise HAError(f"{args.app} has no ingress address")
    session = (await ha.supervisor("post", "/ingress/session"))["session"]

    out: Path = args.out or Path(__file__).parent / "out" / f"{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    console: list[str] = []
    failed: list[str] = []
    sockets: list[str] = []

    async with async_playwright() as playwright:
        # The outer page is a made-up answer, so Chromium sees it as public and blocks its
        # requests to a local address.
        browser = await playwright.chromium.launch(
            args=["--disable-features=LocalNetworkAccessChecks"]
        )
        context = await browser.new_context(ignore_https_errors=args.insecure)
        await context.add_cookies(
            [
                {
                    "name": "ingress_session",
                    "value": session,
                    "domain": urlsplit(ha.url).hostname,
                    "path": "/api/hassio_ingress/",
                    "sameSite": "Strict",
                    "secure": ha.url.startswith("https:"),
                }
            ]
        )
        context.on("console", lambda m: console.append(f"{m.type}: {m.text}"))
        context.on("weberror", lambda e: console.append(f"uncaught: {e.error}"))
        context.on(
            "requestfailed",
            lambda r: failed.append(f"{r.failure} {r.method} {r.url}"),
        )
        context.on(
            "response",
            lambda r: failed.append(f"{r.status} {r.request.method} {r.url}")
            if r.status >= 400
            else None,
        )
        page = await context.new_page()

        def on_socket(socket: Any) -> None:
            sockets.append(f"open {socket.url}")
            socket.on("close", lambda _: sockets.append(f"close {socket.url}"))
            socket.on("socketerror", lambda e: sockets.append(f"error {e} {socket.url}"))

        page.on("websocket", on_socket)

        # The frontend shows an app in a frame without a sandbox, on its own origin.
        frame_url = f"{ha.url}/app-frame-test"
        src = html.escape(app["ingress_url"])
        await page.route(
            frame_url,
            lambda route: route.fulfill(
                content_type="text/html",
                body="<!doctype html><style>html,body,iframe{margin:0;border:0;"
                f'width:100%;height:100%}}</style><iframe src="{src}"></iframe>',
            ),
        )
        await page.goto(frame_url)
        await asyncio.sleep(args.wait)
        await page.screenshot(path=out / "screenshot.png")
        frame = page.frames[1]
        result = {
            "frame": frame.url,
            "title": await frame.title(),
            "secure_context": await frame.evaluate("isSecureContext"),
            "text": (await frame.inner_text("body"))[:500],
        }
        await browser.close()

    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    for name, lines in (("console", console), ("failed", failed), ("sockets", sockets)):
        (out / f"{name}.log").write_text("".join(f"{line}\n" for line in lines))
    print(json.dumps(result, indent=2))
    print(f"{len(console)} console messages, {len(failed)} failed requests")
    print(f"Saved in {out}")


async def logs(ha: HA, args: argparse.Namespace) -> None:
    """Print the app's log."""
    print(await ha.logs(f"addons/{args.app}", args.lines))


async def uninstall(ha: HA, args: argparse.Namespace) -> None:
    """Remove the app with its data, and the repository."""
    installed = (await ha.supervisor("get", f"/store/addons/{args.app}"))["installed"]
    if installed:
        await ha.supervisor(
            "post", f"/addons/{args.app}/uninstall", {"remove_config": True}
        )
    await ha.supervisor("delete", f"/store/repositories/{repository_slug(args.branch)}")
    print("Removed the app, its data and the repository")


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """Parse the command line."""
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--access",
        type=Path,
        default=os.environ.get("HA_ACCESS"),
        required="HA_ACCESS" not in os.environ,
        help="JSON file with `url` and `token` (default: $HA_ACCESS)",
    )
    parser.add_argument("--url", help="use this address, not the one in the file")
    parser.add_argument("--branch", default="initial", help="branch of the repository")
    parser.add_argument(
        "--insecure", action="store_true", help="accept any HTTPS certificate"
    )
    commands = parser.add_subparsers(required=True)
    commands.add_parser("info", help=info.__doc__).set_defaults(run=info)
    command = commands.add_parser("install", help=install.__doc__)
    command.add_argument(
        "--settle", type=float, default=15, help="seconds before the last check"
    )
    command.set_defaults(run=install)
    command = commands.add_parser("open", help=open_app.__doc__)
    command.add_argument("--wait", type=float, default=10, help="seconds")
    command.add_argument("--out", type=Path, help="folder for the results")
    command.set_defaults(run=open_app)
    command = commands.add_parser("logs", help=logs.__doc__)
    command.add_argument("--lines", type=int, default=100)
    command.set_defaults(run=logs)
    commands.add_parser("uninstall", help=uninstall.__doc__).set_defaults(run=uninstall)
    args = parser.parse_args(argv)
    args.app = f"{repository_slug(args.branch)}_{APP}"
    return args


async def main(args: argparse.Namespace) -> None:
    """Run the command."""
    access = json.loads(Path(args.access).read_text())
    async with HA(args.url or access["url"], access["token"], args.insecure) as ha:
        await args.run(ha, args)


if __name__ == "__main__":
    try:
        asyncio.run(main(parse()))
    except (HAError, OSError, aiohttp.ClientError) as err:
        sys.exit(f"Error: {err}")
