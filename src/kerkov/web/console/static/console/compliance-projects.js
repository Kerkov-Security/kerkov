/* Upstream projects are prepared through the shared approved tool workflow. */
class ComplianceProjects {
  constructor(host) {
    this.host = host;
    this.inventory = host.inventory;
    this.catalog = JSON.parse(host.el("compliance-project-catalog").textContent);
    this.cache = new Map();
    this.requests = new Map();
    this.sequence = 0;
    this.context = null;
    this.selected = null;
    this.urlEdited = false;
    this.validated = null;
    this.ready = null;
    this.cacheError = false;
    this.preparation = null;
    host.el("compliance-project-validate").addEventListener("click", () => this.select(host.el("compliance-project-url").value.trim()));
    host.el("compliance-project-prepare").addEventListener("click", () => this.prepare(this.cacheError));
    host.el("compliance-project-retry").addEventListener("click", () => this.checkSelection());
    host.el("compliance-project-refresh").addEventListener("click", () => this.refresh());
    host.el("compliance-project-update").addEventListener("click", () => this.prepare(true));
    host.el("compliance-project-cancel-update").addEventListener("click", () => {
      this.validated = null;
      this.showReady();
      this.render();
    });
    host.el("compliance-profile-options").addEventListener("toggle", () => host.updatePrimaryAction());
    host.el("compliance-project-url").addEventListener("input", () => {
      this.deselect();
      this.urlEdited = true;
      if (host.baselineId === "remote") host.field("profile").value = "";
      host.renderSelection();
    });
    host.el("compliance-project-url").addEventListener("keydown", event => {
      if (event.key === "Enter") { event.preventDefault(); this.select(event.target.value.trim()); }
    });
    this.render();
  }

  status(text) {
    this.host.text("compliance-project-status", text);
    if (this.autoScan) this.autoScan.card.status.textContent = text;
  }
  reset() {
    for (const request of this.requests.values()) clearTimeout(request.timer);
    this.requests.clear();
    this.cache.clear();
    this.context = null;
    this.preparation = null;
    this.deselect();
    this.host.el("compliance-project-url").value = "";
    this.host.text("compliance-project-detail", "");
    this.status("Choose a community profile or validate a public GitHub URL.");
  }

  deselect() {
    if (this.autoScan) this.host.finishAssessmentCard("Profile changed. Automatic fixes cancelled.");
    if (this.host.pendingAssessment?.projectSequence != null) this.host.stopAssessmentSetup("");
    this.sequence += 1;
    this.selected = null;
    this.urlEdited = false;
    this.validated = null;
    this.ready = null;
    this.cacheError = false;
    this.host.el("compliance-project-source").open = false;
    this.render();
  }

  sync() {
    if (!this.inventory.connected || !this.inventory.contextId || this.context === this.inventory.contextId) return;
    this.context = this.inventory.contextId;
    this.request("compliance.projects");
  }

  request(type, url = null, { notice = null, refresh = false, expectedCommit } = {}) {
    const id = this.inventory.requestId();
    const request = { type, url, notice, refresh, expectedCommit, sequence: this.sequence, context: this.inventory.contextId };
    this.requests.set(id, request);
    if (!this.inventory.send({ type, request_id: id, context_id: request.context, ...(url ? { url } : {}) })) {
      this.requests.delete(id);
      const detail = "Project request could not be sent. Reconnect and retry.";
      this.status(detail);
      if (type !== "compliance.projects") this.stopSetup(detail);
    } else request.timer = setTimeout(() => {
      if (!this.requests.delete(id) || request.context !== this.inventory.contextId || request.sequence !== this.sequence) return;
      const detail = "Project request timed out. Retry when connected.";
      this.status(detail);
      if (type !== "compliance.projects") this.stopSetup(detail);
      this.host.setState();
    }, 45000);
    this.render();
  }

  stopSetup(detail) {
    if (this.autoScan) this.host.finishAssessmentCard(detail);
    else this.host.stopAssessmentSetup(detail);
  }

  select(url, autoScan = null) {
    if (!url || !this.inventory.connected || this.preparation) return;
    this.deselect();
    if (autoScan) {
      this.autoScan = { ...autoScan, url, commit: this.cache.get(url)?.commit };
      this.host.assessmentCard = autoScan.card;
    }
    this.selected = url;
    this.host.el("compliance-project-url").value = url;
    this.host.baselineId = "remote";
    this.host.field("profile").value = "";
    this.host.renderBaselines();
    this.host.renderSelection();
    this.host.text("compliance-project-detail", "");
    this.checkSelection();
  }

  continueAutoScan(error) {
    const pending = this.autoScan;
    if (!pending || this.selectionPending()) return;
    const { card, role, resourceId, scan, sameEndpoint, url } = pending;
    const canStart = () => this.autoScan === pending && card.article.isConnected &&
      card.context === this.inventory.contextId && this.inventory.canWrite() && !this.host.readiness.blockers.length &&
      this.selected === url && sameEndpoint();
    const cancel = detail => this.host.finishAssessmentCard(detail || "Automatic fixes cancelled. Review the profile in Compliance.");
    if (error || !canStart()) return cancel(error);
    if (this.ready) {
      if (this.ready.url !== url || !pending.commit || this.ready.commit !== pending.commit) {
        return cancel("The profile revision changed. Review the new copy in Compliance before scanning.");
      }
      this.autoScan = null;
      card.summary.replaceChildren();
      this.host.launch({
        action: "assess", resource_id: resourceId, scan: { ...scan, profile: this.ready.profile },
      }, this.selectedName(), role);
      return;
    }
    if (!this.validated?.commit || this.validated.refresh || this.validated.url !== url) return cancel();
    const commit = this.validated.commit;
    card.status.textContent = "Review the profile revision and dependencies before downloading and scanning.";
    card.summary.append(this.host.node("pre", "compliance-fix-source", this.host.el("compliance-project-detail").textContent));
    const prepare = this.host.assessmentButton(card, "Download, scan & fix automatically", () => {
      if (!canStart() || this.validated?.commit !== commit) return cancel();
      pending.commit = commit;
      card.controls.replaceChildren();
      if (!this.prepare(false)) cancel();
    });
    card.controls.replaceChildren(prepare, this.host.assessmentButton(card, "Cancel", () => cancel()));
    this.host.setCardPrimary(card, prepare);
    card.moveToLatest();
  }

  selectedName() {
    return this.catalog.find(item => item.url === this.selected)?.name
      || this.validated?.name || this.ready?.name || "Community profile";
  }

  selectionPending() {
    return Array.from(this.requests.values()).some(request =>
      request.sequence === this.sequence && request.type !== "compliance.projects");
  }

  checkSelection() {
    const url = this.selected;
    if (!url || this.selectionPending() || this.preparation) return;
    const cached = this.cache.has(url) && !this.cacheError;
    this.status(cached ? "Checking the downloaded copy…" : "Validating repository URL and profile metadata…");
    this.request(cached ? "compliance.project.cached" : "compliance.project.validate", url, { refresh: this.cacheError });
  }

  refresh() {
    if (!this.selected || this.preparation || !this.inventory.canWrite()) return;
    this.validated = null;
    this.status("Checking the upstream revision and its dependencies…");
    this.request("compliance.project.validate", this.selected, { refresh: true });
  }

  prepare(refresh) {
    if (!this.selected || this.preparation || !this.inventory.canWrite() || !this.validated?.commit || refresh !== this.validated.refresh) return;
    const request = { url: this.selected, refresh, commit: this.validated.commit };
    const id = this.inventory.startWorkflow("Prepare profile project", null, request, !!this.host.assessmentCard);
    if (!id) { this.status("Wait for current work to finish and check the console connection."); return; }
    this.preparation = {
      id, url: this.selected, sequence: this.sequence, context: this.inventory.contextId,
      refresh, commit: request.commit, previousCommit: this.ready?.commit ?? null,
    };
    this.host.workflowId = id;
    this.host.el("compliance-workflow-output").textContent = "";
    this.status(refresh ? "Refreshing the project; the previous copy stays available until preparation succeeds…" : "Downloading and preparing the project. Review the tool approval to continue…");
    this.render();
    this.host.setState();
    return true;
  }

  revision(project) {
    return `v${project.version || "unknown"} · ${project.ref ? project.ref + " · " : ""}${project.commit.slice(0, 7)}`;
  }

  dependencyLines(entries, parent = "") {
    return entries.flatMap(entry => {
      const name = parent + entry.name;
      return [name + " · " + entry.git + " @ " + entry.ref, ...this.dependencyLines(entry.dependencies || [], name + " / ")];
    });
  }

  showReady(notice) {
    if (!this.ready) return;
    this.host.el("compliance-project-source").open = false;
    this.status(notice || "Ready. This downloaded copy is reused until you choose to update it.");
    const dependencies = this.ready.dependency_sources
      ? this.dependencyLines(this.ready.dependency_sources)
      : (this.ready.dependencies || []).map(entry => entry.name + " @ " + entry.cache_key);
    this.host.text("compliance-project-detail", [
      this.ready.name + " · " + this.revision(this.ready),
      this.ready.url,
      "Commit " + this.ready.commit,
      ...(dependencies.length ? dependencies : ["No dependencies"]),
    ].join("\n"));
  }

  handleWorkflowEvent(type, payload) {
    if (!this.preparation) return;
    if (type === "tool.result" && payload.name === "compliance_profile") {
      this.preparation.succeeded = payload.success === true;
      this.preparation.error = payload.success ? null : payload.error || "Preparation failed.";
    } else if (type === "error") {
      this.preparation.error = payload.detail || "Preparation failed.";
    }
  }

  handle(type, payload) {
    if (["compliance.projects", "compliance.project.validate", "compliance.project.cached"].includes(type)) {
      const request = this.requests.get(payload.request_id);
      if (!request || request.type !== type || request.context !== this.inventory.contextId || payload.context_id !== request.context) return;
      this.requests.delete(payload.request_id);
      clearTimeout(request.timer);
      if (type === "compliance.projects") {
        if (payload.projects) this.cache = new Map(payload.projects.map(record => [record.url, record]));
        if (payload.custom_profiles) {
          this.host.builder.replace(payload.custom_profiles);
          this.host.renderSelection();
        }
        this.render();
        return;
      }
      if (request.sequence !== this.sequence || this.selected !== request.url || this.host.baselineId !== "remote") return;
      if (payload.detail) {
        if (!request.refresh) {
          this.ready = null;
          this.validated = null;
          this.cacheError = type === "compliance.project.cached";
          this.host.field("profile").value = "";
        }
        this.status(payload.detail);
      } else if (payload.validated) {
        this.validated = { ...payload.validated, refresh: request.refresh };
        this.selected = payload.validated.url;
        this.host.el("compliance-project-url").value = this.selected;
        const upstream = payload.validated;
        if (request.refresh && this.ready?.commit === upstream.commit) {
          this.validated = null;
          this.showReady(`Up to date with ${upstream.ref || "upstream"} (${upstream.commit.slice(0, 7)}). Nothing to download.`);
        } else {
          this.host.el("compliance-project-source").open = true;
          this.status(this.cacheError
            ? "Review the revision and dependencies before replacing the downloaded profile."
            : request.refresh
            ? "Update available. Review the revision and dependencies before updating."
            : "Review the revision and dependencies below. Preparing the profile does not start a scan.");
          const installed = this.ready;
          const oldDependencies = installed?.dependency_sources
            ? this.dependencyLines(installed.dependency_sources)
            : (installed?.dependencies || []).map(entry => `${entry.name} @ ${entry.cache_key}`);
          const newDependencies = this.dependencyLines(upstream.dependencies || []);
          this.host.text("compliance-project-detail", [
            ...(request.refresh && installed ? [
              "Installed · " + this.revision(installed),
              ...oldDependencies,
              "",
            ] : []),
            (request.refresh ? "Upstream · " : upstream.name + " · ") + this.revision(upstream),
            upstream.url,
            "Commit " + upstream.commit,
            ...(newDependencies.length ? newDependencies : ["No dependencies"]),
            ...(request.refresh && installed ? ["Your current copy stays in use if the update fails."] : []),
          ].join("\n"));
        }
        if (!request.refresh && !this.cacheError && this.cache.has(this.selected)) this.request("compliance.project.cached", this.selected);
      } else if (payload.project && request.expectedCommit !== undefined &&
        payload.project.commit !== request.expectedCommit) {
        this.ready = null;
        this.validated = null;
        this.cacheError = true;
        this.cache.delete(request.url);
        this.host.field("profile").value = "";
        this.status(request.notice || "The cached revision changed. Review the source and prepare it again.");
      } else if (payload.project) {
        this.cacheError = false;
        this.ready = payload.project;
        this.cache.set(payload.project.url, payload.project);
        this.host.field("profile").value = payload.project.profile;
        this.showReady(request.notice ? `${request.notice} The ready copy shown below is available.` : null);
      } else {
        this.cache.delete(request.url);
        this.cacheError = false;
        this.ready = null;
        this.status(request.notice || (this.validated?.commit
          ? "Review the revision and choose Download & prepare."
          : "The downloaded copy is missing. Choose Check profile again to review the source."));
      }
      this.host.renderSelection();
      this.continueAutoScan(request.notice || payload.detail);
    }
    if (["user.message.complete", "user.message.rejected"].includes(type) && payload.message_id === this.preparation?.id) {
      const finished = this.preparation;
      this.preparation = null;
      if (finished.context === this.inventory.contextId && finished.sequence === this.sequence && this.selected === finished.url) {
        this.status(payload.stopped ? "Preparation stopped. Checking the previous ready copy…" : "Checking the prepared project copy…");
        const notice = payload.stopped ? "Preparation stopped."
          : type === "user.message.rejected" ? payload.detail
          : finished.error || (finished.succeeded ? null : "No prepared copy was returned.");
        if (!notice && this.autoScan && this.inventory.hasWaitingMessage()) {
          this.host.finishAssessmentCard("Automatic fixes stopped for your queued message. Review the prepared profile in Compliance before scanning.");
        }
        if (finished.refresh) {
          // A successful refresh can retire the path of the previously verified copy.
          this.validated = null;
          this.ready = null;
          this.host.field("profile").value = "";
        }
        this.request("compliance.project.cached", finished.url, {
          notice,
          expectedCommit: notice ? finished.previousCommit : finished.commit,
        });
      }
      this.host.setState();
    }
  }

  primaryAction() {
    const action = name => this.host.el("compliance-project-" + name);
    if (!action("retry").hidden) return action("retry");
    if (!action("prepare").hidden) return action("prepare");
    if (this.host.el("compliance-advanced").open && this.host.el("compliance-profile-options").open) {
      if (this.urlEdited && action("url").value.trim()) return action("validate");
      if (!action("update").hidden) return action("update");
    }
    return null;
  }

  render() {
    const sort = this.host.el("compliance-profile-sort").value;
    const profiles = this.catalog.slice();
    if (sort !== "default") {
      const compare = new Intl.Collator("en", { numeric: true, sensitivity: "base" }).compare;
      profiles.sort((a, b) => (sort === "os" && compare(a.platform, b.platform)) || compare(a.name, b.name));
    }
    this.host.el("compliance-projects").replaceChildren(...profiles.map(item => {
      const button = this.host.node("button", "compliance-baseline", "");
      button.type = "button";
      button.dataset.complianceProject = item.id;
      button.dataset.profileSource = "community";
      if (item.goal) button.dataset.goal = item.goal;
      const selected = item.openscap ? item.id === this.host.baselineId
        : item.url === this.selected && this.host.baselineId === "remote";
      button.setAttribute("aria-pressed", String(selected));
      const cached = this.cache.get(item.url);
      const detail = item.openscap ? "OpenSCAP assessment" : cached ? `Downloaded · ${this.revision(cached)}` : "Not downloaded · assessment profile";
      button.append(this.host.node("span", "compliance-baseline-meta", `${item.publisher} · ${item.platform}`), this.host.node("strong", "", item.name), this.host.node("span", "", item.description), this.host.node("span", "compliance-baseline-count", detail));
      button.disabled = item.openscap ? !this.inventory.canWrite() : !this.inventory.connected || !!this.preparation;
      button.addEventListener("click", () => item.openscap ? this.host.selectScapPreset(item.id) : this.select(item.url));
      return button;
    }));
    this.host.filterProfiles();
    const preset = this.catalog.find(item => item.openscap && item.id === this.host.baselineId);
    this.host.el("compliance-project-summary").hidden = !preset && (this.host.baselineId !== "remote" || !this.selected);
    if (preset) {
      const source = preset.release === "latest"
        ? "New scans check for the latest stable release every six hours. The first download is about 210 MB. Fixes and rescans use the saved release."
        : "The first scan downloads and verifies the distribution package. Later scans reuse it.";
      this.status(`${source} Use root or noninteractive sudo for fixes.`);
      this.host.text("compliance-project-detail", [
        `${preset.publisher} · SCAP Security Guide ${preset.release}`,
        preset.url,
        preset.filename,
        preset.openscap.profile_id,
        ...(preset.coverage ? [preset.coverage] : []),
        preset.openscap.sha256 ? "Datastream SHA-256 " + preset.openscap.sha256 : "The scan records the verified release and file digests.",
      ].join("\n"));
    }
    const pending = this.selectionPending();
    this.host.el("compliance-project-url").disabled = !this.inventory.connected || !!this.preparation;
    this.host.el("compliance-project-validate").disabled = !this.inventory.connected || pending || !!this.preparation;
    const needsProfile = this.host.baselineId === "remote" && this.selected && !this.ready;
    const prepare = this.host.el("compliance-project-prepare");
    const retry = this.host.el("compliance-project-retry");
    const validated = this.validated?.commit && this.validated.refresh === this.cacheError;
    prepare.hidden = !needsProfile || (!validated && !pending && !this.preparation);
    prepare.disabled = prepare.hidden || !this.inventory.canWrite() || !validated || pending || !!this.preparation || !!this.host.pendingAssessment;
    prepare.textContent = this.preparation ? "Preparing profile…" : pending ? "Checking profile…"
      : this.cacheError ? "Replace cached profile" : "Download & prepare";
    retry.hidden = !needsProfile || !prepare.hidden;
    retry.disabled = !this.inventory.connected || !!this.host.pendingAssessment;
    const checking = this.host.el("compliance-project-refresh");
    const update = this.host.el("compliance-project-update");
    const cancel = this.host.el("compliance-project-cancel-update");
    const updateAvailable = !!this.ready && !!this.validated?.refresh;
    checking.hidden = updateAvailable || !this.ready;
    checking.disabled = !this.inventory.canWrite() || pending || !!this.preparation;
    update.hidden = cancel.hidden = !updateAvailable;
    update.disabled = cancel.disabled = checking.disabled;
    if (updateAvailable) update.textContent = `Update to ${this.validated.commit.slice(0, 7)}`;
    if (this.host.projects) this.host.updatePrimaryAction();
  }
}
