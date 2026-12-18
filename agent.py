"""Запуск QA-сценариев, сбор доказательств и перепроверка по предыдущему отчёту."""

import argparse
from contextlib import ExitStack
from dataclasses import dataclass
from datetime import datetime, timezone
from html import escape
import json
import os
from pathlib import Path
import random
import time
from urllib.error import HTTPError
from urllib.request import Request, urlopen

from demo import demo_server


@dataclass(frozen=True)
class Case:
    id: str
    area: str
    title: str
    steps: tuple
    expected: str
    priority: str
    check: object
    method: str = "Заданный сценарий"
    requirement: str = ""


class Observation(Exception):
    """Получен результат, для которого в проекте нет критерия."""


def verify(expected, actual):
    if actual != expected:
        raise AssertionError(f"Ожидалось {expected!r}, получено {actual!r}")


class Session:
    def __init__(self, base, folder, browser):
        self.base = base
        self.folder = folder
        self.browser = browser
        self.events = []
        self.evidence = []
        self.context = None
        self.page = None

    def request(self, route, payload=None, method=None):
        data = json.dumps(payload).encode() if payload is not None else None
        request = Request(self.base + route, data=data, method=method, headers={"Content-Type": "application/json"})
        try:
            response = urlopen(request, timeout=5)
        except HTTPError as error:
            response = error
        with response:
            raw = response.read().decode()
            code = response.code
            kind = response.headers.get_content_type()
        body = json.loads(raw) if kind == "application/json" else raw
        self.events.append({"route": route, "payload": payload, "status": code, "body": body})
        return code, kind, body

    def open(self, path="/"):
        self.context = self.browser.new_context(
            viewport={"width": 900, "height": 700},
            record_video_dir=self.folder,
        )
        self.context.set_default_timeout(3000)
        self.context.tracing.start(screenshots=True, snapshots=True)
        self.page = self.context.new_page()
        self.page.on("pageerror", lambda error: self.events.append({"page_error": str(error)}))
        self.page.on("console", lambda message: self.events.append({"console": message.text}))
        self.page.goto(self.base + path, timeout=5000)
        return self.page

    def close(self, capture):
        if self.context is None:
            return

        def collect(name, action):
            try:
                action()
                if (self.folder / name).is_file():
                    self.evidence.append(name)
            except Exception as error:
                self.events.append({"evidence_error": str(error)})

        video = self.page.video if self.page else None
        try:
            if capture and self.page:
                collect("screen.png", lambda: self.page.screenshot(path=self.folder / "screen.png"))
            if capture:
                collect("trace.zip", lambda: self.context.tracing.stop(path=self.folder / "trace.zip"))
        finally:
            try:
                self.context.close()
                if video and capture:
                    video.save_as(self.folder / "screen.webm")
                    self.evidence.append("screen.webm")
            finally:
                for temporary_video in self.folder.glob("*.webm"):
                    if temporary_video.name != "screen.webm":
                        temporary_video.unlink()


def chat(session):
    page = session.open()
    page.get_by_label("Сообщение").fill("Привет")
    page.get_by_role("button", name="Отправить").click()
    from playwright.sync_api import expect

    expect(page.locator("#reply")).to_have_text("Привет", timeout=3000)


def catalog(session):
    code, _, body = session.request("/v1/models")
    verify(200, code)
    verify("demo", body["data"][0]["id"])


def response(session):
    route = "/v1/chat/completions"
    payload = {"model": "demo", "messages": [{"role": "user", "content": "Привет"}]}
    code, _, body = session.request(route, payload)
    verify(200, code)
    verify("Привет", body["choices"][0]["message"]["content"])
    code, kind, body = session.request(route, dict(payload, stream=True))
    verify((200, "text/event-stream"), (code, kind))
    frames = [line.removeprefix("data: ") for line in body.splitlines() if line.startswith("data: ")]
    verify("[DONE]", frames[-1] if frames else None)
    chunks = [json.loads(frame)["choices"][0] for frame in frames[:-1]]
    verify("Привет", "".join(chunk["delta"]["content"] for chunk in chunks))
    verify("stop", chunks[-1].get("finish_reason"))


def errors(session):
    for model, expected in [("limited", (429, "rate_limit_exceeded")),
                            ("missing", (400, "model_not_found"))]:
        code, _, body = session.request("/v1/chat/completions", {"model": model})
        verify(expected, (code, body["error"]["code"]))


def balance(event, expected):
    def check(session):
        code, _, body = session.request("/billing/simulate", {"event": event, "tokens": 10})
        verify(200, code)
        verify((100, expected), (body["before"], body["balance"]))
    return check


def game_save(session):
    page = session.open()
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    verify("Позиция 2 · ключ есть", page.locator("#state").inner_text())
    page.get_by_role("button", name="Сохранить").click()
    page.reload()
    page.get_by_role("button", name="Загрузить").click()
    verify("Позиция 2 · ключ есть", page.locator("#state").inner_text())
    page.keyboard.press("ArrowRight")
    page.keyboard.press("ArrowRight")
    verify("Уровень пройден", page.locator("#state").inner_text())


def game_explore(session):
    page = session.open()
    for seed in range(6):
        page.reload()
        position = 0
        key = False
        randomizer = random.Random(seed)
        for _ in range(24):
            direction = randomizer.choice(("ArrowLeft", "ArrowRight"))
            position = max(0, min(4, position + (1 if direction == "ArrowRight" else -1)))
            if position == 4 and not key:
                position = 3
            key = key or position == 2
            expected = "Уровень пройден" if position == 4 else f"Позиция {position} · ключ {'есть' if key else 'нет'}"
            session.events.append({"seed": seed, "direction": direction, "expected": expected})
            page.keyboard.press(direction)
            verify(expected, page.locator("#state").inner_text())


CASES = (
    Case("WEB-01", "web", "Ответ в веб-чате", ("Открыть стенд", "Ввести «Привет» и нажать «Отправить»"),
         "Появляется ответ «Привет»", "Высокий", chat),
    Case("API-01", "api", "Каталог моделей", ("Запросить GET /v1/models",),
         "Ответ 200 содержит модель demo", "Средний", catalog),
    Case("API-02", "api", "Обычный ответ и поток SSE", (
         "Отправить POST /v1/chat/completions с моделью demo",
         "Повторить запрос со stream=true"),
         "Оба ответа дают «Привет». Поток завершается stop и [DONE]", "Высокий", response),
    Case("API-03", "api", "Лимит и неизвестная модель", (
         "Запросить модель limited", "Запросить модель missing"),
         "429 rate_limit_exceeded и 400 model_not_found соответственно", "Высокий", errors),
    Case("BILL-01", "api", "Тестовое пополнение", ("Отправить POST /billing/simulate с event=redeem",),
         "Баланс изменяется со 100 до 150", "Высокий", balance("redeem", 150)),
    Case("BILL-02", "api", "Списание за 10 токенов", (
         "Отправить POST /billing/simulate с event=success и tokens=10", "Проверить итоговый баланс"),
         "При тарифе 2 за токен баланс изменяется со 100 до 80", "Высокий", balance("success", 80)),
    Case("BILL-03", "api", "Баланс после ошибки провайдера", (
         "Отправить POST /billing/simulate с event=provider_error и tokens=10",),
         "Итоговый баланс совпадает с исходным, 100", "Высокий", balance("provider_error", 100)),
    Case("GAME-01", "game", "Ключ сохраняется между загрузками", (
         "Дважды нажать стрелку вправо и подобрать ключ", "Нажать «Сохранить»",
         "Перезагрузить страницу и нажать «Загрузить»", "Дважды нажать стрелку вправо"),
         "После загрузки ключ остаётся у игрока и открывает выход", "Высокий", game_save),
    Case("GAME-02", "game", "Исследовательские маршруты", (
         "Для каждого seed от 0 до 5 начать уровень заново",
         "Выполнить 24 воспроизводимых нажатия стрелок и сверить состояние после каждого"),
         "Позиция, ключ и выход соответствуют правилам уровня", "Средний", game_explore),
)


def run_case(case, base, out, browser, browser_error):
    folder = out / case.id
    folder.mkdir()
    session = Session(base, folder, browser)
    started = time.monotonic()
    status = "PASS"
    detail = "Проверка пройдена"
    if case.area != "api" and browser is None:
        status, detail = "BLOCKED", browser_error
    else:
        try:
            case.check(session)
        except Observation as observation:
            status, detail = "OBSERVED", str(observation)
        except AssertionError as error:
            status, detail = "FAIL", str(error)
        except Exception as error:
            status, detail = "ERROR", f"{type(error).__name__}: {error}"
        finally:
            try:
                session.close(status != "PASS")
            except Exception as error:
                session.events.append({"cleanup_error": str(error)})
    (folder / "logs.json").write_text(json.dumps(session.events, ensure_ascii=False, indent=2), encoding="utf-8")
    return {
        "id": case.id, "area": case.area, "title": case.title, "steps": case.steps,
        "expected": case.expected, "priority": case.priority, "status": status, "actual": detail,
        "duration": round(time.monotonic() - started, 2),
        "method": case.method, "requirement": case.requirement,
        "evidence": [f"{case.id}/{name}" for name in ["logs.json", *session.evidence]],
    }


def write_reports(build, result, out, previous, project=None, gaps=()):
    counts = {status: sum(row["status"] == status for row in result)
              for status in ("PASS", "FAIL", "ERROR", "BLOCKED", "OBSERVED")}
    rows = []
    sections = []
    for row in result:
        case = row["id"]
        links = " · ".join(f'<a href="{escape(path, quote=True)}">{escape(Path(path).name)}</a>'
                           for path in row["evidence"])
        steps = "".join(f"<li>{escape(step)}</li>" for step in row["steps"])
        rows.append(f'<tr><td><a href="#{case}">{case}</a></td><td>{escape(row["title"])}</td>'
                    f'<td>{row["status"]}</td><td>{row["duration"]} с</td></tr>')
        sections.append(f'<section id="{case}"><h2>{case} · {escape(row["title"])}</h2>'
                        f'<p>{row["status"]} · {escape(row["method"])} · {escape(row["requirement"])}'
                        f' · Приоритет проверки {escape(row["priority"])}</p>'
                        f'<ol>{steps}</ol><p><strong>Ожидалось</strong> {escape(row["expected"])}</p>'
                        f'<p><strong>Получено</strong> {escape(row["actual"])}</p><p>{links}</p></section>')
        if row["status"] in {"FAIL", "ERROR", "OBSERVED"}:
            formatted_steps = "\n".join(f"{i}. {step}" for i, step in enumerate(row["steps"], 1))
            evidence = "\n".join(f"- [{Path(path).name}]({path})" for path in row["evidence"])
            (out / f"{case}.md").write_text(
                f'# {case} · {row["title"]}\n\nСборка {build} · {row["status"]}\n\n'
                f'Метод — {row["method"]}\n\nТребование — {row["requirement"] or "заданный сценарий"}\n\n'
                f'Предлагаемый приоритет разбора — {row["priority"].lower()}\n\n'
                f'## Шаги\n\n{formatted_steps}\n\n## Ожидалось\n\n{row["expected"]}\n\n'
                f'## Получено\n\n{row["actual"]}\n\n## Доказательства\n\n{evidence}\n', encoding="utf-8")
    summary = " · ".join(f"{key} {count}" for key, count in counts.items())
    comparison = f"<p>Перепроверка после сборки {escape(previous)}</p>" if previous else ""
    project_line = f"<p>{escape(project)}</p>" if project else ""
    gap_items = "".join(f"<li>{escape(gap)}</li>" for gap in gaps)
    gap_section = f"<section><h2>Пробелы в покрытии</h2><ul>{gap_items}</ul></section>" if gaps else ""
    (out / "index.html").write_text(f"""<!doctype html>
<html lang="ru"><meta charset="utf-8"><title>Отчёт QA Agent</title>
<style>
body{{font:16px/1.5 system-ui;color:#172e2a;background:#edf5f1;margin:38px auto;max-width:920px;padding:0 20px}}
header,section,table{{background:white;border-radius:12px;padding:20px;margin:12px 0}}
table{{width:100%;text-align:left;border-spacing:0}}td,th{{padding:8px;border-bottom:1px solid #d5e4de}}
a{{color:#0a6654}}p{{overflow-wrap:anywhere}}
</style>
<header><h1>Отчёт QA Agent</h1><p>Сборка {escape(build)}</p>{project_line}
<p>{summary}</p>{comparison}</header>{gap_section}
<table><thead><tr><th>Тест</th><th>Сценарий</th><th>Результат</th><th>Время</th></tr></thead>
<tbody>{''.join(rows)}</tbody></table>{''.join(sections)}
""", encoding="utf-8")
    (out / "report.json").write_text(json.dumps({
        "build": build, "project": project, "previous_build": previous, "counts": counts,
        "coverage_gaps": gaps, "cases": result,
    }, ensure_ascii=False, indent=2), encoding="utf-8")
    return counts


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--build", choices=["buggy", "fixed"], default="fixed")
    parser.add_argument("--area", choices=["all", "api", "web", "game"], default="all")
    parser.add_argument("--retest", type=Path, help="Путь к report.json предыдущего прогона")
    parser.add_argument("--output", type=Path, default=Path("runs"))
    args = parser.parse_args()
    cases = [case for case in CASES if args.area in ("all", case.area)]
    previous = None
    if args.retest:
        baseline = json.loads(args.retest.read_text(encoding="utf-8"))
        previous = baseline["build"]
        pending = {row["id"] for row in baseline["cases"] if row["status"] != "PASS"}
        cases = [case for case in cases if case.id in pending]
        if not cases:
            parser.error("В выбранной области нет сценариев для перепроверки")
    args.output.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    out = args.output.resolve() / f"{stamp}-{args.build}"
    out.mkdir()
    with ExitStack() as stack:
        base = stack.enter_context(demo_server(args.build))
        browser = None
        browser_error = None
        if any(case.area != "api" for case in cases):
            try:
                from playwright.sync_api import sync_playwright
                playwright = stack.enter_context(sync_playwright())
                executable = os.environ.get("QA_CHROMIUM_PATH")
                browser = playwright.chromium.launch(executable_path=executable)
            except Exception as error:
                browser_error = f"Chromium недоступен. {type(error).__name__}: {str(error).splitlines()[0]}"
        result = [run_case(case, base, out, browser, browser_error) for case in cases]
    counts = write_reports(args.build, result, out, previous)
    print(out / "index.html")
    print(counts)
    return 2 if counts["BLOCKED"] or counts["ERROR"] else int(counts["FAIL"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
