// Pure logic for the auth Lambda: no AWS calls, so it can be unit-tested locally.
import crypto from "node:crypto";

export const GRID_SIZE = 5;
export const CELLS = GRID_SIZE * GRID_SIZE;

// 25 random digits where every digit 0-9 appears 2 or 3 times. Balancing keeps a
// single observed login from pinning a cell down too easily (no digit unique) and
// keeps the code from degenerating (no digit dominating).
export function makeGrid() {
  const digits = [];
  for (let d = 0; d < 10; d++) digits.push(d, d);
  const extra = shuffle([...Array(10).keys()]).slice(0, CELLS - 20);
  digits.push(...extra);
  return shuffle(digits).join("");
}

function shuffle(a) {
  for (let i = a.length - 1; i > 0; i--) {
    const j = crypto.randomInt(i + 1);
    [a[i], a[j]] = [a[j], a[i]];
  }
  return a;
}

export function expectedCode(grid, pattern) {
  return pattern.map((cell) => grid[cell]).join("");
}

export function newNonce() {
  return crypto.randomBytes(18).toString("base64url");
}

export function safeEqual(a, b) {
  const ba = Buffer.from(String(a));
  const bb = Buffer.from(String(b));
  // Compare against itself on length mismatch so timing doesn't depend on it.
  if (ba.length !== bb.length) {
    crypto.timingSafeEqual(ba, ba);
    return false;
  }
  return crypto.timingSafeEqual(ba, bb);
}

// Parameters must match tools/admin.py.
export async function verifyPassphrase(passphrase, rec) {
  const salt = Buffer.from(rec.salt, "base64");
  const want = Buffer.from(rec.hash, "base64");
  const got = await new Promise((resolve, reject) =>
    crypto.scrypt(
      String(passphrase).normalize("NFC"),
      salt,
      want.length,
      { N: rec.N, r: rec.r, p: rec.p, maxmem: 256 * 1024 * 1024 },
      (err, key) => (err ? reject(err) : resolve(key)),
    ),
  );
  return crypto.timingSafeEqual(got, want);
}

// Seconds of lockout after `fails` consecutive failures: none below the
// threshold, then 1 min doubling per failure, capped at 1 h.
export function lockoutSeconds(fails, threshold) {
  if (fails < threshold) return 0;
  return Math.min(3600, 60 * 2 ** (fails - threshold));
}

// CloudFront's URL-safe base64 variant.
function cfBase64(buf) {
  return buf.toString("base64").replace(/\+/g, "-").replace(/=/g, "_").replace(/\//g, "~");
}

export function signedCookies({ domain, keyPairId, privateKeyPem, expiresEpoch, ip }) {
  const condition = { DateLessThan: { "AWS:EpochTime": expiresEpoch } };
  if (ip) condition.IpAddress = { "AWS:SourceIp": `${ip}/32` };
  const policy = JSON.stringify({
    Statement: [{ Resource: `https://${domain}/*`, Condition: condition }],
  });
  // CloudFront requires RSA-SHA1 for signed URLs/cookies.
  const signature = crypto.createSign("RSA-SHA1").update(policy).sign(privateKeyPem);
  return {
    policy,
    values: {
      "CloudFront-Policy": cfBase64(Buffer.from(policy)),
      "CloudFront-Signature": cfBase64(signature),
      "CloudFront-Key-Pair-Id": keyPairId,
    },
  };
}

export function cookieHeaders(values, maxAge) {
  const attrs = `Path=/; Secure; HttpOnly; SameSite=Lax; Max-Age=${maxAge}`;
  return Object.entries(values).map(([k, v]) => `${k}=${v}; ${attrs}`);
}

// "CloudFront-Viewer-Address: 203.0.113.7:51234" -> "203.0.113.7". IPv6 returns
// null (CloudFront policies only bind IPv4; IPv6 is disabled when binding is on).
export function viewerIPv4(header) {
  if (!header) return null;
  const host = header.slice(0, header.lastIndexOf(":"));
  return /^\d{1,3}(\.\d{1,3}){3}$/.test(host) ? host : null;
}
