#!/usr/bin/env python3
"""Run already prepared contest programs and retain bounded, reproducible evidence.

Usage: python run_cases.py --manifest manifest.json --out NEW_DIRECTORY
All manifest paths and command working directories are relative to the manifest.
This is an optional local runner, not an operating-system security sandbox.
"""

import argparse
import ctypes
import datetime
import filecmp
import hashlib
import json
import math
import os
from pathlib import Path
import platform
import shutil
import signal
import subprocess
import sys
import threading
import time


def digest(path):
    result = hashlib.sha256()
    with Path(path).open("rb") as stream:
        for block in iter(lambda: stream.read(65536), b""):
            result.update(block)
    return result.hexdigest()


def file_info(path):
    path = Path(path).resolve()
    return {"path": str(path), "bytes": path.stat().st_size, "sha256": digest(path)}


def only_keys(value, allowed, label):
    if not isinstance(value, dict):
        raise ValueError(label + " must be an object")
    extra = set(value) - set(allowed)
    if extra:
        raise ValueError(label + " has unknown fields: " + ", ".join(sorted(extra)))


def command(value, label, extra_keys=()):
    only_keys(value, {"command"} | set(extra_keys), label)
    result = value.get("command")
    if (not isinstance(result, list) or not result
            or any(not isinstance(arg, str) or "\0" in arg for arg in result)
            or not result[0]):
        raise ValueError(label + ".command must be a nonempty string array")
    return result


def source_path(value, base, label):
    if not isinstance(value, str) or not value:
        raise ValueError(label + " must be a file path")
    path = (base / value).resolve()
    if not path.is_file():
        raise ValueError(label + " is not an existing file: " + str(path))
    return path


def validate_manifest(data, base):
    only_keys(data, {"version", "validator", "oracle", "comparison", "checker",
                     "unique_output", "cases", "candidates", "timeout_seconds",
                     "max_output_bytes"}, "manifest")
    if type(data.get("version")) is not int or data["version"] != 1:
        raise ValueError("manifest.version must be 1")
    comparison = data.get("comparison")
    if "comparison" in data and comparison not in ("exact", "tokens", "checker"):
        raise ValueError("comparison, when provided, must be exact, tokens, or checker")
    if "unique_output" in data and type(data["unique_output"]) is not bool:
        raise ValueError("unique_output must be boolean")
    for name in ("validator", "oracle", "checker"):
        if name in data:
            command(data[name], name, ("reject_exit_codes",) if name == "validator" else ())
    reject_codes = data.get("validator", {}).get("reject_exit_codes", [])
    if (not isinstance(reject_codes, list)
            or any(type(code) is not int or not 1 <= code <= 255 for code in reject_codes)):
        raise ValueError("validator.reject_exit_codes must contain only ordinary portable exit codes 1..255, excluding signals and platform crash codes")
    if comparison in ("exact", "tokens") and "checker" in data:
        raise ValueError("checker is only used with comparison: checker")
    timeout = data.get("timeout_seconds", 2)
    if (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
            or not math.isfinite(timeout) or timeout <= 0):
        raise ValueError("timeout_seconds must be a finite positive number")
    output_limit = data.get("max_output_bytes", 1048576)
    if type(output_limit) is not int or output_limit <= 0:
        raise ValueError("max_output_bytes must be a positive integer")
    cases = data.get("cases")
    if not isinstance(cases, list) or not cases:
        raise ValueError("cases must be a nonempty array")
    seen = set()
    for index, case in enumerate(cases):
        label = "cases[{}]".format(index)
        only_keys(case, {"id", "input", "expected", "expected_validation", "family", "seed"}, label)
        identifier = case.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError(label + ".id must be nonempty and unique")
        seen.add(identifier)
        source_path(case.get("input"), base, label + ".input")
        if "expected" in case:
            source_path(case["expected"], base, label + ".expected")
        if case.get("expected_validation", "valid") not in ("valid", "invalid"):
            raise ValueError(label + ".expected_validation must be valid or invalid")
        if "family" in case and not isinstance(case["family"], str):
            raise ValueError(label + ".family must be a string")
        if "seed" in case and type(case["seed"]) not in (str, int):
            raise ValueError(label + ".seed must be a string or integer")
    candidates = data.get("candidates", [])
    if not isinstance(candidates, list):
        raise ValueError("candidates must be an array")
    seen.clear()
    for index, candidate in enumerate(candidates):
        label = "candidates[{}]".format(index)
        only_keys(candidate, {"id", "command"}, label)
        identifier = candidate.get("id")
        if not isinstance(identifier, str) or not identifier or identifier in seen:
            raise ValueError(label + ".id must be nonempty and unique")
        seen.add(identifier)
        command({"command": candidate.get("command")}, label)
    return float(timeout), output_limit


def comparison_mode(data):
    """Require a comparison contract only when an actual comparison is reached."""
    mode = data.get("comparison")
    if mode not in ("exact", "tokens", "checker"):
        raise ValueError("comparison must be explicitly set when a candidate output is compared")
    if mode in ("exact", "tokens") and data.get("unique_output") is not True:
        raise ValueError("exact/tokens comparisons require an explicit unique_output: true declaration")
    if mode == "checker" and "checker" not in data:
        raise ValueError("checker comparison requires checker.command")
    return mode


def command_info(argv, cwd):
    """Hash resolvable command files; dependencies and environment are not frozen."""
    first = argv[0]
    if Path(first).is_absolute() or "/" in first or "\\" in first:
        executable = (cwd / first).resolve()
    else:
        # Windows searches cwd for executable names; POSIX uses PATH only.
        local = cwd / first
        found = str(local) if os.name == "nt" and local.is_file() else shutil.which(first)
        executable = Path(found).resolve() if found else None
    files = []
    for index, arg in enumerate(argv):
        try:
            possible = executable if index == 0 else (cwd / arg).resolve()
            if possible is not None and possible.is_file():
                files.append(dict(argument_index=index, **file_info(possible)))
        except (OSError, ValueError) as exc:
            files.append({"argument_index": index, "hash_error": str(exc)})
    return {"argv": argv, "cwd": str(cwd), "shell": False, "files": files,
            "hash_scope": "Resolved executable and arguments that are existing files; dynamic imports, libraries, environment and undeclared dependencies are not captured."}


class WindowsJob:
    """Best-effort descendant cleanup using a kill-on-close Windows job."""

    def __init__(self, process):
        self.handle = None
        self.note = None
        from ctypes import wintypes

        class BasicLimits(ctypes.Structure):
            _fields_ = [("PerProcessUserTimeLimit", ctypes.c_longlong),
                        ("PerJobUserTimeLimit", ctypes.c_longlong),
                        ("LimitFlags", wintypes.DWORD),
                        ("MinimumWorkingSetSize", ctypes.c_size_t),
                        ("MaximumWorkingSetSize", ctypes.c_size_t),
                        ("ActiveProcessLimit", wintypes.DWORD),
                        ("Affinity", ctypes.c_size_t),
                        ("PriorityClass", wintypes.DWORD),
                        ("SchedulingClass", wintypes.DWORD)]

        class IoCounters(ctypes.Structure):
            _fields_ = [(name, ctypes.c_ulonglong) for name in (
                "ReadOperationCount", "WriteOperationCount", "OtherOperationCount",
                "ReadTransferCount", "WriteTransferCount", "OtherTransferCount")]

        class ExtendedLimits(ctypes.Structure):
            _fields_ = [("BasicLimitInformation", BasicLimits), ("IoInfo", IoCounters),
                        ("ProcessMemoryLimit", ctypes.c_size_t),
                        ("JobMemoryLimit", ctypes.c_size_t),
                        ("PeakProcessMemoryUsed", ctypes.c_size_t),
                        ("PeakJobMemoryUsed", ctypes.c_size_t)]

        self.api = ctypes.WinDLL("kernel32", use_last_error=True)
        self.api.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
        self.api.CreateJobObjectW.restype = wintypes.HANDLE
        self.api.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int,
                                                     ctypes.c_void_p, wintypes.DWORD]
        self.api.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
        self.api.CloseHandle.argtypes = [wintypes.HANDLE]
        self.api.TerminateJobObject.argtypes = [wintypes.HANDLE, wintypes.UINT]
        handle = self.api.CreateJobObjectW(None, None)
        limits = ExtendedLimits()
        limits.BasicLimitInformation.LimitFlags = 0x2000  # KILL_ON_JOB_CLOSE
        if (not handle or not self.api.SetInformationJobObject(handle, 9, ctypes.byref(limits), ctypes.sizeof(limits))
                or not self.api.AssignProcessToJobObject(handle, int(process._handle))):
            error = ctypes.get_last_error()
            if handle:
                self.api.CloseHandle(handle)
            self.note = "Windows job unavailable (error {}); taskkill fallback is best effort.".format(error)
        else:
            self.handle = handle
            self.note = "Windows kill-on-close job assigned after process start; a startup assignment race remains."

    def close(self):
        if self.handle:
            self.api.TerminateJobObject(self.handle, 1)
            self.api.CloseHandle(self.handle)
            self.handle = None


def cleanup_process(process, job):
    if os.name == "nt":
        if job and job.handle:
            job.close()
        elif process.poll() is None:
            try:
                subprocess.run([str(Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32/taskkill.exe"),
                                "/PID", str(process.pid), "/T", "/F"],
                               stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                               stderr=subprocess.DEVNULL, timeout=2, check=False)
            except (OSError, subprocess.TimeoutExpired):
                pass
    else:
        try:
            os.killpg(process.pid, signal.SIGKILL)
        except ProcessLookupError:
            pass
    if process.poll() is None:
        process.kill()
    try:
        process.wait(timeout=2)
    except subprocess.TimeoutExpired:
        pass


def run_program(argv, cwd, stdin_path, directory, timeout, output_limit):
    directory.mkdir()
    result = {"command": command_info(argv, cwd), "stdin": file_info(stdin_path) if stdin_path else None}
    output_event = threading.Event()
    capture_error_event = threading.Event()
    captures = {}
    threads = []
    start = time.monotonic()
    process = None
    job = None

    def capture(pipe, name):
        info = captures[name]
        try:
            with Path(info["path"]).open("wb") as output:
                while True:
                    block = pipe.read1(65536)
                    if not block:
                        break
                    info["observed_bytes"] += len(block)
                    remaining = max(0, output_limit - info["captured_bytes"])
                    output.write(block[:remaining])
                    info["captured_bytes"] += min(remaining, len(block))
                    if info["observed_bytes"] > output_limit:
                        info["truncated"] = True
                        output_event.set()
        except (OSError, ValueError) as exc:
            info["capture_error"] = str(exc)
            capture_error_event.set()
        finally:
            info["capture_complete"] = True
            pipe.close()

    for name in ("stdout", "stderr"):
        path = directory / (name + ".bin")
        path.touch()
        captures[name] = {"path": str(path), "captured_bytes": 0,
                          "observed_bytes": 0, "truncated": False, "capture_complete": False}
    stdin = Path(stdin_path).open("rb") if stdin_path else subprocess.DEVNULL
    try:
        kwargs = {"start_new_session": True} if os.name != "nt" else {"creationflags": subprocess.CREATE_NEW_PROCESS_GROUP}
        process = subprocess.Popen(argv, cwd=str(cwd), shell=False, stdin=stdin,
                                   stdout=subprocess.PIPE, stderr=subprocess.PIPE, **kwargs)
        if os.name == "nt":
            job = WindowsJob(process)
            result["process_cleanup"] = job.note
        else:
            result["process_cleanup"] = "Dedicated process group killed after each execution; descendants that deliberately escape the group are not contained."
        for name in ("stdout", "stderr"):
            thread = threading.Thread(target=capture, args=(getattr(process, name), name), daemon=True)
            thread.start()
            threads.append(thread)
        result["status"] = "completed"
        while process.poll() is None:
            if capture_error_event.is_set():
                result["status"] = "capture-error"
                break
            if output_event.is_set():
                result["status"] = "output-limit"
                break
            if time.monotonic() - start >= timeout:
                result["status"] = "timeout"
                break
            time.sleep(0.005)
        cleanup_process(process, job)
        for thread in threads:
            thread.join(timeout=1)
        if capture_error_event.is_set():
            result["status"] = "capture-error"
        elif output_event.is_set() and result["status"] == "completed":
            result["status"] = "output-limit"
        if any(not info["capture_complete"] for info in captures.values()):
            result["status"] = "capture-error"
            result["error"] = "A descendant retained an output pipe beyond cleanup; captures may be incomplete."
        result["exit_code"] = process.poll()
    except OSError as exc:
        result.update(status="spawn-error", exit_code=None, error=str(exc))
    finally:
        if process is not None:
            cleanup_process(process, job)
        if stdin_path:
            stdin.close()
    result["duration_seconds"] = round(time.monotonic() - start, 6)
    for name, info in captures.items():
        if process is None:
            info["capture_complete"] = True
        info["sha256"] = digest(info["path"])
        # observed_bytes is a lower bound if killed before the producer finished.
        info["observed_bytes_scope"] = "Bytes read before pipe closure; not a total for a terminated producer."
        result[name] = info
    return result


def succeeded(execution):
    return execution["status"] == "completed" and execution["exit_code"] == 0


def compare_outputs(actual, expected, mode):
    if mode == "exact":
        return filecmp.cmp(actual, expected, shallow=False)
    # bytes.split uses ASCII whitespace and preserves every non-whitespace byte.
    return Path(actual).read_bytes().split() == Path(expected).read_bytes().split()


def snapshot(source, target):
    before = file_info(source)
    shutil.copyfile(source, target)
    copied = file_info(target)
    return {"source": before, "snapshot": copied,
            "source_hash_matches_snapshot": before["sha256"] == copied["sha256"]}


def execute_manifest(data, manifest, out, timeout, output_limit, report):
    cwd = manifest.parent
    report.update({"version": 1, "created_utc": datetime.datetime.now(datetime.timezone.utc).isoformat(),
              "manifest": snapshot(manifest, out / "manifest.json"),
              "platform": {"system": platform.system(), "release": platform.release(),
                           "machine": platform.machine(), "python": platform.python_version(),
                           "python_executable": sys.executable},
              "limits": {"timeout_seconds": timeout, "max_output_bytes_per_stream": output_limit,
                         "timeout_scope": "Per execution wall clock, including process startup; cleanup adds a bounded wait.",
                         "memory_sandbox": False,
                         "security_scope": "No OS security or memory sandbox. Commands run with the current user's access. Process-tree cleanup is best effort; see each execution."},
              "comparison": "not-used", "comparison_declared": data.get("comparison"),
              "unique_output_declared": data.get("unique_output"),
              "evidence_limits": ["An oracle completing successfully does not prove it correct.",
                                  "Validator acceptance is evidence of that validator's decision, not a proof of full input legality.",
                                  "Only explicitly declared validator reject_exit_codes are treated as input rejection; other nonzero exits are validator errors. A crash or Python exception using the same declared code cannot be distinguished from intentional rejection by exit code alone: review the validator or use an adapter with a known protocol. Stderr keywords are not used to guess intent.",
                                  "Case family/seed are supplied metadata; maximum-size coverage is not inferred.",
                                  "Program files are hashed immediately before execution; undeclared dependencies and concurrent file changes are not frozen.",
                                  "Timeout and output-limit are local observations, not official contest verdicts."],
              "planned_case_ids": [case["id"] for case in data["cases"]], "cases": []})
    case_root = out / "cases"
    case_root.mkdir()
    for case_index, case in enumerate(data["cases"], 1):
        directory = case_root / ("c{:04d}".format(case_index))
        directory.mkdir()
        case_report = {"id": case["id"], "candidates": [], "tested": [], "skipped": []}
        report["cases"].append(case_report)
        for name in ("family", "seed", "expected_validation"):
            if name in case:
                case_report[name] = case[name]
        case_report["input"] = snapshot(source_path(case["input"], cwd, "input"), directory / "input.txt")
        input_path = directory / "input.txt"
        if "validator" in data:
            reject_codes = data["validator"].get("reject_exit_codes", [])
            validation = run_program(data["validator"]["command"], cwd, input_path,
                                     directory / "validator", timeout, output_limit)
            case_report["validator"] = validation
            case_report["validator_protocol"] = {"declared_reject_exit_codes": reject_codes,
                                                  "protocol_verified_by_runner": False}
            case_report["tested"].append("validator")
            if validation["status"] != "completed":
                validity = "validator-error"
            elif validation["exit_code"] == 0:
                validity = "accepted"
            elif validation["exit_code"] in reject_codes:
                validity = "rejected"
            else:
                validity = "validator-error"
        else:
            validity = "unchecked"
            case_report["skipped"].append({"stage": "validator", "reason": "validator-not-provided"})
        case_report["input_validation"] = validity
        if "expected_validation" in case:
            expected_state = "accepted" if case["expected_validation"] == "valid" else "rejected"
            case_report["validation_expectation"] = ("matches" if validity == expected_state else
                                                      "differs" if validity in ("accepted", "rejected") else "unchecked")
        skip_reason = None
        if case.get("expected_validation") == "invalid":
            skip_reason = "invalid-input-probe"
        elif validity == "rejected":
            skip_reason = "input-rejected-by-validator"
        elif validity == "validator-error":
            skip_reason = "validator-execution-failed"
        expected_path = None
        reference_source = None
        if skip_reason:
            reference = {"status": "skipped", "reason": skip_reason}
        elif "expected" in case:
            supplied = snapshot(source_path(case["expected"], cwd, "expected"), directory / "expected.ans")
            expected_path = directory / "expected.ans"
            reference_source = "expected"
            reference = {"status": "available", "source": reference_source, "file": supplied,
                         "trust": "Supplied expected file; runner has not proved its correctness."}
            case_report["tested"].append("expected-file")
        elif "oracle" in data:
            oracle = run_program(data["oracle"]["command"], cwd, input_path,
                                 directory / "oracle", timeout, output_limit)
            case_report["tested"].append("oracle")
            reference = {"status": "available" if succeeded(oracle) else "unavailable",
                         "source": "oracle", "execution": oracle,
                         "trust": "Successful execution is not proof of oracle correctness."}
            if succeeded(oracle):
                expected_path = Path(oracle["stdout"]["path"])
                reference_source = "oracle"
            else:
                reference["reason"] = "oracle-execution-failed"
        else:
            reference = {"status": "unavailable", "reason": "no-expected-file-or-oracle"}
        case_report["reference"] = reference
        for candidate_index, candidate in enumerate(data.get("candidates", []), 1):
            candidate_report = {"id": candidate["id"], "comparison_disagreement_evidence": False}
            case_report["candidates"].append(candidate_report)
            if expected_path is None:
                reason = skip_reason or reference.get("reason", "reference-unavailable")
                candidate_report.update(status="skipped", reason=reason)
                case_report["skipped"].append({"stage": "candidate", "id": candidate["id"], "reason": reason})
                continue
            candidate_dir = directory / ("candidate{:04d}".format(candidate_index))
            execution = run_program(candidate["command"], cwd, input_path, candidate_dir, timeout, output_limit)
            candidate_report["execution"] = execution
            case_report["tested"].append("candidate:" + candidate["id"])
            if not succeeded(execution):
                candidate_report["status"] = execution["status"] if execution["status"] != "completed" else "nonzero-exit"
                continue
            actual_path = execution["stdout"]["path"]
            candidate_report.update(status="unchecked", reason="comparison-configuration-error")
            mode = comparison_mode(data)
            del candidate_report["reason"]
            report["comparison"] = mode
            if mode == "checker":
                checker_argv = data["checker"]["command"] + [str(input_path), str(actual_path), str(expected_path)]
                checked = run_program(checker_argv, cwd, None, candidate_dir / "checker", timeout, output_limit)
                candidate_report["checker"] = checked
                case_report["tested"].append("checker:" + candidate["id"])
                if checked["status"] != "completed" or checked["exit_code"] not in (0, 1, 2):
                    candidate_report["status"] = "checker-error"
                    continue
                equal = checked["exit_code"] == 0
                candidate_report["status"] = "accepted-by-checker" if equal else "rejected-by-checker"
            else:
                equal = compare_outputs(actual_path, expected_path, mode)
                candidate_report["status"] = ("matches-" if equal else "differs-from-") + reference_source
            candidate_report["comparison_disagreement_evidence"] = not equal
            if not equal:
                candidate_report["evidence_qualification"] = "Comparison disagreement; input validation and reference/checker trust must be assessed before treating it as a correctness counterexample."
    report["summary"] = {"case_count": len(report["cases"]),
                         "candidate_status_counts": {}}
    for case in report["cases"]:
        for candidate in case["candidates"]:
            counts = report["summary"]["candidate_status_counts"]
            counts[candidate["status"]] = counts.get(candidate["status"], 0) + 1
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--manifest", required=True, type=Path)
    parser.add_argument("--out", required=True, type=Path)
    args = parser.parse_args()
    try:
        manifest = args.manifest.resolve()
        data = json.loads(manifest.read_text(encoding="utf-8-sig"))
        timeout, output_limit = validate_manifest(data, manifest.parent)
        if os.path.lexists(args.out):
            raise ValueError("out must be a new directory: " + str(args.out))
        out = args.out.resolve()
        # No parents or prior artifacts are overwritten. Validate sources first.
        out.mkdir(parents=False, exist_ok=False)
    except (OSError, ValueError) as exc:
        print("error: " + str(exc), file=sys.stderr)
        return 2
    report = {"version": 1, "cases": []}
    try:
        execute_manifest(data, manifest, out, timeout, output_limit, report)
    except ValueError as exc:
        report.update(configuration_error=str(exc), complete=False)
        code = 2
    except Exception as exc:
        # Retain any executions already captured, even when the runner itself fails.
        report.update({"runner_error": "{}: {}".format(type(exc).__name__, exc),
                       "evidence_directory": str(out), "complete": False,
                       "unstarted_case_ids": [case["id"] for case in data["cases"]
                                              if case["id"] not in {done["id"] for done in report["cases"]}]})
        code = 3
    else:
        report["complete"] = True
        code = 0
    (out / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(str(out / "report.json"))
    return code


if __name__ == "__main__":
    sys.exit(main())
