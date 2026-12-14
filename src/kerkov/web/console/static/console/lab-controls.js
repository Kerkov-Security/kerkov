/* Power state comes from the local runtime, independently of training progress. */
class LabControls {
  constructor(inventory, rows) {
    this.inventory = inventory;
    this.rows = rows;
    this.links = new Map();
    this.transitions = new Map();
    this.status = document.getElementById("lab-power-status");
    this.saved = document.getElementById("vh-saved");
    this.operation = document.getElementById("lab-operation");
    this.openAccess = document.getElementById("lab-open-access");
    this.openAccess.addEventListener("click", () => {
      const guide = this.setupGuide();
      if (!guide) return;
      guide.open = true;
      guide.querySelector("summary").focus({ preventScroll: true });
      guide.scrollIntoView({ block: "nearest" });
    });
    this.abort = document.getElementById("lab-setup-cancel");
    this.retry = document.getElementById("lab-retry");
    this.retryHint = document.getElementById("lab-retry-hint");
    this.retry.addEventListener("click", () => {
      if (this.failedSetup && !this.retry.hidden) this.setup(this.failedSetup.request.source, this.failedSetup.selection);
    });
    this.dismiss = document.getElementById("lab-dismiss");
    this.dismiss.addEventListener("click", () => this.clearNotice());
    this.abort.addEventListener("click", () => {
      if (this.pending?.action !== "setup" && !this.pending?.preparing) return;
      const { request_id, context_id } = this.pending.request;
      if (inventory.send({ type: "lab.cancel", request_id, context_id })) {
        this.abort.disabled = true;
        document.getElementById("lab-operation-detail").textContent = "Canceling setup…";
      }
    });
    this.removal = document.getElementById("lab-remove-dialog");
    this.removal.addEventListener("close", () => this.schedulePoll());
    document.getElementById("lab-remove-cancel").addEventListener("click", () => this.removal.close());
    document.getElementById("lab-remove-confirm").addEventListener("click", () => {
      const { item, ids, discardSaved } = this.removing;
      this.removal.close();
      const link = this.links.get(item.id);
      if (!this.canRemove(link) || discardSaved !== (link.state === "saved")) {
        this.status.textContent = "The lab state changed. Review My Labs before removing it.";
        return;
      }
      this.request("remove", item, ids, { discardSaved });
    });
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

  get vm() { return this.inventory.provingGround.vm; }

  static powerLabel(state) {
    const labels = { running: "Running", stopped: "Stopped", saved: "Saved", mixed: "Partly running", busy: "Busy", unavailable: "Unavailable" };
    return labels[state] || "Unknown";
  }

  static networkSummary(link) {
    const summary = document.getElementById("lab-network-summary").content.firstElementChild.cloneNode(true);
    const networks = { isolated: "Isolated", connected: "Connected", disconnected: "Disconnected" };
    const inactive = ["saved", "stopped"].includes(link.state);
    const access = { unreachable: inactive ? "Unavailable" : "Unreachable", verified: "Verified" };
    summary.querySelector(".lab-network-state").textContent = networks[link.network] || "Unknown";
    const runner = summary.querySelector(".lab-runner-access");
    runner.textContent = access[link.reachability] || "Unverified";
    runner.dataset.reachability = link.reachability || "unknown";
    summary.querySelector(".lab-network-detail").textContent = link.network_detail ||
      (["running", "mixed"].includes(link.state) && !access[link.reachability]
        ? "Power is on. Direct access from the Kerkov host has not been verified." : "");
    return summary;
  }

  static machineName(name) {
    const line = document.createElement("div");
    line.className = "lab-actions";
    const label = document.createElement("code");
    label.dir = "auto";
    label.textContent = name;
    const copy = document.createElement("button");
    copy.type = "button";
    copy.className = "inventory-link";
    copy.textContent = "Copy name";
    copy.setAttribute("aria-label", "Copy name for " + name);
    const feedback = document.createElement("span");
    feedback.setAttribute("role", "status");
    let timer;
    copy.addEventListener("click", async () => {
      clearTimeout(timer);
      try {
        await navigator.clipboard.writeText(name);
        feedback.textContent = "Copied";
        timer = setTimeout(() => { feedback.textContent = ""; }, 2000);
      } catch {
        feedback.textContent = "Copy failed. Select the name and copy it manually.";
      }
    });
    line.append(label, copy, feedback);
    return line;
  }

  static localAccess(row, link) {
    const previous = row.querySelector(".lab-local-access");
    const names = link?.names?.filter(name => typeof name === "string" && name.trim());
    if (link?.state !== "running" || !names?.length || !["docker", "virtualbox"].includes(link.provider)) {
      previous?.remove();
      return;
    }
    // Keep the open disclosure and keyboard focus across status refreshes.
    const key = JSON.stringify([link.provider, names]);
    if (previous?.dataset.machines === key) return;
    previous?.remove();
    const guide = document.createElement("details");
    guide.className = "lab-local-access";
    guide.dataset.machines = key;
    const summary = document.createElement("summary");
    summary.textContent = "Local access";
    const instructions = document.createElement("p");
    instructions.textContent = link.provider === "virtualbox"
      ? "On the computer running Kerkov, open VirtualBox Manager, select the VM by name and choose Show."
      : "On the computer running Kerkov, open Docker Desktop → Containers and select the container by name. If you use another Docker client, choose the same local daemon.";
    guide.append(summary, instructions, ...names.map(LabControls.machineName));
    row.append(guide);
  }

  setupGuide() {
    return this.rows.get(this.setupEntryId)?.querySelector(".lab-local-access");
  }

  bind(row, id) {
    for (const button of row.querySelectorAll("[data-lab]")) {
      button.addEventListener("click", () => {
        const item = this.inventory.entries.get(id);
        const action = button.dataset.lab;
        if (action === "map") return this.inventory.showLab(id);
        if (action === "remove") {
          const link = this.links.get(id);
          if (!this.canRemove(link)) return;
          const discardSaved = link.state === "saved";
          this.removing = { item, ids: link.ids, discardSaved };
          const machine = link.provider === "docker" ? "container and its anonymous volumes" : "VM and its disk";
          document.getElementById("lab-remove-confirm").textContent = discardSaved ? "Discard saved state and remove VM" : "Remove lab";
          document.getElementById("lab-remove-help").textContent =
            "Permanently remove “" + (item.entry.name || item.entry.value) + "” and its saved inventory entry? " +
            (discardSaved ? "This discards the VM’s saved memory state and permanently deletes its disk. You cannot resume this session."
              : "This deletes the " + machine + " that Kerkov created. Changes inside the lab will be lost.");
          return this.removal.showModal();
        }
        this.request(action, item, action === "options" ? null : this.links.get(id)?.ids);
      });
    }
  }

  canRemove(link) {
    return !!link?.managed && (link.state === "stopped" ||
      (link.provider === "virtualbox" && link.state === "saved") ||
      (link.state === "unavailable" && !link.recoverable &&
        (link.provider === "docker" || link.removal_pending)));
  }

  canStart(link) {
    if (link?.removal_pending) return false;
    return ["stopped", "mixed", "saved"].includes(link?.state) ||
      (link?.state === "unavailable" && link.recoverable);
  }

  reset() {
    clearTimeout(this.timer);
    clearTimeout(this.poll);
    clearTimeout(this.startupCheck);
    this.pending = this.revision = null;
    this.transitions.clear();
    this.links.clear();
    this.enabled = null;
    this.render();
    this.status.textContent = "";
    this.picker.close();
    this.removal.close();
    this.vm.reset();
    this.clearNotice();
    this.justAdded = null;
    this.options.replaceChildren();
  }

  snapshot() {
    if (this.context !== this.inventory.contextId) {
      this.reset();
      this.context = this.inventory.contextId;
    }
    this.updateList();
    if (!this.rows.size) {
      this.revision = null;
      this.links.clear();
      this.transitions.clear();
      this.inventory.onLabStatus(this.links);
      if (this.picker.open) this.picker.close();
      if (this.removal.open) this.removal.close();
      return;
    }
    if (this.justAdded && this.rows.has(this.justAdded.id)) {
      if (this.inventory.view === "proving-ground") this.rows.get(this.justAdded.id).scrollIntoView({ block: "nearest" });
      this.justAdded = null;
    }
    const revision = JSON.stringify(Array.from(this.rows.keys(), id => [id, this.inventory.entries.get(id).updated_at]));
    if (this.revision === revision) return;
    this.revision = revision;
    if (this.links.size) this.inventory.onLabStatus(new Map());
    if (this.picker.open) this.picker.close();
    if (this.removal.open) this.removal.close();
    this.refresh();
  }

  setState(blocked) {
    if (!this.inventory.connected && this.context) {
      this.reset();
      this.context = null;
    }
    this.refreshButton.disabled = blocked || !!this.pending;
    this.retry.disabled = blocked || !!this.pending;
    for (const [id, row] of this.rows) {
      for (const button of row.querySelectorAll("[data-lab]")) {
        const draft = this.inventory.editing;
        const conflicts = draft && (draft.entryId === id || ["options", "unlink"].includes(button.dataset.lab));
        button.disabled = blocked || !!conflicts || !!this.pending || this.transitions.has(id);
      }
    }
  }

  refresh(quiet = false) {
    if (["proving-ground", "network"].includes(this.inventory.view) && this.rows.size && !this.pending && !this.removal.open) {
      this.request("status", null, null, { quiet });
    }
  }

  schedulePoll() {
    clearTimeout(this.poll);
    if (this.transitions.size && !this.pending && !this.picker.open) {
      this.poll = setTimeout(() => this.refresh(), 2500);
    }
  }

  updateList() {
    this.saved.hidden = !this.rows.size && this.operation.hidden;
    this.openAccess.hidden = !this.setupGuide();
    this.refreshButton.hidden = !this.rows.size;
    this.saved.querySelector(".inventory-sync").hidden = !this.rows.size;
  }

  clearNotice() {
    this.operation.hidden = true;
    this.setupEntryId = this.failedSetup = null;
    this.updateList();
  }

  notice(name, message, state, { entryId = null, failedSetup = null } = {}) {
    const wasHidden = this.operation.hidden;
    this.setupEntryId = entryId;
    this.failedSetup = failedSetup;
    this.operation.hidden = false;
    this.updateList();
    this.operation.dataset.state = state;
    this.abort.hidden = state !== "pending";
    this.retry.hidden = !failedSetup;
    this.retryHint.hidden = true;
    this.dismiss.hidden = state === "pending" || state === "linking";
    document.getElementById("lab-operation-name").textContent = name;
    const labels = { pending: "Setting up", linking: "Linking", done: "Complete", canceled: "Canceled", error: "Failed" };
    document.getElementById("lab-operation-state").textContent = labels[state];
    document.getElementById("lab-operation-detail").textContent = message;
    if ((wasHidden || state === "error") && this.inventory.view === "proving-ground") {
      this.operation.scrollIntoView({ block: "nearest" });
    }
  }

  setup(source, selection) {
    const inv = this.inventory;
    if (this.pending || !inv.canWrite()) return;
    if (source === "vulnhub") this.vm.feedback.textContent = "";
    this.abort.disabled = false;
    const request = {
      type: "lab.setup", request_id: inv.requestId(), context_id: inv.contextId,
      source, path: selection.path,
    };
    this.pending = { action: "setup", selection, request };
    this.notice(selection.name, "Checking local requirements…", "pending");
    this.operation.focus();
    inv.onPendingChange();
    if (!inv.send(request)) return this.fail("Could not reach the console. Reconnect and retry.");
    this.timer = setTimeout(() => this.fail("Setup timed out. Refresh My Labs before trying again."), 1810000);
  }

  requestVM(action, selection, id) {
    const inv = this.inventory;
    if (this.pending || this.vm.pending || !inv.connected || !inv.contextId || inv.busy || inv.saving ||
        !this.vm.info?.enabled) return;
    const request = { type: "lab." + action, request_id: inv.requestId(), context_id: inv.contextId };
    if (action === "cache_clear") {
      request.confirmed = true;
      this.vm.feedback.textContent = "Clearing cached archives…";
    } else {
      if (!inv.canWrite()) return;
      request.path = selection.path;
      request.id = id;
      this.notice(selection.name, "Adding this VM to My Labs without changing its power state…", "linking");
      this.operation.focus();
    }
    this.pending = { action, selection, request };
    this.sendRequest();
  }

  request(action, item, ids, { quiet = false, discardSaved = false } = {}) {
    const inv = this.inventory;
    if (!inv.connected || this.pending || !inv.contextId) return;
    if (action !== "status" && (!inv.canWrite() || !item)) return;
    if (inv.editing && (inv.editing.entryId === item?.id || ["options", "link", "unlink"].includes(action))) return;
    clearTimeout(this.poll);
    const request = { type: "lab." + action, request_id: inv.requestId(), context_id: inv.contextId };
    if (action === "remove" && discardSaved) request.discard_saved = true;
    if (item) {
      request.entry_id = item.id;
      request.expected_updated_at = item.updated_at;
      if (ids) request.ids = ids;
    }
    this.pending = { action, item, request, revision: this.revision };
    if (item && item.id === this.setupEntryId && ["start", "stop", "remove"].includes(action)) {
      this.clearNotice();
    }
    const messages = {
      options: "Looking for local machines…", start: "Starting lab…", stop: "Stopping lab…",
      link: "Linking machines…", unlink: "Removing link…", status: "Checking local status…",
      remove: "Removing lab…",
    };
    if (!quiet && (!this.transitions.size || action !== "status")) this.status.textContent = messages[action];
    this.sendRequest();
  }

  sendRequest() {
    const inv = this.inventory;
    const { action, request } = this.pending;
    inv.onPendingChange();
    if (!inv.send(request)) return this.fail("Could not reach the console. Reconnect and refresh status.");
    this.timer = setTimeout(() => this.fail("No response. Refresh status before retrying."),
      action === "start" ? 1810000 : 65000);
  }

  fail(detail, canceled = false) {
    clearTimeout(this.timer);
    const pending = this.pending;
    const { item, action, selection, preparing } = pending;
    if (action === "status") {
      this.enabled = null;
      this.transitions.clear();
    }
    if (action === "start" || action === "stop") {
      const link = this.links.get(item.id);
      if (link) Object.assign(link, { state: "unavailable", network: "unknown", reachability: "unknown", network_detail: "", detail: "" });
    }
    this.pending = null;
    this.schedulePoll();
    const state = canceled ? "canceled" : "error";
    if (action === "cache_clear") this.vm.feedback.textContent = detail;
    else if (action === "reuse") this.notice(selection.name, detail, state);
    else if (action === "setup") this.notice(selection.name, detail, state, { failedSetup: pending });
    else if (preparing || action === "remove") {
      this.status.textContent = "";
      this.notice(item.entry.name || item.entry.value, detail, state);
      if (action === "remove") this.refresh(true);
    } else this.status.textContent = detail;
    if (action === "reuse" || pending.request.source === "vulnhub") this.vm.refresh();
    this.render();
    this.inventory.onPendingChange();
  }

  handleEvent(type, payload) {
    if (this.vm.pending && payload.request_id === this.vm.pending.request_id) return this.vm.handleEvent(type, payload);
    const pending = this.pending;
    if (!pending || pending.request.request_id !== payload.request_id ||
        payload.context_id !== this.inventory.contextId) return;
    if (type === "lab.error") return this.fail(payload.detail, payload.canceled);
    if (type === "lab.progress") {
      if (pending.action === "start" && !pending.preparing) {
        pending.preparing = true;
        this.abort.disabled = false;
        this.status.textContent = "";
      }
      if ((pending.action === "setup" || pending.preparing) && !this.abort.disabled) {
        const name = pending.selection?.name || pending.item?.entry.name || pending.item?.entry.value;
        this.notice(name, payload.detail, "pending");
      }
      return;
    }
    if (pending.preparing) this.clearNotice();
    clearTimeout(this.timer);
    this.pending = null;
    this.inventory.onPendingChange();
    const { item, action } = pending;
    if (type === "lab.done") {
      const link = item && this.links.get(item.id);
      if (action === "cache_clear") {
        this.vm.feedback.textContent = "VM download cache cleared.";
        this.vm.refresh();
        return;
      }
      if ((action === "setup" && pending.request.source === "vulhub") ||
          (action === "start" && link?.managed && link.provider === "docker")) {
        // A container may exit just after Docker accepts the start request.
        // One delayed read checks all labs without requiring auto-sync.
        clearTimeout(this.startupCheck);
        this.startupCheck = setTimeout(() => this.refresh(true), 15000);
      }
      if (action === "setup" || action === "reuse" || action === "remove") {
        const added = action !== "remove";
        this.justAdded = added ? { id: payload.entry_id, path: pending.request.path } : null;
        if (action === "reuse" || pending.request.source === "vulnhub" || link?.provider === "virtualbox") this.vm.refresh();
        this.status.textContent = "";
        const message = action === "reuse" ? "Linked " + payload.address + " to My Labs. Power state unchanged."
          : added ? "Started · " + payload.address + " · Added to My Labs and Network map." : "Lab removed.";
        this.notice(added ? pending.selection.name : item.entry.name || item.entry.value, message, "done",
          { entryId: action === "setup" ? payload.entry_id : null });
        this.inventory.refresh();
        return;
      }
      if (action === "start" || action === "stop") {
        const timeout = action === "stop" && link?.provider === "virtualbox" ? 180000 : 20000;
        this.transitions.set(item.id, { state: action === "start" ? "running" : "stopped", deadline: Date.now() + timeout });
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
      if (this.setupEntryId && this.links.get(this.setupEntryId)?.state !== "running") {
        this.clearNotice();
      }
      this.render();
      this.status.textContent = this.enabled ? "" : "Local controls require EXECUTION_ENABLED on the Kerkov server.";
      for (const [id, target] of this.transitions) {
        const state = this.links.get(id)?.state;
        if (state && state !== target.state && state !== "unavailable" && Date.now() < target.deadline) {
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
      button("unlink").hidden = !link || !!link.managed;
      button("remove").hidden = !this.canRemove(link);
      button("remove").textContent = link?.state === "unavailable" || link?.removal_pending ? "Retry removal" : "Remove";
      button("start").hidden = !this.canStart(link);
      button("start").textContent = link?.state === "saved" ? "Resume" : "Start";
      button("stop").hidden = !["running", "mixed"].includes(link?.state);
      button("map").hidden = button("stop").hidden || item.kind === "repository";
      const state = panel.querySelector(".lab-state");
      state.hidden = !link;
      row.querySelector(".lab-connectivity")?.remove();
      if (link) {
        state.dataset.state = link.state;
        state.querySelector(".lab-state-label").textContent = "Power · " + LabControls.powerLabel(link.state);
        state.querySelector(".lab-machine-names").textContent = link.detail || (link.managed
          ? (link.provider === "docker" ? "Docker" : "VirtualBox") + " · Managed by Kerkov"
          : link.names.join(", "));
        if (this.enabled) panel.after(LabControls.networkSummary(link));
      }
      LabControls.localAccess(row, this.enabled ? link : null);
    }
    this.openAccess.hidden = !this.setupGuide();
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
      const state = !docker && machine.state === "stopped" ? "not running" : machine.state;
      detail.textContent = machine.id.slice(0, 12) + " · " + state;
      name.append(detail);
      option.append(input, name);
      return option;
    }));
    this.link.disabled = true;
    this.picker.showModal();
  }
}
