/* Power state comes from the local runtime, independently of training progress. */
class LabControls {
  constructor(inventory, rows) {
    this.inventory = inventory;
    this.rows = rows;
    this.links = new Map();
    this.transitions = new Map();
    this.status = document.getElementById("lab-power-status");
    this.refreshButton = document.getElementById("lab-refresh");
    this.refreshButton.addEventListener("click", () => this.refresh());
    this.picker = document.getElementById("lab-picker");
    this.options = document.getElementById("lab-options");
    this.link = document.getElementById("lab-link");
    this.options.addEventListener("change", () => {
      const count = this.options.querySelectorAll(":checked").length;
      this.link.disabled = !count || count > 16;
    });
    document.getElementById("lab-cancel").addEventListener("click", () => this.picker.close());
    this.picker.addEventListener("close", () => this.schedulePoll());
    this.picker.querySelector("form").addEventListener("submit", event => {
      event.preventDefault();
      const ids = Array.from(this.options.querySelectorAll(":checked"), input => input.value);
      this.picker.close();
      this.request("link", this.selection, ids);
    });
  }

  get mutating() {
    return !!this.pending && !["status", "options"].includes(this.pending.action);
  }

  bind(row, id) {
    for (const button of row.querySelectorAll("[data-lab]")) {
      button.addEventListener("click", () => {
        const item = this.inventory.entries.get(id);
        const action = button.dataset.lab;
        if (action === "map") return this.inventory.showLab(id);
        this.request(action, item, action === "options" ? null : this.links.get(id)?.ids);
      });
    }
  }

  reset() {
    clearTimeout(this.timer);
    clearTimeout(this.poll);
    this.pending = this.revision = null;
    this.transitions.clear();
    this.links.clear();
    this.inventory.onLabStatus(this.links);
    this.enabled = null;
    this.status.textContent = "";
    this.picker.close();
    this.options.replaceChildren();
  }

  snapshot() {
    if (this.context !== this.inventory.contextId || !this.rows.size) {
      this.reset();
      this.context = this.inventory.contextId;
    }
    if (!this.rows.size) return;
    const revision = JSON.stringify(Array.from(this.rows.keys(), id => [id, this.inventory.entries.get(id).updated_at]));
    if (this.revision === revision) return;
    this.revision = revision;
    if (this.links.size) this.inventory.onLabStatus(new Map());
    if (this.picker.open) this.picker.close();
    this.refresh();
  }

  setState(blocked) {
    if (!this.inventory.connected && this.context) {
      this.reset();
      this.context = null;
    }
    this.refreshButton.disabled = blocked || !!this.pending;
    for (const [id, row] of this.rows) {
      for (const button of row.querySelectorAll("[data-lab]")) {
        button.disabled = blocked || !!this.pending || this.transitions.has(id);
      }
    }
  }

  refresh(quiet = false) {
    if (["proving-ground", "network"].includes(this.inventory.view) && this.rows.size && !this.pending) {
      this.request("status", null, null, quiet);
    }
  }

  schedulePoll() {
    clearTimeout(this.poll);
    if (this.transitions.size && !this.pending && !this.picker.open) {
      this.poll = setTimeout(() => this.refresh(), 2500);
    }
  }

  request(action, item, ids, quiet = false) {
    const inv = this.inventory;
    if (!inv.connected || this.pending || !inv.contextId) return;
    if (action !== "status" && (!inv.canWrite() || inv.editing || !item)) return;
    clearTimeout(this.poll);
    const request = { type: "lab." + action, request_id: inv.requestId(), context_id: inv.contextId };
    if (item) {
      request.entry_id = item.id;
      request.expected_updated_at = item.updated_at;
      if (ids) request.ids = ids;
    }
    this.pending = { action, item, request, revision: this.revision };
    const messages = {
      options: "Looking for local machines…", start: "Starting lab…", stop: "Stopping lab…",
      link: "Linking machines…", unlink: "Removing link…", status: "Checking local status…",
    };
    if (!quiet && (!this.transitions.size || action !== "status")) this.status.textContent = messages[action];
    inv.onPendingChange();
    if (!inv.send(request)) return this.fail("Could not reach the console. Reconnect and refresh status.");
    this.timer = setTimeout(() => this.fail("No response. Refresh status before retrying."), 65000);
  }

  fail(detail) {
    clearTimeout(this.timer);
    const { item, action } = this.pending;
    if (action === "status") {
      this.enabled = null;
      this.transitions.clear();
    }
    if (action === "start" || action === "stop") {
      const link = this.links.get(item.id);
      if (link) link.state = "unavailable";
    }
    this.pending = null;
    this.schedulePoll();
    this.status.textContent = detail;
    this.render();
    this.inventory.onPendingChange();
  }

  handleEvent(type, payload) {
    const pending = this.pending;
    if (!pending || pending.request.request_id !== payload.request_id ||
        payload.context_id !== this.inventory.contextId) return;
    if (type === "lab.error") return this.fail(payload.detail);
    clearTimeout(this.timer);
    this.pending = null;
    this.inventory.onPendingChange();
    const { item, action } = pending;
    if (type === "lab.done") {
      if (action === "start" || action === "stop") {
        this.transitions.set(item.id, { state: action === "start" ? "running" : "stopped", attempts: 0 });
        this.status.textContent = action === "start" ? "Start requested…" : "Shutdown requested…";
      }
      this.refresh();
    } else if (pending.revision !== this.revision) {
      this.refresh();
    } else if (type === "lab.options") {
      this.status.textContent = "";
      if (this.inventory.view === "proving-ground") this.choose(item, payload);
      this.schedulePoll();
    } else if (type === "lab.status") {
      this.enabled = payload.enabled;
      this.links = new Map(payload.links.map(link => [link.entry_id, link]));
      this.render();
      this.status.textContent = this.enabled ? "" : "Local controls require EXECUTION_ENABLED on the Kerkov server.";
      for (const [id, target] of this.transitions) {
        const state = this.links.get(id)?.state;
        if (state && state !== target.state && state !== "unavailable" && ++target.attempts <= 8) {
          this.status.textContent = target.state === "running" ? "Waiting for startup…" : "Waiting for shutdown…";
        } else {
          this.transitions.delete(id);
          if (state && state !== target.state) this.status.textContent = "State change unconfirmed. Check the machine and refresh status.";
        }
      }
      this.inventory.onPendingChange();
      this.schedulePoll();
    }
  }

  render() {
    this.inventory.onLabStatus(this.enabled ? this.links : new Map());
    for (const [id, row] of this.rows) {
      const item = this.inventory.entries.get(id).entry;
      const link = this.links.get(id);
      const panel = row.querySelector(".lab-power");
      panel.hidden = !this.enabled;
      panel.setAttribute("aria-label", "Local controls for " + (item.name || item.value));
      const button = action => panel.querySelector('[data-lab="' + action + '"]');
      button("options").textContent = item.tags.includes("vulhub") ? "Link Docker" : "Link VirtualBox";
      button("options").hidden = !!link;
      button("unlink").hidden = !link;
      button("start").hidden = !["stopped", "mixed"].includes(link?.state);
      button("stop").hidden = !["running", "mixed"].includes(link?.state);
      button("map").hidden = button("stop").hidden || item.kind === "repository";
      const state = panel.querySelector(".lab-state");
      state.hidden = !link;
      if (link) {
        const labels = { running: "Running", stopped: "Stopped", mixed: "Partly running", busy: "Busy", unavailable: "Unavailable" };
        state.dataset.state = link.state;
        state.querySelector(".lab-state-label").textContent = labels[link.state];
        state.querySelector(".lab-machine-names").textContent = link.detail || link.names.join(", ");
      }
    }
  }

  choose(item, { provider, machines }) {
    const docker = provider === "docker";
    if (!machines.length) {
      this.status.textContent = docker ? "No local containers found. Create the containers in Docker first."
        : "No registered VMs found. Import the VM in VirtualBox first.";
      return;
    }
    this.selection = item;
    document.getElementById("lab-picker-title").textContent = docker ? "Link Docker containers" : "Link a VirtualBox VM";
    const label = item.entry.name || item.entry.value;
    document.getElementById("lab-picker-help").textContent = (docker ? "Select up to 16 local containers" : "Select a registered VM")
      + " for " + label + ". Start and Stop will control your selection on the Kerkov server.";
    this.options.replaceChildren(...machines.map(machine => {
      const option = document.createElement("label");
      const input = document.createElement("input");
      input.type = docker ? "checkbox" : "radio";
      input.name = "machine";
      input.value = machine.id;
      input.disabled = !["stopped", "running"].includes(machine.state);
      const name = document.createElement("span");
      name.textContent = machine.name;
      const detail = document.createElement("small");
      detail.textContent = machine.id.slice(0, 12) + " · " + machine.state;
      name.append(detail);
      option.append(input, name);
      return option;
    }));
    this.link.disabled = true;
    this.picker.showModal();
  }
}
