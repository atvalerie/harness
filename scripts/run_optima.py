#!/usr/bin/env python3
"""Drive the existing Holiday executable through an Artificial Analysis Optima run."""
from __future__ import annotations

import argparse
import io
import json
import os
import pathlib
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import uuid
from typing import Any, Callable
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

DEFAULT_API = "https://artificialanalysis.ai/api/optima/agent"
DEFAULT_MODEL = "gpt-5.6-sol"
DEFAULT_REASONING = "medium"
MAX_FILE_BYTES = 50 * 1024 * 1024
MAX_FILES = 20
ACCEPTED = {".xlsx", ".xlsm", ".xls", ".csv", ".tsv", ".docx", ".pdf", ".txt", ".md", ".json", ".html", ".png", ".jpg", ".jpeg", ".webp", ".pptx"}


class ApiError(RuntimeError):
    def __init__(self, status: int, detail: str):
        super().__init__(f"Optima API returned HTTP {status}: {detail}")
        self.status = status


def api_json(url: str, token: str, method: str = "GET", body: bytes | None = None) -> Any:
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    if body is not None:
        headers["Content-Type"] = "application/json"
    request = Request(url, data=body, method=method, headers=headers)
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except HTTPError as error:
        raise ApiError(error.code, error.read(4096).decode("utf-8", "replace")) from error
    except URLError as error:
        raise RuntimeError(f"Optima request failed: {error.reason}") from error


def api_download(url: str, token: str) -> bytes:
    request = Request(url, headers={"Authorization": f"Bearer {token}"})
    try:
        with urlopen(request, timeout=120) as response:
            return response.read()
    except HTTPError as error:
        raise ApiError(error.code, error.read(4096).decode("utf-8", "replace")) from error
    except URLError as error:
        raise RuntimeError(f"Optima document download failed: {error.reason}") from error


def retry_rate_limited(call: Callable[[], Any]) -> Any:
    for attempt in range(6):
        try:
            return call()
        except ApiError as error:
            if error.status != 429 or attempt == 5:
                raise
            time.sleep(min(30, 2**attempt))


def extract_tar_gz(raw: bytes, destination: pathlib.Path) -> None:
    root = destination.resolve()
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:gz") as archive:
        for member in archive.getmembers():
            if member.issym() or member.islnk():
                raise RuntimeError(f"reference archive contains a link: {member.name}")
            target = (destination / member.name).resolve()
            if target != root and root not in target.parents:
                raise RuntimeError(f"reference archive contains unsafe path: {member.name}")
        archive.extractall(destination)


def snapshot(root: pathlib.Path) -> dict[str, tuple[int, int]]:
    result = {}
    for path in root.rglob("*"):
        if path.is_file() and not path.is_symlink():
            stat = path.stat()
            result[str(path.relative_to(root))] = (stat.st_size, stat.st_mtime_ns)
    return result


def deliverables(root: pathlib.Path, before: dict[str, tuple[int, int]]) -> list[pathlib.Path]:
    found = []
    for path in root.rglob("*"):
        if not path.is_file() or path.is_symlink() or any(part.startswith(".") for part in path.relative_to(root).parts):
            continue
        if path.suffix.lower() not in ACCEPTED:
            continue
        stat = path.stat()
        relative = str(path.relative_to(root))
        if before.get(relative) == (stat.st_size, stat.st_mtime_ns):
            continue
        if stat.st_size > MAX_FILE_BYTES:
            raise RuntimeError(f"deliverable exceeds 50MB: {relative}")
        found.append(path)
    if len(found) > MAX_FILES:
        raise RuntimeError(f"Holiday produced {len(found)} deliverables; maximum is {MAX_FILES}")
    return sorted(found)


def multipart(metadata: dict[str, Any], files: list[pathlib.Path]) -> tuple[bytes, str]:
    boundary = "----holiday-optima-" + uuid.uuid4().hex
    body = bytearray()

    def add_part(name: str, value: bytes, filename: str | None = None) -> None:
        body.extend(f"--{boundary}\r\n".encode())
        disposition = f'form-data; name="{name}"'
        if filename:
            disposition += f'; filename="{filename}"'
        body.extend(f"Content-Disposition: {disposition}\r\n".encode())
        if filename:
            body.extend(b"Content-Type: application/octet-stream\r\n")
        body.extend(b"\r\n")
        body.extend(value)
        body.extend(b"\r\n")

    add_part("metadata", json.dumps(metadata, ensure_ascii=False).encode())
    for path in files:
        add_part("files", path.read_bytes(), path.name)
    body.extend(f"--{boundary}--\r\n".encode())
    return bytes(body), f"multipart/form-data; boundary={boundary}"


def submit(base: str, task_id: str, token: str, metadata: dict[str, Any], files: list[pathlib.Path]) -> Any:
    body, content_type = multipart(metadata, files)
    request = Request(
        f"{base}/tasks/{task_id}/submission",
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {token}", "Accept": "application/json", "Content-Type": content_type},
    )
    try:
        with urlopen(request, timeout=120) as response:
            raw = response.read()
            return json.loads(raw) if raw else None
    except HTTPError as error:
        raise ApiError(error.code, error.read(4096).decode("utf-8", "replace")) from error
    except URLError as error:
        raise RuntimeError(f"Optima submission failed: {error.reason}") from error


def holiday_config(model: str, reasoning: str, template: pathlib.Path | None) -> dict[str, Any]:
    config = json.loads(template.read_text(encoding="utf-8")) if template else {}
    config.update({"provider": "codex", "model": model, "thinking_budget": 8192, "temperature": 0.7, "permissions_configured": True})
    config["providers"] = {**config.get("providers", {}), "codex": {**config.get("providers", {}).get("codex", {}), "kind": "codex", "protocol": "responses", "model": model, "fallback_models": []}}
    config["model_profiles"] = {**config.get("model_profiles", {}), f"codex:{model}": {"reasoning_enabled": True, "reasoning_effort": reasoning, "thinking_budget": 8192}}
    config["tool_permissions"] = {name: "allow" for name in ("read_only", "workspace_write", "destructive", "host_execution", "external_side_effect", "agent_control", "session_state")}
    return config


def run_holiday(executable: pathlib.Path, task: dict[str, Any], workdir: pathlib.Path, model: str, reasoning: str, template: pathlib.Path | None) -> tuple[str, list[dict[str, Any]], dict[str, int], str | None]:
    parts = []
    if task.get("system_prompt"):
        parts.append(f"Additional system instructions:\n{task['system_prompt']}")
    parts.append(f"Task:\n{task.get('prompt', '')}")
    if task.get("expected_deliverables"):
        parts.append(f"Expected deliverables:\n{task['expected_deliverables']}")
    if task.get("reference_filenames"):
        parts.append("Reference files are present in the working directory: " + ", ".join(task["reference_filenames"]))
    prompt = "\n\n".join(parts)
    config_path = workdir / ".holiday-optima-config.json"
    config_path.write_text(json.dumps(holiday_config(model, reasoning, template)), encoding="utf-8")
    env = os.environ.copy()
    env["HOLIDAY_CONFIG"] = str(config_path)
    command = [str(executable), "-p", prompt, "--format", "jsonl", "--tools", "auto", "--provider", "codex", "--model", model, "--config", str(config_path)]
    try:
        try:
            result = subprocess.run(command, cwd=workdir, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8", errors="replace", timeout=1800, check=False)
        except subprocess.TimeoutExpired:
            return "", [], {"input_tokens": 0, "answer_tokens": 0, "reasoning_tokens": 0}, "Holiday exceeded the 30-minute task limit."
    finally:
        config_path.unlink(missing_ok=True)

    history = []
    answer = ""
    usage = {"input_tokens": 0, "answer_tokens": 0, "reasoning_tokens": 0}
    error = None
    for line in result.stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(event, dict):
            continue
        history.append(event)
        data = event.get("data") or {}
        if event.get("event") == "response_final":
            answer = str(data.get("content", ""))
        elif event.get("event") == "usage":
            details = data.get("details") or {}
            usage["input_tokens"] += int(details.get("input_tokens", data.get("prompt_tokens", 0)) or 0)
            usage["answer_tokens"] += int(details.get("output_tokens", data.get("candidates_tokens", 0)) or 0)
            usage["reasoning_tokens"] += int(details.get("reasoning_tokens", 0) or 0)
        elif event.get("event") == "error":
            error = str(data.get("message", "Holiday reported an error."))
    if result.returncode != 0 and not error:
        error = f"Holiday exited with status {result.returncode}."
    return answer, history, usage, error


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--token-env", default="OPTIMA_TOKEN")
    parser.add_argument("--base-url", default=DEFAULT_API)
    parser.add_argument("--holiday", type=pathlib.Path, default=pathlib.Path("target/release/holiday.exe"))
    parser.add_argument("--config-template", type=pathlib.Path)
    parser.add_argument("--work-root", type=pathlib.Path)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    parser.add_argument("--reasoning-level", default=DEFAULT_REASONING)
    parser.add_argument("--keep-work", action="store_true")
    args = parser.parse_args()
    token = os.environ.get(args.token_env)
    if not token:
        print(f"Missing bearer token in environment variable {args.token_env}.", file=sys.stderr)
        return 2
    executable = args.holiday.expanduser().resolve()
    if not executable.is_file():
        print(f"Holiday executable not found: {executable}", file=sys.stderr)
        return 2
    template = args.config_template.expanduser().resolve() if args.config_template else None
    if template and not template.is_file():
        print(f"Config template not found: {template}", file=sys.stderr)
        return 2
    owned_root = args.work_root is None
    work_root = args.work_root.expanduser().resolve() if args.work_root else pathlib.Path(tempfile.mkdtemp(prefix="holiday-optima-"))
    try:
        run = retry_rate_limited(lambda: api_json(f"{args.base_url}/run", token))
        tasks = run.get("tasks", []) if isinstance(run, dict) else []
        eval_style = run.get("eval_style") if isinstance(run, dict) else None
        model = str(run.get("model") or args.model) if isinstance(run, dict) else args.model
        reasoning = str(run.get("reasoning_level") or args.reasoning_level) if isinstance(run, dict) else args.reasoning_level
        print(f"Loaded {len(tasks)} task(s) (eval_style={eval_style}, model={model}, reasoning={reasoning}).")
        work_root.mkdir(parents=True, exist_ok=True)
        for task in tasks:
            if task.get("submitted") is True:
                continue
            task_id = str(task["id_aa"])
            task_root = work_root / task_id
            if task_root.exists():
                shutil.rmtree(task_root)
            task_root.mkdir(parents=True)
            try:
                if task.get("has_documents"):
                    archive = retry_rate_limited(lambda: api_download(f"{args.base_url}/tasks/{task_id}/documents", token))
                    extract_tar_gz(archive, task_root)
                before = snapshot(task_root)
                started = time.monotonic()
                answer, history, usage, error = run_holiday(executable, task, task_root, model, reasoning, template)
                duration_ms = int((time.monotonic() - started) * 1000)
                files = deliverables(task_root, before) if not error else []
                outcome = "max_turns" if error and "limit" in error.lower() else ("abandoned" if error else "submitted")
                metadata = {"finish_summary": error or (f"Holiday completed the task and produced {len(files)} deliverable file(s)." if files else "Holiday completed the task and returned a text answer."), "answer": answer if eval_style in {"qa", "document_input"} else "", "task_outcome": outcome, "num_turns": sum(1 for event in history if event.get("event") == "run_started"), "total_duration_ms": duration_ms, "input_tokens": usage["input_tokens"], "answer_tokens": usage["answer_tokens"], "reasoning_tokens": usage["reasoning_tokens"], "message_history": history}
                retry_rate_limited(lambda: submit(args.base_url, task_id, token, metadata, files))
                print(f"Task {task_id}: {outcome} ({len(files)} file(s)).")
            finally:
                if not args.keep_work:
                    shutil.rmtree(task_root, ignore_errors=True)
        retry_rate_limited(lambda: api_json(f"{args.base_url}/complete", token, "POST", b"{}"))
        print("Optima run completed.")
        return 0
    except ApiError as error:
        if error.status in {401, 409, 413}:
            print(f"{error}. Stop without retrying; obtain a fresh token or inspect run state.", file=sys.stderr)
        else:
            print(str(error), file=sys.stderr)
        return 1
    except Exception as error:
        print(f"Adapter failed: {error}", file=sys.stderr)
        return 1
    finally:
        if owned_root:
            shutil.rmtree(work_root, ignore_errors=True)


if __name__ == "__main__":
    raise SystemExit(main())