"""template/ 트리 불변식 — D-44(local/ 금지) D-45(mode 755) D-46(≤10,500 B) D-47(≤400줄).

다른 그룹의 파일이 아직 없을 수 있으므로 **부재는 스킵, 존재하면 검사**한다.
트리가 미완성인 동안은 커버리지도 부분적이다 — 전부 채워진 뒤 다시 돌려야 한다.
채택 비용 필독 마커(G14 가 docs/ 앞 20줄 안에 넣는다): `<!-- sdd:required-reading -->`
"""

from __future__ import annotations

import json
import os
import re
import stat
import sys
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
TPL = REPO / "template"

CLAUDE_MD_MAX, SKILL_MAX, CMD_MAX, AGENT_MAX = 4_000, 2_000, 1_500, 700
SESSION_START_BUDGET, ALWAYS_LOADED_MAX, ADOPTION_COST_MAX = 2_000, 10_500, 400
#: 게이팅 훅 셋 + 승인 기록 하나 + SessionStart 브리핑 하나.
#: SessionStart 만 관측용으로 되살렸다 — 기계 재개는 되는데 **재개해야 한다는 사실을 다음
#: 세션이 몰랐다**는 것이 실사용에서 드러난 구멍이고, 그 한 조각을 메우는 값이 비용보다 컸다.
#: PreCompact 은 넣지 않았다: 매처는 확인했지만 `additionalContext` 를 받는지 실측하지 못했고,
#: 계약을 모른 채 등록하면 "배선돼 있는데 아무 일도 안 하는 훅" 이 된다.
EXPECTED_HOOKS = {"PreToolUse": 3, "PostToolUse": 1, "SessionStart": 1}
EXACT_MATCH_RE = re.compile(r"^[a-zA-Z0-9_|, -]+$")
HOOK_CMD_PREFIX = "$CLAUDE_PROJECT_DIR/.claude/hooks/sdd/sdd-hook.sh "


def parse_frontmatter(path: Path) -> dict[str, str]:
    """`---` 로 감싼 1단 key: value 프론트매터. 실패하면 ValueError."""
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError(f"{path}: 프론트매터가 `---` 로 시작하지 않는다")
    end = text.find("\n---", 3)
    if end < 0:
        raise ValueError(f"{path}: 프론트매터 종료 `---` 가 없다")
    out: dict[str, str] = {}
    key = None
    for raw in text[4:end].splitlines():
        if not raw.strip() or raw.lstrip().startswith("#"):
            continue
        if raw[:1] in (" ", "\t") and key:  # 블록 스칼라 등 이어지는 줄
            out[key] += " " + raw.strip()
            continue
        if ":" not in raw:
            raise ValueError(f"{path}: 파싱 불가한 프론트매터 줄: {raw!r}")
        key, _, val = raw.partition(":")
        key, val = key.strip(), val.strip()
        if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
            val = val[1:-1]
        out[key] = val
    return out


def collect(subdir: str, pattern: str) -> list[Path]:
    root = TPL / subdir
    return sorted(root.rglob(pattern)) if root.is_dir() else []


def desc_bytes(files: list[Path]) -> int:
    return sum(len(parse_frontmatter(p).get("description", "").encode("utf-8")) for p in files)


class TemplateTree(unittest.TestCase):
    def test_no_local_path_anywhere(self) -> None:
        """D-44: 배포 템플릿 트리는 local/ 경로를 포함해서도 안 된다."""
        self.assertTrue(TPL.is_dir(), f"{TPL} 가 없다")
        bad = [str(p.relative_to(TPL)) for p in TPL.rglob("*")
               if "local" in p.relative_to(TPL).parts]
        self.assertEqual([], bad, f"template/ 안에 local/ 경로가 있다: {bad}")

    def test_frontmatter_parses(self) -> None:
        files = (collect(".claude/skills", "SKILL.md")
                 + collect(".claude/commands/sdd", "*.md")
                 + collect(".claude/agents/sdd", "*.md"))
        if not files:
            self.skipTest("스킬/커맨드/에이전트가 아직 없다")
        for p in files:
            with self.subTest(file=str(p.relative_to(TPL))):
                self.assertTrue(parse_frontmatter(p).get("description"), "description 이 비어 있다")

    def test_repo_claude_md_matches_the_template(self) -> None:
        """`CLAUDE.md` 와 `template/CLAUDE.md.tmpl` 은 **바이트 동일**해야 한다.

        `sdd init` 의 `_place_repo_file` 은 사용자 소유 파일을 **절대 덮지 않는다** — 이미
        있으면 `kept` 로 남기고 지나간다. 그래서 템플릿만 고치면 이 레포(와 기존 설치)는
        영원히 그 변경을 받지 못하고, 한쪽만 고치면 **조용히 갈라진다.**
        지금까지 어떤 테스트도 둘을 비교하지 않았다.
        """
        # **스킵하지 않는다.** 파일 머리말의 "부재는 스킵" 규약은 아직 채워지지 않은 다른
        # 그룹의 트리에 대한 것이고, 이 두 짝은 항상 있어야 한다. 스킵하면 한쪽이 사라지는
        # 사고가 "갈라졌다" 가 아니라 조용한 SKIP 으로 넘어간다.
        repo = REPO / "CLAUDE.md"
        tmpl = TPL / "CLAUDE.md.tmpl"
        self.assertTrue(repo.is_file(), "CLAUDE.md 가 없다")
        self.assertTrue(tmpl.is_file(), "template/CLAUDE.md.tmpl 이 없다")
        self.assertEqual(tmpl.read_bytes(), repo.read_bytes(),
                         "CLAUDE.md 와 template/CLAUDE.md.tmpl 이 갈라졌다 — "
                         "한쪽만 고치면 배포본과 이 레포가 다른 규칙으로 돈다")

    def test_skills_are_one_level_deep(self) -> None:
        """스킬은 **`skills/<name>/SKILL.md` 1단**이어야 한다 — 2단은 발견되지 않는다.

        공식 문서의 경로 표가 못박는다:
          Personal `~/.claude/skills/<skill-name>/SKILL.md`
          Project  `.claude/skills/<skill-name>/SKILL.md`
        문서가 말하는 "nested" 는 `apps/web/.claude/skills/deploy/` 처럼 **작업 디렉토리 하위의
        별도 `.claude/`** 를 뜻하지 `skills/<group>/<name>/` 그룹 중첩이 아니고,
        `plugin:skill` 콜론 표기는 **플러그인 전용**이다.

        실측 회귀: 이 하네스는 오래도록 `skills/sdd/<name>/SKILL.md`(2단)로 설치했다.
        그래서 스킬 8개가 **모델에게 한 번도 보이지 않았고**, 사용자 목적 1의 "명시적 호출
        없이 맥락으로 동작" 이 0 이었던 근본 원인이 문구가 아니라 **경로**였다.
        `install.sh` 는 `template/.claude/**` 를 그대로 복사하므로 이 트리 구조가 곧 설치 구조다.
        """
        root = TPL / ".claude/skills"
        if not root.is_dir():
            self.skipTest("스킬이 아직 없다")
        bad = [str(p.relative_to(root)) for p in root.rglob("SKILL.md")
               if len(p.relative_to(root).parts) != 2]
        self.assertEqual([], bad,
                         "SKILL.md 는 `skills/<name>/SKILL.md` 여야 한다 (발견 불가 경로): %s" % bad)
        # 이름 충돌을 피하려고 `sdd-` 접두를 쓴다 — 1단에서는 네임스페이스 디렉토리가 없다.
        names = sorted(p.parent.name for p in root.rglob("SKILL.md"))
        self.assertTrue(all(n.startswith("sdd-") for n in names),
                        "스킬 디렉토리 이름은 `sdd-` 접두를 가져야 한다: %s" % names)

    def test_always_loaded_budget(self) -> None:
        """D-46: CLAUDE.md + 3종 description 합 + SessionStart 주입 ≤ 10,500 B."""
        claude_md = TPL / "CLAUDE.md.tmpl"
        self.assertTrue(claude_md.is_file(), "template/CLAUDE.md.tmpl 이 없다")
        n_claude = len(claude_md.read_bytes())
        n_skill = desc_bytes(collect(".claude/skills", "SKILL.md"))
        n_cmd = desc_bytes(collect(".claude/commands/sdd", "*.md"))
        n_agent = desc_bytes(collect(".claude/agents/sdd", "*.md"))
        for got, cap, what in ((n_claude, CLAUDE_MD_MAX, "CLAUDE.md"),
                               (n_skill, SKILL_MAX, "스킬 description 합"),
                               (n_cmd, CMD_MAX, "커맨드 description 합"),
                               (n_agent, AGENT_MAX, "에이전트 description 합")):
            self.assertLessEqual(got, cap, f"{what} {got} B > {cap} B")
        total = n_claude + n_skill + n_cmd + n_agent + SESSION_START_BUDGET
        self.assertLessEqual(total, ALWAYS_LOADED_MAX, f"항상 로딩 {total} B > {ALWAYS_LOADED_MAX} B "
                             f"(claude={n_claude} skill={n_skill} cmd={n_cmd} agent={n_agent})")

    def test_adoption_cost(self) -> None:
        """D-47: /sdd:init 부터 첫 PR 까지 읽어야 하는 줄 수 ≤ 400."""
        readme = REPO / "README.md"
        if not readme.is_file():
            self.skipTest("README.md 가 아직 없다")
        quick, depth = 0, None
        for ln in readme.read_text(encoding="utf-8").splitlines():
            m = re.match(r"^(#+)\s", ln)
            if m and depth is not None and len(m.group(1)) <= depth:
                break
            if depth is not None:
                quick += 1
            elif m and re.search(r"quickstart|빠른\s*시작", ln, re.I):
                depth = len(m.group(1))
        if depth is None:
            self.skipTest("README.md 에 Quickstart 절이 아직 없다")
        required = 0
        for p in sorted((REPO / "docs").glob("*.md")) if (REPO / "docs").is_dir() else []:
            body = p.read_text(encoding="utf-8").splitlines()
            if any("sdd:required-reading" in ln for ln in body[:20]):
                required += len(body)
        cost = quick + required + len(collect(".claude/commands/sdd", "*.md"))
        self.assertLessEqual(cost, ADOPTION_COST_MAX, f"채택 비용 {cost}줄 > {ADOPTION_COST_MAX}줄 "
                             f"(quickstart={quick} docs={required})")

    def test_hook_and_runner_are_executable(self) -> None:
        """D-45: 훅 디스패처·러너·셸 스크립트는 mode 755 여야 한다."""
        targets = [p for p in TPL.rglob("*.sh") if p.is_file()]
        runner = TPL / ".claude/hooks/sdd/sdd"
        if runner.is_file():
            targets.append(runner)
        if not targets:
            self.skipTest("훅/러너/스크립트가 아직 없다")
        for p in sorted(targets):
            with self.subTest(file=str(p.relative_to(TPL))):
                mode = stat.S_IMODE(os.stat(p).st_mode)
                self.assertEqual(0o755, mode, f"mode {oct(mode)} — chmod 755 필요")

    def test_settings_template(self) -> None:
        """훅 4개 배선 + 매처 문법 + permissions 앵커. 주석이 있으면 json.loads 가 실패한다."""
        cfg = json.loads((TPL / ".claude/settings.json.tmpl").read_text(encoding="utf-8"))
        got = {ev: sum(len(g["hooks"]) for g in gs) for ev, gs in cfg["hooks"].items()}
        self.assertEqual(EXPECTED_HOOKS, got, "게이팅 훅 배선이 맞지 않는다")
        for ev, groups in cfg["hooks"].items():
            for g in groups:
                m = g.get("matcher")
                if m is not None:
                    self.assertRegex(m, EXACT_MATCH_RE, f"{ev}: 매처가 정확비교 문법을 벗어난다")
                    self.assertNotIn("(", m, f"{ev}: 괄호 alternation 은 아무것도 매치하지 않는다")
                for h in g["hooks"]:
                    self.assertTrue(h["command"].startswith(HOOK_CMD_PREFIX),
                                    f"{ev}: 훅 명령 경로가 계약과 다르다: {h['command']}")
                    self.assertIsInstance(h["timeout"], int)
        perms = cfg["permissions"]
        for rule in perms["allow"] + perms["ask"] + perms["deny"]:
            if "/**" in rule and not rule.startswith("Bash("):
                inner = rule[rule.index("(") + 1:-1]
                self.assertTrue(inner.startswith(("**/", "/")),
                                f"permissions 는 cwd 앵커다 — `**/dir/**` 를 써라: {rule}")
        for tool in ("Read", "Write", "Edit", "MultiEdit", "Grep", "Glob"):
            self.assertIn(tool, perms["allow"], f"{tool} 이 allow 에 없다 (B21 회귀)")
        self.assertEqual("assist", cfg["env"]["SDD_AUTONOMY"])
        self.assertGreaterEqual(int(cfg["env"]["CLAUDE_CODE_STOP_HOOK_BLOCK_CAP"]), 8)

    def test_config_and_gitignore_fragment(self) -> None:
        cfg = json.loads((TPL / ".sdd/config.json.tmpl").read_text(encoding="utf-8"))
        self.assertEqual(2, cfg["schema"])
        self.assertEqual("L2", cfg["isolation"]["docker_test_default"])
        self.assertNotIn("stagger_ms", cfg["concurrency"])
        for dead in ("docker_test_paths", "docker_test_regex"):
            self.assertNotIn(dead, cfg["isolation"])
        for item in cfg["verify"]["batch"]:
            self.assertIn("cmd", item)
            self.assertIn("test_lease", item)
        self.assertTrue(str(cfg["verify"].get("final") or "").strip(),
                        "verify.final 이 없으면 최종 독립 패스가 항상 건너뛰어진다 (D-32)")
        # 커버리지 게이트는 제거됐다(미실증 자산 — 진짜 pytest-cov 출력으로 돌린 적이 없었다).
        # 임계 강제는 `verify.batch` 의 `--cov-fail-under` 로 한다. 템플릿에 키가 되살아나면
        # `doctor` 의 `config:retired` 검사와 정면으로 어긋나므로 여기서 막는다.
        self.assertNotIn("coverage", cfg["verify"],
                         "은퇴한 verify.coverage 가 템플릿에 되살아났다")
        frag = (TPL / ".gitignore.fragment").read_text(encoding="utf-8").splitlines()
        self.assertEqual(["# >>> sdd v2 >>>", "# <<< sdd v2 <<<"], [frag[0], frag[-1]])
        self.assertIn(".sdd/", frag)
        # 훅/러너는 매 호출마다 `.claude/hooks/sdd/**` 를 import 한다 → 추적 트리 안에
        # `__pycache__` 가 생긴다. 한 번 커밋되면 다음 실행이 그것을 수정해 pre-flight 의
        # `worktree-dirty` 가 영구히 빌드를 막는다(실측). 하네스가 자기 게이트를 닫는 경로다.
        self.assertIn("__pycache__/", frag)
        self.assertIn("*.py[cod]", frag)

    def test_default_config_matches_template(self) -> None:
        """`project.DEFAULT_CONFIG` 의 키 집합 == `config.json.tmpl` 의 키 집합.

        한쪽에만 있는 키는 둘 중 하나다: 아무도 읽지 않는 고아(tmpl 에만 있음) 또는
        기본 설정에서 조용히 비활성화되는 기능(코드가 읽는데 DEFAULT_CONFIG 에 없음).
        `config.verify.final` 이 정확히 후자였다 — 기본 설정에서 최종 검증 패스가
        늘 건너뛰어지고 강등만 남았다. 값이 아니라 **키 구조**를 대조한다.
        """
        hooks = TPL / ".claude/hooks/sdd"
        if not (hooks / "lib" / "project.py").is_file():
            self.skipTest("hooks/sdd/lib/project.py 가 아직 없다")
        sys.path.insert(0, str(hooks))
        try:
            from lib import project  # noqa: PLC0415
        finally:
            sys.path.remove(str(hooks))
        tmpl = json.loads((TPL / ".sdd/config.json.tmpl").read_text(encoding="utf-8"))

        def keyset(node: object, prefix: str = "") -> set[str]:
            if not isinstance(node, dict):
                return set()
            out: set[str] = set()
            for key, value in node.items():
                path = f"{prefix}.{key}" if prefix else key
                out.add(path)
                out |= keyset(value, path)
            return out

        default_keys, tmpl_keys = keyset(project.DEFAULT_CONFIG), keyset(tmpl)
        self.assertEqual(set(), default_keys - tmpl_keys,
                         "DEFAULT_CONFIG 에만 있는 키 (config.json.tmpl 에 추가하라)")
        self.assertEqual(set(), tmpl_keys - default_keys,
                         "config.json.tmpl 에만 있는 키 (DEFAULT_CONFIG 에 추가하라)")

    def test_embedded_schemas_match_prompts(self) -> None:
        """산문에 복사된 `--json-schema` 사본 == `lib/prompts.py` 의 원본.

        v1 이 죽은 이유의 절반은 같은 계약의 사본 3개가 조용히 갈라진 것이었다.
        스킬/에이전트 문서가 스키마를 통째로 인용하면 그것은 **두 번째 구현**이고,
        기계가 강제하는 것은 `prompts.py` 쪽뿐이다. 그래서 여기서 잠근다:
        `template/**/*.md` 의 ```json 블록 중 `title` 이 prompts 의 스키마 이름과
        같은 것은 그 스키마와 **완전히 동일**해야 한다.
        (인용을 그만두려면 블록을 지우면 된다 — 이 테스트는 사본이 있을 때만 돈다.)
        """
        hooks = TPL / ".claude/hooks/sdd"
        if not (hooks / "lib" / "prompts.py").is_file():
            self.skipTest("hooks/sdd/lib/prompts.py 가 아직 없다")
        sys.path.insert(0, str(hooks))
        try:
            from lib import prompts  # noqa: PLC0415
        finally:
            sys.path.remove(str(hooks))
        known = {name: schema for name in
                 ("TASK_RESULT", "LENS_RESULT", "JUDGE_RESULT", "DRAFT_RESULT", "BLOCKERS")
                 if isinstance(schema := getattr(prompts, name, None), dict)}
        self.assertTrue(known, "prompts.py 에서 스키마를 하나도 찾지 못했다")
        block_re = re.compile(r"```json\n(.*?)\n```", re.S)
        checked = 0
        for path in sorted(TPL.rglob("*.md")):
            for body in block_re.findall(path.read_text(encoding="utf-8")):
                try:
                    doc = json.loads(body)
                except ValueError:
                    continue  # 스키마가 아닌 예시 JSON 조각. 여기서 문법을 강제하지 않는다.
                if not isinstance(doc, dict) or doc.get("title") not in known:
                    continue
                checked += 1
                self.assertEqual(known[doc["title"]], doc,
                                 f"{path.relative_to(REPO)} 의 {doc['title']} 사본이 "
                                 f"lib/prompts.py 와 다르다 — 기계가 강제하는 것은 prompts.py 다")
        # 사본 0건은 **정상**이다 — docstring 이 약속한 대로 인용을 그만두면 그렇게 된다
        # (`task-execution` 스킬이 실제로 그렇게 했다). 예전에는 여기서 `checked >= 1` 을
        # 요구해 그 약속과 모순됐고, 사본을 지우는 것만으로 이 테스트가 빨개졌다.
        # 다만 "인용을 그만둬서 0건" 과 "정규식이 깨져서 0건" 은 구별해야 하므로,
        # 탐지기 자체를 합성 입력으로 검증한다.
        probe = "```json\n%s\n```" % json.dumps(known["TASK_RESULT"], ensure_ascii=False)
        hits = block_re.findall(probe)
        self.assertEqual(1, len(hits), "탐지 정규식이 ```json 블록을 찾지 못한다")
        self.assertEqual(known["TASK_RESULT"], json.loads(hits[0]),
                         "탐지는 되는데 파싱이 어긋난다 — 사본이 있어도 대조가 무의미해진다")


class DocumentedNumbers(unittest.TestCase):
    """문서에 손으로 적은 수 == 기계가 센 수.

    실측 이력: `README.md` 와 `CHANGELOG.md` 가 러너 서브커맨드를 **14개**라고 적은 동안
    실제 `COMMANDS` 는 17개였고, 커맨드 본문 합계를 **1,331줄**이라 적은 동안 실제는
    1,495줄이었다. 사람이 적은 수만 틀렸고 기계가 잰 수는 맞았다 — 그러니 기계에 맡긴다.
    수를 바꾸는 변경(커맨드 추가/삭제)을 하면 이 테스트가 먼저 실패해 문서를 끌고 온다.
    """

    def actual_subcommands(self) -> list[str]:
        """`sdd` 러너의 `COMMANDS` 키. 확장자가 없어 import 할 수 없으므로 소스를 읽는다."""
        src = (TPL / ".claude/hooks/sdd/sdd").read_text(encoding="utf-8")
        m = re.search(r"^COMMANDS = \{(.*?)^\}", src, re.S | re.M)
        self.assertIsNotNone(m, "`sdd` 에서 COMMANDS 딕셔너리를 찾지 못했다")
        names = re.findall(r'"([a-z][a-z-]*)":\s*\(', m.group(1))
        self.assertTrue(names, "COMMANDS 에서 서브커맨드 이름을 하나도 파싱하지 못했다")
        return names

    def assert_documented(self, path: Path, pattern: str, expected: int) -> None:
        found = re.findall(pattern, path.read_text(encoding="utf-8"))
        self.assertTrue(found, f"{path.name} 에서 `{pattern}` 을 찾지 못했다 — "
                               f"문구가 바뀌었으면 이 테스트의 정규식도 함께 고쳐라")
        for raw in found:
            self.assertEqual(expected, int(raw.replace(",", "")),
                             f"{path.name}: 문서가 {raw}, 실측은 {expected:,} 이다")

    def test_runner_subcommand_count_matches_docs(self) -> None:
        n = len(self.actual_subcommands())
        self.assertEqual(n, len(set(self.actual_subcommands())), "COMMANDS 에 중복 키가 있다")
        self.assert_documented(REPO / "README.md", r"러너 서브커맨드 ([\d,]+)개", n)
        self.assert_documented(REPO / "CHANGELOG.md", r"서브커맨드 ([\d,]+)개", n)

    #: 줄 수 인용에 허용하는 오차. 정확히 못박으면 커맨드 문서를 한 줄 고칠 때마다
    #: 테스트가 깨지고 사람이 숫자를 손으로 맞춰야 한다 — 실측: 한 세션에서 8번 걸렸고
    #: 그 8번 중 **결함을 잡은 것은 0번**이었다. 이 인용의 목적은 "커맨드 본문이 사람의
    #: 읽기 비용이 아니다" 를 규모로 보여 주는 것이지 줄 단위 정확성이 아니다.
    #: 개수(서브커맨드 수 등)는 다르다 — 그쪽은 오차 없이 못박는다. 실제로 드리프트를 잡았다.
    LINE_TOTAL_TOLERANCE = 0.05

    def test_command_body_line_total_is_within_tolerance(self) -> None:
        files = collect(".claude/commands/sdd", "*.md")
        self.assertTrue(files, "커맨드 파일이 하나도 없다")
        total = sum(len(p.read_text(encoding="utf-8").splitlines()) for p in files)
        found = re.findall(r"커맨드 본문\(합계 ([\d,]+)줄\)",
                           (REPO / "README.md").read_text(encoding="utf-8"))
        self.assertTrue(found, "README.md 에서 커맨드 본문 줄 수 인용을 찾지 못했다")
        for raw in found:
            claimed = int(raw.replace(",", ""))
            drift = abs(claimed - total) / max(total, 1)
            self.assertLessEqual(
                drift, self.LINE_TOTAL_TOLERANCE,
                "README 가 %s줄이라 적었는데 실측은 %s줄이다 (오차 %.1f%% > 허용 %.0f%%) — "
                "규모가 실제로 달라졌다는 뜻이니 숫자를 갱신하라"
                % (raw, format(total, ","), drift * 100, self.LINE_TOTAL_TOLERANCE * 100))

    def test_adoption_cost_numbers_match_docs(self) -> None:
        """D-47 채택 비용은 `test_adoption_cost` 가 **상한만** 본다.

        상한 안에 있으면 실제 값이 얼마든 통과하므로, README 가 인용한 내역
        (`91줄 (Quickstart 79 + …)`)은 조용히 낡는다. 실측했더니 실제로 낡아 있었다.
        """
        quick, depth = 0, None
        for ln in (REPO / "README.md").read_text(encoding="utf-8").splitlines():
            m = re.match(r"^(#+)\s", ln)
            if m and depth is not None and len(m.group(1)) <= depth:
                break
            if depth is not None:
                quick += 1
            elif m and re.search(r"quickstart|빠른\s*시작", ln, re.I):
                depth = len(m.group(1))
        self.assertIsNotNone(depth, "README.md 에 Quickstart 절이 없다")
        n_cmd = len(collect(".claude/commands/sdd", "*.md"))
        readme = REPO / "README.md"
        self.assert_documented(readme, r"Quickstart ([\d,]+) \+ 필독 docs", quick)
        self.assert_documented(readme, r"\*\*([\d,]+)줄\*\* \(Quickstart [\d,]+ \+ 필독 docs",
                               quick + n_cmd)
        self.assert_documented(readme, r"Quickstart ([\d,]+)줄 \+ 커맨드 표", quick)
        # 설치된 타깃 레포에서는 README·docs 를 벤더링하지 않으므로 커맨드 파일 수만 남는다.
        self.assert_documented(readme, r"\*\*([\d,]+)줄\*\* \(Quickstart 0 \+ docs 0", n_cmd)


class NoDanglingCalls(unittest.TestCase):
    """`mod.attr(...)` 의 대상이 실재하는가 — 모듈 간 호출만 AST 로 검사한다.

    실측 회귀: `a52bfee` 가 저지 팬아웃을 걷어내면서 `runner.cmd_verify` 의 호출부를
    남겼다. `verify.judge_panel` 은 존재하지 않았고 **정상 경로에서 AttributeError** 였다
    (`claude` 있음 + 예산 남음 + diff 있음). 문서 드리프트는 사람이 읽다 잡지만
    이것은 그 코드가 **실행될 때까지** 아무도 모른다. 그래서 기계로 잠근다.

    한계: 모듈명과 같은 이름의 지역변수(`state`/`budget`/`pool` 등)는 오탐이므로
    함수 파라미터·지역 대입으로 가려진 이름은 제외한다. import 하지 않고 파싱만 한다.
    """

    LIB = TPL / ".claude/hooks/sdd/lib"
    EVENTS = TPL / ".claude/hooks/sdd/events"

    @staticmethod
    def _toplevel_names(path: Path) -> set:
        import ast
        out = set()
        for node in ast.parse(path.read_text(encoding="utf-8"), str(path)).body:
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                out.add(node.name)
            elif isinstance(node, ast.Assign):
                out |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                out.add(node.target.id)
            elif isinstance(node, (ast.Import, ast.ImportFrom)):
                out |= {a.asname or a.name.split(".")[0] for a in node.names}
        return out

    @staticmethod
    def _shadowed(tree) -> set:
        """지역 대입·파라미터로 가려진 이름 (모듈명 오탐 제거용)."""
        import ast
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                args = node.args
                for group in (args.posonlyargs, args.args, args.kwonlyargs):
                    names |= {a.arg for a in group}
                for extra in (args.vararg, args.kwarg):
                    if extra:
                        names.add(extra.arg)
            elif isinstance(node, ast.Assign):
                names |= {t.id for t in node.targets if isinstance(t, ast.Name)}
            elif isinstance(node, ast.AnnAssign) and isinstance(node.target, ast.Name):
                names.add(node.target.id)      # `state: Dict[str, int] = {}` 도 그림자다
            elif isinstance(node, ast.NamedExpr) and isinstance(node.target, ast.Name):
                names.add(node.target.id)
            elif isinstance(node, (ast.For, ast.comprehension)):
                target = getattr(node, "target", None)
                if isinstance(target, ast.Name):
                    names.add(target.id)
            elif isinstance(node, ast.withitem) and isinstance(node.optional_vars, ast.Name):
                names.add(node.optional_vars.id)
        return names

    def test_cross_module_attributes_exist(self):
        import ast
        if not self.LIB.is_dir():
            self.skipTest("lib 트리가 없다")
        modules = {p.stem: self._toplevel_names(p)
                   for p in sorted(self.LIB.glob("*.py")) if p.stem != "__init__"}
        dangling = []
        for path in sorted(list(self.LIB.glob("*.py")) + list(self.EVENTS.glob("*.py"))):
            tree = ast.parse(path.read_text(encoding="utf-8"), str(path))
            shadowed = self._shadowed(tree)
            for node in ast.walk(tree):
                if not (isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name)):
                    continue
                mod = node.value.id
                if mod == path.stem or mod in shadowed or mod not in modules:
                    continue
                if node.attr not in modules[mod]:
                    dangling.append("%s:%d  %s.%s" % (path.name, node.lineno, mod, node.attr))
        self.assertFalse(dangling,
                         "존재하지 않는 대상을 부른다 (실행되면 AttributeError):\n  "
                         + "\n  ".join(sorted(set(dangling))))


class UserLevelInstall(unittest.TestCase):
    """설치는 `~/.claude/` 유저 레벨, 레포 준비는 `sdd init` — 둘의 계약을 고정한다.

    실측 회귀: `.sdd/glossary.md` 를 install 쪽에만 사용자 소유로 등록했더니
    doctor 가 사용자의 정상 편집을 manifest 드리프트로 WARN 했다. 그래서 "레포에
    사용자 소유로 놓는 파일" 과 "manifest 가 선언한 repo_user_zones" 는 여전히 같아야 한다.
    """

    INSTALL = REPO / "install.sh"
    RUNNER = TPL / ".claude/hooks/sdd/lib/runner.py"

    def test_installer_writes_only_to_config_dir(self) -> None:
        """레포에 한 글자도 쓰지 않는다 — 그것이 유저 레벨 설치의 정의다."""
        src = self.INSTALL.read_text(encoding="utf-8")
        self.assertIn('CFG="${CLAUDE_CONFIG_DIR:-$HOME/.claude}"', src,
                      "설치 대상이 유저 config 디렉토리가 아니다")
        self.assertNotIn("rev-parse --show-toplevel", src,
                         "설치기가 아직 git 레포를 요구한다 — 유저 레벨 설치와 모순이다")
        for repo_only in ("$ROOT/.sdd/run", "$ROOT/specs", "$ROOT/.gitignore"):
            self.assertNotIn(repo_only, src,
                             "설치기가 레포 경로에 쓴다: %s (그 일은 `sdd init` 의 몫이다)" % repo_only)

    def test_installer_rewrites_hook_paths(self) -> None:
        """템플릿의 `$CLAUDE_PROJECT_DIR/.claude` 를 실제 config 경로로 바꿔야 한다.

        바꾸지 않으면 유저 레벨 훅이 **프로젝트 안의 없는 경로**를 가리키고, 게이팅 훅은
        스크립트 부재를 하드 deny 로 접으므로 모든 세션이 통째로 막힌다.
        """
        src = self.INSTALL.read_text(encoding="utf-8")
        self.assertIn('"$CLAUDE_PROJECT_DIR/.claude", cfg', src,
                      "설치기가 훅 명령 경로를 config 디렉토리로 치환하지 않는다")

    def test_repo_user_zones_cover_what_init_places(self) -> None:
        src = self.INSTALL.read_text(encoding="utf-8")
        zones = re.search(r'"repo_user_zones": \[(.*?)\]', src, re.S)
        self.assertIsNotNone(zones, "manifest repo_user_zones 를 찾지 못했다")
        declared = set(re.findall(r'"([^"]+)"', zones.group(1)))

        runner = self.RUNNER.read_text(encoding="utf-8")
        placed = set(re.findall(r'_place_repo_file\(root, "[^"]+", "([^"]+)"', runner))
        self.assertTrue(placed, "cmd_init 의 _place_repo_file 호출을 찾지 못했다")
        placed.add(".claude/settings.json")   # _merge_repo_settings 가 놓는 것

        missing = {p for p in placed if p not in declared}
        self.assertFalse(missing,
                         "`sdd init` 은 사용자 소유로 놓는데 repo_user_zones 에 없다: %s" % missing)

    def test_permissions_have_a_single_source(self) -> None:
        """권한 목록이 러너에 복제되면 템플릿과 갈라지고 doctor 가 그것을 못 잡는다."""
        runner = self.RUNNER.read_text(encoding="utf-8")
        self.assertNotIn("INIT_PERMISSIONS: Dict", runner,
                         "권한 목록이 러너에 복제돼 있다 — settings.json.tmpl 하나여야 한다")
        self.assertIn('os.path.join(REPO_TEMPLATE, "settings.json")', runner,
                      "러너가 permissions 를 레포 템플릿에서 읽지 않는다")


if __name__ == "__main__":
    unittest.main()
