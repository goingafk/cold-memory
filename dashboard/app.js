"use strict";
const $ = (id) => document.getElementById(id);
const SHADES = ["#1f9fe0", "#7fe0f2", "#22bfa9", "#b4ea5e", "#1570c4", "#5fd6b8", "#c9f4fb"];
const MAX_LAYERS = 14;
const TEXT_FILE = /\.(txt|md|mdx|markdown|rst|adoc|html?)$/i;
let state = null, selected = null, detailFor = "", timer = 0, noticeTimer = 0;

// Everything shown is set as text, never as HTML, because docs and queries are untrusted.
function el(tag, props = {}, ...children) {
  const node = Object.assign(document.createElement(tag), props);
  node.append(...children.filter((child) => child !== null && child !== undefined));
  return node;
}

async function ask(path, body) {
  const options = body === undefined ? {} :
    { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify(body) };
  return send(path, options);
}

async function send(path, options) {
  let reply;
  try { reply = await fetch(path, options); } catch { throw new Error("Cold Memory is not answering. Check that it is running."); }
  const data = await reply.json();
  if (reply.status === 401 && path !== "/api/login") showSignIn();
  if (!reply.ok) throw new Error(data.error);
  return data;
}

const query = (values) => new URLSearchParams(values).toString();
const key = (item) => JSON.stringify([item.name ?? item.docs, item.version]);
const plural = (count, word) => `${count.toLocaleString()} ${word}${count === 1 ? "" : "s"}`;
const sentence = (text) => text.charAt(0).toUpperCase() + text.slice(1);

function size(bytes) {
  for (const unit of ["bytes", "KB", "MB", "GB", "TB"]) {
    if (bytes < 1000 || unit === "TB") return `${bytes < 10 && unit !== "bytes" ? bytes.toFixed(1) : Math.round(bytes)} ${unit}`;
    bytes /= 1000;
  }
}

function ago(when) {
  const minutes = Math.round((Date.now() - new Date(when)) / 60000);
  if (minutes < 1) return "just now";
  if (minutes < 60) return `${plural(minutes, "minute")} ago`;
  if (minutes < 1440) return `${plural(Math.round(minutes / 60), "hour")} ago`;
  return `${plural(Math.round(minutes / 1440), "day")} ago`;
}

function notice(text) {
  $("notice").textContent = text;
  clearTimeout(noticeTimer);
  noticeTimer = setTimeout(() => { $("notice").textContent = ""; }, 6000);
}

const attempt = (work) => async (event) => {
  event?.preventDefault();
  try { await work(event); } catch (error) { notice(sentence(error.message)); }
};

function showSignIn() {
  clearTimeout(timer);
  document.querySelectorAll("dialog[open]").forEach((dialog) => dialog.close());
  $("app").hidden = true;
  $("signin").hidden = false;
  $("password").focus();
}

async function refresh() {
  clearTimeout(timer);
  if (document.hidden) return;
  try {
    state = await ask("/api/state");
    $("signin").hidden = true;
    $("app").hidden = false;
    draw();
  } catch (error) {
    if (!$("signin").hidden) return;
    notice(error.message);
  }
  timer = setTimeout(refresh, state?.jobs.length || state?.last_download?.status === "downloading" ? 1500 : 10000);
}

function lastProblem(item) {
  const latest = state.activity.find((event) => event.docs === item.name && event.version === item.version);
  return latest?.status === "failed" ? latest : null;
}

function core(item, largest) {
  const layers = item.folders.slice(0, MAX_LAYERS);
  const rest = item.folders.slice(MAX_LAYERS);
  if (rest.length) {
    layers.push({ name: null, files: rest.reduce((sum, f) => sum + f.files, 0), bytes: rest.reduce((sum, f) => sum + f.bytes, 0) });
  }
  const tube = el("span", { className: "tube" });
  tube.style.height = `${Math.round(70 + 190 * Math.sqrt(item.bytes / largest))}px`;
  layers.forEach((folder, index) => {
    const label = folder.name === null ? "Other folders" : folder.name || "Top level";
    const layer = el("span", { className: "layer", title: `${label}: ${plural(folder.files, "file")}, ${size(folder.bytes)}` });
    layer.style.flex = `${Math.max(folder.bytes, 1)} 1 0`;
    layer.style.background = SHADES[index % SHADES.length];
    tube.append(layer);
  });
  const problem = lastProblem(item);
  const button = el("button", { className: "core", type: "button", onclick: () => select(item) }, tube,
    el("span", { className: "name", textContent: item.name }),
    el("span", { className: "facts", textContent: item.version }),
    el("span", { className: "facts", textContent: `${plural(item.files, "file")}, ${size(item.bytes)}` }),
    problem && el("span", { className: "facts problem", textContent: "Last change failed" }));
  button.setAttribute("aria-pressed", String(selected === key(item)));
  button.dataset.key = key(item);
  return button;
}

function draw() {
  const focused = document.activeElement?.dataset?.key;
  const largest = Math.max(1, ...state.sets.map((item) => item.bytes));
  const add = el("button", { className: "core empty", type: "button", onclick: openAdd },
    el("span", { className: "tube", textContent: "+" }), el("span", { className: "name", textContent: "Add docs" }),
    el("span", { className: "facts", textContent: "Download or upload a new set" }));
  add.dataset.key = "add";
  const scroll = $("rack").scrollLeft;
  $("rack").replaceChildren(...state.sets.map((item) => core(item, largest)), add);
  $("rack").scrollLeft = scroll;
  if (focused) [...$("rack").children].find((node) => node.dataset.key === focused)?.focus({ preventScroll: true });
  $("legend").hidden = !state.sets.length;
  $("storage").textContent = `About ${size(state.disk.catalog)} used by stored docs, ${size(state.disk.free)} free of ${size(state.disk.total)}`;
  $("gauge").firstChild.style.width = `${100 * (1 - state.disk.free / state.disk.total)}%`;
  const [backup] = state.backups;
  $("backup").textContent = backup ? `Last backup ${ago(backup.at)}, ${plural(state.backups.length, "copy").replace("copys", "copies")} kept` : "No backup yet";
  drawJobs();
  drawActivity();
  if (selected && !state.sets.some((item) => key(item) === selected)) selected = null;
  drawDetail();
}

function drawJobs() {
  const words = { download: "Downloading", upload: "Storing", remove: "Removing", edit: "Saving", backup: "Backing up" };
  const lines = state.jobs.map((job) => job.status === "running" ? `${words[job.action]} ${job.docs} ${job.version}`.trim()
    : job.action === "backup" ? "A backup is waiting its turn" : `${job.docs} ${job.version} is waiting its turn`);
  const other = state.last_download;
  if (other?.status === "downloading" && !state.jobs.some((job) => job.action === "download" && job.status === "running")) {
    lines.push(`Downloading ${other.docs} ${other.version}`);
  }
  const shown = [...$("jobs").children].map((node) => node.textContent);
  if (JSON.stringify(shown) !== JSON.stringify(lines)) $("jobs").replaceChildren(...lines.map((textContent) => el("p", { textContent })));
  $("jobs").hidden = !lines.length;
}

function drawActivity() {
  const who = { ai: "An AI", dashboard: "You", schedule: "Automatic refresh", "command line": "Command line" };
  const did = { add: "added", refresh: "refreshed", upload: "uploaded", import: "imported", remove: "removed", edit: "changed settings for" };
  $("activity").replaceChildren(...state.activity.slice(0, 40).map((event) => {
    const docs = `${event.docs} ${event.version}`;
    const failed = event.status === "failed";
    const kept = { backup: ["Backup saved", "Backup failed"], restore: ["Restored from a backup", "Restore failed"] }[event.action];
    const what = kept ? kept[Number(failed)] : event.actor === "schedule" ? (failed ? `Automatic refresh of ${docs} failed` : `Automatic refresh updated ${docs}`)
      : failed ? `${who[event.actor] ?? event.actor} tried to ${event.action} ${docs}, but it failed`
      : `${who[event.actor] ?? event.actor} ${did[event.action] ?? event.action} ${docs}`;
    const time = event.ms >= 1000 ? `took ${plural(Math.round(event.ms / 1000), "second")}` : "";
    return el("li", {}, el("time", { dateTime: event.at, title: new Date(event.at).toLocaleString(), textContent: ago(event.at) }),
      el("div", {}, el("p", { className: failed ? "failed" : "", textContent: what }),
        el("p", { className: "quiet", textContent: [event.detail, time].filter(Boolean).join(", ") })));
  }));
  if (!state.activity.length) $("activity").append(el("li", { className: "quiet", textContent: "Changes will be listed here." }));
  const { total, found, missing } = state.searches;
  $("search-count").textContent = total ? `AIs searched ${plural(total, "time")} and found something ${plural(found, "time")}.` : "No AI has searched yet.";
  $("missing").replaceChildren(...missing.map((item) => el("li", {}, el("p", { textContent: item.query }),
    el("p", { className: "quiet", textContent: [item.docs && `in ${item.docs}`, plural(item.times, "time"), ago(item.last)].filter(Boolean).join(", ") }))));
}

function select(item) {
  selected = selected === key(item) ? null : key(item);
  draw();
  if (selected) $("detail").scrollIntoView({ block: "nearest", behavior: matchMedia("(prefers-reduced-motion: reduce)").matches ? "auto" : "smooth" });
}

function drawDetail() {
  const item = state.sets.find((entry) => key(entry) === selected);
  $("detail").hidden = !item;
  const stamp = item ? key(item) + item.imported_at + item.refresh_days : "";
  if (stamp === detailFor) return; // keep what the person is typing
  detailFor = stamp;
  if (!item) return $("detail").replaceChildren();
  const name = el("input", { id: "edit-name", value: item.name, maxLength: 80, required: true });
  const version = el("input", { id: "edit-version", value: item.version, maxLength: 120, required: true });
  const often = el("select", { id: "edit-often" });
  const choices = new Map([[0, "Never"], [1, "Every day"], [7, "Every week"], [30, "Every 30 days"]]);
  if (!choices.has(item.refresh_days)) choices.set(item.refresh_days, `Every ${item.refresh_days} days`);
  choices.forEach((textContent, value) => often.append(el("option", { value, textContent, selected: value === item.refresh_days })));
  const web = item.origin.startsWith("https://");
  const github = item.origin.startsWith("https://github.com/");
  const form = el("form", { onsubmit: attempt(async () => {
    const saved = { docs: item.name, version: item.version, new_docs: name.value.trim(), new_version: version.value.trim(), refresh_days: Number(often.value) };
    await ask("/api/edit", saved);
    selected = JSON.stringify([saved.new_docs, saved.new_version]);
    await settled();
    notice("Changes saved");
  }) },
    el("p", { className: "quiet" }, `Stored ${ago(item.imported_at)} from `, web
      ? el("a", { href: item.origin, target: "_blank", rel: "noreferrer", textContent: github ? item.origin.split("/").slice(3, 5).join("/") : item.origin.split("/")[2] })
      : item.origin.startsWith("uploaded") ? "uploaded files" : item.origin.startsWith("files imported") ? "files added one at a time" : item.origin),
    el("p", { className: "quiet", textContent: item.used ? `AIs have used it ${plural(item.used, "time")}, last ${ago(item.last_used)}` : "No AI has used it yet" }),
    el("div", {}, el("label", { htmlFor: "edit-name", textContent: "Name" }), name),
    el("div", {}, el("label", { htmlFor: "edit-version", textContent: "Version" }), version),
    item.repo ? el("div", {}, el("label", { htmlFor: "edit-often", textContent: "Refresh automatically" }), often) : null,
    el("div", { className: "actions" }, el("button", { className: "primary", textContent: "Save changes" }),
      item.repo ? el("button", { type: "button", textContent: "Refresh now", onclick: attempt(async () => {
        await ask("/api/refresh", { docs: item.name, version: item.version });
        await refresh();
      }) }) : null),
    el("div", { className: "actions" },
      el("a", { href: `/api/export?${query({ docs: item.name, version: item.version })}`, textContent: "Download a copy" }),
      el("button", { type: "button", className: "danger", textContent: "Remove", onclick: () => openRemove(item) })));

  const folder = el("select", { id: "browse-folder" }, el("option", { value: "*", textContent: "All folders" }),
    ...item.folders.map((entry) => el("option", { value: "/" + entry.name, textContent: `${entry.name || "Top level"} (${entry.files})` })));
  const filter = el("input", { id: "browse-filter", type: "search" });
  const count = el("p", { className: "quiet" });
  const list = el("ul", { className: "files" });
  let turn = 0;
  const load = attempt(async () => {
    const mine = ++turn;
    const values = { docs: item.name, version: item.version, q: filter.value };
    if (folder.value !== "*") values.folder = folder.value.slice(1);
    const found = await ask(`/api/files?${query(values)}`);
    if (mine !== turn) return;
    count.textContent = found.total > found.files.length ? `First ${found.files.length} of ${plural(found.total, "file")}` : plural(found.total, "file");
    list.replaceChildren(...found.files.map((file) => el("li", {}, el("button", { type: "button", textContent: file,
      onclick: attempt(() => read(`${item.name}/${file}`, item.version, 1)) }))));
  });
  folder.onchange = load;
  filter.oninput = load;
  const close = el("button", { type: "button", className: "close", onclick: () => select(item) });
  close.setAttribute("aria-label", "Close");
  $("detail").replaceChildren(el("div", { className: "title" }, el("h2", { textContent: `${item.name} ${item.version}` }), close),
    el("div", { className: "pane split" }, form, el("div", {},
    el("div", { className: "filters" }, el("div", {}, el("label", { htmlFor: "browse-folder", textContent: "Folder" }), folder),
      el("div", {}, el("label", { htmlFor: "browse-filter", textContent: "File name contains" }), filter)), count, list)));
  load();
}

async function settled() {
  do {
    await new Promise((done) => setTimeout(done, 300));
    state = await ask("/api/state");
  } while (state.jobs.length);
  await refresh();
}

async function read(source, version, line) {
  const box = $("reader-text");
  const from = Math.max(1, line - 20);
  const show = async (start) => {
    const page = await ask(`/api/read?${query({ source, version, start })}`);
    if (page.status !== "ok") throw new Error("that file is no longer stored");
    box.append(...page.lines.map((entry) => el("div", { className: entry.line === line && line > 1 ? "row hit" : "row" },
      el("span", { textContent: entry.line }), el("span", { textContent: entry.text }))));
    const next = start + page.lines.length;
    if (page.lines.length && next <= page.total_lines) {
      const more = el("button", { type: "button", textContent: "Show more", onclick: attempt(async () => { await show(next); more.remove(); }) });
      box.append(more);
    }
  };
  box.replaceChildren();
  if (from > 1) box.append(el("button", { type: "button", textContent: "Show from the start", onclick: attempt(() => read(source, version, 1)) }));
  await show(from);
  $("reader-title").textContent = `${source} (${version})`;
  if (!$("reader").open) $("reader").showModal();
  box.scrollTop = 0;
  box.querySelector(".hit")?.scrollIntoView({ block: "center" });
}

$("search").onsubmit = attempt(async () => {
  const text = $("search-text").value.trim();
  if (!text) return void ($("results").hidden = true);
  const found = await ask(`/api/search?${query({ q: text })}`);
  const title = { ok: `Best sections for “${text}”`, partial: `Nothing covers all of “${text}”. These come closest` }[found.status]
    ?? `Nothing stored matches “${text}”`;
  $("results").replaceChildren(el("div", { className: "title" }, el("h2", { textContent: title }),
    el("button", { className: "plain", textContent: "Clear", onclick: () => { $("results").hidden = true; $("search-text").value = ""; } })));
  if (found.matches.length) {
    $("results").append(el("ol", { className: "pane" }, ...found.matches.map((match) => el("li", {}, el("button", { type: "button",
      onclick: attempt(() => read(match.source, match.version, match.line)) }, match.text.trim().slice(0, 300),
      el("span", { className: "where", textContent: `${match.title}, in ${match.source}, ${match.version}, line ${match.line}` }))))));
  }
  $("results").hidden = false;
});

function drawAdd() {
  const kind = new FormData($("add-form")).get("kind");
  document.querySelectorAll("[data-kind]").forEach((node) => { node.hidden = !node.dataset.kind.split(" ").includes(kind); });
  $("add-note").textContent = kind === "pack" ? "A file made with Download a copy or the export command. A set with the same name and version is replaced."
    : kind === "files" ? "Text, Markdown, reStructuredText, AsciiDoc and HTML files, up to 32 MB at a time. A set with the same name and version is replaced."
    : kind === "site" ? "Stores the pages under that address, up to 2,000, and refreshes them every week. Large sites can take half an hour."
    : "Downloads the whole set from GitHub, then refreshes it every week. You can change that afterwards.";
}

function openAdd() {
  $("add-form").reset();
  $("add-error").textContent = "";
  $("add-known").replaceChildren(...state.known.map((name) => el("option", { value: name, textContent: name === "popular" ? "Popular topics (10,000 most looked up)" : sentence(name) })));
  drawAdd();
  $("add-dialog").showModal();
}

$("add-kind").onchange = drawAdd;
$("add-form").onsubmit = async (event) => {
  event.preventDefault();
  $("add-error").textContent = "";
  $("add-submit").disabled = true;
  try {
    const kind = new FormData($("add-form")).get("kind");
    const version = $("add-version").value.trim() || "latest";
    if (kind === "pack") {
      const [file] = $("add-pack").files;
      if (!file) throw new Error("choose a Cold Memory file, ending in .sqlite3");
      $("add-submit").textContent = "Uploading";
      await send("/api/pack", { method: "POST", headers: { "Content-Type": "application/octet-stream" }, body: file });
    } else if (kind === "files") {
      const chosen = [...$("add-folder").files, ...$("add-files").files].map((file) =>
        ({ file, name: file.webkitRelativePath ? file.webkitRelativePath.split("/").slice(1).join("/") : file.name }))
        .filter(({ name }) => TEXT_FILE.test(name) && !name.split("/").some((part) => part.startsWith(".")));
      if (!chosen.length) throw new Error("choose a folder or files that contain text docs");
      if (chosen.reduce((sum, { file }) => sum + file.size, 0) > 30e6) throw new Error("that is over 32 MB; add it in smaller sets, or use import-dir on the server");
      const files = await Promise.all(chosen.map(async ({ file, name }) => ({ name, text: await file.text() })));
      await ask("/api/upload", { docs: $("add-name").value.trim(), version, files });
    } else if (kind === "site") {
      if (!$("add-site").value.trim()) throw new Error("enter the address of the docs, starting with https://");
      await ask("/api/add", { docs: $("add-name").value.trim(), version, repo: $("add-site").value.trim() });
    } else if (kind === "repo") {
      if (!$("add-repo").value.trim()) throw new Error("enter the repository as owner/name");
      await ask("/api/add", { docs: $("add-name").value.trim(), version, repo: $("add-repo").value.trim(), path: $("add-path").value.trim(), ref: $("add-ref").value.trim() });
    } else {
      await ask("/api/add", { docs: $("add-known").value, version });
    }
    $("add-dialog").close();
    await refresh();
  } catch (error) {
    $("add-error").textContent = sentence(error.message);
  } finally {
    $("add-submit").disabled = false;
    $("add-submit").textContent = "Add docs";
  }
};

function openRemove(item) {
  $("remove-title").textContent = `Remove ${item.name} ${item.version}?`;
  $("remove-text").textContent = `This deletes ${plural(item.files, "stored file")}. ${item.repo ? "You can download the set again later." : "Cold Memory cannot get these files back, so keep your own copy."}`;
  $("remove-confirm").onclick = attempt(async () => {
    $("remove-dialog").close();
    await ask("/api/remove", { docs: item.name, version: item.version });
    await refresh();
  });
  $("remove-dialog").showModal();
}

document.querySelectorAll("[data-close]").forEach((button) => { button.onclick = () => button.closest("dialog").close(); });
$("signin-form").onsubmit = async (event) => {
  event.preventDefault();
  $("signin-error").textContent = "";
  try {
    await ask("/api/login", { password: $("password").value });
    $("password").value = "";
    await refresh();
  } catch (error) { $("signin-error").textContent = sentence(error.message); }
};
$("backup-now").onclick = attempt(async () => { await ask("/api/backup", {}); await refresh(); });
$("signout").onclick = attempt(async () => { await ask("/api/logout", {}); showSignIn(); });
document.addEventListener("visibilitychange", () => { if (!document.hidden && $("signin").hidden) refresh(); });
refresh();
