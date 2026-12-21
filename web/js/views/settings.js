import { el, clear, toast, applyTheme, state, infoTip } from '../store.js';
import { api, EXPORT_JSON_URL, EXPORT_CSV_URL } from '../api.js';
import { refreshBadge } from '../app.js';
import { ambientEnabled, setAmbientEnabled } from '../ambient.js';
import { BENCH_COLS, BENCH_NOTE, MODEL_GUIDE } from '../models-info.js';

export async function render() {
  const [s, promptInfo, logData, seedInfo] = await Promise.all([
    api.getSettings(),
    api.prompts().catch(() => null),
    api.cloudLog().catch(() => null),
    api.seedStatus().catch(() => null),
  ]);
  const view = el('div', { class: 'view' });
  view.append(el('div', { class: 'page-head' }, el('h1', {}, 'Settings')));

  // daily target
  const targetInput = el('input', { class: 'input', type: 'number', min: '1', max: '500', value: String(s.daily_target), style: { maxWidth: '120px' } });

  // new cards per day
  const newPerDayInput = el('input', { class: 'input', type: 'number', min: '1', max: '100', value: String(s.new_per_day ?? 10), style: { maxWidth: '120px' } });

  // desired retention
  const retVal = Math.round((s.desired_retention || 0.9) * 100);
  const retLabel = el('b', {}, retVal + '%');
  const retNote = el('div', { class: 'muted', style: { fontSize: '12.5px' } });
  const retSlider = el('input', { class: 'slider', type: 'range', min: '70', max: '97', value: String(retVal) });
  function retText(v) { return v >= 92 ? 'Thorough: more frequent reviews.' : v <= 82 ? 'Light: fewer reviews, more forgetting.' : 'Balanced (90% is the sweet spot).'; }
  retNote.textContent = retText(retVal);
  retSlider.addEventListener('input', () => { retLabel.textContent = retSlider.value + '%'; retNote.textContent = retText(+retSlider.value); });

  // model
  const models = (s.llm && s.llm.models) || [];
  const modelSel = el('select', { class: 'input', style: { maxWidth: '260px' } },
    ...(models.length ? models : [s.model]).map(m => el('option', { value: m, selected: m === s.model ? '' : null }, m)));

  // fast model — a smaller model for latency-sensitive calls (grading, matching)
  const fastSel = el('select', { class: 'input', style: { maxWidth: '260px' } },
    el('option', { value: '', selected: !s.fast_model ? '' : null }, 'Same as main model'),
    ...models.map(m => el('option', { value: m, selected: m === s.fast_model ? '' : null }, m)));
  const llmStatus = s.llm && s.llm.available
    ? el('span', { class: 'verdict correct' }, '● ' + s.llm.model)
    : el('span', { class: 'verdict wrong' }, '● offline');

  // question style — appended to every generation prompt (cards, ideas, drills, rewrites)
  const styleArea = el('textarea', { class: 'input', rows: '3' });
  styleArea.value = s.gen_style || '';

  // cloud assist (strictly opt-in, per-click)
  const cloud = s.cloud || { enabled: false, models: [], key_present: false };
  let cloudOn = !!cloud.enabled;
  const cloudSw = el('div', { class: 'switch' + (cloudOn ? ' on' : ''), onClick: () => { cloudOn = !cloudOn; cloudSw.classList.toggle('on', cloudOn); } }, el('i'));
  const cloudModelSel = el('select', { class: 'input', style: { maxWidth: '220px' } },
    ...(cloud.models || []).map(m => el('option', { value: m, selected: m === cloud.model ? '' : null }, m)));
  const cloudStatus = cloud.key_present
    ? el('span', { class: 'verdict correct' }, '● key found')
    : el('span', { class: 'verdict wrong' }, '● set GEMINI_API_KEY');

  // theme
  const themeSel = el('select', { class: 'input', style: { maxWidth: '160px' } },
    ...['light', 'dark', 'system'].map(t => el('option', { value: t, selected: t === s.theme ? '' : null }, t[0].toUpperCase() + t.slice(1))));
  themeSel.addEventListener('change', () => { applyTheme(themeSel.value); localStorage.setItem('rr-theme', themeSel.value); });

  // notifications
  let notif = !!s.notifications;
  const sw = el('div', { class: 'switch' + (notif ? ' on' : ''), onClick: () => { notif = !notif; sw.classList.toggle('on', notif); } }, el('i'));

  // living backgrounds
  let amb = ambientEnabled();
  const ambSw = el('div', { class: 'switch' + (amb ? ' on' : ''), onClick: () => { amb = !amb; ambSw.classList.toggle('on', amb); } }, el('i'));

  function field(label, control, hint) {
    return el('div', { class: 'row spread', style: { padding: '14px 0', borderBottom: '1px solid var(--border)' } },
      el('div', {}, el('div', { style: { fontWeight: '560' } }, label), hint ? el('div', { class: 'muted', style: { fontSize: '12.5px', maxWidth: '420px' } }, hint) : null),
      control);
  }

  const saveBtn = el('button', { class: 'btn btn-primary', onClick: save }, 'Save settings');

  view.append(el('div', { class: 'card' },
    field('Daily review target', targetInput, 'A gentle goal for reviews per day.'),
    field('New topics per day', newPerDayInput, 'Caps how many brand-new cards enter review daily, so a big capture spree eases in instead of flooding tomorrow.'),
    el('div', { style: { padding: '14px 0', borderBottom: '1px solid var(--border)' } },
      el('div', { class: 'row spread' }, el('div', { style: { fontWeight: '560' } }, 'Target retention', infoTip('The chance you want of recalling a topic when it comes due. Higher = more frequent reviews. FSRS uses this to time each one; 90% is the sweet spot.')), retLabel),
      el('div', { style: { margin: '8px 0' } }, retSlider), retNote),
    schedulerFitRow(),
    field('AI model (local)', el('div', { class: 'row', style: { gap: '10px' } }, llmStatus, modelSel), 'Runs entirely on your machine via Ollama. Cloud models are blocked.'),
    field('Fast model (grading)', fastSel, 'Optional: a small model (qwen3.5:0.8b or qwen3.5:2b) grades recall and matches focus requests, with reasoning off. Only helps if it fits in VRAM next to the main model; on an 8 GB GPU leave it empty so nothing reloads between calls.'),
    el('div', { style: { padding: '14px 0', borderBottom: '1px solid var(--border)' } },
      el('div', { style: { fontWeight: '560' } }, 'Question style'),
      el('div', { class: 'muted', style: { fontSize: '12.5px', margin: '2px 0 8px' } },
        'Applied to every generated question, answer, rubric and rewrite. Edit to taste.'),
      styleArea),
    el('div', { style: { padding: '14px 0', borderBottom: '1px solid var(--border)' } },
      el('div', { class: 'row spread' },
        el('div', {},
          el('div', { style: { fontWeight: '560' } }, 'Cloud assist (Gemini)'),
          el('div', { class: 'muted', style: { fontSize: '12.5px', maxWidth: '420px' } },
            'Off by default. When on, cards get an “Improve with Gemini” button (that card’s text, per click) and Reflect gets a Private/Gemini switch (that session’s text). People and private topics are refused. Free API key at aistudio.google.com (on the free tier, Google may use what you send to improve its products, and people may review it). Reviews and grading always stay local.')),
        cloudSw),
      el('div', { class: 'row', style: { gap: '10px', marginTop: '10px' } }, cloudStatus, cloudModelSel)),
    field('Theme', themeSel),
    field('Living backgrounds', ambSw, 'Slow ambient scenes behind each view (halo + fireflies while reflecting). Off = flat. Also respects your OS reduced-motion setting.'),
    s.notifications_supported === false
      ? field('Due reminders', null, 'Windows only. Not available on this system.')
      : field('Due reminders', sw, 'A gentle Windows notification when reviews pile up.'),
    el('div', { class: 'row', style: { justifyContent: 'flex-end', paddingTop: '16px' } }, saveBtn)));

  view.append(buildDataCard());

  // ---------- starter curriculum: import / remove without the CLI ----------
  if (seedInfo && seedInfo.available) {
    view.append(section('Starter curriculum',
      'Curated engineering decks: topics with rubrics, sketch tasks and contrast cards.',
      buildSeedPanel(seedInfo), false));
  }

  // ---------- the models: which to pull, and why ----------
  view.append(section('The models', 'Which to pull for your GPU, and why.',
    buildModelGuide(), false));

  // ---------- prompt transparency: exactly what each model is asked ----------
  if (promptInfo && promptInfo.prompts) {
    view.append(section('What the AI is asked', 'Every system prompt, verbatim, with where it runs.',
      buildPromptPanel(promptInfo), false));
  }

  // ---------- sent-to-cloud audit log ----------
  view.append(section('Sent to cloud', 'Every request that ever went to Gemini from this app.',
    buildCloudLog(logData ? logData.entries || [] : null), false));

  view.append(el('div', { class: 'card', style: { marginTop: '16px', background: 'var(--surface-2)' } },
    el('div', { class: 'row', style: { gap: '10px' } },
      el('div', { class: 'muted', style: { fontSize: '13px' } },
        el('b', { style: { color: 'var(--text-soft)' } }, 'Your data stays on this machine. '),
        'Notes and reviews live in a local SQLite file, and routine operation talks only to a local Ollama. The single exception is the opt-in Gemini assist above: explicit per-click or per-session, refused for People and for topics you mark private, with saved People names replaced by [name] in every payload, and every request recorded in the log above.'))));

  async function save() {
    saveBtn.disabled = true; saveBtn.textContent = 'Saving…';
    try {
      await api.updateSettings({
        daily_target: +targetInput.value,
        new_per_day: +newPerDayInput.value,
        desired_retention: +retSlider.value / 100,
        notifications: notif,
        theme: themeSel.value,
        model: modelSel.value,
        fast_model: fastSel.value,
        gen_style: styleArea.value.trim(),
        cloud_enabled: cloudOn,
        cloud_model: cloudModelSel.value || undefined,
      });
      setAmbientEnabled(amb);
      localStorage.setItem('rr-theme', themeSel.value);
      applyTheme(themeSel.value);
      state.settings = await api.getSettings();
      state.llm = state.settings.llm;
      refreshBadge();
      toast('Settings saved');
    } catch (e) {
      toast('Save failed: ' + e.message);
    }
    saveBtn.disabled = false; saveBtn.textContent = 'Save settings';
  }

  return view;
}

// ---------- your data: export, back up, restore (all local) ----------
function buildDataCard() {
  const note = el('div', { class: 'muted', style: { fontSize: '12.5px', maxWidth: '420px' } }, 'Checking backups…');
  function showStatus(st) {
    const when = st && st.last_at
      ? new Date(st.last_at).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' })
      : null;
    note.textContent = !st ? 'Backup status unavailable.'
      : (when ? `Last backup ${when}. ` : 'No backup yet. ')
        + `Copied daily on start; the newest ${st.keep} are kept in ${st.folder}.`;
  }
  api.dataStatus().then(showStatus).catch(() => showStatus(null));

  const backupBtn = el('button', { class: 'btn sm', onClick: async () => {
    backupBtn.disabled = true;
    try { showStatus(await api.backupNow()); toast('Backed up'); }
    catch (e) { toast(e.message); }
    backupBtn.disabled = false;
  } }, 'Back up now');

  const picker = el('input', { type: 'file', accept: '.json,application/json', style: { display: 'none' } });
  picker.addEventListener('change', async () => {
    const file = picker.files[0];
    picker.value = '';
    if (!file) return;
    let doc;
    try { doc = JSON.parse(await file.text()); } catch { toast('That file is not a Recall & Reflect export.'); return; }
    try {
      let res;
      try { res = await api.restoreData(doc); }
      catch (e) {
        if (e.status !== 409) throw e;
        if (!confirm('Your library is not empty. Replace everything with this export? '
          + 'The current database is backed up first.')) return;
        res = await api.restoreData(doc, true);
      }
      toast(`Restored ${res.topics} topic${res.topics !== 1 ? 's' : ''}, ${res.cards} card${res.cards !== 1 ? 's' : ''}`);
      state.settings = await api.getSettings();
      state.llm = state.settings.llm;
      refreshBadge();
      api.dataStatus().then(showStatus).catch(() => {});
    } catch (e) { toast('Restore failed: ' + e.message); }
  });

  // Written multiple-choice options for the Easy session (a file you made or were given).
  const optPicker = el('input', { type: 'file', accept: '.json,application/json', style: { display: 'none' } });
  optPicker.addEventListener('change', async () => {
    const file = optPicker.files[0];
    optPicker.value = '';
    if (!file) return;
    let doc;
    try { doc = JSON.parse(await file.text()); } catch { toast('That file is not an answer-options file.'); return; }
    try {
      const res = await api.importChoices(doc);
      const n = res.skipped.length;
      toast(`Options added to ${res.applied} card${res.applied !== 1 ? 's' : ''}`
        + (n ? `; ${n} skipped (${res.skipped[0].reason}${n > 1 ? ', …' : ''})` : ''));
    } catch (e) { toast('Import failed: ' + e.message); }
  });

  return el('div', { class: 'card row spread', style: { marginTop: '16px' } },
    el('div', {}, el('div', { style: { fontWeight: '560' } }, 'Your data'), note),
    el('div', { class: 'row wrap', style: { gap: '8px', justifyContent: 'flex-end' } },
      el('a', { class: 'btn sm', href: EXPORT_JSON_URL, download: '' }, 'Export JSON'),
      el('a', { class: 'btn sm', href: EXPORT_CSV_URL, download: '' }, 'Export CSV'),
      backupBtn,
      el('button', { class: 'btn sm', onClick: () => picker.click() }, 'Restore…'),
      el('button', { class: 'btn sm', title: 'Multiple-choice options for the Easy session, from a JSON file',
        onClick: () => optPicker.click() }, 'Import answer options…'),
      picker, optPicker));
}

// ---------- collapsible card ----------
function section(title, sub, body, open = false) {
  const chev = el('span', { class: 'muted', style: { fontSize: '12px', flex: 'none' } }, open ? '▾' : '▸');
  const content = el('div', { style: { display: open ? '' : 'none', marginTop: '8px' } }, body);
  const head = el('div', { class: 'row spread subj-head', style: { padding: '2px' }, onClick: () => {
    open = !open;
    content.style.display = open ? '' : 'none';
    chev.textContent = open ? '▾' : '▸';
  } },
    el('div', {},
      el('div', { style: { fontWeight: '560' } }, title),
      sub ? el('div', { class: 'muted', style: { fontSize: '12.5px' } }, sub) : null),
    chev);
  return el('div', { class: 'card', style: { marginTop: '16px' } }, head, content);
}

// ---------- starter curriculum: import / remove the seed decks ----------
function buildSeedPanel(initial) {
  const wrap = el('div', {});
  function render(info) {
    clear(wrap);
    const reviewsNote = info.reviews
      ? ` · ${info.reviews} review${info.reviews !== 1 ? 's' : ''} recorded on them` : '';
    wrap.append(el('div', { class: 'soft', style: { fontSize: '13.5px', margin: '2px 0 10px' } },
      `${info.present} of ${info.available} starter topics are in your library${reviewsNote}.`));
    const row = el('div', { class: 'row', style: { gap: '8px' } });
    if (info.present < info.available) {
      const importBtn = el('button', { class: 'btn', onClick: async () => {
        importBtn.disabled = true; importBtn.textContent = 'Importing…';
        try {
          const r = await api.importSeeds();
          toast(`Imported ${r.created} topic${r.created !== 1 ? 's' : ''}`);
          refreshBadge(); render(await api.seedStatus());
        } catch {
          toast('Import failed');
          importBtn.disabled = false; importBtn.textContent = 'Import';
        }
      } }, info.present ? 'Import the rest' : 'Import');
      row.append(importBtn);
    }
    if (info.present > 0) {
      row.append(el('button', { class: 'btn btn-danger', onClick: async () => {
        const lose = info.reviews
          ? ` and ${info.reviews} recorded review${info.reviews !== 1 ? 's' : ''}` : '';
        if (!confirm(`Remove ${info.present} starter topic${info.present !== 1 ? 's' : ''}${lose}? `
          + 'Topics you have renamed are kept.')) return;
        try {
          const r = await api.removeSeeds();
          toast(`Removed ${r.removed} topic${r.removed !== 1 ? 's' : ''}`);
          refreshBadge(); render(await api.seedStatus());
        } catch { toast('Remove failed'); }
      } }, 'Remove all…'));
    }
    wrap.append(row,
      el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '10px', lineHeight: '1.5' } },
        'Matched by title, exactly like the CLI (tools/seed_curriculum.py): your own topics are never touched, '
        + 'starter topics you renamed are kept, and removal also deletes their cards and review history.'));
  }
  render(initial);
  return wrap;
}

// ---------- model guide: prose + published-benchmark bars ----------
function buildModelGuide() {
  const byId = Object.fromEntries(MODEL_GUIDE.map(m => [m.id, m]));

  function bars(m) {
    const rows = [];
    for (const col of BENCH_COLS) {
      let inner = null, val = '';
      if (m.bench && m.bench[col.key] != null) {
        inner = el('i', { style: { width: m.bench[col.key] + '%' } });
        val = m.bench[col.key].toFixed(1);
      } else if (m.range) {
        const lo = byId[m.range.lo]?.bench?.[col.key];
        const hi = byId[m.range.hi]?.bench?.[col.key];
        if (lo != null && hi != null) {
          inner = el('i', { class: 'range', style: { left: lo + '%', width: Math.max(2, hi - lo) + '%' } });
          val = '~';
        }
      }
      if (inner) {
        rows.push(el('div', { class: 'bench-row' },
          el('span', { class: 'lbl', title: col.hint }, col.label),
          el('div', { class: 'bench-bar' }, inner),
          el('span', { class: 'val' }, val)));
      }
    }
    return rows;
  }

  const wrap = el('div', {});
  let lastGroup = null;
  for (const m of MODEL_GUIDE) {
    if (m.group !== lastGroup) {
      lastGroup = m.group;
      wrap.append(el('div', { class: 'eyebrow', style: { margin: '16px 0 2px' } }, m.group));
    }
    wrap.append(el('div', { class: 'model-row' },
      el('div', { class: 'row', style: { gap: '10px', marginBottom: '4px' } },
        el('span', { class: 'name' }, m.id),
        m.badge ? el('span', { class: 'badge-soft' }, m.badge) : null),
      el('div', { class: 'soft', style: { fontSize: '13px', lineHeight: '1.5' } }, m.why),
      bars(m),
      (m.src || m.note) ? el('div', { class: 'muted', style: { fontSize: '11.5px', marginTop: '6px' } }, m.src || m.note) : null));
  }
  if (MODEL_GUIDE.some(m => m.bench)) {
    wrap.append(el('div', { class: 'muted', style: { fontSize: '12px', marginTop: '14px', lineHeight: '1.5' } }, BENCH_NOTE));
  }
  return wrap;
}

// ---------- prompt transparency ----------
function buildPromptPanel(info) {
  const wrap = el('div', {});
  wrap.append(el('div', { class: 'muted', style: { fontSize: '12.5px', margin: '2px 0 8px', lineHeight: '1.5' } },
    'Verbatim: this is exactly what each model receives, plus your Question style where marked. ',
    'Grading and everything marked "fast" never leaves Ollama.'));
  for (const p of info.prompts) {
    const chips = [
      el('span', { class: 'chip-tag ' + p.runs },
        p.runs === 'fast' ? `fast · ${info.fast_model}` : `main · ${info.main_model}`),
      p.cloud ? el('span', { class: 'chip-tag cloud', title: 'Routes to Gemini when you explicitly choose cloud assist' },
        `+ ${info.cloud_model}`) : null,
      p.styled ? el('span', { class: 'chip-tag', title: 'Your Question style from above is appended' }, 'styled') : null,
      p.reasoning === 'off' ? el('span', { class: 'chip-tag', title: 'Model reasoning is switched off for speed on this call' }, 'no thinking') : null,
    ];
    wrap.append(el('details', { class: 'prompt-row' },
      el('summary', {},
        el('span', { class: 'chev' }, '▸'),
        el('span', { class: 'pname' }, p.name),
        el('span', { class: 'pwhat' }, p.what),
        ...chips),
      el('pre', { class: 'prompt-pre' }, p.system)));
  }
  return wrap;
}

// ---------- sent-to-cloud log ----------
function buildCloudLog(entries) {
  const wrap = el('div', {});
  if (entries === null) {
    wrap.append(el('div', { class: 'muted', style: { fontSize: '13px' } }, 'Could not load the log.'));
    return wrap;
  }
  function renderEntries(list) {
    clear(wrap);
    if (!list.length) {
      wrap.append(el('div', { class: 'muted', style: { fontSize: '13px', padding: '6px 2px' } },
        'No cloud requests on record. Anything that leaves this machine from now on is listed here.'));
      return;
    }
    for (const e of list) {
      const when = new Date(e.ts).toLocaleString([], { month: 'short', day: 'numeric', hour: '2-digit', minute: '2-digit' });
      wrap.append(el('div', { class: 'cloud-log-row' },
        el('span', { class: 'when' }, when),
        el('span', { class: 'what' }, e.action,
          e.redacted ? el('span', { class: 'muted' }, ` · ${e.redacted} name${e.redacted !== 1 ? 's' : ''} redacted`) : null),
        el('span', { class: 'meta' }, `${e.model} · ${e.chars} chars`),
        e.ok ? null : el('span', { class: 'err', title: e.detail || '' }, 'failed')));
    }
    wrap.append(el('div', { class: 'row', style: { justifyContent: 'flex-end', marginTop: '10px' } },
      el('button', { class: 'btn-ghost', style: { fontSize: '12.5px' }, onClick: async () => {
        await api.clearCloudLog();
        toast('Log cleared');
        renderEntries([]);
      } }, 'Clear log')));
  }
  renderEntries(entries);
  return wrap;
}

// ---------- scheduler fit: FSRS parameters trained on your own reviews ----------
function schedulerFitRow() {
  const note = el('span', {}, '…');
  const fitBtn = el('button', { class: 'btn sm', disabled: '', onClick: run }, 'Fit to my reviews');
  const resetBtn = el('button', { class: 'btn btn-ghost sm', style: { display: 'none' }, onClick: reset }, 'Reset to defaults');
  const row = el('div', { class: 'row spread', style: { padding: '14px 0', borderBottom: '1px solid var(--border)' } },
    el('div', {},
      el('div', { style: { fontWeight: '560' } }, 'Scheduler fit', infoTip('Trains the scheduler’s memory model on your own review history. The result is kept only if it predicts your most recent reviews better than the standard parameters. Due dates you already have don’t move; it applies from each card’s next review.')),
      el('div', { class: 'muted', style: { fontSize: '12.5px', maxWidth: '420px' } }, note)),
    el('div', { class: 'row', style: { gap: '8px' } }, resetBtn, fitBtn));

  const day = (iso) => iso ? new Date(iso).toLocaleDateString(undefined, { day: 'numeric', month: 'short' }) : '';
  const vs = (o) => (o && o.logloss_fitted != null && o.logloss_default != null)
    ? ` (log loss ${o.logloss_fitted.toFixed(3)} vs ${o.logloss_default.toFixed(3)})` : '';

  function show(st) {
    if (!st) { note.textContent = 'Status unavailable.'; return; }
    const last = st.last_attempt;
    let text;
    if (st.running) text = 'Fitting… this can take a few minutes.';
    else if (st.error && st.error !== 'not_installed') text = 'Fit failed: ' + st.error;
    else if (st.source === 'fitted') text = `Fitted to ${st.fit.reviews} reviews on ${day(st.fit.fitted_at)}; predicts your recall better than the defaults${vs(st.fit)}.`;
    else if (!st.available) text = `Using defaults. Optimiser not installed: ${st.install_hint}, then restart.`;
    else if (!st.enough) text = `Using defaults. Needs ${st.min_reviews} repeat reviews (${st.reviews} so far).`;
    else if (last && last.outcome === 'not_better') text = `Using defaults: the fit on ${day(last.at)} did not predict your reviews better${vs(last)}.`;
    else text = `Using defaults. ${st.reviews} reviews ready to fit.`;
    if (st.source === 'fitted' && !st.running && last && last.outcome === 'not_better' && last.at > st.fit.fitted_at) {
      text += ` A newer fit on ${day(last.at)} was not better, so this one stays.`;
    }
    note.textContent = text;
    fitBtn.disabled = st.running || !st.available || !st.enough;
    resetBtn.style.display = st.source === 'fitted' && !st.running ? '' : 'none';
    if (st.running) setTimeout(poll, 2000);
  }
  async function poll() {
    if (!row.isConnected) return;
    show(await api.schedulerFit().catch(() => null));
  }
  async function run() {
    fitBtn.disabled = true;
    try { show(await api.runSchedulerFit()); }
    catch (e) { toast((e.data && e.data.message) || 'Could not start: ' + e.message); poll(); }
  }
  async function reset() {
    try { show(await api.resetSchedulerFit()); toast('Back to default parameters'); }
    catch (e) { toast((e.data && e.data.message) || 'Reset failed: ' + e.message); }
  }
  api.schedulerFit().then(show).catch(() => show(null));
  return row;
}
