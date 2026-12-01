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
const WALK_SPEED = 1.15; // an unhurried stroll between shops
const RUN_SPEED = 2.6; // only to catch up with a long backlog of steps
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
  demoEnding: false,
  live: null, // the last server state, kept while a demo plays
  feed: [],
  queue: [], // steps waiting to be shown, oldest first
  history: [], // every step seen on this page (for "Replay last run")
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
  facing: 0,
};

function play(name, { once = false, fade = 0.3 } = {}) {
  const action = hero.actions[name];
  if (!action || (hero.current === action && !once)) return;
  action.reset();
  if (once) {
    action.setLoop(THREE.LoopOnce, 1);
    action.clampWhenFinished = true;
  } else {
    action.setLoop(THREE.LoopRepeat, Infinity);
  }
  action.enabled = true;
  action.fadeIn(fade).play();
  if (hero.current && hero.current !== action) hero.current.fadeOut(fade);
  hero.current = action;
}

function setupHero() {
  const gltf = models.hero;
  hero.object = gltf.scene;
  hero.object.scale.setScalar(HERO_SCALE);
  hero.object.position.copy(HOME);
  scene.add(hero.object);
  hero.mixer = new THREE.AnimationMixer(hero.object);
  const clips = [
    'idle',
    'walk',
    'sprint',
    'jump',
    'interact-right',
    'interact-left',
    'emote-yes',
    'emote-no',
    'pick-up',
  ];
  for (const name of clips) {
    const clip = THREE.AnimationClip.findByName(gltf.animations, name);
    if (clip) hero.actions[name] = hero.mixer.clipAction(clip);
  }
  hero.mixer.addEventListener('finished', () => {
    if (hero.mode === 'celebrating') {
      hero.mode = 'idle';
      hero.wait = 1.6;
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
  if (!building || !hero.object) return false;
  if (hero.target === jobId && hero.mode !== 'idle') return true;
  hero.target = jobId;
  routeTo(doorOf(building.slot));
  return true;
}

function goHome() {
  if (!hero.object) return;
  hero.target = null;
  routeTo(HOME.clone());
}

function turnTowards(angle, dt) {
  let diff = angle - hero.facing;
  diff = Math.atan2(Math.sin(diff), Math.cos(diff));
  hero.facing += REDUCED ? diff : diff * Math.min(1, dt * 8);
  hero.object.rotation.y = hero.facing;
}

function updateHero(dt) {
  if (!hero.object) return;
  hero.mixer.update(dt);
  if (hero.mode === 'walking') {
    const next = hero.path[0];
    if (!next) {
      if (hero.target) {
        hero.mode = 'working';
        play('interact-right');
      } else {
        hero.mode = 'idle';
        play('idle');
      }
      return;
    }
    const pos = hero.object.position;
    const hurry = behind() > 25 && !REDUCED;
    play(hurry ? 'sprint' : 'walk');
    const step = (hurry ? RUN_SPEED : WALK_SPEED) * SPEED_FACTOR[app.speed] * dt;
    const delta = next.clone().sub(pos);
    const distance = delta.length();
    if (distance <= step || REDUCED) {
      pos.copy(next);
      hero.path.shift();
    } else {
      pos.add(delta.multiplyScalar(step / distance));
    }
    if (distance > 0.001) turnTowards(Math.atan2(next.x - pos.x, next.z - pos.z), dt);
  } else if (hero.mode === 'working') {
    turnTowards(Math.PI, dt); // face the shop
  } else if (hero.mode === 'idle') {
    turnTowards(0.6, dt);
    if (hero.wait > 0) {
      hero.wait -= dt;
      if (hero.wait <= 0 && !app.queue.length && hero.target) goHome();
    }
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
  confetti.life = 2.6;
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

// Sparkles around the hero while it works, like a game's "busy" effect.
const sparkles = { points: null, seeds: [] };

function setupSparkles() {
  const count = 18;
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(count * 3), 3));
  const material = new THREE.PointsMaterial({
    color: '#f4d35e',
    size: 0.09,
    transparent: true,
    opacity: 0.9,
    depthWrite: false,
  });
  sparkles.points = new THREE.Points(geometry, material);
  sparkles.points.visible = false;
  sparkles.points.frustumCulled = false;
  for (let i = 0; i < count; i += 1) sparkles.seeds.push(Math.random() * Math.PI * 2);
  scene.add(sparkles.points);
}

function updateSparkles(t) {
  const on = hero.object && hero.mode === 'working' && !REDUCED;
  sparkles.points.visible = Boolean(on);
  if (!on) return;
  const p = hero.object.position;
  const positions = sparkles.points.geometry.attributes.position;
  sparkles.seeds.forEach((seed, i) => {
    const a = seed + t * (1.2 + (i % 3) * 0.4);
    const r = 0.42 + 0.1 * Math.sin(t * 3 + seed);
    const y = 0.35 + ((t * 0.6 + seed) % 1) * 0.8;
    positions.setXYZ(i, p.x + Math.cos(a) * r, p.y + y, p.z + Math.sin(a) * r);
  });
  positions.needsUpdate = true;
}

// Floating "+XP" numbers over the hero.
const pops = [];

function popText(text, color) {
  if (!hero.object) return;
  const canvas = document.createElement('canvas');
  canvas.width = 256;
  canvas.height = 96;
  const ctx = canvas.getContext('2d');
  ctx.font = '900 56px system-ui, -apple-system, Segoe UI, sans-serif';
  ctx.textAlign = 'center';
  ctx.textBaseline = 'middle';
  ctx.lineWidth = 10;
  ctx.strokeStyle = 'rgba(43, 33, 24, 0.85)';
  ctx.strokeText(text, 128, 50);
  ctx.fillStyle = color;
  ctx.fillText(text, 128, 50);
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: texture, transparent: true, depthTest: false }));
  sprite.scale.set(1.1, 0.41, 1);
  sprite.position.copy(hero.object.position).add(new THREE.Vector3(0.35, 1.05, 0));
  sprite.renderOrder = 10;
  scene.add(sprite);
  pops.push({ sprite, life: 1.6 });
}

function updatePops(dt) {
  for (let i = pops.length - 1; i >= 0; i -= 1) {
    const pop = pops[i];
    pop.life -= dt;
    pop.sprite.position.y += dt * (REDUCED ? 0 : 0.55);
    pop.sprite.material.opacity = Math.max(0, Math.min(1, pop.life / 0.6));
    if (pop.life <= 0) {
      scene.remove(pop.sprite);
      pop.sprite.material.map.dispose();
      pop.sprite.material.dispose();
      pops.splice(i, 1);
    }
  }
}

// A game-style progress bar over the shop being worked on: one segment per step.
const progressBar = { sprite: null, canvas: null, texture: null, job: null };

function setupProgressBar() {
  progressBar.canvas = document.createElement('canvas');
  progressBar.canvas.width = 512;
  progressBar.canvas.height = 128;
  progressBar.texture = new THREE.CanvasTexture(progressBar.canvas);
  progressBar.texture.colorSpace = THREE.SRGBColorSpace;
  progressBar.sprite = new THREE.Sprite(
    new THREE.SpriteMaterial({ map: progressBar.texture, transparent: true, depthTest: false }),
  );
  progressBar.sprite.scale.set(1.7, 0.42, 1);
  progressBar.sprite.renderOrder = 9;
  progressBar.sprite.visible = false;
  scene.add(progressBar.sprite);
}

function drawProgressBar() {
  const q = app.quest;
  const b = q.job ? app.buildings.get(q.job) : null;
  progressBar.sprite.visible = Boolean(b);
  if (!b) return;
  const ctx = progressBar.canvas.getContext('2d');
  ctx.clearRect(0, 0, 512, 128);
  ctx.fillStyle = 'rgba(33, 26, 22, 0.88)';
  roundRect(ctx, 8, 8, 496, 112, 24);
  ctx.fill();
  const current = QUEST.find((s) => q.steps[s.key] === 'doing') || QUEST.find((s) => !q.steps[s.key]);
  const done = QUEST.filter((s) => q.steps[s.key] === 'done').length;
  ctx.fillStyle = '#fff7ec';
  ctx.font = '800 30px system-ui, -apple-system, Segoe UI, sans-serif';
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  let label = q.result || (current ? current.label : 'Done');
  if (current && current.key === 'tailor' && q.score !== null) label = `${label} · ATS ${Math.round(q.score)}%`;
  ctx.fillText(fitText(ctx, label, 380, 30, 800), 28, 42);
  ctx.textAlign = 'right';
  ctx.fillStyle = '#f4d35e';
  ctx.fillText(`${done}/${QUEST.length}`, 486, 42);
  const gap = 8;
  const width = (456 - gap * (QUEST.length - 1)) / QUEST.length;
  QUEST.forEach((s, i) => {
    const state = q.steps[s.key];
    ctx.fillStyle =
      state === 'done' ? '#3fa86b' : state === 'doing' ? '#f2a33a' : state === 'failed' ? '#e5534b' : 'rgba(255,255,255,0.18)';
    roundRect(ctx, 28 + i * (width + gap), 74, width, 26, 10);
    ctx.fill();
  });
  progressBar.texture.needsUpdate = true;
  progressBar.job = q.job;
}

function placeProgressBar(t) {
  // Like a game's casting bar: over the hero's head, above the speech bubble.
  if (!progressBar.job || !hero.object) return;
  const bob = REDUCED ? 0 : Math.sin(t * 2) * 0.02;
  progressBar.sprite.position.copy(hero.object.position).add(new THREE.Vector3(0, 1.78 + bob, 0));
}

let toastTimer = 0;
function toast(text, kind = 'good') {
  const el = $('toast');
  el.textContent = text;
  el.className = `toast ${kind}`;
  window.clearTimeout(toastTimer);
  toastTimer = window.setTimeout(() => el.classList.add('hidden'), 2800);
}

// ------------------------------------------------------------------ HUD

function companyOf(jobId) {
  const b = app.buildings.get(jobId);
  return b ? b.data.company : app.names.get(jobId) || '';
}

function renderQuest() {
  const q = app.quest;
  const title = $('quest-title');
  const list = $('quest-steps');
  list.replaceChildren();
  const b = q.job ? app.buildings.get(q.job) : null;
  title.textContent = b ? `${b.data.company} · ${b.data.title}` : 'Waiting for the next job';
  if (q.job) {
    QUEST.forEach((step) => {
      const item = document.createElement('li');
      const state = q.steps[step.key] || 'todo';
      item.className = `step ${state}`;
      let text = step.label;
      if (step.key === 'tailor' && q.score !== null) text += ` · ATS ${Math.round(q.score)}%`;
      if (step.key === 'apply' && q.lastAction && state === 'doing') text += ` · ${q.lastAction}`;
      if (step.key === 'result' && q.result) text = q.result;
      item.textContent = text;
      list.append(item);
    });
  }
  if (progressBar.sprite) drawProgressBar();
}

function addFeed(ev) {
  const company = ev.company || companyOf(ev.job);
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

const XP_PER_LEVEL = 500;

function renderXp() {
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

function setCounts(counts) {
  app.applied = counts.applied || 0;
  $('c-applied').textContent = String(app.applied);
  $('c-needs').textContent = String(counts.needs_you || 0);
  $('c-queued').textContent = String(counts.queued || 0);
  renderXp();
}

function gainXp(amount) {
  if (!amount) return;
  app.bonusXp += amount;
  popText(`+${amount} XP`, '#f4d35e');
  renderXp();
}

// ------------------------------------------------------------------ the director

// Steps arrive in bursts; the director shows them one at a time at a game's pace:
// the hero first walks to the job's shop, then each step plays for a while.
const SPEEDS = { slow: 4.4, normal: 2.8, fast: 1.4 }; // seconds a step stays on screen
const SPEED_FACTOR = { slow: 0.75, normal: 1, fast: 1.5 }; // walking speed
const XP = { check: 5, read: 10, tailor: 15, pdf: 10, apply: 5 };
const STALE_MS = 3 * 60 * 1000; // older steps on load are history, not replayed

function enqueue(ev, { remember = true } = {}) {
  if (remember) {
    app.history.push(ev);
    if (app.history.length > 200) app.history.shift();
    $('replay').disabled = !app.history.length || app.demo;
  }
  app.queue.push(ev);
}

function behind() {
  // Only a live run can fall behind; a demo or a replay plays every step at its pace.
  return app.demo || app.replaying ? 0 : app.queue.length;
}

function stepSeconds(ev) {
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
    if (ev.name === 'type' || ev.name === 'select' || ev.name === 'choose' || ev.name === 'check') {
      return app.flip ? 'interact-left' : 'interact-right';
    }
    return 'interact-right';
  }
  if (step === 'tailor' || step === 'pdf') return 'pick-up';
  if (step === 'read') return 'interact-left';
  return 'interact-right';
}

function startQuest(jobId) {
  if (app.quest.job === jobId) return;
  app.quest = { job: jobId, steps: {}, score: null, lastAction: '', result: '' };
}

function showEvent(ev) {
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
  if (ev.kind === 'done') {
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
  renderQuest();
}

function direct(dt) {
  if (app.stepLeft > 0) {
    app.stepLeft -= dt;
    return;
  }
  let ev = app.queue[0];
  if (!ev) {
    if (app.demo && !app.demoEnding) endDemo();
    return;
  }
  // A job's steps play at its shop: walk there first.
  if (ev.job && ev.kind !== 'done' && hero.object && app.buildings.has(ev.job)) {
    if (hero.target !== ev.job) {
      startQuest(ev.job);
      app.active = ev.job;
      renderQuest();
      say(`On my way to ${companyOf(ev.job)}`);
      goToJob(ev.job);
      return;
    }
    if (hero.mode === 'walking') return;
    if (hero.mode === 'idle') {
      hero.mode = 'working';
      play('interact-right');
    }
  }
  if (hero.mode === 'walking') return;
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

function updateStatus() {
  const waiting = app.queue.length;
  let text;
  if (app.demo) text = 'Demo: made-up companies, nothing is sent';
  else if (app.replaying && waiting) text = `Replaying the last run · ${waiting} steps to go`;
  else if (app.active) text = `Working on ${companyOf(app.active)}${waiting ? ` · ${waiting} steps queued` : ''}`;
  else if (app.serverActive) text = `Working on ${companyOf(app.serverActive)}`;
  else if (app.live && app.live.live === false) text = 'Showing job states only';
  else text = 'Idle: waiting for the next run';
  if (app.replaying && !waiting) app.replaying = false;
  $('status').textContent = text;
}

// ------------------------------------------------------------------ polling

function applyState(state, { first = false } = {}) {
  if (!app.demo) {
    setCounts(state.counts || {});
    setBuildings(state.buildings || []);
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
  if (!app.queue.length && app.serverActive && hero.mode === 'idle' && hero.target !== app.serverActive) {
    startQuest(app.serverActive);
    app.active = app.serverActive;
    renderQuest();
    goToJob(app.serverActive);
  }
  updateStatus();
}

let firstPoll = true;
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

function replay() {
  if (app.demo || !app.history.length) return;
  // The last run: the newest steps, back to a gap of 15 minutes, at most 80.
  const steps = [];
  for (let i = app.history.length - 1; i >= 0 && steps.length < 80; i -= 1) {
    const ev = app.history[i];
    const next = steps[0];
    if (next && Date.parse(next.at) - Date.parse(ev.at) > 15 * 60 * 1000) break;
    steps.unshift(ev);
  }
  app.queue = [];
  app.stepLeft = 0;
  app.replaying = true;
  app.quest = { job: null, steps: {}, score: null, lastAction: '', result: '' };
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
  ['demo-3', 'stage', 'posting_check', 'started', 'Checking the job is still open'],
  ['demo-3', 'stage', 'jd_extract', 'started', 'Reading the job description'],
  ['demo-3', 'stage', 'ats_round_1', 'ok', 'Tailoring the resume (round 1): ATS score 90%', 90],
  ['demo-3', 'action', 'goto', 'ok', 'Opening jobs.acme.example'],
  ['demo-3', 'action', 'select', 'ok', 'Choosing an option'],
  ['demo-3', 'done', 'job', 'parked', 'Parked: this one needs you'],
];

function setKind(jobId, kind) {
  const list = [...app.buildings.values()].map((x) => (x.data.id === jobId ? { ...x.data, kind } : x.data));
  setBuildings(list);
}

function playDemo() {
  if (app.demo || !renderer) return;
  app.demo = true;
  app.demoEnding = false;
  $('demo').disabled = true;
  $('replay').disabled = true;
  document.body.classList.add('demo');
  app.queue = [];
  app.stepLeft = 0;
  app.quest = { job: null, steps: {}, score: null, lastAction: '', result: '' };
  app.saved = { applied: app.applied, bonusXp: app.bonusXp };
  setBuildings(DEMO_JOBS.map(([id, company, title, kind]) => ({ id, company, title, kind, park: '' })));
  setCounts({ applied: 3, needs_you: 1, queued: 3 });
  DEMO_STEPS.forEach(([job, kind, name, status, label, score], i) => {
    enqueue(
      { seq: i + 1, at: new Date().toISOString(), job, kind, name, status, host: '', score: score ?? null, label },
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
    app.quest = { job: null, steps: {}, score: null, lastAction: '', result: '' };
    app.feed = [];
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
    setBuildings([]);
    await poll();
  }, 4500);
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

let autoZoom = 1;

function project() {
  if (!renderer) return;
  const width = window.innerWidth;
  const height = window.innerHeight;
  const aspect = width / height;
  const view = (width < 700 ? 11 : 8.5) / (zoom * autoZoom);
  camera.left = (-view * aspect) / 2;
  camera.right = (view * aspect) / 2;
  camera.top = view / 2;
  camera.bottom = -view / 2;
  camera.updateProjectionMatrix();
}

function resize() {
  if (!renderer) return;
  renderer.setSize(window.innerWidth, window.innerHeight);
  project();
}

function frame() {
  const dt = Math.min(clock.getDelta(), 0.05);
  direct(dt);
  updateHero(dt);
  updateConfetti(dt);
  updatePops(dt);
  const t = clock.elapsedTime;
  updateSparkles(t);
  placeProgressBar(t);
  for (const b of app.buildings.values()) {
    const bob = REDUCED ? 0 : Math.sin(t * 2.4 + b.slot) * 0.06;
    b.marker.position.y = b.height + 1.1 + bob;
    const grow = Math.min(1, (t - b.born) * 2.5);
    b.group.scale.setScalar(REDUCED ? 1 : 0.6 + 0.4 * grow);
  }
  // The camera eases in while the hero works and back out while it walks.
  const wanted = hero.mode === 'working' || hero.mode === 'celebrating' ? 1.3 : hero.mode === 'walking' ? 1.0 : 0.92;
  if (Math.abs(wanted - autoZoom) > 0.002) {
    autoZoom += REDUCED ? wanted - autoZoom : (wanted - autoZoom) * Math.min(1, dt * 1.2);
    project();
  }
  if (hero.object) {
    const follow = hero.object.position;
    cameraTarget.lerp(new THREE.Vector3(follow.x, 0, follow.z), REDUCED ? 1 : Math.min(1, dt * 1.6));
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

function setSpeed(speed) {
  app.speed = speed;
  for (const button of document.querySelectorAll('[data-speed]')) {
    button.setAttribute('aria-pressed', String(button.dataset.speed === speed));
  }
  try {
    window.localStorage.setItem('snoozehire.live.speed', speed);
  } catch {
    // storage may be blocked; the choice still holds for this visit
  }
}

async function start() {
  $('demo').addEventListener('click', playDemo);
  $('replay').addEventListener('click', replay);
  for (const button of document.querySelectorAll('[data-speed]')) {
    button.addEventListener('click', () => setSpeed(button.dataset.speed));
  }
  let saved = 'normal';
  try {
    saved = window.localStorage.getItem('snoozehire.live.speed') || 'normal';
  } catch {
    saved = 'normal';
  }
  setSpeed(SPEEDS[saved] ? saved : 'normal');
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
      project();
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
  setupSparkles();
  setupProgressBar();
  window.requestAnimationFrame(frame);
  await poll();
  window.setInterval(poll, POLL_MS);
  // /live?demo=1 starts the demo at once (a link that "plays").
  if (new URLSearchParams(window.location.search).get('demo') === '1') {
    window.setTimeout(playDemo, 1200);
  }
}

start();
