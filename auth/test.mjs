// node auth/test.mjs  — unit tests for lib.mjs (no AWS needed).
import assert from "node:assert/strict";
import crypto from "node:crypto";
import { execFileSync } from "node:child_process";
import {
  makeGrid,
  expectedCode,
  safeEqual,
  verifyPassphrase,
  lockoutSeconds,
  signedCookies,
  cookieHeaders,
  viewerIPv4,
} from "./lib.mjs";

let n = 0;
const test = async (name, fn) => {
  await fn();
  n++;
  console.log(`ok - ${name}`);
};

await test("grid: 25 digits, each digit 2-3 times", () => {
  for (let i = 0; i < 2000; i++) {
    const g = makeGrid();
    assert.match(g, /^\d{25}$/);
    const counts = Array(10).fill(0);
    for (const c of g) counts[c]++;
    for (const c of counts) assert.ok(c === 2 || c === 3, `counts ${counts}`);
  }
});

await test("grid: not constant", () => {
  const seen = new Set(Array.from({ length: 50 }, makeGrid));
  assert.equal(seen.size, 50);
});

await test("expectedCode reads cells in pattern order, repeats allowed", () => {
  const grid = "0123456789012345678901234";
  assert.equal(expectedCode(grid, [0, 4, 24, 20, 12]), "04402");
  assert.equal(expectedCode(grid, [3, 3, 1, 1]), "3311");
});

await test("safeEqual", () => {
  assert.ok(safeEqual("12345", "12345"));
  assert.ok(!safeEqual("12345", "12346"));
  assert.ok(!safeEqual("12345", "1234"));
});

await test("lockout schedule", () => {
  assert.equal(lockoutSeconds(4, 5), 0);
  assert.equal(lockoutSeconds(5, 5), 60);
  assert.equal(lockoutSeconds(6, 5), 120);
  assert.equal(lockoutSeconds(20, 5), 3600);
});

await test("scrypt record written by Python (admin.py params) verifies in Node", async () => {
  const py = `
import base64, hashlib, json, unicodedata
salt = bytes(range(16))
h = hashlib.scrypt(unicodedata.normalize("NFC", "corr\\u0065\\u0301ct horse").encode(), salt=salt, n=2**15, r=8, p=1, dklen=32, maxmem=256*1024*1024)
print(json.dumps({"salt": base64.b64encode(salt).decode(), "hash": base64.b64encode(h).decode(), "N": 2**15, "r": 8, "p": 1}))
`;
  const rec = JSON.parse(execFileSync("python3", ["-I", "-c", py]).toString());
  // NFC-composed form must match the NFD-typed form the record was made from.
  assert.ok(await verifyPassphrase("corréct horse", rec));
  assert.ok(await verifyPassphrase("corréct horse", rec));
  assert.ok(!(await verifyPassphrase("correct horse", rec)));
});

await test("signed cookies verify with the public key, IP bound", () => {
  const { privateKey, publicKey } = crypto.generateKeyPairSync("rsa", { modulusLength: 2048 });
  const pem = privateKey.export({ type: "pkcs1", format: "pem" });
  const { policy, values } = signedCookies({
    domain: "files.example.com",
    keyPairId: "K123",
    privateKeyPem: pem,
    expiresEpoch: 2000000000,
    ip: "203.0.113.7",
  });
  const unCf = (s) => Buffer.from(s.replace(/-/g, "+").replace(/_/g, "=").replace(/~/g, "/"), "base64");
  assert.equal(unCf(values["CloudFront-Policy"]).toString(), policy);
  assert.ok(crypto.createVerify("RSA-SHA1").update(policy).verify(publicKey, unCf(values["CloudFront-Signature"])));
  const p = JSON.parse(policy);
  assert.equal(p.Statement[0].Resource, "https://files.example.com/*");
  assert.equal(p.Statement[0].Condition.IpAddress["AWS:SourceIp"], "203.0.113.7/32");
  for (const v of Object.values(values)) assert.match(v, /^[A-Za-z0-9\-_~]+$/);
  const headers = cookieHeaders(values, 3600);
  assert.equal(headers.length, 3);
  assert.ok(headers.every((h) => h.includes("Secure; HttpOnly") && h.includes("Max-Age=3600")));
});

await test("signed cookies without IP have no IpAddress condition", () => {
  const { privateKey } = crypto.generateKeyPairSync("rsa", { modulusLength: 2048 });
  const { policy } = signedCookies({
    domain: "d",
    keyPairId: "K",
    privateKeyPem: privateKey.export({ type: "pkcs8", format: "pem" }),
    expiresEpoch: 1,
    ip: null,
  });
  assert.equal(JSON.parse(policy).Statement[0].Condition.IpAddress, undefined);
});

await test("viewerIPv4", () => {
  assert.equal(viewerIPv4("203.0.113.7:51234"), "203.0.113.7");
  assert.equal(viewerIPv4("2001:db8::1:51234"), null);
  assert.equal(viewerIPv4(undefined), null);
});

console.log(`\n${n} tests passed`);
