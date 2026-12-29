"""Cinc runtime ownership, bounded evidence, approvals and cancellation."""

import asyncio
import json
import os
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

from kerkov.core.compliance.cinc_runtime import (
    DockerCincRuntime,
    PreparedCincProject,
    assessment_failure,
    prepare_scan,
)
from kerkov.core.config_manager import ConfigManager
from kerkov.core.docker_command import CommandResult
from kerkov.core.process.command_runner import CommandResult as ScanResult
from kerkov.core.run_workspace import reset_current_workspace, set_current_workspace
from kerkov.tools.compliance_scan_tool import ComplianceScanTool
from tests.core.compliance.profile_bundle_test import _create_mock_bundle

FIXTURE = Path(__file__).parents[1] / "core/compliance/fixtures/cinc.json"
IMAGE_ID = "sha256:" + "1" * 64


class _FakeDockerRunner:
    def __init__(self):
        self.calls = []
        self.owner = ""
        self.exit_code = 100
        self.unmanaged = False
        self.missing_image = False
        self.preflight_error = False
        self.remove_error = False
        self.endpoint = "unix:///var/run/docker.sock"
        self.operating_system = "Linux"
        self.started_create = None
        self.finish_create = None
        self.pull_wait = None

    async def run(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        if args[1] == "info":
            return (
                CommandResult(1, stderr="Cannot connect")
                if self.preflight_error
                else CommandResult(0, stdout=self.operating_system)
            )
        if args[1:3] == ["context", "inspect"]:
            return CommandResult(0, stdout=self.endpoint)
        if args[1:3] == ["image", "inspect"]:
            return (
                CommandResult(1)
                if self.missing_image
                else CommandResult(0, stdout=IMAGE_ID)
            )
        if args[1] == "pull":
            if self.pull_wait is not None:
                await self.pull_wait.wait()
            self.missing_image = False
            return CommandResult(0)
        if args[1] == "create":
            self.owner = next(
                value.split("=", 1)[1]
                for value in args
                if value.startswith("org.kerkov.execution=")
            )
            if self.started_create:
                self.started_create.set()
                await self.finish_create.wait()
            return CommandResult(0, stdout="container-id")
        if args[1] == "inspect":
            if ".State.Status" in args[3]:
                return CommandResult(0, stdout=f"exited|{self.exit_code}")
            return CommandResult(
                0,
                stdout=(
                    "foreign|owner" if self.unmanaged else "cinc-auditor|" + self.owner
                ),
            )
        if args[1] == "rm":
            return CommandResult(1 if self.remove_error else 0)
        raise AssertionError(args)


class _FakeScanRunner:
    def __init__(self):
        self.calls = []
        self.result = ScanResult(0)
        self.write_report = True
        self.log = "raw-secret-scanner-output"
        self.started = None
        self.wait = None

    async def run(self, args, **kwargs):
        self.calls.append((list(args), kwargs))
        kwargs["log_path"].write_text(self.log)
        if self.started:
            self.started.set()
            await self.wait.wait()
        if self.write_report:
            (kwargs["cwd"] / "output/source.json").write_bytes(FIXTURE.read_bytes())
        return self.result


class ComplianceScanToolTest(unittest.TestCase):
    def setUp(self):
        if os.name == "nt":
            self.skipTest("Docker controller uses Linux/macOS/WSL paths")
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.workspace = Path(self.temp.name).resolve()
        token = set_current_workspace(self.workspace)
        self.addCleanup(reset_current_workspace, token)
        profile = self.workspace / "baseline"
        (profile / "controls").mkdir(parents=True)
        (profile / "inspec.yml").write_text("name: fixture\nversion: '1.0'\n")
        (profile / "controls/check.rb").write_text(
            "describe 1 do; it { should eq 1 }; end"
        )
        (self.workspace / "key").write_text("raw-secret-key")
        (self.workspace / "key").chmod(0o600)
        (self.workspace / "known_hosts").write_text("trusted host entries")
        self.params = {
            "host": "192.0.2.10",
            "user": "audit",
            "profile": "baseline",
            "private_key_file": "key",
            "known_hosts_file": "known_hosts",
        }
        self.docker = _FakeDockerRunner()
        self.scanner = _FakeScanRunner()
        self.runtime = DockerCincRuntime(
            image="cincproject/auditor:7", runner=self.docker, scan_runner=self.scanner
        )
        self.tool = ComplianceScanTool(
            config=ConfigManager(EXECUTION_ENABLED=True), runtime=self.runtime
        )

    def test_completed_scan_preserves_failed_skipped_and_full_private_evidence(self):
        result = asyncio.run(self.tool.execute({**self.params, "max_controls": 1}))
        self.assertTrue(result.success, result.error)
        summary = json.loads(result.output)
        self.assertEqual(summary["counts"]["failed"], 1)
        self.assertEqual(len(summary["controls"]), 1)
        self.assertTrue(summary["controls_truncated"])
        normalized = json.loads(Path(summary["normalized_artifact"]).read_text())
        self.assertEqual(len(normalized["controls"]), 6)
        self.assertEqual(
            Path(summary["report_artifact"]).read_bytes(), FIXTURE.read_bytes()
        )
        self.assertNotIn("raw-secret", result.output + json.dumps(result.metadata))
        self.assertEqual(result.metadata["image_id"], IMAGE_ID)
        self.assertEqual(self.docker.calls[-1][0][1:3], ["rm", "--force"])
        self.assertEqual(Path(summary["report_artifact"]).parent.name, "output")
        self.assertFalse((Path(summary["artifact_directory"]) / "source.json").exists())
        manifest = json.loads(Path(summary["manifest_artifact"]).read_text())
        self.assertEqual(manifest["status"], "completed")
        self.assertEqual(summary["evidence_status"], "scanned")
        self.assertEqual(manifest["evidence_status"], "scanned")
        self.assertEqual(normalized["evidence_status"], "scanned")
        self.assertNotIn("import", summary["notice"])

    def test_mounts_are_scoped_and_host_verification_is_explicit(self):
        result = asyncio.run(self.tool.execute(self.params))
        self.assertTrue(result.success, result.error)
        args = next(args for args, _ in self.docker.calls if args[1] == "create")
        self.assertIn(IMAGE_ID, args)
        self.assertIn("--read-only", args)
        self.assertIn("--cap-drop=ALL", args)
        self.assertNotIn("--privileged", args)
        self.assertNotIn("--publish", args)
        self.assertNotIn("--add-host", args)
        self.assertNotIn("docker.sock", " ".join(args))
        self.assertIn("target=/etc/ssh/ssh_known_hosts,readonly", " ".join(args))
        config = json.loads(
            (
                Path(result.metadata["artifact_directory"]) / "config/connection.json"
            ).read_text()
        )
        self.assertTrue(config["verify_host_key"])
        self.assertTrue(config["non_interactive"])
        self.assertEqual(config["ssh_config_file"], [])
        self.assertFalse(config["forward_agent"])
        self.assertEqual(config["auth_methods"], ["publickey"])

    def test_macos_loopback_routes_to_host_without_changing_trust_identity(self):
        for host in ("127.0.0.1", "localhost"):
            with (
                self.subTest(host=host),
                patch("kerkov.core.compliance.cinc_runtime.sys.platform", "darwin"),
                patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
            ):
                result = asyncio.run(
                    self.tool.execute({**self.params, "host": host, "port": 2222})
                )
                self.assertTrue(result.success, result.error)
                directory = Path(result.metadata["artifact_directory"])
                config = json.loads((directory / "config/connection.json").read_text())
                self.assertEqual(config["host"], host)
                self.assertEqual(config["port"], 2222)
                self.assertTrue(config["verify_host_key"])
                ssh_config = (directory / "config/ssh_config").read_text()
                self.assertIn("HostName host.docker.internal", ssh_config)
                self.assertIn(f"HostKeyAlias [{host}]:2222", ssh_config)
                self.assertEqual(result.metadata["target"]["host"], host)
                self.assertEqual(
                    result.metadata["transport"]["host"], "host.docker.internal"
                )
                self.assertEqual(
                    (self.workspace / "known_hosts").read_text(), "trusted host entries"
                )

    def test_macos_other_loopback_addresses_are_not_silently_retargeted(self):
        for host in ("127.0.0.2", "::1"):
            with (
                self.subTest(host=host),
                patch("kerkov.core.compliance.cinc_runtime.sys.platform", "darwin"),
            ):
                result = asyncio.run(self.tool.execute({**self.params, "host": host}))
                self.assertFalse(result.success)
                self.assertIn("explicit reachable address", result.error)
        self.assertFalse(self.docker.calls)

    def test_linux_loopback_uses_host_network_and_original_ssh_identity(self):
        with (
            patch("kerkov.core.compliance.cinc_runtime.sys.platform", "linux"),
            patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
        ):
            result = asyncio.run(
                self.tool.execute({**self.params, "host": "127.0.0.1", "port": 2222})
            )
        self.assertTrue(result.success, result.error)
        args = next(args for args, _ in self.docker.calls if args[1] == "create")
        self.assertEqual(args[args.index("--network") + 1], "host")
        self.assertNotIn("--add-host", args)
        config = json.loads(
            (
                Path(result.metadata["artifact_directory"]) / "config/connection.json"
            ).read_text()
        )
        self.assertEqual(config["host"], "127.0.0.1")
        self.assertEqual(config["ssh_config_file"], [])

    def test_loopback_remote_docker_is_rejected_before_image_pull_or_creation(self):
        self.docker.endpoint = "ssh://remote.invalid"
        with patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}):
            result = asyncio.run(
                self.tool.execute({**self.params, "host": "127.0.0.1"})
            )
        self.assertFalse(result.success)
        self.assertIn("local Unix-socket", result.error)
        self.assertFalse(
            any(args[1] in {"create", "image", "pull"} for args, _ in self.docker.calls)
        )

    def test_wsl_desktop_uses_gateway_only_for_supported_local_loopback(self):
        self.docker.operating_system = "Docker Desktop\n"
        with (
            patch("kerkov.core.compliance.cinc_runtime.sys.platform", "linux"),
            patch.dict(os.environ, {"DOCKER_HOST": "", "DOCKER_CONTEXT": ""}),
        ):
            for host, expected, alias in (
                ("127.0.0.1", "host.docker.internal", "[127.0.0.1]:2222"),
                ("localhost", "host.docker.internal", "[localhost]:2222"),
                ("192.0.2.10", "192.0.2.10", None),
            ):
                result = asyncio.run(
                    self.tool.execute({**self.params, "host": host, "port": 2222})
                )
                self.assertTrue(result.success, result.error)
                self.assertEqual(result.metadata["target"]["host"], host)
                self.assertEqual(
                    result.metadata["transport"],
                    {
                        "host": expected,
                        "host_key_alias": alias,
                        "network_mode": "bridge",
                    },
                )
                directory = Path(result.metadata["artifact_directory"]) / "config"
                config = json.loads((directory / "connection.json").read_text())
                self.assertTrue(config["verify_host_key"])
                self.assertEqual(config["host"], host)
                self.assertEqual(bool(config["ssh_config_file"]), bool(alias))
                if alias:
                    text = (directory / "ssh_config").read_text()
                    self.assertIn(f"HostKeyAlias {alias}", text)
                    self.assertIn(f"HostName {expected}", text)
            result = asyncio.run(
                self.tool.execute({**self.params, "host": "127.0.0.2"})
            )
            self.assertFalse(result.success)
            self.assertIn("explicit reachable address", result.error)
            self.docker.endpoint = "ssh://remote.invalid"
            result = asyncio.run(
                self.tool.execute({**self.params, "host": "localhost"})
            )
            self.assertFalse(result.success)
            self.assertIn("local Unix-socket", result.error)
        creates = [args for args, _ in self.docker.calls if args[1] == "create"]
        self.assertEqual(len(creates), 3)
        for args in creates:
            self.assertNotIn("--network", args)
        self.assertEqual(
            ["host.docker.internal:host-gateway" in args for args in creates],
            [True, True, False],
        )

    def test_failed_scan_reports_only_a_bounded_structured_diagnosis(self):
        self.docker.exit_code = 1
        self.scanner.log = (
            "raw-secret" * 5000 + "\n[SSH] connection failed, terminating "
            "(#<Errno::ECONNREFUSED: Connection refused - connect(2) for private-name:22>)\n"
            "Transport error, can't connect to 'ssh' backend: SSH session could not be established"
        )
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertEqual(result.metadata["failure_code"], "ssh_refused")
        self.assertIn("refused", result.error)
        self.assertIn("Docker", result.error)
        self.assertNotIn("raw-secret", result.error + result.output)
        self.assertNotIn("private-name", result.error + result.output)
        path = Path(result.metadata["log_artifact"])
        self.assertEqual(path.read_text(), self.scanner.log)
        self.assertEqual(self.docker.calls[-1][0][1:3], ["rm", "--force"])
        manifest = json.loads(Path(result.metadata["manifest_artifact"]).read_text())
        self.assertEqual(manifest["failure_code"], "ssh_refused")

    def test_diagnosis_ignores_unrelated_text_and_missing_or_unreadable_logs(self):
        path = self.workspace / "scanner.log"
        self.assertEqual(assessment_failure(path)[0], "scanner")
        self.assertEqual(assessment_failure(self.workspace)[0], "scanner")
        for log, code in (
            (b"connection refused", "scanner"),
            (b"[SSH] ECONNREFUSED" + b" " * 32769, "scanner"),
            (b"Net::SSH::HostKeyMismatch", "ssh_trust"),
            (b"Net::SSH::AuthenticationFailed", "ssh_auth"),
            (b"[SSH] \xff No route to host", "ssh_unreachable"),
            (b"[SSH] getaddrinfo: Name or service not known", "ssh_dns"),
            (b"sudo: a password is required", "sudo"),
            (b"'ssh' backend: SSH session could not be established", "ssh"),
        ):
            with self.subTest(code=code):
                path.write_bytes(log)
                self.assertEqual(assessment_failure(path)[0], code)

    def test_docker_host_override_cannot_redirect_a_loopback_scan(self):
        with patch.dict(
            os.environ,
            {"DOCKER_HOST": "tcp://remote.invalid:2376", "DOCKER_CONTEXT": ""},
        ):
            result = asyncio.run(
                self.tool.execute({**self.params, "host": "127.0.0.1"})
            )
        self.assertFalse(result.success)
        self.assertIn("local Unix-socket", result.error)
        self.assertFalse(any(args[1] == "create" for args, _ in self.docker.calls))

    def test_reassessment_accepts_a_completed_unchanged_snapshot(self):
        first = asyncio.run(self.tool.execute(self.params))
        profile = Path(first.metadata["artifact_directory"]) / "profile"
        second = asyncio.run(
            self.tool.execute({**self.params, "profile": str(profile)})
        )
        self.assertTrue(second.success, second.error)
        self.assertEqual(
            first.metadata["profile_sha256"], second.metadata["profile_sha256"]
        )
        (profile / "controls/check.rb").write_text("modified executable profile")
        third = asyncio.run(self.tool.execute({**self.params, "profile": str(profile)}))
        self.assertFalse(third.success)
        self.assertIn("no longer matches", third.error)

    def test_reassessment_rejects_a_snapshot_without_a_completed_manifest(self):
        first = asyncio.run(self.tool.execute(self.params))
        manifest = Path(first.metadata["manifest_artifact"])
        data = json.loads(manifest.read_text())
        data["status"] = "failed"
        manifest.write_text(json.dumps(data))
        result = asyncio.run(
            self.tool.execute(
                {**self.params, "profile": str(manifest.parent / "profile")}
            )
        )
        self.assertFalse(result.success)
        self.assertIn("completed Cinc manifest", result.error)

    def test_missing_image_is_pulled_once_and_execution_uses_immutable_id(self):
        self.docker.missing_image = True
        result = asyncio.run(self.tool.execute(self.params))
        self.assertTrue(result.success, result.error)
        self.assertTrue(result.metadata["image_pulled"])
        self.assertEqual(sum(args[1] == "pull" for args, _ in self.docker.calls), 1)

    def test_cleanup_and_image_metadata_survive_an_execution_error(self):
        for foreign in (False, True):
            with self.subTest(foreign=foreign):
                self.docker.missing_image = True
                self.docker.remove_error = True
                self.docker.unmanaged = foreign
                self.scanner.result = ScanResult(
                    None, timed_out=True, error="scanner deadline reached"
                )
                result = asyncio.run(self.tool.execute(self.params))
                self.assertFalse(result.success)
                self.assertTrue(result.metadata["image_pulled"])
                self.assertEqual(result.metadata["image_id"], IMAGE_ID)
                self.assertTrue(result.metadata["cleanup_error"])
                self.assertIn("scanner deadline reached", result.error)
                manifest = json.loads(
                    Path(result.metadata["manifest_artifact"]).read_text()
                )
                self.assertEqual(manifest, result.metadata)

    def test_pull_deadline_names_the_phase_and_uses_remaining_budget(self):
        async def scenario():
            self.docker.pull_wait = asyncio.Event()
            self.docker.missing_image = True
            prepared = await asyncio.to_thread(
                self._prepare,
            )
            metadata = {}
            with self.assertRaisesRegex(RuntimeError, "image pull timed out") as error:
                await self.runtime.run(prepared, 0.05, metadata=metadata)
            self.assertNotIn("scanner.log", str(error.exception))
            self.assertIn("did not start", str(error.exception))
            return metadata

        metadata = asyncio.run(scenario())
        pull = next(kwargs for args, kwargs in self.docker.calls if args[1] == "pull")
        self.assertGreater(pull["timeout_seconds"], 0)
        self.assertLessEqual(pull["timeout_seconds"], 0.05)
        self.assertFalse(metadata["image_pulled"])
        self.assertFalse(any(args[1] == "create" for args, _ in self.docker.calls))

    def _prepare(self):
        return prepare_scan(
            self.workspace,
            profile=self.params["profile"],
            private_key_file=self.params["private_key_file"],
            known_hosts_file=self.params["known_hosts_file"],
            inputs_file=None,
            host=self.params["host"],
            user=self.params["user"],
            port=22,
            sudo=False,
        )

    def test_root_profile_excludes_generated_artifacts_and_explicit_ssh_files(self):
        (self.workspace / "inspec.yml").write_text("name: fixture\n")
        artifact = self.workspace / "artifacts/old-run/secret.json"
        artifact.parent.mkdir(parents=True)
        artifact.write_text("previous raw evidence")
        self.params["profile"] = "."
        first = asyncio.run(self.tool.execute(self.params))
        second = asyncio.run(self.tool.execute(self.params))
        self.assertTrue(first.success, first.error)
        self.assertTrue(second.success, second.error)
        self.assertEqual(
            first.metadata["profile_sha256"], second.metadata["profile_sha256"]
        )
        snapshot = Path(second.metadata["artifact_directory"]) / "profile"
        self.assertTrue((snapshot / "baseline/controls/check.rb").is_file())
        for excluded in ("artifacts", "key", "known_hosts"):
            self.assertFalse((snapshot / excluded).exists())

    def test_profiles_in_artifact_subtree_are_rejected_before_snapshotting(self):
        for relative in ("artifacts", "artifacts/compliance", "artifacts/custom"):
            with self.subTest(relative=relative):
                source = self.workspace / relative
                source.mkdir(parents=True, exist_ok=True)
                (source / "inspec.yml").write_text("name: fixture\n")
                before = set((self.workspace / "artifacts").rglob("*"))
                result = asyncio.run(
                    self.tool.execute({**self.params, "profile": relative})
                )
                self.assertFalse(result.success)
                self.assertIn("outside the workspace artifact subtree", result.error)
                self.assertEqual(set((self.workspace / "artifacts").rglob("*")), before)
        self.assertFalse(self.docker.calls)

    def test_unreadable_control_directory_rejects_incomplete_snapshot(self):
        blocked = self.workspace / "baseline/controls/restricted"
        blocked.mkdir()
        (blocked / "omitted.rb").write_text("describe 1 do; it { should eq 2 }; end")
        scandir = os.scandir

        def scan(path):
            if isinstance(path, (str, Path)) and Path(path) == blocked:
                raise PermissionError("unreadable control directory")
            return scandir(path)

        with patch("kerkov.core.compliance.cinc_runtime.os.scandir", side_effect=scan):
            result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("unreadable control directory", result.error)
        self.assertEqual(list((self.workspace / "artifacts/compliance").iterdir()), [])
        self.assertFalse(self.docker.calls)

    def test_runtime_without_exit_code_returns_failed_result_and_manifest(self):
        self.tool._runtime = AsyncMock()
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("did not complete an assessment", result.error)
        manifest = json.loads(Path(result.metadata["manifest_artifact"]).read_text())
        self.assertEqual(manifest["status"], "failed")

    def test_snapshot_rejections_remove_partial_artifacts(self):
        for limit, value in (("MAX_PROFILE_FILES", 1), ("MAX_PROFILE_BYTES", 1)):
            with (
                self.subTest(limit=limit),
                patch("kerkov.core.compliance.cinc_runtime." + limit, value),
            ):
                result = asyncio.run(self.tool.execute(self.params))
                self.assertFalse(result.success)
                self.assertEqual(
                    list((self.workspace / "artifacts/compliance").iterdir()), []
                )
        (self.workspace / "baseline/z-link").symlink_to(self.workspace / "key")
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertEqual(list((self.workspace / "artifacts/compliance").iterdir()), [])
        self.assertFalse(self.docker.calls)

    def test_private_key_requires_current_user_ownership(self):
        with patch(
            "kerkov.core.compliance.cinc_runtime.os.getuid",
            return_value=os.getuid() + 1,
        ):
            result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("owned by the current user", result.error)
        self.assertFalse((self.workspace / "artifacts").exists())

    def test_malformed_scanner_evidence_survives_failed_parsing(self):
        with patch(
            "kerkov.core.compliance.cinc_report.parse_report",
            side_effect=ValueError("Invalid Cinc/InSpec JSON report"),
        ):
            result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        evidence = Path(result.metadata["report_artifact"])
        self.assertEqual(evidence.read_bytes(), FIXTURE.read_bytes())
        self.assertEqual(evidence.parent.name, "output")
        self.assertFalse((evidence.parent.parent / "source.json").exists())
        self.assertNotIn("normalized_artifact", result.metadata)

    def test_execution_gate_prevents_docker_and_artifact_side_effects(self):
        tool = ComplianceScanTool(
            config=ConfigManager(EXECUTION_ENABLED=False), runtime=self.runtime
        )
        result = asyncio.run(tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertFalse(self.docker.calls)
        self.assertFalse((self.workspace / "artifacts").exists())

    def test_invalid_requests_never_reach_docker(self):
        for changes in (
            {"host": "ssh://user:secret@host"},
            {"host": "-flag"},
            {"port": 0},
            {"private_key_file": "../key"},
            {"profile": "../baseline"},
            {"password": "secret"},
            {"profile": "https://example.com/profile"},
        ):
            with self.subTest(changes=changes):
                self.assertFalse(
                    asyncio.run(self.tool.execute({**self.params, **changes})).success
                )
        self.assertFalse(self.docker.calls)

    def test_missing_report_and_invalid_exit_are_execution_failures(self):
        self.scanner.write_report = False
        self.assertFalse(asyncio.run(self.tool.execute(self.params)).success)
        self.scanner.write_report = True
        self.docker.exit_code = 1
        self.assertFalse(asyncio.run(self.tool.execute(self.params)).success)
        self.assertEqual(sum(args[1] == "rm" for args, _ in self.docker.calls), 2)

    def test_timeout_removes_the_owned_container_and_reports_failure(self):
        self.scanner.result = ScanResult(None, timed_out=True)
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("did not finish", result.error)
        self.assertEqual(self.docker.calls[-1][0][1], "rm")

    def test_snapshot_is_stable_and_credential_files_are_not_copied(self):
        first = asyncio.run(self.tool.execute(self.params))
        second = asyncio.run(self.tool.execute(self.params))
        self.assertEqual(
            first.metadata["profile_sha256"], second.metadata["profile_sha256"]
        )
        self.assertNotEqual(
            first.metadata["container_name"], second.metadata["container_name"]
        )
        directory = Path(first.metadata["artifact_directory"])
        self.assertNotIn(
            "raw-secret-key",
            "".join(
                path.read_text() for path in directory.rglob("*") if path.is_file()
            ),
        )
        (self.workspace / "baseline/controls/check.rb").write_text("changed profile")
        third = asyncio.run(self.tool.execute(self.params))
        self.assertNotEqual(
            first.metadata["profile_sha256"], third.metadata["profile_sha256"]
        )
        self.assertNotEqual(
            (directory / "profile/controls/check.rb").read_text(), "changed profile"
        )

    def test_broad_key_permissions_and_mount_path_injection_are_rejected(self):
        (self.workspace / "key").chmod(0o644)
        self.assertFalse(asyncio.run(self.tool.execute(self.params)).success)
        (self.workspace / "key").chmod(0o600)
        (self.workspace / "bad,key").write_text("fixture")
        (self.workspace / "bad,key").chmod(0o600)
        self.assertFalse(
            asyncio.run(
                self.tool.execute({**self.params, "private_key_file": "bad,key"})
            ).success
        )
        self.assertFalse(self.docker.calls)

    def test_preflight_errors_are_actionable_and_do_not_create_a_container(self):
        self.docker.preflight_error = True
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("Docker", result.error)
        self.assertFalse(any(args[1] == "create" for args, _ in self.docker.calls))

    def test_cleanup_never_removes_a_container_with_foreign_labels(self):
        self.docker.unmanaged = True
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("ownership labels", result.metadata["cleanup_error"])
        self.assertFalse(any(args[1] == "rm" for args, _ in self.docker.calls))

    def test_cleanup_failure_is_visible(self):
        self.docker.remove_error = True
        result = asyncio.run(self.tool.execute(self.params))
        self.assertFalse(result.success)
        self.assertIn("Could not remove", result.metadata["cleanup_error"])

    def test_mutable_executable_profile_grants_cannot_be_saved(self):
        self.assertFalse(self.tool.approval_scope(self.params).saveable)

    def test_project_preparation_reuses_owned_runtime_without_ssh_mounts(self):
        self.docker.exit_code = 0
        directory = self.workspace / "preparation"
        (directory / "profile").mkdir(parents=True)
        (directory / "output").mkdir()
        prepared = PreparedCincProject(directory, "a" * 32)
        metadata = asyncio.run(
            DockerCincRuntime(
                image="fixture/cinc:7", runner=self.docker, scan_runner=self.scanner
            ).run(prepared, 60)
        )
        create = next(args for args, _ in self.docker.calls if args[1] == "create")
        self.assertIn("--network", create)
        self.assertIn("none", create)
        self.assertIn("--vendor-cache=/tmp/kerkov-profile-cache", create)
        self.assertNotIn("/run/kerkov/private_key", " ".join(create))
        self.assertEqual(metadata["project_operation"], "check")
        self.assertIsNone(metadata["cleanup_error"])
        self.assertEqual(self.docker.calls[-1][0][1], "rm")

    def test_profile_snapshot_rejects_dependencies_and_symlinks(self):
        metadata = self.workspace / "baseline/inspec.yml"
        metadata.write_text(
            "name: fixture\ndepends: [{name: remote, url: 'https://example.com'}]\n"
        )
        self.assertFalse(asyncio.run(self.tool.execute(self.params)).success)
        metadata.write_text("name: fixture\n")
        (self.workspace / "baseline/key-link").symlink_to(self.workspace / "key")
        self.assertFalse(asyncio.run(self.tool.execute(self.params)).success)
        self.assertFalse(self.docker.calls)

    def test_vendored_project_identity_and_cache_survive_scan_and_reassessment(self):
        project = self.workspace / "upstream"
        _create_mock_bundle(project)
        (project / "inspec.yml").write_text(
            (project / "inspec.yml").read_text().replace("upstream-project", "fixture")
        )
        first = asyncio.run(self.tool.execute({**self.params, "profile": str(project)}))
        self.assertTrue(first.success, first.error)
        bundle = first.metadata["profile_bundle"]
        self.assertEqual(bundle["name"], "fixture")
        self.assertEqual(bundle["version"], "2.0.0")
        self.assertEqual(bundle["dependencies"][0]["profile_name"], "resource-project")
        self.assertNotIn("private-input-default", first.output)
        create = next(args for args, _ in self.docker.calls if args[1] == "create")
        self.assertIn("--vendor-cache=/tmp/kerkov-profile-cache", create)
        snapshot = Path(first.metadata["artifact_directory"]) / "profile"
        second = asyncio.run(
            self.tool.execute({**self.params, "profile": str(snapshot)})
        )
        self.assertTrue(second.success, second.error)
        self.assertEqual(second.metadata["profile_bundle"], bundle)
        self.assertEqual(
            second.metadata["profile_sha256"], first.metadata["profile_sha256"]
        )
        (snapshot / "vendor" / ("1" * 64) / "libraries/shared.rb").write_text("changed")
        third = asyncio.run(
            self.tool.execute({**self.params, "profile": str(snapshot)})
        )
        self.assertFalse(third.success)
        self.assertIn("no longer matches", third.error)

    def test_cancellation_during_scan_removes_only_the_owned_container(self):
        async def scenario():
            self.scanner.started, self.scanner.wait = asyncio.Event(), asyncio.Event()
            task = asyncio.create_task(self.tool.execute(self.params))
            await self.scanner.started.wait()
            task.cancel()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        self.assertEqual(self.docker.calls[-1][0][1], "rm")

    def test_cancellation_during_create_waits_for_late_creation_then_cleans_it(self):
        async def scenario():
            self.docker.started_create, self.docker.finish_create = (
                asyncio.Event(),
                asyncio.Event(),
            )
            task = asyncio.create_task(self.tool.execute(self.params))
            await self.docker.started_create.wait()
            task.cancel()
            await asyncio.sleep(0)
            self.docker.finish_create.set()
            with self.assertRaises(asyncio.CancelledError):
                await task

        asyncio.run(scenario())
        self.assertEqual(self.docker.calls[-1][0][1], "rm")
        self.assertFalse(self.scanner.calls)
