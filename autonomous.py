"""Спланировать и выполнить проектные QA-проверки."""

import argparse
from contextlib import ExitStack
from datetime import datetime, timezone
import json
import os
from pathlib import Path
from urllib.parse import urlsplit

from agent import run_case, write_reports
from demo import demo_server
from planner import plan


DEMO_PROFILE = Path(__file__).parent / "profiles" / "demo.json"


def validate_base(value):
    parsed = urlsplit(value)
    if (parsed.scheme not in {"http", "https"} or not parsed.hostname
            or parsed.path not in {"", "/"} or parsed.username or parsed.password
            or parsed.query or parsed.fragment):
        raise ValueError("Укажите URL стенда как origin, например https://qa.example.test")
    return value.rstrip("/")


def write_plan(cases, gaps, name, path):
    with path.open("w", encoding="utf-8") as file:
        json.dump({"project": name, "coverage_gaps": gaps, "cases": [
            {
                "id": case.id, "requirement": case.requirement, "title": case.title,
                "method": case.method, "area": case.area, "priority": case.priority,
                "steps": case.steps, "expected": case.expected,
            } for case in cases
        ]}, file, ensure_ascii=False, indent=2)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--profile", type=Path, help="JSON с требованиями проекта")
    parser.add_argument("--base-url", help="Адрес тестового стенда для собственного профиля")
    parser.add_argument("--build", default="fixed", help="Метка сборки. Для демо buggy или fixed")
    parser.add_argument("--area", choices=["all", "api", "web", "game"], default="all")
    parser.add_argument("--plan-only", action="store_true", help="Сохранить план без запуска")
    parser.add_argument("--retest", type=Path, help="Путь к report.json предыдущего прогона")
    parser.add_argument("--output", type=Path, default=Path("runs-autonomous"))
    args = parser.parse_args()
    base_url = None
    if args.base_url and args.profile is None:
        parser.error("--base-url требует --profile с требованиями вашего проекта")
    if args.profile and not (args.base_url or args.plan_only):
        parser.error("Для своего профиля укажите --base-url или --plan-only")
    if not args.profile and args.build not in {"buggy", "fixed"}:
        parser.error("Для демостенда выберите сборку buggy или fixed")
    try:
        if args.base_url:
            base_url = validate_base(args.base_url)
        profile = json.loads((args.profile or DEMO_PROFILE).read_text(encoding="utf-8"))
        project = profile["project"]
        cases, gaps = plan(profile)
    except (OSError, KeyError, TypeError, ValueError) as error:
        parser.error(f"Ошибка профиля или адреса стенда. {error}")
    cases = [case for case in cases if args.area in ("all", case.area)]
    previous = None
    if args.retest:
        try:
            baseline = json.loads(args.retest.read_text(encoding="utf-8"))
            if baseline["project"] != project:
                raise ValueError("Отчёт относится к другому проекту")
            previous = baseline["build"]
            pending = {row["id"]: row for row in baseline["cases"] if row["status"] in {"FAIL", "ERROR", "BLOCKED"}}
        except (OSError, KeyError, TypeError, ValueError) as error:
            parser.error(f"Ошибка отчёта для перепроверки. {error}")
        selected = {case.id for case in cases}
        for case_id, row in pending.items():
            if args.area in ("all", row["area"]) and case_id not in selected:
                gaps.append(f"{case_id}: сценарий из прошлого отчёта отсутствует в текущем плане.")
        cases = [case for case in cases if case.id in pending]

    args.output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = args.output.resolve() / stamp
    out.mkdir()
    write_plan(cases, gaps, project, out / "plan.json")
    if args.plan_only or not cases:
        print(out / "plan.json")
        print(f"Сценариев {len(cases)} · Пробелов {len(gaps)}")
        return 0 if args.plan_only else 2
    with ExitStack() as stack:
        base = base_url or stack.enter_context(demo_server(args.build))
        browser = None
        browser_error = None
        if any(case.area != "api" for case in cases):
            try:
                from playwright.sync_api import sync_playwright
                playwright = stack.enter_context(sync_playwright())
                browser = playwright.chromium.launch(executable_path=os.environ.get("QA_CHROMIUM_PATH"))
            except Exception as error:
                browser_error = f"Chromium недоступен. {type(error).__name__}: {str(error).splitlines()[0]}"
        result = [run_case(case, base, out, browser, browser_error) for case in cases]
    counts = write_reports(args.build, result, out, previous, project, gaps)
    print(out / "index.html")
    print(counts)
    return 2 if counts["BLOCKED"] or counts["ERROR"] else int(counts["FAIL"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
