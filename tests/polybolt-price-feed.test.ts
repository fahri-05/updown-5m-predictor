import { describe, expect, it } from "vitest";
import { WebSocketServer } from "ws";

import { PolyBoltPriceFeed } from "../src/collectors/btc/polybolt-price-feed.js";
import type { BtcMarketEvent } from "../src/types/market.js";
import type { Logger } from "../src/utils/logger.js";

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

describe("PolyBoltPriceFeed", () => {
  it("authenticates, subscribes, ignores snapshot, logs dropped, skips pyth, and maps live chainlink frames", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    const receivedFrames: Array<Record<string, unknown>> = [];
    const emitted: BtcMarketEvent[] = [];

    server.wss.on("connection", (ws) => {
      ws.on("message", (raw) => {
        const msg = JSON.parse(raw.toString()) as Record<string, unknown>;
        receivedFrames.push(msg);
        if (msg.op === "auth") {
          ws.send(JSON.stringify({ op: "authed" }));
          return;
        }
        if (msg.op === "subscribe") {
          ws.send(JSON.stringify({ op: "subscribed", channel: "price.crypto" }));
          // Initial snapshot batch — must NOT be emitted as live ticks.
          ws.send(
            JSON.stringify({
              v: 1,
              channel: "price.crypto",
              seq: 1,
              ts: 1765410000100,
              snapshot: true,
              payload: {
                symbol: "btcusd",
                source: "chainlink",
                data: [
                  { value: 90000.1, full_accuracy_value: "9000010000000", timestamp: 1765409998000 },
                  { value: 90001.2, full_accuracy_value: "9000120000000", timestamp: 1765409999000 },
                ],
              },
            }),
          );
          // Non-chainlink source (`pyth`) — must be warned and skipped.
          ws.send(
            JSON.stringify({
              v: 1,
              channel: "price.crypto",
              seq: 2,
              ts: 1765410001100,
              payload: {
                symbol: "btcusd",
                source: "pyth",
                value: 90005.5,
                full_accuracy_value: "9000550000000",
                timestamp: 1765410001000,
              },
            }),
          );
          // Live chainlink frame with dropped counter.
          ws.send(
            JSON.stringify({
              v: 1,
              channel: "price.crypto",
              seq: 5,
              ts: 1765410002250,
              dropped: 2,
              payload: {
                symbol: "btcusd",
                source: "chainlink",
                value: 90010.75,
                full_accuracy_value: "9001075000000",
                timestamp: 1765410002000,
              },
            }),
          );
        }
      });
    });

    const feed = new PolyBoltPriceFeed({
      url: server.url,
      symbol: "btc",
      logger,
      reconnectInitialDelayMs: 50,
      reconnectMaxDelayMs: 100,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
      apiKey: "test-key",
      apiSecret: "test-secret",
      apiPassphrase: "test-passphrase",
      chainlinkApiKey: "cl-username",
    });
    feed.onEvent((e) => emitted.push(e));

    try {
      await feed.connect();
      await waitFor(() => emitted.length === 1);

      expect(receivedFrames[0]).toEqual({
        op: "auth",
        auth: {
          apiKey: "test-key",
          secret: "test-secret",
          passphrase: "test-passphrase",
        },
        chainlink_api_key: "cl-username",
      });
      expect(receivedFrames[1]).toEqual({
        op: "subscribe",
        subscriptions: [
          { channel: "price.crypto", filter: { symbol: "btcusd", provider: "chainlink" } },
        ],
      });

      expect(emitted).toHaveLength(1);
      const ev = emitted[0]!;
      expect(ev.type).toBe("ticker");
      expect(ev.timestampMs).toBe(1765410002000);
      expect(ev.timestampUtc).toBe(new Date(1765410002000).toISOString());
      expect(ev.symbol).toBe("btc/usd");
      expect(ev.price).toBe(90010.75);
      expect(ev.source).toBe("chainlink");
      expect(ev.exchangeTimestampMs).toBe(1765410002000);
      expect(ev.receivedTimestampMs).toBeTypeOf("number");
      expect(ev.serverTimestampMs).toBe(1765410002250);
      expect(ev.fullAccuracyValue).toBe("9001075000000");

      const warns = entries.filter((e) => e.level === "warn").map((e) => e.msg);
      expect(warns.some((m) => m.includes("source=pyth"))).toBe(true);
      expect(warns.some((m) => m.includes("dropped 2"))).toBe(true);
    } finally {
      await feed.disconnect();
      await server.close();
    }
  });

  it("stops reconnecting on auth_invalid error ack", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    let connCount = 0;

    server.wss.on("connection", (ws) => {
      connCount += 1;
      ws.on("message", () => {
        ws.send(JSON.stringify({ op: "error", code: "auth_invalid", message: "bad key" }));
      });
    });

    const feed = new PolyBoltPriceFeed({
      url: server.url,
      symbol: "btc",
      logger,
      reconnectInitialDelayMs: 20,
      reconnectMaxDelayMs: 40,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
      apiKey: "bad",
      apiSecret: "bad",
      apiPassphrase: "bad",
    });

    try {
      await feed.connect();
      await waitFor(() => entries.some((e) => e.level === "error"));
      await new Promise((r) => setTimeout(r, 120));
      expect(connCount).toBe(1);
      expect(feed.health().status).toBe("closed");
      expect(entries.some((e) => e.level === "error" && e.msg.includes("auth_invalid"))).toBe(true);
    } finally {
      await feed.disconnect();
      await server.close();
    }
  });

  it("reconnects once with jitter on close 4003 (draining)", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    let connCount = 0;
    const emitted: BtcMarketEvent[] = [];

    server.wss.on("connection", (ws) => {
      connCount += 1;
      const idx = connCount;
      ws.on("message", (raw) => {
        const msg = JSON.parse(raw.toString()) as { op?: string };
        if (msg.op === "auth") {
          ws.send(JSON.stringify({ op: "authed" }));
        } else if (msg.op === "subscribe") {
          if (idx === 1) {
            ws.close(4003, "draining");
          } else {
            ws.send(
              JSON.stringify({
                v: 1,
                channel: "price.crypto",
                seq: 1,
                ts: 1765410005000,
                payload: {
                  symbol: "btcusd",
                  source: "chainlink",
                  value: 90100,
                  timestamp: 1765410005000,
                },
              }),
            );
          }
        }
      });
    });

    const feed = new PolyBoltPriceFeed({
      url: server.url,
      symbol: "btc",
      logger,
      reconnectInitialDelayMs: 2000,
      reconnectMaxDelayMs: 5000,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
      apiKey: "k",
      apiSecret: "s",
      apiPassphrase: "p",
      drainingMaxDelayMs: 50,
    });
    feed.onEvent((e) => emitted.push(e));

    try {
      await feed.connect();
      await waitFor(() => emitted.length === 1);
      expect(connCount).toBe(2);
      expect(feed.health().reconnectCount).toBe(1);
      expect(entries.some((e) => e.level === "warn" && e.msg.includes("4003"))).toBe(true);
    } finally {
      await feed.disconnect();
      await server.close();
    }
  });

  it("does not reconnect blindly on close 4008 (policy violation)", async () => {
    const server = await startTestWsServer();
    const { logger, entries } = createSpyLogger();
    let connCount = 0;

    server.wss.on("connection", (ws) => {
      connCount += 1;
      ws.on("message", () => {
        ws.close(4008, "too many subscriptions");
      });
    });

    const feed = new PolyBoltPriceFeed({
      url: server.url,
      symbol: "btc",
      logger,
      reconnectInitialDelayMs: 20,
      reconnectMaxDelayMs: 40,
      staleTimeoutMs: 5000,
      healthCheckIntervalMs: 500,
      apiKey: "k",
      apiSecret: "s",
      apiPassphrase: "p",
    });

    try {
      await feed.connect();
      await waitFor(() => entries.some((e) => e.level === "error" && e.msg.includes("4008")));
      await new Promise((r) => setTimeout(r, 120));
      expect(connCount).toBe(1);
      expect(feed.health().reconnectCount).toBe(0);
      expect(feed.health().status).toBe("closed");
    } finally {
      await feed.disconnect();
      await server.close();
    }
  });
});
