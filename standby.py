"""Lets the afternoon run get its GitHub machine early and wait until the morning run is done.

On Dec 30 2026 GitHub took 98 minutes to give the queued afternoon runs a machine, and three QQQ checks
were missed. Now the morning and afternoon runs are in separate queues: the afternoon run starts about
an hour early and waits here. Only one of the two trades at a time.

    python standby.py morning|afternoon    # exit code 0: go ahead, 3: another run has this covered

It reads the workflow's own runs from GitHub (needs GITHUB_TOKEN with actions: read). A run's part is the
last word of its title, set by `run-name` in the workflow file.
"""
import datetime as dt
import os
import sys
import time
from zoneinfo import ZoneInfo

import requests

ET = ZoneInfo("America/New_York")
POLL = 10             # seconds between looks at GitHub
BLIND_UNTIL = (13, 2) # ET. If GitHub can't be read, the afternoon run starts now: the morning run is done by then.


def running(part):
    """True if another run of this workflow for `part` is on a machine now, False if not, None if unknown."""
    repo, token, me = (os.environ.get(k) for k in ("GITHUB_REPOSITORY", "GITHUB_TOKEN", "GITHUB_RUN_ID"))
    flow = os.environ.get("GITHUB_WORKFLOW_REF", "").split("@")[0].split("/")[-1]
    if not (repo and token and me and flow):
        return None
    try:
        r = requests.get(f"https://api.github.com/repos/{repo}/actions/workflows/{flow}/runs",
                         params={"status": "in_progress", "per_page": 50}, timeout=10,
                         headers={"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"})
        r.raise_for_status()
        others = [x["display_title"].split()[-1] for x in r.json()["workflow_runs"] if str(x["id"]) != me]
        # A title without a part is a run from before this file existed: it trades at once, like a morning run.
        return any((x == "afternoon") == (part == "afternoon") for x in others)
    except Exception as e:
        print(f"GitHub's list of runs could not be read ({type(e).__name__})", flush=True)
        return None


def wait(part, now=lambda: dt.datetime.now(ET), sleep=time.sleep):
    """True: go ahead. False: leave it to the other run."""
    if part == "morning":
        # Also the spare morning run, which starts when the first one ends.
        if running("afternoon"):
            print("the afternoon run is already on: nothing to do")
            return False
        return True
    clear = 0
    while clear < 2:   # twice in a row, so one odd answer can't start a second bot
        busy = running("morning")
        if busy is None:
            clear = 2 if (now().hour, now().minute) >= BLIND_UNTIL else 0
        else:
            clear = 0 if busy else clear + 1
        if clear < 2:
            sleep(POLL)
    print("the morning run is done: going ahead", flush=True)
    return True


if __name__ == "__main__":
    sys.exit(0 if wait(sys.argv[1]) else 3)
