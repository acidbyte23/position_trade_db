# Position Control Dashboard

A dark green multi-user Python dashboard for conservative position sizing, MariaDB trade storage, Binance Spot price charts, passwordless email login, and automatic stop/target tracking.

## Risk model

```text
realized capital = initial capital + net PnL from closed trades
open stop risk   = sum of stop risk from all open trades
sizing capital   = realized capital - open stop risk
new trade risk   = sizing capital * maximum loss percentage
quantity         = new trade risk / absolute(entry - stop)
```

Every open trade is therefore assumed to hit its stop before the next position is sized.

## Automatic closing

The monitor downloads Binance Spot `1m` candles and evaluates only completed candles. It closes open trades when:

- a long candle low reaches the stop;
- a long candle high reaches the take-profit;
- a short candle high reaches the stop;
- a short candle low reaches the take-profit.

When one candle touches both stop and target, OHLC data cannot reveal the intraminute order. The monitor conservatively records the stop-loss first. Automatic exits are bookkeeping events; this application does not submit exchange orders.

## Install and run

Create the Python environment:

```powershell
python -m venv .venv
.\.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

Create the MariaDB database, schema, and restricted application user using the
local root account:

```powershell
.\.venv\Scripts\python.exe setup_mariadb.py
```

The setup tool prompts for the MariaDB root password without storing it. It
creates `position_control`, creates `position_app` for `127.0.0.1`, grants only
application data privileges, builds all tables, generates an application
password, and writes the connection values to `.env`.

Verify the connection:

```powershell
.\.venv\Scripts\python.exe check_mariadb.py
```

Configure SMTP and `APP_STORAGE_SECRET` in `.env`, then run:

```powershell
.\.venv\Scripts\python.exe dashboard.py
```

Open `http://127.0.0.1:8080/login`. The dashboard process includes the
multi-user automatic trade monitor.

## MariaDB storage model

All live application data is stored in the single MariaDB schema:

- `users` and `magic_links`;
- `accounts`;
- `trades`;
- `capital_transactions`;
- `user_settings`;
- `portfolio_snapshots`.

Every row is associated with a user ID. Email addresses are unique login
identifiers, while trades, settings, capital events, and portfolio samples are
isolated by `user_id`. There are no per-email databases and no live JSON trade
database files.

SQLAlchemy maintains one process-wide pooled engine. The MariaDB application
account is restricted to `SELECT`, `INSERT`, `UPDATE`, and `DELETE` on the
application schema; schema creation remains a root setup operation.

## Migrating previous file-backed data

To import the previous multi-user `data/auth.sqlite3` plus `data/users/*`
files:

```powershell
.\.venv\Scripts\python.exe migrate_file_storage_to_mariadb.py
```

To import one older single-user trade database:

```powershell
.\.venv\Scripts\python.exe migrate_legacy_user.py your@email.com
```

Migration does not delete the source files.

## Dashboard features

- dark mode with green styling;
- realized capital, sizing capital, reserved stop risk and realized PnL;
- interactive candlestick charts;
- `1m`, `5m`, `15m`, `1h`, `4h`, and `1d` chart intervals;
- live ticker price refresh;
- entry, stop and target overlays;
- position preview and trade creation;
- searchable/sortable open and closed trade ledger;
- automatic close reason and trigger-candle timestamp.

## Files

- `dashboard.py` — NiceGUI dashboard, authentication, and embedded monitor
- `database.py` — SQLAlchemy engine and MariaDB table definitions
- `mariadb_stores.py` — MariaDB trade, settings, and portfolio repositories
- `auth_store.py` — MariaDB users and single-use magic links
- `user_workspace.py` — per-user MariaDB workspace binding
- `setup_mariadb.py` — one-time root database/user/schema bootstrap
- `check_mariadb.py` — connection and row-count diagnostics
- `shared_market_data.py` — process-wide Binance request coalescing/cache
- `market_data.py` — Binance Spot REST client
- `monitor.py` / `multi_user_monitor.py` — completed-candle exit monitoring
- `trade_manager.py` — position-sizing and trade-domain calculations

## Important limitations

- Binance symbols must exist on Binance Spot, such as `BTCUSDT`.
- Public market-data availability depends on Binance being reachable.
- A candle trigger is not guaranteed to equal a real fill because slippage and
  gaps are not simulated.
- The monitor records exits in MariaDB; it does not place exchange orders.
- Keep the NiceGUI application on one worker because the shared market-data
  cache is process-local. MariaDB itself remains the shared durable store.

## Chart zoom behavior

The dashboard refreshes market data every 10 seconds without resetting the
current Plotly zoom or pan position. The viewport resets only when the symbol
or timeframe changes.

## Position previews on the chart

`Calculate and preview` no longer prints the internal Python dictionary.
Instead, it:

- draws entry, stop-loss, and optional take-profit lines;
- shades the risk and reward zones;
- places quantity, notional, risk, leverage, and worst-case capital in an
  information box inside the chart;
- shows the important values as readable cards in the trade form;
- opens the market-chart tab automatically.

The preview remains visible during automatic 10-second candle refreshes and
does not reset the current zoom or pan position.

## Live entry and percentage presets

The new-trade form includes:

- **Use live price**: retrieves the latest Binance Spot price for the entered
  symbol and fills the entry field.
- Stop-loss presets: **0.5%, 1%, 2%, 3%, 5%**
- Take-profit presets: **1%, 2%, 3%, 5%, 10%**

Preset prices are based on the current entry value. For long trades, stops are
below entry and targets are above entry. For short trades, that relationship
is automatically reversed.

## Leverage constraint

The selectable maximum leverage has a minimum valid value of **1x**. Both the
dashboard and calculator backend reject values below 1.

## Manual leverage model

Leverage is now an explicit calculator setting with a minimum of **1x**.

The calculation keeps risk tied to account capital:

```text
risk budget = sizing capital × maximum loss percentage
quantity = risk budget ÷ absolute(entry − stop)
position notional = quantity × entry
required margin = position notional ÷ selected leverage
```

Therefore, changing leverage does **not** multiply the permitted loss. It
changes the collateral required for the same stop-risk-sized position.

Example with 100 USDT capital, 1% risk, entry 60,000, stop 59,000 and 3x:

```text
maximum loss:       1 USDT
quantity:           0.001 BTC
position notional: 60 USDT
selected leverage:  3x
required margin:   20 USDT
```

If the chosen leverage is too low to fund the calculated notional, the preview
shows the minimum required leverage and the trade cannot be opened until the
setting is increased.

## Take-profit return estimate

When a take-profit is entered, the calculator now shows:

- estimated gross profit at TP;
- return on required margin;
- return on sizing capital;
- reward-to-risk ratio;
- projected sizing capital at TP.

The estimate excludes fees, funding, spread, slippage, and tax.

## Live portfolio yield graph

The Trade Ledger page now contains a graph above the trade entries. It combines:

- the realized yield history after closed trades;
- live total portfolio yield, including open positions;
- real-time unrealized PnL for every open symbol.

Open-position prices are retrieved every 10 seconds. The dashboard keeps the
latest two hours of 10-second live graph samples in memory. Realized history and persistent live samples remain available from MariaDB after restarting.

## Candle-only chart scaling

The main market chart calculates its vertical range exclusively from the
loaded candle highs and lows, with 4% padding. Entry, stop-loss and
take-profit overlays no longer affect the scale. Levels outside the current
candle range are clipped until price approaches them.

## Shared ticker selection

The market chart, new-trade calculator, and ledger now use one synchronized
ticker state.

- Committing a ticker on any tab updates every other ticker field.
- Selecting an open-trade overlay selects that trade's ticker globally.
- The ledger includes a **Show on chart** button.
- Changing the ticker clears an incompatible trade overlay or stale
  calculation preview.

## Open positions on the market chart

The main chart automatically draws every open position matching the selected
ticker.

For each position it shows:

- entry, stop-loss, and take-profit lines;
- an entry marker at the opening timestamp;
- quantity and selected leverage;
- live unrealized PnL based on the newest candle price;
- live return on required margin;
- current profit/loss expressed in R;
- aggregate PnL, margin, and stop risk for the ticker.

The open-trade selector now highlights one position with thicker lines; it no
longer controls whether other positions are visible. Chart scaling continues
to use candle highs and lows only.

## Trade lifecycle markers and offline catch-up

The market chart shows trade lifecycle points when they fall inside the loaded
candle window:

- a triangle marks the trade start at `opened_at` and the entry price;
- an X marks the trade end at the actual trigger-candle time and exit price;
- a dotted connector links start to end when both are visible;
- exit hover details show PnL, close reason, automatic/manual source, actual
  close time, and the later detection time when applicable.

The automatic monitor now stores the newest completed 1-minute candle checked
for every open trade. When the application starts after being offline, it
requests all missing 1-minute candles in pages of up to 1000, processes them
oldest-first, and closes the trade on the first historical SL/TP hit.

The candle which was already in progress when a trade was opened is skipped,
because its OHLC values may include movement from before the trade existed. If
a historical candle touches SL and TP, the stop-loss remains the conservative
result.

## Detailed right-side liquidity profile

The main market chart includes a selectable profile on the right side.

### Live order-book mode

This mode fetches the current Binance Spot order book and aggregates up to
1,000 levels into the selected number of price bins. It shows:

- bid and ask quote-notional liquidity;
- bid/ask depth imbalance;
- current spread in price units and basis points;
- the largest visible bid wall and ask wall;
- per-bin bid, ask, and combined notional in the hover details.

This is a live snapshot of resting orders and updates with the normal
10-second dashboard refresh. Order-book liquidity can be cancelled before
execution and should not be treated as guaranteed support or resistance.

### Candle-volume mode

This mode distributes the loaded candles' volume across their high-low price
ranges and displays:

- estimated buy and sell volume;
- point of control (POC);
- 70% value-area high and low (VAH/VAL);
- high-volume nodes and low-volume nodes;
- directional candle-volume delta.

The buy/sell split is inferred from candle direction and is not true aggressor
order flow.

The candlestick y-axis still scales only from candle highs and lows. The
profile, walls, POC, and value-area levels do not alter candle scaling.

## Full-height order-book panel

Live order-book depth no longer has to share the multi-day candle price axis.

The default **Detailed depth** mode:

- gives the right profile an independent price axis;
- derives its range from the actual 1,000-level order-book snapshot;
- centers the panel around the current bid/ask midpoint;
- uses the complete vertical height for the available depth;
- defaults to 30% of chart width;
- keeps candle scaling completely independent.

The **Chart aligned** option remains available when exact vertical alignment
between book levels and candle prices is more important than profile detail.

The profile width can be selected from 22%, 26%, 30%, 34%, or 38%.

## Persistent dashboard preferences

The dashboard stores each user's preferences in the MariaDB `user_settings` table and restores them whenever the application or browser page is opened again.

Saved values include:

- shared ticker;
- timeframe;
- liquidity-profile mode, bin count, visibility, scale, and width;
- active tab;
- highlighted open trade, when it still exists;
- long/short selection;
- entry, stop-loss, and take-profit draft values;
- maximum loss percentage;
- quantity step;
- leverage multiplier.

Temporary chart zoom and unsaved calculation results remain session-only. Live portfolio samples are stored in MariaDB. Use **Reset saved UI** in the header to restore defaults on the
next page reload.

## Price-aligned liquidity ladder

The live order book now always uses the same vertical price axis as the
candlesticks.

- The white **MARK** line is the live bid/ask midpoint.
- Green bid bins are strictly below the mark.
- Red ask bins are strictly above the mark.
- The mark is a hard bin boundary, so a price bin cannot contain both sides.
- Up to 5,000 public Binance depth levels are requested to maximize coverage
  of the visible chart range.
- Bid wall, ask wall, and all order-book levels use their true candle-axis
  price coordinates.
- The candle chart remains scaled from candle highs and lows only.

The horizontal zero line in the profile separates bid depth on the left from
ask depth on the right. The statistics panel reports how much of the visible
chart range is covered by the available order-book snapshot.

## Persistent watchlist

A watchlist is shown above all dashboard tabs and is stored in the user's MariaDB settings row.

Capabilities:

- add a custom Binance Spot ticker;
- add the currently selected ticker;
- remove symbols;
- reorder symbols;
- click a ticker to select it across the chart, calculator, and ledger;
- display live price and 24-hour percentage change;
- display 24-hour high and low;
- show open-trade count and current unrealized PnL per ticker;
- refresh all watchlist values every 10 seconds.

The list supports up to 20 unique symbols. New tickers are validated against
the Binance public 24-hour ticker endpoint before being saved. A missing or
delisted symbol is isolated so it does not prevent other watchlist entries
from refreshing.

## Adaptive price formatting and dashboard unrealized PnL

Prices are now capped to a sensible precision throughout the chart,
liquidity summaries, watchlist, trade markers, and live-price header.

Very small values use zero-count notation instead of scientific notation or
long runs of zeros:

```text
0.000000001     -> 0.0{8}1
0.000000001234  -> 0.0{8}1.234
```

The number in braces is the count of zeros between the decimal point and the
first significant digit.

Price inputs retain up to 16 decimal places so micro-priced assets are not
rounded to zero.

The main account dashboard now also shows a live **Unrealized PnL** card. It
uses the same current mark-price calculation as the ledger and refreshes every
10 seconds.

## Reliable chart-setting persistence

Timeframe, right-profile mode, profile bins, panel width, and liquidity
visibility now listen to Quasar's `update:model-value` event rather than a
generic browser `change` event.

The dashboard also writes the current chart preferences:

- whenever one of those controls changes;
- when a select loses focus;
- once after the page controls are restored;
- during every normal 10-second chart refresh.

Preferences are saved before market-data requests, so a Binance/network error
cannot prevent the UI choices from being stored. A small status line below the
chart reports the most recent settings-save time.

## Trade-duration backgrounds

Every stored trade matching the selected ticker now shades its active interval
on the candlestick time axis.

- Long trades use a subtle green background.
- Short trades use a subtle red background.
- Closed trades shade from `opened_at` to the actual trigger-candle close time
  or manual close time.
- Open trades shade from `opened_at` to the newest loaded candle.
- The highlighted trade uses a slightly stronger tint and dotted border.
- A small label at the top identifies the short trade ID, direction, and
  status.
- Overlapping trades naturally create a slightly brighter combined region.

Each interval is clipped to the currently loaded candle range, so historical
trades cannot stretch or reset the chart's x-axis. The shading belongs only to
the candle panel and does not cover the right-side liquidity profile.

## Plotly trade-window compatibility fix

Trade-duration backgrounds now use an explicit `layout.shape` rectangle with:

```text
xref = x
yref = paper
y0   = 0
y1   = 1
```

This avoids Plotly's `add_vrect` axis-domain rewriting, which could turn
`y domain` into the invalid reference `y domain domain`. The rectangle still
uses the candle time axis horizontally, does not affect candle price scaling,
and remains behind chart traces.

## Order-book overlays clipped to the right panel

The order-book profile still shares the candlestick y-axis, so every liquidity
level remains aligned to its true market price. However, all order-book visual
elements are now horizontally clipped to the profile panel:

- bid and ask bars;
- green/red depth backgrounds;
- the white MARK separator;
- bid-wall and ask-wall lines;
- liquidity annotations and statistics.

The MARK line no longer crosses the candlestick area. A slightly stronger
vertical divider and subtle panel background make the separation clear.
Trade-entry, SL, TP, and lifecycle visuals remain on the candle panel.

## Passwordless email login and per-user data

The dashboard is protected by single-use email links. Users enter an email at
`/login`, receive a short-lived token URL, and are signed in after opening it.

Users and SHA-256 token hashes are stored in MariaDB. Every trade, setting,
capital event, and portfolio sample is linked to the authenticated `user_id`.
Raw email addresses are never used as table names, database names, or file
paths.

Magic links expire after 15 minutes by default, are single-use, and are
rate-limited to one request per minute per email. Browser sessions expire after
30 days by default.

### SMTP setup

Configure the SMTP values in `.env`. `APP_BASE_URL` must be reachable from the
device opening the email. Run `smtp_diagnostics.py` to verify authentication
and TLS before starting the dashboard.

### Automatic monitoring

The embedded background monitor iterates over all initialized MariaDB accounts
every 10 seconds. Each account's SL/TP closure and historical 1-minute catch-up
logic operates on its own rows, while market candles are fetched once per
ticker through the shared market-data hub.

## Email delivery diagnostics

`EMAIL_MODE=console` deliberately does not send external email. The login page
now states the active delivery mode and shows a clickable local login link in
console mode.

For real delivery, configure SMTP in `.env`, then run:

```powershell
.\.venv\Scripts\python.exe smtp_diagnostics.py
```

Every attempt is recorded in `data/email_delivery.log`. A token is revoked
automatically when SMTP delivery fails.

## Account onboarding and capital cash flows

New accounts are redirected to `/setup` and must choose their starting virtual
capital before the dashboard is created.

The **Account** tab supports virtual deposits and withdrawals. These events
change available capital and position sizing, but never change realized PnL.
Withdrawals cannot consume capital reserved by open-trade stop risk.

Portfolio return is calculated as a cash-flow-adjusted time-weighted return,
so deposits are not mistaken for profit and withdrawals are not mistaken for
loss.

## Persistent portfolio graph

Each account has isolated rows in the `portfolio_snapshots` MariaDB table. The UI refreshes every
10 seconds and persists one sample per minute, plus immediate samples after
deposits or withdrawals. The graph therefore survives logout, browser refresh,
and application restart.

## Shared market-data hub

All dashboards and automatic trade monitors use one process-wide
`SharedMarketData` instance. Identical concurrent requests are coalesced, and
short-lived data is cached by symbol and request type.

For example, 100 users viewing `BTCUSDT` during the same refresh window reuse:

- one current-candle request per timeframe;
- one order-book request;
- one last-price request;
- one 24-hour ticker snapshot.

The multi-user exit monitor groups open trades by ticker, prefetches the full
missing completed-1m range once from the earliest user checkpoint, and then
replays that shared candle range against each user's private trade database.
Long historical ranges can still require multiple Binance pages because the
exchange limits each response to 1000 candles.

This cache is shared inside one Python process. Keep NiceGUI on one worker. A
multi-worker or multi-server deployment should move the hub to Redis or a
central WebSocket market-data service.

## Windows connection-reset message

A browser tab, proxy, or network adapter can abruptly close a socket and cause
Windows Proactor asyncio to print `WinError 10054`. The dashboard continues
running. A narrow exception filter now suppresses only that known
`_call_connection_lost` disconnect message; all other asyncio exceptions are
still reported.

## Correcting an open trade from the ledger

The **Trade ledger** tab contains an **Edit open trade** card. Select an open
trade and correct its entry, stop loss, or take profit.

The trade side and quantity are preserved. The application recalculates:

- notional value;
- stop distance and stop-risk amount;
- actual risk percentage;
- required margin and minimum leverage;
- take-profit PnL and reward-to-risk estimates.

Each correction is appended to `metadata.edit_history` in the trade payload,
including the old values, new values, timestamp, and correction reason.

Closed trades are deliberately read-only because changing a closed entry would
alter realized PnL and historical account equity. Changing an open SL or TP
resets its monitor checkpoint so completed candles are replayed against the
corrected levels.

## AcidByte logo, favicon, and donation footer

The dashboard uses the original branding asset names:

```text
assets/acid-byte-logo.png
assets/acid-byte-icon.png
```

The full logo is displayed at the upper-left of the main dashboard and the
icon is used as the browser favicon. When either original asset is missing,
the interface uses a compact built-in `AB` fallback instead of showing a
broken image.

The bottom of the dashboard contains this ETH/BNB EVM coffee donation address:

```text
0x2dda5d9966dca1fb1cbf087296d3921626e553a6
```

A copy button writes the address to the browser clipboard.

## Browser favicon refresh

The AcidByte favicon is served directly from the supplied PNG:

```text
/assets/acid-byte-icon.png?v=3
```

The page declares both `rel="icon"` and `rel="shortcut icon"` with
`type="image/png"`. The version suffix prevents browsers from reusing the
previous cached favicon.

## Login-page disclaimer

The login page displays a visible disclaimer explaining that:

- the platform does not provide financial advice;
- stored trades are virtual records and not real exchange orders;
- the platform is a personal-use position-planning, risk-calculation,
  journaling, and trade-order-book tool;
- users remain responsible for their own financial decisions and real trades.

## Native NiceGUI PNG favicon

The supplied PNG is configured through NiceGUI itself:

```python
ui.run(
    title="Position Control",
    favicon=str(ACIDBYTE_ICON_FILE),
    ...
)
```

This prevents NiceGUI's default tab icon from overriding custom HTML favicon
tags. The file remains:

```text
assets/acid-byte-icon.png
```

## Clean production login UI

Operational email details are not exposed to visitors. The login page no
longer displays SMTP host, port, encryption mode, delivery-log paths, or
console diagnostics.

Visitors only see:

- a neutral confirmation after requesting a login link;
- a generic retry message when delivery fails;
- the legal disclaimer.

NiceGUI's framework reconnect overlay is hidden so infrastructure status
messages are not shown in the public interface. Server-side logging and email
delivery diagnostics remain available to administrators.

## Disclaimer acceptance and liability

Use of the platform is explicitly at the user's own responsibility and risk.
By logging in, the user confirms that they understand and accept full
responsibility for using the platform.

The disclaimer also states that AcidByte is not liable for the user's
decisions, actions, real trades, losses, damages, or other consequences arising
from use of the platform.

## Reliable MariaDB trade ledger

The Trade Ledger now refreshes the user's MariaDB repository before rendering.
This makes trades created, edited, or resolved by another browser session or
the background SL/TP scanner visible without requiring a new login.

The previous AG Grid ledger was replaced with NiceGUI's native QTable. The
table has:

- an explicit total/open-trade counter;
- a clear empty state;
- sortable columns;
- pagination;
- horizontal scrolling for all price, risk, and PnL fields.

## Weekly and monthly Market Chart timeframes

The Market Chart timeframe selector now includes:

```text
1w
1M
```

`1w` uses Binance weekly candles and `1M` uses Binance calendar-month candles.
Both selections are stored per user and restored after login or page reload.

## Automatic refresh only

Manual **Refresh now** and **Refresh ledger** buttons have been removed.

The dashboard continues to:

- refresh live market, portfolio, watchlist, chart, and ledger data every
  10 seconds;
- populate the ledger automatically when its panel is initialized;
- update after trade creation, correction, deposit, withdrawal, and automatic
  SL/TP resolution.

## Fixed portfolio chart ranges

The portfolio-performance chart includes these fixed range buttons:

```text
1D  1W  1M  6M  1Y  4Y  ALL
```

The buttons only change the visible time window. Stored portfolio samples are
not aggregated or removed. Plotly's existing `uirevision` keeps the selected
range stable while live data is refreshed.

## Telegram SL/TP notifications

Users can connect a private Telegram chat from the **Account** tab. The
dashboard creates a short-lived, single-use deep link. Opening the link and
pressing **Start** links that Telegram chat to the logged-in account.

After linking:

- the bot sends an automatic message when a virtual trade reaches stop loss;
- the bot sends an automatic message when a virtual trade reaches take profit;
- notifications work while the user is logged out;
- users can disable notifications, send a test, or disconnect;
- `/status` and `/disconnect` are supported in the private bot chat.

Trade-close events use a MariaDB outbox. Missing SL/TP notifications are
reconstructed from closed trades after a restart, and failed sends remain
pending for retry.

### Existing MariaDB installation

Run the migration as root before starting the new application version:

```bash
sudo mariadb position_control < add_telegram_tables.sql
```

### Bot configuration

Create the bot with `@BotFather`, then add this to `.env`:

```env
TELEGRAM_BOT_TOKEN=123456789:replace_with_real_token
TELEGRAM_BOT_USERNAME=YourPositionControlBot
```

Do not include `@` in `TELEGRAM_BOT_USERNAME`.

Verify the token:

```bash
.venv/bin/python telegram_diagnostics.py
```

Restart the application after changing `.env`.

## Telegram command menu and account onboarding

The bot provides a persistent button menu for every interaction. Linked users
can request live portfolio status, list open trades, enable or disable SL/TP
alerts, send a test alert, inspect connection status, open the website, view
help, or disconnect Telegram.

Commands are also available:

```text
/portfolio
/trades
/alerts_on
/alerts_off
/test
/status
/website
/help
/disconnect
```

A Telegram user without a linked Position Control account can press **Create /
log in** or use `/register`. The bot asks for an email address and sends the
same secure, short-lived magic login link used by the website. Opening that
email link verifies the account and securely connects the private Telegram chat
to that user. The bot never links a chat merely from an entered email address;
email-link verification must complete first.

Users who have verified an account but have not entered starting capital are
sent to the website setup page before portfolio and trade commands become
available.

## Telegram donation button

The persistent Telegram menu includes a **☕ Donate** button for both linked
and unlinked users. The equivalent command is:

```text
/donate
```

The bot displays the AcidByte ETH/BNB EVM address as copyable code:

```text
0x2dda5d9966dca1fb1cbf087296d3921626e553a6
```

It also provides Etherscan and BscScan buttons for independent address
verification. Users are reminded to select the correct EVM network and verify
the address before sending.
