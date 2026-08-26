"""fan_out_judge 패턴 본체 (ADR 0004).

`orchestrator.py`에서 떼어냈다 — 이유와 규약은 `pattern_agentic_task.py` 머리말과
같다(모듈 전역 대신 인자를 받는다). 후보 provider 선별과 구독 개수 제한
(`_candidate_providers` / `_limit_subscription_candidates`)은 orchestrator에 남기고,
이미 걸러진 목록을 받는다 — 그 두 함수는 다른 패턴과 공유하고, 상한값은 cli.py가
실행 시 덮어쓰기 때문이다.
"""
from __future__ import annotations

from pathlib import Path

from providers.base import Provider

from . import finalization, judge, model_runner, run_store, synthesizer
from .budget import BudgetTracker
from .schemas import Observation, Plan, TaskInput


def run(
    task: TaskInput,
    plan: Plan,
    providers: dict[str, Provider],
    run_dir: Path,
    budget: BudgetTracker,
    *,
    judge_provider_key: str,
    candidate_providers: list[Provider],
    min_candidates: int,
) -> Observation:
    judge_provider = providers.get(judge_provider_key)
    if judge_provider is None:
        raise ValueError(
            f"fan_out_judge에는 judge용 provider가 필요하다 "
            f"(providers[{judge_provider_key!r}]에 등록, ADR 0004 참고)"
        )

    num_candidates = plan.num_candidates if plan.num_candidates is not None else len(candidate_providers)
    selected = candidate_providers[:num_candidates]
    candidates = model_runner.run_all(task.prompt, selected, run_dir, budget=budget)

    # 후보 하나가 재시도까지 실패해도 run 전체가 성공할 수 있다 — 그래도 DoD/Section 6에
    # 따라 그 실패는 errors.json에 반드시 남긴다 (전체 성공 여부와 무관하게).
    errors = [
        # `kind`/`provider`는 소비자가 문구를 파싱하지 않게 하려고 붙인다(2026-07-29,
        # learning 집계가 첫 소비자). stage/message는 사람이 읽는 용도로 그대로 둔다.
        {
            "kind": "candidate_failure",
            "provider": c.model_id,
            "stage": f"candidate '{c.model_id}'",
            "message": f"재시도까지 실패: {c.content}",
        }
        for c in candidates
        if c.status == "error"
    ]
    if len(candidates) < len(selected):
        # run_all이 예산 상한에 걸려 남은 provider를 호출하지 않고 멈췄다.
        # 후보가 아예 안 만들어진 provider는 error Candidate조차 없으므로 여기서 남긴다.
        errors.append({"kind": "budget", "stage": "fan_out_judge", "message": budget.reason})

    successful = [c for c in candidates if c.status == "success"]
    completed, failed = len(successful), len(candidates) - len(successful)
    latency_ms = finalization.sum_optional_int(c.latency_ms for c in candidates)
    cost_usd = finalization.sum_optional_float(c.cost_usd for c in candidates)
    subscription_calls = sum(c.subscription_calls for c in candidates)

    if len(successful) < min_candidates:
        errors.append(
            {
                "stage": "fan_out_judge",
                "message": f"성공한 후보가 {len(successful)}개로 min_candidates({min_candidates}) 미만",
            }
        )
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls, completed=completed, failed=failed
        )

    try:
        judging = judge.evaluate(candidates, plan.rubric, judge_provider, budget=budget)
    except judge.JudgeError as exc:
        errors.append({"stage": "judge", "message": str(exc)})
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls, completed=completed, failed=failed
        )

    run_store.write_json(run_dir, "judging.json", judging.model_dump(mode="json"))
    final_content = synthesizer.synthesize(candidates, judging)
    # judge 호출 자체의 지연/비용도 합산한다 (Cost Blindness 방지, ADR 0004).
    total_latency_ms = finalization.sum_optional_int([latency_ms, judging.latency_ms])
    total_cost_usd = finalization.sum_optional_float([cost_usd, judging.cost_usd])

    return finalization.finalize(
        run_dir, final_content, errors=errors, latency_ms=total_latency_ms, cost_usd=total_cost_usd,
        subscription_calls=subscription_calls + judging.subscription_calls,
        completed=completed, failed=failed, stage="fan_out_judge",
    )
