"""이 private 저장소의 "구조"만 골라 별도의 public 저장소 clone으로 동기화하는
스크립트 (2026-07-24, 사용자 요청: "개인적인 파일이나 도메인은 제외하고 구조만
업로드하여 공유하려고 하는데 가능하겠는가").

**왜 domains/와 docs/03_진행상황/을 제외하는가**: domains/에는 실제 업무(고객
견적, 서버 마이그레이션 등) 내용이 있어 원래도 공유 대상이 아니다. 문서 감사
(2026-07-24) 중 `docs/03_진행상황/harness-progress-detail-ko.md`/
`harness-handoff-summary-v13-ko.md`에도 **실제 고객사명과 견적 금액**이 진행
이력 서술 안에 그대로 남아있는 걸 발견했다 — 실제 데이터 파일은
`_workspace/`(gitignore)로 옮겨왔지만, "그 작업을 왜/어떻게 했는지"를 기록한
텍스트 자체에 고객사명이 새어있었던 것. 그래서 이 두 경로는 화이트리스트에서
아예 뺀다.

**이 파일에도 고객사명을 쓰지 않는다** (2026-08-26): 2026-08-26 패키지 재배치로
scripts/ 가 화이트리스트에 들어가면서 이 스크립트 자체가 공개 미러에 포함됐다.
그때까지 위 문단이 고객사 두 곳의 실명을 예시로 들고 있었다 — 유출을 막는 스크립트가
자기 주석으로 유출하는 상태였다. 제외 사유를 설명할 때는 실명 대신 종류만 적는다.

**왜 git 히스토리를 그대로 옮기지 않고 매번 스냅샷으로 복사하는가**:
`git filter-repo`류로 특정 경로의 커밋 히스토리를 그대로 이식하면, 과거 어느
커밋 시점에 그 경로에 민감정보가 있었을 경우(지금은 지워졌어도) 그 커밋까지
함께 공개 저장소로 넘어갈 위험이 있다. 히스토리 없이 "지금 이 순간의 화이트
리스트 파일들"만 매번 새로 복사하면 이 위험이 아예 없다 — 공개 저장소 쪽에서는
매번 그냥 새 커밋 하나로 남는다.

**왜 작업 디렉터리를 그대로 복사(`cp -r`/rsync)하지 않고 `git ls-files`로
추적 중인 파일만 고르는가**: 작업 디렉터리에는 `_workspace/`(실제 견적/감사
데이터)나 `.env`(API 키) 같은 gitignore 대상 로컬 전용 파일이 물리적으로 존재할
수 있다. `git ls-files`는 이미 커밋된 파일만 반환하므로, 이런 로컬 전용 파일이
실수로 딸려 나갈 위험이 원천적으로 없다.

이 스크립트는 파일을 복사만 하고 **커밋/push는 하지 않는다** — 공개 저장소는
사람이 내용을 확인한 뒤 직접 커밋/push하거나, 이 세션에 다시 요청해서 진행한다
(공개 콘텐츠 발행은 매번 명시적 확인이 필요하다는 원칙과 동일).

사용법:
  python scripts/sync_to_public.py <공개 저장소가 clone된 로컬 경로>
"""
from __future__ import annotations

import argparse
import shutil
import subprocess
import sys
from pathlib import Path

_REPO_ROOT = Path(__file__).resolve().parents[1]

# 공개 저장소에 포함할 최상위 경로(화이트리스트). docs/03_진행상황/(진행 이력 서술에
# 고객사명 등이 섞여 있음)는 의도적으로 제외한다.
# 2026-08-26 부터 domains/ 는 이 저장소에 없다(각자 저장소로 분리) — 화이트리스트
# 방식이라 목록을 고칠 필요는 없었다. 도메인 폴더를 다시 만들더라도 여기 안 적으면
# 자동으로 빠진다.
INCLUDE_PATHS = [
    "CLAUDE.md",
    "README.md",
    "pyproject.toml",
    "config.json",
    "docs/00_작업규칙",
    "docs/01_개념설명",
    "docs/02_구현플랜",
    "docs/04_환경설정",
    "docs/adr",
    "docs/README.md",
    "examples",
    "scripts",
    "src",
    "tests",
]

# 공개 저장소에 **생성해 넣을** .gitignore. 본 저장소의 `.gitignore`를 그대로 복사하지
# 않는 이유(2026-07-29): 그 파일 주석에 제외 사유로 "고객사명"과 `domains/cloud-ops/...`
# 경로가 적혀 있어서, 정작 공개하면 안 되는 단어를 .gitignore로 공개하게 된다
# (공개 저장소는 `domains/`를 아예 제외하므로 그 규칙들도 무의미하다).
#
# 왜 필요한가: 공개 저장소에 .gitignore가 없어서, 미러에서 `pytest`를 돌려 검증한 뒤
# `git add -A`로 커밋했을 때 `__pycache__`의 .pyc 62개가 그대로 커밋됐다(실제 사고,
# 커밋 987656b). 공개 저장소는 생성물이므로 .gitignore도 생성해서 넣는다.
_PUBLIC_GITIGNORE = """# 이 파일은 scripts/sync_to_public.py가 생성한다 — 직접 수정하지 말 것.
# (공개 저장소는 본 저장소의 스냅샷이라 매 동기화 때 덮어써진다.)

# Python
__pycache__/
*.py[cod]
*.egg-info/
.eggs/
build/
dist/

# Test / tooling caches
.pytest_cache/
.mypy_cache/
.ruff_cache/

# Virtual environments
.venv/
venv/

# 하네스 실행 산출물(테스트/CLI 실행으로 재생성됨, 소스 아님)
_workspace/

# 로컬 전용 자격증명
.env
.env.*
*.env

# OS
.DS_Store
Thumbs.db
"""


class NotAGitRepoError(Exception):
    """대상 경로가 git 저장소가 아닐 때 — 미리 clone 안 해두고 실행한 실수 방지."""


def list_tracked_files(include_paths: list[str], *, repo_root: Path = _REPO_ROOT) -> list[Path]:
    """`git ls-files`로 이 저장소가 실제로 추적(커밋) 중인 파일만 뽑는다(순수 조회,
    실제 원격 호출 없음). `_workspace/`나 `.env` 같은 로컬 전용 파일은 애초에
    git이 모르는 상태라 여기 결과에 안 나온다."""
    result = subprocess.run(
        ["git", "ls-files", "-z", "--", *include_paths],
        cwd=repo_root,
        capture_output=True,
        check=True,
    )
    raw = result.stdout.decode("utf-8")
    return [Path(p) for p in raw.split("\0") if p]


def sync(dest_repo: Path, *, repo_root: Path = _REPO_ROOT) -> list[Path]:
    """dest_repo(공개 저장소 clone)의 내용을 `.git`만 남기고 지운 뒤, 화이트리스트
    경로에서 git이 추적 중인 파일만 그대로 복사한다. 삭제된 파일이 공개 저장소에
    남지 않도록 "지금 상태의 스냅샷"으로 매번 덮어쓴다. 커밋은 하지 않는다."""
    if not (dest_repo / ".git").is_dir():
        raise NotAGitRepoError(f"{dest_repo}는 git 저장소가 아님 — 먼저 공개 저장소를 clone해둘 것")

    files = list_tracked_files(INCLUDE_PATHS, repo_root=repo_root)

    for entry in dest_repo.iterdir():
        if entry.name == ".git":
            continue
        if entry.is_dir():
            shutil.rmtree(entry)
        else:
            entry.unlink()

    for rel_path in files:
        src = repo_root / rel_path
        dst = dest_repo / rel_path
        dst.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(src, dst)

    # 생성물이므로 매번 덮어쓴다(위 루프가 .git 외 전부를 지운 뒤라 항상 새로 쓰인다).
    (dest_repo / ".gitignore").write_text(_PUBLIC_GITIGNORE, encoding="utf-8", newline="\n")

    return files


def main() -> int:
    # Windows 기본 콘솔 코드페이지(cp949 등)는 아래 안내 문구의 일부 문자를
    # 인코딩하지 못해 UnicodeEncodeError로 죽는다(cli.py main()/setup_worktree.py
    # main()과 동일한 문제 — 2026-07-24 이 스크립트 실제 실행 중 재현/확인).
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            stream.reconfigure(encoding="utf-8", errors="replace")

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("dest_repo", type=Path, help="공개 저장소가 clone된 로컬 경로")
    args = parser.parse_args()

    try:
        files = sync(args.dest_repo)
    except NotAGitRepoError as exc:
        print(f"[fatal] {exc}")
        return 1

    print(f"[ok] {len(files)}개 파일을 {args.dest_repo}에 동기화했습니다.")
    print("git status/diff로 변경 내용을 확인한 뒤 직접 커밋/push하세요(자동 커밋 안 함).")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
