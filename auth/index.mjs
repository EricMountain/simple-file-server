// Auth Lambda behind CloudFront /auth/*:
//   GET  /auth/challenge  -> { nonce, grid, expiresIn }  (grid is null when GRID_CODE=false)
//   POST /auth/login      { nonce, passphrase, code } -> 204 + signed cookies
//                         (code is ignored when GRID_CODE=false)
//   POST /auth/logout     -> 204 + expired cookies
//
// Never answer 403: CloudFront maps 403 to the login page for the whole
// distribution. Failures use 401 (bad credentials) and 429 (locked out).
import {
  DynamoDBClient,
  PutItemCommand,
  DeleteItemCommand,
  GetItemCommand,
  UpdateItemCommand,
} from "@aws-sdk/client-dynamodb";
import { SecretsManagerClient, GetSecretValueCommand } from "@aws-sdk/client-secrets-manager";
import { SNSClient, PublishCommand } from "@aws-sdk/client-sns";
import {
  makeGrid,
  expectedCode,
  newNonce,
  safeEqual,
  verifyPassphrase,
  lockoutSeconds,
  signedCookies,
  cookieHeaders,
  viewerIPv4,
} from "./lib.mjs";

const env = process.env;
const TABLE = env.TABLE_NAME;
const SESSION_SECONDS = Number(env.SESSION_SECONDS || 43200);
const THRESHOLD = Number(env.LOCKOUT_THRESHOLD || 5);
const GRID_CODE = env.GRID_CODE !== "false"; // second factor on unless explicitly disabled
const CHALLENGE_TTL = 120;
const FAIL_FLOOR_MS = 1000; // every failed login takes at least this long
const LOCK_KEY = { pk: { S: "lock" } };

const ddb = new DynamoDBClient({});
const sm = new SecretsManagerClient({});
const sns = new SNSClient({});

// Cached per container; re-read after 5 min so credential changes apply quickly.
let secretCache = { value: null, at: 0 };
async function secret() {
  if (secretCache.value && Date.now() - secretCache.at < 300_000) return secretCache.value;
  const out = await sm.send(new GetSecretValueCommand({ SecretId: env.SECRET_ARN }));
  const value = JSON.parse(out.SecretString);
  const required = ["cf_private_key_pem", "passphrase", ...(GRID_CODE ? ["pattern"] : [])];
  for (const k of required) {
    if (!value[k]) throw new Error(`secret is missing ${k}; run tools/admin.py`);
  }
  secretCache = { value, at: Date.now() };
  return value;
}

const now = () => Math.floor(Date.now() / 1000);
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function json(statusCode, body, extra = {}) {
  return {
    statusCode,
    headers: { "content-type": "application/json", "cache-control": "no-store", ...extra.headers },
    cookies: extra.cookies,
    body: body === null ? "" : JSON.stringify(body),
  };
}

async function alert(subject, message) {
  if (!env.ALERT_TOPIC_ARN) return;
  try {
    await sns.send(new PublishCommand({ TopicArn: env.ALERT_TOPIC_ARN, Subject: subject, Message: message }));
  } catch (e) {
    console.error("alert failed", e);
  }
}

async function lockState() {
  const out = await ddb.send(new GetItemCommand({ TableName: TABLE, Key: LOCK_KEY, ConsistentRead: true }));
  const until = Number(out.Item?.until?.N || 0);
  return { lockedFor: Math.max(0, until - now()) };
}

async function recordFailure(ip) {
  const out = await ddb.send(
    new UpdateItemCommand({
      TableName: TABLE,
      Key: LOCK_KEY,
      UpdateExpression: "ADD fails :one SET #ttl = :ttl",
      ExpressionAttributeNames: { "#ttl": "ttl" },
      ExpressionAttributeValues: { ":one": { N: "1" }, ":ttl": { N: String(now() + 86400) } },
      ReturnValues: "ALL_NEW",
    }),
  );
  const fails = Number(out.Attributes.fails.N);
  const lock = lockoutSeconds(fails, THRESHOLD);
  if (lock > 0) {
    await ddb.send(
      new UpdateItemCommand({
        TableName: TABLE,
        Key: LOCK_KEY,
        UpdateExpression: "SET #until = :until",
        ExpressionAttributeNames: { "#until": "until" },
        ExpressionAttributeValues: { ":until": { N: String(now() + lock) } },
      }),
    );
    if (fails === THRESHOLD || fails % 5 === 0) {
      await alert(`${env.DOMAIN}: login locked`, `${fails} consecutive failed logins, last from ${ip}. Locked for ${lock}s.`);
    }
  }
}

async function challenge() {
  const { lockedFor } = await lockState();
  if (lockedFor > 0) {
    return json(429, { error: "locked", retryAfter: lockedFor }, { headers: { "retry-after": String(lockedFor) } });
  }
  const nonce = newNonce();
  // Without the grid code the challenge is still issued: it carries the
  // single-use nonce and the lockout check.
  const grid = GRID_CODE ? makeGrid() : null;
  await ddb.send(
    new PutItemCommand({
      TableName: TABLE,
      Item: {
        pk: { S: `ch#${nonce}` },
        ...(grid && { grid: { S: grid } }),
        exp: { N: String(now() + CHALLENGE_TTL) },
        ttl: { N: String(now() + CHALLENGE_TTL + 3600) },
      },
    }),
  );
  return json(200, { nonce, grid, expiresIn: CHALLENGE_TTL });
}

async function login(event, ip) {
  const started = Date.now();
  const fail = async (body = { error: "invalid" }) => {
    await recordFailure(ip);
    await sleep(Math.max(0, FAIL_FLOOR_MS - (Date.now() - started)));
    return json(401, body);
  };

  const { lockedFor } = await lockState();
  if (lockedFor > 0) return json(429, { error: "locked", retryAfter: lockedFor });

  let req;
  try {
    const raw = event.isBase64Encoded ? Buffer.from(event.body || "", "base64").toString() : event.body;
    req = JSON.parse(raw || "{}");
  } catch {
    return json(400, { error: "bad request" });
  }
  const { nonce, passphrase, code = "" } = req;
  if (
    typeof nonce !== "string" || nonce.length > 64 ||
    typeof passphrase !== "string" || passphrase.length > 1024 ||
    typeof code !== "string" || code.length > 16
  ) {
    return json(400, { error: "bad request" });
  }

  const s = await secret();

  // Single use: the conditional delete succeeds for exactly one request.
  let live = false;
  let grid = null;
  try {
    const out = await ddb.send(
      new DeleteItemCommand({
        TableName: TABLE,
        Key: { pk: { S: `ch#${nonce}` } },
        ConditionExpression: "attribute_exists(pk)",
        ReturnValues: "ALL_OLD",
      }),
    );
    if (Number(out.Attributes.exp.N) >= now()) {
      live = true;
      grid = out.Attributes.grid?.S ?? null;
    }
  } catch (e) {
    if (e.name !== "ConditionalCheckFailedException") throw e;
  }

  // Always run scrypt, so timing doesn't reveal which factor failed.
  const passOk = await verifyPassphrase(passphrase, s.passphrase);
  // A challenge issued while the grid code was off has no grid; if the setting
  // has since been turned on, it fails rather than skipping the factor.
  const codeOk = GRID_CODE
    ? grid !== null && safeEqual(code.replace(/\s+/g, ""), expectedCode(grid, s.pattern))
    : true;
  if (!live) return fail({ error: "expired" });
  if (!(passOk && codeOk)) return fail();

  await ddb.send(new DeleteItemCommand({ TableName: TABLE, Key: LOCK_KEY }));

  const bindIp = env.BIND_IP === "true" ? viewerIPv4(ip) : null;
  const { values } = signedCookies({
    domain: env.DOMAIN,
    keyPairId: env.KEY_PAIR_ID,
    privateKeyPem: s.cf_private_key_pem,
    expiresEpoch: now() + SESSION_SECONDS,
    ip: bindIp,
  });
  console.log(`login ok from ${ip}${bindIp ? " (bound)" : ""}`);
  await alert(`${env.DOMAIN}: login`, `Successful login from ${ip} at ${new Date().toISOString()}.`);
  return json(204, null, { cookies: cookieHeaders(values, SESSION_SECONDS) });
}

function logout() {
  const cleared = { "CloudFront-Policy": "", "CloudFront-Signature": "", "CloudFront-Key-Pair-Id": "" };
  return json(204, null, { cookies: cookieHeaders(cleared, 0) });
}

export async function handler(event) {
  const method = event.requestContext?.http?.method;
  const path = event.rawPath;
  const ip = event.headers?.["cloudfront-viewer-address"] || "unknown";
  try {
    if (method === "GET" && path === "/auth/challenge") return await challenge();
    if (method === "POST" && path === "/auth/login") return await login(event, ip);
    if (method === "POST" && path === "/auth/logout") return logout();
    return json(404, { error: "not found" });
  } catch (e) {
    console.error(e);
    return json(500, { error: "server error" });
  }
}
