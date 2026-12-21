from pathlib import Path

import pytest

CONFTEST = Path(__file__).with_name("conftest.py").read_text()
EMPTY = {"test_empty.py": "def helper():\n    return 1\n"}
SKIPPED = "import pytest\n\n@pytest.mark.skip\ndef test_x():\n    pass\n"
ALL_SKIPPED = {"test_skipped.py": SKIPPED, "live/test_live_claude.py": SKIPPED}
XDIST = ("-n", "2")  # the controller must see what every worker ran


@pytest.mark.parametrize(
    ("files", "args", "bad"),
    [
        ({}, (), None),
        ({}, XDIST, None),
        (EMPTY, (), "test_empty.py"),
        (EMPTY, XDIST, "test_empty.py"),
        (ALL_SKIPPED, (), "test_skipped.py"),
        (ALL_SKIPPED, XDIST, "test_skipped.py"),
        (EMPTY, ("tests",), "test_empty.py"),
        ({"live/test_live_claude.py": "X = 1\n"}, (), "live/test_live_claude.py"),
    ],
)
def test_a_full_run_fails_when_a_test_file_ran_nothing(pytester, files, args, bad):
    pytester.makepyprojecttoml('[tool.pytest.ini_options]\ntestpaths = ["tests"]\n')
    tests = pytester.mkdir("tests")
    files = {"conftest.py": CONFTEST, "test_ok.py": "def test_ok():\n    pass\n", **files}
    for name, text in files.items():
        (tests / name).parent.mkdir(exist_ok=True)
        (tests / name).write_text(text)

    result = pytester.runpytest_subprocess(*args)

    assert result.ret == (1 if bad else 0)
    if bad:
        result.stdout.fnmatch_lines([f"*did not run: tests/{bad}"])
