// The heads-up display: speech bubble, toasts, the log, the quest panel, XP and level,
// the counters, the status line and the LIVE badge. Text from postings is only ever set
// with textContent.

import { $, QUEST, app, companyOf, timeOf } from './core.js';
import { drawProgressBar, popText } from './effects.js';

let toastTimer = 0;

export function toast(text, kind = 'good') {
  const el = $('toast');
  el.textContent = text;
  el.className = `toast ${kind}`;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => el.classList.add('hidden'), 3200);
}

export const bubble = { text: '' };

export function say(text) {
  bubble.text = text;
  const el = $('bubble');
  el.textContent = text;
  el.classList.toggle('hidden', !text);
}

export function addFeed(ev) {
  const company = ev.company || companyOf(ev.job);
  app.feed.unshift({ label: ev.label, company, at: ev.at });
  app.feed = app.feed.slice(0, 8);
  const list = $('feed');
  list.replaceChildren();
  for (const entry of app.feed) {
    const item = document.createElement('li');
    const when = document.createElement('time');
    when.textContent = timeOf(entry.at);
    const what = document.createElement('span');
    what.textContent = entry.company ? `${entry.company}: ${entry.label}` : entry.label;
    item.append(when, what);
    list.append(item);
  }
}

export function renderQuest() {
  const q = app.quest;
  const list = $('quest-steps');
  list.replaceChildren();
  const b = q.job ? app.buildings.get(q.job) : null;
  $('quest-title').textContent = b ? `${b.data.company} · ${b.data.title}` : 'Waiting for the next job';
  if (q.job) {
    for (const step of QUEST) {
      const item = document.createElement('li');
      const state = q.steps[step.key] || 'todo';
      item.className = `step ${state}`;
      let text = step.label;
      if (step.key === 'tailor' && q.score !== null) text += ` · ATS ${Math.round(q.score)}%`;
      if (step.key === 'apply' && q.lastAction && state === 'doing') text += ` · ${q.lastAction}`;
      if (step.key === 'result' && q.result) text = q.result;
      item.textContent = text;
      list.append(item);
    }
  }
  drawProgressBar();
}

const XP_PER_LEVEL = 500;

export function renderXp() {
  const total = app.applied * 100 + app.bonusXp;
  const level = 1 + Math.floor(total / XP_PER_LEVEL);
  const progress = ((total % XP_PER_LEVEL) / XP_PER_LEVEL) * 100;
  if (app.level && level > app.level) {
    toast(`Level up! Lv ${level}`, 'level');
    $('xp').parentElement.classList.add('flash');
    window.setTimeout(() => $('xp').parentElement.classList.remove('flash'), 1200);
  }
  app.level = level;
  $('level').textContent = `Lv ${level}`;
  $('xp-total').textContent = `${total.toLocaleString()} XP`;
  $('xp').style.width = `${progress}%`;
  $('xp').parentElement.setAttribute('aria-valuenow', String(Math.round(progress)));
}

export function setCounts(counts) {
  app.applied = counts.applied || 0;
  $('c-applied').textContent = String(app.applied);
  $('c-needs').textContent = String(counts.needs_you || 0);
  $('c-queued').textContent = String(counts.queued || 0);
  renderXp();
}

export function gainXp(amount) {
  if (!amount) return;
  app.bonusXp += amount;
  popText(`+${amount} XP`, '#f4d35e');
  renderXp();
}

function nextRunText() {
  const runs = app.world && app.world.next_runs;
  if (app.world && app.world.killed) return 'Kill switch on: nothing runs';
  if (app.world && app.world.paused) return 'Applying is paused';
  if (runs && runs.apply) return `Idle · next apply run at ${timeOf(runs.apply)}`;
  return 'Idle: waiting for the next run';
}

export function updateStatus() {
  const waiting = app.queue.length;
  let text;
  if (app.demo) text = 'Demo: made-up companies, nothing is sent';
  else if (app.replaying && waiting) text = `Replaying the last run · ${waiting} steps to go`;
  else if (app.active) text = `Working on ${companyOf(app.active)}${waiting ? ` · ${waiting} steps queued` : ''}`;
  else if (app.serverActive) text = `Working on ${companyOf(app.serverActive)}`;
  else if (app.live && app.live.live === false) text = 'Showing job states only';
  else text = nextRunText();
  if (app.replaying && !waiting) app.replaying = false;
  $('status').textContent = text;
  const live = Boolean(app.serverActive) && !app.demo;
  $('live-badge').classList.toggle('hidden', !live);
}
