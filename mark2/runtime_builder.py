"""Build the fixed-target Mark2 runtime from the reviewed dependency lock."""

from __future__ import annotations

import ctypes
import errno
import json
import os
import platform
import re
import shutil
import subprocess
import sys
import sysconfig
import tempfile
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
PIP_VERSION = re.compile(r"^pip ([^ ]+) from .+ \(python [^)]+\)$")
AT_FDCWD = -100
RENAME_NOREPLACE = 1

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


def _builder_pip_version(
    run: Run,
    executable: str,
    environment: Mapping[str, str],
) -> str:
    result = _run_checked(
        run,
        [executable, "-I", "-m", "pip", "--version"],
        environment=environment,
    )
    match = PIP_VERSION.fullmatch(result.stdout.strip())
    if not match:
        raise ValueError("builder pip returned an unrecognized version response")
    version = match.group(1)
    if version != APPROVED_PIP_VERSION:
        raise ValueError(f"builder pip must be {APPROVED_PIP_VERSION}, found {version}")
    return version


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
    inherited_environment = process_environment if process_environment is not None else os.environ
    environment = {
        name: value
        for name, value in inherited_environment.items()
        if not name.startswith("PIP_")
        and name not in {"PYTHONHOME", "PYTHONPATH", "PYTHONUSERBASE"}
    }
    environment.update(
        {
            "PIP_CONFIG_FILE": os.devnull,
            "PYTHONNOUSERSITE": "1",
        }
    )
    pip_version = _builder_pip_version(run, runtime_identity.executable, environment)
    staging = Path(tempfile.mkdtemp(prefix=f".{destination_name}.building-", dir=resolved_destination.parent))
    try:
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
        install = [
            runtime_identity.executable,
            "-I",
            "-m",
            "pip",
            "--disable-pip-version-check",
            "--python",
            str(interpreter),
            "install",
            "--no-input",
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
        _publish_no_replace(staging, resolved_destination)
    except BaseException:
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
            "pip_version": pip_version,
        },
        "package_count": len(expected_inventory),
        "destination": str(resolved_destination),
    }
