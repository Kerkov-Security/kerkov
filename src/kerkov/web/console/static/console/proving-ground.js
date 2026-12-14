class ProvingGroundPanel {
  constructor(inventory) {
    this.inventory = inventory;
    this.rows = new Map();
    this.power = new LabControls(inventory, this.rows);
    this.catalogs = {
      vulnhub: new LabCatalog(this, "vh", "VulnHub"),
      vulhub: new LabCatalog(this, "vl", "Vulhub"),
    };
    this.vm = new VmLibrary(this.catalogs.vulnhub);
    this.progress = document.getElementById("vh-progress");
    this.resume = document.getElementById("lab-resume-edit");
    this.resume.addEventListener("click", () => {
      inventory.showView("inventory", false);
      inventory.el("inventory-value").focus();
    });
    this.tags = inventory.el("inventory-tags");
    this.tags.addEventListener("input", () => this.syncProgress());
    this.progress.addEventListener("change", () => {
      const tags = this.readTags().filter(tag => !this.progressLabel(tag));
      if (this.progress.value) tags.push(this.progress.value);
      this.tags.value = tags.join(", ");
    });
  }

  readTags() {
    return this.tags.value.split(",").map(tag => tag.trim()).filter(Boolean);
  }

  progressLabel(tag) {
    return Array.from(this.progress.options).find(option => option.value === tag)?.text;
  }

  syncProgress() {
    const tags = this.readTags();
    document.getElementById("vh-progress-field").hidden = !this.source(tags);
    this.progress.value = tags.find(tag => this.progressLabel(tag)) || "";
  }

  source(tags) {
    return Object.values(this.catalogs).find(catalog => tags?.includes(catalog.key));
  }

  edit(entry, defaults = {}) {
    if (!this.inventory.canWrite() || this.inventory.editing) return;
    this.inventory.showView("inventory", false);
    this.inventory.openForm(entry, {
      ...defaults,
      createOnly: !entry,
      onSaved: () => {
        if (this.inventory.view === "inventory") this.inventory.showView("proving-ground");
      },
    });
  }

  snapshot() {
    const list = document.getElementById("vh-machines");
    for (const [id, row] of this.rows) {
      if (!this.source(this.inventory.entries.get(id)?.entry.tags)) {
        row.remove();
        this.rows.delete(id);
      }
    }
    for (const [id, item] of this.inventory.entries) {
      const { tags, name, value, notes } = item.entry;
      const catalog = this.source(tags);
      if (!catalog) continue;
      let row = this.rows.get(id);
      if (!row) {
        row = document.getElementById("lab-row").content.firstElementChild.cloneNode(true);
        row.querySelector(".lab-entry").addEventListener("click", () => this.edit(this.inventory.entries.get(id)));
        this.power.bind(row, id);
        this.rows.set(id, row);
        list.append(row);
      }
      const source = document.createElement("span");
      source.className = "lab-kind";
      source.textContent = catalog.label + (catalog.isVM ? " · VM" : " · Container");
      const identity = document.createElement("span");
      identity.className = "lab-identity";
      identity.textContent = name ? name + " · " + value : value;
      if (notes) {
        const preview = document.createElement("span");
        preview.textContent = notes;
        identity.append(preview);
      }
      const status = document.createElement("span");
      status.className = "lab-progress";
      status.textContent = this.progressLabel(tags.find(tag => this.progressLabel(tag))) || "Untracked";
      row.querySelector(".lab-entry").replaceChildren(source, identity, status);
    }
    const changed = this.power.context !== this.inventory.contextId;
    this.power.snapshot();
    if (changed && this.inventory.view === "proving-ground") this.vm.refresh();
    this.setState();
  }

  setState() {
    const { connected, editing, available, availabilityDetail } = this.inventory;
    const blocked = !this.inventory.canWrite() || !!editing;
    for (const catalog of Object.values(this.catalogs)) catalog.setState(connected, blocked);
    for (const row of this.rows.values()) row.querySelector(".lab-entry").disabled = blocked;
    this.power.setState(!this.inventory.canWrite());
    this.progress.disabled = !this.inventory.canWrite();
    const hint = document.getElementById("vh-access");
    hint.textContent = !available ? availabilityDetail : editing ? "Save or cancel the open inventory edit first to add a lab manually. Automatic setup keeps your draft." : "";
    hint.hidden = !hint.textContent;
    this.resume.hidden = !editing;
  }

  handleEvent(type, payload) {
    const [source, event] = type.split(".");
    this.catalogs[source].handleEvent(event, payload);
  }
}

class VmLibrary {
  constructor(catalog) {
    this.catalog = catalog;
    this.inventory = catalog.panel.inventory;
    this.power = catalog.panel.power;
    this.usage = document.getElementById("lab-cache-usage");
    this.feedback = document.getElementById("lab-cache-feedback");
    this.clear = document.getElementById("lab-cache-clear");
    this.retry = document.getElementById("lab-cache-retry");
    this.retry.addEventListener("click", () => this.refresh());
    this.recheck = catalog.el("recheck");
    this.recheck.addEventListener("click", () => this.refresh());
    this.dialog = document.getElementById("lab-cache-dialog");
    this.confirm = document.getElementById("lab-cache-confirm");
    this.clear.addEventListener("click", () => this.dialog.showModal());
    document.getElementById("lab-cache-cancel").addEventListener("click", () => this.dialog.close());
    this.confirm.addEventListener("click", () => {
      this.dialog.close();
      this.power.requestVM("cache_clear");
    });
    this.options = catalog.el("candidates");
    this.reuse = catalog.el("reuse");
    this.reuse.addEventListener("click", () => {
      const candidate = this.info?.candidates.find(vm => vm.id === this.options.value);
      if (candidate && this.info.path === catalog.selected?.path && !catalog.managedLab()) {
        this.power.requestVM("reuse", catalog.selected, candidate.id);
      }
    });
  }

  size(bytes) {
    const units = ["B", "KiB", "MiB", "GiB", "TiB"];
    let unit = 0;
    while (bytes >= 1024 && unit < units.length - 1) {
      bytes /= 1024;
      unit++;
    }
    return Number(bytes.toFixed(1)) + " " + units[unit];
  }

  reset() {
    clearTimeout(this.timer);
    this.pending = this.info = null;
    this.dialog.close();
    this.lookupError = "";
    this.feedback.textContent = "";
    this.usage.textContent = "Checking…";
    this.options.replaceChildren();
  }

  refresh() {
    const inv = this.inventory;
    if (!inv.connected || !inv.contextId) return;
    const request = { type: "lab.vm_info", request_id: inv.requestId(), context_id: inv.contextId };
    if (this.catalog.selected) request.path = this.catalog.selected.path;
    clearTimeout(this.timer);
    this.pending = request;
    this.catalog.controls();
    if (!inv.send(request)) return this.finish(null, "Could not reach Kerkov.");
    this.timer = setTimeout(() => this.finish(null, "VM lookup timed out. You can still create a new copy."), 12000);
  }

  handleEvent(type, payload) {
    if (payload.context_id !== this.inventory.contextId) return;
    if (type === "lab.error") this.finish(null, payload.detail);
    else if (type === "lab.vm_info" && payload.path === (this.pending.path ?? null)) this.finish(payload);
  }

  finish(info, error = "") {
    clearTimeout(this.timer);
    this.pending = null;
    this.info = info;
    this.usage.textContent = info
      ? info.count + (info.count === 1 ? " archive · " : " archives · ") + this.size(info.bytes)
      : "Unavailable";
    this.options.replaceChildren(...(info?.candidates || []).map(vm =>
      new Option(vm.address + " · " + LabControls.powerLabel(vm.state), vm.id)
    ));
    this.lookupError = error;
    this.catalog.controls();
  }

  controls() {
    const inv = this.inventory;
    const blocked = !!this.pending || !!this.power.pending || !inv.connected || !inv.contextId || inv.busy || inv.saving;
    this.retry.hidden = !this.lookupError || (!!this.catalog.selected && !this.catalog.browser.hidden);
    this.retry.disabled = this.recheck.disabled = blocked;
    this.clear.disabled = this.confirm.disabled = blocked || !this.info?.enabled || !this.info.count;
    this.reuse.disabled = this.options.disabled = blocked || !inv.canWrite() || !!this.catalog.pending;
  }

  render(known) {
    const info = this.info?.path === this.catalog.selected.path ? this.info : null;
    const reuse = !known && info?.enabled && !!info.candidates.length && !this.pending;
    this.catalog.el("reuse-panel").hidden = !reuse;
    const archive = this.catalog.el("archive");
    const size = info?.cached_bytes ? "Cached archive · " + this.size(info.cached_bytes) : "";
    if (archive.textContent !== size) archive.textContent = size;
    const hint = this.catalog.el("lookup");
    const message = this.pending ? "Checking local VMs and downloads…" : this.lookupError || info?.detail ||
      (info?.enabled === false ? "Automatic setup requires EXECUTION_ENABLED on the Kerkov server." : "");
    if (hint.textContent !== message) hint.textContent = message;
    hint.hidden = !message;
    this.recheck.hidden = !!this.pending || !(this.lookupError || info?.detail);
    return { reuse, cached: !!info?.cached_bytes };
  }
}

class LabCatalog {
  static compatibility = {
    checking: { label: "Checking compatibility…" },
    ready: { label: "Supported", action: "Set up & Start" },
    stopped: { label: "Docker Desktop stopped", action: "Start Docker & set up" },
    missing: { label: "Docker Desktop missing", action: "Install Docker & set up" },
    unsupported: { label: "Unsupported configuration" },
    disabled: { label: "Setup disabled" },
    unavailable: { label: "Docker unavailable" },
    error: { label: "Check failed" },
  };

  constructor(panel, prefix, label) {
    this.panel = panel;
    this.prefix = prefix;
    this.label = label;
    this.key = label.toLowerCase();
    this.isVM = this.key === "vulnhub";
    this.pending = null;
    this.results = null;
    this.open = this.el("open");
    this.openLabel = this.open.textContent;
    this.browser = this.el("browser");
    this.query = this.el("query");
    this.status = this.el("status");
    this.el("add").addEventListener("click", () => this.register());
    this.el("register").addEventListener("click", () => this.register(this.selected));
    this.setup = this.el("setup");
    if (!this.isVM) {
      this.checkLabel = this.el("compatibility");
      this.recheck = this.el("recheck");
      this.recheck.addEventListener("click", () => this.checkCompatibility());
    }
    this.setup.addEventListener("click", () => {
      const installed = this.managedLab();
      if (installed) {
        const { row, item, link } = installed;
        row.scrollIntoView({ block: "nearest" });
        if (this.panel.power.canStart(link)) {
          this.panel.power.request("start", item, link.ids);
          return;
        }
        row.querySelector(".lab-entry:not(:disabled), .lab-power button:not([hidden]):not(:disabled)")?.focus();
      } else if (this.selected && !this.pending) {
        this.panel.power.setup(this.key, this.selected);
      }
    });
    this.open.addEventListener("click", () => {
      const show = this.browser.hidden;
      for (const catalog of Object.values(panel.catalogs)) {
        catalog.setVisible(show && catalog === this);
      }
      if (show) {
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

  el(id) { return document.getElementById(this.prefix + "-" + id); }

  setVisible(show) {
    this.browser.hidden = !show;
    this.open.setAttribute("aria-expanded", String(show));
    this.open.textContent = show ? "Hide catalog" : this.openLabel;
    if (this.isVM) this.panel.vm.controls();
  }

  tag(entry) {
    return this.key + ":" + (this.isVM ? entry.path.split(",")[1].slice(0, -1) : entry.path);
  }

  managedLab() {
    if (!this.selected) return null;
    const tag = this.tag(this.selected);
    for (const [id, link] of this.panel.power.links) {
      const item = this.panel.inventory.entries.get(id);
      const row = this.panel.rows.get(id);
      if (row && (link.managed || (this.isVM && link.provider === "virtualbox")) &&
          item?.entry.tags?.includes(tag)) return { row, item, link };
    }
    return null;
  }

  register(entry) {
    const tags = [this.key, "ctf:planned"];
    if (entry) tags.push(this.tag(entry));
    this.panel.edit(null, {
      kind: this.isVM ? "ip" : "url",
      defaults: { name: entry?.name, environment: "Lab", tags },
    });
  }

  setState(connected, blocked) {
    this.el("add").disabled = blocked;
    this.el("register").disabled = blocked;
    this.connected = connected;
    if (!connected && this.pending) this.finish("Disconnected. Retry when connected.");
    this.controls();
  }

  checkCompatibility() {
    this.selected.compatibility = { state: "checking", detail: "Checking the lab configuration and local Docker engine." };
    this.request("check", { path: this.selected.path });
  }

  renderLaunch() {
    const { power, inventory } = this.panel;
    const installed = this.managedLab();
    const restart = installed && power.canStart(installed.link);
    let action = "Set up & Start";
    let detail = this.setupHelp;
    const adding = power.justAdded?.path === this.selected.path;
    if (this.isVM) {
      const { reuse, cached } = this.panel.vm.render(installed || adding);
      if (reuse) action = "Create fresh copy";
      if (cached) detail = "Verifies the cached archive and starts a new VirtualBox 7 VM with a separate disk. On Windows, WinGet can install VirtualBox if missing.";
    } else {
      const state = this.selected.compatibility?.state;
      const check = LabCatalog.compatibility[state];
      this.checkLabel.hidden = !!installed;
      this.checkLabel.dataset.state = state || "";
      const label = check?.label || "Check required";
      if (this.checkLabel.textContent !== label) this.checkLabel.textContent = label;
      this.recheck.hidden = !!installed || ["checking", "ready", "disabled"].includes(state);
      this.recheck.disabled = !this.connected || !!this.pending || !!power.pending;
      action = check?.action;
      detail = this.selected.compatibility?.detail || "";
    }
    if (installed) {
      const saved = restart && installed.link.state === "saved";
      action = saved ? "Resume" : restart ? "Start" : "View in My Labs";
      detail = saved ? "Resumes the existing VM from its saved memory state."
        : restart ? "Starts the saved lab without downloading another copy. On Windows, WinGet can install a missing runtime."
        : "Already set up for this engagement. Use My Labs to check the machine or change its power state.";
    }
    const help = this.el("setup-help");
    if (help.textContent !== detail) help.textContent = detail;
    const plan = this.el("setup-plan");
    plan.hidden = !!installed || adding || !action || (this.isVM && this.panel.vm.info?.enabled === false);
    this.setup.setAttribute("aria-describedby", plan.hidden ? help.id : help.id + " " + plan.id);
    this.setup.hidden = !action;
    this.setup.disabled = !action || adding || !!this.pending || !!power.pending || !inventory.canWrite() ||
      (this.isVM && !installed && (!!this.panel.vm.pending || this.panel.vm.info?.enabled === false)) ||
      !!(restart && (!power.enabled || power.transitions.has(installed.item.id) ||
        inventory.editing?.entryId === installed.item.id));
    this.setup.textContent = power.pending?.action === "setup" && power.pending.selection.path === this.selected.path
      ? "Setting up…" : action || "";
  }

  controls() {
    this.open.disabled = !this.connected && this.browser.hidden;
    const disabled = !this.connected || (!!this.pending && this.pending.type !== "vulhub.check");
    if (this.isVM) this.panel.vm.controls();
    if (this.selected) this.renderLaunch();
    const { power } = this.panel;
    const failed = power.failedSetup;
    if (failed?.request.source === this.key) {
      const check = LabCatalog.compatibility[failed.selection.compatibility?.state];
      const expired = this.isVM
        ? !this.results.entries.some(entry => entry.path === failed.request.path) ||
          (this.selected && this.selected.path !== failed.request.path) || this.panel.vm.info?.enabled === false ||
          !!this.managedLab()
        : !this.results.entries.includes(failed.selection) || !check?.action;
      const checking = !!this.pending || (this.isVM && !!this.panel.vm.pending);
      power.retry.hidden = expired || checking;
      power.retryHint.hidden = !expired || checking;
    }
    this.el("search").querySelector("button").disabled = disabled;
    this.el("prev").disabled = disabled || !(this.results?.page > 1);
    this.el("next").disabled = disabled || !this.results?.has_next;
    for (const row of this.el("results").children) row.disabled = disabled;
  }

  search(page = 1) {
    if (this.pending?.type === "vulhub.check") this.showList();
    const query = this.query.value.trim();
    this.request("search", { query, page: query === this.results?.query ? page : 1 });
  }

  request(action, params) {
    if (this.pending || !this.connected) return;
    const { send, requestId } = this.panel.inventory;
    this.pending = { type: this.key + "." + action, request_id: requestId(), ...params };
    this.requestFocus = this.browser.contains(document.activeElement) ? document.activeElement : null;
    this.status.textContent = action === "check" ? "" : "Loading " + this.label + "…";
    this.controls();
    if (!send(this.pending)) return this.finish("Unable to reach the console. Try again.");
    this.timer = setTimeout(() => this.finish(this.label + " did not respond. Try again."), action === "check" ? 32000 : 16000);
  }

  finish(message) {
    clearTimeout(this.timer);
    if (this.pending?.type === "vulhub.check" && message) {
      this.selected.compatibility = { state: "error", detail: message };
      message = "";
    }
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

  handleEvent(event, payload) {
    const request = this.pending;
    if (!request || payload.request_id !== request.request_id) return;
    if (event === "error") return this.finish(payload.detail);
    if (event === "compatibility" && request.type === "vulhub.check" && request.path === payload.path) {
      this.selected.compatibility = payload;
      return this.finish("");
    }
    if (event === "results" && request.type === this.key + ".search") {
      this.results = { ...request, ...payload };
      this.finish("");
      this.renderResults();
    } else if (event === "machine" && this.isVM && request.path === payload.path) {
      this.finish("");
      this.showDetail(payload);
    }
  }

  showList() {
    this.selected = null;
    if (this.isVM) this.panel.vm.controls();
    if (this.pending?.type === "vulhub.check") this.finish("");
    this.el("detail").hidden = true;
    this.el("list").hidden = false;
    if (this.pending) return;
    const { entries, query, total } = this.results;
    if (!entries.length) {
      this.status.textContent = this.isVM ? "No machines found. Try a different name or author."
        : "No labs found. Try a different software name, CVE or category.";
    } else {
      const title = this.isVM ? "Latest releases" : total + (total === 1 ? " lab" : " labs");
      this.status.textContent = query ? (this.isVM ? "Results" : title) + " for “" + query + "”" : title;
    }
  }

  renderResults() {
    this.showList();
    this.el("results").replaceChildren(...this.results.entries.map(entry => {
      const row = document.createElement("button");
      row.className = "inventory-button";
      row.textContent = entry.name;
      const byline = document.createElement("span");
      const labels = this.isVM ? [entry.author, entry.released] : [entry.app, ...entry.cve, ...entry.tags];
      byline.textContent = labels.filter(Boolean).join(" · ");
      row.append(byline);
      row.addEventListener("click", () => {
        this.lastRow = row;
        if (this.isVM) this.request("details", { path: entry.path });
        else this.showDetail(entry);
      });
      return row;
    }));
    this.el("pages").hidden = this.results.page === 1 && !this.results.has_next;
    this.el("page").textContent = "Page " + this.results.page;
    if (this.browser.getClientRects().length) this.query.scrollIntoView({ block: "nearest" });
  }

  showDetail(entry) {
    this.status.textContent = "";
    this.selected = entry;
    this.el("detail").hidden = false;
    this.el("list").hidden = true;
    this.el("name").textContent = entry.name;
    const size = this.isVM && entry.files.find(file => file["File size"])?.["File size"];
    this.setupHelp = this.isVM
      ? "Downloads and starts this third-party VM" + (size ? " (" + size + ")" : "") + " in VirtualBox 7. On Windows, WinGet installs VirtualBox if missing. Review any Windows prompts."
      : "";
    if (this.isVM) this.panel.vm.refresh();
    else if (!this.managedLab()) this.checkCompatibility();
    this.controls();
    const fields = this.el("fields");
    fields.replaceChildren();
    const add = (label, value) => {
      const term = document.createElement("dt");
      term.textContent = label;
      const description = document.createElement("dd");
      description.textContent = value || "Unknown";
      fields.append(term, description);
    };
    if (this.isVM) {
      add("Operating system", entry.os);
      add("Format", entry.format);
      add("DHCP", entry.dhcp);
      for (const file of entry.files) {
        for (const [key, value] of Object.entries(file)) add(key, value);
      }
      this.el("source").href = "https://www.vulnhub.com" + entry.path;
    } else {
      add("Software", entry.app);
      add("CVE", entry.cve.join(", ") || "None listed");
      add("Categories", entry.tags.join(", ") || "None listed");
      add("Catalog ID", entry.path);
      this.el("source").href = "https://github.com/vulhub/vulhub/tree/master/" + entry.path;
    }
    if (this.browser.getClientRects().length) this.el("name").focus();
  }
}
