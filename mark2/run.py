"""Validate, run, and compare the pinned Mark2 baseline contract."""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import re
import shutil
import stat
import subprocess
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable
from uuid import uuid4

from .config import (
    read_config,
    read_experiment_contract,
    sha256_json,
    validate_config,
    validate_experiment_contract,
    validate_run_id,
)
from .environment import (
    SystemProbe,
    collect,
    command,
    evaluate_preflight,
    git_worktree_evidence,
    normalize_distribution_inventory,
    read_profile,
)
from .dependency_lock import (
    DEFAULT_DIRECT_REQUIREMENTS,
    DEFAULT_HASHED_REQUIREMENTS,
    DEFAULT_LOCK,
    dependency_lock_sha256,
    expected_runtime_inventory,
    parse_direct_requirements,
    read_dependency_lock,
    validate_dependency_lock,
)


PACKAGE_DIR = Path(__file__).resolve().parent
REPOSITORY_ROOT = PACKAGE_DIR.parent
DEFAULT_CONFIG = PACKAGE_DIR / "configs" / "qwen35_9b_mmlu.json"
DEFAULT_PROFILE = PACKAGE_DIR / "configs" / "qwen35_9b_l4_profile.json"
DEFAULT_EXPERIMENT_CONTRACT = PACKAGE_DIR / "configs" / "experiment_contract_example.json"
ANSWER = re.compile(r"(?<![A-Za-z])([A-D])(?![A-Za-z])", re.IGNORECASE)


def write_json(path: Path, value: Any) -> None:
    temporary = path.with_suffix(path.suffix + ".tmp")
    temporary.write_text(json.dumps(value, ensure_ascii=False, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    temporary.replace(path)


def question_hash(row: dict[str, Any]) -> str:
    stable = {"question": row["question"], "choices": list(row["choices"]), "answer": int(row["answer"])}
    return hashlib.sha256(json.dumps(stable, ensure_ascii=False, sort_keys=True).encode("utf-8")).hexdigest()


def select_rows(rows: Iterable[dict[str, Any]], limit: int) -> list[dict[str, Any]]:
    keyed = [(question_hash(row), row) for row in rows]
    keyed.sort(key=lambda item: item[0])
    if len(keyed) < limit:
        raise ValueError(f"dataset contains {len(keyed)} rows, fewer than sample_size={limit}")
    return [row for _, row in keyed[:limit]]


def render_prompt(row: dict[str, Any], template: str) -> str:
    choices = "\n".join(f"{letter}. {choice}" for letter, choice in zip("ABCD", row["choices"]))
    return template.format(question=row["question"], choices=choices)


def tokenize_prompt(tokenizer: Any, prompt: str) -> Any:
    return tokenizer.apply_chat_template(
        [{"role": "user", "content": prompt}],
        tokenize=True,
        add_generation_prompt=True,
        return_dict=True,
        return_tensors="pt",
        enable_thinking=False,
    )


def parse_answer(text: str) -> str | None:
    match = ANSWER.search(text)
    return match.group(1).upper() if match else None


def aggregate(predictions: list[dict[str, Any]]) -> dict[str, Any]:
    total = len(predictions)
    correct = sum(bool(row["correct"]) for row in predictions)
    parsed = sum(row["prediction"] is not None for row in predictions)
    return {
        "metric": "exact_match_accuracy",
        "accuracy": correct / total if total else None,
        "correct": correct,
        "total": total,
        "parsed": parsed,
        "unparseable": total - parsed,
    }


class MockBackend:
    name = "mock"

    _ROWS = [
        {"question": "What is 2 + 2?", "choices": ["3", "4", "5", "6"], "answer": 1, "subject": "mock_math"},
        {"question": "Which letter follows A?", "choices": ["B", "C", "D", "E"], "answer": 0, "subject": "mock_logic"},
        {"question": "Water freezes at 0 degrees on which scale?", "choices": ["Kelvin", "Celsius", "Fahrenheit", "Rankine"], "answer": 1, "subject": "mock_science"},
        {"question": "Which is a mammal?", "choices": ["Trout", "Frog", "Whale", "Lizard"], "answer": 2, "subject": "mock_biology"},
    ]

    def run(self, config: dict[str, Any], manifest: dict[str, Any], run_dir: Path) -> list[dict[str, Any]]:
        manifest["runtime"] = {"backend": self.name, "scope": "offline bookkeeping test; not a baseline result"}
        predictions = []
        for row in self._ROWS:
            target = "ABCD"[row["answer"]]
            output = f"Answer: {target}"
            predictions.append(make_prediction(row, output, 0.0))
        return predictions


class TransformersBackend:
    name = "transformers"

    def run(self, config: dict[str, Any], manifest: dict[str, Any], run_dir: Path) -> list[dict[str, Any]]:
        try:
            import torch
            from datasets import load_dataset
            from transformers import AutoModelForMultimodalLM, AutoTokenizer
        except ImportError as exc:
            raise RuntimeError("install the exact versions in mark2/requirements.txt") from exc
        if not torch.cuda.is_available():
            raise RuntimeError("CUDA is required; refusing to download 19.3 GB of weights on a CPU-only host")
        if not torch.cuda.is_bf16_supported():
            raise RuntimeError("the baseline contract requires a BF16-capable CUDA GPU")
        if torch.cuda.device_count() != 1:
            raise RuntimeError("the primary contract requires exactly one CUDA GPU")

        model_cfg = config["model"]
        data_cfg = config["dataset"]
        generation = config["generation"]
        torch.manual_seed(generation["seed"])
        torch.cuda.manual_seed_all(generation["seed"])
        torch.backends.cuda.matmul.allow_tf32 = False
        torch.backends.cudnn.allow_tf32 = False
        manifest["runtime"] = {
            "backend": self.name,
            "dtype": "bfloat16",
            "quantization": None,
            "tf32": False,
            "cuda": torch.version.cuda,
            "gpu_count": torch.cuda.device_count(),
            "gpu_names": [torch.cuda.get_device_name(i) for i in range(torch.cuda.device_count())],
        }

        dataset = load_dataset(
            data_cfg["id"], data_cfg["config"], split=data_cfg["split"], revision=data_cfg["revision"]
        )
        rows = select_rows((dict(row) for row in dataset), data_cfg["sample_size"])
        hashes = [question_hash(row) for row in rows]
        manifest["dataset_selection"] = {
            "count": len(rows),
            "question_hashes": hashes,
            "sha256": hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest(),
        }

        kwargs = {
            "revision": model_cfg["revision"],
            "trust_remote_code": model_cfg["trust_remote_code"],
        }
        # MMLU is text-only. Loading the tokenizer directly keeps this runner
        # independent of torchvision/Pillow, which AutoProcessor would require
        # for the model's unused vision path.
        tokenizer = AutoTokenizer.from_pretrained(model_cfg["id"], **kwargs)
        chat_template = tokenizer.get_chat_template()
        (run_dir / "chat_template.txt").write_text(chat_template, encoding="utf-8")
        manifest["chat_template_sha256"] = hashlib.sha256(chat_template.encode("utf-8")).hexdigest()
        for index in range(torch.cuda.device_count()):
            torch.cuda.reset_peak_memory_stats(index)
        started = time.perf_counter()
        model = AutoModelForMultimodalLM.from_pretrained(
            model_cfg["id"], **kwargs, dtype=torch.bfloat16, device_map={"": 0}
        )
        model.eval()
        resolved_model_config = model.config.to_dict()
        write_json(run_dir / "model_config.json", resolved_model_config)
        manifest["model_config_sha256"] = sha256_json(resolved_model_config)
        manifest["model_load_seconds"] = time.perf_counter() - started

        predictions = []
        for index, row in enumerate(rows):
            prompt = render_prompt(row, config["prompt"]["template"])
            inputs = tokenize_prompt(tokenizer, prompt)
            input_length = inputs["input_ids"].shape[-1]
            if input_length > generation["max_input_tokens"]:
                raise ValueError(
                    f"formatted input has {input_length} tokens, exceeding max_input_tokens="
                    f"{generation['max_input_tokens']}; truncation is forbidden"
                )
            inputs = inputs.to(model.device)
            torch.cuda.synchronize()
            started = time.perf_counter()
            with torch.inference_mode():
                output = model.generate(
                    **inputs,
                    do_sample=False,
                    num_beams=1,
                    max_new_tokens=generation["max_new_tokens"],
                    use_cache=True,
                )
            torch.cuda.synchronize()
            elapsed = time.perf_counter() - started
            output_ids = output[0, input_length:]
            output_text = tokenizer.decode(output_ids, skip_special_tokens=True)
            prediction = make_prediction(row, output_text, elapsed)
            prediction["index"] = index
            prediction["input_tokens"] = int(input_length)
            prediction["output_tokens"] = int(output_ids.numel())
            predictions.append(prediction)
            del inputs, output, output_ids

        manifest["gpu_peak_allocated_bytes"] = [
            torch.cuda.max_memory_allocated(index) for index in range(torch.cuda.device_count())
        ]
        manifest["gpu_peak_reserved_bytes"] = [
            torch.cuda.max_memory_reserved(index) for index in range(torch.cuda.device_count())
        ]
        return predictions


def make_prediction(row: dict[str, Any], output_text: str, elapsed: float) -> dict[str, Any]:
    target = "ABCD"[int(row["answer"])]
    predicted = parse_answer(output_text)
    return {
        "question_sha256": question_hash(row),
        "subject": row.get("subject"),
        "target": target,
        "prediction": predicted,
        "correct": predicted == target,
        "output_text": output_text,
        "generation_seconds": elapsed,
    }


def _snapshot_sources(profile_path: Path = DEFAULT_PROFILE) -> tuple[Path, ...]:
    return (
        PACKAGE_DIR / "__init__.py",
        PACKAGE_DIR / "config.py",
        PACKAGE_DIR / "environment.py",
        PACKAGE_DIR / "dependency_lock.py",
        PACKAGE_DIR / "run.py",
        PACKAGE_DIR / "requirements.txt",
        DEFAULT_LOCK,
        DEFAULT_HASHED_REQUIREMENTS,
        profile_path,
    )


def _snapshot(run_dir: Path, profile_path: Path = DEFAULT_PROFILE) -> dict[str, str]:
    source_dir = run_dir / "source"
    source_dir.mkdir()
    hashes = {}
    for source in _snapshot_sources(profile_path):
        target = source_dir / source.name
        shutil.copyfile(source, target)
        hashes[source.name] = hashlib.sha256(source.read_bytes()).hexdigest()
    return hashes


def _committed_source_hashes(commit: str) -> tuple[dict[str, str], list[dict[str, Any]]]:
    """Read snapshot sources from the recorded repository commit."""
    hashes: dict[str, str] = {}
    errors: list[dict[str, Any]] = []
    for source in _snapshot_sources():
        try:
            repository_path = source.relative_to(REPOSITORY_ROOT).as_posix()
            result = subprocess.run(
                ["git", "-C", str(REPOSITORY_ROOT), "show", f"{commit}:{repository_path}"],
                capture_output=True,
                timeout=10,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired, ValueError) as exc:
            errors.append({"filename": source.name, "error": type(exc).__name__})
            continue
        if result.returncode:
            errors.append({"filename": source.name, "error": "not present at recorded commit"})
            continue
        hashes[source.name] = hashlib.sha256(result.stdout).hexdigest()
    return hashes, errors


def _command_evidence(args: list[str]) -> Any:
    """Store successful command output as text and preserve failures for rejection."""
    result = command(args)
    return result.get("output") if result.get("status") == "ok" else result


def execute_run(
    config: dict[str, Any],
    config_path: Path,
    output_root: Path,
    run_id: str,
    backend: Any,
    *,
    experiment_contract: dict[str, Any] | None = None,
    experiment_contract_path: Path | None = None,
    expected_commit: str | None = None,
    profile_path: Path = DEFAULT_PROFILE,
    preflight_probe: SystemProbe | None = None,
) -> Path:
    validate_run_id(run_id)
    validated_dependency_lock = (
        read_dependency_lock(profile_path=profile_path)
        if backend.name == "transformers"
        else None
    )
    experiment_contract_source: bytes | None = None
    if (experiment_contract is None) != (experiment_contract_path is None):
        raise ValueError("experiment contract and its source path must be provided together")
    if experiment_contract is not None and experiment_contract_path is not None:
        validate_experiment_contract(experiment_contract)
        experiment_contract_source = experiment_contract_path.read_bytes()
        source_contract = validate_experiment_contract(
            json.loads(experiment_contract_source.decode("utf-8"))
        )
        if source_contract != experiment_contract:
            raise ValueError("experiment contract does not match its source file")
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    shutil.copyfile(config_path, run_dir / "contract.json")
    manifest = {
        "schema_version": 1,
        "run_id": run_id,
        "status": "running",
        "started_at_utc": datetime.now(timezone.utc).isoformat(),
        "backend": backend.name,
        "contract_sha256": sha256_json(config),
        "contract": config,
        "git_commit": _command_evidence(["git", "-C", str(REPOSITORY_ROOT), "rev-parse", "HEAD"]),
        "git_status": git_worktree_evidence(REPOSITORY_ROOT),
        "environment": collect(run_dir),
        "source_sha256": _snapshot(run_dir, profile_path),
        "result_classification": "unverified" if backend.name == "transformers" else "mock-only",
    }
    if validated_dependency_lock is not None:
        manifest["dependency_lock_sha256"] = dependency_lock_sha256(validated_dependency_lock)
    if experiment_contract is not None and experiment_contract_source is not None:
        experiment_filename = "experiment_contract.json"
        (run_dir / experiment_filename).write_bytes(experiment_contract_source)
        manifest["experiment_contract"] = experiment_contract
        manifest["experiment_contract_sha256"] = sha256_json(experiment_contract)
        manifest["experiment_contract_file"] = experiment_filename
    write_json(run_dir / "manifest.json", manifest)
    started = time.perf_counter()
    try:
        if backend.name == "transformers":
            if expected_commit is None:
                raise ValueError("--expected-commit is required for transformers runs")
            profile = read_profile(profile_path)
            probe = preflight_probe or SystemProbe(REPOSITORY_ROOT, run_dir)
            preflight = evaluate_preflight(
                profile,
                expected_commit,
                probe,
                dependency_lock=validated_dependency_lock,
            )
            write_json(run_dir / "preflight.json", preflight)
            manifest["preflight"] = {
                "passed": preflight["passed"],
                "report": "preflight.json",
                "profile": str(profile_path),
            }
            if not preflight["passed"]:
                failed = [item["name"] for item in preflight["checks"] if not item["passed"]]
                raise RuntimeError(f"host preflight failed: {', '.join(failed)}")
        predictions = backend.run(config, manifest, run_dir)
        with (run_dir / "predictions.jsonl").open("x", encoding="utf-8") as handle:
            for row in predictions:
                handle.write(json.dumps(row, ensure_ascii=False, sort_keys=True) + "\n")
        manifest["metrics"] = aggregate(predictions)
        manifest["status"] = "completed"
        if backend.name == "transformers":
            manifest["result_classification"] = "repository-measured"
    except BaseException as exc:
        manifest["status"] = "failed"
        manifest["error"] = {"type": type(exc).__name__, "message": str(exc)}
        raise
    finally:
        manifest["elapsed_seconds"] = time.perf_counter() - started
        manifest["finished_at_utc"] = datetime.now(timezone.utc).isoformat()
        write_json(run_dir / "manifest.json", manifest)
    return run_dir


def execute_preflight(
    profile_path: Path,
    expected_commit: str,
    output_root: Path,
    run_id: str,
    probe: SystemProbe | None = None,
) -> tuple[Path, dict[str, Any]]:
    """Create a unique preflight artifact even when validation fails."""
    validate_run_id(run_id)
    run_dir = output_root / run_id
    run_dir.mkdir(parents=True, exist_ok=False)
    profile = read_profile(profile_path)
    dependency_lock = read_dependency_lock(profile_path=profile_path)
    report = evaluate_preflight(
        profile,
        expected_commit,
        probe or SystemProbe(REPOSITORY_ROOT, run_dir),
        dependency_lock=dependency_lock,
    )
    report_path = run_dir / "preflight.json"
    write_json(report_path, report)
    return report_path, report


def _predictions(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def _qualification_check(
    checks: list[dict[str, Any]], name: str, expected: Any, actual: Any, passed: bool, reason: str
) -> None:
    checks.append(
        {
            "name": name,
            "expected": _json_safe(expected),
            "actual": _json_safe(actual),
            "passed": passed,
            "reason": reason,
        }
    )


def _json_safe(value: Any) -> Any:
    """Replace non-finite numbers so qualification reports remain strict JSON."""
    if isinstance(value, float) and not math.isfinite(value):
        if math.isnan(value):
            label = "NaN"
        else:
            label = "Infinity" if value > 0 else "-Infinity"
        return {"non_finite_number": label}
    if isinstance(value, dict):
        return {key: _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _is_bounded_number(value: Any, minimum: int | float, maximum: int | float) -> bool:
    """Check a JSON number without coercing oversized integers to float."""
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and (not isinstance(value, float) or math.isfinite(value))
        and minimum <= value <= maximum
    )


def _finite_sum(values: Iterable[int | float]) -> float | None:
    """Return an exactly rounded finite sum, or None when it cannot be represented."""
    try:
        total = math.fsum(values)
    except (OverflowError, ValueError):
        return None
    return total if math.isfinite(total) else None


def _read_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    content, error = _read_regular_bytes(path)
    if error is not None:
        return None, error
    try:
        value = json.loads(content)
    except ValueError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(value, dict):
        return None, "top-level value must be an object"
    return value, None


def _read_regular_bytes(path: Path) -> tuple[bytes | None, str | None]:
    try:
        parent_metadata = path.parent.lstat()
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not stat.S_ISDIR(parent_metadata.st_mode):
        return None, "artifact directory must be a regular directory"

    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory_fd = os.open(path.parent, directory_flags)
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"

    file_descriptor = None
    try:
        try:
            entry_metadata = os.stat(path.name, dir_fd=directory_fd, follow_symlinks=False)
        except OSError as exc:
            return None, f"{type(exc).__name__}: {exc}"
        if not stat.S_ISREG(entry_metadata.st_mode):
            return None, "artifact entry must be a regular file"
        file_descriptor = os.open(
            path.name,
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
            dir_fd=directory_fd,
        )
        if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
            return None, "artifact entry must be a regular file"
        with os.fdopen(file_descriptor, "rb", closefd=True) as handle:
            file_descriptor = None
            return handle.read(), None
    except OSError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    finally:
        if file_descriptor is not None:
            os.close(file_descriptor)
        os.close(directory_fd)


def _read_regular_directory(
    path: Path, filenames: Iterable[str]
) -> tuple[set[str] | None, dict[str, bytes], list[dict[str, str]]]:
    try:
        metadata = path.lstat()
    except OSError as exc:
        return None, {}, [{"source_directory_error": f"{type(exc).__name__}: {exc}"}]
    if not stat.S_ISDIR(metadata.st_mode):
        return None, {}, [{"source_directory_error": "artifact entry must be a regular directory"}]

    directory_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    try:
        directory_fd = os.open(path, directory_flags)
    except OSError as exc:
        return None, {}, [{"source_directory_error": f"{type(exc).__name__}: {exc}"}]

    contents: dict[str, bytes] = {}
    errors: list[dict[str, str]] = []
    try:
        try:
            entries = set(os.listdir(directory_fd))
        except OSError as exc:
            return None, {}, [{"source_directory_error": f"{type(exc).__name__}: {exc}"}]
        for filename in filenames:
            file_descriptor = None
            try:
                file_descriptor = os.open(
                    filename,
                    os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0),
                    dir_fd=directory_fd,
                )
                if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
                    errors.append({"filename": filename, "error": "artifact entry must be a regular file"})
                    continue
                with os.fdopen(file_descriptor, "rb", closefd=True) as handle:
                    file_descriptor = None
                    contents[filename] = handle.read()
            except OSError as exc:
                errors.append({"filename": filename, "error": f"{type(exc).__name__}: {exc}"})
            finally:
                if file_descriptor is not None:
                    os.close(file_descriptor)
        return entries, contents, errors
    finally:
        os.close(directory_fd)


def _read_regular_json_object(path: Path) -> tuple[dict[str, Any] | None, str | None]:
    content, error = _read_regular_bytes(path)
    if error is not None:
        return None, error
    try:
        value = json.loads(content)
    except (OSError, ValueError) as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not isinstance(value, dict):
        return None, "top-level value must be an object"
    return value, None


def _read_prediction_rows(path: Path) -> tuple[list[dict[str, Any]] | None, str | None]:
    content, error = _read_regular_bytes(path)
    if error is not None:
        return None, error
    try:
        values = [json.loads(line) for line in content.splitlines() if line.strip()]
    except ValueError as exc:
        return None, f"{type(exc).__name__}: {exc}"
    if not all(isinstance(value, dict) for value in values):
        return None, "every JSONL value must be an object"
    return values, None


def _artifact_dependency_lock(
    artifact_path: Path,
) -> tuple[dict[str, Any] | None, dict[str, Any]]:
    """Validate the lock pair and its inputs saved inside one artifact source snapshot."""
    filenames = {
        "lock": DEFAULT_LOCK.name,
        "direct": DEFAULT_DIRECT_REQUIREMENTS.name,
        "profile": DEFAULT_PROFILE.name,
        "hashed": DEFAULT_HASHED_REQUIREMENTS.name,
    }
    contents: dict[str, bytes] = {}
    errors: dict[str, str] = {}
    for label, filename in filenames.items():
        content, error = _read_regular_bytes(artifact_path / "source" / filename)
        if error is not None:
            errors[label] = error
        elif content is not None:
            contents[label] = content
    if errors:
        return None, {"errors": errors}
    try:
        lock = json.loads(contents["lock"])
        profile = json.loads(contents["profile"])
        direct = parse_direct_requirements(contents["direct"].decode("utf-8"))
        validated = validate_dependency_lock(
            lock,
            direct,
            profile,
            contents["hashed"].decode("utf-8"),
        )
        inventory = expected_runtime_inventory(validated)
        digest = dependency_lock_sha256(validated)
    except (KeyError, TypeError, UnicodeDecodeError, ValueError) as exc:
        return None, {"errors": {"validation": f"{type(exc).__name__}: {exc}"}}
    return validated, {
        "errors": {},
        "dependency_lock_sha256": digest,
        "expected_distribution_inventory": inventory,
    }


def _required_fields(value: dict[str, Any] | None, schema: dict[str, Any]) -> list[str]:
    if value is None:
        return list(schema)
    invalid = []
    for name, expected_type in schema.items():
        item = value.get(name)
        if not isinstance(item, expected_type) or (expected_type is int and isinstance(item, bool)):
            invalid.append(name)
    return invalid


class _SavedProbe:
    def __init__(self, observed: dict[str, Any]):
        self.observed = observed

    def snapshot(self) -> dict[str, Any]:
        return self.observed


def _artifact_distribution_inventory(
    manifest: dict[str, Any] | None, preflight: dict[str, Any] | None
) -> tuple[list[dict[str, str]] | None, dict[str, Any]]:
    manifest_environment = manifest.get("environment") if isinstance(manifest, dict) else None
    observed = preflight.get("observed") if isinstance(preflight, dict) else None
    values = {
        "manifest": manifest_environment.get("distribution_inventory")
        if isinstance(manifest_environment, dict)
        else None,
        "preflight": observed.get("distribution_inventory") if isinstance(observed, dict) else None,
    }
    normalized: dict[str, list[dict[str, str]] | None] = {}
    errors: dict[str, str] = {}
    for source, value in values.items():
        try:
            normalized[source] = normalize_distribution_inventory(value)
        except ValueError as exc:
            normalized[source] = None
            errors[source] = str(exc)
    evidence = {"inventories": normalized, "errors": errors}
    inventory = normalized.get("manifest")
    if errors or inventory != normalized.get("preflight"):
        return None, evidence
    return inventory, evidence


def qualify_baseline_runs(first: Path, second: Path) -> dict[str, Any]:
    """Validate whether two artifacts are admissible repository-measured baselines."""
    fixed_contract = read_config(DEFAULT_CONFIG)
    fixed_profile = read_profile(DEFAULT_PROFILE)
    fixed_contract_hash = sha256_json(fixed_contract)
    fixed_profile_hash = sha256_json(fixed_profile)
    paths = (first, second)
    checks: list[dict[str, Any]] = []
    manifests: list[dict[str, Any] | None] = []
    preflights: list[dict[str, Any] | None] = []
    predictions: list[list[dict[str, Any]] | None] = []
    distribution_inventories: list[list[dict[str, str]] | None] = []
    dependency_lock_hashes: list[str | None] = []

    manifest_schema = {
        "schema_version": int,
        "run_id": str,
        "status": str,
        "backend": str,
        "result_classification": str,
        "contract_sha256": str,
        "contract": dict,
        "git_commit": str,
        "git_status": str,
        "environment": dict,
        "source_sha256": dict,
        "dependency_lock_sha256": str,
        "dataset_selection": dict,
        "chat_template_sha256": str,
        "model_config_sha256": str,
        "runtime": dict,
        "metrics": dict,
        "preflight": dict,
    }
    prediction_schema = {
        "question_sha256": str,
        "subject": str,
        "target": str,
        "prediction": (str, type(None)),
        "correct": bool,
        "output_text": str,
        "generation_seconds": (int, float),
        "index": int,
        "input_tokens": int,
        "output_tokens": int,
    }

    for index, path in enumerate(paths, 1):
        prefix = f"run{index}"
        manifest, manifest_error = _read_json_object(path / "manifest.json")
        contract, contract_error = _read_json_object(path / "contract.json")
        preflight, preflight_error = _read_json_object(path / "preflight.json")
        rows, predictions_error = _read_prediction_rows(path / "predictions.jsonl")
        manifests.append(manifest)
        preflights.append(preflight)
        predictions.append(rows)

        artifact_lock, lock_evidence = _artifact_dependency_lock(path)
        artifact_lock_hash = lock_evidence.get("dependency_lock_sha256")
        dependency_lock_hashes.append(
            artifact_lock_hash if isinstance(artifact_lock_hash, str) else None
        )

        inventory, inventory_evidence = _artifact_distribution_inventory(manifest, preflight)
        distribution_inventories.append(inventory)
        _qualification_check(
            checks,
            f"{prefix}.distribution_inventory",
            "valid and identical manifest/preflight inventories",
            inventory_evidence,
            inventory is not None,
            "manifest and preflight must contain the same complete canonical Python distribution inventory",
        )
        expected_inventory = lock_evidence.get("expected_distribution_inventory")
        declared_manifest_hash = manifest.get("dependency_lock_sha256") if isinstance(manifest, dict) else None
        declared_preflight_hash = preflight.get("dependency_lock_sha256") if isinstance(preflight, dict) else None
        preflight_expected_inventory = (
            preflight.get("expected_distribution_inventory") if isinstance(preflight, dict) else None
        )
        preflight_inventory_difference = (
            preflight.get("distribution_inventory_difference")
            if isinstance(preflight, dict)
            else None
        )
        empty_inventory_difference = {
            "additional": [],
            "missing": [],
            "version_mismatches": [],
        }
        lock_compliant = (
            artifact_lock is not None
            and isinstance(artifact_lock_hash, str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", artifact_lock_hash))
            and declared_manifest_hash == artifact_lock_hash
            and declared_preflight_hash == artifact_lock_hash
            and preflight_expected_inventory == expected_inventory
            and preflight_inventory_difference == empty_inventory_difference
            and inventory == expected_inventory
        )
        _qualification_check(
            checks,
            f"{prefix}.dependency_lock_compliance",
            "validated saved lock, matching declarations, and exact runtime inventory",
            {
                **lock_evidence,
                "manifest_dependency_lock_sha256": declared_manifest_hash,
                "preflight_dependency_lock_sha256": declared_preflight_hash,
                "preflight_expected_distribution_inventory": preflight_expected_inventory,
                "preflight_distribution_inventory_difference": preflight_inventory_difference,
                "observed_distribution_inventory": inventory,
            },
            lock_compliant,
            "the saved lock pair must validate and bind the declared lock hash to the exact runtime inventory",
        )

        for kind, error in (
            ("manifest", manifest_error),
            ("contract", contract_error),
            ("preflight", preflight_error),
            ("predictions", predictions_error),
        ):
            _qualification_check(
                checks, f"{prefix}.{kind}_readable", "valid data", error, error is None, f"{kind} artifact must be readable"
            )

        missing = _required_fields(manifest, manifest_schema)
        _qualification_check(
            checks, f"{prefix}.manifest_schema", [], missing, not missing, "manifest must contain every required field with the expected type"
        )
        if manifest is None:
            continue

        manifest_values_valid = (
            manifest.get("schema_version") == 1
            and isinstance(manifest.get("run_id"), str)
            and bool(re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,79}", manifest["run_id"]))
            and isinstance(manifest.get("git_commit"), str)
            and bool(re.fullmatch(r"[0-9a-f]{40}", manifest["git_commit"]))
            and isinstance(manifest.get("contract_sha256"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", manifest["contract_sha256"]))
            and isinstance(manifest.get("runtime"), dict)
            and manifest["runtime"].get("backend") == "transformers"
        )
        _qualification_check(
            checks,
            f"{prefix}.manifest_values",
            "valid schema version, IDs, hashes, and runtime backend",
            None if manifest_values_valid else "one or more values are invalid",
            manifest_values_valid,
            "manifest identifiers, hashes, and runtime must use the emitted formats",
        )

        for name, expected in (
            ("status", "completed"),
            ("backend", "transformers"),
            ("result_classification", "repository-measured"),
        ):
            _qualification_check(
                checks, f"{prefix}.{name}", expected, manifest.get(name), manifest.get(name) == expected, f"{name} must identify a completed measured run"
            )
        preflight_reference = manifest.get("preflight")
        preflight_checks = preflight.get("checks") if isinstance(preflight, dict) else None
        saved_profile = preflight.get("profile") if isinstance(preflight, dict) else None
        expected_commit = preflight.get("expected_commit") if isinstance(preflight, dict) else None
        observed = preflight.get("observed") if isinstance(preflight, dict) else None
        reevaluated_checks = None
        try:
            if (
                isinstance(saved_profile, dict)
                and isinstance(expected_commit, str)
                and isinstance(observed, dict)
                and artifact_lock is not None
            ):
                reevaluated_checks = evaluate_preflight(
                    saved_profile,
                    expected_commit,
                    _SavedProbe(observed),
                    dependency_lock=artifact_lock,
                )["checks"]
        except (AttributeError, IndexError, KeyError, TypeError, ValueError):
            pass
        reference_valid = (
            isinstance(preflight_reference, dict)
            and preflight_reference.get("passed") is True
            and preflight_reference.get("report") == "preflight.json"
            and isinstance(preflight, dict)
            and preflight.get("passed") is True
            and isinstance(preflight_checks, list)
            and bool(preflight_checks)
            and all(
                isinstance(item, dict)
                and set(item) == {"name", "expected", "actual", "passed", "reason"}
                and item.get("passed") is True
                for item in preflight_checks
            )
            and preflight_checks == reevaluated_checks
        )
        _qualification_check(
            checks, f"{prefix}.preflight_passed", True, preflight_reference, reference_valid, "manifest and saved preflight must show every host check passed"
        )

        runtime = manifest.get("runtime")
        accelerator = observed.get("accelerator") if isinstance(observed, dict) else None
        observed_gpus = accelerator.get("gpus") if isinstance(accelerator, dict) else None
        observed_gpu_names = (
            [gpu.get("name") for gpu in observed_gpus]
            if isinstance(observed_gpus, list)
            and all(isinstance(gpu, dict) and isinstance(gpu.get("name"), str) for gpu in observed_gpus)
            else None
        )
        runtime_fields = {"backend", "dtype", "quantization", "tf32", "cuda", "gpu_count", "gpu_names"}
        runtime_valid = (
            isinstance(runtime, dict)
            and set(runtime) == runtime_fields
            and runtime.get("backend") == "transformers"
            and runtime.get("dtype") == "bfloat16"
            and runtime.get("quantization") is None
            and runtime.get("tf32") is False
            and isinstance(runtime.get("cuda"), str)
            and bool(re.fullmatch(r"[0-9]+\.[0-9]+(?:\.[0-9]+)?", runtime["cuda"]))
            and isinstance(runtime.get("gpu_count"), int)
            and not isinstance(runtime.get("gpu_count"), bool)
            and isinstance(runtime.get("gpu_names"), list)
            and all(isinstance(name, str) for name in runtime["gpu_names"])
            and isinstance(accelerator, dict)
            and runtime.get("gpu_count") == accelerator.get("gpu_count")
            and runtime.get("gpu_count") == len(runtime["gpu_names"])
            and runtime.get("gpu_names") == observed_gpu_names
        )
        _qualification_check(
            checks,
            f"{prefix}.runtime_consistency",
            {
                "fields": sorted(runtime_fields),
                "backend": "transformers",
                "dtype": "bfloat16",
                "quantization": None,
                "tf32": False,
                "cuda": "non-empty CUDA version",
                "gpu_count": accelerator.get("gpu_count") if isinstance(accelerator, dict) else None,
                "gpu_names": observed_gpu_names,
            },
            runtime,
            runtime_valid,
            "runtime precision and accelerator evidence must match the runner contract and saved preflight",
        )

        contract_valid = contract is not None
        contract_reason = None
        if contract_valid:
            try:
                validate_config(contract)
            except (KeyError, TypeError, ValueError) as exc:
                contract_valid, contract_reason = False, str(exc)
        _qualification_check(
            checks, f"{prefix}.contract_schema", "valid Mark2 contract", contract_reason, contract_valid, "saved contract must satisfy the pinned contract schema"
        )
        hashes_match = contract is not None and manifest.get("contract") == contract and manifest.get("contract_sha256") == sha256_json(contract)
        _qualification_check(
            checks, f"{prefix}.contract_integrity", True, hashes_match, hashes_match, "contract file, embedded contract, and declared hash must agree"
        )
        contract_fixed = contract == fixed_contract and manifest.get("contract_sha256") == fixed_contract_hash
        _qualification_check(
            checks,
            f"{prefix}.fixed_contract",
            fixed_contract_hash,
            sha256_json(contract) if contract is not None else None,
            contract_fixed,
            "saved contract must exactly match the repository's preregistered contract",
        )

        profile_fixed = saved_profile == fixed_profile
        _qualification_check(
            checks,
            f"{prefix}.fixed_profile",
            fixed_profile_hash,
            sha256_json(saved_profile) if isinstance(saved_profile, dict) else None,
            profile_fixed,
            "saved execution profile must exactly match the repository's approved profile",
        )

        source_hashes = manifest.get("source_sha256")
        expected_sources = {source.name for source in _snapshot_sources()}
        committed_hashes, committed_source_errors = _committed_source_hashes(manifest.get("git_commit", ""))
        declared_sources = set(source_hashes) if isinstance(source_hashes, dict) else set()
        source_dir = path / "source"
        readable_source_names = [
            filename
            for filename, expected_hash in source_hashes.items()
            if isinstance(source_hashes, dict)
            and isinstance(filename, str)
            and Path(filename).name == filename
            and isinstance(expected_hash, str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", expected_hash))
        ] if isinstance(source_hashes, dict) else []
        actual_sources, source_contents, invalid_sources = _read_regular_directory(
            source_dir, readable_source_names
        )
        if declared_sources != expected_sources:
            invalid_sources.append(
                {
                    "manifest_filenames": sorted(declared_sources),
                    "required_filenames": sorted(expected_sources),
                }
            )
        if actual_sources is not None and actual_sources != expected_sources:
            invalid_sources.append(
                {
                    "artifact_filenames": sorted(actual_sources),
                    "required_filenames": sorted(expected_sources),
                }
            )
        if isinstance(source_hashes, dict) and source_hashes:
            for filename, expected_hash in source_hashes.items():
                if (
                    not isinstance(filename, str)
                    or Path(filename).name != filename
                    or not isinstance(expected_hash, str)
                    or not re.fullmatch(r"[0-9a-f]{64}", expected_hash)
                ):
                    invalid_sources.append(filename)
                    continue
                if filename not in source_contents:
                    continue
                if hashlib.sha256(source_contents[filename]).hexdigest() != expected_hash:
                    invalid_sources.append(filename)
        else:
            invalid_sources.append("source_sha256")
        if committed_source_errors:
            invalid_sources.extend(committed_source_errors)
        if committed_hashes != source_hashes:
            invalid_sources.append(
                {
                    "recorded_commit_hashes": committed_hashes,
                    "manifest_hashes": source_hashes,
                }
            )
        _qualification_check(
            checks,
            f"{prefix}.source_integrity",
            [],
            invalid_sources,
            not invalid_sources,
            "source snapshot files must match the manifest and the repository files at the recorded commit",
        )

        row_errors = []
        hashes: list[str] = []
        if rows is not None:
            for row_index, row in enumerate(rows):
                invalid = _required_fields(row, prediction_schema)
                target, prediction, correct = row.get("target"), row.get("prediction"), row.get("correct")
                answer_choices = {"A", "B", "C", "D"}
                if not isinstance(target, str) or target not in answer_choices or (
                    prediction is not None and (not isinstance(prediction, str) or prediction not in answer_choices)
                ):
                    invalid.append("answer_value")
                if isinstance(correct, bool) and correct != (prediction == target):
                    invalid.append("correct_consistency")
                output_text = row.get("output_text")
                if isinstance(output_text, str) and parse_answer(output_text) != prediction:
                    invalid.append("output_text_consistency")
                for integer_field in ("index", "input_tokens", "output_tokens"):
                    if isinstance(row.get(integer_field), int) and row[integer_field] < 0:
                        invalid.append(integer_field)
                if row.get("index") != row_index:
                    invalid.append("index_sequence")
                elapsed = row.get("generation_seconds")
                if not _is_bounded_number(elapsed, 0, sys.float_info.max):
                    invalid.append("generation_seconds")
                if invalid:
                    row_errors.append({"row": row_index, "fields": sorted(set(invalid))})
                if isinstance(row.get("question_sha256"), str):
                    hashes.append(row["question_sha256"])
        _qualification_check(
            checks, f"{prefix}.prediction_schema", [], row_errors, rows is not None and not row_errors, "predictions must contain typed and internally consistent fields"
        )

        selection = manifest.get("dataset_selection")
        contract_dataset = contract.get("dataset") if isinstance(contract, dict) else None
        sample_size = contract_dataset.get("sample_size") if isinstance(contract_dataset, dict) else None
        hashes_are_valid = all(re.fullmatch(r"[0-9a-f]{64}", value) for value in hashes)
        expected_selection_hash = hashlib.sha256("\n".join(hashes).encode("ascii")).hexdigest() if hashes and hashes_are_valid else None
        selection_keys = {"count", "question_hashes", "sha256"}
        selection_schema_valid = (
            isinstance(selection, dict)
            and set(selection) == selection_keys
            and isinstance(selection.get("count"), int)
            and not isinstance(selection.get("count"), bool)
            and selection["count"] >= 0
            and isinstance(selection.get("question_hashes"), list)
            and all(isinstance(value, str) for value in selection["question_hashes"])
            and isinstance(selection.get("sha256"), str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", selection["sha256"]))
        )
        selection_valid = (
            selection_schema_valid
            and rows is not None
            and len(rows) == sample_size
            and selection.get("count") == len(rows)
            and selection.get("question_hashes") == hashes
            and selection.get("sha256") == expected_selection_hash
            and len(set(hashes)) == len(hashes)
            and hashes_are_valid
        )
        _qualification_check(
            checks, f"{prefix}.dataset_selection_integrity", {"count": sample_size, "unique": True}, selection, selection_valid, "prediction count and unique question hashes must match the contract and selection manifest"
        )

        metrics = manifest.get("metrics")
        contract_metric = contract.get("metric") if isinstance(contract, dict) else None
        expected_metric_name = contract_metric.get("name") if isinstance(contract_metric, dict) else None
        metric_keys = {"metric", "accuracy", "correct", "total", "parsed", "unparseable"}
        count_fields = ("correct", "total", "parsed", "unparseable")
        metrics_schema_valid = (
            isinstance(metrics, dict)
            and set(metrics) == metric_keys
            and metrics.get("metric") == expected_metric_name
            and _is_bounded_number(metrics.get("accuracy"), 0, 1)
            and all(isinstance(metrics.get(field), int) and not isinstance(metrics.get(field), bool) and metrics[field] >= 0 for field in count_fields)
        )
        recalculated = aggregate(rows) if rows is not None and not row_errors else None
        _qualification_check(
            checks,
            f"{prefix}.metric_integrity",
            recalculated,
            metrics,
            metrics_schema_valid and metrics == recalculated and recalculated is not None,
            "manifest metrics must have the exact typed schema and equal metrics recalculated from predictions",
        )

        chat_path, model_path = path / "chat_template.txt", path / "model_config.json"
        chat_template, chat_error = _read_regular_bytes(chat_path)
        chat_hash = hashlib.sha256(chat_template).hexdigest() if chat_template is not None else None
        model_config, model_error = _read_regular_json_object(model_path)
        model_hash = sha256_json(model_config) if model_config is not None else None
        content_hashes_valid = (
            chat_error is None
            and model_error is None
            and chat_hash == manifest.get("chat_template_sha256")
            and model_hash == manifest.get("model_config_sha256")
        )
        _qualification_check(
            checks,
            f"{prefix}.model_artifact_integrity",
            True,
            {
                "chat_template_sha256": chat_hash,
                "chat_template_error": chat_error,
                "model_config_sha256": model_hash,
                "model_config_error": model_error,
            },
            content_hashes_valid,
            "chat template and model config must be readable regular files matching their manifest hashes",
        )
        preflight_commit = preflight.get("expected_commit") if isinstance(preflight, dict) else None
        observed = preflight.get("observed") if isinstance(preflight, dict) else None
        observed_commit = observed.get("git_commit") if isinstance(observed, dict) else None
        commit_consistent = manifest.get("git_commit") == preflight_commit == observed_commit
        _qualification_check(
            checks,
            f"{prefix}.commit_preflight_consistency",
            manifest.get("git_commit"),
            {"expected_commit": preflight_commit, "observed_git_commit": observed_commit},
            commit_consistent,
            "manifest commit must equal the approved and observed preflight commit",
        )

    resolved = [str(path.resolve()) for path in paths]
    run_ids = [item.get("run_id") if item else None for item in manifests]
    _qualification_check(checks, "pair.distinct_artifact_directories", True, resolved, resolved[0] != resolved[1], "runs must use different artifact directories")
    _qualification_check(checks, "pair.distinct_run_ids", "different values", run_ids, None not in run_ids and run_ids[0] != run_ids[1], "runs must have independent run IDs")

    pair_fields = (
        "contract_sha256",
        "git_commit",
        "source_sha256",
        "dependency_lock_sha256",
        "dataset_selection",
        "chat_template_sha256",
        "model_config_sha256",
        "runtime",
    )
    for field in pair_fields:
        actual = [item.get(field) if item else None for item in manifests]
        _qualification_check(checks, f"pair.same_{field}", "identical", actual, actual[0] is not None and actual[0] == actual[1], f"both runs must use the same {field}")
    statuses = [item.get("git_status") if item else None for item in manifests]
    _qualification_check(
        checks,
        "pair.clean_worktree",
        ["", ""],
        statuses,
        statuses == ["", ""],
        "both runs must record no tracked, staged, or non-ignored untracked changes",
    )

    fixed_host = []
    for preflight in preflights:
        observed = preflight.get("observed") if isinstance(preflight, dict) else None
        fixed_host.append({
            "profile": preflight.get("profile") if isinstance(preflight, dict) else None,
            "python_version": observed.get("python_version") if isinstance(observed, dict) else None,
            "packages": observed.get("packages") if isinstance(observed, dict) else None,
            "accelerator": observed.get("accelerator") if isinstance(observed, dict) else None,
        })
    _qualification_check(checks, "pair.same_fixed_environment", "identical", fixed_host, fixed_host[0] == fixed_host[1] and fixed_host[0]["profile"] is not None, "dependency, Python, GPU, and execution profile conditions must match")
    _qualification_check(
        checks,
        "pair.same_distribution_inventory",
        "identical",
        distribution_inventories,
        distribution_inventories[0] is not None
        and distribution_inventories[0] == distribution_inventories[1],
        "both runs must use the same complete Python distribution inventory",
    )
    _qualification_check(
        checks,
        "pair.same_dependency_lock",
        "identical validated dependency lock hash",
        dependency_lock_hashes,
        dependency_lock_hashes[0] is not None
        and dependency_lock_hashes[0] == dependency_lock_hashes[1],
        "both runs must be bound to the same validated dependency lock",
    )

    signatures = []
    for rows in predictions:
        signatures.append([(row.get("question_sha256"), row.get("prediction")) for row in rows] if rows else None)
    identical = signatures[0] is not None and signatures[0] == signatures[1]
    first_contract = manifests[0].get("contract") if isinstance(manifests[0], dict) else None
    metric = first_contract.get("metric") if isinstance(first_contract, dict) else None
    tolerance = metric.get("reproducibility") if isinstance(metric, dict) else None
    if not isinstance(tolerance, dict):
        tolerance = {}
    accuracies = [item.get("metrics", {}).get("accuracy") if item and isinstance(item.get("metrics"), dict) else None for item in manifests]
    accuracy_delta = (
        abs(accuracies[0] - accuracies[1])
        if all(_is_bounded_number(value, 0, 1) for value in accuracies)
        else None
    )
    max_delta = tolerance.get("max_accuracy_delta")
    accuracy_passed = (
        _is_bounded_number(accuracy_delta, 0, 1)
        and _is_bounded_number(max_delta, 0, 1)
        and accuracy_delta <= max_delta
    )
    _qualification_check(checks, "pair.identical_predictions", tolerance.get("require_identical_predictions"), identical, identical or tolerance.get("require_identical_predictions") is False, "prediction signatures must satisfy the preregistered condition")
    _qualification_check(checks, "pair.accuracy_delta", {"maximum": max_delta}, accuracy_delta, accuracy_passed, "accuracy difference must satisfy the preregistered tolerance")

    return {
        "schema_version": 1,
        "mode": "repository-measured-baseline-qualification",
        "run_ids": run_ids,
        "eligible": all(item["passed"] for item in checks),
        "checks": checks,
    }


def qualify_experiment_artifacts(
    baseline_first: Path,
    baseline_second: Path,
    variant_first: Path,
    variant_second: Path,
) -> dict[str, Any]:
    """Validate four artifacts before controlled-experiment statistics are allowed."""
    paths = (baseline_first, baseline_second, variant_first, variant_second)
    checks: list[dict[str, Any]] = []
    manifests: list[dict[str, Any] | None] = []
    preflights: list[dict[str, Any] | None] = []
    predictions: list[list[dict[str, Any]] | None] = []
    experiment_contracts: list[dict[str, Any] | None] = []
    distribution_inventories: list[list[dict[str, str]] | None] = []

    baseline_result = qualify_baseline_runs(baseline_first, baseline_second)
    variant_result = qualify_baseline_runs(variant_first, variant_second)
    for pair_name, result in (("baseline", baseline_result), ("variant", variant_result)):
        for check in result["checks"]:
            if pair_name == "variant" and check["name"] in {
                "pair.identical_predictions",
                "pair.accuracy_delta",
            }:
                continue
            checks.append({**check, "name": f"{pair_name}.{check['name']}"})

    for index, path in enumerate(paths, 1):
        prefix = f"run{index}"
        manifest, _ = _read_json_object(path / "manifest.json")
        preflight, _ = _read_json_object(path / "preflight.json")
        rows, _ = _read_prediction_rows(path / "predictions.jsonl")
        manifests.append(manifest)
        preflights.append(preflight)
        predictions.append(rows)
        inventory, _ = _artifact_distribution_inventory(manifest, preflight)
        distribution_inventories.append(inventory)

        embedded = manifest.get("experiment_contract") if isinstance(manifest, dict) else None
        declared_hash = (
            manifest.get("experiment_contract_sha256") if isinstance(manifest, dict) else None
        )
        filename = manifest.get("experiment_contract_file") if isinstance(manifest, dict) else None
        declaration_valid = (
            isinstance(embedded, dict)
            and isinstance(declared_hash, str)
            and bool(re.fullmatch(r"[0-9a-f]{64}", declared_hash))
            and filename == "experiment_contract.json"
        )
        _qualification_check(
            checks,
            f"{prefix}.experiment_contract_declaration",
            "embedded contract, canonical SHA-256, and experiment_contract.json",
            {"contract": embedded, "sha256": declared_hash, "file": filename},
            declaration_valid,
            "manifest must declare the preregistered experiment contract and its saved copy",
        )

        saved, saved_error = _read_regular_json_object(path / "experiment_contract.json")
        schema_error = None
        try:
            if saved is not None:
                validate_experiment_contract(saved)
            else:
                schema_error = saved_error
        except (KeyError, TypeError, ValueError) as exc:
            schema_error = str(exc)
        _qualification_check(
            checks,
            f"{prefix}.experiment_contract_schema",
            "valid controlled-experiment contract",
            schema_error,
            saved is not None and schema_error is None,
            "saved experiment contract must be a readable regular file satisfying its schema",
        )
        integrity_valid = (
            saved is not None
            and declaration_valid
            and embedded == saved
            and declared_hash == sha256_json(saved)
        )
        _qualification_check(
            checks,
            f"{prefix}.experiment_contract_integrity",
            True,
            {
                "copy_error": saved_error,
                "copy_sha256": sha256_json(saved) if saved is not None else None,
                "declared_sha256": declared_hash,
            },
            integrity_valid,
            "saved copy, embedded contract, and declared canonical hash must agree",
        )
        experiment_contracts.append(saved if schema_error is None else None)

    resolved = [str(path.resolve()) for path in paths]
    _qualification_check(
        checks,
        "experiment.distinct_artifact_directories",
        4,
        resolved,
        len(set(resolved)) == 4,
        "all four runs must use distinct artifact directories",
    )
    run_ids = [manifest.get("run_id") if isinstance(manifest, dict) else None for manifest in manifests]
    _qualification_check(
        checks,
        "experiment.distinct_run_ids",
        4,
        run_ids,
        None not in run_ids and len(set(run_ids)) == 4,
        "all four runs must have independent run IDs",
    )
    contract_hashes = [
        manifest.get("experiment_contract_sha256") if isinstance(manifest, dict) else None
        for manifest in manifests
    ]
    _qualification_check(
        checks,
        "experiment.same_experiment_contract",
        "identical valid contract and hash",
        contract_hashes,
        experiment_contracts[0] is not None
        and all(contract == experiment_contracts[0] for contract in experiment_contracts)
        and all(value == contract_hashes[0] for value in contract_hashes),
        "all four runs must belong to the same preregistered experiment",
    )
    schema_versions = [
        contract.get("schema_version") if isinstance(contract, dict) else None
        for contract in experiment_contracts
    ]
    _qualification_check(
        checks,
        "experiment.contract_schema_v2",
        [2, 2, 2, 2],
        schema_versions,
        schema_versions == [2, 2, 2, 2],
        "controlled-experiment qualification requires schema v2 with a resource budget",
    )

    variant_rule = (
        experiment_contracts[0].get("decision_rule")
        if isinstance(experiment_contracts[0], dict)
        else None
    )
    require_identical = (
        variant_rule.get("require_identical_variant_predictions")
        if isinstance(variant_rule, dict)
        else None
    )
    variant_signatures = [
        [(row.get("question_sha256"), row.get("prediction")) for row in rows]
        if rows is not None
        else None
        for rows in predictions[2:]
    ]
    variant_identical = (
        variant_signatures[0] is not None and variant_signatures[0] == variant_signatures[1]
    )
    _qualification_check(
        checks,
        "variant.pair.identical_predictions",
        require_identical,
        variant_identical,
        isinstance(require_identical, bool) and (variant_identical or not require_identical),
        "variant predictions must satisfy the preregistered reproducibility condition",
    )

    for field in (
        "contract_sha256",
        "contract",
        "dependency_lock_sha256",
        "dataset_selection",
        "chat_template_sha256",
        "model_config_sha256",
        "runtime",
    ):
        actual = [manifest.get(field) if isinstance(manifest, dict) else None for manifest in manifests]
        _qualification_check(
            checks,
            f"experiment.same_{field}",
            "identical",
            actual,
            actual[0] is not None and all(value == actual[0] for value in actual),
            f"baseline and variant runs must use the same {field}",
        )

    question_targets = [
        [(row.get("question_sha256"), row.get("target")) for row in rows]
        if rows is not None
        else None
        for rows in predictions
    ]
    _qualification_check(
        checks,
        "experiment.same_question_order_and_targets",
        "identical",
        question_targets,
        question_targets[0] is not None and all(value == question_targets[0] for value in question_targets),
        "all runs must evaluate the same questions in the same order with the same targets",
    )

    fixed_hosts = []
    for preflight in preflights:
        observed = preflight.get("observed") if isinstance(preflight, dict) else None
        fixed_hosts.append(
            {
                "profile": preflight.get("profile") if isinstance(preflight, dict) else None,
                "python_version": observed.get("python_version") if isinstance(observed, dict) else None,
                "packages": observed.get("packages") if isinstance(observed, dict) else None,
                "accelerator": observed.get("accelerator") if isinstance(observed, dict) else None,
            }
        )
    _qualification_check(
        checks,
        "experiment.same_fixed_environment",
        "identical",
        fixed_hosts,
        fixed_hosts[0]["profile"] is not None and all(value == fixed_hosts[0] for value in fixed_hosts),
        "all runs must use the same profile, Python, dependencies, and accelerator conditions",
    )
    _qualification_check(
        checks,
        "experiment.same_distribution_inventory",
        "identical",
        distribution_inventories,
        distribution_inventories[0] is not None
        and all(value == distribution_inventories[0] for value in distribution_inventories),
        "all four runs must use the same complete Python distribution inventory",
    )

    pair_sources = {}
    for name, pair in (("baseline", manifests[:2]), ("variant", manifests[2:])):
        pair_sources[name] = [
            {
                "git_commit": manifest.get("git_commit"),
                "source_sha256": manifest.get("source_sha256"),
            }
            if isinstance(manifest, dict)
            else None
            for manifest in pair
        ]
        _qualification_check(
            checks,
            f"{name}.pair.commit_and_source",
            "identical within pair",
            pair_sources[name],
            pair_sources[name][0] is not None and pair_sources[name][0] == pair_sources[name][1],
            f"{name} runs must use one commit and source snapshot",
        )

    source_evidence = [
        {
            "run_id": manifest.get("run_id"),
            "git_commit": manifest.get("git_commit"),
            "git_status": manifest.get("git_status"),
            "source_sha256": manifest.get("source_sha256"),
            "dependency_lock_sha256": manifest.get("dependency_lock_sha256"),
        }
        if isinstance(manifest, dict)
        else None
        for manifest in manifests
    ]
    commits = [item["git_commit"] if item is not None else None for item in source_evidence]
    worktrees = [item["git_status"] if item is not None else None for item in source_evidence]
    sources = [item["source_sha256"] if item is not None else None for item in source_evidence]
    _qualification_check(
        checks,
        "experiment.clean_worktrees",
        ["", "", "", ""],
        worktrees,
        worktrees == ["", "", "", ""],
        "all four runs must record no tracked, staged, or non-ignored untracked changes",
    )
    _qualification_check(
        checks,
        "experiment.same_git_commit",
        "one identical commit across all four runs",
        commits,
        commits[0] is not None and all(value == commits[0] for value in commits),
        "baseline and variant runs must come from the same variant-capable commit",
    )
    _qualification_check(
        checks,
        "experiment.same_source_sha256",
        "one identical source snapshot across all four runs",
        sources,
        sources[0] is not None and all(value == sources[0] for value in sources),
        "baseline and variant runs must contain the same source snapshot",
    )

    first_contract = experiment_contracts[0] if experiment_contracts else None
    budget = first_contract.get("resource_budget") if isinstance(first_contract, dict) else None
    memory_limit = (
        budget.get("maximum_additional_peak_allocated_bytes")
        if isinstance(budget, dict)
        else None
    )
    time_limit = (
        budget.get("maximum_variant_generation_time_ratio")
        if isinstance(budget, dict)
        else None
    )

    generation_totals: list[float | None] = []
    for rows in predictions:
        values = [row.get("generation_seconds") for row in rows] if rows is not None else []
        valid = rows is not None and bool(rows) and all(
            _is_bounded_number(value, 0, sys.float_info.max) for value in values
        )
        generation_totals.append(_finite_sum(values) if valid else None)
    baseline_reference = (
        _finite_sum(value / 2 for value in generation_totals[:2])
        if all(value is not None for value in generation_totals[:2])
        else None
    )
    time_ratios = []
    for value in generation_totals[2:]:
        ratio = (
            value / baseline_reference
            if value is not None and baseline_reference is not None and baseline_reference > 0
            else None
        )
        time_ratios.append(ratio if ratio is not None and math.isfinite(ratio) else None)
    time_passed = (
        _is_bounded_number(time_limit, 0, sys.float_info.max)
        and baseline_reference is not None
        and baseline_reference > 0
        and all(
            _is_bounded_number(value, 0, sys.float_info.max) and value <= time_limit
            for value in time_ratios
        )
    )
    time_evidence = {
        "limit_ratio": time_limit,
        "run_generation_seconds": generation_totals,
        "baseline_mean_generation_seconds": baseline_reference,
        "variant_ratios": time_ratios,
    }
    _qualification_check(
        checks,
        "experiment.variant_generation_time_budget",
        {"maximum_ratio": time_limit},
        time_evidence,
        time_passed,
        "each variant run total generation time must not exceed the baseline two-run mean by the preregistered ratio",
    )

    peak_values = [
        manifest.get("gpu_peak_allocated_bytes") if isinstance(manifest, dict) else None
        for manifest in manifests
    ]
    runtime_gpu_counts = [
        manifest.get("runtime", {}).get("gpu_count")
        if isinstance(manifest, dict) and isinstance(manifest.get("runtime"), dict)
        else None
        for manifest in manifests
    ]
    preflight_gpu_counts = []
    for preflight in preflights:
        observed = preflight.get("observed") if isinstance(preflight, dict) else None
        accelerator = observed.get("accelerator") if isinstance(observed, dict) else None
        preflight_gpu_counts.append(
            accelerator.get("gpu_count") if isinstance(accelerator, dict) else None
        )
    peak_gpu_count_evidence = [
        {
            "run_id": run_id,
            "runtime_gpu_count": runtime_count,
            "preflight_gpu_count": preflight_count,
            "peak_array_length": len(peaks) if isinstance(peaks, list) else None,
        }
        for run_id, runtime_count, preflight_count, peaks in zip(
            run_ids, runtime_gpu_counts, preflight_gpu_counts, peak_values
        )
    ]
    peak_gpu_counts_valid = all(
        type(item["runtime_gpu_count"]) is int
        and item["runtime_gpu_count"] > 0
        and item["runtime_gpu_count"] == item["preflight_gpu_count"]
        and item["peak_array_length"] == item["runtime_gpu_count"]
        for item in peak_gpu_count_evidence
    )
    _qualification_check(
        checks,
        "experiment.peak_memory_gpu_count",
        "each peak array length equals its validated runtime and preflight GPU count",
        peak_gpu_count_evidence,
        peak_gpu_counts_valid,
        "each run must provide exactly one peak allocated memory value for every validated GPU",
    )
    peak_arrays_valid = all(
        isinstance(values, list)
        and bool(values)
        and all(type(value) is int and value >= 0 for value in values)
        for values in peak_values
    )
    memory_pairs = []
    for pair_index in range(2):
        baseline_peaks = peak_values[pair_index]
        variant_peaks = peak_values[pair_index + 2]
        matching = (
            isinstance(baseline_peaks, list)
            and isinstance(variant_peaks, list)
            and len(baseline_peaks) == len(variant_peaks)
            and bool(baseline_peaks)
        )
        differences = (
            [variant - baseline for baseline, variant in zip(baseline_peaks, variant_peaks)]
            if matching and peak_arrays_valid
            else None
        )
        memory_pairs.append(
            {
                "baseline_run_id": run_ids[pair_index],
                "variant_run_id": run_ids[pair_index + 2],
                "baseline_peak_allocated_bytes": baseline_peaks,
                "variant_peak_allocated_bytes": variant_peaks,
                "gpu_index_aligned": matching,
                "additional_peak_allocated_bytes": differences,
            }
        )
    memory_passed = (
        type(memory_limit) is int
        and memory_limit > 0
        and peak_arrays_valid
        and peak_gpu_counts_valid
        and all(
            pair["gpu_index_aligned"]
            and pair["additional_peak_allocated_bytes"] is not None
            and all(value <= memory_limit for value in pair["additional_peak_allocated_bytes"])
            for pair in memory_pairs
        )
    )
    memory_evidence = {
        "limit_bytes": memory_limit,
        "gpu_counts": peak_gpu_count_evidence,
        "pairs": memory_pairs,
    }
    _qualification_check(
        checks,
        "experiment.additional_peak_allocated_memory_budget",
        {"maximum_additional_bytes_per_gpu": memory_limit},
        memory_evidence,
        memory_passed,
        "each corresponding variant GPU peak must stay within the preregistered increase over baseline",
    )

    return {
        "schema_version": 2,
        "mode": "repository-measured-controlled-experiment-qualification",
        "run_ids": run_ids,
        "pair_sources": pair_sources,
        "source_evidence": source_evidence,
        "resource_budget": {
            "contract_schema_version": schema_versions[0] if schema_versions else None,
            "limits": budget,
            "generation_time": time_evidence,
            "peak_allocated_memory": memory_evidence,
        },
        "eligible": all(check["passed"] for check in checks),
        "checks": checks,
    }


def exact_binomial_upper_tail(successes: int, trials: int) -> float:
    """Return P(X >= successes) for X ~ Binomial(trials, 0.5)."""
    if trials < 0 or successes < 0 or successes > trials:
        raise ValueError("successes and trials must satisfy 0 <= successes <= trials")
    if trials == 0:
        return 1.0
    numerator = sum(math.comb(trials, value) for value in range(successes, trials + 1))
    return numerator / (2**trials)


def _paired_accuracy_comparison(
    baseline_rows: list[dict[str, Any]],
    variant_rows: list[dict[str, Any]],
    baseline_run_id: str,
    variant_run_id: str,
) -> dict[str, Any]:
    sample_size = len(baseline_rows)
    if sample_size == 0 or len(variant_rows) != sample_size:
        raise ValueError("qualified paired artifacts must contain the same non-empty sample")

    both_correct = both_incorrect = variant_only = baseline_only = 0
    for baseline, variant in zip(baseline_rows, variant_rows):
        baseline_correct = baseline["correct"]
        variant_correct = variant["correct"]
        if baseline_correct and variant_correct:
            both_correct += 1
        elif not baseline_correct and not variant_correct:
            both_incorrect += 1
        elif variant_correct:
            variant_only += 1
        else:
            baseline_only += 1

    baseline_correct = both_correct + baseline_only
    variant_correct = both_correct + variant_only
    discordant = variant_only + baseline_only
    return {
        "baseline_run_id": baseline_run_id,
        "variant_run_id": variant_run_id,
        "sample_size": sample_size,
        "baseline_correct": baseline_correct,
        "variant_correct": variant_correct,
        "baseline_accuracy": baseline_correct / sample_size,
        "variant_accuracy": variant_correct / sample_size,
        "accuracy_difference": (variant_correct - baseline_correct) / sample_size,
        "both_correct": both_correct,
        "both_incorrect": both_incorrect,
        "variant_only_correct": variant_only,
        "baseline_only_correct": baseline_only,
        "discordant_pairs": discordant,
        "improvement_p_value": exact_binomial_upper_tail(variant_only, discordant),
        "regression_p_value": exact_binomial_upper_tail(baseline_only, discordant),
    }


def evaluate_experiment_artifacts(
    baseline_first: Path,
    baseline_second: Path,
    variant_first: Path,
    variant_second: Path,
) -> dict[str, Any]:
    """Qualify four artifacts, then apply the preregistered paired decision rule."""
    paths = (baseline_first, baseline_second, variant_first, variant_second)
    qualification = qualify_experiment_artifacts(*paths)
    report: dict[str, Any] = {
        "schema_version": 1,
        "mode": "repository-measured-controlled-experiment-evaluation",
        "eligible": qualification["eligible"],
        "qualification": qualification,
    }
    if not qualification["eligible"]:
        return report

    manifests = [json.loads((path / "manifest.json").read_text(encoding="utf-8")) for path in paths]
    predictions = [_predictions(path / "predictions.jsonl") for path in paths]
    contract = manifests[0]["experiment_contract"]
    rule = contract["decision_rule"]
    comparisons = [
        _paired_accuracy_comparison(
            predictions[index],
            predictions[index + 2],
            manifests[index]["run_id"],
            manifests[index + 2]["run_id"],
        )
        for index in range(2)
    ]
    minimum_difference = rule["minimum_accuracy_difference"]
    significance_level = rule["significance_level"]
    supports = [
        item["accuracy_difference"] >= minimum_difference
        and item["improvement_p_value"] <= significance_level
        for item in comparisons
    ]
    regresses = [
        item["accuracy_difference"] <= -minimum_difference
        and item["regression_p_value"] <= significance_level
        for item in comparisons
    ]
    if all(supports):
        classification = "supported"
        reason = "both paired comparisons meet the preregistered improvement effect and significance thresholds"
    elif all(regresses):
        classification = "regressed"
        reason = "both paired comparisons meet the preregistered regression effect and significance thresholds"
    else:
        classification = "inconclusive"
        reason = "the two paired comparisons do not both meet the same preregistered directional decision rule"

    report.update(
        experiment_id=contract["experiment_id"],
        hypothesis_id=contract["hypothesis_id"],
        experiment_contract_sha256=manifests[0]["experiment_contract_sha256"],
        run_ids=qualification["run_ids"],
        pair_sources=qualification["pair_sources"],
        thresholds={
            "metric": contract["primary_metric"]["name"],
            "direction": contract["primary_metric"]["direction"],
            "minimum_accuracy_difference": minimum_difference,
            "significance_level": significance_level,
            "paired_test": rule["paired_test"],
        },
        comparisons=comparisons,
        classification={
            "result": classification,
            "reason": reason,
            "comparison_supports": supports,
            "comparison_regresses": regresses,
        },
    )
    return report


def compare_runs(first: Path, second: Path) -> dict[str, Any]:
    manifests = [json.loads((path / "manifest.json").read_text(encoding="utf-8")) for path in (first, second)]
    if any(item.get("status") != "completed" for item in manifests):
        raise ValueError("both runs must be completed")
    same_contract = manifests[0]["contract_sha256"] == manifests[1]["contract_sha256"]
    first_rows, second_rows = _predictions(first / "predictions.jsonl"), _predictions(second / "predictions.jsonl")
    first_signature = [(row["question_sha256"], row["prediction"]) for row in first_rows]
    second_signature = [(row["question_sha256"], row["prediction"]) for row in second_rows]
    identical = first_signature == second_signature
    accuracy_delta = abs(manifests[0]["metrics"]["accuracy"] - manifests[1]["metrics"]["accuracy"])
    tolerance = manifests[0]["contract"]["metric"]["reproducibility"]
    passed = same_contract and accuracy_delta <= tolerance["max_accuracy_delta"]
    if tolerance["require_identical_predictions"]:
        passed = passed and identical
    return {
        "schema_version": 1,
        "run_ids": [manifests[0]["run_id"], manifests[1]["run_id"]],
        "same_contract": same_contract,
        "accuracy_delta": accuracy_delta,
        "identical_predictions": identical,
        "tolerance": tolerance,
        "reproducible": passed,
    }


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    check = commands.add_parser("check-config", help="validate the contract without ML imports or downloads")
    check.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    check_experiment = commands.add_parser(
        "check-experiment-contract", help="validate an experiment contract without running a backend"
    )
    check_experiment.add_argument("--experiment-contract", type=Path, default=DEFAULT_EXPERIMENT_CONTRACT)
    check_lock = commands.add_parser(
        "check-dependency-lock", help="validate the fixed-target complete dependency lock offline"
    )
    check_lock.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    check_lock.add_argument("--requirements", type=Path, default=DEFAULT_DIRECT_REQUIREMENTS)
    check_lock.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    check_lock.add_argument("--hashed-requirements", type=Path, default=DEFAULT_HASHED_REQUIREMENTS)
    build = commands.add_parser(
        "build-runtime", help="build and publish the fixed-target seedless runtime environment"
    )
    build.add_argument("--destination", type=Path, required=True)
    build.add_argument("--lock", type=Path, default=DEFAULT_LOCK)
    build.add_argument("--requirements", type=Path, default=DEFAULT_DIRECT_REQUIREMENTS)
    build.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    build.add_argument("--hashed-requirements", type=Path, default=DEFAULT_HASHED_REQUIREMENTS)
    preflight = commands.add_parser("preflight", help="validate the host without model or dataset downloads")
    preflight.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    preflight.add_argument("--expected-commit", required=True)
    preflight.add_argument("--output-root", type=Path, default=Path("artifacts/mark2"))
    preflight.add_argument("--run-id", help="unique artifact directory name")
    run = commands.add_parser("run", help="run evaluation and always preserve a manifest")
    run.add_argument("--config", type=Path, default=DEFAULT_CONFIG)
    run.add_argument("--backend", choices=("mock", "transformers"), default="transformers")
    run.add_argument("--output-root", type=Path, default=Path("artifacts/mark2"))
    run.add_argument("--run-id", help="unique artifact directory name")
    run.add_argument("--profile", type=Path, default=DEFAULT_PROFILE)
    run.add_argument("--expected-commit", help="approved repository commit; required by transformers backend")
    run.add_argument("--experiment-contract", type=Path, help="preregistered controlled-experiment contract")
    compare = commands.add_parser("compare", help="apply the configured reproducibility tolerance to two runs")
    compare.add_argument("first", type=Path)
    compare.add_argument("second", type=Path)
    compare.add_argument("--output", type=Path)
    qualify = commands.add_parser("qualify", help="validate two repository-measured baseline artifacts")
    qualify.add_argument("first", type=Path)
    qualify.add_argument("second", type=Path)
    qualify.add_argument("--output", type=Path)
    qualify_experiment = commands.add_parser(
        "qualify-experiment",
        help="validate baseline and variant artifact pairs before statistical analysis",
    )
    qualify_experiment.add_argument("baseline_first", type=Path)
    qualify_experiment.add_argument("baseline_second", type=Path)
    qualify_experiment.add_argument("variant_first", type=Path)
    qualify_experiment.add_argument("variant_second", type=Path)
    qualify_experiment.add_argument("--output", type=Path)
    evaluate_experiment = commands.add_parser(
        "evaluate-experiment",
        help="qualify four artifacts and apply preregistered paired statistics",
    )
    evaluate_experiment.add_argument("baseline_first", type=Path)
    evaluate_experiment.add_argument("baseline_second", type=Path)
    evaluate_experiment.add_argument("variant_first", type=Path)
    evaluate_experiment.add_argument("variant_second", type=Path)
    evaluate_experiment.add_argument("--output", type=Path)
    return parser


def main() -> int:
    parser = build_parser()
    args = parser.parse_args()
    try:
        if args.command == "check-config":
            config = read_config(args.config)
            print(json.dumps({"valid": True, "contract_sha256": sha256_json(config)}, indent=2))
            return 0
        if args.command == "check-experiment-contract":
            contract = read_experiment_contract(args.experiment_contract)
            print(json.dumps({"valid": True, "experiment_contract_sha256": sha256_json(contract)}, indent=2))
            return 0
        if args.command == "check-dependency-lock":
            lock = read_dependency_lock(
                args.lock,
                args.requirements,
                args.profile,
                args.hashed_requirements,
            )
            print(
                json.dumps(
                    {
                        "valid": True,
                        "package_count": len(lock["packages"]),
                        "dependency_lock_sha256": dependency_lock_sha256(lock),
                    },
                    indent=2,
                )
            )
            return 0
        if args.command == "build-runtime":
            from .runtime_builder import build_runtime

            result = build_runtime(
                args.destination,
                lock_path=args.lock,
                requirements_path=args.hashed_requirements,
                direct_requirements_path=args.requirements,
                profile_path=args.profile,
            )
            print(json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True))
            return 0
        if args.command == "compare":
            result = compare_runs(args.first, args.second)
            payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True) + "\n"
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
            print(payload, end="")
            return 0 if result["reproducible"] else 1
        if args.command == "qualify":
            result = qualify_baseline_runs(args.first, args.second)
            payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
            print(payload, end="")
            return 0 if result["eligible"] else 1
        if args.command == "qualify-experiment":
            result = qualify_experiment_artifacts(
                args.baseline_first,
                args.baseline_second,
                args.variant_first,
                args.variant_second,
            )
            payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
            print(payload, end="")
            return 0 if result["eligible"] else 1
        if args.command == "evaluate-experiment":
            result = evaluate_experiment_artifacts(
                args.baseline_first,
                args.baseline_second,
                args.variant_first,
                args.variant_second,
            )
            payload = json.dumps(result, ensure_ascii=False, indent=2, sort_keys=True, allow_nan=False) + "\n"
            if args.output:
                args.output.parent.mkdir(parents=True, exist_ok=True)
                with args.output.open("x", encoding="utf-8") as handle:
                    handle.write(payload)
            print(payload, end="")
            return 0 if result["eligible"] else 1

        if args.command == "preflight":
            run_id = args.run_id or datetime.now(timezone.utc).strftime("preflight-%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
            report_path, report = execute_preflight(
                args.profile, args.expected_commit, args.output_root, run_id
            )
            print(report_path)
            return 0 if report["passed"] else 1

        config = read_config(args.config)
        experiment_contract = (
            read_experiment_contract(args.experiment_contract) if args.experiment_contract else None
        )
        run_id = args.run_id or datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ-") + uuid4().hex[:8]
        backend = MockBackend() if args.backend == "mock" else TransformersBackend()
        run_dir = execute_run(
            config,
            args.config,
            args.output_root,
            run_id,
            backend,
            experiment_contract=experiment_contract,
            experiment_contract_path=args.experiment_contract,
            expected_commit=args.expected_commit,
            profile_path=args.profile,
        )
        print(run_dir)
        return 0
    except (OSError, ValueError, RuntimeError) as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    raise SystemExit(main())
