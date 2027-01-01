/* A conversation request offers the existing assessment flow. Only a button
   choice may hand off to that flow, with the settings the operator reviewed. */
class AssessmentGuide {
  constructor(compliance) {
    this.compliance = compliance;
    this.card = null;
  }

  dismiss(detail = "Assessment setup closed.") {
    if (!this.card) return;
    this.card.status.textContent = detail;
    this.card.controls.replaceChildren();
    this.card.summary.replaceChildren();
    this.card = null;
    this.waitingForHistory = false;
  }

  show(action, prefix = null, context = this.compliance.inventory.contextId, host = null) {
    const c = this.compliance;
    if (c.inventory.contextId && c.inventory.contextId !== context) return;
    this.dismiss();
    if (c.assessmentCard) {
      c.assessmentCard.moveToLatest();
      c.assessmentCard.article.focus();
      return;
    }
    this.card = c.newWorkflowCard("assess", false);
    this.card.article.classList.add("assessment-guide");
    this.context = context;
    this.action = action;
    this.prefix = prefix;
    this.host = host?.toLowerCase();
    this.render();
  }

  inventoryReady() {
    const c = this.compliance;
    if (!this.card || !this.waitingForInventory) return;
    if (this.context !== c.inventory.contextId) return this.dismiss("Engagement changed.");
    this.card.context = this.context;
    this.render();
  }

  render() {
    const c = this.compliance;
    const card = this.card;
    if (!card || card.context !== c.inventory.contextId) return;
    this.waitingForHistory = false;
    this.waitingForInventory = !c.inventory.available;
    card.controls.replaceChildren();
    card.summary.replaceChildren();
    card.target.hidden = true;
    let start;
    const saved = ["restart", "fix", "review"].includes(this.action);
    if (this.action !== "review" && c.readiness.blockers.length) card.status.textContent = c.readiness.blockers.join(" ");
    else if (!c.inventory.available) card.status.textContent = c.inventory.availabilityDetail || "Waiting for inventory.";
    else if (saved) this.savedAssessment(card);
    else start = this.newAssessment(card);
    if (!saved || !card.controls.childElementCount) {
      const review = c.cardButton(card, "Review setup", () => {
        this.dismiss("Continue in Compliance.");
        c.inventory.showView("compliance");
        c.el("compliance-setup").open = true;
        c.el("compliance-launch-heading").focus();
      });
      card.controls.append(review);
      c.setCardPrimary(card, start, review);
    }
    card.controls.append(c.cardButton(card, "Cancel", () => this.dismiss("Assessment cancelled.")));
    card.moveToLatest();
  }

  startButton(card, label, action) {
    const c = this.compliance;
    const button = c.cardButton(card, label, () => {
      if (this.card !== card || c.readiness.blockers.length || c.workflowId || c.pendingAssessment || c.assessmentCard) return;
      action();
    }, true);
    card.controls.append(button);
    return button;
  }

  benchmarkPicker(card) {
    const c = this.compliance;
    const source = c.el("compliance-auto-goal");
    const label = c.node("label", "assessment-benchmark", "Benchmark");
    const select = document.createElement("select");
    select.className = "assessment-choice";
    select.dataset.complianceWrite = "";
    select.disabled = source.disabled;
    if (c.baselineId !== "auto") select.add(new Option("Current profile", ""));
    for (const choice of source.options) {
      if (choice.value !== "all") select.add(new Option(choice.text, choice.value));
    }
    select.value = c.baselineId === "auto" ? source.value : "";
    select.addEventListener("change", () => {
      if (!select.isConnected || this.card !== card || this.context !== c.inventory.contextId ||
          !c.inventory.canWrite() || c.workflowId || c.pendingAssessment || c.assessmentCard || !select.value) return;
      source.value = select.value;
      c.chooseBenchmark();
      if (select.value === "other") {
        this.dismiss("Choose a profile in Compliance.");
        c.inventory.showView("compliance");
        c.el("compliance-setup").open = true;
        c.el("compliance-profile-search").focus();
        return;
      }
      this.render();
      card.summary.querySelector(".assessment-choice")?.focus({ preventScroll: true });
    });
    label.append(select);
    card.summary.append(label);
    return label;
  }

  newAssessment(card) {
    const c = this.compliance;
    const choose = !c.host() || (c.hosts().length > 1 && c.chosenHostIdentity !== c.selectedIdentity);
    const profile = c.el("compliance-profile-name").textContent;
    const availableRole = c.fixes.scanRole();
    const scan = c.form.querySelector('[data-compliance-action="assess"]');
    const picker = this.benchmarkPicker(card);
    if (choose) {
      card.target.textContent = profile;
      card.target.hidden = false;
    } else {
      c.setCardTarget(card, { host: c.host().entry.value, port: c.field("port").value }, profile);
    }
    if (scan.hidden || c.ansibleBlocked() || c.projects.preparation) {
      card.status.textContent = c.el("compliance-settings-status").textContent || "Review the profile settings before starting.";
      return;
    }
    const needsReview = !choose && (!c.hasProfileSettings() || ((c.accessDirty || c.sshReview) && !c.hasSshAccess()));
    card.status.textContent = needsReview ? "Review the missing settings in Compliance before starting."
      : choose ? "Choose a host to assess with this profile."
      : c.baselineId === "auto" ? "Check the host platform to find a matching profile."
      : "This assessment checks the host without applying fixes.";
    const settings = () => JSON.stringify([
      c.selectedIdentity, c.chosenHostIdentity, c.baselineId, c.projects.sequence, c.projects.ready?.commit,
      c.el("compliance-auto-goal").value, c.field("sudo").checked, c.field("inputs_file").value,
      ...c.assessmentFields().map(name => c.field(name).value),
    ]);
    const offered = settings();
    const label = choose ? "Choose host" : c.baselineId === "auto" ? "Find matching profile" : "Start assessment";
    const launch = role => {
      if (this.card !== card || c.readiness.blockers.length || c.workflowId || c.pendingAssessment || c.assessmentCard) return;
      if (scan.disabled || scan.hidden || offered !== settings() || (role && role !== c.fixes.scanRole())) {
        this.render();
        card.status.prepend("The setup changed. Review it again. ");
        return;
      }
      this.card = null;
      c.assessmentCard = card;
      picker.remove();
      card.controls.replaceChildren();
      c.scanHost(role);
    };
    const start = this.startButton(card, label, () => launch(null));
    if (!choose && !needsReview && availableRole) {
      card.status.textContent = "Choose Start assessment for a scan only. " + ComplianceFixLibrary.scanNotice;
      const notice = c.fixes.roleNotice(availableRole);
      card.summary.append(notice);
      const automatic = c.fixes.automaticButton(card, notice, () => launch(availableRole));
      card.controls.append(automatic);
      return automatic;
    }
    return needsReview ? null : start;
  }

  savedAssessment(card) {
    const c = this.compliance;
    const runs = Array.from(c.records.values()).filter(r => !this.prefix || r.id.startsWith(this.prefix));
    const options = runs.filter(r => {
      const scan = r.request.scan;
      if (this.host && this.host !== scan.host.toLowerCase() && this.host !== c.sshEndpoint(scan).toLowerCase()) return false;
      if (this.action === "review") return r.status !== "running";
      if (this.action === "fix") return r.request.action === "assess" && c.savedAssetMatches(r) &&
        !r.persistence_error && (c.automaticEvidence(r) || c.fixes.assessmentRole(r) || c.canPreviewFixes(r));
      return c.canRepeatAssessment(r);
    }).sort((a, b) => b.created_at.localeCompare(a.created_at));
    if (this.prefix && runs.length > 1) {
      card.status.textContent = "More than one run matches. Use a longer run ID or /assess restart to choose.";
      return;
    }
    if (!options.length) {
      this.waitingForHistory = true;
      if (this.action !== "restart") {
        card.status.textContent = this.action === "fix"
          ? "No matching assessment has fixes to review. Use /assess to start a scan."
          : "No matching results in this engagement. Use /assess to start a scan.";
        return;
      }
      card.status.textContent = this.prefix ? "No matching saved assessment is available. Check the run ID or start a new assessment."
        : "No saved assessment with a prepared profile is available. Use /assess to start one.";
      return;
    }
    const select = document.createElement("select");
    select.className = "assessment-choice";
    select.setAttribute("aria-label", "Saved assessment");
    for (const run of options) {
      const name = [c.sshEndpoint(run.request.scan), c.profileLabel(run), run.request.action, run.status, new Date(run.created_at).toLocaleString()];
      select.add(new Option(name.join(" · "), run.id));
    }
    if (options.length > 1) card.summary.append(select);
    if (this.action !== "restart") {
      const fixes = this.action === "fix";
      const view = c.cardButton(card, fixes ? "View fixes" : "Review checks", () => {
        if (this.card !== card || this.context !== c.inventory.contextId) return;
        const record = c.records.get(select.value);
        const offered = options[select.selectedIndex];
        if (!record || record.updated_at !== offered.updated_at || record.label !== offered.label ||
            JSON.stringify(record.request) !== JSON.stringify(offered.request) || (fixes && !c.savedAssetMatches(record))) {
          card.status.textContent = "Saved results changed. Choose the host again.";
          return;
        }
        this.dismiss("Opened saved results in Compliance.");
        c.openSavedRun(record);
        c.inventory.showView("compliance");
      });
      card.controls.append(view);
      card.status.textContent = fixes ? "Choose an assessment to see its fix options. Opening results makes no changes."
        : "Choose saved results to review without starting a scan.";
      const showTarget = () => {
        const run = options[select.selectedIndex];
        c.setCardTarget(card, run.request.scan, c.profileLabel(run));
      };
      select.addEventListener("change", showTarget);
      showTarget();
      c.setCardPrimary(card, view);
      return;
    }
    const selected = () => {
      const record = c.records.get(select.value);
      return c.canRepeatAssessment(record) && c.savedAssetMatches(record) ? record : null;
    };
    const restart = this.startButton(card, "Restart assessment", () => {
      const record = selected();
      if (!record) return showTarget();
      this.card = null;
      card.summary.replaceChildren();
      c.restartAssessment(record, card.status, card);
    });
    const view = c.cardButton(card, "View result", () => {
      const record = c.records.get(select.value);
      if (!record) return this.render();
      c.inventory.showView("compliance");
      c.openSavedRun(record);
    });
    card.controls.append(view);
    const showTarget = () => {
      const run = options[select.selectedIndex];
      const available = selected();
      c.setCardTarget(card, run.request.scan, c.profileLabel(run));
      card.status.textContent = available ? "Use the original settings without applying fixes."
        : "The saved assessment or host is unavailable. Review the setup before restarting.";
      c.setCardPrimary(card, available && restart, c.records.has(select.value) && view);
    };
    select.addEventListener("change", showTarget);
    showTarget();
  }
}
