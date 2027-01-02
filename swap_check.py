"""Daily check for split-off share swaps in SEC filings. Sends a Telegram message. Never trades.

A split-off share swap: a company offers shares of a subsidiary in exchange for its own shares.
Holders of fewer than 100 shares are often accepted in full ("odd lots").
Every such offer starts with a Schedule TO-I filing, so this reads each day's new ones.

    python swap_check.py                 # check the days since the last run
    python swap_check.py --test          # send one test message, then check
    python swap_check.py --day 2026-09-14 --dry-run   # look at one past day, print only

Needs TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID and SEC_CONTACT (an email address the SEC asks every
automatic reader to give). All three are repository secrets. Never print them: this repo is public.
"""
import argparse, datetime as dt, html, json, os, pathlib, re, sys, time
import requests
from telegram_alerts import _send

STATE = pathlib.Path(os.environ.get("SWAP_STATE", "logs/swap_check/state.json"))
SEC = "https://www.sec.gov/Archives/"
MAX_DAYS = 30   # how far back to catch up after missed runs


class SecError(Exception):
    pass


def sec(path, limit=None):
    """Text of an SEC file, or None if it does not exist."""
    head = {"User-Agent": "share-swap-check " + os.environ["SEC_CONTACT"].strip()}
    if limit: head["Range"] = f"bytes=0-{limit}"
    why = ""
    for k in range(4):
        time.sleep(0.2 + 3 * k)
        try: r = requests.get(SEC + path, headers=head, timeout=40)
        except requests.RequestException as e: why = type(e).__name__; continue
        if r.status_code in (200, 206): return r.text
        # the SEC answers 403 both for a missing daily file and for a refused reader
        if r.status_code == 404 or (r.status_code == 403 and "AccessDenied" in r.text): return None
        why = f"HTTP {r.status_code}"
    raise SecError(why)


def new_offers(day):
    """(company, path) for each new Schedule TO-I filed that day. None if the SEC has no file for the day."""
    t = sec(f"edgar/daily-index/{day.year}/QTR{(day.month + 2) // 3}/form.{day:%Y%m%d}.idx")
    if t is None: return None
    out = {}
    for line in t.splitlines():
        m = re.match(r"SC TO-I\s+(.*?)\s{2,}(\d+)\s+\d{8}\s+(\S+)", line)
        if m: out.setdefault(m[3].rsplit("/", 1)[-1], (m[1], m[3]))   # one filing can list several companies
    return list(out.values())


SHARE = r"(?:common|ordinary|capital|class [a-c])\b[^.;]{0,40}\b(?:shares?|stock|units?)|shares of [^.;]{0,60}\bstock"
OTHER = r"\b(?:options?|warrants?|notes?|debentures?|bonds?|preferred|preference|depositary|awards?|appreciation|restricted|trust securities|cash|RSUs?|SARs?|LLC units|agreement)\b"


def find_swap(text):
    """The sentence that offers one company's shares for another's, or None."""
    t = html.unescape(re.sub(r"<[^>]+>", " ", text))
    t = re.sub(r"\s+", " ", t)
    t = re.sub(r"(?<=[\d$ ])\.(?=\d)", "\u2024", t)   # decimal points, put back below
    t = re.sub(r"(?<=\b[A-Z])\.|(?<=Inc)\.|(?<=Corp)\.|(?<=Co)\.|(?<=Ltd)\.", "", t)   # not sentence ends
    for m in re.finditer(r"\boffer(?:s|ing)?\b[^.;]{0,140}?\bto exchange\b(?! Act)([^.;]{20,900})", t, re.I):
        body = m[1]
        cut = re.search(r",?\s+for\s+(?:up to |any and all |all |outstanding |issued and outstanding |an aggregate of |[\d,]+ )*(?=[^.;]{0,40}?\b(?:shares|stock)\b)", body, re.I)
        if not cut: continue
        give, take = body[:cut.start()], body[cut.end():cut.end() + 130]
        if re.search(OTHER, give, re.I) or re.search(OTHER, take, re.I): continue
        if re.search(SHARE, give, re.I) and re.search(r"\b(?:shares|stock)\b", take, re.I): return m[0].strip()[:600].replace("\u2024", ".")
    return None


def message(company, path, sentence, text):
    odd = re.search(r"odd.?lot|fewer than 100 shares|less than 100 shares", text, re.I)
    lines = [f"New share swap: {company}", "", sentence[:420], "",
             "Small holders (under 100 shares): " + ("mentioned in the filing. Check the details." if odd else
             "not mentioned on the first page. Check the prospectus."),
             "", "Filing: " + SEC + path, "", "This is only an alert. Nothing was traded."]
    return "\n".join(lines)


def tell(text):
    token, chat = (os.environ.get(k, "").strip() for k in ("TELEGRAM_BOT_TOKEN", "TELEGRAM_CHAT_ID"))
    if not token or not chat: print("Telegram secrets are missing"); return False
    for _ in range(3):
        ok, reason, wait = _send(token, chat, text)
        if ok: return True
        print(f"Telegram message not sent ({reason})")
        if wait is None: return False
        time.sleep(wait)
    return False


def main():
    a = argparse.ArgumentParser()
    a.add_argument("--day"); a.add_argument("--dry-run", action="store_true"); a.add_argument("--test", action="store_true")
    a = a.parse_args()
    if a.test and not tell("Test: the daily share-swap check can reach you. It reads new SEC filings each weekday "
                           "and messages you only when a new swap opens or the check breaks. It never trades."):
        sys.exit("Test message failed")
    if not os.environ.get("SEC_CONTACT", "").strip():
        if not a.dry_run: tell("The daily share-swap check is not running yet: the repository secret SEC_CONTACT is missing.")
        sys.exit("The repository secret SEC_CONTACT is missing")
    state = json.loads(STATE.read_text()) if STATE.exists() else {}
    today = dt.datetime.now(dt.timezone.utc).date()
    if a.day: days = [dt.date.fromisoformat(a.day)]
    else:
        last = dt.date.fromisoformat(state.get("done_through", str(today - dt.timedelta(days=4))))
        first = max(last + dt.timedelta(days=1), today - dt.timedelta(days=MAX_DAYS))
        days = [first + dt.timedelta(days=i) for i in range((today - first).days)]   # up to yesterday
    sent, done, read = set(state.get("sent", [])), state.get("done_through"), 0
    try:
        for day in days:
            offers = new_offers(day) if day.weekday() < 5 else []
            if offers is None:
                # a holiday, or a file that is late: only skip it once it is clearly not coming
                print(day, "no SEC file")
                if (today - day).days < 4 and not a.day: break
                offers = []
            for company, path in offers:
                text = sec(path, 400_000); read += 1
                if text is None: raise SecError("a listed filing could not be opened")
                s = find_swap(text)
                if not s or path in sent: continue
                print(day, "SWAP", company, path)
                if a.dry_run: print(message(company, path, s, text)); continue
                if not tell(message(company, path, s, text)): sys.exit("Alert not delivered; will retry next run")
                sent.add(path)
            done = str(day)
    except SecError as e:
        print(f"SEC check failed ({e})")
        if not a.dry_run: tell("The daily share-swap check could not read the SEC's filings today. It will try again on the next run.")
        sys.exit(1)
    finally:
        if not a.dry_run and not a.day and done:
            STATE.parent.mkdir(parents=True, exist_ok=True)
            STATE.write_text(json.dumps({"done_through": done, "sent": sorted(sent)}, indent=1) + "\n")
    print(f"Read {read} new offer filings, {len(days)} days, done through {done}")


if __name__ == "__main__":
    main()
