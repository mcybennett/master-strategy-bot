"""A pretend Webull paper account behind the same client calls, answering in Webull's own format."""
import json


class Answer:
    def __init__(self, data, status=200):
        self.data, self.status_code, self.text = data, status, json.dumps(data)
        self.content = self.text.encode()

    def json(self):
        return json.loads(self.text)


class ServerError(Exception):
    """Like the client's ServerException."""

    def __init__(self, status, code="ERR"):
        self.http_status, self.error_code, self.error_msg = status, code, "no"


class FakeWebull:
    """`market(symbol)` gives the price now. Implements account_v2 and order_v3 in one object."""

    def __init__(self, market, clock, start=1_000_000.0):
        self.account_v2 = self.order_v3 = self
        self.market, self.clock, self.cash, self.pos, self.sent = market, clock, start, {}, {}
        self.wild_sign = False       # True: shorts come back as a plain positive number
        self.fail_after_accept = 0   # the next N orders are accepted, then FAILED
        self.refuse = lambda body: None
        self.lose_answers = 0        # the next N orders arrive, but the answer is lost
        self.never_fill = False
        self.history_empty = False   # Webull's list runs behind

    def value(self):
        return self.cash + sum(q * self.market(s) * (100 if len(s) > 10 else 1) for s, q in self.pos.items())

    def get_account_list(self):
        return Answer([{"account_id": "C1", "account_label": "Individual Cash", "account_type": "CASH"},
                       {"account_id": "M1", "account_label": "Individual Margin", "account_type": "MARGIN"},
                       {"account_id": "F1", "account_label": "Futures", "account_type": "MARGIN"}])

    def get_account_balance(self, account):
        assert account == "M1"
        return Answer({"total_net_liquidation_value": f"{self.value():.2f}", "total_cash_balance": str(self.cash)})

    def get_account_position(self, account):
        out = []
        for s, q in self.pos.items():
            p = {"position_id": "1", "quantity": str(abs(q) if self.wild_sign else q), "cost_price": "1.00", "symbol": s,
                 "instrument_type": "EQUITY"}
            if len(s) > 10:
                root = s[:-15]
                p.update(symbol="SPX" if root == "SPXW" else root, instrument_type="OPTION", option_strategy="SINGLE",
                         legs=[{"symbol": "SPX" if root == "SPXW" else root, "option_type": "CALL" if s[-9] == "C" else "PUT",
                                "option_exercise_price": str(int(s[-8:]) / 1000),
                                "option_expire_date": f"20{s[-15:-13]}-{s[-13:-11]}-{s[-11:-9]}"}])
            out.append(p)
        return Answer(out)

    def place_order(self, account, orders):
        (b,) = orders
        cid = b["client_order_id"]
        assert account == "M1" and len(cid) <= 32 and cid not in self.sent, "same id sent twice"
        why = self.refuse(b)
        if why:
            raise ServerError(417, why)
        if b.get("legs"):
            (leg,) = b["legs"]
            y, m, d = leg["option_expire_date"].split("-")
            sym = f"{leg['symbol']}{y[2:]}{m}{d}{leg['option_type'][0]}{round(float(leg['strike_price']) * 1000):08d}"
            mult = 100
        else:
            sym, mult = b["symbol"], 1
        held = self.pos.get(sym, 0)
        q = int(b["quantity"])
        assert b["side"] != "SELL" or held >= q, "sold more than held without SHORT"
        assert b["side"] != "SHORT" or held <= 0, "SHORT while long"
        o = {"client_order_id": cid, "order_id": f"W{len(self.sent)}", "symbol": sym if mult == 1 else leg["symbol"],
             "side": b["side"], "status": "SUBMITTED", "total_quantity": f"{q:.5f}", "filled_quantity": "0",
             "place_time_at": self.clock().isoformat(), "legs": b.get("legs")}
        self.sent[cid] = o
        if self.fail_after_accept:
            self.fail_after_accept -= 1
            o["status"] = "FAILED"
        elif not self.never_fill:
            px = float(b.get("limit_price") or self.market(sym))
            sign = 1 if b["side"] == "BUY" else -1
            self.cash -= sign * q * px * mult
            self.pos[sym] = held + sign * q
            if not self.pos[sym]:
                del self.pos[sym]
            o.update(status="FILLED", filled_quantity=f"{q:.5f}", filled_price=str(px), filled_time_at=self.clock().isoformat())
        if self.lose_answers:
            self.lose_answers -= 1
            raise ConnectionError("lost")
        return Answer({"client_order_id": cid, "order_id": o["order_id"]})

    def group(self, o):
        return {"client_order_id": o["client_order_id"], "combo_type": "NORMAL", "orders": [o]}

    def get_order_detail(self, account, cid):
        if cid not in self.sent:
            raise ServerError(417, "ORDER_NOT_FOUND")
        return Answer(self.group(self.sent[cid]))

    def list_order_history(self, account, pagination_key=None):
        return Answer({"data": [] if self.history_empty else [self.group(o) for o in self.sent.values()]})

    def cancel_order(self, account, cid):
        if self.sent[cid]["status"] == "SUBMITTED":
            self.sent[cid]["status"] = "CANCELLED"
        return Answer({"client_order_id": cid})
