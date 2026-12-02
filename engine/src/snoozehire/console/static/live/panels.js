// The side panel: a job card (status, steps, why it waits, and the actions Needs
// attention offers), Claude's card (what it is doing, AI turns, next runs, Run now and
// the kill switch), the mailbox (today's mail by category) and the jobs list.
//
// Every action posts to the console's existing routes with the page's CSRF token, like
// their own forms; the server checks everything again. Text from postings and pages is
// only ever set with textContent.

import { $, AMBIENT, KIND_STYLE, PARK_TEXT, QUEST, app, hooks, stepFor, timeOf } from './core.js';
import { hero } from './hero.js';
import { toast } from './hud.js';
import { flyTo } from './interact.js';

const MAIL_NAMES = {
  interview: 'Interview invites',
  offer: 'Offers',
  assessment: 'Assessments',
  rejection: 'Rejections',
  acknowledgement: 'Applications received',
  application_viewed: 'Applications viewed',
  action_needed: 'Things to do',
  recruiter_message: 'Recruiter messages',
  positive_reply: 'Positive replies',
  otp: 'Verification codes',
  job_alert: 'Job alerts',
  other: 'Other mail',
};

let current = null; // { kind: 'job' | 'claude' | 'mailbox' | 'jobs', id }
let returnFocus = null;

function csrf() {
  const meta = document.querySelector('meta[name="csrf-token"]');
  return meta ? meta.getAttribute('content') || '' : '';
}

async function post(url, fields, busy) {
  if (busy) busy.disabled = true;
  try {
    const response = await fetch(url, {
      method: 'POST',
      credentials: 'same-origin',
      headers: { Accept: 'application/json', 'X-CSRF-Token': csrf() },
      body: new URLSearchParams(fields),
    });
    let message = '';
    let ok = response.ok;
    try {
      const reply = await response.json();
      message = reply.message || reply.detail || '';
      ok = ok && reply.ok !== false;
    } catch {
      message = response.ok ? 'Done.' : `The console said no (${response.status}).`;
    }
    toast(message || (ok ? 'Done.' : 'That did not work.'), ok ? 'good' : 'bad');
    hooks.pollSoon();
    return ok;
  } catch {
    toast('Cannot reach the console.', 'bad');
    return false;
  } finally {
    if (busy) busy.disabled = false;
  }
}

// ------------------------------------------------------------------ building blocks

function el(tag, text, className) {
  const node = document.createElement(tag);
  if (text !== undefined && text !== null) node.textContent = text;
  if (className) node.className = className;
  return node;
}

function button(text, onClick, className = '') {
  const node = el('button', text, className);
  node.type = 'button';
  node.addEventListener('click', () => onClick(node));
  return node;
}

function link(text, href) {
  const node = el('a', text, 'panel-link');
  node.href = href;
  return node;
}

function row(label, value) {
  const item = el('div', null, 'panel-row');
  item.append(el('span', label, 'panel-key'), el('span', value, 'panel-value'));
  return item;
}

function open(kind, id, title, subtitle, body, { refresh = false, signature = '' } = {}) {
  current = { kind, id, signature };
  if (!refresh && !returnFocus && document.activeElement && document.activeElement !== document.body) {
    returnFocus = document.activeElement;
  }
  const panel = $('panel');
  $('panel-title').textContent = title;
  $('panel-subtitle').textContent = subtitle || '';
  $('panel-body').replaceChildren(...body);
  panel.classList.remove('hidden');
  if (!refresh) $('panel-title').focus({ preventScroll: true });
}

function jobSignature(jobId) {
  const record = app.buildings.get(jobId);
  if (!record) return '';
  const d = record.data;
  const steps = app.history.filter((ev) => ev.job === jobId).length;
  return JSON.stringify([d.kind, d.park, d.question, d.offer, d.fresh_budget, d.turns, steps]);
}

export function closePanel() {
  current = null;
  app.selected = null;
  $('panel').classList.add('hidden');
  if (returnFocus && document.contains(returnFocus)) returnFocus.focus({ preventScroll: true });
  returnFocus = null;
}

// ------------------------------------------------------------------ job card

function stepsOf(jobId) {
  const steps = {};
  let score = null;
  let last = '';
  for (const ev of app.history) {
    if (ev.job !== jobId || AMBIENT.has(ev.kind)) continue;
    const key = stepFor(ev);
    if (key) steps[key] = ev.status === 'failed' ? 'failed' : 'done';
    if (ev.score !== null && ev.score !== undefined) score = Math.max(score || 0, ev.score);
    last = `${ev.label} (${timeOf(ev.at)})`;
  }
  return { steps, score, last };
}

export function openJob(jobId, { refresh = false } = {}) {
  const record = app.buildings.get(jobId);
  if (!record) return;
  const d = record.data;
  app.selected = jobId;
  const style = KIND_STYLE[d.kind] || KIND_STYLE.queued;
  const body = [];
  const status = el('p', d.park ? PARK_TEXT[d.park] || style.text : style.text, `panel-status kind-${d.kind}`);
  body.push(status);
  const seen = stepsOf(jobId);
  if (Object.keys(seen.steps).length) {
    const list = el('ol', null, 'panel-steps');
    for (const step of QUEST) {
      const state = seen.steps[step.key] || 'todo';
      let text = step.label;
      if (step.key === 'tailor' && seen.score !== null) text += ` · ATS ${Math.round(seen.score)}%`;
      list.append(el('li', text, `step ${state}`));
    }
    body.push(list);
  }
  if (seen.last) body.push(row('Last step', seen.last));
  if (d.turns) body.push(row('AI turns', `${Math.round(d.turns[0])} of ${d.turns[1] ?? '?'} used`));
  if (d.question) {
    const form = el('form', null, 'panel-answer');
    const label = el('label', d.question, 'panel-question');
    label.htmlFor = 'panel-answer-input';
    const input = el('input');
    input.id = 'panel-answer-input';
    input.name = 'answer';
    input.autocomplete = 'off';
    input.required = true;
    input.maxLength = 2000;
    input.placeholder = 'Your answer (saved for every job that asks)';
    const send = el('button', 'Answer and continue', 'primary');
    send.type = 'submit';
    form.append(label, input, send);
    form.addEventListener('submit', async (event) => {
      event.preventDefault();
      if (!input.value.trim()) return;
      const ok = await post('/attention/answer', { question: d.question, answer: input.value.trim() }, send);
      if (ok) closePanel();
    });
    body.push(form);
  }
  const actions = el('div', null, 'panel-actions');
  const resolve = (action, extra = {}) => (node) =>
    post(`/attention/${encodeURIComponent(jobId)}/resolve`, { action, note: 'from the live view', ...extra }, node);
  if (d.park === 'needs_answer') actions.append(button('Try again', resolve('retry')));
  if (d.offer) actions.append(button(`Allow ${d.offer}`, resolve('allow_site')));
  if (d.fresh_budget) actions.append(button('Fresh AI budget and retry', resolve('fresh_budget')));
  if (d.park && d.park !== 'needs_answer') actions.append(button('Resolved, continue', resolve('resume')));
  if (d.park || d.kind === 'queued' || d.kind === 'ready') {
    actions.append(
      button(
        'Skip this job',
        (node) => {
          if (window.confirm(`Skip ${d.company}: ${d.title}?`)) resolve('skip')(node);
        },
        'danger',
      ),
    );
  }
  if (actions.childElementCount) body.push(actions);
  const links = el('div', null, 'panel-links');
  if (d.park || d.kind === 'check') links.append(link('Open Needs attention', '/attention'));
  links.append(link('Open the Sheet', '/sheet'));
  body.push(links);
  open('job', jobId, d.company, d.title, body, { refresh, signature: jobSignature(jobId) });
}

// ------------------------------------------------------------------ Claude

export function openClaude() {
  const world = app.world || {};
  const body = [];
  let doing = 'Between runs';
  if (app.active) doing = `Working on ${app.buildings.get(app.active)?.data.company || 'a job'}`;
  else if (hero.leisure && hero.leisure.kind === 'sleep') doing = 'Sleeping until the next run';
  body.push(el('p', doing, 'panel-status kind-working'));
  if (app.active && app.quest.job === app.active) {
    const step = QUEST.find((s) => app.quest.steps[s.key] === 'doing');
    if (step) body.push(row('Step', step.label));
    const record = app.buildings.get(app.active);
    if (record && record.data.turns) {
      body.push(row('AI turns', `${Math.round(record.data.turns[0])} of ${record.data.turns[1] ?? '?'} used`));
    }
  }
  const models = world.models || {};
  if (models.apply) body.push(row('Model', `${models.apply} (a stuck run retries once with ${models.strong || 'the strong model'})`));
  const runs = world.next_runs || {};
  if (runs.apply) body.push(row('Next apply run', timeOf(runs.apply)));
  if (runs.discovery) body.push(row('Next job search', timeOf(runs.discovery)));
  if (runs.mail_monitor) body.push(row('Next mail check', timeOf(runs.mail_monitor)));
  if (world.killed) body.push(el('p', 'The kill switch is on: nothing runs until you release it.', 'panel-warning'));
  else if (world.paused) body.push(el('p', 'Applying is paused on the Run controls page.', 'panel-warning'));
  const actions = el('div', null, 'panel-actions');
  if (!world.killed) {
    actions.append(button('Run apply now', (node) => post('/controls/run-now', { module: 'apply' }, node), 'primary'));
    actions.append(
      button(
        'Pause everything',
        (node) => {
          if (window.confirm('Stop every module now (the kill switch)?')) {
            post('/controls/kill', { reason: 'paused from the live view' }, node).then(() => closePanel());
          }
        },
        'danger',
      ),
    );
  } else {
    actions.append(button('Release the kill switch', (node) => post('/controls/release', {}, node).then(() => closePanel()), 'primary'));
  }
  body.push(actions);
  body.push(el('div', null, 'panel-links'));
  body[body.length - 1].append(link('Open Run controls', '/controls'));
  open('claude', null, 'Claude', 'The engine at work', body);
}

// ------------------------------------------------------------------ mailbox

export function openMailbox() {
  const counts = (app.world && app.world.mail_today) || null;
  const body = [];
  if (!counts) {
    body.push(el('p', 'The mail monitor is not set up, so there is no mail to show.', 'panel-status'));
  } else {
    const total = Object.values(counts).reduce((a, b) => a + b, 0);
    body.push(el('p', total ? `${total} message${total === 1 ? '' : 's'} today` : 'No mail today yet', 'panel-status'));
    const order = Object.keys(MAIL_NAMES);
    for (const key of Object.keys(counts).sort((a, b) => order.indexOf(a) - order.indexOf(b))) {
      body.push(row(MAIL_NAMES[key] || key, String(counts[key])));
    }
  }
  const links = el('div', null, 'panel-links');
  links.append(link('Open the Sheet', '/sheet'));
  body.push(links);
  open('mailbox', null, 'Mailbox', 'Counts only: never subjects or senders', body);
}

// ------------------------------------------------------------------ jobs list

export function openJobs() {
  const list = el('ul', null, 'panel-jobs');
  const records = [...app.buildings.values()].filter((r) => r.phase !== 'closing');
  if (!records.length) list.append(el('li', 'No jobs to show yet.'));
  for (const record of records) {
    const d = record.data;
    const style = KIND_STYLE[d.kind] || KIND_STYLE.queued;
    const item = el('li');
    const go = button('', () => {
      flyTo(record.group.position.clone().add({ x: 0, y: 0, z: 2.2 }));
      openJob(d.id);
    });
    go.append(el('span', d.company, 'job-company'), el('span', `${d.title} · ${d.park ? PARK_TEXT[d.park] || style.text : style.text}`, 'job-meta'));
    go.style.setProperty('--kind', style.color);
    item.append(go);
    list.append(item);
  }
  open('jobs', null, 'Jobs', `${records.length} in town`, [list]);
}

// Keep an open card current as the state changes.
export function refreshPanel() {
  if (!current || current.kind !== 'job') return;
  if (!app.buildings.has(current.id)) {
    closePanel();
    return;
  }
  if (jobSignature(current.id) === current.signature) return;
  if ($('panel').contains(document.activeElement) && document.activeElement !== $('panel-title')) {
    return; // never pull the card from under a button or a half-typed answer
  }
  openJob(current.id, { refresh: true });
}

export function setupPanels() {
  $('panel-close').addEventListener('click', closePanel);
  $('jobs').addEventListener('click', () => (current && current.kind === 'jobs' ? closePanel() : openJobs()));
  hooks.closePanel = closePanel;
}
