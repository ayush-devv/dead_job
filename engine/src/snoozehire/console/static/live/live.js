// SnoozeHire live view: the engine at work as a small isometric 3D city.
//
// Each job is a shop with the company's name on its sign. "Claude" (a small character)
// walks from the plaza to the job being worked on and shows each step in a speech
// bubble and the quest log: checking the posting, reading the job, tailoring the
// resume, opening the site, filling the form, entering a code, submitting.
//
// Data: GET /live/state?after=<seq> every 2 s (the member's jobs and the engine's step
// names, never typed values). Company and job names come from postings: they are only
// ever set with textContent or drawn on a canvas, never inserted as markup.
//
// Assets (CC0): KayKit City Builder Bits, Kenney Mini Characters and Fantasy Town Kit.

import * as THREE from '/static/live/vendor/three/three.module.min.js';
import { GLTFLoader } from '/static/live/vendor/three/addons/loaders/GLTFLoader.js';

const REDUCED = window.matchMedia('(prefers-reduced-motion: reduce)').matches;
const POLL_MS = 2000;
const CELL = 2; // KayKit tiles are 2 x 2 units
const PER_ROW = 8;
const ROWS = 3;
const FLOOR = 0.1; // the top of the road and paving tiles
const HOME = new THREE.Vector3(-4.7, FLOOR, -3.1);
const LANE_X = -2.3; // the plaza walkway joining the streets
const HERO_SCALE = 0.95;
const WALK_SPEED = 1.7;
const RUN_SPEED = 3.4;
const BUILDINGS = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'];
const KIND_STYLE = {
  working: { color: '#f2a33a', glyph: '⚙', text: 'Working on it' },
  parked: { color: '#e5534b', glyph: '!', text: 'Needs you' },
  check: { color: '#e5534b', glyph: '?', text: 'Please check' },
  offer: { color: '#d4a72c', glyph: '★', text: 'Offer' },
  progress: { color: '#8b6cf0', glyph: '»', text: 'Interviewing' },
  ready: { color: '#3f8fe0', glyph: '✎', text: 'Resume ready' },
  applied: { color: '#3fa86b', glyph: '✓', text: 'Applied' },
  queued: { color: '#7d8590', glyph: '…', text: 'Queued' },
};
const QUEST = [
  { key: 'check', label: 'Check the job is still open' },
  { key: 'read', label: 'Read the job' },
  { key: 'tailor', label: 'Tailor the resume' },
  { key: 'pdf', label: 'Make the PDF' },
  { key: 'apply', label: 'Apply on the site' },
  { key: 'result', label: 'Result' },
];

const $ = (id) => document.getElementById(id);

// ------------------------------------------------------------------ state

const app = {
  buildings: new Map(), // job id -> { data, group, sign, marker, slot, door }
  slots: new Array(PER_ROW * ROWS).fill(null),
  seq: 0,
  active: null,
  quest: { job: null, steps: {}, score: null, lastAction: '', result: '' },
  demo: false,
  live: null, // the last server state, kept while a demo plays
  feed: [],
};

// ------------------------------------------------------------------ helpers

function stepFor(ev) {
  const n = ev.name;
  if (ev.kind === 'done' || n === 'record' || n === 'park') return 'result';
  if (ev.kind === 'action' || n === 'apply') return 'apply';
  if (n === 'ats_render' || n === 'mark_prepared') return 'pdf';
  if (n.startsWith('ats_round_')) return 'tailor';
  if (n === 'jd_extract' || n === 'load_inputs') return 'read';
  if (n === 'posting_check' || n === 'plan') return 'check';
  return null;
}

function hash(text) {
  let h = 0;
  for (let i = 0; i < text.length; i += 1) h = (h * 31 + text.charCodeAt(i)) >>> 0;
  return h;
}

function slotPosition(slot) {
  const row = Math.floor(slot / PER_ROW);
  const col = slot % PER_ROW;
  return { x: col * CELL, z: -row * 4 - 2, lane: -row * 4 };
}

function doorOf(slot) {
  const p = slotPosition(slot);
  return new THREE.Vector3(p.x, FLOOR, p.lane - 0.62);
}

function roundRect(ctx, x, y, w, h, r) {
  ctx.beginPath();
  ctx.moveTo(x + r, y);
  ctx.arcTo(x + w, y, x + w, y + h, r);
  ctx.arcTo(x + w, y + h, x, y + h, r);
  ctx.arcTo(x, y + h, x, y, r);
  ctx.arcTo(x, y, x + w, y, r);
  ctx.closePath();
}

function fitText(ctx, text, maxWidth, size, weight) {
  let s = size;
  ctx.font = `${weight} ${s}px system-ui, -apple-system, Segoe UI, sans-serif`;
  while (ctx.measureText(text).width > maxWidth && s > 12) {
    s -= 2;
    ctx.font = `${weight} ${s}px system-ui, -apple-system, Segoe UI, sans-serif`;
  }
  let shown = text;
  while (ctx.measureText(shown).width > maxWidth && shown.length > 4) {
    shown = `${shown.slice(0, -2)}…`;
  }
  return shown;
}

function signTexture(company, title, kind) {
  const canvas = document.createElement('canvas');
  canvas.width = 512;
  canvas.height = 168;
  const ctx = canvas.getContext('2d');
  const style = KIND_STYLE[kind] || KIND_STYLE.queued;
  ctx.fillStyle = 'rgba(0,0,0,0.28)';
  roundRect(ctx, 10, 14, 492, 146, 26);
  ctx.fill();
  ctx.fillStyle = '#fffaf0';
  roundRect(ctx, 6, 6, 492, 146, 26);
  ctx.fill();
  ctx.lineWidth = 10;
  ctx.strokeStyle = style.color;
  ctx.stroke();
  ctx.fillStyle = '#2b2118';
  ctx.textBaseline = 'middle';
  ctx.textAlign = 'center';
  ctx.fillText(fitText(ctx, company, 440, 58, 800), 252, 60);
  ctx.fillStyle = '#6b5a48';
  ctx.fillText(fitText(ctx, title, 440, 30, 600), 252, 116);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  texture.anisotropy = 4;
  return texture;
}

function markerTexture(kind) {
  const canvas = document.createElement('canvas');
  canvas.width = 128;
  canvas.height = 128;
  const ctx = canvas.getContext('2d');
  const style = KIND_STYLE[kind] || KIND_STYLE.queued;
  ctx.fillStyle = 'rgba(0,0,0,0.25)';
  ctx.beginPath();
  ctx.arc(66, 68, 54, 0, Math.PI * 2);
  ctx.fill();
  ctx.fillStyle = style.color;
  ctx.beginPath();
  ctx.arc(62, 62, 54, 0, Math.PI * 2);
  ctx.fill();
  ctx.lineWidth = 8;
  ctx.strokeStyle = '#fffaf0';
  ctx.stroke();
  ctx.fillStyle = '#ffffff';
  ctx.font = '800 64px system-ui, -apple-system, Segoe UI, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.fillText(style.glyph, 62, 66);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  return texture;
}

// ------------------------------------------------------------------ fallback

function showFallback(buildings) {
  $('fallback').classList.remove('hidden');
  const list = $('fallback-list');
  list.replaceChildren();
  for (const b of buildings || []) {
    const item = document.createElement('li');
    const style = KIND_STYLE[b.kind] || KIND_STYLE.queued;
    item.textContent = `${b.company}: ${b.title} (${style.text})`;
    list.append(item);
  }
}

function webglWorks() {
  try {
    const canvas = document.createElement('canvas');
    return Boolean(canvas.getContext('webgl2') || canvas.getContext('webgl'));
  } catch {
    return false;
  }
}

// ------------------------------------------------------------------ scene

const scene = new THREE.Scene();
scene.background = new THREE.Color('#bfe3ee');
scene.fog = new THREE.Fog('#bfe3ee', 30, 70);

let renderer = null;
const camera = new THREE.OrthographicCamera(-1, 1, 1, -1, 0.1, 200);
const CAMERA_OFFSET = new THREE.Vector3(9, 11, 12);
const cameraTarget = new THREE.Vector3(2, 0, -3);
let zoom = 1;

const hemi = new THREE.HemisphereLight('#fff6e8', '#b9a58c', 1.6);
scene.add(hemi);
const sun = new THREE.DirectionalLight('#fff1d6', 2.3);
sun.castShadow = true;
sun.shadow.mapSize.set(2048, 2048);
sun.shadow.camera.left = -14;
sun.shadow.camera.right = 14;
sun.shadow.camera.top = 14;
sun.shadow.camera.bottom = -14;
sun.shadow.camera.near = 1;
sun.shadow.camera.far = 60;
sun.shadow.bias = -0.0006;
scene.add(sun);
scene.add(sun.target);

const ground = new THREE.Mesh(
  new THREE.PlaneGeometry(140, 140),
  new THREE.MeshStandardMaterial({ color: '#d9c7a7', roughness: 1 }),
);
ground.rotation.x = -Math.PI / 2;
ground.position.y = -0.01;
ground.receiveShadow = true;
scene.add(ground);

const loader = new GLTFLoader();
const models = {};

async function load(name, url) {
  const gltf = await loader.loadAsync(url);
  gltf.scene.traverse((o) => {
    if (o.isMesh) {
      o.castShadow = true;
      o.receiveShadow = true;
    }
  });
  models[name] = gltf;
  return gltf;
}

function place(name, x, z, rotation = 0, scale = 1) {
  const object = models[name].scene.clone(true);
  object.position.set(x, 0, z);
  object.rotation.y = rotation;
  object.scale.setScalar(scale);
  scene.add(object);
  return object;
}

function buildCity() {
  // Streets: one per row of shops, in front of it (towards the camera).
  for (let row = 0; row < ROWS; row += 1) {
    const lane = -row * 4;
    for (let col = -1; col < PER_ROW + 1; col += 1) {
      const name = col === 3 ? 'road_straight_crossing' : 'road_straight';
      place(name, col * CELL, lane, Math.PI / 2);
    }
  }
  // Plaza: paving, a fountain, trees, benches and a market stall.
  for (let x = -8; x <= -4; x += CELL) {
    for (let z = 2; z >= -10; z -= CELL) place('base', x, z);
  }
  for (let z = -2; z >= -10; z -= 4) place('base', -2, z);
  place('fountain', -6, -4, 0, 1);
  place('tree', -8, 0, 0, 0.55);
  place('tree', -8, -8, 0, 0.5);
  place('tree', -4, 1.4, 0, 0.45);
  place('bench', -6, -2.6, 0, 1.4);
  place('bench', -6, -5.4, Math.PI, 1.4);
  place('bush', -7.4, -6.6, 0, 1.2);
  place('bush', -4.6, -8.8, 0, 1.2);
  place('stall', -7.6, -10, Math.PI / 2, 0.55);
  place('lantern', -4.2, -6.4, 0, 0.5);
  place('lantern', -4.2, -1.6, 0, 0.5);
  // Street furniture: lights between shops, bins, a hydrant and two parked cars.
  for (let row = 0; row < ROWS; row += 1) {
    const lane = -row * 4;
    for (let col = 0; col < PER_ROW; col += 2) {
      place('streetlight', col * CELL + 1, lane + 1.05, Math.PI, 1.2);
    }
    place('trash_A', PER_ROW * CELL - 1.4, lane - 0.95, 0, 1.4);
    place('firehydrant', 0.9 + row * 4, lane - 0.95, 0, 1.4);
  }
  place('car_taxi', PER_ROW * CELL + 0.3, 0.5, Math.PI / 2, 1.3);
  place('car_sedan', PER_ROW * CELL + 0.3, -4.5, -Math.PI / 2, 1.3);
  place('watertower', PER_ROW * CELL + 2.2, -9, 0, 1.2);
  addBunting();
}

function addBunting() {
  const colors = ['#e5534b', '#f2a33a', '#3fa86b', '#3f8fe0', '#8b6cf0', '#f4d35e'];
  const flag = new THREE.BufferGeometry();
  flag.setAttribute('position', new THREE.Float32BufferAttribute([-0.09, 0, 0, 0.09, 0, 0, 0, -0.2, 0], 3));
  flag.computeVertexNormals();
  for (let row = 0; row < ROWS; row += 1) {
    const lane = -row * 4;
    const from = new THREE.Vector3(-1.5, 1.85, lane + 1.05);
    const to = new THREE.Vector3(PER_ROW * CELL - 0.5, 1.85, lane + 1.05);
    const points = [];
    const count = 46;
    for (let i = 0; i <= count; i += 1) {
      const t = i / count;
      const p = from.clone().lerp(to, t);
      p.y -= Math.sin(Math.PI * ((t * 4) % 1)) * 0.22; // sags between the lights
      points.push(p);
    }
    const line = new THREE.Line(
      new THREE.BufferGeometry().setFromPoints(points),
      new THREE.LineBasicMaterial({ color: '#5b4636' }),
    );
    scene.add(line);
    const flags = new THREE.InstancedMesh(
      flag,
      new THREE.MeshStandardMaterial({ side: THREE.DoubleSide, roughness: 0.9 }),
      count,
    );
    const m = new THREE.Matrix4();
    for (let i = 0; i < count; i += 1) {
      m.makeTranslation(points[i].x, points[i].y, points[i].z);
      flags.setMatrixAt(i, m);
      flags.setColorAt(i, new THREE.Color(colors[i % colors.length]));
    }
    flags.instanceMatrix.needsUpdate = true;
    scene.add(flags);
  }
}

// ------------------------------------------------------------------ buildings

function freeSlot() {
  const index = app.slots.indexOf(null);
  return index;
}

function setBuildings(list) {
  if (!renderer) {
    showFallback(list);
    return;
  }
  const wanted = new Set(list.map((b) => b.id));
  for (const [id, b] of app.buildings) {
    if (!wanted.has(id)) {
      scene.remove(b.group);
      b.sign.material.map.dispose();
      b.marker.material.map.dispose();
      app.slots[b.slot] = null;
      app.buildings.delete(id);
    }
  }
  for (const data of list) {
    const existing = app.buildings.get(data.id);
    if (existing) {
      if (existing.data.kind !== data.kind || existing.data.company !== data.company) {
        existing.sign.material.map.dispose();
        existing.sign.material.map = signTexture(data.company, data.title, data.kind);
        existing.marker.material.map.dispose();
        existing.marker.material.map = markerTexture(data.kind);
        existing.sign.material.needsUpdate = true;
        existing.marker.material.needsUpdate = true;
      }
      existing.data = data;
      continue;
    }
    const slot = freeSlot();
    if (slot < 0) continue;
    app.slots[slot] = data.id;
    const p = slotPosition(slot);
    const group = new THREE.Group();
    group.position.set(p.x, 0, p.z);
    const model = models[`building_${BUILDINGS[hash(data.id) % BUILDINGS.length]}`];
    const shop = model.scene.clone(true);
    group.add(shop);
    const box = new THREE.Box3().setFromObject(shop);
    const height = box.max.y;
    const sign = new THREE.Sprite(
      new THREE.SpriteMaterial({ map: signTexture(data.company, data.title, data.kind), transparent: true }),
    );
    sign.scale.set(1.78, 0.58, 1);
    sign.position.set(0, height + 0.5, 0.55);
    group.add(sign);
    const marker = new THREE.Sprite(
      new THREE.SpriteMaterial({ map: markerTexture(data.kind), transparent: true }),
    );
    marker.scale.set(0.46, 0.46, 1);
    marker.position.set(0, height + 1.1, 0.55);
    group.add(marker);
    scene.add(group);
    app.buildings.set(data.id, { data, group, sign, marker, slot, height, born: clock.elapsedTime });
  }
}

// ------------------------------------------------------------------ hero

const hero = {
  object: null,
  mixer: null,
  actions: {},
  current: null,
  path: [],
  target: null, // job id the hero is heading to or working at
  mode: 'idle', // idle | walking | working | celebrating
  wait: 0,
};

function play(name, { once = false, fade = 0.22 } = {}) {
  const action = hero.actions[name];
  if (!action || hero.current === action) return;
  action.reset();
  if (once) {
    action.setLoop(THREE.LoopOnce, 1);
    action.clampWhenFinished = true;
  } else {
    action.setLoop(THREE.LoopRepeat, Infinity);
  }
  action.enabled = true;
  action.fadeIn(fade).play();
  if (hero.current) hero.current.fadeOut(fade);
  hero.current = action;
}

function setupHero() {
  const gltf = models.hero;
  hero.object = gltf.scene;
  hero.object.scale.setScalar(HERO_SCALE);
  hero.object.position.copy(HOME);
  scene.add(hero.object);
  hero.mixer = new THREE.AnimationMixer(hero.object);
  for (const name of ['idle', 'walk', 'sprint', 'interact-right', 'emote-yes', 'emote-no', 'pick-up']) {
    const clip = THREE.AnimationClip.findByName(gltf.animations, name);
    if (clip) hero.actions[name] = hero.mixer.clipAction(clip);
  }
  hero.mixer.addEventListener('finished', () => {
    if (hero.mode === 'celebrating') {
      hero.mode = 'idle';
      hero.wait = 1.2;
      play('idle');
    }
  });
  play('idle');
}

function routeTo(point) {
  // Walk on the streets: to the plaza walkway, along it to the right street, then
  // along the street to the door.
  const from = hero.object.position.clone();
  const laneOf = (z) => Math.round(z / 4) * 4;
  const path = [];
  const fromLane = laneOf(from.z);
  const toLane = point.z === HOME.z ? null : laneOf(point.z + 0.62);
  if (toLane !== null && Math.abs(from.z - fromLane) < 1.2 && fromLane === toLane) {
    path.push(new THREE.Vector3(from.x, FLOOR, toLane));
  } else {
    if (from.x > LANE_X + 0.5) path.push(new THREE.Vector3(from.x, FLOOR, fromLane));
    path.push(new THREE.Vector3(LANE_X, FLOOR, from.x > LANE_X + 0.5 ? fromLane : from.z));
    if (toLane !== null) path.push(new THREE.Vector3(LANE_X, FLOOR, toLane));
  }
  if (toLane !== null) path.push(new THREE.Vector3(point.x, FLOOR, toLane));
  path.push(point.clone());
  hero.path = path;
  hero.mode = 'walking';
}

function goToJob(jobId) {
  const building = app.buildings.get(jobId);
  if (!building || !hero.object) return;
  if (hero.target === jobId && hero.mode !== 'idle') return;
  hero.target = jobId;
  routeTo(doorOf(building.slot));
}

function goHome() {
  if (!hero.object) return;
  hero.target = null;
  routeTo(HOME.clone());
}

function updateHero(dt) {
  if (!hero.object) return;
  hero.mixer.update(dt);
  if (hero.mode === 'walking') {
    const next = hero.path[0];
    if (!next) {
      if (hero.target) {
        hero.mode = 'working';
        hero.object.rotation.y = Math.PI; // face the shop
        play('interact-right');
      } else {
        hero.mode = 'idle';
        hero.object.rotation.y = 0.6;
        play('idle');
      }
      return;
    }
    const pos = hero.object.position;
    const remaining = hero.path.reduce(
      (acc, p, i) => acc + (i === 0 ? p.distanceTo(pos) : p.distanceTo(hero.path[i - 1])),
      0,
    );
    const fast = remaining > 7 && !REDUCED;
    play(fast ? 'sprint' : 'walk');
    const step = (fast ? RUN_SPEED : WALK_SPEED) * dt;
    const delta = next.clone().sub(pos);
    const distance = delta.length();
    if (distance <= step || REDUCED) {
      pos.copy(next);
      hero.path.shift();
    } else {
      pos.add(delta.multiplyScalar(step / distance));
    }
    if (distance > 0.001) {
      const angle = Math.atan2(next.x - pos.x, next.z - pos.z);
      hero.object.rotation.y = angle;
    }
  } else if (hero.mode === 'idle' && hero.wait > 0) {
    hero.wait -= dt;
    if (hero.wait <= 0 && !app.active) goHome();
  }
}

// ------------------------------------------------------------------ effects

const confetti = { mesh: null, items: [], life: 0 };

function setupConfetti() {
  const count = 140;
  const mesh = new THREE.InstancedMesh(
    new THREE.BoxGeometry(0.06, 0.06, 0.015),
    new THREE.MeshStandardMaterial({ roughness: 0.6 }),
    count,
  );
  const colors = ['#e5534b', '#f2a33a', '#3fa86b', '#3f8fe0', '#8b6cf0', '#f4d35e'];
  for (let i = 0; i < count; i += 1) {
    mesh.setColorAt(i, new THREE.Color(colors[i % colors.length]));
    confetti.items.push({ p: new THREE.Vector3(), v: new THREE.Vector3(), r: new THREE.Euler() });
  }
  mesh.visible = false;
  mesh.frustumCulled = false;
  scene.add(mesh);
  confetti.mesh = mesh;
}

function burst(at) {
  if (REDUCED || !confetti.mesh) return;
  for (const item of confetti.items) {
    item.p.set(at.x, at.y + 1.4, at.z);
    item.v.set((Math.random() - 0.5) * 3, 2.5 + Math.random() * 2.5, (Math.random() - 0.5) * 3);
    item.r.set(Math.random() * 6, Math.random() * 6, Math.random() * 6);
  }
  confetti.life = 2.2;
  confetti.mesh.visible = true;
}

function updateConfetti(dt) {
  if (confetti.life <= 0) return;
  confetti.life -= dt;
  const m = new THREE.Matrix4();
  const q = new THREE.Quaternion();
  const s = new THREE.Vector3(1, 1, 1);
  confetti.items.forEach((item, i) => {
    item.v.y -= 6 * dt;
    item.v.multiplyScalar(0.985);
    item.p.addScaledVector(item.v, dt);
    item.r.x += dt * 6;
    item.r.y += dt * 4;
    q.setFromEuler(item.r);
    m.compose(item.p, q, s);
    confetti.mesh.setMatrixAt(i, m);
  });
  confetti.mesh.instanceMatrix.needsUpdate = true;
  if (confetti.life <= 0) confetti.mesh.visible = false;
}

let toastTimer = 0;
function toast(text) {
  const el = $('toast');
  el.textContent = text;
  el.classList.remove('hidden');
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => el.classList.add('hidden'), 2600);
}

// ------------------------------------------------------------------ HUD

function companyOf(jobId) {
  const b = app.buildings.get(jobId);
  return b ? b.data.company : '';
}

function renderQuest() {
  const q = app.quest;
  const title = $('quest-title');
  const list = $('quest-steps');
  list.replaceChildren();
  const b = q.job ? app.buildings.get(q.job) : null;
  title.textContent = b ? `${b.data.company} · ${b.data.title}` : 'Waiting for the next job';
  if (!q.job) return;
  let reached = -1;
  QUEST.forEach((step, i) => {
    if (q.steps[step.key]) reached = i;
  });
  QUEST.forEach((step, i) => {
    const item = document.createElement('li');
    const state = q.steps[step.key] || (i < reached ? 'done' : 'todo');
    item.className = `step ${state}`;
    let text = step.label;
    if (step.key === 'tailor' && q.score !== null) text += ` · ATS ${Math.round(q.score)}%`;
    if (step.key === 'apply' && q.lastAction && state === 'doing') text += ` · ${q.lastAction}`;
    if (step.key === 'result' && q.result) text = q.result;
    item.textContent = text;
    list.append(item);
  });
}

function addFeed(ev) {
  const company = companyOf(ev.job);
  app.feed.unshift({ label: ev.label, company, at: ev.at });
  app.feed = app.feed.slice(0, 8);
  const list = $('feed');
  list.replaceChildren();
  for (const entry of app.feed) {
    const item = document.createElement('li');
    const when = document.createElement('time');
    when.textContent = new Date(entry.at).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' });
    const what = document.createElement('span');
    what.textContent = entry.company ? `${entry.company}: ${entry.label}` : entry.label;
    item.append(when, what);
    list.append(item);
  }
}

let bubbleText = '';
function say(text) {
  bubbleText = text;
  const el = $('bubble');
  el.textContent = text;
  el.classList.toggle('hidden', !text);
}

function setCounts(counts) {
  const applied = counts.applied || 0;
  $('c-applied').textContent = String(applied);
  $('c-needs').textContent = String(counts.needs_you || 0);
  $('c-queued').textContent = String(counts.queued || 0);
  const level = 1 + Math.floor(applied / 5);
  $('level').textContent = `Lv ${level}`;
  const progress = ((applied % 5) / 5) * 100;
  $('xp').style.width = `${progress}%`;
  $('xp').parentElement.setAttribute('aria-valuenow', String(Math.round(progress)));
}

// ------------------------------------------------------------------ events

function startQuest(jobId) {
  if (app.quest.job === jobId) return;
  app.quest = { job: jobId, steps: {}, score: null, lastAction: '', result: '' };
}

function onEvent(ev) {
  addFeed(ev);
  if (!ev.job) return;
  if (ev.kind !== 'done') {
    startQuest(ev.job);
    app.active = ev.job;
    goToJob(ev.job);
  }
  if (app.quest.job === ev.job) {
    const key = stepFor(ev);
    if (key) {
      for (const step of QUEST) {
        if (step.key === key) break;
        if (app.quest.steps[step.key] !== 'done') app.quest.steps[step.key] = 'done';
      }
      app.quest.steps[key] = ev.status === 'failed' ? 'failed' : ev.status === 'ok' && key !== 'apply' ? 'done' : 'doing';
    }
    if (ev.score !== null && ev.score !== undefined) app.quest.score = Math.max(app.quest.score || 0, ev.score);
    if (ev.kind === 'action') app.quest.lastAction = ev.label;
    say(ev.label);
  }
  if (ev.kind === 'done') {
    const b = app.buildings.get(ev.job);
    const submitted = ev.status === 'submitted' || ev.status === 'submitted_unplanned';
    if (app.quest.job === ev.job) {
      app.quest.steps.result = submitted ? 'done' : 'failed';
      app.quest.result = ev.label;
    }
    if (submitted) {
      if (b) burst(b.group.position.clone().add(new THREE.Vector3(0, b.height * 0.5, 1)));
      toast(`+1 Applied · ${companyOf(ev.job)}`);
      if (hero.object) {
        hero.mode = 'celebrating';
        play('emote-yes', { once: true });
      }
    } else if (hero.object) {
      hero.mode = 'celebrating';
      play('emote-no', { once: true });
    }
    if (app.active === ev.job) app.active = null;
    window.setTimeout(() => say(''), 3500);
  }
  renderQuest();
}

// ------------------------------------------------------------------ polling

function applyState(state) {
  setCounts(state.counts || {});
  setBuildings(state.buildings || []);
  for (const ev of state.events || []) onEvent(ev);
  app.seq = state.seq || app.seq;
  if (state.active && state.active !== app.active) {
    app.active = state.active;
    startQuest(state.active);
    goToJob(state.active);
    renderQuest();
  }
  if (!state.active && app.active && !(state.events || []).length) {
    app.active = null;
  }
  if (!app.active && hero.mode === 'idle' && hero.target) goHome();
  $('status').textContent = app.active
    ? `Working on ${companyOf(app.active)}`
    : state.live === false
      ? 'Showing job states only'
      : 'Idle: waiting for the next run';
}

async function poll() {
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
    app.live = state;
    applyState(state);
  } catch {
    $('status').textContent = 'Cannot reach the engine; retrying…';
  }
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
  ['demo-1', 'stage', 'posting_check', 'ok', 'Checking the job is still open'],
  ['demo-1', 'stage', 'jd_extract', 'ok', 'Reading the job description'],
  ['demo-1', 'stage', 'ats_round_1', 'ok', 'Tailoring the resume (round 1): ATS score 81%', 81],
  ['demo-1', 'stage', 'ats_round_2', 'ok', 'Tailoring the resume (round 2): ATS score 93%', 93],
  ['demo-1', 'stage', 'ats_render', 'ok', 'Making the resume PDF'],
  ['demo-1', 'action', 'goto', 'ok', 'Opening careers.globex.example'],
  ['demo-1', 'action', 'type', 'ok', 'Typing an answer'],
  ['demo-1', 'action', 'upload', 'ok', 'Uploading the resume'],
  ['demo-1', 'action', 'fill_otp', 'ok', 'Entering the one-time code'],
  ['demo-1', 'action', 'submit_application', 'ok', 'Submitting the application'],
  ['demo-1', 'done', 'job', 'submitted', 'Applied!'],
  ['demo-3', 'stage', 'posting_check', 'ok', 'Checking the job is still open'],
  ['demo-3', 'stage', 'jd_extract', 'ok', 'Reading the job description'],
  ['demo-3', 'stage', 'ats_round_1', 'ok', 'Tailoring the resume (round 1): ATS score 90%', 90],
  ['demo-3', 'action', 'goto', 'ok', 'Opening jobs.acme.example'],
  ['demo-3', 'action', 'select', 'ok', 'Choosing an option'],
  ['demo-3', 'done', 'job', 'parked', 'Parked: this one needs you'],
];

function setKind(jobId, kind) {
  const list = [...app.buildings.values()].map((x) => (x.data.id === jobId ? { ...x.data, kind } : x.data));
  setBuildings(list);
}

async function playDemo() {
  if (app.demo || !renderer) return;
  app.demo = true;
  $('demo').disabled = true;
  $('status').textContent = 'Demo: made-up companies, nothing is sent';
  document.body.classList.add('demo');
  app.seq = 0;
  setBuildings(DEMO_JOBS.map(([id, company, title, kind]) => ({ id, company, title, kind, park: '' })));
  setCounts({ applied: 3, needs_you: 1, queued: 3 });
  let seq = 0;
  let wait = 0;
  for (const [job, kind, name, status, label, score] of DEMO_STEPS) {
    seq += 1;
    const isFirstOfJob = kind === 'stage' && name === 'posting_check';
    await new Promise((resolve) => {
      window.setTimeout(resolve, isFirstOfJob ? (wait ? 3500 : 400) : 1500);
    });
    wait += 1;
    if (isFirstOfJob) setKind(job, 'working');
    onEvent({ seq, at: new Date().toISOString(), job, kind, name, status, host: '', score: score ?? null, label });
    if (kind === 'done') {
      setKind(job, status === 'submitted' ? 'applied' : 'parked');
      window.setTimeout(goHome, 2500);
    }
  }
  await new Promise((resolve) => {
    window.setTimeout(resolve, 5000);
  });
  app.demo = false;
  document.body.classList.remove('demo');
  $('demo').disabled = false;
  app.quest = { job: null, steps: {}, score: null, lastAction: '', result: '' };
  app.feed = [];
  $('feed').replaceChildren();
  say('');
  renderQuest();
  app.seq = 0;
  setBuildings([]);
  await poll();
}

// ------------------------------------------------------------------ frame loop

const clock = new THREE.Clock();
const bubbleAnchor = new THREE.Vector3();

// A glowing ring under the character, and a pulsing one at the door being worked on.
const heroRing = new THREE.Mesh(
  new THREE.RingGeometry(0.3, 0.42, 40),
  new THREE.MeshBasicMaterial({ color: '#f2a33a', transparent: true, opacity: 0.9 }),
);
heroRing.rotation.x = -Math.PI / 2;
scene.add(heroRing);
const doorRing = new THREE.Mesh(
  new THREE.RingGeometry(0.55, 0.7, 48),
  new THREE.MeshBasicMaterial({ color: '#f4d35e', transparent: true, opacity: 0.75 }),
);
doorRing.rotation.x = -Math.PI / 2;
doorRing.visible = false;
scene.add(doorRing);

function resize() {
  if (!renderer) return;
  const width = window.innerWidth;
  const height = window.innerHeight;
  renderer.setSize(width, height);
  const aspect = width / height;
  const view = (width < 700 ? 11 : 8.5) / zoom;
  camera.left = (-view * aspect) / 2;
  camera.right = (view * aspect) / 2;
  camera.top = view / 2;
  camera.bottom = -view / 2;
  camera.updateProjectionMatrix();
}

function frame() {
  const dt = Math.min(clock.getDelta(), 0.05);
  updateHero(dt);
  updateConfetti(dt);
  const t = clock.elapsedTime;
  for (const b of app.buildings.values()) {
    const bob = REDUCED ? 0 : Math.sin(t * 2.4 + b.slot) * 0.06;
    b.marker.position.y = b.height + 1.1 + bob;
    const grow = Math.min(1, (t - b.born) * 2.5);
    b.group.scale.setScalar(REDUCED ? 1 : 0.6 + 0.4 * grow);
  }
  if (hero.object) {
    const follow = hero.object.position;
    cameraTarget.lerp(new THREE.Vector3(follow.x, 0, follow.z), REDUCED ? 1 : Math.min(1, dt * 2.2));
    heroRing.position.set(follow.x, FLOOR + 0.02, follow.z);
  }
  const working = app.active ? app.buildings.get(app.active) : null;
  doorRing.visible = Boolean(working);
  if (working) {
    const door = doorOf(working.slot);
    doorRing.position.set(door.x, FLOOR + 0.025, door.z + 0.05);
    const pulse = REDUCED ? 1 : 1 + Math.sin(t * 4) * 0.12;
    doorRing.scale.setScalar(pulse);
  }
  camera.position.copy(cameraTarget).add(CAMERA_OFFSET);
  camera.lookAt(cameraTarget);
  sun.position.copy(cameraTarget).add(new THREE.Vector3(7, 14, 5));
  sun.target.position.copy(cameraTarget);
  renderer.render(scene, camera);
  if (bubbleText && hero.object) {
    bubbleAnchor.copy(hero.object.position).add(new THREE.Vector3(0, 0.95, 0)).project(camera);
    const el = $('bubble');
    el.style.left = `${((bubbleAnchor.x + 1) / 2) * window.innerWidth}px`;
    el.style.top = `${((1 - bubbleAnchor.y) / 2) * window.innerHeight}px`;
  }
  window.requestAnimationFrame(frame);
}

// ------------------------------------------------------------------ start

async function start() {
  $('demo').addEventListener('click', () => {
    playDemo();
  });
  if (!webglWorks()) {
    $('demo').disabled = true;
    await poll();
    showFallback(app.live ? app.live.buildings : []);
    window.setInterval(poll, POLL_MS);
    return;
  }
  renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  $('stage').append(renderer.domElement);
  resize();
  window.addEventListener('resize', resize);
  renderer.domElement.addEventListener(
    'wheel',
    (event) => {
      event.preventDefault();
      zoom = Math.min(2.2, Math.max(0.55, zoom * (event.deltaY > 0 ? 0.9 : 1.1)));
      resize();
    },
    { passive: false },
  );
  $('status').textContent = 'Building the city…';
  const city = '/static/live/models/city/';
  const town = '/static/live/models/town/';
  const jobs = [
    ...BUILDINGS.map((l) => load(`building_${l}`, `${city}building_${l}.gltf`)),
    ...['base', 'road_straight', 'road_straight_crossing', 'streetlight', 'bench', 'bush', 'trash_A', 'firehydrant', 'car_taxi', 'car_sedan', 'watertower'].map((n) =>
      load(n, `${city}${n}.gltf`),
    ),
    load('fountain', `${town}fountain-round.glb`),
    load('tree', `${town}tree.glb`),
    load('lantern', `${town}lantern.glb`),
    load('stall', `${town}stall-red.glb`),
    load('hero', '/static/live/models/hero/character-female-b.glb'),
  ];
  try {
    await Promise.all(jobs);
  } catch {
    renderer.domElement.remove();
    renderer = null;
    await poll();
    showFallback(app.live ? app.live.buildings : []);
    window.setInterval(poll, POLL_MS);
    return;
  }
  buildCity();
  setupHero();
  setupConfetti();
  window.requestAnimationFrame(frame);
  await poll();
  window.setInterval(poll, POLL_MS);
}

start();
