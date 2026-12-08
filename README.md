# SeatLedger

Two buyers race for one concert seat. The browser shows the winner, the conflict, and what happens when checkout retries a request.

**Windows:** Run `py -3 app.py --hold-seconds 15`, then open http://127.0.0.1:8101. Python 3.10+, no dependencies. On macOS/Linux use `python3` instead of `py -3`.

## What to demo

1. Select A1 and click **Race two buyers**. One request gets 201, the other 409.
2. Click **Retry same request**. The original result comes back; no second hold is created.
3. Confirm the booking or let a hold expire, then select another seat. For a clean demo, start with `--db fresh.sqlite3`.

An SQLite write transaction locks before it checks the seat. A seat has only one authoritative row, and request keys remember the original result. Confirmation checks expiry inside its own transaction.

**Tests:** `py -3 -m unittest -v`. Local educational prototype only: no payments, authentication, multi-node deployment or cleanup of old request keys.

Optional browser regression: install Playwright and Chromium with `py -3 -m pip install playwright` and `py -3 -m playwright install chromium`, then run `py -3 browser_smoke.py`. This tests the actual click flow at mobile width.
