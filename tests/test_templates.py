from pathlib import Path

import cfnlint
import pytest


@pytest.mark.parametrize("path", sorted(Path("infra").glob("*.yaml")), ids=lambda path: path.name)
def test_cloudformation_accepts_the_template(path):
    problems = cfnlint.lint_file(path)
    assert not problems, "\n".join(str(problem) for problem in problems)
