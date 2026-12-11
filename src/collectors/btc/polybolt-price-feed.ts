/**
 * Chainlink BTC/USD feed via Polymarket's PolyBolt WebSocket
 * (wss://ws-live-v2.polymarket.com/ws), channel `price.crypto`.
 *
 * This is the resolution-relevant reference price for the BTC Up/Down 5m
 * markets, so it is recorded as a second BTC reference feed (adapter pattern).
 * It is optional and independent of the Binance feed, and requires Polymarket
 * CLOB API credentials (`POLYMARKET_API_KEY`, `POLYMARKET_API_SECRET`,
 * `POLYMARKET_API_PASSPHRASE`).
 *
 * Protocol notes:
 *  - Server sends WS-level pings every 25s (handled automatically by `ws`);
 *    no application-level client PING is sent.
 *  - First frame after connect is `{"op":"auth",...,"chainlink_api_key":"..."}`,
 *    awaiting `{"op":"authed"}`, then subscribing to `price.crypto` with object
 *    filter `{"symbol":"btcusd","provider":"chainlink"}`.
 *  - The initial `snapshot:true` batch frame is ignored so historical points
 *    are not re-emitted as live ticks.
 *  - Only points with `payload.source === "chainlink"` are emitted as Chainlink
 *    records; other sources (e.g. `pyth`) are logged and skipped.
 *  - `serverTimestampMs` stores the PolyBolt envelope `ts` (unlike legacy RTDS,
 *    which reported RTDS server receive time — semantics differ slightly).
 */

import { isoUtc } from "../../utils/time.js";
import { ReconnectingSocket } from "../../utils/reconnecting-socket.js";
import type { BtcMarketEvent, ExchangeHealth } from "../../types/market.js";
import type { BtcFeed, BtcFeedDeps } from "./btc-feed.js";

export interface PolyBoltFeedDeps extends BtcFeedDeps {
  apiKey: string;
  apiSecret: string;
  apiPassphrase: string;
  /** Chainlink Data Streams API key ("Username" in app.chain.link). */
  chainlinkApiKey?: string;
  /** Maximum random jitter delay (ms) for 4003 draining reconnects (default 10_000). */
  drainingMaxDelayMs?: number;
}

interface PolyBoltSnapshotPoint {
  value?: number;
  full_accuracy_value?: string;
  timestamp?: number;
}

interface PolyBoltPayload {
  symbol?: string;
  source?: string;
  value?: number;
  full_accuracy_value?: string;
  timestamp?: number;
  data?: PolyBoltSnapshotPoint[];
}

interface PolyBoltMessage {
  op?: string;
  channel?: string;
  provider?: string;
  code?: string;
  status?: number;
  message?: string;
  v?: number;
  seq?: number;
  ts?: number;
  snapshot?: boolean;
  dropped?: number;
  payload?: PolyBoltPayload;
}

const UNEXPECTED_LOG_MAX_CHARS = 300;

function truncateForLog(text: string, maxChars: number = UNEXPECTED_LOG_MAX_CHARS): string {
  return text.length > maxChars ? `${text.slice(0, maxChars)}...` : text;
}

export class PolyBoltPriceFeed implements BtcFeed {
  readonly source = "chainlink" as const;
  private socket: ReconnectingSocket;
  private listeners: Array<(event: BtcMarketEvent) => void> = [];
  private loggedUnexpectedThisConn = false;
  private warnedNonChainlinkSources = new Set<string>();

  constructor(private readonly deps: PolyBoltFeedDeps) {
    this.socket = new ReconnectingSocket({
      url: deps.url,
      logger: deps.logger,
      reconnectInitialDelayMs: deps.reconnectInitialDelayMs,
      reconnectMaxDelayMs: deps.reconnectMaxDelayMs,
      staleTimeoutMs: deps.staleTimeoutMs,
      healthCheckIntervalMs: deps.healthCheckIntervalMs,
      onOpen: () => this.onSocketOpen(),
      onMessage: (raw, receivedMs) => this.onRawMessage(raw, receivedMs),
      onClose: (code, reason) => this.onSocketClose(code, reason),
    });
  }

  onEvent(listener: (event: BtcMarketEvent) => void): () => void {
    this.listeners.push(listener);
    return () => {
      this.listeners = this.listeners.filter((l) => l !== listener);
    };
  }

  health(): ExchangeHealth {
    return this.socket.health();
  }

  async connect(): Promise<void> {
    await this.socket.connect();
  }

  async disconnect(): Promise<void> {
    await this.socket.disconnect();
  }

  private emit(event: BtcMarketEvent): void {
    this.socket.recordDataFrame(event.receivedTimestampMs);
    for (const listener of this.listeners) listener(event);
  }

  private polyboltSymbol(): string {
    return `${this.deps.symbol.toLowerCase()}usd`;
  }

  private normalizedSymbol(): string {
    return `${this.deps.symbol.toLowerCase()}/usd`;
  }

  private onSocketOpen(): void {
    this.loggedUnexpectedThisConn = false;
    const authFrame: Record<string, unknown> = {
      op: "auth",
      auth: {
        apiKey: this.deps.apiKey,
        secret: this.deps.apiSecret,
        passphrase: this.deps.apiPassphrase,
      },
    };
    if (this.deps.chainlinkApiKey) {
      authFrame.chainlink_api_key = this.deps.chainlinkApiKey;
    }
    this.socket.sendText(JSON.stringify(authFrame));
    this.deps.logger.debug("PolyBolt auth frame sent");
  }

  private subscribe(): void {
    const symbol = this.polyboltSymbol();
    this.socket.sendText(
      JSON.stringify({
        op: "subscribe",
        subscriptions: [
          { channel: "price.crypto", filter: { symbol, provider: "chainlink" } },
        ],
      }),
    );
    this.deps.logger.info(`PolyBolt subscription sent for ${symbol} (provider=chainlink)`);
  }

  private onSocketClose(code: number, reason: string): void | boolean | { delayMs: number } {
    if (code === 4008) {
      this.deps.logger.error(
        `PolyBolt closed with 4008 (policy violation: ${reason || "no reason"}) — stopping reconnects`,
      );
      return false;
    }
    if (code === 4001) {
      this.deps.logger.error(
        `PolyBolt closed with 4001 (auth failed: ${reason || "no reason"}) — check API credentials; stopping reconnects`,
      );
      return false;
    }
    if (code === 4003) {
      const maxDelay = Math.max(0, this.deps.drainingMaxDelayMs ?? 10_000);
      const delayMs = Math.floor(Math.random() * (maxDelay + 1));
      this.deps.logger.warn(
        `PolyBolt server draining (4003) — reconnecting once in ${delayMs}ms`,
      );
      return { delayMs };
    }
    if (code === 4002) {
      this.deps.logger.warn(`PolyBolt closed with 4002 (slow consumer/pong timeout: ${reason})`);
    } else if (code === 1008) {
      this.deps.logger.warn("PolyBolt auth expired (1008) — reconnecting to re-authenticate");
    }
    return undefined;
  }

  private onRawMessage(raw: string, receivedMs: number): void {
    if (raw.trim() === "") return;
    let msg: PolyBoltMessage;
    try {
      msg = JSON.parse(raw) as PolyBoltMessage;
    } catch (err) {
      this.deps.onMalformed?.(raw, `chainlink:${this.deps.symbol}`, err as Error);
      return;
    }

    if (msg.op === "pong") {
      return;
    }
    if (msg.op === "authed") {
      this.deps.logger.debug("PolyBolt authenticated");
      this.subscribe();
      return;
    }
    if (msg.op === "subscribed") {
      this.deps.logger.info(
        `PolyBolt subscribed (${msg.channel ?? "price.crypto"}, provider=${msg.provider ?? "unknown"})`,
      );
      return;
    }
    if (msg.op === "error") {
      const code = msg.code ?? "unknown";
      const detail = msg.message ? ` (${msg.message})` : "";
      if (
        code === "auth_invalid" ||
        code === "bad_filter" ||
        code === "chainlink_key_required" ||
        code === "provider_required"
      ) {
        this.deps.logger.error(
          `PolyBolt error code=${code}${detail} — stopping reconnects`,
        );
        void this.disconnect();
      } else {
        this.deps.logger.warn(`PolyBolt error code=${code}${detail}`);
      }
      return;
    }

    if (msg.channel !== "price.crypto") {
      if (!this.loggedUnexpectedThisConn) {
        this.loggedUnexpectedThisConn = true;
        this.deps.logger.warn(`unexpected PolyBolt frame: ${truncateForLog(raw)}`);
      }
      return;
    }

    if (typeof msg.dropped === "number" && msg.dropped > 0) {
      this.deps.logger.warn(
        `PolyBolt dropped ${msg.dropped} message(s) (seq=${msg.seq ?? "?"})`,
      );
    }

    if (msg.snapshot === true) {
      const count = Array.isArray(msg.payload?.data) ? msg.payload.data.length : 0;
      this.deps.logger.debug(`ignored PolyBolt snapshot batch (${count} historical points)`);
      return;
    }

    const payload = msg.payload;
    if (
      !payload ||
      typeof payload.value !== "number" ||
      !Number.isFinite(payload.value) ||
      typeof payload.timestamp !== "number" ||
      !Number.isFinite(payload.timestamp)
    ) {
      this.deps.onMalformed?.(raw, `chainlink:${this.deps.symbol}`, new Error("malformed PolyBolt payload"));
      return;
    }

    if (payload.source !== "chainlink") {
      const src = String(payload.source ?? "unknown");
      if (!this.warnedNonChainlinkSources.has(src)) {
        this.warnedNonChainlinkSources.add(src);
        this.deps.logger.warn(
          `skipping non-chainlink PolyBolt price source=${src} symbol=${String(payload.symbol ?? "")}`,
        );
      }
      return;
    }

    this.emit({
      type: "ticker",
      timestampUtc: isoUtc(payload.timestamp),
      timestampMs: payload.timestamp,
      symbol: this.normalizedSymbol(),
      price: payload.value,
      source: "chainlink",
      exchangeTimestampMs: payload.timestamp,
      receivedTimestampMs: receivedMs,
      // PolyBolt envelope `ts` (unlike legacy RTDS, which reported RTDS server receive time).
      serverTimestampMs: typeof msg.ts === "number" ? msg.ts : undefined,
      fullAccuracyValue: payload.full_accuracy_value,
    });
  }
}
