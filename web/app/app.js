"use strict";
// Browses the tree described by /_index/manifest.json (written by tools/sync.py).
// Every request rides on the CloudFront signed cookies; a 403 means the session
// ended, and the page switches to a "session expired" screen (see below).

const $ = (id) => document.getElementById(id);
const FILES = "/files/";
const MAX_RESULTS = 500;

let root = null;
let sort = { key: "name", dir: 1 };

function newDir(name) {
  return { name, dirs: new Map(), files: [], size: 0, mtime: 0, count: 0 };
}

function buildTree(entries) {
  const top = newDir("");
  for (const [path, size, mtime] of entries) {
    const parts = path.split("/");
    const name = parts.pop();
    let d = top;
    const chain = [top];
    for (const p of parts) {
      if (!d.dirs.has(p)) d.dirs.set(p, newDir(p));
      d = d.dirs.get(p);
      chain.push(d);
    }
    d.files.push({ name, path, size, mtime });
    for (const a of chain) {
      a.size += size;
      a.count += 1;
      if (mtime > a.mtime) a.mtime = mtime;
    }
  }
  return top;
}

const encodePath = (p) => p.split("/").map(encodeURIComponent).join("/");
const fileUrl = (path) => FILES + encodePath(path);

function currentDirPath() {
  const h = location.hash.replace(/^#\/?/, "");
  try {
    return h ? decodeURIComponent(h).replace(/\/$/, "") : "";
  } catch {
    return "";
  }
}

function findDir(path) {
  let d = root;
  if (!path) return d;
  for (const p of path.split("/")) {
    d = d.dirs.get(p);
    if (!d) return null;
  }
  return d;
}

function human(n) {
  const units = ["B", "KB", "MB", "GB", "TB"];
  let i = 0;
  while (n >= 1024 && i < units.length - 1) {
    n /= 1024;
    i++;
  }
  return i === 0 ? `${n} B` : `${n.toFixed(1)} ${units[i]}`;
}

const dateFmt = new Intl.DateTimeFormat(undefined, { dateStyle: "medium", timeStyle: "short" });
const fmtDate = (s) => (s ? dateFmt.format(new Date(s * 1000)) : "");

// Accent- and case-insensitive matching ("ete" finds "Été").
const fold = (s) => s.normalize("NFD").replace(/\p{M}/gu, "").toLowerCase();

function el(tag, attrs = {}, text) {
  const e = document.createElement(tag);
  for (const [k, v] of Object.entries(attrs)) e.setAttribute(k, v);
  if (text !== undefined) e.textContent = text;
  return e;
}

function row({ name, href, isDir, size, mtime, detail, detailHref, download }) {
  const tr = el("tr", { class: isDir ? "dir" : "file" });
  const td = el("td", { class: "name" });
  td.appendChild(el("a", { href }, (isDir ? "📁 " : "") + name));
  if (detail) {
    const span = el("span", { class: "detail" });
    if (detailHref) span.appendChild(el("a", { href: detailHref, title: "Open folder" }, detail));
    else span.textContent = detail;
    td.appendChild(span);
  }
  tr.appendChild(td);
  tr.appendChild(el("td", { class: "num" }, human(size)));
  tr.appendChild(el("td", { class: "date" }, fmtDate(mtime)));
  const dl = el("td", { class: "dl" });
  if (download) dl.appendChild(el("a", { href, download: name, title: "Download" }, "⬇"));
  tr.appendChild(dl);
  return tr;
}

function sorted(items) {
  const { key, dir } = sort;
  return [...items].sort((a, b) => {
    const r = key === "name" ? a.name.localeCompare(b.name, undefined, { numeric: true }) : a[key] - b[key];
    return r * dir;
  });
}

function renderCrumbs(path) {
  const nav = $("crumbs");
  nav.replaceChildren(el("a", { href: "#/" }, "Files"));
  let acc = "";
  for (const p of path ? path.split("/") : []) {
    acc = acc ? `${acc}/${p}` : p;
    nav.append(" / ", el("a", { href: "#/" + encodePath(acc) }, p));
  }
}

function render() {
  if (!root) return;
  const tbody = $("list").querySelector("tbody");
  tbody.replaceChildren();
  const q = fold($("search").value.trim());

  if (q) {
    renderCrumbs("");
    const terms = q.split(/\s+/);
    const hits = [];
    (function walk(d) {
      for (const f of d.files) if (terms.every((t) => fold(f.path).includes(t))) hits.push(f);
      for (const sub of d.dirs.values()) walk(sub);
    })(root);
    for (const f of sorted(hits).slice(0, MAX_RESULTS)) {
      const parent = f.path.includes("/") ? f.path.slice(0, f.path.lastIndexOf("/")) : "";
      tbody.appendChild(
        row({ ...f, href: fileUrl(f.path), detail: parent, detailHref: "#/" + encodePath(parent), download: true }),
      );
    }
    $("status").textContent =
      hits.length > MAX_RESULTS ? `${hits.length} matches, showing ${MAX_RESULTS}` : `${hits.length} matches`;
    $("list").hidden = hits.length === 0;
    return;
  }

  const path = currentDirPath();
  const dir = findDir(path);
  renderCrumbs(dir ? path : "");
  if (!dir) {
    $("status").textContent = "Folder not found.";
    $("list").hidden = true;
    return;
  }
  for (const d of sorted([...dir.dirs.values()])) {
    const p = path ? `${path}/${d.name}` : d.name;
    tbody.appendChild(row({ ...d, href: "#/" + encodePath(p), isDir: true, detail: `${d.count} files` }));
  }
  for (const f of sorted(dir.files)) tbody.appendChild(row({ ...f, href: fileUrl(f.path), download: true }));
  $("status").textContent = `${dir.count} files, ${human(dir.size)}`;
  $("list").hidden = dir.count === 0;
}

async function load() {
  $("status").textContent = "Loading…";
  let res;
  try {
    res = await fetch("/_index/manifest.json", { cache: "no-cache", credentials: "same-origin" });
  } catch {
    $("status").textContent = "Network error.";
    return;
  }
  if (res.status === 403) {
    sessionExpired();
    return;
  }
  if (res.status === 404) {
    $("status").textContent = "Nothing synced yet.";
    return;
  }
  if (!res.ok) {
    $("status").textContent = `Error ${res.status}.`;
    return;
  }
  const manifest = await res.json();
  root = buildTree(manifest.files);
  render();
}

for (const th of document.querySelectorAll("th[data-sort]")) {
  th.addEventListener("click", () => {
    const key = th.dataset.sort;
    sort = { key, dir: sort.key === key ? -sort.dir : key === "name" ? 1 : -1 };
    render();
  });
}

let searchTimer;
$("search").addEventListener("input", () => {
  clearTimeout(searchTimer);
  searchTimer = setTimeout(render, 150);
});
// A search result's folder link may point at the folder already in the hash,
// which fires no hashchange: leave the search by hand then.
$("list").addEventListener("click", (e) => {
  const a = e.target.closest(".detail a");
  if (a && a.getAttribute("href") === (location.hash || "#/")) {
    e.preventDefault();
    $("search").value = "";
    render();
  }
});
window.addEventListener("hashchange", () => {
  $("search").value = "";
  render();
});
$("logout").addEventListener("click", async () => {
  await fetch("/auth/logout", {
    method: "POST",
    headers: { "x-amz-content-sha256": "e3b0c44298fc1c149afbf4c8996fb92427ae41e4649b934ca495991b7852b855" },
    credentials: "same-origin",
  }).catch(() => {});
  location.replace("/");
});

// --- Session expiry ----------------------------------------------------------
// The cookies are HttpOnly, so the page can't read their expiry. Instead it asks
// CloudFront: a cheap HEAD on the manifest answers 403 once they stop being
// valid (expired, signed out elsewhere, key rotated). Checked every minute while
// the tab is visible, and as soon as it becomes visible again.

let expired = false;

function sessionExpired() {
  if (expired) return;
  expired = true;
  clearInterval(sessionTimer);
  const here = location.pathname + location.search + location.hash;
  $("relogin").href = "/login/index.html?next=" + encodeURIComponent(here);
  document.body.classList.add("expired");
  $("expired").hidden = false;
  $("relogin").focus();
}

async function checkSession() {
  if (expired || document.hidden) return;
  try {
    const res = await fetch("/_index/manifest.json", { method: "HEAD", cache: "no-store", credentials: "same-origin" });
    if (res.status === 403) sessionExpired();
  } catch {
    // Offline: say nothing; the next check will tell.
  }
}

const sessionTimer = setInterval(checkSession, 60_000);
document.addEventListener("visibilitychange", checkSession);

load();
