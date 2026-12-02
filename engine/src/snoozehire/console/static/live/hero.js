// Claude, the character: walks the streets to the job being worked on and acts out each
// step there. Between runs it has a life: it strolls the plaza, sits on a bench, fetches
// the mail when a letter came, and sleeps at home at night under a sign that says when
// the next run is.

import {
  HOME,
  MAILBOX,
  REDUCED,
  SPEED_FACTOR,
  THREE,
  app,
  behind,
  labelSprite,
  models,
  pick,
  random,
  scene,
  streetPath,
  timeOf,
} from './core.js';
import { popText, setAnchor, setSparkles } from './effects.js';
import { doorFor } from './shops.js';
import { BENCH_SEATS, PLAZA_SPOTS, STALL_SPOT, daylight, scareBirds, setMailFlag } from './world.js';

const HERO_SCALE = 0.95;
const WALK_SPEED = 1.15; // an unhurried stroll between shops
const RUN_SPEED = 2.6; // only to catch up with a long backlog of steps

export const hero = {
  object: null,
  mixer: null,
  actions: {},
  current: null,
  path: [],
  target: null, // job id the hero is heading to or working at
  mode: 'idle', // idle | walking | working | celebrating | leisure
  wait: 0,
  facing: 0,
  idleFor: 0,
  leisure: null, // { kind: wander | bench | mailbox | sleep, left, face, seat }
};

export function play(name, { once = false, fade = 0.3 } = {}) {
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

// ------------------------------------------------------------------ signs over home

const home = { sign: null, text: '', zzz: null };

function zzzSprite() {
  const canvas = document.createElement('canvas');
  canvas.width = 128;
  canvas.height = 128;
  const ctx = canvas.getContext('2d');
  ctx.font = '900 46px system-ui, -apple-system, Segoe UI, sans-serif';
  ctx.fillStyle = '#fffaf0';
  ctx.strokeStyle = 'rgba(30, 30, 60, 0.8)';
  ctx.lineWidth = 8;
  for (const [text, x, y, size] of [
    ['Z', 30, 100, 46],
    ['z', 64, 68, 36],
    ['z', 94, 40, 28],
  ]) {
    ctx.font = `900 ${size}px system-ui, -apple-system, Segoe UI, sans-serif`;
    ctx.strokeText(text, x, y);
    ctx.fillText(text, x, y);
  }
  const texture = new THREE.CanvasTexture(canvas);
  texture.colorSpace = THREE.SRGBColorSpace;
  const sprite = new THREE.Sprite(new THREE.SpriteMaterial({ map: texture, transparent: true, depthTest: false }));
  sprite.scale.setScalar(0.6);
  sprite.renderOrder = 9;
  sprite.visible = false;
  return sprite;
}

export function updateHomeSign() {
  const next = app.world && app.world.next_runs ? app.world.next_runs.apply : null;
  const killed = app.world && app.world.killed;
  const paused = app.world && app.world.paused;
  let lines;
  if (killed) lines = ['Everything is paused', 'kill switch on'];
  else if (paused) lines = ['Applying is paused', ''];
  else if (next) lines = ['Next apply run', timeOf(next)];
  else lines = ['Home', ''];
  const text = lines.join('|');
  if (!home.sign || text === home.text) return;
  home.text = text;
  home.sign.userData.draw(lines[1] ? lines : [lines[0]]);
}

// ------------------------------------------------------------------ setup

export function setupHero() {
  const gltf = models.hero;
  hero.object = gltf.scene;
  hero.object.scale.setScalar(HERO_SCALE);
  hero.object.position.copy(HOME);
  scene.add(hero.object);
  hero.mixer = new THREE.AnimationMixer(hero.object);
  for (const name of ['idle', 'walk', 'sprint', 'jump', 'sit', 'interact-right', 'interact-left', 'emote-yes', 'emote-no', 'pick-up', 'holding-both']) {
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
  // An invisible column to click on (the model's thin parts are hard to hit).
  const proxy = new THREE.Mesh(new THREE.CylinderGeometry(0.38, 0.38, 1.2, 10), new THREE.MeshBasicMaterial());
  proxy.position.y = 0.6;
  proxy.visible = false;
  proxy.userData.pick = { type: 'hero' };
  hero.object.add(proxy);
  hero.object.userData.pick = { type: 'hero' };
  play('idle');
  setAnchor(hero.object);
  home.sign = labelSprite(['Home'], { scale: 1.5, color: '#2f2620', ink: '#fff2dc' });
  home.sign.position.copy(HOME).add(new THREE.Vector3(-0.9, 1.9, -0.6));
  scene.add(home.sign);
  home.zzz = zzzSprite();
  scene.add(home.zzz);
  updateHomeSign();
}

// ------------------------------------------------------------------ walking

function routeTo(point) {
  hero.path = streetPath(hero.object.position, point);
  hero.mode = 'walking';
}

function standUp() {
  if (hero.leisure && hero.leisure.seat) hero.leisure.seat.taken = null;
  hero.leisure = null;
  home.zzz.visible = false;
}

export function goToJob(jobId) {
  const door = doorFor(jobId);
  if (!door || !hero.object) return false;
  if (hero.target === jobId && hero.mode !== 'idle' && hero.mode !== 'leisure') return true;
  standUp();
  hero.target = jobId;
  routeTo(door);
  return true;
}

export function goHome() {
  if (!hero.object) return;
  standUp();
  hero.target = null;
  routeTo(HOME.clone());
}

export function heroFree() {
  return hero.mode === 'idle' || hero.mode === 'leisure' || (hero.mode === 'walking' && hero.leisure !== null);
}

function turnTowards(angle, dt) {
  let diff = angle - hero.facing;
  diff = Math.atan2(Math.sin(diff), Math.cos(diff));
  hero.facing += REDUCED ? diff : diff * Math.min(1, dt * 8);
  hero.object.rotation.y = hero.facing;
}

// ------------------------------------------------------------------ life between runs

function calm() {
  return !app.active && !app.queue.length && !app.demo && !app.replaying && !hero.target;
}

function startLeisure() {
  let plan;
  if (app.pendingMail.length) {
    plan = { kind: 'mailbox', goal: MAILBOX.clone().add(new THREE.Vector3(-0.45, 0, -0.35)), face: Math.PI * 0.6 };
  } else if (daylight.night > 0.6) {
    plan = { kind: 'sleep', goal: HOME.clone(), face: 0.6 };
  } else {
    const seat = BENCH_SEATS.find((s) => !s.taken);
    const roll = Math.random();
    if (seat && roll < 0.35) {
      seat.taken = 'hero';
      plan = { kind: 'bench', goal: seat.at.clone(), face: seat.face, seat };
    } else if (roll < 0.55) {
      plan = { kind: 'wander', goal: STALL_SPOT.clone().add(new THREE.Vector3(0.4, 0, 0.6)), face: Math.PI * 1.25 };
    } else {
      plan = { kind: 'wander', goal: pick(PLAZA_SPOTS).clone(), face: random(-Math.PI, Math.PI) };
    }
  }
  hero.leisure = { ...plan, left: 0 };
  hero.path = streetPath(hero.object.position, plan.goal);
  hero.mode = 'walking';
}

function arriveLeisure() {
  const plan = hero.leisure;
  hero.mode = 'leisure';
  if (plan.kind === 'bench') {
    play('sit');
    plan.left = random(12, 22);
  } else if (plan.kind === 'sleep') {
    play('sit');
    home.zzz.visible = true;
    plan.left = Infinity;
  } else if (plan.kind === 'mailbox') {
    play('pick-up', { once: true });
    plan.left = 2.2;
    window.setTimeout(() => {
      const letters = app.pendingMail.splice(0);
      setMailFlag(false);
      if (letters.length) popText(letters.length > 1 ? `${letters.length} letters` : 'Mail!', '#fffaf0');
    }, 700);
  } else {
    play('idle');
    plan.left = random(4, 8);
  }
}

// ------------------------------------------------------------------ frame

export function updateHero(dt, t) {
  if (!hero.object) return;
  hero.mixer.update(dt);
  setSparkles(hero.mode === 'working');
  if (hero.mode === 'walking') {
    const next = hero.path[0];
    if (!next) {
      if (hero.leisure) arriveLeisure();
      else if (hero.target) {
        hero.mode = 'working';
        play('interact-right');
      } else {
        hero.mode = 'idle';
        hero.idleFor = 0;
        play('idle');
      }
      return;
    }
    const pos = hero.object.position;
    const hurry = behind() > 25 && !REDUCED;
    play(hurry ? 'sprint' : 'walk');
    const stroll = hero.leisure ? 0.8 : 1;
    const step = (hurry ? RUN_SPEED : WALK_SPEED) * stroll * SPEED_FACTOR[app.speed] * dt;
    const delta = next.clone().sub(pos);
    const distance = delta.length();
    if (distance <= step || REDUCED) {
      pos.copy(next);
      hero.path.shift();
    } else {
      pos.add(delta.multiplyScalar(step / distance));
    }
    if (distance > 0.001) turnTowards(Math.atan2(next.x - pos.x, next.z - pos.z), dt);
    scareBirds(pos);
  } else if (hero.mode === 'working') {
    turnTowards(Math.PI, dt); // face the shop
  } else if (hero.mode === 'leisure') {
    turnTowards(hero.leisure.face, dt);
    hero.leisure.left -= dt;
    if (hero.leisure.kind === 'sleep') {
      home.zzz.position.copy(hero.object.position).add(new THREE.Vector3(0.3, 1.25 + Math.sin(t * 1.5) * 0.08, 0));
      home.zzz.material.opacity = 0.6 + 0.4 * Math.sin(t * 1.5);
      if (daylight.night < 0.4 || !calm() || app.pendingMail.length) {
        standUp();
        hero.mode = 'idle';
        hero.idleFor = 0;
        play('idle');
      }
    } else if (hero.leisure.left <= 0 || !calm()) {
      standUp();
      hero.mode = 'idle';
      hero.idleFor = 0;
      play('idle');
    }
  } else if (hero.mode === 'idle') {
    turnTowards(0.6, dt);
    if (hero.wait > 0) {
      hero.wait -= dt;
      if (hero.wait <= 0 && !app.queue.length && hero.target) goHome();
    }
    hero.idleFor += dt;
    if (calm() && hero.idleFor > (app.pendingMail.length ? 0.5 : 3) && !REDUCED) startLeisure();
  }
  home.sign.visible = calm() && hero.mode !== 'working';
}
