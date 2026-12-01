"use strict";

const $ = id => document.getElementById(id);
const integer = new Intl.NumberFormat();
const bytes = value => {
  const units = ["B", "KiB", "MiB", "GiB", "TiB", "PiB"];
  const power = value > 0 ? Math.min(units.length - 1, Math.floor(Math.log2(value) / 10)) : 0;
  return new Intl.NumberFormat(undefined, {maximumFractionDigits: power ? 2 : 0}).format(value / 1024 ** power) + " " + units[power];
};
const share = (value, total) => (total ? 100 * value / total : 0).toLocaleString(undefined, {maximumFractionDigits: 1}) + "%";
const make = (tag, text, cls) => {
  const el = document.createElement(tag);
  if (text !== undefined) el.textContent = text;
  if (cls) el.className = cls;
  return el;
};

let data, selected, offset = 0, revision = 0, pollTimer;
let lastFolder = "", lastWarnings = "", lastCrumbs = "";
const folderId = () => /^#\d+$/.test(location.hash) ? Number(location.hash.slice(1)) : 1;

// Squarify largest-first strips against the short edge of the remaining rectangle.
function rectangles(items, width, height) {
  const sum = items.reduce((s, entry) => s + entry.size, 0);
  const areas = items.map(entry => entry.size / sum * width * height);
  const result = [];
  let x = 0, y = 0, i = 0;
  while (i < items.length && width > 0 && height > 0) {
    const start = i, vertical = width >= height, edge = vertical ? height : width;
    let area = areas[i++], worst = Infinity;
    const score = (total, last) => Math.max(edge ** 2 * areas[start] / total ** 2, total ** 2 / (edge ** 2 * last));
    worst = score(area, area);
    while (i < items.length) {
      const next = area + areas[i], nextScore = score(next, areas[i]);
      if (nextScore > worst) break;
      area = next; worst = nextScore; i++;
    }
    const thickness = i === items.length ? (vertical ? width : height) : area / edge;
    let along = 0;
    for (let j = start; j < i; j++) {
      const length = j === i - 1 ? edge - along : areas[j] / thickness;
      result.push(vertical ? [x, y + along, thickness, length] : [x + along, y, length, thickness]);
      along += length;
    }
    if (vertical) { x += thickness; width -= thickness; }
    else { y += thickness; height -= thickness; }
  }
  return result;
}

function showDetail(entry) {
  selected = entry?.id;
  $("detail").textContent = entry
    ? [entry.name, integer.format(entry.size) + " bytes", entry.shared ? "Hard link counted at another name" : entry.issue || ""].filter(Boolean).join(" · ")
    : "";
  for (const row of $("rows").children) {
    const active = row.dataset.id === String(selected);
    row.classList.toggle("selected", active);
    const size = Number(row.dataset.size);
    row.children[1].textContent = active ? integer.format(size) + " B" : bytes(size);
  }
}

function choose(entry) {
  if (entry.kind === "folder") {
    location.hash = String(entry.id);
  } else if (entry.kind === "other") {
    const firstOther = () => {
      const item = $("rows").children[19]?.querySelector("button");
      if (item) { item.focus(); item.scrollIntoView({block: "center"}); }
    };
    if (offset !== 0) { offset = 0; update().then(firstOther); }
    else firstOther();
  } else {
    showDetail(entry);
  }
}

function drawMap() {
  if (!data) return;
  const folder = data.folder;
  const items = folder.top.filter(entry => entry.size > 0);
  if (folder.count > 19 && folder.other > 0) {
    items.push({id: "other", name: "Other (" + integer.format(folder.count - 19) + ")",
                kind: "other", size: folder.other});
  }
  items.sort((a, b) => b.size - a.size);
  const board = $("tiles"), width = board.clientWidth, height = board.clientHeight;
  const boxes = rectangles(items, width, height);
  const old = new Map(Array.from(board.children, el => [el.dataset.key, el]));
  items.forEach((entry, i) => {
    const box = boxes[i];
    if (!box) return;
    const key = folder.id + "/" + entry.id;
    let el = old.get(key);
    if (el) old.delete(key);
    else {
      el = make("button"); el.type = "button"; el.dataset.key = key;
      const label = make("span", undefined, "tile-text");
      label.append(make("span", "", "tile-name"), make("span", "", "tile-size"));
      el.append(label); board.append(el);
    }
    const [x, y, w, h] = box;
    const gap = Math.min(3, w * .1, h * .1);
    const density = w < 45 || h < 20 ? "tiny" : w < 100 || h < 54 ? "compact" : w > 180 && h > 100 ? "major" : "";
    el.className = ["tile", entry.kind, density].join(" ");
    el.style.left = x + gap / 2 + "px"; el.style.top = y + gap / 2 + "px";
    el.style.width = (w - gap) + "px"; el.style.height = (h - gap) + "px";
    el.style.setProperty("--tone", (100 - i % 5 * 6) + "%");
    el.firstChild.firstChild.textContent = entry.name;
    el.firstChild.lastChild.textContent = bytes(entry.size);
    el.title = [entry.name, entry.kind, bytes(entry.size), share(entry.size, folder.size)].join(" · ");
    el.setAttribute("aria-label", el.title);
    el.onclick = () => choose(entry);
  });
  old.forEach(el => el.remove());
  $("empty").hidden = Boolean(items.length);
}

function drawFolder() {
  const {folder, scan} = data;
  const crumbsKey = JSON.stringify(folder.crumbs);
  if (crumbsKey !== lastCrumbs) {
    lastCrumbs = crumbsKey;
    const trail = folder.crumbs.map((entry, i) => {
      const text = i === 0 && scan.home ? "Home" : entry.name;
      if (i === folder.crumbs.length - 1) return make("span", text);
      const a = make("a", text); a.href = "#" + entry.id; return a;
    });
    $("crumbs").replaceChildren(...trail.flatMap((el, i) => i ? [make("span", "/"), el] : [el]));
    $("folder-name").textContent = folder.id === 1 && scan.home ? "Home directory" : folder.name;
    const path = folder.crumbs.slice(1).map(part => part.name);
    $("folder-path").textContent = path.length ? scan.root.replace(/\/$/, "") + "/" + path.join("/") : scan.root;
    document.title = $("folder-name").textContent + " · Disk Atlas";
  }
  $("total").textContent = bytes(folder.size) + " allocated";
  $("count").textContent = integer.format(folder.count) + (folder.count === 1 ? " entry" : " entries");
  $("own").textContent = "Directory metadata · " + bytes(folder.own);
  const focus = document.activeElement.closest("#rows button")?.dataset.id;
  const rows = folder.rows.map(entry => {
    const row = make("tr"), name = make("td"), button = make("button", undefined, "item");
    row.dataset.id = button.dataset.id = String(entry.id);
    row.dataset.size = entry.size;
    const icon = make("span", undefined, "icon " + entry.kind); icon.setAttribute("aria-hidden", "true");
    button.append(icon, make("span", entry.name, "item-name"));
    button.setAttribute("aria-label", (entry.kind === "folder" ? "Open folder " : "Inspect " + entry.kind + " ") + entry.name);
    button.onclick = () => choose(entry);
    name.append(button);
    row.append(name, make("td", bytes(entry.size)), make("td", share(entry.size, folder.size), "share"));
    return row;
  });
  $("rows").replaceChildren(...rows);
  if (focus) $("rows").querySelector('[data-id="' + focus + '"] button')?.focus({preventScroll: true});
  if (selected) showDetail([...folder.rows, ...folder.top].find(entry => entry.id === selected));
  offset = folder.offset;
  $("pages").hidden = folder.count <= 50;
  $("prev").disabled = !offset; $("next").disabled = offset + 50 >= folder.count;
  $("range").textContent = (offset + 1) + "–" + Math.min(offset + 50, folder.count) + " of " + integer.format(folder.count);
  drawMap();
}

function drawStatus() {
  const {scan, issues, examples, folder} = data;
  const trail = scan.active ? scan.trail || [] : [];
  const position = $("scan-position");
  position.hidden = trail.length === 0;
  let activeTile;
  if (trail.length) {
    const path = [scan.root.replace(/\/$/, ""), ...trail.slice(1).map(part => part.name)].join("/") || "/";
    position.textContent = "Checking " + path;
    position.title = path;
    const level = trail.findIndex(part => part.id === folder.id);
    if (level >= 0 && level + 1 < trail.length) {
      const child = trail[level + 1].id;
      activeTile = folder.id + "/" + (folder.top.some(item => item.id === child) ? child : "other");
    }
  }
  for (const tile of $("tiles").children) {
    tile.toggleAttribute("data-scanning", tile.dataset.key === activeTile);
  }
  $("empty").textContent = folder.issue ? "This folder could not be fully measured." :
    scan.active ? "Measuring allocated space…" : folder.count ? "These entries occupy no allocated blocks." : "This folder is empty.";
  const status = scan.error ? "Scan failed" : scan.active ? "Scanning · " + integer.format(scan.folders) + " folders" :
    scan.pending ? "Refresh queued" : issues ? "Partial coverage" : "Up to date";
  if ($("status").textContent !== status) $("status").textContent = status;
  $("status").dataset.state = scan.active || issues || scan.error ? "active" : "ready";
  $("refresh").disabled = scan.pending === 1 || scan.pending === folder.id;
  $("refresh").textContent = $("refresh").disabled ? "Refresh queued" : "↻  Refresh folder";
  $("cadence").textContent = scan.interval ? "Automatic scan · every " + (scan.interval % 60 === 0 ? scan.interval / 60 + " min" : scan.interval + " s") : "Manual refresh only";
  $("stamp").textContent = scan.last_full ? "Last full pass · " + new Date(scan.last_full * 1000).toLocaleTimeString() : "First full pass pending";
  $("error").hidden = !scan.error && !folder.issue;
  $("error").textContent = scan.error || (folder.issue ? "Folder scan incomplete · " + folder.issue : "");
  const warnings = JSON.stringify([issues, examples]);
  if (warnings !== lastWarnings) {
    lastWarnings = warnings;
    $("issues").hidden = !issues;
    $("issue-summary").textContent = integer.format(issues) + " inaccessible or changed " + (issues === 1 ? "path" : "paths") + " · totals may be incomplete";
    $("issue-list").replaceChildren(...examples.map(e => make("li", e.path + " — " + e.issue)));
    if (issues > examples.length) $("issue-list").append(make("li", "Showing the first " + examples.length + " paths."));
  }
}

async function update() {
  clearTimeout(pollTimer);
  const token = ++revision, id = folderId();
  try {
    const res = await fetch("/api/view?id=" + id + "&offset=" + offset);
    if (token !== revision) return;
    if (res.status === 404 && id !== 1) { location.replace("#1"); return; }
    if (!res.ok) throw Error("Unable to read the disk index.");
    const result = await res.json();
    if (token !== revision) return;
    data = result;
    const snapshot = JSON.stringify(result.folder);
    if (snapshot !== lastFolder) { lastFolder = snapshot; drawFolder(); }
    drawStatus();
  } catch (err) {
    if (token !== revision) return;
    $("error").textContent = "Connection interrupted · " + err.message; $("error").hidden = false;
    $("status").textContent = "Disconnected"; $("refresh").disabled = true;
  } finally {
    if (token === revision) pollTimer = setTimeout(update, data?.scan.active || data?.scan.pending ? 500 : 4000);
  }
}

$("refresh").onclick = async () => {
  $("refresh").disabled = true;
  try {
    const res = await fetch("/api/refresh?id=" + folderId(), {method: "POST", headers: {"X-Disk-Atlas": "refresh"}});
    if (!res.ok) throw Error("Refresh request failed.");
    await update();
  } catch (err) {
    $("error").textContent = err.message; $("error").hidden = false; $("refresh").disabled = false;
  }
};
$("prev").onclick = () => { offset = Math.max(0, offset - 50); update(); };
$("next").onclick = () => { offset += 50; update(); };
window.addEventListener("hashchange", () => { offset = 0; showDetail(null); update(); window.scrollTo(0, 0); });
new ResizeObserver(drawMap).observe($("map"));
update();
