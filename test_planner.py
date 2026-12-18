"""Проверки генерации, которую не покрывает запуск демостенда."""

from itertools import combinations, product
import json
from pathlib import Path
import tempfile
import unittest

from agent import run_case
from demo import demo_server
from planner import pairwise, plan


class PlannerTests(unittest.TestCase):
    def test_pairwise_covers_every_pair(self):
        domains = {"region": ["ru", "en"], "theme": ["light", "dark"], "role": ["user", "admin"]}
        rows = list(pairwise(domains))
        for left, right in combinations(domains, 2):
            expected = set(product(domains[left], domains[right]))
            actual = {(row[left], row[right]) for row in rows}
            self.assertEqual(expected, actual)
        self.assertLess(len(rows), 8)

    def test_pairwise_preserves_distinct_json_types(self):
        rows = list(pairwise({"value": [True, 1], "mode": ["on", "off"]}))
        self.assertEqual(len(rows), 4)

    def test_plan_reproduces_case_ids_and_flags_unreachable_transition(self):
        profile_file = Path(__file__).parent / "profiles" / "demo.json"
        profile = json.loads(profile_file.read_text(encoding="utf-8"))
        game = next(spec for spec in profile["requirements"] if spec["id"] == "GAME")
        game["states"]["Изолированное состояние"] = "Изолировано"
        game["transitions"].append({
            "id": "UNREACHABLE", "from": "Изолированное состояние", "to": "Старт",
            "steps": [{"action": "press", "value": "ArrowRight"}],
        })
        first, gaps = plan(profile)
        second, _ = plan(profile)
        self.assertEqual([case.id for case in first], [case.id for case in second])
        self.assertEqual(len(first), len({case.id for case in first}))
        self.assertEqual(len(first), 30)
        self.assertTrue(any("UNREACHABLE" in gap for gap in gaps))

    def test_missing_rejection_rule_produces_observation(self):
        profile = {"requirements": [{
            "id": "SECOND-PROJECT", "type": "http", "title": "Проверка отклонения",
            "route": "/billing/simulate", "method": "POST",
            "parameters": {"tokens": {"default": 10, "invalid": [None]}},
            "body": {"event": "success", "tokens": {"input": "tokens"}},
            "expect": {"status": 200}}]}
        cases, gaps = plan(profile)
        with tempfile.TemporaryDirectory() as output, demo_server("fixed") as base:
            results = [run_case(case, base, Path(output), None, None) for case in cases]
        self.assertEqual([row["status"] for row in results], ["PASS", "OBSERVED"])
        self.assertTrue(gaps)


if __name__ == "__main__":
    unittest.main()
