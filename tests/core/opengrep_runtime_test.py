"""Tests for Kerkov's latest-stable OpenGrep installer."""

import asyncio
import dataclasses
import hashlib
import io
import json
import os
import tempfile
import threading
import time
import unittest
import zipfile
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Iterator, List
from unittest.mock import patch

from kerkov.core.opengrep_runtime import (
    LATEST_RELEASE_API,
    OpenGrepInstaller,
    OpenGrepReleaseAsset,
    OpenGrepRuntimeError,
    _download_asset,
    _latest_release_asset,
    _sha256,
    current_platform_key,
    locate_opengrep,
    managed_opengrep_binary_path,
)

_PLATFORM_KEY = "linux-x86_64-glibc"


def _asset(data: bytes, *, version: str = "v9.9.9") -> OpenGrepReleaseAsset:
    return OpenGrepReleaseAsset(
        version=version,
        filename="opengrep_manylinux_x86",
        url=(
            "https://github.com/opengrep/opengrep/releases/download/"
            f"{version}/opengrep_manylinux_x86"
        ),
        size=len(data),
        sha256=hashlib.sha256(data).hexdigest(),
    )


def _load_latest(platform_key: str = _PLATFORM_KEY) -> OpenGrepReleaseAsset:
    return _latest_release_asset(
        platform_key,
        time.monotonic() + 30,
        threading.Event(),
    )


class _Response:
    def __init__(self, payload: bytes) -> None:
        self.payload = payload
        self.offset = 0
        self.timeouts: List[float] = []
        socket = type(
            "_Socket",
            (),
            {"settimeout": lambda inner, value: self.timeouts.append(value)},
        )()
        raw = type("_Raw", (), {"_sock": socket})()
        self.fp = type("_File", (), {"raw": raw})()

    def read(self, _size: int = -1) -> bytes:
        raise AssertionError("bounded network reads must use read1")

    def read1(self, size: int = -1) -> bytes:
        end = len(self.payload) if size < 0 else self.offset + size
        chunk = self.payload[self.offset : end]
        self.offset += len(chunk)
        return chunk

    def __enter__(self) -> "_Response":
        return self

    def __exit__(self, *args: object) -> None:
        return None


@contextmanager
def _patched_release(payload: Any) -> Iterator[List[Any]]:
    requests: List[Any] = []

    def open_request(request: Any, timeout: float) -> _Response:
        requests.append((request, timeout))
        return _Response(json.dumps(payload).encode("utf-8"))

    with patch("kerkov.core.opengrep_runtime.urlopen", side_effect=open_request):
        yield requests


class LatestReleaseMetadataTest(unittest.TestCase):
    def _release(self, **asset_overrides: object) -> dict[str, Any]:
        asset = {
            "name": "opengrep_manylinux_x86",
            "size": 1234,
            "digest": "sha256:" + "a" * 64,
            "browser_download_url": (
                "https://github.com/opengrep/opengrep/releases/download/"
                "v9.9.9/opengrep_manylinux_x86"
            ),
        }
        asset.update(asset_overrides)
        return {
            "tag_name": "v9.9.9",
            "draft": False,
            "prerelease": False,
            "assets": [asset],
        }

    def test_selects_latest_stable_platform_asset_and_github_digest(self) -> None:
        with _patched_release(self._release()) as requests:
            asset = _load_latest()

        self.assertEqual(asset.version, "v9.9.9")
        self.assertEqual(asset.filename, "opengrep_manylinux_x86")
        self.assertEqual(asset.size, 1234)
        self.assertEqual(asset.sha256, "a" * 64)
        request, timeout = requests[0]
        self.assertEqual(request.full_url, LATEST_RELEASE_API)
        self.assertEqual(request.get_header("Accept"), "application/vnd.github+json")
        self.assertGreater(timeout, 0)
        self.assertLessEqual(timeout, 5)

    def test_finds_the_asset_names_used_since_2_0(self) -> None:
        for platform_key, name in (
            ("linux-x86_64-glibc", "opengrep_linux_x86"),
            ("linux-x86_64-musl", "opengrep_linux_x86"),
            ("linux-aarch64-musl", "opengrep_linux_aarch64"),
            ("darwin-arm64", "opengrep_osx_arm64"),
            ("windows-x86_64", "opengrep_windows_x86.zip"),
        ):
            # Sizes are close to those of 2.2.0.
            release = self._release(name=name, size=168 * 1024 * 1024)
            with self.subTest(platform=platform_key), _patched_release(release):
                self.assertEqual(_load_latest(platform_key).filename, name)

    def test_prefers_the_current_name_over_the_older_one(self) -> None:
        release = self._release()
        release["assets"].append({**release["assets"][0], "name": "opengrep_linux_x86"})
        with _patched_release(release):
            self.assertEqual(_load_latest().filename, "opengrep_linux_x86")

    def test_rejects_prerelease_metadata(self) -> None:
        release = self._release()
        release["prerelease"] = True

        with (
            _patched_release(release),
            self.assertRaisesRegex(OpenGrepRuntimeError, "non-stable"),
        ):
            _load_latest()

    def test_rejects_invalid_release_version(self) -> None:
        release = self._release()
        release["tag_name"] = "v9.9.9\nforged-log-entry"

        with (
            _patched_release(release),
            self.assertRaisesRegex(OpenGrepRuntimeError, "version"),
        ):
            _load_latest()

    def test_requires_github_published_sha256(self) -> None:
        for digest in [None, "sha512:" + "a" * 64, "sha256:not-a-digest"]:
            with (
                self.subTest(digest=digest),
                _patched_release(self._release(digest=digest)),
                self.assertRaisesRegex(OpenGrepRuntimeError, "SHA-256"),
            ):
                _load_latest()

    def test_rejects_non_official_download_url(self) -> None:
        release = self._release(browser_download_url="https://example.test/opengrep")

        with (
            _patched_release(release),
            self.assertRaisesRegex(OpenGrepRuntimeError, "URL"),
        ):
            _load_latest()

    def test_requires_an_asset_for_the_current_platform(self) -> None:
        release = self._release(name="opengrep_osx_x86")

        with (
            _patched_release(release),
            self.assertRaisesRegex(OpenGrepRuntimeError, _PLATFORM_KEY),
        ):
            _load_latest()

    def test_binary_download_uses_interruptible_single_reads(self) -> None:
        data = b"verified binary"
        response = _Response(data)
        cancel_event = threading.Event()
        with tempfile.TemporaryDirectory() as temp_dir:
            destination = Path(temp_dir) / "opengrep"
            with patch(
                "kerkov.core.opengrep_runtime.urlopen",
                return_value=response,
            ):
                _download_asset(
                    _asset(data),
                    destination,
                    time.monotonic() + 5,
                    cancel_event,
                )

            self.assertEqual(destination.read_bytes(), data)
        self.assertTrue(response.timeouts)
        self.assertTrue(all(0 < timeout <= 5 for timeout in response.timeouts))

    def test_checksum_hashing_checks_cancellation_between_chunks(self) -> None:
        cancel_event = threading.Event()

        class CancellingDigest:
            def update(self, _chunk: bytes) -> None:
                cancel_event.set()

            def hexdigest(self) -> str:
                raise AssertionError("cancelled hashing must not complete")

        with tempfile.TemporaryDirectory() as temp_dir:
            binary = Path(temp_dir) / "opengrep"
            binary.write_bytes(b"downloaded binary")
            with (
                patch(
                    "kerkov.core.opengrep_runtime.hashlib.sha256",
                    return_value=CancellingDigest(),
                ),
                self.assertRaisesRegex(RuntimeError, "cancelled"),
            ):
                _sha256(
                    binary,
                    time.monotonic() + 5,
                    cancel_event,
                )


class OpenGrepInstallerTest(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self._tmp.cleanup)
        self.root = Path(self._tmp.name).resolve()

    def _installer(
        self,
        data: bytes,
        *,
        downloader: object,
        locator: object = lambda _: None,
        probe: object = lambda _path, _deadline, _cancel_event: True,
        platform_key: str = _PLATFORM_KEY,
        release_loader: object = None,
    ) -> OpenGrepInstaller:
        loader = release_loader or (
            lambda _platform, _deadline, _cancel_event: _asset(data)
        )
        return OpenGrepInstaller(
            install_root=self.root / "install",
            platform_key=platform_key,
            release_loader=loader,  # type: ignore[arg-type]
            downloader=downloader,  # type: ignore[arg-type]
            locator=locator,  # type: ignore[arg-type]
            probe=probe,  # type: ignore[arg-type]
        )

    def test_uses_a_working_system_binary_without_release_lookup(self) -> None:
        system_binary = self.root / "bin" / "opengrep"
        system_binary.parent.mkdir()
        system_binary.write_bytes(b"system")

        def unexpected(*args: object) -> None:
            self.fail(f"unexpected installer call: {args}")

        installer = self._installer(
            b"download",
            downloader=unexpected,
            locator=lambda _: str(system_binary),
            probe=lambda path, _deadline, _cancel_event: path == system_binary,
            release_loader=unexpected,
        )

        info = asyncio.run(installer.setup())

        self.assertEqual(info.source, "system")
        self.assertEqual(Path(info.binary), system_binary)
        self.assertFalse(info.installed)

    def test_permission_denied_system_candidate_installs_latest(self) -> None:
        data = b"verified latest binary"
        system_binary = self.root / "bin" / "opengrep"
        system_binary.parent.mkdir()
        system_binary.write_bytes(b"not runnable")
        downloads: List[OpenGrepReleaseAsset] = []

        def download(
            asset: OpenGrepReleaseAsset,
            destination: Path,
            deadline: float,
            cancel_event: threading.Event,
        ) -> None:
            downloads.append(asset)
            self.assertGreater(deadline, time.monotonic())
            self.assertFalse(cancel_event.is_set())
            destination.write_bytes(data)

        installer = self._installer(
            data,
            downloader=download,
            locator=lambda _: str(system_binary),
            probe=lambda path, _deadline, _cancel_event: path != system_binary,
        )

        info = asyncio.run(installer.setup())

        self.assertEqual(info.source, "kerkov_install")
        self.assertEqual(info.version, "v9.9.9")
        self.assertTrue(info.installed)
        self.assertEqual(Path(info.binary).read_bytes(), data)
        self.assertEqual([asset.version for asset in downloads], ["v9.9.9"])
        if os.name != "nt":
            self.assertTrue(os.access(info.binary, os.X_OK))

    def test_existing_kerkov_install_is_reused_without_update_check(self) -> None:
        installed = self.root / "install" / "opengrep"
        installed.parent.mkdir()
        installed.write_bytes(b"existing")

        def unexpected(*args: object) -> None:
            self.fail(f"unexpected update check: {args}")

        installer = self._installer(
            b"download",
            downloader=unexpected,
            release_loader=unexpected,
            probe=lambda path, _deadline, _cancel_event: path == installed,
        )

        info = asyncio.run(installer.setup())

        self.assertEqual(info.source, "kerkov_install")
        self.assertFalse(info.installed)
        self.assertIsNone(info.version)

    def test_concurrent_resolves_install_only_once(self) -> None:
        data = b"concurrent binary"
        download_count = 0

        def download(
            _asset: OpenGrepReleaseAsset,
            destination: Path,
            _deadline: float,
            _cancel_event: threading.Event,
        ) -> None:
            nonlocal download_count
            download_count += 1
            destination.write_bytes(data)

        installer = self._installer(data, downloader=download)

        async def resolve_both() -> object:
            return await asyncio.gather(
                installer.setup(),
                installer.setup(),
            )

        results = asyncio.run(resolve_both())  # type: ignore[assignment]

        self.assertEqual(download_count, 1)
        self.assertEqual([result.installed for result in results], [True, False])

    def test_checksum_mismatch_is_rejected_and_not_installed(self) -> None:
        trusted = b"trusted binary"
        untrusted = b"tamperd binary"
        self.assertEqual(len(trusted), len(untrusted))

        def download(
            _asset: OpenGrepReleaseAsset,
            destination: Path,
            _deadline: float,
            _cancel_event: threading.Event,
        ) -> None:
            destination.write_bytes(untrusted)

        installer = self._installer(trusted, downloader=download)

        with self.assertRaisesRegex(OpenGrepRuntimeError, "SHA-256"):
            asyncio.run(installer.setup())

        self.assertFalse((self.root / "install" / "opengrep").exists())
        self.assertEqual(list((self.root / "install").glob(".opengrep-download-*")), [])

    def _install_windows_archive(
        self, files: dict[str, bytes], probe: Any = None
    ) -> Path:
        buffer = io.BytesIO()
        with zipfile.ZipFile(buffer, "w") as bundle:
            for name, body in files.items():
                bundle.writestr(name, body)
        data = buffer.getvalue()
        asset = dataclasses.replace(_asset(data), filename="opengrep_windows_x86.zip")
        installer = self._installer(
            data,
            platform_key="windows-x86_64",
            downloader=lambda _asset, path, *_: path.write_bytes(data),
            release_loader=lambda *_: asset,
            probe=probe or (lambda *_: True),
        )
        return Path(asyncio.run(installer.setup()).binary)

    def test_windows_archive_is_installed_with_its_libraries(self) -> None:
        def probe(path: Path, *_: object) -> bool:
            # The real executable cannot start without the libraries beside it.
            return (path.parent / "libzstd-1.dll").is_file()

        binary = self._install_windows_archive(
            {"opengrep.exe": b"program", "libzstd-1.dll": b"library"}, probe
        )

        self.assertEqual(binary.read_bytes(), b"program")
        self.assertEqual(
            sorted(path.name for path in binary.parent.iterdir()),
            ["libzstd-1.dll", "opengrep.exe"],
        )

    def test_a_failed_move_leaves_the_previous_install_as_it_was(self) -> None:
        old = {"opengrep.exe": b"old", "libzstd-1.dll": b"old", "libold.dll": b"old"}
        binary = self._install_windows_archive(old)
        before = {path.name: path.read_bytes() for path in binary.parent.iterdir()}
        replace = os.replace

        def locked(source: Any, destination: Any) -> None:
            if Path(destination) == binary:
                raise PermissionError("in use")
            replace(source, destination)

        def probe(path: Path, *_: object) -> bool:
            return path != binary

        new = {"opengrep.exe": b"new", "libzstd-1.dll": b"new", "libnew.dll": b"new"}
        with (
            patch("kerkov.core.opengrep_runtime.os.replace", locked),
            self.assertRaises((OSError, OpenGrepRuntimeError)),
        ):
            self._install_windows_archive(new, probe)

        after = {path.name: path.read_bytes() for path in binary.parent.iterdir()}
        self.assertEqual(after, before)

    def test_unsafe_or_incomplete_archives_install_nothing(self) -> None:
        for files, message in (
            ({"opengrep.exe": b"x", "../evil.dll": b"x"}, "unexpected file"),
            ({"opengrep.exe": b"x", "sub/evil.dll": b"x"}, "unexpected file"),
            ({"opengrep.exe": b"x", "run.bat": b"x"}, "unexpected file"),
            ({"libzstd-1.dll": b"x"}, "did not contain opengrep.exe"),
        ):
            with (
                self.subTest(files=list(files)),
                self.assertRaisesRegex(OpenGrepRuntimeError, message),
            ):
                self._install_windows_archive(files)
            self.assertEqual(list((self.root / "install").iterdir()), [])

    def test_an_archive_is_limited_by_its_unpacked_size(self) -> None:
        with (
            patch("kerkov.core.opengrep_runtime.MAX_UNPACKED_BYTES", 10),
            self.assertRaisesRegex(OpenGrepRuntimeError, "safety limit"),
        ):
            self._install_windows_archive({"opengrep.exe": b"x" * 11})
        self.assertEqual(list((self.root / "install").iterdir()), [])

    def test_unsupported_platform_is_actionable(self) -> None:
        installer = self._installer(
            b"download",
            platform_key="plan9-mips",
            downloader=lambda *_: self.fail("unsupported platforms cannot download"),
            release_loader=_latest_release_asset,
        )

        with self.assertRaisesRegex(OpenGrepRuntimeError, "plan9-mips"):
            asyncio.run(installer.setup())

    def test_refuses_symlinked_install_directory(self) -> None:
        outside = self.root / "outside"
        outside.mkdir()
        managed_binary = managed_opengrep_binary_path(
            install_root=outside,
            platform_key=_PLATFORM_KEY,
        )
        managed_binary.write_bytes(b"existing")
        install_root = self.root / "install"
        try:
            install_root.symlink_to(outside, target_is_directory=True)
        except OSError as exc:
            self.skipTest(f"symlinks are unavailable: {exc}")
        data = b"download"
        installer = OpenGrepInstaller(
            install_root=install_root,
            platform_key=_PLATFORM_KEY,
            release_loader=lambda _platform, _deadline, _cancel_event: _asset(data),
            downloader=(
                lambda _asset, path, _deadline, _cancel_event: path.write_bytes(data)
            ),
            locator=lambda _: None,
            probe=lambda _path, _deadline, _cancel_event: True,
        )

        with self.assertRaisesRegex(OpenGrepRuntimeError, "symlink"):
            asyncio.run(installer.setup())

        self.assertEqual(list(outside.iterdir()), [managed_binary])

    def test_cancellation_waits_for_installer_worker_cleanup(self) -> None:
        data = b"complete download"
        download_started = threading.Event()
        worker_stopped = threading.Event()

        def download(
            _asset: OpenGrepReleaseAsset,
            destination: Path,
            _deadline: float,
            cancel_event: threading.Event,
        ) -> None:
            destination.write_bytes(b"partial")
            download_started.set()
            cancel_event.wait(2)
            worker_stopped.set()
            raise OpenGrepRuntimeError("download cancelled")

        installer = self._installer(data, downloader=download)

        async def cancel_install() -> None:
            task = asyncio.create_task(installer.setup(timeout_seconds=5))
            started = await asyncio.to_thread(download_started.wait, 1)
            self.assertTrue(started)
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(cancel_install())

        self.assertTrue(worker_stopped.is_set())
        self.assertFalse((self.root / "install" / "opengrep").exists())
        self.assertEqual(list((self.root / "install").glob(".opengrep-download-*")), [])

    def test_non_positive_setup_timeout_fails_before_side_effects(self) -> None:
        installer = self._installer(
            b"download",
            downloader=lambda *_: self.fail("download must not start"),
            release_loader=lambda *_: self.fail("lookup must not start"),
        )

        with self.assertRaisesRegex(OpenGrepRuntimeError, "timed out"):
            asyncio.run(installer.setup(timeout_seconds=0))

        self.assertFalse((self.root / "install").exists())

    def test_non_finite_setup_timeout_fails_before_side_effects(self) -> None:
        installer = self._installer(
            b"download",
            downloader=lambda *_: self.fail("download must not start"),
            release_loader=lambda *_: self.fail("lookup must not start"),
        )

        for timeout_seconds in (float("nan"), float("inf")):
            with (
                self.subTest(timeout_seconds=timeout_seconds),
                self.assertRaisesRegex(OpenGrepRuntimeError, "timed out"),
            ):
                asyncio.run(installer.setup(timeout_seconds=timeout_seconds))

        self.assertFalse((self.root / "install").exists())


class OpenGrepLocatorTest(unittest.TestCase):
    def test_prefers_existing_path_binary_without_installing(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            system_binary = root / "bin" / "opengrep"
            system_binary.parent.mkdir()
            system_binary.write_bytes(b"system")

            info = locate_opengrep(
                install_root=root / "managed",
                platform_key=_PLATFORM_KEY,
                locator=lambda _: str(system_binary),
            )

        assert info is not None
        self.assertEqual(info.source, "system")
        self.assertEqual(Path(info.binary), system_binary)
        self.assertFalse(info.installed)

    def test_finds_binary_created_by_explicit_setup(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            managed = managed_opengrep_binary_path(
                install_root=root,
                platform_key=_PLATFORM_KEY,
            )
            managed.parent.mkdir(parents=True, exist_ok=True)
            managed.write_bytes(b"managed")

            info = locate_opengrep(
                install_root=root,
                platform_key=_PLATFORM_KEY,
                locator=lambda _: None,
            )

        assert info is not None
        self.assertEqual(info.source, "kerkov_install")
        self.assertEqual(Path(info.binary), managed)

    def test_does_not_follow_managed_binary_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            outside = root / "outside"
            outside.write_bytes(b"outside")
            managed = managed_opengrep_binary_path(
                install_root=root / "managed",
                platform_key=_PLATFORM_KEY,
            )
            managed.parent.mkdir(parents=True)
            try:
                managed.symlink_to(outside)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")

            info = locate_opengrep(
                install_root=root / "managed",
                platform_key=_PLATFORM_KEY,
                locator=lambda _: None,
            )

        self.assertIsNone(info)

    def test_does_not_follow_managed_install_directory_symlink(self) -> None:
        with tempfile.TemporaryDirectory() as temp_dir:
            root = Path(temp_dir).resolve()
            outside = root / "outside"
            outside.mkdir()
            managed_root = root / "managed"
            try:
                managed_root.symlink_to(outside, target_is_directory=True)
            except OSError as exc:
                self.skipTest(f"symlinks are unavailable: {exc}")
            managed_binary = managed_opengrep_binary_path(
                install_root=outside,
                platform_key=_PLATFORM_KEY,
            )
            managed_binary.write_bytes(b"outside")

            info = locate_opengrep(
                install_root=managed_root,
                platform_key=_PLATFORM_KEY,
                locator=lambda _: None,
            )

        self.assertIsNone(info)


class CurrentPlatformKeyTest(unittest.TestCase):
    def test_detects_wsl_and_other_glibc_linux_as_manylinux(self) -> None:
        with (
            patch("kerkov.core.opengrep_runtime.platform.system", return_value="Linux"),
            patch(
                "kerkov.core.opengrep_runtime.platform.machine",
                return_value="x86_64",
            ),
            patch(
                "kerkov.core.opengrep_runtime.platform.libc_ver",
                return_value=("glibc", "2.40"),
            ),
        ):
            self.assertEqual(current_platform_key(), "linux-x86_64-glibc")

    def test_normalizes_supported_desktop_architectures(self) -> None:
        cases = [
            ("Darwin", "arm64", "darwin-arm64"),
            ("Darwin", "AMD64", "darwin-x86_64"),
            ("Windows", "AMD64", "windows-x86_64"),
        ]
        for system, machine, expected in cases:
            with (
                self.subTest(system=system, machine=machine),
                patch(
                    "kerkov.core.opengrep_runtime.platform.system",
                    return_value=system,
                ),
                patch(
                    "kerkov.core.opengrep_runtime.platform.machine",
                    return_value=machine,
                ),
            ):
                self.assertEqual(current_platform_key(), expected)


if __name__ == "__main__":
    unittest.main()
