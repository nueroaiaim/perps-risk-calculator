# Perps Risk Calculator

**Size every trade to the dollar on MyFundedPerps: crypto, indices and every other market.**

On a prop perps account, the size you *want* and the size you *get* are rarely the same.

- **Tight stops:** the account's leverage cap limits position size, so you risk far less than you planned. On a $1K account at 12x, a 15-pt NAS100 stop risks about $6.80 when you planned $10.
- **Wide stops:** one loss can eat most of your daily-loss room before you notice.

Perps Risk Calculator reads your live account and market data from the MyFundedPerps API. Give it a stop and a risk, and it shows:

- **The exact size to order**
- **What a stop-out really costs you**
- **When the leverage cap is cutting your risk**
- **Whether one loss would hit your daily limit or your max-loss floor**

![Perps Risk Calculator](assets/screenshot.png)

## Features

- **Live account:** equity, daily-loss room and max-loss room, refreshed automatically.
- **Live price** from the MyFundedPerps market-data WebSocket. The entry price follows it until you type your own.
- **Long or short, stop as a distance, a % of price, or a stop price**, with risk in dollars or as a % of your remaining room.
- **Every MFP market:** a searchable picker grouped by crypto, indices and the rest. Each market uses its own leverage cap, size step, minimum order and price decimals. That covers BTC at 98,000 and kPEPE at 0.0198, and both size correctly.
- **Order card:**
  - Size to order (one click copies it), notional and leverage used.
  - Real loss at the stop, as a share of what you planned.
  - Stop price, fees, and 1R / 2R / 3R target prices with their payouts.
- **Leverage-cap warning:** shows the largest position you can hold, and the smallest stop that still gets your full risk.
- **Room warnings:** red if one loss would hit the daily limit or the floor, amber if it uses half or more of your max-loss room.
- **Stop ladder:** size, notional and real loss for stops from ¼× to 4× your current stop. Click a row to use it.
- **Slippage, fees and leverage use:** optional. They're added to the stop, so the real loss stays at or under your risk.
- **Demo mode:** a sample account with simulated prices, no key needed.
- **A real desktop app on Windows:** its own window and icon, a Start-menu entry, a three-step setup guide for your key (no terminal commands), and a short tour of the main screen you can replay from the ⋯ menu.
- **Remembers your setup:** risk, slippage, fees, side, market and account carry over between sessions (stored in your user profile, never the key).
- **Command-line version** (`risk_calc.py`), for quick answers and scripting.

## Install (Windows)

1. Install [Python 3.9+](https://www.python.org/downloads/) if you don't have it.
2. Download this project and unzip it anywhere.
3. Double-click **`Perps Risk Calculator.pyw`**.
   - The first run sets itself up (about 20 seconds, one time only).
   - The calculator opens in its own window. No console, no browser tabs.
4. The setup guide walks you through making a **Read Only** API key on MyFundedPerps, checks it, and sets your default risk. Or choose **Try it with demo data**.
5. Leave **Add to Desktop and Start menu** on, and from then on open it like any other app.

Close the window when you're done; the app shuts itself down a few seconds later.

On macOS or Linux: `pip install -r requirements.txt`, then `python3 app.py`. It opens in your browser at `http://127.0.0.1:8787`.

## Security and API use

- **Read only.** The app never places, changes or closes orders. A Read Only key is all it needs, and all you should give it.
- **Your key is stored by Windows, not by the app.** You paste it once; it goes into Windows Credential Manager (the macOS Keychain or the Linux keyring elsewhere). It's never written into the project folder, so it can't end up in a commit.
- **Your key never goes back to the page.** After you connect, it stays in a small server on your own computer. The page only ever receives account figures, market rules and prices. The key is never printed or logged. **⋯ → Remove key from this computer** deletes it.
- **Local only.** The server listens on 127.0.0.1 and refuses requests from any other computer or website. Every change (connecting a key, switching modes) needs a header that other sites can't send.
- **Built to MyFundedPerps' builder guidelines:**
  - **WebSocket for prices:** one market-data connection, used instead of REST polling. On markets that publish candles rather than trades, the latest 1-minute candle is requested over that same socket.
  - **Back-off:** it backs off on 429 and 5xx responses and respects `Retry-After`.
  - **Keys out of the repo:** keys live in the system credential store, and `.gitignore` covers common key files.
- **Sandbox keys** (`fp_test_`) work for the account side. Market data needs a live key, so with a sandbox key, type the entry price yourself.

## Command line

```
python risk_calc.py --table --risk 10
python risk_calc.py --stop 15 --risk 25%
python risk_calc.py --symbol BTC --stop 1% --risk 10
python risk_calc.py --stop "26950 26935" --risk 10 --slip 1.5 --fee-rate 0.00003
python risk_calc.py --offline --equity 1000 --price 26970 --leverage 12 --risk 10 --table
```

`python risk_calc.py --help` lists all options.

## How the math works

On a perp, P&L = size × price move.

1. To lose `risk` dollars at the stop: size = risk ÷ (stop + slippage + fees per unit).
2. The leverage cap allows at most equity × leverage ÷ price.
3. The order size is the smaller of the two, rounded down to the market's size step. It must also meet the market's minimum size and minimum order value.
4. Real loss = size × (stop + slippage) + round-trip fees.

When step 2 is the smaller number, the leverage cap is cutting your risk. The smallest stop that still gets your full risk is risk ÷ max size.

The math lives in `sizing.py`, with no network calls, and is mirrored in the page. To run the tests:

```
python tests/test_sizing.py
```

## Project layout

| File | What it is |
|---|---|
| `Perps Risk Calculator.pyw` | Windows launcher: first-run setup, opens the app window |
| `app.py` | Local server: MFP REST + WebSocket client, serves the page |
| `keystore.py` | Saves the API key in Windows Credential Manager |
| `static/index.html` | The calculator UI (no build step) |
| `sizing.py` | Position-size math |
| `risk_calc.py` | Command-line version and the read-only API client |
| `static/fonts/` | IBM Plex Sans and Mono (SIL Open Font License) |

## Roadmap

- Live position view: real risk on open positions against your rooms.
- Alerts (Discord or desktop) when a planned trade would breach a rule.
- Saved presets per account (risk %, slippage, fees).

## Disclaimer

This is a calculator, not trading advice, and it promises no results. Check every order before you send it. Fills, slippage and fees can differ from the estimate.

This is not official MyFundedPerps software.

MIT licensed.
