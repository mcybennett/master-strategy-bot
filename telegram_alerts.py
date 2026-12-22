"""Telegram message for every trade the bot opens or closes.

Messages go through a queue to a background thread, so a slow or broken Telegram can never
delay an order or stop the bot. Off unless TELEGRAM_BOT_TOKEN and TELEGRAM_CHAT_ID are both set.
Errors are logged without the request URL, because the URL contains the token and logs/ is public.

    python telegram_alerts.py    # send one test message
"""
import atexit, logging, os, queue, sys, threading, time
import requests

log = logging.getLogger("bot")
TRIES, TIMEOUT, FLUSH_S = 3, 10, 20


def _send(token, chat, text):
    """One attempt. Returns (ok, reason, seconds to wait before a retry or None if retrying is useless)."""
    try:
        r = requests.post(f"https://api.telegram.org/bot{token}/sendMessage",
                          json={"chat_id": chat, "text": text}, timeout=TIMEOUT)
    except Exception as e:
        return False, type(e).__name__, 3
    if r.status_code == 200:
        return True, "", None
    reason = {400: "HTTP 400: wrong chat ID, or you have not pressed Start in your bot's chat",
              401: "HTTP 401: wrong bot token", 404: "HTTP 404: wrong bot token",
              403: "HTTP 403: the bot is blocked or was never started in Telegram",
              }.get(r.status_code, f"HTTP {r.status_code}")
    if r.status_code == 429:
        try: wait = min(int(r.json()["parameters"]["retry_after"]), 30)
        except Exception: wait = 5
        return False, reason, wait
    return False, reason, 3 if r.status_code >= 500 else None


class Alerts:
    def __init__(self, enabled=True):
        self.token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
        self.chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
        self.on = bool(enabled and self.token and self.chat)
        if self.on:
            self.q = queue.Queue()
            threading.Thread(target=self._work, daemon=True).start()
            atexit.register(self.flush)

    def send(self, text):
        """Queue a message and return immediately."""
        if self.on: self.q.put(text)

    def _work(self):
        while True:
            text = self.q.get()
            try:
                for i in range(TRIES):
                    ok, reason, wait = _send(self.token, self.chat, text)
                    if ok: break
                    if wait is None or i == TRIES - 1:
                        log.warning("Telegram alert not sent (%s)", reason); break
                    time.sleep(wait)
            except Exception as e:
                log.warning("Telegram alert not sent (%s)", type(e).__name__)
            finally:
                self.q.task_done()

    def flush(self, seconds=FLUSH_S):
        """At exit, give queued messages a limited time to go out."""
        end = time.time() + seconds
        while self.on and self.q.unfinished_tasks and time.time() < end: time.sleep(0.1)


if __name__ == "__main__":
    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    missing = [n for n, v in (("TELEGRAM_BOT_TOKEN", token), ("TELEGRAM_CHAT_ID", chat)) if not v]
    if missing: sys.exit("Missing GitHub secret: " + ", ".join(missing))
    ok, reason, _ = _send(token, chat, "✅ Test: your trading bot can message you here. You'll get an alert for every trade.")
    if not ok: sys.exit(f"Telegram test failed ({reason})")
    print("Test message sent. Check Telegram.")
