"""A small simulated Kalshi Trade API v2, built from Kalshi's published OpenAPI spec.

Checks request signatures (RSA-PSS over timestamp + method + path) and enforces the rules the
bot depends on: V2 order shape, price grid, post-only crosses, IOC matching, order groups,
expirations, netting cash, per-shard balances. Test hooks under /_sim/ let tests fill resting
orders or make the next order request "time out" after it was actually accepted.
"""
import base64
import time
import uuid

from aiohttp import web
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric import padding

PREFIX = "/trade-api/v2"


class MockKalshi:
    def __init__(self, public_key, key_id="test-key"):
        self.pub, self.key_id = public_key, key_id
        now = int(time.time())
        self.open, self.close = now - 200, now + 700          # always mid-window, independent of the clock
        self.ticker = "KXBTC15M-TEST-00"
        self.yes_bids = {0.45: 100.0, 0.44: 200.0}      # YES bids
        self.no_bids = {0.53: 100.0, 0.52: 200.0}       # NO bids -> YES asks at 0.47, 0.48
        self.shards = {0: 100.0, 2: 0.0}
        self.orders, self.fills, self.groups, self.trades = {}, [], {}, []
        self.fail_next = None
        self.requests = []

    # ---------- helpers ----------
    def err(self, status, code, details=""):
        return web.json_response({"error": {"code": code, "message": code.replace("_", " "), "details": details}},
                                 status=status)

    def check_auth(self, request):
        h = request.headers
        if h.get("KALSHI-ACCESS-KEY") != self.key_id:
            return False
        ts = h.get("KALSHI-ACCESS-TIMESTAMP", "0")
        if abs(int(ts) / 1000 - time.time()) > 10:
            return False
        msg = (ts + request.method + request.path).encode()
        try:
            self.pub.verify(base64.b64decode(h.get("KALSHI-ACCESS-SIGNATURE", "")), msg,
                            padding.PSS(mgf=padding.MGF1(hashes.SHA256()), salt_length=padding.PSS.DIGEST_LENGTH),
                            hashes.SHA256())
            return True
        except Exception:
            return False

    def market_json(self):
        return {"ticker": self.ticker, "open_time": _iso(self.open), "close_time": _iso(self.close),
                "floor_strike": 59000.0, "exchange_index": 2, "status": "active",
                "price_ranges": [{"start": "0.0000", "end": "0.1000", "step": "0.0010"},
                                 {"start": "0.1000", "end": "0.9000", "step": "0.0100"},
                                 {"start": "0.9000", "end": "1.0000", "step": "0.0010"}]}

    def on_grid(self, p):
        step = 0.001 if p < 0.1 or p >= 0.9 else 0.01
        return 0 < p < 1 and abs(p / step - round(p / step)) < 1e-6

    def resting(self):
        now = time.time()
        for o in self.orders.values():
            if o["status"] == "resting" and o.get("expiration_time") and now >= o["expiration_time"]:
                o["status"] = "canceled"
        return [o for o in self.orders.values() if o["status"] == "resting"]

    def add_fill(self, o, count, yes_price, taker):
        fee = round(0.07 * count * yes_price * (1 - yes_price), 4) if taker else 0.0
        side_price = yes_price if o["book_side"] == "bid" else 1 - yes_price
        self.shards[2] -= count * side_price + fee
        self.fills.append({"fill_id": uuid.uuid4().hex, "trade_id": "t", "order_id": o["order_id"], "ticker": o["ticker"],
                           "market_ticker": o["ticker"], "book_side": o["book_side"],
                           "outcome_side": "yes" if o["book_side"] == "bid" else "no", "count_fp": f"{count:.2f}",
                           "yes_price_dollars": f"{yes_price:.4f}", "no_price_dollars": f"{1 - yes_price:.4f}",
                           "is_taker": taker, "fee_cost": f"{fee:.4f}", "created_time": _iso(time.time()),
                           "ts": int(time.time())})
        o["fill"] += count
        o["remaining"] -= count
        if o["remaining"] <= 1e-9:
            o["status"] = "executed"
        g = self.groups.get(o.get("order_group_id"))
        if g is not None:
            g["fills"].append((time.time(), count))
            recent = sum(c for t, c in g["fills"] if time.time() - t < 15)
            if recent > g["limit"]:
                g["triggered"] = True
                for x in self.resting():
                    if x.get("order_group_id") == o.get("order_group_id"):
                        x["status"] = "canceled"
        return fee

    def order_view(self, o):
        return {"order_id": o["order_id"], "client_order_id": o["client_order_id"], "ticker": o["ticker"],
                "book_side": o["book_side"], "status": o["status"], "yes_price_dollars": f"{o['yes_price']:.4f}",
                "fill_count_fp": f"{o['fill']:.2f}", "remaining_count_fp": f"{o['remaining']:.2f}",
                "order_group_id": o.get("order_group_id")}

    # ---------- routes ----------
    def app(self):
        app = web.Application(middlewares=[self.middleware])
        r = app.router
        r.add_get(PREFIX + "/exchange/status", lambda q: web.json_response({"exchange_active": True, "trading_active": True}))
        r.add_get(PREFIX + "/series/KXBTC15M", lambda q: web.json_response({"series": {"fee_type": "quadratic", "fee_multiplier": 1}}))
        r.add_get(PREFIX + "/markets", lambda q: web.json_response({"markets": [self.market_json()]}))
        r.add_get(PREFIX + "/markets/trades", lambda q: web.json_response({"trades": self.trades}))
        r.add_get(PREFIX + "/markets/{t}", lambda q: web.json_response({"market": self.market_json()}))
        r.add_get(PREFIX + "/markets/{t}/orderbook", self.orderbook)
        r.add_get(PREFIX + "/portfolio/balance", self.balance)
        r.add_get(PREFIX + "/portfolio/positions", lambda q: web.json_response({"market_positions": []}))
        r.add_get(PREFIX + "/portfolio/fills", self.get_fills)
        r.add_get(PREFIX + "/portfolio/orders", self.get_orders)
        r.add_get(PREFIX + "/portfolio/orders/{id}", self.get_order)
        r.add_post(PREFIX + "/portfolio/events/orders", self.create)
        r.add_delete(PREFIX + "/portfolio/events/orders/batched", self.cancel_batch)
        r.add_delete(PREFIX + "/portfolio/events/orders/{id}", self.cancel)
        r.add_post(PREFIX + "/portfolio/order_groups/create", self.create_group)
        r.add_post(PREFIX + "/portfolio/intra_exchange_instance_transfer", self.transfer)
        r.add_post("/_sim/fill_resting", self.sim_fill)
        r.add_post("/_sim/fail_next", self.sim_fail)
        r.add_post("/_sim/legacy", lambda q: web.json_response({}))
        r.add_post(PREFIX + "/portfolio/orders", lambda q: self.err(410, "deprecated_v1_order_endpoint"))
        return app

    @web.middleware
    async def middleware(self, request, handler):
        self.requests.append((request.method, request.path))
        if request.path.startswith(PREFIX + "/portfolio") and not self.check_auth(request):
            return self.err(401, "unauthorized")
        return await handler(request)

    async def orderbook(self, q):
        return web.json_response({"orderbook_fp": {
            "yes_dollars": [[f"{p:.4f}", f"{s:.2f}"] for p, s in sorted(self.yes_bids.items())],
            "no_dollars": [[f"{p:.4f}", f"{s:.2f}"] for p, s in sorted(self.no_bids.items())]}})

    async def balance(self, q):
        total = sum(self.shards.values())
        return web.json_response({"balance": int(total * 100), "balance_dollars": f"{total:.4f}",
                                  "portfolio_value": int(total * 100),
                                  "balance_breakdown": [{"exchange_index": k, "balance": f"{v:.4f}"} for k, v in self.shards.items()]})

    async def get_fills(self, q):
        mt = int(q.query.get("min_ts", 0))
        return web.json_response({"fills": [f for f in self.fills if f["ts"] >= mt], "cursor": ""})

    async def get_orders(self, q):
        rest = self.resting()
        if q.query.get("ticker"):
            rest = [o for o in rest if o["ticker"] == q.query["ticker"]]
        return web.json_response({"orders": [self.order_view(o) for o in rest], "cursor": ""})

    async def get_order(self, q):
        self.resting()
        o = self.orders.get(q.match_info["id"])
        return web.json_response({"order": self.order_view(o)}) if o else self.err(404, "not_found")

    async def create(self, q):
        b = await q.json()
        for f in ("ticker", "side", "count", "price", "time_in_force", "self_trade_prevention_type"):
            if f not in b:
                return self.err(400, "missing_parameters", f)
        if not isinstance(b["count"], str) or not isinstance(b["price"], str):
            return web.json_response({"code": "bad_request", "message": "bad request"}, status=400)
        if b["side"] not in ("bid", "ask"):
            return self.err(400, "invalid_order", "side")
        p, n = float(b["price"]), float(b["count"])
        if not self.on_grid(p):
            return self.err(400, "invalid_price")
        if b.get("post_only") and b["time_in_force"] != "good_till_canceled":
            return self.err(400, "Post_only_but_execution_type_can't_rest")
        gid = b.get("order_group_id")
        if gid and (gid not in self.groups):
            return self.err(404, "order_group_not_found")
        if gid and self.groups[gid]["triggered"]:
            return self.err(400, "exceeded_order_group_contracts_limit")
        if self.shards[2] < 1:
            return self.err(400, "insufficient_balance")
        best_yes_ask = 1 - max(self.no_bids) if self.no_bids else None
        best_yes_bid = max(self.yes_bids) if self.yes_bids else None
        crosses = (b["side"] == "bid" and best_yes_ask is not None and p >= best_yes_ask - 1e-9) or \
                  (b["side"] == "ask" and best_yes_bid is not None and p <= best_yes_bid + 1e-9)
        if b.get("post_only") and crosses:
            return self.err(400, "invalid_order", "post only cross")
        if any(o["client_order_id"] == b.get("client_order_id") for o in self.resting()):
            return self.err(409, "order_already_exists")
        o = {"order_id": uuid.uuid4().hex, "client_order_id": b.get("client_order_id", ""), "ticker": b["ticker"],
             "book_side": b["side"], "yes_price": p, "fill": 0.0, "remaining": n, "status": "resting",
             "order_group_id": gid, "expiration_time": b.get("expiration_time"), "tif": b["time_in_force"]}
        self.orders[o["order_id"]] = o
        fees = 0.0
        if crosses:                                       # match against the book
            book = self.no_bids if b["side"] == "bid" else self.yes_bids
            for lvl in sorted(book, reverse=True):
                yes_px = 1 - lvl if b["side"] == "bid" else lvl
                if (b["side"] == "bid" and yes_px > p + 1e-9) or (b["side"] == "ask" and yes_px < p - 1e-9) or o["remaining"] <= 0:
                    break
                take = min(book[lvl], o["remaining"])
                fees += self.add_fill(o, take, yes_px, taker=True)
                book[lvl] -= take
                if book[lvl] <= 0:
                    del book[lvl]
        if b["time_in_force"] == "immediate_or_cancel" and o["status"] == "resting":
            o["status"] = "canceled" if o["fill"] == 0 else "executed"
            o["remaining"] = 0.0
        resp = {"order_id": o["order_id"], "client_order_id": o["client_order_id"], "fill_count": f"{o['fill']:.2f}",
                "remaining_count": f"{o['remaining']:.2f}", "ts_ms": int(time.time() * 1000)}
        if o["fill"]:
            fills = [f for f in self.fills if f["order_id"] == o["order_id"]]
            resp["average_fill_price"] = f"{sum(float(f['yes_price_dollars']) * float(f['count_fp']) for f in fills) / o['fill']:.6f}"
            resp["average_fee_paid"] = f"{fees / o['fill']:.6f}"
        if self.fail_next:
            status, self.fail_next = self.fail_next, None
            return self.err(status, "service_unavailable")
        return web.json_response(resp, status=201)

    async def cancel(self, q):
        if not q.query.get("market_ticker"):
            return self.err(404, "not_found", "wrong shard")      # real Kalshi needs routing info
        o = self.orders.get(q.match_info["id"])
        if not o or o["status"] != "resting":
            return self.err(404, "not_found")
        o["status"] = "canceled"
        return web.json_response({"order_id": o["order_id"], "reduced_by": f"{o['remaining']:.2f}", "ts_ms": 0})

    async def cancel_batch(self, q):
        out = []
        for item in (await q.json())["orders"]:
            o = self.orders.get(item["order_id"])
            if o and o["status"] == "resting" and item.get("market_ticker"):
                o["status"] = "canceled"
                out.append({"order_id": o["order_id"], "reduced_by": f"{o['remaining']:.2f}"})
            else:
                out.append({"order_id": item["order_id"], "reduced_by": "0.00", "error": {"code": "not_found"}})
        return web.json_response({"orders": out})

    async def create_group(self, q):
        b = await q.json()
        gid = uuid.uuid4().hex
        self.groups[gid] = {"limit": b["contracts_limit"], "fills": [], "triggered": False, "shard": b.get("exchange_index")}
        return web.json_response({"order_group_id": gid, "subaccount": 0}, status=201)

    async def transfer(self, q):
        b = await q.json()
        amt = b["amount"] / 10000
        if self.shards.get(b["source_exchange_shard"], 0) < amt:
            return self.err(400, "insufficient_balance")
        self.shards[b["source_exchange_shard"]] -= amt
        self.shards[b["destination_exchange_shard"]] = self.shards.get(b["destination_exchange_shard"], 0) + amt
        return web.json_response({"transfer_id": uuid.uuid4().hex})

    async def sim_fill(self, q):
        """A seller hits every resting bid (Up bids and Down bids) in full."""
        for o in self.resting():
            self.add_fill(o, o["remaining"], o["yes_price"], taker=False)
        return web.json_response({"ok": True})

    async def sim_fail(self, q):
        self.fail_next = (await q.json()).get("status", 503)
        return web.json_response({"ok": True})


def _iso(ts):
    return time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime(ts))
