"""
ops-agent 진단 정확도 eval

사용법 (ops-agent 루트에서, docker compose up -d 상태로):
    uv run python -m eval.run_eval --runs 5

시나리오마다 장애를 주입하고 → 같은 질문을 던지고 → 답변의 "장애 유형"이 정답인지 채점한다.
정답률과 함께 툴 호출 수, 소요 시간, 토큰 사용량을 기록해 eval/results/에 JSON으로 남긴다.
"""
import argparse
import fcntl
import json
import os
import re
import sys
import threading
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path

import httpx
import yaml

import agent.loop as loop

API_URL = "http://localhost:8000"
EVAL_DIR = Path(__file__).parent
LOCK_PATH = EVAL_DIR / ".eval.lock"
LABEL_RE = re.compile(r"장애\s*유형\s*\**\s*[:：]\s*\**\s*([a-z_]+)")  # **굵게** 표시가 섞여도 잡기


# --- 토큰 사용량 집계: loop.py를 건드리지 않고 client 호출만 감싼다 ---
usage = {"input_tokens": 0, "output_tokens": 0, "api_calls": 0}
_original_create = loop.client.messages.create

def _counting_create(*args, **kwargs):
    response = _original_create(*args, **kwargs)
    usage["input_tokens"] += response.usage.input_tokens
    usage["output_tokens"] += response.usage.output_tokens
    usage["api_calls"] += 1
    return response

loop.client.messages.create = _counting_create


# --- 장애 주입 ---
def _call(path: str, params: dict | None = None):
    try:
        httpx.get(API_URL + path, params=params or {}, timeout=30)
    except httpx.HTTPError:
        pass  # 에러 주입은 500이 정상이라 무시


def start_inject(inject: dict | None) -> threading.Event:
    """장애를 주입하고, loop 모드면 멈출 때 쓸 Event를 돌려준다."""
    stop = threading.Event()
    if not inject:
        return stop

    path, params = inject["path"], inject.get("params")
    if inject["mode"] == "once":
        for _ in range(inject.get("repeat", 1)):
            _call(path, params)
    elif inject["mode"] == "loop":
        interval = inject.get("interval", 0)

        def worker():
            while not stop.is_set():
                _call(path, params)
                stop.wait(interval)

        threading.Thread(target=worker, daemon=True).start()
    return stop


# --- 동시 실행 방지 ---
# eval 두 개가 같은 api-server에 동시에 장애를 주입하면 서로의 장애를 보고 오답을 내서 결과가 오염된다.
# flock은 프로세스가 죽으면 OS가 자동으로 풀어주므로, 비정상 종료 후 잠금 파일이 남아도 다음 실행이 막히지 않는다.
def acquire_lock():
    lock_file = open(LOCK_PATH, "w")
    try:
        fcntl.flock(lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        sys.exit("다른 eval이 이미 실행 중입니다. 동시에 돌리면 장애 주입이 섞여 결과가 오염되니, 끝난 뒤 다시 실행하세요.")
    lock_file.write(str(os.getpid()))
    lock_file.flush()
    return lock_file  # 참조를 들고 있어야 잠금이 유지된다


# --- 채점용 파싱 ---
def parse_label(answer: str) -> str:
    m = LABEL_RE.search(answer)
    return m.group(1) if m else "parse_error"


def tool_calls_in(messages: list) -> list[str]:
    names = []
    for msg in messages:
        if msg["role"] != "assistant" or isinstance(msg["content"], str):
            continue
        for block in msg["content"]:
            if getattr(block, "type", None) == "tool_use":
                names.append(block.name)
    return names


# --- 한 번 실행 ---
def run_once(scenario: dict, question: str, warmup: int) -> dict:
    stop = start_inject(scenario.get("inject"))
    time.sleep(warmup)

    before = dict(usage)
    messages = [{"role": "user", "content": question}]
    started = time.time()
    try:
        answer = loop.chat(messages)
    finally:
        stop.set()
        if scenario.get("cleanup"):
            _call(scenario["cleanup"]["path"])
    elapsed = time.time() - started

    tools = tool_calls_in(messages)
    predicted = parse_label(answer)
    return {
        "scenario": scenario["name"],
        "expected": scenario["expected"],
        "predicted": predicted,
        "correct": predicted == scenario["expected"],
        "tool_calls": len(tools),
        "tools": tools,
        "seconds": round(elapsed, 1),
        "input_tokens": usage["input_tokens"] - before["input_tokens"],
        "output_tokens": usage["output_tokens"] - before["output_tokens"],
        "answer": answer,
    }


def summarize(results: list[dict]) -> dict:
    by = defaultdict(list)
    for r in results:
        by[r["scenario"]].append(r)

    def stats(rs):
        n = len(rs)
        return {
            "runs": n,
            "accuracy": round(sum(r["correct"] for r in rs) / n, 3),
            "avg_tool_calls": round(sum(r["tool_calls"] for r in rs) / n, 1),
            "avg_seconds": round(sum(r["seconds"] for r in rs) / n, 1),
            "avg_tokens": round(sum(r["input_tokens"] + r["output_tokens"] for r in rs) / n),
            "predicted": dict(Counter(r["predicted"] for r in rs)),
        }

    summary = {name: stats(rs) for name, rs in by.items()}
    summary["overall"] = stats(results)
    return summary


def print_summary(summary: dict):
    print("\n" + "=" * 78)
    print(f"{'scenario':<13}{'runs':>5}{'acc':>8}{'tools':>8}{'sec':>8}{'tokens':>9}   predicted")
    print("-" * 78)
    for name, s in summary.items():
        print(f"{name:<13}{s['runs']:>5}{s['accuracy']:>8.0%}{s['avg_tool_calls']:>8}"
              f"{s['avg_seconds']:>8}{s['avg_tokens']:>9}   {s['predicted']}")
    print("=" * 78)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--runs", type=int, default=5, help="시나리오당 반복 횟수")
    parser.add_argument("--only", nargs="*", help="특정 시나리오만 실행 (예: --only cpu_spike)")
    parser.add_argument("--cooldown", type=int, help="시나리오 사이 대기(초), yaml 값 덮어쓰기")
    args = parser.parse_args()

    lock = acquire_lock()  # noqa: F841 — 프로세스가 끝날 때까지 잠금 유지

    config = yaml.safe_load((EVAL_DIR / "scenarios.yaml").read_text(encoding="utf-8"))
    scenarios = [s for s in config["scenarios"] if not args.only or s["name"] in args.only]
    cooldown = args.cooldown if args.cooldown is not None else config["cooldown_seconds"]

    httpx.get(API_URL + "/health", timeout=5).raise_for_status()  # demo-api가 떠 있는지 먼저 확인

    results = []
    total = args.runs * len(scenarios)
    # 같은 시나리오를 연달아 돌리지 않고 라운드마다 섞어서 돌린다 (앞 시나리오 영향 줄이기)
    for round_no in range(1, args.runs + 1):
        for s in scenarios:
            print(f"\n[{len(results) + 1}/{total}] round {round_no} · {s['name']}")
            r = run_once(s, config["question"], config["warmup_seconds"])
            results.append(r)
            mark = "✅" if r["correct"] else "❌"
            print(f"  {mark} expected={r['expected']} predicted={r['predicted']} "
                  f"tools={r['tool_calls']} {r['seconds']}s")
            if len(results) < total:
                time.sleep(cooldown)

    summary = summarize(results)
    print_summary(summary)

    out_dir = EVAL_DIR / "results"
    out_dir.mkdir(exist_ok=True)
    out = out_dir / f"{datetime.now():%Y%m%d_%H%M%S}.json"
    out.write_text(json.dumps({"summary": summary, "results": results},
                              ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"결과 저장: {out}")


if __name__ == "__main__":
    main()
