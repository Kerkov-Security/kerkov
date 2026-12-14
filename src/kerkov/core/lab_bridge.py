"""Session-owned loopback access to one managed Docker lab."""

from __future__ import annotations

import asyncio
import os
from contextlib import AsyncExitStack, suppress
from functools import partial

from kerkov.core.credentials import sanitized_subprocess_environment
from kerkov.core.lab_diagnostics import MAX_PORTS
from kerkov.core.lab_power import _DOCKER_ID, LabPowerError, _windows_executable

# Docker Official Image busybox:1.38.0-musl, multi-platform manifest.
BRIDGE_IMAGE = (
    "docker.io/library/busybox@sha256:"
    "80e38f9a1b39188b8bdb28879178edb322a4402b081a9aedda1924609decd6f6"
)
_MAX_CLIENTS = 8
_LIFETIME = 300


async def _copy(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while data := await reader.read(64 * 1024):
            writer.write(data)
            await writer.drain()
    finally:
        writer.close()


async def _reap(process: asyncio.subprocess.Process) -> None:
    # Give the attached Docker CLI time to forward TERM to the helper. The
    # in-container deadline also applies if the daemon loses its client.
    if process.returncode is None:
        with suppress(ProcessLookupError, TimeoutError):
            process.terminate()
            await asyncio.wait_for(process.wait(), 1)
        if process.returncode is None:
            with suppress(ProcessLookupError):
                process.kill()
    await process.communicate()


class DockerBridge:
    """Forward selected TCP ports using a previously verified local Docker endpoint."""

    def __init__(self, prefix: list[str], ident: str, address: str) -> None:
        if (
            not _DOCKER_ID.fullmatch(ident)
            or len(prefix) != 3
            or prefix[:2] != ["docker", "--host"]
            or not prefix[2].startswith(("unix:///", "npipe:////./pipe/"))
        ):
            raise LabPowerError(
                "Choose a managed container on the local Docker engine."
            )
        self.prefix = prefix.copy()
        self._command = prefix.copy()
        self.ident = ident
        self.address = address
        self.ports: dict[int, int] = {}
        self._servers: list[asyncio.Server] = []
        self._clients: dict[asyncio.Task[None], asyncio.StreamWriter] = {}
        self._closed = False

    async def open(self, ports: tuple[int, ...]) -> None:
        """Add a batch of local listeners or leave all existing ones unchanged."""
        if (
            self._closed
            or not 1 <= len(ports) <= MAX_PORTS
            or any(type(port) is not int or not 1 <= port <= 65535 for port in ports)
            or len(self.ports.keys() | set(ports)) > MAX_PORTS
        ):
            raise LabPowerError("Choose valid TCP ports for this lab.")
        if os.name == "nt" and not self._servers:
            self._command[0] = await asyncio.to_thread(_windows_executable, "docker")
        async with AsyncExitStack() as stack:
            new = {}
            for port in sorted(set(ports) - self.ports.keys()):
                server = await asyncio.start_server(
                    partial(self._accept, port),
                    "127.0.0.1",
                    0,
                    reuse_address=False,
                    start_serving=False,
                )
                await stack.enter_async_context(server)
                await server.start_serving()
                if self._closed:
                    raise asyncio.CancelledError
                new[port] = server
            self.ports.update(
                {port: s.sockets[0].getsockname()[1] for port, s in new.items()}
            )
            self._servers.extend(new.values())
            stack.pop_all()

    def cancel(self) -> None:
        self._closed = True
        self.ports.clear()
        for server in self._servers:
            server.close()
        for task, writer in self._clients.items():
            writer.transport.abort()
            if not task.cancelling():
                task.cancel()

    async def close(self) -> None:
        self.cancel()
        await asyncio.shield(
            asyncio.gather(
                *self._clients,
                *(server.wait_closed() for server in self._servers),
                return_exceptions=True,
            )
        )

    def _accept(
        self, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        if port not in self.ports or len(self._clients) >= _MAX_CLIENTS:
            writer.close()
            return
        task = asyncio.create_task(self._relay(port, reader, writer))
        self._clients[task] = writer
        task.add_done_callback(lambda done: self._clients.pop(done).close())

    async def _helper(self, port: int) -> asyncio.subprocess.Process:
        # The helper has no separate interface. Its loopback belongs to the
        # managed container, even when the daemon runs inside Docker Desktop.
        return await asyncio.create_subprocess_exec(
            *self._command,
            "run",
            "--rm",
            "-i",
            "--pull=never",
            "--network",
            "container:" + self.ident,
            "--init",
            "--read-only",
            "--cap-drop=ALL",
            "--security-opt=no-new-privileges=true",
            "--user=65534:65534",
            "--pids-limit=8",
            "--memory=16m",
            "--log-driver=none",
            BRIDGE_IMAGE,
            "timeout",
            "-s",
            "KILL",
            str(_LIFETIME),
            "nc",
            "127.0.0.1",
            str(port),
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.DEVNULL,
            env=sanitized_subprocess_environment(),
        )

    async def _relay(
        self, port: int, reader: asyncio.StreamReader, writer: asyncio.StreamWriter
    ) -> None:
        process = None
        with suppress(OSError):
            try:
                async with asyncio.timeout(_LIFETIME):
                    process = await self._helper(port)
                    assert process.stdin is not None and process.stdout is not None
                    upload = asyncio.create_task(_copy(reader, process.stdin))
                    try:
                        await _copy(process.stdout, writer)
                        await writer.wait_closed()
                        await process.wait()
                    finally:
                        upload.cancel()
                        await asyncio.gather(upload, return_exceptions=True)
            except TimeoutError:
                writer.transport.abort()
            finally:
                if process is not None:
                    await _reap(process)
