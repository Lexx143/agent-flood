import io
import json
import subprocess
import sys
from pathlib import Path

import pytest
from agent_flood.delegation import council, friend, invoke
from agent_flood.demo import main


def test_demo(capsys):
    main()
    assert "Pending: 0" in capsys.readouterr().out


@pytest.fixture
def args(tmp_path, monkeypatch):
    sample = Path(__file__).parents[1] / "examples" / "review.py"
    f = tmp_path / "config.json"
    f.write_text(json.dumps({k: [sys.executable, str(sample), k] for k in ["writer", "tester", "editor"]}))
    monkeypatch.setattr(sys, "stdin", io.StringIO("Is this a question?"))
    return ["--config", str(f)]


def test_friend(args, capsys):
    friend(args + ["writer"])
    assert capsys.readouterr().out.strip() == "Words: 4"


def test_council(args, capsys):
    council(args + ["writer", "tester", "--lead", "editor"])
    assert json.loads(capsys.readouterr().out) == {
        "writer": "Words: 4",
        "tester": "Question mark: yes",
        "editor": "Received reviews: 2",
    }


@pytest.mark.parametrize("names", [["writer"], ["writer", "writer"], ["writer", "unknown"]])
def test_reject_bad_reviewers(args, names):
    with pytest.raises(SystemExit) as exc:
        council(args + names)
    assert exc.value.code == 2


def test_task_passed_on_stdin():
    text = "review 'quoted' input\nи ещё строка"
    assert invoke([sys.executable, "-c", "import sys;print(sys.stdin.read())"], text, 5) == text


def test_reject_timeout():
    with pytest.raises(subprocess.TimeoutExpired):
        invoke([sys.executable, "-c", "import time;time.sleep(5)"], "test", 0.1)
