"""Send one sample open and one sample close alert, built by the bot's own code. No broker access, no orders."""
import sys
from datetime import date
import master_bot as M
import telegram_alerts as T


class NoBroker:
    dry = False
    base = "paper"


bot = M.Bot(NoBroker(), date(2026, 12, 22))
if not bot.alerts.on: sys.exit("Telegram secrets are missing")
token, chat = bot.alerts.token, bot.alerts.chat


def send(text):
    text = "SAMPLE, not a real trade\n" + text
    ok, reason, _ = T._send(token, chat, text)
    if not ok: sys.exit(f"Not sent ({reason})")
    print(text + "\n-- accepted by Telegram\n")


bot.alerts.send = send
sym = "XSP261222C00725000"
bot.alert(lambda: bot.entry_text("r15 " + sym, "buy", 1, 9.30))
bot.st["r15"] = dict(symbol=sym, up=True)
bot.alert(lambda: bot.exit_text(bot.trio_name("r15"), 1, 9.30, 10.45, 115.0))
