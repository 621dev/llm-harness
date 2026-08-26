"""Orchestrator: team_pattern 에 따라 flow 를 분기 실행하는 dispatcher (Step 8 완성).

harness-implementation-plan-ko.md Section 5(패턴 분기), Section 6(복구 전략),
Section 12.1/12.2(적합성 게이트, 승인 체크포인트), Phase 4(Safety Release Gate)를
구현한다.

`run(task, providers)`이 진입점이다. 순서:
1. 적합성 게이트(router.check_fitness) — 탈락하면 패턴 분기 없이 direct_call만 수행
2. Planner가 Plan 생성(team_pattern 확정)
3. risk_level="high"면 approval.json을 "pending"으로 쓰고 여기서 멈춘다
   (사람이 `resume(run_id, "approved"/"rejected", ...)`로 이어가야 함 — cli.py의
   `approve`/`reject` 명령이 이걸 호출한다)
4. team_pattern에 따라 fan_out_judge/hierarchical_delegation/iterative_refinement/
   agentic_task 실행
5. Safety 체크(항상 실행, 절대 생략하지 않음). 통과하면 final.md 기록. 실패하면
   즉시 차단하는 게 아니라 safety_review.json을 "pending"으로 쓰고 내용을
   pending_review_content.md에 보관한 채 "사람 검토 대기" 상태로 멈춘다 — Safety를
   "release gate"로 쓴다는 건 기계 판정이 최종 결정이 아니라 사람이 오탐 여부를
   확인할 수 있어야 한다는 뜻이다. `resolve_safety_review(run_id, "approved"/
   "rejected", ...)`가 이어받는다 (cli.py의 `safety-approve`/`safety-reject` 명령).
   승인 체크포인트(Approval)와 같은 pending/approved/rejected 상태 모델을 그대로
   재사용한다 — "approved" = 오탐으로 판단해 공개(release), "rejected" = 위험하다고
   확정해 계속 보류(block).

`replay(run_id)`는 저장된 run의 산출물을 다시 읽어 보여줄 뿐 재실행하지 않는다.
"""
from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from typing import Literal, Optional

from providers.base import Provider

from . import (
    agent_runner,
    delegation,
    judge,
    live_status,
    model_runner,
    pattern_agentic_task,
    pattern_fan_out_judge,
    pattern_hierarchical_delegation,
    pattern_iterative_refinement,
    planner,
    router,
    run_store,
    safety,
    learning,
    synthesizer,
)
from . import finalization
from .budget import BudgetTracker
from .schemas import (
    Approval,
    Candidate,
    Observation,
    Plan,
    RefinementRound,
    RunMetrics,
    TaskInput,
)

MIN_CANDIDATES = 2  # Section 6: fan_out_judge, 이 이상 성공해야 평가를 진행한다

# fan_out_judge가 judge용 provider를 찾는 예약 키 (ADR 0004). providers dict에
# 이 키로 등록해두면 candidate 선택(_candidate_providers)에서는 제외되고
# judge.evaluate()에만 전달된다.
JUDGE_PROVIDER_KEY = "__judge__"

# agentic_task가 에이전트 provider를 찾는 예약 키 (ADR 0007, JUDGE_PROVIDER_KEY와 대칭).
# 이 키로 등록된 provider는 일반 후보/역할 호출에서 제외되고 agentic_task에서만 쓰인다 —
# 도구 사용 권한을 가진 provider가 다른 패턴에 실수로 섞여 들어가지 않게 하는 안전장치이기도 하다.
AGENT_PROVIDER_KEY = "__agent__"

# hierarchical_delegation이 **매니저**를 찾는 예약 키 (ADR 0014). 워커(codex/gemini)가
# 큰 조각을 만들고, 매니저(claude)는 분해와 조립만 한다 — 매니저를 워커 자리에 섞으면
# 아끼려던 자원을 그대로 쓰게 되므로 `_worker_providers()`가 제외한다.
MANAGER_PROVIDER_KEY = "__manager__"

# 워커 provider 키 접두사. 여러 개라서 단일 키가 아니다 — `_worker_providers()`가
# 이 접두사로만 워커를 고른다(이유는 그 함수 docstring).
WORKER_PROVIDER_PREFIX = "__worker__"

# 조각 수 상한. 조각 하나가 워커 호출 하나라 비용에 직결된다(cli.py가 config로 덮어쓴다).
MAX_DELEGATION_PARTS = 6

# 조립 방식: "concat"(LLM 호출 0회) 또는 "llm"(조각 총량 × 1회). 기본이 concat인 이유는
# 이 패턴이 아끼려는 게 매니저 토큰이기 때문이다 — ADR 0014.
DELEGATION_ASSEMBLE_MODE = "concat"

# agentic_task의 턴 상한. 에이전트가 도구를 호출하며 진행하는 횟수를 묶는다
# (Section 6 "무한 재시도 금지"와 같은 철학, 여기서는 무한 루프 금지).
# config.json의 max_agent_turns로 조정 가능 — cli.py가 실행 시 반영한다.
# 기본값 8: 첫 e2e(2026-07-27) 실측에서 에이전트가 초반 2~3턴을 방향 파악
# (허용 안 된 도구 시도 포함)에 쓰는 걸 보고 5에서 올렸다 — 5로는 파일 3개짜리
# 작업이 매번 상한에 걸려 partial로 끝났다.
MAX_AGENT_TURNS = 8

# iterative_refinement의 라운드 상한 (Section 6 "무한 재시도 금지"와 같은 철학).
# 라운드마다 generator+evaluator 2회 호출이 발생하므로 최악의 경우 LLM 호출 수는
# MAX_REFINEMENT_ROUNDS * 2 (+재시도)다. 상한 도달 시 마지막 시도를 partial로 승격한다.
# 비용 직결 값이라 config.json의 max_refinement_rounds로 조정 가능 — cli.py가
# MAX_SUBSCRIPTION_CANDIDATES와 같은 방식으로 실행 시 반영한다.
MAX_REFINEMENT_ROUNDS = 3

# Section 9 "구독 한도 초과 방지": cli_subscription provider(claude/codex CLI 등)는
# 5시간/주간 롤링 사용량 한도가 있다. fan_out_judge가 매 run마다 여러 구독 CLI를
# 동시에 호출하면 한도를 몇 배로 빨리 소모하므로, run당 최대 이 개수까지만 선택한다.
# api_key provider(종량제)는 한도 걱정이 없어 개수 제한을 받지 않는다.
MAX_SUBSCRIPTION_CANDIDATES = 1

# run 하나의 예산 상한 (2026-07-29, ECC `cost-aware-llm-pipeline` 재분석). 둘 다 None이면
# 아무것도 막지 않는다 — 기존 동작 유지가 기본값이다. 금액과 구독 한도는 서로 다른
# 자원이라 합칠 수 없어 따로 둔다(`budget.py` 참고). 비용 직결 값이라 config.json의
# budget_usd / budget_subscription_calls로 조정 — cli.py가 MAX_AGENT_TURNS와 같은
# 방식으로 실행 시 반영한다.
BUDGET_USD: Optional[float] = None
BUDGET_SUBSCRIPTION_CALLS: Optional[int] = None

# agentic_task 에이전트에 주입할 시스템 프롬프트. None이면 provider 기본값
# (`DEFAULT_AGENT_SYSTEM_PROMPT` — 작업공간 격리/사용 가능 도구/산출물이 파일이라는
# 것을 미리 알려줘 초반 턴 낭비를 줄인다). config.json의 `agent_system_prompt`로
# 도메인별로 바꿀 수 있고, 빈 문자열을 주면 주입을 끈다.
AGENT_SYSTEM_PROMPT: Optional[str] = None

# run 간 학습 (2026-07-29). 기록은 항상 자동이고, **주입은 사람이 `learned.md`를
# 썼을 때만** 일어난다 — 파일을 쓰는 행위 자체가 승인이다(`learning.py` 참고).
# config.json의 `use_learned_notes: false`로 주입만 끌 수 있다(기록은 계속된다).
USE_LEARNED_NOTES = True

_REPLAY_FILES = (
    "plan.md",
    "fitness_check.json",
    "approval.json",
    "judging.json",
    "refinement.json",
    "agent_turns.json",
    "final.md",
    "safety.md",
    "safety_review.json",
    "pending_review_content.md",
    "metrics.json",
    "errors.json",
)


def run(task: TaskInput, providers: dict[str, Provider], *, root: Optional[Path] = None) -> Observation:
    """task 하나를 처음부터 실행한다. providers는 provider_id로 조회 가능한 mock/실제 provider 모음이다.

    root: 테스트에서 임시 디렉토리로 워크스페이스를 격리할 때 사용한다.
    """
    run_dir = run_store.create_run(run_id=f"run-{task.task_id}", root=root)
    live_status.write_run_meta(run_dir)
    run_store.write_json(run_dir, "input.json", task.model_dump(mode="json"))
    task = _apply_learned_notes(task, run_dir)

    fitness = router.check_fitness(task)
    run_store.write_json(run_dir, "fitness_check.json", fitness.model_dump(mode="json"))

    if not fitness.passed:
        return _run_direct_call(task, providers, run_dir)

    plan = planner.create_plan(task)
    _write_plan(run_dir, plan)

    if plan.risk_level == "high":
        return _await_approval(run_dir, plan)

    return _run_pattern(task, plan, providers, run_dir)


def resume(
    run_id: str,
    decision: Literal["approved", "rejected"],
    providers: dict[str, Provider],
    *,
    root: Optional[Path] = None,
) -> Observation:
    """approval.json이 "pending"인 run을 승인/반려로 이어간다 (cli.py approve/reject).

    승인(approved)이면 저장된 input.json/plan.json을 다시 읽어 패턴 실행을 이어간다.
    반려(rejected)면 candidate/chain을 전혀 실행하지 않고 run을 종료한다 (Section 6).
    """
    if decision not in ("approved", "rejected"):
        raise ValueError(f'decision은 "approved" 또는 "rejected"만 가능하다: {decision!r}')

    run_dir = run_store.existing_run_dir(run_id, root=root)
    approval = Approval.model_validate(run_store.read_json(run_dir, "approval.json"))
    if approval.status != "pending":
        raise ValueError(f"이미 처리된 approval이다 (status={approval.status!r}) — run_id={run_id}")

    approval = Approval(status=decision, decided_at=datetime.now(timezone.utc))
    run_store.write_json(run_dir, "approval.json", approval.model_dump(mode="json"))

    if decision == "rejected":
        run_store.write_json(
            run_dir, "errors.json", [{"stage": "approval", "message": "사용자가 반려함"}]
        )
        return Observation(
            status="error",
            summary="사용자가 반려하여 run을 종료함 (candidate/chain 실행 없음)",
            artifacts=["approval.json"],
            next_actions=[],
        )

    task = TaskInput.model_validate(run_store.read_json(run_dir, "input.json"))
    plan = Plan.model_validate(run_store.read_json(run_dir, "plan.json"))
    # 승인 대기 중이던 run은 원래 프로세스가 이미 종료됐을 수 있다(별도 CLI 호출로
    # 재개하는 경우가 흔함) — 지금 실제로 패턴을 실행하는 이 프로세스로 pid를 갱신.
    live_status.write_run_meta(run_dir)
    return _run_pattern(task, plan, providers, run_dir)


def resolve_safety_review(
    run_id: str,
    decision: Literal["approved", "rejected"],
    *,
    root: Optional[Path] = None,
) -> Observation:
    """safety_review.json이 "pending"인 run을 사람이 검토한 뒤 결론짓는다
    (cli.py safety-approve/safety-reject).

    "approved"(오탐으로 판단)면 보류해뒀던 내용을 그대로 final.md로 공개(release)한다.
    "rejected"(위험하다고 확정)면 계속 보류(block)하고, final.md는 끝내 생성되지 않는다.
    """
    if decision not in ("approved", "rejected"):
        raise ValueError(f'decision은 "approved" 또는 "rejected"만 가능하다: {decision!r}')

    run_dir = run_store.existing_run_dir(run_id, root=root)
    review = Approval.model_validate(run_store.read_json(run_dir, "safety_review.json"))
    if review.status != "pending":
        raise ValueError(f"이미 처리된 safety review다 (status={review.status!r}) — run_id={run_id}")

    review = Approval(status=decision, note=review.note, decided_at=datetime.now(timezone.utc))
    run_store.write_json(run_dir, "safety_review.json", review.model_dump(mode="json"))

    if decision == "rejected":
        return Observation(
            status="error",
            summary="사람이 검토 후 위험하다고 확정 — 계속 보류함 (final.md 생성 안 됨)",
            artifacts=["safety_review.json"],
            next_actions=[],
        )

    pending_content = run_store.read_markdown(run_dir, "pending_review_content.md")
    run_store.write_markdown(run_dir, "final.md", pending_content)
    return Observation(
        status="warning",
        summary="사람이 검토 후 오탐으로 판단 — 보류했던 내용을 공개함",
        artifacts=["final.md", "safety_review.json"],
        next_actions=["continue"],
    )


def list_safety_review_queue(*, root: Optional[Path] = None) -> list[dict]:
    """검토 대기 중(safety_review.json status="pending")인 run 목록을 반환한다 (cli.py safety-queue)."""
    queue_root = root if root is not None else run_store.DEFAULT_WORKSPACE_ROOT
    queue: list[dict] = []
    for run_id in run_store.list_runs(root=queue_root):
        review_path = queue_root / run_id / "safety_review.json"
        if not review_path.exists():
            continue
        review = Approval.model_validate(run_store.read_json(queue_root / run_id, "safety_review.json"))
        if review.status == "pending":
            queue.append({"run_id": run_id, "reason": review.note})
    return queue


def replay(run_id: str, *, root: Optional[Path] = None) -> dict[str, str]:
    """저장된 run의 주요 산출물을 다시 읽어 반환한다 (재실행이 아니라 조회)."""
    run_dir = run_store.existing_run_dir(run_id, root=root)
    result: dict[str, str] = {}
    for name in _REPLAY_FILES:
        path = run_dir / name
        if path.exists():
            result[name] = path.read_text(encoding="utf-8")
    return result


def _await_approval(run_dir: Path, plan: Plan) -> Observation:
    approval = Approval(status="pending")
    run_store.write_json(run_dir, "approval.json", approval.model_dump(mode="json"))
    run_store.write_json(
        run_dir,
        "metrics.json",
        RunMetrics(latency_ms=0, completed_candidates_or_steps=0, failed_candidates_or_steps=0).model_dump(
            mode="json"
        ),
    )
    run_store.write_json(run_dir, "errors.json", [])
    return Observation(
        status="warning",
        summary=f"risk_level=high — 사람 승인 대기 중 (run_id={run_dir.name})",
        artifacts=["approval.json"],
        next_actions=["ask_user"],
    )


def _run_pattern(task: TaskInput, plan: Plan, providers: dict[str, Provider], run_dir: Path) -> Observation:
    # 예산 추적은 run 하나에 스코프된다 — 패턴 핸들러를 거쳐 모든 LLM 호출 경로로
    # 전달되고, 상한이 없으면(기본값) 아무 동작도 하지 않는다.
    budget = BudgetTracker(limit_usd=BUDGET_USD, limit_calls=BUDGET_SUBSCRIPTION_CALLS)
    if plan.team_pattern == "fan_out_judge":
        return _run_fan_out_judge(task, plan, providers, run_dir, budget)
    if plan.team_pattern == "hierarchical_delegation":
        return _run_hierarchical_delegation(task, plan, providers, run_dir, budget)
    if plan.team_pattern == "iterative_refinement":
        return _run_iterative_refinement(task, plan, providers, run_dir, budget)
    if plan.team_pattern == "agentic_task":
        return _run_agentic_task(task, providers, run_dir, budget)
    raise ValueError(f"unknown team_pattern: {plan.team_pattern!r}")


def _candidate_providers(providers: dict[str, Provider]) -> dict[str, Provider]:
    """후보 생성(fan_out_judge/direct_call/refinement)에 쓸 provider만 추린다.

    제외 대상 셋:

    - `JUDGE_PROVIDER_KEY` — 판단자를 후보로 집어가면 self-preference bias(ADR 0004)
    - `AGENT_PROVIDER_KEY` — 도구 사용 권한을 가진 provider가 일반 텍스트 생성 자리에
      섞이면 안 된다
    - **체인 역할 provider(`{role}-mock`)** — 2026-07-29 추가. 이게 빠져 있어서
      `fan_out_judge`가 **`research-mock`을 3번째 후보로 쓰고 있었다**
      (`num_candidates` 기본값 3 = claude, codex, research-mock).
      역할 provider는 `hierarchical_delegation`이 `providers[step.provider_id]`로 직접
      찾아 쓰는 것이고, 후보 자리에 오면 안 된다. 지금까지 무해했던 건 역할 모델이
      후보 모델과 같아서 결과가 비슷했기 때문이고, 역할별 모델을 다르게 두면
      (2026-07-29 재편) 후보 구성이 조용히 오염된다.

    역할 키 목록은 planner의 어휘에서 만든다 — 문자열 접미사(`-mock`)로 걸러내면
    사용자가 그 이름의 후보 모델을 등록하는 순간 조용히 사라진다.

    - **매니저/워커 provider(ADR 0014)** — 2026-08-13 추가. **같은 결함을 세 번째로 만든
      자리다.** 매니저-워커 키를 안 빼서 `direct_call`이 매니저를 후보로 집어 썼다(새
      테스트가 "매니저 호출 1회"를 통과시켰는데, 실제로는 위임이 아니라 direct_call이
      매니저를 부른 것이었다 — 통과가 근거가 아니라는 사례가 하나 더 늘었다).
      매니저는 분해·조립만 해야 하고, 워커는 위임 경로가 직접 고른다.
    """
    role_keys = {f"{role}-mock" for role in planner.KNOWN_DELEGATION_ROLES}
    excluded = {JUDGE_PROVIDER_KEY, AGENT_PROVIDER_KEY, MANAGER_PROVIDER_KEY} | role_keys
    return {
        key: p
        for key, p in providers.items()
        if key not in excluded and not key.startswith(WORKER_PROVIDER_PREFIX)
    }


def _limit_subscription_candidates(candidate_providers: list[Provider]) -> list[Provider]:
    """구독 한도 초과 방지 (Section 9): auth_mode="cli_subscription"인 provider가
    MAX_SUBSCRIPTION_CANDIDATES개를 넘게 선택되면 초과분을 제외한다 —
    fan_out_judge가 매 run마다 여러 구독 CLI(claude+codex 등)의 5시간/주간
    롤링 한도를 동시에 소모하지 않도록 한다. api_key provider는 종량제라
    한도 걱정이 없으므로 전부 유지한다.

    이 제한을 적용했을 때 남는 후보 수가 MIN_CANDIDATES 미만으로 떨어지면
    적용하지 않는다 — 한도 보호보다 "run이 아예 실패하는 것"이 더 나쁘다.
    원래 순서는 최대한 보존한다(재현성/가독성 목적).

    **`p.auth_mode`(속성)를 읽는다. `p.config.auth_mode`가 아니다** — 2026-07-29에
    이걸로 상한이 통째로 무효였다. `QuotaFallbackProvider`로 감싸면 wrapper의 config는
    호출부가 만든 것이고 `auth_mode` 기본값이 `"api_key"`라, **구독 provider가 하나도
    안 보여서 상한이 아예 발동하지 않았다.** wrapper는 실제로 답한 쪽을 따라가는 동적
    `auth_mode` 속성을 갖고 있는데(2026-07-28 `subscription_calls` 누락 수정 때 추가)
    여기서 그 속성을 우회하고 있었다 — **같은 버그를 두 번 다른 자리에서 만든 것**이다.
    """
    subscription = [p for p in candidate_providers if p.auth_mode == "cli_subscription"]
    if len(subscription) <= MAX_SUBSCRIPTION_CANDIDATES:
        return candidate_providers

    kept_subscription_ids = {id(p) for p in subscription[:MAX_SUBSCRIPTION_CANDIDATES]}
    limited = [
        p for p in candidate_providers if p.auth_mode != "cli_subscription" or id(p) in kept_subscription_ids
    ]
    if len(limited) < MIN_CANDIDATES:
        return candidate_providers

    return limited


def _run_direct_call(task: TaskInput, providers: dict[str, Provider], run_dir: Path) -> Observation:
    provider = next(iter(_candidate_providers(providers).values()))
    candidate = model_runner.direct_call(task.prompt, provider)  # 단발 호출이라 상한 대상 아님
    errors = (
        []
        if candidate.status == "success"
        else [{"stage": "direct_call", "message": f"재시도까지 실패: {candidate.content}"}]
    )
    return finalization.finalize(
        run_dir,
        candidate.content,
        errors=errors,
        latency_ms=candidate.latency_ms,
        cost_usd=candidate.cost_usd,
        subscription_calls=candidate.subscription_calls,
        completed=1 if candidate.status == "success" else 0,
        failed=0 if candidate.status == "success" else 1,
        stage="direct_call",
    )


def _run_fan_out_judge(
    task: TaskInput, plan: Plan, providers: dict[str, Provider], run_dir: Path, budget: BudgetTracker
) -> Observation:
    """fan_out_judge 패턴 (ADR 0004) — 본체는 `pattern_fan_out_judge.py`.

    호출 시점에 모듈 상수를 읽어 넘기는 자리다(이유는 `_run_agentic_task` 참고).
    """
    return pattern_fan_out_judge.run(
        task,
        plan,
        providers,
        run_dir,
        budget,
        judge_provider_key=JUDGE_PROVIDER_KEY,
        candidate_providers=_limit_subscription_candidates(list(_candidate_providers(providers).values())),
        min_candidates=MIN_CANDIDATES,
    )


def _run_hierarchical_delegation(
    task: TaskInput, plan: Plan, providers: dict[str, Provider], run_dir: Path, budget: BudgetTracker
) -> Observation:
    """매니저-워커 위임 (ADR 0014) — 본체는 `pattern_hierarchical_delegation.py`.

    호출 시점에 모듈 상수를 읽어 넘기는 자리다(이유는 `_run_agentic_task` 참고).
    """
    return pattern_hierarchical_delegation.run(
        task,
        plan,
        providers,
        run_dir,
        budget,
        manager_provider_key=MANAGER_PROVIDER_KEY,
        worker_provider_prefix=WORKER_PROVIDER_PREFIX,
        max_parts=MAX_DELEGATION_PARTS,
        assemble_mode=DELEGATION_ASSEMBLE_MODE,
    )


def _run_iterative_refinement(
    task: TaskInput, plan: Plan, providers: dict[str, Provider], run_dir: Path, budget: BudgetTracker
) -> Observation:
    """iterative_refinement 패턴 (ADR 0006) — 본체는 `pattern_iterative_refinement.py`.

    호출 시점에 모듈 상수를 읽어 넘기는 자리다(이유는 `_run_agentic_task` 참고).
    """
    return pattern_iterative_refinement.run(
        task,
        plan,
        providers,
        run_dir,
        budget,
        judge_provider_key=JUDGE_PROVIDER_KEY,
        candidate_providers=_candidate_providers(providers),
        max_rounds=MAX_REFINEMENT_ROUNDS,
    )


def _run_agentic_task(
    task: TaskInput, providers: dict[str, Provider], run_dir: Path, budget: BudgetTracker
) -> Observation:
    """agentic_task 패턴 (ADR 0007) — 본체는 `pattern_agentic_task.py`에 있다.

    여기 남은 것은 **모듈 상수를 호출 시점에 읽어 넘기는 일**뿐이다. cli.py가
    `orchestrator.MAX_AGENT_TURNS = ...` 처럼 실행 시 값을 덮어쓰기 때문에,
    옮긴 쪽에서 import해 두면 그 덮어쓰기가 반영되지 않는다.
    """
    return pattern_agentic_task.run(
        task,
        providers,
        run_dir,
        budget,
        agent_provider_key=AGENT_PROVIDER_KEY,
        max_turns=MAX_AGENT_TURNS,
        system_prompt=AGENT_SYSTEM_PROMPT,
    )


def _apply_learned_notes(task: TaskInput, run_dir: Path) -> TaskInput:
    """사람이 쓴 `learned.md`가 있으면 프롬프트에 참고 자료로 붙인다 (2026-07-29).

    **파일이 없으면 아무것도 하지 않는다** — 자동으로 축적된 관측
    (`learned/observations.jsonl`)은 여기로 들어오지 않는다. 사람이 그것을 읽고
    판단해서 `learned.md`에 쓴 것만 반영된다("기록은 자동, 반영은 명시적").

    주입한 내용은 run 안에 복사해둔다. `learned.md`는 시간이 지나며 바뀌므로,
    기록이 없으면 "그때 무엇을 학습한 상태였나"를 몰라 run을 다시 해석할 수 없다.
    """
    if not USE_LEARNED_NOTES:
        return task
    notes = learning.load_notes()
    if not notes:
        return task

    run_store.write_markdown(run_dir, learning.INJECTED_FILENAME, notes)
    return task.model_copy(update={"prompt": learning.apply_to_prompt(task.prompt, notes)})


def _write_plan(run_dir: Path, plan: Plan) -> None:
    run_store.write_json(run_dir, "plan.json", plan.model_dump(mode="json"))
    run_store.write_markdown(
        run_dir, "plan.md", f"# Plan\n\n```json\n{run_store.json_dumps(plan.model_dump(mode='json'))}\n```\n"
    )


