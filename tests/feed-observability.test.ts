import { describe, expect, it } from "vitest";
import { WebSocketServer } from "ws";

import { ChainlinkFeed } from "../src/collectors/btc/chainlink-feed.js";
import { MarketState } from "../src/engine/market-state.js";
import { Stats } from "../src/engine/stats.js";
import type { ExchangeHealth } from "../src/types/market.js";
import type { Logger } from "../src/utils/logger.js";
import { ReconnectingSocket } from "../src/utils/reconnecting-socket.js";

interface LogEntry {
  level: "debug" | "info" | "warn" | "error";
  msg: string;
}

function createSpyLogger(): { logger: Logger; entries: LogEntry[] } {
  const entries: LogEntry[] = [];
  const make = (): Logger => ({
    debug: (...p) => entries.push({ level: "debug", msg: p.map(String).join(" ") }),
    info: (...p) => entries.push({ level: "info", msg: p.map(String).join(" ") }),
    warn: (...p) => entries.push({ level: "warn", msg: p.map(String).join(" ") }),
    error: (...p) => entries.push({ level: "error", msg: p.map(String).join(" ") }),
    child: () => make(),
  });
  return { logger: make(), entries };
}

async function startTestWsServer(): Promise<{
  wss: WebSocketServer;
  url: string;
  close: () => Promise<void>;
}> {
  const wss = new WebSocketServer({ port: 0, host: "127.0.0.1" });
  await new Promise<void>((resolve) => wss.once("listening", () => resolve()));
  const addr = wss.address();
  if (!addr || typeof addr === "string") {
    throw new Error("unexpected WebSocketServer address");
  }
  return {
    wss,
    url: `ws://127.0.0.1:${addr.port}`,
    close: () =>
      new Promise<void>((resolve) => {
        for (const client of wss.clients) client.terminate();
        wss.close(() => resolve());
      }),
  };
}

async function waitFor(predicate: () => boolean, timeoutMs = 3000): Promise<void> {
  const deadline = Date.now() + timeoutMs;
  while (!predicate()) {
    if (Date.now() > deadline) {
      throw new Error("timed out waiting for condition");
    }
    await new Promise((r) => setTimeout(r, 15));
  }
}

describe("feed failure observability", () => {
  it("ChainlinkFeed logs unexpected non-keepalive messages once per connection at warn (truncated)", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    const longNotice = "Price topics moved to PolyBolt ".repeat(20);
    let connCount = 0;

    server.wss.on("connection", (ws) => {
      connCount += 1;
      const currentConn = connCount;
      ws.on("message", (raw) => {
        const text = raw.toString();
        if (text === "PING") {
          ws.send("PONG");
          return;
        }
        // Ignore keepalive/ack frames, then send two unexpected frames.
        ws.send(JSON.stringify({ type: "pong" }));
        ws.send(JSON.stringify({ type: "subscribed" }));
        if (currentConn === 1) {
          ws.send(JSON.stringify({ body: { message: longNotice } }));
          ws.send(JSON.stringify({ body: { message: "second notice same connection" } }));
          setTimeout(() => ws.close(1000, "drop"), 40);
        } else {
          ws.send(JSON.stringify({ error: "auth_required" }));
        }
      });
    });

    const feed = new ChainlinkFeed({
      url: server.url,
      symbol: "btc",
      logger,
      reconnectInitialDelayMs: 30,
      reconnectMaxDelayMs: 50,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
    });

    try {
      await feed.connect();
      await waitFor(() => entries.filter((e) => e.level === "warn").length >= 2);
      const warns = entries.filter((e) => e.level === "warn");
      expect(warns).toHaveLength(2);
      expect(warns[0]?.msg).toContain("Price topics moved to PolyBolt");
      expect(warns[0]?.msg.length).toBeLessThan(360);
      expect(warns[0]?.msg).toContain("...");
      expect(warns[1]?.msg).toContain("auth_required");
      expect(feed.health().lastDataTimestampMs).toBeNull();
    } finally {
      await feed.disconnect();
      await server.close();
    }
  });

  it("ReconnectingSocket escalates to error once after N consecutive zero-data connections and resets on data", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    let connCount = 0;

    server.wss.on("connection", (ws) => {
      connCount += 1;
      if (connCount <= 4) {
        // Send a non-data frame (like an RTDS notice) then close without delivering data.
        ws.send(JSON.stringify({ notice: "not data" }));
        setTimeout(() => ws.close(1000, "no data"), 25);
      } else if (connCount === 5) {
        // Deliver a real data frame, then close to verify counter reset.
        ws.send(JSON.stringify({ data: 123 }));
        setTimeout(() => ws.close(1000, "had data"), 25);
      } else if (connCount <= 8) {
        // Three more empty connections should trigger error once again.
        setTimeout(() => ws.close(1000, "no data again"), 25);
      }
    });

    const socket = new ReconnectingSocket({
      url: server.url,
      logger,
      reconnectInitialDelayMs: 20,
      reconnectMaxDelayMs: 40,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
      zeroDataEscalationThreshold: 3,
      onMessage: (raw) => {
        const parsed = JSON.parse(raw) as { data?: number };
        return typeof parsed.data === "number";
      },
    });

    try {
      await socket.connect();
      await waitFor(() => entries.filter((e) => e.level === "error").length >= 1);
      // Wait for connection 4 (still empty) -> should NOT log a second error.
      await waitFor(() => connCount >= 5);
      expect(entries.filter((e) => e.level === "error")).toHaveLength(1);

      // After connection 5 delivers data, 3 more empty connections log error once more.
      await waitFor(() => entries.filter((e) => e.level === "error").length >= 2);
      expect(entries.filter((e) => e.level === "error")).toHaveLength(2);
    } finally {
      await socket.disconnect();
      await server.close();
    }
  });

  it("Stats distinguishes chainlink no-data-yet from broken feed and live price", () => {
    const { logger, entries } = createSpyLogger();
    const state = new MarketState();
    let chainlinkHealth: ExchangeHealth = {
      status: "open",
      lastMessageTimestampMs: null,
      lastSuccessfulConnectionMs: 1000,
      reconnectCount: 0,
      lastDataTimestampMs: null,
      consecutiveZeroDataConnections: 0,
    };

    const stats = new Stats({
      logger,
      intervalMs: 30_000,
      marketState: state,
      getHealth: () => ({ chainlink: chainlinkHealth }),
      getMarketSlug: () => null,
      getSamplesPerSec: () => 4,
      getEventsPerSec: () => 10,
      getSecondsRemaining: () => undefined,
    });

    stats.report();
    chainlinkHealth = {
      status: "open",
      lastMessageTimestampMs: 2000,
      lastSuccessfulConnectionMs: 1500,
      reconnectCount: 5,
      lastDataTimestampMs: null,
      consecutiveZeroDataConnections: 5,
    };
    stats.report();

    state.applyBtcEvent({
      type: "ticker",
      timestampUtc: "2026-12-11T00:00:00.000Z",
      timestampMs: 3000,
      symbol: "btc/usd",
      price: 91234.5,
      source: "chainlink",
      receivedTimestampMs: 3000,
    });
    chainlinkHealth = {
      status: "open",
      lastMessageTimestampMs: 3000,
      lastSuccessfulConnectionMs: 1500,
      reconnectCount: 5,
      lastDataTimestampMs: 3000,
      consecutiveZeroDataConnections: 0,
    };
    stats.report();

    expect(entries[0]?.msg).toContain("chainlink=open(no-data)");
    expect(entries[0]?.msg).toContain("chainlink=open(reconnects:0,no-data)");
    expect(entries[1]?.msg).toContain("chainlink=broken(open,empty:5)");
    expect(entries[1]?.msg).toContain("chainlink=open(reconnects:5,empty:5)");
    expect(entries[2]?.msg).toContain("chainlink=91234.5");
    expect(entries[2]?.msg).toContain("chainlink=open(reconnects:5)");
  });
});
