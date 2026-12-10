
import argparse
import json
import re
import shutil
import subprocess
import time
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4


# ==========================================
# 1. 토큰 계산 유틸리티
# ==========================================

def count(data, key):
    value = data.get(key)

    if type(value) is int and value >= 0:
        return value

    return None


def add(*values):
    if all(v is not None for v in values):
        return sum(values)

    return None


# ==========================================
# 2. Claude / Codex 토큰 사용량 추출
# ==========================================

def normalize(agent, raw):

    result = {
        "model": None,
        "models_used": [],
        "input_tokens": None,
        "output_tokens": None,
        "uncached_input_tokens": None,
        "cached_input_tokens": None,
        "cache_creation_input_tokens": None,
        "total_tokens": None,
        "reasoning_output_tokens": None,
        "estimated_cost_usd": None,
        "usage_status": "missing",
        "usage_scope": None,
        "session_id": None,
        "agent_error": None
    }

    # Claude Code JSON 파싱
    if agent == "claude":

        data = json.loads(raw)

        if not isinstance(data, dict) or data.get("type") != "result":
            raise ValueError("Invalid Claude result")

        result["session_id"] = data.get("session_id")
        result["agent_error"] = data.get("is_error")
        result["estimated_cost_usd"] = data.get("total_cost_usd")

        model_usage = (
            data.get("modelUsage")
            or data.get("model_usage")
        )

        if isinstance(model_usage, dict) and model_usage:

            result["models_used"] = list(model_usage)
            result["model_usage"] = model_usage

            if len(model_usage) == 1:
                result["model"] = next(iter(model_usage))

            values = [
                add(*(
                    count(v, key)
                    for v in model_usage.values()
                ))
                for key in (
                    "inputTokens",
                    "cacheReadInputTokens",
                    "cacheCreationInputTokens",
                    "outputTokens"
                )
            ]

            result["usage_scope"] = "claude_modelUsage_all_models"

        else:

            usage = data.get("usage") or {}

            values = [
                count(usage, key)
                for key in (
                    "input_tokens",
                    "cache_read_input_tokens",
                    "cache_creation_input_tokens",
                    "output_tokens"
                )
            ]

            result["usage_scope"] = "claude_usage_main_loop_only"

        fresh, cached, created, output = values

        result.update({
            "fresh_input_tokens": fresh,
            "input_tokens": add(fresh, cached, created),
            "uncached_input_tokens": add(fresh, created),
            "cached_input_tokens": cached,
            "cache_creation_input_tokens": created,
            "output_tokens": output
        })

        if data.get("is_error") and not any(values):
            for key in (
                "fresh_input_tokens",
                "input_tokens",
                "uncached_input_tokens",
                "cached_input_tokens",
                "cache_creation_input_tokens",
                "output_tokens",
                "estimated_cost_usd"
            ):
                result[key] = None

    # Codex JSONL 파싱
    else:

        events = [
            json.loads(line)
            for line in raw.splitlines()
            if line.strip()
        ]

        result["session_id"] = next(
            (
                e.get("thread_id")
                for e in events
                if e.get("type") == "thread.started"
            ),
            None
        )

        turns = [
            e for e in events
            if e.get("type") == "turn.completed"
        ]

        result["agent_error"] = any(
            e.get("type") in ("turn.failed", "error")
            for e in events
        )

        result["usage_scope"] = "codex_single_completed_turn"

        if len(turns) != 1:

            result["usage_status"] = (
                "missing"
                if not turns
                else "ambiguous_multiple_turns"
            )

            return result

        usage = turns[0].get("usage") or {}

        total_input = count(usage, "input_tokens")
        cached = count(usage, "cached_input_tokens")

        result.update({
            "input_tokens": total_input,
            "cached_input_tokens": cached,
            "cache_creation_input_tokens": count(
                usage, "cache_write_input_tokens"
            ),
            "output_tokens": count(
                usage, "output_tokens"
            ),
            "reasoning_output_tokens": count(
                usage, "reasoning_output_tokens"
            )
        })

        if (
            total_input is not None
            and cached is not None
            and cached <= total_input
        ):
            result["uncached_input_tokens"] = (
                total_input - cached
            )

    result["total_tokens"] = add(
        result["input_tokens"],
        result["output_tokens"]
    )

    if result["total_tokens"] is not None:

        result["usage_status"] = (
            "partial_or_failed"
            if result["agent_error"]
            else "reported"
        )

    return result


# ==========================================
# 3. 실행 옵션 설정
# ==========================================

def main():

    parser = argparse.ArgumentParser(
        description="Claude / Codex Experiment Runner"
    )

    parser.add_argument(
        "agent",
        choices=["claude", "codex"]
    )

    parser.add_argument(
        "--experiment",
        required=True,
        choices=["A", "B", "C"]
    )

    parser.add_argument(
        "--run-id",
        required=True,
        type=int
    )

    parser.add_argument(
        "--scenario",
        required=True
    )

    parser.add_argument(
        "--cwd",
        required=True,
        type=Path
    )

    parser.add_argument(
        "--prompt",
        required=True,
        type=Path
    )

    parser.add_argument("--model")

    parser.add_argument(
        "--phase",
        choices=[
            "implementation",
            "verification",
            "revision"
        ]
    )

    parser.add_argument(
        "--logs",
        type=Path,
        default=Path(__file__).resolve().parent / "logs"
    )

    parser.add_argument(
        "--sandbox",
        choices=["read-only", "workspace-write"],
        default="read-only"
    )

    parser.add_argument(
        "--permission-mode",
        choices=[
            "default",
            "acceptEdits",
            "plan",
            "dontAsk"
        ],
        default="acceptEdits"
    )

    args = parser.parse_args()

    if not re.fullmatch(r"[A-Za-z0-9_-]+", args.scenario):
        parser.error("Invalid scenario name")

    if args.model and not re.fullmatch(
        r"[A-Za-z0-9_.:\-]+", args.model
    ):
        parser.error("Invalid model name")

    cwd = args.cwd.resolve(strict=True)
    prompt = args.prompt.read_text(encoding="utf-8-sig")
    logs = args.logs.resolve()

    if not prompt.strip():
        parser.error("Prompt file is empty")

    if logs == cwd or cwd in logs.parents:
        parser.error("Store logs outside the target repository")

    phase = args.phase or (
        "implementation"
        if args.agent == "claude"
        else "verification"
    )


    # ==========================================
    # 4. 로그 저장 경로 생성
    # ==========================================

    invocation_id = uuid4().hex

    folder = (
        logs
        / "raw_logs"
        / (
            f"{args.experiment}_"
            f"{args.run_id}_"
            f"{args.scenario}_"
            f"{args.agent}_"
            f"{invocation_id}"
        )
    )

    folder.mkdir(parents=True)

    (folder / "prompt.txt").write_text(
        prompt,
        encoding="utf-8"
    )


    # ==========================================
    # 5. CLI 명령어 생성
    # ==========================================

    executable = shutil.which(args.agent)

    if args.agent == "claude":

        command = [
            executable or "claude",
            "-p",
            "--output-format",
            "json",
            "--permission-mode",
            args.permission_mode
        ]

    else:

        command = [
            executable or "codex",
            "exec",
            "--json",
            "--sandbox",
            args.sandbox
        ]

    if args.model:
        command += ["--model", args.model]

    if args.agent == "codex":
        command += ["-"]


    # CLI 버전 확인
    cli_version = None

    if executable:

        try:

            version = subprocess.run(
                [executable, "--version"],
                capture_output=True,
                timeout=10,
                check=True
            )

            cli_version = version.stdout.decode(
                "utf-8",
                errors="replace"
            ).strip()

        except (OSError, subprocess.SubprocessError):
            pass


    # ==========================================
    # 6. 실행 메타데이터
    # ==========================================

    stdout_path = folder / (
        "stdout.json"
        if args.agent == "claude"
        else "stdout.jsonl"
    )

    stderr_path = folder / "stderr.log"

    record = {
        "experiment": args.experiment,
        "run_id": args.run_id,
        "scenario": args.scenario,
        "invocation_id": invocation_id,
        "agent": args.agent,
        "requested_model": args.model,
        "phase": phase,
        "cli_version": cli_version,
        "cwd": str(cwd),
        "command": command,
        "started_at": datetime.now(timezone.utc).isoformat(),
        "raw_log": str(stdout_path),
        "stderr_log": str(stderr_path),
        "exit_code": None,
        "execution_error": None
    }

    (folder / "invocation.json").write_text(
        json.dumps(record, ensure_ascii=False, indent=2),
        encoding="utf-8"
    )


    # ==========================================
    # 7. AI Agent 실행 및 시간 측정
    # ==========================================

    print(f"Experiment: {args.experiment}")
    print(f"Scenario: {args.scenario}")
    print(f"Agent: {args.agent}")
    print(f"Phase: {phase}")
    print("Agent running...")

    start = time.perf_counter()

    with (
        stdout_path.open("wb") as stdout,
        stderr_path.open("wb") as stderr
    ):

        try:

            if not executable:
                raise FileNotFoundError(
                    f"{args.agent} not found on PATH"
                )

            process = subprocess.run(
                command,
                cwd=cwd,
                input=prompt.encode("utf-8"),
                stdout=stdout,
                stderr=stderr
            )

            record["exit_code"] = process.returncode

        except (OSError, KeyboardInterrupt) as error:

            record["execution_error"] = (
                str(error) or type(error).__name__
            )

    record["duration_ms"] = round(
        (time.perf_counter() - start) * 1000
    )


    # ==========================================
    # 8. 토큰 사용량 정규화
    # ==========================================

    try:

        raw = stdout_path.read_text(
            encoding="utf-8-sig"
        )

        record.update(
            normalize(args.agent, raw)
        )

    except (ValueError, TypeError, AttributeError) as error:

        record.update(normalize("codex", ""))

        record["usage_scope"] = None
        record["agent_error"] = None
        record["parse_error"] = str(error)

    if (
        record["exit_code"] != 0
        or record["execution_error"]
    ) and record["usage_status"] == "reported":

        record["usage_status"] = "partial_or_failed"


    # ==========================================
    # 9. 측정 결과 저장
    # ==========================================

    (folder / "metrics.json").write_text(
        json.dumps(
            record,
            ensure_ascii=False,
            indent=2
        ),
        encoding="utf-8"
    )

    with (logs / "metrics.jsonl").open(
        "a",
        encoding="utf-8"
    ) as file:

        file.write(
            json.dumps(
                record,
                ensure_ascii=False
            ) + "\n"
        )

    print("\n===== Experiment Result =====")

    print(
        json.dumps(
            record,
            ensure_ascii=False,
            indent=2
        )
    )

    return 0 if (
        record["exit_code"] == 0
        and not record["agent_error"]
        and record["usage_status"] == "reported"
    ) else 1


if __name__ == "__main__":
    raise SystemExit(main())
