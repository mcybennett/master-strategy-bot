"""The morning/afternoon hand-over. Usage: python -m pytest tests_sb"""
import datetime as dt
import os
import re
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import standby  # noqa: E402

FLOWS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".github", "workflows")


def afternoon(monkeypatch, answers, clock=dt.datetime(2026, 12, 31, 12, 20)):
    """Runs the afternoon wait. `answers`: what GitHub says each time (the last one repeats). Returns seconds waited."""
    answers, t = list(answers), [0]
    monkeypatch.setattr(standby, "running", lambda part: answers.pop(0) if len(answers) > 1 else answers[0])
    assert standby.wait("afternoon", now=lambda: clock + dt.timedelta(seconds=t[0]),
                        sleep=lambda s: t.__setitem__(0, t[0] + s))
    return t[0]


def test_afternoon_starts_soon_after_the_morning_run_ends(monkeypatch):
    assert afternoon(monkeypatch, [True] * 60 + [False]) == 610


def test_one_odd_answer_does_not_start_a_second_bot(monkeypatch):
    assert afternoon(monkeypatch, [True, False, True, True, False]) == 50


def test_afternoon_starts_alone_if_there_is_no_morning_run(monkeypatch):
    assert afternoon(monkeypatch, [False]) == 10


def test_without_github_the_afternoon_run_starts_after_the_usual_handover(monkeypatch):
    assert afternoon(monkeypatch, [None]) == 42 * 60


@pytest.mark.parametrize("other,go", [(True, False), (False, True), (None, True)])
def test_a_morning_run_leaves_it_to_an_afternoon_run(monkeypatch, other, go):
    monkeypatch.setattr(standby, "running", lambda part: other)
    assert standby.wait("morning") is go


def test_reads_the_runs_of_its_own_workflow(monkeypatch):
    class Answer:
        def raise_for_status(self): pass
        def json(self): return {"workflow_runs": [{"id": 1, "display_title": "Night & Day v2 bot morning"},
                                                  {"id": 9, "display_title": "Night & Day v2 bot afternoon"}]}
    seen = []
    monkeypatch.setattr(standby.requests, "get", lambda url, **kw: seen.append(url) or Answer())
    assert standby.running("morning") is None   # not on GitHub
    for k, v in dict(GITHUB_REPOSITORY="o/r", GITHUB_TOKEN="t", GITHUB_RUN_ID="9",
                     GITHUB_WORKFLOW_REF="o/r/.github/workflows/night-day.yml@refs/heads/main").items():
        monkeypatch.setenv(k, v)
    assert standby.running("morning") is True and standby.running("afternoon") is False   # not itself
    old = {"id": 2, "display_title": "Night & Day v2 bot (paper, shares the account with the SPY Trio bot)"}
    monkeypatch.setattr(Answer, "json", lambda self: {"workflow_runs": [old]})
    assert standby.running("morning") is True   # started before this change was merged
    assert seen[0].endswith("/repos/o/r/actions/workflows/night-day.yml/runs")


@pytest.mark.parametrize("name", ["night-day.yml", "master-bot.yml"])
def test_the_morning_times_match_everywhere(name):
    text = open(os.path.join(FLOWS, name)).read()
    crons = re.findall(r'- cron: "([^"]+)"', text)
    morning = [c for c in crons if int(c.split()[1]) < 15]
    assert len(morning) == 2 and len(crons) > 2
    for c in morning:
        assert text.count(f"github.event.schedule == '{c}'") == 3   # run-name, group, PART
    assert "actions: read" in text
