#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["aiohttp==3.13.*", "playwright==1.66.*"]
# ///
"""Install and open the app on a Home Assistant OS system, through its HTTP API only."""

import argparse
import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from datetime import datetime
import hashlib
import html
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any
from urllib.parse import urlsplit

import aiohttp
from playwright.async_api import Error as PlaywrightError
from playwright.async_api import Frame, Locator, Page, async_playwright
from playwright.async_api import TimeoutError as PlaywrightTimeoutError

APP = "pi_roam"
REPOSITORY = "https://github.com/balloobbot/home-assistant-app-pi-roam"
ATTEMPTS = 3
ANSWER_MS = 180_000
RESTART_SECONDS = 120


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
            await self.connect()
        except BaseException:
            await self._session.close()
            raise
        return self

    async def __aexit__(self, *_: object) -> None:
        await self._session.close()

    async def connect(self) -> None:
        """Open the WebSocket. It closes when no command reads from it for a minute."""
        self._ws = await self._session.ws_connect(
            f"{self.url}/api/websocket", heartbeat=30, max_msg_size=0
        )
        self.version = (await self._ws.receive_json())["ha_version"]
        await self._ws.send_json({"type": "auth", "access_token": self._token})
        if (await self._ws.receive_json())["type"] != "auth_ok":
            raise HAError("Home Assistant refused the token")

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

    async def state(self, entity_id: str) -> dict[str, Any]:
        """Return the state of an entity."""
        async with self._session.get(
            f"{self.url}/api/states/{entity_id}",
            headers={"Authorization": f"Bearer {self._token}"},
        ) as response:
            if not response.ok:
                raise HAError(f"{entity_id}: {response.status} {await response.text()}")
            return await response.json()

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


class Ingress:
    """The app in a headless browser, below its ingress address, and what the browser reports."""

    def __init__(self, page: Page, url: str) -> None:
        self.page = page
        self.url = url
        self.console: list[str] = []
        self.requests: list[str] = []
        # Address: the number of failed requests when it last loaded.
        self.loaded: dict[str, int] = {}
        self.failed: list[str] = []
        self.sockets: list[str] = []

    @property
    def frame(self) -> Frame:
        """The app's frame."""
        return self.page.frames[1]

    def watch(self) -> None:
        """Record what the browser reports."""
        context = self.page.context
        context.on("console", lambda m: self.console.append(f"{m.type}: {m.text}"))
        context.on("weberror", lambda e: self.console.append(f"uncaught: {e.error}"))
        context.on("request", lambda r: self.requests.append(r.url))
        context.on(
            "requestfinished",
            lambda r: self.loaded.update({r.url: len(self.failed)}),
        )
        context.on(
            "requestfailed",
            lambda r: self.failed.append(f"{r.failure} {r.method} {r.url}"),
        )
        context.on(
            "response",
            lambda r: self.failed.append(f"{r.status} {r.request.method} {r.url}")
            if r.status >= 400
            else None,
        )

        def on_socket(socket: Any) -> None:
            self.sockets.append(f"open {socket.url}")
            socket.on("close", lambda _: self.sockets.append(f"close {socket.url}"))
            socket.on(
                "socketerror", lambda e: self.sockets.append(f"error {e} {socket.url}")
            )

        self.page.on("websocket", on_socket)

    def problems(self) -> list[str]:
        """Return the reports that show a fault.

        The page leaves for its sign-in page while it still loads. Chromium then aborts its requests,
        and the page after the sign-in loads the same addresses again.
        """
        failed = [
            line
            for at, line in enumerate(self.failed)
            if "net::ERR_ABORTED" not in line
            or self.loaded.get(line.rsplit(" ", 1)[1], 0) <= at
        ]
        inside = (self.url, self.url.replace("http", "ws", 1), "data:", "blob:")
        opened = [line.split(" ", 1)[1] for line in self.sockets if line.startswith("open ")]
        outside = [
            f"outside ingress: {url}"
            for url in [*self.requests, *opened]
            if not url.startswith(inside) and url != self.page.url
        ]
        errors = [line for line in self.console if line.startswith(("error:", "uncaught:"))]
        return [
            *errors,
            *failed,
            *outside,
            *(line for line in self.sockets if line.startswith("error ")),
        ]

    def clean(self, text: str) -> str:
        """Hide the ingress token."""
        return text.replace(urlsplit(self.url).path.rstrip("/").rsplit("/", 1)[1], "TOKEN")

    def save(self, out: Path) -> None:
        """Write the reports to files."""
        for name in ("console", "failed", "sockets"):
            text = "".join(f"{line}\n" for line in getattr(self, name))
            (out / f"{name}.log").write_text(self.clean(text))


def out_folder(args: argparse.Namespace) -> Path:
    """Make the folder for the results."""
    out = args.out or Path(__file__).parent / "out" / f"{datetime.now():%Y%m%d-%H%M%S}"
    out.mkdir(parents=True, exist_ok=True)
    return out


@asynccontextmanager
async def open_ingress(ha: HA, args: argparse.Namespace) -> AsyncIterator[Ingress]:
    """Open the app as the frontend does: in a frame, with an ingress session."""
    app = await ha.supervisor("get", f"/addons/{args.app}/info")
    if not app["ingress_url"]:
        raise HAError(f"{args.app} has no ingress address")
    session = (await ha.supervisor("post", "/ingress/session"))["session"]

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
        page = await context.new_page()
        ingress = Ingress(page, f"{ha.url}{app['ingress_url']}")
        ingress.watch()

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
        try:
            yield ingress
        finally:
            await browser.close()


async def open_app(ha: HA, args: argparse.Namespace) -> None:
    """Open the app in a headless browser and save what it shows and reports."""
    out = out_folder(args)
    async with open_ingress(ha, args) as ingress:
        await asyncio.sleep(args.wait)
        await ingress.page.screenshot(path=out / "screenshot.png")
        frame = ingress.frame
        result = {
            "frame": ingress.clean(frame.url),
            "title": await frame.title(),
            "secure_context": await frame.evaluate("isSecureContext"),
            "text": (await frame.inner_text("body"))[:500],
        }

    (out / "result.json").write_text(json.dumps(result, indent=2) + "\n")
    ingress.save(out)
    print(json.dumps(result, indent=2))
    print(f"{len(ingress.console)} console messages, {len(ingress.failed)} failed requests")
    print(f"Saved in {out}")


def sun_matches(answer: str, state: dict[str, Any]) -> bool:
    """Tell if an answer gives the state of the sun and its next rising, to the second."""
    return (
        state["state"].replace("_", " ") in answer.replace("_", " ").lower()
        and state["attributes"]["next_rising"][:19] in answer
    )


class Check:
    """The steps of the `check` command. A step returns its evidence or raises an error."""

    def __init__(self, ha: HA, ingress: Ingress, args: argparse.Namespace, out: Path) -> None:
        self.ha = ha
        self.ingress = ingress
        self.app = args.app
        self.out = out
        self.model_url = args.model_url
        self.model = args.model_id
        self.reasoning = args.model_reasoning
        self.key = args.model_key_file.read_text().strip()
        # Pi Roam names a compatible provider after the host of its address.
        self.provider = urlsplit(args.model_url).netloc
        self.failed = 0

    @property
    def frame(self) -> Frame:
        """The app's frame."""
        return self.ingress.frame

    async def run(self, name: str, step: Callable[[], Awaitable[str]]) -> None:
        """Run a step, print its result and save a screenshot."""
        started = time.monotonic()
        try:
            evidence, result = await step(), "PASS"
        except (HAError, PlaywrightError, OSError, aiohttp.ClientError) as err:
            evidence, result = " ".join(str(err).split()), "FAIL"
            self.failed += 1
        # Playwright's errors hold the text that it typed.
        evidence = self.ingress.clean(evidence).replace(self.key, "KEY")
        seconds = time.monotonic() - started
        print(f"{result} {name} ({seconds:.1f} s): {evidence}", flush=True)
        file = re.sub(r"\W+", "-", name.lower())
        await self.ingress.page.screenshot(path=self.out / f"{file}.png")

    async def reveal(self, wanted: Locator, opener: Locator) -> None:
        """Show `wanted`. Press `opener` only if needed: the page remembers open lists."""
        await wanted.or_(opener).first.wait_for()
        if not await wanted.first.is_visible():
            await opener.first.click()
        await wanted.first.wait_for()

    async def open_thing(self, name: str, group: str | None = None) -> None:
        """Open the Settings of a thing. Two or more things of a kind are in a group."""
        await self.frame.goto(f"{self.ingress.url}-/coding?app=pi.coding.app")
        wanted = self.frame.get_by_role("link", name=name, exact=True)
        shown = wanted
        if group:
            shown = wanted.or_(self.frame.get_by_text(group, exact=True))
        await self.reveal(shown, self.frame.get_by_role("button", name="Show all things"))
        if group:
            await self.reveal(wanted, self.frame.get_by_text(group, exact=True))
        await wanted.first.click()

    async def signed_in(self) -> str:
        """The page shows the owner."""
        welcome = self.frame.get_by_text(re.compile("^Welcome, "))
        await welcome.first.wait_for()
        text = await welcome.first.inner_text()
        await self.frame.locator('a[href*="modal=pi.chrome.me"]').click()
        await self.frame.get_by_text("Owner", exact=True).first.wait_for()
        return f"{text}, role Owner"

    async def mcp_server(self) -> str:
        """The MCP server of Home Assistant has tools."""
        await self.open_thing("Home Assistant")
        status = self.frame.get_by_text(re.compile(r"Connected · [1-9]\d* tools?"))
        await status.first.wait_for()
        return await status.first.inner_text()

    async def has_provider(self) -> bool:
        """Tell if the home page lists the provider."""
        await self.frame.goto(f"{self.ingress.url}?app=pi.home.app")
        await self.frame.get_by_text("Add provider", exact=True).wait_for()
        row = self.frame.locator("[data-home-provider]").filter(has_text=self.provider)
        try:
            await row.first.wait_for(timeout=5000)
        except PlaywrightTimeoutError:
            return False
        return True

    async def add_provider(self) -> str:
        """Add the provider and its model on the page if they are not there."""
        found = await self.has_provider()
        if not found:
            await self.frame.get_by_text("Add provider", exact=True).click()
            await self.frame.get_by_text("Compatible endpoint", exact=True).click()
            await self.frame.locator("[data-providers-make-address]").fill(self.model_url)
            await self.frame.locator("[data-providers-prompt=secret]").fill(self.key)
            await self.frame.locator("[data-providers-submit]").click()
            await self.frame.locator("[data-things-make-go]:enabled").click()
            await self.frame.get_by_role("dialog").wait_for(state="hidden")
        await self.open_thing(self.provider, "Model provider")
        await self.frame.locator("[data-providers-models-open]").click()
        add = self.frame.locator("[data-providers-add-model]")
        await add.wait_for()
        model = self.frame.locator(f'[data-providers-model="{self.model}"]')
        if not await model.count():
            await add.click()
            await self.frame.locator("[data-providers-new-model-id]").fill(self.model)
            if self.reasoning:
                await self.frame.get_by_role("checkbox", name="Reasoning").check()
            await self.frame.locator("[data-providers-new-model-add]").click()
        await model.wait_for()
        return f"{'found' if found else 'added'} {self.provider} with {self.model}"

    async def provider_kept(self) -> str:
        """The provider, its sign-in and its model are still there."""
        if not await self.has_provider():
            raise HAError(f"{self.provider} is gone")
        await self.open_thing(self.provider, "Model provider")
        await self.frame.locator('[data-providers-status="signedIn"]').wait_for()
        await self.frame.locator("[data-providers-models-open]").click()
        await self.frame.locator(f'[data-providers-model="{self.model}"]').wait_for()
        return f"{self.provider} is signed in and has {self.model}"

    async def ask(self, prompt: str) -> tuple[str, str]:
        """Ask the model in a new session. Return its answer and what it ran."""
        await self.frame.goto(f"{self.ingress.url}-/coding?app=pi.coding.app")
        picker = self.frame.locator("[data-providers-model-trigger]").first
        await picker.click()
        await self.ingress.page.keyboard.type(f"{self.provider} {self.model}")
        await self.frame.locator(f'[data-providers-model="{self.model}"]').first.click()
        # Another provider can cost money, so never send the prompt before the page shows this one.
        chosen = picker.filter(has_text=self.model).filter(has_text=self.provider)
        await chosen.wait_for()
        await self.frame.get_by_role("textbox").first.click()
        await self.ingress.page.keyboard.type(prompt)
        await self.ingress.page.keyboard.press("Enter")
        final = self.frame.locator('[data-transcript-answer="final"] [data-transcript-markdown]')
        stop = self.frame.locator("[data-composer-stop]")
        try:
            await final.first.wait_for(timeout=ANSWER_MS)
            await stop.wait_for(state="hidden", timeout=ANSWER_MS)
        except PlaywrightTimeoutError:
            if await stop.is_visible():
                await stop.click()
            raise
        ran = await self.frame.locator("[data-transcript-activity]").all_text_contents()
        return " ".join((await final.last.inner_text()).split()), "; ".join(ran)

    async def ask_sun(self) -> str:
        """The model reads an entity."""
        answer, ran = await self.ask(
            "What is the state of sun.sun in Home Assistant, and what is its next_rising "
            "attribute? Answer with the two values only."
        )
        sun = await self.ha.state("sun.sun")
        evidence = (
            f"answer {answer!r}, Home Assistant {sun['state']} "
            f"{sun['attributes']['next_rising']}, ran {ran!r}"
        )
        if not sun_matches(answer, sun):
            raise HAError(evidence)
        return evidence

    async def ask_command(self, command: str, question: str, expected: str) -> str:
        """The model runs a command. A model can guess the answer, so the page must show the run."""
        answer, ran = await self.ask(f"Run {command} and give me {question}.")
        evidence = f"answer {answer!r}, expected {expected}, ran {ran!r}"
        if not re.search(rf"(?<![\w.]){re.escape(expected)}(?![\w])", answer):
            raise HAError(evidence)
        if command not in ran:
            raise HAError(f"no run of the command: {evidence}")
        return evidence

    async def no_problems(self) -> str:
        """The page reported no faults."""
        if problems := self.ingress.problems():
            raise HAError("; ".join(problems))
        return (
            f"{len(self.ingress.requests)} requests, {len(self.ingress.failed)} aborted and "
            f"loaded again, {len(self.ingress.console)} console messages"
        )

    async def answers(self) -> None:
        """Wait until Pi Roam answers below its ingress address."""
        async with asyncio.timeout(RESTART_SECONDS):
            while not (await self.ingress.page.context.request.get(self.ingress.url)).ok:
                await asyncio.sleep(0.5)

    async def restart_server(self) -> str:
        """Pi Roam restarts from its command menu, and the open page connects again."""
        await self.frame.goto(f"{self.ingress.url}?app=pi.home.app")
        await self.frame.get_by_text("Add provider", exact=True).wait_for()
        await self.ingress.page.keyboard.press("Control+k")
        await self.ingress.page.keyboard.type("Restart server")
        await self.frame.locator('[data-command-row="Restart server"]').click()
        started = time.monotonic()
        await self.frame.get_by_role("dialog").get_by_role(
            "button", name="Restart", exact=True
        ).click()
        # Home Assistant opens the page's WebSocket also while Pi Roam is down. The page then hides
        # "Offline" for a moment, so first wait for an answer of Pi Roam.
        offline = self.frame.get_by_text("Offline", exact=True).first
        await offline.wait_for()
        await self.answers()
        await offline.wait_for(state="hidden")
        seconds = time.monotonic() - started
        return f"page connected again after {seconds:.1f} s; {await self.provider_kept()}"

    async def restart_app(self) -> str:
        """The app restarts through the Supervisor, and the page loads again."""
        await self.ha.connect()
        started = time.monotonic()
        await self.ha.supervisor("post", f"/addons/{self.app}/restart")
        await self.answers()
        await self.frame.goto(self.ingress.url)
        await self.frame.get_by_text(re.compile("^Welcome, ")).first.wait_for()
        seconds = time.monotonic() - started
        return f"page loaded after {seconds:.1f} s; {await self.provider_kept()}"


async def check(ha: HA, args: argparse.Namespace) -> None:
    """Use the app as its owner does, with a real model. It changes no device."""
    out = out_folder(args)
    async with open_ingress(ha, args) as ingress:
        steps = Check(ha, ingress, args, out)
        await steps.run("signed in", steps.signed_in)
        await steps.run("mcp server", steps.mcp_server)
        await steps.run("model provider", steps.add_provider)
        for attempt in range(1, ATTEMPTS + 1):
            await steps.run(f"read an entity {attempt}", steps.ask_sun)
        await steps.run(
            "rest proxy",
            lambda: steps.ask_command(
                "curl -s http://127.0.0.1:8098/api/config", "the value of version", ha.version
            ),
        )
        await steps.run(
            "no token in the environment",
            lambda: steps.ask_command(
                # The path of the token file is there on purpose; the token is not.
                'env | grep -c -E "^(SUPERVISOR|HASSIO)_TOKEN="',
                "the number that it prints",
                "0",
            ),
        )
        # A restart closes connections, so look at the reports before it.
        await steps.run("page reports", steps.no_problems)
        await steps.run("restart of pi roam", steps.restart_server)
        await steps.run("restart of the app", steps.restart_app)
        ingress.save(out)
    print(f"Saved in {out}")
    if steps.failed:
        raise HAError(f"{steps.failed} steps failed")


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
    command = commands.add_parser("check", help=check.__doc__)
    command.add_argument(
        "--model-url", required=True, help="address of an OpenAI compatible endpoint"
    )
    command.add_argument("--model-id", required=True)
    command.add_argument(
        "--model-reasoning",
        action="store_true",
        help="add the model as one that can reason; a model that is there stays as it is",
    )
    command.add_argument(
        "--model-key-file", type=Path, required=True, help="file with only the API key"
    )
    command.add_argument("--out", type=Path, help="folder for the results")
    command.set_defaults(run=check)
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
