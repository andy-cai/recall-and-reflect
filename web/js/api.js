// Fetch client. All endpoints are local (same origin).

async function jfetch(method, url, body) {
  const opts = { method, headers: {} };
  if (body !== undefined) {
    opts.headers['Content-Type'] = 'application/json';
    opts.body = JSON.stringify(body);
  }
  const res = await fetch(url, opts);
  const data = res.status === 204 ? null : await res.json().catch(() => null);
  if (!res.ok) {
    const err = new Error((data && data.error) || `HTTP ${res.status}`);
    err.status = res.status;
    err.data = data;
    throw err;
  }
  return data;
}

// Async generator yielding text chunks from a streaming endpoint.
export async function* streamText(url, body) {
  const res = await fetch(url, {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(body),
  });
  if (!res.ok) {
    const err = new Error('stream failed');
    err.status = res.status;
    throw err;
  }
  const reader = res.body.getReader();
  const dec = new TextDecoder();
  while (true) {
    const { done, value } = await reader.read();
    if (done) break;
    const chunk = dec.decode(value, { stream: true });
    if (chunk) yield chunk;
  }
}

export const EXPORT_JSON_URL = '/api/data/export';
export const EXPORT_CSV_URL = '/api/data/export.csv';

export const api = {
  // dashboards
  today: () => jfetch('GET', '/api/today'),
  stats: () => jfetch('GET', '/api/stats'),

  // settings + llm
  getSettings: () => jfetch('GET', '/api/settings'),
  updateSettings: (b) => jfetch('PUT', '/api/settings', b),
  prompts: () => jfetch('GET', '/api/prompts'),
  cloudLog: () => jfetch('GET', '/api/cloud/log'),
  clearCloudLog: () => jfetch('POST', '/api/cloud/log/clear'),

  // your data: exports are plain downloads (EXPORT_JSON_URL / EXPORT_CSV_URL)
  dataStatus: () => jfetch('GET', '/api/data/status'),
  backupNow: () => jfetch('POST', '/api/data/backup'),
  restoreData: (doc, replace = false) => jfetch('POST', '/api/data/restore' + (replace ? '?replace=1' : ''), doc),
  importChoices: (doc) => jfetch('POST', '/api/data/choices', doc),
  schedulerFit: () => jfetch('GET', '/api/scheduler/fit'),
  runSchedulerFit: () => jfetch('POST', '/api/scheduler/fit'),
  resetSchedulerFit: () => jfetch('POST', '/api/scheduler/fit/reset'),

  // capture
  // `cloud` = { use_cloud, subject, private }: the server refuses the cloud for People/private topics
  captureCards: (transcript, n = 4, cloud = {}) => jfetch('POST', '/api/capture/cards', { transcript, n, ...cloud }),
  captureIdeas: (transcript, cloud = {}) => jfetch('POST', '/api/capture/ideas', { transcript, ...cloud }),
  prettify: (text) => jfetch('POST', '/api/capture/prettify', { text }),
  captureSubject: (transcript) => jfetch('POST', '/api/capture/subject', { transcript }),
  followupStream: (messages, cloud = {}) => streamText('/api/capture/followup', { messages, ...cloud }),

  // subjects
  subjects: () => jfetch('GET', '/api/subjects'),
  suggestSubjects: () => jfetch('POST', '/api/subjects/suggest'),
  assignSubjects: (assignments) => jfetch('POST', '/api/subjects/assign', { assignments }),
  subjectCounts: (name) => jfetch('GET', '/api/subjects/counts?name=' + encodeURIComponent(name || '')),
  deleteSubject: (subject) => jfetch('POST', '/api/subjects/delete', { subject }),
  setSubjectExam: (subject, date) => jfetch('POST', '/api/subjects/exam', { subject, date }),   // date null clears
  leeches: () => jfetch('GET', '/api/cards/leeches'),

  // starter curriculum (seed decks)
  seedStatus: () => jfetch('GET', '/api/seeds/status'),
  importSeeds: () => jfetch('POST', '/api/seeds/import'),
  removeSeeds: () => jfetch('POST', '/api/seeds/remove'),

  // bulk add
  bulkTopics: (payload) => jfetch('POST', '/api/topics/bulk', payload),
  splitTopics: (text) => jfetch('POST', '/api/topics/split', { text }),
  generateMore: (id) => jfetch('POST', `/api/learnings/${id}/generate`),

  // learnings + cards
  listLearnings: (search = '', tag = null) => {
    const p = new URLSearchParams();
    if (search) p.set('search', search);
    if (tag) p.set('tag', tag);
    const qs = p.toString();
    return jfetch('GET', '/api/learnings' + (qs ? `?${qs}` : ''));
  },
  getLearning: (id) => jfetch('GET', `/api/learnings/${id}`),
  createLearning: (b) => jfetch('POST', '/api/learnings', b),
  updateLearning: (id, b) => jfetch('PUT', `/api/learnings/${id}`, b),
  deleteLearning: (id) => jfetch('DELETE', `/api/learnings/${id}`),
  addCard: (id, b) => jfetch('POST', `/api/learnings/${id}/cards`, b),
  updateCard: (id, b) => jfetch('PUT', `/api/cards/${id}`, b),
  deleteCard: (id) => jfetch('DELETE', `/api/cards/${id}`),
  suspendCard: (id, suspended) => jfetch('POST', `/api/cards/${id}/suspend`, { suspended }),
  refineCard: (id, b) => jfetch('POST', `/api/cards/${id}/refine`, b),
  buryCard: (id, days = 1) => jfetch('POST', `/api/cards/${id}/bury`, { days }),
  skipCard: (id) => jfetch('POST', `/api/cards/${id}/skip`),
  setPrivate: (id, isPrivate) => jfetch('POST', `/api/learnings/${id}/private`, { private: isPrivate }),

  // people (living person cards)
  personUpdate: (id, text) => jfetch('POST', `/api/learnings/${id}/person_update`, { text }),
  personAssociation: (id, text) => jfetch('POST', `/api/learnings/${id}/association`, { text }),

  // review
  // knowledge map (outline of areas; status computed from linked topics)
  map: () => jfetch('GET', '/api/map'),
  mapAdd: (b) => jfetch('POST', '/api/map/nodes', b),
  mapUpdate: (id, b) => jfetch('PUT', `/api/map/nodes/${id}`, b),
  mapDelete: (id) => jfetch('DELETE', `/api/map/nodes/${id}`),
  mapMove: (id, parent_id, index = null) => jfetch('POST', `/api/map/nodes/${id}/move`, { parent_id, index }),
  mapShift: (id, op) => jfetch('POST', `/api/map/nodes/${id}/shift`, { op }),
  mapLink: (id, learning_id) => jfetch('POST', `/api/map/nodes/${id}/link`, { learning_id }),
  mapUnlink: (id, learning_id) => jfetch('POST', `/api/map/nodes/${id}/unlink`, { learning_id }),
  mapPath: (id) => jfetch('GET', `/api/map/nodes/${id}/path`),
  mapImport: (text, parent_id = null) => jfetch('POST', '/api/map/import', { text, parent_id }),
  mapSuggest: () => jfetch('POST', '/api/map/suggest'),
  mapPlace: (links) => jfetch('POST', '/api/map/place', { links }),
  mapStarters: () => jfetch('GET', '/api/map/starters'),
  mapForLearning: (id) => jfetch('GET', `/api/map/learning/${id}`),

  queue: ({ tag = null, learning_id = null, subject = null, limit = null, focus = null, mode = null, node = null, easy = false, ahead = false } = {}) => {
    const p = new URLSearchParams();
    if (node) p.set('node', node);
    if (tag) p.set('tag', tag);
    if (learning_id) p.set('learning_id', learning_id);
    if (subject !== null && subject !== undefined) p.set('subject', subject);
    if (limit) p.set('limit', limit);
    if (focus) p.set('focus', '1');
    if (mode) p.set('mode', mode);
    if (easy) p.set('easy', '1');
    if (ahead) p.set('ahead', '1');
    const qs = p.toString();
    return jfetch('GET', '/api/review/queue' + (qs ? `?${qs}` : ''));
  },
  ramp: (days) => jfetch('POST', '/api/review/ramp', { days }),

  // embeddings: related concepts, contrast cards, connections, dupes
  related: (id) => jfetch('GET', `/api/learnings/${id}/related`),
  addContrast: (id, with_id) => jfetch('POST', `/api/learnings/${id}/contrast`, { with_id }),
  captureConnections: (text) => jfetch('POST', '/api/capture/connections', { text }),
  checkDupes: (titles) => jfetch('POST', '/api/topics/check_dupes', { titles }),

  // teach-back
  teachTurnStream: (learning_id, messages) => streamText('/api/teach/turn', { learning_id, messages }),
  teachFinish: (b) => jfetch('POST', '/api/teach/finish', b),

  // focus (priority topics)
  focusInterpret: (text) => jfetch('POST', '/api/focus/interpret', { text }),
  focusApply: (b) => jfetch('POST', '/api/focus/apply', b),
  focusClear: () => jfetch('POST', '/api/focus/clear'),
  setPriority: (id, priority) => jfetch('POST', `/api/learnings/${id}/priority`, { priority }),
  grade: (question_id, recall) => jfetch('POST', '/api/review/grade', { question_id, recall }),
  choices: (question_id) => jfetch('GET', `/api/review/choices?question_id=${question_id}`),
  answer: (b) => jfetch('POST', '/api/review/answer', b),
  undo: (review_id) => jfetch('POST', '/api/review/undo', { review_id }),

  // Ask Recall (local helper): ask reads + proposes; confirm executes one write
  assistantAsk: (message, history = []) => jfetch('POST', '/api/assistant/ask', { message, history }),
  assistantConfirm: (tool, args) => jfetch('POST', '/api/assistant/confirm', { tool, args }),
};
