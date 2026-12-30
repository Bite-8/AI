import json
import hashlib
import io
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
import urllib.request
from copy import deepcopy
from pathlib import Path
from unittest.mock import patch

from mark2 import dependency_lock, runtime_builder


LOCK = dependency_lock.read_dependency_lock()
INVENTORY = dependency_lock.expected_runtime_inventory(LOCK)


class FakeRun:
    def __init__(
        self,
        *,
        pip_version="26.0",
        inventory=None,
        fail=None,
        target_python="3.14",
        before_install=None,
    ):
        self.pip_version = pip_version
        self.inventory = deepcopy(INVENTORY if inventory is None else inventory)
        self.fail = fail
        self.target_python = target_python
        self.before_install = before_install
        self.calls = []

    def __call__(self, args, **kwargs):
        args = list(args)
        self.calls.append((args, kwargs))
        if args[-1] == "verify":
            return subprocess.CompletedProcess(args, 0, json.dumps({"version": self.pip_version, "sha256": args[-3]}), "")
        if "venv" in args:
            staging = Path(args[-1])
            (staging / "bin").mkdir(parents=True)
            (staging / "bin" / "python").touch()
            return subprocess.CompletedProcess(args, 1 if self.fail == "venv" else 0, "", "failed")
        if "install" in args:
            if self.before_install is not None:
                self.before_install(args)
            return subprocess.CompletedProcess(args, 1 if self.fail == "install" else 0, "", "failed")
        if len(args) > 1 and args[1] == "-I":
            if args[-1] == runtime_builder.IDENTITY_PROGRAM:
                identity = {
                    "platform_system": "Linux",
                    "platform_machine": "x86_64",
                    "implementation": "cpython",
                    "python_version": self.target_python,
                    "abi": "cp314",
                }
                return subprocess.CompletedProcess(args, 0, json.dumps(identity), "")
            if self.fail == "inventory-command":
                return subprocess.CompletedProcess(args, 1, "", "failed")
            output = "not-json" if self.fail == "inventory-json" else json.dumps(self.inventory)
            return subprocess.CompletedProcess(args, 0, output, "")
        raise AssertionError(f"unexpected command: {args}")


def fixed_identity():
    return runtime_builder.RuntimeIdentity(
        platform_system="Linux",
        platform_machine="x86_64",
        implementation="cpython",
        python_version="3.14",
        abi="cp314",
        executable="/fixed/python3.14",
    )


class RuntimeBuilderTests(unittest.TestCase):
    def build(self, root, fake, **kwargs):
        process_environment = kwargs.pop("process_environment", {"PATH": "/usr/bin"})
        lock = json.loads(runtime_builder.DEFAULT_BUILD_TOOL_LOCK.read_text())
        lock["sha256"] = hashlib.sha256(b"test wheel").hexdigest()
        lock_path = Path(root).parent / (Path(root).name + "-tool-lock.json")
        lock_path.write_text(json.dumps(lock))
        self.addCleanup(lock_path.unlink, missing_ok=True)
        def download(_lock, path):
            path.write_bytes(b"test wheel")
        return runtime_builder.build_runtime(
            Path(root) / "runtime",
            build_tool_lock_path=lock_path,
            download=download,
            identity=fixed_identity(),
            run=fake,
            process_environment=process_environment,
            **kwargs,
        )

    def test_builds_seedless_environment_and_reports_machine_readable_identity(self):
        fake = FakeRun()
        with tempfile.TemporaryDirectory() as folder:
            result = self.build(folder, fake)
            destination = Path(folder) / "runtime"
            self.assertTrue(destination.is_dir())
            self.assertEqual(result["status"], "built")
            self.assertEqual(result["package_count"], 82)
            self.assertEqual(result["destination"], str(destination))
            self.assertEqual(result["interpreter"]["executable"], str(destination / "bin" / "python"))
            self.assertEqual(result["builder"]["pip_version"], "26.0")
            self.assertEqual(
                result["dependency_lock_sha256"], dependency_lock.dependency_lock_sha256(LOCK)
            )

        commands = [call[0] for call in fake.calls]
        self.assertEqual(commands[0][0:5], ["/fixed/python3.14", "-I", "-S", "-c", "LAUNCHER = " + repr(runtime_builder.PIP_LAUNCHER) + "\n" + runtime_builder.PIP_LAUNCHER])
        self.assertEqual(commands[0][-1], "verify")
        self.assertEqual(
            commands[1],
            ["/fixed/python3.14", "-I", "-m", "venv", "--without-pip", commands[1][5]],
        )
        self.assertEqual(commands[2][1:3], ["-I", "-c"])
        install = commands[3]
        self.assertEqual(install[0], "/fixed/python3.14")
        self.assertEqual(install[1:5], ["-I", "-S", "-c", "LAUNCHER = " + repr(runtime_builder.PIP_LAUNCHER) + "\n" + runtime_builder.PIP_LAUNCHER])
        self.assertEqual(install[8:10], ["--python", str(Path(commands[1][-1]) / "bin" / "python")])
        self.assertNotIn("--isolated", install)
        for required in (
            "--no-input",
            "--require-hashes",
            "--only-binary=:all:",
            "--index-url=https://pypi.org/simple",
            "--no-deps",
        ):
            self.assertIn(required, install)
        self.assertEqual(commands[4][1:3], ["-I", "-c"])
        install_environment = fake.calls[3][1]["env"]
        self.assertEqual(install_environment["PIP_CONFIG_FILE"], "/dev/null")
        self.assertEqual(install_environment["PYTHONNOUSERSITE"], "1")

    def test_builder_python_commands_ignore_python_import_overrides(self):
        fake = FakeRun()
        poisoned_environment = {
            "PATH": "/usr/bin",
            "PYTHONHOME": "/unreviewed/home",
            "PYTHONPATH": "/unreviewed/modules",
            "PYTHONUSERBASE": "/unreviewed/user-base",
        }
        with tempfile.TemporaryDirectory() as folder:
            self.build(folder, fake, process_environment=poisoned_environment)

        version_command, version_kwargs = fake.calls[0]
        venv_command, venv_kwargs = fake.calls[1]
        install_command, install_kwargs = fake.calls[3]
        self.assertEqual(version_command[:5], ["/fixed/python3.14", "-I", "-S", "-c", "LAUNCHER = " + repr(runtime_builder.PIP_LAUNCHER) + "\n" + runtime_builder.PIP_LAUNCHER])
        self.assertEqual(venv_command[:4], ["/fixed/python3.14", "-I", "-m", "venv"])
        self.assertEqual(install_command[1:5], ["-I", "-S", "-c", "LAUNCHER = " + repr(runtime_builder.PIP_LAUNCHER) + "\n" + runtime_builder.PIP_LAUNCHER])
        for kwargs in (version_kwargs, venv_kwargs, install_kwargs):
            self.assertEqual(kwargs["env"]["PYTHONNOUSERSITE"], "1")
            self.assertNotIn("PYTHONHOME", kwargs["env"])
            self.assertNotIn("PYTHONPATH", kwargs["env"])
            self.assertNotIn("PYTHONUSERBASE", kwargs["env"])

    def test_pip_commands_disable_all_inherited_configuration_sources(self):
        fake = FakeRun()
        poisoned_environment = {
            "PATH": "/usr/bin",
            "PIP_CONFIG_FILE": "/unreviewed/pip.conf",
            "PIP_INDEX_URL": "https://unreviewed.example/simple",
            "PIP_EXTRA_INDEX_URL": "https://credential@unreviewed.example/simple",
            "PIP_FIND_LINKS": "/unreviewed/wheels",
            "PIP_CERT": "/unreviewed/client.pem",
            "PIP_TRUSTED_HOST": "unreviewed.example",
        }
        with tempfile.TemporaryDirectory() as folder:
            self.build(folder, fake, process_environment=poisoned_environment)

        version_command, version_kwargs = fake.calls[0]
        install_command, install_kwargs = fake.calls[3]
        self.assertNotIn("--isolated", version_command)
        self.assertNotIn("--isolated", install_command)
        for kwargs in (version_kwargs, install_kwargs):
            pip_environment = {
                name: value
                for name, value in kwargs["env"].items()
                if name.startswith("PIP_")
            }
            self.assertEqual(pip_environment, {"PIP_CONFIG_FILE": os.devnull})

    def test_rejects_target_mismatch_before_commands_or_destination_creation(self):
        fake = FakeRun()
        bad = fixed_identity().__class__(**{**fixed_identity().__dict__, "python_version": "3.13"})
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "fixed target"):
                runtime_builder.build_runtime(Path(folder) / "runtime", identity=bad, run=fake)
            self.assertFalse((Path(folder) / "runtime").exists())
        self.assertEqual(fake.calls, [])

    def test_rejects_pip_mismatch_without_creating_staging(self):
        fake = FakeRun(pip_version="25.3")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "verification mismatch"):
                self.build(folder, fake)
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(len(fake.calls), 1)

    def test_rejects_target_interpreter_mismatch_before_install(self):
        fake = FakeRun(target_python="3.13")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(ValueError, "fixed target"):
                self.build(folder, fake)
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(len(fake.calls), 3)
        self.assertNotIn("install", [argument for call, _ in fake.calls for argument in call])

    def test_rejects_existing_destination_before_builder_command(self):
        fake = FakeRun()
        with tempfile.TemporaryDirectory() as folder:
            (Path(folder) / "runtime").mkdir()
            with self.assertRaises(FileExistsError):
                self.build(folder, fake)
        self.assertEqual(fake.calls, [])

    def test_rejects_invalid_lock_before_commands_or_filesystem_changes(self):
        fake = FakeRun()
        with tempfile.TemporaryDirectory() as folder, patch.object(
            runtime_builder, "read_dependency_lock", side_effect=ValueError("invalid lock")
        ):
            with self.assertRaisesRegex(ValueError, "invalid lock"):
                self.build(folder, fake)
            self.assertEqual(list(Path(folder).iterdir()), [])
        self.assertEqual(fake.calls, [])

    def test_install_failure_removes_owned_staging_and_does_not_publish(self):
        fake = FakeRun(fail="install")
        with tempfile.TemporaryDirectory() as folder:
            with self.assertRaisesRegex(RuntimeError, "command failed"):
                self.build(folder, fake)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_install_uses_validated_lock_when_source_requirements_changes(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "requirements.lock"
            original = dependency_lock.DEFAULT_HASHED_REQUIREMENTS.read_text(encoding="utf-8")
            source.write_text(original, encoding="utf-8")
            observed = {}
            replacement = original.replace(
                LOCK["packages"][0]["artifact"]["sha256"], "0" * 64, 1
            )
            self.assertNotEqual(replacement, original)

            def replace_source_and_read_install_input(args):
                source.write_text(replacement, encoding="utf-8")
                requirement_argument = next(
                    argument for argument in args if argument.startswith("--requirement=")
                )
                install_path = Path(requirement_argument.split("=", 1)[1])
                observed["path"] = install_path
                observed["content"] = install_path.read_text(encoding="utf-8")

            self.build(
                folder,
                FakeRun(before_install=replace_source_and_read_install_input),
                requirements_path=source,
            )

            self.assertNotEqual(observed["path"], source)
            self.assertEqual(
                observed["content"], runtime_builder._render_validated_requirements(LOCK)
            )
            self.assertFalse(
                (Path(folder) / "runtime" / ".mark2-validated-requirements.lock").exists()
            )

    def test_destination_created_at_publish_boundary_is_not_replaced(self):
        fake = FakeRun()
        publish = runtime_builder._publish_no_replace
        with tempfile.TemporaryDirectory() as folder:
            destination = Path(folder) / "runtime"

            def race(staging, target):
                self.assertEqual(target, destination)
                target.mkdir()
                publish(staging, target)

            with patch.object(runtime_builder, "_publish_no_replace", side_effect=race):
                with self.assertRaises(FileExistsError):
                    self.build(folder, fake)

            self.assertTrue(destination.is_dir())
            self.assertEqual(list(destination.iterdir()), [])
            self.assertEqual(
                [entry.name for entry in Path(folder).iterdir() if entry != destination], []
            )

    def test_inventory_addition_missing_and_version_difference_fail_closed(self):
        cases = {
            "additional": INVENTORY + [{"name": "unreviewed", "version": "1.0"}],
            "missing": INVENTORY[1:],
            "version_mismatches": [
                {**item, "version": "999"} if index == 0 else item
                for index, item in enumerate(INVENTORY)
            ],
        }
        for expected, inventory in cases.items():
            with self.subTest(expected=expected), tempfile.TemporaryDirectory() as folder:
                with self.assertRaisesRegex(ValueError, expected):
                    self.build(folder, FakeRun(inventory=inventory))
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_invalid_inventory_metadata_and_json_fail_closed(self):
        cases = (
            FakeRun(inventory=[{"name": "not_canonical", "version": "1"}]),
            FakeRun(fail="inventory-json"),
        )
        for fake in cases:
            with self.subTest(fail=fake.fail), tempfile.TemporaryDirectory() as folder:
                with self.assertRaises(ValueError):
                    self.build(folder, fake)
                self.assertEqual(list(Path(folder).iterdir()), [])

    def test_cleanup_failure_is_reported_and_incomplete_environment_is_not_published(self):
        fake = FakeRun(fail="install")
        with tempfile.TemporaryDirectory() as folder, patch.object(
            runtime_builder.shutil, "rmtree", side_effect=OSError("denied")
        ):
            with self.assertRaisesRegex(RuntimeError, "failed to clean owned staging"):
                self.build(folder, fake)
            entries = list(Path(folder).iterdir())
            self.assertEqual(len(entries), 2)
            self.assertTrue(any(entry.name.startswith(".runtime.building-") for entry in entries))
            self.assertTrue(any(entry.name.startswith(".runtime.tool-") for entry in entries))


class BuildToolTests(unittest.TestCase):
    def test_downloader_uses_no_proxy_and_checks_response_and_hash(self):
        url = "https://files.pythonhosted.org/packages/test.whl"
        class Response(io.BytesIO):
            def geturl(self):
                return url
        class Opener:
            def open(self, requested, timeout):
                self.requested = (requested, timeout)
                return Response(b"wheel")
        opener = Opener()
        lock = {"url": url, "sha256": hashlib.sha256(b"wheel").hexdigest()}
        with tempfile.TemporaryDirectory() as folder, patch.object(urllib.request, "build_opener", return_value=opener) as build:
            path = Path(folder) / "tool.whl"
            runtime_builder._download_tool(lock, path)
            self.assertEqual(path.read_bytes(), b"wheel")
            self.assertEqual(opener.requested, (url, 60))
            handlers = build.call_args.args
            self.assertIsInstance(handlers[0], urllib.request.ProxyHandler)
            self.assertEqual(handlers[0].proxies, {})
            self.assertIsInstance(handlers[1], runtime_builder._ApprovedRedirect)
            path.unlink()
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                runtime_builder._download_tool(dict(lock, sha256="0" * 64), path)
            path.unlink()
            with patch.object(opener, "open", side_effect=OSError("download failed")):
                with self.assertRaisesRegex(OSError, "download failed"):
                    runtime_builder._download_tool(lock, path)
            self.assertFalse(path.exists())

    def test_downloader_rejects_unapproved_response_url(self):
        class Response(io.BytesIO):
            def geturl(self):
                return "https://evil.example/packages/test.whl"
        with tempfile.TemporaryDirectory() as folder, patch.object(urllib.request, "build_opener") as build:
            build.return_value.open.return_value = Response(b"wheel")
            with self.assertRaisesRegex(ValueError, "approved HTTPS"):
                runtime_builder._download_tool({"url": "https://files.pythonhosted.org/packages/test.whl", "sha256": "0" * 64}, Path(folder) / "tool.whl")

    def test_install_command_runs_in_isolated_target_interpreter(self):
        fake = FakeRun()
        with tempfile.TemporaryDirectory() as folder:
            RuntimeBuilderTests.build(self, folder, fake)
            args = fake.calls[3][0]
            venv = Path(folder) / "actual-venv"
            subprocess.run([sys.executable, "-I", "-m", "venv", "--without-pip", str(venv)], check=True)
            wheel = Path(folder) / "synthetic.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("pip/__init__.py", "__version__ = '26.0'\n")
                archive.writestr("pip/_internal/__init__.py", "")
                archive.writestr("pip/_internal/cli/__init__.py", "")
                archive.writestr("pip/_internal/cli/main_parser.py", "import subprocess\n")
                archive.writestr("pip/__main__.py", "import json, os, sys, subprocess\nif '_PIP_RUNNING_IN_SUBPROCESS' not in os.environ:\n os.environ['_PIP_RUNNING_IN_SUBPROCESS']='1'\n sys.exit(subprocess.run([sys.argv[2], 'runnable-pip'] + sys.argv[1:]).returncode)\nprint(json.dumps({'isolated': sys.flags.isolated, 'prefix': sys.prefix, 'argv': sys.argv[1:]}))\n")
            args[0] = sys.executable
            args[9] = str(venv / "bin" / "python")
            args[5] = str(wheel)
            args[6] = hashlib.sha256(wheel.read_bytes()).hexdigest()
            result = subprocess.run(args, capture_output=True, text=True, check=True)
            observed = json.loads(result.stdout)
            self.assertEqual(observed["isolated"], 1)
            self.assertEqual(observed["prefix"], str(venv))
            self.assertEqual(observed["argv"], args[8:])
            self.assertIn("--require-hashes", observed["argv"])
            self.assertIn("--no-deps", observed["argv"])

    def test_invalid_lock_fields_and_urls_fail_before_download(self):
        original = json.loads(runtime_builder.DEFAULT_BUILD_TOOL_LOCK.read_text())
        for key, value in (("version", "25.0"), ("sha256", "bad"),
                           ("url", "https://user@files.pythonhosted.org/packages/pip-26.0-py3-none-any.whl"),
                           ("url", "http://files.pythonhosted.org/packages/pip-26.0-py3-none-any.whl")):
            with self.subTest(key=key, value=value), tempfile.TemporaryDirectory() as folder:
                lock = dict(original, **{key: value})
                path = Path(folder) / "lock.json"
                path.write_text(json.dumps(lock))
                with self.assertRaises(ValueError):
                    runtime_builder._read_build_tool_lock(path)

    def test_redirect_rejects_unapproved_host(self):
        redirect = runtime_builder._ApprovedRedirect()
        request = urllib.request.Request("https://files.pythonhosted.org/packages/a")
        with self.assertRaises(ValueError):
            redirect.redirect_request(request, None, 302, "redirect", {}, "https://evil.example/a")
        approved = redirect.redirect_request(request, None, 302, "redirect", {}, "https://files.pythonhosted.org/packages/b")
        self.assertEqual(approved.full_url, "https://files.pythonhosted.org/packages/b")

    def test_download_and_hash_failure_clean_tool_directory(self):
        with tempfile.TemporaryDirectory() as folder:
            def wrong(lock, path):
                path.write_bytes(b"wrong")
            with self.assertRaisesRegex(ValueError, "hash mismatch"):
                runtime_builder.build_runtime(Path(folder) / "runtime", identity=fixed_identity(), run=FakeRun(), download=wrong)
            self.assertEqual(list(Path(folder).iterdir()), [])
            def failed(lock, path):
                raise OSError("download failed")
            with self.assertRaisesRegex(OSError, "download failed"):
                runtime_builder.build_runtime(Path(folder) / "runtime", identity=fixed_identity(), run=FakeRun(), download=failed)
            self.assertEqual(list(Path(folder).iterdir()), [])

    def test_launcher_executes_only_verified_synthetic_wheel(self):
        with tempfile.TemporaryDirectory() as folder:
            wheel = Path(folder) / "synthetic.whl"
            with zipfile.ZipFile(wheel, "w") as archive:
                archive.writestr("pip/__init__.py", "__version__ = '26.0'\n")
                archive.writestr("pip/__main__.py", "import sys; print('called:' + ','.join(sys.argv[1:]))\n")
            digest = hashlib.sha256(wheel.read_bytes()).hexdigest()
            base = [sys.executable, "-I", "-S", "-c", runtime_builder.PIP_LAUNCHER, str(wheel), digest, "26.0"]
            verified = subprocess.run(base + ["verify"], capture_output=True, text=True, check=True)
            self.assertEqual(json.loads(verified.stdout), {"version": "26.0", "sha256": digest})
            invoked = subprocess.run(base + ["install", "--no-deps"], capture_output=True, text=True, check=True, env={"_PIP_RUNNING_IN_SUBPROCESS": "1"})
            self.assertEqual(invoked.stdout.strip(), "called:install,--no-deps")

    def test_launcher_refuses_hash_mismatch_without_pip_import(self):
        with tempfile.TemporaryDirectory() as folder:
            wheel = Path(folder) / "fake.whl"
            wheel.write_bytes(b"not a wheel")
            result = subprocess.run([sys.executable, "-I", "-c", runtime_builder.PIP_LAUNCHER, str(wheel), "0" * 64, "26.0", "verify"], capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn("hash mismatch", result.stderr)


if __name__ == "__main__":
    unittest.main()
