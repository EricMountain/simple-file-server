"use strict";
// This page is also served by CloudFront as the 403 error page, at whatever URL
// was refused; after signing in we go back there.

const COLS = "ABCDE";
const $ = (id) => document.getElementById(id);
let nonce = null;
let expiryTimer = null;

function nextUrl() {
  let n = location.pathname.startsWith("/login/")
    ? new URLSearchParams(location.search).get("next") || "/"
    : location.pathname + location.search + location.hash;
  // Same-origin paths only.
  if (!n.startsWith("/") || n.startsWith("//") || n.startsWith("/\\")) n = "/";
  return n;
}

function say(text, kind = "") {
  $("msg").textContent = text;
  $("msg").className = kind;
}

function renderGrid(grid) {
  const t = $("grid");
  t.replaceChildren();
  const head = t.insertRow();
  head.appendChild(document.createElement("th"));
  for (const c of COLS) {
    const th = document.createElement("th");
    th.textContent = c;
    head.appendChild(th);
  }
  for (let r = 0; r < 5; r++) {
    const row = t.insertRow();
    const th = document.createElement("th");
    th.textContent = String(r + 1);
    row.appendChild(th);
    for (let c = 0; c < 5; c++) row.insertCell().textContent = grid ? grid[r * 5 + c] : "·";
  }
}

async function loadChallenge() {
  clearTimeout(expiryTimer);
  nonce = null;
  $("code").value = "";
  $("submit").disabled = true;
  renderGrid(null);
  let res;
  try {
    res = await fetch("/auth/challenge", { cache: "no-store" });
  } catch {
    say("Network error.", "err");
    return;
  }
  const body = await res.json().catch(() => ({}));
  if (res.status === 429) {
    const mins = Math.ceil((body.retryAfter || 60) / 60);
    say(`Too many failed attempts. Try again in ${mins} min.`, "err");
    expiryTimer = setTimeout(loadChallenge, (body.retryAfter || 60) * 1000);
    return;
  }
  if (!res.ok) {
    say("Server error.", "err");
    return;
  }
  nonce = body.nonce;
  // A null grid means the server has the grid code turned off.
  $("factor2").hidden = !body.grid;
  $("code").required = !!body.grid;
  if (body.grid) renderGrid(body.grid);
  $("submit").disabled = false;
  // Fetch a fresh grid a bit before this one expires server-side.
  expiryTimer = setTimeout(() => {
    say("Grid expired; here is a new one.");
    loadChallenge();
  }, (body.expiresIn - 5) * 1000);
}

async function sha256Hex(text) {
  const buf = await crypto.subtle.digest("SHA-256", new TextEncoder().encode(text));
  return [...new Uint8Array(buf)].map((b) => b.toString(16).padStart(2, "0")).join("");
}

async function submit(ev) {
  ev.preventDefault();
  if (!nonce) return;
  $("submit").disabled = true;
  say("Checking…");
  const body = JSON.stringify({
    nonce,
    passphrase: $("passphrase").value,
    code: $("code").value.replace(/\s+/g, ""),
  });
  let res;
  try {
    res = await fetch("/auth/login", {
      method: "POST",
      // The SHA-256 header is required by CloudFront OAC for POSTs to Lambda.
      headers: { "content-type": "application/json", "x-amz-content-sha256": await sha256Hex(body) },
      body,
      credentials: "same-origin",
    });
  } catch {
    say("Network error.", "err");
    $("submit").disabled = false;
    return;
  }
  if (res.status === 204) {
    say("Signed in.", "ok");
    // Always do a real load. The app keeps the folder in the #fragment, so after
    // a session expiry the target is often this very URL, and location.replace()
    // to a URL differing only by its fragment fetches nothing.
    history.replaceState(null, "", nextUrl());
    location.reload();
    return;
  }
  const info = await res.json().catch(() => ({}));
  if (res.status === 429) say("Too many failed attempts; locked for a while.", "err");
  else if (info.error === "expired") say("That grid had expired. Use the new one.", "err");
  else say($("factor2").hidden ? "Incorrect." : "Incorrect. Use the new grid.", "err");
  // Every attempt consumes its challenge.
  await loadChallenge();
  $($("factor2").hidden ? "passphrase" : "code").focus();
}

$("login").addEventListener("submit", submit);
$("refresh").addEventListener("click", loadChallenge);
loadChallenge();
