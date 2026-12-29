// The report and its conversation card share one request. Only the preference survives a reset.
class ComplianceSummary {
  constructor(panel) {
    this.panel = panel;
    this.inventory = panel.inventory;
    this.report = panel.el("compliance-summary");
    this.preference = panel.el("compliance-summary-preference");
    this.auto = panel.el("compliance-summary-auto");
    this.chatPreference = panel.node("div", this.preference.className, "");
    this.chatPreference.hidden = true;
    this.chatPreference.append(this.auto.parentElement.cloneNode(true),
      panel.node("span", "compliance-caption", panel.el("compliance-summary-notice").textContent));
    this.chatAuto = this.chatPreference.querySelector("input");
    this.chatAuto.removeAttribute("id");
    this.runs = new Map();
    this.runId = null;
    this.pending = null;
    const key = "kerkov.compliance.summary.auto";
    const storageNotice = panel.el("compliance-summary-storage");
    try {
      this.setAutomatic(localStorage.getItem(key) !== "false");
    } catch {
      this.setAutomatic(false);
      storageNotice.hidden = false;
    }
    for (const control of [this.auto, this.chatAuto]) control.addEventListener("change", () => {
      this.setAutomatic(control.checked);
      try {
        localStorage.setItem(key, String(this.auto.checked));
        storageNotice.hidden = true;
      } catch {
        storageNotice.hidden = false;
      }
    });
    window.addEventListener("storage", event => {
      if (event.key === key || event.key === null) this.setAutomatic(event.newValue !== "false");
    });
  }

  get automatic() { return !this.preference.hidden && this.auto.checked; }
  get views() { return this.runs.get(this.runId); }

  setAutomatic(enabled) {
    this.auto.checked = this.chatAuto.checked = enabled;
    if (!enabled) this.stop();
  }

  setScope(mode, workflow) {
    this.preference.hidden = this.chatPreference.hidden = mode !== "blue" || !!workflow;
    if (this.preference.hidden) this.reset();
    else this.sync();
  }

  reset() {
    if (this.panel.run) this.panel.run.autoSummary = false;
    this.stop();
    for (const views of this.runs.values()) views[1]?.root.remove();
    this.runs.clear();
    this.runId = null;
    this.report.replaceChildren();
    this.report.hidden = true;
  }

  sync() {
    if (this.preference.hidden) return;
    const record = this.panel.savedRun;
    const id = record?.request.action === "assess" && ["attention", "passed"].includes(record.status)
      && record[this.panel.assessmentPhase(record)]?.counts ? record.id : null;
    if (id !== this.runId) {
      this.stop();
      this.runId = id;
      this.report.hidden = !id;
      this.report.replaceChildren();
      if (!id) return;
      if (!this.runs.has(id)) this.runs.set(id, [this.view(id)]);
      this.report.append(this.views[0].root);
    }
    if (id) this.views[0].generate.disabled = !this.inventory.connected || this.inventory.busy;
  }

  view(id, chat = false) {
    const root = this.panel.el("compliance-summary-template").content.firstElementChild.cloneNode(true);
    const generate = root.querySelector(".compliance-summary-generate");
    const stop = root.querySelector(".compliance-summary-stop");
    root.hidden = generate.hidden = chat;
    generate.addEventListener("click", () => this.start(id));
    stop.addEventListener("click", () => { if (id === this.runId) this.stop(); });
    return {
      root, generate, stop, chat,
      details: root.querySelector("details"),
      label: root.querySelector("summary span"),
      time: root.querySelector(".compliance-summary-time"),
      log: root.querySelector("ol"),
      status: root.querySelector(".compliance-summary-status"),
      result: root.querySelector(".compliance-summary-result"),
    };
  }

  assessed({ record, card, autoSummary }) {
    if (!this.runId || record.id !== this.runId || card?.context !== this.inventory.contextId) return;
    const chat = this.view(record.id, true);
    this.views.push(chat);
    card.summary.append(chat.root);
    if (autoSummary && this.automatic) this.start(record.id);
  }

  start(id) {
    if (this.pending || this.preference.hidden || this.runId !== id || !this.inventory.connected || !this.inventory.contextId) return;
    const request = { request_id: this.inventory.requestId(), context_id: this.inventory.contextId, run_id: id };
    this.pending = request;
    this.started = performance.now();
    for (const view of this.views) {
      view.root.hidden = view.stop.hidden = view.details.hidden = false;
      view.details.open = true;
      view.label.textContent = "Thinking…";
      view.time.textContent = "0s";
      view.log.replaceChildren();
      view.status.textContent = "";
      if (view.generate === document.activeElement) view.stop.focus();
      view.generate.hidden = true;
    }
    if (!this.inventory.send({ type: "compliance.summary", ...request })) {
      this.finish("Unable to request a summary. Check the connection and try again.");
      return;
    }
    this.timer = setInterval(() => {
      this.elapsed();
      if (performance.now() - this.started >= 75000) this.stop("Summary timed out. Try again.");
    }, 1000);
  }

  elapsed() {
    const seconds = Math.floor((performance.now() - this.started) / 1000);
    for (const view of this.views) view.time.textContent = seconds ? `${seconds}s` : "<1s";
  }

  receive({ request_id, context_id, run_id, phase, text }) {
    const pending = this.pending;
    if (!pending || request_id !== pending.request_id || run_id !== pending.run_id
        || context_id !== pending.context_id || context_id !== this.inventory.contextId) return;
    const message = typeof text === "string" ? text.trim() : "";
    if (phase === "task" || phase === "progress") {
      if (message) for (const view of this.views) view.log.append(this.panel.node("li", `compliance-summary-${phase}`, message));
    } else if (phase === "complete" && message) this.finish("", message);
    else if (phase === "cancelled") this.finish("Summary stopped.");
    else this.finish(phase === "error" && message ? message : "Summary unavailable. Try again.");
  }

  stop(message = "Summary stopped.", notify = true) {
    if (!this.pending) return;
    if (notify) this.inventory.send({ type: "compliance.summary.cancel", ...this.pending });
    this.finish(message);
  }

  finish(status, result = "") {
    clearInterval(this.timer);
    this.elapsed();
    this.pending = null;
    for (const view of this.views) {
      view.details.open = false;
      view.details.hidden = !result;
      view.label.textContent = "Worked for";
      view.result.textContent = result;
      view.status.textContent = status;
      view.generate.hidden = view.chat || !!result;
      if (view.stop === document.activeElement) {
        (result ? view.label.parentElement : view.chat ? view.status : view.generate).focus();
      }
      view.stop.hidden = true;
    }
  }
}
