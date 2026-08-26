"""hierarchical_delegation(매니저-워커 위임) 패턴 본체 (ADR 0014).

`orchestrator.py`에서 떼어냈다 — 이유와 규약은 `pattern_agentic_task.py` 머리말과
같다(모듈 전역 대신 인자를 받는다). 예약 키와 상한은 orchestrator가 호출 시점에
읽어 넘긴다.
"""
from __future__ import annotations

from pathlib import Path

from providers.base import Provider

from . import delegation, finalization, run_store
from .budget import BudgetTracker
from .schemas import Observation, Plan, TaskInput


def run(
    task: TaskInput,
    plan: Plan,
    providers: dict[str, Provider],
    run_dir: Path,
    budget: BudgetTracker,
    *,
    manager_provider_key: str,
    worker_provider_prefix: str,
    max_parts: int,
    assemble_mode: str,
) -> Observation:
    """매니저-워커 위임 (ADR 0014 재작성). 분해 → 조각 병렬 실행 → 조립.

    **`plan.delegation_chain`을 쓰지 않는다.** 조각은 planner가 정적으로 정할 수 없고
    매니저가 요청을 보고 런타임에 결정한다 — 그게 "매니저가 지휘한다"의 실체다.
    체인 시절 계획 필드는 아직 스키마에 남아 있지만 이 경로는 참조하지 않는다.
    """
    manager = providers.get(manager_provider_key)
    if manager is None:
        raise ValueError(
            f"hierarchical_delegation에는 매니저 provider가 필요하다 "
            f"(providers[{manager_provider_key!r}]에 등록, ADR 0014 참고)"
        )
    workers = list(_worker_providers(providers, worker_provider_prefix).values())
    if not workers:
        raise ValueError("hierarchical_delegation에는 워커 provider가 최소 1개 필요하다")

    errors: list[dict[str, str]] = []

    # 1) 분해 — 매니저 1회. 입력·출력 모두 작지만 **계량에서 빠뜨리면 안 된다**
    # (처음에 빠뜨려서 구독 호출 3회를 2회로 보고했고 테스트가 잡았다 — Section 9).
    try:
        delegation_plan, decomposer = delegation.decompose(
            task.prompt, manager, max_parts=max_parts, budget=budget
        )
    except delegation.DelegationError as exc:
        errors.append({"stage": "delegation decompose", "message": str(exc)})
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=None, cost_usd=None,
            subscription_calls=0, completed=0, failed=1
        )

    # 2) 실행 — 조각끼리 서로를 보지 않는다. 전문은 artifacts/parts/ 에만.
    delegation.run_workers(task.prompt, delegation_plan.parts, workers, run_dir, budget=budget)

    parts = delegation_plan.parts
    completed = sum(1 for p in parts if p.status == "success")
    failed = sum(1 for p in parts if p.status == "error")
    # 분해(매니저) + 조각(워커)을 함께 합산한다 — 자리가 달라도 같은 run의 소모다.
    latency_ms = finalization.sum_optional_int(
        [decomposer.latency_ms, *(p.latency_ms for p in parts)]
    )
    cost_usd = finalization.sum_optional_float(
        [decomposer.cost_usd, *(p.cost_usd for p in parts)]
    )
    subscription_calls = decomposer.subscription_calls + sum(p.subscription_calls for p in parts)
    for part in parts:
        if part.status == "error":
            errors.append({
                "stage": "delegation worker",
                "message": f"조각 '{part.title}' 생성 실패 (워커 {part.provider_id})",
            })

    # 계획은 조각 결과까지 채워진 상태로 남긴다 — "매니저가 무엇을 지시했고 무엇이
    # 돌아왔나"가 이 패턴의 유일한 감사 기록이다(본문은 조각 파일에 있다).
    run_store.write_json(run_dir, "delegation.json", delegation_plan.model_dump(mode="json"))

    if completed == 0:
        errors.append({"stage": "hierarchical_delegation", "message": "성공한 조각이 없다"})
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls, completed=0, failed=failed
        )

    # 3) 조립 — concat이면 LLM 호출 0회.
    try:
        final_content, assembler = delegation.assemble(
            task.prompt, delegation_plan, run_dir,
            mode=assemble_mode, manager=manager, budget=budget,
        )
    except delegation.DelegationError as exc:
        errors.append({"stage": "delegation assemble", "message": str(exc)})
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls, completed=completed, failed=failed
        )
    if assembler is not None:
        latency_ms = finalization.sum_optional_int([latency_ms, assembler.latency_ms])
        cost_usd = finalization.sum_optional_float([cost_usd, assembler.cost_usd])
        subscription_calls += assembler.subscription_calls
        if assembler.status == "error":
            # 이어붙인 초안이 이미 유효한 문서라 버리지 않는다 — 실패는 남기고 진행한다.
            errors.append({
                "stage": "delegation assemble",
                "message": f"매니저 조립 실패 — 이어붙인 초안을 그대로 씀: {assembler.content}",
            })

    partial = failed > 0
    return finalization.finalize(
        run_dir, final_content, errors=errors,
        latency_ms=latency_ms, cost_usd=cost_usd,
        subscription_calls=subscription_calls, completed=completed, failed=failed,
        stage="hierarchical_delegation_partial" if partial else "hierarchical_delegation",
        content_prefix="(partial) " if partial else "",
        success_summary=(
            f"매니저-워커 위임 완료 — 조각 {completed}개"
            + (f", {failed}개 실패(부분 산출물)" if partial else "")
            + f" / 조립 {assemble_mode}"
        ),
    )


def _worker_providers(providers: dict[str, Provider], prefix: str) -> dict[str, Provider]:
    """조각을 만들 워커만 추린다 — `__worker__:` 접두사로 **명시적으로 등록된 것만**.

    "예약 키를 뺀 나머지"로 고르지 않는 이유가 이 패턴의 핵심이다. 후보 provider 목록에는
    보통 claude가 들어 있고(`candidate_models`), 그게 워커로 새어 들어오면 **매니저가
    자기에게 위임하는 셈**이 되어 아끼려던 자원을 그대로 쓴다. 조용히 틀리는 쪽보다
    "워커가 없다"고 실패하는 쪽이 낫다.
    """
    return {key: p for key, p in providers.items() if key.startswith(prefix)}
