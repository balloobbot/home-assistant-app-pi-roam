#!/usr/bin/env -S uv run --script
# /// script
# requires-python = ">=3.13"
# dependencies = ["aiohttp==3.13.*", "playwright==1.66.*", "pytest", "pytest-asyncio"]
# ///
"""Test ha.py against a fake Home Assistant."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

from aiohttp import web
from aiohttp.test_utils import TestServer
import ha
import pytest

TOKEN = "good-token"
SLUG = f"{ha.repository_slug('initial')}_pi_roam"
INGRESS = "/api/hassio_ingress/abc/"


class Fake:
    """The parts of Core and the Supervisor that ha.py uses."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []
        self.repositories: list[str] = []
        self.installed = False
        self.update = False
        self.state = "stopped"
        self.state_after_start = "started"
        self.build_fails = False
        self.app = web.Application()
        self.app.router.add_get("/api/websocket", self.websocket)
        self.app.router.add_get("/api/hassio/{path:.+}/logs", self.logs)
        self.app.router.add_get(INGRESS, self.ingress)

    async def websocket(self, request: web.Request) -> web.WebSocketResponse:
        ws = web.WebSocketResponse()
        await ws.prepare(request)
        await ws.send_json({"type": "auth_required", "ha_version": "2027.1.0"})
        good = (await ws.receive_json())["access_token"] == TOKEN
        await ws.send_json({"type": "auth_ok" if good else "auth_invalid"})
        async for message in ws:
            command = json.loads(message.data)
            reply = {"id": command["id"], "type": "result", "success": True}
            if command["type"] == "hardware/subscribe_system_status":
                await ws.send_json(reply | {"result": None})
                event = {"memory_free_mb": 1234.0}
                await ws.send_json({"id": command["id"], "type": "event", "event": event})
                continue
            try:
                result = self.supervisor(command)
            except ValueError as err:
                error = {"code": "unknown_error", "message": str(err)}
                await ws.send_json(reply | {"success": False, "error": error})
            else:
                await ws.send_json(reply | {"result": result})
        return ws

    def supervisor(self, command: dict) -> object:
        call = (command["method"], command["endpoint"])
        self.calls.append(call)
        match call:
            case "get", "/info":
                return {"supervisor": "2026.12.1", "machine": "green", "arch": "aarch64"}
            case "get", "/host/info":
                return {"operating_system": "HAOS", "disk_free": 9.5, "disk_total": 28.0}
            case "get", "/store/repositories":
                return [{"source": source} for source in self.repositories]
            case "post", "/store/repositories":
                self.repositories.append(command["data"]["repository"])
            case "delete", path if path.startswith("/store/repositories/"):
                self.repositories.clear()
            case "get", path if path == f"/store/addons/{SLUG}":
                return {
                    "installed": self.installed,
                    "update_available": self.update,
                    "version": "0.1.0",
                    "version_latest": "0.2.0",
                }
            case "post", path if path.endswith(("/install", "/update", "/rebuild")):
                if self.build_fails:
                    raise ValueError("build failed")
                self.installed = True
            case "get", path if path == f"/addons/{SLUG}/info":
                return {"state": self.state, "ingress_url": INGRESS}
            case "post", path if path == f"/addons/{SLUG}/start":
                self.state = self.state_after_start
            case "post", path if path == f"/addons/{SLUG}/uninstall":
                self.installed = False
            case "post", "/ingress/session":
                return {"session": "session-1"}
            case "post", "/store/reload":
                pass
            case _:
                raise ValueError(f"unexpected {call}")
        return {}

    async def logs(self, request: web.Request) -> web.Response:
        if request.headers["Authorization"] != f"Bearer {TOKEN}":
            return web.Response(status=401)
        return web.Response(text=f"log of {request.match_info['path']}")

    async def ingress(self, request: web.Request) -> web.Response:
        if request.cookies.get("ingress_session") != "session-1":
            return web.Response(status=401)
        return web.Response(
            text="<title>Pi</title>hello<script>console.log('hi');fetch('missing')</script>",
            content_type="text/html",
        )


@pytest.fixture
def fake() -> Fake:
    return Fake()


@pytest.fixture
async def run(fake: Fake, tmp_path: Path):
    access = tmp_path / "access.json"
    async with TestServer(fake.app) as server:
        access.write_text(json.dumps({"url": str(server.make_url("/")), "token": TOKEN}))

        async def run(*argv: str) -> None:
            args = ["--access", str(access)]
            await ha.main(ha.parse([*args, *argv]))

        yield run


async def test_info(run, fake, capsys) -> None:
    await run("info")
    output = capsys.readouterr().out
    assert "9.5 GB free" in output
    assert "1234 MB" in output
    assert all(method == "get" for method, _ in fake.calls)


async def test_wrong_token(run, tmp_path) -> None:
    access = tmp_path / "access.json"
    access.write_text(json.dumps(json.loads(access.read_text()) | {"token": "bad"}))
    with pytest.raises(ha.HAError, match="refused the token"):
        await run("info")


async def test_first_install(run, fake, capsys) -> None:
    await run("install", "--settle", "0")
    assert fake.repositories == [f"{ha.REPOSITORY}#initial"]
    posts = [endpoint for method, endpoint in fake.calls if method == "post"]
    assert posts == [
        "/store/repositories",
        f"/store/addons/{SLUG}/install",
        f"/addons/{SLUG}/start",
    ]
    assert f"log of addons/{SLUG}" in capsys.readouterr().out


@pytest.mark.parametrize(
    ("update", "endpoint"),
    [(True, f"/store/addons/{SLUG}/update"), (False, f"/addons/{SLUG}/rebuild")],
)
async def test_install_again(run, fake, update, endpoint) -> None:
    fake.repositories = [f"{ha.REPOSITORY}#initial"]
    fake.installed = True
    fake.update = update
    fake.state = "started"
    await run("install", "--settle", "0")
    posts = [endpoint for method, endpoint in fake.calls if method == "post"]
    assert posts == ["/store/reload", endpoint]


async def test_failed_build_prints_supervisor_log(run, fake, capsys) -> None:
    fake.build_fails = True
    with pytest.raises(ha.HAError, match="build failed"):
        await run("install")
    assert "log of supervisor" in capsys.readouterr().err


async def test_app_that_stops(run, fake) -> None:
    fake.state_after_start = "error"
    with pytest.raises(ha.HAError, match="does not run"):
        await run("install", "--settle", "0")


async def test_open(run, tmp_path) -> None:
    out = tmp_path / "out"
    await run("open", "--wait", "1", "--out", str(out))
    result = json.loads((out / "result.json").read_text())
    assert result["title"] == "Pi"
    assert result["text"] == "hello"
    assert "/TOKEN/" in result["frame"]
    assert "log: hi" in (out / "console.log").read_text()
    assert "404 GET" in (out / "failed.log").read_text()
    assert (out / "screenshot.png").stat().st_size > 0


def test_check_needs_a_model() -> None:
    options = ["--access", "a", "check", "--model-url", "http://m/v1", "--model-id", "m"]
    with pytest.raises(SystemExit):
        ha.parse(options)
    args = ha.parse([*options, "--model-key-file", "key"])
    assert args.run is ha.check
    assert args.model_key_file == Path("key")
    assert not args.model_reasoning


@pytest.mark.parametrize(
    ("answer", "matches"),
    [
        ("above_horizon, 2026-12-30T07:50:58.142978+00:00", True),
        ("The sun is above horizon. Next rising: 2026-12-30T07:50:58+00:00", True),
        ("below_horizon, 2026-12-30T07:50:58.142978+00:00", False),
        ("above_horizon, 2026-12-31T07:50:58.142978+00:00", False),
        ("What is the state of sun.sun?", False),
    ],
)
def test_sun_matches(answer, matches) -> None:
    rising = "2026-12-30T07:50:58.142978+00:00"
    sun = {"state": "above_horizon", "attributes": {"next_rising": rising}}
    assert ha.sun_matches(answer, sun) is matches


@pytest.mark.parametrize(
    ("answer", "ran", "error"),
    [
        ("It prints 0.", "Ran env | wc", None),
        ("0", "", "no run of the command"),
        ("10", "Ran env | wc", "expected 0"),
        ("1.0", "Ran env | wc", "expected 0"),
    ],
)
async def test_ask_command(answer, ran, error) -> None:
    check = ha.Check.__new__(ha.Check)

    async def ask(prompt: str) -> tuple[str, str]:
        return answer, ran

    check.ask = ask
    step = check.ask_command("env | wc", "the number", "0")
    if error is None:
        assert "expected 0" in await step
    else:
        with pytest.raises(ha.HAError, match=error):
            await step


def test_problems() -> None:
    base = f"http://ha{INGRESS}"
    ingress = ha.Ingress(SimpleNamespace(url="http://ha/app-frame-test"), base)
    ingress.requests = ["http://ha/app-frame-test", base, f"{base}a.js"]
    ingress.sockets = [f"open ws://ha{INGRESS}chord", f"close ws://ha{INGRESS}chord"]
    ingress.failed = [f"net::ERR_ABORTED GET {base}a.js"]
    ingress.loaded = {f"{base}a.js": 1}
    ingress.console = ["log: hi"]
    assert ingress.problems() == []

    # The address loaded before the abort, not after it.
    ingress.loaded = {f"{base}a.js": 0}
    ingress.failed.append(f"404 GET {base}b.js")
    ingress.requests.append("http://ha/c.js")
    ingress.sockets.append("open ws://ha/chord")
    ingress.console.append("error: no")
    assert ingress.problems() == [
        "error: no",
        f"net::ERR_ABORTED GET {base}a.js",
        f"404 GET {base}b.js",
        "outside ingress: http://ha/c.js",
        "outside ingress: ws://ha/chord",
    ]


async def test_uninstall(run, fake) -> None:
    fake.repositories = [f"{ha.REPOSITORY}#initial"]
    fake.installed = True
    await run("uninstall")
    assert not fake.installed
    assert not fake.repositories


if __name__ == "__main__":
    sys.exit(pytest.main([__file__, "-q", "-o", "asyncio_mode=auto", "-p", "no:cacheprovider"]))
