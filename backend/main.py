from fastapi import FastAPI, HTTPException, WebSocket, WebSocketDisconnect
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel
from typing import Optional, Dict
import json, asyncio, random, math, os, sqlite3, threading
from datetime import datetime, timedelta
import uuid

app = FastAPI(title="TradeVission API")
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_credentials=True, allow_methods=["*"], allow_headers=["*"])

DB_FILE = "tradevission.db"
db_lock = threading.Lock()

STOCKS = {
    "AAPL":  {"name": "Apple Inc.",       "base_price": 178.50, "sector": "Technology"},
    "GOOGL": {"name": "Alphabet Inc.",     "base_price": 141.80, "sector": "Technology"},
    "MSFT":  {"name": "Microsoft Corp.",   "base_price": 415.20, "sector": "Technology"},
    "TSLA":  {"name": "Tesla Inc.",        "base_price": 248.90, "sector": "Automotive"},
    "AMZN":  {"name": "Amazon.com Inc.",   "base_price": 186.70, "sector": "E-Commerce"},
    "NVDA":  {"name": "NVIDIA Corp.",      "base_price": 875.40, "sector": "Technology"},
    "META":  {"name": "Meta Platforms",    "base_price": 521.30, "sector": "Social Media"},
    "NFLX":  {"name": "Netflix Inc.",      "base_price": 628.50, "sector": "Streaming"},
}

stock_prices: Dict[str, float] = {}
price_history: Dict[str, list] = {}
connected_clients: list = []


def get_db():
    conn = sqlite3.connect(DB_FILE, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    return conn


def init_db():
    with db_lock:
        conn = get_db()
        conn.executescript("""
            CREATE TABLE IF NOT EXISTS users (
                id TEXT PRIMARY KEY,
                username TEXT NOT NULL,
                email TEXT UNIQUE NOT NULL,
                password TEXT NOT NULL,
                joined TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS portfolios (
                user_id TEXT PRIMARY KEY,
                cash REAL NOT NULL DEFAULT 100000.0,
                holdings TEXT NOT NULL DEFAULT '{}',
                realized_pnl REAL NOT NULL DEFAULT 0.0
            );
            CREATE TABLE IF NOT EXISTS orders (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                price REAL NOT NULL,
                total REAL NOT NULL,
                order_type TEXT NOT NULL,
                status TEXT NOT NULL,
                stop_loss REAL,
                take_profit REAL,
                realized_pnl REAL DEFAULT 0.0,
                timestamp TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS active_orders (
                id TEXT PRIMARY KEY,
                user_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                quantity INTEGER NOT NULL,
                entry_price REAL NOT NULL,
                sl REAL,
                tp REAL
            );
        """)
        # migrate: add realized_pnl columns if missing
        try:
            conn.execute("ALTER TABLE portfolios ADD COLUMN realized_pnl REAL NOT NULL DEFAULT 0.0")
        except Exception:
            pass
        try:
            conn.execute("ALTER TABLE orders ADD COLUMN realized_pnl REAL DEFAULT 0.0")
        except Exception:
            pass
        conn.commit()
        conn.close()
        print(f"[DB] SQLite ready: {DB_FILE}")


def generate_price_history(symbol: str, days: int = 90):
    base = STOCKS[symbol]["base_price"]
    history = []
    current = base * random.uniform(0.75, 0.88)
    now = datetime.now()
    for i in range(days * 78):
        ts = now - timedelta(minutes=(days * 78 - i) * 5)
        change = random.gauss(0.00008, 0.0025)
        current = max(current * (1 + change), 1.0)
        history.append({
            "time": ts.isoformat(),
            "open":   round(current * random.uniform(0.999, 1.001), 2),
            "high":   round(current * random.uniform(1.001, 1.006), 2),
            "low":    round(current * random.uniform(0.994, 0.999), 2),
            "close":  round(current, 2),
            "volume": random.randint(200000, 8000000),
        })
    return history


init_db()
for sym in STOCKS:
    price_history[sym] = generate_price_history(sym)
    stock_prices[sym] = price_history[sym][-1]["close"]
    print(f"[INIT] {sym} @ ${stock_prices[sym]:.2f}")


def compute_sma(closes, period):
    result = []
    for i in range(len(closes)):
        result.append(None if i < period - 1 else round(sum(closes[i-period+1:i+1]) / period, 2))
    return result

def compute_ema(closes, period):
    result = []
    m = 2 / (period + 1)
    for i, c in enumerate(closes):
        result.append(round(c, 2) if i == 0 else round((c - result[-1]) * m + result[-1], 2))
    return result

def compute_rsi(closes, period=14):
    result = [None] * period
    gains, losses = [], []
    for i in range(1, len(closes)):
        diff = closes[i] - closes[i-1]
        gains.append(max(diff, 0))
        losses.append(max(-diff, 0))
        if i >= period:
            ag = sum(gains[-period:]) / period
            al = sum(losses[-period:]) / period
            result.append(100 if al == 0 else round(100 - (100 / (1 + ag / al)), 2))
    return result

def compute_macd(closes):
    e12 = compute_ema(closes, 12)
    e26 = compute_ema(closes, 26)
    ml = [round(a - b, 4) for a, b in zip(e12, e26)]
    sig = compute_ema(ml, 9)
    return ml, sig, [round(m - s, 4) for m, s in zip(ml, sig)]

def compute_bollinger(closes, period=20, sd=2):
    upper, middle, lower = [], [], []
    for i in range(len(closes)):
        if i < period - 1:
            upper.append(None); middle.append(None); lower.append(None)
        else:
            w = closes[i-period+1:i+1]
            mean = sum(w) / period
            std = math.sqrt(sum((x - mean)**2 for x in w) / period)
            middle.append(round(mean, 2))
            upper.append(round(mean + sd * std, 2))
            lower.append(round(mean - sd * std, 2))
    return upper, middle, lower

def compute_vwap(candles):
    result, ctv, cv = [], 0.0, 0
    for c in candles:
        tp = (c["high"] + c["low"] + c["close"]) / 3
        ctv += tp * c["volume"]; cv += c["volume"]
        result.append(round(ctv / cv, 2) if cv > 0 else None)
    return result

def compute_stochastic(candles, k=14, d=3):
    kv = []
    for i in range(len(candles)):
        if i < k - 1:
            kv.append(None)
        else:
            w = candles[i-k+1:i+1]
            hi, lo = max(c["high"] for c in w), min(c["low"] for c in w)
            cl = candles[i]["close"]
            kv.append(50.0 if hi == lo else round(((cl - lo) / (hi - lo)) * 100, 2))
    valid = [v for v in kv if v is not None]
    dr = compute_sma(valid, d)
    return kv, [None] * kv.count(None) + dr

def compute_atr(candles, period=14):
    trs, result = [], []
    for i, c in enumerate(candles):
        trs.append(c["high"] - c["low"] if i == 0 else max(c["high"] - c["low"], abs(c["high"] - candles[i-1]["close"]), abs(c["low"] - candles[i-1]["close"])))
        result.append(None if i < period - 1 else round(sum(trs[-period:]) / period, 4))
    return result

def compute_fibonacci(candles):
    if not candles: return {}
    sh = max(c["high"] for c in candles)
    sl = min(c["low"] for c in candles)
    d = sh - sl
    return {
        "levels": {"0": round(sh,2), "0.236": round(sh-0.236*d,2), "0.382": round(sh-0.382*d,2),
                   "0.5": round(sh-0.5*d,2), "0.618": round(sh-0.618*d,2), "0.786": round(sh-0.786*d,2), "1": round(sl,2)},
        "swing_high": round(sh, 2), "swing_low": round(sl, 2),
    }


def check_sl_tp(user_id: str):
    triggered = []
    with db_lock:
        conn = get_db()
        try:
            actives = conn.execute("SELECT * FROM active_orders WHERE user_id=?", (user_id,)).fetchall()
            port_row = conn.execute("SELECT * FROM portfolios WHERE user_id=?", (user_id,)).fetchone()
            if not port_row: return []
            cash = port_row["cash"]
            realized_pnl = port_row["realized_pnl"]
            holdings = json.loads(port_row["holdings"])
            to_delete = []
            for o in actives:
                price = stock_prices.get(o["symbol"], 0)
                hit, reason = False, ""
                if o["sl"] and price <= o["sl"]: hit, reason = True, "Stop Loss Hit"
                elif o["tp"] and price >= o["tp"]: hit, reason = True, "Take Profit Hit"
                if hit:
                    sym, qty = o["symbol"], o["quantity"]
                    h = holdings.get(sym, {})
                    if h.get("quantity", 0) >= qty:
                        sell_total = round(price * qty, 2)
                        buy_cost   = round(o["entry_price"] * qty, 2)
                        trade_pnl  = round(sell_total - buy_cost, 2)
                        h["quantity"] -= qty
                        cash = round(cash + sell_total, 2)
                        realized_pnl = round(realized_pnl + trade_pnl, 2)
                        if h["quantity"] == 0: del holdings[sym]
                        conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                            (str(uuid.uuid4()), user_id, sym, "SELL", qty, round(price,2), sell_total,
                             "AUTO", reason, None, None, trade_pnl, datetime.now().isoformat()))
                        to_delete.append(o["id"])
                        triggered.append({"symbol": sym, "reason": reason, "price": price, "pnl": trade_pnl})
            if to_delete:
                conn.execute("UPDATE portfolios SET cash=?, holdings=?, realized_pnl=? WHERE user_id=?",
                             (cash, json.dumps(holdings), realized_pnl, user_id))
                for oid in to_delete:
                    conn.execute("DELETE FROM active_orders WHERE id=?", (oid,))
                conn.commit()
        finally:
            conn.close()
    return triggered


class RegisterRequest(BaseModel):
    username: str; email: str; password: str

class LoginRequest(BaseModel):
    email: str; password: str

class OrderRequest(BaseModel):
    symbol: str; order_type: str; side: str; quantity: int
    price: Optional[float] = None
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None
    user_id: str

class ModifyOrderRequest(BaseModel):
    order_id: str; user_id: str
    stop_loss: Optional[float] = None
    take_profit: Optional[float] = None


@app.post("/api/register")
def register(req: RegisterRequest):
    with db_lock:
        conn = get_db()
        try:
            if conn.execute("SELECT id FROM users WHERE email=?", (req.email,)).fetchone():
                raise HTTPException(400, "Email already registered")
            uid = str(uuid.uuid4())
            joined = datetime.now().isoformat()
            conn.execute("INSERT INTO users VALUES (?,?,?,?,?)", (uid, req.username, req.email, req.password, joined))
            conn.execute("INSERT INTO portfolios VALUES (?,?,?,?)", (uid, 100000.0, "{}", 0.0))
            conn.commit()
        finally:
            conn.close()
    return {"user_id": uid, "username": req.username, "joined": joined, "is_new": True}


@app.post("/api/login")
def login(req: LoginRequest):
    with db_lock:
        conn = get_db()
        try:
            user = conn.execute("SELECT * FROM users WHERE email=? AND password=?", (req.email, req.password)).fetchone()
            if not user: raise HTTPException(401, "Invalid email or password")
            return {"user_id": user["id"], "username": user["username"], "joined": user["joined"], "is_new": False}
        finally:
            conn.close()


@app.get("/api/stocks")
def get_stocks():
    result = []
    for sym, info in STOCKS.items():
        price = stock_prices[sym]
        hist  = price_history[sym]
        prev  = hist[-2]["close"] if len(hist) > 1 else price
        change = price - prev
        recent = hist[-78:]
        result.append({
            "symbol": sym, "name": info["name"], "sector": info["sector"],
            "price": round(price, 2), "change": round(change, 2),
            "change_pct": round((change / prev) * 100, 2),
            "volume": sum(c["volume"] for c in recent),
            "market_cap": round(price * random.randint(5000000000, 30000000000) / 1e9, 2),
            "high_24h": round(max(c["high"] for c in recent), 2),
            "low_24h":  round(min(c["low"]  for c in recent), 2),
        })
    return result


def aggregate_candles(raw: list, minutes_per_bar: int) -> list:
    """Aggregate 5-minute candles into larger bars."""
    if minutes_per_bar <= 5:
        return raw
    bars_per_new = minutes_per_bar // 5
    result = []
    for i in range(0, len(raw), bars_per_new):
        chunk = raw[i:i + bars_per_new]
        if not chunk:
            continue
        result.append({
            "time":   chunk[0]["time"],
            "open":   chunk[0]["open"],
            "high":   max(c["high"]  for c in chunk),
            "low":    min(c["low"]   for c in chunk),
            "close":  chunk[-1]["close"],
            "volume": sum(c["volume"] for c in chunk),
        })
    return result


@app.get("/api/stocks/{symbol}/chart")
def get_chart(symbol: str, period: str = "1M"):
    if symbol not in price_history:
        raise HTTPException(404, "Symbol not found")

    # period_map: (days of raw 5-min data,  minutes per bar)
    period_map = {
        "1H":  (1,   5),     # 1 day,  5-min bars  → ~78 candles
        "4H":  (5,   30),    # 5 days, 30-min bars  → ~80 candles
        "1D":  (10,  60),    # 10 days, 1-hour bars → ~130 candles
        "1W":  (30,  240),   # 30 days, 4-hour bars → ~90 candles
        "1M":  (60,  480),   # 60 days, 8-hour bars → ~90 candles
        "3M":  (90,  960),   # 90 days, 16-hour bars→ ~84 candles
    }
    days, mins_per_bar = period_map.get(period, (60, 480))
    raw  = price_history[symbol][-(days * 78):]
    hist = aggregate_candles(raw, mins_per_bar)

    closes = [c["close"] for c in hist]
    times  = [c["time"]  for c in hist]
    ml, sl2, hg = compute_macd(closes)
    bu, bm, bl  = compute_bollinger(closes)
    sk, sd      = compute_stochastic(hist)

    def pair(vals):
        return [{"time": t, "value": v} for t, v in zip(times, vals) if v is not None]

    return {
        "symbol": symbol,
        "candles": hist,
        "period": period,
        "bar_minutes": mins_per_bar,
        "indicators": {
            "sma20": pair(compute_sma(closes, 20)),
            "sma50": pair(compute_sma(closes, 50)),
            "ema12": pair(compute_ema(closes, 12)),
            "ema26": pair(compute_ema(closes, 26)),
            "vwap":  pair(compute_vwap(hist)),
            "rsi":   pair(compute_rsi(closes)),
            "macd":  {"macd": pair(ml), "signal": pair(sl2), "histogram": pair(hg)},
            "bollinger": {"upper": pair(bu), "middle": pair(bm), "lower": pair(bl)},
            "stochastic": {"k": pair(sk), "d": pair(sd)},
            "atr":   pair(compute_atr(hist)),
            "volume": [
                {"time": t, "value": c["volume"],
                 "color": "rgba(0,230,118,0.55)" if closes[i] >= (closes[i-1] if i > 0 else closes[i]) else "rgba(255,51,102,0.55)"}
                for i, (t, c) in enumerate(zip(times, hist))
            ],
            "fibonacci": compute_fibonacci(hist[-min(len(hist), 300):]),
        },
    }


@app.get("/api/portfolio/{user_id}")
def get_portfolio(user_id: str):
    with db_lock:
        conn = get_db()
        try:
            port = conn.execute("SELECT * FROM portfolios WHERE user_id=?", (user_id,)).fetchone()
            if not port: raise HTTPException(404, "User portfolio not found")
            holdings     = json.loads(port["holdings"])
            realized_pnl = port["realized_pnl"] if "realized_pnl" in port.keys() else 0.0
            actives      = conn.execute("SELECT * FROM active_orders WHERE user_id=?", (user_id,)).fetchall()
            am           = {a["symbol"]: a for a in actives}

            holdings_detail = []
            total_mv, total_cost = 0, 0
            for sym, holding in holdings.items():
                price    = stock_prices.get(sym, 0)
                mv       = price * holding["quantity"]
                cost     = holding["avg_price"] * holding["quantity"]
                pnl      = mv - cost
                total_mv   += mv
                total_cost += cost
                ao = am.get(sym)
                holdings_detail.append({
                    "symbol":         sym,
                    "name":           STOCKS.get(sym, {}).get("name", sym),
                    "quantity":       holding["quantity"],
                    "avg_price":      round(holding["avg_price"], 2),
                    "current_price":  round(price, 2),
                    "market_value":   round(mv, 2),
                    "pnl":            round(pnl, 2),
                    "pnl_pct":        round((pnl / cost * 100) if cost > 0 else 0, 2),
                    "stop_loss":      ao["sl"] if ao else None,
                    "take_profit":    ao["tp"] if ao else None,
                    "active_order_id": ao["id"] if ao else None,
                })

            unrealized_pnl = total_mv - total_cost
            total_pnl      = round(realized_pnl + unrealized_pnl, 2)
            equity         = port["cash"] + total_mv
            return {
                "cash":               round(port["cash"], 2),
                "holdings":           holdings_detail,
                "total_market_value": round(total_mv, 2),
                "unrealized_pnl":     round(unrealized_pnl, 2),
                "realized_pnl":       round(realized_pnl, 2),
                "total_pnl":          total_pnl,
                "equity":             round(equity, 2),
                "initial_capital":    100000.0,
                "total_return_pct":   round(((equity - 100000) / 100000) * 100, 2),
            }
        finally:
            conn.close()


@app.post("/api/orders")
def place_order(req: OrderRequest):
    with db_lock:
        conn = get_db()
        try:
            port = conn.execute("SELECT * FROM portfolios WHERE user_id=?", (req.user_id,)).fetchone()
            if not port: raise HTTPException(404, "User not found — please log in again")

            price = stock_prices.get(req.symbol)
            if not price: raise HTTPException(404, f"Symbol {req.symbol} not found")

            ep   = req.price if req.order_type == "LIMIT" and req.price else price
            tv   = round(ep * req.quantity, 2)
            holdings     = json.loads(port["holdings"])
            cash         = port["cash"]
            realized_pnl = port["realized_pnl"] if "realized_pnl" in port.keys() else 0.0
            trade_pnl    = 0.0

            if req.side == "BUY":
                if cash < tv:
                    raise HTTPException(400, f"Insufficient funds — need ${tv:.2f}, have ${cash:.2f}")
                cash = round(cash - tv, 2)
                if req.symbol not in holdings:
                    holdings[req.symbol] = {"quantity": 0, "avg_price": 0.0}
                h  = holdings[req.symbol]
                ts = h["quantity"] + req.quantity
                h["avg_price"] = round(((h["avg_price"] * h["quantity"]) + tv) / ts, 4)
                h["quantity"]  = ts
                if req.stop_loss or req.take_profit:
                    conn.execute("INSERT INTO active_orders VALUES (?,?,?,?,?,?,?,?)",
                        (str(uuid.uuid4()), req.user_id, req.symbol, "BUY", req.quantity, ep, req.stop_loss, req.take_profit))

            elif req.side == "SELL":
                have = holdings.get(req.symbol, {}).get("quantity", 0)
                if have < req.quantity:
                    raise HTTPException(400, f"Insufficient shares — have {have}, selling {req.quantity}")
                avg_cost  = holdings[req.symbol]["avg_price"]
                buy_cost  = round(avg_cost * req.quantity, 2)
                trade_pnl = round(tv - buy_cost, 2)
                realized_pnl = round(realized_pnl + trade_pnl, 2)
                holdings[req.symbol]["quantity"] -= req.quantity
                cash = round(cash + tv, 2)
                if holdings[req.symbol]["quantity"] == 0:
                    del holdings[req.symbol]
                    conn.execute("DELETE FROM active_orders WHERE user_id=? AND symbol=?", (req.user_id, req.symbol))

            conn.execute("UPDATE portfolios SET cash=?, holdings=?, realized_pnl=? WHERE user_id=?",
                         (cash, json.dumps(holdings), realized_pnl, req.user_id))

            order_id = str(uuid.uuid4())
            ts_now   = datetime.now().isoformat()
            conn.execute("INSERT INTO orders VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
                (order_id, req.user_id, req.symbol, req.side, req.quantity,
                 round(ep, 2), tv, req.order_type, "FILLED",
                 req.stop_loss, req.take_profit, trade_pnl, ts_now))
            conn.commit()

            print(f"[ORDER] {req.side} {req.quantity}x {req.symbol} @ ${ep:.2f}  PnL=${trade_pnl:.2f}")
            return {
                "id": order_id, "symbol": req.symbol, "side": req.side,
                "quantity": req.quantity, "price": round(ep, 2), "total": tv,
                "type": req.order_type, "status": "FILLED",
                "stop_loss": req.stop_loss, "take_profit": req.take_profit,
                "realized_pnl": trade_pnl, "timestamp": ts_now,
            }
        except HTTPException:
            raise
        except Exception as e:
            conn.rollback()
            print(f"[ORDER ERROR] {e}")
            raise HTTPException(500, f"Order error: {str(e)}")
        finally:
            conn.close()


@app.post("/api/orders/modify")
def modify_order(req: ModifyOrderRequest):
    with db_lock:
        conn = get_db()
        try:
            o = conn.execute("SELECT * FROM active_orders WHERE id=? AND user_id=?", (req.order_id, req.user_id)).fetchone()
            if not o: raise HTTPException(404, "Active order not found")
            conn.execute("UPDATE active_orders SET sl=?, tp=? WHERE id=?", (req.stop_loss, req.take_profit, req.order_id))
            conn.commit()
            return {"message": "Modified"}
        finally:
            conn.close()


@app.delete("/api/orders/cancel/{user_id}/{order_id}")
def cancel_active_order(user_id: str, order_id: str):
    with db_lock:
        conn = get_db()
        try:
            o = conn.execute("SELECT id FROM active_orders WHERE id=? AND user_id=?", (order_id, user_id)).fetchone()
            if not o: raise HTTPException(404, "Order not found")
            conn.execute("DELETE FROM active_orders WHERE id=? AND user_id=?", (order_id, user_id))
            conn.commit()
            return {"message": "Cancelled"}
        finally:
            conn.close()


@app.get("/api/orders/active/{user_id}")
def get_active_orders(user_id: str):
    with db_lock:
        conn = get_db()
        try:
            rows = conn.execute("SELECT * FROM active_orders WHERE user_id=?", (user_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


@app.get("/api/orders/{user_id}")
def get_orders(user_id: str):
    with db_lock:
        conn = get_db()
        try:
            rows = conn.execute("SELECT * FROM orders WHERE user_id=? ORDER BY timestamp DESC", (user_id,)).fetchall()
            return [dict(r) for r in rows]
        finally:
            conn.close()


@app.get("/api/market/overview")
def market_overview():
    gainers, losers = [], []
    for sym in STOCKS:
        price = stock_prices[sym]
        hist  = price_history[sym]
        prev  = hist[-2]["close"] if len(hist) > 1 else price
        cp    = ((price - prev) / prev) * 100
        entry = {"symbol": sym, "price": round(price, 2), "change_pct": round(cp, 2)}
        (gainers if cp > 0 else losers).append(entry)
    gainers.sort(key=lambda x: x["change_pct"], reverse=True)
    losers.sort(key=lambda x: x["change_pct"])
    return {"gainers": gainers[:4], "losers": losers[:4]}


@app.websocket("/ws/prices")
async def websocket_prices(websocket: WebSocket):
    await websocket.accept()
    connected_clients.append(websocket)
    try:
        while True:
            updates = {}
            for sym in STOCKS:
                last      = price_history[sym][-1]["close"]
                new_price = max(round(last * (1 + random.gauss(0.00004, 0.0016)), 2), 1.0)
                stock_prices[sym] = new_price
                price_history[sym].append({
                    "time":   datetime.now().isoformat(),
                    "open":   last,
                    "high":   round(max(last, new_price) * random.uniform(1.0, 1.002), 2),
                    "low":    round(min(last, new_price) * random.uniform(0.998, 1.0), 2),
                    "close":  new_price,
                    "volume": random.randint(10000, 500000),
                })
                prev = price_history[sym][-3]["close"] if len(price_history[sym]) > 2 else last
                updates[sym] = {
                    "price":      new_price,
                    "change":     round(new_price - prev, 2),
                    "change_pct": round(((new_price - prev) / prev) * 100, 2),
                }

            sl_tp_hits = {}
            with db_lock:
                conn = get_db()
                try:
                    uids = [r[0] for r in conn.execute("SELECT DISTINCT user_id FROM active_orders").fetchall()]
                finally:
                    conn.close()
            for uid in uids:
                hits = check_sl_tp(uid)
                if hits: sl_tp_hits[uid] = hits

            payload = {"prices": updates}
            if sl_tp_hits: payload["sl_tp_triggered"] = sl_tp_hits
            await websocket.send_text(json.dumps(payload))
            await asyncio.sleep(2)
    except (WebSocketDisconnect, Exception):
        if websocket in connected_clients:
            connected_clients.remove(websocket)


@app.get("/api/learn/indicators")
def get_indicators_guide():
    return [
        {"id":"sma","name":"Simple Moving Average (SMA)","category":"Trend","difficulty":"Beginner",
         "description":"Average closing price over N periods. Smooths noise to reveal trend direction.","formula":"SMA = (P1+P2+...+Pn) / n",
         "signals":["Price above SMA = Bullish","Price below SMA = Bearish","SMA 20 > SMA 50 = Active uptrend"],"usage":"SMA 20 = short term. SMA 50 = medium term.","color":"#f59e0b"},
        {"id":"ema","name":"Exponential Moving Average (EMA)","category":"Trend","difficulty":"Beginner",
         "description":"Like SMA but weights recent prices more — reacts faster to changes.","formula":"EMA = Price × (2/(n+1)) + EMA_prev × (1-2/(n+1))",
         "signals":["EMA 12 > EMA 26 = Golden Cross (BUY)","EMA 12 < EMA 26 = Death Cross (SELL)"],"usage":"Pairs with MACD. EMA 12/26 for entries, EMA 200 as trend filter.","color":"#8b5cf6"},
        {"id":"rsi","name":"Relative Strength Index (RSI)","category":"Momentum","difficulty":"Beginner",
         "description":"Oscillator 0-100 measuring speed of price changes.","formula":"RSI = 100 - (100 / (1 + Avg Gain / Avg Loss))",
         "signals":["RSI > 70 = Overbought → look to SELL","RSI < 30 = Oversold → look to BUY","Divergence = early reversal warning"],"usage":"Never trade RSI alone. Confirm with trend indicators.","color":"#06b6d4"},
        {"id":"macd","name":"MACD","category":"Momentum","difficulty":"Intermediate",
         "description":"Shows trend direction and momentum via two EMAs.","formula":"MACD=EMA(12)-EMA(26) | Signal=EMA(9) | Histogram=MACD-Signal",
         "signals":["MACD above Signal = BUY","MACD below Signal = SELL","Growing histogram = momentum up"],"usage":"Best on 1H+ charts. Zero-line crossovers are strongest.","color":"#10b981"},
        {"id":"bollinger","name":"Bollinger Bands","category":"Volatility","difficulty":"Intermediate",
         "description":"Bands ±2 std devs from SMA. Expand in volatile, shrink in calm markets.","formula":"Middle=SMA(20) | Upper=SMA+2×StdDev | Lower=SMA-2×StdDev",
         "signals":["Price at upper = Overbought","Price at lower = Oversold","Squeeze = big move incoming"],"usage":"Band squeeze precedes breakouts.","color":"#f43f5e"},
        {"id":"fibonacci","name":"Fibonacci Retracement","category":"Support/Resistance","difficulty":"Intermediate",
         "description":"Key price levels from Fibonacci. Markets statistically respect these.","formula":"Levels: 23.6%, 38.2%, 50%, 61.8% (Golden Ratio), 78.6%",
         "signals":["38.2% pullback = BUY zone","61.8% = strongest S/R","Break of 78.6% = reversal"],"usage":"Draw from swing low to high. Buy bounces at 38.2/50/61.8%.","color":"#ffd700"},
        {"id":"vwap","name":"VWAP","category":"Volume","difficulty":"Intermediate",
         "description":"Volume Weighted Average Price — institutional benchmark.","formula":"VWAP = Σ(Typical Price × Volume) / Σ(Volume)",
         "signals":["Price above VWAP = Bullish","Price below VWAP = Bearish","Return to VWAP = entry opportunity"],"usage":"Long above VWAP, short below. Institutions benchmark here.","color":"#ff9500"},
        {"id":"stochastic","name":"Stochastic Oscillator","category":"Momentum","difficulty":"Advanced",
         "description":"Compares close to range. More sensitive than RSI.","formula":"%K=(Close-LowestLow)/(HighestHigh-LowestLow)×100 | %D=SMA(3) of %K",
         "signals":["%K>%D below 20 = BUY","%K<%D above 80 = SELL","Divergence = reversal warning"],"usage":"Best in ranging markets. Use with Bollinger Bands.","color":"#ec4899"},
        {"id":"atr","name":"Average True Range (ATR)","category":"Volatility","difficulty":"Advanced",
         "description":"Measures volatility. Essential for stop loss sizing.","formula":"TR=max(H-L, |H-PrevC|, |L-PrevC|) | ATR=SMA(TR,14)",
         "signals":["Rising ATR = more volatility","Falling ATR = consolidation"],"usage":"Set SL at 1.5-2× ATR. Size positions by ATR.","color":"#a3e635"},
    ]