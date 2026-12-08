# SeatLedger

SeatLedger is a ticketing race lab. Send two buyers or a burst of twelve after one concert seat and see one hold win. The venue map and audit trail show what happens when the winning checkout retries, confirms, cancels, or times out.

## What the interface demonstrates

- **Inventory under contention:** Every buyer sends a distinct HTTP request to the same seat. The result shows the winning hold, conflicts, and any request errors separately.
- **Safe retries:** The same hold key replays the original HTTP status and response, without reserving again or extending the timer. That also applies to a losing request; retries are not new attempts.
- **Hold lifecycle:** Canceling a hold returns the seat to the venue. Confirmation claims it; expiration or cancellation invalidates the old token. Different browser tabs show the same inventory without sharing checkout tokens.
- **Persistent audit:** A seat-filtered timeline shows grants, conflicts, replays, cancellations, bookings, and expirations. It omits the tokens and request keys.

## How it works

The browser submits requests to a threaded Python server that uses SQLite in WAL mode. Each mutation takes an immediate transaction before reading the seat, so two competing writers can't both decide the same seat is free. A single current row per seat and a unique token distinguish a hold from an earlier lease on the same seat. Confirmation and cancellation run under the same lock, so the first committed outcome wins that race too.

Reads take a consistent snapshot of inventory and history. Expiration is visible as soon as the lease ends; the next write records it and removes the stale hold. The audit is application history for a local demo, not tamper-proof evidence.

## Interview discussion

The simplest system design question here is what to do after a request times out but the database has already committed. Holding the seat and recording the response in the same transaction makes retry behavior predictable. A good scaling follow-up is how to preserve that invariant with independent seats or a different database: SQLite serializes all writes, not just competing requests for one seat.

The HTTP tests exercise real concurrent requests. The Chromium test covers the two-tab flow, a burst, retries, cancellation, confirmation, expiry, filtering, and persistence across reload. This prototype does not handle payment, customer accounts, multi-node deployment, or retention limits.

[Local guide](docs/RUN.md)

The hosted version uses PostgreSQL and a signed per-browser venue cookie. Its write lock is per venue, which isolates the demo's browsers and leaves unrelated venues free to make progress independently. [Hosting design and configuration](docs/VERCEL.md)
