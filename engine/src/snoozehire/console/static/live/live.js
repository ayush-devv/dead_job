// SnoozeHire live view: the engine at work as a small, living isometric 3D city.
//
// Each job is a shop with the company's name on its sign. "Claude" (a small character)
// walks from the plaza to the job being worked on and shows each step in a speech
// bubble and the quest log: checking the posting, reading the job, tailoring the
// resume, opening the site, filling the form, entering a code, submitting. Between runs
// the town lives on: day and night follow the clock, cars drive, people stroll, birds
// scatter, a pigeon brings the mail, new jobs are built as shops. Click a shop for its
// card (and the actions Needs attention offers), Claude for its status and Run now, the
// mailbox for today's mail. Drag, zoom, turn (Q/E) and fly (double-click) around.
//
// Data: GET /live/state?after=<seq> (the member's jobs and the engine's step names,
// never typed values). Company and job names come from postings: they are only ever set
// with textContent or drawn on a canvas, never inserted as markup.
//
// Modules: core (state, helpers), world (city, time of day, ambient life), shops,
// hero, townsfolk, traffic, effects, hud, director (steps, polling, demo), interact
// (camera, picking) and panels (cards and actions).
//
// Assets (CC0): KayKit City Builder Bits, Kenney Mini Characters and Fantasy Town Kit.

import { GLTFLoader } from '/static/live/vendor/three/addons/loaders/GLTFLoader.js';

import { $, FLOOR, KIND_STYLE, REDUCED, SPEEDS, THREE, app, camera, clock, doorOf, models, scene, stage } from './core.js';
import { direct, playDemo, poll, replay, startPolling } from './director.js';
import { setupConfetti, setupProgressBar, setupSparkles, updateEffects } from './effects.js';
import { hero, setupHero, updateHero } from './hero.js';
import { bubble } from './hud.js';
import { project, setOpeners, setupInteraction, updateCamera } from './interact.js';
import { closePanel, openClaude, openJob, openMailbox, refreshPanel, setupPanels } from './panels.js';
import { layoutLabels, updateShops } from './shops.js';
import { TOWNSFOLK, setupTownsfolk, updateTownsfolk, walkerPositions } from './townsfolk.js';
import { setWalkers, setupTraffic, updateTraffic } from './traffic.js';
import { buildCity, updateWorld } from './world.js';

const BUILDING_NAMES = ['A', 'B', 'C', 'D', 'E', 'F', 'G', 'H'].map((l) => `building_${l}`);
const CITY_PROPS = [
  'base',
  'road_straight',
  'road_straight_crossing',
  'streetlight',
  'bench',
  'bush',
  'trash_A',
  'firehydrant',
  'car_taxi',
  'car_sedan',
  'watertower',
];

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

// ------------------------------------------------------------------ loading

const loader = new GLTFLoader();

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

function loadAll() {
  const city = '/static/live/models/city/';
  const town = '/static/live/models/town/';
  const people = '/static/live/models/hero/';
  return Promise.all([
    ...BUILDING_NAMES.map((n) => load(n, `${city}${n}.gltf`)),
    ...CITY_PROPS.map((n) => load(n, `${city}${n}.gltf`)),
    load('fountain', `${town}fountain-round.glb`),
    load('tree', `${town}tree.glb`),
    load('lantern', `${town}lantern.glb`),
    load('stall', `${town}stall-red.glb`),
    load('hero', `${people}character-female-b.glb`),
    // Townsfolk are optional: the town is quieter without them, never broken.
    ...TOWNSFOLK.map((n) => load(n, `${people}${n}.glb`).catch(() => null)),
  ]);
}

// ------------------------------------------------------------------ rings and the frame

// A glowing ring under Claude, and a pulsing one at the door being worked on.
const heroRing = new THREE.Mesh(
  new THREE.RingGeometry(0.3, 0.42, 40),
  new THREE.MeshBasicMaterial({ color: '#f2a33a', transparent: true, opacity: 0.9 }),
);
heroRing.rotation.x = -Math.PI / 2;
heroRing.raycast = () => {};
scene.add(heroRing);
const doorRing = new THREE.Mesh(
  new THREE.RingGeometry(0.55, 0.7, 48),
  new THREE.MeshBasicMaterial({ color: '#f4d35e', transparent: true, opacity: 0.75 }),
);
doorRing.rotation.x = -Math.PI / 2;
doorRing.visible = false;
doorRing.raycast = () => {};
scene.add(doorRing);

const anchor = new THREE.Vector3();
let refreshIn = 0;

function frame() {
  const dt = Math.min(clock.getDelta(), 0.05);
  const t = clock.elapsedTime;
  direct(dt);
  updateHero(dt, t);
  updateTownsfolk(dt, t);
  updateTraffic(dt);
  updateWorld(dt, t);
  updateShops(dt, t);
  updateEffects(dt, t);
  updateCamera(dt);
  if (hero.object) heroRing.position.set(hero.object.position.x, FLOOR + 0.02, hero.object.position.z);
  const working = app.active ? app.buildings.get(app.active) : null;
  doorRing.visible = Boolean(working);
  if (working) {
    const door = doorOf(working.slot);
    doorRing.position.set(door.x, FLOOR + 0.025, door.z + 0.05);
    doorRing.scale.setScalar(REDUCED ? 1 : 1 + Math.sin(t * 4) * 0.12);
  }
  layoutLabels();
  stage.renderer.render(scene, camera);
  if (bubble.text && hero.object) {
    anchor.copy(hero.object.position).add(new THREE.Vector3(0, 0.95, 0)).project(camera);
    const el = $('bubble');
    el.style.left = `${((anchor.x + 1) / 2) * window.innerWidth}px`;
    el.style.top = `${((1 - anchor.y) / 2) * window.innerHeight}px`;
  }
  refreshIn -= dt;
  if (refreshIn <= 0) {
    refreshIn = 0.5;
    refreshPanel();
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

function resize() {
  if (!stage.renderer) return;
  stage.renderer.setSize(window.innerWidth, window.innerHeight);
  project();
}

async function fallback() {
  $('demo').disabled = true;
  $('follow').disabled = true;
  await poll();
  showFallback(app.live ? app.live.buildings : []);
  window.setInterval(async () => {
    await poll();
    showFallback(app.live ? app.live.buildings : []);
  }, 5000);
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
  setupPanels();
  if (!webglWorks()) {
    await fallback();
    return;
  }
  const renderer = new THREE.WebGLRenderer({ antialias: true });
  renderer.setPixelRatio(Math.min(window.devicePixelRatio, 2));
  renderer.shadowMap.enabled = true;
  renderer.shadowMap.type = THREE.PCFSoftShadowMap;
  $('stage').append(renderer.domElement);
  stage.renderer = renderer;
  resize();
  window.addEventListener('resize', resize);
  $('status').textContent = 'Building the city…';
  try {
    await loadAll();
  } catch {
    renderer.domElement.remove();
    stage.renderer = null;
    await fallback();
    return;
  }
  buildCity();
  setupHero();
  setupTownsfolk();
  setupTraffic();
  setWalkers(walkerPositions);
  setupConfetti();
  setupSparkles();
  setupProgressBar();
  setOpeners({ openJob, openClaude, openMailbox, close: closePanel });
  setupInteraction();
  window.requestAnimationFrame(frame);
  if (new URLSearchParams(window.location.search).get('debug') === '1') {
    // Read-only, for browser tests: where Claude is on the screen right now.
    window.snoozehireLive = {
      heroScreen() {
        const p = hero.object.position.clone().add(new THREE.Vector3(0, 0.5, 0)).project(camera);
        return { x: ((p.x + 1) / 2) * window.innerWidth, y: ((1 - p.y) / 2) * window.innerHeight };
      },
    };
  }
  await startPolling();
  // /live?demo=1 starts the demo at once (a link that "plays").
  if (new URLSearchParams(window.location.search).get('demo') === '1') {
    window.setTimeout(playDemo, 1200);
  }
}

start();
