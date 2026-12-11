# Repo bugs and issues found (2026-12-10 / 2026-12-11)

For an AI agent working in this repo. Scope: only issues in files of this repo.
They were found while reviewing a production run of the collector
(`npm run dev` under pm2). Nothing here is committed yet; do not push changes
without an explicit request from the user.

## Summary

| # | Issue | File | Severity | Status |
|---|---|---|---|---|
| 1 | Hourly file rotation writes into the previous hour's file | `src/storage/jsonl-writer.ts` | Medium | Fix verified, diff and test below |
| 2 | Chainlink feed returns no data (Polymarket retired RTDS price topics) | `src/collectors/btc/chainlink-feed.ts` | **High** | Open, needs a credentials decision |
| 3 | Feed failures are silent (notice dropped, endless reconnects) | `chainlink-feed.ts`, `src/utils/reconnecting-socket.ts`, stats line in `src/index.ts` | Medium | Open |
| 4 | README and `.env.example` say no API key is needed | `README.md`, `.env.example` | Low | Open (depends on #2) |

Suggested order: #1, then #3, then #2 and #4 once the user decides about #2.

Definition of done for every change:

```bash
npm run typecheck && npm run lint && npm test
```

---

## 1. Hourly file rotation bug

**File:** `src/storage/jsonl-writer.ts` (class `BufferedJsonlWriter`).

**Behavior.** Records are written to `data/<category>/YYYY-MM-DD/HH.jsonl`
by the UTC hour of each record's timestamp (`src/storage/file-rotation.ts`).
After an hour boundary, records of the new hour can keep going into the
previous hour's file for up to about an hour. No data is lost, but file
boundaries are wrong.

**Root cause.** `append()` sets `currentKey` / `currentPathValue` to the new
hour's key as soon as a record with a different key is queued (around lines
72-74), before the stream is rotated. `ensureStream(key)` then early-returns
(around line 142):

```ts
if (this.stream && this.currentKey === key && this.currentPathValue === key) return;
```

`currentKey` was already updated by `append()`, so the check passes while the
open stream still points at the old hour's file. Rotation only happens when
older-key records are still queued at drain time, which is timing dependent.

**Evidence.** Collector healthy the whole time (0 restarts, 1,300-2,200
events/s), yet one hour file had about twice the normal rows and the next hour
file almost none (for example 8.8M rows in hour 16 and 232 rows in hour 17 for
`polymarket`; 39 rows in hour 17 for `btc`). After applying the fix on the
production machine, `01.jsonl` stopped growing exactly at the hour boundary
and `02.jsonl` started, for both categories.

**Fix.** Track the file the open stream is actually writing to in a separate
field (`openKey`) and compare against it in `ensureStream()`. Keep
`currentKey` / `currentPathValue` untouched (still used by the path getter near
line 50 and by `append()`). No change to queue, backpressure, flush, file
format, or public API. This diff applies cleanly to current `main`:

```diff
--- a/src/storage/jsonl-writer.ts
+++ b/src/storage/jsonl-writer.ts
@@ -33,6 +33,8 @@
   private stream: WriteStream | null = null;
   private currentPathValue: string | null = null;
   private currentKey: string | null = null;
+  /** Path of the file the open stream is actually writing to (not the announced one). */
+  private openKey: string | null = null;
   private queue: Array<{ line: string; key: string }> = [];
   private drainPromise: Promise<void> = Promise.resolve();
   private closed = false;
@@ -92,6 +94,7 @@
     await new Promise<void>((resolve) => {
       const s = this.stream;
       this.stream = null;
+      this.openKey = null;
       this.currentPathValue = null;
       this.currentKey = null;
       if (s) {
@@ -139,7 +142,7 @@
   }
 
   private async ensureStream(key: string): Promise<void> {
-    if (this.stream && this.currentKey === key && this.currentPathValue === key) return;
+    if (this.stream && this.openKey === key) return;
     // Rotate: close the old stream before opening the new file.
     if (this.stream) {
       await new Promise<void>((resolve) => {
@@ -150,6 +153,7 @@
         s.once("close", () => clearTimeout(t));
       });
       this.stream = null;
+      this.openKey = null;
       this.currentKey = null;
       this.currentPathValue = null;
     }
@@ -163,6 +167,7 @@
       stream.once("error", (err: Error) => reject(err));
     });
     this.stream = stream;
+    this.openKey = key;
     this.currentKey = key;
     this.currentPathValue = key;
     this.logger.debug(`rotated ${this.category} writer to ${key}`);
```

**Regression test.** Add to `tests/jsonl-writer.test.ts` or a new
`tests/jsonl-rotation.test.ts`. The existing "rotates files by UTC hour" test
does not catch the bug because it appends both records before flushing. This
test flushes at the boundary so the queue is empty when the first next-hour
record arrives. Verified: it fails on current `main` and passes with the fix.

```ts
import { describe, expect, it } from "vitest";
import { mkdtemp, readFile, rm } from "node:fs/promises";
import { tmpdir } from "node:os";
import { join } from "node:path";
import { BufferedJsonlWriter } from "../src/storage/jsonl-writer.js";
import { createLogger } from "../src/utils/logger.js";

const logger = createLogger("silent");

describe("JSONL writer hour rotation (regression)", () => {
  it("writes next-hour records to the next hour's file even when the queue was drained at the boundary", async () => {
    const dir = await mkdtemp(join(tmpdir(), "nn-pm-"));
    const w = new BufferedJsonlWriter(dir, "btc", logger);
    const t16 = Date.UTC(2026, 11, 10, 16, 59, 59, 900);
    const t17 = Date.UTC(2026, 11, 10, 17, 0, 0, 100);
    await w.append({ n: 1 }, t16);
    await w.flush(); // queue is empty when the first next-hour record arrives
    await w.append({ n: 2 }, t17);
    await w.append({ n: 3 }, t17 + 1);
    await w.flush();
    await w.close();

    const lines = async (f: string) =>
      (await readFile(join(dir, "btc", "2026-12-10", f), "utf8"))
        .split("\n")
        .filter((l) => l.trim() !== "");
    expect(await lines("16.jsonl")).toHaveLength(1);
    expect(await lines("17.jsonl")).toHaveLength(2);
    await rm(dir, { recursive: true, force: true });
  });
});
```

**Acceptance.** Regression test fails before and passes after; the 5 existing
tests in `tests/jsonl-writer.test.ts` still pass; typecheck and lint clean.

---

## 2. Chainlink feed returns no data

**File:** `src/collectors/btc/chainlink-feed.ts`.

**Symptom.** From the first start of the collector, every `stats` line shows
`chainlink=?`, and the Chainlink socket reconnects about once a minute
(`reconnects:678` after roughly 13 hours). No Chainlink records are written.

**Root cause (verified with a standalone WebSocket test).** The old RTDS
endpoint `wss://ws-live-data.polymarket.com` still accepts the connection and
the old subscribe frame, then answers once with a notice and stays silent (not
even `PONG`):

```
{"body":{"message":"Price topics moved to PolyBolt (wss://ws-live-v2.polymarket.com/ws),
 please visit https://docs.polymarket.com/migrate/rtds-to-polybolt to le..."}}
```

`ChainlinkFeed.onRawMessage()` ignores it (the topic is not
`crypto_prices_chainlink`). `ReconnectingSocket` then sees no traffic, reports
a stale connection after about 65 s, reconnects, and repeats forever. Three
variants (with filter, without filter, ping only) behaved the same, so neither
the subscribe format nor the client IP is the cause. Polymarket's migration
guide says the RTDS price topics are being removed.

**What the replacement requires.** Reference prices on PolyBolt are gated: the
connection must authenticate with CLOB API credentials (`apiKey`, `secret`,
`passphrase`) before subscribing. The user has not yet said whether they have
or will create credentials. Ask first; do not implement against a guess. Never
ask the user to paste credentials into chat. They belong in `.env` only, which
must stay out of git.

**Protocol summary** (from https://docs.polymarket.com/migrate/rtds-to-polybolt
and https://docs.polymarket.com/api-reference/wss/polybolt.md). Not yet tested
against the live server, because no credentials were available:

- URL: `wss://ws-live-v2.polymarket.com/ws`.
- No client heartbeat. The server sends WS pings every 25 s (two missed pongs
  close with 4002). Optional app-level `{"op":"ping"}` is answered with
  `{"op":"pong"}`.
- First frame: `{"op":"auth","auth":{"apiKey":"...","secret":"...","passphrase":"..."}}`,
  expect `{"op":"authed"}`. Maximum 8 auth frames.
- Then:
  `{"op":"subscribe","subscriptions":[{"channel":"price.crypto","filter":{"symbol":"btcusd"}}]}`.
  `filter` is an object, not a string. The symbol is lowercase `btcusd` (not
  `btc/usd`, not `btcusdt`). Limits: 64 subscriptions, 20 subscribe frames per
  second, 64 KB per frame; breaches close with 4008.
- Acks: `{"op":"subscribed","channel":...}` or
  `{"op":"error","code":"auth_required"|"auth_invalid"|"bad_filter"|...}`.
- Data envelope:
  `{"v":1,"channel":"price.crypto","seq":N,"ts":<ms>,"snapshot"?:true,"dropped"?:N,"payload":...}`.
  - The first frame after subscribing is a snapshot (`snapshot:true`) with a
    batch payload `{symbol, source, data:[{value, full_accuracy_value, timestamp}]}`
    covering about the previous 2 minutes. Do not re-emit it as live ticks.
  - Live frames carry one point
    `{symbol, value, full_accuracy_value, timestamp, source}`, about once per
    second.
- `source` is `chainlink` or `pyth`. The docs' own example for `btcusd` shows
  `pyth`. Chainlink is the resolution-relevant price, so check
  `payload.source` and only label a record as Chainlink when it is
  `chainlink` (otherwise log a warning and skip). Verify against real traffic.
- Close codes: 4001 auth failed, 4002 slow consumer or pong timeout, 4003
  draining (reconnect once after a random 0-10 s delay), 4008 policy violation
  (fix the client, do not reconnect blindly), 1008 auth expired.
- Re-authenticate and resubscribe after every reconnect. `seq` resets per
  connection.
- Optional, out of scope unless asked: channel `price.crypto.twap` with filter
  `{"symbol":"btcusd","window_seconds":60}` is the Chainlink 60 s TWAP that the
  docs say is used for crypto up/down market resolution.

**Keep the emitted record identical to today's `ticker` record.** Downstream
consumers have a fixed schema, so do not add or rename fields:

| Field | Value |
|---|---|
| `type` | `"ticker"` |
| `timestampMs` / `timestampUtc` | `payload.timestamp` / `isoUtc(payload.timestamp)` |
| `symbol` | keep `"btc/usd"` as before, not `"btcusd"` |
| `price` | `payload.value` |
| `source` | `"chainlink"` (only when `payload.source === "chainlink"`) |
| `exchangeTimestampMs` | `payload.timestamp` |
| `receivedTimestampMs` | local receive time |
| `serverTimestampMs` | envelope `ts` (the old value was the RTDS server receive time, so semantics differ slightly; say so in a code comment) |
| `fullAccuracyValue` | `payload.full_accuracy_value` (string) |

**Suggested implementation** (only after the user decides about credentials):

1. New feed class (for example `polybolt-price-feed.ts`) implementing the
   existing `BtcFeed` interface, reusing `ReconnectingSocket` without
   `pingMessage`, with `onOpen` sending auth then subscribe. Read credentials
   from env vars (suggested `POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`,
   `POLYMARKET_API_PASSPHRASE`, added empty to `.env.example`).
2. If credentials are missing, do not start the feed. Log one clear warning
   (the file header documents this feed as optional and independent of
   Binance). Do not loop-reconnect.
3. Unit tests with a fake WebSocket server (`ws` is already a dependency):
   auth success, `auth_invalid` error ack, snapshot not emitted as ticks, live
   frame mapped to the table above, `source: "pyth"` not labelled as Chainlink,
   close 4003 gives one jittered reconnect, close 4008 gives no blind
   reconnect, `dropped` counter logged.

If the user decides against credentials: add a config flag to disable the
Chainlink feed, log once that it is disabled, and stop the reconnect loop.

---

## 3. Silent feed failures (observability)

- `ChainlinkFeed.onRawMessage()` drops every message that is not a
  `crypto_prices_chainlink` update, including the migration notice above. It was
  never logged, so the cause stayed invisible for a day. Log unexpected
  non-keepalive messages once per connection at `warn` (truncated to a few
  hundred characters), in particular frames with a `body.message` or `error`
  field.
- `ReconnectingSocket` logs a stale-connection warning and reconnects forever
  (about 55 times an hour here) with no escalation. After N consecutive
  connections that delivered zero data frames, log at `error` once.
- The periodic `stats` line prints `chainlink=?` both for "no data yet" and for
  "feed broken". Make them distinguishable, for example `chainlink=open(no-data)`.

---

## 4. Documentation drift

`README.md` and `.env.example` say no API keys are required. That is no longer
true for the Chainlink feed (see #2). Update both once #2 is decided, and note
that Chainlink columns in published data are empty for the period when the feed
was down.
