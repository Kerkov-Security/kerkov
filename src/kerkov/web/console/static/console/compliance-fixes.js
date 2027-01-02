/* Review pinned sources and hand selected roles to the shared compliance workflow. */
class ComplianceFixLibrary {
  static scanNotice = "Choose Automatic fixes to scan the host. If checks fail, Kerkov previews the whole role, applies it after a successful preview, then verifies the result.";

  constructor(host) {
    this.host = host;
    this.inventory = host.inventory;
    this.catalog = JSON.parse(host.el("compliance-fix-catalog").textContent);
    this.dialog = this.el("library");
    this.available = new Set();
    this.reviewedRoles = new Map();
    this.reviewCards = new Map();
    this.rolePanels = new Map();
    this.noticeSequence = 0;
    this.pending = null;
    this.plan = null;
    this.reviewed = null;
    host.el("compliance-open-fixes").addEventListener("click", () => this.open());
    host.el("compliance-close-fixes").addEventListener("click", () => this.dialog.close());
    for (const id of ["stop-button", "compliance-stop"]) {
      host.el(id).addEventListener("click", () => this.cancelContinuation());
    }
    this.el("back").addEventListener("click", () => {
      this.reviewed = null;
      this.status("");
      this.render();
      this.el("search").focus();
    });
    for (const field of ["search", "family", "filter"]) {
      this.el(field).addEventListener("input", () => this.render());
    }
  }

  el(id) { return this.host.el("compliance-fix-" + id); }
  status(detail) { this.el("status").textContent = detail; }

  matches(item, record) {
    if (!record) return false;
    if (record.request.scan.openscap || record.request.scap_preset_id) {
      return this.host.scapPreset(record.request.scap_preset_id)?.id === item.profile_id && this.host.isScapFixSource(record);
    }
    return !!item.profile_url && item.profile_url === record.plan?.profile_bundle?.source?.url;
  }

  roleFor(url) {
    return url && this.catalog.find(item => item.scope === "Whole role" && item.profile_url === url);
  }

  assessmentRole(record) {
    const request = record?.request;
    if (request?.action !== "assess" || record.status !== "attention" || record.persistence_error ||
        record.plan?.profile_bundle?.source?.verification !== "cache-verified" ||
        request.remediation || request.custom_profile || request.baseline_id || record.plan.baseline || request.scan.openscap ||
        !(request.scan.user === "root" || request.scan.sudo) || !this.host.hasFailedChecks(record)) return null;
    return this.roleFor(record.plan?.profile_bundle?.source?.url);
  }

  validRolePreview(record) {
    const role = record.plan?.community_fix;
    const expected = this.roleFor(role?.profile_url);
    const result = record.remediation;
    const files = record.plan?.files;
    return record.status === "previewed" && !record.persistence_error &&
      !!expected && expected.id === record.request.community_fix_id &&
      expected.id === role.id && expected.revision === role.revision &&
      result?.success === true && result.check === true && !!role.playbook_sha256 &&
      (record.plan.prerequisites
        ? !!files?.playbook && files.source_playbook === role.playbook_sha256 && result.playbook_sha256 === files.playbook
        : result.playbook_sha256 === role.playbook_sha256);
  }

  roleNotice(role) {
    const box = this.host.node("div", "compliance-role", "");
    const notice = this.host.node("div", "", "");
    notice.id = "compliance-role-notice-" + ++this.noticeSequence;
    notice.append(this.host.node("strong", "", role.name + " · Whole role"),
      this.host.node("p", "compliance-caption", `${role.publisher} · ${role.version} · revision ${role.revision?.slice(0, 7) || "unknown"}`),
      this.host.node("p", "", "The full role can change settings beyond failed checks and interrupt access. Even a preview can make changes. Tool approvals still apply."));
    if (role.note) notice.append(this.host.node("p", "compliance-caption", role.note));
    box.append(notice);
    return box;
  }

  automaticButton(card, notice, action) {
    const button = this.host.cardButton(card, "Automatic fixes", action, true);
    button.classList.add("compliance-automatic");
    button.setAttribute("aria-describedby", notice.id || notice.firstElementChild.id);
    return button;
  }

  scanRole() {
    const host = this.host;
    if (host.baselineId !== "remote" || !host.hasSshAccess() || !host.host() ||
        host.pendingAssessment || host.projects.preparation ||
        (host.hosts().length > 1 && host.chosenHostIdentity !== host.selectedIdentity) ||
        (host.field("user").value.trim() !== "root" && !host.field("sudo").checked)) return null;
    return this.roleFor(host.projects.ready?.url);
  }

  syncScanOption() {
    const host = this.host;
    const slot = host.el("compliance-role-option");
    const choice = host.el("compliance-auto-choice");
    const project = host.projects.ready;
    const role = this.scanRole();
    const key = role && JSON.stringify([this.inventory.contextId, host.selectedIdentity, project.profile, project.commit,
      ...COMPLIANCE_SSH_FIELDS.map(name => host.field(name).value), host.field("sudo").checked, host.field("inputs_file").value]);
    if (!role || !this.inventory.canWrite() || host.readiness.blockers.length) {
      this.scanOption = null;
      slot.replaceChildren();
      choice.replaceChildren();
      return;
    }
    if (this.scanOption?.key === key) return;
    const box = this.roleNotice(role);
    const button = this.automaticButton({ context: this.inventory.contextId }, box, () => {
      if (this.scanOption?.button === button) host.scanHost(role);
    });
    this.scanOption = { key, role, button };
    choice.replaceChildren(button);
    slot.replaceChildren(box);
  }

  cancelContinuation() {
    if (this.host.projects.autoScan) {
      this.host.finishAssessmentCard("Automatic fixes cancelled. Review the profile before scanning.");
    }
    if (this.pending?.destination?.startPreview) this.pending.cancelled = true;
    if (this.host.run) {
      this.host.run.autoRole = null;
      this.host.run.autoScap = null;
    }
  }

  canContinue(card, record) {
    return card.context === this.inventory.contextId && card.article.isConnected &&
      this.inventory.canWrite() && !this.host.readiness.blockers.length && this.host.savedAssetMatches(record);
  }

  roleSkipped(record) {
    return !record.remediation && !record.remediation_attempted && !record.after &&
      (record.status === "passed" || (record.status === "attention" && record.before?.counts?.failed === 0));
  }

  validAutomaticPreview({ request, record, autoScap }) {
    const current = record.request;
    const fixes = record.plan?.scap_fixes;
    const ids = current.scap_rule_ids;
    const eligible = fixes?.available?.filter(fix => fix.automatic === true).map(fix => fix.id).sort();
    return current.action === "preview" && current.resource_id === request.resource_id &&
      current.scap_preset_id === request.scap_preset_id && this.host.isScapFixSource(record) &&
      current.scap_fixes_of === request.scap_fixes_of && !current.scap_selection &&
      Object.entries(request.scan).every(([key, value]) => key === "openscap" || current.scan[key] === value) &&
      fixes?.automatic === true && fixes.source_sha256 === autoScap && record.before?.report_sha256 === autoScap &&
      record.plan.remediation?.check === true && !!record.plan.files?.playbook && !!record.plan.files?.inventory &&
      Array.isArray(ids) && ids.length > 0 && new Set(ids).size === ids.length &&
      ids.length === eligible?.length && ids.length === fixes.selected?.length &&
      ids.every((id, i) => id === fixes.selected[i] && id === eligible[i]);
  }

  finishRun(run, completed) {
    if (run.autoScap) {
      const { record, card } = run;
      if (!completed || this.host.workflowError || record?.status !== "previewed" || record.persistence_error) return;
      if (!record.request.scap_rule_ids?.length && !record.plan?.scap_fixes?.selected?.length) return;
      if (!this.validAutomaticPreview(run)) {
        card.apply?.remove();
        this.host.syncCardPrimary(card.article);
        card.status.textContent = "Automatic fixes stopped. The preview did not match the assessment. Scan again before applying.";
        return;
      }
      return this.continueRun(card, record, false);
    }
    const { request, record, autoRole, card } = run;
    const origin = this.rolePanels.get(request.community_fixes_of);
    if (!autoRole && !origin) return;
    const current = record?.request;
    const matches = completed && !this.host.workflowError && current?.action === run.action &&
      current.resource_id === request.resource_id && !record.persistence_error &&
      Object.entries(request.scan).every(([key, value]) => current.scan[key] === value);
    const assessment = run.action === "assess";
    if (assessment) {
      if (!matches || this.assessmentRole(record)?.id !== autoRole.id) return;
    } else if (origin && run.action === "preview") {
      const sameRole = matches && current.community_fixes_of === request.community_fixes_of &&
        current.community_fix_id === request.community_fix_id;
      if (sameRole && this.roleSkipped(record)) {
        origin.status.textContent = record.status === "passed"
          ? "The latest assessment passed. No role changes were needed."
          : "The role did not run. Review inconclusive checks in the latest assessment.";
        return;
      }
      if (!sameRole || !this.validRolePreview(record)) {
        card.apply?.remove();
        card.summary.querySelector(".compliance-role")?.remove();
        card.summary.append(origin.box);
        this.reviewedRoles.delete(request.community_fix_id);
        origin.retry("Preview did not finish successfully. Check the run details before retrying.");
        this.host.setCardPrimary(card, ...card.controls.children, origin.button);
        return;
      }
      origin.status.textContent = "Preview complete. See the preview card for the result.";
      if (current.community_fix_id !== autoRole?.id) return;
    } else return;
    this.continueRun(card, record, assessment);
  }

  continueRun(card, record, assessment) {
    // The server admits a queued turn before the browser can submit the next step.
    if (this.inventory.hasWaitingMessage()) {
      card.status.textContent += " Automatic fixes stopped for your queued message. Review this result to continue manually.";
      return;
    }
    queueMicrotask(() => {
      if (!this.canContinue(card, record) || this.host.records.get(record.id) !== record || this.inventory.hasWaitingMessage()) {
        card.status.textContent += " Automatic continuation stopped. Review the saved result and host before continuing.";
        return;
      }
      if (assessment) this.rolePanels.get(record.id)?.start(true);
      else this.host.applyPreview(card, record);
    });
  }

  offerRole(card, record, role) {
    const existing = this.rolePanels.get(record.id);
    if (existing) {
      card.summary.append(existing.box);
      return existing.automatic.hidden ? existing.button : existing.automatic;
    }
    const box = this.roleNotice(role);
    const status = this.host.node("p", "compliance-caption", "Choose Automatic fixes to preview the whole role. If the preview succeeds, Kerkov applies the role and verifies the result.");
    status.setAttribute("role", "status");
    const button = this.host.cardButton(card, "Preview whole role", () => start(false), true);
    const automatic = this.automaticButton(card, box, () => start(true));
    button.setAttribute("aria-describedby", box.firstElementChild.id);
    const retry = detail => {
      status.textContent = detail;
      automatic.hidden = true;
      button.hidden = false;
      button.textContent = "Retry preview";
    };
    const start = applyAfterPreview => {
      if (!this.canContinue(card, record)) {
        retry("The saved host or session is unavailable. Check the assessment before retrying.");
        return;
      }
      automatic.hidden = true;
      const startPreview = fix => {
        if (fix.revision !== role.revision || !this.canContinue(card, record)) {
          retry("The host or source changed. Review the saved assessment before retrying.");
          return;
        }
        button.hidden = true;
        const { resource_id, scan } = record.request;
        const request = { action: "preview", resource_id, scan, community_fixes_of: record.id, community_fix_id: role.id };
        if (!this.host.launch(request, this.host.profileLabel(record), applyAfterPreview ? role : null)) {
          retry("Preview could not start. Check the connection and retry.");
          return;
        }
        status.textContent = applyAfterPreview ? "Preview requested. Apply follows a successful preview." : "Preview requested.";
      };
      if (this.reviewedRoles.get(role.id) === role.revision) {
        startPreview(role);
        return;
      }
      this.request("compliance.fix.import", role.id, {
        status, button, onFailure: () => retry(status.textContent), startPreview,
      });
    };
    const actions = this.host.node("div", "compliance-chat-actions", "");
    actions.append(button, automatic);
    box.append(status, actions);
    card.summary.append(box);
    this.rolePanels.set(record.id, { box, button, automatic, start, retry, status });
    return automatic;
  }

  reset() {
    this.cancelContinuation();
    this.scanOption = null;
    this.host.el("compliance-role-option").replaceChildren();
    this.host.el("compliance-auto-choice").replaceChildren();
    this.reviewedRoles.clear();
    this.rolePanels.clear();
    this.reviewCards.clear();
    clearTimeout(this.pending?.timer);
    if (this.pending?.destination) {
      this.pending.destination.status.textContent = "Connection or engagement changed. Reopen the saved assessment to continue.";
      this.pending.destination.button.remove();
    }
    this.pending = null;
    if (this.plan) {
      clearTimeout(this.plan.timer);
      this.plan.card.status.textContent = "Connection or engagement changed. Reopen the saved assessment to continue.";
      this.plan.card.controls.replaceChildren();
      this.plan = null;
    }
    this.reviewed = null;
    this.available.clear();
    this.dialog.close();
  }

  open() {
    this.reviewed = null;
    this.el("family").value = "all";
    this.el("search").value = "";
    this.el("filter").value = "all";
    this.status("");
    this.dialog.showModal();
    this.render();
    if (!this.pending) this.request("compliance.fixes");
    this.el("search").focus();
  }

  request(type, fixId = null, destination = null) {
    const showStatus = (detail, failed = false) => {
      if (destination) {
        destination.status.textContent = detail;
        destination.button.hidden = !failed;
        if (failed) destination.onFailure?.();
        destination.updatePrimary?.();
      } else this.status(detail);
    };
    if (!this.inventory.connected || this.pending || (type === "compliance.fix.import" && !this.inventory.canWrite())) {
      showStatus(this.inventory.connected ? "Wait for current work to finish, then try again." : "Reconnect to review the playbook.", true);
      return;
    }
    const context = this.inventory.contextId;
    const importing = type === "compliance.fix.import";
    const reopen = importing && this.dialog.open;
    const id = importing
      ? this.inventory.startWorkflow("Import community fix", null, { fix_id: fixId }, !!destination)
      : this.inventory.requestId();
    if (!id || (!importing && !this.inventory.send({ type, request_id: id, context_id: context, fix_id: fixId }))) {
      showStatus("Could not reach the console. Reconnect and try again.", true);
      return;
    }
    if (reopen) this.dialog.close();
    const pending = { id, context, type, fixId, showStatus, destination, reopen, timer: null };
    pending.timer = setTimeout(() => {
      if (this.pending !== pending) return;
      this.pending = null;
      showStatus("The request timed out. Try again.", true);
      this.render();
    }, importing ? 620000 : 20000);
    this.pending = pending;
    showStatus(destination?.startPreview ? "Preparing the pinned role before preview…"
      : type === "compliance.fix.import" ? "Verifying the source for review…"
      : type === "compliance.fix.review" ? "Verifying and opening the playbook…" : "Checking available imports…");
    this.render();
  }

  handle(type, payload) {
    const pending = this.pending;
    if (pending?.destination?.startPreview && pending.id === payload.message_id &&
        ["user.message.complete", "user.message.rejected"].includes(type)) {
      clearTimeout(pending.timer);
      this.pending = null;
      const reply = pending.reply;
      const error = payload.stopped ? "Preparation stopped."
        : type === "user.message.rejected" ? payload.detail || "Preparation was rejected."
        : reply?.detail || (pending.cancelled ? "Preparation stopped."
          : reply?.fix?.id !== pending.fixId ? "No verified role was returned." : "");
      if (!error && Array.isArray(reply.available)) this.available = new Set(reply.available);
      this.render();
      if (error) pending.showStatus(error + " Preview did not start.", true);
      else if (this.inventory.hasWaitingMessage()) {
        pending.showStatus("The role is ready. Preview did not start because a queued message is next. Continue manually when ready.", true);
      } else {
        // The dashboard releases the completed submission after dispatching this event.
        queueMicrotask(() => pending.destination.startPreview(reply.fix));
      }
      return;
    }
    if (type === "user.message.rejected" && this.pending?.type === "compliance.fix.import" &&
      payload.message_id === this.pending.id) {
      this.handle("compliance.fix.import", { ...payload, request_id: payload.message_id, context_id: this.pending.context });
      return;
    }
    if (type === "compliance.fix.plan") {
      this.receivePlan(payload);
      return;
    }
    if (!pending || pending.type !== type || pending.id !== payload.request_id ||
        pending.context !== payload.context_id || pending.context !== this.inventory.contextId) return;
    if (pending.destination?.startPreview) {
      pending.reply ??= payload;
      return;
    }
    clearTimeout(pending.timer);
    this.pending = null;
    if (Array.isArray(payload.available)) this.available = new Set(payload.available);
    if (payload.detail && type === "compliance.fix.review") {
      this.reviewedRoles.delete(pending.fixId);
      this.available.delete(pending.fixId);
      if (this.el("filter").value === "imported") this.el("filter").value = "all";
    }
    if (payload.fix?.id === pending.fixId) {
      if (!payload.detail && payload.fix.scope === "Whole role") {
        this.reviewedRoles.set(pending.fixId, payload.fix.revision);
      }
      if (pending.destination) {
        pending.destination.button.remove();
        this.showSource(pending.destination.preview, payload.fix);
      } else this.reviewed = payload.fix;
    }
    const detail = payload.detail ||
      (pending.destination && payload.fix?.id !== pending.fixId ? "No verified playbook was returned. Try again." : "");
    pending.showStatus(detail, !!detail);
    if (pending.reopen && !this.dialog.open) this.dialog.showModal();
    this.render();
    if (this.dialog.open && this.reviewed) this.el("back").focus();
  }

  reviewAssessment(record) {
    if (!this.inventory.connected) return;
    const existing = this.reviewCards.get(record.id);
    if (existing?.article.isConnected) {
      this.inventory.showView("conversation", false);
      existing.article.focus();
      return;
    }
    const card = this.host.newWorkflowCard("review");
    this.reviewCards.set(record.id, card);
    this.host.setCardTarget(card, record.request.scan, this.host.profileLabel(record));
    card.failedChecks = this.host.cardButton(card, "View failed checks", () => {
      this.host.openSavedRun(this.host.records.get(record.id) || record);
      this.host.el("compliance-control-filter").value = "failed";
      this.host.renderControlRows();
      this.inventory.showView("compliance");
    });
    card.controls.append(card.failedChecks);
    this.readPlan(card, record, Date.now() + 15000);
  }

  readPlan(card, record, deadline) {
    if (this.plan) {
      this.failPlan(this.plan, "Another assessment was opened.");
    }
    card.status.textContent = "Reading the saved scan…";
    const id = this.inventory.requestId();
    const plan = { id, card, record, deadline, timer: null };
    this.plan = plan;
    if (!this.inventory.send({ type: "compliance.fix.plan", context_id: card.context, request_id: id, run_id: record.id })) {
      this.failPlan(plan, "Could not load the saved scan. Reconnect and try again.");
      return;
    }
    plan.timer = setTimeout(() => this.failPlan(plan, "Loading the saved scan timed out."), 20000);
  }

  failPlan(plan, detail) {
    clearTimeout(plan.timer);
    this.plan = null;
    const { card, record } = plan;
    card.status.textContent = detail;
    const retry = this.host.cardButton(card, "Retry review", () => {
      if (!this.inventory.connected) return;
      retry.remove();
      this.readPlan(card, record, Date.now() + 15000);
    });
    card.controls.prepend(retry);
    this.host.setCardPrimary(card, retry, card.failedChecks);
  }

  receivePlan(payload) {
    const plan = this.plan;
    if (!plan || payload.request_id !== plan.id || payload.run_id !== plan.record.id ||
        payload.context_id !== plan.card.context || payload.context_id !== this.inventory.contextId) return;
    clearTimeout(plan.timer);
    if (payload.retry_after_ms && Date.now() < plan.deadline) {
      this.plan = { ...plan, id: null, timer: setTimeout(() => {
        this.plan = null;
        this.readPlan(plan.card, plan.record, plan.deadline);
      }, payload.retry_after_ms) };
      return;
    }
    if (payload.detail) {
      this.failPlan(plan, payload.detail);
      return;
    }
    this.plan = null;
    this.renderPlan(plan.card, plan.record, payload);
  }

  renderPlan(card, record, { failed, errors, checks }) {
    const node = (...args) => this.host.node(...args);
    card.status.textContent = failed + " failed " + (failed === 1 ? "check" : "checks") +
      (errors ? " · " + errors + " assessment " + (errors === 1 ? "error" : "errors") + " to investigate" : "") + ".";
    const related = this.catalog.find(fix => this.matches(fix, record));
    const role = this.assessmentRole(record);
    const previewRole = role ? this.offerRole(card, record, role) : null;
    if (!role) {
      card.summary.append(node("p", "", related
        ? "Related community playbook · " + related.name + " (" + related.scope.toLowerCase() + "). Review its scope before using it."
        : "This profile has no paired playbook. Use the failed checks below to plan changes for this host."));
      if (related?.scope === "Whole role" && !record.request.scan.sudo && record.request.scan.user !== "root") {
        card.summary.append(node("p", "", "To preview this role, assess the host with root access or noninteractive sudo."));
      } else if (related && record.request.scan.openscap && !record.request.scan.sudo && record.request.scan.user !== "root") {
        card.summary.append(node("p", "", "Scan with root or noninteractive sudo to use automatic or individual fixes."));
      }
    }
    if (checks.length) {
      const list = node("ul", "", "");
      const priorityLabel = record.request.scan.openscap ? "severity" : "impact";
      for (const check of checks) {
        const item = node("li", "", "");
        item.append(node("strong", "", check.title),
          node("p", "compliance-caption", check.control_id + " · " + this.host.impactBand(check) + " " + priorityLabel));
        if (check.guidance) {
          const more = node("details", "", "");
          more.append(node("summary", "", check.publisher_fix ? "Publisher remediation guidance" : "What the check requires"),
            node("p", "compliance-fix-guidance", check.guidance));
          item.append(more);
        }
        list.append(item);
      }
      card.summary.append(node("p", "", failed > checks.length
        ? "Showing " + checks.length + " of " + failed + " failed checks by " + priorityLabel + "." : "Failed checks by " + priorityLabel), list);
    }
    if (related) this.loadCommunitySource(card, related, previewRole);
    else this.host.setCardPrimary(card, card.failedChecks);
    card.moveToLatest();
  }

  loadCommunitySource(card, related, previewRole) {
    const status = this.host.node("p", "compliance-caption", "");
    status.setAttribute("role", "status");
    const preview = this.host.node("div", "", "");
    const load = () => {
      const type = this.available.has(related.id) ? "compliance.fix.review" : "compliance.fix.import";
      this.request(type, related.id, { status, preview, button, updatePrimary });
    };
    const imported = this.available.has(related.id);
    const label = related.scope === "Whole role" ? "Import for source review" : "Import playbook for review";
    const button = this.host.cardButton(card, imported ? "Review playbook" : label, load);
    const updatePrimary = () => {
      if (button.isConnected) this.host.setCardPrimary(card, button);
      else this.host.setCardPrimary(card, previewRole, card.failedChecks);
    };
    card.summary.append(status, preview);
    card.controls.prepend(button);
    updatePrimary();
    if (!imported) status.textContent = related.revision
      ? `Source revision ${related.revision}. Import to review the playbook.`
      : "Import the latest verified playbook for review. Fixes use the saved assessment release.";
  }

  showSource(container, fix) {
    const node = (...args) => this.host.node(...args);
    container.append(node("strong", "", fix.name),
      node("p", "compliance-caption", [fix.publisher, fix.version, fix.platform, fix.scope].join(" · ")),
      node("p", "", fix.note));
    const details = node("details", "", "");
    const metadata = node("dl", "", "");
    for (const [label, value] of [["Source revision", fix.revision], ["Playbook path", fix.playbook],
      ["Playbook SHA-256", fix.playbook_sha256], ["Bundle SHA-256", fix.bundle_sha256]]) {
      if (value) metadata.append(node("dt", "", label), node("dd", "compliance-fix-guidance", value));
    }
    details.append(node("summary", "", "Source details"), metadata);
    container.append(details);
    for (const [label, preview] of [["Playbook source", fix.preview], ["Role entry tasks", fix.role_preview]]) {
      if (!preview) continue;
      const details = node("details", "", "");
      details.append(node("summary", "", label), node("pre", "compliance-fix-source", preview));
      container.append(details);
    }
  }

  renderReview(fix) {
    const node = (...args) => this.host.node(...args);
    this.el("review-title").textContent = fix.name;
    const entries = [
      ["Publisher", fix.publisher], ["Platform", fix.platform], ["Coverage", fix.scope],
      ["Release", fix.version], ["Source revision", fix.revision],
      ["Playbook path", fix.playbook], ["Playbook SHA-256", fix.playbook_sha256],
    ];
    if (fix.bundle_sha256) entries.push(["Bundle SHA-256", fix.bundle_sha256]);
    if (fix.role_tasks) entries.push(["Role entry tasks", fix.role_tasks]);
    this.el("facts").replaceChildren(...entries.flatMap(([label, value]) =>
      [node("dt", "", label), node("dd", "", value)]));
    this.el("text").textContent = fix.note + (fix.preview_truncated ? " Showing the first 32 KB of the saved playbook." : "");
    this.el("playbook").textContent = fix.preview;
    this.el("role").hidden = !fix.role_preview;
    this.el("role-source").textContent = fix.role_preview || "";
  }

  render() {
    this.el("browser").hidden = !!this.reviewed;
    this.el("review").hidden = !this.reviewed;
    if (this.reviewed) {
      this.renderReview(this.reviewed);
      return;
    }
    const terms = this.host.profileSearchTerms(this.el("search").value);
    const family = this.el("family").value;
    const filter = this.el("filter").value;
    const node = (...args) => this.host.node(...args);
    const groups = new Map();
    for (const item of this.catalog) {
      const imported = this.available.has(item.id);
      if ((family !== "all" && item.family !== family) ||
          (filter === "imported" && !imported) ||
          !terms.every(term => [item.name, item.publisher, item.platform, item.family, item.scope].join(" ").toLowerCase().includes(term))) continue;
      if (!groups.has(item.family)) {
        const section = node("section", "compliance-fix-group", "");
        section.append(node("h4", "", item.family));
        groups.set(item.family, section);
      }
      const card = node("article", "compliance-fix-item", "");
      card.setAttribute("aria-label", item.name);
      const detail = node("div", "", "");
      detail.append(node("strong", "", item.name),
        node("p", "compliance-caption", [item.publisher, item.platform, item.version, item.scope].join(" · ")),
        node("p", "compliance-caption", item.note));
      const source = node("a", "inventory-link", "Upstream source");
      source.href = item.revision.length === 40 ? item.url + "/tree/" + item.revision : item.url;
      source.target = "_blank";
      source.rel = "noopener noreferrer";
      detail.append(source);
      const button = node("button", "inventory-button", imported ? "Review playbook" : "Import");
      button.type = "button";
      button.disabled = !!this.pending || !this.inventory.connected || (!imported && !this.inventory.canWrite());
      button.addEventListener("click", () => this.request(imported ? "compliance.fix.review" : "compliance.fix.import", item.id));
      card.append(detail, button);
      groups.get(item.family).append(card);
    }
    this.el("list").replaceChildren(...(groups.size ? groups.values() :
      [node("p", "compliance-caption", "No fixes match these filters.")]));
    const matches = this.el("list").querySelectorAll("button");
    if (matches.length === 1 && !matches[0].disabled) matches[0].classList.add("inventory-primary");
  }
}
