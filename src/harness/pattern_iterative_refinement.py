"""iterative_refinement 패턴 본체 (ADR 0006).

`orchestrator.py`에서 떼어냈다 — 이유와 규약은 `pattern_agentic_task.py` 머리말과
같다(모듈 전역 대신 인자를 받는다). 후보 provider 선별(`_candidate_providers`)은
fan_out_judge와 공유하는 로직이라 orchestrator에 남겨 두고, 걸러진 결과만 받는다.
"""
from __future__ import annotations

from pathlib import Path
from typing import Optional

from providers.base import Provider

from . import finalization, judge, model_runner, run_store
from .budget import BudgetTracker
from .schemas import Observation, Plan, RefinementRound, TaskInput


def run(
    task: TaskInput,
    plan: Plan,
    providers: dict[str, Provider],
    run_dir: Path,
    budget: BudgetTracker,
    *,
    judge_provider_key: str,
    candidate_providers: dict[str, Provider],
    max_rounds: int,
) -> Observation:
    """생성 → 합격 판정 → 피드백 반영 재생성을 반복한다 (반복 개선 루프).

    fan_out_judge가 "여러 후보를 병렬로 만들어 비교"라면, 이 패턴은 "한 계보를
    피드백으로 반복 개선"이다(revfactory/harness v2의 모드 B에 대응). evaluator는
    fan_out_judge와 같은 JUDGE_PROVIDER_KEY 등록 인프라를 재사용한다.

    실패 처리 철학은 hierarchical_delegation의 partial 승격과 동일하다 — 라운드
    상한 도달/중간 실패 시 마지막으로 생성에 성공한 내용을 버리지 않고 partial로
    승격하고, 미통과/실패 기록은 errors.json에 남긴다.
    """
    judge_provider = providers.get(judge_provider_key)
    if judge_provider is None:
        raise ValueError(
            f"iterative_refinement에는 evaluator용 provider가 필요하다 "
            f"(providers[{judge_provider_key!r}]에 등록, fan_out_judge의 judge와 동일)"
        )

    if not candidate_providers:
        raise ValueError("iterative_refinement에는 generator용 provider가 최소 1개 필요하다")
    generator = next(iter(candidate_providers.values()))

    rounds: list[RefinementRound] = []
    errors: list[dict[str, str]] = []
    latency_parts: list[Optional[int]] = []
    cost_parts: list[Optional[float]] = []
    last_content: Optional[str] = None
    generated_count = 0
    subscription_calls = 0
    generation_failed = False
    passed = False
    prompt = task.prompt

    for round_index in range(1, max_rounds + 1):
        if budget.exhausted:
            # 라운드마다 생성+판정 2회를 쓰므로 시작 전에 막는 게 의미가 크다.
            # 이미 만든 산출물은 아래에서 partial로 승격된다.
            errors.append(
                {"kind": "budget", "stage": f"refinement round {round_index}", "message": budget.reason}
            )
            break
        candidate = model_runner.generate_with_retry(generator, prompt, budget=budget)
        latency_parts.append(candidate.latency_ms)
        cost_parts.append(candidate.cost_usd)
        subscription_calls += candidate.subscription_calls

        if candidate.status == "error":
            generation_failed = True
            errors.append(
                {
                    "stage": f"refinement round {round_index}",
                    "message": f"생성이 재시도까지 실패해 루프 중단: {candidate.content}",
                }
            )
            break
        last_content = candidate.content
        generated_count += 1

        try:
            # 원본 요청을 함께 준다(2026-07-29) — 안 주면 evaluator가 "요청이 시켜서
            # 들어간 섹션"을 결함으로 오판한다(2차 측정에서 실제로 관측).
            verdict = judge.check_pass(
                candidate.content, plan.rubric, judge_provider, request=task.prompt, budget=budget
            )
        except judge.JudgeError as exc:
            errors.append({"stage": f"refinement round {round_index} evaluator", "message": str(exc)})
            break
        latency_parts.append(verdict.latency_ms)
        cost_parts.append(verdict.cost_usd)
        subscription_calls += verdict.subscription_calls

        rounds.append(
            RefinementRound(
                round_index=round_index,
                content=candidate.content,
                passed=verdict.passed,
                feedback=verdict.feedback,
                latency_ms=finalization.sum_optional_int([candidate.latency_ms, verdict.latency_ms]),
                cost_usd=finalization.sum_optional_float([candidate.cost_usd, verdict.cost_usd]),
                subscription_calls=candidate.subscription_calls + verdict.subscription_calls,
            )
        )

        if verdict.passed:
            passed = True
            break
        prompt = _build_refinement_prompt(task.prompt, candidate.content, verdict.feedback)

    run_store.write_json(run_dir, "refinement.json", [r.model_dump(mode="json") for r in rounds])

    failed = 1 if generation_failed else 0
    latency_ms = finalization.sum_optional_int(latency_parts)
    cost_usd = finalization.sum_optional_float(cost_parts)

    if last_content is None:
        return finalization.finalize_without_output(
            run_dir, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls, completed=0, failed=failed
        )

    if passed:
        return finalization.finalize(
            run_dir, last_content, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
            subscription_calls=subscription_calls,
            completed=generated_count, failed=failed, stage="iterative_refinement",
            success_summary=f"iterative_refinement run 완료 — {len(rounds)}라운드 만에 rubric 통과",
        )

    if not errors:
        errors.append(
            {
                "stage": "iterative_refinement",
                "message": f"라운드 상한({max_rounds}회)까지 rubric을 통과하지 못함",
            }
        )
    return finalization.finalize(
        run_dir, last_content, errors=errors, latency_ms=latency_ms, cost_usd=cost_usd,
        subscription_calls=subscription_calls,
        completed=generated_count, failed=failed, stage="iterative_refinement_partial",
        content_prefix="(partial) ",
        success_summary=(
            f"rubric을 통과하지 못한 채 루프 종료 — 마지막 생성 결과를 partial로 승격"
            f" (실행 {generated_count}라운드)"
        ),
    )


def _build_refinement_prompt(original_prompt: str, previous_content: str, feedback: str) -> str:
    return (
        "다음 요청에 대한 이전 답변이 심사에서 통과하지 못했다. 심사 피드백을 반영해 "
        "답변을 다시 작성하라.\n\n"
        "## 원래 요청\n"
        f"{original_prompt}\n\n"
        "## 이전 답변\n"
        f"{previous_content}\n\n"
        "## 심사 피드백\n"
        f"{feedback}\n\n"
        "## 지시\n"
        "피드백에서 지적된 문제를 모두 해결한, 완성된 답변만 출력하라 (수정 과정 설명 없이).\n"
    )
