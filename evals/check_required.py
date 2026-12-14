"""Enforce the required agent scenario in the existing pytest JUnit report."""

from pathlib import Path
from xml.etree import ElementTree


def check_global_capacity(report: Path) -> None:
    cases = [
        case
        for case in ElementTree.parse(report).iter("testcase")
        if case.get("classname") == "evals.test_global_concurrency_limits"
        and case.get("name") == "test_agent_checks_global_capacity"
    ]
    if len(cases) != 1 or any(
        child.tag in {"failure", "error", "skipped"} for child in cases[0]
    ):
        raise SystemExit("The global concurrency eval must run and pass exactly once.")


if __name__ == "__main__":
    check_global_capacity(Path("evals-results.xml"))
