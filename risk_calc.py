"""
MFP Risk Calculator: position sizing for MyFundedPerps accounts.

Reads your account (equity, daily-loss room, max-loss room), the market's size rules and leverage cap, and the
live price from the MyFundedPerps API, then tells you exactly what size to order for a given stop and risk, and
what you will really lose at that stop. It never places, changes or closes orders: a Read Only key is enough.

  python risk_calc.py                         interactive
  python risk_calc.py --stop 15 --risk 10     one answer and exit
  python risk_calc.py --table --risk 25%      sizes for a range of stops
  python risk_calc.py --offline --equity 1000 --price 26950 --leverage 12 --stop 15 --risk 10   no API at all

The API key is read from the MFP_API_KEY environment variable (or --key-file). It is never printed or logged.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import random
import sys
import time
from typing import Any, List, Optional, Tuple

from sizing import (Account, Market, full_risk_min_stop, max_size, risk_from_room, room_warnings, size_for, table,
                    target_price)

LIVE_HOST = "https://developers.myfundedperpetuals.com"
SANDBOX_HOST = "https://sandbox.myfundedperpetuals.com"
MARKET_WS = "wss://api-stream.myfundedperpetuals.com/v1/market-data"
UA = "mfp-risk-calc/1.0"


# ------------------------------------------------------------------ API (read only)
class ApiError(Exception):
    pass


class Api:
    def __init__(self, key: str, session, rest_host: Optional[str] = None, ws_url: Optional[str] = None):
        self.key = key
        self.http = session
        self.sandbox = key.startswith("fp_test_")
        self.rest = (rest_host or (SANDBOX_HOST if self.sandbox else LIVE_HOST)).rstrip("/")
        self.ws_url = ws_url or MARKET_WS

    async def get(self, path: str, params: Optional[dict] = None, retries: int = 4) -> Any:
        import aiohttp
        headers = {"Authorization": f"Bearer {self.key}", "Accept": "application/json", "User-Agent": UA}
        delay = 0.5
        for attempt in range(retries + 1):
            try:
                async with self.http.get(self.rest + path, params=params, headers=headers,
                                         timeout=aiohttp.ClientTimeout(total=15)) as r:
                    text = await r.text()
                    data = json.loads(text) if text else {}
                    if r.status == 200:
                        return data.get("data", data) if isinstance(data, dict) else data
                    if r.status in (429, 500, 502, 503, 504) and attempt < retries:
                        ra = r.headers.get("Retry-After")          # respect the server's back-off
                        await asyncio.sleep(min(30.0, float(ra) if ra else delay + random.random() * 0.3))
                        delay = min(8.0, delay * 2)
                        continue
                    err = (data.get("error") or {}) if isinstance(data, dict) else {}
                    msg = err.get("message") or text[:200]
                    if r.status in (401, 403):
                        msg += " (check MFP_API_KEY)"
                    raise ApiError(f"GET {path}: HTTP {r.status} {msg}")
            except (aiohttp.ClientError, asyncio.TimeoutError) as e:
                if attempt < retries:
                    await asyncio.sleep(delay + random.random() * 0.3)
                    delay = min(8.0, delay * 2)
                    continue
                raise ApiError(f"GET {path}: network error {e}")
        raise ApiError(f"GET {path}: gave up")

    async def accounts(self) -> List[dict]:
        out = await self.get("/v1/accounts") or []
        return out if isinstance(out, list) else next((v for v in out.values() if isinstance(v, list)), [])

    async def account(self, aid: str) -> dict:
        return await self.get(f"/v1/accounts/{aid}") or {}

    async def markets(self) -> List[dict]:
        out = await self.get("/v1/markets") or []
        return out if isinstance(out, list) else next((v for v in out.values() if isinstance(v, list)), [])

    async def last_price(self, provider: str, symbol: str) -> Optional[float]:
        """Latest 1-minute close over the market-data WebSocket (candles.history). Market data needs a live key."""
        import aiohttp
        now = int(time.time() * 1000)
        req = {"op": "req", "id": 1, "method": "candles.history",
               "payload": {"provider": provider, "symbol": symbol, "interval": "1m", "limit": 10,
                           "startTime": now - 15 * 60_000, "endTime": now}}
        try:
            async with self.http.ws_connect(self.ws_url, headers={"Authorization": f"Bearer {self.key}", "User-Agent": UA},
                                            timeout=aiohttp.ClientWSTimeout(ws_close=10), heartbeat=None) as ws:
                await ws.send_str(json.dumps(req))
                deadline = time.time() + 15
                while time.time() < deadline:
                    msg = await ws.receive(timeout=max(0.5, deadline - time.time()))
                    if msg.type not in (aiohttp.WSMsgType.TEXT, aiohttp.WSMsgType.BINARY):
                        break
                    raw = msg.data if isinstance(msg.data, str) else msg.data.decode("utf-8", "ignore")
                    try:
                        obj = json.loads(raw)
                    except ValueError:
                        continue
                    if isinstance(obj, dict) and obj.get("id") == 1:
                        rows = _find_list(obj.get("result", obj.get("data", obj)))
                        closes = [(_num(c.get("openTime") or c.get("t") or 0), _num(c.get("close") or c.get("c")))
                                  for c in rows if isinstance(c, dict)]
                        closes = [c for c in closes if c[1] is not None]
                        return max(closes)[1] if closes else None
        except Exception:
            return None
        return None


def _num(x) -> Optional[float]:
    try:
        return float(x)
    except (TypeError, ValueError):
        return None


def _find_list(res: Any) -> list:
    if isinstance(res, list):
        return res
    if isinstance(res, dict):
        for k in ("candles", "data", "result", "items"):
            v = res.get(k)
            if isinstance(v, list):
                return v
            if isinstance(v, dict):
                inner = _find_list(v)
                if inner:
                    return inner
    return []


def pick_market(markets: List[dict], symbol: str) -> Optional[dict]:
    want = symbol.upper()
    aliases = {"NAS100": ["NAS100", "XYZ100"], "NQ": ["NAS100", "XYZ100"], "SPX": ["SP500"], "ES": ["SP500"]}
    for name in aliases.get(want, [want]):
        c = [m for m in markets if str(m.get("symbol", "")).upper() == name or str(m.get("coin", "")).upper().endswith(name)]
        if c:
            c.sort(key=lambda m: (not m.get("trading_enabled", True), m.get("provider") != "composite"))
            return c[0]
    return None


def account_from(a: dict) -> Account:
    risk = a.get("risk") or {}
    bal = _num(a.get("balance")) or 0.0
    eq = _num(risk.get("equity"))
    eq = eq if eq is not None else bal
    dll, mdd = _num(risk.get("daily_loss_room")), _num(risk.get("max_drawdown_room"))
    if dll is None and _num(risk.get("daily_loss_floor")) is not None:
        dll = eq - _num(risk.get("daily_loss_floor"))
    if mdd is None and _num(risk.get("max_drawdown_floor")) is not None:
        mdd = eq - _num(risk.get("max_drawdown_floor"))
    return Account(eq, dll, mdd)


def market_from(m: dict, price: float, lev_override: Optional[float]) -> Market:
    step = _num(m.get("size_step")) or 0.0
    if step <= 0 and m.get("size_decimals") is not None:
        step = 10 ** (-int(m["size_decimals"]))
    return Market(str(m.get("symbol") or m.get("coin")), price,
                  lev_override or _num(m.get("max_leverage")) or 1.0,
                  step or 0.001, _num(m.get("min_size")) or (step or 0.001), _num(m.get("min_notional")) or 0.0)


# ------------------------------------------------------------------ output
def money(x: Optional[float]) -> str:
    return "n/a" if x is None else f"${x:,.2f}"


def header(label: str, acc: Account, mkt: Market, risk: Optional[float], a: argparse.Namespace) -> str:
    lines = [f"Account   {label}",
             f"          equity {money(acc.equity)} | daily-loss room {money(acc.daily_loss_room)} | "
             f"max-loss room {money(acc.max_loss_room)}",
             f"Market    {mkt.symbol} @ {mkt.price:,.2f} | leverage cap {mkt.max_leverage:g}x | "
             f"max size {max_size(acc, mkt, a.lev_use):g} | step {mkt.size_step:g} | min order ${mkt.min_notional:g}"]
    if risk:
        frs = full_risk_min_stop(acc, mkt, risk, a.slip, a.fee_rate, a.lev_use)
        lines.append(f"          to risk the full {money(risk)}, the stop must be at least {frs:.2f} pts "
                     f"(tighter stops get capped by the {mkt.max_leverage:g}x leverage limit)")
    if a.slip or a.fee_rate:
        lines.append(f"          including {a.slip:g} pts slippage and {a.fee_rate * 100:g}% fees per side")
    return "\n".join(lines)


def show(acc: Account, mkt: Market, stop: float, risk: float, a: argparse.Namespace,
         entry: Optional[float] = None, stop_px: Optional[float] = None) -> str:
    r = size_for(acc, mkt, stop, risk, a.slip, a.fee_rate, a.lev_use)
    out = [f"Stop distance {stop:g}, risk {money(risk)}"]
    if r.size <= 0:
        out.append(f"  -> can't size this trade: {r.note}")
        return "\n".join(out)
    out.append(f"  ORDER SIZE  {r.size:g} {mkt.symbol}   (${r.notional:,.0f} notional, {r.leverage_used:.1f}x)")
    out.append(f"  real risk   {money(r.risk)} at the stop"
               + (f"  = {r.risk_share:.0%} of what you wanted (capped by the {mkt.max_leverage:g}x leverage limit)"
                  if r.capped_by_leverage else ""))
    if r.fees_round_trip:
        out.append(f"  fees        about {money(r.fees_round_trip)} round trip (included above)")
    if entry is not None and stop_px is not None:
        for rm in (1.0, 2.0):
            tp = target_price(entry, stop_px, rm)
            gain = r.size * abs(tp - entry) - r.fees_round_trip
            out.append(f"  {rm:g}R target  {tp:,.2f}  -> about {money(gain)}")
    for w in room_warnings(acc, r.risk):
        out.append(f"  ! {w}")
    return "\n".join(out)


def show_table(acc: Account, mkt: Market, risk: float, a: argparse.Namespace) -> str:
    stops = [float(x) for x in a.stops.split(",")]
    rows = table(acc, mkt, risk, stops, a.slip, a.fee_rate, a.lev_use)
    out = [f"Risk {money(risk)} per trade on {mkt.symbol} @ {mkt.price:,.2f}",
           f"{'stop pts':>9} {'size':>9} {'real risk':>10} {'of wanted':>10}  note"]
    for r in rows:
        note = "capped by leverage" if r.capped_by_leverage else ""
        if r.size <= 0:
            note = r.note
        out.append(f"{r.stop_pts:>9g} {r.size:>9g} {money(r.risk):>10} {r.risk_share:>10.0%}  {note}")
    return "\n".join(out)


def parse_risk(text: str, acc: Account) -> Optional[float]:
    text = text.strip().replace("$", "")
    if not text:
        return None
    if text.endswith("%"):
        r = risk_from_room(acc, float(text[:-1]))
        if r is None:
            raise ValueError("no room figures from the account, so a % risk can't be worked out: give dollars")
        return r
    return float(text)


def parse_stop(text: str) -> Tuple[float, Optional[float], Optional[float]]:
    parts = text.replace(",", " ").split()
    if len(parts) == 1:
        return abs(float(parts[0])), None, None
    if len(parts) == 2:
        e, s = float(parts[0]), float(parts[1])
        return abs(e - s), e, s
    raise ValueError("give the stop in points (15) or as entry and stop prices (26950 26935)")


# ------------------------------------------------------------------ main
def build_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="Position sizing for MyFundedPerps accounts (read only).")
    p.add_argument("--account", help="account number (e.g. FP-12345678) or id; default: ask, or the only active one")
    p.add_argument("--symbol", default="NAS100", help="market symbol (default NAS100)")
    p.add_argument("--stop", help="stop distance (15), %% of price (1%%), or 'ENTRY STOP' prices")
    p.add_argument("--risk", help="risk per trade: dollars (10) or %% of your room (25%%)")
    p.add_argument("--table", action="store_true", help="show sizes for a range of stops")
    p.add_argument("--stops", default="5,8,10,12,15,20,25,30,40,50", help="stops for --table, in points")
    p.add_argument("--slip", type=float, default=0.0, help="extra points of slippage to plan for (default 0)")
    p.add_argument("--fee-rate", type=float, default=0.0, help="fee per side as a fraction of notional (e.g. 0.00003)")
    p.add_argument("--lev-use", type=float, default=1.0, help="share of the leverage cap to use (default 1.0)")
    p.add_argument("--price", type=float, help="use this price instead of the live one")
    p.add_argument("--leverage", type=float, help="override the leverage cap")
    p.add_argument("--key-file", help="read the API key from this file instead of MFP_API_KEY")
    p.add_argument("--offline", action="store_true", help="no API: give --equity, --price and --leverage yourself")
    p.add_argument("--equity", type=float)
    p.add_argument("--daily-room", type=float)
    p.add_argument("--max-loss-room", type=float)
    p.add_argument("--step", type=float, default=0.0001)
    p.add_argument("--min-notional", type=float, default=10.0)
    p.add_argument("--rest-host", help=argparse.SUPPRESS)
    p.add_argument("--ws-url", help=argparse.SUPPRESS)
    return p.parse_args(argv)


def read_key(a: argparse.Namespace) -> str:
    key = ""
    if a.key_file:
        with open(a.key_file, encoding="utf-8") as f:
            key = f.read().strip()
    key = key or os.environ.get("MFP_API_KEY", "").strip()
    if not key.startswith(("fp_live_", "fp_test_")):
        sys.exit("Set MFP_API_KEY to your MyFundedPerps API key (fp_live_... or fp_test_...). "
                 "A Read Only key is enough. Or use --offline.")
    return key


async def load(a: argparse.Namespace) -> Tuple[str, Account, Market]:
    if a.offline:
        if not (a.equity and a.price and a.leverage):
            sys.exit("--offline needs --equity, --price and --leverage")
        acc = Account(a.equity, a.daily_room, a.max_loss_room)
        return "offline", acc, Market(a.symbol, a.price, a.leverage, a.step, a.step, a.min_notional)
    import aiohttp
    key = read_key(a)
    async with aiohttp.ClientSession() as session:
        api = Api(key, session, a.rest_host, a.ws_url)
        accs = [x for x in await api.accounts() if x.get("status", "active") == "active"]
        if not accs:
            sys.exit("No active accounts on this key.")
        if a.account:
            pick = [x for x in accs if a.account in (x.get("account_number"), x.get("id"))]
            if not pick:
                sys.exit(f"No active account {a.account}. Active: " + ", ".join(str(x.get("account_number")) for x in accs))
            chosen = pick[0]
        elif len(accs) == 1 or not sys.stdin.isatty():
            chosen = accs[0]
        else:
            for i, x in enumerate(accs, 1):
                print(f"  {i}. {x.get('account_number')}  {x.get('name') or ''}  balance ${_num(x.get('balance')) or 0:,.2f}")
            chosen = accs[int(input("Which account? ") or 1) - 1]
        detail = await api.account(chosen["id"])
        acc = account_from(dict(chosen, **{k: v for k, v in (detail or {}).items() if v is not None}))
        m = pick_market(await api.markets(), a.symbol)
        if m is None:
            sys.exit(f"Market {a.symbol} not found.")
        price = a.price or await api.last_price(str(m.get("provider")), str(m.get("coin") or m.get("symbol")))
        if not price:
            if api.sandbox:
                sys.exit("Live prices need a live key (market data). With a sandbox key, pass --price.")
            sys.exit("Couldn't get a live price; pass --price.")
        label = f"{chosen.get('account_number')} {'(SANDBOX) ' if api.sandbox else ''}{chosen.get('name') or ''}".strip()
        return label, acc, market_from(m, price, a.leverage)


def main(argv=None):
    a = build_args(argv)
    label, acc, mkt = asyncio.run(load(a))
    try:
        risk = parse_risk(a.risk, acc) if a.risk else None
    except ValueError as e:
        sys.exit(str(e))
    print(header(label, acc, mkt, risk, a))
    print()
    if a.table:
        if not risk:
            sys.exit("--table needs --risk")
        print(show_table(acc, mkt, risk, a))
        return
    if a.stop:
        if not risk:
            sys.exit("--stop needs --risk")
        if a.stop.strip().endswith("%"):
            stop, e, s = mkt.price * abs(float(a.stop.strip()[:-1])) / 100.0, None, None
        else:
            stop, e, s = parse_stop(a.stop)
        print(show(acc, mkt, stop, risk, a, e, s))
        return
    print("Type a stop in points (15) or entry and stop prices (26950 26935).")
    print("Commands: r <risk> to change the risk ($ or %), t for a table, q to quit.")
    while True:
        try:
            if not risk:
                risk = parse_risk(input("Risk per trade ($10 or 25%): "), acc)
                if risk:
                    print(header(label, acc, mkt, risk, a))
                continue
            line = input(f"[{money(risk)}] stop> ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            return
        except ValueError as e:
            print(f"  {e}")
            continue
        if not line:
            continue
        try:
            if line.lower() in ("q", "quit", "exit"):
                return
            if line.lower().startswith("r"):
                risk = parse_risk(line[1:], acc) or risk
                print(header(label, acc, mkt, risk, a))
                continue
            if line.lower() == "t":
                print(show_table(acc, mkt, risk, a))
                continue
            stop, e, s = parse_stop(line)
            print(show(acc, mkt, stop, risk, a, e, s))
        except ValueError as e:
            print(f"  {e}")


if __name__ == "__main__":
    main()
