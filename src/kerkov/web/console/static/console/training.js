/* Ratings and corrections are operator actions, never chat submissions. */
class TrainingReview {
  constructor(panel) {
    this.panel = panel;
    this.dialog = document.querySelector('#training-dialog');
    this.openButton = document.querySelector('#training-review');
    this.form = document.querySelector('#training-correction');
    this.answer = document.querySelector('#training-answer');
    this.status = document.querySelector('#training-status');
    this.examples = document.querySelector('#training-examples');
    this.previous = document.querySelector('#training-prev');
    this.next = document.querySelector('#training-next');
    this.pageLabel = document.querySelector('#training-page');
    this.exportButton = document.querySelector('#training-export');
    this.openButton.onclick = () => this.review();
    this.previous.onclick = () => this.review(this.page - 1);
    this.next.onclick = () => this.review(this.page + 1);
    this.exportButton.onclick = () => this.request('export');
    this.dialog.querySelector('.provider-close').onclick = () => this.dialog.close();
    this.dialog.onclose = () => this.clear();
    this.form.onsubmit = (event) => {
      event.preventDefault();
      if (this.answer.value.trim()) this.request('correct', this.answer.value, this.turnId);
    };
    this.disabled = true;
    this.clear();
  }

  clear() {
    this.answer.value = '';
    this.examples.replaceChildren();
    this.status.textContent = '';
    this.turnId = null;
    this.page = 1;
    this.approvedCount = 0;
  }

  reset() {
    this.pending = null;
    this.dialog.close();
    this.clear();
  }

  sync(disabled = this.disabled) {
    this.disabled = disabled;
    const blocked = disabled || Boolean(this.pending);
    this.openButton.disabled = blocked || !this.panel.activeId;
    document.querySelectorAll('.turn-feedback button, #training-dialog button:not(.provider-close)')
      .forEach((button) => { button.disabled = blocked; });
    this.exportButton.disabled = blocked || !this.approvedCount;
    this.answer.disabled = blocked;
  }

  attach(article, turnId) {
    if (typeof turnId !== 'string' || !/^[a-f0-9]{32}$/.test(turnId) || article.querySelector('.turn-feedback')) return;
    const row = document.createElement('div');
    row.className = 'turn-feedback';
    const notice = document.createElement('span');
    notice.setAttribute('role', 'status');
    const add = (label, content, handler) => {
      const button = document.createElement('button');
      button.type = 'button';
      button.title = label;
      button.setAttribute('aria-label', label);
      button.append(content);
      button.onclick = handler;
      button.disabled = this.disabled || Boolean(this.pending);
      row.append(button);
    };
    const svg = 'http://www.w3.org/2000/svg';
    const up = document.createElementNS(svg, 'svg');
    up.classList.add('icon');
    up.setAttribute('aria-hidden', 'true');
    const use = document.createElementNS(svg, 'use');
    use.setAttribute('href', '#icon-thumb');
    up.append(use);
    const down = up.cloneNode(true);
    down.classList.add('thumb-down');
    add('Mark answer helpful', up, () => this.request('good', '', turnId, notice));
    add('Mark answer incorrect', down, () => this.request('bad', '', turnId, notice));
    add('Write correction', 'Write correction', () => {
      this.open(turnId);
      this.answer.focus();
    });
    add('Clear feedback for this answer', 'Clear rating', () => this.request('skip', '', turnId, notice));
    add('Review training examples', 'Review examples', () => this.review());
    row.append(notice);
    article.append(row);
  }

  open(turnId = null) {
    this.clear();
    this.turnId = turnId;
    this.form.hidden = !turnId;
    this.dialog.querySelector('footer').hidden = true;
    this.dialog.querySelector('h2').textContent = turnId ? 'Correct this answer' : 'Local training examples';
    document.querySelector('#training-description').textContent = turnId
      ? 'Only the question and your replacement answer go to local review. Leave out private information.'
      : 'Review the active conversation. Export saves all approved examples on this computer. Nothing is uploaded.';
    if (!this.dialog.open) this.dialog.showModal();
  }

  review(page = 1, actionMessage = '') {
    this.open();
    this.request('review', String(page), '', this.status, actionMessage);
  }

  request(action, value = '', turnId = '', notice = this.status, actionMessage = '') {
    if (this.disabled || this.pending) return;
    // An automatic refresh can follow a change that removed the existing export.
    const showNotice = (text) => {
      notice.textContent = [actionMessage, text].filter(Boolean).join(' ');
    };
    const id = this.panel.request('training', { action, value, turn_id: turnId });
    if (!id) {
      showNotice('Disconnected. Reload to reconnect.');
      return;
    }
    showNotice('Working…');
    this.pending = { id, action, notice, showNotice, context: this.panel.contextId };
    this.sync();
  }

  receive(payload) {
    if (!this.pending || this.pending.id !== payload.request_id) return;
    const { action, notice, showNotice, context } = this.pending;
    this.pending = null;
    this.sync();
    if (context !== this.panel.contextId || (payload.context_id && context !== payload.context_id)) return;
    if (notice === this.status && !this.dialog.open) return;
    if (!payload.detail && ['correct', 'approve', 'revoke'].includes(action)) {
      const page = action === 'correct' ? payload.page : action === 'revoke' ? 1 : this.page;
      this.review(page, payload.message);
      return;
    }
    showNotice(payload.detail || payload.message);
    if (!payload.detail && action === 'review') this.render(payload);
  }

  render({ previews, page, pages, approved_count }) {
    this.page = page;
    this.approvedCount = approved_count;
    this.examples.replaceChildren();
    for (const item of previews) {
      const example = document.createElement('section');
      const heading = document.createElement('h3');
      heading.textContent = item.approved ? 'Approved' : 'Pending review';
      example.append(heading);
      for (const [label, text] of [['Question', item.prompt], [item.corrected ? 'Correction' : 'Answer', item.answer]]) {
        const name = document.createElement('strong');
        name.textContent = label;
        const body = document.createElement('p');
        body.textContent = text;
        example.append(name, body);
      }
      const button = document.createElement('button');
      button.className = 'inventory-button';
      button.type = 'button';
      button.textContent = item.approved ? 'Revoke approval' : 'Approve for export';
      button.onclick = () => this.request(item.approved ? 'revoke' : 'approve', item.code);
      example.append(button);
      if (!item.approved) {
        const discard = document.createElement('button');
        discard.className = 'inventory-button';
        discard.type = 'button';
        discard.textContent = 'Discard';
        discard.onclick = () => this.request('revoke', item.code);
        example.append(discard);
      }
      this.examples.append(example);
    }
    this.pageLabel.textContent = pages > 1 ? `Page ${page} of ${pages}` : '';
    this.previous.hidden = page === 1;
    this.next.hidden = page >= pages;
    this.dialog.querySelector('footer').hidden = !previews.length;
    this.sync();
  }
}
