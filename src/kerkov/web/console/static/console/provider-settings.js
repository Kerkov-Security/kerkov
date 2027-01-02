/* Credentials live only in the password field and the outgoing socket message. */
class ProviderSettings {
  constructor(panel) {
    this.panel = panel;
    this.opened = false;
    this.providers = [];
    this.defaultSelection = null;
    this.settingsRequest = null;
    this.settingsFailed = false;
    this.pending = null;
    this.reconfigured = new Set();
    this.notice = "";
    this.error = "";
    this.el("provider-manage").addEventListener("click", () => this.open());
    this.el("provider-settings-back").addEventListener("click", () => this.close());
    this.el("provider-settings-select").addEventListener("change", () => this.selectProvider());
    this.el("provider-api-key").addEventListener("input", () => this.render());
    for (const id of ["provider-base-url", "provider-endpoint-model", "provider-context-tokens"]) {
      this.el(id).addEventListener("input", () => this.render());
    }
    this.el("provider-test").addEventListener("click", () => this.submit("test"));
    this.el("provider-save").addEventListener("click", () => this.submit("configure"));
    this.el("provider-login").addEventListener("click", () => this.login("browser"));
    this.el("codex-plan-login").addEventListener("click", () => this.login("plan"));
    this.el("codex-browser-use").addEventListener("click", () => this.useSignIn("browser"));
    this.el("codex-plan-use").addEventListener("click", () => this.useSignIn("plan"));
    this.el("provider-login-cancel").addEventListener("click", () => this.cancelLogin());
    this.el("provider-login-background-cancel").addEventListener("click", () => this.cancelLogin());
    this.el("provider-login-resume").addEventListener("click", () => {
      if (!this.panel.connected || this.pending?.operation !== "login") return;
      this.panel.el("provider-dialog").showModal();
      this.opened = true;
      this.render();
    });
    this.el("provider-default").addEventListener("click", () => this.saveDefault());
    this.el("provider-settings-retry").addEventListener("click", () => this.load());
  }

  el(id) { return document.getElementById(id); }
  text(id, text) { this.el(id).textContent = text || ""; }
  get saving() { return ["configure", "default"].includes(this.pending?.operation) || !!this.pending?.committing; }
  get selected() { return this.providers.find((item) => item.id === this.el("provider-settings-select").value); }
  get locked() { return !this.panel.connected || !!this.panel.blockedReason || this.panel.switching; }

  open() {
    if (this.locked || this.saving) return;
    this.opened = true;
    if (!this.pending) { this.notice = ""; this.error = ""; }
    this.render();
    this.load();
  }

  close() {
    this.clearSecret();
    this.opened = false;
    clearTimeout(this.settingsTimer);
    this.settingsRequest = null;
    if (this.pending?.operation === "test") {
      clearTimeout(this.operationTimer);
      this.pending = null;
    }
    this.render();
    if (this.panel.el("provider-dialog").open) this.el("provider-manage").focus();
  }

  clearSecret() { this.el("provider-api-key").value = ""; }

  disconnect() {
    this.clearSecret();
    clearTimeout(this.settingsTimer);
    clearTimeout(this.operationTimer);
    this.settingsRequest = null;
    if (this.pending) this.error = "Disconnected before confirmation. Reconnect to check the saved setup.";
    this.pending = null;
    this.providers = [];
    this.clearLoginLink();
    this.reconfigured.clear();
  }

  load() {
    if (this.locked || this.pending || this.settingsRequest) return;
    const id = this.panel.requestId();
    this.settingsRequest = id;
    this.settingsFailed = false;
    this.error = "";
    if (!this.panel.send({ type: "provider.settings", request_id: id })) {
      this.settingsRequest = null;
      this.settingsFailed = true;
      this.error = "Unable to load provider settings. Try again when connected.";
    } else {
      this.settingsTimer = window.setTimeout(() => {
        if (this.settingsRequest !== id) return;
        this.settingsRequest = null;
        this.settingsFailed = true;
        this.error = "Provider settings did not arrive. Try again.";
        this.render();
      }, 25000);
    }
    this.render();
  }

  selectProvider() {
    this.clearSecret();
    this.notice = "";
    this.error = "";
    this.el("provider-persist").checked = false;
    this.el("provider-base-url").value = this.selected?.base_url || (this.selected?.auth_kind === "local" ? "http://localhost:11434" : "");
    this.el("provider-endpoint-model").value = this.selected?.model || "";
    this.el("provider-context-tokens").value = this.selected?.context_tokens || "";
    this.el("provider-caches-prompt").checked = !!this.selected?.caches_prompt_prefix;
    this.render();
  }

  canSubmit() {
    const provider = this.selected;
    if (this.locked || this.pending || this.settingsRequest || !provider) return false;
    if (provider.auth_kind === "oauth") return provider.configured;
    if (provider.auth_kind === "local") return !!this.el("provider-base-url").value.trim();
    if (provider.auth_kind === "endpoint") {
      return !!this.el("provider-base-url").value.trim() && !!this.el("provider-endpoint-model").value.trim()
        && this.el("provider-context-tokens").validity.valid;
    }
    return provider.configured || !!this.el("provider-api-key").value.trim();
  }

  submit(operation) {
    if (!this.canSubmit() || (operation === "configure" && this.selected.auth_kind === "oauth")) return;
    const provider = this.selected;
    const request = { type: `provider.${operation}`, request_id: this.panel.requestId(), provider: provider.id };
    const apiKey = this.el("provider-api-key").value.trim();
    if (["api_key", "endpoint"].includes(provider.auth_kind) && apiKey) request.api_key = apiKey;
    if (["local", "endpoint"].includes(provider.auth_kind)) request.base_url = this.el("provider-base-url").value.trim();
    if (provider.auth_kind === "endpoint") {
      request.model = this.el("provider-endpoint-model").value.trim();
      const contextTokens = this.el("provider-context-tokens").value;
      if (contextTokens) request.context_tokens = Number(contextTokens);
      request.caches_prompt_prefix = this.el("provider-caches-prompt").checked;
    }
    if (operation === "configure") request.persist = this.el("provider-persist").checked;
    this.startRequest(operation, request);
  }

  clearLoginLink() {
    this.el("provider-login-link").hidden = true;
    this.el("provider-login-link").removeAttribute("href");
  }

  useSignIn(signIn) {
    if (this.locked || this.pending || this.settingsRequest || this.selected?.id !== "codex") return;
    this.startRequest("configure", {
      type: "provider.configure", request_id: this.panel.requestId(), provider: "codex", sign_in: signIn,
    });
  }

  login(signIn) {
    if (this.locked || this.pending || this.settingsRequest || this.selected?.id !== "codex") return;
    this.clearLoginLink();
    const request = { type: "provider.login", request_id: this.panel.requestId(), provider: "codex" };
    if (signIn === "plan") request.sign_in = signIn;
    this.startRequest("login", request);
  }

  cancelLogin() {
    if (this.pending?.operation !== "login" || this.pending.cancelling || this.pending.committing || !this.panel.connected) return;
    this.pending.cancelling = true;
    this.clearLoginLink();
    if (this.panel.send({ type: "provider.login_cancel", request_id: this.pending.id, provider: "codex" })) {
      this.notice = "Cancelling sign-in…";
    } else {
      this.pending.cancelling = false;
      this.error = "Unable to cancel sign-in. Try again when connected.";
    }
    this.render();
  }

  canDefault() {
    const provider = this.panel.el("provider-select").value;
    return !this.locked && !this.pending && !this.panel.catalogRequest && !this.panel.modelsRequest
      && this.panel.modelProvider === provider && this.panel.models.includes(this.panel.selectedModel);
  }

  saveDefault() {
    if (!this.canDefault()) return;
    this.startRequest("default", {
      type: "provider.default", request_id: this.panel.requestId(),
      provider: this.panel.el("provider-select").value, model: this.panel.selectedModel,
    });
  }

  startRequest(operation, request) {
    // Correlation state deliberately excludes credentials and endpoints.
    this.pending = { id: request.request_id, provider: request.provider, operation, signIn: request.sign_in || "browser" };
    this.notice = "";
    this.error = "";
    this.panel.resultText = "";
    this.panel.onPendingChange();
    if (!this.panel.send(request)) {
      this.pending = null;
      this.error = "Unable to send the request. Try again when connected.";
      this.panel.onPendingChange();
      this.render();
      return;
    }
    const requestId = request.request_id;
    this.operationTimer = window.setTimeout(() => {
      if (this.pending?.id !== requestId || this.pending.operation === "login") return;
      if (this.pending.operation === "test") {
        this.pending = null;
        this.error = "The connection test timed out. Try again.";
      } else {
        this.notice = "Still waiting for confirmation…";
      }
      this.render();
    }, 25000);
    this.render();
  }

  handleEvent(type, payload) {
    if (type === "provider.settings") {
      if (!this.opened || !this.panel.el("provider-dialog").open) return true;
      if (!this.settingsRequest || payload.request_id !== this.settingsRequest) return true;
      clearTimeout(this.settingsTimer);
      this.settingsRequest = null;
      this.settingsFailed = false;
      this.providers = Array.isArray(payload.providers) ? payload.providers : [];
      this.defaultSelection = payload.default || null;
      const current = this.el("provider-settings-select").value || this.panel.el("provider-select").value;
      this.el("provider-settings-select").replaceChildren();
      for (const provider of this.providers) {
        const option = document.createElement("option");
        option.value = provider.id;
        option.textContent = `${provider.label}${provider.configured ? " · Configured" : " · Setup needed"}`;
        this.el("provider-settings-select").append(option);
      }
      this.el("provider-settings-select").value = this.providers.some((item) => item.id === current) ? current : this.providers[0]?.id || "";
      this.selectProvider();
      this.notice = payload.warning || "";
      this.render();
      if (this.opened && !this.locked) this.el("provider-settings-select").focus();
      return true;
    }
    if (type === "provider.selection_error" && payload.operation === "settings") {
      if (this.settingsRequest && payload.request_id === this.settingsRequest) {
        clearTimeout(this.settingsTimer);
        this.settingsRequest = null;
        this.settingsFailed = true;
        this.error = payload.detail || "Unable to load provider settings.";
        this.render();
      }
      return true;
    }
    if (type === "provider.login_waiting") {
      if (this.pending?.operation !== "login" || this.pending.cancelling || this.pending.committing || payload.request_id !== this.pending.id || payload.provider !== "codex") return true;
      this.pending.waiting = true;
      this.clearLoginLink();
      this.notice = "ChatGPT authorization completed. Waiting for the current chat turn and running agents to finish. You can cancel this sign-in.";
      this.render();
      return true;
    }
    if (type === "provider.login_committing") {
      if (this.pending?.operation !== "login" || payload.request_id !== this.pending.id || payload.provider !== "codex") return true;
      this.pending.committing = true;
      this.clearLoginLink();
      this.notice = "Saving Codex sign-in…";
      this.panel.onPendingChange();
      this.render();
      return true;
    }
    if (type === "provider.selection_error" && payload.operation === "login_cancel") {
      if (this.pending?.operation === "login" && (!payload.request_id || payload.request_id === this.pending.id)) {
        this.pending.cancelling = false;
        this.error = payload.detail || "Unable to cancel sign-in. Try again.";
        this.render();
      }
      return true;
    }
    if (type === "provider.login_ready") {
      if (this.pending?.operation !== "login" || this.pending.cancelling || this.pending.waiting || this.pending.committing || payload.request_id !== this.pending.id || payload.provider !== "codex") return true;
      try {
        const url = new URL(payload.url);
        if (url.protocol !== "https:" || url.username || url.password) throw new Error("Invalid sign-in URL");
        this.error = "";
        this.el("provider-login-link").href = url.href;
        this.el("provider-login-link").hidden = false;
        this.notice = "Continue to ChatGPT to finish signing in. This request expires after five minutes.";
      } catch {
        this.error = "Unable to open sign-in. Cancel and try again.";
      }
      this.render();
      return true;
    }
    const operation = { "provider.tested": "test", "provider.configured": this.pending?.operation === "login" ? "login" : "configure", "provider.default_saved": "default" }[type]
      || (type === "provider.selection_error" ? payload.operation : null);
    if (!["test", "configure", "default", "login"].includes(operation)) return false;
    if (!this.pending || payload.request_id !== this.pending.id || operation !== this.pending.operation
      || (type !== "provider.selection_error" && operation !== "default" && payload.provider !== this.pending.provider)) return true;
    clearTimeout(this.operationTimer);
    const { signIn } = this.pending;
    this.pending = null;
    this.clearLoginLink();
    if (type === "provider.selection_error") {
      this.error = payload.detail || "The request failed. Try again.";
    } else {
      if (payload.context_tokens && this.selected?.auth_kind === "endpoint") {
        this.el("provider-context-tokens").value = payload.context_tokens;
      }
      if (operation !== "test") this.clearSecret();
      if (operation === "test") {
        this.notice = `Connection verified${Array.isArray(payload.models) ? ` · ${payload.models.length} models available` : ""}.`
          + (this.selected?.auth_kind === "oauth" ? "" : " Choose Save setup to keep these settings.");
      } else if (operation === "configure" || operation === "login") {
        this.reconfigured.add(payload.provider);
        const provider = this.providers.find((item) => item.id === payload.provider);
        if (provider) {
          provider.configured = true;
          if (provider.auth_kind === "oauth") {
            provider.sign_in = signIn;
            provider.label = provider.sign_in_labels?.[signIn] || provider.label;
            provider.signed_in = [...new Set([...(provider.signed_in || []), signIn])];
            if (payload.persisted && this.defaultSelection?.provider === provider.id) this.defaultSelection.label = provider.label;
          }
          if (provider.auth_kind === "local") {
            provider.base_url = payload.base_url || this.el("provider-base-url").value.trim();
            this.el("provider-base-url").value = provider.base_url;
          }
          if (provider.auth_kind === "endpoint") {
            Object.assign(provider, {
              base_url: payload.base_url, model: payload.selected_model, context_tokens: payload.context_tokens,
              caches_prompt_prefix: this.el("provider-caches-prompt").checked,
              has_key: !!payload.has_key, label: payload.label || provider.label,
            });
            this.el("provider-base-url").value = provider.base_url;
          }
          const option = Array.from(this.el("provider-settings-select").options).find((item) => item.value === provider.id);
          if (option) option.textContent = `${provider.label} · Configured`;
        }
        this.notice = payload.persisted ? "Setup saved for future sessions. Choose a model to use it here."
          : "Setup saved for this session. Choose a model to use it here.";
        if (payload.first_sign_in) this.el("chatgpt-plan-welcome").showModal();
        this.panel.resultText = "Provider setup saved";
        // A catalog still on its way describes the setup this one replaced.
        this.panel.loadCatalog({ supersede: true });
      } else {
        this.defaultSelection = payload.default;
        this.notice = "Default saved for future sessions.";
        this.panel.resultText = this.notice;
      }
      if (payload.warning) this.notice += ` ${payload.warning}`;
    }
    this.panel.onPendingChange();
    this.render();
    return true;
  }

  render() {
    const provider = this.selected;
    const loginPending = this.pending?.operation === "login";
    this.el("provider-login-background").hidden = !loginPending;
    this.text("provider-login-background-status", this.error || this.notice || "Preparing Codex sign-in…");
    this.el("provider-login-resume").disabled = !this.panel.connected;
    this.el("provider-login-background-cancel").disabled = !this.panel.connected || !!this.pending?.cancelling || !!this.pending?.committing;
    this.el("provider-login-background-cancel").hidden = !!this.pending?.committing;
    const locked = this.locked || !!this.pending || !!this.settingsRequest;
    this.el("provider-picker-view").hidden = this.opened;
    this.el("provider-settings-view").hidden = !this.opened;
    this.text("provider-heading", this.opened ? "Manage providers" : "Provider and model");
    this.text("provider-description", this.opened ? "Connect a provider, test access, and choose whether to save its setup for future sessions." : "Choose a model for this session or save it as the default for future sessions.");
    this.el("provider-manage").disabled = this.locked || this.saving;
    this.el("provider-settings-back").disabled = this.saving && this.pending?.operation !== "login";
    this.el("provider-settings-select").disabled = locked || !this.providers.length;
    const endpoint = provider?.auth_kind === "endpoint";
    this.el("provider-key-fields").hidden = !endpoint && provider?.auth_kind !== "api_key";
    this.el("provider-local-fields").hidden = !endpoint && provider?.auth_kind !== "local";
    this.el("provider-endpoint-fields").hidden = !endpoint;
    this.text("provider-base-url-label", endpoint ? "Endpoint URL" : "Ollama URL");
    this.el("provider-base-url").placeholder = endpoint ? "https://api.example.com/v1" : "http://localhost:11434";
    this.text("provider-local-help", endpoint
      ? "The address before /chat/completions, usually ending in /v1. Use https:// unless the server runs on the same computer as Kerkov."
      : "Use the address reachable from the computer running Kerkov.");
    this.el("provider-oauth-guidance").hidden = provider?.auth_kind !== "oauth";
    for (const [signIn, login] of [["browser", "provider-login"], ["plan", "codex-plan-login"]]) {
      const signedIn = !!provider?.signed_in?.includes(signIn);
      const selected = signedIn && provider.sign_in === signIn;
      this.el(login).disabled = locked;
      this.el(login).hidden = loginPending;
      this.el(`codex-${signIn}-use`).disabled = locked;
      this.el(`codex-${signIn}-use`).hidden = loginPending || !signedIn || selected;
      this.text(`codex-${signIn}-state`, selected ? "Signed in · Used for Codex" : signedIn ? "Signed in" : "");
      this.el(`codex-${signIn}-state`).hidden = !signedIn;
    }
    this.el("provider-login-cancel").hidden = this.pending?.operation !== "login" || !!this.pending?.committing;
    this.el("provider-login-cancel").disabled = !!this.pending?.cancelling;
    this.el("provider-persist-row").hidden = !provider || provider.auth_kind === "oauth";
    this.text("provider-key-help", endpoint
      ? (provider.has_key ? "Leave blank to keep this server's key. Another server needs its own key." : "Leave blank if the server needs no key.")
      : provider?.configured ? "Leave blank to keep the existing key. Keys are never displayed." : "Enter the API key for this provider.");
    for (const id of ["provider-api-key", "provider-base-url", "provider-endpoint-model", "provider-context-tokens", "provider-persist"]) this.el(id).disabled = locked;
    this.el("provider-test").disabled = !this.canSubmit();
    this.el("provider-save").disabled = !this.canSubmit() || provider?.auth_kind === "oauth";
    this.el("provider-save").hidden = provider?.auth_kind === "oauth";
    this.text("provider-test", this.pending?.operation === "test" ? "Testing…" : "Test connection");
    this.text("provider-save", this.pending?.operation === "configure" ? "Saving…" : "Save setup");
    this.el("provider-default").disabled = !this.canDefault();
    this.text("provider-default", this.pending?.operation === "default" ? "Saving…" : "Save as default");
    const selection = this.defaultSelection;
    this.text("provider-default-summary", selection?.provider && selection?.model ? `Default: ${selection.label || this.panel.catalogLabel(selection.provider)} / ${selection.model}` : "Save a default model from the model picker.");
    this.text("provider-settings-status", this.settingsRequest ? "Loading provider settings…" : this.pending?.waiting && this.panel.connected ? this.notice : this.panel.blockedReason || this.notice);
    this.text("provider-settings-error", this.error);
    this.el("provider-settings-error").hidden = !this.error;
    this.el("provider-settings-retry").hidden = !this.settingsFailed || !this.error;
    this.el("provider-settings-retry").disabled = locked;
    this.text("provider-default-status", this.pending?.operation === "default" ? "Saving default…" : this.opened ? "" : this.error || this.notice);
  }
}
