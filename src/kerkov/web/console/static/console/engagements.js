/* Saved conversations share the console's authenticated WebSocket. */
class EngagementPanel {
  constructor({ send, requestId, onPendingChange, canLeave, onResumed, onHistory, onStarted = () => {} }) {
    Object.assign(this, { send, requestId, onPendingChange, canLeave, onResumed, onHistory, onStarted });
    this.root = document.querySelector('#engagement-panel');
    this.list = document.querySelector('#engagement-list');
    this.search = document.querySelector('#engagement-search');
    this.status = document.querySelector('#engagement-status');
    // The resume control is rendered inline into the selected row, so it does
    // not exist until a row is selected.
    this.resumeButton = null;
    this.newButton = document.querySelector('#engagement-new');
    this.moreButton = document.querySelector('#engagement-more');
    this.refreshButton = document.querySelector('#engagement-refresh');
    this.training = new TrainingReview(this);
    this.rows = [];
    this.selected = null;
    this.activeId = null;
    this.contextId = null;
    this.nextOffset = null;
    this.connected = false;
    this.blocked = false;
    this.switching = false;
    this.pending = new Map();
    this.listRequest = null;
    this.replay = null;
    this.search.addEventListener('input', () => {
      clearTimeout(this.searchTimer);
      // Invalidate the previous result immediately, before the debounce expires.
      this.listRequest = null;
      this.replay = null;
      this.selected = null;
      this.rows = [];
      this.nextOffset = null;
      this.render();
      this.searchTimer = setTimeout(() => this.refresh(), 200);
    });
    this.refreshButton.addEventListener('click', () => this.refresh());
    this.moreButton.addEventListener('click', () => {
      if (!this.pending.has(this.listRequest)) this.refresh(this.nextOffset);
    });
    this.newButton.addEventListener('click', () => this.navigate('new'));
  }

  request(operation, payload = {}) {
    const id = this.requestId();
    const timer = setTimeout(() => {
      this.pending.delete(id);
      if (operation === 'training') {
        this.training.receive({ request_id: id, detail: 'Request timed out. Review again before retrying.' });
        return;
      }
      if (operation === 'list' && id !== this.listRequest) return;
      if (operation === 'list') this.updateControls();
      if (operation === 'history' && id !== this.historyRequest) return;
      this.showStatus(operation, operation === 'resume' || operation === 'new'
        ? 'Opening is taking longer than expected. Wait for completion or reload to reconnect.'
        : 'No response. Refresh to try again.');
      // Do not unlock a mutation whose outcome is unknown. A late completion
      // remains correlated by mutationId and can still complete the switch.
      if (operation === 'history') this.onHistory(null);
    }, 20000);
    this.pending.set(id, { operation, timer, offset: payload.offset });
    if (!this.send({ type: `engagement.${operation}`, request_id: id, context_id: this.contextId, ...payload })) {
      clearTimeout(timer);
      this.pending.delete(id);
      this.status.textContent = 'Disconnected. Reload to reconnect.';
      return null;
    }
    return id;
  }

  showStatus(operation, message) {
    this.status.textContent = operation === 'list' && this.listNotice
      ? `${this.listNotice} ${message}` : message;
  }

  refresh(offset = 0, replay = null, notice = '') {
    if (!this.connected || this.switching || offset === null) return;
    clearTimeout(this.searchTimer);
    this.searchTimer = null;
    this.listNotice = notice;
    this.status.textContent = notice || 'Loading saved engagements…';
    this.replay = replay;
    this.listRequest = this.request('list', { query: this.search.value, offset });
    this.updateControls();
  }

  navigate(operation) {
    if (!this.connected || this.blocked || this.switching || !this.contextId) return;
    if (operation === 'resume' && (!this.selected || this.selected.id === this.activeId || this.selected.in_use)) return;
    const reason = this.canLeave();
    if (reason) {
      this.status.textContent = reason;
      return;
    }
    // A successful switch always reloads page one. On rejection, retry only
    // the interrupted search or page and ignore its pre-switch response.
    this.interruptedOffset = this.searchTimer ? 0 : this.pending.get(this.listRequest)?.offset;
    clearTimeout(this.searchTimer);
    this.searchTimer = null;
    this.listRequest = null;
    this.switching = true;
    this.onPendingChange();
    this.updateControls();
    this.status.textContent = operation === 'new' ? 'Starting a new engagement…' : 'Opening saved engagement…';
    this.mutationId = this.request(operation, operation === 'resume' ? { engagement_id: this.selected.id } : {});
    if (!this.mutationId) this.finishSwitch();
  }

  get canLoadEarlier() {
    return this.connected && !this.switching && !this.blocked && !this.pending.has(this.historyRequest);
  }

  loadEarlier(before) {
    if (!this.canLoadEarlier) return false;
    this.historyRequest = this.request('history', { before });
    return Boolean(this.historyRequest);
  }

  finishSwitch() {
    this.switching = false;
    this.mutationId = null;
    this.onPendingChange();
    this.updateControls();
  }

  setState({ connected, blocked }) {
    if (this.connected && !connected) {
      this.training.reset();
      for (const { timer } of this.pending.values()) clearTimeout(timer);
      this.pending.clear();
      this.listRequest = null;
      this.replay = null;
      this.mutationId = null;
      this.historyRequest = null;
      this.switching = false;
      this.status.textContent = 'Disconnected. Saved sessions remain on this computer.';
      this.onHistory(null);
    }
    this.connected = connected;
    this.blocked = blocked;
    this.updateControls();
  }

  updateSwitchButton(button, unavailable) {
    // Keep keyboard focus for a retry. navigate() rejects requests during a switch.
    button.disabled = unavailable || (this.switching && document.activeElement !== button);
    button.setAttribute('aria-disabled', String(button.disabled || this.switching));
  }

  updateControls() {
    const unavailable = !this.connected || this.blocked || !this.contextId;
    this.updateSwitchButton(this.newButton, unavailable);
    this.training.sync(unavailable || this.switching);
    if (this.resumeButton) {
      this.updateSwitchButton(this.resumeButton,
        unavailable || !this.selected || this.selected.id === this.activeId || this.selected.in_use);
    }
    this.refreshButton.disabled = !this.connected || this.switching;
    this.search.disabled = !this.connected || this.switching;
    this.moreButton.disabled = !this.connected || this.switching;
    // A native disabled button loses keyboard focus while the next page loads.
    this.moreButton.setAttribute('aria-disabled', String(this.moreButton.disabled || this.pending.has(this.listRequest)));
    this.root.setAttribute('aria-busy', String(this.switching));
  }

  contextChanged() {
    this.training.reset();
    this.contextId = null;
    this.activeId = null;
    this.selected = null;
    this.listRequest = null;
    this.historyRequest = null;
    this.render();
    if (!this.switching) this.refresh();
  }

  handleEvent(type, payload) {
    const pending = this.pending.get(payload.request_id);
    if (pending) {
      clearTimeout(pending.timer);
      this.pending.delete(payload.request_id);
    }
    if (pending?.operation === 'training') {
      this.training.receive(payload);
      return;
    }
    if (type === 'engagement.list') {
      if (payload.request_id !== this.listRequest || this.switching || payload.query !== this.search.value) return;
      const previous = this.replay?.rows ?? this.rows;
      if (payload.offset) {
        const seen = new Set(previous.map(row => row.id));
        if (payload.previous_id !== previous.at(-1)?.id ||
            payload.engagements.some(row => seen.has(row.id))) {
          // Replay the requested pages once. If the list moves again, stop at page one.
          this.refresh(0, this.replay ? null : { through: payload.offset, rows: [] }, this.listNotice);
          return;
        }
      }
      // Keep the current rows and selection visible until the whole replay arrives.
      const rows = payload.offset ? [...previous, ...payload.engagements] : payload.engagements;
      if (this.replay && payload.next_offset !== null && payload.next_offset <= this.replay.through) {
        this.refresh(payload.next_offset, { through: this.replay.through, rows }, this.listNotice);
        return;
      }
      this.replay = null;
      const focusNext = document.activeElement === this.moreButton && payload.next_offset === null;
      const firstNew = this.rows.length;
      this.contextId = payload.context_id;
      this.activeId = payload.active_id;
      this.nextOffset = payload.next_offset;
      this.rows = rows;
      this.selected = this.rows.find((row) => row.id === this.selected?.id) || null;
      const summary = this.rows.length ? `${this.rows.length} saved engagement${this.rows.length === 1 ? '' : 's'}`
        : this.search.value.trim() ? 'No matching engagements.' : 'No saved engagements yet. Start a conversation to create one.';
      this.showStatus('list', summary);
      this.render();
      if (focusNext) {
        const items = this.list.querySelectorAll('.engagement-item');
        (items[firstNew] || items[items.length - 1] || this.refreshButton).focus();
      }
    } else if (type === 'engagement.resumed' || type === 'engagement.started') {
      if (payload.request_id !== this.mutationId) return;
      this.contextId = payload.context_id;
      this.activeId = payload.engagement_id;
      this.historyRequest = null;
      if (type === 'engagement.resumed') this.onResumed(payload);
      this.finishSwitch();
      if (type === 'engagement.started') this.onStarted(payload);
      this.refresh();
    } else if (type === 'engagement.history') {
      if (payload.request_id !== this.historyRequest || payload.context_id !== this.contextId) return;
      this.historyRequest = null;
      this.onHistory(payload);
    } else if (type === 'engagement.error') {
      if (!pending && payload.request_id !== this.mutationId) return;
      if (payload.operation === 'list' && payload.request_id !== this.listRequest) return;
      if (payload.operation === 'list') this.updateControls();
      if (payload.operation === 'history' && payload.request_id !== this.historyRequest) return;
      this.showStatus(payload.operation, payload.detail);
      if (payload.request_id === this.mutationId) {
        this.finishSwitch();
        if (this.interruptedOffset !== undefined) {
          this.refresh(this.interruptedOffset, this.replay, payload.detail);
        }
      }
      if (payload.request_id === this.historyRequest) {
        this.historyRequest = null;
        this.onHistory(null);
      }
    }
  }

  buildSelection(row) {
    const detail = document.createElement('div');
    detail.id = 'engagement-selection';
    const meta = document.createElement('p');
    meta.id = 'engagement-selected-meta';
    meta.textContent = `${row.mode} · ${row.approval_mode} approvals · saved model: ${row.model}`;
    const hint = document.createElement('p');
    hint.className = 'engagement-hint';
    hint.textContent = 'Restores this session’s mode and approval setting. Your selected model stays active.';
    detail.append(meta, hint);
    return detail;
  }

  buildResume(row) {
    const resume = document.createElement('button');
    resume.id = 'engagement-resume';
    resume.className = 'engagement-resume';
    resume.type = 'button';
    // The row has little width to spare, so the visible label is abbreviated
    // and the accessible name carries the full phrasing.
    const [label, description] = row.id === this.activeId ? ['Current', 'Current engagement']
      : row.in_use ? ['In use', 'Open in another tab'] : ['Resume', 'Resume engagement'];
    resume.textContent = label;
    resume.setAttribute('aria-label', description);
    resume.title = description;
    resume.addEventListener('click', () => this.navigate('resume'));
    this.resumeButton = resume;
    return resume;
  }

  render() {
    const focused = document.activeElement;
    const restoreFocus = this.list.contains(focused);
    const focusedId = focused?.dataset.engagementId;
    const resumeWasFocused = focused === this.resumeButton;
    let focusedRow = null;
    this.resumeButton = null;
    this.list.replaceChildren();
    for (const row of this.rows) {
      const item = document.createElement('li');
      item.className = 'engagement-entry';
      const rowElement = document.createElement('div');
      rowElement.className = 'engagement-row';
      const button = document.createElement('button');
      button.type = 'button';
      button.className = 'engagement-item';
      button.dataset.engagementId = row.id;
      button.setAttribute('aria-pressed', String(row.id === this.selected?.id));
      if (row.id === this.activeId) button.setAttribute('aria-current', 'true');
      const title = document.createElement('span');
      title.className = 'engagement-title';
      title.textContent = row.summary || row.id;
      const meta = document.createElement('span');
      meta.className = 'engagement-meta';
      const date = new Date(row.updated_at);
      const dateText = Number.isNaN(date.getTime()) ? 'Unknown date' : date.toLocaleString([], { month: 'short', day: 'numeric', hour: 'numeric', minute: '2-digit' });
      meta.textContent = `${row.id === this.activeId ? 'Current · ' : ''}${row.mode} · ${dateText}`;
      button.title = `${row.id} · ${row.message_count} ${row.message_count === 1 ? 'message' : 'messages'}`;
      button.append(title, meta);
      button.addEventListener('click', () => { this.selected = row; this.render(); });
      rowElement.append(button);
      if (row.id === this.activeId) item.classList.add('is-current');
      const isSelected = row.id === this.selected?.id;
      if (isSelected) {
        // The card is the whole entry so the expanded detail reads as part of
        // the selected row rather than as the next one in the list.
        item.classList.add('is-selected');
        rowElement.append(this.buildResume(row));
      }
      item.append(rowElement);
      if (isSelected) item.append(this.buildSelection(row));
      this.list.append(item);
      if (row.id === focusedId || (resumeWasFocused && isSelected)) focusedRow = button;
    }
    this.moreButton.hidden = this.nextOffset === null;
    this.updateControls();
    if (!restoreFocus) return;
    if (resumeWasFocused && this.resumeButton && !this.resumeButton.disabled) {
      this.resumeButton.focus({ preventScroll: true });
    } else if (focusedRow) {
      focusedRow.focus({ preventScroll: true });
    } else if (!this.moreButton.hidden) {
      this.moreButton.focus();
    } else {
      (this.list.querySelector('.engagement-item') || this.refreshButton).focus();
    }
  }
}
