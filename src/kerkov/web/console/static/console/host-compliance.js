/* Compliance actions use the shared conversation, execution and approval loop. */
const COMPLIANCE_SSH_FIELDS = ["user", "port", "private_key_file", "known_hosts_file"];
const COMPLIANCE_PYTHON_NOTICE = "Apply can install missing Python 3 on supported hosts.";
const COMPLIANCE_EXPORT_MAX_BYTES = 16 * 1024 * 1024;
// The server slices every 64 Ki code points. ASCII produces the most parts.
const COMPLIANCE_EXPORT_MAX_PARTS = COMPLIANCE_EXPORT_MAX_BYTES / (64 * 1024);
class HostCompliance {
  constructor(inventory) {
    this.inventory = inventory;
    this.form = this.el("compliance-form");
    this.baselines = JSON.parse(this.el("compliance-baseline-catalog").textContent);
    this.selectedId = null;
    this.selectedIdentity = null;
    this.chosenHostIdentity = null;
    this.assessmentCard = null;
    this.recommendation = null;
    this.baselineId = this.baselines[0].id;
    this.run = null;
    this.workflowId = null;
    this.workflowError = null;
    this.readiness = { blockers: [], mode_notice: null };
    this.dockerRequest = null;
    this.dockerFeedback = null;
    this.accessRequest = null;
    this.accessRefreshAgain = false;
    this.accessTimer = null;
    this.accessCandidates = [];
    this.accessTruncated = false;
    this.pendingAssessment = null;
    this.accessDirty = false;
    this.accessSource = null;
    this.sshReview = null;
    this.records = new Map();
    this.previewCards = new Map();
    this.cardActions = new WeakMap();
    this.savedRun = null;
    this.defaultFilterRunId = null;
    this.autoShowHistory = true;
    this.assessmentOf = null;
    this.scapRequest = null;
    this.ansibleAvailable = null;
    this.ansibleSupported = null;
    this.ansibleCheckError = "";
    this.historyContext = null;
    this.controlRequest = null;
    this.evidenceRequest = null;
    this.evidenceTimer = null;
    this.warningLogId = null;
    this.exportRequest = null;
    this.exportTimer = null;
    this.controlTimer = null;
    this.controlsRequest = null;
    this.controlsKey = null;
    this.controlsRetryDeadline = 0;
    this.controlsResult = null;
    this.controlsPage = 1;
    this.el("compliance-customize").addEventListener("click", () => {
      this.openSettings(this.field("user"));
      this.el("compliance-customize-heading").focus();
    });
    this.el("compliance-customize-done").addEventListener("click", () => {
      this.el("compliance-advanced").open = false;
      this.el("compliance-customize").focus();
    });
    this.el("compliance-advanced").addEventListener("toggle", () => {
      this.el("compliance-customize").setAttribute("aria-expanded", String(this.el("compliance-advanced").open));
      this.updatePrimaryAction();
    });
    this.el("compliance-openscap").addEventListener("toggle", () => this.updatePrimaryAction());
    this.el("compliance-profile-search").addEventListener("input", () => this.filterProfiles());
    this.el("compliance-profile-sort").addEventListener("change", () => this.projects.render());
    this.el("compliance-profile-source").addEventListener("change", () => this.filterProfiles());
    this.el("compliance-profile-settings").addEventListener("click", event => {
      if (!event.target.closest(".compliance-baseline, #compliance-auto")) return;
      const heading = this.el("compliance-launch-heading");
      heading.focus({ preventScroll: true });
      // On narrow screens the ready profile can add a row below the fold.
      const block = window.matchMedia("(max-width: 1050px)").matches ? "center" : "nearest";
      heading.closest(".compliance-launch").scrollIntoView({ block });
    });
    this.el("compliance-profile-clear").addEventListener("click", () => {
      this.resetProfileFilters();
      this.filterProfiles();
      this.el("compliance-profile-search").focus();
    });
    this.el("compliance-complete-settings").addEventListener("click", () => {
      const missing = this.assessmentFields().find(name => !this.fieldComplete(name));
      if (!missing) return;
      const field = missing === "scap_sha256" ? this.el("compliance-scap-inspect") : this.field(missing);
      this.openSettings(field);
      field.focus();
    });
    this.el("compliance-controls-clear").addEventListener("click", () => {
      this.filterByOutcome("all");
      this.el("compliance-control-search").focus();
    });
    this.el("compliance-new-failures").addEventListener("click", () => {
      this.filterByOutcome("new_failure");
      this.el("compliance-control-filter").focus();
      if (window.matchMedia("(max-width: 760px)").matches) this.el("compliance-run-review").scrollIntoView({ block: "start" });
    });
    this.el("compliance-setup").addEventListener("toggle", () => {
      const setup = this.el("compliance-setup");
      this.text("compliance-setup-label", setup.open ? "Close setup" : "Edit setup");
      if (setup.open && this.savedRun && !this.workflowId && setup.dataset.record !== this.savedRun.id) {
        setup.dataset.record = this.savedRun.id;
        this.restoreSettings(this.savedRun);
      }
      this.updateSetupSummary(setup.open ? null : this.savedRun);
      this.setState();
    });
    this.el("compliance-control-search").addEventListener("input", () => this.renderControlRows());
    this.el("compliance-control-filter").addEventListener("change", () => this.renderControlRows());
    for (const id of ["compliance-control-impact", "compliance-control-sort", "compliance-page-size"]) {
      this.el(id).addEventListener("change", () => this.renderControlRows());
    }
    this.el("compliance-page-previous").addEventListener("click", () => this.stepControlsPage(-1));
    this.el("compliance-page-next").addEventListener("click", () => this.stepControlsPage(1));
    this.el("compliance-controls-retry").addEventListener("click", () => {
      this.el("compliance-controls").closest("[role=region]").focus();
      this.controlsKey = null;
      this.renderControlRows(this.controlsPage);
    });
    this.el("compliance-control-close").addEventListener("click", () => this.el("compliance-control-drawer").close());
    this.el("compliance-control-drawer").addEventListener("close", () => {
      if (this.el("compliance-control-drawer").open) return;
      this.controlRequest = null;
      clearTimeout(this.controlTimer);
      this.el("compliance-control-detail").replaceChildren();
    });
    for (const format of ["html", "json"]) this.el(`compliance-export-${format}`).addEventListener("click", () => this.exportReport(format));
    this.el("compliance-history-refresh").addEventListener("click", () => this.refreshHistory());
    this.el("compliance-reassess").addEventListener("click", () => {
      if (this.canRestartAssessment(this.savedRun)) {
        this.restartAssessment(this.savedRun, this.el("compliance-status"));
      } else this.restoreSettings(this.savedRun, true);
    });
    this.el("compliance-result-preview").addEventListener("click", () => this.reviewFixes(this.savedRun));
    this.el("compliance-result-automatic").addEventListener("click", () => this.previewScapFixes(this.savedRun, null, null, true));
    this.el("compliance-ask").addEventListener("click", () => {
      const question = this.savedRun?.assessment_question;
      if (!this.inventory.canWrite() || !question || this.el("compliance-ask").hidden) return;
      const error = this.inventory.draftAssessmentQuestion(question);
      if (error) this.text("compliance-status", error);
      else this.inventory.showView("conversation", false);
    });
    this.el("compliance-review-apply").addEventListener("click", () => this.reviewPreview(this.savedRun));
    this.form.addEventListener("submit", event => event.preventDefault());
    this.el("compliance-scap-inspect").addEventListener("click", () => this.inspectDatastream());
    this.el("compliance-scap-recheck").addEventListener("click", () => {
      if (!this.inventory.canWrite() || !this.ansibleBlocked() || this.scapRequest) return;
      this.ansibleCheckError = "";
      this.requestScap("compliance.ansible.check");
    });
    this.field("scap_datastream").addEventListener("keydown", (event) => {
      if (event.key !== "Enter") return;
      event.preventDefault();
      this.inspectDatastream();
    });
    this.field("scap_profile_id").addEventListener("change", () => this.updateScapProfileId());
    this.el("compliance-project-url").addEventListener("keydown", event => {
      if (event.key === "Enter") event.preventDefault();
    });
    this.form.addEventListener("input", (event) => {
      if (event.target.name === "scap_datastream") {
        this.resetScap();
        this.setState();
        return;
      }
      if (event.target.name === "inputs_file") this.setState();
      if (COMPLIANCE_SSH_FIELDS.includes(event.target.name) || event.target.name === "sudo") {
        this.clearRecommendationStatus();
        this.stopAssessmentSetup("");
        this.accessDirty = true;
        this.accessSource = null;
        this.text("compliance-access-status", this.hasSshAccess()
          ? "Connection details entered. Authentication is checked when the workflow runs."
          : "Complete the missing connection details.");
        this.el("compliance-access-choice").hidden = !this.accessCandidates.length;
        this.setState();
      }
      this.connectionSummary();
    });
    this.el("compliance-access-refresh").addEventListener("click", () => this.requestAccess(true));
    this.el("compliance-access-find").addEventListener("click", () => this.findAccess());
    this.el("compliance-access-select").addEventListener("change", (event) => {
      const candidate = this.accessCandidates.find(item => String(item.id) === event.target.value);
      if (candidate) {
        this.finishAssessmentCard(`Endpoint selected. Choose ${this.assessmentAction()} to continue.`);
        this.selectEndpoint(candidate);
      }
    });
    for (const button of this.form.querySelectorAll("[data-compliance-action]")) {
      button.addEventListener("click", () => {
        if (button.dataset.complianceAction === "assess") this.scanHost();
        else this.start("preview");
      });
    }
    this.el("compliance-host").addEventListener("change", (event) => {
      this.selectResource(Number(event.target.value));
    });
    this.el("compliance-add-asset").addEventListener("click", () => {
      if (!this.inventory.canWrite()) return;
      this.inventory.showView("inventory");
      this.inventory.openForm(null, {
        section: "assets",
        kind: "ip",
        onSaved: id => {
          if (this.selectResource(id)) this.el("compliance-host").focus();
        },
      });
    });
    this.el("compliance-welcome").addEventListener("click", () => this.inventory.showView("compliance"));
    this.el("compliance-run-details").addEventListener("toggle", () => this.updatePrimaryAction());
    this.el("compliance-open-conversation").addEventListener("click", () => {
      if (!this.canReviewWarnings()) return this.inventory.showView("conversation");
      const record = this.savedRun;
      this.reviewPreview(record);
      const card = this.previewCards.get(record.id);
      if (!card?.apply?.isConnected) return;
      card.warningsReviewed = true;
      this.setCardPrimary(card, ...card.controls.children);
      this.updatePrimaryAction();
    });
    this.builder = new ComplianceProfileBuilder(this);
    this.fixes = new ComplianceFixLibrary(this);
    const benchmark = this.el("compliance-auto-goal");
    this.el("compliance-auto").addEventListener("click", () => {
      if (["all", "other"].includes(benchmark.value)) benchmark.value = "hardening";
      this.chooseBenchmark();
    });
    benchmark.addEventListener("change", () => this.chooseBenchmark());
    this.projects = new ComplianceProjects(this);
    this.guide = new AssessmentGuide(this);
    this.renderBaselines();
    this.renderSelection();
  }

  el(id) { return document.getElementById(id); }
  field(name) { return this.form.elements.namedItem(name); }
  host() {
    const host = this.inventory.entries.get(this.selectedId);
    return host && ["ip", "domain"].includes(host.entry.kind) ? host : null;
  }
  baseline() { return this.baselines.find(item => item.id === this.baselineId); }
  text(id, value) {
    this.el(id).textContent = value;
    if (id === "compliance-status") this.recommendationOutcome = null;
    const card = this.run?.card || this.assessmentCard;
    if (id === "compliance-status" && value && card) card.status.textContent = value;
  }
  node(tag, className, text) {
    const node = document.createElement(tag);
    node.className = className;
    node.textContent = text;
    return node;
  }

  reset() {
    this.guide.dismiss("Engagement changed.");
    this.clearDockerCheck();
    if (this.run && this.run.action !== "assess") this.finishWorkflowCard(this.run.card, "Engagement changed.");
    this.finishAssessmentCard("Assessment setup ended when the engagement changed.");
    this.previewCards.clear();
    this.chosenHostIdentity = null;
    this.el("compliance-profile-search").value = "";
    this.el("compliance-profile-source").value = "all";
    this.baselineId = this.baselines[0].id;
    this.projects.reset();
    this.builder.reset();
    this.fixes.reset();
    this.recommendation = null;
    this.el("compliance-auto-goal").value = "all";
    this.el("compliance-control-impact").value = "all";
    this.el("compliance-control-sort").value = "priority";
    this.closeReviewRequests();
    this.el("compliance-control-search").value = "";
    this.el("compliance-control-filter").value = "all";
    this.el("compliance-setup").open = true;
    this.el("compliance-advanced").open = false;
    delete this.el("compliance-setup").dataset.record;
    this.el("compliance-run-details").open = false;
    this.el("compliance-run-details").hidden = true;
    this.el("compliance-history-details").hidden = true;
    this.el("compliance-history-details").open = false;
    this.records.clear();
    this.savedRun = null;
    this.autoShowHistory = true;
    this.defaultFilterRunId = null;
    this.historyContext = null;
    this.assessmentOf = null;
    this.el("compliance-run-review").hidden = true;
    this.el("compliance-history").replaceChildren();
    this.resetAccess();
    this.form.reset();
    this.ansibleAvailable = null;
    this.ansibleSupported = null;
    this.resetScap();
    this.selectedId = null;
    this.selectedIdentity = null;
    this.run = null;
    this.workflowId = null;
    this.el("compliance-connection").open = false;
    this.el("compliance-result").hidden = true;
    this.el("compliance-workflow-details").hidden = true;
    this.el("compliance-workflow-output").textContent = "";
    this.renderHosts();
    this.renderBaselines();
    this.renderSelection();
    this.text("compliance-status", "");
  }

  selectResource(id, navigate = true, chosen = navigate) {
    let entry = this.inventory.entries.get(id);
    if (!entry || !["ip", "domain"].includes(entry.entry.kind) || (navigate && !this.inventory.canWrite())) return;
    entry = this.hosts().find(row => row.entry.kind === entry.entry.kind && row.entry.value === entry.entry.value) || entry;
    const identity = JSON.stringify([this.inventory.contextId, entry.id, entry.entry.kind, entry.entry.value]);
    const switching = identity !== this.selectedIdentity;
    if (chosen) this.chosenHostIdentity = identity;
    if (navigate && this.assessmentCard && !this.workflowId && !this.pendingAssessment) {
      this.finishAssessmentCard(`Host selected. Choose ${this.assessmentAction()} to continue.`);
    }
    if (navigate && this.savedRun) {
      this.el("compliance-setup").dataset.record = this.savedRun.id;
    }
    if (switching) {
      if (this.pendingAssessment) this.stopAssessmentSetup(`Host changed. Choose ${this.assessmentAction()} to continue.`);
      this.assessmentOf = null;
      this.resetAccess();
      this.resetHostSettings(chosen);
      this.el("compliance-connection").open = false;
      this.text("compliance-status", "");
      if (navigate || (this.savedRun && this.savedRun.request.scan.host !== entry.entry.value && !this.run)) {
        this.openHostSetup();
      }
    }
    this.selectedId = entry.id;
    this.selectedIdentity = identity;
    this.renderHosts();
    this.renderSelection();
    this.requestAccess();
    if (navigate) this.inventory.showView("compliance");
    return true;
  }

  setupSsh(id) {
    if (!this.selectResource(id)) return;
    const user = this.field("user");
    this.openSettings(user);
    const field = this.mustChooseEndpoint() ? this.el("compliance-access-select") : user;
    field.focus({ preventScroll: true });
    field.scrollIntoView({ block: "center" });
  }

  resetHostSettings(keepBenchmark) {
    const profile = this.field("profile").value;
    const path = this.field("scap_datastream").value;
    const sha256 = this.field("scap_sha256").value;
    const profileId = this.field("scap_profile_id").value;
    const profiles = Array.from(this.field("scap_profile_id").options)
      .filter(option => option.value)
      .map(option => ({ id: option.value, title: option.text }));
    this.form.reset();
    this.resetScap();
    if (!keepBenchmark) return;
    if (this.baselineId === "custom") this.field("profile").value = profile;
    if (this.baselineId === "remote") this.field("profile").value = this.projects.ready?.profile || "";
    if (this.isOpenScap()) {
      this.field("scap_datastream").value = path;
      this.field("scap_sha256").value = sha256;
      this.setScapProfiles(profiles, profileId);
    }
  }

  openHostSetup() {
    this.autoShowHistory = false;
    this.savedRun = null;
    this.closeReviewRequests();
    this.el("compliance-setup").open = true;
    this.el("compliance-advanced").open = false;
    this.el("compliance-result").hidden = true;
    this.el("compliance-run-review").hidden = true;
    this.el("compliance-run-details").hidden = true;
    this.el("compliance-run-details").open = false;
    this.el("compliance-workflow-details").hidden = true;
    this.el("compliance-workflow-output").textContent = "";
  }

  recordMatchesHost(record) {
    return !!record && record.request.scan.host === this.host()?.entry.value;
  }

  snapshot(engagementId) {
    this.projects.sync();
    // Resume clears inventory under its new context before the workspace opens.
    if (engagementId && this.historyContext !== this.inventory.contextId) {
      this.historyContext = this.inventory.contextId;
      this.refreshHistory();
    }
    const hosts = this.hosts();
    if (hosts.length) this.selectResource(this.host() ? this.selectedId : hosts[0].id, false);
    else {
      if (this.selectedId != null && !this.run) this.openHostSetup();
      this.resetAccess();
      this.selectedId = null;
      this.selectedIdentity = null;
      this.form.reset();
      this.resetScap();
      this.renderHosts();
      this.renderSelection();
    }
    this.guide.inventoryReady();
  }

  hosts() {
    const rows = Array.from(this.inventory.entries.values())
      .filter(row => ["ip", "domain"].includes(row.entry.kind))
      .sort((a, b) => Number(b.section === "assets") - Number(a.section === "assets") || a.id - b.id);
    const seen = new Set();
    return rows.filter(row => {
      const identity = JSON.stringify([row.entry.kind, row.entry.value]);
      if (seen.has(identity)) return false;
      seen.add(identity);
      return true;
    });
  }

  renderHosts() {
    const picker = this.el("compliance-host");
    const hosts = this.hosts();
    picker.replaceChildren(...hosts.map(row => {
      const { name, value } = row.entry;
      return new Option(name && name !== value ? name + " (" + value + ")" : value, row.id);
    }));
    if (!hosts.length) picker.add(new Option("No hosts recorded", ""));
    picker.value = this.selectedId ?? "";
    this.setState();
  }

  renderBaselines() {
    const items = [...this.baselines,
      { id: "custom", name: "Existing InSpec project", description: "Use a downloaded or local profile with its prepared dependencies. Remediation is optional.", platform: "Custom" },
      { id: "openscap", name: "SCAP datastream", description: "Use a local SCAP benchmark and its XCCDF profile.", platform: "OpenSCAP" },
    ];
    const buttons = items.map(item => {
      const button = this.node("button", "compliance-baseline", "");
      button.type = "button";
      button.dataset.complianceBaseline = item.id;
      button.dataset.profileSource = ["custom", "openscap"].includes(item.id) ? "local" : "builtin";
      button.setAttribute("aria-pressed", String(item.id === this.baselineId));
      button.append(this.node("span", "compliance-baseline-meta", `${button.dataset.profileSource === "local" ? "LOCAL" : "BUILT-IN"} · ${item.platform}`),
        this.node("strong", "", item.name), this.node("span", "compliance-baseline-description", item.description),
        this.node("span", "compliance-baseline-count", item.controls ? `${item.controls.length} checks · fixes included` : item.id === "openscap" ? "Assessment only" : "Local project · optional fixes"));
      button.addEventListener("click", () => {
        this.projects.deselect();
        this.baselineId = item.id;
        if (button.dataset.profileSource === "local") this.el("compliance-advanced").open = true;
        this.renderBaselines();
        this.renderSelection();
      });
      return button;
    });
    this.el("compliance-baselines").replaceChildren(...buttons.filter(button => button.dataset.profileSource === "builtin"));
    this.el("compliance-local-profiles").replaceChildren(...buttons.filter(button => button.dataset.profileSource === "local"));
    this.filterProfiles();
  }

  resetProfileFilters() {
    this.el("compliance-profile-search").value = "";
    this.el("compliance-profile-source").value = "all";
    this.el("compliance-profile-settings").querySelector(".compliance-profile-library").scrollTop = 0;
  }

  chooseBenchmark() {
    if (!this.inventory.canWrite()) return;
    const goal = this.el("compliance-auto-goal").value;
    // Opening setup from chat must keep this choice over the previous result.
    if (this.savedRun) this.el("compliance-setup").dataset.record = this.savedRun.id;
    this.resetProfileFilters();
    this.clearRecommendationStatus();
    if (goal !== "all" && goal !== "other") {
      this.selectLocalChoice("auto");
    } else if (this.baselineId === "auto" || !this.matchesBenchmark(this.selectedGoal())) {
      this.selectLocalChoice(this.baselines[0].id);
    } else {
      this.filterProfiles();
    }
  }

  selectedGoal() {
    if (this.baselineId === "remote") {
      return this.projects.catalog.find(item => !item.openscap && item.url === this.projects.selected)?.goal;
    }
    return this.scapPreset()?.goal;
  }

  matchesBenchmark(goal) {
    const benchmark = this.el("compliance-auto-goal").value;
    return benchmark === "all" || benchmark === goal ||
      (benchmark === "other" && (!goal || goal === "hardening"));
  }

  profileSearchTerms(query) {
    // A single digit can also occur in the OS or content release.
    return query.toLowerCase().replace(/\s+/g, " ").match(/level [0-9]+\b|\S+/g) || [];
  }

  filterProfiles() {
    const terms = this.profileSearchTerms(this.el("compliance-profile-search").value);
    const source = this.el("compliance-profile-source").value;
    const cards = [...this.el("compliance-baselines").children, ...this.el("compliance-custom-profiles").children,
      ...this.el("compliance-projects").children, ...this.el("compliance-local-profiles").children];
    let visible = 0;
    for (const card of cards) {
      const text = Array.from(card.children, child => child.textContent).join(" ").toLowerCase();
      card.hidden = !this.matchesBenchmark(card.dataset.goal) ||
        (source !== "all" && card.dataset.profileSource !== source) || !terms.every(term => text.includes(term));
      if (!card.hidden) visible += 1;
    }
    for (const [list, heading] of [["compliance-projects", "compliance-community-heading"], ["compliance-local-profiles", "compliance-local-heading"]]) {
      this.el(heading).hidden = !Array.from(this.el(list).children).some(card => !card.hidden);
    }
    const customVisible = Array.from(this.el("compliance-custom-profiles").children).some(card => !card.hidden);
    this.el("compliance-custom-heading").hidden = !customVisible;
    this.el("compliance-custom-profiles").hidden = !customVisible;
    this.el("compliance-profile-empty").hidden = visible > 0;
    this.el("compliance-profile-count").hidden = !terms.length && source === "all" && this.el("compliance-auto-goal").value === "all";
    this.text("compliance-profile-count", `${visible} of ${cards.length} profiles`);
  }

  assessmentFields() {
    if (this.scapPreset() || this.customProfile() || this.baselineId === "auto") return [...COMPLIANCE_SSH_FIELDS];
    return [...COMPLIANCE_SSH_FIELDS,
      ...(this.isOpenScap() ? ["scap_datastream", "scap_sha256", "scap_profile_id", "scap_distribution", "scap_version"] : !this.baseline() ? ["profile"] : [])];
  }

  fieldComplete(name) {
    const field = this.field(name);
    return !!field.value.trim() && field.validity.valid && !/[\x00-\x1f\x7f]/.test(field.value);
  }

  openSettings(field) {
    for (let parent = field.parentElement; parent; parent = parent.parentElement) {
      if (parent.tagName === "DETAILS") parent.open = true;
    }
  }

  assessmentAction() {
    return this.baselineId === "auto" ? "Find matching profile" : "Scan host";
  }

  updateSettingsStatus() {
    const missing = this.assessmentFields().filter(name => !this.fieldComplete(name));
    const remotePending = this.baselineId === "remote" && !this.projects?.ready;
    const blocked = this.ansibleBlocked();
    const ready = !!this.host() && !remotePending && !missing.length && !blocked;
    this.el("compliance-settings-status").dataset.ready = String(ready);
    const missingAccess = !this.hasSshAccess();
    const action = this.assessmentAction();
    this.text("compliance-settings-status", remotePending
      ? (this.projects.selected ? "" : "Select a community profile or validate a URL in Profile imports.")
      : !this.host() ? `${action} will ask which host to assess.`
      : this.recommendation ? "Reading the host Linux release…"
      : this.workflowId && !this.run && !this.projects?.preparation ? "Finding recorded access in this engagement…"
      : blocked ? (this.scapRequest?.type === "compliance.ansible.check" ? "Checking Ansible on the controller…"
        : this.ansibleCheckError || this.ansibleUnavailableMessage())
      : missingAccess && !this.accessDirty && this.mustChooseEndpoint() ? "Choose an SSH endpoint next to Host."
      : missingAccess && !this.accessDirty && !this.sshReview ? `${action} looks up SSH access recorded in this engagement.`
      : missing.length ? "Review the missing details in Customize."
      : this.baselineId === "auto" ? "Check the Linux release over SSH to get a recommendation before scanning."
      : this.fixes.scanOption ? ComplianceFixLibrary.scanNotice
      : this.baselineId === "remote" && this.fixes.roleFor(this.projects.ready?.url) &&
        this.field("user").value.trim() !== "root" && !this.field("sudo").checked
        ? "Scan only. Automatic fixes require root access or noninteractive sudo."
      : "Ready to assess. Access is checked when the workflow runs.");
    const button = this.el("compliance-complete-settings");
    button.hidden = !this.host() || remotePending || !missing.length;
    button.disabled = !this.inventory.canWrite();
  }

  customProfile() { return this.builder?.entries.get(this.baselineId); }

  selectLocalChoice(id) {
    if (!this.inventory.canWrite()) return;
    this.stopAssessmentSetup("");
    this.projects.deselect();
    this.baselineId = id;
    this.renderBaselines();
    this.renderSelection();
  }

  selectCustomProfile(id) {
    if (this.builder.entries.has(id)) this.selectLocalChoice(id);
  }

  scapPreset(id = this.baselineId) {
    if (!id) return undefined;
    return this.projects?.catalog.find(item => item.openscap && (item.id === id || item.previous_id === id));
  }

  selectScapPreset(id) { this.selectLocalChoice(id); }

  isOpenScap() {
    return this.baselineId === "openscap" || !!this.scapPreset();
  }

  ansibleUnavailableMessage() {
    return this.ansibleSupported === false
      ? "Ansible requires a Linux, macOS or WSL controller."
      : "Ansible is missing on the controller. Run kerkov setup ansible, then recheck.";
  }

  ansibleBlocked() {
    return this.isOpenScap() && this.ansibleAvailable === false;
  }

  setScapProfiles(profiles, selected = "") {
    const select = this.field("scap_profile_id");
    select.replaceChildren(new Option(profiles.length ? "Select a profile" : "Inspect a datastream first", ""));
    for (const { id, title } of profiles) select.add(new Option(title || id, id));
    select.value = profiles.some(profile => profile.id === selected) ? selected : "";
    this.updateScapProfileId();
  }

  updateScapProfileId() {
    const id = this.field("scap_profile_id").value;
    const label = this.el("compliance-scap-profile-id");
    label.textContent = id;
    label.hidden = !id;
  }

  resetScap() {
    clearTimeout(this.scapRequest?.timer);
    this.scapRequest = null;
    this.ansibleCheckError = "";
    this.field("scap_sha256").value = "";
    this.setScapProfiles([]);
    this.text("compliance-scap-status", "");
  }

  inspectDatastream() {
    if (!this.inventory.canWrite() || !this.host() || this.baselineId !== "openscap" || this.scapRequest ||
        !this.fieldComplete("scap_datastream")) return;
    const path = this.field("scap_datastream").value.trim();
    const selected = this.field("scap_profile_id").value;
    this.requestScap("compliance.datastream.inspect", { path }, selected);
  }

  requestScap(type, fields = {}, selected = "") {
    const id = this.inventory.requestId();
    const rechecking = type === "compliance.ansible.check";
    const failed = (detail) => {
      if (rechecking) this.ansibleCheckError = detail;
      else this.text("compliance-scap-status", detail);
    };
    if (!this.inventory.send({ type, context_id: this.inventory.contextId, request_id: id, ...fields })) {
      failed("Unable to reach the controller. Check the connection and retry.");
    } else {
      if (!rechecking) this.text("compliance-scap-status", "Inspecting datastream on the controller…");
      this.scapRequest = { id, type, path: fields.path, selected, timer: window.setTimeout(() => {
        this.scapRequest = null;
        failed("The controller did not respond. Try again.");
        this.setState();
      }, 15000) };
    }
    this.setState();
  }

  receiveScapResult(type, payload) {
    const request = this.scapRequest;
    if (payload.context_id !== this.inventory.contextId || request?.type !== type || payload.request_id !== request.id) return;
    if (type === "compliance.ansible.check") {
      clearTimeout(request.timer);
      this.scapRequest = null;
      this.ansibleCheckError = payload.detail || "";
      if (!payload.detail) {
        this.ansibleSupported = payload.ansible_supported;
        this.ansibleAvailable = payload.ansible_available;
        if (this.ansibleAvailable) {
          this.text("compliance-scap-status", "Ansible is available on the controller.");
          this.text("compliance-status", "");
        }
      }
      this.setState();
      return;
    }
    if (request.path !== this.field("scap_datastream").value.trim()) return;
    clearTimeout(request.timer);
    this.scapRequest = null;
    if (payload.detail) {
      this.text("compliance-scap-status", payload.detail);
    } else {
      const { profiles, sha256, ansible_available: ansibleAvailable } = payload;
      const previousDigest = this.field("scap_sha256").value;
      const changed = previousDigest && previousDigest !== sha256;
      this.ansibleSupported = payload.ansible_supported;
      this.ansibleAvailable = ansibleAvailable;
      this.field("scap_sha256").value = sha256;
      this.setScapProfiles(profiles, changed ? "" : request.selected || (profiles.length === 1 ? profiles[0].id : ""));
      const status = changed
        ? "The datastream digest changed since it was last saved or inspected. Review the profiles and select one again."
        : "Datastream inspected.";
      this.text("compliance-scap-status", status + (ansibleAvailable
        ? " Ansible is available on the controller."
        : " " + this.ansibleUnavailableMessage()));
    }
    this.setState();
  }

  renderSelection() {
    const baseline = this.baseline();
    const remote = this.baselineId === "remote";
    const openscap = this.isOpenScap();
    const preset = this.scapPreset();
    const custom = this.customProfile();
    const auto = this.baselineId === "auto";
    const benchmark = this.el("compliance-auto-goal");
    if (!auto) {
      this.clearRecommendationStatus();
      if (!this.matchesBenchmark(this.selectedGoal())) benchmark.value = "all";
    }
    this.el("compliance-auto").setAttribute("aria-pressed", String(auto));
    this.el("compliance-auto").hidden = auto;
    this.el("compliance-custom").hidden = !!baseline || openscap || !!custom || auto;
    const scapSettings = this.el("compliance-openscap");
    scapSettings.hidden = !openscap || !!preset;
    if (openscap && !preset) scapSettings.open = true;
    this.el("compliance-local-profile").hidden = remote;
    this.text("compliance-project-settings-title", remote ? "Profile inputs (optional)" : "Existing project settings");
    this.text("compliance-project-help", remote ? "Kerkov downloads and prepares this project. Supply an inputs file when the upstream profile needs settings for your environment." : "Select a local InSpec project containing inspec.yml. Prepare its dependencies with inspec vendor before scanning. Scan host does not require an Ansible playbook.");
    this.text("compliance-action-help", openscap || custom || auto ? "" : remote
      ? "Scanning alone does not apply fixes. Matching community roles require root or noninteractive sudo. Tool approvals still apply."
      : `Preview checks for Python 3 without installing it. Other Ansible tasks can still make changes in check mode. ${COMPLIANCE_PYTHON_NOTICE} Apply runs the fixes and checks the host again. Tool approvals still apply.`);
    for (const field of this.el("compliance-custom").querySelectorAll(".compliance-custom-fix")) field.hidden = remote;
    if (remote) this.field("profile").value = this.projects.ready?.profile || "";
    const profileLabel = custom?.name || (auto ? benchmark.selectedOptions[0].text : preset?.name) || (openscap ? "SCAP datastream" : remote ? this.projects.selectedName() : "Existing InSpec project");
    this.text("compliance-profile-name", baseline?.name || profileLabel);
    this.text("compliance-launch-heading", `Assessment · ${baseline?.name || profileLabel}`);
    this.text("compliance-changes", custom || auto || remote ? "" : baseline?.changes || (openscap ? "Stage the selected datastream and assess with OpenSCAP." : "Assess an existing profile project. Configure an Ansible playbook only when requesting remediation."));
    this.text("compliance-coverage", baseline ? `${baseline.platform} · Built-in baseline v${baseline.version} · Covers these specific checks, not full CIS or PCI certification.` : "Your profile defines its coverage and supported operating systems.");
    this.updateSetupSummary(this.el("compliance-setup").open ? null : this.savedRun);
    this.connectionSummary();
    this.setState();
  }

  sshEndpoint(scan) {
    const address = scan.host.includes(":") ? "[" + scan.host + "]" : scan.host;
    return address + ":" + (scan.port || 22);
  }

  profileLabel(record) {
    const settings = record.request.scan.openscap;
    if (!settings || record.request.scap_preset_id) return record.label;
    const id = settings.profile_id;
    const known = this.projects.ready?.profiles?.find(profile => profile.id === id);
    const label = known?.title || id.split("_profile_").pop().replaceAll("_", " ").replace(/^./, letter => letter.toUpperCase());
    return `${settings.distribution} ${settings.version} / ${label}`;
  }

  updateSetupSummary(record = null) {
    const host = record ? this.inventory.entries.get(record.request.resource_id) : this.host();
    const scan = record?.request.scan;
    const address = scan?.host || host?.entry.value;
    const profile = record ? this.profileLabel(record) : this.baseline()?.name || this.scapPreset()?.name || this.customProfile()?.name ||
      (this.baselineId === "auto" ? "Profile recommendation" : this.projects.ready?.name) || (this.isOpenScap() ? "SCAP datastream" : "Existing InSpec project");
    this.text("compliance-setup-summary", host?.entry.name || address || "Choose a host and profile");
    this.text("compliance-setup-profile", address ? `${scan ? this.sshEndpoint(scan) : address} · ${profile}` : "");
  }

  connectionSummary() {
    const ready = this.hasSshAccess();
    if (ready) this.clearSshReview("SSH details available. Continue in Compliance.");
    const host = this.host()?.entry;
    const endpoint = host && ready
      ? `${this.field("user").value.trim()}@${this.sshEndpoint({ host: host.value, port: this.field("port").value })}`
      : host?.value;
    this.text("compliance-selection", host
      ? [host.name !== host.value && host.name, endpoint].filter(Boolean).join(" · ") : "No host selected");
    this.text("compliance-connection-summary", ready ? (this.accessSource ? "Access from engagement" : "Connection details entered") : "Set up access");
    this.updateSettingsStatus();
    this.updateFixActions();
  }

  hasFailedChecks(record) {
    if (!record || !["attention", "previewed"].includes(record.status)) return false;
    const counts = (record.after || record.before)?.counts;
    return counts ? counts.failed > 0 : (record.controls || []).some(control =>
      (control.after && control.after !== "unassessed" ? control.after : control.before) === "failed");
  }

  isScapFixSource(record) {
    const request = record?.request;
    const preset = request?.scap_preset_id && this.scapPreset(request.scap_preset_id);
    // Benchmarks for the same release share a datastream and digest.
    if (!preset || request.scan.profile !== preset.filename) return false;
    const digest = preset.previous_id === request.scap_preset_id ? preset.previous_sha256
      : preset.openscap.sha256 || record.plan?.scap_source?.datastream_sha256;
    return !!digest && request.scan.openscap?.sha256 === digest &&
      Object.entries(preset.openscap).every(([key, value]) => request.scan.openscap?.[key] === value);
  }

  canPreviewFixes(record) {
    const remediation = record?.request.remediation;
    if (!this.hasFailedChecks(record) || record.persistence_error) return false;
    if (record.request.scan.openscap || record.request.scap_preset_id) {
      return this.isScapFixSource(record) && (record.request.scan.user === "root" || !!record.request.scan.sudo);
    }
    return !!(record.request.baseline_id ||
      (remediation?.profile && remediation.playbook && remediation.limit));
  }

  automaticEvidence(record) {
    const evidence = record?.after || record?.before;
    const followup = record?.request.action === "apply" && record.after &&
      Array.isArray(record.scap_followup) && record.scap_followup.length > 0;
    return (record?.request.action === "assess" || followup) && record.status === "attention" &&
      this.canPreviewFixes(record) && this.isScapFixSource(record) &&
      evidence?.engine === "openscap" && evidence.evidence_status === "scanned" &&
      evidence.has_automatic_candidates !== false && evidence.xccdf_counts?.fail > 0 && evidence.report_sha256;
  }

  customRemediationConfigured() {
    return ["automation_profile", "playbook", "host_alias"].every(name => this.fieldComplete(name));
  }

  reviewFixes(record) {
    if (!this.hasFailedChecks(record)) return;
    if (this.canPreviewFixes(record)) this.previewSavedRun(record);
    else this.fixes.reviewAssessment(record);
  }

  updateFixActions() {
    const record = this.savedRun;
    const scan = record?.request.scan;
    const matching = !!record && record.request.resource_id === this.host()?.id
      && scan.host === this.host()?.entry.value && scan.port === Number(this.field("port").value)
      && (record.request.baseline_id ? record.request.baseline_id === this.baselineId
        : this.baselineId === "custom" && scan.profile === this.field("profile").value.trim());
    const configured = this.baseline() || (this.baselineId === "custom" && this.customRemediationConfigured());
    const available = matching && configured && this.hasFailedChecks(record) && record.status !== "previewed";
    const preview = this.form.querySelector('[data-compliance-action="preview"]');
    preview.hidden = !available;
    preview.disabled = !this.inventory.canWrite() || !available || !!this.readiness.blockers.length;
    const resultPreview = this.el("compliance-result-preview");
    const canPreview = this.canPreviewFixes(record);
    const automatic = this.el("compliance-result-automatic");
    automatic.hidden = !this.automaticEvidence(record);
    automatic.textContent = !automatic.hidden && record.request.action === "apply"
      ? this.followupLabel(record) : "Automatic fixes";
    automatic.disabled = !this.inventory.canWrite() || !!this.readiness.blockers.length;
    this.el("compliance-automatic-notice").hidden = automatic.hidden;
    resultPreview.textContent = !automatic.hidden ? "Choose individual fixes" : canPreview ? "Preview fixes" :
      this.fixes.assessmentRole(record) ? "Review community fixes" : "View fix guidance";
    resultPreview.hidden = !this.hasFailedChecks(record) || record.status === "previewed" ||
      (this.el("compliance-setup").open && available);
    resultPreview.disabled = !this.inventory.connected || (canPreview && (!this.inventory.canWrite() || !!this.readiness.blockers.length));
    this.el("compliance-preview-warning").hidden = preview.hidden;
    const checkMode = canPreview && !this.isScapFixSource(record);
    this.el("compliance-result-preview-warning").hidden = resultPreview.hidden || !checkMode;
    if (checkMode) resultPreview.setAttribute("aria-describedby", "compliance-result-preview-warning");
    else resultPreview.removeAttribute("aria-describedby");
    this.updatePrimaryAction();
  }

  setupAction() {
    const project = this.projects.primaryAction();
    if (project) return project;
    if (!this.host()) return this.el("compliance-add-asset");
    if (this.ansibleBlocked()) return this.el("compliance-scap-recheck");
    const advanced = this.el("compliance-advanced").open;
    if (this.baselineId === "remote" && !this.projects.selected) {
      if (!advanced) return this.el("compliance-customize");
      const imports = this.el("compliance-profile-options");
      return imports.open ? this.el("compliance-project-url") : imports.querySelector("summary");
    }
    if (advanced && this.baselineId === "openscap" && this.el("compliance-openscap").open &&
        this.fieldComplete("scap_datastream") && !this.fieldComplete("scap_sha256")) {
      return this.el("compliance-scap-inspect");
    }
    const missing = !this.el("compliance-complete-settings").hidden;
    if (advanced) return this.el(missing ? "compliance-complete-settings" : "compliance-customize-done");
    if (!this.hasSshAccess() && !this.accessDirty && this.mustChooseEndpoint()) return this.el("compliance-access-select");
    // Scan can discover recorded access, but cannot repair manual edits or supply a local profile.
    if (missing && (this.sshReview || this.accessDirty || !this.hasProfileSettings())) return this.el("compliance-customize");
    if (this.baselineId === "auto" && this.recommendationOutcome === "missing") return this.el("compliance-auto-goal");
    const preview = this.form.querySelector('[data-compliance-action="preview"]');
    if (!preview.hidden) return preview;
    return this.fixes.scanOption?.button || this.form.querySelector('[data-compliance-action="assess"]');
  }

  resultAction() {
    const record = this.savedRun;
    if (!record || this.el("compliance-result").hidden || record.status === "running") return null;
    const notice = this.el("compliance-outcome-notice");
    const docker = notice.querySelector("[data-docker-check]");
    if (docker && !(this.dockerFeedback?.ready && this.dockerFeedback.run === record.id)) return docker;
    if (this.offerAnsibleLog(record) && !this.previewCards.get(record.id)?.warningsReviewed) {
      if (this.canReviewWarnings() && this.el("compliance-run-details").open) return this.el("compliance-open-conversation");
      return notice.querySelector("button");
    }
    if (this.needsSshReview(record) && this.savedAssetMatches(record)) return this.el("compliance-setup-label");
    if (this.canRestartAssessment(record) && this.savedAssetMatches(record)) return this.el("compliance-reassess");
    if (!this.el("compliance-review-apply").hidden) return this.el("compliance-review-apply");
    if (!this.el("compliance-new-failures").hidden && this.el("compliance-control-filter").value !== "new_failure") {
      return this.el("compliance-new-failures");
    }
    if (!this.el("compliance-result-automatic").hidden) return this.el("compliance-result-automatic");
    if (!this.el("compliance-result-preview").hidden) return this.el("compliance-result-preview");
    if (!this.el("compliance-controls-retry").hidden) return this.el("compliance-controls-retry");
    return record.before || record.after ? this.el("compliance-export-html") : null;
  }

  updatePrimaryAction() {
    const back = this.el("compliance-open-conversation");
    const review = this.canReviewWarnings();
    back.textContent = review ? "I’ve reviewed the warnings · Back to preview" : "Open conversation →";
    back.classList.toggle("inventory-link", !review);
    back.classList.toggle("inventory-button", review);
    const action = this.el("compliance-setup").open ? this.setupAction() : this.resultAction();
    if (this.primaryAction !== action) this.primaryAction?.classList.remove("inventory-primary");
    this.primaryAction = action;
    action?.classList.toggle("inventory-primary", !action.disabled && !action.hidden);
  }

  setState() {
    const writable = this.inventory.canWrite();
    this.el("compliance-setup-toggle").hidden = this.el("compliance-setup").open && !this.savedRun;
    for (const control of this.form.elements) {
      const needsHost = control.name || (control.dataset.complianceAction && control.dataset.complianceAction !== "assess");
      control.disabled = !writable || (!!needsHost && !this.host());
    }
    this.fixes.syncScanOption();
    const assess = this.form.querySelector('[data-compliance-action="assess"]');
    assess.hidden = this.baselineId === "remote" && !this.projects.ready;
    assess.textContent = this.assessmentAction();
    assess.disabled ||= assess.hidden || !!this.projects.preparation || !!this.pendingAssessment;
    this.el("compliance-scap-inspect").disabled = !writable || !this.host() || !!this.scapRequest || !this.fieldComplete("scap_datastream");
    this.field("scap_profile_id").disabled ||= !this.fieldComplete("scap_sha256");
    const recheck = this.el("compliance-scap-recheck");
    recheck.hidden = !this.host() || !this.ansibleBlocked() || this.ansibleSupported === false;
    recheck.disabled = !writable || !!this.scapRequest;
    if (this.ansibleBlocked() || (this.baselineId === "openscap" && this.scapRequest)) {
      assess.disabled = true;
    }
    if (this.readiness.blockers.length) {
      for (const button of this.form.querySelectorAll('[data-compliance-action]')) button.disabled = true;
    }
    this.projects.render();
    this.builder.render();
    if (this.fixes.dialog.open) this.fixes.render();
    this.el("compliance-auto").disabled = !writable;
    this.el("compliance-auto-goal").disabled = !writable;
    this.el("compliance-host").disabled = !writable || !this.host();
    for (const button of this.el("compliance-view").querySelectorAll("[data-compliance-baseline]")) button.disabled = !writable;
    this.el("compliance-customize").disabled = !writable;
    this.el("compliance-add-asset").disabled = !writable;
    this.el("compliance-access-select").disabled = !writable || !this.host();
    this.syncAccessSelection();
    this.el("compliance-access-find").disabled = !writable || !this.host() || !!this.pendingAssessment;
    this.el("compliance-access-refresh").disabled = !writable || !this.host() || !!this.accessRequest;
    this.el("compliance-review-apply").disabled = !writable;
    this.el("compliance-ask").disabled = !writable;
    this.el("compliance-reassess").hidden = this.el("compliance-setup").open;
    this.el("compliance-reassess").disabled = !writable || !!this.readiness.blockers.length ||
      !this.savedRun || this.savedRun.status === "running" || !!this.savedRun.persistence_error || !this.savedRun.plan?.profile;
    this.el("compliance-history-refresh").disabled = !this.inventory.connected;
    for (const id of ["compliance-evidence-actions", "compliance-outcome-notice"]) {
      for (const button of this.el(id).querySelectorAll("button")) button.disabled = !this.inventory.connected;
    }
    for (const button of this.el("compliance-controls").querySelectorAll("button")) button.disabled = !this.inventory.connected;
    for (const format of ["html", "json"]) this.el(`compliance-export-${format}`).disabled = !this.inventory.connected || !this.savedRun || this.savedRun.status === "running" || !!this.exportRequest || !!this.controlsRequest;
    for (const button of document.querySelectorAll("#message-stream [data-compliance-write]")) {
      button.disabled = !writable || !!this.readiness.blockers.length;
    }
    this.syncDockerChecks();
    for (const article of document.querySelectorAll("#message-stream .command-reply")) this.syncCardPrimary(article);
    this.updateSettingsStatus();
    this.updateFixActions();
  }

  resetAccess() {
    this.clearSshReview();
    clearTimeout(this.accessTimer);
    this.accessRequest = null;
    this.accessRefreshAgain = false;
    this.accessCandidates = [];
    this.accessTruncated = false;
    this.pendingAssessment = null;
    this.accessDirty = false;
    this.accessSource = null;
    this.el("compliance-access-choice").hidden = true;
    this.el("compliance-access-select").replaceChildren();
    this.text("compliance-access-status", "Recorded access is retrieved from this engagement.");
  }

  requestAccess(force = false) {
    const host = this.host();
    if (!host || !this.inventory.connected || !this.inventory.available || !this.inventory.contextId) return;
    if (this.accessRequest && !force) { this.accessRefreshAgain = true; return; }
    this.accessRefreshAgain = false;
    clearTimeout(this.accessTimer);
    const request = { id: this.inventory.requestId(), identity: this.selectedIdentity };
    this.accessRequest = request;
    if (!this.inventory.send({ type: "inventory.ssh_access", request_id: request.id,
      context_id: this.inventory.contextId, entry_id: host.id })) {
      this.accessRequest = null;
      this.stopAssessmentSetup("Could not read recorded SSH access. Review the connection details.", true);
      this.text("compliance-access-status", "Recorded access could not be retrieved. Enter details or try Refresh.");
    } else this.accessTimer = window.setTimeout(() => {
      if (this.accessRequest !== request) return;
      this.accessRequest = null;
      this.stopAssessmentSetup("The SSH access lookup did not respond. Review the connection details.", true);
      this.text("compliance-access-status", "Access lookup did not respond. Enter details or try Refresh.");
      this.setState();
    }, 15000);
    this.setState();
  }

  syncAccessSelection() {
    if (!this.accessCandidates.length) return;
    const saved = this.el("compliance-setup").open ? null : this.savedRun?.request.scan;
    const active = saved || Object.fromEntries(COMPLIANCE_SSH_FIELDS.map(name => [name, this.field(name).value.trim()]));
    const sudo = saved ? saved.sudo : this.field("sudo").checked;
    const candidate = this.accessCandidates.find(({ fields }) =>
      COMPLIANCE_SSH_FIELDS.every(name => String(fields[name] ?? "") === String(active[name] ?? "")) &&
      (fields.sudo ?? true) === sudo);
    this.el("compliance-access-select").value = candidate ? String(candidate.id) : "";
  }

  applyAccess(candidate) {
    const fields = candidate.fields;
    for (const name of COMPLIANCE_SSH_FIELDS) this.field(name).value = fields[name] ?? "";
    this.field("sudo").checked = fields.sudo ?? true;
    this.accessSource = candidate.id;
    this.text("compliance-access-status", candidate.complete
      ? `Using recorded SSH access from ledger #${candidate.id}. Authentication is checked when the workflow runs.`
      : `Loaded partial access from ledger #${candidate.id}. Complete the missing connection details.`);
    this.connectionSummary();
  }

  selectEndpoint(candidate) {
    this.pendingAssessment = null;
    this.assessmentOf = null;
    if (this.savedRun || this.accessSource || this.accessDirty) this.resetHostSettings(true);
    if (this.savedRun) this.openHostSetup();
    this.accessDirty = true;
    this.applyAccess(candidate);
    this.text("compliance-status", "");
    this.setState();
  }

  receiveAccess(type, payload) {
    const request = this.accessRequest;
    if (!request || payload.request_id !== request.id || payload.context_id !== this.inventory.contextId
        || request.identity !== this.selectedIdentity) return;
    if (type !== "inventory.ssh_access" && type !== "inventory.error") return;
    this.accessRequest = null;
    clearTimeout(this.accessTimer);
    if (this.accessRefreshAgain) {
      this.accessRefreshAgain = false;
      queueMicrotask(() => { if (this.selectedIdentity === request.identity) this.requestAccess(); });
    }
    if (type === "inventory.error") {
      this.stopAssessmentSetup(payload.detail || "Recorded SSH access could not be retrieved.", true);
      this.text("compliance-access-status", payload.detail || "Recorded access could not be retrieved.");
      this.setState();
      return;
    }
    const host = this.host();
    if (!host || payload.entry_id !== host.id || payload.resource?.kind !== host.entry.kind || payload.resource?.value !== host.entry.value) {
      this.stopAssessmentSetup("The SSH access lookup no longer matches this host. Review the connection details.", true);
      this.setState();
      return;
    }
    this.accessCandidates = payload.candidates || [];
    this.accessTruncated = payload.truncated === true;
    const select = this.el("compliance-access-select");
    select.replaceChildren(this.node("option", "", "Choose recorded access…"));
    select.firstChild.value = "";
    select.firstChild.disabled = true;
    for (const candidate of this.accessCandidates) {
      const option = this.node("option", "", `${candidate.fields.user} · port ${candidate.fields.port ?? "not recorded"} · ledger #${candidate.id}`);
      option.value = String(candidate.id);
      select.append(option);
    }
    if (!this.accessDirty && ((!this.accessCandidates.length && this.accessSource) || this.accessCandidates.length > 1 || payload.truncated)) {
      for (const name of COMPLIANCE_SSH_FIELDS) this.field(name).value = "";
      this.accessSource = null;
      this.connectionSummary();
    }
    this.el("compliance-access-choice").hidden = !this.accessCandidates.length || (this.accessCandidates.length === 1 && !this.accessDirty && !payload.truncated);
    if (!this.accessDirty && !payload.truncated && this.accessCandidates.length === 1) {
      this.applyAccess(this.accessCandidates[0]);
    } else if (this.accessDirty && this.hasSshAccess()) {
      this.text("compliance-access-status", "Your connection details were kept. Authentication is checked when the workflow runs.");
    } else this.text("compliance-access-status", this.accessCandidates.length
      ? (this.accessDirty ? "Recorded access is available. Your connection edits were kept." : "Multiple SSH connections are recorded. Choose the intended endpoint.")
      : "No recorded SSH file references found. Use Find known access to recover details from this engagement, or enter them here.");
    this.continueAssessmentSetup();
    this.setState();
  }

  hasSshAccess() {
    return COMPLIANCE_SSH_FIELDS.every(name => this.fieldComplete(name));
  }

  mustChooseEndpoint() {
    return this.accessCandidates.length > 1 || this.accessTruncated;
  }

  newWorkflowCard(action, focus = true) {
    const titles = { assess: "Compliance assessment", preview: "Compliance preview", apply: "Compliance remediation", review: "Compliance fix review" };
    const status = this.node("p", "", action === "assess" ? "Preparing the assessment…" : "Checking workflow prerequisites…");
    status.setAttribute("role", "status");
    const target = this.node("p", "compliance-chat-target", "");
    target.hidden = true;
    const summary = this.node("div", "compliance-chat-summary", "");
    const controls = this.node("div", "compliance-chat-actions", "");
    const body = this.node("div", "compliance-chat-workflow", "");
    body.append(target, status, summary, controls);
    this.inventory.showView("conversation", false);
    const { article, moveToLatest } = this.inventory.appendComplianceCard(titles[action], body);
    article.tabIndex = -1;
    if (focus) article.focus();
    return { article, moveToLatest, target, status, summary, controls, action, context: this.inventory.contextId };
  }

  assessmentConversation() {
    this.guide.dismiss();
    this.assessmentCard ||= this.newWorkflowCard("assess");
    this.inventory.showView("conversation", false);
    return this.assessmentCard;
  }

  assessmentButton(card, label, action) {
    const button = this.node("button", "inventory-button", label);
    button.type = "button";
    button.addEventListener("click", () => {
      if (card === this.assessmentCard && card.context === this.inventory.contextId && this.inventory.canWrite()) action();
    });
    return button;
  }

  chooseAssessmentTarget(prompt, choices) {
    const card = this.assessmentConversation();
    card.status.textContent = prompt;
    card.controls.replaceChildren(
      ...choices.map(({ label, select }) => this.assessmentButton(card, label, select)),
      this.assessmentButton(card, "Cancel", () => this.finishAssessmentCard("Assessment cancelled.")),
    );
    card.controls.firstElementChild.focus();
  }

  requestAssessmentHost() {
    const card = this.assessmentConversation();
    card.status.textContent = "Which host should I assess?";
    const form = this.node("form", "compliance-chat-actions", "");
    const label = this.node("label", "", "Hostname or IP address");
    const field = document.createElement("input");
    field.maxLength = 253;
    field.required = true;
    field.autocomplete = "off";
    label.append(field);
    const submit = this.node("button", "inventory-button", "Use host");
    submit.type = "submit";
    form.append(label, submit);
    const cancel = this.assessmentButton(card, "Cancel", () => this.finishAssessmentCard("Assessment cancelled."));
    form.append(cancel);
    form.addEventListener("submit", event => {
      event.preventDefault();
      if (card !== this.assessmentCard || card.context !== this.inventory.contextId || !this.inventory.canWrite()) return;
      let value = field.value.trim();
      if (!value) return;
      if (value.startsWith("[") && value.endsWith("]")) value = value.slice(1, -1);
      if (/[:/@?#]/.test(value) && (!value.includes(":") ||
        value.includes("://") || /[/@?#]/.test(value) || value.split(":").length < 3 ||
        /[\[\]]/.test(value))) {
        card.status.textContent = "Enter a hostname or IP address without a scheme, path or port.";
        field.focus();
        return;
      }
      const kind = value.includes(":") || /^[0-9]+(?:\.[0-9]+){3}$/.test(value) ? "ip" : "domain";
      submit.disabled = cancel.disabled = field.disabled = true;
      card.status.textContent = "Saving the target…";
      this.inventory.saveEntry("assets", { kind, value }, {
        onSaved: id => {
          if (card !== this.assessmentCard || card.context !== this.inventory.contextId) return;
          if (!this.selectResource(id, false, true)) {
            this.finishAssessmentCard(`The saved host could not be loaded. Choose ${this.assessmentAction()} again.`);
            return;
          }
          this.scanHost();
        },
        onError: detail => {
          card.status.textContent = detail;
          submit.disabled = cancel.disabled = field.disabled = false;
          this.syncCardPrimary(card.article);
          field.focus();
        },
      });
    });
    card.controls.replaceChildren(form);
    this.setCardPrimary(card, submit);
    field.focus();
  }

  finishAssessmentCard(detail, record = null) {
    const card = this.assessmentCard;
    this.projects.autoScan = null;
    this.assessmentCard = null;
    this.finishWorkflowCard(card, detail, record);
  }

  setCardTarget(card, scan, label) {
    card.target.textContent = `${this.sshEndpoint(scan)} · ${label}`;
    card.target.hidden = false;
  }

  startElapsedTime(card) {
    const started = performance.now();
    const timer = this.node("span", "compliance-caption", "");
    timer.setAttribute("role", "timer");
    timer.setAttribute("aria-live", "off");
    timer.title = "Elapsed time includes waits for approval.";
    card.target.append(timer);
    const interval = setInterval(() => {
      if (!card.article.isConnected) return clearInterval(interval);
      const seconds = Math.floor((performance.now() - started) / 1000);
      const minutes = Math.floor(seconds / 60);
      timer.textContent = ` · Elapsed ${minutes ? minutes + "m " : ""}${seconds % 60}s`;
    }, 1000);
    card.stopTimer = () => {
      clearInterval(interval);
      timer.remove();
    };
  }

  cardButton(card, label, action, write = false) {
    const button = this.node("button", "inventory-button", label);
    button.type = "button";
    if (write) {
      button.dataset.complianceWrite = "";
      button.disabled = !this.inventory.canWrite() || !!this.readiness.blockers.length;
    }
    button.addEventListener("click", () => {
      if (card.context === this.inventory.contextId && (!write || this.inventory.canWrite())) action();
    });
    return button;
  }

  setCardPrimary({ article }, ...buttons) {
    for (const button of article.querySelectorAll(".inventory-primary")) button.classList.remove("inventory-primary");
    this.cardActions.set(article, buttons.filter(Boolean));
    this.syncCardPrimary(article);
  }

  syncCardPrimary(article) {
    const buttons = this.cardActions.get(article);
    if (!buttons) return;
    // A role panel can move from the assessment to a review or retry card.
    const attached = buttons.filter(button => article.contains(button));
    const next = attached.find(button => !button.disabled &&
      !button.closest(".compliance-chat-workflow [hidden], .compliance-chat-workflow details:not([open])"));
    for (const button of attached) button.classList.toggle("inventory-primary", button === next);
  }

  canRepeatAssessment(record) {
    return record?.request.action === "assess" && !record.persistence_error && !!record.plan?.profile &&
      ["passed", "attention", "failed", "blocked", "interrupted", "incomplete"].includes(record.status);
  }

  canRestartAssessment(record) {
    return this.canRepeatAssessment(record) && !["passed", "attention"].includes(record.status);
  }

  needsSshReview(record) {
    return record.status === "failed" && typeof record.scan_failure === "string" &&
      (record.scan_failure.startsWith("ssh") || record.scan_failure === "sudo");
  }

  offerDockerCheck(record, status, restart) {
    if (restart.hasAttribute("data-docker-restart")) {
      delete restart.dataset.dockerRestart;
      restart.classList.remove("inventory-primary");
    }
    if (!this.canRestartAssessment(record) || record.request.scan.openscap || record.status !== "failed") return;
    const guidance = {
      docker_daemon: "Start Docker Desktop or the Docker service. In WSL, check that Docker Desktop integration is enabled for this distribution.",
      docker_timeout: "Docker took too long to respond. Wait for Docker to finish starting.",
      docker_permission: "The controller user cannot access Docker. Check Docker permissions in the terminal running Kerkov.",
      docker_cli: "The controller could not run Docker. Check that the Docker CLI is installed and on PATH.",
    }[record.readiness_blocker];
    if (typeof guidance !== "string") return;
    const context = this.inventory.contextId;
    const advice = this.node("span", "", guidance);
    advice.dataset.dockerAdvice = record.id;
    restart.dataset.dockerRestart = record.id;
    const button = this.node("button", "inventory-button", "Check Docker");
    button.type = "button";
    button.dataset.dockerCheck = record.id;
    button.title = "Check Docker on the controller without connecting to the host.";
    button.addEventListener("click", () => {
      if (context === this.inventory.contextId) this.checkDocker(record.id);
    });
    const feedback = this.node("span", "", "");
    feedback.dataset.dockerResult = record.id;
    feedback.setAttribute("role", "status");
    status.replaceChildren("Assessment stopped before SSH. ", advice, feedback, button);
    this.syncDockerChecks();
  }

  clearDockerCheck() {
    clearTimeout(this.dockerRequest?.timer);
    this.dockerRequest = this.dockerFeedback = null;
    this.syncDockerChecks();
  }

  syncDockerChecks() {
    const blocked = !!this.dockerRequest || !this.inventory.canWrite() || !!this.readiness.blockers.length;
    const ready = this.dockerFeedback?.ready ? this.dockerFeedback.run : null;
    for (const advice of document.querySelectorAll("[data-docker-advice]")) {
      advice.hidden = advice.dataset.dockerAdvice === ready;
    }
    for (const button of document.querySelectorAll("[data-docker-check]")) {
      button.disabled = blocked;
      if (button.closest(".compliance-chat-workflow")) button.classList.toggle("inventory-primary", !blocked && button.dataset.dockerCheck !== ready);
      const label = button.dataset.dockerCheck === ready ? "Check Docker again" : "Check Docker";
      if (button.textContent !== label) button.textContent = label;
    }
    for (const button of document.querySelectorAll(".compliance-chat-workflow [data-docker-restart]")) {
      button.classList.toggle("inventory-primary", !button.disabled && button.dataset.dockerRestart === ready);
    }
    for (const result of document.querySelectorAll("[data-docker-result]")) {
      let text = this.dockerFeedback?.run === result.dataset.dockerResult ? this.dockerFeedback.text : "";
      if (result.dataset.dockerResult === ready && result.closest("#compliance-outcome-notice") && this.el("compliance-setup").open) {
        text = "Docker is ready. Close setup to restart with the saved settings.";
      }
      if (result.textContent !== text) result.textContent = text;
    }
    this.updatePrimaryAction();
  }

  checkDocker(run) {
    if (this.dockerRequest || !this.inventory.canWrite() || this.readiness.blockers.length) return;
    const id = this.inventory.requestId();
    const sent = this.inventory.send({
      type: "compliance.docker.check", context_id: this.inventory.contextId, request_id: id, run_id: run,
    });
    if (sent) {
      const timer = setTimeout(() => this.finishDockerCheck("Check timed out. Try again."), 15000);
      this.dockerRequest = { id, run, timer };
    }
    this.dockerFeedback = { run, text: sent ? "Checking Docker…" : "Connection lost. Reconnect and try again." };
    this.syncDockerChecks();
  }

  finishDockerCheck(text, ready = false) {
    if (!this.dockerRequest) return;
    clearTimeout(this.dockerRequest.timer);
    this.dockerFeedback = { run: this.dockerRequest.run, text, ready };
    this.dockerRequest = null;
    this.syncDockerChecks();
  }

  followupLabel(record) {
    const count = record.scap_followup.length;
    return `Fix ${count} newly applicable ${count === 1 ? "check" : "checks"}`;
  }

  restartAssessment(record, status, card = null) {
    if (!this.canRepeatAssessment(record) || !this.inventory.canWrite() || this.readiness.blockers.length) return;
    if (this.assessmentCard || this.pendingAssessment || this.workflowId) {
      status.textContent = "Finish or cancel the current assessment setup before restarting.";
      return;
    }
    if (!this.savedAssetMatches(record)) {
      status.textContent = "The saved host is unavailable. Refresh inventory before restarting.";
      return;
    }
    // Reuse the saved snapshot independently of form edits and Automatic fixes.
    this.assessmentCard = card;
    const { resource_id, baseline_id, custom_profile, scap_preset_id, scan } = record.request;
    this.launch({
      action: "assess", assessment_of: record.id, resource_id, baseline_id, custom_profile,
      scap_preset_id, scan, remediation: null, bootstrap_python: false,
    }, this.profileLabel(record));
  }

  scapReleaseLabel(record) {
    const source = record.plan?.scap_source;
    if (!source?.release) return "";
    const cached = record.plan.scap_offline ? " (verified cache, update unavailable)" : "";
    return `${source.publisher} · SCAP Security Guide ${source.release}${cached}`;
  }

  finishWorkflowCard(card, detail, record = null) {
    if (!card) return;
    card.stopTimer?.();
    card.status.textContent = detail;
    card.controls.replaceChildren();
    if (!record) {
      card.moveToLatest();
      return;
    }
    if (card.action === "assess") this.renderAssessmentCounts(card, record);
    else this.renderRemediationSummary(card, record);
    const release = this.scapReleaseLabel(record);
    if (release) card.summary.prepend(this.node("p", "compliance-caption", release));
    if (card.action === "assess" && this.needsSshReview(record)) {
      const edit = this.cardButton(card, "Review SSH settings", () => {
        if (!this.savedAssetMatches(record)) {
          card.status.textContent = "The saved host is unavailable. Refresh inventory before retrying.";
          return;
        }
        this.inventory.showView("compliance", false);
        this.showSavedRun(record);
        this.restoreSettings(record);
        const field = this.field(({ ssh_auth: "user", ssh_trust: "known_hosts_file", sudo: "sudo" })[record.scan_failure] || "port");
        this.openSettings(field);
        field.focus();
      }, true);
      card.controls.append(edit);
    }
    if (card.action === "assess" && this.canRestartAssessment(record)) {
      card.article.dataset.retryAssessment = record.id;
      const restart = this.cardButton(card, "Restart assessment", () => this.restartAssessment(record, card.status), true);
      restart.title = "Scan the same host and saved profile again without applying fixes.";
      card.controls.append(restart);
      this.offerDockerCheck(record, card.status, restart);
    }
    const role = card.action === "assess" && this.fixes.assessmentRole(record);
    const manualScap = card.action === "assess" && this.canPreviewFixes(record) && this.isScapFixSource(record) &&
      (record.after || record.before)?.has_automatic_candidates === false;
    let automatic;
    if (role) {
      automatic = this.fixes.offerRole(card, record, role);
      card.controls.append(this.cardButton(card, "Review source & failed checks", () => this.reviewFixes(record)));
    } else if (this.automaticEvidence(record)) {
      const notice = this.node("p", "compliance-caption", this.el("compliance-automatic-notice").textContent);
      notice.id = "compliance-auto-" + record.id;
      card.summary.append(notice);
      const choose = this.cardButton(card, "Choose individual fixes", () => this.previewSavedRun(record, card.status), true);
      automatic = this.fixes.automaticButton(card, notice, () => this.previewScapFixes(record, null, card.status, true));
      if (card.action === "apply") automatic.textContent = this.followupLabel(record);
      card.controls.append(choose, automatic);
    } else if (card.action === "assess" && this.canPreviewFixes(record)) {
      if (manualScap) card.summary.append(this.node("p", "compliance-caption", "No remaining failures match the automatic fix list."));
      const preview = this.cardButton(card, manualScap ? "Choose individual fixes" : "Preview fixes", () => this.previewSavedRun(record, card.status), true);
      if (!this.isScapFixSource(record)) {
        const warning = this.node("p", "compliance-caption", this.el("compliance-result-preview-warning").textContent);
        warning.id = `compliance-chat-preview-warning-${record.id}`;
        card.summary.append(warning);
        preview.setAttribute("aria-describedby", warning.id);
      }
      card.controls.append(preview);
    } else if (card.action === "assess" && this.hasFailedChecks(record)) {
      card.controls.append(this.cardButton(card, "View fix guidance", () => this.reviewFixes(record)));
    }
    let previewSelection = [];
    if (card.action === "preview" && record.status === "previewed" && !record.persistence_error) {
      this.previewCards.set(record.id, card);
      const fixes = record.plan?.scap_fixes;
      const invalidScap = (record.request.scan.openscap || record.request.scap_preset_id || fixes) &&
        (!this.isScapFixSource(record) || !fixes || !record.request.scap_fixes_of);
      let apply = null;
      if (invalidScap) {
        this.setPreviewStatus(card, record, "The saved preview does not match a catalog profile. Scan the host again before choosing fixes.");
      } else if (record.request.community_fix_id && !this.fixes.validRolePreview(record)) {
        this.setPreviewStatus(card, record, "The saved role or check-mode result could not be verified. Preview the whole role again before applying.");
      } else if (!fixes || record.request.scap_rule_ids?.length) {
        const action = record.remediation?.prerequisites_only ? "Apply prerequisites & verify" :
          record.request.community_fix_id ? "Apply whole role & verify" : "Apply fixes";
        apply = this.cardButton(card, action, () => this.applyPreview(card, record), true);
        if (record.request.community_fix_id) {
          apply.setAttribute("aria-describedby", card.summary.querySelector(".compliance-role > div").id);
        }
        card.apply = apply;
        card.controls.append(apply);
      }
      if (!invalidScap && fixes?.available.length) previewSelection = this.renderScapFixPicker(card, record, apply);
    }
    if (card.action === "apply" && record.status === "failed" && !record.persistence_error &&
        record.remediation_attempted === false && !record.remediation && !record.after &&
        record.request.community_fix_id && this.run?.request.preview_id === record.request.preview_id) {
      const preview = this.previewCards.get(record.request.preview_id);
      const saved = this.records.get(record.request.preview_id);
      if (preview?.article.isConnected && preview.apply && saved && this.fixes.validRolePreview(saved) &&
          saved.request.community_fix_id === record.request.community_fix_id &&
          saved.request.resource_id === record.request.resource_id && this.savedAssetMatches(saved)) {
        preview.controls.prepend(preview.apply);
        this.syncCardPrimary(preview.article);
        this.setPreviewStatus(preview, saved, "Apply stopped before Ansible ran. Review this preview before trying again.");
        card.controls.append(this.cardButton(card, "Review preview again", () => this.reviewPreview(saved)));
      }
    }
    if (card.action === "apply" && record.status === "attention" &&
        record.remediation?.prerequisites_only && record.after && !record.persistence_error) {
      const preview = this.cardButton(card, "Preview fixes again", () => {
        if (!this.savedAssetMatches(record)) {
          card.status.textContent = "The saved host is unavailable. Refresh inventory before retrying.";
          return;
        }
        const { request } = record;
        this.launch({
          ...request, action: "preview", preview_id: null,
          remediation: request.remediation ? { ...request.remediation, check: true } : null,
        }, this.profileLabel(record));
      }, true);
      card.controls.append(preview);
    }
    const hasLog = this.offerAnsibleLog(record);
    const link = { assess: "View assessment results", preview: "View preview evidence", apply: "View remediation results" }[card.action];
    const openResult = (showLog = false) => {
      this.openSavedRun(this.records.get(record.id) || record);
      this.inventory.showView("compliance");
      if (showLog) this.openEvidence(record, "remediation");
    };
    if (card.action === "assess" && (manualScap || this.automaticEvidence(record))) {
      card.controls.prepend(this.cardButton(card, "Review checks", () => openResult()));
    } else if (!hasLog || record.remediation.success !== false || (card.action === "apply" && record.after)) {
      card.controls.append(this.cardButton(card, link, () => openResult()));
    }
    const log = hasLog && this.cardButton(card, "View Ansible log", () => openResult(true));
    if (log) card.controls.append(log);
    if (!card.status.querySelector("[data-docker-check]")) {
      // Prefer reviewing warnings before applying a role. Docker recovery manages its own check/restart pair.
      const reviewLog = card.apply || (card.action === "apply" && record.remediation?.success === false);
      this.setCardPrimary(card, ...previewSelection, reviewLog && log, automatic, ...card.controls.children);
    }
    card.moveToLatest();
  }

  offerAnsibleLog(record) {
    const recap = record?.remediation;
    return !!recap?.log_artifact && (recap.success === false || !!recap.role_warnings);
  }

  canReviewWarnings() {
    const record = this.savedRun;
    if (!this.warningLogId || this.warningLogId !== record?.id || record.request.action !== "preview" ||
        !record.remediation?.role_warnings || !this.fixes.validRolePreview(record) ||
        !this.inventory.canWrite() || !this.savedAssetMatches(record)) return false;
    const card = this.previewCards.get(record.id);
    return !card?.article.isConnected || (!card.warningsReviewed && !!card.apply?.isConnected);
  }

  otherCounts(report) {
    const counts = report.counts;
    const { notapplicable = 0, notselected = 0 } = report.xccdf_counts || {};
    const split = [notapplicable, notselected].every(value => Number.isInteger(value) && value >= 0) &&
      notapplicable + notselected === counts.skipped;
    const excluded = split
      ? [[notapplicable, "not applicable"], [notselected, "outside this profile"]]
      : [[counts.skipped, "skipped"]];
    return [...excluded, [counts.waived, "waived"], [counts.no_tests, "without tests"]]
      .filter(([value]) => Number.isInteger(value) && value > 0)
      .map(([value, label]) => `${value} ${label}`);
  }

  renderAssessmentCounts(card, record) {
    const report = record[this.assessmentPhase(record)];
    const counts = report?.counts;
    if (!counts || !["passed", "attention"].includes(record.status)) return;
    const row = this.node("div", "compliance-chat-counts", "");
    for (const [key, label] of [["failed", "failed"], ["error", "errored"], ["passed", "passed"]]) {
      if (!Number.isInteger(counts[key]) || counts[key] <= 0) continue;
      const style = ["failed", "error"].includes(key) ? "needs-attention" : "";
      row.append(this.node("span", style, `${counts[key]} ${label}`));
    }
    for (const label of this.otherCounts(report)) row.append(this.node("span", "", label));
    if (row.childElementCount) card.summary.append(row);
  }

  renderRemediationSummary(card, record) {
    const preview = card.action === "preview";
    const recap = record.remediation;
    card.summary.replaceChildren();
    const role = record.plan?.community_fix;
    if (role && this.fixes.roleSkipped(record)) {
      if (record.status === "passed") {
        card.summary.append(this.node("p", "", "The latest assessment passed. The role did not run."));
      }
      this.renderAssessmentCounts(card, record);
      return;
    }
    if (role) card.summary.append(this.fixes.roleNotice(role));
    if (preview && record.plan?.scap_fixes) {
      this.renderScapFixSummary(card, record);
      return;
    }
    const failed = recap?.success === false;
    if (failed) {
      card.summary.append(this.node("p", "", preview
        ? "Preview incomplete. Change estimates are partial. Check mode can still make changes."
        : "Ansible stopped with an error. Some changes may have taken effect."));
      for (const { kind, task } of recap.failed_tasks || []) {
        const label = kind === "unreachable" ? "Host unreachable during" : "Failed task";
        card.summary.append(this.node("p", "", `${label} · ${task === "[no_log]" ? "Task name hidden by the playbook" : task}`));
      }
    }
    if (Number.isInteger(recap?.totals?.changed)) {
      const count = recap.totals.changed;
      const changes = `${count || "no"} task ${count === 1 ? "change" : "changes"}`;
      const summary = preview && failed ? `Check mode predicted ${changes} before stopping.`
        : preview ? `Ansible check mode predicts ${changes}.` : `Ansible reported ${changes}.`;
      card.summary.append(this.node("p", "", summary));
    }
    if (recap?.changed_tasks?.length) {
      const tasks = this.node("ul", "", "");
      for (const { task } of recap.changed_tasks) tasks.append(this.node("li", "", task === "[no_log]" ? "Task name hidden by the playbook" : task));
      let container = card.summary;
      if (recap.changed_tasks.length > 3) {
        container = this.node("details", "", "");
        const label = recap.changed_tasks_truncated ? "Task examples" : "Task details";
        container.append(this.node("summary", "", `${label} (${recap.changed_tasks.length})`));
        card.summary.append(container);
      }
      container.append(tasks);
      if (recap.changed_tasks_truncated) container.append(this.node("p", "", "More changes are recorded in the Ansible evidence."));
    }
    if (recap?.prerequisites_only && !failed) {
      card.summary.append(this.node("p", "", preview
        ? "Only prerequisites were previewed. Apply installs them, then checks the host again. Preview the fixes separately."
        : "Only prerequisites ran. Preview the fixes again to review the full changes."));
      return;
    }
    if (preview && record.status === "previewed" && !record.persistence_error && record.request.bootstrap_python) {
      card.summary.append(this.node("p", "", COMPLIANCE_PYTHON_NOTICE));
    }
    if (preview && recap && !failed) {
      const mapping = record.plan?.baseline?.remediation || {};
      const fixes = (record.controls || [])
        .filter(control => control.before === "failed" && Object.hasOwn(mapping, control.control_id))
        .map(control => this.node("li", "", mapping[control.control_id]));
      if (fixes.length) {
        const list = this.node("ul", "", "");
        list.append(...fixes);
        card.summary.append(this.node("p", "", "Proposed settings for failed checks"), list);
      } else if (record.request.remediation?.playbook) {
        card.summary.append(this.node("p", "", `Selected playbook is ${record.request.remediation.playbook}.`));
      }
      if (!Array.isArray(recap.changed_tasks)) card.summary.append(this.node("p", "", "This saved preview predates task summaries. Open its remediation log for task output."));
    }
    if (!preview && recap) {
      const counts = record.after?.counts;
      card.summary.append(this.node("p", "", counts
        ? `Follow-up assessment found ${counts.passed} passed, ${counts.failed} failed, and ${counts.error} ${counts.error === 1 ? "error" : "errors"}.`
        : "Follow-up verification is unavailable. Reassess the host before retrying."));
      if (counts) {
        for (const line of record.scap_verification || []) card.summary.append(this.node("p", "", line));
        const before = record.before?.counts?.failed;
        if (Number.isInteger(before) && Number.isInteger(counts.failed)) {
          card.summary.append(this.node("p", "", `Failed checks · ${before} before, ${counts.failed} after.`));
        }
        const other = this.otherCounts(record.after);
        if (other.length) card.summary.append(this.node("p", "", `Other results · ${other.join(" · ")}`));
      }
    } else if (!preview && record.remediation_attempted === false && record.status === "failed") {
      card.summary.append(this.node("p", "", "Apply stopped before Ansible ran."));
    }
  }

  renderScapFixSummary(card, record) {
    const fixes = record.plan.scap_fixes;
    const selected = new Set(fixes.selected);
    const mode = fixes.automatic ? "Automatic fixes" : record.request.scap_rule_ids ? "Selected fixes" : "Available fixes";
    card.summary.append(this.node("p", "", `${mode} · ${selected.size} failed ${selected.size === 1 ? "check" : "checks"} · ${fixes.task_count} planned ${fixes.task_count === 1 ? "task" : "tasks"}.`));
    if (fixes.automatic && fixes.available.length) {
      const remaining = fixes.available.length - selected.size;
      const summary = remaining ? `Other fixes available for individual selection · ${remaining}` : "All available fixes are included.";
      card.summary.append(this.node("p", "compliance-caption", summary));
    }
    if (selected.size) {
      const planned = this.node("details", "", "");
      const ruleList = this.node("ul", "compliance-fix-scroll", "");
      for (const fix of fixes.available) {
        if (!selected.has(fix.id)) continue;
        const item = this.node("li", "", "");
        const tasks = this.node("ul", "", "");
        for (const task of fix.tasks) tasks.append(this.node("li", "", task));
        item.append(this.node("strong", "", fix.title), tasks);
        ruleList.append(item);
      }
      planned.append(this.node("summary", "", "Planned changes"));
      const modules = Object.entries(fixes.modules || {});
      if (modules.length) {
        const versions = modules.map(([name, source]) => name + " " + source.version);
        planned.append(this.node("p", "compliance-caption", "Pinned Ansible modules · " + versions.join(", ")));
      }
      planned.append(ruleList);
      const scope = fixes.automatic
        ? "Automatic fixes can update packages, files and audit settings."
        : "Applying can change system, authentication, and network settings.";
      card.summary.append(this.node("p", "compliance-caption", "This preview uses saved evidence. " + scope), planned);
    }
    if (fixes.manual.length) {
      const manual = this.node("details", "", "");
      const list = this.node("ul", "compliance-fix-scroll", "");
      for (const fix of fixes.manual) list.append(this.node("li", "", `${fix.title} · ${fix.reason}`));
      manual.append(this.node("summary", "", `${fixes.manual.length} checks need manual review`), list);
      card.summary.append(manual);
    }
  }

  renderScapFixPicker(card, record, apply) {
    const fixes = record.plan.scap_fixes;
    const picker = this.node("details", "", "");
    const options = this.node("fieldset", "compliance-fix-picker", "");
    options.append(this.node("legend", "", "Select checks to fix"));
    options.dataset.complianceWrite = "";
    options.disabled = !this.inventory.canWrite() || !!this.readiness.blockers.length;
    const search = this.node("input", "", "");
    search.type = "search";
    search.placeholder = "Filter by title or rule ID";
    search.setAttribute("aria-label", "Filter checks to fix");
    const count = this.node("p", "compliance-caption", "");
    count.setAttribute("role", "status");
    const list = this.node("div", "compliance-fix-scroll", "");
    options.append(search, count, list);
    const selected = new Set(record.request.scap_rule_ids || []);
    const rows = fixes.available.map(fix => {
      const label = this.node("label", "", "");
      const input = this.node("input", "", "");
      input.type = "checkbox";
      input.value = fix.id;
      input.checked = selected.has(fix.id);
      label.append(input, this.node("span", "", fix.title));
      list.append(label);
      return { label, input, text: `${fix.title} ${fix.id}`.toLowerCase() };
    });
    const status = this.node("p", "compliance-caption", "");
    status.setAttribute("role", "status");
    const preview = this.cardButton(card, "Preview selected fixes", () => {
      const ids = Array.from(options.querySelectorAll("input:checked"), input => input.value);
      if (ids.length) this.previewScapFixes(record, ids, status);
    }, true);
    const update = () => {
      const query = search.value.trim().toLowerCase();
      let matches = 0, checked = 0, hidden = 0;
      for (const row of rows) {
        row.label.hidden = !row.text.includes(query);
        if (!row.label.hidden) matches++;
        if (row.input.checked) {
          checked++;
          if (row.label.hidden) hidden++;
        }
      }
      const shown = matches ? `${matches} of ${rows.length} shown` : "No matching checks";
      count.textContent = `${shown} · ${checked} selected` + (hidden ? ` (${hidden} outside filter)` : "");
      preview.hidden = !checked;
    };
    update();
    search.addEventListener("input", update);
    list.addEventListener("change", () => {
      update();
      status.textContent = "";
      this.syncCardPrimary(card.article);
    });
    picker.append(this.node("summary", "", "Choose fixes"), options, status, preview);
    picker.addEventListener("toggle", () => {
      if (apply) apply.hidden = picker.open;
      this.syncCardPrimary(card.article);
    });
    if (!apply) picker.open = true;
    card.summary.append(picker);
    return [preview, options];
  }

  previewScapFixes(record, selected = null, status = null, automatic = false) {
    if (!record || !this.inventory.canWrite() || this.readiness.blockers.length) return;
    const evidence = automatic && this.automaticEvidence(record);
    if (automatic && !evidence) return;
    if (!this.savedAssetMatches(record)) {
      const detail = "The saved host is unavailable. Refresh inventory and review the assessment again.";
      if (status) status.textContent = detail;
      else this.text("compliance-status", detail);
      return;
    }
    if (selected && status) status.textContent = "";
    const request = record.request;
    const started = this.launch({
      ...request,
      action: "preview",
      assessment_of: null,
      preview_id: null,
      scap_fixes_of: record.status === "previewed" ? request.scap_fixes_of : record.id,
      scap_rule_ids: selected,
      scap_selection: automatic ? "automatic" : null,
    }, this.profileLabel(record));
    if (started && evidence) {
      this.run.autoScap = evidence;
      this.run.card.status.textContent += " Automatic fixes will continue to Apply and verification after a successful preview.";
    }
  }

  previewSavedRun(record, status = null) {
    if (!this.canPreviewFixes(record)) return;
    if (this.isScapFixSource(record)) this.previewScapFixes(record, null, status);
    else if (this.restoreSettings(record)) this.start("preview");
  }

  reviewPreview(record) {
    if (record?.status !== "previewed") return;
    const existing = this.previewCards.get(record.id);
    if (existing?.article.isConnected) {
      this.inventory.showView("conversation", false);
      existing.moveToLatest();
      const picker = existing.summary.querySelector(".compliance-fix-picker");
      if (picker && !existing.apply) picker.closest("details").open = true;
      existing.article.focus();
      return;
    }
    const card = this.newWorkflowCard("preview");
    this.setCardTarget(card, record.request.scan, this.profileLabel(record));
    this.finishWorkflowCard(card, record.detail, record);
  }

  setPreviewStatus(card, record, message) {
    const notice = record.remediation?.role_warnings?.notice;
    card.status.textContent = notice ? `${message} ${notice}` : message;
  }

  applyPreview(card, record) {
    const { request } = record;
    if (record.status !== "previewed" || this.readiness.blockers.length ||
        (request.community_fix_id && !this.fixes.validRolePreview(record))) return;
    if (!this.savedAssetMatches(record)) {
      this.setPreviewStatus(card, record, "The saved host is unavailable. Refresh inventory and review the preview again.");
      return;
    }
    const started = this.launch({
      ...request, action: "apply", preview_id: record.id,
      remediation: request.remediation ? { ...request.remediation, check: false } : null,
    }, this.profileLabel(record));
    if (started && (request.community_fix_id || record.plan?.scap_fixes?.automatic)) {
      card.apply?.remove();
      this.syncCardPrimary(card.article);
      this.setPreviewStatus(card, record, "Apply requested. Review the remediation result before making further changes.");
    }
  }

  hasProfileSettings() {
    return this.assessmentFields().slice(COMPLIANCE_SSH_FIELDS.length).every(name => this.fieldComplete(name));
  }

  scanHost(autoRole = null) {
    if (!this.inventory.canWrite() || this.pendingAssessment) return;
    if (autoRole && this.fixes.scanOption?.role !== autoRole) return;
    const remote = this.baselineId === "remote";
    if (remote && !this.projects.ready) return;
    if (!this.hosts().length && !this.readiness.blockers.length) {
      this.requestAssessmentHost();
      return;
    }
    if (!this.hasProfileSettings() || this.readiness.blockers.length || this.ansibleBlocked()) {
      this.start("assess");
      return;
    }
    const hosts = this.hosts();
    if (hosts.length > 1 && this.chosenHostIdentity !== this.selectedIdentity) {
      this.chooseAssessmentTarget("Which host should I assess?", hosts.map(row => ({
        label: row.entry.name ? row.entry.name + " (" + row.entry.value + ")" : row.entry.value,
        select: () => {
          if (this.selectResource(row.id, false, true)) this.scanHost();
        },
      })));
      return;
    }
    const card = this.assessmentConversation();
    card.controls.replaceChildren();
    if (this.hasSshAccess()) {
      this.start("assess", autoRole);
      return;
    }
    this.pendingAssessment = {
      baselineId: this.baselineId,
      projectSequence: remote ? this.projects.sequence : null,
      attemptedLookup: false,
    };
    this.continueAssessmentSetup();
    this.setState();
  }

  stopAssessmentSetup(detail, reviewSsh = false) {
    if (!this.pendingAssessment) return;
    this.pendingAssessment = null;
    if (reviewSsh) return this.offerSshReview(detail);
    this.text("compliance-status", detail);
    this.finishAssessmentCard(detail || `Assessment setup changed. Choose ${this.assessmentAction()} again.`);
  }

  clearSshReview(detail) {
    const card = this.sshReview;
    if (!card) return;
    if (this.el("compliance-status").textContent === card.status.textContent) this.text("compliance-status", "");
    if (detail) card.status.textContent = detail;
    card.controls.replaceChildren();
    this.cardActions.delete(card.article);
    this.sshReview = null;
  }

  offerSshReview(detail) {
    this.clearSshReview();
    this.text("compliance-status", detail);
    const card = this.assessmentCard;
    if (!card) return;
    this.finishAssessmentCard(detail);
    this.sshReview = card;
    const review = this.cardButton(card, "Review SSH settings", () => {
      if (this.sshReview !== card || !this.host()) return;
      const missing = COMPLIANCE_SSH_FIELDS.find(name => !this.fieldComplete(name));
      if (!missing) return;
      if (this.savedRun) this.openHostSetup();
      this.inventory.showView("compliance", false);
      this.openSettings(this.field(missing));
      this.field(missing).focus();
    }, true);
    card.controls.append(review);
    this.setCardPrimary(card, review);
    this.updateSettingsStatus();
    this.updatePrimaryAction();
  }

  continueAssessmentSetup() {
    const pending = this.pendingAssessment;
    if (!pending || this.workflowId) return;
    const remote = pending.projectSequence !== null;
    if (!this.inventory.canWrite() || pending.baselineId !== this.baselineId ||
        (remote && (pending.projectSequence !== this.projects.sequence || !this.projects.ready))) {
      this.stopAssessmentSetup(`Assessment setup changed. Choose ${this.assessmentAction()} again.`);
      return;
    }
    if (!this.hasSshAccess()) {
      this.continueSshSetup(pending);
      return;
    }
    this.pendingAssessment = null;
    this.start("assess");
  }

  continueSshSetup(pending) {
    if (this.accessRequest) {
      this.text("compliance-status", "Checking recorded SSH access…");
    } else if (this.mustChooseEndpoint()) {
      this.pendingAssessment = null;
      const identity = this.selectedIdentity;
      this.chooseAssessmentTarget("Which SSH endpoint should I assess?", this.accessCandidates.map(candidate => ({
        label: (candidate.fields.port ? this.sshEndpoint({ host: this.host().entry.value, port: candidate.fields.port })
          : this.host().entry.value + " · port unknown") + " · " + (candidate.fields.user || "No SSH user recorded"),
        select: () => {
          const current = this.accessCandidates.find(item => item.id === candidate.id);
          if (identity !== this.selectedIdentity || !current) {
            this.finishAssessmentCard(`The recorded endpoint changed. Choose ${this.assessmentAction()} again.`);
            return;
          }
          this.selectEndpoint(current);
          if (this.hasSshAccess()) this.scanHost();
          else this.offerSshReview("This endpoint has incomplete SSH access. Review its connection details.");
        },
      })));
    } else if (pending.attemptedLookup) {
      this.stopAssessmentSetup("No complete SSH access was recovered. Review the missing access in Customize.", true);
    } else {
      pending.attemptedLookup = true;
      if (!this.findAccess()) this.stopAssessmentSetup("Could not look up SSH access. Review the connection details.", true);
    }
  }

  findAccess() {
    const host = this.host();
    if (!host || !this.inventory.canWrite()) return;
    const message = [
      `Find existing SSH access for the selected asset: kind=${JSON.stringify(host.entry.kind)}, host=${JSON.stringify(host.entry.value)}, ledger entry_id=${host.id}.`,
      "Read its ledger profile and credentials, the current conversation, and use recall for earlier container setup/tool output if needed. Recover only previously recorded connection facts: exact reachable SSH host, explicit SSH port, username, existing controller-local private_key_file and independently trusted known_hosts_file references, and sudo when known.",
      "Record confirmed access with ledger op='add', section='credentials', entry containing kind='ssh', host, username, port, private_key_file, known_hosts_file and sudo when known. Different published ports are different SSH endpoints; never guess from a Docker mapping or propagate keys across hosts. If multiple candidates exist, retain their distinct ports and explain the choice.",
      "This is access discovery only: do not start/stop containers, scan, authenticate, remediate, create keys, write credential files, or add host-key trust. Do not print private-key contents, passwords or tokens in your reply. If only a raw secret or password exists and the required file references are unavailable, explain what is missing. The GUI will retrieve the recorded file references; normal tool approvals apply.",
    ].join("\n\n");
    const messageId = this.inventory.startWorkflow(message, null, null, !!this.assessmentCard);
    if (messageId) {
      this.workflowId = messageId;
      this.workflowError = null;
      this.text("compliance-status", "Finding recorded access…");
      this.el("compliance-workflow-output").textContent = "";
      this.setState();
    }
    return !!messageId;
  }

  showInvalidAssessmentSettings(field, detail) {
    this.text("compliance-status", detail);
    if (this.assessmentCard) {
      this.finishAssessmentCard(detail);
      this.inventory.showView("compliance", false);
    }
    this.openSettings(field);
    field.focus();
  }

  start(action, autoRole = null) {
    const assessmentOf = this.assessmentOf;
    this.assessmentOf = null;
    const host = this.host();
    if (!host || !this.inventory.canWrite() || !["assess", "preview"].includes(action)) return;
    if (this.readiness.blockers.length) {
      this.text("compliance-status", "Resolve the conditions listed above before running.");
      return;
    }
    const baseline = this.baseline();
    const openscap = this.isOpenScap();
    const preset = this.scapPreset();
    const custom = this.customProfile();
    const auto = this.baselineId === "auto";
    if ((openscap || custom || auto) && action !== "assess") return;
    if (this.ansibleBlocked()) {
      const field = this.ansibleSupported === false ? this.field("scap_datastream") : this.el("compliance-scap-recheck");
      this.showInvalidAssessmentSettings(field, this.ansibleUnavailableMessage());
      return;
    }
    if (openscap && !preset && !this.fieldComplete("scap_sha256")) {
      const field = this.fieldComplete("scap_datastream") ? this.el("compliance-scap-inspect") : this.field("scap_datastream");
      this.showInvalidAssessmentSettings(field, "Inspect the datastream before scanning.");
      return;
    }
    if (this.baselineId === "remote" && (action !== "assess" || !this.projects.ready || this.projects.preparation)) {
      this.text("compliance-status", "Prepare the profile and scan the host before reviewing fixes.");
      return;
    }
    const required = this.assessmentFields();
    const customFields = ["profile", "inputs_file", "automation_profile", "playbook", "host_alias", "vars_file"];
    if (!openscap && !baseline && action !== "assess") required.push("automation_profile", "playbook", "host_alias");
    const values = {};
    for (const input of this.form.querySelectorAll("input, select")) {
      if (input.type === "checkbox" || !input.name) continue;
      input.required = required.includes(input.name);
      if ((!openscap || preset) && input.name.startsWith("scap_")) continue;
      if (customFields.includes(input.name) && (baseline || openscap || custom || auto || (action === "assess" && !["profile", "inputs_file"].includes(input.name)))) continue;
      values[input.name] = input.value.trim();
      if (!input.checkValidity() || (input.required && !values[input.name]) || /[\x00-\x1f\x7f]/.test(values[input.name])) {
        this.showInvalidAssessmentSettings(input, "Complete the connection and selected profile settings to continue.");
        input.reportValidity();
        return;
      }
    }
    if (!baseline && action === "preview" && ["all", "ungrouped"].includes(values.host_alias)) {
      this.text("compliance-status", "Choose a single host alias, not an inventory group.");
      return;
    }
    const scan = {
      host: host.entry.value, user: values.user, port: Number(values.port),
      profile: auto ? "auto" : custom?.id || preset?.filename ||
        (openscap ? values.scap_datastream : baseline?.profile || values.profile),
      private_key_file: values.private_key_file, known_hosts_file: values.known_hosts_file, sudo: this.field("sudo").checked,
    };
    if (auto) {
      this.startRecommendation(host.id, scan);
      return;
    }
    if (openscap && (!preset || preset.openscap.sha256)) scan.openscap = preset?.openscap || {
      distribution: values.scap_distribution, version: values.scap_version,
      profile_id: values.scap_profile_id, sha256: values.scap_sha256,
    };
    if (!baseline && !openscap && values.inputs_file) scan.inputs_file = values.inputs_file;
    const remediation = baseline || action === "assess" ? null : {
      action: "run", profile: values.automation_profile, playbook: values.playbook,
      limit: values.host_alias, check: true, bootstrap_python: true,
      vars_files: values.vars_file ? [values.vars_file] : [],
    };
    const label = custom?.name || baseline?.name || preset?.name || (openscap ? values.scap_profile_id : this.baselineId === "remote" ? this.projects.selectedName() : "Custom baseline");
    if (autoRole && (action !== "assess" || assessmentOf || this.baselineId !== "remote" || this.fixes.scanOption?.role !== autoRole)) return;
    this.launch({
      action, resource_id: host.id, baseline_id: baseline?.id || null, scan,
      ...(preset ? { scap_preset_id: preset.id } : {}),
      ...(custom ? { custom_profile: { id: custom.id, revision: custom.revision } } : {}),
      remediation, bootstrap_python: action === "preview",
      assessment_of: action === "assess" ? assessmentOf : null,
    }, label, autoRole);
  }

  startRecommendation(resourceId, scan) {
    const card = this.assessmentConversation();
    card.controls.replaceChildren();
    this.setCardTarget(card, scan, "Profile recommendation");
    const goal = this.el("compliance-auto-goal").value;
    const request = { action: "recommend", goal, resource_id: resourceId, scan };
    this.workflowError = null;
    const id = this.inventory.startWorkflow("Identify the host platform for assessment", request, null, true);
    if (!id) {
      this.finishAssessmentCard("Could not start host detection. Check the connection and try again.");
      return;
    }
    this.workflowId = id;
    this.recommendation = { id, card, scan, resourceId, goal, result: null };
    this.text("compliance-status", "Checking the selected host's Linux release…");
    this.updateSettingsStatus();
  }

  clearRecommendationStatus() {
    if (this.recommendationOutcome) this.text("compliance-status", "");
  }

  offerProfileReview(card) {
    const review = this.cardButton(card, "Review assessment setup", () => {
      this.el("compliance-setup").open = true;
      this.inventory.showView("compliance", false);
      const target = this.baselineId === "auto" ? this.setupAction() : this.el("compliance-profile-search");
      target?.focus();
    });
    card.controls.replaceChildren(review);
    this.setCardPrimary(card, review);
    card.moveToLatest();
  }

  finishRecommendation(type, payload) {
    const { card, scan, result, resourceId, goal, unmatched } = this.recommendation;
    this.recommendation = null;
    this.workflowId = null;
    this.assessmentCard = null;
    const candidate = result && this.projects.catalog.find(item => item.id === result.id);
    const detail = payload.stopped ? "Host detection stopped." : type === "user.message.rejected"
      ? payload.detail : this.workflowError;
    card.status.textContent = detail || (candidate ? `Recommended profile · ${candidate.name}`
      : "No profile recommendation was received. Choose a profile manually or request another recommendation.");
    this.text("compliance-status", card.status.textContent);
    const missing = !payload.stopped && type !== "user.message.rejected" && !candidate && (!detail || unmatched);
    this.recommendationOutcome = missing ? "missing" : detail ? "failed" : "matched";
    this.updateSettingsStatus();
    this.updatePrimaryAction();
    if (!candidate || detail) return this.offerProfileReview(card);
    card.summary.append(this.node("p", "", result.reason));
    if (candidate.openscap) {
      card.summary.append(this.node("p", "compliance-caption", "Scan with root or noninteractive sudo to use automatic or individual fixes."));
    }
    const sameEndpoint = () => {
      const current = this.host();
      return current?.id === resourceId && current.entry.value === scan.host &&
        COMPLIANCE_SSH_FIELDS.every(name => name === "port" ? scan.port === Number(this.field(name).value)
          : scan[name] === this.field(name).value.trim()) && scan.sudo === this.field("sudo").checked;
    };
    const role = (scan.user === "root" || scan.sudo) && this.fixes.roleFor(candidate.url);
    const proceed = automatic => {
      if (this.el("compliance-auto-goal").value !== goal) {
        card.status.textContent = "The benchmark changed. Find a matching profile again before scanning.";
        return this.offerProfileReview(card);
      }
      if (!sameEndpoint() || this.baselineId !== "auto" || this.assessmentCard) {
        card.status.textContent = "The selected SSH endpoint changed. Request a new recommendation for the current host.";
        return this.offerProfileReview(card);
      }
      card.controls.replaceChildren();
      if (candidate.openscap) {
        this.selectScapPreset(candidate.id);
        this.scanHost();
      } else if (automatic) {
        this.projects.select(candidate.url, { card, scan, role, resourceId, sameEndpoint });
      } else {
        this.projects.select(candidate.url);
        this.el("compliance-setup").open = true;
        this.inventory.showView("compliance");
        this.el("compliance-launch-heading").focus();
      }
    };
    const action = candidate.openscap ? "Scan with recommended profile" : "Review recommended profile";
    const scanButton = this.cardButton(card, action, () => proceed(false), true);
    card.controls.append(scanButton);
    let automatic;
    if (role) {
      const notice = this.fixes.roleNotice(role);
      notice.firstElementChild.append(this.node("p", "", ComplianceFixLibrary.scanNotice));
      card.summary.append(notice);
      automatic = this.fixes.automaticButton(card, notice, () => proceed(true));
      card.controls.append(automatic);
    }
    this.setCardPrimary(card, automatic, scanButton);
    card.moveToLatest();
  }

  hasContinuation() {
    return Boolean(this.run?.autoRole || this.run?.autoScap || this.projects.autoScan || this.fixes.pending?.destination?.startPreview);
  }

  launch(request, label, autoRole = null) {
    const { action, scan } = request;
    const assessment = action === "assess";
    if (!assessment) {
      this.pendingAssessment = null;
      this.finishAssessmentCard("Assessment setup ended when the fix workflow started.");
    }
    const card = assessment ? this.assessmentConversation() : this.newWorkflowCard(action);
    card.controls.replaceChildren();
    this.setCardTarget(card, scan, label);
    const message = `${action} compliance for ${scan.host} against ${label}.`;
    const messageId = this.inventory.startWorkflow(message, request, null, true);
    if (!messageId) {
      const detail = "Unable to start. Check the connection and wait for current work to finish.";
      if (assessment) this.finishAssessmentCard(detail);
      else this.finishWorkflowCard(card, detail);
      this.text("compliance-status", detail);
      return;
    }
    this.clearDockerCheck();
    this.savedRun = null;
    this.defaultFilterRunId = null;
    this.assessmentOf = null;
    this.el("compliance-run-review").hidden = true;
    this.workflowId = messageId;
    this.workflowError = null;
    this.run = { messageId, action, card, record: null, request, autoRole };
    this.startElapsedTime(card);
    this.result("Workflow started", `${this.sshEndpoint(scan)} · ${label}. Follow progress and approvals in Conversation.`);
    this.el("compliance-workflow-output").textContent = "";
    const status = { assess: "Starting assessment…", preview: "Starting preview…", apply: "Starting remediation…" };
    this.text("compliance-status", status[action]);
    if (autoRole) {
      card.status.textContent += action === "assess" ? " Automatic fixes enabled. Failed checks will trigger a whole-role preview." : " A successful preview will continue to apply and verify.";
    }
    return true;
  }

  result(title, detail, record = null) {
    this.el("compliance-result").hidden = false;
    const saved = record && record.status !== "running" && !record.persistence_error && record.id !== this.run?.record?.id;
    const labels = { assess: "Saved assessment", preview: "Saved preview", apply: "Saved remediation" };
    this.el("compliance-result-source").hidden = !saved;
    this.text("compliance-result-source", saved ? labels[record.request.action] : "");
    this.el("compliance-review-apply").hidden = record?.status !== "previewed" || !!record.persistence_error ||
      (this.isScapFixSource(record) && !record.request.scap_rule_ids?.length && !record.plan?.scap_fixes?.available?.length);
    this.text("compliance-review-apply", saved ? "Open saved preview" : "Open preview");
    this.text("compliance-result-title", title);
    this.text("compliance-result-detail", detail);
    this.el("compliance-ask").hidden = !saved || !record.assessment_question;
    const notice = this.el("compliance-outcome-notice");
    notice.textContent = record?.detail || "";
    this.offerDockerCheck(record, notice, this.el("compliance-reassess"));
    notice.hidden = !record || (!record.remediation?.role_warnings && ["attention", "passed", "verified"].includes(record.status));
    if (this.offerAnsibleLog(record) && record.status !== "running") {
      const log = this.node("button", "inventory-button", "View Ansible log");
      log.type = "button";
      log.addEventListener("click", () => this.openEvidence(record, "remediation"));
      notice.hidden = false;
      notice.append(" ", log);
    }
  }

  handleWorkflowEvent(type, payload, conversation = false) {
    this.projects.handleWorkflowEvent(type, payload);
    this.handleEvent(type, payload);
    if (type === "compliance.recommended" && this.recommendation) {
      this.recommendation.result = payload;
      return;
    }
    this.el("compliance-workflow-details").hidden = false;
    this.el("compliance-run-details").hidden = false;
    if (type === "tool.start" && this.fixes.pending?.type !== "compliance.fix.import") {
      const stages = { exec: this.recommendation ? "Reading the host Linux release…" : "Working…", compliance_scan: this.savedRun?.stage === "verification" ? "Verifying baseline…" : "Assessing baseline…",
        ansible: this.run?.action === "preview" ? "Previewing changes…" : "Applying baseline…",
        write: "Preparing configuration…", ledger: "Updating engagement context…", recall: "Retrieving known context…" };
      this.text("compliance-status", stages[payload.name] || "Working…");
    }
    if (type === "tool.result") {
      const output = this.el("compliance-workflow-output");
      output.textContent += `\n${payload.success ? "Finished" : "Failed"}: ${payload.name}\n${payload.error || payload.output || ""}\n`;
      output.textContent = output.textContent.slice(-32000);
    }
    if (["error", "provider.error"].includes(type)) {
      this.workflowError = payload.detail || null;
      if (this.recommendation) this.recommendation.unmatched = payload.code === "no_matching_profile";
    }
    if (conversation && this.workflowError && ["error", "provider.error"].includes(type)) {
      this.text("compliance-status", this.workflowError);
    }
    if (["error", "provider.error", "log.warning"].includes(type) ||
      (!conversation && type === "assistant.message")) {
      const output = this.el("compliance-workflow-output");
      output.textContent = (output.textContent + "\n" + (payload.content || payload.detail || payload.message || "")).slice(-32000);
    }
  }

  handleEvent(type, payload) {
    if (type === "compliance.docker.check") {
      if (this.dockerRequest && payload.context_id === this.inventory.contextId &&
          payload.request_id === this.dockerRequest.id && payload.run_id === this.dockerRequest.run) {
        const ready = payload.docker_available === true;
        this.finishDockerCheck(ready
          ? "Docker is ready. Choose Restart assessment to try again."
          : payload.detail || "Docker is unavailable. Check the controller and try again.", ready);
      }
      return;
    }
    if (["mode.changed", "approval.cancelled", "error", "provider.error"].includes(type) ||
        (type === "approval.resolved" && payload.decision === "deny") ||
        (type === "tool.result" && payload.success === false) ||
        (type === "user.message.stopping" && [this.run?.messageId, this.fixes.pending?.id].includes(payload.message_id))) {
      this.fixes.cancelContinuation();
    }
    if (type === "user.message.rejected" || type === "user.message.complete") this.fixes.handle(type, payload);
    if (["compliance.fixes", "compliance.fix.import", "compliance.fix.review", "compliance.fix.plan"].includes(type)) {
      this.fixes.handle(type, payload);
      return;
    }
    if (type === "compliance.custom.save") {
      this.builder.handle(payload);
      return;
    }
    const projectPreparation = payload.message_id === this.projects.preparation?.id ? this.projects.preparation : null;
    this.projects.handle(type, payload);
    if (type === "compliance.datastream.inspect" || type === "compliance.ansible.check") {
      this.receiveScapResult(type, payload);
      return;
    }
    if (type === "compliance.controls") {
      const request = this.controlsRequest;
      if (!request || payload.context_id !== this.inventory.contextId || payload.run_id !== this.savedRun?.id || payload.request_id !== request.id) return;
      this.controlsRequest = null;
      clearTimeout(this.controlsTimer);
      if (request.key === this.controlsKey && payload.retry_after_ms && Date.now() < this.controlsRetryDeadline) {
        clearTimeout(this.controlsDebounce);
        this.controlsDebounce = setTimeout(() => this.requestControls(), payload.retry_after_ms);
        return;
      }
      if (request.key === this.controlsKey) {
        this.controlsResult = payload;
        if (Number.isInteger(payload.page)) {
          this.controlsPage = payload.page;
          this.controlsQuery = { ...this.controlsQuery, page: payload.page };
          this.controlsKey = this.controlQueryKey(this.controlsQuery);
        }
      }
      this.renderControlRows(this.controlsPage);
      this.setState();
      return;
    }
    if (type === "compliance.control" || type === "compliance.export" || type === "compliance.export.chunk") {
      if (payload.context_id !== this.inventory.contextId || payload.run_id !== this.savedRun?.id) return;
      if (type === "compliance.control" && payload.request_id === this.controlRequest) {
        this.controlRequest = null;
        clearTimeout(this.controlTimer);
        if (payload.control) this.showControlDetail(payload.control);
        else this.text("compliance-control-status", payload.detail || "Control evidence is unavailable.");
      }
      if (type !== "compliance.control") this.receiveExport(type, payload);
      return;
    }
    if (["session.ready", "mode.changed", "engagement.resumed"].includes(type) && payload.compliance) {
      this.readiness = payload.compliance;
      this.renderReadiness();
    }
    if (type === "compliance.snapshot" || type === "compliance.updated") {
      if (payload.context_id !== this.inventory.contextId) return;
      if (type === "compliance.updated" && this.run && payload.message_id === this.run.messageId) {
        this.run.record = payload.run;
        if (payload.run.detail) this.run.card.status.textContent = payload.run.detail;
      }
      const records = type === "compliance.snapshot" ? payload.runs : [payload.run];
      if (type === "compliance.snapshot") this.records.clear();
      for (const record of records || []) this.records.set(record.id, record);
      if (type === "compliance.snapshot" && this.guide.waitingForHistory) this.guide.render();
      this.renderHistory();
      if (type === "compliance.updated" && (this.recordMatchesHost(payload.run) || payload.message_id === this.run?.messageId)) this.showSavedRun(payload.run);
      else if (type === "compliance.snapshot" && this.savedRun && this.records.has(this.savedRun.id)) this.showSavedRun(this.records.get(this.savedRun.id));
      else if (type === "compliance.snapshot" && !this.savedRun && this.autoShowHistory) {
        const latest = records?.find(record => this.recordMatchesHost(record));
        if (latest) this.showSavedRun(latest);
      }
      return;
    }
    if (type === "compliance.evidence") {
      if (payload.context_id !== this.inventory.contextId || payload.run_id !== this.savedRun?.id) return;
      const evidence = this.el("compliance-evidence-preview");
      if (!this.evidenceRequest || payload.request_id !== this.evidenceRequest || payload.phase !== evidence.dataset.phase) return;
      this.clearEvidenceRequest();
      evidence.hidden = false;
      this.text("compliance-evidence-preview", payload.body || payload.detail || "No evidence available.");
      if (payload.phase === "remediation" && payload.success === true && payload.body?.trim()) {
        this.warningLogId = payload.run_id;
        this.updatePrimaryAction();
      }
      evidence.scrollTop = payload.phase === "remediation" ? evidence.scrollHeight : 0;
      if (document.activeElement === evidence) evidence.scrollIntoView({ block: "center" });
      return;
    }
    this.receiveAccess(type, payload);
    if (this.recommendation?.id === payload.message_id && ["user.message.complete", "user.message.rejected"].includes(type)) {
      this.finishRecommendation(type, payload);
      return;
    }
    if (type === "approval.request" && this.workflowId) this.text("compliance-status", "Approval required to continue.");
    if (payload.message_id === this.workflowId && ["user.message.complete", "user.message.rejected"].includes(type)) {
      const accessDiscovery = !this.run && !projectPreparation;
      this.text("compliance-status", this.completionStatus(type, payload, projectPreparation));
      this.workflowId = null;
      if (accessDiscovery) {
        if (payload.stopped || type === "user.message.rejected" || this.workflowError) {
          this.stopAssessmentSetup(this.completionStatus(type, payload, null), !payload.stopped);
        }
        this.requestAccess(true);
      }
    }
    if (!this.run) return;
    const run = this.run;
    if (["user.message.complete", "user.message.rejected"].includes(type) && payload.message_id === run.messageId) {
      if (!this.savedRun || this.savedRun.status === "running") this.result(
        payload.stopped ? "Workflow stopped" : type === "user.message.rejected" ? "Workflow could not start" : "Refreshing saved assessment",
        payload.detail || "No verified assessment result received yet. Refresh assessment history to review the server-recorded outcome.",
      );
      const record = run.record?.status !== "running" ? run.record : null;
      const detail = this.completionStatus(type, payload, null) || record?.detail || "Workflow ended without a confirmed result.";
      if (run.action === "assess") this.finishAssessmentCard(detail, record);
      else this.finishWorkflowCard(run.card, detail, record);
      this.run = null;
      this.workflowId = null;
      this.fixes.finishRun(run, type === "user.message.complete" && !payload.stopped);
      this.refreshHistory();
    }
  }

  completionStatus(type, payload, projectPreparation) {
    if (payload.stopped) return "Workflow stopped.";
    if (type === "user.message.rejected") return payload.detail;
    if (projectPreparation) {
      if (projectPreparation.error) return projectPreparation.error;
      return "Project preparation finished. Review its ready status above.";
    }
    const run = this.run?.messageId === payload.message_id ? this.run : null;
    const outcomes = { failed: "failed", blocked: "was blocked", interrupted: "was interrupted", incomplete: "is incomplete" };
    if (run?.record && outcomes[run.record.status]) {
      const subject = { assess: "Assessment", preview: "Preview", apply: "Remediation" }[run.action] || "Workflow";
      return `${subject} ${outcomes[run.record.status]}: ${run.record.detail}`;
    }
    if (!run?.record && this.workflowError) return `Workflow failed: ${this.workflowError}`;
    if (!run) return this.pendingAssessment ? "Checking the recovered SSH access…"
      : `Access lookup finished. Review the SSH connection, then choose ${this.assessmentAction()}.`;
    if (this.savedRun && this.savedRun.status !== "running") return "";
    return "No saved assessment result was received. Check the activity log or refresh assessment history.";
  }

  renderReadiness() {
    const { blockers = [], mode_notice: notice } = this.readiness;
    const items = blockers.map(text => this.node("li", "compliance-check-blocked", `${text}.`));
    if (notice) items.push(this.node("li", "", notice));
    this.el("compliance-precondition-list").replaceChildren(...items);
    this.el("compliance-preconditions").hidden = !items.length;
    this.setState();
  }

  refreshHistory() {
    if (!this.inventory.connected || !this.inventory.contextId) return;
    this.inventory.send({ type: "compliance.list", context_id: this.inventory.contextId });
  }

  openSavedRun(record) {
    const asset = this.inventory.entries.get(record.request.resource_id);
    if (asset?.entry.value === record.request.scan.host) this.selectResource(asset.id, false, true);
    // Explicit navigation to the same result should leave setup. Background refreshes should not.
    const setup = this.el("compliance-setup");
    setup.open = false;
    delete setup.dataset.record;
    this.clearRecommendationStatus();
    this.showSavedRun(record);
  }

  renderHistory() {
    const records = Array.from(this.records.values()).sort((a, b) => b.created_at.localeCompare(a.created_at));
    this.el("compliance-history-details").hidden = !records.length;
    this.el("compliance-history").replaceChildren(...records.map(record => {
      const button = this.node("button", "compliance-history-item", "");
      button.type = "button";
      let status = record.status;
      if (status === "previewed" && record.plan?.scap_fixes?.available?.length) {
        const selected = record.request.scap_rule_ids?.length;
        status += selected ? ` · ${selected} selected` : " · Choose fixes";
        status += ` · ${record.id.slice(0, 8)}`;
      }
      button.append(this.node("strong", "", `${this.sshEndpoint(record.request.scan)} · ${this.profileLabel(record)}`),
        this.node("span", "", `${status} · ${new Date(record.updated_at).toLocaleString()}`));
      button.addEventListener("click", () => this.openSavedRun(record));
      return button;
    }));
    if (!records.length) this.el("compliance-history").append(this.node("p", "compliance-caption", "No saved assessments in this engagement."));
  }

  clearEvidenceRequest() {
    clearTimeout(this.evidenceTimer);
    this.evidenceRequest = null;
    if (this.warningLogId) {
      this.warningLogId = null;
      this.updatePrimaryAction();
    }
  }

  openEvidence(record, phase) {
    if (!this.inventory.connected || record.id !== this.savedRun?.id) return;
    this.clearEvidenceRequest();
    this.el("compliance-run-details").open = true;
    const evidence = this.el("compliance-evidence-preview");
    evidence.dataset.phase = phase;
    evidence.hidden = false;
    evidence.textContent = "Loading saved evidence…";
    evidence.tabIndex = -1;
    evidence.focus();
    this.evidenceRequest = crypto.randomUUID();
    const sent = this.inventory.send({ type: "compliance.evidence", context_id: this.inventory.contextId,
      run_id: record.id, request_id: this.evidenceRequest, phase });
    if (!sent) {
      this.clearEvidenceRequest();
      evidence.textContent = "Could not request saved evidence. Reconnect and try again.";
      return;
    }
    this.evidenceTimer = setTimeout(() => {
      this.clearEvidenceRequest();
      evidence.textContent = "The evidence took too long to load. Retry by selecting it again.";
    }, 30000);
  }

  showSavedRun(record) {
    if (this.savedRun?.id !== record.id) {
      this.el("compliance-evidence-preview").hidden = true;
      delete this.el("compliance-evidence-preview").dataset.phase;
      this.closeReviewRequests();
      this.el("compliance-control-search").value = "";
      this.el("compliance-control-filter").value = "all";
      this.defaultFilterRunId = null;
      this.el("compliance-control-impact").value = "all";
      this.el("compliance-control-sort").value = "priority";
      this.el("compliance-setup").open = false;
    }
    this.savedRun = record;
    this.updateSetupSummary(record);
    const stoppedWithoutResults = record.request.action === "assess" &&
      ["failed", "blocked", "interrupted", "incomplete"].includes(record.status) &&
      !record.controls?.length && !record.before && !record.after;
    this.el("compliance-run-review").hidden = stoppedWithoutResults;
    this.el("compliance-run-details").hidden = false;
    const titles = { running: "Workflow in progress", previewed: "Preview ready for review", verified: "Baseline verified", passed: "Baseline checks passed", attention: "Baseline needs attention", interrupted: "Workflow interrupted", failed: "Workflow needs review", blocked: "Workflow blocked", incomplete: "Workflow incomplete" };
    this.result(titles[record.status] || record.status, `${this.sshEndpoint(record.request.scan)} · ${this.profileLabel(record)}`, record);
    this.el("compliance-result").dataset.status = record.status;
    this.text("compliance-run-detail", record.detail);
    for (const line of record.scap_verification || []) {
      this.el("compliance-run-detail").append(document.createElement("br"), line);
    }
    this.text("compliance-run-time", new Date(record.updated_at).toLocaleString());
    const stages = record.request.action === "assess" ? ["readiness", "assessment"] : record.request.action === "preview" ? ["readiness", "assessment", "preview"] : ["readiness", "assessment", "remediation", "verification"];
    this.el("compliance-stages").replaceChildren(...stages.map(stage => {
      const node = this.node("li", "", stage);
      if (stage === record.stage) node.setAttribute("aria-current", "step");
      return node;
    }));
    this.text("compliance-readiness-context", stoppedWithoutResults ? "No assessment results were recorded for this run."
      : record.status === "running" ? "Checks performed before execution." : "Preflight checks recorded before execution. Assessment outcomes are shown above.");
    this.el("compliance-readiness").replaceChildren(...(record.readiness || []).map(check => this.node("li", `compliance-check-${check.status}`, `${check.name}: ${check.detail}`)));
    const project = record.plan?.profile_bundle;
    this.text("compliance-plan-summary", [record.plan?.changes || "Preparing plan…", this.scapReleaseLabel(record), project ? `${project.name} · version ${project.version || "unknown"} · ${project.dependencies.length} bundled ${project.dependencies.length === 1 ? "dependency" : "dependencies"}` : ""].filter(Boolean).join(" · "));
    const evidence = {};
    for (const phase of ["before", "after", "remediation"]) {
      if (record[phase]) evidence[phase] = Object.fromEntries(Object.entries(record[phase]).filter(([key]) => key.endsWith("artifact") || key === "artifact_directory" || key === "profile_sha256"));
    }
    this.text("compliance-plan-evidence", JSON.stringify({ plan: record.plan, evidence }, null, 2));
    const latestPhase = this.assessmentPhase(record);
    const report = record.request.action === "assess" ? record[latestPhase] : record.after || record.before;
    const counts = report?.counts;
    if (counts && this.defaultFilterRunId !== record.id) {
      this.el("compliance-control-filter").value = counts.failed ? "failed" : counts.error ? "error" : "all";
      this.defaultFilterRunId = record.id;
    }
    this.el("compliance-metrics").hidden = !counts;
    this.el("compliance-metrics").replaceChildren(...(counts ? [
      ["Evaluated", (counts.passed || 0) + (counts.failed || 0), ""],
      ["Passed", counts.passed, "passed"], ["Failed", counts.failed, "failed"], [counts.error === 1 ? "Error" : "Errors", counts.error, "error"],
    ].map(([label, value, status]) => {
      const metric = this.node(status ? "button" : "div", `compliance-metric ${status ? "compliance-metric-" + status : ""}`, "");
      if (status) {
        metric.type = "button";
        metric.dataset.outcome = status;
        metric.setAttribute("aria-label", `Show ${status === "error" ? "errored" : status} checks`);
        metric.addEventListener("click", () => this.filterByOutcome(status));
      }
      metric.append(this.node("strong", "", String(value ?? 0)), this.node("span", "", label));
      return metric;
    }) : []));
    const excluded = report?.xccdf_counts;
    this.text("compliance-coverage-note", excluded
      ? `${excluded.notapplicable || 0} not applicable · ${excluded.notselected || 0} outside this profile${report.has_inconclusive_results ? " · Some results are inconclusive" : ""}`
      : counts ? Object.entries(counts).filter(([key, value]) => !["passed", "failed", "error"].includes(key) && value).map(([key, value]) => `${value} ${key.replaceAll("_", " ")}`).join(" · ") : "");
    this.renderControlRows(this.controlsPage);
    this.text("compliance-controls-notice", this.hasControlEvidence()
      ? (report ? "" : "Checks from the previous assessment are listed as unassessed until the reassessment has results.")
      : counts && report.controls_truncated ? "Only the saved summary is available here. Complete results require the original evidence."
      : record.controls?.length ? "Showing the saved summary." : "No verified assessment evidence received yet.");
    const actions = [];
    for (const phase of ["before", "after", "remediation"]) {
      if (!record[phase]) continue;
      const button = this.node("button", "inventory-button", `${phase === "remediation" ? "Remediation log" : record.request.action === "assess" ? (latestPhase === "after" ? `${phase === "after" ? "Latest" : "Previous"} evidence` : "Assessment evidence") : `${phase} evidence`}`);
      button.type = "button";
      button.addEventListener("click", () => this.openEvidence(record, phase));
      actions.push(button);
    }
    this.el("compliance-evidence-actions").replaceChildren(...actions);
    this.el("compliance-review-apply").disabled = !this.inventory.canWrite();
    this.text("compliance-reassess", this.canRestartAssessment(record) ? "Restart assessment" : "Rescan saved profile");
    this.setState();
  }

  assessmentPhase(record) {
    return record?.after || record?.request.assessment_of ? "after" : "before";
  }

  filterByOutcome(status) {
    this.el("compliance-control-search").value = "";
    this.el("compliance-control-impact").value = "all";
    this.el("compliance-control-filter").value = status;
    this.renderControlRows();
  }

  setNewFailures(count) {
    const button = this.el("compliance-new-failures");
    const option = this.el("compliance-new-failure-option");
    const available = Number.isInteger(count) && count > 0;
    button.hidden = !available;
    option.hidden = option.disabled = !available;
    if (available) button.textContent = `Review ${count} new ${count === 1 ? "failure" : "failures"}`;
  }

  hasControlEvidence() {
    return [this.savedRun?.before, this.savedRun?.after].some(phase => phase?.report_artifact);
  }

  controlReportHashes() {
    return [this.savedRun?.before?.report_sha256 ?? null, this.savedRun?.after?.report_sha256 ?? null];
  }

  controlQueryKey(query) {
    return JSON.stringify([this.inventory.contextId, this.savedRun?.id, this.controlReportHashes(), query]);
  }

  controlOutcome(control, phase) {
    return control[phase + "_xccdf_result"] === "notselected" ? "outside_profile" : control[phase] || "unassessed";
  }

  outcomeCell(status = "unassessed") {
    const cell = this.node("td", `compliance-outcome-${status}`, "");
    cell.append(this.node("span", "compliance-status-badge", status.replaceAll("_", " ")));
    return cell;
  }

  impactBand(control) {
    if (control.severity) return control.severity;
    const impact = control.impact;
    if (impact == null) return "unknown";
    if (impact < 0.01) return "none";
    return impact >= 0.7 ? "high" : impact >= 0.4 ? "medium" : "low";
  }

  impactCell(control) {
    const band = this.impactBand(control);
    const label = band[0].toUpperCase() + band.slice(1);
    return this.node("td", "compliance-impact", control.impact == null ? label : `${label} · ${control.impact}`);
  }

  requestControls() {
    if (this.controlsRequest || !this.inventory.connected || !this.hasControlEvidence() || !this.controlsQuery) return;
    if (this.exportRequest || this.controlRequest) {
      this.controlsDebounce = setTimeout(() => this.requestControls(), 200);
      return;
    }
    const request = { id: crypto.randomUUID(), key: this.controlsKey };
    this.controlsRequest = request;
    const sent = this.inventory.send({ type: "compliance.controls", context_id: this.inventory.contextId,
      run_id: this.savedRun.id, request_id: request.id, report_hashes: this.controlReportHashes(), query: this.controlsQuery });
    const failed = () => {
      if (this.controlsRequest !== request) return;
      this.controlsRequest = null;
      if (request.key === this.controlsKey) this.controlsResult = { detail: "Checks could not be loaded. Retry when connected." };
      this.renderControlRows(this.controlsPage);
      this.setState();
    };
    if (!sent) failed();
    else this.controlsTimer = setTimeout(failed, 30000);
    this.setState();
  }

  stepControlsPage(direction) {
    if (!this.inventory.connected) return;
    const page = this.controlsPage + direction;
    if (page >= 1 && page <= this.controlsResult?.pages) {
      this.renderControlRows(page);
    }
  }

  renderControlRows(page = 1) {
    const search = this.el("compliance-control-search").value.trim().toLowerCase();
    const filter = this.el("compliance-control-filter").value;
    const impact = this.el("compliance-control-impact").value;
    const sort = this.el("compliance-control-sort").value;
    const complete = this.hasControlEvidence();
    const query = { search, outcome: filter, impact, sort, page, page_size: Number(this.el("compliance-page-size").value) };
    const key = this.controlQueryKey(query);
    if (complete && key !== this.controlsKey) {
      this.controlsKey = key;
      this.controlsRetryDeadline = Date.now() + 15000;
      this.controlsResult = null;
      this.controlsPage = page;
      this.controlsQuery = query;
      clearTimeout(this.controlsDebounce);
      this.controlsDebounce = setTimeout(() => this.requestControls(), 200);
    } else if (complete && !this.controlsResult && !this.controlsRequest) {
      clearTimeout(this.controlsDebounce);
      this.controlsDebounce = setTimeout(() => this.requestControls(), 200);
    }
    const result = complete ? this.controlsResult || (!this.inventory.connected ? { detail: "Connection lost. Reconnect and retry loading checks." } : null) : null;
    const useSummary = !complete || !!result?.detail;
    if (useSummary || result) this.setNewFailures(result?.new_failures);
    const controls = useSummary ? this.savedRun?.controls || [] : result?.controls || [];
    const assessmentOnly = this.savedRun?.request.action === "assess";
    const latestPhase = this.assessmentPhase(this.savedRun);
    this.el("compliance-impact-heading").hidden = false;
    this.text("compliance-impact-heading", this.savedRun?.request.scan.openscap ? "Severity" : "Impact");
    this.el("compliance-before-heading").textContent = assessmentOnly ? "Result" : "Before";
    this.el("compliance-after-heading").hidden = !!assessmentOnly;
    const table = this.el("compliance-controls").closest("table");
    table.classList.toggle("compliance-comparison", !assessmentOnly);
    const labels = Array.from(table.tHead.rows[0].cells, cell => cell.textContent);
    const visible = !useSummary ? controls : controls.filter(control => {
      const latest = this.controlOutcome(control, latestPhase);
      return (impact === "all" || this.impactBand(control) === impact) &&
        (filter === "all" || (filter === "unresolved" ? !["passed", "outside_profile"].includes(latest) : latest === filter)) &&
        [control.control_id, control.title, control.profile].join(" ").toLowerCase().includes(search);
    });
    if (useSummary && sort !== "priority") {
      const severities = { info: 0, low: 1, medium: 2, high: 3 };
      const rank = control => control.severity ? severities[control.severity] : control.impact;
      visible.sort((a, b) => {
        if (sort.startsWith("impact_")) {
          const left = rank(a);
          const right = rank(b);
          return (left == null) - (right == null) || ((left || 0) - (right || 0)) * (sort === "impact_desc" ? -1 : 1);
        }
        return String(a[sort] || a.control_id).localeCompare(String(b[sort] || b.control_id));
      });
    }
    this.el("compliance-controls").replaceChildren(...visible.map(control => {
      const row = this.node("tr", "", "");
      const title = this.node("td", "", "");
      const button = this.node("button", "inventory-link compliance-control-link", control.title || control.control_id);
      button.dataset.controlId = control.control_id;
      button.type = "button";
      button.disabled = !this.inventory.connected;
      button.setAttribute("aria-haspopup", "dialog");
      button.addEventListener("click", () => this.openControl(control));
      title.append(button);
      if (complete) title.append(this.node("span", "compliance-control-identity", `${control.control_id} · ${control.profile}`));
      row.append(title);
      row.append(this.impactCell(control));
      if (assessmentOnly) {
        const latest = this.controlOutcome(control, latestPhase);
        row.append(this.outcomeCell(latest));
      } else {
        for (const phase of ["before", "after"]) row.append(this.outcomeCell(this.controlOutcome(control, phase)));
        for (const cell of row.cells) cell.dataset.label = labels[cell.cellIndex];
      }
      return row;
    }));
    this.text("compliance-filter-notice", visible.length ? `${visible.length} of ${controls.length} loaded controls shown. Select a control to review its evidence.` : "No loaded controls match these filters.");
    this.el("compliance-controls-clear").hidden = !search && filter === "all" && impact === "all";
    this.el("compliance-pagination").hidden = !complete;
    this.el("compliance-controls-retry").hidden = !result?.detail;
    this.el("compliance-controls-retry").disabled = !this.inventory.connected;
    this.el("compliance-run-review").setAttribute("aria-busy", String(complete && !result));
    if (complete) {
      const loaded = !!result && !result.detail;
      const matched = result?.matched || 0;
      const start = matched ? (result.page - 1) * result.page_size + 1 : 0;
      const failureNotice = result?.detail && (filter === "new_failure"
        ? `${result.detail} Comparing new failures requires both complete reports.`
        : controls.length ? `${result.detail} Showing ${visible.length} of ${controls.length} checks from the saved summary.` : result.detail);
      this.text("compliance-filter-notice", failureNotice || result?.notice || (!loaded ? "Searching complete saved evidence…" : matched ? "Select a check to review its saved evidence." : "No checks match these filters."));
      this.text("compliance-page-summary", loaded ? `${start}–${matched ? start + controls.length - 1 : 0} of ${matched} matching checks · ${result.total} total` : "");
      this.text("compliance-page-number", loaded ? `Page ${result.page} of ${result.pages}` : "");
      const previous = this.el("compliance-page-previous");
      const next = this.el("compliance-page-next");
      for (const [button, unavailable] of [[previous, !loaded || result.page <= 1],
        [next, !loaded || result.page >= result.pages]]) {
        button.disabled = !this.inventory.connected;
        button.setAttribute("aria-disabled", String(unavailable || button.disabled));
      }
    }
    for (const metric of this.el("compliance-metrics").querySelectorAll("[data-outcome]")) metric.setAttribute("aria-pressed", String(metric.dataset.outcome === filter));
    this.updatePrimaryAction();
  }

  closeReviewRequests() {
    this.setNewFailures(0);
    this.clearEvidenceRequest();
    this.controlsRequest = null;
    this.controlsKey = null;
    this.controlsRetryDeadline = 0;
    this.controlsResult = null;
    this.controlsPage = 1;
    clearTimeout(this.controlsTimer);
    clearTimeout(this.controlsDebounce);
    this.el("compliance-page-previous").disabled = true;
    this.el("compliance-page-next").disabled = true;
    this.controlRequest = null;
    this.exportRequest = null;
    clearTimeout(this.controlTimer);
    clearTimeout(this.exportTimer);
    this.el("compliance-control-drawer").close();
    this.el("compliance-control-detail").replaceChildren();
    this.text("compliance-export-status", "");
  }

  openControl(control) {
    if (!this.inventory.connected || !this.savedRun) return;
    clearTimeout(this.controlTimer);
    const requestId = crypto.randomUUID();
    this.controlRequest = requestId;
    this.text("compliance-control-title", control.title || control.control_id);
    this.text("compliance-control-profile", `${control.profile} · ${control.control_id}`);
    this.text("compliance-control-status", "Loading saved control evidence…");
    this.el("compliance-control-detail").replaceChildren();
    this.el("compliance-control-drawer").showModal();
    this.inventory.send({ type: "compliance.control", context_id: this.inventory.contextId, run_id: this.savedRun.id, request_id: requestId, profile: control.profile, control_id: control.control_id });
    this.controlTimer = setTimeout(() => {
      if (this.controlRequest !== requestId) return;
      this.controlRequest = null;
      this.text("compliance-control-status", "Evidence did not respond. Close and reopen this control to retry.");
    }, 30000);
  }

  showControlDetail(control) {
    const container = this.el("compliance-control-detail");
    this.text("compliance-control-status", control.notice);
    const mapping = this.node("section", "compliance-control-phase", "");
    mapping.append(this.node("h4", "", "Remediation mapping"), this.node("p", "", control.remediation));
    const assessmentOnly = this.savedRun?.request.action === "assess";
    const sections = assessmentOnly ? [] : [mapping];
    const current = this.assessmentPhase(this.savedRun);
    const phases = assessmentOnly ? [current] : ["before", "after"];
    if (assessmentOnly && current === "after" && this.savedRun.before) phases.push("before");
    for (const phase of phases) {
      const data = control[phase];
      const section = this.node("section", "compliance-control-phase", "");
      const label = assessmentOnly ? (phase === current ? "Result" : "Previous") : phase === "before" ? "Before" : "After";
      section.append(this.node("h4", "", `${label}: ${data.status.replaceAll("_", " ")}`));
      if (data.description) section.append(this.node("p", "", data.description));
      if (data.rationale) section.append(this.node("p", "", `Rationale: ${data.rationale}`));
      if (data.detail) section.append(this.node("p", "", data.detail));
      for (const test of data.tests || []) {
        const assertion = this.node("div", "compliance-assertion", "");
        assertion.append(this.node("strong", "", test.status || "Unknown test status"));
        for (const [key, label] of [["code_desc", "Check"], ["message", "Observed result"], ["skip_message", "Skip reason"], ["exception", "Error"]]) {
          if (test[key]) assertion.append(this.node("h5", "", label), this.node("pre", "", test[key]));
        }
        section.append(assertion);
      }
      if (!(data.tests || []).length) section.append(this.node("p", "", data.status === "unassessed" ? "No assessment recorded for this control in this phase." : "No assertion details recorded."));
      if (data.tests_truncated) section.append(this.node("p", "compliance-caption", `Showing ${data.tests.length} of ${data.test_count} assertions. Full results remain in the source evidence.`));
      if (data.report_artifact) section.append(this.node("p", "compliance-caption", `Source: ${data.report_artifact}\nSHA-256: ${data.report_sha256}`));
      sections.push(section);
    }
    container.replaceChildren(...sections);
  }

  exportReport(format) {
    if (!this.inventory.connected || !this.savedRun || this.savedRun.status === "running" || this.exportRequest) return;
    const requestId = crypto.randomUUID();
    this.exportRequest = { id: requestId, mime: format === "html" ? "text/html" : "application/json", chunks: [], size: 0 };
    const status = this.el("compliance-export-status");
    if (format === "json") this.el("compliance-export-json").parentElement.after(status);
    else this.el("compliance-result").append(status);
    this.text("compliance-export-status", "Preparing report from complete saved evidence…");
    this.setState();
    const sent = this.inventory.send({ type: "compliance.export", context_id: this.inventory.contextId,
      run_id: this.savedRun.id, request_id: requestId, format, chunked: true });
    if (!sent) {
      this.finishExport("Could not request the report. Reconnect and retry the download.");
      return;
    }
    this.exportTimer = setTimeout(() => {
      if (this.exportRequest?.id === requestId) this.finishExport("Report did not respond. Retry the download.");
    }, 30000);
  }

  receiveExport(type, payload) {
    const request = this.exportRequest;
    if (!request || payload.request_id !== request.id) return;
    if (payload.detail) return this.finishExport(payload.detail);
    const incomplete = "The report transfer was incomplete. Retry the download.";
    if (type === "compliance.export.chunk") {
      if (payload.index !== request.chunks.length || typeof payload.body !== "string" || !payload.body ||
          request.chunks.length >= COMPLIANCE_EXPORT_MAX_PARTS) return this.finishExport(incomplete);
      const part = new Blob([payload.body]);
      request.size += part.size;
      if (request.size > COMPLIANCE_EXPORT_MAX_BYTES) return this.finishExport(incomplete);
      request.chunks.push(part);
      return;
    }
    if (payload.mime !== request.mime || typeof payload.filename !== "string" || !payload.filename) return this.finishExport(incomplete);
    if (request.chunks.length) {
      if (payload.chunk_count !== request.chunks.length || payload.body !== undefined) return this.finishExport(incomplete);
    } else {
      if (payload.chunk_count !== undefined || typeof payload.body !== "string" || !payload.body) return this.finishExport(incomplete);
      request.chunks.push(payload.body);
    }
    const report = new Blob(request.chunks, { type: `${request.mime};charset=utf-8` });
    if (report.size > COMPLIANCE_EXPORT_MAX_BYTES) return this.finishExport(incomplete);
    const url = URL.createObjectURL(report);
    const link = document.createElement("a");
    link.href = url;
    link.download = payload.filename;
    link.click();
    setTimeout(() => URL.revokeObjectURL(url), 1000);
    this.finishExport("Report downloaded. Assertion messages may contain sensitive target configuration.");
  }

  finishExport(detail) {
    this.exportRequest = null;
    clearTimeout(this.exportTimer);
    this.text("compliance-export-status", detail);
    this.setState();
  }

  savedAssetMatches(record) {
    const asset = this.inventory.entries.get(record.request.resource_id);
    return ["ip", "domain"].includes(asset?.entry.kind) && asset.entry.value === record.request.scan.host;
  }

  restoreSettings(record, assess = false) {
    if (!record || !this.inventory.canWrite()) return;
    const request = record.request;
    if (!this.savedAssetMatches(record)) {
      this.text("compliance-status", "The saved host is unavailable. Refresh inventory to continue.");
      return;
    }
    this.projects.deselect();
    this.selectResource(request.resource_id, false);
    const preset = request.scap_preset_id && this.scapPreset(request.scap_preset_id);
    this.baselineId = request.custom_profile?.id || preset?.id || request.scap_preset_id ||
      (request.scan.openscap ? "openscap" : request.baseline_id || "custom");
    this.el("compliance-auto-goal").value = this.scapPreset()?.goal || "all";
    this.resetProfileFilters();
    this.renderBaselines();
    this.renderSelection();
    for (const [key, value] of Object.entries(request.scan)) {
      const field = this.field(key);
      if (!field) continue;
      if (field.type === "checkbox") field.checked = value;
      else field.value = value || "";
    }
    this.resetScap();
    if (request.scan.openscap && !request.scap_preset_id) {
      const { profile_id: id, sha256, distribution, version } = request.scan.openscap;
      this.field("scap_datastream").value = request.scan.profile;
      this.field("scap_sha256").value = sha256;
      this.setScapProfiles([{ id }], id);
      this.field("scap_distribution").value = distribution;
      this.field("scap_version").value = version;
      this.text("compliance-scap-status", "Using the saved digest and profile. Inspect again to load the current profiles.");
    }
    if (request.remediation) {
      for (const [field, key] of [["automation_profile", "profile"], ["playbook", "playbook"], ["host_alias", "limit"]]) this.field(field).value = request.remediation[key] || "";
      this.field("vars_file").value = request.remediation.vars_files?.[0] || "";
    }
    this.accessDirty = true;
    this.el("compliance-setup").dataset.record = record.id;
    this.el("compliance-setup").open = !assess;
    this.el("compliance-advanced").open = !assess;
    this.connectionSummary();
    this.setState();
    if (assess) {
      if (request.scap_preset_id) {
        const { resource_id, scap_preset_id, scan } = request;
        this.launch({ action: "assess", resource_id, scap_preset_id, scan, assessment_of: record.id }, record.label);
      } else if (request.custom_profile) this.launch({ ...request, assessment_of: record.id }, record.label);
      else {
        this.assessmentOf = record.id;
        this.start("assess");
      }
    }
    return true;
  }

  disconnected() {
    if (this.dockerRequest) this.finishDockerCheck("Connection lost. Reconnect to check Docker.");
    else this.clearDockerCheck();
    this.fixes.reset();
    const detail = "Connection lost. Resume the engagement to review saved results.";
    this.guide.dismiss(detail);
    if (this.run && this.run.action !== "assess") this.finishWorkflowCard(this.run.card, detail);
    this.finishAssessmentCard(detail);
    this.recommendation = null;
    this.pendingAssessment = null;
    this.ansibleAvailable = null;
    this.ansibleSupported = null;
    if (this.scapRequest) {
      clearTimeout(this.scapRequest.timer);
      if (this.scapRequest.type === "compliance.datastream.inspect") {
        this.text("compliance-scap-status", "Connection lost. Reconnect to inspect the datastream.");
      }
      this.scapRequest = null;
    }
    for (const request of this.projects.requests.values()) clearTimeout(request.timer);
    this.projects.requests.clear();
    this.projects.preparation = null;
    this.projects.render();
    if (this.evidenceRequest) this.text("compliance-evidence-preview", "Connection lost. Reconnect and reopen the saved evidence.");
    this.closeReviewRequests();
    if (this.hasControlEvidence()) {
      this.text("compliance-filter-notice", "Connection lost. Reconnect to load complete checks.");
      this.el("compliance-run-review").setAttribute("aria-busy", "false");
    }
    if (!this.workflowId) return;
    this.text("compliance-status", "Connection lost. Resume the engagement to review the saved evidence.");
    if (this.run) this.result("Workflow connection lost", "The final outcome is unknown. Review saved evidence before retrying changes.");
    this.run = null;
    this.workflowId = null;
  }

}
