/* An MCP server's mid-call request for input, shown in the approval tray.
   All server text is rendered inert; answers go to the server only. */
class ElicitationPanel {
  constructor({ send, list, sync, reveal, notice }) {
    this.send = send;
    this.list = list;
    this.sync = sync;
    this.reveal = reveal;
    this.notice = notice;
    this.requests = new Map();
  }

  handleEvent(type, payload) {
    if (type === "elicitation.request") {
      this.show(payload);
    } else if (type === "elicitation.invalid") {
      this.invalid(payload);
    } else if (type === "elicitation.resolved") {
      const labels = { accept: "answered", decline: "declined", cancel: "cancelled" };
      this.remove(payload.elicitation_id, `Request for input ${labels[payload.action] || "closed"}`);
    } else if (type === "elicitation.cancelled") {
      this.remove(payload.elicitation_id, "Request for input cancelled", payload.detail);
    } else if (type === "elicitation.rejected") {
      this.rejected(payload);
    }
  }

  expire() {
    for (const id of Array.from(this.requests.keys())) {
      this.remove(id, "Request for input expired: session disconnected");
    }
  }

  reset() {
    this.requests.clear();
  }

  remove(id, label, detail = "") {
    const request = this.requests.get(id);
    if (!request) return;
    this.requests.delete(id);
    request.row.remove();
    this.sync();
    this.notice(`${label}: ${request.server}`, detail);
  }

  rejected(payload) {
    const request = this.requests.get(payload.elicitation_id);
    if (!request) return;
    request.problem.textContent = payload.detail || "That reply was not accepted.";
    this.setDisabled(request, false);
  }

  invalid(payload) {
    const request = this.requests.get(payload.elicitation_id);
    if (!request) return;
    const errors = payload.errors || {};
    for (const [name, field] of request.fields) {
      field.error.textContent = Object.hasOwn(errors, name) ? errors[name] : "";
    }
    request.problem.textContent = "Fix the marked answers and send again.";
    this.setDisabled(request, false);
  }

  show(payload) {
    const row = document.createElement("div");
    row.className = "activity-item approval elicitation";
    row.dataset.elicitationId = payload.elicitation_id;
    const request = { row, server: payload.server, mode: payload.mode, fields: new Map() };

    const title = this.text("div", "activity-title", `MCP server ${payload.server} asks`);
    title.tabIndex = -1;
    row.append(title, this.text("div", "activity-detail", payload.message));

    const form = document.createElement("form");
    form.noValidate = true;
    form.autocomplete = "off";
    if (payload.mode === "url") {
      form.append(
        this.text("div", "elicitation-origin", `Page: ${payload.origin}`),
        this.text("code", "activity-detail", payload.url),
      );
      if (!payload.openable) {
        form.append(this.text("p", "elicitation-error", "Only http and https pages can be opened from here."));
      }
    } else {
      form.append(this.text("p", "elicitation-note", "What you enter goes to that server only. Do not give it passwords or keys."));
      (payload.fields || []).forEach((field, index) => {
        form.append(this.field(request, field, `elicitation-${payload.elicitation_id}-${index}`));
      });
    }

    request.problem = this.text("p", "elicitation-error", "");
    request.problem.setAttribute("role", "alert");
    const actions = document.createElement("div");
    actions.className = "approval-actions";
    const accept = this.button(payload.mode === "url" ? "Open page" : "Send answer", "primary");
    accept.type = "submit";
    accept.disabled = payload.mode === "url" && !payload.openable;
    const decline = this.button("Decline", "danger");
    decline.addEventListener("click", () => this.reply(request, payload.elicitation_id, "decline"));
    const cancel = this.button("Cancel", "");
    cancel.addEventListener("click", () => this.reply(request, payload.elicitation_id, "cancel"));
    actions.append(accept, decline, cancel);
    form.append(request.problem, actions);
    form.addEventListener("submit", (event) => {
      event.preventDefault();
      if (payload.mode === "url") {
        if (!payload.openable || !/^https?:/i.test(payload.url)) return;
        window.open(payload.url, "_blank", "noopener,noreferrer");
        this.reply(request, payload.elicitation_id, "accept");
      } else {
        this.reply(request, payload.elicitation_id, "accept", this.answers(request));
      }
    });
    row.append(form);

    this.requests.set(payload.elicitation_id, request);
    this.list.prepend(row);
    this.reveal(title);
  }

  field(request, field, id) {
    const wrapper = document.createElement("div");
    wrapper.className = "elicitation-field";
    const caption = `${field.label}${field.required ? "" : " (optional)"}`;
    let read;
    let label;
    if (field.kind === "choices") {
      const group = document.createElement("fieldset");
      group.append(this.text("legend", "", caption));
      const defaults = Array.isArray(field.default) ? field.default.map(String) : [];
      const boxes = field.choices.map((choice) => {
        const option = document.createElement("label");
        const box = document.createElement("input");
        box.type = "checkbox";
        box.value = choice.value;
        box.checked = defaults.includes(choice.value);
        option.append(box, ` ${choice.label}`);
        group.append(option);
        return box;
      });
      read = () => boxes.filter((box) => box.checked).map((box) => box.value);
      label = group;
    } else {
      label = this.text("label", "", caption);
      label.htmlFor = id;
      const control = this.control(field);
      control.id = id;
      control.dataset.field = field.name;
      read = () => control.value;
      wrapper.append(label, control);
    }
    if (field.kind === "choices") wrapper.append(label);
    if (field.description) wrapper.append(this.text("p", "elicitation-note", field.description));
    const error = this.text("p", "elicitation-error", "");
    wrapper.append(error);
    request.fields.set(field.name, { read, error });
    return wrapper;
  }

  control(field) {
    const fallback = field.default === null || field.default === undefined ? "" : field.default;
    if (field.kind === "choice" || field.kind === "boolean") {
      const select = document.createElement("select");
      const choices = field.kind === "boolean"
        ? [{ value: "yes", label: "Yes" }, { value: "no", label: "No" }]
        : field.choices;
      select.append(new Option("Choose…", ""));
      for (const choice of choices) select.append(new Option(choice.label, choice.value));
      select.value = field.kind === "boolean" && fallback !== "" ? (fallback ? "yes" : "no") : String(fallback);
      return select;
    }
    const input = document.createElement("input");
    input.type = field.secret ? "password" : "text";
    input.autocomplete = field.secret ? "new-password" : "off";
    input.spellcheck = false;
    input.maxLength = 4000;
    if (field.kind === "integer" || field.kind === "number") input.inputMode = "decimal";
    input.value = String(fallback);
    return input;
  }

  answers(request) {
    return Object.fromEntries(Array.from(request.fields, ([name, field]) => [name, field.read()]));
  }

  reply(request, id, action, answers) {
    request.problem.textContent = "";
    for (const field of request.fields.values()) field.error.textContent = "";
    this.setDisabled(request, true);
    const message = { type: "elicitation.response", elicitation_id: id, action };
    if (answers) message.answers = answers;
    if (!this.send(message)) {
      request.problem.textContent = "Unable to send the reply. Try again when connected.";
      this.setDisabled(request, false);
    }
  }

  setDisabled(request, disabled) {
    for (const button of request.row.querySelectorAll("button")) button.disabled = disabled;
  }

  text(tag, className, value) {
    const element = document.createElement(tag);
    if (className) element.className = className;
    element.textContent = value;
    return element;
  }

  button(label, className) {
    const button = this.text("button", className, label);
    button.type = "button";
    return button;
  }
}
