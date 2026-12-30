// Activity in the conversation: one row per tool call, and collapsed groups that
// hold finished calls and plain notices. A target can control labels, parameters
// and output, so all of it is only ever set as text.
const MAX_LIVE_CALLS = 200;
const OTHER_CALLS = {
  label: "", kind: "other", singular: "Made {count} other call", plural: "Made {count} other calls",
  item: null, folds: true,
};
const CALL_STATES = {
  starting: { text: "running" },
  awaiting_approval: { glyph: "⚠", text: "awaiting approval" },
  running: { text: "running" },
  succeeded: { glyph: "✓", text: "succeeded", quiet: true },
  failed: { glyph: "✗", text: "failed" },
  denied: { glyph: "⊘", text: "denied" },
  denied_by_rule: { glyph: "⊘", text: "denied by rule" },
  interrupted: { glyph: "■", text: "interrupted" },
  skipped: { glyph: "■", text: "skipped" },
  not_run: { glyph: "⊘", text: "not run" },
  unknown: { glyph: "?", text: "result unknown" },
};
const OPEN_CALL_STATES = ["starting", "awaiting_approval", "running"];
const DECLINED_CALL_STATES = ["denied", "denied_by_rule"];

function activityElement(tag, className, text = "") {
  const element = document.createElement(tag);
  element.className = className;
  element.textContent = text;
  return element;
}

function countLabel(count, noun) {
  return `${count} ${noun}${count === 1 ? "" : "s"}`;
}

function formatElapsed(seconds) {
  if (seconds < 9.95) return `${seconds.toFixed(1)}s`;
  const total = Math.round(seconds);
  return total < 60 ? `${total}s` : `${Math.floor(total / 60)}m ${total % 60}s`;
}

// Mirrors group_label() in core/tool_call_display.py, which supplies the wording.
function callGroupLabel(calls, notices) {
  const kinds = new Map();
  calls.forEach((call, index) => {
    const { kind, singular, plural, item } = call.display;
    if (!kinds.has(kind)) kinds.set(kind, { singular, plural, items: new Set() });
    kinds.get(kind).items.add(item || index);
  });
  const phrases = Array.from(kinds.values(), ({ singular, plural, items }, index) => {
    const phrase = (items.size === 1 ? singular : plural).replace("{count}", items.size);
    return index ? phrase[0].toLowerCase() + phrase.slice(1) : phrase;
  });
  const parts = [phrases.join(", ")];
  const nonzero = calls.filter((call) => call.nonzeroExit).length;
  if (nonzero) parts.push(countLabel(nonzero, "nonzero exit"));
  if (notices) parts.push(countLabel(notices, "notice"));
  if (calls.every((call) => call.seconds !== null)) {
    parts.push(formatElapsed(calls.reduce((total, call) => total + call.seconds, 0)));
  }
  return parts.join(" · ");
}

class ToolCallRow {
  constructor({ name, display, params }, saved = false) {
    this.name = name || "tool";
    this.display = { ...OTHER_CALLS, ...display };
    this.state = "starting";
    this.note = "";
    this.errorLine = "";
    this.nonzeroExit = false;
    this.seconds = null;
    this.fields = { Parameters: params || "", Approval: "", Error: "", Output: "" };

    this.element = activityElement("div", saved ? "activity-item tool-call saved-activity" : "activity-item tool-call");
    this.glyph = activityElement("span", "tool-glyph");
    this.glyph.setAttribute("role", "img");
    this.disclosure = activityElement("details", "activity-disclosure");
    const title = activityElement("summary", "activity-title");
    this.suffix = activityElement("span", "tool-suffix");
    title.append(activityElement("strong", "tool-name", this.name), ` ${this.display.label}`, this.suffix);
    this.body = activityElement("div", "tool-fields");
    this.disclosure.append(title, this.body);
    this.error = activityElement("p", "tool-error");
    this.element.append(this.glyph, this.disclosure, this.error);
    this.render();
  }

  get finished() {
    return !OPEN_CALL_STATES.includes(this.state);
  }

  get foldable() {
    return this.state === "succeeded" && this.display.folds;
  }

  // Someone reading a call should not have it folded away as it finishes.
  get held() {
    return this.disclosure.open || this.element.contains(document.activeElement);
  }

  update({ fields = {}, ...changes }) {
    Object.assign(this, changes);
    Object.assign(this.fields, fields);
    this.render();
  }

  render() {
    const { glyph = "", text, quiet } = CALL_STATES[this.state];
    this.element.dataset.state = this.state;
    this.glyph.textContent = glyph;
    this.glyph.setAttribute("aria-label", text);
    const elapsed = this.seconds === null ? "" : formatElapsed(this.seconds);
    const suffix = [quiet ? "" : text, this.note, elapsed].filter(Boolean).join(" · ");
    this.suffix.textContent = suffix ? ` · ${suffix}` : "";
    this.error.textContent = this.errorLine;
    this.error.hidden = !this.errorLine;
    this.body.replaceChildren(...Object.entries(this.fields).filter(([, value]) => value).flatMap(
      ([name, value]) => [activityElement("span", "tool-field-name", name), activityElement("div", "activity-detail", value)],
    ));
  }
}

class ActivityFeed {
  constructor({ stream, append, last }) {
    this.stream = stream;
    this.append = append;
    this.last = last;
    this.calls = new WeakMap();
    this.reset();
  }

  reset() {
    this.latest = null;
    this.hiddenCalls = 0;
    this.hiddenNote = activityElement("p", "activity-hidden");
  }

  // Calls in a batch run one at a time, so an event belongs to the latest one.
  get openCall() {
    return this.latest && !this.latest.finished ? this.latest : null;
  }

  start({ name, params, display }) {
    this.close("unknown");
    this.latest = this.track(new ToolCallRow({ name, display, params: safeJson(params) }));
    this.append(this.latest.element);
    this.trim();
  }

  track(call) {
    this.calls.set(call.element, call);
    return call;
  }

  awaitApproval(toolName) {
    if (this.openCall?.name === toolName) this.openCall.update({ state: "awaiting_approval" });
  }

  // Each of these returns false when no open call was waiting for the event.
  approve(detail) {
    if (!this.openCall) return false;
    this.openCall.update({ state: "running", fields: { Approval: detail } });
    return true;
  }

  settle(state, { approval = "", errorLine = "" } = {}) {
    if (!this.openCall) return false;
    this.openCall.update({ state, errorLine, ...(approval && { fields: { Approval: approval } }) });
    return true;
  }

  finish({ name, params, success, output = "", error = "", error_line = "", note = "", nonzero_exit = false, elapsed_seconds = null }) {
    // A compliance run reports a declined call as failed after its row has settled.
    const declined = !success && this.latest?.name === name && DECLINED_CALL_STATES.includes(this.latest.state);
    if (!declined && this.openCall?.name !== name) this.start({ name, params });
    this.latest.update({
      state: declined ? this.latest.state : success ? "succeeded" : "failed",
      note,
      errorLine: success ? "" : error_line || error,
      nonzeroExit: nonzero_exit,
      // A declined call never ran, so its time is only the wait for a decision.
      seconds: declined ? null : elapsed_seconds,
      // MCP failures repeat their output as the error.
      fields: { Error: error === output ? "" : error, Output: output },
    });
    this.foldFinished();
  }

  // The engine reports an interrupted call, and one it refused to run, as log lines.
  settleFromLog(type, message) {
    if (type === "log.info" && this.latest && message === `Interrupted: ${this.latest.name}`) {
      return this.settle("interrupted") || this.latest.state === "interrupted";
    }
    if (type === "log.error" && this.openCall?.state === "starting") {
      return this.settle("failed", { errorLine: message });
    }
    return false;
  }

  endTurn() {
    this.close("interrupted");
    this.foldFinished();
  }

  // The server may have approved or finished a call whose events never arrived.
  disconnected() {
    this.settle("unknown");
    this.latest = null;
  }

  // A workflow can refuse a call without an event, which leaves it never approved.
  close(stateIfRunning) {
    this.settle(this.openCall?.state === "running" ? stateIfRunning : "not_run");
  }

  addNotice(row, attention) {
    if (attention) {
      this.append(row);
      return;
    }
    let group = this.last();
    if (!this.isGroup(group, false)) {
      group = this.createGroup(false);
      this.append(group);
    }
    this.eventsIn(group).append(row);
    this.summarize(group);
  }

  appendSaved(container, message) {
    const state = Object.hasOwn(CALL_STATES, message.status) ? message.status : "unknown";
    const clipped = (text, isClipped, what) =>
      isClipped ? `${text}\n[Preview clipped. The full ${what} remains in the saved engagement.]` : text;
    const call = this.track(new ToolCallRow({
      name: message.tool_name,
      display: message.display,
      params: clipped(String(message.params || ""), message.params_truncated, "call"),
    }, true));
    call.update({
      state,
      note: message.note || "",
      errorLine: message.error_line || "",
      nonzeroExit: message.nonzero_exit === true,
      fields: { Output: clipped(String(message.content || ""), message.truncated, "result") },
    });
    container.append(call.element);
    if (call.foldable) this.fold(call.element, true);
  }

  foldFinished() {
    const finished = Array.from(this.stream.querySelectorAll(":scope > .tool-call:not(.saved-activity)")).filter((element) => {
      const call = this.calls.get(element);
      return call.foldable && !call.held;
    });
    if (finished.length) this.keepPlace(() => finished.forEach((element) => this.fold(element, false)));
  }

  // Calls that join a group above the one being read would push it down the page.
  // Of what is in view and stays shown, hold what has focus, or else an open call,
  // or else the first row.
  keepPlace(change) {
    const view = this.stream.getBoundingClientRect();
    const rows = this.shownRows();
    const focused = this.stream.contains(document.activeElement) ? [document.activeElement] : [];
    const open = rows.filter((row) => row.matches(".tool-call:has(> [open])"));
    const places = [...focused, ...open, ...rows].flatMap((element) => {
      const { top, bottom } = element.getBoundingClientRect();
      return bottom > view.top && top < view.bottom ? [{ element, top }] : [];
    });
    change();
    const place = places.find(({ element }) => element.checkVisibility());
    if (place) this.stream.scrollTop += place.element.getBoundingClientRect().top - place.top;
  }

  // An open group comes after its rows, because its own top stays put as others join.
  shownRows() {
    return Array.from(this.stream.children).flatMap((element) =>
      element.matches(".activity-group[open]") ? [...this.eventsIn(element).children, element] : [element]);
  }

  fold(element, saved) {
    let group = element.previousElementSibling;
    if (!this.isGroup(group, saved)) {
      group = this.createGroup(saved);
      element.before(group);
    }
    this.eventsIn(group).append(element);
    this.summarize(group);
    this.join(group, group.nextElementSibling);
  }

  // One run of calls is one group, even when a page of saved history cut it.
  join(group, next) {
    const saved = group?.classList.contains("saved-activity");
    if (!this.isGroup(group, saved) || !this.isGroup(next, saved)) return;
    const focused = next.contains(document.activeElement) ? document.activeElement : null;
    this.eventsIn(group).append(...this.eventsIn(next).children);
    group.open ||= next.open;
    next.remove();
    this.summarize(group);
    if (focused) (focused.isConnected ? focused : group.querySelector("summary")).focus({ preventScroll: true });
  }

  createGroup(saved) {
    const group = activityElement("details", saved ? "activity-group saved-activity" : "activity-group");
    group.append(document.createElement("summary"), activityElement("div", "activity-events"));
    return group;
  }

  isGroup(element, saved) {
    return Boolean(element?.classList.contains("activity-group")) && element.classList.contains("saved-activity") === saved;
  }

  eventsIn(group) {
    return group.querySelector(":scope > .activity-events");
  }

  summarize(group) {
    const rows = Array.from(this.eventsIn(group).children);
    const calls = rows.map((row) => this.calls.get(row)).filter(Boolean);
    group.querySelector("summary").textContent = calls.length
      ? callGroupLabel(calls, rows.length - calls.length)
      : `Activity · ${countLabel(rows.length, "event")}`;
  }

  // Saved calls belong to the restored transcript, so only live ones are removed.
  trim() {
    const rows = this.stream.querySelectorAll(".tool-call:not(.saved-activity)");
    const excess = Array.from(rows).slice(0, Math.max(0, rows.length - MAX_LIVE_CALLS));
    for (const row of excess) {
      const group = row.closest(".activity-group");
      (group || row).before(this.hiddenNote);
      row.remove();
      if (!group) continue;
      if (this.eventsIn(group).children.length) this.summarize(group);
      else group.remove();
    }
    this.hiddenCalls += excess.length;
    if (excess.length) {
      this.hiddenNote.textContent = `${this.hiddenCalls} earlier ${this.hiddenCalls === 1 ? "call is" : "calls are"} hidden. `
        + "To see them, reload the page and resume this engagement.";
    }
  }
}

function createNoticeRow(text, attention, detail, failed) {
  const row = activityElement("div", "activity-item");
  row.dataset.failed = String(failed);
  row.dataset.attention = String(attention && !failed);
  const dot = activityElement("span", attention ? "dot idle" : "dot");
  dot.setAttribute("aria-hidden", "true");
  if (!detail) {
    row.append(dot, activityElement("span", "", text));
    return row;
  }
  const disclosure = activityElement("details", "activity-disclosure");
  disclosure.open = attention;
  disclosure.append(activityElement("summary", "activity-title", text), activityElement("div", "activity-detail", detail));
  row.append(dot, disclosure);
  return row;
}
