"""The fault tests (CH-1 to CH-5 of the PRD) carry `@pytest.mark.chaos("CH-n")`.

After a run that included any of them, a summary per fault test is printed (`make chaos`).
"""

from __future__ import annotations

from collections import defaultdict

import pytest

_FAULT: dict[str, str] = {}
_OUTCOMES: dict[str, dict[str, str]] = defaultdict(dict)


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    for item in items:
        if (marker := item.get_closest_marker("chaos")) is not None:
            _FAULT[item.nodeid] = str(marker.args[0])


def pytest_runtest_logreport(report: pytest.TestReport) -> None:
    fault = _FAULT.get(report.nodeid)
    if fault is None:
        return
    if report.when == "call" or report.outcome != "passed":
        _OUTCOMES[fault][report.nodeid] = report.outcome


def pytest_terminal_summary(terminalreporter: pytest.TerminalReporter) -> None:
    if not _OUTCOMES:
        return
    terminalreporter.section("fault tests")
    for fault in sorted(_OUTCOMES):
        outcomes = list(_OUTCOMES[fault].values())
        counts = ", ".join(
            f"{outcomes.count(o)} {o}" for o in ("passed", "failed", "skipped") if o in outcomes
        )
        terminalreporter.write_line(
            f"{fault}: {'ok' if set(outcomes) <= {'passed'} else 'NOT OK'} ({counts})"
        )
