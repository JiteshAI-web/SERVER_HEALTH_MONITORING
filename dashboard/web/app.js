"use strict";

const get = (id) => document.getElementById(id);
const make = (tag, text, className) => {
  const node = document.createElement(tag);
  if (text !== undefined) node.textContent = text;
  if (className) node.className = className;
  return node;
};
const colors = {
  Online: "green", Unreachable: "red", Stale: "amber", HEALTHY: "green",
  OK: "green", "Power available": "green", CRITICAL: "red", WARNING: "amber", RECOVERY: "blue", Yes: "green",
};
const badge = (state) => make("span", state || "Unavailable", "badge " + (colors[state] || ""));
const time = (stamp) => stamp ? new Date(stamp).toLocaleString() : "—";
const title = (value) => value.replaceAll("_", " ").replace(/^./, (char) => char.toUpperCase());
let data;
let editing;
let inspecting;
let busy = false;

function paintSummary() {
  const counts = [
    ["Total servers", data.servers.length, ""],
    ["Online", data.servers.filter((vm) => vm.availability === "Online").length, "online"],
    ["Critical", data.servers.filter((vm) => vm.health === "CRITICAL").length, "bad"],
    ["Stale / awaiting agent", data.servers.filter((vm) => ["Stale", "Awaiting agent"].includes(vm.availability)).length, "stale"],
  ];
  get("summary").replaceChildren(...counts.map(([label, amount, style]) => {
    const card = make("div", undefined, "card " + style);
    card.append(make("span", label, "label"), make("strong", String(amount)));
    return card;
  }));
}

function metric(value, unit, detail) {
  const cell = make("td", value === null || value === undefined ? "—" : `${value.toFixed(1)}${unit}`);
  if (detail !== null && detail !== undefined) cell.append(make("small", detail, "meta"));
  return cell;
}

function paintServers() {
  const needle = get("search").value.trim().toLowerCase();
  const status = get("filter").value;
  const rows = data.servers.filter((vm) => (!status || status === vm.availability)
    && [vm.name, vm.reported_name, vm.group, vm.id].some((field) => field.toLowerCase().includes(needle)));
  const body = get("server-rows");
  body.replaceChildren(...rows.map((vm) => {
    const row = make("tr");
    const identity = make("td");
    identity.append(make("strong", vm.name), make("small", vm.group, "meta"));
    if (vm.name !== vm.reported_name) identity.append(make("small", `Reported as ${vm.reported_name}`, "meta"));
    identity.title = vm.id;
    const availability = make("td"); availability.append(badge(vm.availability));
    const health = make("td"); health.append(badge(vm.health));
    const network = make("td"); network.append(badge(vm.network));
    const graphics = make("td"); graphics.append(badge(vm.gpu));
    if (vm.gpu === "Yes") {
      const gpuHealth = vm.states.GPU;
      const label = gpuHealth === "HEALTHY" ? "OK" : ["WARNING", "CRITICAL", "RECOVERY"].includes(gpuHealth)
        ? gpuHealth : "Sensors unavailable";
      graphics.append(make("small", label, "meta"));
    } else if (vm.gpu === "No") {
      graphics.append(make("small", "No GPU exposed to this VM", "meta"));
    }
    const smps = make("td"); smps.append(badge(vm.smps));
    if (vm.smps === "Power available") smps.append(make("small", "Server online · sensor unavailable", "meta"));
    const actions = make("td", undefined, "row-actions");
    const view = make("button", "Readings");
    view.type = "button";
    view.setAttribute("aria-label", `Readings for ${vm.name}`);
    view.addEventListener("click", () => {
      inspecting = vm.id;
      paintReadings();
      get("readings").showModal();
    });
    actions.append(view);
    if (data.can_edit) {
      const rename = make("button", "Rename");
      rename.type = "button";
      rename.setAttribute("aria-label", `Rename ${vm.name}`);
      rename.addEventListener("click", () => {
        editing = vm.id;
        get("rename-id").textContent = vm.reported_name + " · " + vm.id;
        get("name").value = vm.name;
        get("rename-error").hidden = true;
        get("rename").showModal();
      });
      actions.append(rename);
    }
    const disk = vm.storage?.busiest;
    const storage = disk ? metric(disk.used_pct, "%", `${disk.mount} · ${disk.media}`)
      : make("td", "Unavailable");
    if (!disk && vm.storage?.reason) storage.title = vm.storage.reason;
    row.append(identity, availability, health,
      metric(vm.cpu, "%", vm.temperature == null ? null : `${vm.temperature.toFixed(1)}°C`),
      metric(vm.ram_available == null ? null : 100 - vm.ram_available, "%"),
      storage, network, graphics, smps, make("td", time(vm.last_seen)), actions);
    return row;
  }));
  get("server-empty").hidden = rows.length > 0;
  get("server-empty").textContent = data.servers.length ? "No servers match this filter." : "No server observations are available.";
}

const units = {
  utilization_pct: "%", temperature_c: "°C", memory_available_pct: "%",
  memory_available_bytes: " B", memory_total_bytes: " B", swap_used_pct: "%",
  gpu_temperature_c: "°C", gpu_utilization_pct: "%", vram_used_pct: "%",
  used_pct: "%", psu_temperature_c: "°C", psu_power_w: " W", latency_ms: " ms",
  link_speed_mbps: " Mbps", link_utilization_pct: "%",
};

function gib(value) {
  return value == null ? "Unavailable" : (value / 1073741824).toFixed(1) + " GiB";
}

function storageCard(storage) {
  const card = make("section", undefined, "reading-card");
  card.append(make("strong", "Mounted storage"));
  if (storage?.sampled_at) card.append(make("small", time(storage.sampled_at), "meta"));
  if (!storage?.mounts.length) {
    card.append(make("p", storage?.reason || "No filesystem data received.", "meta"));
    return card;
  }
  for (const disk of storage.mounts) {
    const list = make("dl");
    list.append(make("dt", `${disk.mount} · ${disk.media}`),
      make("dd", disk.used_pct == null ? (disk.reason || "Unavailable")
        : `${disk.used_pct.toFixed(1)}% used · ${gib(disk.used_bytes)} used / ${gib(disk.total_bytes)} total · ${gib(disk.available_bytes)} available`),
      make("dt", disk.filesystem), make("dd", disk.source));
    card.append(list);
  }
  return card;
}

function paintReadings() {
  const vm = data?.servers.find((server) => server.id === inspecting);
  if (!vm) return;
  get("readings-title").textContent = vm.name + " · Readings";
  get("reading-cards").replaceChildren(storageCard(vm.storage), ...vm.details.map((item) => {
    const card = make("section", undefined, "reading-card");
    const header = make("div", undefined, "reading-header");
    header.append(make("strong", [({PSU: "SMPS", FS: "Filesystem"}[item.domain] || item.domain), item.resource].filter(Boolean).join(" · ")), badge(item.state));
    card.append(header, make("small", time(item.at), "meta"));
    if (item.reason) card.append(make("p", item.reason, "meta"));
    const list = make("dl");
    for (const [key, value] of Object.entries(item.metrics)) {
      if (key === "telemetry") continue;
      list.append(make("dt", title(key)), make("dd", value == null
        ? "Unavailable" + (item.unavailable[key] ? " · " + item.unavailable[key] : "")
        : value.toLocaleString(undefined, {maximumFractionDigits: 2}) + (units[key] || "")));
    }
    const net = item.network;
    if (net?.addresses?.length) list.append(make("dt", "Address"), make("dd", net.addresses.map((row) => row.address).join(", ")));
    if (net?.routes?.length) list.append(make("dt", "Gateway"), make("dd", net.routes.map((row) => row.gateway).join(", ")));
    if (net?.probe) list.append(make("dt", "Probe result"), make("dd", net.probe));
    if (net?.internet_probes) {
      const reachable = net.internet_probes.filter((probe) => probe.reachable === 1).length;
      list.append(make("dt", "Internet probes"), make("dd", `${reachable} of ${net.internet_probes.length} reached`));
    }
    if (list.childElementCount) card.append(list);
    return card;
  }));
  if (!vm.details.length) get("reading-cards").append(make("p", "No readings have been received.", "empty"));
}

function paintIncidents() {
  get("incident-rows").replaceChildren(...data.incidents.map((item) => {
    const row = make("article", undefined, "incident");
    const content = make("div");
    content.append(make("strong", item.server + " · " + title(item.event)));
    const details = [({PSU: "SMPS", FS: "Filesystem"}[item.domain] || item.domain), item.resource, item.rule, item.detail].filter(Boolean);
    if (details.length) content.append(make("p", details.join(" · ")));
    row.append(badge(item.severity), content, make("time", time(item.at), "meta"));
    return row;
  }));
  get("incident-empty").hidden = data.incidents.length > 0;
  get("incident-empty").textContent = "No recent warning, critical, or data-unavailable events.";
}

async function refresh() {
  if (busy) return;
  busy = true;
  try {
    const response = await fetch("/api/fleet");
    if (!response.ok) throw new Error("Fleet data is unavailable.");
    data = await response.json();
    paintSummary(); paintServers(); paintIncidents();
    if (get("readings").open) paintReadings();
    get("updated").textContent = "Updated " + time(data.as_of);
    get("connection").textContent = "Live · refreshes every 5s";
    get("signal").classList.add("live");
    get("error").hidden = true;
  } catch (error) {
    get("error").textContent = data ? "Refresh failed. The dashboard is showing the last successful snapshot."
      : "The fleet database is unavailable. Check the dashboard service and PostgreSQL connection.";
    get("error").hidden = false;
    get("connection").textContent = "Connection unavailable";
    get("signal").classList.remove("live");
  } finally {
    busy = false;
  }
}

get("close-readings").addEventListener("click", () => get("readings").close());
get("refresh").addEventListener("click", refresh);
get("search").addEventListener("input", () => { if (data) paintServers(); });
get("filter").addEventListener("change", () => { if (data) paintServers(); });
get("cancel").addEventListener("click", () => get("rename").close());
get("rename-form").addEventListener("submit", async (event) => {
  event.preventDefault();
  const button = event.submitter;
  if (button) button.disabled = true;
  try {
    const response = await fetch("/api/rename", {
      method: "POST", headers: {"Content-Type": "application/json"},
      body: JSON.stringify({id: editing, name: get("name").value}),
    });
    const result = await response.json();
    if (!response.ok) throw new Error(result.error);
    get("rename").close();
    await refresh();
  } catch (error) {
    get("rename-error").textContent = error.message;
    get("rename-error").hidden = false;
  } finally {
    if (button) button.disabled = false;
  }
});
refresh();
setInterval(refresh, 5000);
