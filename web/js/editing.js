// Small editing helpers shared by the Library card editors and the in-review
// edit panel: auto-growing textareas and cloze ({{c1::…}}) authoring.
import { el } from './store.js';

// A textarea that grows with its content (and keeps newlines, unlike <input>).
export function growArea(value = '', props = {}) {
  const ta = el('textarea', { class: 'input', rows: '1', ...props,
    style: { minHeight: '0', resize: 'none', overflow: 'hidden', ...(props.style || {}) } });
  ta.value = value || '';
  const fit = () => { ta.style.height = 'auto'; ta.style.height = (ta.scrollHeight + 2) + 'px'; };
  ta.addEventListener('input', fit);
  ta._fit = fit;
  // scrollHeight is 0 until the node is laid out
  requestAnimationFrame(() => requestAnimationFrame(fit));
  return ta;
}

// The cN numbers used in a cloze source, ascending.
export function clozeNumbers(text) {
  const seen = new Set();
  for (const m of String(text || '').matchAll(/\{\{c(\d+)::/g)) seen.add(Number(m[1]));
  return [...seen].sort((a, b) => a - b);
}

// Wrap the selection as a deletion. Default: the next free number (its own
// card). same = reuse the highest number (blanked together on one card).
export function wrapCloze(ta, { same = false } = {}) {
  const { selectionStart: s, selectionEnd: e, value } = ta;
  const nums = clozeNumbers(value);
  const top = nums.length ? nums[nums.length - 1] : 0;
  const n = same ? Math.max(1, top) : top + 1;
  const open = `{{c${n}::`;
  ta.value = value.slice(0, s) + open + value.slice(s, e) + '}}' + value.slice(e);
  ta.focus();
  // nothing selected: leave the caret inside the new, empty deletion
  ta.setSelectionRange(s + open.length, e + open.length);
  ta.dispatchEvent(new Event('input', { bubbles: true }));
}

// Source textarea + the wrap control. Ctrl+Shift+C wraps (add Alt to reuse the number).
export function clozeField(value = '') {
  const area = growArea(value, { placeholder: 'Yield strength rises as grain size {{c1::falls}}.' });
  area.addEventListener('keydown', (ev) => {
    if ((ev.ctrlKey || ev.metaKey) && ev.shiftKey && ev.code === 'KeyC') {
      ev.preventDefault();
      wrapCloze(area, { same: ev.altKey });
    }
  });
  const wrapBtn = el('button', { class: 'btn-ghost card-act', type: 'button',
    title: 'Hide the selected text (Ctrl+Shift+C). Each number is its own card; Alt-click reuses the last number.',
    onMousedown: (ev) => ev.preventDefault(),          // keep the selection
    onClick: (ev) => wrapCloze(area, { same: ev.altKey }) }, '[…] Hide selection');
  const node = el('div', { class: 'field' },
    el('div', { class: 'row spread' }, el('label', { class: 'lbl' }, 'Text'), wrapBtn),
    area);
  return { node, area, read: () => area.value.trim() };
}
