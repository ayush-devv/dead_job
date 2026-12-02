// Townsfolk: four people who stroll the streets, sit on the benches, browse the market
// stall and wait outside a shop that needs the member (with a "!" over their head).
// They wave when Claude walks past.

import {
  CELL,
  PER_ROW,
  REDUCED,
  ROWS,
  THREE,
  app,
  labelSprite,
  models,
  pick,
  random,
  scene,
  streetPath,
} from './core.js';
import { hero } from './hero.js';
import { doorFor } from './shops.js';
import { BENCH_SEATS, PLAZA_SPOTS, STALL_SPOT, scareBirds } from './world.js';

export const TOWNSFOLK = ['character-male-a', 'character-female-a', 'character-male-c', 'character-female-d'];
const SPEED = 0.85;

const people = [];

function play(person, name, { once = false } = {}) {
  const action = person.actions[name];
  if (!action || (person.current === action && !once)) return;
  action.reset();
  action.setLoop(once ? THREE.LoopOnce : THREE.LoopRepeat, once ? 1 : Infinity);
  action.clampWhenFinished = once;
  action.enabled = true;
  action.fadeIn(0.3).play();
  if (person.current && person.current !== action) person.current.fadeOut(0.3);
  person.current = action;
}

export function setupTownsfolk() {
  TOWNSFOLK.forEach((name, i) => {
    const gltf = models[name];
    if (!gltf) return;
    const object = gltf.scene;
    object.scale.setScalar(0.88);
    object.position.copy(PLAZA_SPOTS[(i * 2) % PLAZA_SPOTS.length]);
    object.traverse((o) => {
      if (o.isMesh) o.raycast = () => {};
    });
    scene.add(object);
    const mixer = new THREE.AnimationMixer(object);
    const actions = {};
    for (const clip of ['idle', 'walk', 'sit', 'emote-yes', 'interact-right']) {
      const found = THREE.AnimationClip.findByName(gltf.animations, clip);
      if (found) actions[clip] = mixer.clipAction(found);
    }
    const bubble = labelSprite(['!'], { width: 128, scale: 0.42, color: '#e5534b', ink: '#ffffff' });
    bubble.visible = false;
    scene.add(bubble);
    const person = {
      object,
      mixer,
      actions,
      current: null,
      path: [],
      plan: null,
      left: random(0.5, 4),
      facing: 0,
      waveCooldown: random(2, 6),
      pause: 0,
      bubble,
    };
    mixer.addEventListener('finished', () => play(person, person.path.length ? 'walk' : 'idle'));
    play(person, 'idle');
    people.push(person);
  });
  if (REDUCED && people[0]) {
    // A still town: one person sits on a bench, the others stand about.
    const seat = BENCH_SEATS[0];
    people[0].object.position.copy(seat.at);
    people[0].object.rotation.y = seat.face;
    play(people[0], 'sit');
  }
}

export function walkerPositions() {
  const out = people.map((p) => p.object.position);
  if (hero.object) out.push(hero.object.position);
  return out;
}

function sidewalkPoint() {
  const row = Math.floor(random(0, ROWS));
  const lane = -row * 4;
  return new THREE.Vector3(random(0.4, PER_ROW * CELL - 1.6), 0.1, lane + (Math.random() < 0.5 ? 0.82 : -0.82));
}

function choose(person) {
  if (person.plan && person.plan.seat) person.plan.seat.taken = null;
  person.bubble.visible = false;
  const parked = [...app.buildings.values()].filter((r) => r.data.kind === 'parked' && r.phase === 'standing');
  const visitor = people.find((p) => p.plan && p.plan.kind === 'visit');
  const roll = Math.random();
  let plan;
  const seat = BENCH_SEATS.find((s) => !s.taken);
  if (parked.length && !visitor && roll < 0.3) {
    const shop = pick(parked);
    const door = doorFor(shop.data.id).clone().add(new THREE.Vector3(random(-0.4, 0.4), 0, 0.15));
    plan = { kind: 'visit', goal: door, face: Math.PI, left: random(8, 13) };
  } else if (seat && roll < 0.5) {
    seat.taken = person;
    plan = { kind: 'sit', goal: seat.at.clone(), face: seat.face, left: random(10, 22), seat };
  } else if (roll < 0.62) {
    plan = { kind: 'stall', goal: STALL_SPOT.clone().add(new THREE.Vector3(random(-0.5, 0.5), 0, 0.2)), face: Math.PI, left: random(5, 9) };
  } else if (roll < 0.78) {
    plan = { kind: 'plaza', goal: pick(PLAZA_SPOTS).clone(), face: random(-3, 3), left: random(3, 7) };
  } else {
    plan = { kind: 'stroll', goal: sidewalkPoint(), face: random(-3, 3), left: random(1, 3) };
  }
  person.plan = plan;
  person.path = streetPath(person.object.position, plan.goal);
}

function turn(person, angle, dt) {
  let diff = angle - person.facing;
  diff = Math.atan2(Math.sin(diff), Math.cos(diff));
  person.facing += diff * Math.min(1, dt * 6);
  person.object.rotation.y = person.facing;
}

export function updateTownsfolk(dt, t) {
  if (REDUCED) return;
  for (const person of people) {
    person.mixer.update(dt);
    person.waveCooldown -= dt;
    const pos = person.object.position;
    if (person.bubble.visible) {
      person.bubble.position.copy(pos).add(new THREE.Vector3(0, 1.05 + Math.sin(t * 4) * 0.05, 0));
    }
    // Wave at Claude walking by.
    if (hero.object && person.waveCooldown <= 0 && person.plan?.kind !== 'sit') {
      const d = pos.distanceTo(hero.object.position);
      if (d < 1.15 && hero.mode === 'walking') {
        person.waveCooldown = random(12, 20);
        person.pause = 1.3;
        const to = hero.object.position;
        person.facing = Math.atan2(to.x - pos.x, to.z - pos.z);
        person.object.rotation.y = person.facing;
        play(person, 'emote-yes', { once: true });
        continue;
      }
    }
    if (person.pause > 0) {
      person.pause -= dt;
      continue;
    }
    const next = person.path[0];
    if (next) {
      play(person, 'walk');
      const delta = next.clone().sub(pos);
      const distance = delta.length();
      const step = SPEED * dt;
      if (distance <= step) {
        pos.copy(next);
        person.path.shift();
        if (!person.path.length && person.plan) arrive(person);
      } else {
        pos.add(delta.multiplyScalar(step / distance));
        turn(person, Math.atan2(delta.x, delta.z), dt);
      }
      scareBirds(pos, 0.9);
      continue;
    }
    if (person.plan) turn(person, person.plan.face, dt);
    person.left -= dt;
    if (person.left <= 0) choose(person);
  }
}

function arrive(person) {
  const plan = person.plan;
  person.left = plan.left;
  if (plan.kind === 'sit') play(person, 'sit');
  else if (plan.kind === 'stall') play(person, 'interact-right');
  else play(person, 'idle');
  person.bubble.visible = plan.kind === 'visit';
}
