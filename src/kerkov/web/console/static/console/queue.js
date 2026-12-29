/* Pending rows belong to the transcript view. The server owns delivery. */
class QueuePanel {
  constructor({ send, input, stream, bubble, edit, notice }) {
    this.send = send;
    this.input = input;
    this.stream = stream;
    this.bubble = bubble;
    this.edit = edit;
    this.notice = notice;
    this.root = document.querySelector("#waiting-messages").content.firstElementChild;
    this.list = this.root.querySelector("#message-queue-list");
    this.status = this.root.querySelector("#message-queue-status");
    this.effect = this.root.querySelector("#message-queue-effect");
    this.resume = this.root.querySelector("#message-queue-resume");
    this.entries = [];
    this.rows = new Map();
    this.pending = null;
    this.held = false;
    this.connected = false;
    this.busy = false;
    this.resume.addEventListener("click", () => {
      if (!this.held || this.busy || !this.entries.length) return;
      this.send({ type: "queue.action", action: "resume", entry_id: this.entries[0].id });
    });
  }

  submitted({ id, message }) {
    // Admission allows one unanswered submission. The queue snapshot arrives
    // before its acknowledgement, which links the full draft to the server ID.
    this.pending = { id, row: this.row(message) };
    this.render();
  }

  answered(id, entryId) {
    if (!this.pending || this.pending.id !== id) return;
    if (entryId) this.rows.set(entryId, this.pending.row);
    this.pending = null;
    this.render();
  }

  handleEvent(type, payload) {
    if (type === "queue.updated") {
      this.entries = payload.entries || [];
      this.held = payload.held === true;
      this.render();
    } else if (type === "queue.edited") {
      this.edit(payload.message);
    } else if (type === "queue.rejected") {
      this.notice("Waiting messages unchanged", payload.detail);
    }
  }

  setState({ connected, busy, effect }) {
    this.connected = connected;
    this.busy = busy;
    if (this.effect.textContent !== effect) this.effect.textContent = effect;
    this.syncControls();
  }

  disconnected() {
    const count = this.entries.length;
    this.entries = [];
    this.held = false;
    this.pending = null;
    this.render();
    if (count) this.notice("Waiting messages discarded", `${count} not sent.`);
  }

  attach() {
    if (!this.list.childElementCount) this.root.remove();
    else if (this.root.parentElement !== this.stream) this.stream.append(this.root);
  }

  render() {
    const focused = this.root.contains(document.activeElement) ? document.activeElement : null;
    const rows = new Map();
    for (const entry of this.entries) {
      let row = this.rows.get(entry.id);
      if (!row && this.pending) continue;
      if (!row) row = this.row(entry.preview);
      if (!row.dataset.entryId) this.addActions(row, entry);
      row.querySelector('[data-action="top"]').hidden = rows.size === 0;
      rows.set(entry.id, row);
    }
    this.rows = rows;
    const visible = [...rows.values()];
    if (this.pending) visible.push(this.pending.row);
    for (const row of Array.from(this.list.children)) {
      if (!visible.includes(row)) row.remove();
    }
    visible.forEach((row, index) => {
      if (this.list.children[index] !== row) this.list.insertBefore(row, this.list.children[index] || null);
    });
    this.attach();
    this.syncControls();
    if (focused && (!focused.isConnected || focused.hidden)) this.input.focus({ preventScroll: true });
    else if (focused && focused !== document.activeElement) focused.focus({ preventScroll: true });
  }

  row(text) {
    const row = document.createElement("li");
    row.append(this.bubble(text));
    return row;
  }

  addActions(row, entry) {
    row.dataset.entryId = entry.id;
    const actions = document.createElement("span");
    actions.className = "message-queue-actions";
    for (const [action, label] of [["top", "Move to top"], ["edit", "Edit"], ["remove", "Remove"]]) {
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.action = action;
      button.textContent = label;
      button.setAttribute("aria-label", `${label}: ${entry.preview.slice(0, 80)}`);
      button.addEventListener("click", () => {
        this.send({ type: "queue.action", action, entry_id: entry.id });
      });
      actions.append(button);
    }
    row.append(actions);
  }

  syncControls() {
    const count = this.rows.size;
    const status = this.held ? "On hold" : this.pending ? "Sending…" : count > 1 ? `${count} waiting` : "";
    if (this.status.textContent !== status) this.status.textContent = status;
    this.root.dataset.held = String(this.held);
    this.effect.hidden = this.held || !count;
    this.resume.hidden = !this.held || this.busy || !count;
    this.resume.disabled = !this.connected;
    for (const button of this.list.querySelectorAll("button")) button.disabled = !this.connected;
  }
}
