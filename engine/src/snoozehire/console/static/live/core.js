// Shared state, constants and helpers of the live view (see live.js for the overview).
//
// Every module imports from here; nothing here imports another module of the view, so
// the import graph has no cycles at load time.

import * as THREE from '/static/live/vendor/three/three.module.min.js';

export { THREE };

const query = new URLSearchParams(window.location.search);

export const REDUCED =
  window.matchMedia('(prefers-reduced-motion: reduce)').matches || query.get('motion') === 'reduce';
export const CELL = 2; // KayKit tiles are 2 x 2 units
export const PER_ROW = 8;
export const ROWS = 3;
export const FLOOR = 0.1; // the top of the road and paving tiles
export const HOME = new THREE.Vector3(-4.7, FLOOR, -3.1);
export const LANE_X = -2.3; // the plaza walkway joining the streets
export const MAILBOX = new THREE.Vector3(-3.4, FLOOR, 1.5);
export const BUILDINGS = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'];

// ?hour=21 shows the city at that local hour (screenshots and checks); otherwise the
// clock of this computer sets the time of day.
const hourParam = Number.parseFloat(query.get('hour') ?? '');
export const HOUR_OVERRIDE = Number.isFinite(hourParam) && hourParam >= 0 && hourParam < 24 ? hourParam : null;

export const KIND_STYLE = {
  working: { color: '#f2a33a', glyph: '⚙', text: 'Working on it' },
  parked: { color: '#e5534b', glyph: '!', text: 'Needs you' },
  check: { color: '#e5534b', glyph: '?', text: 'Please check' },
  offer: { color: '#d4a72c', glyph: '★', text: 'Offer' },
  progress: { color: '#8b6cf0', glyph: '»', text: 'Interviewing' },
  ready: { color: '#3f8fe0', glyph: '✎', text: 'Resume ready' },
  applied: { color: '#3fa86b', glyph: '✓', text: 'Applied' },
  queued: { color: '#7d8590', glyph: '…', text: 'Queued' },
};

// Why a job waits, in plain words (ParkReason values from the engine).
export const PARK_TEXT = {
  needs_answer: 'A question needs your answer',
  site_not_allowed: 'Needs your OK to open another site',
  budget_exceeded: 'Its AI budget ran out',
  captcha: 'A CAPTCHA needs you',
  bot_wall: 'The site blocked automated visits',
  two_factor: 'Needs a sign-in code',
  sign_in_required: 'Needs you to sign in',
  needs_code: 'No verification code arrived',
  sensitive_field: 'Asks for something sensitive',
  upload_blocked: 'The upload did not go through',
  stuck: 'Got stuck on the form',
  unconfirmed_submit: 'Not sure it was submitted',
  unknown_portal: 'A site the engine does not know yet',
  low_confidence: 'Unsure about an answer',
  location_unknown: 'Location unclear',
  id_upload_approval: 'Wants an ID upload',
  account_warning: 'The site warned about the account',
  selector_broken: 'The form changed',
  adapter_failed: 'The form changed',
  scam_suspected: 'Looks suspicious',
};

export const QUEST = [
  { key: 'check', label: 'Check the job is still open' },
  { key: 'read', label: 'Read the job' },
  { key: 'tailor', label: 'Tailor the resume' },
  { key: 'pdf', label: 'Make the PDF' },
  { key: 'apply', label: 'Apply on the site' },
  { key: 'result', label: 'Result' },
];

export const AMBIENT = new Set(['mail', 'found']); // events from outside a job's run
export const SPEEDS = { slow: 4.4, normal: 2.8, fast: 1.4 }; // seconds a step stays on screen
export const SPEED_FACTOR = { slow: 0.75, normal: 1, fast: 1.5 }; // walking speed

export const $ = (id) => document.getElementById(id);

// ------------------------------------------------------------------ state

export function freshQuest(job = null) {
  return { job, steps: {}, score: null, lastAction: '', result: '' };
}

export const app = {
  buildings: new Map(), // job id -> shop record (shops.js)
  slots: new Array(PER_ROW * ROWS).fill(null),
  seq: 0,
  active: null,
  quest: freshQuest(),
  demo: false,
  demoEnding: false,
  live: null, // the last server state, kept while a demo plays
  world: {}, // next runs, switch, models, mail counts (from the server)
  feed: [],
  queue: [], // steps waiting to be shown, oldest first
  history: [], // every step seen on this page (for "Replay last run" and job cards)
  stepLeft: 0, // seconds the current step stays on screen
  speed: 'normal',
  replaying: false,
  serverActive: null, // the job the engine says it is working on
  applied: 0,
  bonusXp: 0, // XP from steps watched on this page
  level: 0,
  flip: false,
  saved: null,
  epoch: '', // the engine's live board; a new one means it restarted
  names: new Map(), // job id -> company, from the events (jobs not drawn as shops too)
  stateLoaded: false, // the first state is in: later new shops are built, not just shown
  hovered: null, // job id under the pointer
  selected: null, // job id whose card is open
  pendingMail: [], // mail events the hero should still fetch from the mailbox
};

// Calls between modules that would otherwise import each other (set during start-up).
export const hooks = {
  refollow() {}, // the camera follows Claude again (a new job started)
  pollSoon() {}, // fetch the state now (after an action)
  closePanel() {},
};

// ------------------------------------------------------------------ scene and camera

export const scene = new THREE.Scene();
export const clock = new THREE.Clock();
export const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, 200);
export const models = {};
export const stage = { renderer: null };

// The camera looks down from a fixed height at a point it follows; it turns in
// quarter turns (yaw) and zooms by scaling the view.
export const view = {
  target: new THREE.Vector3(2, 0, -3),
  radius: 15, // horizontal distance from the target
  height: 11,
  baseAngle: Math.atan2(9, 12),
  yaw: 0,
  yawGoal: 0,
  zoom: 1,
  autoZoom: 1,
  follow: true,
  flyTo: null, // a point the camera glides to (double-click, jobs list)
  lastInput: 0, // performance.now() of the last pan, rotate or fly
};

export function cameraOffset(out = new THREE.Vector3()) {
  const angle = view.baseAngle + view.yaw;
  return out.set(Math.sin(angle) * view.radius, view.height, Math.cos(angle) * view.radius);
}

export function pixelsPerUnit() {
  return window.innerHeight / Math.max(0.001, camera.top - camera.bottom);
}

// ------------------------------------------------------------------ helpers

export function hash(text) {
  let h = 0;
  for (let i = 0; i < text.length; i += 1) h = (h * 31 + text.charCodeAt(i)) >>> 0;
  return h;
}

export function slotPosition(slot) {
  const row = Math.floor(slot / PER_ROW);
  const col = slot % PER_ROW;
  return { x: col * CELL, z: -row * 4 - 2, lane: -row * 4 };
}

export function doorOf(slot) {
  const p = slotPosition(slot);
  return new THREE.Vector3(p.x, FLOOR, p.lane - 0.8); // on the pavement, clear of the cars
}

export const FOUNTAIN = new THREE.Vector3(-6, FLOOR, -4);
const FOUNTAIN_CLEAR = 1.75;

// A straight walk that would cross the fountain goes round it instead.
function aroundFountain(path, start) {
  const out = [];
  let from = start;
  for (const to of path) {
    const seg = to.clone().sub(from).setY(0);
    const length = seg.length();
    if (length > 0.01) {
      const f = Math.max(0, Math.min(1, FOUNTAIN.clone().sub(from).setY(0).dot(seg) / (length * length)));
      const closest = from.clone().add(seg.clone().multiplyScalar(f));
      if (f > 0 && f < 1 && closest.distanceTo(FOUNTAIN) < FOUNTAIN_CLEAR) {
        const side = closest.clone().sub(FOUNTAIN).setY(0);
        if (side.lengthSq() < 0.0001) side.set(-seg.z, 0, seg.x);
        side.normalize().multiplyScalar(FOUNTAIN_CLEAR + 0.25);
        out.push(FOUNTAIN.clone().add(side).setY(FLOOR));
      }
    }
    out.push(to);
    from = to;
  }
  return out;
}

export function laneOf(z) {
  return Math.round(z / 4) * 4;
}

// A walk on the streets from ``from`` to ``to``: to the plaza walkway, along it to the
// right street, then along the street. Points on the plaza or the walkway are reached
// straight from the walkway.
export function streetPath(from, to) {
  const path = [];
  const onStreet = (p) => p.x > LANE_X + 0.5 && Math.abs(p.z - laneOf(p.z)) < 1.35;
  const fromLane = laneOf(from.z);
  const toLane = onStreet(to) ? laneOf(to.z) : null;
  if (toLane !== null && onStreet(from) && fromLane === toLane) {
    path.push(new THREE.Vector3(from.x, FLOOR, toLane));
  } else {
    if (onStreet(from)) path.push(new THREE.Vector3(from.x, FLOOR, fromLane));
    if (from.x > LANE_X + 0.5 || toLane !== null) {
      path.push(new THREE.Vector3(LANE_X, FLOOR, onStreet(from) ? fromLane : from.z));
    }
    if (toLane !== null) path.push(new THREE.Vector3(LANE_X, FLOOR, toLane));
  }
  if (toLane !== null) path.push(new THREE.Vector3(to.x, FLOOR, toLane));
  path.push(to.clone());
  return aroundFountain(path, from);
}

export function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

const FONT = 'system-ui, -apple-system, Segoe UI, sans-serif';

export function fitText(ctx, text, maxWidth, size, weight) {
  let s = size;
  ctx.font = `${weight} ${s}px ${FONT}`;
  while (ctx.measureText(text).width > maxWidth && s > 12) {
    s -= 2;
    ctx.font = `${weight} ${s}px ${FONT}`;
  }
  let shown = text;
  while (ctx.measureText(shown).width > maxWidth && shown.length > 4) {
    shown = `${shown.slice(0, -2)}…`;
  }
  return shown;
}

export function canvasTexture(canvas) {
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
}

// A soft round glow (night lights, fireflies, highlights), drawn once and shared.
let glow = null;
export function glowTexture() {
  if (glow) return glow;
  const canvas = document.createElement('canvas');
  canvas.width = 128;
  canvas.height = 128;
  const ctx = canvas.getContext('2d');
  const g = ctx.createRadialGradient(64, 64, 0, 64, 64, 64);
  g.addColorStop(0, 'rgba(255,236,190,1)');
  g.addColorStop(0.35, 'rgba(255,214,140,0.55)');
  g.addColorStop(1, 'rgba(255,200,120,0)');
  ctx.fillStyle = g;
  ctx.fillRect(0, 0, 128, 128);
  glow = canvasTexture(canvas);
  return glow;
}

// A label sprite: a rounded card with one or two lines (bubbles, signs over home).
export function labelSprite(lines, { width = 512, color = '#fffaf0', ink = '#2b2118', scale = 1.4 } = {}) {
  const canvas = document.createElement('canvas');
  canvas.width = width;
  canvas.height = 128;
  const sprite = new THREE.Sprite(
    new THREE.SpriteMaterial({ map: canvasTexture(canvas), transparent: true, depthTest: false }),
  );
  sprite.renderOrder = 8;
  sprite.scale.set(scale, (scale * 128) / width, 1);
  sprite.userData.draw = (next) => {
    const ctx = canvas.getContext('2d');
    ctx.clearRect(0, 0, width, 128);
    ctx.fillStyle = 'rgba(0,0,0,0.25)';
    roundRect(ctx, 8, 12, width - 12, 110, 26);
    ctx.fill();
    ctx.fillStyle = color;
    roundRect(ctx, 4, 6, width - 12, 110, 26);
    ctx.fill();
    ctx.fillStyle = ink;
    ctx.textAlign = 'center';
    ctx.textBaseline = 'middle';
    const [first, second] = next;
    if (second) {
      ctx.fillText(fitText(ctx, first, width - 60, 34, 800), width / 2 - 4, 44);
      ctx.globalAlpha = 0.75;
      ctx.fillText(fitText(ctx, second, width - 60, 26, 600), width / 2 - 4, 86);
      ctx.globalAlpha = 1;
    } else {
      ctx.fillText(fitText(ctx, first, width - 60, 44, 800), width / 2 - 4, 62);
    }
    sprite.material.map.needsUpdate = true;
  };
  sprite.userData.draw(lines);
  return sprite;
}

export function place(name, x, z, rotation = 0, scale = 1) {
  const object = models[name].scene.clone(true);
  object.position.set(x, 0, z);
  object.rotation.y = rotation;
  object.scale.setScalar(scale);
  scene.add(object);
  return object;
}

export function behind() {
  // Only a live run can fall behind; a demo or a replay plays every step at its pace.
  return app.demo || app.replaying ? 0 : app.queue.length;
}

export function companyOf(jobId) {
  const b = app.buildings.get(jobId);
  return b ? b.data.company : app.names.get(jobId) || '';
}

export function stepFor(ev) {
  const n = ev.name;
  if (ev.kind === 'done' || n === 'record' || n === 'park') return 'result';
  if (ev.kind === 'action' || n === 'apply') return 'apply';
  if (n === 'ats_render' || n === 'mark_prepared') return 'pdf';
  if (n.startsWith('ats_round_')) return 'tailor';
  if (n === 'jd_extract' || n === 'load_inputs') return 'read';
  if (n === 'posting_check' || n === 'plan') return 'check';
  return null;
}

export function timeOf(iso) {
  const at = new Date(iso);
  return Number.isNaN(at.getTime()) ? '' : at.toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
}

export function random(min, max) {
  return min + Math.random() * (max - min);
}

export function pick(list) {
  return list[Math.floor(Math.random() * list.length)];
}
