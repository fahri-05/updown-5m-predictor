import { describe, expect, it } from "vitest";
import { verifyTypedData } from "viem";
import { privateKeyToAccount } from "viem/accounts";

import {
  createOrDeriveClobApiCredentials,
  normalizePrivateKey,
  signClobAuthHeaders,
} from "../src/cli/clob-auth.js";

const TEST_PRIVATE_KEY =
  "0x0123456789abcdef0123456789abcdef0123456789abcdef0123456789abcdef";

describe("clob-auth helper", () => {
  it("normalizes private keys with or without 0x and rejects invalid keys", () => {
    expect(normalizePrivateKey(TEST_PRIVATE_KEY.slice(2))).toBe(TEST_PRIVATE_KEY);
    expect(normalizePrivateKey(`  ${TEST_PRIVATE_KEY}  `)).toBe(TEST_PRIVATE_KEY);
    expect(() => normalizePrivateKey("0x1234")).toThrow(/Invalid Polygon private key/);
  });

  it("signs valid Polymarket ClobAuth EIP-712 L1 headers", async () => {
    const account = privateKeyToAccount(TEST_PRIVATE_KEY);
    const headers = await signClobAuthHeaders({
      privateKey: TEST_PRIVATE_KEY,
      nonce: 0,
      timestampSec: 1765410000,
    });

    expect(headers.POLY_ADDRESS).toBe(account.address);
    expect(headers.POLY_TIMESTAMP).toBe("1765410000");
    expect(headers.POLY_NONCE).toBe("0");
    expect(headers.POLY_SIGNATURE).toMatch(/^0x[0-9a-fA-F]+$/);

    const valid = await verifyTypedData({
      address: account.address,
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
        timestamp: "1765410000",
        nonce: 0n,
        message: "This message attests that I control the given wallet",
      },
      signature: headers.POLY_SIGNATURE as `0x${string}`,
    });
    expect(valid).toBe(true);
  });

  it("creates credentials via POST /auth/api-key", async () => {
    const calls: Array<{ url: string; method?: string }> = [];
    const mockFetch: typeof fetch = async (input, init) => {
      calls.push({ url: String(input), method: init?.method });
      return new Response(
        JSON.stringify({
          apiKey: "k-1",
          secret: "s-1",
          passphrase: "p-1",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    };

    const res = await createOrDeriveClobApiCredentials({
      privateKey: TEST_PRIVATE_KEY,
      host: "https://clob.example.test/",
      timestampSec: 1765410000,
      fetchImpl: mockFetch,
    });

    expect(res.method).toBe("create");
    expect(res.credentials).toEqual({
      apiKey: "k-1",
      secret: "s-1",
      passphrase: "p-1",
    });
    expect(calls).toEqual([{ url: "https://clob.example.test/auth/api-key", method: "POST" }]);
  });

  it("falls back to GET /auth/derive-api-key when POST /auth/api-key fails", async () => {
    const calls: Array<{ url: string; method?: string }> = [];
    const mockFetch: typeof fetch = async (input, init) => {
      calls.push({ url: String(input), method: init?.method });
      if (init?.method === "POST") {
        return new Response(JSON.stringify({ error: "already exists" }), { status: 400 });
      }
      return new Response(
        JSON.stringify({
          apiKey: "k-derived",
          secret: "s-derived",
          passphrase: "p-derived",
        }),
        { status: 200, headers: { "content-type": "application/json" } },
      );
    };

    const res = await createOrDeriveClobApiCredentials({
      privateKey: TEST_PRIVATE_KEY,
      host: "https://clob.example.test",
      timestampSec: 1765410000,
      fetchImpl: mockFetch,
    });

    expect(res.method).toBe("derive");
    expect(res.credentials).toEqual({
      apiKey: "k-derived",
      secret: "s-derived",
      passphrase: "p-derived",
    });
    expect(calls).toEqual([
      { url: "https://clob.example.test/auth/api-key", method: "POST" },
      { url: "https://clob.example.test/auth/derive-api-key", method: "GET" },
    ]);
  });
});
