// The shops: one per job, with the company on its sign. A shop for a newly found job is
// built (scaffolding, then it rises); an applied one raises a flag with fireworks; one
// that needs the member blinks amber; a closed one is shuttered and cleared away. Signs
// show for the jobs that matter (or all when zoomed in) and never overlap.

import {
  BUILDINGS,
  KIND_STYLE,
  REDUCED,
  THREE,
  app,
  camera,
  canvasTexture,
  doorOf,
  fitText,
  hash,
  models,
  pixelsPerUnit,
  roundRect,
  scene,
  slotPosition,
  view,
} from './core.js';
import { burst, dust } from './effects.js';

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
  const texture = canvasTexture(canvas);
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
  return canvasTexture(canvas);
}

// ------------------------------------------------------------------ parts

function glowBox(size, color, opacity) {
  const mesh = new THREE.Mesh(
    new THREE.BoxGeometry(size.x * 1.08, size.y * 1.04, size.z * 1.08),
    new THREE.MeshBasicMaterial({ color, transparent: true, opacity, depthWrite: false, side: THREE.BackSide }),
  );
  mesh.position.y = size.y / 2;
  mesh.visible = false;
  mesh.raycast = () => {}; // never picked: the shop itself is
  return mesh;
}

function scaffold(size) {
  const box = new THREE.BoxGeometry(size.x * 1.1, size.y, size.z * 1.1);
  const lines = new THREE.LineSegments(
    new THREE.EdgesGeometry(box),
    new THREE.LineBasicMaterial({ color: '#8a5a32', transparent: true, opacity: 1 }),
  );
  const levels = new THREE.Group();
  for (let y = 0.4; y < size.y; y += 0.5) {
    const ring = new THREE.LineSegments(
      new THREE.EdgesGeometry(new THREE.PlaneGeometry(size.x * 1.1, size.z * 1.1)),
      lines.material,
    );
    ring.rotation.x = -Math.PI / 2;
    ring.position.y = y - size.y / 2;
    levels.add(ring);
  }
  lines.add(levels);
  lines.position.y = size.y / 2;
  lines.raycast = () => {};
  return lines;
}

function flagFor(height) {
  const group = new THREE.Group();
  const pole = new THREE.Mesh(
    new THREE.CylinderGeometry(0.02, 0.02, 0.9, 8),
    new THREE.MeshStandardMaterial({ color: '#d9d3c7', metalness: 0.4, roughness: 0.4 }),
  );
  pole.position.y = 0.45;
  const cloth = new THREE.Mesh(
    new THREE.PlaneGeometry(0.42, 0.26, 6, 1),
    new THREE.MeshStandardMaterial({ color: '#3fa86b', side: THREE.DoubleSide, roughness: 0.8 }),
  );
  cloth.position.set(0.22, 0, 0);
  const holder = new THREE.Group();
  holder.add(cloth);
  holder.position.y = 0.1;
  group.add(pole, holder);
  group.position.set(-0.45, height, 0.1);
  group.userData.holder = holder;
  group.userData.cloth = cloth;
  group.userData.base = cloth.geometry.attributes.position.array.slice();
  group.traverse((o) => {
    o.raycast = () => {};
  });
  return group;
}

// ------------------------------------------------------------------ shops

function freeSlot() {
  return app.slots.indexOf(null);
}

function build(data, { construct }) {
  const slot = freeSlot();
  if (slot < 0) return;
  app.slots[slot] = data.id;
  const p = slotPosition(slot);
  const group = new THREE.Group();
  group.position.set(p.x, 0, p.z);
  const model = models[`building_${BUILDINGS[hash(data.id) % BUILDINGS.length]}`];
  const shop = model.scene.clone(true);
  const body = new THREE.Group();
  body.add(shop);
  group.add(body);
  const box = new THREE.Box3().setFromObject(shop);
  const size = box.getSize(new THREE.Vector3());
  const height = box.max.y;
  const sign = new THREE.Sprite(
    new THREE.SpriteMaterial({ map: signTexture(data.company, data.title, data.kind), transparent: true }),
  );
  sign.scale.set(1.78, 0.58, 1);
  sign.position.set(0, height + 0.5, 0.55);
  sign.raycast = () => {};
  const marker = new THREE.Sprite(new THREE.SpriteMaterial({ map: markerTexture(data.kind), transparent: true }));
  marker.scale.set(0.46, 0.46, 1);
  marker.position.set(0, height + 1.1, 0.55);
  marker.raycast = () => {};
  const amber = glowBox(size, '#f2a33a', 0.35);
  const hover = glowBox(size, '#f4d35e', 0.28);
  group.add(sign, marker, amber, hover);
  group.userData.pick = { type: 'shop', id: data.id };
  scene.add(group);
  const record = {
    data,
    group,
    body,
    sign,
    marker,
    amber,
    hover,
    slot,
    size,
    height,
    phase: construct && !REDUCED ? 'scaffold' : 'growing',
    t: 0,
    scaffold: null,
    flag: null,
    flagRise: 1,
  };
  if (record.phase === 'scaffold') {
    record.scaffold = scaffold(size);
    record.scaffold.scale.y = 0.01;
    group.add(record.scaffold);
    body.scale.set(1, 0.02, 1);
    sign.visible = false;
    marker.visible = false;
    dust(group.position.clone().add(new THREE.Vector3(0, 0.2, 0.8)));
  } else {
    body.scale.setScalar(REDUCED ? 1 : 0.6);
  }
  if (data.kind === 'applied' || data.kind === 'progress' || data.kind === 'offer') addFlag(record, false);
  app.buildings.set(data.id, record);
}

function addFlag(record, celebrate) {
  if (record.flag) return;
  record.flag = flagFor(record.height);
  record.group.add(record.flag);
  record.flagRise = celebrate && !REDUCED ? 0 : 1;
  if (celebrate) fireworks(record);
}

function fireworks(record) {
  const top = record.group.position.clone().add(new THREE.Vector3(0, record.height + 0.6, 0.4));
  burst(top, { up: 3.4, lift: 0 });
  window.setTimeout(() => burst(top.clone().add(new THREE.Vector3(-0.6, 0.3, 0)), { up: 3, lift: 0 }), 450);
  window.setTimeout(() => burst(top.clone().add(new THREE.Vector3(0.6, 0.5, 0)), { up: 3.6, lift: 0 }), 900);
}

function close(record) {
  if (record.phase === 'closing') return;
  record.phase = 'closing';
  record.t = 0;
  record.sign.visible = false;
  record.marker.visible = false;
  dust(record.group.position.clone().add(new THREE.Vector3(0, 0.3, 0.8)));
}

function dispose(record) {
  scene.remove(record.group);
  record.sign.material.map.dispose();
  record.marker.material.map.dispose();
  app.slots[record.slot] = null;
  app.buildings.delete(record.data.id);
}

export function setBuildings(list) {
  const wanted = new Set(list.map((b) => b.id));
  for (const record of [...app.buildings.values()]) {
    if (!wanted.has(record.data.id)) {
      if (REDUCED || !app.stateLoaded) dispose(record);
      else close(record);
    }
  }
  for (const data of list) {
    const existing = app.buildings.get(data.id);
    if (existing && existing.phase !== 'closing') {
      const before = existing.data;
      if (before.kind !== data.kind || before.company !== data.company || before.title !== data.title) {
        existing.sign.material.map.dispose();
        existing.sign.material.map = signTexture(data.company, data.title, data.kind);
        existing.marker.material.map.dispose();
        existing.marker.material.map = markerTexture(data.kind);
        existing.sign.material.needsUpdate = true;
        existing.marker.material.needsUpdate = true;
        const nowApplied = ['applied', 'progress', 'offer'].includes(data.kind);
        if (nowApplied) addFlag(existing, before.kind !== 'applied' && app.stateLoaded);
      }
      existing.data = data;
      continue;
    }
    if (!existing) build(data, { construct: app.stateLoaded });
  }
}

export function setKind(jobId, kind) {
  const list = [...app.buildings.values()]
    .filter((r) => r.phase !== 'closing')
    .map((r) => (r.data.id === jobId ? { ...r.data, kind } : r.data));
  setBuildings(list);
}

export function pickables() {
  return [...app.buildings.values()].filter((r) => r.phase !== 'closing').map((r) => r.group);
}

export function doorFor(jobId) {
  const record = app.buildings.get(jobId);
  return record ? doorOf(record.slot) : null;
}

// ------------------------------------------------------------------ frame

const ease = (x) => 1 - (1 - x) ** 3;

export function updateShops(dt, t) {
  for (const record of [...app.buildings.values()]) {
    record.t += dt;
    if (record.phase === 'scaffold') {
      const f = Math.min(1, record.t / 1.1);
      record.scaffold.scale.y = ease(f);
      record.scaffold.position.y = (record.size.y * record.scaffold.scale.y) / 2;
      if (f >= 1) {
        record.phase = 'rising';
        record.t = 0;
      }
    } else if (record.phase === 'rising') {
      const f = Math.min(1, record.t / 2.2);
      record.body.scale.set(1, Math.max(0.02, ease(f)), 1);
      record.scaffold.material.opacity = 1 - f;
      record.scaffold.material.transparent = true;
      if (f >= 1) {
        record.group.remove(record.scaffold);
        record.scaffold = null;
        record.phase = 'standing';
        record.sign.visible = true;
        record.marker.visible = true;
        dust(record.group.position.clone().add(new THREE.Vector3(0, 0.2, 0.9)));
      }
    } else if (record.phase === 'growing') {
      const f = Math.min(1, record.t * 2.5);
      record.body.scale.setScalar(REDUCED ? 1 : 0.6 + 0.4 * f);
      if (f >= 1) record.phase = 'standing';
    } else if (record.phase === 'closing') {
      const f = Math.min(1, record.t / 1.3);
      record.body.scale.set(1, Math.max(0.01, 1 - ease(f)), 1);
      if (record.flag) record.flag.visible = false;
      if (f >= 1) dispose(record);
      continue;
    }
    const bob = REDUCED ? 0 : Math.sin(t * 2.4 + record.slot) * 0.06;
    const needs = record.data.kind === 'parked' || record.data.kind === 'check';
    record.marker.position.y = record.height + 1.1 + bob * (needs ? 2 : 1);
    record.amber.visible = needs && record.phase === 'standing';
    if (record.amber.visible) {
      record.amber.material.opacity = REDUCED ? 0.25 : 0.12 + 0.22 * (0.5 + 0.5 * Math.sin(t * 3.2));
    }
    record.hover.visible =
      record.phase === 'standing' && (app.hovered === record.data.id || app.selected === record.data.id);
    if (record.flag) {
      record.flagRise = Math.min(1, record.flagRise + dt / 1.6);
      record.flag.userData.holder.position.y = 0.1 + 0.62 * ease(record.flagRise);
      if (!REDUCED) waveFlag(record.flag, t + record.slot);
    }
  }
}

function waveFlag(flag, t) {
  const position = flag.userData.cloth.geometry.attributes.position;
  const base = flag.userData.base;
  for (let i = 0; i < position.count; i += 1) {
    const x = base[i * 3];
    position.setZ(i, Math.sin(t * 5 + x * 9) * 0.04 * (x + 0.21) * 3);
  }
  position.needsUpdate = true;
}

// Which signs show: the hovered, selected, worked-on and waiting shops always; every
// shop when zoomed in; and never two on top of each other (the more important wins).
const projected = new THREE.Vector3();

export function layoutLabels() {
  const zoomedIn = view.zoom * view.autoZoom >= 1.35;
  const scale = pixelsPerUnit();
  const entries = [];
  for (const record of app.buildings.values()) {
    if (record.phase !== 'standing' && record.phase !== 'growing') continue;
    const id = record.data.id;
    let priority = 0;
    if (id === app.hovered) priority = 6;
    else if (id === app.selected) priority = 5;
    else if (id === app.active) priority = 4;
    else if (['parked', 'check', 'offer', 'working'].includes(record.data.kind)) priority = 3;
    else if (zoomedIn) priority = 1;
    entries.push({ record, priority });
  }
  entries.sort((a, b) => b.priority - a.priority);
  const placed = [];
  for (const { record, priority } of entries) {
    if (priority === 0) {
      record.sign.visible = false;
      continue;
    }
    record.sign.getWorldPosition(projected).project(camera);
    const x = ((projected.x + 1) / 2) * window.innerWidth;
    const y = ((1 - projected.y) / 2) * window.innerHeight;
    const w = record.sign.scale.x * scale * 0.92;
    const h = record.sign.scale.y * scale * 0.92;
    const rect = { l: x - w / 2, r: x + w / 2, t: y - h / 2, b: y + h / 2 };
    const clash = placed.some((o) => rect.l < o.r && rect.r > o.l && rect.t < o.b && rect.b > o.t);
    record.sign.visible = !clash;
    if (!clash) placed.push(rect);
  }
}
