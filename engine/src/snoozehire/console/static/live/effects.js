// Effects: confetti and fireworks, dust puffs, the mail pigeon, sparkles while Claude
// works, floating "+XP" numbers and the progress bar over Claude's head.

import { MAILBOX, QUEST, REDUCED, THREE, app, canvasTexture, fitText, random, roundRect, scene } from './core.js';

let anchor = null; // the hero's object (hero.js sets it)

export function setAnchor(object) {
  anchor = object;
}

// ------------------------------------------------------------------ confetti

const COLORS = ['#e5534b', '#f2a33a', '#3fa86b', '#3f8fe0', '#8b6cf0', '#f4d35e'];
const bursts = [];

export function setupConfetti() {
  for (let k = 0; k < 4; k += 1) {
    const count = 120;
    const mesh = new THREE.InstancedMesh(
      new THREE.BoxGeometry(0.06, 0.06, 0.015),
      new THREE.MeshStandardMaterial({ roughness: 0.6 }),
      count,
    );
    const items = [];
    for (let i = 0; i < count; i += 1) {
      mesh.setColorAt(i, new THREE.Color(COLORS[(i + k) % COLORS.length]));
      items.push({ p: new THREE.Vector3(), v: new THREE.Vector3(), r: new THREE.Euler() });
    }
    mesh.visible = false;
    mesh.frustumCulled = false;
    mesh.raycast = () => {};
    scene.add(mesh);
    bursts.push({ mesh, items, life: 0 });
  }
}

export function burst(at, { up = 2.5, lift = 1.4 } = {}) {
  if (REDUCED || !bursts.length) return;
  const slot = bursts.reduce((a, b) => (b.life < a.life ? b : a));
  for (const item of slot.items) {
    item.p.set(at.x, at.y + lift, at.z);
    item.v.set((Math.random() - 0.5) * 3, up + Math.random() * 2.5, (Math.random() - 0.5) * 3);
    item.r.set(Math.random() * 6, Math.random() * 6, Math.random() * 6);
  }
  slot.life = 2.6;
  slot.mesh.visible = true;
}

const m4 = new THREE.Matrix4();
const q = new THREE.Quaternion();
const one = new THREE.Vector3(1, 1, 1);

function updateConfetti(dt) {
  for (const slot of bursts) {
    if (slot.life <= 0) continue;
    slot.life -= dt;
    slot.items.forEach((item, i) => {
      item.v.y -= 6 * dt;
      item.v.multiplyScalar(0.985);
      item.p.addScaledVector(item.v, dt);
      item.r.x += dt * 6;
      item.r.y += dt * 4;
      q.setFromEuler(item.r);
      m4.compose(item.p, q, one);
      slot.mesh.setMatrixAt(i, m4);
    });
    slot.mesh.instanceMatrix.needsUpdate = true;
    if (slot.life <= 0) slot.mesh.visible = false;
  }
}

// ------------------------------------------------------------------ dust

const puffs = [];
const puffGeometry = new THREE.SphereGeometry(0.14, 8, 6);

export function dust(at) {
  if (REDUCED) return;
  for (let i = 0; i < 9; i += 1) {
    const mesh = new THREE.Mesh(
      puffGeometry,
      new THREE.MeshStandardMaterial({ color: '#d8cbb4', transparent: true, opacity: 0.8, roughness: 1 }),
    );
    mesh.position.copy(at).add(new THREE.Vector3(random(-0.7, 0.7), random(0, 0.2), random(-0.3, 0.3)));
    mesh.raycast = () => {};
    scene.add(mesh);
    puffs.push({ mesh, v: new THREE.Vector3(random(-0.4, 0.4), random(0.3, 0.7), random(-0.2, 0.3)), life: 1.2 });
  }
}

function updateDust(dt) {
  for (let i = puffs.length - 1; i >= 0; i -= 1) {
    const puff = puffs[i];
    puff.life -= dt;
    puff.mesh.position.addScaledVector(puff.v, dt);
    puff.mesh.scale.setScalar(1 + (1.2 - puff.life) * 1.6);
    puff.mesh.material.opacity = Math.max(0, puff.life / 1.2) * 0.8;
    if (puff.life <= 0) {
      scene.remove(puff.mesh);
      puff.mesh.material.dispose();
      puffs.splice(i, 1);
    }
  }
}

// ------------------------------------------------------------------ the mail pigeon

const pigeons = [];

export function pigeon(special, onArrive) {
  if (REDUCED) {
    onArrive();
    return;
  }
  const group = new THREE.Group();
  const white = new THREE.MeshStandardMaterial({ color: '#f5f2ec', roughness: 0.8, side: THREE.DoubleSide });
  const body = new THREE.Mesh(new THREE.SphereGeometry(0.09, 12, 10), white);
  body.scale.set(1, 0.85, 1.6);
  const wing = new THREE.BufferGeometry();
  wing.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, -0.07, 0, 0, 0.07, 0.26, 0, 0], 3));
  wing.computeVertexNormals();
  const left = new THREE.Mesh(wing, white);
  const right = new THREE.Mesh(wing, white);
  right.rotation.y = Math.PI;
  const letter = new THREE.Mesh(
    new THREE.BoxGeometry(0.16, 0.02, 0.11),
    new THREE.MeshStandardMaterial({ color: special ? '#f4d35e' : '#fffaf0', roughness: 0.5 }),
  );
  letter.position.set(0, -0.1, 0.02);
  group.add(body, left, right, letter);
  group.traverse((o) => {
    o.castShadow = true;
    o.raycast = () => {};
  });
  const from = MAILBOX.clone().add(new THREE.Vector3(-9, 6, 6));
  const to = MAILBOX.clone().add(new THREE.Vector3(0, 1.1, 0));
  group.position.copy(from);
  scene.add(group);
  pigeons.push({ group, left, right, from, to, t: 0, onArrive, letter });
}

function updatePigeons(dt, t) {
  for (let i = pigeons.length - 1; i >= 0; i -= 1) {
    const p = pigeons[i];
    p.t += dt;
    const flap = Math.sin(t * 20) * 0.9;
    p.left.rotation.z = flap;
    p.right.rotation.z = -flap;
    if (p.t < 3) {
      const f = p.t / 3;
      const pos = p.from.clone().lerp(p.to, f);
      pos.y += Math.sin(f * Math.PI) * 1.2;
      const ahead = p.from.clone().lerp(p.to, Math.min(1, f + 0.02));
      p.group.rotation.y = Math.atan2(ahead.x - pos.x, ahead.z - pos.z);
      p.group.position.copy(pos);
    } else if (p.letter.parent) {
      p.group.remove(p.letter);
      p.onArrive();
    } else if (p.t < 6) {
      const f = (p.t - 3) / 3;
      p.group.position.copy(p.to.clone().lerp(p.from.clone().add(new THREE.Vector3(14, 2, 0)), f));
    } else {
      scene.remove(p.group);
      pigeons.splice(i, 1);
    }
  }
}

// ------------------------------------------------------------------ sparkles and pops

const sparkles = { points: null, seeds: [], on: false };

export function setupSparkles() {
  const count = 18;
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(count * 3), 3));
  sparkles.points = new THREE.Points(
    geometry,
    new THREE.PointsMaterial({ color: '#f4d35e', size: 0.09, transparent: true, opacity: 0.9, depthWrite: false }),
  );
  sparkles.points.visible = false;
  sparkles.points.frustumCulled = false;
  for (let i = 0; i < count; i += 1) sparkles.seeds.push(Math.random() * Math.PI * 2);
  scene.add(sparkles.points);
}

export function setSparkles(on) {
  sparkles.on = on && !REDUCED;
}

function updateSparkles(t) {
  sparkles.points.visible = Boolean(sparkles.on && anchor);
  if (!sparkles.points.visible) return;
  const p = anchor.position;
  const positions = sparkles.points.geometry.attributes.position;
  sparkles.seeds.forEach((seed, i) => {
    const a = seed + t * (1.2 + (i % 3) * 0.4);
    const r = 0.42 + 0.1 * Math.sin(t * 3 + seed);
    const y = 0.35 + ((t * 0.6 + seed) % 1) * 0.8;
    positions.setXYZ(i, p.x + Math.cos(a) * r, p.y + y, p.z + Math.sin(a) * r);
  });
  positions.needsUpdate = true;
}

const pops = [];

export function popText(text, color, at = null) {
  const where = at || (anchor ? anchor.position : null);
  if (!where) return;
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
  const sprite = new THREE.Sprite(
    new THREE.SpriteMaterial({ map: canvasTexture(canvas), transparent: true, depthTest: false }),
  );
  sprite.scale.set(1.1, 0.41, 1);
  sprite.position.copy(where).add(new THREE.Vector3(0.35, 1.05, 0));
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

// ------------------------------------------------------------------ progress bar

// A game-style casting bar over Claude's head while a job is worked on: one segment per step.
const bar = { sprite: null, canvas: null, job: null };

export function setupProgressBar() {
  bar.canvas = document.createElement('canvas');
  bar.canvas.width = 512;
  bar.canvas.height = 128;
  bar.sprite = new THREE.Sprite(
    new THREE.SpriteMaterial({ map: canvasTexture(bar.canvas), transparent: true, depthTest: false }),
  );
  bar.sprite.scale.set(1.7, 0.42, 1);
  bar.sprite.renderOrder = 9;
  bar.sprite.visible = false;
  scene.add(bar.sprite);
}

export function drawProgressBar() {
  if (!bar.sprite) return;
  const quest = app.quest;
  const shop = quest.job ? app.buildings.get(quest.job) : null;
  bar.sprite.visible = Boolean(shop);
  bar.job = shop ? quest.job : null;
  if (!shop) return;
  const ctx = bar.canvas.getContext('2d');
  ctx.clearRect(0, 0, 512, 128);
  ctx.fillStyle = 'rgba(33, 26, 22, 0.88)';
  roundRect(ctx, 8, 8, 496, 112, 24);
  ctx.fill();
  const current = QUEST.find((s) => quest.steps[s.key] === 'doing') || QUEST.find((s) => !quest.steps[s.key]);
  const done = QUEST.filter((s) => quest.steps[s.key] === 'done').length;
  ctx.fillStyle = '#fff7ec';
  ctx.textAlign = 'left';
  ctx.textBaseline = 'middle';
  let label = quest.result || (current ? current.label : 'Done');
  if (current && current.key === 'tailor' && quest.score !== null) label = `${label} · ATS ${Math.round(quest.score)}%`;
  ctx.fillText(fitText(ctx, label, 380, 30, 800), 28, 42);
  ctx.textAlign = 'right';
  ctx.fillStyle = '#f4d35e';
  ctx.fillText(`${done}/${QUEST.length}`, 486, 42);
  const gap = 8;
  const width = (456 - gap * (QUEST.length - 1)) / QUEST.length;
  QUEST.forEach((s, i) => {
    const state = quest.steps[s.key];
    ctx.fillStyle =
      state === 'done' ? '#3fa86b' : state === 'doing' ? '#f2a33a' : state === 'failed' ? '#e5534b' : 'rgba(255,255,255,0.18)';
    roundRect(ctx, 28 + i * (width + gap), 74, width, 26, 10);
    ctx.fill();
  });
  bar.sprite.material.map.needsUpdate = true;
}

function placeProgressBar(t) {
  if (!bar.job || !anchor) return;
  const bob = REDUCED ? 0 : Math.sin(t * 2) * 0.02;
  bar.sprite.position.copy(anchor.position).add(new THREE.Vector3(0, 1.78 + bob, 0));
}

// ------------------------------------------------------------------ frame

export function updateEffects(dt, t) {
  updateConfetti(dt);
  updateDust(dt);
  updatePigeons(dt, t);
  updateSparkles(t);
  updatePops(dt);
  placeProgressBar(t);
}
