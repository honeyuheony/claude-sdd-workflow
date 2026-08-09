"""`lib/state.py` 의 회귀: 훅 이벤트 tail-consume 커서(D-07)와 교착 설명.

(전이표·태스크 질의의 기본 계약은 test_leases.py 가 이미 고정한다. 여기 있는 것은
 **이벤트를 잃어버리는 경로**와 **왜 막혔는지 말하지 않는 경로** 뿐이다.)
"""

from __future__ import annotations

import json
import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import conftest  # noqa: E402
from conftest import SddTestCase  # noqa: E402

from lib import io, project, state  # noqa: E402


class AbsorbCase(SddTestCase):
    def setUp(self):
        super().setUp()
        self.root = self.project(git_init=False)
        self.path = project.hook_events_path(self.root, None)

    def emit(self, **event):
        io.append_event(self.path, {"type": "denied_write", **event})

    def st(self, feature):
        return state.new_state(feature)


class TestPerFeatureCursor(AbsorbCase):
    def test_one_feature_no_longer_eats_another_features_events(self):
        """실측(수정 전): 전역 채널 커서가 하나뿐이라 featA 를 소비한 러너가 featB 의
        이벤트까지 지나쳐 커서를 전진시켰고, featB 는 그 2건을 **영원히** 보지 못했다."""
        self.emit(feature="featB")
        self.emit(feature="featA")
        self.emit(feature="featB")
        a, b = self.st("featA"), self.st("featB")
        self.assertEqual(1, state.absorb_hook_events(self.root, a)["applied"])
        self.assertEqual(2, state.absorb_hook_events(self.root, b)["applied"])
        self.assertEqual(1, a["counters"]["denied_writes"])
        self.assertEqual(2, b["counters"]["denied_writes"])

    def test_consumption_is_still_tail_shaped_per_feature(self):
        self.emit(feature="featA")
        a = self.st("featA")
        self.assertEqual(1, state.absorb_hook_events(self.root, a)["applied"])
        self.assertEqual(0, state.absorb_hook_events(self.root, a)["applied"])
        self.emit(feature="featA")
        self.assertEqual(1, state.absorb_hook_events(self.root, a)["applied"])

    def test_a_legacy_global_cursor_is_honoured_once(self):
        """업그레이드 직후 과거 이벤트를 통째로 다시 소비하지 않는다."""
        self.emit(feature="featA")
        io.atomic_write(self.path + ".cursor", str(os.path.getsize(self.path)))
        self.assertEqual(0, state.absorb_hook_events(self.root, self.st("featA"))["applied"])


class TestCursorCommitOrder(AbsorbCase):
    def test_cursor_does_not_advance_when_the_state_save_fails(self):
        """커서만 먼저 전진하면 그 사이의 크래시가 이벤트를 통째로 삼킨다."""
        self.emit(feature="featA")
        boom = self.st("featA")

        def failing_save():
            raise OSError("디스크가 꽉 찼다")

        with self.assertRaises(OSError):
            state.absorb_hook_events(self.root, boom, save=failing_save)
        again = self.st("featA")
        self.assertEqual(1, state.absorb_hook_events(self.root, again)["applied"],
                         "저장 실패 뒤에도 커서가 전진해 이벤트가 사라졌다")

    def test_cursor_advances_after_a_successful_save(self):
        self.emit(feature="featA")
        st = self.st("featA")
        calls = []
        state.absorb_hook_events(self.root, st, save=lambda: calls.append(1))
        self.assertEqual([1], calls)
        self.assertEqual(0, state.absorb_hook_events(self.root, self.st("featA"))["applied"])


class TestPhaseEvents(AbsorbCase):
    def test_a_phase_event_without_a_feature_is_refused(self):
        """feature 없는 전이는 **어느 feature 의 것인지 알 수 없다** — 현재 feature 에
        무조건 적용하면 남의 세션이 낸 전이가 이 feature 의 페이즈를 옮긴다."""
        io.append_event(self.path, {"type": "phase", "to": "verifying", "by": "hook"})
        st = self.st("featA")
        st["phase"] = "implementing"
        summary = state.absorb_hook_events(self.root, st)
        self.assertEqual(0, summary["applied"])
        self.assertEqual("implementing", st["phase"])

    def test_a_phase_event_of_this_feature_still_applies(self):
        io.append_event(self.path, {"type": "phase", "to": "verifying", "by": "hook",
                                    "feature": "featA"})
        st = self.st("featA")
        st["phase"] = "implementing"
        self.assertEqual(1, state.absorb_hook_events(self.root, st)["applied"])
        self.assertEqual("verifying", st["phase"])


class TestBlockingSetScope(unittest.TestCase):
    def state(self):
        st = state.new_state("f")
        st["tasks"] = [{"tid": "T001", "status": "pending", "needs": [], "writes": []},
                       {"tid": "T002", "status": "pending", "needs": ["T001"], "writes": []}]
        return st

    def test_only_scope_exclusion_is_named_in_the_deadlock(self):
        """`--only T002` 로 선행을 빼면 교착이다. 고칠 곳은 계획이 아니라 **명령줄**이고,
        그 사실을 말하지 않으면 사용자는 엉뚱한 곳을 고치러 간다."""
        blocking = state.blocking_set(self.state(), ["T002"])
        self.assertTrue(blocking["T002"]["scope_excluded"])
        self.assertIn("--only", blocking["T002"]["reason"])
        self.assertTrue(blocking["T002"]["waiting_on"][0]["scope_excluded"])

    def test_plain_deadlock_shape_is_unchanged(self):
        blocking = state.blocking_set(self.state())
        self.assertFalse(blocking["T002"]["scope_excluded"])
        self.assertEqual([{"tid": "T001", "status": "pending"}],
                         blocking["T002"]["waiting_on"])


if __name__ == "__main__":
    unittest.main()
