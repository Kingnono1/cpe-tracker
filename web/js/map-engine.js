/**
 * 轻量 Canvas 地图引擎（零外部依赖）。
 *
 * 为什么自研而不用 Leaflet/ECharts-AMap：
 *   1. 需求③要求断网可用，而高德 JS SDK 必须联网加载，断网直接白屏。
 *   2. 需求④的三种底图模式（在线瓦片/本地瓦片/无底图网格）需要共用同一套
 *      墨卡托投影与视口变换，切换才能真正无缝——用第三方库反而要写更多胶水。
 *   3. Canvas 批量绘制数千轨迹点，性能远优于 DOM marker 方案。
 *
 * 坐标流水线：
 *   经纬度(存储 CRS) -> 底图 CRS -> zoom0 世界像素 -> 屏幕像素
 */
(function (global) {
  'use strict';

  var TILE = 256;
  var MAX_TILE_CACHE = 600;

  /**
   * @param {HTMLCanvasElement} canvas 画布元素
   * @param {Object} [opts] 配置项
   * @constructor
   */
  function MapEngine(canvas, opts) {
    opts = opts || {};
    this.canvas = canvas;
    this.ctx = canvas.getContext('2d');

    // 视图状态：中心用 zoom0 世界坐标表示，zoom 支持小数实现平滑缩放
    this.zoom = opts.zoom || 15;
    this.minZoom = 2;
    this.maxZoom = 21;
    var c = Coord.project(opts.lon || 120.3551, opts.lat || 36.0691);
    this.cx = c[0];
    this.cy = c[1];

    // 底图源
    this.source = { id: 'grid', kind: 'grid', crs: 'wgs84', urlTemplate: '', minZoom: 1, maxZoom: 18 };
    this.storeCrs = opts.storeCrs || 'wgs84';

    // 数据
    this.points = [];
    // 收藏标记：独立图层，画在轨迹之上，用于高亮收藏点
    this.markers = [];
    this.colorMode = 'rsrp';
    this.colorOf = opts.colorOf || function () { return '#2563eb'; };
    this.segmentColorOf = opts.segmentColorOf || null;
    // 不达标线段的颜色：叠加虚线，避免只靠红/绿区分（红绿色弱也能分辨）
    this.failColor = opts.failColor || null;
    this.showLine = true;
    this.showPoints = true;
    this.followLatest = true;
    // 辐射扇区叠加层：纯展示，不参与轨迹统计和断线判断
    this.sectors = [];
    // 轨迹断线阈值：时间/距离超过阈值就不连线，避免暂停和 GPS 跳点产生长直线
    this.maxGapM = opts.maxGapM || 300;
    this.maxGapSec = opts.maxGapSec || 10;

    // 瓦片缓存
    this._tiles = new Map();
    this._tileFails = 0;
    this._tileTries = 0;

    // 交互状态
    this._dragging = false;
    this._moved = false;
    this._last = null;
    this._pointers = new Map();
    this._pinchDist = 0;
    this._hover = null;

    // 渲染控制
    this._dirty = true;
    this._raf = null;
    this._dpr = 1;

    this._handlers = {};
    this._bind();
    this.resize();
    this._loop();
  }

  /* ================================================================
     事件
     ================================================================ */
  MapEngine.prototype.on = function (name, fn) {
    (this._handlers[name] = this._handlers[name] || []).push(fn);
    return this;
  };

  MapEngine.prototype._emit = function (name, payload) {
    var hs = this._handlers[name];
    if (!hs) return;
    for (var i = 0; i < hs.length; i++) hs[i](payload);
  };

  /* ================================================================
     视图
     ================================================================ */
  /** 请求重绘（合并到下一帧，避免同一帧内重复渲染）。 */
  MapEngine.prototype.invalidate = function () { this._dirty = true; };

  /** 适配画布尺寸与设备像素比。 */
  MapEngine.prototype.resize = function () {
    var dpr = global.devicePixelRatio || 1;
    var r = this.canvas.getBoundingClientRect();
    this._dpr = dpr;
    this.width = r.width;
    this.height = r.height;
    this.canvas.width = Math.max(1, Math.round(r.width * dpr));
    this.canvas.height = Math.max(1, Math.round(r.height * dpr));
    this.ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    this._dirty = true;
  };

  /** 当前缩放下的像素比例因子。 */
  MapEngine.prototype._scale = function () { return Math.pow(2, this.zoom); };

  /**
   * 当前视图中心点，统一返回 WGS84 经纬度。
   *
   * 底图可能是 GCJ02（高德系），这里转回 WGS84，调用方（如按需下载地图）
   * 就不用关心当前用的是哪套坐标。
   *
   * @returns {number[]} [lon, lat]
   */
  MapEngine.prototype.getCenter = function () {
    var ll = Coord.unproject(this.cx, this.cy);
    return Coord.convert(ll[0], ll[1], this.source.crs, 'wgs84');
  };

  /**
   * 世界坐标 -> 屏幕坐标。
   * @param {number} wx 世界 X
   * @param {number} wy 世界 Y
   * @returns {[number, number]}
   */
  MapEngine.prototype.worldToScreen = function (wx, wy) {
    var s = this._scale();
    return [(wx - this.cx) * s + this.width / 2, (wy - this.cy) * s + this.height / 2];
  };

  /**
   * 屏幕坐标 -> 世界坐标。
   * @param {number} sx 屏幕 X
   * @param {number} sy 屏幕 Y
   * @returns {[number, number]}
   */
  MapEngine.prototype.screenToWorld = function (sx, sy) {
    var s = this._scale();
    return [(sx - this.width / 2) / s + this.cx, (sy - this.height / 2) / s + this.cy];
  };

  /**
   * 屏幕坐标 -> 当前底图 CRS 的经纬度。
   * @param {number} sx 屏幕 X
   * @param {number} sy 屏幕 Y
   * @returns {[number, number]}
   */
  MapEngine.prototype.screenToLonLat = function (sx, sy) {
    var w = this.screenToWorld(sx, sy);
    return Coord.unproject(w[0], w[1]);
  };

  /**
   * 设置地图中心（输入为存储 CRS 的经纬度）。
   * @param {number} lon 经度
   * @param {number} lat 纬度
   */
  MapEngine.prototype.setCenter = function (lon, lat) {
    var ll = Coord.convert(lon, lat, this.storeCrs, this.source.crs);
    var w = Coord.project(ll[0], ll[1]);
    this.cx = w[0];
    this.cy = w[1];
    this._dirty = true;
  };

  /**
   * 设置缩放级别。
   * @param {number} z 目标级别
   * @param {number} [ax] 缩放锚点屏幕 X，默认画布中心
   * @param {number} [ay] 缩放锚点屏幕 Y
   */
  MapEngine.prototype.setZoom = function (z, ax, ay) {
    var nz = Math.max(this.minZoom, Math.min(this.maxZoom, z));
    if (nz === this.zoom) return;

    if (ax == null) { ax = this.width / 2; ay = this.height / 2; }
    // 保持锚点下的地理位置不动：先记锚点世界坐标，缩放后反推新中心
    var before = this.screenToWorld(ax, ay);
    this.zoom = nz;
    var after = this.screenToWorld(ax, ay);
    this.cx += before[0] - after[0];
    this.cy += before[1] - after[1];

    this._dirty = true;
    this._emit('zoom', this.zoom);
  };

  /**
   * 缩放到覆盖全部轨迹点。
   * @param {number} [padding] 边距像素
   */
  MapEngine.prototype.fitPoints = function (padding) {
    if (!this.points.length) return;
    padding = padding == null ? 60 : padding;

    var minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity;
    for (var i = 0; i < this.points.length; i++) {
      var p = this.points[i];
      if (p.valid === false) continue;
      if (p._wx < minX) minX = p._wx;
      if (p._wx > maxX) maxX = p._wx;
      if (p._wy < minY) minY = p._wy;
      if (p._wy > maxY) maxY = p._wy;
    }
    if (!isFinite(minX) || !isFinite(minY)) return;

    this.cx = (minX + maxX) / 2;
    this.cy = (minY + maxY) / 2;

    var dx = maxX - minX, dy = maxY - minY;
    if (dx < 1e-9 && dy < 1e-9) {
      // 所有点重合，给一个合理的街道级视野
      this.zoom = 17;
    } else {
      var sx = (this.width - padding * 2) / Math.max(dx, 1e-9);
      var sy = (this.height - padding * 2) / Math.max(dy, 1e-9);
      this.zoom = Math.max(this.minZoom,
        Math.min(this.maxZoom, Math.log(Math.min(sx, sy)) / Math.LN2));
    }
    this._dirty = true;
    this._emit('zoom', this.zoom);
  };

  /* ================================================================
     数据
     ================================================================ */
  /**
   * 计算并缓存点在当前底图 CRS 下的世界坐标。
   * 无坐标的点（lon/lat 为 null）标记 _noCoord，不参与投影与绘制。
   * @param {Object} p 轨迹点
   */
  MapEngine.prototype._projectPoint = function (p) {
    if (p.lon == null || p.lat == null) {
      p._noCoord = true;
      p._wx = p._wy = null;
      return;
    }
    p._noCoord = false;
    var ll = Coord.convert(p.lon, p.lat, p.crs || this.storeCrs, this.source.crs);
    var w = Coord.project(ll[0], ll[1]);
    p._wx = w[0];
    p._wy = w[1];
  };

  /** 重算全部点的投影（底图 CRS 变化时调用）。 */
  MapEngine.prototype._reprojectAll = function () {
    for (var i = 0; i < this.points.length; i++) this._projectPoint(this.points[i]);
  };

  /**
   * 全量替换轨迹数据。
   * @param {Array<Object>} points 轨迹点数组
   */
  MapEngine.prototype.setPoints = function (points) {
    this.points = points || [];
    this._reprojectAll();
    this._dirty = true;
  };

  /**
   * 追加一个轨迹点。
   * @param {Object} p 轨迹点
   * @param {number} [maxKeep] 内存中保留的最大点数
   */
  MapEngine.prototype.addPoint = function (p, maxKeep) {
    this._projectPoint(p);
    this.points.push(p);
    if (maxKeep && this.points.length > maxKeep) {
      this.points.splice(0, this.points.length - maxKeep);
    }
    if (this.followLatest && !p._noCoord) {
      this.cx = p._wx;
      this.cy = p._wy;
    }
    this._dirty = true;
  };

  /** 清空轨迹。 */
  MapEngine.prototype.clear = function () {
    this.points = [];
    this._dirty = true;
  };

  /* ================================================================
     收藏标记（在地图上高亮收藏点）
     ================================================================ */
  /**
   * 计算并缓存一个收藏标记的世界坐标。
   * @param {Object} m 标记对象 {lon, lat, ...}
   */
  MapEngine.prototype._projectMarker = function (m) {
    if (m.lon == null || m.lat == null) {
      m._noCoord = true;
      m._wx = m._wy = null;
      return;
    }
    m._noCoord = false;
    var ll = Coord.convert(m.lon, m.lat, m.crs || 'wgs84', this.source.crs);
    var w = Coord.project(ll[0], ll[1]);
    m._wx = w[0];
    m._wy = w[1];
  };

  /** 重算全部收藏标记投影。 */
  MapEngine.prototype._reprojectMarkers = function () {
    for (var i = 0; i < this.markers.length; i++) this._projectMarker(this.markers[i]);
  };

  /**
   * 全量设置收藏标记。
   * @param {Array<Object>} markers 收藏标记数组（含 lon/lat 字段）
   */
  MapEngine.prototype.setMarkers = function (markers) {
    this.markers = markers || [];
    this._reprojectMarkers();
    this._dirty = true;
  };

  /** 清空收藏标记。 */
  MapEngine.prototype.clearMarkers = function () {
    this.markers = [];
    this._dirty = true;
  };

  /* ================================================================
     辐射扇区
     ================================================================ */
  /**
   * 把扇区弧线点转换到当前底图 CRS 并缓存世界坐标。
   * 只在新建扇区或底图 CRS 变化时调用，避免每帧做球面/坐标转换。
   * @param {Object} sec 扇区对象
   */
  MapEngine.prototype._projectSector = function (sec) {
    var crs = this.source.crs;
    var ring = [];
    var i, ll, w;

    for (i = 0; i < sec.ringLL.length; i++) {
      ll = Coord.convert(sec.ringLL[i][0], sec.ringLL[i][1], 'wgs84', crs);
      w = Coord.project(ll[0], ll[1]);
      ring.push([w[0], w[1]]);
    }
    sec._ring = ring;

    ll = Coord.convert(sec.lon, sec.lat, 'wgs84', crs);
    w = Coord.project(ll[0], ll[1]);
    sec._cx = w[0];
    sec._cy = w[1];

    ll = Coord.convert(sec.edgeLL[0], sec.edgeLL[1], 'wgs84', crs);
    w = Coord.project(ll[0], ll[1]);
    sec._ex = w[0];
    sec._ey = w[1];
  };

  /** 重算全部扇区（底图 CRS 变化时调用）。 */
  MapEngine.prototype._reprojectSectors = function () {
    for (var i = 0; i < this.sectors.length; i++) {
      this._projectSector(this.sectors[i]);
    }
  };

  /**
   * 创建一个扇区对象。
   *
   * 几何定义：以 (lon, lat) 为基点，朝向 azimuth 为中心线，
   * 夹角 angle 在中心线两侧各平分一半，外弧半径为 radiusM 米。
   *
   * @param {Object} spec {lon, lat, azimuth, angle, radiusM}
   * @returns {Object|null} 参数非法时返回 null
   */
  MapEngine.prototype._buildSector = function (spec) {
    var lon = Number(spec.lon);
    var lat = Number(spec.lat);
    var az = Number(spec.azimuth);
    var angle = Number(spec.angle);
    var radius = Number(spec.radiusM);

    if (!isFinite(lon) || !isFinite(lat) || !isFinite(az) ||
        !isFinite(angle) || !isFinite(radius)) return null;
    if (lat < -90 || lat > 90 || radius <= 0 || angle <= 0) return null;

    az = ((az % 360) + 360) % 360;
    angle = Math.min(360, angle);

    var start = az - angle / 2;
    // 每 2° 取一个弧点，360° 最多 180 段，绘制开销可控
    var steps = Math.max(2, Math.ceil(angle / 2));
    var ringLL = [[lon, lat]];
    for (var i = 0; i <= steps; i++) {
      ringLL.push(Coord.destination(lon, lat, start + angle * i / steps, radius));
    }

    var sec = {
      lon: lon,
      lat: lat,
      azimuth: az,
      angle: angle,
      radiusM: radius,
      ringLL: ringLL,
      edgeLL: Coord.destination(lon, lat, az, radius)
    };
    this._projectSector(sec);
    return sec;
  };

  /**
   * 设置唯一扇区；传 null 等价于清除。
   * @param {Object|null} spec
   * @returns {Object|null} 实际生效的扇区
   */
  MapEngine.prototype.setSector = function (spec) {
    var sec = spec ? this._buildSector(spec) : null;
    this.sectors = sec ? [sec] : [];
    this._dirty = true;
    return sec;
  };

  /** 清除全部扇区。 */
  MapEngine.prototype.clearSectors = function () {
    this.sectors = [];
    this._dirty = true;
  };

  /* ================================================================
     底图源
     ================================================================ */
  /**
   * 切换底图源。
   * @param {Object} src 瓦片源描述 {id, kind, crs, urlTemplate, minZoom, maxZoom}
   */
  MapEngine.prototype.setSource = function (src) {
    var crsChanged = src.crs !== this.source.crs;

    // 切换 CRS 时保持地理中心不变：先记住当前中心的经纬度
    var centerLL = null;
    if (crsChanged) {
      centerLL = Coord.unproject(this.cx, this.cy);
      centerLL = Coord.convert(centerLL[0], centerLL[1], this.source.crs, src.crs);
    }

    this.source = src;
    this._tiles.clear();
    this._tileFails = 0;
    this._tileTries = 0;

    if (crsChanged) {
      var w = Coord.project(centerLL[0], centerLL[1]);
      this.cx = w[0];
      this.cy = w[1];
      this._reprojectAll();
      this._reprojectSectors();
      this._reprojectMarkers();
    }

    this._dirty = true;
    this._emit('source', src);
  };

  /* ================================================================
     瓦片
     ================================================================ */
  /**
   * 取（必要时发起请求）一块瓦片的缓存条目。
   * @param {number} z 级别
   * @param {number} x 列
   * @param {number} y 行
   * @returns {Object} 条目 {img, ok, blank, crop}
   */
  MapEngine.prototype._ensureTile = function (z, x, y) {
    var key = z + '/' + x + '/' + y;
    var t = this._tiles.get(key);
    if (t) return t;

    if (this._tiles.size > MAX_TILE_CACHE) {
      // 简易 LRU：清掉最早插入的四分之一
      var drop = Math.floor(MAX_TILE_CACHE / 4);
      var it = this._tiles.keys();
      for (var i = 0; i < drop; i++) {
        var k = it.next().value;
        if (k === undefined) break;
        this._tiles.delete(k);
      }
    }

    var entry = { img: new Image(), ok: false, blank: false, crop: null };
    this._tiles.set(key, entry);

    var self = this;
    entry.img.onload = function () {
      // 后端对缺失瓦片回的是 1x1 透明占位图（HTTP 200，所以不会触发 onerror），
      // 这种情况标记为 blank，交给 _resolveTile 用父级瓦片放大顶上。
      if (entry.img.naturalWidth <= 1 || entry.img.naturalHeight <= 1) {
        entry.blank = true;
      } else {
        entry.ok = true;
      }
      self._dirty = true;
    };
    entry.img.onerror = function () {
      entry.blank = true;
      self._dirty = true;
      self._tileFails++;
      // 失败率过高时对外告警，供 UI 提示用户切换底图
      if (self._tileTries > 12 && self._tileFails / self._tileTries > 0.6) {
        self._emit('tileerror', { tries: self._tileTries, fails: self._tileFails });
        self._tileTries = self._tileFails = 0;
      }
    };

    this._tileTries++;
    entry.img.src = this.source.urlTemplate
      .replace('{z}', z).replace('{x}', x).replace('{y}', y);
    return entry;
  };

  /** 父级兜底最多放大几级（2^5=32 倍，再放大就只剩色块了）。 */
  var MAX_UPSCALE = 5;

  /**
   * 解析出要绘制的瓦片：优先本级，缺失则用最近可用的上级瓦片裁切放大。
   *
   * 离线包不可能把全国铺到 z18（那是几十亿张），所以现场常见的场景是
   * 「全国只有 z11，用户在 z16 看图」。没有兜底时满屏空白，有了兜底至少
   * 还有路网轮廓和地名，能判断自己站在哪。
   *
   * @param {number} z 级别
   * @param {number} x 列
   * @param {number} y 行
   * @returns {Object|null} 就绪条目（可能带 crop 裁切信息），否则 null
   */
  MapEngine.prototype._resolveTile = function (z, x, y) {
    var e = this._ensureTile(z, x, y);
    if (e.crop) return e;
    if (e.ok) return e;
    if (!e.blank) return null;          // 本级还在加载中，先不兜底

    var minZ = Math.max(0, this.source.minZoom || 1);
    for (var d = 1; d <= MAX_UPSCALE && z - d >= minZ; d++) {
      var f = 1 << d;
      var ax = Math.floor(x / f), ay = Math.floor(y / f);
      var a = this._ensureTile(z - d, ax, ay);
      if (a.ok && !a.crop) {
        var n = a.img.naturalWidth || TILE;
        var sub = n / f;
        if (sub < 4) break;             // 只剩几个像素，放大没意义
        e.crop = {
          sx: (x - ax * f) * sub,
          sy: (y - ay * f) * sub,
          sw: sub,
          sh: sub
        };
        e.srcImg = a.img;    // 真正的像素来源是上级瓦片，不是本级的占位图
        return e;
      }
    }
    return null;
  };

  /**
   * 清空瓦片缓存并重绘。
   *
   * 瓦片条目一旦被判定为「本地没有」就会一直缓存着不再请求，
   * 所以按需下载完成后必须调这个，否则新下的瓦片要等到缓存被 LRU 挤掉才显示。
   */
  MapEngine.prototype.reloadTiles = function () {
    this._tiles.clear();
    this._tileFails = 0;
    this._tileTries = 0;
    this._dirty = true;
  };

  /** 绘制瓦片底图层。 */
  MapEngine.prototype._drawTiles = function () {
    var ctx = this.ctx;
    var src = this.source;
    if (!src.urlTemplate) return;

    // 瓦片按整数级加载，非整数缩放通过拉伸绘制补足
    var tz = Math.round(this.zoom);
    tz = Math.max(src.minZoom || 1, Math.min(src.maxZoom || 18, tz));
    tz = Math.max(0, Math.min(22, tz));

    var n = Math.pow(2, tz);
    var tileWorld = TILE / n;          // 一块瓦片在 zoom0 世界坐标下的边长
    var s = this._scale();
    var tileScreen = tileWorld * s;    // 一块瓦片在屏幕上的边长

    var left = this.cx - (this.width / 2) / s;
    var top = this.cy - (this.height / 2) / s;
    var right = this.cx + (this.width / 2) / s;
    var bottom = this.cy + (this.height / 2) / s;

    var x0 = Math.floor(left / tileWorld);
    var x1 = Math.floor(right / tileWorld);
    var y0 = Math.floor(top / tileWorld);
    var y1 = Math.floor(bottom / tileWorld);

    y0 = Math.max(0, y0);
    y1 = Math.min(n - 1, y1);

    ctx.imageSmoothingEnabled = true;
    for (var ty = y0; ty <= y1; ty++) {
      for (var tx = x0; tx <= x1; tx++) {
        // 经度方向环绕，跨 180 度也能正常显示
        var wrapped = ((tx % n) + n) % n;
        var t = this._resolveTile(tz, wrapped, ty);
        if (!t) continue;

        var dx = (tx * tileWorld - this.cx) * s + this.width / 2;
        var dy = (ty * tileWorld - this.cy) * s + this.height / 2;
        // +1 消除相邻瓦片间的亚像素缝隙
        var dw = Math.ceil(tileScreen) + 1;
        var img = t.srcImg || t.img;
        if (t.crop) {
          // 父级瓦片裁出对应的一小块，放大铺满本格
          ctx.drawImage(
            img, t.crop.sx, t.crop.sy, t.crop.sw, t.crop.sh,
            Math.round(dx), Math.round(dy), dw, dw
          );
        } else {
          ctx.drawImage(img, Math.round(dx), Math.round(dy), dw, dw);
        }
      }
    }
  };

  /* ================================================================
     网格底图（无底图模式）
     ================================================================ */
  var GRID_STEPS = [30, 10, 5, 2, 1, 0.5, 0.2, 0.1, 0.05, 0.02, 0.01,
    0.005, 0.002, 0.001, 0.0005, 0.0002, 0.0001, 0.00005];

  /**
   * 选择当前缩放下合适的网格间隔。
   * @returns {number} 间隔（度）
   */
  MapEngine.prototype._gridStep = function () {
    // 目标：屏幕上每约 110 像素一条经线
    var s = this._scale();
    var degPerPx = 360 / (TILE * s);
    var target = degPerPx * 110;
    for (var i = 0; i < GRID_STEPS.length; i++) {
      if (GRID_STEPS[i] <= target) return GRID_STEPS[i];
    }
    return GRID_STEPS[GRID_STEPS.length - 1];
  };

  /**
   * 格式化经纬度标注。
   * @param {number} v 度数
   * @param {number} step 当前间隔，用于决定小数位
   * @returns {string}
   */
  function fmtDeg(v, step) {
    var d = step >= 1 ? 0 : Math.min(6, Math.ceil(-Math.log(step) / Math.LN10) + 1);
    return v.toFixed(d) + '\u00B0';
  }

  /** 绘制经纬网格与标注。 */
  MapEngine.prototype._drawGrid = function () {
    var ctx = this.ctx;
    var step = this._gridStep();

    var tl = this.screenToLonLat(0, 0);
    var br = this.screenToLonLat(this.width, this.height);
    var lonMin = tl[0], lonMax = br[0];
    var latMax = tl[1], latMin = br[1];

    ctx.save();
    ctx.lineWidth = 1;
    ctx.font = '10px ui-monospace, Menlo, Consolas, monospace';
    ctx.textBaseline = 'top';

    // 经线
    var lon0 = Math.floor(lonMin / step) * step;
    for (var lon = lon0; lon <= lonMax + step; lon += step) {
      var w = Coord.project(lon, 0);
      var sx = (w[0] - this.cx) * this._scale() + this.width / 2;
      if (sx < -40 || sx > this.width + 40) continue;

      var isMajor = Math.abs(lon % (step * 5)) < step * 1e-6;
      ctx.strokeStyle = isMajor ? 'rgba(100,116,139,.30)' : 'rgba(148,163,184,.18)';
      ctx.beginPath();
      ctx.moveTo(Math.round(sx) + .5, 0);
      ctx.lineTo(Math.round(sx) + .5, this.height);
      ctx.stroke();

      if (isMajor) {
        ctx.fillStyle = 'rgba(71,85,105,.85)';
        ctx.textAlign = 'left';
        ctx.fillText(fmtDeg(lon, step), sx + 4, 4);
      }
    }

    // 纬线
    var lat0 = Math.floor(latMin / step) * step;
    for (var lat = lat0; lat <= latMax + step; lat += step) {
      if (lat > Coord.MAX_LAT || lat < -Coord.MAX_LAT) continue;
      var wy = Coord.project(0, lat)[1];
      var sy = (wy - this.cy) * this._scale() + this.height / 2;
      if (sy < -40 || sy > this.height + 40) continue;

      var major = Math.abs(lat % (step * 5)) < step * 1e-6;
      ctx.strokeStyle = major ? 'rgba(100,116,139,.30)' : 'rgba(148,163,184,.18)';
      ctx.beginPath();
      ctx.moveTo(0, Math.round(sy) + .5);
      ctx.lineTo(this.width, Math.round(sy) + .5);
      ctx.stroke();

      if (major) {
        ctx.fillStyle = 'rgba(71,85,105,.85)';
        ctx.textAlign = 'left';
        ctx.fillText(fmtDeg(lat, step), 4, sy + 3);
      }
    }

    ctx.restore();
  };

  /* ================================================================
     轨迹渲染
     ================================================================ */
  /**
   * 判断两个相邻点之间是否应该断线。
   * @param {Object} a 前一点
   * @param {Object} b 当前点
   * @returns {boolean}
   */
  MapEngine.prototype._isGap = function (a, b) {
    if (!a || !b) return true;
    if (a.valid === false || b.valid === false) return true;
    if (a.gap || b.gap) return true;
    // 无坐标点不参与连线
    if (a._noCoord || b._noCoord) return true;

    if (this.maxGapM > 0 && a.lon != null && b.lon != null) {
      var d = Coord.distanceM(a.lon, a.lat, b.lon, b.lat);
      if (d > this.maxGapM) return true;
    }

    if (this.maxGapSec > 0 && a.t && b.t) {
      var dt = (Date.parse(b.t) - Date.parse(a.t)) / 1000;
      if (isFinite(dt) && dt > this.maxGapSec) return true;
    }
    return false;
  };

  /**
   * 绘制辐射扇区叠加层。
   *
   * 画在轨迹之下：扇区是背景参考，不能盖住红绿轨迹点。
   * 几何点已在 _projectSector 中缓存为世界坐标，这里只做视口变换。
   */
  MapEngine.prototype._drawSectors = function () {
    if (!this.sectors.length) return;

    var ctx = this.ctx;
    var s = this._scale();
    var ox = this.width / 2 - this.cx * s;
    var oy = this.height / 2 - this.cy * s;
    var pad = 120;
    var i, k, x, y;

    for (k = 0; k < this.sectors.length; k++) {
      var sec = this.sectors[k];
      var ring = sec._ring;
      if (!ring || ring.length < 3) continue;

      // 视口裁剪：扇形完全在屏幕外时不做任何绘制
      var minX = Infinity, maxX = -Infinity;
      var minY = Infinity, maxY = -Infinity;
      for (i = 0; i < ring.length; i++) {
        x = ring[i][0] * s + ox;
        y = ring[i][1] * s + oy;
        if (x < minX) minX = x;
        if (x > maxX) maxX = x;
        if (y < minY) minY = y;
        if (y > maxY) maxY = y;
      }
      if (maxX < -pad || minX > this.width + pad ||
          maxY < -pad || minY > this.height + pad) continue;

      ctx.save();

      // 饼形：基点 + 外弧，一次闭合路径填充和描边
      ctx.beginPath();
      for (i = 0; i < ring.length; i++) {
        x = ring[i][0] * s + ox;
        y = ring[i][1] * s + oy;
        if (i === 0) ctx.moveTo(x, y);
        else ctx.lineTo(x, y);
      }
      ctx.closePath();
      ctx.fillStyle = 'rgba(37,99,235,.16)';
      ctx.fill();
      ctx.lineJoin = 'round';
      ctx.lineWidth = 2;
      ctx.strokeStyle = 'rgba(37,99,235,.92)';
      ctx.stroke();

      // 中心线：虚线 + 箭头，明确“朝向”对应的方向
      var cx = sec._cx * s + ox;
      var cy = sec._cy * s + oy;
      var ex = sec._ex * s + ox;
      var ey = sec._ey * s + oy;
      ctx.setLineDash([7, 5]);
      ctx.lineWidth = 1.4;
      ctx.strokeStyle = 'rgba(29,78,216,.9)';
      ctx.beginPath();
      ctx.moveTo(cx, cy);
      ctx.lineTo(ex, ey);
      ctx.stroke();
      ctx.setLineDash([]);

      var a = Math.atan2(ey - cy, ex - cx);
      ctx.beginPath();
      ctx.moveTo(ex, ey);
      ctx.lineTo(ex - 9 * Math.cos(a - 0.42), ey - 9 * Math.sin(a - 0.42));
      ctx.moveTo(ex, ey);
      ctx.lineTo(ex - 9 * Math.cos(a + 0.42), ey - 9 * Math.sin(a + 0.42));
      ctx.stroke();

      // 基点标记
      ctx.beginPath();
      ctx.arc(cx, cy, 5, 0, 6.283185307179586);
      ctx.fillStyle = '#1d4ed8';
      ctx.fill();
      ctx.lineWidth = 2;
      ctx.strokeStyle = '#fff';
      ctx.stroke();

      // 参数标注：靠近基点，自动避让画布边缘
      var label = '朝向 ' + fmtSectorNum(sec.azimuth) + '\u00B0' +
        ' · 夹角 ' + fmtSectorNum(sec.angle) + '\u00B0' +
        ' · ' + fmtSectorDist(sec.radiusM);
      ctx.font = '600 11px "Segoe UI", system-ui, sans-serif';
      ctx.textAlign = 'left';
      ctx.textBaseline = 'bottom';
      var tw = ctx.measureText(label).width;
      var lx = cx + 10;
      if (lx + tw > this.width - 6) lx = Math.max(6, cx - 10 - tw);
      var ly = cy - 9;
      if (ly < 14) ly = cy + 20;
      ctx.lineWidth = 3;
      ctx.strokeStyle = 'rgba(255,255,255,.92)';
      ctx.strokeText(label, lx, ly);
      ctx.fillStyle = '#1d4ed8';
      ctx.fillText(label, lx, ly);

      ctx.restore();
    }
  };

  function fmtSectorNum(v) {
    return Math.abs(v - Math.round(v)) < 1e-6 ? String(Math.round(v)) : v.toFixed(1);
  }

  function fmtSectorDist(m) {
    if (m >= 1000) return (m / 1000).toFixed(m >= 10000 ? 0 : 1) + ' km';
    return Math.round(m) + ' m';
  }

  /** 绘制轨迹连线与采样点。 */
  MapEngine.prototype._drawTrack = function () {
    var pts = this.points;
    if (!pts.length) return;

    var ctx = this.ctx;
    var s = this._scale();
    var ox = this.width / 2 - this.cx * s;
    var oy = this.height / 2 - this.cy * s;

    var pad = 80;
    var i, p, sx, sy;

    // --- 连线：按质量分段着色；同一颜色的线段一次 stroke，避免频繁切换样式
    if (this.showLine && pts.length > 1) {
      var segments = {};
      var allSegs = []; // 同一批线段，先画一层描边提升与底图的对比度
      var minX = -pad, maxX = this.width + pad, minY = -pad, maxY = this.height + pad;
      for (i = 1; i < pts.length; i++) {
        var a = pts[i - 1], b = pts[i];
        if (this._isGap(a, b)) continue;
        var color = this.segmentColorOf
          ? this.segmentColorOf(a, b, this.colorMode)
          : this.colorOf(b, this.colorMode);
        var x1 = a._wx * s + ox, y1 = a._wy * s + oy;
        var x2 = b._wx * s + ox, y2 = b._wy * s + oy;
        // 视口裁剪：两端都在视口外则跳过这条线段（长轨迹只画可见部分）
        if ((x1 < minX && x2 < minX) || (x1 > maxX && x2 > maxX) ||
            (y1 < minY && y2 < minY) || (y1 > maxY && y2 > maxY)) continue;
        (segments[color] = segments[color] || []).push(x1, y1, x2, y2);
        allSegs.push(x1, y1, x2, y2);
      }

      ctx.save();
      ctx.lineJoin = 'round';
      ctx.lineCap = 'round';

      // 1) 描边：深色半透明细边，浅色和深色底图上都能看清轨迹
      if (allSegs.length) {
        ctx.setLineDash([]);
        ctx.lineWidth = 6;
        ctx.strokeStyle = 'rgba(15,23,42,.22)';
        ctx.beginPath();
        for (i = 0; i < allSegs.length; i += 4) {
          ctx.moveTo(allSegs[i], allSegs[i + 1]);
          ctx.lineTo(allSegs[i + 2], allSegs[i + 3]);
        }
        ctx.stroke();
      }

      // 2) 彩色线：不通过段落用虚线，不只依赖红/绿
      for (var segColor in segments) {
        if (!Object.prototype.hasOwnProperty.call(segments, segColor)) continue;
        var arr = segments[segColor];
        var isFail = this.failColor && segColor === this.failColor;
        ctx.setLineDash(isFail ? [7, 5] : []);
        ctx.lineWidth = isFail ? 4 : 3.5;
        ctx.strokeStyle = segColor;
        ctx.beginPath();
        for (i = 0; i < arr.length; i += 4) {
          ctx.moveTo(arr[i], arr[i + 1]);
          ctx.lineTo(arr[i + 2], arr[i + 3]);
        }
        ctx.stroke();
      }
      ctx.restore();
    }

    // --- 采样点：按颜色分桶后批量绘制，避免每点切换 fillStyle
    if (this.showPoints) {
      var buckets = {};
      for (i = 0; i < pts.length; i++) {
        p = pts[i];
        if (p._noCoord) continue;  // 无坐标点不画在地图上
        sx = p._wx * s + ox;
        sy = p._wy * s + oy;
        if (sx < -pad || sx > this.width + pad || sy < -pad || sy > this.height + pad) continue;

        var c = this.colorOf(p, this.colorMode);
        (buckets[c] = buckets[c] || []).push(sx, sy);
      }

      var r = this.zoom >= 16 ? 4 : (this.zoom >= 13 ? 3.2 : 2.4);
      ctx.save();
      ctx.strokeStyle = 'rgba(255,255,255,.9)';
      ctx.lineWidth = 1;
      for (var color in buckets) {
        if (!Object.prototype.hasOwnProperty.call(buckets, color)) continue;
        var arr = buckets[color];
        ctx.fillStyle = color;
        ctx.beginPath();
        for (i = 0; i < arr.length; i += 2) {
          ctx.moveTo(arr[i] + r, arr[i + 1]);
          ctx.arc(arr[i], arr[i + 1], r, 0, 6.283185307179586);
        }
        ctx.fill();
      }
      ctx.restore();
    }

    // --- 最新点：静态高亮（不做持续动画，避免空闲时 60fps 全量重绘）
    var last = pts[pts.length - 1];
    if (!last._noCoord) {
      sx = last._wx * s + ox;
      sy = last._wy * s + oy;
      if (sx > -60 && sx < this.width + 60 && sy > -60 && sy < this.height + 60) {
        ctx.save();
        ctx.beginPath();
        ctx.arc(sx, sy, 6, 0, 6.283185307179586);
        ctx.fillStyle = '#2563eb';
        ctx.fill();
        ctx.lineWidth = 2.5;
        ctx.strokeStyle = '#fff';
        ctx.stroke();
        ctx.restore();
      }
    }
    this._pulsing = false;

    // --- 悬停点高亮
    if (this._hover && !this._hover._noCoord) {
      sx = this._hover._wx * s + ox;
      sy = this._hover._wy * s + oy;
      ctx.save();
      ctx.beginPath();
      ctx.arc(sx, sy, 8, 0, 6.283185307179586);
      ctx.strokeStyle = '#0f172a';
      ctx.lineWidth = 2;
      ctx.stroke();
      ctx.restore();
    }
  };

  /* ================================================================
     收藏标记绘制（画在轨迹之上，高亮收藏点）
     ================================================================ */
  MapEngine.prototype._drawMarkers = function () {
    if (!this.markers.length) return;
    var ctx = this.ctx;
    var s = this._scale();
    var ox = this.width / 2 - this.cx * s;
    var oy = this.height / 2 - this.cy * s;
    var pad = 80;

    for (var i = 0; i < this.markers.length; i++) {
      var m = this.markers[i];
      if (m._noCoord) continue;
      var x = m._wx * s + ox;
      var y = m._wy * s + oy;
      if (x < -pad || x > this.width + pad || y < -pad || y > this.height + pad) continue;

      // 收藏点用金色五角星 + 白色描边高亮，叠加暗色光晕提升在任意底图上的对比度
      var r = this.zoom >= 16 ? 10 : (this.zoom >= 13 ? 8 : 6);
      ctx.save();
      ctx.beginPath();
      ctx.arc(x, y, r + 5, 0, 6.283185307179586);
      ctx.fillStyle = 'rgba(245, 158, 11, .28)';
      ctx.fill();
      ctx.restore();

      ctx.save();
      ctx.translate(x, y);
      ctx.beginPath();
      for (var k = 0; k < 10; k++) {
        var ang = -Math.PI / 2 + k * Math.PI / 5;
        var rad = (k % 2 === 0) ? r : r * 0.45;
        var px = Math.cos(ang) * rad;
        var py = Math.sin(ang) * rad;
        if (k === 0) ctx.moveTo(px, py);
        else ctx.lineTo(px, py);
      }
      ctx.closePath();
      ctx.fillStyle = '#f59e0b';
      ctx.fill();
      ctx.lineWidth = 1.6;
      ctx.lineJoin = 'round';
      ctx.strokeStyle = '#fff';
      ctx.stroke();
      ctx.restore();
    }
  };

  /* ================================================================
     比例尺
     ================================================================ */
  /**
   * 计算比例尺信息。
   * @returns {{px: number, label: string}}
   */
  MapEngine.prototype.getScaleBar = function () {
    var centerLL = Coord.unproject(this.cx, this.cy);
    var mPerPx = 156543.03392 * Math.cos(centerLL[1] * Math.PI / 180) / this._scale();
    var target = mPerPx * 90;   // 目标长度约 90 像素

    var pow = Math.pow(10, Math.floor(Math.log(target) / Math.LN10));
    var nice = [1, 2, 5, 10];
    var val = pow;
    for (var i = 0; i < nice.length; i++) {
      if (pow * nice[i] <= target) val = pow * nice[i];
    }

    return {
      px: val / mPerPx,
      label: val >= 1000 ? (val / 1000) + ' km' : val + ' m'
    };
  };

  /* ================================================================
     命中检测
     ================================================================ */
  /**
   * 查找屏幕坐标附近的轨迹点。
   * @param {number} sx 屏幕 X
   * @param {number} sy 屏幕 Y
   * @param {number} [tol] 容差像素
   * @returns {Object|null}
   */
  MapEngine.prototype.hitTest = function (sx, sy, tol) {
    tol = tol || 9;
    var s = this._scale();
    var ox = this.width / 2 - this.cx * s;
    var oy = this.height / 2 - this.cy * s;
    var best = null, bestD = tol * tol;

    // 倒序遍历：新点在上层，优先命中
    for (var i = this.points.length - 1; i >= 0; i--) {
      var p = this.points[i];
      var dx = p._wx * s + ox - sx;
      if (dx > tol || dx < -tol) continue;
      var dy = p._wy * s + oy - sy;
      if (dy > tol || dy < -tol) continue;
      var d = dx * dx + dy * dy;
      if (d < bestD) { bestD = d; best = p; }
    }
    return best;
  };

  /**
   * 查找屏幕坐标附近的收藏标记（优先级高于轨迹点，星星更醒目）。
   * @param {number} sx 屏幕 X
   * @param {number} sy 屏幕 Y
   * @param {number} [tol] 容差像素
   * @returns {Object|null} 命中的收藏标记
   */
  MapEngine.prototype.hitTestMarker = function (sx, sy, tol) {
    tol = tol || 14;
    var s = this._scale();
    var ox = this.width / 2 - this.cx * s;
    var oy = this.height / 2 - this.cy * s;
    var best = null, bestD = tol * tol;

    for (var i = this.markers.length - 1; i >= 0; i--) {
      var m = this.markers[i];
      if (m._noCoord) continue;
      var dx = m._wx * s + ox - sx;
      if (dx > tol || dx < -tol) continue;
      var dy = m._wy * s + oy - sy;
      if (dy > tol || dy < -tol) continue;
      var d = dx * dx + dy * dy;
      if (d < bestD) { bestD = d; best = m; }
    }
    return best;
  };

  /* ================================================================
     交互
     ================================================================ */
  MapEngine.prototype._bind = function () {
    var self = this;
    var cv = this.canvas;

    cv.addEventListener('pointerdown', function (e) {
      cv.setPointerCapture(e.pointerId);
      self._pointers.set(e.pointerId, { x: e.offsetX, y: e.offsetY });

      if (self._pointers.size === 1) {
        self._dragging = true;
        self._moved = false;
        self._last = { x: e.offsetX, y: e.offsetY };
        cv.classList.add('dragging');
      } else if (self._pointers.size === 2) {
        self._pinchDist = self._twoFingerDist();
      }
    });

    cv.addEventListener('pointermove', function (e) {
      if (self._pointers.has(e.pointerId)) {
        self._pointers.set(e.pointerId, { x: e.offsetX, y: e.offsetY });
      }

      // 双指缩放
      if (self._pointers.size === 2) {
        var d = self._twoFingerDist();
        if (self._pinchDist > 0 && d > 0) {
          var mid = self._twoFingerMid();
          self.setZoom(self.zoom + Math.log(d / self._pinchDist) / Math.LN2, mid.x, mid.y);
        }
        self._pinchDist = d;
        return;
      }

      if (self._dragging && self._last) {
        var s = self._scale();
        var dx = e.offsetX - self._last.x;
        var dy = e.offsetY - self._last.y;
        if (Math.abs(dx) > 2 || Math.abs(dy) > 2) {
          self._moved = true;
          // 手动拖动即视为放弃跟随，否则下一个点会把视野拽回去
          if (self.followLatest) {
            self.followLatest = false;
            self._emit('followchange', false);
          }
        }
        self.cx -= dx / s;
        self.cy -= dy / s;
        self._last = { x: e.offsetX, y: e.offsetY };
        self._dirty = true;
        return;
      }

      // 悬停探测
      var hit = self.hitTest(e.offsetX, e.offsetY);
      if (hit !== self._hover) {
        self._hover = hit;
        self._dirty = true;
        self._emit('hover', hit ? { point: hit, x: e.offsetX, y: e.offsetY } : null);
      } else if (hit) {
        self._emit('hover', { point: hit, x: e.offsetX, y: e.offsetY });
      }
    });

    function endPointer(e) {
      var isClick = self._pointers.size === 1 && !self._moved &&
        e.type === 'pointerup' && e.button === 0;
      self._pointers.delete(e.pointerId);
      if (self._pointers.size < 2) self._pinchDist = 0;
      if (self._pointers.size === 0) {
        self._dragging = false;
        self._last = null;
        cv.classList.remove('dragging');
        if (isClick) {
          // 优先命中收藏标记（星星在上层、更醒目），其次才是轨迹点
          var marker = self.hitTestMarker(e.offsetX, e.offsetY);
          if (marker) {
            self._emit('markerclick', { marker: marker, x: e.offsetX, y: e.offsetY });
          } else {
            var hit = self.hitTest(e.offsetX, e.offsetY);
            if (hit) {
              self._emit('pointclick', { point: hit, x: e.offsetX, y: e.offsetY });
            }
          }
        }
        // 拖拽结束通知一次：面板上「当前中心」这类跟随视图的信息靠它刷新
        self._emit('move', self.getCenter());
      }
    }

    cv.addEventListener('pointerup', endPointer);
    cv.addEventListener('pointercancel', endPointer);
    cv.addEventListener('pointerleave', function () {
      if (self._hover) {
        self._hover = null;
        self._dirty = true;
        self._emit('hover', null);
      }
    });

    cv.addEventListener('wheel', function (e) {
      e.preventDefault();
      // 归一化不同设备的滚动量，触控板与鼠标手感一致
      var delta = e.deltaMode === 1 ? e.deltaY * 20 : e.deltaY;
      self.setZoom(self.zoom - Math.max(-3, Math.min(3, delta / 180)), e.offsetX, e.offsetY);
    }, { passive: false });

    cv.addEventListener('dblclick', function (e) {
      self.setZoom(Math.round(self.zoom) + 1, e.offsetX, e.offsetY);
    });

    global.addEventListener('resize', function () { self.resize(); });
  };

  MapEngine.prototype._twoFingerDist = function () {
    var a = [];
    this._pointers.forEach(function (v) { a.push(v); });
    if (a.length < 2) return 0;
    return Math.hypot(a[0].x - a[1].x, a[0].y - a[1].y);
  };

  MapEngine.prototype._twoFingerMid = function () {
    var a = [];
    this._pointers.forEach(function (v) { a.push(v); });
    return { x: (a[0].x + a[1].x) / 2, y: (a[0].y + a[1].y) / 2 };
  };

  /* ================================================================
     渲染循环
     ================================================================ */
  MapEngine.prototype._loop = function () {
    var self = this;
    function frame() {
      // 只在数据/视图变化时重绘；最新点不再做持续动画
      if (self._dirty) {
        self._dirty = false;
        self._render();
      }
      self._raf = global.requestAnimationFrame(frame);
    }
    this._raf = global.requestAnimationFrame(frame);
  };

  MapEngine.prototype._render = function () {
    var ctx = this.ctx;

    ctx.clearRect(0, 0, this.width, this.height);
    // 浅色底：无论有无瓦片，视觉基调保持 light 一致
    ctx.fillStyle = '#eef2f7';
    ctx.fillRect(0, 0, this.width, this.height);

    if (this.source.kind === 'grid') {
      this._drawGrid();
    } else {
      this._drawTiles();
      // 瓦片之上叠一层极淡网格，便于读取坐标
      if (this.showGridOverlay) this._drawGrid();
    }

    this._drawSectors();
    this._drawTrack();
    this._drawMarkers();
    this._emit('render');
  };

  /** 销毁引擎，释放动画帧。 */
  MapEngine.prototype.destroy = function () {
    if (this._raf) global.cancelAnimationFrame(this._raf);
    this._tiles.clear();
  };

  global.MapEngine = MapEngine;
})(window);
