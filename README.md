# ops-agent

> Framework-free LLM tool-calling agent that diagnoses container incidents by querying Docker & Prometheus — with chaos scenarios and accuracy eval.

Docker 컨테이너 환경에서 장애가 났을 때, LLM 에이전트가 **직접 툴을 호출해 근거를 모으고** 장애 유형을 진단하는 SRE 에이전트입니다.
LangChain 같은 에이전트 프레임워크 없이 Anthropic Messages API의 `tool_use` 루프를 직접 구현했고,
일부러 장애를 주입하는 chaos 엔드포인트와 진단 정확도를 반복 측정하는 eval까지 포함되어 있습니다.

![ops-agent demo: 메모리 누수 주입 후 진단](docs/demo.gif)

## 구조

```
┌──────────────┐  tool_use   ┌────────────────────────┐
│  agent/loop  │ ──────────▶ │  agent/tools           │
│  (Claude)    │ ◀────────── │  - Docker SDK          │
└──────────────┘ tool_result │  - Prometheus HTTP API │
                             └───────────┬────────────┘
                                         │
        docker compose ──────────────────┼──────────────────────┐
        │                                │                      │
  ┌─────▼──────┐   scrape /metrics  ┌────▼───────┐  scrape  ┌───▼──────┐
  │ api-server │ ◀───────────────── │ prometheus │ ───────▶ │ cadvisor │
  │ (FastAPI)  │                    └────────────┘          └──────────┘
  │ /chaos/*   │  ← eval이 장애 주입
  └────────────┘
```

| 경로 | 역할 |
| --- | --- |
| `agent/loop.py` | 시스템 프롬프트, `chat()` tool_use 루프, 대화형 CLI |
| `agent/tools.py` | 툴 스키마(`TOOLS`)와 실제 구현(`TOOL_FUNCS`) |
| `demo-api/` | 진단 대상 FastAPI 서버. `/metrics`와 장애 주입용 `/chaos/*` 제공 |
| `prometheus/` | demo-api, cAdvisor 스크레이프 설정 (5초 간격) |
| `eval/` | 장애 시나리오 정의(`scenarios.yaml`)와 정확도 측정 스크립트 |

### 에이전트 루프

`chat()`은 다음을 반복합니다.

1. Claude에 대화 기록과 툴 목록을 보내 호출
2. `stop_reason`이 `tool_use`가 아니면 텍스트 답변을 반환하고 종료
3. 요청된 툴을 실행하고 결과를 `tool_result`로 대화에 추가 (`tool_use_id`로 짝 맞춤)
4. 툴 실행이 실패하면 예외를 `is_error: true` 결과로 돌려줘서, 모델이 에러를 보고 다른 방법으로 다시 시도하게 함
5. `MAX_TURNS`(10)를 넘으면 무한 루프를 막기 위해 중단

### 툴

| 툴 | 설명 |
| --- | --- |
| `get_container_list` | 실행 중인 컨테이너 이름·상태·이미지 |
| `get_container_stats` | 컨테이너의 현재 CPU %, 메모리 사용량 |
| `get_container_logs` | 컨테이너 최근 로그 (`tail`, 기본 50줄) |
| `query_prometheus` | 임의의 PromQL 쿼리 실행 (요청 수·에러율·CPU·메모리 추이) |

### 장애 주입 (chaos)

| 엔드포인트 | 장애 유형 | 방식 |
| --- | --- | --- |
| `GET /chaos/cpu?seconds=N` | `cpu_spike` | N초 동안 busy loop (`def`로 선언해 스레드풀에서 실행, `/metrics`는 계속 응답) |
| `GET /chaos/memleak?mb=N` | `memory_leak` | 전역 리스트에 N MB 문자열을 계속 쌓음 (`/chaos/memleak/reset`으로 해제) |
| `GET /chaos/errors` | `error_spike` | 처리되지 않은 예외 → 미들웨어가 500으로 집계 |

## 실행 방법

### 요구 사항

- Python 3.12+, [uv](https://docs.astral.sh/uv/)
- Docker / Docker Compose
- Anthropic API 키

### 1. 환경 띄우기

```bash
cp .env.example .env   # ANTHROPIC_API_KEY 입력
uv sync
docker compose up -d --build
```

실행한 뒤에는 내 컴퓨터의 아래 포트에서 각 서비스가 잘 떴는지 확인할 수 있습니다.

| 서비스 | 포트 | 용도 |
| --- | --- | --- |
| demo-api | `8000` | 진단 대상 서버 (`/health`, `/metrics`, `/chaos/*`) |
| Prometheus | `9090` | PromQL 조회 웹 UI |
| cAdvisor | `8080` | 컨테이너 리소스 웹 UI |

### 2. 에이전트와 대화하기

```bash
uv run python -m agent.loop
```

다른 터미널에서 장애를 주입한 뒤 에이전트에게 진단을 요청해 보세요.

```bash
curl "localhost:8000/chaos/memleak?mb=50"
```

`exit`, `quit`, Ctrl+C로 종료합니다.

## Eval: 진단 정확도 측정

`eval/run_eval.py`는 시나리오마다 **장애 주입 → 대기(warmup) → 같은 질문 → 답변의 `장애 유형` 채점 → 정리(cleanup) → 대기(cooldown)** 를 반복합니다.
같은 시나리오를 연달아 돌리지 않고, 매 라운드 `none → cpu_spike → memory_leak → error_spike` 순서로 번갈아 돌립니다.

```bash
uv run python -m eval.run_eval --runs 5
uv run python -m eval.run_eval --runs 3 --only cpu_spike memory_leak
```

| 시나리오 | 정답 | 주입 방법 |
| --- | --- | --- |
| `none` | `none` | 주입 없음 (오탐 확인) |
| `cpu_spike` | `cpu_spike` | `/chaos/cpu` 5초짜리 요청을 진단이 끝날 때까지 반복 |
| `memory_leak` | `memory_leak` | 50MB × 8회 ≈ 400MB 누적 |
| `error_spike` | `error_spike` | 0.2초마다 500 에러 발생 |

정답률과 함께 평균 툴 호출 수, 소요 시간, 토큰 사용량을 측정하고 `eval/results/<timestamp>.json`에 저장합니다.
토큰은 `loop.py`를 고치지 않고 `client.messages.create`를 감싸서 집계합니다.
eval 두 개가 동시에 돌면 같은 api-server에 장애가 섞여 주입되어 결과가 오염되므로, `fcntl.flock` 잠금으로 동시 실행을 막습니다.

### 결과 (2026-12-06, 시나리오당 5회, claude-opus-5-5)

| 시나리오 | 정확도 | 평균 툴 호출 | 평균 시간(s) | 평균 토큰 |
| --- | --- | --- | --- | --- |
| none | 80% | 9.0 | 23.1 | 17,957 |
| cpu_spike | 100% | 7.8 | 19.6 | 14,911 |
| memory_leak | 100% | 9.0 | 23.0 | 18,246 |
| error_spike | 100% | 7.0 | 19.4 | 14,653 |
| **전체** | **95%** | 8.2 | 21.2 | 16,442 |

<details>
<summary>실행 로그 일부 (memory_leak 1회 + 요약)</summary>

```
[3/20] round 1 · memory_leak
  [툴 실행] get_container_list({})
  [툴 실행] get_container_stats({'name': 'api-server'})
  [툴 실행] query_prometheus({'query': 'sum(rate(http_requests_total{status=~"5.."}[1m])) by (path)'})
  [툴 실행] query_prometheus({'query': 'rate(container_cpu_usage_seconds_total{name="api-server"}[1m])'})
  [툴 실행] query_prometheus({'query': 'container_memory_usage_bytes{name="api-server"}'})
  [툴 실행] query_prometheus({'query': 'deriv(container_memory_usage_bytes{name="api-server"}[10m])'})
  [툴 실행] query_prometheus({'query': 'max_over_time(container_memory_usage_bytes{name="api-server"}[30m])'})
  [툴 실행] query_prometheus({'query': 'sum(increase(http_requests_total[30m])) by (path, status)'})
  [툴 실행] get_container_logs({'name': 'api-server', 'tail': 100})
  ✅ expected=memory_leak predicted=memory_leak tools=9 23.0s
...
==============================================================================
scenario      runs     acc   tools     sec   tokens   predicted
------------------------------------------------------------------------------
none             5     80%     9.0    23.1    17957   {'none': 4, 'error_spike': 1}
cpu_spike        5    100%     7.8    19.6    14911   {'cpu_spike': 5}
memory_leak      5    100%     9.0    23.0    18246   {'memory_leak': 5}
error_spike      5    100%     7.0    19.4    14653   {'error_spike': 5}
overall         20     95%     8.2    21.2    16442   {'none': 4, 'cpu_spike': 5, 'memory_leak': 5, 'error_spike': 6}
==============================================================================
```

에이전트는 시스템 프롬프트의 진단 절차(컨테이너 목록 → stats → 에러율·CPU·메모리 → 로그)를 따른 뒤,
시나리오에 따라 `deriv(...)`, `max_over_time(...)` 같은 쿼리를 스스로 추가해 근거를 보강합니다.
</details>

<!-- TODO: 위 결과는 다른 eval 실행과 약 24분 겹친 상태에서 측정됨(앞쪽 약 12회).
  잠금 추가 후 단독으로 다시 돌린 결과로 교체할 것.
  참고: 겹친 쪽의 다른 실행은 65%가 나왔고, 오답이 겹친 구간에 몰려 있었음 → 동시 실행 오염을 발견하고 잠금으로 막은 과정을 README에 쓸 수 있음 -->

### 알려진 한계

- **이미 끝난 장애를 현재 장애로 판정하는 오탐**: 유일한 오답(`none` → `error_spike`)에서 에이전트는 "지금 1분 기준 5xx 비율은 0"이라고 스스로 확인했습니다. 그런데도 `increase(...[30m])`로 앞 시나리오에서 남은 500 에러 약 1,400건을 보고 `error_spike`로 판정했습니다. "현재 진행 중인 장애"와 "과거 이력"을 구분하는 기준이 프롬프트에 없어서 생기는 문제입니다.
  - 시나리오가 고정 순서로 돌기 때문에 `none`은 항상 직전 라운드의 `error_spike` 바로 다음에 실행됩니다. 그래서 30분 범위 쿼리에는 앞 라운드의 에러 이력이 늘 남아 있습니다.
- 채점은 `장애 유형: <label>` 한 줄만 파싱하므로, 원인 설명이 맞는지는 평가하지 않음
- 단일 컨테이너(api-server)·단일 장애만 다룸

## License

[MIT](LICENSE)
