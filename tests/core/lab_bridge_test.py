"""Exercise local TCP and stdio with a stand-in process, never a Docker daemon."""

import asyncio
import sys
from unittest.mock import AsyncMock

import pytest

from kerkov.core import lab_bridge
from kerkov.core.lab_bridge import BRIDGE_IMAGE, DockerBridge
from kerkov.core.lab_diagnostics import MAX_PORTS
from kerkov.core.lab_power import LabPowerError

PREFIX = ["docker", "--host", "unix:///var/run/docker.sock"]
IDENT = "b" * 64
ADDRESS = "10.32.0.3"


@pytest.fixture
def bridge(monkeypatch):
    monkeypatch.setattr(lab_bridge, "_windows_executable", lambda _: "docker")
    return DockerBridge(PREFIX, IDENT, ADDRESS)


def _create_mock_docker(monkeypatch, script):
    spawn = asyncio.create_subprocess_exec
    children = asyncio.Queue()

    async def stand_in(*args, **kwargs):
        process = await spawn(sys.executable, "-I", "-c", script, **kwargs)
        children.put_nowait(process)
        return process

    docker = AsyncMock(side_effect=stand_in)
    monkeypatch.setattr(asyncio, "create_subprocess_exec", docker)
    return docker, children


def test_loopback_bridge_handles_http_before_the_client_closes(monkeypatch, bridge):
    request = b"GET / HTTP/1.1\r\nHost: local\r\n\r\n"
    headers = b"HTTP/1.1 200 OK\r\nContent-Length: 131072\r\n\r\n"
    monkeypatch.setenv("KERKOV_WEB_ACCESS_TOKEN", "private")
    docker, children = _create_mock_docker(
        monkeypatch,
        f"import sys; assert sys.stdin.buffer.read({len(request)}) == {request!r}; "
        f"sys.stdout.buffer.write({headers!r} + bytes(range(256)) * 512)",
    )

    async def scenario():
        async with asyncio.timeout(5):
            await bridge.open((80,))
            host_port = bridge.ports[80]
            await bridge.open((80, 443))
            assert bridge.ports[80] == host_port
            assert host_port != bridge.ports[443]
            assert bridge.prefix == PREFIX
            assert bridge.ident == IDENT and bridge.address == ADDRESS
            docker.assert_not_called()
            reader, writer = await asyncio.open_connection("127.0.0.1", host_port)
            try:
                writer.write(request)
                await writer.drain()
                assert await reader.read() == headers + bytes(range(256)) * 512
            finally:
                writer.close()
                await bridge.close()
            assert (await children.get()).returncode is not None

    asyncio.run(scenario())
    args, options = docker.await_args
    assert list(args[:4]) == [*PREFIX, "run"]
    assert args[args.index("--network") + 1] == "container:" + IDENT
    assert args[-3:] == ("nc", "127.0.0.1", "80")
    assert {
        "--rm",
        "-i",
        "--pull=never",
        "--read-only",
        "--cap-drop=ALL",
        "--security-opt=no-new-privileges=true",
        "--user=65534:65534",
        "--log-driver=none",
        BRIDGE_IMAGE,
        "timeout",
    } <= set(args)
    assert not set(args) & {"--publish", "--privileged", "--tty", "-t", "--mount"}
    assert options["stderr"] == asyncio.subprocess.DEVNULL
    assert "KERKOV_WEB_ACCESS_TOKEN" not in options["env"]


def test_client_half_close_keeps_the_response_open(bridge, monkeypatch):
    _create_mock_docker(
        monkeypatch, "import sys; sys.stdout.buffer.write(sys.stdin.buffer.read())"
    )

    async def scenario():
        async with asyncio.timeout(5):
            await bridge.open((443,))
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", bridge.ports[443]
            )
            try:
                payload = bytes(range(256)) * 1024
                writer.write(payload)
                await writer.drain()
                writer.write_eof()
                assert await reader.read() == payload
            finally:
                writer.close()
                await bridge.close()

    asyncio.run(scenario())


def test_cancel_closes_listeners_and_reaps_a_live_helper(bridge, monkeypatch):
    monkeypatch.setattr(lab_bridge, "_MAX_CLIENTS", 1)
    docker, children = _create_mock_docker(monkeypatch, "import time; time.sleep(15)")

    async def scenario():
        async with asyncio.timeout(5):
            await bridge.open((80,))
            local = ("127.0.0.1", bridge.ports[80])
            first, writer = await asyncio.open_connection(*local)
            process = await children.get()
            second, other = await asyncio.open_connection(*local)
            assert await second.read() == b""
            other.close()
            docker.assert_awaited_once()
            bridge.cancel()
            assert not bridge.ports
            await bridge.close()
            assert process.returncode is not None
            assert await first.read() == b""
            writer.close()
            with pytest.raises(OSError):
                await asyncio.open_connection(*local)
            with pytest.raises(LabPowerError):
                await bridge.open((80,))

    asyncio.run(scenario())


def test_session_stays_open_after_a_silent_connection_times_out(bridge, monkeypatch):
    monkeypatch.setattr(lab_bridge, "_LIFETIME", 0.3)
    _, children = _create_mock_docker(monkeypatch, "import time; time.sleep(15)")

    async def scenario():
        async with asyncio.timeout(5):
            await bridge.open((80,))
            reader, writer = await asyncio.open_connection(
                "127.0.0.1", bridge.ports[80]
            )
            try:
                process = await children.get()
                assert await reader.read() == b""
                await process.wait()
                assert bridge.ports[80]
            finally:
                writer.close()
                await bridge.close()

    asyncio.run(scenario())


def test_failed_batch_closes_only_its_new_listeners(bridge, monkeypatch):
    start = asyncio.start_server
    opened = []

    async def start_one(callback, host, port, **kwargs):
        assert host == "127.0.0.1" and port == 0
        if opened:
            raise OSError
        server = await start(callback, host, port, **kwargs)
        opened.append(server)
        return server

    async def scenario():
        await bridge.open((443,))
        existing = bridge.ports.copy()
        monkeypatch.setattr(asyncio, "start_server", start_one)
        with pytest.raises(OSError):
            await bridge.open((80, 8080))
        assert not opened[0].is_serving()
        assert bridge.ports == existing
        await bridge.close()

    asyncio.run(scenario())


def test_only_local_daemon_full_ids_and_bounded_tcp_ports_are_accepted(bridge):
    with pytest.raises(LabPowerError):
        DockerBridge(["docker", "--host", "tcp://remote.invalid"], IDENT, ADDRESS)
    with pytest.raises(LabPowerError):
        DockerBridge(PREFIX, IDENT[:12], ADDRESS)

    async def scenario():
        await bridge.open((80,))
        for ports in (
            (),
            (True,),
            (0,),
            (65536,),
            ("80",),
            tuple(range(1, MAX_PORTS + 1)),
        ):
            with pytest.raises(LabPowerError):
                await bridge.open(ports)
            assert list(bridge.ports) == [80]
        await bridge.close()

    asyncio.run(scenario())
