/* Only managed inventory entries receive runtime controls. */
class LabControls {
  constructor(inventory, rows) {
    this.inventory = inventory;
    this.rows = rows;
    this.links = new Map();
    this.operation = document.getElementById("lab-operation");
    this.cancel = document.getElementById("lab-setup-cancel");
    this.cancel.addEventListener("click", () => {
      if (this.pending?.action !== "setup") return;
      const { request_id, context_id } = this.pending.request;
      if (inventory.send({ type: "lab.cancel", request_id, context_id })) {
        this.cancel.disabled = true;
        this.message("Canceling setup…");
      }
    });
    this.refreshButton = document.getElementById("lab-refresh");
    this.refreshButton.addEventListener("click", () => this.refresh());
    this.removal = document.getElementById("lab-remove-dialog");
    document.getElementById("lab-remove-cancel").addEventListener("click", () => this.removal.close());
    this.confirm = document.getElementById("lab-remove-confirm");
    this.confirm.addEventListener("click", () => {
      this.removal.close();
      this.request("remove", this.removing);
    });
  }

  get mutating() { return !!this.pending && this.pending.action !== "status"; }

  message(detail) {
    this.operation.hidden = !detail;
    document.getElementById("lab-operation-detail").textContent = detail;
    this.cancel.hidden = this.pending?.action !== "setup";
  }

  reset() {
    clearTimeout(this.timer);
    clearTimeout(this.poll);
    this.pending = this.revision = this.transition = this.context = this.enabled = null;
    this.links.clear();
    this.removal.close();
    this.message("");
    this.render();
  }

  snapshot() {
    if (this.context !== this.inventory.contextId) {
      this.reset();
      this.context = this.inventory.contextId;
    }
    const revision = JSON.stringify(Array.from(this.rows.keys(), id => [id, this.inventory.entries.get(id).updated_at]));
    if (revision === this.revision) return;
    this.revision = revision;
    this.removal.close();
    this.links.clear();
    this.render();
    this.refresh();
  }

  setState(blocked) {
    if (!this.inventory.connected && this.context) this.reset();
    this.refreshButton.disabled = !this.inventory.connected || !!this.pending;
    for (const [id, row] of this.rows) {
      for (const control of row.querySelectorAll("[data-lab], input")) {
        control.disabled = blocked || !!this.pending || this.transition?.id === id;
      }
    }
  }

  refresh() {
    if (this.inventory.view === "proving-ground" && this.rows.size && !this.removal.open) this.request("status");
  }

  request(action, fields = {}) {
    const inv = this.inventory;
    if (this.pending || !inv.connected || !inv.contextId) return;
    if (action !== "status" && (!inv.canWrite() || inv.editing)) return;
    const request = { type: "lab." + action, request_id: inv.requestId(), context_id: inv.contextId, ...fields };
    this.pending = { action, request, revision: this.revision };
    const messages = {
      setup: "Setting up lab…", start: "Starting lab…", stop: "Stopping lab…",
      remove: "Removing lab…", connect: "Connecting lab…", disconnect: "Closing local forwards…",
    };
    if (action !== "status") {
      this.cancel.disabled = false;
      this.message(messages[action]);
      if (action === "setup") this.operation.focus();
    }
    inv.onPendingChange();
    if (!inv.send(request)) return this.fail("Could not reach the console. Reconnect and retry.");
    this.timer = setTimeout(() => this.fail("No response. Refresh status before retrying."),
      action === "setup" ? 1810000 : 65000);
  }

  fail(detail) {
    clearTimeout(this.timer);
    const { action } = this.pending;
    if (action === "status") {
      this.links.clear();
      this.render();
    }
    this.pending = null;
    this.message(detail);
    if (["remove", "start", "stop"].includes(action)) this.refresh();
    this.inventory.onPendingChange();
  }

  handleEvent(type, payload) {
    if (!this.pending || this.pending.request.request_id !== payload.request_id ||
        payload.context_id !== this.inventory.contextId) return;
    if (type === "lab.error") return this.fail(payload.detail);
    if (type === "lab.progress") return this.message(payload.detail);
    const { action, revision, request } = this.pending;
    clearTimeout(this.timer);
    this.pending = null;
    if (type === "lab.status") {
      if (revision !== this.revision) {
        this.refresh();
        return this.inventory.onPendingChange();
      }
      this.enabled = payload.enabled;
      this.links = new Map(payload.links.filter(link => link.managed).map(link => [link.entry_id, link]));
      if (!payload.enabled) this.message("Local controls require EXECUTION_ENABLED on the Kerkov server.");
      const target = this.transition;
      if (target) {
        clearTimeout(this.poll);
        const state = this.links.get(target.id)?.state;
        if (state === "running" && Date.now() < target.deadline) {
          this.poll = setTimeout(() => this.refresh(), 2500);
        } else {
          this.transition = null;
          if (state !== "stopped") this.message("Shutdown unconfirmed. Refresh status to check the guest.");
        }
      }
      this.render();
    } else if (action === "setup" || action === "remove") {
      this.message(action === "setup" ? "Started " + payload.address + " · Added to My Labs." : "Lab removed.");
      this.inventory.refresh();
    } else {
      if (action === "stop" && this.links.get(request.entry_id)?.provider === "virtualbox") {
        this.transition = { id: request.entry_id, deadline: Date.now() + 180000 };
      }
      this.message("");
      this.refresh();
    }
    this.inventory.onPendingChange();
  }

  controlsFor(id, link) {
    const item = this.inventory.entries.get(id);
    const panel = document.getElementById("lab-controls").content.firstElementChild.cloneNode(true);
    const button = action => panel.querySelector('[data-lab="' + action + '"]');
    const fields = { entry_id: id, expected_updated_at: item.updated_at, ids: link.ids };
    const saved = link.state === "saved";
    const stopped = link.state === "stopped";
    const running = link.state === "running";
    const docker = link.provider === "docker";
    const state = panel.querySelector(".lab-state");
    state.dataset.state = link.state;
    state.textContent = link.state[0].toUpperCase() + link.state.slice(1);
    panel.querySelector(".lab-detail").textContent = link.detail;
    button("start").hidden = link.removal_pending || !(stopped || saved);
    button("start").textContent = saved ? "Resume" : "Start";
    button("stop").hidden = !running;
    button("remove").hidden = !(stopped || saved || link.removal_pending || (docker && link.state === "unavailable"));
    if (link.removal_pending || link.state === "unavailable") button("remove").textContent = "Retry removal";
    button("remove").addEventListener("click", () => {
      this.removing = saved ? { ...fields, discard_saved: true } : fields;
      this.confirm.textContent = saved ? "Discard saved state and remove VM" : "Remove lab";
      document.getElementById("lab-remove-help").textContent =
        "Permanently remove “" + (item.entry.name || item.entry.value) + "” from My Labs and delete its " +
        (docker ? "container and anonymous volumes?" : saved ? "VM, saved memory and disk?" : "VM and disk?");
      this.removal.showModal();
    });
    for (const action of ["start", "stop", "disconnect"]) {
      button(action).addEventListener("click", () => this.request(action, fields));
    }
    if (running) {
      const bridge = link.bridge;
      panel.querySelector(".lab-connection").textContent = bridge?.detail || link.network_detail || "";
      if (bridge?.kind === "direct" || bridge?.kind === "loopback") {
        const endpoints = panel.querySelector(".lab-endpoints");
        for (const { target, port } of bridge.ports) {
          endpoints.append(this.endpoint(bridge.address + ":" + port, bridge.kind === "loopback" && target));
        }
        if (!bridge.ports.length) endpoints.append(this.endpoint(bridge.address));
      }
      if (docker && ["loopback", "disconnected"].includes(bridge?.kind)) {
        const form = panel.querySelector("form");
        const input = form.querySelector("input");
        form.hidden = false;
        input.required = bridge.kind === "loopback";
        form.querySelector(".lab-bridge-hint").hidden = input.required;
        button("connect").textContent = input.required ? "Add port" : "Connect";
        button("disconnect").hidden = !input.required;
        form.addEventListener("submit", event => {
          event.preventDefault();
          this.request("connect", input.value ? { ...fields, port: input.valueAsNumber } : fields);
        });
      }
    }
    return panel;
  }

  endpoint(address, target) {
    const line = document.createElement("div");
    line.className = "lab-actions";
    if (target) {
      const service = document.createElement("span");
      service.className = "lab-bridge-service";
      service.textContent = "Container TCP " + target + " via";
      line.append(service);
    }
    const code = document.createElement("code");
    code.textContent = address;
    const button = document.createElement("button");
    button.className = "inventory-link";
    button.textContent = "Copy address";
    button.setAttribute("aria-label", "Copy address for " + address);
    const status = document.createElement("span");
    status.setAttribute("role", "status");
    button.addEventListener("click", async () => {
      try {
        await navigator.clipboard.writeText(address);
        status.textContent = "Copied";
      } catch {
        status.textContent = "Select the address to copy it manually.";
      }
    });
    line.append(code, button, status);
    return line;
  }

  render() {
    for (const [id, row] of this.rows) {
      row.querySelector(".lab-controls")?.remove();
      if (this.links.has(id)) row.append(this.controlsFor(id, this.links.get(id)));
    }
  }
}
