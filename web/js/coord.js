/**
 * 坐标转换与 Web 墨卡托投影。
 *
 * 数据统一以 WGS84 存储，底图坐标系各不相同：
 *   - 高德/腾讯系瓦片 -> GCJ02
 *   - OSM 系瓦片      -> WGS84
 * 渲染前必须把点转到当前底图的坐标系，否则国内会有 300~600 米的系统性偏移。
 */
(function (global) {
  'use strict';

  var A = 6378245.0;
  var EE = 0.00669342162296594323;
  var PI = Math.PI;

  function transformLat(lon, lat) {
    var r = -100 + 2 * lon + 3 * lat + 0.2 * lat * lat +
      0.1 * lon * lat + 0.2 * Math.sqrt(Math.abs(lon));
    r += (20 * Math.sin(6 * PI * lon) + 20 * Math.sin(2 * PI * lon)) * 2 / 3;
    r += (20 * Math.sin(PI * lat) + 40 * Math.sin(PI * lat / 3)) * 2 / 3;
    r += (160 * Math.sin(PI * lat / 12) + 320 * Math.sin(PI * lat / 30)) * 2 / 3;
    return r;
  }

  function transformLon(lon, lat) {
    var r = 300 + lon + 2 * lat + 0.1 * lon * lon +
      0.1 * lon * lat + 0.1 * Math.sqrt(Math.abs(lon));
    r += (20 * Math.sin(6 * PI * lon) + 20 * Math.sin(2 * PI * lon)) * 2 / 3;
    r += (20 * Math.sin(PI * lon) + 40 * Math.sin(PI * lon / 3)) * 2 / 3;
    r += (150 * Math.sin(PI * lon / 12) + 300 * Math.sin(PI * lon / 30)) * 2 / 3;
    return r;
  }

  /**
   * 判断坐标是否在中国境外（境外不做 GCJ02 偏移）。
   * @param {number} lon 经度
   * @param {number} lat 纬度
   * @returns {boolean}
   */
  function outOfChina(lon, lat) {
    return !(lon > 73.66 && lon < 135.05 && lat > 3.86 && lat < 53.55);
  }

  /**
   * WGS84 -> GCJ02
   * @param {number} lon 经度
   * @param {number} lat 纬度
   * @returns {[number, number]}
   */
  function wgs84ToGcj02(lon, lat) {
    if (outOfChina(lon, lat)) return [lon, lat];
    var dLat = transformLat(lon - 105, lat - 35);
    var dLon = transformLon(lon - 105, lat - 35);
    var radLat = lat / 180 * PI;
    var magic = Math.sin(radLat);
    magic = 1 - EE * magic * magic;
    var sqrtMagic = Math.sqrt(magic);
    dLat = (dLat * 180) / ((A * (1 - EE)) / (magic * sqrtMagic) * PI);
    dLon = (dLon * 180) / (A / sqrtMagic * Math.cos(radLat) * PI);
    return [lon + dLon, lat + dLat];
  }

  /**
   * GCJ02 -> WGS84（三次不动点迭代，误差可忽略）
   * @param {number} lon 经度
   * @param {number} lat 纬度
   * @returns {[number, number]}
   */
  function gcj02ToWgs84(lon, lat) {
    if (outOfChina(lon, lat)) return [lon, lat];
    var wLon = lon, wLat = lat, t;
    for (var i = 0; i < 3; i++) {
      t = wgs84ToGcj02(wLon, wLat);
      wLon += lon - t[0];
      wLat += lat - t[1];
    }
    return [wLon, wLat];
  }

  /**
   * 按坐标系名称转换。
   * @param {number} lon 经度
   * @param {number} lat 纬度
   * @param {string} src 源坐标系 'wgs84' | 'gcj02'
   * @param {string} dst 目标坐标系
   * @returns {[number, number]}
   */
  function convert(lon, lat, src, dst) {
    if (src === dst) return [lon, lat];
    if (src === 'wgs84') return wgs84ToGcj02(lon, lat);
    return gcj02ToWgs84(lon, lat);
  }

  // ------------------------------------------------------------------
  // Web 墨卡托：世界坐标以 zoom0 的 256x256 像素为基准
  // ------------------------------------------------------------------
  var TILE = 256;
  var MAX_LAT = 85.0511287798;

  /**
   * 经纬度 -> zoom0 世界像素坐标。
   * @param {number} lon 经度
   * @param {number} lat 纬度
   * @returns {[number, number]}
   */
  function project(lon, lat) {
    var x = (lon + 180) / 360 * TILE;
    var la = Math.max(Math.min(lat, MAX_LAT), -MAX_LAT);
    var s = Math.sin(la * PI / 180);
    var y = (0.5 - Math.log((1 + s) / (1 - s)) / (4 * PI)) * TILE;
    return [x, y];
  }

  /**
   * zoom0 世界像素坐标 -> 经纬度。
   * @param {number} x 世界 X
   * @param {number} y 世界 Y
   * @returns {[number, number]}
   */
  function unproject(x, y) {
    var lon = x / TILE * 360 - 180;
    var n = PI - 2 * PI * y / TILE;
    var lat = 180 / PI * Math.atan(0.5 * (Math.exp(n) - Math.exp(-n)));
    return [lon, lat];
  }

  /**
   * 两点球面距离（米）。
   * @param {number} lon1 起点经度
   * @param {number} lat1 起点纬度
   * @param {number} lon2 终点经度
   * @param {number} lat2 终点纬度
   * @returns {number} 米
   */
  function distanceM(lon1, lat1, lon2, lat2) {
    var R = 6371008.8;
    var p1 = lat1 * PI / 180, p2 = lat2 * PI / 180;
    var dp = p2 - p1, dl = (lon2 - lon1) * PI / 180;
    var a = Math.sin(dp / 2) * Math.sin(dp / 2) +
      Math.cos(p1) * Math.cos(p2) * Math.sin(dl / 2) * Math.sin(dl / 2);
    return 2 * R * Math.asin(Math.sqrt(a));
  }

  /**
   * 从起点沿指定方位角前进指定距离，返回终点经纬度。
   *
   * 用球面大圆公式，画扇区外弧时每个弧点都按真实地理距离计算，
   * 不能直接按经纬度线性缩放，否则高纬度和远距离会明显变形。
   *
   * @param {number} lon 起点经度
   * @param {number} lat 起点纬度
   * @param {number} bearingDeg 方位角（正北 0°，顺时针）
   * @param {number} distanceM 距离（米）
   * @returns {[number, number]} 终点 [lon, lat]，经度归一到 -180~180
   */
  function destination(lon, lat, bearingDeg, distanceM) {
    var R = 6371008.8;
    var br = bearingDeg * PI / 180;
    var p1 = lat * PI / 180;
    var l1 = lon * PI / 180;
    var d = distanceM / R;

    var p2 = Math.asin(Math.sin(p1) * Math.cos(d) +
      Math.cos(p1) * Math.sin(d) * Math.cos(br));
    var l2 = l1 + Math.atan2(
      Math.sin(br) * Math.sin(d) * Math.cos(p1),
      Math.cos(d) - Math.sin(p1) * Math.sin(p2)
    );

    var outLon = l2 * 180 / PI;
    outLon = ((outLon + 540) % 360) - 180;
    return [outLon, p2 * 180 / PI];
  }

  global.Coord = {
    outOfChina: outOfChina,
    wgs84ToGcj02: wgs84ToGcj02,
    gcj02ToWgs84: gcj02ToWgs84,
    convert: convert,
    project: project,
    unproject: unproject,
    distanceM: distanceM,
    destination: destination,
    TILE: TILE,
    MAX_LAT: MAX_LAT
  };
})(window);
