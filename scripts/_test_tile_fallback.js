/**
 * 离线瓦片「父级放大兜底」的离线单元测试（不需要浏览器、不需要真实瓦片）。
 *
 * 场景：离线包只铺到 z9（模拟全国铺底），用户把地图放大到 z14。
 * 期望：不出现空白，而是把 z9 瓦片按 1/32 裁出一小块放大铺满。
 */
const fs = require('fs'), vm = require('vm'), path = require('path');
const ROOT = path.join(__dirname, '..');

const EXIST = new Set([9]);        // 假装只有 z9 有瓦片
const drawn = [];

class FakeImage {
  constructor() { this.naturalWidth = 0; this.naturalHeight = 0; this.onload = null; this.onerror = null; }
  set src(u) {
    this._src = u;
    const m = /local\/amap_vector\/(\d+)\//.exec(u);
    const has = m && EXIST.has(Number(m[1]));
    setImmediate(() => {
      this.naturalWidth = this.naturalHeight = has ? 256 : 1;   // 没有 -> 后端回 1x1 占位
      this.onload && this.onload();
    });
  }
  get src() { return this._src; }
}

const ctx = {
  setTransform() {}, imageSmoothingEnabled: true, save() {}, restore() {}, beginPath() {},
  moveTo() {}, lineTo() {}, stroke() {}, fill() {}, arc() {}, closePath() {}, fillText() {},
  measureText() { return { width: 10 }; }, setLineDash() {},
  createLinearGradient() { return { addColorStop() {} }; },
  drawImage(img, ...a) {
    drawn.push({ w: img.naturalWidth, args: a.length, a: a });
  }
};
const canvas = {
  width: 900, height: 600, style: {}, parentElement: null,
  getContext() { return ctx; }, addEventListener() {}, removeEventListener() {},
  getBoundingClientRect() { return { width: 900, height: 600, left: 0, top: 0 }; }
};

const g = {
  window: null, document: { createElement() { return canvas; }, addEventListener() {} },
  devicePixelRatio: 1, requestAnimationFrame() { return 0; }, cancelAnimationFrame() {},
  addEventListener() {}, removeEventListener() {},
  setTimeout, setImmediate, console, Image: FakeImage
};
g.window = g;
vm.createContext(g);
vm.runInContext(fs.readFileSync(path.join(ROOT, 'web/js/coord.js'), 'utf8'), g);
vm.runInContext(fs.readFileSync(path.join(ROOT, 'web/js/map-engine.js'), 'utf8'), g);

function makeEngine(zoom) {
  const e = new g.MapEngine(canvas, { lon: 116.4074, lat: 39.9042, zoom: zoom, storeCrs: 'gcj02' });
  e.setSource({
    id: 'local:amap_vector', kind: 'offline', crs: 'gcj02',
    urlTemplate: '/api/v1/tiles/local/amap_vector/{z}/{x}/{y}.png',
    minZoom: 4, maxZoom: 17
  });
  return e;
}

function tick(n, e, cb) {
  drawn.length = 0;
  e._drawTiles();
  if (n > 0) return setImmediate(function () { tick(n - 1, e, cb); });
  cb();
}

// 场景一：z14 看图，只有 z9 数据 -> 应全部走父级裁切放大
const e = makeEngine(14);
tick(8, e, function () {
  const real = drawn.filter(function (d) { return d.w === 256; });
  const crop = drawn.filter(function (d) { return d.args === 8; });
  const bad = drawn.filter(function (d) { return d.w <= 1; });
  console.log('[场景1] z14 只有 z9 数据');
  console.log('  绘制 %d 块 / 有效 %d / 裁切放大 %d / 1px占位 %d',
    drawn.length, real.length, crop.length, bad.length);
  if (crop[0]) {
    const a = crop[0].a;
    console.log('  裁切参数: sx=%s sy=%s sw=%s sh=%s -> 目标边长 %s',
      a[0].toFixed(2), a[1].toFixed(2), a[2].toFixed(2), a[3].toFixed(2), a[6]);
  }
  const pass1 = real.length > 0 && bad.length === 0 && crop.length === real.length;
  console.log(pass1 ? '  PASS 无空白，全部由父级放大' : '  FAIL');

  // 场景二：z9 看图，本级就有数据 -> 不应出现裁切
  const e2 = makeEngine(9);
  tick(6, e2, function () {
    const real2 = drawn.filter(function (d) { return d.w === 256; });
    const crop2 = drawn.filter(function (d) { return d.args === 8; });
    console.log('[场景2] z9 本级有数据');
    console.log('  绘制 %d 块 / 有效 %d / 裁切 %d', drawn.length, real2.length, crop2.length);
    const pass2 = real2.length > 0 && crop2.length === 0;
    console.log(pass2 ? '  PASS 直接使用本级瓦片' : '  FAIL');
    console.log(pass1 && pass2 ? '\n全部通过' : '\n存在失败');
    process.exit(pass1 && pass2 ? 0 : 1);
  });
});
