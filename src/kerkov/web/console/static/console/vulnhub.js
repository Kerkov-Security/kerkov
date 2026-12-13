class VulnHubPanel {
  constructor(inventory) {
    this.inventory = inventory;
    this.rows = new Map();
    const { send, requestId } = inventory;
    this.send = send;
    this.requestId = requestId;
    this.pending = null;
    this.results = null;
    this.open = this.el("open");
    this.browser = this.el("browser");
    this.query = this.el("query");
    this.status = this.el("status");
    this.progress = this.el("progress");
    this.tags = inventory.el("inventory-tags");
    this.tags.addEventListener("input", () => this.syncProgress());
    this.progress.addEventListener("change", () => {
      const tags = this.readTags().filter(tag => !this.progressLabel(tag));
      if (this.progress.value) tags.push(this.progress.value);
      this.tags.value = tags.join(", ");
    });
    this.el("add").addEventListener("click", () => this.edit());
    this.el("register").addEventListener("click", () => this.edit(null, this.machine));
    this.open.addEventListener("click", () => {
      this.browser.hidden = !this.browser.hidden;
      this.open.setAttribute("aria-expanded", String(!this.browser.hidden));
      this.open.textContent = this.browser.hidden ? "Browse machines" : "Hide catalog";
      if (!this.browser.hidden) {
        this.query.focus();
        if (!this.results) this.search();
      }
    });
    this.el("search").addEventListener("submit", event => {
      event.preventDefault();
      this.search();
    });
    this.el("prev").addEventListener("click", () => this.search(this.results.page - 1));
    this.el("next").addEventListener("click", () => this.search(this.results.page + 1));
    this.el("back").addEventListener("click", () => {
      this.showList();
      (this.lastRow.disabled ? this.query : this.lastRow).focus();
    });
  }

  el(id) { return document.getElementById("vh-" + id); }

  readTags() {
    return this.tags.value.split(",").map(tag => tag.trim()).filter(Boolean);
  }

  progressLabel(tag) {
    return Array.from(this.progress.options).find(option => option.value === tag)?.text;
  }

  syncProgress() {
    const tags = this.readTags();
    this.el("progress-field").hidden = !tags.includes("vulnhub");
    this.progress.value = tags.find(tag => this.progressLabel(tag)) || "";
  }

  edit(entry = null, machine = null) {
    if (!this.inventory.canWrite() || this.inventory.editing) return;
    const tags = ["vulnhub", "ctf:planned"];
    if (machine) tags.push("vulnhub:" + machine.path.split(",")[1].slice(0, -1));
    this.inventory.showView("inventory", false);
    this.inventory.openForm(entry, {
      kind: "ip", defaults: { name: machine?.name, environment: "Lab", tags },
      createOnly: !entry,
      onSaved: () => {
        if (this.inventory.view === "inventory") this.inventory.showView("proving-ground");
      },
    });
  }

  snapshot() {
    const list = this.el("machines");
    for (const [id, row] of this.rows) {
      if (!this.inventory.entries.get(id)?.entry.tags?.includes("vulnhub")) {
        row.remove();
        this.rows.delete(id);
      }
    }
    for (const [id, item] of this.inventory.entries) {
      const { tags, name, value } = item.entry;
      if (!tags?.includes("vulnhub")) continue;
      let edit = this.rows.get(id);
      if (!edit) {
        edit = document.createElement("button");
        edit.className = "inventory-button";
        edit.addEventListener("click", () => this.edit(this.inventory.entries.get(id)));
        this.rows.set(id, edit);
        list.append(edit);
      }
      edit.textContent = name ? name + " · " + value : value;
      const status = document.createElement("span");
      status.textContent = this.progressLabel(tags.find(tag => this.progressLabel(tag))) || "Untracked";
      edit.append(status);
    }
    this.el("saved").hidden = !list.childElementCount;
    this.setState();
  }

  setState() {
    const { connected, editing, available, availabilityDetail } = this.inventory;
    const blocked = !this.inventory.canWrite() || !!editing;
    this.el("add").disabled = blocked;
    this.el("register").disabled = blocked;
    for (const button of this.el("machines").children) button.disabled = blocked;
    this.progress.disabled = !this.inventory.canWrite();
    const hint = this.el("access");
    hint.textContent = !available ? availabilityDetail : editing ? "Save or cancel the open inventory edit first." : "";
    hint.hidden = !hint.textContent;
    this.connected = connected;
    if (!connected && this.pending) this.finish("Disconnected. Retry when connected.");
    this.controls();
  }

  controls() {
    this.open.disabled = !this.connected && this.browser.hidden;
    const disabled = !this.connected || !!this.pending;
    this.el("search").querySelector("button").disabled = disabled;
    this.el("prev").disabled = disabled || !(this.results?.page > 1);
    this.el("next").disabled = disabled || !this.results?.has_next;
    for (const row of this.el("results").children) row.disabled = disabled;
  }

  search(page = 1) {
    const query = this.query.value.trim();
    this.request("vulnhub.search", { query, page: query === this.results?.query ? page : 1 });
  }

  request(type, params) {
    if (this.pending || !this.connected) return;
    const request_id = this.requestId();
    this.pending = { type, request_id, ...params };
    this.requestFocus = this.browser.contains(document.activeElement) ? document.activeElement : null;
    this.status.textContent = "Loading from VulnHub…";
    this.controls();
    if (!this.send(this.pending)) return this.finish("Unable to reach the console. Try again.");
    this.timer = setTimeout(() => this.finish("VulnHub did not respond. Try again."), 16000);
  }

  finish(message) {
    clearTimeout(this.timer);
    this.pending = null;
    this.status.textContent = message;
    this.controls();
    const focus = this.requestFocus;
    this.requestFocus = null;
    if (focus && document.activeElement === document.body && this.browser.getClientRects().length) {
      if (!focus.disabled) focus.focus();
      else if (!this.el("prev").disabled) this.el("prev").focus();
      else if (!this.el("next").disabled) this.el("next").focus();
      else this.query.focus();
    }
  }

  handleEvent(type, payload) {
    const request = this.pending;
    if (!request || payload.request_id !== request.request_id) return;
    if (type === "vulnhub.error") return this.finish(payload.detail);
    if (type === "vulnhub.results" && request.type === "vulnhub.search") {
      this.results = { ...request, ...payload };
      this.finish("");
      this.renderResults();
    } else if (type === "vulnhub.machine" && request.path === payload.path) {
      this.finish("");
      this.showMachine(payload);
    }
  }

  showList() {
    this.el("detail").hidden = true;
    this.el("list").hidden = false;
    if (this.pending) return;
    this.status.textContent = this.results.entries.length
      ? (this.results.query ? "Results for “" + this.results.query + "”" : "Latest releases")
      : "No machines found. Try a different name or author.";
  }

  renderResults() {
    this.showList();
    this.el("results").replaceChildren(...this.results.entries.map(entry => {
      const row = document.createElement("button");
      row.className = "inventory-button";
      row.textContent = entry.name;
      const byline = document.createElement("span");
      byline.textContent = [entry.author, entry.released].filter(Boolean).join(" · ");
      row.append(byline);
      row.addEventListener("click", () => {
        this.lastRow = row;
        this.request("vulnhub.details", { path: entry.path });
      });
      return row;
    }));
    this.el("pages").hidden = this.results.page === 1 && !this.results.has_next;
    this.el("page").textContent = "Page " + this.results.page;
    if (this.browser.getClientRects().length) this.query.scrollIntoView({ block: "nearest" });
  }

  showMachine(machine) {
    this.machine = machine;
    this.el("detail").hidden = false;
    this.el("list").hidden = true;
    this.el("name").textContent = machine.name;
    const fields = this.el("fields");
    fields.replaceChildren();
    const add = (label, value) => {
      const term = document.createElement("dt");
      term.textContent = label;
      const description = document.createElement("dd");
      description.textContent = value || "Unknown";
      fields.append(term, description);
    };
    add("Operating system", machine.os);
    add("Format", machine.format);
    add("DHCP", machine.dhcp);
    for (const file of machine.files) {
      for (const [key, value] of Object.entries(file)) add(key, value);
    }
    this.el("source").href = "https://www.vulnhub.com" + machine.path;
    if (this.browser.getClientRects().length) this.el("name").focus();
  }
}
