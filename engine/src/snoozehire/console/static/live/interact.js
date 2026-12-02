// Moving around and pointing at things: drag to pan, wheel or pinch to zoom, Q/E to turn,
// double-click to fly to a spot, the keyboard (arrows/WASD, + and -, F, Esc), "Follow
// Claude", and hover and click on shops, Claude and the mailbox.

import {
  $,
  KIND_STYLE,
  PARK_TEXT,
  REDUCED,
  THREE,
  app,
  camera,
  cameraOffset,
  hooks,
  pixelsPerUnit,
  stage,
  view,
} from './core.js';
import { hero } from './hero.js';
import { pickables } from './shops.js';
import { groundPlane, mailbox, sun } from './world.js';

const REFOLLOW_MS = 20000;
const raycaster = new THREE.Raycaster();
const pointer = new THREE.Vector2();
const pointers = new Map(); // pointerId -> {x, y}
const held = new Set(); // keys held down
let drag = null; // { x, y, moved, pinch }
let opener = { openJob() {}, openClaude() {}, openMailbox() {}, close() {} };

export function setOpeners(next) {
  opener = next;
}

// ------------------------------------------------------------------ camera

export function project() {
  if (!stage.renderer) return;
  const width = window.innerWidth;
  const height = window.innerHeight;
  const aspect = width / height;
  const size = (width < 700 ? 11 : 8.5) / (view.zoom * view.autoZoom);
  camera.left = (-size * aspect) / 2;
  camera.right = (size * aspect) / 2;
  camera.top = size / 2;
  camera.bottom = -size / 2;
  camera.updateProjectionMatrix();
}

function setFollow(on) {
  view.follow = on;
  if (on) view.flyTo = null;
  const button = $('follow');
  button.setAttribute('aria-pressed', String(on));
  button.textContent = on ? 'Following' : 'Follow Claude';
}

function touched() {
  view.lastInput = performance.now();
  if (view.follow) setFollow(false);
}

hooks.refollow = () => setFollow(true);

export function flyTo(point) {
  view.flyTo = point.clone().setY(0);
  touched();
}

function zoomBy(factor) {
  view.zoom = Math.min(2.4, Math.max(0.5, view.zoom * factor));
  project();
}

function turn(quarters) {
  view.yawGoal += (quarters * Math.PI) / 2;
  view.lastInput = performance.now();
}

const right = new THREE.Vector3();
const forward = new THREE.Vector3();

function groundAxes() {
  const offset = cameraOffset();
  forward.set(-offset.x, 0, -offset.z).normalize(); // screen up, on the ground
  right.set(-forward.z, 0, forward.x); // screen right, on the ground
}

function panPixels(dx, dy) {
  groundAxes();
  const perPixel = 1 / pixelsPerUnit();
  const slope = Math.sin(Math.atan2(view.height, view.radius)); // screen y is foreshortened
  view.target.addScaledVector(right, -dx * perPixel);
  view.target.addScaledVector(forward, (dy * perPixel) / slope);
  view.flyTo = null;
  touched();
}

const wanted = new THREE.Vector3();

export function updateCamera(dt) {
  const now = performance.now();
  if (!view.follow && !view.flyTo && now - view.lastInput > REFOLLOW_MS) setFollow(true);
  // Keys held: pan smoothly.
  if (held.size) {
    const speed = 420 * dt;
    let dx = 0;
    let dy = 0;
    if (held.has('ArrowLeft') || held.has('a')) dx += speed;
    if (held.has('ArrowRight') || held.has('d')) dx -= speed;
    if (held.has('ArrowUp') || held.has('w')) dy += speed;
    if (held.has('ArrowDown') || held.has('s')) dy -= speed;
    if (dx || dy) panPixels(dx, dy);
  }
  const ease = REDUCED ? 1 : Math.min(1, dt * 1.6);
  if (view.follow && hero.object) {
    wanted.set(hero.object.position.x, 0, hero.object.position.z);
    view.target.lerp(wanted, ease);
  } else if (view.flyTo) {
    view.target.lerp(view.flyTo, REDUCED ? 1 : Math.min(1, dt * 3));
    if (view.target.distanceTo(view.flyTo) < 0.02) view.flyTo = null;
  }
  view.yaw += REDUCED ? view.yawGoal - view.yaw : (view.yawGoal - view.yaw) * Math.min(1, dt * 5);
  // Ease in while Claude works, out while it walks (only while following).
  const zoomGoal = !view.follow ? 1 : hero.mode === 'working' || hero.mode === 'celebrating' ? 1.3 : hero.mode === 'walking' ? 1.0 : 0.92;
  if (Math.abs(zoomGoal - view.autoZoom) > 0.002) {
    view.autoZoom += REDUCED ? zoomGoal - view.autoZoom : (zoomGoal - view.autoZoom) * Math.min(1, dt * 1.2);
    project();
  }
  camera.position.copy(view.target).add(cameraOffset());
  camera.lookAt(view.target);
  sun.target.updateMatrixWorld();
}

// ------------------------------------------------------------------ picking

function pickAt(clientX, clientY) {
  pointer.set((clientX / window.innerWidth) * 2 - 1, -(clientY / window.innerHeight) * 2 + 1);
  raycaster.setFromCamera(pointer, camera);
  const targets = [...pickables(), mailbox.group];
  if (hero.object) targets.push(hero.object);
  const hits = raycaster.intersectObjects(targets, true);
  for (const hit of hits) {
    let o = hit.object;
    while (o && !o.userData.pick) o = o.parent;
    if (o) return o.userData.pick;
  }
  return null;
}

function groundAt(clientX, clientY) {
  pointer.set((clientX / window.innerWidth) * 2 - 1, -(clientY / window.innerHeight) * 2 + 1);
  raycaster.setFromCamera(pointer, camera);
  return raycaster.ray.intersectPlane(groundPlane, new THREE.Vector3());
}

function describe(target) {
  if (target.type === 'hero') return ['Claude', heroLine()];
  if (target.type === 'mailbox') return ['Mailbox', "Today's mail"];
  const record = app.buildings.get(target.id);
  if (!record) return null;
  const d = record.data;
  const status = d.park ? PARK_TEXT[d.park] || KIND_STYLE[d.kind].text : (KIND_STYLE[d.kind] || KIND_STYLE.queued).text;
  return [`${d.company}`, `${d.title} · ${status}`];
}

function heroLine() {
  if (app.active) return 'Working · click for details';
  if (hero.leisure && hero.leisure.kind === 'sleep') return 'Sleeping until the next run';
  return 'Between runs · click for details';
}

let hoverFrame = 0;

function hover(event) {
  if (performance.now() - hoverFrame < 40) return;
  hoverFrame = performance.now();
  const target = pickAt(event.clientX, event.clientY);
  const tip = $('tooltip');
  app.hovered = target && target.type === 'shop' ? target.id : null;
  stage.renderer.domElement.style.cursor = target ? 'pointer' : drag ? 'grabbing' : 'grab';
  const lines = target ? describe(target) : null;
  if (!lines) {
    tip.classList.add('hidden');
    return;
  }
  tip.firstElementChild.textContent = lines[0];
  tip.lastElementChild.textContent = lines[1];
  tip.style.left = `${Math.min(window.innerWidth - 240, event.clientX + 16)}px`;
  tip.style.top = `${Math.max(8, event.clientY - 12)}px`;
  tip.classList.remove('hidden');
}

function click(event) {
  const target = pickAt(event.clientX, event.clientY);
  if (!target) {
    opener.close();
    return;
  }
  if (target.type === 'shop') opener.openJob(target.id);
  else if (target.type === 'hero') opener.openClaude();
  else if (target.type === 'mailbox') opener.openMailbox();
}

// ------------------------------------------------------------------ input

export function setupInteraction() {
  const canvas = stage.renderer.domElement;
  canvas.style.cursor = 'grab';
  canvas.addEventListener('pointerdown', (event) => {
    canvas.setPointerCapture(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      drag = { pinch: Math.hypot(a.x - b.x, a.y - b.y), moved: true };
    } else {
      drag = { x: event.clientX, y: event.clientY, moved: false };
    }
  });
  canvas.addEventListener('pointermove', (event) => {
    if (!drag) {
      hover(event);
      return;
    }
    const last = pointers.get(event.pointerId);
    pointers.set(event.pointerId, { x: event.clientX, y: event.clientY });
    if (drag.pinch && pointers.size === 2) {
      const [a, b] = [...pointers.values()];
      const distance = Math.hypot(a.x - b.x, a.y - b.y);
      zoomBy(distance / Math.max(1, drag.pinch));
      drag.pinch = distance;
      return;
    }
    if (!last) return;
    if (!drag.moved && Math.hypot(event.clientX - drag.x, event.clientY - drag.y) < 5) return;
    drag.moved = true;
    canvas.style.cursor = 'grabbing';
    $('tooltip').classList.add('hidden');
    panPixels(event.clientX - last.x, event.clientY - last.y);
  });
  const end = (event) => {
    pointers.delete(event.pointerId);
    if (drag && !drag.moved && event.type === 'pointerup') click(event);
    if (!pointers.size) drag = null;
    canvas.style.cursor = 'grab';
  };
  canvas.addEventListener('pointerup', end);
  canvas.addEventListener('pointercancel', end);
  canvas.addEventListener('pointerleave', () => {
    app.hovered = null;
    $('tooltip').classList.add('hidden');
  });
  canvas.addEventListener('dblclick', (event) => {
    const point = groundAt(event.clientX, event.clientY);
    if (point) flyTo(point);
  });
  canvas.addEventListener(
    'wheel',
    (event) => {
      event.preventDefault();
      zoomBy(event.deltaY > 0 ? 0.9 : 1.1);
    },
    { passive: false },
  );
  window.addEventListener('keydown', (event) => {
    const tag = event.target && event.target.tagName;
    if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || event.metaKey || event.ctrlKey || event.altKey) return;
    const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
    if (['ArrowLeft', 'ArrowRight', 'ArrowUp', 'ArrowDown', 'w', 'a', 's', 'd'].includes(key)) {
      held.add(key);
      event.preventDefault();
    } else if (key === '+' || key === '=') zoomBy(1.15);
    else if (key === '-' || key === '_') zoomBy(1 / 1.15);
    else if (key === 'q') turn(1);
    else if (key === 'e') turn(-1);
    else if (key === 'f') setFollow(!view.follow);
    else if (key === 'Escape') opener.close();
  });
  window.addEventListener('keyup', (event) => {
    const key = event.key.length === 1 ? event.key.toLowerCase() : event.key;
    held.delete(key);
  });
  window.addEventListener('blur', () => held.clear());
  $('follow').addEventListener('click', () => setFollow(!view.follow));
  setFollow(true);
}
