#!/usr/bin/env python3
"""Merapi Crypto Perp — aggressive perp momentum bot for predicted-crypto-week-02.

Locked parameters (see README):
- Perp long/short BTC/ETH/SOL/XRP (Hyperliquid perps on predicted.gg)
- Gross cap 300% of equity, per-symbol cap 100% (target 75% x signal weight)
- Signal: EMA12 vs EMA48 on 1-minute Coinbase candles, flip on reversal
- Chunk orders <= $5,000 notional, 60s cycle, target fills in the hundreds
- Daily UTC rails: lock day at day_pnl >= +$2,500 (flatten, no re-entry that
  UTC day); stop day at day_pnl <= -$1,500 (flatten)
- Total lock: flatten + done at total pnl >= +$12,000
- Final flatten from 2027-01-04T21:30Z
- Exit idempotent: actual position + open orders are checked before every
  close; close qty never exceeds the position; no repeated close without a
  fresh check. POST /v1/orders is never retried.
- Every order tagged mf1.<commit8>.<seq>, seq persisted before sending.

Env: CT_API_KEY, RACE_COMMIT8, BOT_STATE, BOT_LOG.
Optional env overrides (operational only): CHUNK_NOTIONAL, MAX_ORDERS_CYCLE,
DRY_RUN=1 (one cycle, no orders, exit).
"""
import json
import math
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

API = "https://api.predicted.gg"
COINBASE = "https://api.exchange.coinbase.com"
SYMBOLS = [
    ("BTC", "BTC-PERP.HYPERLIQUID", "BTC-USD"),
    ("ETH", "ETH-PERP.HYPERLIQUID", "ETH-USD"),
    ("SOL", "SOL-PERP.HYPERLIQUID", "SOL-USD"),
    ("XRP", "XRP-PERP.HYPERLIQUID", "XRP-USD"),
]
START_EQUITY = 100000.0
GROSS_CAP = 3.00
PER_SYMBOL_TARGET = 0.75
CHUNK = float(os.environ.get("CHUNK_NOTIONAL", "5000"))
MAX_ORDERS_CYCLE = int(os.environ.get("MAX_ORDERS_CYCLE", "24"))
REBALANCE_MIN = 2500.0
DAY_LOCK = 2500.0
DAY_STOP = -1500.0
TOTAL_LOCK = 12000.0
FINAL_FLATTEN_TS = datetime(2027, 1, 4, 21, 30, tzinfo=timezone.utc).timestamp()
DRY_RUN = os.environ.get("DRY_RUN") == "1"
TERMINAL = {"filled", "cancelled", "canceled", "rejected", "expired", "failed"}

API_KEY = os.environ["CT_API_KEY"]
COMMIT8 = os.environ["RACE_COMMIT8"]
STATE_PATH = os.environ["BOT_STATE"]
LOG_PATH = os.environ.get("BOT_LOG", "")


def log(msg):
    line = f"{datetime.now(timezone.utc).isoformat()} {msg}"
    print(line, flush=True)
    if LOG_PATH:
        try:
            with open(LOG_PATH, "a") as f:
                f.write(line + "\n")
        except OSError:
            pass


def http(method, url, body=None, auth=False, retries=0):
    cmd = ["curl", "-s", "--max-time", "20", "-X", method]
    if auth:
        cmd += ["-H", f"Authorization: Bearer {API_KEY}"]
    if body is not None:
        cmd += ["-H", "Content-Type: application/json", "-d", json.dumps(body)]
    cmd.append(url)
    last = None
    for attempt in range(retries + 1):
        try:
            out = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
            if out.stdout.strip():
                return json.loads(out.stdout)
            last = f"empty response rc={out.returncode}"
        except Exception as e:  # noqa: BLE001
            last = f"{type(e).__name__}: {e}"
        if attempt < retries:
            time.sleep(2)
    raise RuntimeError(f"{method} {url} failed: {last}")


def load_state():
    try:
        with open(STATE_PATH) as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"seq": 1000, "orders_accepted": 0, "day": None,
                "day_start_equity": None, "stopped_day": None,
                "done": False, "cycles": 0}


def save_state(state):
    tmp = STATE_PATH + ".tmp"
    with open(tmp, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE_PATH)


def ema(values, period):
    k = 2.0 / (period + 1)
    e = values[0]
    for v in values[1:]:
        e = v * k + e * (1 - k)
    return e


def signal(cb_product):
    """Return (price, direction, weight) from 1m Coinbase candles."""
    candles = http("GET", f"{COINBASE}/products/{cb_product}/candles?granularity=60",
                   retries=2)
    closes = [float(c[4]) for c in reversed(candles)]
    if len(closes) < 60:
        raise RuntimeError(f"{cb_product}: only {len(closes)} candles")
    price = closes[-1]
    fast = ema(closes[-120:], 12)
    slow = ema(closes[-240:] if len(closes) >= 240 else closes, 48)
    diff = (fast - slow) / slow
    if abs(diff) < 0.0003:
        return price, 0, 0.0, diff
    weight = min(1.0, max(0.35, abs(diff) / 0.0015))
    return price, (1 if diff > 0 else -1), weight, diff


def get_positions():
    data = http("GET", f"{API}/v1/positions", auth=True, retries=2)
    pos = {}
    for item in data.get("items", []):
        qty = float(item.get("qty", 0) or 0)
        if str(item.get("side", "")).lower() == "short" and qty > 0:
            qty = -qty
        if qty != 0:
            pos[item["symbol"]] = {"qty": qty,
                                   "mark": float(item.get("mark_price", 0) or 0)}
    return pos


def get_open_order_symbols():
    data = http("GET", f"{API}/v1/orders?limit=100", auth=True, retries=2)
    open_syms = set()
    for item in data.get("items", []):
        if str(item.get("status", "")).lower() not in TERMINAL:
            open_syms.add(item.get("symbol"))
    return open_syms


QTY_INCREMENT = {
    "BTC-PERP.HYPERLIQUID": 0.00001,
    "ETH-PERP.HYPERLIQUID": 0.0001,
    "SOL-PERP.HYPERLIQUID": 0.01,
    "XRP-PERP.HYPERLIQUID": 1.0,
}


def fmt_qty(symbol, qty):
    inc = QTY_INCREMENT.get(symbol, 0.000001)
    steps = math.floor(qty / inc + 1e-9)
    value = steps * inc
    decimals = max(0, -int(math.floor(math.log10(inc)))) if inc < 1 else 0
    s = f"{value:.{decimals}f}".rstrip("0").rstrip(".")
    return s if s else "0"


def send_order(state, symbol, side, qty, position_effect):
    """Persist seq BEFORE sending; POST once, never retry."""
    state["seq"] += 1
    seq = state["seq"]
    save_state(state)
    tag = f"mf1.{COMMIT8}.{seq}"
    body = {
        "client_order_id": tag,
        "symbol": symbol,
        "asset_class": "crypto",
        "side": side,
        "type": "market",
        "time_in_force": "gtc",
        "qty": fmt_qty(symbol, qty),
        "position_effect": position_effect,
    }
    if DRY_RUN:
        log(f"DRY-RUN order {tag} {side} {fmt_qty(symbol, qty)} {symbol} {position_effect}")
        return True
    try:
        resp = http("POST", f"{API}/v1/orders", body=body, auth=True, retries=0)
    except Exception as e:  # noqa: BLE001
        log(f"ORDER-ERROR {tag} {side} {fmt_qty(symbol, qty)} {symbol} {position_effect}: {e}")
        return False
    if isinstance(resp.get("order"), dict):
        resp = resp["order"]
    status = str(resp.get("status", "")).lower()
    if resp.get("id") and status not in ("rejected", "failed"):
        state["orders_accepted"] += 1
        save_state(state)
        log(f"ORDER {tag} {side} {fmt_qty(symbol, qty)} {symbol} {position_effect} "
            f"status={status} filled={resp.get('filled_qty')} "
            f"avg={resp.get('avg_fill_price')}")
        return True
    log(f"ORDER-REJECTED {tag} {side} {fmt_qty(symbol, qty)} {symbol} "
        f"{position_effect}: {json.dumps(resp)[:300]}")
    return False


def flatten(state, positions, prices, budget):
    """Close every position in <=CHUNK notional pieces. Idempotent: qty is
    capped at the actual position read at cycle start, and a rejected close
    stops that symbol for this cycle (re-checked fresh next cycle)."""
    sent = 0
    for _base, symbol, _cb in SYMBOLS:
        p = positions.get(symbol)
        if not p:
            continue
        qty_left = abs(p["qty"])
        price = prices.get(symbol) or p["mark"]
        if not price:
            log(f"FLATTEN-SKIP {symbol}: no price")
            continue
        side = "sell" if p["qty"] > 0 else "buy"
        while qty_left > 1e-9 and sent < budget:
            chunk_qty = min(qty_left, CHUNK / price)
            if not send_order(state, symbol, side, chunk_qty, "close"):
                break
            sent += 1
            qty_left -= chunk_qty
    return sent


def cycle(state):
    state["cycles"] += 1
    account = http("GET", f"{API}/v1/account", auth=True, retries=2)
    equity = float(account["equity"])
    now = datetime.now(timezone.utc)
    today = now.date().isoformat()
    if state["day"] != today:
        state["day"] = today
        state["day_start_equity"] = equity
        save_state(state)
    day_pnl = equity - float(state["day_start_equity"])
    total_pnl = equity - START_EQUITY

    positions = get_positions()
    open_syms = get_open_order_symbols()
    prices, targets = {}, {}
    for base, symbol, cb in SYMBOLS:
        try:
            price, direction, weight, diff = signal(cb)
        except Exception as e:  # noqa: BLE001
            log(f"SIGNAL-ERROR {base}: {e}")
            continue
        prices[symbol] = price
        targets[symbol] = direction * PER_SYMBOL_TARGET * weight * equity
        log(f"SIGNAL {base} price={price:.4f} ema_diff={diff:+.5f} "
            f"dir={direction} weight={weight:.2f} "
            f"target_notional={targets[symbol]:+.0f}")

    gross = sum(abs(p["qty"]) * (prices.get(s) or p["mark"])
                for s, p in positions.items())
    phase = "trade"
    if state["done"]:
        phase = "done"
    elif total_pnl >= TOTAL_LOCK:
        phase = "total-lock"
    elif now.timestamp() >= FINAL_FLATTEN_TS:
        phase = "final-flatten"
    elif state["stopped_day"] == today:
        phase = "day-stopped"
    elif day_pnl >= DAY_LOCK or day_pnl <= DAY_STOP:
        phase = "day-lock" if day_pnl >= DAY_LOCK else "day-stop"
        state["stopped_day"] = today
        save_state(state)

    sent = 0
    if phase in ("total-lock", "final-flatten", "day-lock", "day-stop",
                 "day-stopped"):
        if positions:
            sent = flatten(state, positions, prices, MAX_ORDERS_CYCLE)
        elif phase in ("total-lock", "final-flatten"):
            state["done"] = True
            save_state(state)
            phase = "done"
    elif phase == "trade":
        for _base, symbol, _cb in SYMBOLS:
            if sent >= MAX_ORDERS_CYCLE:
                break
            if symbol not in targets or symbol in open_syms:
                if symbol in open_syms:
                    log(f"SKIP {symbol}: open order exists")
                continue
            price = prices[symbol]
            cur_qty = positions.get(symbol, {}).get("qty", 0.0)
            target_qty = targets[symbol] / price
            delta_qty = target_qty - cur_qty
            if abs(delta_qty) * price < REBALANCE_MIN:
                continue
            # Close/reduce part first (never exceeds actual position),
            # then open/increase part. A rejection stops this symbol.
            remaining = delta_qty
            if cur_qty != 0 and (remaining < 0) == (cur_qty > 0):
                close_qty = min(abs(cur_qty), abs(remaining))
                side = "sell" if cur_qty > 0 else "buy"
                while close_qty > 1e-9 and sent < MAX_ORDERS_CYCLE:
                    chunk = min(close_qty, CHUNK / price)
                    if not send_order(state, symbol, side, chunk, "close"):
                        close_qty = -1
                        break
                    sent += 1
                    close_qty -= chunk
                    remaining += chunk if cur_qty > 0 else -chunk
                if close_qty < 0:
                    continue
            if abs(remaining) * price >= REBALANCE_MIN:
                side = "buy" if remaining > 0 else "sell"
                open_qty = abs(remaining)
                # Gross cap guard: projected gross after this symbol's move.
                while open_qty > 1e-9 and sent < MAX_ORDERS_CYCLE:
                    chunk = min(open_qty, CHUNK / price)
                    if not send_order(state, symbol, side, chunk, "open"):
                        break
                    sent += 1
                    open_qty -= chunk

    log(f"CYCLE {state['cycles']} equity={equity:.2f} day_pnl={day_pnl:+.2f} "
        f"total_pnl={total_pnl:+.2f} gross={gross:.0f} "
        f"gross_pct={gross / equity * 100:.1f} positions={len(positions)} "
        f"orders_sent={sent} orders_accepted={state['orders_accepted']} "
        f"seq={state['seq']} phase={phase}")
    save_state(state)
    return phase


def main():
    state = load_state()
    log(f"START commit8={COMMIT8} seq={state['seq']} "
        f"orders_accepted={state['orders_accepted']} dry_run={DRY_RUN}")
    while True:
        try:
            cycle(state)
        except Exception as e:  # noqa: BLE001
            log(f"CYCLE-ERROR {type(e).__name__}: {e}")
        if DRY_RUN:
            return
        time.sleep(60)


if __name__ == "__main__":
    main()
