# 네트워크 없이 선행 관계, 상태 전이, 중복 실행 방지와 병렬 배정 상한을 검증한다.
from copy import deepcopy
import unittest

from engine import evaluate


def issue(**changes):
    return dict(dict.fromkeys(("closed", "done", "active", "checks_ok", "review_ok", "hold"), False),
                requires=[], conflicts=[], failures=0, pr="none", approved=True) | changes


class Scheduling(unittest.TestCase):
    def test_transitions(self):
        for state, changes in [
            ("backlog", {"approved": False}),
            ("ready", {}),
            ("working", {"active": True}),
            ("review", {"pr": "draft", "checks_ok": True, "review_ok": True}),
            ("review", {"pr": "open", "review_ok": True}),
            ("review", {"pr": "open", "checks_ok": True}),
            ("review", {"pr": "open", "checks_ok": True, "review_ok": True, "active": True}),
            ("merge-ready", {"pr": "open", "checks_ok": True, "review_ok": True}),
            ("blocked", {"pr": "closed"}),
            ("blocked", {"pr": "merged"}),
            ("blocked", {"closed": True}),
            ("blocked", {"failures": 2}),
            ("blocked", {"hold": True}),
            ("done", {"pr": "merged", "closed": True, "done": True}),
        ]:
            with self.subTest(changes=changes):
                row = evaluate({"a": issue(**changes)})["a"]
                self.assertEqual(row["state"], state)
                self.assertEqual(row["dispatch"], state == "ready")

    def test_cross_repository_chain(self):
        a, b, c = "team/api#1", "team/infra#1", "team/api#2"
        items = {a: issue(requires=[b]), b: issue(requires=[c], done=True),
                 c: issue(pr="merged", closed=True)}
        self.assertEqual(evaluate(items)[a]["state"], "blocked")
        items[c]["done"] = True
        self.assertTrue(evaluate(items)[a]["dispatch"])

    def test_cycle_and_missing(self):
        items = {"a": issue(requires=["b"]), "b": issue(requires=["a"]),
                 "c": issue(requires=["b"]), "d": issue(requires=["d"]),
                 "e": issue(requires=["absent"]), "f": issue()}
        results = evaluate(items)
        for key in "abcde":
            self.assertEqual(results[key]["state"], "blocked")
        self.assertTrue(results["f"]["dispatch"])

    def test_existing_and_selected_claims(self):
        items = {"a": issue(conflicts=["schema"]), "b": issue(conflicts=["api"]),
                 "c": issue(conflicts=["api"]), "d": issue(conflicts=["file"]),
                 "e": issue(), "f": issue(),
                 "g": issue(active=True, hold=True, conflicts=["schema"]),
                 "h": issue(pr="draft", conflicts=["file"])}
        before = deepcopy(items)
        self.assertEqual([k for k, r in evaluate(items, 3).items() if r["dispatch"]], ["b", "e"])
        self.assertEqual(items, before)
        self.assertEqual(evaluate(items, 1)["b"]["state"], "ready")
        self.assertFalse(any(r["dispatch"] for r in evaluate(items, 1).values()))
        items["h"] = issue(pr="merged", done=True)
        self.assertTrue(evaluate(items, 3)["d"]["dispatch"])

    def test_bad_data(self):
        for bad in [None, {}, issue(approved=1), issue(active="false"), issue(requires=[1]),
                    issue(pr="unknown"), issue(failures=-1), issue(conflicts=[" "])]:
            with self.subTest(bad=bad):
                self.assertEqual(evaluate({"x": bad})["x"]["state"], "blocked")
        self.assertFalse(evaluate({"x": {}, "y": issue()})["y"]["dispatch"])
        self.assertFalse(evaluate({"x": issue()}, limit=0)["x"]["dispatch"])
        with self.assertRaises(ValueError):
            evaluate({}, limit=-1)


if __name__ == "__main__":
    unittest.main()
