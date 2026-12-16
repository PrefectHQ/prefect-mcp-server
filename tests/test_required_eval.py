from pathlib import Path

import pytest

from evals.check_required import check_global_capacity


@pytest.mark.parametrize(
    "results",
    [[], ["<skipped/>"], ["<failure/>"], ["<error/>"], ["", ""]],
)
def test_required_eval_must_pass_once(tmp_path: Path, results: list[str]):
    report = tmp_path / "results.xml"
    cases = "".join(
        f'<testcase classname="evals.test_global_concurrency_limits" '
        f'name="test_agent_checks_global_capacity">{result}</testcase>'
        for result in results
    )
    report.write_text(f"<testsuite>{cases}</testsuite>")
    with pytest.raises(SystemExit, match="must run and pass"):
        check_global_capacity(report)


def test_other_failures_remain_advisory(tmp_path: Path):
    report = tmp_path / "results.xml"
    report.write_text(
        """<testsuites><testsuite>
        <testcase classname="evals.test_global_concurrency_limits" name="test_agent_checks_global_capacity"/>
        <testcase classname="evals.test_other" name="test_other"><failure/></testcase>
        </testsuite></testsuites>"""
    )
    check_global_capacity(report)
