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

  show(action, prefix = null, context = this.compliance.inventory.contextId) {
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
    if (c.readiness.blockers.length) card.status.textContent = c.readiness.blockers.join(" ");
    else if (!c.inventory.available) card.status.textContent = c.inventory.availabilityDetail || "Waiting for inventory.";
    else if (this.action === "restart") this.savedAssessment(card);
    else this.newAssessment(card);
    if (this.action !== "restart" || !card.controls.childElementCount) {
      const review = c.cardButton(card, "Review setup", () => {
        this.dismiss("Continue in Compliance.");
        c.inventory.showView("compliance");
        c.el("compliance-setup").open = true;
        c.el("compliance-launch-heading").focus();
      });
      if (!card.controls.childElementCount) review.classList.add("inventory-primary");
      card.controls.append(review);
    }
    card.controls.append(c.cardButton(card, "Cancel", () => this.dismiss("Assessment cancelled.")));
    card.moveToLatest();
  }

  primary(card, label, action) {
    const c = this.compliance;
    const button = c.cardButton(card, label, () => {
      if (this.card !== card || c.readiness.blockers.length || c.workflowId || c.pendingAssessment || c.assessmentCard) return;
      action();
    }, true);
    button.classList.add("inventory-primary");
    card.controls.append(button);
  }

  newAssessment(card) {
    const c = this.compliance;
    const choose = !c.host() || (c.hosts().length > 1 && c.chosenHostIdentity !== c.selectedIdentity);
    const profile = c.el("compliance-profile-name").textContent;
    const automatic = c.fixes.scanOption?.input.checked;
    const scan = c.form.querySelector('[data-compliance-action="assess"]');
    if (choose) {
      card.target.textContent = profile;
      card.target.hidden = false;
    } else {
      c.setCardTarget(card, { host: c.host().entry.value, port: c.field("port").value }, profile);
    }
    if (automatic || scan.hidden || c.ansibleBlocked() || c.projects.preparation) {
      card.status.textContent = automatic
        ? "Automatic fixes are on. Review the setup before starting a run that can change the host."
        : c.el("compliance-settings-status").textContent || "Review the profile settings before starting.";
      return;
    }
    card.status.textContent = choose ? "Choose a host to assess with this profile."
      : c.baselineId === "auto" ? "Check the host platform to find a matching profile."
      : "This assessment checks the host without applying fixes.";
    const settings = () => JSON.stringify([
      c.selectedIdentity, c.chosenHostIdentity, c.baselineId, c.projects.sequence,
      c.el("compliance-auto-goal").value, c.field("sudo").checked, c.field("inputs_file").value,
      ...c.assessmentFields().map(name => c.field(name).value),
    ]);
    const offered = settings();
    this.primary(card, choose ? "Choose host" : c.baselineId === "auto" ? "Find matching profile" : "Start assessment", () => {
      if (scan.disabled || scan.hidden || c.fixes.scanOption?.input.checked || offered !== settings()) {
        this.render();
        card.status.prepend("The setup changed. Review it again. ");
        return;
      }
      this.card = null;
      c.assessmentCard = card;
      card.controls.replaceChildren();
      c.scanHost();
    });
  }

  savedAssessment(card) {
    const c = this.compliance;
    const runs = Array.from(c.records.values()).filter(r => !this.prefix || r.id.startsWith(this.prefix));
    const options = runs.filter(r => c.canRepeatAssessment(r)).sort((a, b) => b.created_at.localeCompare(a.created_at));
    if (this.prefix && runs.length > 1) {
      card.status.textContent = "More than one run matches. Use a longer run ID or /assess restart to choose.";
      return;
    }
    if (!options.length) {
      this.waitingForHistory = true;
      card.status.textContent = this.prefix ? "No matching saved assessment is available. Check the run ID or start a new assessment."
        : "No saved assessment with a prepared profile is available. Use /assess to start one.";
      return;
    }
    const select = document.createElement("select");
    select.className = "assessment-choice";
    select.setAttribute("aria-label", "Saved assessment");
    for (const run of options) {
      const name = [run.status, new Date(run.created_at).toLocaleString(), c.sshEndpoint(run.request.scan), c.profileLabel(run), run.id.slice(0, 12)];
      select.add(new Option(name.join(" · "), run.id));
    }
    if (options.length > 1) card.summary.append(select);
    const showTarget = () => {
      const run = options[select.selectedIndex];
      c.setCardTarget(card, run.request.scan, c.profileLabel(run));
    };
    select.addEventListener("change", showTarget);
    showTarget();
    card.status.textContent = "Use the original settings without applying fixes.";
    this.primary(card, "Restart assessment", () => {
      const record = c.records.get(select.value);
      if (!c.canRepeatAssessment(record) || !c.savedAssetMatches(record)) {
        card.status.textContent = "The saved assessment or host is unavailable. Review the setup before restarting.";
        return;
      }
      this.card = null;
      card.summary.replaceChildren();
      c.restartAssessment(record, card.status, card);
    });
    card.controls.append(c.cardButton(card, "View result", () => {
      const record = c.records.get(select.value);
      if (!record) return this.render();
      c.inventory.showView("compliance");
      c.openSavedRun(record);
    }));
  }
}
