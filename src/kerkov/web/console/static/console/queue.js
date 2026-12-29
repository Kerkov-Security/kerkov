/* Messages waiting for the running turn, listed above the composer. The server
   owns the queue; this renders its last update and sends one action at a time. */
class QueuePanel {
  constructor({ send, input, edit, notice }) {
    this.send = send;
    this.input = input;
    this.edit = edit;
    this.notice = notice;
    this.root = document.querySelector("#message-queue");
    this.list = document.querySelector("#message-queue-list");
    this.status = document.querySelector("#message-queue-status");
    this.effect = document.querySelector("#message-queue-effect");
    this.entries = [];
    this.held = false;
    this.connected = false;
    this.canSendNow = true;
  }

  handleEvent(type, payload) {
    if (type === "queue.updated") {
      this.entries = payload.entries || [];
      this.held = payload.held === true;
      this.render();
    } else if (type === "queue.edited") {
      this.edit(payload.message);
    } else if (type === "queue.rejected") {
      this.notice("Queue unchanged", payload.detail);
    }
  }

  // `effect` says what send now interrupts, so it is known before the click.
  setState({ connected, canSendNow, effect }) {
    this.connected = connected;
    this.canSendNow = canSendNow;
    if (this.effect.textContent !== effect) this.effect.textContent = effect;
    this.syncButtons();
  }

  disconnected() {
    const count = this.entries.length;
    this.entries = [];
    this.held = false;
    this.render();
    if (count) this.notice("Queued messages discarded", `${count} not sent.`);
  }

  render() {
    const focused = document.activeElement?.closest?.("#message-queue-list button");
    const focusedEntry = focused?.closest("li").dataset.entryId;
    const focusedAction = focused?.dataset.action;
    const count = this.entries.length;
    this.status.textContent = count
      ? `${count} queued${this.held ? ", on hold until you send again" : ""}`
      : "";
    this.root.dataset.held = String(this.held);
    this.list.replaceChildren(...this.entries.map((entry, index) => this.row(entry, index)));
    this.root.hidden = !count;
    this.syncButtons();
    if (!focused) return;
    const row = Array.from(this.list.children).find((item) => item.dataset.entryId === focusedEntry);
    const button = row?.querySelector(`[data-action="${focusedAction}"]:not(:disabled)`);
    // The message moved to the top, or left the queue with the focus on it.
    (button || row?.querySelector("button:not(:disabled)") || this.input).focus();
  }

  row(entry, index) {
    const row = document.createElement("li");
    row.dataset.entryId = entry.id;
    const text = document.createElement("span");
    text.className = "message-queue-text";
    text.textContent = entry.preview;
    text.title = entry.preview;
    const actions = document.createElement("span");
    actions.className = "message-queue-actions";
    const labels = [["send_now", "Send now"], ["top", "Move to top"], ["edit", "Edit"], ["remove", "Remove"]];
    for (const [action, label] of labels) {
      if (action === "top" && index === 0) continue;
      const button = document.createElement("button");
      button.type = "button";
      button.dataset.action = action;
      button.textContent = label;
      button.setAttribute("aria-label", `${label}: ${entry.preview.slice(0, 80)}`);
      if (action === "send_now") button.setAttribute("aria-describedby", "message-queue-effect");
      button.addEventListener("click", () => {
        this.send({ type: "queue.action", action, entry_id: entry.id });
      });
      actions.append(button);
    }
    row.append(text, actions);
    return row;
  }

  syncButtons() {
    for (const button of this.list.querySelectorAll("button")) {
      button.disabled = !this.connected || (button.dataset.action === "send_now" && !this.canSendNow);
    }
  }
}
