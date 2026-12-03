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
  CRITICAL: "red", WARNING: "amber", RECOVERY: "blue", Yes: "green",
};
const badge = (state) => make("span", state || "Unavailable", "badge " + (colors[state] || ""));
const time = (stamp) => stamp ? new Date(stamp).toLocaleString() : "—";
const title = (value) => value.replaceAll("_", " ").replace(/^./, (char) => char.toUpperCase());
let data;
let editing;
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
    if (vm.states.GPU) graphics.append(make("small", vm.states.GPU, "meta"));
    const actions = make("td");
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
    row.append(identity, availability, health,
      metric(vm.cpu, "%", vm.temperature == null ? null : `${vm.temperature.toFixed(1)}°C`),
      metric(vm.ram_available == null ? null : 100 - vm.ram_available, "%"),
      network, graphics, make("td", time(vm.last_seen)), actions);
    return row;
  }));
  get("server-empty").hidden = rows.length > 0;
  get("server-empty").textContent = data.servers.length ? "No servers match this filter." : "No server observations are available.";
}

function paintIncidents() {
  get("incident-rows").replaceChildren(...data.incidents.map((item) => {
    const row = make("article", undefined, "incident");
    const content = make("div");
    content.append(make("strong", item.server + " · " + title(item.event)));
    const details = [item.domain, item.resource, item.rule, item.detail].filter(Boolean);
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
