"""agentic_task 패턴 본체 (ADR 0007).

`orchestrator.py`가 987줄까지 자라 `ModuleSizeGuardTest`가 예고한 분리다 — 패턴이
하나 늘 때마다 핸들러가 100~130줄씩 계단식으로 붙는 구조였다. 여기 있는 것은
orchestrator에서 그대로 옮긴 것이고 동작은 바뀌지 않았다.

**모듈 전역 대신 인자를 받는다.** orchestrator의 상수(`MAX_AGENT_TURNS` 등)는
cli.py가 실행 시 덮어쓰는 손잡이라, 여기서 import해 두면 그 값이 import 시점에
굳어 config가 안 먹는다. 그래서 orchestrator가 호출 시점에 자기 값을 읽어 인자로
넘긴다 — 의존 방향도 orchestrator -> 여기 한 방향으로 유지된다.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from providers.base import Provider

from . import agent_runner, finalization
from .budget import BudgetTracker
from .schemas import Candidate, Observation, TaskInput


def run(
    task: TaskInput,
    providers: dict[str, Provider],
    run_dir: Path,
    budget: BudgetTracker,
    *,
    agent_provider_key: str,
    max_turns: int,
    system_prompt: Optional[str],
) -> Observation:
    """자율 에이전트에게 작업을 맡기고, 그 실행을 감싸서 기록한다 (ADR 0007).

    다른 세 패턴과 근본적으로 다른 점: 여기서는 하네스가 루프를 돌리지 않는다.
    에이전트가 스스로 도구를 호출하며 진행하고, 하네스는 경계(작업공간/도구/턴
    상한 — provider가 CLI 인자로 강제)와 사후 검증(실제 산출물 확인, Safety,
    기록)을 맡는다. 이 패턴은 planner가 risk_level="high"를 강제하므로 여기
    도달했다는 건 이미 사람 승인을 통과했다는 뜻이다.

    최종 출력은 에이전트의 요약 + 실제로 만들어진 파일 목록이다. 진짜 산출물은
    텍스트가 아니라 `artifacts/agent_workspace/` 안의 파일이고, final.md는 그
    작업에 대한 보고서 역할을 한다.
    """
    agent_provider = providers.get(agent_provider_key)
    if agent_provider is None:
        raise ValueError(
            f"agentic_task에는 에이전트 provider가 필요하다 "
            f"(providers[{agent_provider_key!r}]에 등록, ADR 0007 참고)"
        )

    if budget.exhausted:
        # 에이전트는 턴 상한까지 여러 번 호출하므로 시작 자체를 막는다 — 중간에
        # 끊으면 파일을 쓰다 만 상태가 남는다.
        return finalization.finalize_without_output(
            run_dir,
            errors=[{"kind": "budget", "stage": "agentic_task", "message": budget.reason}],
            latency_ms=None,
            cost_usd=None,
            subscription_calls=0,
            completed=0,
            failed=1,
        )

    try:
        result = agent_runner.run_agent_task(
            agent_provider,
            task.prompt,
            run_dir,
            max_turns=max_turns,
            system_prompt_append=system_prompt,
        )
    except Exception as exc:  # noqa: BLE001 - provider 구현체마다 예외 타입이 다를 수 있음
        # 에이전트가 시작조차 못 한 경우(바이너리 없음/타임아웃 등). 다른 패턴의
        # "재시도까지 실패" 경로와 달리 재시도하지 않는다 — 부분적으로 파일을
        # 쓰다 만 상태에서 처음부터 다시 실행하면 같은 작업을 두 번 하게 된다.
        return finalization.finalize_without_output(
            run_dir,
            errors=[{"stage": "agentic_task", "message": f"에이전트 실행 실패: {exc}"}],
            latency_ms=None,
            cost_usd=None,
            completed=0,
            failed=1,
        )

    # 에이전트가 쓴 구독 호출을 예산에 반영한다 (2026-07-29에 누락 발견).
    # `budget.add`는 `generate_with_retry`에만 있었는데 **에이전트는 그 경로를 안 지난다** —
    # 턴 상한만큼(기본 8회) 구독을 쓰면서 예산 추적에는 0으로 보였다. `agentic_task`가
    # 구독 한도를 가장 많이 쓰는 패턴이라 이게 빠지면 `budget_subscription_calls` 상한이
    # 정작 가장 비싼 패턴을 못 막는다.
    #
    # **`try` 밖에 둔다**: 처음엔 `run_agent_task` 바로 뒤(try 안)에 뒀는데, 여기서 뭔가
    # 잘못되면 위 `except`가 잡아 "에이전트 실행 실패"로 **오보고**했다(테스트 6건이 그렇게
    # 깨졌다). 예산 기록 실패를 에이전트 실패로 보고하면 원인 추적이 끊긴다.
    #
    # `model_id`는 provider에서 읽지 않고 고정 문구를 쓴다 — 이 Candidate는 예산 집계용
    # 임시 값이고, provider 대역이 그 속성을 안 가질 수도 있다.
    budget.add(
        Candidate(
            model_id="agentic_task",
            content="",
            cost_usd=result.cost_usd,
            subscription_calls=result.subscription_calls,
        )
    )

    errors: list[dict[str, str]] = []
    if result.blocked_tool_uses:
        # 경계가 막아낸 시도는 run 실패가 아니지만(정상 방어) 반드시 기록에 남긴다 —
        # 에이전트가 반복적으로 경계 밖을 노리는 패턴은 사람이 봐야 할 신호다.
        blocked = ", ".join(sorted({use.tool for use in result.blocked_tool_uses}))
        errors.append(
            {
                "stage": "agentic_task",
                "message": f"안전 경계가 차단한 도구 사용 {len(result.blocked_tool_uses)}건: {blocked}",
            }
        )
    if result.stop_reason == "error":
        errors.append({"stage": "agentic_task", "message": f"에이전트가 오류로 종료함: {result.final_text[:200]}"})
    elif result.stop_reason == "max_turns":
        errors.append(
            {
                "stage": "agentic_task",
                "message": f"턴 상한({max_turns}회) 도달로 중단 — 그때까지 만든 파일만 남음",
            }
        )

    if not result.produced_files and result.stop_reason != "completed":
        # 남긴 것도 없고 정상 종료도 아니면 승격할 결과 자체가 없다
        # (체인이 첫 단계부터 실패한 경우와 같은 처리).
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=result.latency_ms, cost_usd=result.cost_usd,
            subscription_calls=result.subscription_calls, completed=0, failed=1
        )

    workspace = agent_runner.agent_workspace(run_dir)
    # 생성된 파일 내용도 Safety 스캔 대상에 넣는다 — 이 패턴의 진짜 산출물은
    # final.md 텍스트가 아니라 파일이라, 파일을 안 보면 Safety가 사실상 무력해진다.
    produced_texts = agent_runner.read_produced_texts(workspace, result.produced_files)

    is_partial = result.stop_reason != "completed"
    return finalization.finalize(
        run_dir,
        render_report(result),
        errors=errors,
        latency_ms=result.latency_ms,
        cost_usd=result.cost_usd,
        subscription_calls=result.subscription_calls,
        completed=len(result.produced_files),
        failed=1 if is_partial else 0,
        stage="agentic_task_partial" if is_partial else "agentic_task",
        content_prefix="(partial) " if is_partial else "",
        success_summary=(
            f"에이전트가 {len(result.turns)}턴 동안 파일 {len(result.produced_files)}개 생성"
            + (f" (중단 사유: {result.stop_reason})" if is_partial else "")
        ),
        extra_scan_texts=produced_texts,
    )


def render_report(result) -> str:
    """final.md에 들어갈 보고서 — 에이전트 요약 + 실제 산출물/행동 기록 요약.

    파일 본문은 넣지 않는다(진짜 산출물은 워크스페이스에 있고, 여기 복사하면
    같은 내용이 두 곳에 생겨 어느 쪽이 정본인지 흐려진다).
    """
    file_lines = "\n".join(f"- `{name}`" for name in result.produced_files) or "- (생성된 파일 없음)"
    tool_counts: dict[str, int] = {}
    for turn in result.turns:
        for use in turn.tool_uses:
            tool_counts[use.tool] = tool_counts.get(use.tool, 0) + 1
    tool_summary = ", ".join(f"{tool} {count}회" for tool, count in sorted(tool_counts.items())) or "도구 사용 없음"
    blocked_summary = (
        ", ".join(sorted({use.tool for use in result.blocked_tool_uses}))
        if result.blocked_tool_uses
        else "없음"
    )

    return (
        f"{result.final_text.strip()}\n\n"
        "---\n\n"
        "## 생성된 파일 (artifacts/agent_workspace/)\n"
        f"{file_lines}\n\n"
        "## 실행 요약\n"
        f"- 턴 수: {result.num_turns if result.num_turns is not None else len(result.turns)}\n"
        f"- 도구 사용: {tool_summary}\n"
        f"- 안전 경계가 차단한 시도: {blocked_summary}\n"
        f"- 종료 사유: {result.stop_reason}\n"
        "- 턴별 상세: `agent_turns.json`\n"
    )
