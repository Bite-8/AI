"""Build the fixed-target Mark2 runtime from the reviewed dependency lock."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from .dependency_lock import (
    DEFAULT_DIRECT_REQUIREMENTS,
    DEFAULT_HASHED_REQUIREMENTS,
    DEFAULT_LOCK,
    DEFAULT_PROFILE,
    dependency_lock_sha256,
    expected_runtime_inventory,
    read_dependency_lock,
)
from .environment import normalize_distribution_inventory


APPROVED_PIP_VERSION = "26.0"
APPROVED_INDEX = "https://pypi.org/simple"
AT_FDCWD = -100
RENAME_NOREPLACE = 1

DEFAULT_BUILD_TOOL_LOCK = Path(__file__).with_name("build-tool-lock.json")
PIP_LAUNCHER = r"""
import hashlib, json, os, runpy, subprocess, sys
wheel, digest, version = sys.argv[1:4]
with open(wheel, "rb") as stream:
    actual = hashlib.sha256(stream.read()).hexdigest()
if actual != digest:
    raise SystemExit("build tool artifact hash mismatch")
sys.path.insert(0, wheel)
import pip
if pip.__version__ != version or not pip.__file__.startswith(wheel + "/"):
    raise SystemExit("build tool identity mismatch")
if sys.argv[4] == "verify":
    print(json.dumps({"version": pip.__version__, "sha256": actual}))
else:
    arguments = sys.argv[4:]
    if "_PIP_RUNNING_IN_SUBPROCESS" not in os.environ:
        if len(arguments) < 2 or arguments[0] != "--python":
            raise SystemExit("expected explicit target interpreter")
        target = arguments[1]
        original_run = subprocess.run
        def isolated_reexec(cmd, *args, **kwargs):
            subprocess.run = original_run
            if cmd[0] != target or cmd[2:] != arguments:
                raise SystemExit("unexpected pip re-execution")
            return original_run([target, "-I", "-S", "-c", LAUNCHER, wheel, digest, version] + arguments, *args, **kwargs)
        import pip._internal.cli.main_parser
        pip._internal.cli.main_parser.subprocess.run = isolated_reexec
    sys.argv = ["pip"] + arguments
    runpy.run_module("pip", run_name="__main__", alter_sys=True)
""".strip()


def _validate_tool_url(url: str) -> None:
    parsed = urllib.parse.urlsplit(url)
    if (parsed.scheme != "https" or parsed.netloc != "files.pythonhosted.org"
            or parsed.query or parsed.fragment or not parsed.path.startswith("/packages/")):
        raise ValueError("build tool URL must use the approved HTTPS artifact host")


def _read_build_tool_lock(path: Path) -> tuple[dict[str, str], str]:
    raw = path.read_bytes()
    lock = json.loads(raw)
    if not isinstance(lock, dict) or set(lock) != {"project", "version", "filename", "url", "sha256"}:
        raise ValueError("invalid build tool lock schema")
    if lock["project"] != "pip" or lock["version"] != APPROVED_PIP_VERSION or lock["filename"] != "pip-26.0-py3-none-any.whl":
        raise ValueError("invalid build tool identity")
    if not isinstance(lock["url"], str) or not isinstance(lock["sha256"], str):
        raise ValueError("invalid build tool lock fields")
    _validate_tool_url(lock["url"])
    if not lock["url"].endswith("/" + lock["filename"]) or not re.fullmatch(r"[0-9a-f]{64}", lock["sha256"]):
        raise ValueError("invalid build tool artifact or hash")
    return lock, hashlib.sha256(raw).hexdigest()


class _ApprovedRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        _validate_tool_url(newurl)
        return super().redirect_request(req, fp, code, msg, headers, newurl)


def _download_tool(lock: Mapping[str, str], path: Path) -> None:
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _ApprovedRedirect())
    with opener.open(lock["url"], timeout=60) as response, path.open("xb") as target:
        _validate_tool_url(response.geturl())
        shutil.copyfileobj(response, target)
    if hashlib.sha256(path.read_bytes()).hexdigest() != lock["sha256"]:
        raise ValueError("build tool artifact hash mismatch")


def _tool_command(executable: str, wheel: Path, lock: Mapping[str, str]) -> list[str]:
    return [executable, "-I", "-S", "-c", "LAUNCHER = " + repr(PIP_LAUNCHER) + "\n" + PIP_LAUNCHER, str(wheel), lock["sha256"], lock["version"]]


INVENTORY_PROGRAM = r"""
import importlib.metadata
import json
import re

project_name = re.compile(r"^[A-Za-z0-9]+(?:[._-]+[A-Za-z0-9]+)*$")
version_pattern = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.!+_-]*$")
inventory = []
seen = set()
for distribution in importlib.metadata.distributions():
    raw_name = distribution.metadata["Name"]
    version = distribution.version
    if not isinstance(raw_name, str) or not project_name.fullmatch(raw_name):
        raise ValueError("distribution metadata contains an invalid project name")
    if not isinstance(version, str) or not version_pattern.fullmatch(version):
        raise ValueError("distribution metadata contains an invalid version")
    name = re.sub(r"[-_.]+", "-", raw_name).lower()
    if name in seen:
        raise ValueError("duplicate canonical distribution name: " + name)
    seen.add(name)
    inventory.append({"name": name, "version": version})
print(json.dumps(sorted(inventory, key=lambda item: item["name"]), separators=(",", ":")))
""".strip()

IDENTITY_PROGRAM = r"""
import json
import platform
import sys

print(json.dumps({
    "platform_system": platform.system(),
    "platform_machine": platform.machine(),
    "implementation": sys.implementation.name,
    "python_version": f"{sys.version_info.major}.{sys.version_info.minor}",
    "abi": "cp314" if sys.implementation.cache_tag == "cpython-314" else sys.implementation.cache_tag,
}, separators=(",", ":")))
""".strip()


@dataclass(frozen=True)
class RuntimeIdentity:
    platform_system: str
    platform_machine: str
    implementation: str
    python_version: str
    abi: str
    executable: str


Run = Callable[..., subprocess.CompletedProcess[str]]


def current_runtime_identity() -> RuntimeIdentity:
    cache_tag = getattr(sys.implementation, "cache_tag", "")
    abi = "cp314" if cache_tag == "cpython-314" else str(sysconfig.get_config_var("SOABI") or "")
    return RuntimeIdentity(
        platform_system=platform.system(),
        platform_machine=platform.machine(),
        implementation=sys.implementation.name,
        python_version=f"{sys.version_info.major}.{sys.version_info.minor}",
        abi=abi,
        executable=str(Path(sys.executable).resolve()),
    )


def _validate_identity(identity: RuntimeIdentity) -> None:
    expected = {
        "platform_system": "Linux",
        "platform_machine": "x86_64",
        "implementation": "cpython",
        "python_version": "3.14",
        "abi": "cp314",
    }
    actual = asdict(identity)
    mismatches = {
        key: {"expected": value, "actual": actual[key]}
        for key, value in expected.items()
        if actual[key] != value
    }
    if mismatches:
        raise ValueError("builder interpreter does not match the fixed target: " + json.dumps(mismatches, sort_keys=True))


def _run_checked(
    run: Run,
    args: Sequence[str],
    *,
    environment: Mapping[str, str] | None = None,
) -> subprocess.CompletedProcess[str]:
    try:
        result = run(
            list(args),
            capture_output=True,
            text=True,
            check=False,
            env=dict(environment) if environment is not None else None,
        )
    except OSError as exc:
        raise RuntimeError(f"command unavailable: {args[0]} ({type(exc).__name__})") from exc
    if result.returncode:
        raise RuntimeError(
            f"command failed with exit {result.returncode}: {args[0]} {args[1] if len(args) > 1 else ''}".rstrip()
        )
    return result


def _validate_destination(destination: Path) -> tuple[Path, str]:
    if not destination.name or destination.name in {".", ".."}:
        raise ValueError("destination must name one new runtime directory")
    parent = destination.parent
    try:
        resolved_parent = parent.resolve(strict=True)
    except OSError as exc:
        raise ValueError("destination parent must be an existing directory") from exc
    if not resolved_parent.is_dir():
        raise ValueError("destination parent must be an existing directory")
    if parent.absolute() != resolved_parent:
        raise ValueError("destination parent must not contain symlinks")
    resolved = resolved_parent / destination.name
    if resolved.exists() or resolved.is_symlink():
        raise FileExistsError(f"destination already exists: {resolved}")
    return resolved, destination.name


def _inventory(run: Run, interpreter: Path) -> list[dict[str, str]]:
    result = _run_checked(run, [str(interpreter), "-I", "-c", INVENTORY_PROGRAM])
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("target interpreter returned invalid distribution inventory JSON") from exc
    return normalize_distribution_inventory(value)


def _target_identity(run: Run, interpreter: Path) -> RuntimeIdentity:
    result = _run_checked(run, [str(interpreter), "-I", "-c", IDENTITY_PROGRAM])
    try:
        value = json.loads(result.stdout)
    except json.JSONDecodeError as exc:
        raise ValueError("target interpreter returned invalid identity JSON") from exc
    expected_keys = {
        "platform_system",
        "platform_machine",
        "implementation",
        "python_version",
        "abi",
    }
    if not isinstance(value, dict) or set(value) != expected_keys or not all(
        isinstance(item, str) and item for item in value.values()
    ):
        raise ValueError("target interpreter returned invalid identity fields")
    identity = RuntimeIdentity(**value, executable=str(interpreter))
    _validate_identity(identity)
    return identity


def _render_validated_requirements(validated_lock: Mapping[str, Any]) -> str:
    """Render a pip input from the already validated lock object."""
    packages = sorted(validated_lock["packages"], key=lambda item: item["name"])
    lines = [f"--index-url {APPROVED_INDEX}", "--only-binary :all:"]
    lines.extend(
        f'{package["name"]}=={package["version"]} '
        f'--hash=sha256:{package["artifact"]["sha256"]}'
        for package in packages
    )
    return "\n".join(lines) + "\n"


def _remove_owned_staging(path: Path) -> None:
    if not path.exists() and not path.is_symlink():
        return
    try:
        shutil.rmtree(path)
    except OSError as exc:
        raise RuntimeError(f"failed to clean owned staging directory: {path}") from exc


def _publish_no_replace(staging: Path, destination: Path) -> None:
    """Atomically publish staging without replacing any destination entry."""
    libc = ctypes.CDLL(None, use_errno=True)
    try:
        renameat2 = libc.renameat2
    except AttributeError as exc:
        raise RuntimeError("platform does not provide atomic no-replace rename") from exc
    renameat2.argtypes = (
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_int,
        ctypes.c_char_p,
        ctypes.c_uint,
    )
    renameat2.restype = ctypes.c_int
    if renameat2(
        AT_FDCWD,
        os.fsencode(staging),
        AT_FDCWD,
        os.fsencode(destination),
        RENAME_NOREPLACE,
    ) == 0:
        return
    error = ctypes.get_errno()
    if error in {errno.EEXIST, errno.ENOTEMPTY}:
        raise FileExistsError(error, os.strerror(error), destination)
    raise OSError(error, os.strerror(error), destination)


def build_runtime(
    destination: Path,
    *,
    lock_path: Path = DEFAULT_LOCK,
    requirements_path: Path = DEFAULT_HASHED_REQUIREMENTS,
    direct_requirements_path: Path = DEFAULT_DIRECT_REQUIREMENTS,
    profile_path: Path = DEFAULT_PROFILE,
    identity: RuntimeIdentity | None = None,
    run: Run = subprocess.run,
    process_environment: Mapping[str, str] | None = None,
    build_tool_lock_path: Path = DEFAULT_BUILD_TOOL_LOCK,
    download: Callable[[Mapping[str, str], Path], None] = _download_tool,
) -> dict[str, Any]:
    """Build and atomically publish one validated, seedless runtime environment."""
    validated_lock = read_dependency_lock(
        lock_path=lock_path,
        direct_requirements_path=direct_requirements_path,
        profile_path=profile_path,
        hashed_requirements_path=requirements_path,
    )
    expected_inventory = expected_runtime_inventory(validated_lock)
    lock_digest = dependency_lock_sha256(validated_lock)
    runtime_identity = identity or current_runtime_identity()
    _validate_identity(runtime_identity)
    resolved_destination, destination_name = _validate_destination(destination)
    tool_lock, tool_lock_digest = _read_build_tool_lock(build_tool_lock_path)
    inherited_environment = process_environment if process_environment is not None else os.environ
    environment = {
        "PATH": inherited_environment.get("PATH", os.defpath),
        "PIP_CONFIG_FILE": os.devnull,
        "PYTHONNOUSERSITE": "1",
    }
    tool_dir = Path(tempfile.mkdtemp(prefix=f".{destination_name}.tool-", dir=resolved_destination.parent))
    staging = None
    environment["HOME"] = str(tool_dir)
    environment["XDG_CONFIG_HOME"] = str(tool_dir)
    environment["XDG_CACHE_HOME"] = str(tool_dir)
    try:
        wheel = tool_dir / tool_lock["filename"]
        download(tool_lock, wheel)
        if hashlib.sha256(wheel.read_bytes()).hexdigest() != tool_lock["sha256"]:
            raise ValueError("build tool artifact hash mismatch")
        command = _tool_command(runtime_identity.executable, wheel, tool_lock)
        verification = _run_checked(run, command + ["verify"], environment=environment)
        try:
            verified = json.loads(verification.stdout)
        except json.JSONDecodeError as exc:
            raise ValueError("invalid build tool verification response") from exc
        if verified != {"version": tool_lock["version"], "sha256": tool_lock["sha256"]}:
            raise ValueError("build tool verification mismatch")
        staging = Path(tempfile.mkdtemp(prefix=f".{destination_name}.building-", dir=resolved_destination.parent))
        _run_checked(
            run,
            [runtime_identity.executable, "-I", "-m", "venv", "--without-pip", str(staging)],
            environment=environment,
        )
        interpreter = staging / "bin" / "python"
        if not interpreter.is_file():
            raise RuntimeError("seedless environment did not create bin/python")
        target_identity = _target_identity(run, interpreter)
        install_requirements = staging / ".mark2-validated-requirements.lock"
        install_requirements.write_text(
            _render_validated_requirements(validated_lock), encoding="utf-8"
        )
        install_requirements.chmod(0o400)
        install = _tool_command(runtime_identity.executable, wheel, tool_lock) + [
            "--python", str(interpreter),
            "--disable-pip-version-check",
            "install",
            "--no-input",
            "--no-cache-dir",
            "--require-hashes",
            "--only-binary=:all:",
            f"--index-url={APPROVED_INDEX}",
            "--no-deps",
            f"--requirement={install_requirements}",
        ]
        _run_checked(run, install, environment=environment)
        install_requirements.unlink()
        actual_inventory = _inventory(run, interpreter)
        if actual_inventory != expected_inventory:
            expected = {item["name"]: item["version"] for item in expected_inventory}
            actual = {item["name"]: item["version"] for item in actual_inventory}
            difference = {
                "additional": sorted(set(actual) - set(expected)),
                "missing": sorted(set(expected) - set(actual)),
                "version_mismatches": sorted(
                    name for name in set(expected) & set(actual) if expected[name] != actual[name]
                ),
            }
            raise ValueError("runtime distribution inventory differs from the lock: " + json.dumps(difference))
        _remove_owned_staging(tool_dir)
        _publish_no_replace(staging, resolved_destination)
    except BaseException:
        try:
            _remove_owned_staging(tool_dir)
        finally:
            if staging is not None:
                _remove_owned_staging(staging)
        raise

    return {
        "status": "built",
        "dependency_lock_sha256": lock_digest,
        "interpreter": {
            **asdict(target_identity),
            "executable": str(resolved_destination / "bin" / "python"),
        },
        "builder": {
            "executable": runtime_identity.executable,
            "pip_version": tool_lock["version"],
            "artifact_sha256": tool_lock["sha256"],
            "build_tool_lock_sha256": tool_lock_digest,
        },
        "package_count": len(expected_inventory),
        "destination": str(resolved_destination),
    }
