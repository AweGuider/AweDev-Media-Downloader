"use strict";

const id = name => document.getElementById(name);
const q = selector => document.querySelector(selector);
const all = selector => [...document.querySelectorAll(selector)];
const click = (name, action) => id(name).addEventListener("click", action);
const icons = {
  download: "M12 3v12m-5-5 5 5 5-5M4 15v5h16v-5",
  "refresh-cw": "M20 5v6h-6m6 0a8 8 0 0 0-15-3M4 19v-6h6m-6 0a8 8 0 0 0 15 3",
  info: "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 11v5m0-9v.4",
  "link-2": "M8 7H6a5 5 0 0 0 0 10h2m8 0h2a5 5 0 0 0 0-10h-2M8 12h8",
  x: "M6 6l12 12M6 18 18 6",
  clipboard: "M8 5H5v16h14V5h-3M8 3h8v4H8z",
  "circle-check": "M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M8 12l3 3 5-6",
  video: "M3 5h12v14H3zM15 10l6-4v12l-6-4",
  "music-2": "M10 17V5l11-2v12M10 17a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0M21 15a3.5 3.5 0 1 1-7 0 3.5 3.5 0 1 1 7 0",
  "chevron-down": "M6 9l6 6 6-6", "chevron-right": "M9 6l6 6-6 6",
  folder: "M2 5h7l3 3h10v12H2z",
  "folder-open": "M2 19V5h7l3 3h8v3M2 20l3-9h18l-3 9z",
  copy: "M9 9h12v12H9zM5 15H3V3h12v2",
  coffee: "M3 8h14v6q0 7-7 7t-7-7zM17 9h2a3 3 0 0 1 0 6h-2M6 2v2m4-2v2m4-2v2",
  "scan-text": "M3 8V3h5m8 0h5v5m0 8v5h-5m-8 0H3v-5M7 9h10M7 13h10M7 17h5",
  "audio-lines": "M2 10v4m4-8v12m4-15v18m4-14v10m4-12v14m4-9v4",
};
for (const el of all("[data-lucide]")) {
  el.outerHTML = '<svg aria-hidden="true" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.85" stroke-linecap="round" stroke-linejoin="round"><path d="' + icons[el.dataset.lucide] + '"/></svg>';
}
for (const el of all("[data-tooltip]")) el.title = el.dataset.tooltip;
const optional = {ocr: "extract_visible_text", transcript: "create_transcript"};
const flags = ["delete_temp_files", "preserve_upload_date", "group_multi_item", "open_folder_after_download"];
let api, app, prefs, media, health, checking = false, dismissed = false, busy = "", request = 0, timer;
let downloadId = 0, cancelling = false;
let writes = Promise.resolve();
function save() {
  const values = {...prefs};
  writes = writes.then(() => api.save(values)).catch(e => notice("Could not save settings", e.message));
  return writes;
}

function notice(title, message, action) {
  const dialog = id("notice");
  id("noticeTitle").textContent = title;
  id("noticeText").textContent = message;
  id("dismiss").hidden = !action;
  id("accept").textContent = action || "OK";
  if (!action) id("accept").style.marginLeft = "auto";
  else id("accept").style.marginLeft = "";
  dialog.returnValue = "";
  dialog.showModal();
  return new Promise(resolve => dialog.onclose = () => resolve(dialog.returnValue === "ok"));
}
window.addEventListener("unhandledrejection", e => notice("Operation failed", e.reason.message || String(e.reason)));
function showDialog(updates) {
  id("modalname").textContent = updates ? "Updates & Components" : "About AweDev Media Downloader";
  id("updateview").hidden = !updates;
  id("other").hidden = updates;
  id("checknow").hidden = false;
  q("#checknow span").textContent = updates ? "Check for updates" : "Retry checks";
  if (!id("overlay").open) id("overlay").showModal();
  q(".modalmain").scrollTop = 0;
}
let storageCheck = 0;
async function checkStorage() {
  const ticket = ++storageCheck;
  if (busy) return;
  id("free").textContent = "";
  id("spaceWarning").hidden = true;
  if (!media) return;
  id("download").disabled = true;
  id("size").textContent = "Checking size…";
  q("#preview .good").hidden = true;
  const audio = prefs.audio_only ? prefs.audio_format.toLowerCase() : null;
  const result = await api.storage(request, id("format").value, audio);
  if (ticket !== storageCheck || !result) return;
  const {size, exact, free, issue} = result;
  id("size").textContent = size ? (media.count > 1 ? "Total " : "") + (exact ? "" : "≈ ") + size : "Size unavailable";
  id("size").classList.toggle("unknown", !size);
  id("size").title = !size ? "The source did not provide enough information." :
    exact ? "Size reported by the source" : "Estimated media size after processing";
  id("free").textContent = free ? free + " free" : "";
  q("#spaceWarning .grow").textContent = issue;
  id("spaceWarning").hidden = !issue;
  q("#preview .good").hidden = Boolean(issue);
  id("download").disabled = Boolean(issue);
}
function output() {
  id("timeFallback").hidden = !media || media.hasUploadTime || !prefs.preserve_upload_date;
  const audio = prefs.audio_only;
  const multi = media?.count > 1;
  const format = audio ? prefs.audio_format : media?.kind === "video" ? "MP4" : "";
  const name = multi ? media.count + " items" : format;
  id("download").disabled = busy ? busy !== "download" || cancelling : !media;
  checkStorage();
  if (busy === "download") return;
  q("#download span").textContent = media && name ? "Download " + name : "Download";
  id("filename").textContent = media ? media.title + (format && !multi ? "." + format.toLowerCase() : "") : "Waiting for a link";
  id("filename").title = id("filename").textContent;
  let description = "Check a media URL to enable download.";
  if (media) {
    const parts = [multi ? name + (prefs.group_multi_item ? " in one folder" : "") :
      audio ? format + " audio" : format ? id("format").value + " MP4 video" : "Original image"];
    if (media.kind === "video" && !multi) parts.push(media.duration);
    if (id("transcript").checked) parts.push("transcript");
    if (id("ocr").checked) parts.push("visible text");
    description = parts.join(", ");
  }
  id("summary").textContent = description;
}
function render() {
  const audio = prefs.audio_only;
  const locked = Boolean(busy);
  for (const key of ["video","media","check","paste","clear","sample","browse","reset",...flags]) id(key).disabled = locked;
  id("audio").disabled = locked || Boolean(media && !media.audio);
  id("audio").setAttribute("aria-pressed", audio);
  id("video").setAttribute("aria-pressed", !audio);
  id("ocrlabel").hidden = audio;
  id("group_multi_item").parentElement.hidden = !(media?.multi && media.count > 1);
  id("formatlabel").textContent = audio ? "Audio format" : "Resolution";
  const values = audio ? app.formats : media?.resolutions || app.resolutions;
  id("format").replaceChildren(...values.map(v => new Option(v,v)));
  const selected = audio ? prefs.audio_format : prefs.selected_resolution;
  id("format").value = values.includes(selected) ? selected : values[0];
  id("format").disabled = locked || (!audio && !media?.quality);
  for (const key of flags) id(key).checked = prefs[key];
  for (const [name,key] of Object.entries(optional)) {
    const supported = name === "ocr" ? !audio : !media || media.transcript;
    id(name).checked = supported && prefs[key];
    id(name).disabled = locked || !supported;
  }
  id("folder").title = id("folder").value = prefs.output_directory;
  id("clear").hidden = !id("media").value;
  id("preview").hidden = !media;
  output();
  components();
}
function edit(immediate = false) {
  clearTimeout(timer);
  const url = id("media").value.trim();
  const ticket = ++request;
  media = null;
  id("hint").hidden = true;
  render();
  if (!url) return;
  id("filename").textContent = "Checking link…";
  id("summary").textContent = "Looking up media details.";
  timer = setTimeout(async () => {
    let info;
    try {
      info = await api.inspect(url, ticket);
    } catch (error) {
      info = {error: error.message};
    }
    if (ticket !== request || !info) return;
    if (info.error) {
      id("hint").textContent = info.error;
      id("hint").hidden = false;
      id("filename").textContent = "Link check failed";
      id("summary").textContent = "Check the link and try again.";
      return;
    }
    media = info;
    if (!media.audio) prefs.audio_only = false;
    if (media.quality && !media.resolutions.includes(prefs.selected_resolution)) prefs.selected_resolution = media.resolutions[0];
    q("#preview h3").textContent = media.title;
    q(".meta").textContent = media.details.replaceAll(" | ", "   ·   ");
    q(".cover").hidden = !media.image;
    if (media.image) q(".art").src = media.image;
    q(".duration").textContent = media.kind === "video" ? media.duration : "";
    q("#preview .good").lastChild.textContent = media.count > 1 ? media.duration : "Ready to download";
    render();
    save();
  }, immediate ? 0 : 500);
}
async function run(name, action, report) {
  busy = name;
  render();
  engine();
  let active = true;
  async function poll() {
    const text = await api.progress();
    if (active) {
      report(text);
      setTimeout(poll, 180);
    }
  }
  try {
    await writes;
    setTimeout(() => { if (active) poll(); }, 180);
    return await action();
  } finally {
    active = false;
    busy = "";
    render();
    engine();
  }
}
async function download() {
  if (busy === "download") {
    if (cancelling) return;
    cancelling = true;
    id("download").disabled = true;
    q("#download span").textContent = "Cancelling…";
    id("summary").textContent = "Stopping and cleaning up temporary files…";
    await api.cancel(downloadId);
    return;
  }
  if (!media || busy || id("download").disabled) return;
  downloadId++;
  id("dltrack").hidden = false;
  q("#dltrack div").style.width = "0%";
  id("download").classList.add("cancel");
  q("#download span").textContent = "Cancel download";
  id("summary").textContent = "Connecting…";
  let result;
  try {
    result = await run("download", () => api.download(request, prefs, downloadId), text => {
      if (cancelling) return;
      id("summary").textContent = text.replaceAll("\n"," · ");
      const match = text.match(/([\d.]+)%/);
      if (match) q("#dltrack div").style.width = match[1] + "%";
    });
  } finally {
    cancelling = false;
    id("dltrack").hidden = true;
    id("download").classList.remove("cancel");
  }
  if (!result.success) {
    id("summary").textContent = result.error;
    if (result.error !== "Download cancelled") notice("Download failed", result.error);
    return;
  }
  if (result.stopped) {
    id("summary").textContent = "Processing stopped. Downloaded media was kept.";
    await notice("Processing stopped", result.warning + "\n\nSaved to\n" + result.paths.join("\n"));
    return;
  }
  id("summary").textContent = result.warning ? "Completed with a processing warning" : "Download complete";
  await notice("Download complete", "Saved to\n" + result.paths.join("\n") + (result.warning ? "\n\n" + result.warning : ""));
  if (prefs.open_folder_after_download) await api.folder("open");
}

function engine() {
  const update = health?.update || {};
  const target = app.original && update.latest;
  const pending = health?.pending;
  const badge = q(".count");
  badge.hidden = !pending && !target && busy !== "engine";
  badge.textContent = pending ? "↻" : busy === "engine" ? "…" : "1";
  id("installed").textContent = "yt-dlp " + app.engine + " installed";
  id("install").hidden = !target || !!pending;
  id("restore").hidden = pending === "original" || !app.original || !(app.active || pending || app.notice);
  id("install").disabled = id("restore").disabled = Boolean(busy || checking);
  if (busy === "engine") return;
  id("engineState").textContent = pending ? "Restart required" : target ? "Update available" :
    checking || !health ? "Checking…" : update.status === "pass" ? "Up to date" : "Could not check for updates";
  id("nextversion").textContent = pending ? "Restart to use " + (pending === "original" ? "the original engine" : pending) + "." :
    [target ? "Stable release " + target : "", app.notice].filter(Boolean).join("\n");
  q("details .sub").textContent = ["Official stable releases from PyPI",
    "Installed JavaScript helper · " + (app.helper || "Unknown"), "Installed certificates · " + (app.certificates || "Unknown"),
    "Checksums and compatibility are verified before activation.", ...(health?.notices || [])].join("\n");
}
async function changeEngine(restore) {
  const target = restore ? "original" : health.update.latest;
  if (!await notice(restore ? "Restore original engine" : "Update download engine", restore ?
    "Use yt-dlp " + app.original + " after restarting?" :
    "Install yt-dlp " + target + ", its matching JavaScript helper and certificate bundle from PyPI? The app will verify and test them before activation.",
    restore ? "Restore" : "Install update")) return;
  id("engineState").textContent = "Preparing…";
  id("nextversion").textContent = "Keep the app open until this finishes.";
  try {
    await run("engine", () => api.engine(target), text => id("engineState").textContent = text);
    health.pending = target;
    engine();
  } catch(e) {
    notice("Engine change failed", e.message);
  }
}
function components() {
  for (const [i,row] of all(".component").entries()) {
    const name = Object.keys(optional)[i], data = app.components[name];
    const button = row.querySelector("button");
    button.disabled = busy !== name && (!!busy || (!data.available && !data.installed));
    button.textContent = busy === name ? "Cancel" : data.installed ? "Manage" : "Install";
    row.querySelector(".sub").textContent = data.status;
    button.onclick = () => component(name);
  }
}
async function component(name) {
  if (busy === name) return api.cancel();
  const data = app.components[name], key = optional[name], remove = data.installed;
  const row = all(".component")[Object.keys(optional).indexOf(name)];
  const label = row.querySelector(".label").textContent;
  id(name).checked = prefs[key];
  if (!remove && !data.available) return notice(label, "A verified component is unavailable in this build. Install a newer app release.");
  if (!await notice(label, remove ? data.status + ".\n\nRemove this component to reclaim disk space? This also disables the feature." :
    data.size + "\n\nInstall and enable this optional component from the project's GitHub Releases? Processing runs locally.",
    remove ? "Remove component" : "Install and enable")) return;
  showDialog(true);
  const completed = await run(name, () => api.component(name, remove), t => row.querySelector(".sub").textContent = t);
  if (completed) {
    prefs[key] = !remove;
    app.components = await api.components();
    render();
    checks();
  }
}
function revealLog() {
  const panel = id("panel");
  const smooth = matchMedia("(prefers-reduced-motion: no-preference)").matches;
  const transitions = [panel,id("log")].flatMap(el => el.getAnimations());
  Promise.all(transitions.map(t => t.finished)).then(() => {
    if (!panel.hidden) panel.scrollIntoView({block:"nearest", behavior:smooth ? "smooth" : "instant"});
  }, () => {}); // A second toggle interrupted the first.
}
function diagnostics(open, reveal) {
  id("panel").hidden = id("logactions").hidden = !open;
  id("diag").setAttribute("aria-expanded",open);
  q("#diag svg").style.transform = open ? "rotate(90deg)" : "";
  if (open && reveal) revealLog();
}
function showHealth(data) {
  health = data;
  engine();
  id("services").replaceChildren();
  for (const button of all(".provider")) {
    const name = button.querySelector("b").textContent;
    const provider = data.providers[name.toLowerCase()];
    button.dataset.state = provider.status;
    button.title = provider.summary + "\n" + provider.details;
    button.querySelector("small").textContent = provider.label;
    const row = document.createElement("div");
    row.className = "service";
    row.dataset.state = provider.status;
    for (const [css,text] of [["label",name],["state",provider.label],["sub",provider.details]]) {
      const field = document.createElement("div");
      field.className = css;
      field.style.whiteSpace = "pre-line";
      field.textContent = text;
      if (css === "label") {
        const icon = button.querySelector("svg").cloneNode(true);
        icon.setAttribute("aria-hidden", "true");
        field.prepend(icon);
      }
      row.append(field);
    }
    id("services").append(row);
  }
  id("health").textContent = checking ? "Checking…" : data.summary;
  id("health").style.color = data.issues ? "#925500" : "";
  const log = id("log"), top = log.scrollTop;
  log.textContent = data.log;
  log.scrollTop = top;
  if (!dismissed && data.issues) diagnostics(true, false);
}
async function checks() {
  if (checking) return;
  checking = true;
  dismissed = false;
  id("last").textContent = "Checking…";
  id("retry").disabled = id("checknow").disabled = true;
  engine();
  async function poll() {
    const data = await api.health();
    if (checking) {
      showHealth(data);
      setTimeout(() => { if (checking) poll(); }, 600);
    }
  }
  try {
    const pending = api.check();
    poll();
    await pending;
    id("last").textContent = "Checked at " + new Date().toLocaleTimeString([], {hour:"2-digit", minute:"2-digit"});
  } finally {
    checking = false;
    id("retry").disabled = id("checknow").disabled = false;
    showHealth(await api.health());
  }
}
function resizeLog(value) {
  const height = Math.round(Math.max(80,Math.min(600,value)));
  id("log").style.height = height + "px";
  id("expand").textContent = height > 180 ? "Reduce" : "Expand";
}
function rememberHeight() {
  const height = parseInt(id("log").style.height);
  if (height !== prefs.diagnostics_height) {
    prefs.diagnostics_height = height;
    resizeLog(height);
    save();
  }
}
function copy(text) {
  const input = document.createElement("textarea");
  const parent = q("dialog[open]") || document.body;
  parent.append(input);
  input.value = text;
  input.select();
  const ok = document.execCommand("copy");
  input.remove();
  return ok;
}
window.addEventListener("pywebviewready", async () => {
  api = window.pywebview.api;
  app = await api.initial();
  prefs = app.settings;
  q(".version").textContent = "v" + app.version;
  id("version").textContent = "Version " + app.version;
  id("media").oninput = () => edit();
  id("media").onkeydown = event => { if (event.key === "Enter") edit(true); };
  click("check", () => edit(true));
  for (const key of ["clear","paste","sample"]) click(key, async () => {
    const text = key === "clear" ? "" : key === "sample" ? app.example : await api.paste();
    if (key === "paste" && !text.trim()) return notice("Paste link", "Copy a media link first.");
    id("media").value = text.trim();
    id("media").focus();
    edit(true);
  });
  for (const key of ["audio","video"]) click(key, () => {
    prefs.audio_only = key === "audio";
    render();
    save();
  });
  id("format").onchange = e => {
    prefs[prefs.audio_only ? "audio_format" : "selected_resolution"] = e.target.value;
    output();
    save();
  };
  for (const key of flags) id(key).onchange = e => {
    prefs[key] = e.target.checked;
    output();
    save();
  };
  for (const [name,key] of Object.entries(optional)) id(name).onchange = e => {
    if (e.target.checked && !app.components[name].installed) return component(name);
    prefs[key] = e.target.checked;
    output();
    save();
  };
  click("more", () => {
    id("extras").hidden = !id("extras").hidden;
    id("more").setAttribute("aria-expanded", !id("extras").hidden);
    q("#more svg").classList.toggle("turn", !id("extras").hidden);
  });
  for (const key of ["browse","reset","open"]) click(key, async () => {
    prefs.output_directory = await api.folder(key);
    id("folder").title = id("folder").value = prefs.output_directory;
    checkStorage();
  });
  click("recheck", checkStorage);
  for (const key of ["author","project","issues","support"]) click(key, async () => {
    const link = await api.external(key);
    if (link) notice("Could not open browser", (copy(link) ? "Link copied.\n" : "") + link);
  });
  click("download", download);
  click("updates", () => showDialog(true));
  click("about", () => showDialog(false));
  for (const button of all(".provider")) button.onclick = () => showDialog(false);
  for (const key of ["close","done"]) click(key, () => id("overlay").close());
  click("install", () => changeEngine(false));
  click("restore", () => changeEngine(true));
  click("retry", checks);
  click("checknow", checks);
  click("diag", () => {
    dismissed = !id("panel").hidden;
    diagnostics(!dismissed,true);
  });
  resizeLog(prefs.diagnostics_height);
  click("expand", () => {
    id("log").classList.add("expanding");
    resizeLog(id("expand").textContent === "Expand" ? Math.min(430,innerHeight * .56) : 151);
    rememberHeight();
    revealLog();
  });
  const grip = id("grip");
  grip.onpointerdown = e => {
    id("log").classList.remove("expanding");
    grip.setPointerCapture(e.pointerId);
    const start = e.clientY, height = id("log").offsetHeight;
    grip.onpointermove = move => resizeLog(height + move.clientY - start);
  };
  grip.onlostpointercapture = () => { grip.onpointermove = null; rememberHeight(); };
  id("log").addEventListener("pointerdown", () => {
    id("log").classList.remove("expanding");
    window.addEventListener("pointerup", rememberHeight, {once:true});
  });
  click("copy", () => {
    const label = q("#copy").lastChild;
    label.textContent = copy(health.summary + "\n" + health.log) ? "Copied" : "Copy failed";
    setTimeout(() => label.textContent = "Copy",1400);
    id("copy").focus({preventScroll:true});
  });
  render();
  q(".workspace").inert = false;
  checks();
  id("media").focus();
});
window.addEventListener("wheel", e => {
  if (e.ctrlKey || e.deltaX || !e.deltaY) return;
  const area = e.target.closest(".log,.modalmain") || (q("dialog[open]") ? null : document.scrollingElement);
  e.preventDefault();
  if (area) area.scrollTop += Math.sign(e.deltaY) * Math.min(32, Math.abs(e.deltaY) * (e.deltaMode ? 16 : 1));
}, {passive:false});
for (const event of ["dragover","drop"]) window.addEventListener(event, e => e.preventDefault());
