// The city and its life: streets, plaza and props, day and night from the local clock
// (or ?hour=), lights that come on at dusk, drifting cloud shadows, the fountain's spray,
// swaying trees and bunting, birds that scatter, fireflies at night, and the mailbox.

import {
  CELL,
  FLOOR,
  HOUR_OVERRIDE,
  MAILBOX,
  PER_ROW,
  REDUCED,
  ROWS,
  THREE,
  glowTexture,
  place,
  random,
  scene,
  view,
} from './core.js';

const sky = new THREE.Color('#bfe3ee');
scene.background = sky;
scene.fog = new THREE.Fog('#bfe3ee', 30, 70);

const hemi = new THREE.HemisphereLight('#fff6e8', '#b9a58c', 1.6);
scene.add(hemi);
export const sun = new THREE.DirectionalLight('#fff1d6', 2.3);
sun.castShadow = true;
sun.shadow.mapSize.set(2048, 2048);
Object.assign(sun.shadow.camera, { left: -14, right: 14, top: 14, bottom: -14, near: 1, far: 60 });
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
export const groundPlane = new THREE.Plane(new THREE.Vector3(0, 1, 0), -FLOOR);

// ------------------------------------------------------------------ time of day

// Key moments of a day: sky colour, light strengths and how much the night lights glow.
const DAY = [
  { h: 0, sky: '#0d1730', hemi: 0.42, sun: 0.12, sunColor: '#9fb4ff', glow: 1 },
  { h: 5, sky: '#1b2748', hemi: 0.5, sun: 0.2, sunColor: '#a9b8ff', glow: 1 },
  { h: 6.5, sky: '#f2b48c', hemi: 1.05, sun: 1.25, sunColor: '#ffc18a', glow: 0.45 },
  { h: 8, sky: '#bfe3ee', hemi: 1.6, sun: 2.3, sunColor: '#fff1d6', glow: 0 },
  { h: 17, sky: '#bfe3ee', hemi: 1.6, sun: 2.3, sunColor: '#fff1d6', glow: 0 },
  { h: 18.6, sky: '#f0a374', hemi: 1.1, sun: 1.3, sunColor: '#ffad70', glow: 0.5 },
  { h: 20, sky: '#16224a', hemi: 0.5, sun: 0.18, sunColor: '#a9b8ff', glow: 1 },
  { h: 24, sky: '#0d1730', hemi: 0.42, sun: 0.12, sunColor: '#9fb4ff', glow: 1 },
];
const tmpA = new THREE.Color();
const tmpB = new THREE.Color();
export const daylight = { hour: 12, night: 0 };

function hourNow() {
  if (HOUR_OVERRIDE !== null) return HOUR_OVERRIDE;
  const now = new Date();
  return now.getHours() + now.getMinutes() / 60;
}

function updateSky() {
  const h = hourNow();
  let i = 0;
  while (i < DAY.length - 2 && DAY[i + 1].h <= h) i += 1;
  const a = DAY[i];
  const b = DAY[i + 1];
  const f = (h - a.h) / Math.max(0.0001, b.h - a.h);
  sky.copy(tmpA.set(a.sky)).lerp(tmpB.set(b.sky), f);
  scene.fog.color.copy(sky);
  hemi.intensity = a.hemi + (b.hemi - a.hemi) * f;
  sun.intensity = a.sun + (b.sun - a.sun) * f;
  sun.color.copy(tmpA.set(a.sunColor)).lerp(tmpB.set(b.sunColor), f);
  daylight.hour = h;
  daylight.night = a.glow + (b.glow - a.glow) * f;
  // The sun crosses from east to west; long shadows at dusk and dawn.
  const arc = ((h - 6) / 12) * Math.PI;
  const up = Math.max(0.25, Math.sin(arc));
  sun.position
    .copy(view.target)
    .add(new THREE.Vector3(Math.cos(arc) * 14, 4 + up * 10, 5 + (1 - up) * 3));
  sun.target.position.copy(view.target);
}

// ------------------------------------------------------------------ city

const lights = []; // { glow sprite, pool mesh, strength }
const trees = [];
const buntings = []; // { mesh, points }
export const BENCH_SEATS = [
  { at: new THREE.Vector3(-6, FLOOR, -2.25), face: Math.PI, taken: null },
  { at: new THREE.Vector3(-6, FLOOR, -5.75), face: 0, taken: null },
];
export const STALL_SPOT = new THREE.Vector3(-6.6, FLOOR, -9.6);
export const PLAZA_SPOTS = [
  new THREE.Vector3(-7.2, FLOOR, -1.4),
  new THREE.Vector3(-4.6, FLOOR, -1.0),
  new THREE.Vector3(-7.4, FLOOR, -7.4),
  new THREE.Vector3(-4.8, FLOOR, -7.0),
  new THREE.Vector3(-5.2, FLOOR, 0.6),
  new THREE.Vector3(-8.0, FLOOR, -3.0),
];

function addLight(x, y, z, strength = 1) {
  const glow = new THREE.Sprite(
    new THREE.SpriteMaterial({
      map: glowTexture(),
      color: '#ffd59a',
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
      opacity: 0,
    }),
  );
  glow.scale.setScalar(1.1 * strength);
  glow.position.set(x, y, z);
  scene.add(glow);
  const pool = new THREE.Mesh(
    new THREE.CircleGeometry(1.25 * strength, 32),
    new THREE.MeshBasicMaterial({
      map: glowTexture(),
      color: '#ffcf8a',
      transparent: true,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
      opacity: 0,
    }),
  );
  pool.rotation.x = -Math.PI / 2;
  pool.position.set(x, FLOOR + 0.02, z);
  scene.add(pool);
  lights.push({ glow, pool, strength });
}

export function buildCity() {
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
  trees.push(place('tree', -8, 0, 0, 0.55), place('tree', -8, -8, 0, 0.5), place('tree', -4, 1.4, 0, 0.45));
  place('bench', -6, -2.6, 0, 1.4);
  place('bench', -6, -5.4, Math.PI, 1.4);
  place('bush', -7.4, -6.6, 0, 1.2);
  place('bush', -4.6, -8.8, 0, 1.2);
  place('stall', -7.6, -10, Math.PI / 2, 0.55);
  for (const [x, z] of [
    [-4.2, -6.4],
    [-4.2, -1.6],
  ]) {
    place('lantern', x, z, 0, 0.5);
    addLight(x, 1.05, z, 0.7);
  }
  // Street furniture: lights between shops, bins, a hydrant and a parked car.
  for (let row = 0; row < ROWS; row += 1) {
    const lane = -row * 4;
    for (let col = 0; col < PER_ROW; col += 2) {
      const x = col * CELL + 1;
      place('streetlight', x, lane + 1.05, Math.PI, 1.2);
      addLight(x, 2.05, lane + 0.55);
    }
    place('trash_A', PER_ROW * CELL - 1.4, lane - 0.95, 0, 1.4);
    place('firehydrant', 0.9 + row * 4, lane - 0.95, 0, 1.4);
  }
  place('car_sedan', PER_ROW * CELL + 0.6, -8.4, -Math.PI / 2, 1.3);
  place('watertower', PER_ROW * CELL + 2.2, -9, 0, 1.2);
  addBunting();
  addMailbox();
  addClouds();
  addSpray();
  addBirds();
  addFireflies();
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
    scene.add(
      new THREE.Line(new THREE.BufferGeometry().setFromPoints(points), new THREE.LineBasicMaterial({ color: '#5b4636' })),
    );
    const mesh = new THREE.InstancedMesh(
      flag,
      new THREE.MeshStandardMaterial({ side: THREE.DoubleSide, roughness: 0.9 }),
      count,
    );
    const m = new THREE.Matrix4();
    for (let i = 0; i < count; i += 1) {
      m.makeTranslation(points[i].x, points[i].y, points[i].z);
      mesh.setMatrixAt(i, m);
      mesh.setColorAt(i, new THREE.Color(colors[i % colors.length]));
    }
    mesh.instanceMatrix.needsUpdate = true;
    scene.add(mesh);
    buntings.push({ mesh, points: points.slice(0, count) });
  }
}

// ------------------------------------------------------------------ mailbox

export const mailbox = { group: null, flag: null, raised: 0, goal: 0 };

function addMailbox() {
  const group = new THREE.Group();
  const post = new THREE.Mesh(
    new THREE.BoxGeometry(0.09, 0.55, 0.09),
    new THREE.MeshStandardMaterial({ color: '#5b4636', roughness: 0.9 }),
  );
  post.position.y = 0.3;
  const body = new THREE.Mesh(
    new THREE.BoxGeometry(0.42, 0.26, 0.3),
    new THREE.MeshStandardMaterial({ color: '#3f6fd8', roughness: 0.6 }),
  );
  body.position.y = 0.7;
  const top = new THREE.Mesh(
    new THREE.CylinderGeometry(0.15, 0.15, 0.42, 20, 1, false, 0, Math.PI),
    new THREE.MeshStandardMaterial({ color: '#3f6fd8', roughness: 0.6 }),
  );
  top.rotation.z = Math.PI / 2;
  top.rotation.y = Math.PI / 2;
  top.position.y = 0.83;
  const flag = new THREE.Group();
  const stick = new THREE.Mesh(
    new THREE.BoxGeometry(0.025, 0.26, 0.025),
    new THREE.MeshStandardMaterial({ color: '#e5534b' }),
  );
  stick.position.y = 0.13;
  const banner = new THREE.Mesh(
    new THREE.BoxGeometry(0.02, 0.09, 0.12),
    new THREE.MeshStandardMaterial({ color: '#e5534b' }),
  );
  banner.position.set(0, 0.22, 0.06);
  flag.add(stick, banner);
  flag.position.set(0.23, 0.62, 0.05);
  flag.rotation.z = -Math.PI / 2; // down: no new mail
  for (const part of [post, body, top, stick, banner]) {
    part.castShadow = true;
    part.receiveShadow = true;
  }
  group.add(post, body, top, flag);
  group.position.copy(MAILBOX).setY(0);
  group.scale.setScalar(1.15);
  group.userData.pick = { type: 'mailbox' };
  scene.add(group);
  mailbox.group = group;
  mailbox.flag = flag;
}

export function setMailFlag(up) {
  mailbox.goal = up ? 1 : 0;
}

// ------------------------------------------------------------------ clouds, spray, birds, fireflies

const clouds = [];
function addClouds() {
  for (let i = 0; i < 5; i += 1) {
    const mesh = new THREE.Mesh(
      new THREE.CircleGeometry(1, 40),
      new THREE.MeshBasicMaterial({ color: '#2b3a4a', transparent: true, opacity: 0.09, depthWrite: false }),
    );
    mesh.rotation.x = -Math.PI / 2;
    mesh.scale.set(random(3, 5.5), random(1.8, 2.8), 1);
    mesh.position.set(random(-16, 26), FLOOR + 0.04 + i * 0.002, random(-14, 4));
    mesh.renderOrder = 1;
    scene.add(mesh);
    clouds.push({ mesh, speed: random(0.25, 0.5) });
  }
}

const spray = { points: null, items: [] };
function addSpray() {
  const count = 70;
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(count * 3), 3));
  spray.points = new THREE.Points(
    geometry,
    new THREE.PointsMaterial({ color: '#dff4ff', size: 0.06, transparent: true, opacity: 0.85, depthWrite: false }),
  );
  spray.points.frustumCulled = false;
  for (let i = 0; i < count; i += 1) {
    spray.items.push({ p: new THREE.Vector3(-6, 0.9, -4), v: new THREE.Vector3(), life: random(0, 1.2) });
  }
  scene.add(spray.points);
}

function updateSpray(dt) {
  const positions = spray.points.geometry.attributes.position;
  spray.items.forEach((item, i) => {
    item.life -= dt;
    if (item.life <= 0) {
      const a = random(0, Math.PI * 2);
      item.p.set(-6 + Math.cos(a) * 0.05, 0.95, -4 + Math.sin(a) * 0.05);
      item.v.set(Math.cos(a) * random(0.25, 0.5), random(1.4, 1.9), Math.sin(a) * random(0.25, 0.5));
      item.life = random(0.9, 1.2);
    }
    item.v.y -= 3.2 * dt;
    item.p.addScaledVector(item.v, dt);
    if (item.p.y < 0.55) item.life = 0;
    positions.setXYZ(i, item.p.x, item.p.y, item.p.z);
  });
  positions.needsUpdate = true;
}

// Birds: they peck on the plaza, scatter when someone walks close and land elsewhere.
const birds = [];
const PERCHES = [
  new THREE.Vector3(-4.1, FLOOR, -3.6),
  new THREE.Vector3(-7.8, FLOOR, -5.1),
  new THREE.Vector3(-7.3, FLOOR, -2.0),
  new THREE.Vector3(-4.9, FLOOR, -8.2),
  new THREE.Vector3(-3.0, FLOOR, -0.5),
  new THREE.Vector3(-7.9, FLOOR, -6.2),
];
function birdMesh() {
  const group = new THREE.Group();
  const material = new THREE.MeshStandardMaterial({ color: '#f3efe6', roughness: 0.8, side: THREE.DoubleSide });
  const body = new THREE.Mesh(new THREE.SphereGeometry(0.06, 10, 8), material);
  body.scale.set(1, 0.8, 1.5);
  const wing = new THREE.BufferGeometry();
  wing.setAttribute('position', new THREE.Float32BufferAttribute([0, 0, -0.05, 0, 0, 0.05, 0.16, 0, 0], 3));
  wing.computeVertexNormals();
  const left = new THREE.Mesh(wing, material);
  const right = new THREE.Mesh(wing, material);
  right.rotation.y = Math.PI;
  group.add(body, left, right);
  group.userData.wings = [left, right];
  group.castShadow = true;
  return group;
}

function addBirds() {
  for (let i = 0; i < 6; i += 1) {
    const mesh = birdMesh();
    const perch = PERCHES[i % PERCHES.length].clone().add(new THREE.Vector3(random(-0.3, 0.3), 0.06, random(-0.3, 0.3)));
    mesh.position.copy(perch);
    scene.add(mesh);
    birds.push({ mesh, mode: 'perched', goal: perch, v: new THREE.Vector3(), t: random(0, 5), peck: random(1, 4) });
  }
}

export function scareBirds(at, radius = 1.3) {
  if (REDUCED) return;
  for (const bird of birds) {
    if (bird.mode !== 'perched' || bird.mesh.position.distanceTo(at) > radius) continue;
    bird.mode = 'flying';
    bird.t = random(3.5, 6);
    const away = bird.mesh.position.clone().sub(at).setY(0).normalize();
    bird.v.copy(away.multiplyScalar(random(1.6, 2.4))).setY(random(1.6, 2.2));
    bird.goal = PERCHES[Math.floor(random(0, PERCHES.length))]
      .clone()
      .add(new THREE.Vector3(random(-0.4, 0.4), 0.06, random(-0.4, 0.4)));
  }
}

function updateBirds(dt, t) {
  for (const bird of birds) {
    const [left, right] = bird.mesh.userData.wings;
    if (bird.mode === 'perched') {
      bird.peck -= dt;
      const flap = 0.15;
      left.rotation.z = flap;
      right.rotation.z = -flap;
      if (bird.peck <= 0) {
        bird.peck = random(1.5, 4);
        bird.mesh.rotation.y = random(0, Math.PI * 2);
      }
      bird.mesh.rotation.x = Math.max(0, Math.sin(t * 8 + bird.peck)) * 0.35; // pecking
      continue;
    }
    bird.t -= dt;
    const flap = Math.sin(t * 22) * 0.9;
    left.rotation.z = flap;
    right.rotation.z = -flap;
    bird.mesh.rotation.x = 0;
    if (bird.t > 1.6) {
      bird.v.y -= 0.6 * dt;
      bird.mesh.position.addScaledVector(bird.v, dt);
    } else {
      // Glide down to the new perch.
      bird.mesh.position.lerp(bird.goal, Math.min(1, dt * 1.6));
      if (bird.mesh.position.distanceTo(bird.goal) < 0.05 || bird.t <= 0) {
        bird.mesh.position.copy(bird.goal);
        bird.mode = 'perched';
      }
    }
    const heading = bird.t > 1.6 ? bird.v : bird.goal.clone().sub(bird.mesh.position);
    bird.mesh.rotation.y = Math.atan2(heading.x, heading.z);
  }
}

const fireflies = { points: null, seeds: [] };
function addFireflies() {
  const count = 26;
  const geometry = new THREE.BufferGeometry();
  geometry.setAttribute('position', new THREE.Float32BufferAttribute(new Float32Array(count * 3), 3));
  fireflies.points = new THREE.Points(
    geometry,
    new THREE.PointsMaterial({
      map: glowTexture(),
      color: '#fff2a8',
      size: 0.22,
      transparent: true,
      opacity: 0,
      depthWrite: false,
      blending: THREE.AdditiveBlending,
    }),
  );
  fireflies.points.frustumCulled = false;
  for (let i = 0; i < count; i += 1) {
    fireflies.seeds.push({ x: random(-8.4, -3.6), z: random(-10, 1.6), a: random(0, 6.3), s: random(0.4, 0.9) });
  }
  scene.add(fireflies.points);
}

function updateFireflies(t, night) {
  fireflies.points.material.opacity = night * 0.9;
  fireflies.points.visible = night > 0.05;
  if (!fireflies.points.visible) return;
  const positions = fireflies.points.geometry.attributes.position;
  fireflies.seeds.forEach((f, i) => {
    positions.setXYZ(
      i,
      f.x + Math.sin(t * f.s + f.a) * 0.6,
      0.5 + Math.sin(t * f.s * 1.7 + f.a) * 0.35,
      f.z + Math.cos(t * f.s * 0.8 + f.a) * 0.6,
    );
  });
  positions.needsUpdate = true;
}

// ------------------------------------------------------------------ frame

const swayMatrix = new THREE.Matrix4();
const swayRotation = new THREE.Matrix4();

export function updateWorld(dt, t) {
  updateSky();
  const night = daylight.night;
  for (const light of lights) {
    light.glow.material.opacity = night * 0.95;
    light.pool.material.opacity = night * 0.55;
    light.glow.visible = night > 0.02;
    light.pool.visible = night > 0.02;
  }
  for (const cloud of clouds) {
    cloud.mesh.material.opacity = 0.09 * (1 - night);
    if (REDUCED) continue;
    cloud.mesh.position.x += cloud.speed * dt;
    if (cloud.mesh.position.x > 30) cloud.mesh.position.x = -18;
  }
  // The mailbox flag swings up when mail came.
  mailbox.raised += (mailbox.goal - mailbox.raised) * Math.min(1, dt * (REDUCED ? 60 : 5));
  mailbox.flag.rotation.z = -Math.PI / 2 + mailbox.raised * (Math.PI / 2);
  updateFireflies(t, night);
  if (REDUCED) return;
  updateSpray(dt);
  updateBirds(dt, t);
  trees.forEach((tree, i) => {
    tree.rotation.z = Math.sin(t * 0.9 + i * 1.7) * 0.025;
    tree.rotation.x = Math.cos(t * 0.7 + i) * 0.015;
  });
  for (const { mesh, points } of buntings) {
    for (let i = 0; i < points.length; i += 1) {
      swayRotation.makeRotationX(Math.sin(t * 2.2 + i * 0.45) * 0.35);
      swayMatrix.makeTranslation(points[i].x, points[i].y, points[i].z).multiply(swayRotation);
      mesh.setMatrixAt(i, swayMatrix);
    }
    mesh.instanceMatrix.needsUpdate = true;
  }
}

export function isNight() {
  return daylight.night > 0.6;
}
