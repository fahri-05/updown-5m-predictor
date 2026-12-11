/**
 * npm run auth:clob — derive or create Polymarket CLOB L2 API credentials
 * (apiKey, secret, passphrase) using a Polygon wallet L1 EIP-712 signature.
 *
 * Security:
 *  - Reads the signer private key from POLYMARKET_PRIVATE_KEY env var or a
 *    masked interactive prompt (never passed as a CLI argument, avoiding shell
 *    history and process-list exposure).
 *  - Prints credentials to stdout for pasting into .env; never writes private
 *    keys to disk or git.
 */

import { Writable } from "node:stream";
import { createInterface } from "node:readline/promises";
import { generatePrivateKey, privateKeyToAccount } from "viem/accounts";
import type { Hex } from "viem";

const DEFAULT_CLOB_HOST = "https://clob.polymarket.com";
const CLOB_AUTH_MESSAGE = "This message attests that I control the given wallet";

export interface ClobApiCredentials {
  apiKey: string;
  secret: string;
  passphrase: string;
}

export interface DeriveClobCredentialsOptions {
  privateKey: string;
  host?: string;
  nonce?: number;
  timestampSec?: number;
  fetchImpl?: typeof fetch;
}

export function normalizePrivateKey(raw: string): Hex {
  const trimmed = raw.trim();
  const withPrefix = trimmed.startsWith("0x") || trimmed.startsWith("0X")
    ? `0x${trimmed.slice(2)}`
    : `0x${trimmed}`;
  if (!/^0x[0-9a-fA-F]{64}$/.test(withPrefix)) {
    throw new Error("Invalid Polygon private key (expected 64 hex characters, optional 0x prefix)");
  }
  return withPrefix as Hex;
}

export async function signClobAuthHeaders(opts: {
  privateKey: string;
  nonce?: number;
  timestampSec?: number;
}): Promise<Record<string, string>> {
  const key = normalizePrivateKey(opts.privateKey);
  const account = privateKeyToAccount(key);
  const timestampSec = opts.timestampSec ?? Math.floor(Date.now() / 1000);
  const nonce = opts.nonce ?? 0;

  const signature = await account.signTypedData({
    domain: {
      name: "ClobAuthDomain",
      version: "1",
      chainId: 137,
    },
    types: {
      ClobAuth: [
        { name: "address", type: "address" },
        { name: "timestamp", type: "string" },
        { name: "nonce", type: "uint256" },
        { name: "message", type: "string" },
      ],
    },
    primaryType: "ClobAuth",
    message: {
      address: account.address,
      timestamp: String(timestampSec),
      nonce: BigInt(nonce),
      message: CLOB_AUTH_MESSAGE,
    },
  });

  return {
    POLY_ADDRESS: account.address,
    POLY_SIGNATURE: signature,
    POLY_TIMESTAMP: String(timestampSec),
    POLY_NONCE: String(nonce),
  };
}

function parseCredentialsPayload(data: unknown): ClobApiCredentials {
  if (!data || typeof data !== "object") {
    throw new Error("Unexpected non-object response from CLOB auth endpoint");
  }
  const obj = data as Record<string, unknown>;
  if (
    typeof obj.apiKey !== "string" ||
    typeof obj.secret !== "string" ||
    typeof obj.passphrase !== "string"
  ) {
    throw new Error("CLOB auth response missing apiKey, secret, or passphrase");
  }
  return {
    apiKey: obj.apiKey,
    secret: obj.secret,
    passphrase: obj.passphrase,
  };
}

/**
 * Calls POST /auth/api-key to create CLOB L2 credentials, falling back to
 * GET /auth/derive-api-key if credentials already exist for that wallet+nonce.
 */
export async function createOrDeriveClobApiCredentials(
  opts: DeriveClobCredentialsOptions,
): Promise<{ address: string; credentials: ClobApiCredentials; method: "create" | "derive" }> {
  const host = (opts.host ?? DEFAULT_CLOB_HOST).replace(/\/+$/, "");
  const fetchFn = opts.fetchImpl ?? fetch;
  const headers = await signClobAuthHeaders({
    privateKey: opts.privateKey,
    nonce: opts.nonce,
    timestampSec: opts.timestampSec,
  });
  const address = headers.POLY_ADDRESS!;

  const createRes = await fetchFn(`${host}/auth/api-key`, {
    method: "POST",
    headers,
  });
  if (createRes.ok) {
    const body = (await createRes.json()) as unknown;
    return { address, credentials: parseCredentialsPayload(body), method: "create" };
  }
  const createErrBody = await createRes.text().catch(() => "");

  const deriveRes = await fetchFn(`${host}/auth/derive-api-key`, {
    method: "GET",
    headers,
  });
  if (deriveRes.ok) {
    const body = (await deriveRes.json()) as unknown;
    return { address, credentials: parseCredentialsPayload(body), method: "derive" };
  }
  const deriveErrBody = await deriveRes.text().catch(() => "");

  throw new Error(
    `CLOB auth failed (POST /auth/api-key -> ${createRes.status} ${createErrBody}; GET /auth/derive-api-key -> ${deriveRes.status} ${deriveErrBody})`,
  );
}

async function promptHiddenPrivateKey(): Promise<string> {
  if (!process.stdin.isTTY) {
    throw new Error(
      "No POLYMARKET_PRIVATE_KEY provided and stdin is not a TTY. Run with --new-wallet or pass POLYMARKET_PRIVATE_KEY via environment.",
    );
  }
  let muted = false;
  const mutableStdout = new Writable({
    write(chunk, encoding, callback) {
      if (!muted) {
        process.stdout.write(chunk, encoding);
      }
      callback();
    },
  });
  const rl = createInterface({
    input: process.stdin,
    output: mutableStdout,
    terminal: true,
  });
  try {
    process.stdout.write("Enter Polygon wallet private key (input hidden): ");
    muted = true;
    const answer = await rl.question("");
    process.stdout.write("\n");
    return answer;
  } finally {
    rl.close();
  }
}

function parseCliArgs(argv: string[]): { newWallet: boolean; nonce: number; host: string } {
  let newWallet = false;
  let nonce = 0;
  let host = DEFAULT_CLOB_HOST;
  for (let i = 0; i < argv.length; i += 1) {
    const arg = argv[i];
    if (arg === "--new-wallet") {
      newWallet = true;
    } else if (arg === "--nonce" && argv[i + 1]) {
      nonce = Number(argv[i + 1]);
      i += 1;
      if (!Number.isInteger(nonce) || nonce < 0) {
        throw new Error("--nonce must be a non-negative integer");
      }
    } else if (arg === "--host" && argv[i + 1]) {
      host = argv[i + 1]!;
      i += 1;
    } else if (arg === "--help" || arg === "-h") {
      process.stdout.write(
        "Usage: npm run auth:clob [-- --new-wallet] [--nonce 0] [--host https://clob.polymarket.com]\n" +
          "Reads POLYMARKET_PRIVATE_KEY from env or prompts securely when --new-wallet is not set.\n",
      );
      process.exit(0);
    } else {
      throw new Error(`Unknown argument: ${arg}`);
    }
  }
  return { newWallet, nonce, host };
}

export async function runClobAuthCli(argv: string[] = process.argv.slice(2)): Promise<void> {
  const { newWallet, nonce, host } = parseCliArgs(argv);
  const rawKey = newWallet
    ? generatePrivateKey()
    : process.env.POLYMARKET_PRIVATE_KEY || (await promptHiddenPrivateKey());

  const { address, credentials, method } = await createOrDeriveClobApiCredentials({
    privateKey: rawKey,
    nonce,
    host,
  });

  process.stdout.write(`# Derived via ${method} for Polygon address ${address} (nonce=${nonce})\n`);
  if (newWallet) {
    process.stdout.write("# Note: generated an ephemeral read-only wallet (key not saved).\n");
  }
  process.stdout.write(`POLYMARKET_API_KEY=${credentials.apiKey}\n`);
  process.stdout.write(`POLYMARKET_API_SECRET=${credentials.secret}\n`);
  process.stdout.write(`POLYMARKET_API_PASSPHRASE=${credentials.passphrase}\n`);
  process.stdout.write("# Also set CHAINLINK_API_KEY=<Username from https://app.chain.link/>\n");
}

const isMainModule =
  process.argv[1] !== undefined &&
  import.meta.url === new URL(`file://${process.argv[1]}`).href;
if (isMainModule) {
  runClobAuthCli().catch((err) => {
    process.stderr.write(`error: ${err instanceof Error ? err.message : String(err)}\n`);
    process.exitCode = 1;
  });
}
