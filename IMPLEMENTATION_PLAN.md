# Market and limit order implementation

## Delivered architecture

1. **Calculator**
   - Adds a persistent `Market` / `Limit` selector.
   - Market creation fetches a fresh source quote and stores an immediately
     open virtual position.
   - Limit creation uses the entered price and stores a `pending` order.

2. **Risk and persistence**
   - Pending orders reserve their full configured stop risk immediately.
   - `order_type`, placement time, fill time, fill source and fill-candle
     metadata live in the existing trade JSON payload.
   - The existing MariaDB `trades.status` field supports `pending`, so no
     database migration is required.

3. **Background fills**
   - The process-wide monitor checks every initialized account, including when
     no browser is connected.
   - Completed one-minute candles are replayed oldest-first from the placement
     timestamp or saved checkpoint.
   - Long limits fill when candle low is at or below the limit; short limits
     fill when candle high is at or above it.
   - A live quote fills an already marketable order without waiting for the
     next completed candle.
   - Fills use the configured limit price. The fill candle is checkpointed and
     is not reused for SL/TP evaluation because OHLC cannot determine event
     order inside that candle.

4. **After the fill**
   - Status changes atomically from `pending` to `open`.
   - `opened_at` becomes the fill time and the trade enters the existing
     automatic SL/TP workflow.
   - Offline portfolio history starts only at the fill; pending orders never
     create unrealized PnL.

5. **Telegram delivery**
   - A `limit_filled` event is written to the existing reliable MariaDB
     notification outbox.
   - It is idempotent per user/trade/event and retries on delivery failure.
   - It is sent only for linked users whose trade-alert setting is enabled and
     whose connection predates the fill.

6. **Dashboard behavior**
   - Pending limit orders have their own ledger status and order-type column.
   - The chart draws a dotted pending-limit level without showing it as an
     active position.
   - Reserved risk and pending-order count appear in account metrics.
   - Deleting a pending order acts as cancellation and releases its risk.

## Deployment

Replace the source tree, keep the existing `.env`, install dependencies from
`requirements.txt`, run `add_exchange_connections.sql`, and restart the single
dashboard process. The migration adds encrypted BloFin credential storage.

## Exchange-ready controls delivered

- Market, limit, post-only, IOC, and FOK order intent
- Cross and isolated margin intent
- One-way and hedge position modes
- Reduce-only intent
- Last, mark, or index trigger source for TP and SL
- Requested, filled and remaining quantity fields
- Client order IDs and cancellation/rejection audit fields
- Dedicated open-position table below the market chart
- Encrypted, masked BloFin demo/live credential storage with trading disabled

## Operational checks

1. Create a long limit below the current quote and verify `PENDING` in the
   ledger.
2. Confirm sizing capital falls by the reserved stop risk.
3. Let a completed one-minute candle touch the limit and verify status becomes
   `OPEN` at the exact configured limit.
4. Confirm one Telegram fill message arrives when trade alerts are enabled.
5. Restart the application with an older pending order and verify historical
   candle replay finds the earliest fill.
6. Confirm later SL/TP resolution and Telegram notification remain unchanged.
