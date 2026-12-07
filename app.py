"""
Perps Risk Calculator: local web app.

Runs a small server on your own computer (http://127.0.0.1:8787) that talks to the MyFundedPerps API and serves
the calculator. You paste your key into the app once; it is kept in Windows Credential Manager (see keystore.py) and
never sent back to the page, printed or logged. Read only: the app never places, changes or closes orders.

Most people start it from the desktop icon ("Perps Risk Calculator.pyw"). From a terminal:

  python app.py                 opens in your browser
  python app.py --demo          start with a demo account and simulated prices
"""
from __future__ import annotations

import argparse
import asyncio
import json
import math
import os
import random
import subprocess
import sys
import time
import webbrowser
from pathlib import Path
from typing import Any, Dict, List, Optional

from aiohttp import web, WSMsgType
import aiohttp

import keystore
from risk_calc import (Api, ApiError, LIVE_HOST, MARKET_WS, SANDBOX_HOST, UA, _find_list, _num, account_from,
                       pick_market)

HERE = Path(__file__).resolve().parent
STATIC = HERE / "static"
VERSION = "1.2.0"


def market_json(m: dict) -> dict:
    step = _num(m.get("size_step")) or 0.0
    if step <= 0 and m.get("size_decimals") is not None:
        step = 10 ** (-int(m["size_decimals"]))
    step = step or 0.001
    return {"symbol": str(m.get("symbol") or m.get("coin")), "coin": str(m.get("coin") or m.get("symbol")),
            "provider": str(m.get("provider") or ""), "maxLeverage": _num(m.get("max_leverage")) or 1.0,
            "sizeStep": step, "minSize": _num(m.get("min_size")) or step, "minNotional": _num(m.get("min_notional")) or 0.0,
            "tradingEnabled": bool(m.get("trading_enabled", True)), "category": (m.get("category") or "other"),
            "tick": _num(m.get("tick_size")) or 0.0, "name": m.get("name") or m.get("display_name") or ""}


def account_json(a: dict) -> dict:
    acc = account_from(a)
    return {"id": a.get("id"), "number": a.get("account_number"), "name": a.get("name") or "",
            "stage": a.get("stage"), "status": a.get("status"), "balance": _num(a.get("balance")),
            "start": _num(a.get("starting_balance")), "equity": acc.equity,
            "dailyLossRoom": acc.daily_loss_room, "maxLossRoom": acc.max_loss_room}


# ------------------------------------------------------------------ live price feed (one WebSocket)
class PriceFeed:
    """One market-data socket. Subscribes to trades for the selected market; if the market sends no trades (some
    composite index markets only publish candles) it asks for the latest 1-minute candle every few seconds on the
    same socket. Prices go to every open page through server-sent events."""

    def __init__(self, key: str, session: aiohttp.ClientSession, url: str = MARKET_WS):
        self.key, self.http, self.url = key, session, url
        self.market: Optional[dict] = None
        self.price: Optional[float] = None
        self.updated = 0.0
        self.listeners: List[asyncio.Queue] = []
        self.ws = None
        self._want = asyncio.Event()
        self._next = 10
        self._last_trade = 0.0
        self.status = "connecting"

    def select(self, market: dict):
        if self.market and self.market.get("coin") == market.get("coin"):
            return
        self.market, self.price = market, None
        self._want.set()

    def _push(self, price: float):
        self.price, self.updated = price, time.time()
        msg = json.dumps({"symbol": self.market["symbol"] if self.market else "", "price": price, "t": self.updated})
        for q in list(self.listeners):
            if q.qsize() < 50:
                q.put_nowait(msg)

    async def run(self):
        backoff = 1.0
        while True:
            if self.market is None:
                await self._want.wait()
            try:
                # same handshake as a known-good client: compressed (permessage-deflate), bearer key, no extras
                async with self.http.ws_connect(self.url, headers={"Authorization": f"Bearer {self.key}"}, compress=15,
                                                autoping=True, heartbeat=None, max_msg_size=32 * 1024 * 1024) as ws:
                    self.ws, self.status, backoff = ws, "live", 1.0
                    self._want.clear()
                    current = dict(self.market)
                    await ws.send_str(json.dumps({"op": "sub", "id": self._id(), "channel": "trades",
                                                  "payload": {"symbols": [current["coin"]], "providers": [current["provider"]]}}))
                    poll = asyncio.ensure_future(self._candle_poll(ws, current))
                    try:
                        async for msg in ws:
                            if self._want.is_set():
                                break                       # market changed: reconnect with the new subscription
                            if msg.type in (WSMsgType.TEXT, WSMsgType.BINARY):
                                raw = msg.data if isinstance(msg.data, str) else msg.data.decode("utf-8", "ignore")
                                self._handle(raw, current)
                            elif msg.type in (WSMsgType.CLOSE, WSMsgType.CLOSED, WSMsgType.ERROR):
                                break
                        if ws.close_code in (4001, 4002, 4003):
                            self.status = "no live price: MFP refused this key for market data"
                            await asyncio.sleep(60)
                            continue
                    finally:
                        poll.cancel()
            except aiohttp.WSServerHandshakeError as e:
                self.status = f"no live price: market data refused (HTTP {e.status})"
                if e.status in (400, 401, 403):
                    await asyncio.sleep(60)               # try again in a minute; type the entry meanwhile
                    continue
            except Exception as e:
                self.status = f"reconnecting ({type(e).__name__})"
            self.ws = None
            if not self._want.is_set():
                await asyncio.sleep(backoff + random.random())
                backoff = min(30.0, backoff * 2)

    def _id(self) -> int:
        self._next += 1
        return self._next

    async def _candle_poll(self, ws, m: dict):
        """Latest 1-minute candle on the open socket, only while no trades are arriving."""
        await asyncio.sleep(0.5)
        while True:
            if time.time() - self._last_trade > 4:
                now = int(time.time() * 1000)
                await ws.send_str(json.dumps({"op": "req", "id": self._id(), "method": "candles.history",
                                              "payload": {"provider": m["provider"], "symbol": m["coin"], "interval": "1m",
                                                          "limit": 3, "startTime": now - 5 * 60_000, "endTime": now}}))
            await asyncio.sleep(3)

    def _handle(self, raw: str, m: dict):
        try:
            obj = json.loads(raw)
        except ValueError:
            return
        for o in (obj if isinstance(obj, list) else [obj]):
            if not isinstance(o, dict):
                continue
            if str(o.get("op") or "").lower() == "events":
                for t in o.get("events") or []:
                    p = _num(t.get("price") or t.get("p")) if isinstance(t, dict) else None
                    if p:
                        self._last_trade = time.time()
                        self._push(p)
                continue
            if "result" in o or o.get("op") == "res":
                rows = [c for c in _find_list(o.get("result", o)) if isinstance(c, dict)]
                rows = [(_num(c.get("openTime") or c.get("t") or 0) or 0, _num(c.get("close") or c.get("c"))) for c in rows]
                rows = [r for r in rows if r[1]]
                if rows:
                    self._push(max(rows)[1])
                continue
            ev = str(o.get("event") or o.get("type") or "").lower()
            if ev in ("trade", "trades"):
                items = o.get("data") if isinstance(o.get("data"), list) else [o.get("data") or o]
                for t in items:
                    p = _num(t.get("price") or t.get("p")) if isinstance(t, dict) else None
                    if p:
                        self._last_trade = time.time()
                        self._push(p)


class DemoFeed(PriceFeed):
    def __init__(self):
        self.market, self.price, self.updated, self.listeners, self.status = None, 26970.0, 0.0, [], "demo"
        self._want = asyncio.Event()

    def select(self, market: dict):
        self.market = market
        self.price = {"NAS100": 26970.0, "XYZ100": 26970.0, "SP500": 7306.5, "BTC": 98250.0, "ETH": 3620.0, "SOL": 214.35,
                      "XRP": 2.3145, "DOGE": 0.38215, "kPEPE": 0.019874, "GOLD": 4012.4}.get(market["symbol"], 100.0)
        self.tick = market.get("tick") or 0.01

    async def run(self):
        while True:
            if self.market:
                vol = self.price * 0.00012
                t = self.tick or 0.01
                self._push(round(round((self.price + random.gauss(0, vol)) / t) * t, 10))
            await asyncio.sleep(1.0)


# ------------------------------------------------------------------ app
DEMO_MARKETS = [{"symbol": s, "coin": s, "provider": "demo", "max_leverage": lev, "size_step": st, "tick_size": tk,
                 "min_size": st, "min_notional": 10, "trading_enabled": True, "category": c}
                for s, lev, st, tk, c in (("XYZ100", 12, 0.0001, 0.05, "indices"), ("SP500", 12, 0.001, 0.05, "indices"),
                                          ("BTC", 5, 0.00001, 1, "crypto"), ("ETH", 5, 0.0001, 0.1, "crypto"),
                                          ("SOL", 5, 0.01, 0.01, "crypto"), ("XRP", 5, 1, 0.0001, "crypto"),
                                          ("DOGE", 5, 1, 0.00001, "crypto"), ("kPEPE", 3, 1, 0.000001, "crypto"),
                                          ("GOLD", 10, 0.001, 0.1, "commodities"))]
DEMO_ACCOUNT = {"id": "demo", "account_number": "DEMO-1K", "name": "Select 1K (demo)", "stage": "funded",
                "status": "active", "balance": 1017.50, "starting_balance": 1000.0,
                "risk": {"equity": 1017.50, "daily_loss_room": 30.0, "max_drawdown_room": 47.50}}


class App:
    """Modes: setup (no key yet), demo, live, sandbox. The key lives only in this process and in the system vault
    (keystore.py). It is never sent back to the page, printed or logged."""

    def __init__(self, args):
        self.args = args
        self.mode = "setup"
        self.key = ""
        self.notice = ""
        self.session: Optional[aiohttp.ClientSession] = None
        self.api: Optional[Api] = None
        self.feed: Optional[PriceFeed] = None
        self.feed_task: Optional[asyncio.Future] = None
        self.markets: List[dict] = []
        self.seen_page = 0.0
        self.started = time.time()

    async def start(self, app):
        self.session = aiohttp.ClientSession()
        if self.args.demo:
            await self.activate("demo")
        else:
            key = Path(self.args.key_file).read_text(encoding="utf-8").strip() if self.args.key_file else keystore.load()
            if key:
                try:
                    await self.activate("live", key)
                except ApiError as e:
                    self.notice = ("Your saved key stopped working. Paste a new one." if "401" in str(e) or "403" in str(e)
                                   else f"Couldn't reach MyFundedPerps: {e}")
        if self.args.exit_when_closed:
            app["idle"] = asyncio.ensure_future(self.idle_exit())
        if not self.args.no_browser:
            asyncio.get_running_loop().call_later(0.6, open_window, f"http://127.0.0.1:{self.args.port}/", self.args.app_window)

    async def activate(self, mode: str, key: str = ""):
        """Switch the data source. For live mode the key is checked against the API before anything changes."""
        if mode == "demo":
            markets, api, feed = list(DEMO_MARKETS), None, DemoFeed()
        else:
            api = Api(key, self.session, self.args.rest_host, self.args.ws_url)
            accs = await api.accounts()                            # raises ApiError if the key is refused
            self.found = [a.get("account_number") or a.get("id") for a in accs if a.get("status", "active") == "active"]
            try:
                markets = [m for m in await api.markets() if m.get("trading_enabled", True)]
            except ApiError:
                markets = []
            feed = PriceFeed(key, self.session, self.args.ws_url or MARKET_WS)
            mode = "sandbox" if key.startswith("fp_test_") else "live"
        if self.feed_task:
            self.feed_task.cancel()
        self.mode, self.key, self.api, self.feed, self.markets, self.notice = mode, key, api, feed, markets, ""
        default = pick_market(markets, self.args.symbol) or (markets[0] if markets else None)
        if default:
            feed.select(market_json(default))
        self.feed_task = asyncio.ensure_future(feed.run())

    def deactivate(self):
        if self.feed_task:
            self.feed_task.cancel()
        self.mode, self.key, self.api, self.feed, self.feed_task, self.markets = "setup", "", None, None, None, []

    async def idle_exit(self):
        """Launched from the desktop icon there is no console window, so the app closes itself once its window has
        been closed for a little while (or if no window ever opened)."""
        while True:
            await asyncio.sleep(5)
            if self.feed and self.feed.listeners:
                self.seen_page = time.time()
            last = self.seen_page or self.started
            if time.time() - last > (40 if self.seen_page else 120):
                os._exit(0)

    async def stop(self, app):
        if self.feed_task:
            self.feed_task.cancel()
        await self.session.close()

    # ---- routes
    async def index(self, req):
        return web.FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-store"})

    async def config(self, req):
        mk = sorted((market_json(m) for m in self.markets), key=lambda x: (x["category"] != "crypto", x["symbol"]))
        return web.json_response({"mode": self.mode, "version": VERSION, "markets": mk, "notice": self.notice,
                                  "selected": self.feed.market["symbol"] if self.feed and self.feed.market else None,
                                  "keyFromEnv": self.mode in ("live", "sandbox") and keystore.from_env_only(),
                                  "canShortcut": sys.platform == "win32", "shortcut": shortcut_exists()})

    async def connect(self, req):
        body = await req.json()
        key = str(body.get("key", "")).strip()
        if not keystore.valid_format(key):
            return web.json_response({"error": "That doesn't look like a MyFundedPerps API key. It should start with fp_live_."}, status=400)
        try:
            await self.activate("live", key)
        except ApiError as e:
            msg = str(e)
            if any(c in msg for c in ("HTTP 401", "HTTP 403")):
                return web.json_response({"error": "MyFundedPerps didn't accept that key. Check you copied all of it."}, status=400)
            return web.json_response({"error": "Couldn't reach MyFundedPerps. Check your internet and try again."}, status=502)
        where = keystore.save(key)
        return web.json_response({"ok": True, "savedTo": where, "accounts": getattr(self, "found", [])})

    PREF_KEYS = {"onboarded", "toured", "riskMode", "risk", "slip", "fee", "levUse", "market", "account", "side"}

    async def prefs_get(self, req):
        return web.json_response(load_prefs())

    async def prefs_set(self, req):
        body = await req.json()
        p = load_prefs()
        p.update({k: v for k, v in body.items() if (k in self.PREF_KEYS or (k.startswith("slip:") and len(k) < 40))
                  and isinstance(v, (str, int, float, bool))})
        (keystore.data_dir() / "prefs.json").write_text(json.dumps(p), encoding="utf-8")
        return web.json_response(p)

    async def demo(self, req):
        await self.activate("demo")
        return web.json_response({"ok": True})

    async def setup(self, req):
        self.deactivate()                     # back to the key screen; the saved key is kept until a new one works
        return web.json_response({"ok": True})

    async def disconnect(self, req):
        keystore.clear()
        self.deactivate()
        return web.json_response({"ok": True})

    async def shortcut(self, req):
        ok, msg = make_shortcuts()
        return web.json_response({"ok": ok, "message": msg}, status=200 if ok else 500)

    async def quit(self, req):
        asyncio.get_running_loop().call_later(0.3, os._exit, 0)
        return web.json_response({"ok": True})

    async def ping(self, req):
        self.seen_page = time.time()
        return web.json_response({"ok": True})

    async def accounts(self, req):
        if self.mode == "demo":
            return web.json_response([account_json(DEMO_ACCOUNT)])
        if not self.api:
            return web.json_response({"error": "not connected"}, status=409)
        try:
            accs = [a for a in await self.api.accounts() if a.get("status", "active") == "active"]
        except ApiError as e:
            return web.json_response({"error": str(e)}, status=502)
        return web.json_response([account_json(a) for a in accs])

    async def account(self, req):
        aid = req.match_info["aid"]
        if self.mode == "demo":
            return web.json_response(account_json(DEMO_ACCOUNT))
        if not self.api:
            return web.json_response({"error": "not connected"}, status=409)
        try:
            accs = await self.api.accounts()
            base = next((a for a in accs if a.get("id") == aid), {"id": aid})
            detail = await self.api.account(aid)
        except ApiError as e:
            return web.json_response({"error": str(e)}, status=502)
        return web.json_response(account_json(dict(base, **{k: v for k, v in (detail or {}).items() if v is not None})))

    async def select_market(self, req):
        body = await req.json()
        m = pick_market(self.markets, str(body.get("symbol", "")))
        if not m or not self.feed:
            return web.json_response({"error": "unknown market"}, status=404)
        self.feed.select(market_json(m))
        return web.json_response(market_json(m))

    async def stream(self, req):
        resp = web.StreamResponse(headers={"Content-Type": "text/event-stream", "Cache-Control": "no-store"})
        await resp.prepare(req)
        feed = self.feed
        if not feed:
            return resp
        q: asyncio.Queue = asyncio.Queue()
        feed.listeners.append(q)
        try:
            await resp.write(f"event: status\ndata: {json.dumps({'status': feed.status})}\n\n".encode())
            if feed.price and feed.market:
                await resp.write(f"data: {json.dumps({'symbol': feed.market['symbol'], 'price': feed.price, 't': feed.updated})}\n\n".encode())
            while self.feed is feed:
                try:
                    msg = await asyncio.wait_for(q.get(), 15)
                    await resp.write(f"data: {msg}\n\n".encode())
                except asyncio.TimeoutError:
                    await resp.write(f"event: status\ndata: {json.dumps({'status': feed.status})}\n\n".encode())
        except (ConnectionResetError, asyncio.CancelledError):
            pass
        finally:
            if q in feed.listeners:
                feed.listeners.remove(q)
        return resp


@web.middleware
async def local_only(request, handler):
    # Only this computer, only pages served from here. Every POST must carry a custom header, which a page on
    # another site can't add without a CORS preflight this server never approves.
    if request.remote not in ("127.0.0.1", "::1"):
        raise web.HTTPForbidden()
    origin = request.headers.get("Origin")
    if origin and not origin.startswith(("http://127.0.0.1:", "http://localhost:")):
        raise web.HTTPForbidden()
    if request.method != "GET" and request.headers.get("X-Calc") != "1":
        raise web.HTTPForbidden()
    return await handler(request)


# ------------------------------------------------------------------ desktop integration
def _browser_exe() -> Optional[str]:
    if sys.platform != "win32":
        return None
    pf, pf86, local = (os.environ.get(k, "") for k in ("ProgramFiles", "ProgramFiles(x86)", "LOCALAPPDATA"))
    for p in (Path(pf86) / "Microsoft/Edge/Application/msedge.exe", Path(pf) / "Microsoft/Edge/Application/msedge.exe",
              Path(pf) / "Google/Chrome/Application/chrome.exe", Path(pf86) / "Google/Chrome/Application/chrome.exe",
              Path(local) / "Google/Chrome/Application/chrome.exe"):
        if str(p) and p.exists():
            return str(p)
    return None


def open_window(url: str, app_window: bool = True):
    """Its own window (Edge or Chrome app mode: no tabs or address bar), or a normal browser tab as a fallback."""
    exe = _browser_exe() if app_window else None
    if exe:
        try:
            subprocess.Popen([exe, f"--app={url}", "--window-size=1400,900", "--no-first-run", "--no-default-browser-check"],
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
            return
        except OSError:
            pass
    webbrowser.open(url)


SHORTCUT_NAME = "Perps Risk Calculator.lnk"


def _shortcut_dirs() -> List[Path]:
    if sys.platform != "win32":
        return []
    ps = "[Environment]::GetFolderPath('Desktop'); [Environment]::GetFolderPath('Programs')"
    try:
        out = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True, timeout=15,
                             creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0)).stdout
        return [Path(l.strip()) for l in out.splitlines() if l.strip()]
    except Exception:
        return []


def shortcut_exists() -> bool:
    d = _shortcut_dirs()[:1]
    return bool(d) and (d[0] / SHORTCUT_NAME).exists()


def make_shortcuts():
    """Desktop and Start-menu shortcuts that start the app with no console window, using the app's own icon."""
    if sys.platform != "win32":
        return False, "Shortcuts are only made on Windows."
    exe = Path(sys.executable)
    pyw = exe.with_name("pythonw.exe") if exe.with_name("pythonw.exe").exists() else exe
    env = dict(os.environ, RC_TARGET=str(pyw), RC_ARGS=f'"{HERE / LAUNCHER}"', RC_DIR=str(HERE),
               RC_ICON=str(HERE / "assets" / "icon.ico"), RC_NAME=SHORTCUT_NAME)
    ps = ("$w=New-Object -ComObject WScript.Shell; foreach($f in @([Environment]::GetFolderPath('Desktop'),"
          "[Environment]::GetFolderPath('Programs'))){ $s=$w.CreateShortcut((Join-Path $f $env:RC_NAME));"
          "$s.TargetPath=$env:RC_TARGET; $s.Arguments=$env:RC_ARGS; $s.WorkingDirectory=$env:RC_DIR;"
          "$s.IconLocation=$env:RC_ICON; $s.Description='Position sizing for MyFundedPerps accounts'; $s.Save() }")
    try:
        r = subprocess.run(["powershell", "-NoProfile", "-Command", ps], env=env, capture_output=True, text=True,
                           timeout=30, creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))
    except Exception as e:
        return False, f"Couldn't make the shortcut ({type(e).__name__})."
    if r.returncode != 0:
        return False, "Couldn't make the shortcut."
    return True, "Added to your Desktop and Start menu."


LAUNCHER = "Perps Risk Calculator.pyw"


def load_prefs() -> dict:
    """Your defaults (risk, slippage, last market...). Never holds the key."""
    try:
        return json.loads((keystore.data_dir() / "prefs.json").read_text(encoding="utf-8"))
    except Exception:
        return {}


def already_running(port: int) -> bool:
    import urllib.request
    try:
        with urllib.request.urlopen(f"http://127.0.0.1:{port}/api/config", timeout=1.5) as r:
            return "version" in json.loads(r.read().decode())
    except Exception:
        return False


def main(argv=None):
    p = argparse.ArgumentParser(description="Perps Risk Calculator (local app)")
    p.add_argument("--demo", action="store_true", help="start with a demo account and simulated prices")
    p.add_argument("--port", type=int, default=8787)
    p.add_argument("--symbol", default="NAS100")
    p.add_argument("--key-file", help="read the API key from this file instead of the saved one")
    p.add_argument("--no-browser", action="store_true")
    p.add_argument("--app-window", action="store_true", help="open in its own window (Edge/Chrome app mode)")
    p.add_argument("--exit-when-closed", action="store_true", help="quit shortly after the window is closed")
    p.add_argument("--rest-host", help=argparse.SUPPRESS)
    p.add_argument("--ws-url", help=argparse.SUPPRESS)
    args = p.parse_args(argv)
    url = f"http://127.0.0.1:{args.port}/"
    if already_running(args.port):                     # second launch: just bring up a window
        if not args.no_browser:
            open_window(url, args.app_window)
        return
    a = App(args)
    app = web.Application(middlewares=[local_only])
    app.on_startup.append(a.start)
    app.on_cleanup.append(a.stop)
    app.router.add_get("/", a.index)
    app.router.add_get("/api/config", a.config)
    app.router.add_get("/api/accounts", a.accounts)
    app.router.add_get("/api/accounts/{aid}", a.account)
    app.router.add_get("/api/stream", a.stream)
    app.router.add_post("/api/ping", a.ping)
    app.router.add_get("/api/prefs", a.prefs_get)
    app.router.add_post("/api/prefs", a.prefs_set)
    app.router.add_post("/api/market", a.select_market)
    app.router.add_post("/api/connect", a.connect)
    app.router.add_post("/api/demo", a.demo)
    app.router.add_post("/api/setup", a.setup)
    app.router.add_post("/api/disconnect", a.disconnect)
    app.router.add_post("/api/shortcut", a.shortcut)
    app.router.add_post("/api/quit", a.quit)
    app.router.add_static("/static/", STATIC)
    print(f"Perps Risk Calculator {VERSION} -> {url}   (Ctrl+C to stop)")
    web.run_app(app, host="127.0.0.1", port=args.port, print=None, access_log=None)


if __name__ == "__main__":
    main()
