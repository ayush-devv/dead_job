// The director: steps arrive in bursts; it shows them one at a time at a game's pace.
// Claude first walks to the job's shop, then each step plays for a while. Mail and new
// jobs play at once wherever Claude is. It also polls the engine (every second during a
// run, every five seconds otherwise, never while the tab is hidden), and plays the demo
// and the replay.

import {
  $,
  AMBIENT,
  QUEST,
  REDUCED,
  SPEEDS,
  THREE,
  app,
  behind,
  companyOf,
  freshQuest,
  hooks,
  stage,
  stepFor,
} from './core.js';
import { burst, pigeon, popText } from './effects.js';
import { goHome, goToJob, hero, heroFree, play, updateHomeSign } from './hero.js';
import { addFeed, gainXp, renderQuest, renderXp, say, setCounts, toast, updateStatus } from './hud.js';
import { setBuildings, setKind } from './shops.js';
import { setMailFlag } from './world.js';

const XP = { check: 5, read: 10, tailor: 15, pdf: 10, apply: 5 };
const STALE_MS = 3 * 60 * 1000; // older steps on load are history, not replayed
const SPECIAL_MAIL = new Set(['interview', 'offer']);

export function enqueue(ev, { remember = true } = {}) {
  if (remember) {
    app.history.push(ev);
    if (app.history.length > 300) app.history.shift();
    $('replay').disabled = !app.history.length || app.demo;
  }
  app.queue.push(ev);
}

function stepSeconds(ev) {
  if (AMBIENT.has(ev.kind)) return REDUCED ? 0.5 : 1.2;
  const base = SPEEDS[app.speed];
  const backlog = behind();
  const catchUp = backlog > 50 ? 0.25 : backlog > 25 ? 0.5 : 1;
  let factor = 1;
  if (ev.kind === 'done') factor = 1.8;
  else if (ev.kind === 'stage' && ev.status === 'ok') factor = 0.45; // the step's end
  else if (ev.name.startsWith('ats_round_')) factor = 1.3;
  return (REDUCED ? 1 : base * factor) * catchUp;
}

function animationFor(ev) {
  const step = stepFor(ev);
  if (ev.kind === 'action') {
    if (ev.name === 'upload') return 'pick-up';
    if (ev.name === 'submit_application') return 'jump';
    if (['type', 'select', 'choose', 'check'].includes(ev.name)) return app.flip ? 'interact-left' : 'interact-right';
    return 'interact-right';
  }
  if (step === 'tailor' || step === 'pdf') return 'pick-up';
  if (step === 'read') return 'interact-left';
  return 'interact-right';
}

function startQuest(jobId) {
  if (app.quest.job === jobId) return;
  app.quest = freshQuest(jobId);
}

function showAmbient(ev) {
  addFeed(ev);
  if (ev.kind === 'mail') {
    const special = SPECIAL_MAIL.has(ev.name);
    app.pendingMail.push(ev);
    pigeon(special, () => setMailFlag(true));
    if (special) toast(ev.label.replace(/^Mail: /, ''), 'level');
  } else if (ev.kind === 'found') {
    if (app.demo && ev.job && !app.buildings.has(ev.job)) {
      const list = [...app.buildings.values()].filter((r) => r.phase !== 'closing').map((r) => r.data);
      setBuildings([...list, { id: ev.job, company: ev.company, title: ev.title || 'New role', kind: 'queued', park: '' }]);
    }
    toast(`New job found${ev.company ? ` · ${ev.company}` : ''}`);
  }
}

function showEvent(ev) {
  if (AMBIENT.has(ev.kind)) {
    showAmbient(ev);
    return;
  }
  // A step's end repeats its start in the log, unless it brings a score.
  const quietEnd = ev.kind === 'stage' && ev.status === 'ok' && (ev.score === null || ev.score === undefined);
  if (!quietEnd) addFeed(ev);
  if (!ev.job) return;
  if (app.demo) {
    const b = app.buildings.get(ev.job);
    if (b && ev.kind !== 'done' && b.data.kind !== 'working') setKind(ev.job, 'working');
  }
  if (ev.kind !== 'done') {
    startQuest(ev.job);
    app.active = ev.job;
  }
  if (app.quest.job === ev.job) {
    const key = stepFor(ev);
    if (key) {
      for (const step of QUEST) {
        if (step.key === key) break;
        if (app.quest.steps[step.key] !== 'done') app.quest.steps[step.key] = 'done';
      }
      const finished = ev.status === 'ok' && key !== 'apply' && ev.kind === 'stage';
      const before = app.quest.steps[key];
      app.quest.steps[key] = ev.status === 'failed' ? 'failed' : finished ? 'done' : 'doing';
      if (finished && before !== 'done') gainXp(XP[key] || 0);
      else if (ev.kind === 'action' && ev.status === 'ok') gainXp(XP.apply);
    }
    if (ev.score !== null && ev.score !== undefined) app.quest.score = Math.max(app.quest.score || 0, ev.score);
    if (ev.kind === 'action') app.quest.lastAction = ev.label;
    say(ev.label);
    if (hero.object && hero.mode === 'working') {
      app.flip = !app.flip;
      const name = animationFor(ev);
      play(name, { once: name === 'jump' });
    }
  }
  if (ev.kind === 'done') finish(ev);
  renderQuest();
}

function finish(ev) {
  const b = app.buildings.get(ev.job);
  const submitted = ev.status === 'submitted' || ev.status === 'submitted_unplanned';
  if (app.quest.job === ev.job) {
    app.quest.steps.result = submitted ? 'done' : 'failed';
    app.quest.result = ev.label;
  }
  if (submitted) {
    if (b) burst(b.group.position.clone().add(new THREE.Vector3(0, b.height * 0.5, 1)));
    toast(`Quest complete! +1 Applied · ${companyOf(ev.job)}`);
    popText('+100 XP', '#3fd17f');
    if (app.demo) app.applied += 1; // live: the next poll's count brings its 100 XP
    renderXp();
    if (hero.object) {
      hero.mode = 'celebrating';
      play('emote-yes', { once: true });
    }
  } else {
    if (ev.status === 'parked') toast(`Needs you · ${companyOf(ev.job)}`, 'bad');
    if (hero.object) {
      hero.mode = 'celebrating';
      play('emote-no', { once: true });
    }
  }
  if (app.demo) setKind(ev.job, submitted ? 'applied' : 'parked');
  if (app.active === ev.job) app.active = null;
  window.setTimeout(() => {
    if (!app.active) say('');
  }, 3500);
}

export function direct(dt) {
  if (app.stepLeft > 0) {
    app.stepLeft -= dt;
    return;
  }
  let ev = app.queue[0];
  if (!ev) {
    if (app.demo && !app.demoEnding) endDemo();
    return;
  }
  const ambient = AMBIENT.has(ev.kind);
  // A job's steps play at its shop: walk there first.
  if (!ambient && ev.job && ev.kind !== 'done' && hero.object && app.buildings.has(ev.job)) {
    if (hero.target !== ev.job) {
      startQuest(ev.job);
      app.active = ev.job;
      renderQuest();
      say(`On my way to ${companyOf(ev.job)}`);
      goToJob(ev.job);
      hooks.refollow();
      return;
    }
    if (hero.mode === 'walking') return;
    if (hero.mode === 'idle' || hero.mode === 'leisure') {
      hero.mode = 'working';
      play('interact-right');
    }
  }
  if (!ambient && hero.mode === 'walking' && hero.target) return;
  app.queue.shift();
  // The same action again and again (a long form's fields) is one step: "×6".
  let repeats = 1;
  while (
    ev.kind === 'action' &&
    app.queue[0] &&
    app.queue[0].kind === 'action' &&
    app.queue[0].job === ev.job &&
    app.queue[0].name === ev.name
  ) {
    app.queue.shift();
    repeats += 1;
  }
  if (repeats > 1) ev = { ...ev, label: `${ev.label} ×${repeats}` };
  showEvent(ev);
  app.stepLeft = stepSeconds(ev);
  updateStatus();
}

// ------------------------------------------------------------------ polling

function applyState(state, { first = false } = {}) {
  app.world = state.world || app.world || {};
  updateHomeSign();
  if (!app.demo) {
    setCounts(state.counts || {});
    if (stage.renderer) setBuildings(state.buildings || []);
    app.stateLoaded = true;
  }
  const now = Date.now();
  for (const ev of state.events || []) {
    if (ev.company) app.names.set(ev.job, ev.company);
    if (first && now - Date.parse(ev.at) > STALE_MS) {
      app.history.push(ev); // shown in the log, replayable, not animated now
      addFeed(ev);
    } else {
      enqueue(ev);
    }
  }
  $('replay').disabled = !app.history.length || app.demo;
  app.seq = state.seq || app.seq;
  app.serverActive = state.active || null;
  if (!app.queue.length && app.serverActive && heroFree() && hero.target !== app.serverActive) {
    startQuest(app.serverActive);
    app.active = app.serverActive;
    renderQuest();
    goToJob(app.serverActive);
  }
  updateStatus();
}

let firstPoll = true;
let pollTimer = 0;

export async function poll() {
  if (app.demo) return;
  try {
    const response = await fetch(`/live/state?after=${app.seq}`, {
      credentials: 'same-origin',
      headers: { Accept: 'application/json' },
    });
    if (response.status === 401 || response.status === 403 || response.redirected) {
      $('status').textContent = 'Signed out: open the console to sign in again';
      return;
    }
    if (!response.ok) throw new Error(String(response.status));
    const state = await response.json();
    if (app.epoch && state.epoch && state.epoch !== app.epoch) {
      // The engine restarted: its step numbers start again. Catch up from the start;
      // steps older than a few minutes go to the log, newer ones play.
      app.epoch = state.epoch;
      app.seq = 0;
      app.queue = [];
      app.stepLeft = 0;
      firstPoll = true;
      await poll();
      return;
    }
    app.epoch = state.epoch || app.epoch;
    app.live = state;
    applyState(state, { first: firstPoll });
    firstPoll = false;
  } catch {
    $('status').textContent = 'Cannot reach the engine; retrying…';
  }
}

function schedule(ms) {
  window.clearTimeout(pollTimer);
  pollTimer = window.setTimeout(tick, ms);
}

async function tick() {
  if (!document.hidden) await poll();
  // Every second while a run is on (or steps are still coming), else every 5 s.
  schedule(app.serverActive || app.queue.length ? 1000 : 5000);
}

export function startPolling() {
  hooks.pollSoon = () => schedule(250);
  document.addEventListener('visibilitychange', () => {
    if (!document.hidden) schedule(0);
  });
  return tick();
}

// ------------------------------------------------------------------ replay

export function replay() {
  if (app.demo || !app.history.length) return;
  // The last run: the newest steps, back to a gap of 15 minutes, at most 80.
  const steps = [];
  for (let i = app.history.length - 1; i >= 0 && steps.length < 80; i -= 1) {
    const ev = app.history[i];
    const next = steps[0];
    if (next && Date.parse(next.at) - Date.parse(ev.at) > 15 * 60 * 1000) break;
    if (AMBIENT.has(ev.kind)) continue;
    steps.unshift(ev);
  }
  app.queue = [];
  app.stepLeft = 0;
  app.replaying = true;
  app.quest = freshQuest();
  renderQuest();
  for (const ev of steps) enqueue(ev, { remember: false });
  updateStatus();
}

// ------------------------------------------------------------------ demo

const DEMO_JOBS = [
  ['demo-1', 'Globex Labs', 'Backend Engineer', 'queued'],
  ['demo-2', 'Initech', 'Software Engineer II', 'applied'],
  ['demo-3', 'Acme Robotics', 'Platform Engineer', 'queued'],
  ['demo-4', 'Northwind Analytics', 'Data Engineer', 'parked'],
  ['demo-5', 'Blue Harbor Systems', 'SDE I', 'applied'],
  ['demo-6', 'Orbit Payments', 'Java Developer', 'ready'],
  ['demo-7', 'Lumen Health', 'API Engineer', 'queued'],
  ['demo-8', 'Cobalt Cloud', 'Site Reliability Engineer', 'applied'],
];
const DEMO_STEPS = [
  ['demo-1', 'stage', 'posting_check', 'started', 'Checking the job is still open'],
  ['demo-1', 'stage', 'posting_check', 'ok', 'Checking the job is still open'],
  ['demo-1', 'stage', 'jd_extract', 'started', 'Reading the job description'],
  ['demo-1', 'stage', 'jd_extract', 'ok', 'Reading the job description'],
  ['demo-1', 'stage', 'ats_round_1', 'started', 'Tailoring the resume (round 1)'],
  ['demo-1', 'stage', 'ats_round_1', 'ok', 'Tailoring the resume (round 1): ATS score 81%', 81],
  ['demo-2', 'mail', 'interview', 'new', 'Mail: an interview invite!'],
  ['demo-1', 'stage', 'ats_round_2', 'started', 'Tailoring the resume (round 2)'],
  ['demo-1', 'stage', 'ats_round_2', 'ok', 'Tailoring the resume (round 2): ATS score 93%', 93],
  ['demo-1', 'stage', 'ats_render', 'started', 'Making the resume PDF'],
  ['demo-1', 'stage', 'ats_render', 'ok', 'Making the resume PDF'],
  ['demo-1', 'action', 'goto', 'ok', 'Opening careers.globex.example'],
  ['demo-1', 'action', 'type', 'ok', 'Typing an answer'],
  ['demo-1', 'action', 'select', 'ok', 'Choosing an option'],
  ['demo-1', 'action', 'upload', 'ok', 'Uploading the resume'],
  ['demo-1', 'action', 'fill_otp', 'ok', 'Entering the one-time code'],
  ['demo-1', 'action', 'submit_application', 'ok', 'Submitting the application'],
  ['demo-1', 'done', 'job', 'submitted', 'Applied!'],
  ['demo-9', 'found', 'job', 'new', 'Found a new job', null, 'Pinecrest Labs', 'Python Engineer'],
  ['demo-3', 'stage', 'posting_check', 'started', 'Checking the job is still open'],
  ['demo-3', 'stage', 'jd_extract', 'started', 'Reading the job description'],
  ['demo-3', 'stage', 'ats_round_1', 'ok', 'Tailoring the resume (round 1): ATS score 90%', 90],
  ['demo-3', 'action', 'goto', 'ok', 'Opening jobs.acme.example'],
  ['demo-3', 'action', 'select', 'ok', 'Choosing an option'],
  ['demo-3', 'done', 'job', 'parked', 'Parked: this one needs you'],
];

export function playDemo() {
  if (app.demo || !stage.renderer) return;
  hooks.closePanel();
  app.demo = true;
  app.demoEnding = false;
  $('demo').disabled = true;
  $('replay').disabled = true;
  document.body.classList.add('demo');
  app.queue = [];
  app.stepLeft = 0;
  app.quest = freshQuest();
  app.saved = { applied: app.applied, bonusXp: app.bonusXp };
  app.stateLoaded = false; // the real shops go at once; the demo's are simply there
  setBuildings(DEMO_JOBS.map(([id, company, title, kind]) => ({ id, company, title, kind, park: '' })));
  app.stateLoaded = true; // a shop found during the demo is built
  setCounts({ applied: 3, needs_you: 1, queued: 3 });
  DEMO_STEPS.forEach(([job, kind, name, status, label, score, company, title], i) => {
    enqueue(
      {
        seq: i + 1,
        at: new Date().toISOString(),
        job,
        kind,
        name,
        status,
        host: '',
        score: score ?? null,
        label,
        company: company || '',
        title,
      },
      { remember: false },
    );
  });
  updateStatus();
}

function endDemo() {
  app.demoEnding = true;
  window.setTimeout(async () => {
    app.demo = false;
    app.demoEnding = false;
    document.body.classList.remove('demo');
    $('demo').disabled = false;
    app.quest = freshQuest();
    app.feed = [];
    app.pendingMail = [];
    setMailFlag(false);
    $('feed').replaceChildren();
    say('');
    renderQuest();
    goHome();
    if (app.saved) {
      app.applied = app.saved.applied;
      app.bonusXp = app.saved.bonusXp;
    }
    app.seq = 0;
    firstPoll = true;
    app.history = [];
    app.stateLoaded = false;
    setBuildings([]);
    await poll();
  }, 4500);
}
