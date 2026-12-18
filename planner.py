"""Подбор тестов из требований проекта. Генерация воспроизводима."""

from collections import deque
from hashlib import sha256
from itertools import combinations, product
import json
from math import prod
import re

from agent import Case, Observation, verify


def display(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True)


def identifier(prefix, key):
    if not re.fullmatch(r"[A-Za-z0-9_-]+", prefix):
        raise ValueError(f"Недопустимый ID требования {prefix!r}")
    return f"{prefix}-{sha256(display(key).encode()).hexdigest()[:12]}"


def validate_route(route):
    if not isinstance(route, str) or not route.startswith("/") or route.startswith("//") or "\\" in route:
        raise ValueError(f"Требуется относительный маршрут внутри стенда: {route!r}")
    return route


def resolve(value, inputs):
    if isinstance(value, list):
        return [resolve(item, inputs) for item in value]
    if isinstance(value, dict):
        if set(value) == {"input"}:
            return inputs[value["input"]]
        return {key: resolve(item, inputs) for key, item in value.items()}
    return value


def input_variants(field):
    default = field["default"]
    positive = list(field.get("valid", ()))
    negative = list(field.get("invalid", ()))
    boundary = []
    if "min" in field or "max" in field:
        lo, hi = field["min"], field["max"]
        if any(type(n) is not int for n in (lo, hi, default)) or not lo <= default <= hi:
            raise ValueError("Для границ нужны целочисленные min, max и default внутри диапазона")
        if any(type(n) is not int or not lo <= n <= hi for n in positive):
            raise ValueError("Положительные примеры должны входить в диапазон")
        if any(type(n) is int and lo <= n <= hi for n in negative):
            raise ValueError("Отрицательный пример входит в допустимый диапазон")
        boundary = [(lo - 1, False), (lo, True), (lo + 1, lo + 1 <= hi),
                    (hi - 1, hi - 1 >= lo), (hi, True), (hi + 1, False)]
    valid_values = {display(value) for value in [default, *positive]}
    if valid_values.intersection(map(display, negative)):
        raise ValueError("Одно значение отмечено и допустимым, и недопустимым")
    return default, positive, negative, boundary


def pairwise(domains):
    fields = list(domains)
    choices = [tuple(dict.fromkeys(map(display, domains[field]))) for field in fields]
    if len(fields) < 2:
        raise ValueError("Для попарного тестирования нужны хотя бы два параметра")
    if len(fields) > 16 or prod(map(len, choices)) > 4096:
        raise ValueError("Для попарного прогона уменьшите число параметров или классов")
    indexes = list(combinations(range(len(fields)), 2))
    candidates = []
    uncovered = set()
    for values in product(*choices):
        pairs = {(i, j, values[i], values[j]) for i, j in indexes}
        candidates.append((values, pairs))
        uncovered.update(pairs)
    while uncovered:
        values, covered = max(candidates, key=lambda row: len(row[1] & uncovered))
        uncovered.difference_update(covered)
        yield {field: json.loads(value) for field, value in zip(fields, values)}


def read_field(value, path):
    try:
        for part in path:
            value = value[part]
        return value
    except (IndexError, KeyError, TypeError) as error:
        raise AssertionError(f"В ответе отсутствует поле {display(path)}") from error


def validate_expectation(expected):
    if not expected or not ({"status", "content_type", "fields"} & expected.keys()):
        raise ValueError("Нужно указать статус, тип ответа или проверки полей")
    if set(expected) - {"status", "content_type", "fields"}:
        raise ValueError(f"Неизвестный критерий в {display(expected)}")
    if "fields" in expected and not expected["fields"]:
        raise ValueError("Список fields должен содержать хотя бы одну проверку")
    for assertion in expected.get("fields", ()):
        if set(assertion) not in ({"path", "equals"}, {"path", "linear"}):
            raise ValueError("Для поля нужны path и один критерий equals или linear")


def http_check(spec, inputs, expected):
    def check(session):
        route = validate_route(spec["route"])
        request = resolve(spec.get("body"), inputs)
        code, kind, body = session.request(route, request, spec.get("method", "GET"))
        if expected is None:
            raise Observation(f"Получен HTTP {code}, результат записан в журнал. Нужен критерий.")
        if "status" in expected:
            verify(expected["status"], code)
        if "content_type" in expected:
            verify(expected["content_type"], kind)
        for assertion in expected.get("fields", ()):
            path = assertion["path"]
            actual = read_field(body, path)
            if "equals" in assertion:
                target = resolve(assertion["equals"], inputs)
                if type(actual) is not type(target) or actual != target:
                    raise AssertionError(f"Поле {display(path)}: ожидалось {display(target)}, получено {display(actual)}")
            if "linear" in assertion:
                rule = assertion["linear"]
                target = rule["offset"] + rule["factor"] * inputs[rule["input"]]
                if type(actual) is not type(target) or actual != target:
                    raise AssertionError(f"Поле {display(path)}: ожидалось {target}, получено {display(actual)}")
    return check


def http_cases(spec, gaps):
    validate_route(spec["route"])
    parameters = spec.get("parameters", {})
    valid_result = spec.get("expect")
    invalid_result = spec.get("reject")
    validate_expectation(valid_result)
    if invalid_result is not None:
        validate_expectation(invalid_result)
    variants = {field: input_variants(rule) for field, rule in parameters.items()}
    defaults = {field: variant[0] for field, variant in variants.items()}
    attempted = set()

    def make(inputs, expected, method):
        key = display(inputs)
        if key in attempted:
            return ()
        attempted.add(key)
        template = resolve(spec.get("body"), inputs)
        steps = (f"Отправить {spec.get('method', 'GET')} {spec['route']}",
                 f"Входные данные {display(inputs)}", f"Тело запроса {display(template)}")
        return (Case(identifier(spec["id"], inputs), "api", spec["title"], steps,
                     display(expected) if expected is not None else "Требуется уточнить результат",
                     spec.get("priority", "Средний"), http_check(spec, inputs, expected),
                     method, spec["id"]),)

    yield from make(defaults, valid_result, "Базовая функциональная проверка")
    for field, (_, positive, negative, boundaries) in variants.items():
        for value, valid in boundaries:
            yield from make(dict(defaults, **{field: value}), valid_result if valid else invalid_result,
                            "Граничные значения")
        for value in positive:
            yield from make(dict(defaults, **{field: value}), valid_result, "Классы эквивалентности")
        for value in negative:
            yield from make(dict(defaults, **{field: value}), invalid_result, "Отрицательная проверка")
    if invalid_result is None and any(negative or any(not valid for _, valid in boundaries)
                                      for _, _, negative, boundaries in variants.values()):
        gaps.append(f"{spec['id']}: для недопустимых входов требуется критерий reject.")
    if spec.get("pairwise"):
        domains = {field: [default, *positive, *(value for value, valid in rows if valid)]
                   for field, (default, positive, _, rows) in variants.items()}
        for inputs in pairwise(domains):
            yield from make(inputs, valid_result, "Попарное тестирование")


def browser_check(area, path, steps):
    def check(session):
        from playwright.sync_api import TimeoutError as BrowserTimeout, expect

        page = session.open(path)
        for action in steps:
            session.events.append({"area": area, "action": action})
            locator = page.locator(action["selector"]) if "selector" in action else None
            try:
                match action["action"]:
                    case "fill":
                        locator.fill(action["value"])
                    case "click":
                        locator.click()
                    case "press":
                        page.keyboard.press(action["value"])
                    case "reload":
                        page.reload()
                    case "text":
                        expect(locator).to_have_text(action["value"], timeout=3000)
                    case "visible":
                        expect(locator).to_be_visible(timeout=3000)
                    case "observe":
                        value = locator.inner_text()
                        session.events.append({"observed_text": value})
                        raise Observation("Текст элемента записан в журнал. Нужен критерий.")
            except BrowserTimeout as error:
                raise AssertionError(f"Действие не выполнено за отведённое время: {display(action)}") from error
    return check


def web_case(spec, path, steps, key, method, title=None):
    if not steps:
        raise ValueError(f"{spec['id']}: браузерный сценарий пуст")
    accepted = {"fill", "click", "press", "reload", "text", "visible", "observe"}
    for index, step in enumerate(steps):
        name = step["action"]
        if name not in accepted:
            raise ValueError(f"{spec['id']}: неизвестное браузерное действие {name!r}")
        if name in {"fill", "click", "text", "visible", "observe"} and not step.get("selector"):
            raise ValueError(f"{spec['id']}: действие {name} требует селектор")
        if name in {"fill", "press", "text"} and not isinstance(step.get("value"), str):
            raise ValueError(f"{spec['id']}: действие {name} требует строковое значение")
        if name == "observe" and index != len(steps) - 1:
            raise ValueError(f"{spec['id']}: наблюдение должно завершать сценарий")
    checks = [step for step in steps if step["action"] in {"text", "visible"}]
    if not checks and steps[-1]["action"] != "observe":
        raise ValueError(f"{spec['id']}: требуется проверяемый результат или действие observe")
    area = spec.get("area", "web")
    if area not in {"web", "game"}:
        raise ValueError(f"{spec['id']}: браузерная область должна быть web или game")
    return Case(identifier(spec["id"], key), area, title or spec["title"],
                (f"Открыть {path}", *(display(step) for step in steps)),
                " · ".join(display(step) for step in checks) or "Требуется уточнить результат",
                spec.get("priority", "Средний"), browser_check(area, path, steps),
                method, spec["id"])


def state_cases(spec, gaps):
    path = validate_route(spec.get("path", "/"))
    states = spec["states"]
    initial = spec["initial"]
    edges = spec["transitions"]
    ids = {edge["id"] for edge in edges}
    if len(ids) != len(edges) or initial not in states:
        raise ValueError(f"{spec['id']}: проверьте начальное состояние и уникальность переходов")
    for edge in edges:
        if edge["from"] not in states or edge["to"] not in states or not edge["steps"]:
            raise ValueError(f"{spec['id']}: у перехода {edge['id']} нужны известные состояния и действия")
    routes = {initial: []}
    queue = deque([initial])
    while queue:
        source = queue.popleft()
        for edge in edges:
            if edge["from"] == source and edge["to"] not in routes:
                routes[edge["to"]] = [*routes[source], edge]
                queue.append(edge["to"])
    for edge in edges:
        source = edge["from"]
        if source not in routes:
            gaps.append(f"{spec['id']}: переход {edge['id']} недостижим из {initial}.")
            continue
        def state_check(state):
            return {"action": "text", "selector": spec["selector"], "value": states[state]}

        steps = [*spec.get("setup", ()), state_check(initial)]
        for segment in [*routes[source], edge]:
            steps.extend([*segment["steps"], state_check(segment["to"])])
        title = f"{spec['title']} · {source} → {edge['to']} ({edge['id']})"
        yield web_case(spec, path, steps, edge["id"], "Переходы между состояниями", title)


def plan(profile):
    specs = profile["requirements"]
    ids = {spec["id"] for spec in specs}
    if not specs or len(ids) != len(specs):
        raise ValueError("Укажите хотя бы одно требование, каждому нужен уникальный ID")
    cases = []
    gaps = list(profile.get("coverage_gaps", ()))
    for spec in specs:
        match spec["type"]:
            case "http":
                cases.extend(http_cases(spec, gaps))
            case "browser":
                steps = spec["steps"]
                cases.append(web_case(spec, validate_route(spec.get("path", "/")), steps, "workflow",
                                      "Сквозной сценарий" if steps and steps[-1]["action"] != "observe"
                                      else "Исследовательское наблюдение"))
            case "state":
                cases.extend(state_cases(spec, gaps))
            case "manual":
                gaps.append(f"{spec['id']}: {spec['title']}. {spec['reason']}")
            case unknown:
                raise ValueError(f"{spec['id']}: неизвестный тип {unknown!r}")
    return cases, gaps
