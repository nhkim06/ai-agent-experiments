
import subprocess
import json
import time
import shutil
from pathlib import Path
from datetime import datetime

ROOT = Path(__file__).resolve().parent


def run_cli(command, prompt):
    executable = shutil.which(command[0])

    if executable is None:
        raise RuntimeError(f"{command[0]} CLI를 찾을 수 없습니다.")

    start = time.perf_counter()

    process = subprocess.run(
        [executable, *command[1:]],
        input=prompt,
        capture_output=True,
        encoding="utf-8",
        cwd=ROOT
    )

    elapsed = time.perf_counter() - start

    if process.returncode != 0:
        raise RuntimeError(process.stderr or process.stdout)

    return process.stdout, elapsed


def run_claude(prompt):
    output, elapsed = run_cli(
        ["claude", "-p", "--output-format", "json"],
        prompt
    )

    data = json.loads(output)

    return {
        "agent": "claude",
        "elapsed_seconds": round(elapsed, 2),
        "usage": data.get("usage"),
        "result": data.get("result")
    }


def run_codex(prompt):
    output, elapsed = run_cli(
        ["codex", "exec", "--json", "-"],
        prompt
    )

    usage = {}
    messages = []

    for line in output.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            continue

        if event.get("type") == "turn.completed":
            for key, value in event.get("usage", {}).items():
                if isinstance(value, int):
                    usage[key] = usage.get(key, 0) + value

        if event.get("type") == "item.completed":
            item = event.get("item", {})

            if item.get("type") == "agent_message":
                messages.append(item.get("text", ""))

    return {
        "agent": "codex",
        "elapsed_seconds": round(elapsed, 2),
        "usage": usage or None,
        "result": "\n".join(messages)
    }


def save_usage(result):
    result["timestamp"] = datetime.now().isoformat()

    with open(ROOT / "usage.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(result, ensure_ascii=False) + "\n")

    print(json.dumps(result, indent=2, ensure_ascii=False))


if __name__ == "__main__":
    prompt = "Java로 두 정수를 더하는 함수를 작성해줘. 파일은 수정하지 마."

    print("Claude 실행 중...")
    code_result = run_claude(prompt)
    save_usage(code_result)

    review_prompt = f"""
    다음 Java 코드의 정확성과 잠재적인 문제를 검토해줘.
    파일은 수정하지 말고 검토 결과만 반환해.

    {code_result['result']}
    """

    print("Codex 실행 중...")
    review_result = run_codex(review_prompt)
    save_usage(review_result)

    print("실행 및 기록 완료")
