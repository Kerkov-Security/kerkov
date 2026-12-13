class ProvingGroundPanel {
  constructor(inventory) {
    this.inventory = inventory;
    this.rows = new Map();
    this.power = new LabControls(inventory, this.rows);
    this.catalogs = {
      vulnhub: new LabCatalog(this, "vh", "VulnHub"),
      vulhub: new LabCatalog(this, "vl", "Vulhub"),
    };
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
    document.getElementById("vh-saved").hidden = !list.childElementCount;
    this.power.snapshot();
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

class LabCatalog {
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
      if (row && link.managed && item?.entry.tags?.includes(tag)) return { row, item, link };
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

  controls() {
    this.open.disabled = !this.connected && this.browser.hidden;
    const disabled = !this.connected || !!this.pending;
    const power = this.panel.power;
    const installed = this.managedLab();
    const restart = installed && power.canStart(installed.link);
    if (this.selected) {
      this.el("setup-help").textContent = restart
        ? "Starts the saved lab without downloading another copy. On Windows, WinGet can install a missing runtime."
        : installed ? "Already set up for this engagement. Use My Labs to check the machine or change its power state."
          : this.setupHelp;
    }
    this.setup.disabled = disabled || !!power.pending || !this.panel.inventory.canWrite() || !this.selected ||
      !!(restart && (!power.enabled || power.transitions.has(installed.item.id) ||
        this.panel.inventory.editing?.entryId === installed.item.id));
    this.setup.textContent = restart ? "Start" : installed ? "View in My Labs" :
      power.pending?.selection?.path === this.selected?.path && this.selected ? "Setting up…" : "Set up & Start";
    this.el("search").querySelector("button").disabled = disabled;
    this.el("prev").disabled = disabled || !(this.results?.page > 1);
    this.el("next").disabled = disabled || !this.results?.has_next;
    for (const row of this.el("results").children) row.disabled = disabled;
  }

  search(page = 1) {
    const query = this.query.value.trim();
    this.request("search", { query, page: query === this.results?.query ? page : 1 });
  }

  request(action, params) {
    if (this.pending || !this.connected) return;
    const { send, requestId } = this.panel.inventory;
    this.pending = { type: this.key + "." + action, request_id: requestId(), ...params };
    this.requestFocus = this.browser.contains(document.activeElement) ? document.activeElement : null;
    this.status.textContent = "Loading " + this.label + "…";
    this.controls();
    if (!send(this.pending)) return this.finish("Unable to reach the console. Try again.");
    this.timer = setTimeout(() => this.finish(this.label + " did not respond. Try again."), 16000);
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

  handleEvent(event, payload) {
    const request = this.pending;
    if (!request || payload.request_id !== request.request_id) return;
    if (event === "error") return this.finish(payload.detail);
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
      : "Downloads and starts a supported single-image lab without publishing host ports. On Windows, Kerkov opens Docker Desktop or installs it with WinGet if missing. Review any Windows prompts.";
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
