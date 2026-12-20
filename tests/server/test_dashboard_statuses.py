"""The dashboard's JavaScript compares task statuses as plain strings; check them against TaskStatus.

No type checker reads the dashboard, so a misspelled status there silently never matches.
These tests read the scripts as text: they know the forms the dashboard uses
(`task.status === 'queued'`, `[...].includes(task.status)` and `const *_STATUSES = [...]`)
and fail on a status comparison written any other way, so the scan cannot quietly miss one.
The badge class the dashboard builds from a status (`badge-<status>`) must be styled too.
"""

import re
from pathlib import Path
from typing import get_args

import pytest

from server import task as task_module
from server.task import TaskStatus

JS_DIR = Path(__file__).resolve().parent.parent.parent / "server" / "static" / "js"
CSS_PATH = JS_DIR.parent / "css" / "style.css"
EVERY_STATUS = set(get_args(TaskStatus))

# A task's status: the dashboard names a task `task`, or `t` in callbacks.
_STATUS = r"\b(?:t|task)\.status\b"
_LITERAL = r"""(['"`])((?:(?!\1).)*)\1"""
_EQUALS = r"[!=]==?"
# Separate patterns, so each literal is group 2 and its closing quote can refer back to group 1.
_STATUS_FIRST = re.compile(rf"{_STATUS}\s*{_EQUALS}\s*{_LITERAL}")
_LITERAL_FIRST = re.compile(rf"{_LITERAL}\s*{_EQUALS}\s*{_STATUS}")
_ANY_COMPARISON = re.compile(rf"{_STATUS}\s*{_EQUALS}|{_EQUALS}\s*{_STATUS}")
_ARRAY_INCLUDES = re.compile(rf"\[([^\[\]]*)\]\s*\.includes\(\s*{_STATUS}\s*\)")
_LIST_INCLUDES = re.compile(rf"\b[A-Z_]+_STATUSES\s*\.includes\(\s*{_STATUS}\s*\)")
_ANY_INCLUDES = re.compile(rf"\.includes\(\s*{_STATUS}\s*\)")
_STATUS_LIST = re.compile(r"^const ([A-Z_]+_STATUSES) = \[([^\]]*)\];", re.MULTILINE)
# Where the dashboard names a task's badge class after its status.
_STATUS_BADGE_CLASS = re.compile(r"`badge-\$\{(?:escapeHtml\()?task\.status\)?\}`")


def _line(source: str, index: int) -> int:
    return source.count("\n", 0, index) + 1


def _literals(text: str) -> list[str]:
    return [m.group(2) for m in re.finditer(_LITERAL, text)]


def compared_status_strings(source: str) -> list[tuple[int, str]]:
    """Every string a task status is compared with or looked up in, with its line."""
    found = [
        (_line(source, m.start()), m.group(2))
        for pattern in (_STATUS_FIRST, _LITERAL_FIRST)
        for m in pattern.finditer(source)
    ]
    for m in _ARRAY_INCLUDES.finditer(source):
        found += [(_line(source, m.start()), value) for value in _literals(m.group(1))]
    return found


def unrecognised_status_comparisons(source: str) -> list[tuple[int, str]]:
    """Status comparisons the scan cannot read, such as `task.status === someVariable`."""
    recognised = [
        m.span() for pattern in (_STATUS_FIRST, _LITERAL_FIRST, _ARRAY_INCLUDES, _LIST_INCLUDES) for m in pattern.finditer(source)
    ]
    unrecognised = []
    for pattern in (_ANY_COMPARISON, _ANY_INCLUDES):
        for m in pattern.finditer(source):
            if any(start <= m.start() and m.end() <= end for start, end in recognised):
                continue
            line_start = source.rfind("\n", 0, m.start()) + 1
            line_end = source.find("\n", m.end())
            line = source[line_start:len(source) if line_end == -1 else line_end]
            unrecognised.append((_line(source, m.start()), line.strip()))
    return unrecognised


def status_lists(source: str) -> dict[str, list[str]]:
    """The `const *_STATUSES = [...]` lists, with `...OTHER_STATUSES` spreads expanded."""
    lists: dict[str, list[str]] = {}
    for m in _STATUS_LIST.finditer(source):
        values = []
        for item in (part.strip() for part in m.group(2).split(",")):
            if not item:
                continue
            if item.startswith("..."):
                values += lists[item[3:]]
            else:
                literal = re.fullmatch(_LITERAL, item)
                assert literal, f"{m.group(1)} holds {item!r}, which is neither a string nor a spread list"
                values.append(literal.group(2))
        lists[m.group(1)] = values
    return lists


def styled_classes(css: str) -> set[str]:
    """Class names the stylesheet's selectors use; comments and declarations are left out."""
    css = re.sub(r"/\*.*?\*/", "", css, flags=re.DOTALL)
    # The text before each `{` is a selector list or an at-rule's prelude, never a declaration.
    preludes = " ".join(re.findall(r"([^{}]*)\{", css))
    return set(re.findall(r"\.(-?[_a-zA-Z][\w-]*)", preludes))


def _dashboard_sources() -> dict[str, str]:
    return {path.name: path.read_text(encoding="utf-8") for path in sorted(JS_DIR.glob("*.js"))}


def test_dashboard_status_lists_mirror_the_server():
    lists = {name: values for source in _dashboard_sources().values() for name, values in status_lists(source).items()}
    assert lists, "found no *_STATUSES lists; did the scan stop matching?"
    # Each list must have a set of the same name in server/task.py, with the same statuses.
    assert {name: set(values) for name, values in lists.items()} == {
        name: set(getattr(task_module, name, ())) for name in lists
    }


def test_dashboard_status_comparisons_use_known_statuses():
    compared = [
        (f"{name}:{line}", value)
        for name, source in _dashboard_sources().items()
        for line, value in compared_status_strings(source)
    ]
    assert compared, "found no status comparisons; did the scan stop matching?"
    assert [(where, value) for where, value in compared if value not in EVERY_STATUS] == []


def test_dashboard_status_comparisons_are_all_readable():
    unreadable = [
        (f"{name}:{line}", text)
        for name, source in _dashboard_sources().items()
        for line, text in unrecognised_status_comparisons(source)
    ]
    assert unreadable == []


def test_every_status_has_a_badge_style():
    sources = _dashboard_sources()
    assert any(_STATUS_BADGE_CLASS.search(source) for source in sources.values()), (
        "the dashboard no longer names a task's badge class badge-<status>; update this test to match"
    )
    classes = styled_classes(CSS_PATH.read_text(encoding="utf-8"))
    assert sorted(status for status in EVERY_STATUS if f"badge-{status}" not in classes) == []


@pytest.mark.parametrize(("source", "expected"), [
    ("if (task.status === 'queud') {", [(1, "queud")]),
    ("t => t.status !== \"paused\"", [(1, "paused")]),
    ("if ('failed' === task.status) {", [(1, "failed")]),
    ("['downloading', 'procesing'].includes(task.status)", [(1, "downloading"), (1, "procesing")]),
    ("\nif (task.title === 'queud') {", []),
    ("if (res.status === 404) {", []),
    ("LIVE_STATUSES.includes(t.status)", []),
])
def test_compared_status_strings(source, expected):
    assert compared_status_strings(source) == expected


@pytest.mark.parametrize(("source", "expected"), [
    ("if (task.status === 'queued') {", []),
    ("['paused', 'pausing'].includes(task.status)", []),
    ("FINAL_STATUSES.includes(t.status)", []),
    ("if (task.status === wanted) {", [(1, "if (task.status === wanted) {")]),
    ("\nwanted.includes(task.status)", [(2, "wanted.includes(task.status)")]),
    ("task.status === 'a' || task.status === b", [(1, "task.status === 'a' || task.status === b")]),
])
def test_unrecognised_status_comparisons(source, expected):
    assert unrecognised_status_comparisons(source) == expected


def test_status_lists_expand_spreads():
    source = "const A_STATUSES = ['downloading'];\nconst B_STATUSES = ['queued', ...A_STATUSES];\n"
    assert status_lists(source) == {"A_STATUSES": ["downloading"], "B_STATUSES": ["queued", "downloading"]}


def test_styled_classes_reads_only_selectors():
    css = """
    /* .badge-commented { color: red; } */
    .badge-a, .badge-b { background: url(img.badge-in-url.png); }
    @media (max-width: 40.5em) {
      .card > .badge-c:hover { color: red; }
    }
    """
    assert styled_classes(css) == {"badge-a", "badge-b", "card", "badge-c"}
