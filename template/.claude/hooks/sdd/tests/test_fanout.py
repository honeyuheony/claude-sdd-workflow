"""읽기전용 L0 팬아웃 (FO-1/FO-2/FO-5) 계약 테스트.

고정하는 것:
- 자식은 전부 `lease=None` + `--json-schema` 로 뜬다. 쓰기는 리스 부재로 기계 차단된다.
- 렌즈 실패 회계: 1개 죽으면 **이름을 대고** 진행, 2개 죽으면 `insufficient_coverage`.
  재시도는 죽은 렌즈에 대해서만 1회다.
- 크리틱 집계는 결정적이다: 완료 순서가 뒤바뀌어도 같은 입력이면 같은 출력이다.
- 드래프터는 쓰지 않는다. 파일에 닿는 것은 **단일 어플라이어** 하나이고,
  같은 대상을 두 드래프터가 주장하면 양쪽 다 쓰지 않는다.

자식은 fake spawn 으로 대체한다 — 이 테스트는 API 를 때리지 않는다.
"""

from __future__ import annotations

import inspect
import json
import os
import sys
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

from tests.conftest import SddTestCase, make_project  # noqa: E402

from lib import aggregate, fanout, prompts, runner, spawn  # noqa: E402


class FakeProc:
    """spawn.Proc 의 최소 대역. 팬아웃 테스트는 자식을 실제로 띄우지 않는다."""

    def __init__(self, key, result=None, failed=False, kind="ok", summary=""):
        self.key, self.result, self.failed = key, result, failed
        self.kind, self.summary = kind, summary


def lens_result(name, findings=(), gaps="확인함", sources=("a.py",)):
    return {"lens": name, "findings": list(findings), "confidence_and_gaps": gaps,
            "sources": list(sources)}


def finding(summary="문제", severity="major", klass="blocking", confidence=0.9,
            file="a.py", line=1):
    return {"summary": summary, "severity": severity, "class": klass,
            "confidence": confidence, "file": file, "line": line}


def critic_result(dim, score, findings=()):
    return {"dimension": dim, "score": score, "findings": list(findings)}


def draft_result(kind, target, content="본문", gaps="NONE found"):
    return {"kind": kind, "target": target, "content": content, "gaps": gaps}


class Recorder:
    """스폰 스펙을 기록하고 준비된 결과를 돌려주는 fake spawn."""

    def __init__(self, results=None, fail=(), order=None):
        self.results = dict(results or {})
        self.fail = set(fail)
        self.order = order
        self.rounds = []

    def __call__(self, specs, ceiling):
        self.rounds.append({"specs": list(specs), "ceiling": ceiling})
        procs = []
        for spec in specs:
            key = spec["key"]
            if key in self.fail or spec.get("_fail"):
                procs.append(FakeProc(key, None, failed=True, kind="timeout",
                                      summary="타임아웃"))
            else:
                procs.append(FakeProc(key, self.results.get(key)))
        if self.order == "reversed":
            procs.reverse()          # spawn.parallel 은 완료 순서로 돌려준다
        return procs


# ════════════════════════════════════════════════════════════════════════════
# 공통 — L0 는 리스가 없다
# ════════════════════════════════════════════════════════════════════════════
class TestL0Contract(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def test_every_fanout_child_is_leaseless_and_schema_bound(self):
        """리스가 없으면 write-guard 가 모든 쓰기를 거부한다 — 격리는 능력 제거다."""
        rec = Recorder(results={"lens-existing": lens_result("existing")})
        fanout.research(["existing"], root=self.root, question="무엇", spawn_fn=rec)
        rec2 = Recorder(results={"critic-risk": critic_result("risk", 1.0)})
        fanout.critic_panel(["risk"], ["plan.md"], root=self.root, spawn_fn=rec2)
        rec3 = Recorder(results={"draft-0-changelog": draft_result("changelog", "CHANGELOG.md")})
        fanout.draft_panel([{"kind": "changelog", "target": "CHANGELOG.md"}],
                           root=self.root, spawn_fn=rec3)
        for rec_obj, schema in ((rec, prompts.SCHEMAS.LENS_RESULT),
                                (rec2, prompts.SCHEMAS.CRITIC_RESULT),
                                (rec3, prompts.SCHEMAS.DRAFT_RESULT)):
            for spec in rec_obj.rounds[0]["specs"]:
                self.assertIsNone(spec["lease"], "L0 자식에 리스가 붙었다: %s" % spec["key"])
                self.assertIs(schema, spec["schema"])

    def test_falsy_lease_is_removed_from_child_env_not_inherited(self):
        """`build_env(lease=None)` 은 부모의 SDD_LEASE 를 **제거**한다 (상속되면 L0 가 깨진다)."""
        base = {"SDD_LEASE": "/somewhere/lease.json", "PATH": "/usr/bin"}
        env = spawn.build_env(lease=None, root=self.root, base=base)
        self.assertNotIn("SDD_LEASE", env)

    def test_ceiling_comes_from_l0_max_not_concurrency_max(self):
        cfg = {"concurrency": {"max": 2, "l0_max": 5}}
        self.assertEqual(5, fanout.l0_ceiling(cfg))
        self.assertEqual(3, fanout.l0_ceiling(cfg, 3))       # 렌즈 수가 더 적으면 그쪽
        self.assertEqual(1, fanout.l0_ceiling({"concurrency": {"l0_max": 0}}, 9))

    def test_l0_ceiling_is_applied_to_the_spawn_call(self):
        rec = Recorder(results={"lens-%s" % n: lens_result(n)
                                for n in ("a", "b", "c", "d")})
        fanout.research(["a", "b", "c", "d"], root=self.root, question="q",
                        config={"concurrency": {"l0_max": 2}}, spawn_fn=rec)
        self.assertEqual(2, rec.rounds[0]["ceiling"])


class FakeLedger:
    """lib.budget.Ledger 의 최소 대역 — 예약/정산 프로토콜만 본다."""

    def __init__(self, spent=False, cap=0.5):
        self.spent, self.cap = spent, cap
        self.reserved, self.settled, self.released = [], [], []

    def exhausted(self):
        return self.spent

    def message(self):
        return "한도 소진"

    def reserve(self, key):
        self.reserved.append(key)
        return self.cap

    def settle(self, key, cost, kind="ok", exhausted=False):
        self.settled.append((key, cost, kind, exhausted))

    def release(self, key):
        self.released.append(key)


class TestBudgetInterface(SddTestCase):
    """비용 회계는 SAFETY 그룹 소유다. 여기서는 L0 팬아웃이 그 인터페이스를 지키는지만 본다."""

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def test_exhausted_ledger_stops_the_fanout_instead_of_spending(self):
        led = FakeLedger(spent=True)
        called = []
        spawn_fn = lambda specs, ceiling: called.append(specs) or []  # noqa: E731
        out = fanout.research(["a"], root=self.root, question="q", ledger=led,
                              spawn_fn=spawn_fn)
        critics = fanout.critic_panel(["a"], ["plan.md"], root=self.root, ledger=led,
                                      spawn_fn=spawn_fn)
        drafts = fanout.draft_panel([{"kind": "changelog", "target": "CHANGELOG.md"}],
                                    root=self.root, ledger=led, spawn_fn=spawn_fn)
        self.assertEqual([], called, "한도가 소진됐는데 자식을 띄웠다")
        self.assertIn("한도 소진", out["results"][0]["error"])
        self.assertIsNone(critics[0]["score"])
        self.assertTrue(drafts[0]["error"])
        self.assertEqual([], fanout.apply_drafts(drafts, root=self.root)["written"])

    def test_reserved_children_are_settled_and_ghost_reservations_released(self):
        led = FakeLedger()
        rec = Recorder(results={"lens-a": lens_result("a")})   # lens-b 는 회신되지 않는다

        def partial(specs, ceiling):
            return [p for p in rec(specs, ceiling) if p.key == "lens-a"]

        fanout.research(["a", "b"], root=self.root, question="q", ledger=led,
                        spawn_fn=partial, retries=0)
        self.assertEqual(["lens-a", "lens-b"], sorted(led.reserved))
        self.assertEqual(["lens-a"], [s[0] for s in led.settled])
        self.assertEqual(["lens-b"], led.released, "유령 예약이 남았다")
        self.assertEqual(led.cap, rec.rounds[0]["specs"][0]["max_budget_usd"])


# ════════════════════════════════════════════════════════════════════════════
# FO-1 — 리서치 렌즈 실패 회계
# ════════════════════════════════════════════════════════════════════════════
class TestResearchFanout(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def run_research(self, names, **kwargs):
        results = {"lens-%s" % n: lens_result(n, [{"claim": "c", "where": "a.py:1"}])
                   for n in names}
        results.update(kwargs.pop("results", {}))
        rec = Recorder(results=results, fail=kwargs.pop("fail", ()))
        out = fanout.research(names, root=self.root, question="무엇을 재사용할 수 있나",
                              spawn_fn=rec, **kwargs)
        return out, rec

    def test_all_healthy_lenses_report_ok(self):
        out, rec = self.run_research(["existing", "tests"])
        self.assertEqual(fanout.OK, out["status"])
        self.assertEqual([], out["failed"])
        self.assertEqual(["existing", "tests"], [r["lens"] for r in out["results"]])
        self.assertEqual(1, len(rec.rounds), "재시도 라운드가 없어야 한다")

    def test_results_are_matched_by_key_not_by_position(self):
        """spawn.parallel 은 완료 순서로 돌려준다. 위치로 짝지으면 렌즈가 뒤바뀐다."""
        rec = Recorder(results={"lens-a": lens_result("a", [{"claim": "A", "where": "a.py"}]),
                                "lens-b": lens_result("b", [{"claim": "B", "where": "b.py"}])},
                       order="reversed")
        out = fanout.research(["a", "b"], root=self.root, question="q", spawn_fn=rec)
        self.assertEqual(["a", "b"], [r["lens"] for r in out["results"]])
        self.assertEqual(["A", "B"], [r["findings"][0]["claim"] for r in out["results"]])

    def test_one_dead_lens_is_named_and_the_run_continues(self):
        out, _rec = self.run_research(["existing", "tests", "history"], fail=("lens-tests",))
        self.assertEqual(fanout.OK, out["status"], "1개 사망은 진행한다")
        self.assertEqual(["tests"], out["failed"])
        self.assertIn("tests", out["report"])
        kinds = [d["kind"] for d in out["degradations"]]
        self.assertEqual(["lens-failed"], kinds, "죽은 렌즈는 강등으로 남는다 (침묵 금지)")
        self.assertIn("tests", out["degradations"][0]["message"])

    def test_two_dead_lenses_downgrade_to_insufficient_coverage(self):
        out, _rec = self.run_research(["existing", "tests", "history"],
                                      fail=("lens-tests", "lens-history"))
        self.assertEqual(fanout.INSUFFICIENT, out["status"])
        self.assertEqual(["tests", "history"], out["failed"])
        kinds = [d["kind"] for d in out["degradations"]]
        self.assertIn(fanout.INSUFFICIENT, kinds)
        message = [d for d in out["degradations"] if d["kind"] == fanout.INSUFFICIENT][0]
        for name in ("tests", "history"):
            self.assertIn(name, message["message"], "죽은 렌즈 이름이 보고되지 않았다")

    def test_dead_lens_is_retried_once_and_only_the_dead_one(self):
        rec = Recorder(results={"lens-a": lens_result("a"), "lens-b": lens_result("b")},
                       fail=("lens-b",))
        out = fanout.research(["a", "b"], root=self.root, question="q", spawn_fn=rec)
        self.assertEqual(2, len(rec.rounds), "재시도 라운드가 1회 있어야 한다")
        self.assertEqual(["lens-b-retry1"], [s["key"] for s in rec.rounds[1]["specs"]],
                         "죽은 렌즈만 재시도한다")
        self.assertEqual(["b"], out["retried"])
        self.assertEqual(2, [r for r in out["results"] if r["lens"] == "b"][0]["attempts"])

    def test_retry_that_succeeds_clears_the_failure(self):
        class Flaky(Recorder):
            def __call__(self, specs, ceiling):
                self.rounds.append({"specs": list(specs), "ceiling": ceiling})
                out = []
                for spec in specs:
                    dead = spec["key"] == "lens-b"      # 첫 라운드만 죽는다
                    out.append(FakeProc(spec["key"], None, failed=True, kind="timeout",
                                        summary="타임아웃") if dead
                               else FakeProc(spec["key"], lens_result("b")))
                return out

        out = fanout.research(["a", "b"], root=self.root, question="q", spawn_fn=Flaky())
        self.assertEqual([], out["failed"])
        self.assertEqual(fanout.OK, out["status"])

    def test_empty_lens_is_a_valid_answer_but_is_named(self):
        """`NONE found` 는 1급 유효 답이다. 실패로 세지 않지만 이름은 반드시 나온다."""
        rec = Recorder(results={"lens-a": lens_result("a", [], gaps="NONE found"),
                                "lens-b": lens_result("b", [{"claim": "c", "where": "x"}])})
        out = fanout.research(["a", "b"], root=self.root, question="q", spawn_fn=rec)
        self.assertEqual(fanout.OK, out["status"])
        self.assertEqual([], out["failed"])
        self.assertEqual(["a"], out["empty"])
        self.assertIn("a", out["report"])

    def test_schema_violation_is_a_failure_not_a_silent_empty_lens(self):
        rec = Recorder(results={"lens-a": {"lens": "a", "findings": "문자열"},
                                "lens-b": {"lens": "b", "findings": [],
                                           "confidence_and_gaps": "  "}})
        out = fanout.research(["a", "b"], root=self.root, question="q", spawn_fn=rec,
                              retries=0)
        self.assertEqual(["a", "b"], out["failed"])
        self.assertEqual(fanout.INSUFFICIENT, out["status"])
        self.assertIn("findings", out["results"][0]["error"])
        self.assertIn("confidence_and_gaps", out["results"][1]["error"])

    def test_missing_child_result_is_a_failure(self):
        out = fanout.research(["a"], root=self.root, question="q",
                              spawn_fn=lambda specs, ceiling: [], retries=0)
        self.assertEqual(["a"], out["failed"])
        self.assertIn("회신되지 않았다", out["results"][0]["error"])

    def test_prompt_carries_relative_paths_only(self):
        rec = Recorder(results={"lens-existing": lens_result("existing")})
        fanout.research(["existing"], root=self.root, question="q", scope=["src/**"],
                        spawn_fn=rec)
        prompt = rec.rounds[0]["specs"][0]["prompt"]
        self.assertIn("src/**", prompt)
        self.assertNotIn(self.root, prompt)

    def test_zero_lenses_is_a_caller_bug(self):
        with self.assertRaises(fanout.FanoutError):
            fanout.research([], root=self.root, question="q")


# ════════════════════════════════════════════════════════════════════════════
# FO-2 — 크리틱 패널 + 결정적 집계
# ════════════════════════════════════════════════════════════════════════════
class TestCriticPanel(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def test_context_isolation_is_enforced_by_capability_removal(self):
        """크리틱에 작성자 서술을 넘길 **인자 자체가 없다** (A10/A12)."""
        params = set(inspect.signature(fanout.critic_panel).parameters)
        for forbidden in ("narrative", "author", "context", "transcript", "rationale",
                          "result", "summary"):
            self.assertNotIn(forbidden, params)
        self.assertNotIn("context", set(inspect.signature(prompts.critic).parameters))

    def test_child_failure_becomes_a_null_critic_not_an_approval(self):
        rec = Recorder(results={"critic-b": critic_result("b", 1.0)}, fail=("critic-a",))
        critics = fanout.critic_panel(["a", "b"], ["plan.md"], root=self.root, spawn_fn=rec)
        self.assertIsNone(critics[0]["score"])
        panel = aggregate.compute_panel(critics, {})
        self.assertEqual(aggregate.PANEL_INCONCLUSIVE, panel["recommendation"])
        self.assertEqual(["a"], [n["dimension"] for n in panel["nulls"]])

    def test_malformed_payload_becomes_a_null_critic(self):
        rec = Recorder(results={"critic-a": "그냥 문자열"})
        critics = fanout.critic_panel(["a"], ["plan.md"], root=self.root, spawn_fn=rec)
        self.assertIn("CRITIC_RESULT", critics[0]["error"])
        self.assertIsNone(aggregate.compute_panel(critics, {})["score"])

    def test_duplicate_dimensions_are_deduped_before_spawning(self):
        """중복 차원은 `critic-<dim>` key 를 충돌시킨다 — `spawn.parallel` 의 `active`
        dict 에서 먼저 뜬 자식이 밀려나 영원히 wait 되지 않고 로그도 서로 덮어쓴다."""
        rec = Recorder(results={"critic-a": critic_result("a", 1.0)})
        critics = fanout.critic_panel(["a", "a", " ", "a"], ["plan.md"], root=self.root,
                                      spawn_fn=rec)
        self.assertEqual(["a"], [c["dimension"] for c in critics])
        self.assertEqual(["critic-a"], [s["key"] for s in rec.rounds[0]["specs"]])

    def test_dimension_authority_is_the_caller_not_the_child(self):
        rec = Recorder(results={"critic-risk": critic_result("내맘대로", 1.0)})
        critics = fanout.critic_panel(["risk"], ["plan.md"], root=self.root, spawn_fn=rec)
        self.assertEqual("risk", critics[0]["dimension"])

    def test_completion_order_does_not_change_the_aggregate(self):
        results = {"critic-completeness": critic_result("completeness", 0.5,
                                                        [finding("A", "major")]),
                   "critic-feasibility": critic_result("feasibility", 1.0),
                   "critic-risk": critic_result("risk", 0.75, [finding("B", "minor",
                                                                       "optional")])}
        dims = ["completeness", "feasibility", "risk"]
        straight = aggregate.compute_panel(
            fanout.critic_panel(dims, ["plan.md"], root=self.root,
                                spawn_fn=Recorder(results=results)), {})
        shuffled = aggregate.compute_panel(
            fanout.critic_panel(dims, ["plan.md"], root=self.root,
                                spawn_fn=Recorder(results=results, order="reversed")), {})
        self.assertEqual(json.dumps(straight, sort_keys=True, ensure_ascii=False),
                         json.dumps(shuffled, sort_keys=True, ensure_ascii=False))

    def test_blocking_finding_recommends_revision_and_optional_does_not(self):
        blocking = aggregate.compute_panel([critic_result("a", 1.0, [finding(klass="blocking")]),
                                            critic_result("b", 1.0)], {})
        self.assertEqual(aggregate.PANEL_REVISE, blocking["recommendation"])
        optional = aggregate.compute_panel([critic_result("a", 1.0,
                                                          [finding(klass="optional")]),
                                            critic_result("b", 1.0)], {})
        self.assertEqual(aggregate.PANEL_PROCEED, optional["recommendation"])

    def test_panel_is_never_auto_applied(self):
        panel = aggregate.compute_panel([critic_result("a", 1.0)], {})
        self.assertIs(False, panel["applied"])

    def test_low_harmonic_mean_recommends_revision(self):
        panel = aggregate.compute_panel([critic_result("a", 0.25), critic_result("b", 1.0)], {})
        self.assertEqual(aggregate.PANEL_REVISE, panel["recommendation"])
        self.assertLess(panel["score"], panel["threshold"])

    def test_suggestions_are_totally_ordered(self):
        critics = [critic_result("b", 1.0, [finding("z", "minor", "optional"),
                                            finding("y", "critical", "blocking")]),
                   critic_result("a", 1.0, [finding("x", "major", "blocking")])]
        panel = aggregate.compute_panel(critics, {})
        self.assertEqual(["y", "x", "z"], [s["summary"] for s in panel["suggestions"]])
        again = aggregate.compute_panel(list(reversed(critics)), {})
        self.assertEqual(["y", "x", "z"], [s["summary"] for s in again["suggestions"]])


# ════════════════════════════════════════════════════════════════════════════
# FO-5 — 드래프터 팬아웃 → 단일 어플라이어
# ════════════════════════════════════════════════════════════════════════════
class TestDrafterFanout(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def panel(self, items, results=None, fail=()):
        rec = Recorder(results=results or {}, fail=fail)
        return fanout.draft_panel(items, root=self.root, spawn_fn=rec), rec

    def test_drafters_return_text_and_never_write(self):
        items = [{"kind": "changelog", "target": "CHANGELOG.md"},
                 {"kind": "session-log", "target": "specs/001-x/session-log.md"}]
        drafts, rec = self.panel(items, {
            "draft-0-changelog": draft_result("changelog", "CHANGELOG.md", "- 추가"),
            "draft-1-session-log": draft_result("session-log", "specs/001-x/session-log.md",
                                                "- 기록")})
        self.assertEqual(["changelog", "session-log"], [d["kind"] for d in drafts])
        self.assertFalse(os.path.exists(os.path.join(self.root, "CHANGELOG.md")),
                         "드래프터 단계에서 파일이 생기면 어플라이어가 하나가 아니다")
        for spec in rec.rounds[0]["specs"]:
            self.assertIsNone(spec["lease"])

    def test_single_applier_writes_each_target_once(self):
        drafts = [draft_result("changelog", "CHANGELOG.md", "- 추가"),
                  draft_result("session-log", "specs/001-x/session-log.md", "- 기록")]
        for draft in drafts:
            draft["error"] = None
        out = fanout.apply_drafts(drafts, root=self.root)
        self.assertEqual(["CHANGELOG.md", "specs/001-x/session-log.md"],
                         [w["target"] for w in out["written"]])
        with open(os.path.join(self.root, "CHANGELOG.md"), encoding="utf-8") as handle:
            self.assertEqual("- 추가\n", handle.read())

    def test_existing_file_is_appended_never_clobbered(self):
        path = os.path.join(self.root, "CHANGELOG.md")
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("# 기존\n")
        out = fanout.apply_drafts([draft_result("changelog", "CHANGELOG.md", "- 추가")],
                                  root=self.root)
        self.assertEqual("append", out["written"][0]["mode"])
        with open(path, encoding="utf-8") as handle:
            body = handle.read()
        self.assertTrue(body.startswith("# 기존\n"), "기존 내용이 사라졌다")
        self.assertIn("- 추가", body)

    def test_two_drafters_claiming_one_target_write_nothing(self):
        """부분 적용은 병합 사고다. 겹치면 양쪽 다 쓰지 않는다."""
        drafts = [draft_result("changelog", "CHANGELOG.md", "A"),
                  draft_result("docs-delta", "CHANGELOG.md", "B")]
        out = fanout.apply_drafts(drafts, root=self.root)
        self.assertEqual([], out["written"])
        self.assertEqual(2, len(out["skipped"]))
        self.assertFalse(os.path.exists(os.path.join(self.root, "CHANGELOG.md")))
        self.assertIn("draft-target-conflict", [d["kind"] for d in out["degradations"]])

    def test_forbidden_targets_are_refused(self):
        for target in (".sdd/config.json", "specs/001-x/review/part-1.json",
                       "../outside.md", "/etc/passwd", ".claude/settings.json",
                       "specs/001-x/verify/r1.json"):
            with self.subTest(target=target):
                out = fanout.apply_drafts([draft_result("changelog", target, "x")],
                                          root=self.root)
                self.assertEqual([], out["written"], "%s 에 썼다" % target)
                self.assertTrue(out["skipped"][0]["reason"])

    def test_kinds_needing_human_decision_are_pending_not_written(self):
        drafts = [draft_result("memory", "specs/_memory/001-x.md", "후보"),
                  draft_result("checkboxes", "specs/001-x/plan.md", "[x] T001")]
        out = fanout.apply_drafts(drafts, root=self.root)
        self.assertEqual([], out["written"])
        self.assertEqual(["memory", "checkboxes"], [p["kind"] for p in out["pending"]])
        self.assertFalse(os.path.exists(os.path.join(self.root, "specs", "_memory",
                                                     "001-x.md")))

    def test_dead_drafter_is_skipped_with_a_named_reason(self):
        items = [{"kind": "changelog", "target": "CHANGELOG.md"}]
        drafts, _rec = self.panel(items, fail=("draft-0-changelog",))
        self.assertTrue(drafts[0]["error"])
        out = fanout.apply_drafts(drafts, root=self.root)
        self.assertEqual([], out["written"])
        self.assertIn("결과를 내지 못했다", out["skipped"][0]["reason"])

    def test_empty_content_is_not_applied(self):
        out = fanout.apply_drafts([draft_result("changelog", "CHANGELOG.md", "   ")],
                                  root=self.root)
        self.assertEqual([], out["written"])
        self.assertFalse(os.path.exists(os.path.join(self.root, "CHANGELOG.md")))

    def test_draft_items_expand_feature_and_reject_unknown_kinds(self):
        items = fanout.draft_items("001-x", ["session-log"])
        self.assertEqual([{"kind": "session-log",
                           "target": "specs/001-x/session-log.md"}], items)
        with self.assertRaises(fanout.FanoutError):
            fanout.draft_items("001-x", ["nonsense"])


# ════════════════════════════════════════════════════════════════════════════
# 러너 배선 — 소비 경로가 실제로 있다
# ════════════════════════════════════════════════════════════════════════════
class TestRunnerWiring(SddTestCase):

    def setUp(self):
        super().setUp()
        self.root = make_project(self.tmpdir, "proj", git_init=False)

    def ctx(self, **args):
        return runner.Ctx(self.root, args, list(args.pop("_rest", [])), [])

    def test_research_without_a_question_is_a_usage_error(self):
        os.makedirs(os.path.join(self.root, ".sdd", "features", "001-x"), exist_ok=True)
        with self.assertRaises(runner.RunnerError) as caught:
            runner.cmd_research(self.ctx(feature="001-x"))
        self.assertEqual(2, caught.exception.exit_code)

    def test_critique_refuses_a_part_that_does_not_exist(self):
        os.makedirs(os.path.join(self.root, "specs", "001-x"), exist_ok=True)
        with open(os.path.join(self.root, "specs", "001-x", "plan.md"), "w",
                  encoding="utf-8") as handle:
            handle.write("---\nfeature: 001-x\n---\n\n## Part 1: AC\n\n본문\n")
        with self.assertRaises(runner.RunnerError):
            runner.cmd_critique(self.ctx(feature="001-x", part="3"))

    def test_critique_rejects_a_part_number_outside_the_plan_contract(self):
        with self.assertRaises(runner.RunnerError) as caught:
            runner.cmd_critique(self.ctx(feature="001-x", part="9"))
        self.assertEqual(2, caught.exception.exit_code)

    def test_critique_paths_must_exist_inside_the_project(self):
        """3-failure 상담 경로도 경로만 받는다. 부재·이탈은 조용히 넘기지 않는다."""
        for path, code in (("nope.py", 1), ("/etc/passwd", 2), ("../outside.py", 2)):
            with self.subTest(path=path):
                with self.assertRaises(runner.RunnerError) as caught:
                    runner.cmd_critique(self.ctx(paths=path))
                self.assertEqual(code, caught.exception.exit_code)

    def test_prompts_have_no_dead_contracts_left(self):
        """`prompts.*` 의 모든 프롬프트 빌더에는 호출자가 있다 — 사문을 남기지 않는다."""
        import re

        bodies = []
        for name in ("runner", "schedule", "verify", "fanout"):
            with open(os.path.join(HERE, "lib", "%s.py" % name), encoding="utf-8") as handle:
                bodies.append(handle.read())
        joined = "\n".join(bodies)
        builders = [n for n, fn in vars(prompts).items()
                    if callable(fn) and not n.startswith("_")
                    and getattr(fn, "__module__", "") == prompts.__name__
                    and n in ("task", "lens", "critic", "judge", "drafter", "fix")]
        self.assertEqual({"task", "lens", "critic", "judge", "drafter", "fix"}, set(builders))
        for name in builders:
            with self.subTest(prompt=name):
                self.assertTrue(re.search(r"prompts\.%s\(" % name, joined),
                                "prompts.%s 의 호출자가 없다 (사문)" % name)


if __name__ == "__main__":
    unittest.main()
