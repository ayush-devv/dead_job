// Traffic: a few cars drive each street in both directions, slow down at the zebra
// crossing, keep their distance and stop for anyone walking in their lane. At the end
// of a street a car drives out of town and another comes in later.

import { CELL, PER_ROW, REDUCED, THREE, models, pick, random, scene } from './core.js';

const START = -1.6;
const END = PER_ROW * CELL - 0.8;
const CROSSING_X = 3 * CELL; // the crossing tile (col 3)
const TINTS = ['#ffffff', '#ff9a8a', '#9ad1ff', '#b7f0b0', '#ffe08a', '#d8b8ff'];

const cars = [];
let walkers = () => []; // positions of people on the streets (hero and townsfolk)

export function setWalkers(fn) {
  walkers = fn;
}

function makeCar(name, tint) {
  const object = models[name].scene.clone(true);
  object.traverse((o) => {
    if (o.isMesh) {
      o.material = o.material.clone();
      o.material.color.multiply(new THREE.Color(tint));
      o.raycast = () => {};
    }
  });
  object.scale.setScalar(0.95);
  scene.add(object);
  return object;
}

function laneZ(row, dir) {
  return -row * 4 + (dir > 0 ? 0.27 : -0.27);
}

function respawn(car) {
  car.x = car.dir > 0 ? START : END;
  car.wait = random(1, 6);
  car.object.visible = false;
}

export function setupTraffic() {
  const plan = [
    [0, 1],
    [0, -1],
    [1, 1],
    [1, -1],
    [2, 1],
  ];
  plan.forEach(([row, dir], i) => {
    const object = makeCar(i % 2 ? 'car_taxi' : 'car_sedan', pick(TINTS));
    const car = { object, row, dir, x: random(START + 1, END - 1), speed: 0, max: random(1.3, 1.9), wait: 0 };
    object.rotation.y = dir > 0 ? Math.PI / 2 : -Math.PI / 2;
    object.position.set(car.x, 0, laneZ(row, dir));
    cars.push(car);
  });
}

export function updateTraffic(dt) {
  if (REDUCED) return;
  const people = walkers();
  for (const car of cars) {
    if (car.wait > 0) {
      car.wait -= dt;
      if (car.wait <= 0) car.object.visible = true;
      continue;
    }
    const z = laneZ(car.row, car.dir);
    let limit = car.max;
    // Slow at the crossing.
    if (Math.abs(car.x + car.dir * 0.8 - CROSSING_X) < 1.1) limit *= 0.45;
    // Stop for anyone on the road just ahead (or already beside the bonnet).
    for (const p of people) {
      const ahead = (p.x - car.x) * car.dir;
      if (ahead > -0.5 && ahead < 1.6 && Math.abs(p.z - z) < 0.5) limit = 0;
    }
    // Keep a distance to the car ahead in the same lane.
    for (const other of cars) {
      if (other === car || other.row !== car.row || other.dir !== car.dir || other.wait > 0) continue;
      const gap = (other.x - car.x) * car.dir;
      if (gap > 0 && gap < 1.9) limit = Math.min(limit, gap < 1.2 ? 0 : other.speed);
    }
    car.speed += (limit - car.speed) * Math.min(1, dt * (limit < car.speed ? 5 : 1.5));
    car.x += car.speed * car.dir * dt;
    car.object.position.set(car.x, 0, z);
    if ((car.dir > 0 && car.x > END) || (car.dir < 0 && car.x < START)) respawn(car);
  }
}
