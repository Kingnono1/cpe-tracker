/**
 * CPE 实时路测轨迹追踪 · 前端主控制器。
 *
 * 职责：把自研地图引擎（MapEngine）、坐标转换（Coord）、后端 WebSocket 实时推送
 * 以及 REST 控制接口串联起来，并驱动 index.html 中的全部控件。
 *
 * 设计要点：
 *   - 零外部依赖：除本地 /static 资源外不联网，断网也能完整运行（需求③）。
 *   - 后端在 /ws 上先推一次 status，前端无需额外拉状态即可起步。
 *   - 所有瓦片经由后端代理（/api/v1/tiles/...），前端只认本地路径，
 *     因此「本地/联网」切换对前端透明（需求④）。
 *   - 坐标统一以 WGS84 落库，渲染前由 MapEngine 按底图 CRS 自行转换，
 *     国内高德/腾讯底图不再出现几百米的系统性偏移。
 */

(function (global) {
  'use strict';

  var BASE = '/api/v1';
  var MAX_POINTS = 50000; // 内存中保留的最大轨迹点数，超出丢弃最旧（足够覆盖长路测）

  /** 信号色阶：沿用网优惯例，best→worst = 绿→紫，与 theme.css 的 --sig-* 一致。 */
  var PALETTE = ['#00a854', '#7cb342', '#e8a800', '#f4511e', '#8e24aa'];
  var PASS_COLOR = '#00a854';       // 通过：绿色
  var FAIL_COLOR = '#8e24aa';       // 不通过：紫色
  var UNKNOWN_COLOR = '#94a3b8';
  var ANOMALY_COLOR = '#dc2626';    // 异常值（如 RSRP>0、SINR>100）：红色

  /** 配置缺失时的兜底，保证极端情况下前端仍可独立运行。 */
  var FALLBACK_CFG = {
    runtime_mode: 'source',
    data_dir: '',
    default_mode: 'grid',
    online_available: false,
    sources: [{
      id: 'grid', name: '无底图 · 坐标网格', kind: 'grid', crs: 'wgs84',
      url_template: '', min_zoom: 1, max_zoom: 22, available: true, detail: ''
    }],
    store_crs: 'wgs84',
    rsrp_thresholds: [-80, -90, -100, -110],
    sinr_thresholds: [20, 10, 0, -5],
    weak_rsrp_alarm: -110,
    pass_rsrp_min: -90,
    pass_sinr_min: 20,
    map_default_center_lat: 31.8746,
    map_default_center_lon: 118.8183
  };

  var state = {
    cfg: FALLBACK_CFG,
    colorMode: 'status',
    thresholds: { rsrp: [-80, -90, -100, -110], sinr: [20, 10, 0, -5] },
    weakAlarm: -110,
    passRsrpMin: -90,
    passSinrMin: 20,
    storeCrs: 'wgs84',
    selectedSource: 'cpe',
    paused: false,
    lastPt: null,
    totalDist: 0,
    weakActive: false,
    sources: [],
    sessionId: '',
    sessionName: '',
    sessionActive: false,
    sessionPaused: false,
    sessionPoints: 0
  };

  var engine = null;
  var ws = null;
  var wsRetry = 0;
  var heartbeatTimer = null;
  var sectorUserTouched = false;
  var sectorLiveTimer = null;
  var logsAssetsLoading = false;
  var logsAssetsLoaded = false;

  /* ================================================================
     工具函数
     ================================================================ */
  function $(id) { return document.getElementById(id); }

  /** 给按钮设置「内联 SVG 图标 + 文字」，替代彩色 emoji（麒麟等系统缺 emoji 字体不显示）。 */
  function setButtonIcon(btn, iconId, text) {
    if (!btn) return;
    btn.innerHTML = '<svg class="ic"><use href="#' + iconId + '"></use></svg>' +
      (text ? '<span>' + text + '</span>' : '');
  }

  function requestJson(method, url, body) {
    var opts = { method: method, headers: {} };
    if (body !== undefined) {
      opts.headers['Content-Type'] = 'application/json';
      opts.body = JSON.stringify(body);
    }
    return fetch(url, opts).then(function (r) {
      // 后端用 detail 字段给出人话解释（如「密码长度不能超过 32」），别丢了
      return r.json().catch(function () { return null; }).then(function (d) {
        if (!r.ok) {
          throw new Error((d && d.detail) ? String(d.detail) : ('HTTP ' + r.status));
        }
        return d;
      });
    });
  }

  function postJson(url, body) {
    return requestJson('POST', url, body);
  }

  function getJson(url) {
    return fetch(url).then(function (r) { return r.json(); });
  }

  function srcLabel(s) {
    if (s === 'cpe') return 'CPE 设备';
    if (s === 'dual_cpe') return '双 CPE';
    if (s === 'mock') return '模拟数据';
    return '自动';
  }

  function fmtDist(m) {
    return m >= 1000 ? (m / 1000).toFixed(2) + ' km' : Math.round(m) + ' m';
  }

  /** 当前输入的参考点（WGS84），输入不完整时返回 null。 */
  function referencePoint() {
    var lon = parseFloat($('sectorLon').value);
    var lat = parseFloat($('sectorLat').value);
    if (!isFinite(lon) || lon < -180 || lon > 180 ||
        !isFinite(lat) || lat < -90 || lat > 90) return null;
    return { lon: lon, lat: lat };
  }

  /** 轨迹点到参考点的球面直线距离；先把轨迹点统一转成 WGS84。 */
  function distanceToReference(p) {
    var ref = referencePoint();
    if (!ref || p.lon == null || p.lat == null) return null;
    var ll = Coord.convert(p.lon, p.lat, p.crs || state.storeCrs, 'wgs84');
    return Coord.distanceM(ll[0], ll[1], ref.lon, ref.lat);
  }

  function pointInWgs84(p) {
    var ll = Coord.convert(p.lon, p.lat, p.crs || state.storeCrs, 'wgs84');
    return { lon: ll[0], lat: ll[1] };
  }

  function setActive(container, btn) {
    var bs = container.querySelectorAll('button');
    for (var i = 0; i < bs.length; i++) bs[i].classList.remove('active');
    btn.classList.add('active');
  }

  /** 把后端 TileSourceInfo 规整成 MapEngine 需要的描述（注意 min/max 命名差异）。 */
  function toEngineSource(s) {
    return {
      id: s.id, name: s.name, kind: s.kind, crs: s.crs,
      urlTemplate: s.url_template,
      minZoom: s.min_zoom, maxZoom: s.max_zoom
    };
  }

  /* ================================================================
     输入历史：本地保存常用 IP、账号、经纬度等，空格 / ↓ 唤起
     ================================================================ */
  var INPUT_HISTORY_KEY = 'cpe_input_history_v1';
  var inputHistory = {};
  var historyDropdown = null;
  var historyInput = null;
  var historyIndex = -1;

  function loadInputHistory() {
    try {
      var saved = JSON.parse(localStorage.getItem(INPUT_HISTORY_KEY) || '{}');
      if (saved && typeof saved === 'object') inputHistory = saved;
    } catch (e) { inputHistory = {}; }
  }

  function saveInputHistory() {
    try { localStorage.setItem(INPUT_HISTORY_KEY, JSON.stringify(inputHistory)); } catch (e) {}
  }

  function rememberInput(id) {
    var el = $(id);
    if (!el || !el.dataset.history) return;
    var value = String(el.value || '').trim();
    if (!value) return;
    var key = el.dataset.history;
    var values = Array.isArray(inputHistory[key]) ? inputHistory[key] : [];
    values = values.filter(function (v) { return v !== value; });
    values.unshift(value);
    inputHistory[key] = values.slice(0, 8);
    saveInputHistory();
  }

  function hideInputHistory() {
    if (historyDropdown) historyDropdown.hidden = true;
    historyInput = null;
    historyIndex = -1;
  }

  function ensureHistoryDropdown() {
    if (historyDropdown) return historyDropdown;
    historyDropdown = document.createElement('div');
    historyDropdown.className = 'history-dropdown';
    historyDropdown.hidden = true;
    document.body.appendChild(historyDropdown);
    return historyDropdown;
  }

  function positionHistoryDropdown(input) {
    var dd = ensureHistoryDropdown();
    var r = input.getBoundingClientRect();
    dd.style.width = Math.max(180, r.width) + 'px';
    dd.hidden = false;
    var left = Math.min(r.left, window.innerWidth - dd.offsetWidth - 8);
    var top = r.bottom + 4;
    if (top + dd.offsetHeight > window.innerHeight - 8) {
      top = Math.max(8, r.top - dd.offsetHeight - 4);
    }
    dd.style.left = Math.max(8, left) + 'px';
    dd.style.top = top + 'px';
  }

  function chooseHistoryValue(input, value) {
    input.value = value;
    input.dispatchEvent(new Event('input', { bubbles: true }));
    hideInputHistory();
    input.focus();
  }

  function showInputHistory(input) {
    var values = inputHistory[input.dataset.history] || [];
    if (!values.length) {
      toast('这个输入框还没有历史记录；成功使用后会自动登记');
      return;
    }
    var dd = ensureHistoryDropdown();
    dd.innerHTML = '';
    historyInput = input;
    historyIndex = 0;
    values.forEach(function (value, index) {
      var b = document.createElement('button');
      b.type = 'button';
      b.className = 'history-item' + (index === 0 ? ' active' : '');
      b.textContent = value;
      b.title = value;
      b.addEventListener('mousedown', function (e) { e.preventDefault(); });
      b.addEventListener('click', function () { chooseHistoryValue(input, value); });
      dd.appendChild(b);
    });
    positionHistoryDropdown(input);
  }

  function moveHistorySelection(delta) {
    if (!historyDropdown || historyDropdown.hidden) return;
    var items = historyDropdown.querySelectorAll('.history-item');
    if (!items.length) return;
    historyIndex = (historyIndex + delta + items.length) % items.length;
    for (var i = 0; i < items.length; i++) {
      items[i].classList.toggle('active', i === historyIndex);
    }
    items[historyIndex].scrollIntoView({ block: 'nearest' });
  }

  function bindInputHistory() {
    loadInputHistory();
    var inputs = document.querySelectorAll('[data-history]');
    for (var i = 0; i < inputs.length; i++) {
      inputs[i].addEventListener('keydown', function (e) {
        var open = historyDropdown && !historyDropdown.hidden && historyInput === this;
        if (open && (e.key === 'ArrowDown' || e.key === 'ArrowUp')) {
          e.preventDefault();
          moveHistorySelection(e.key === 'ArrowDown' ? 1 : -1);
        } else if (open && e.key === 'Enter') {
          e.preventDefault();
          var active = historyDropdown.querySelector('.history-item.active');
          if (active) chooseHistoryValue(this, active.textContent);
        } else if (e.key === 'Escape') {
          hideInputHistory();
        } else if (!open && (e.key === ' ' || e.key === 'ArrowDown')) {
          e.preventDefault();
          showInputHistory(this);
        }
      });
      // 聚焦时有历史就自动展开，让「记忆」一目了然，不依赖用户记得按空格/↓
      inputs[i].addEventListener('focus', function () {
        var values = inputHistory[this.dataset.history] || [];
        if (values.length) showInputHistory(this);
      });
      inputs[i].addEventListener('blur', function () {
        setTimeout(function () {
          if (document.activeElement !== historyInput) hideInputHistory();
        }, 120);
      });
    }
    window.addEventListener('resize', hideInputHistory);
  }

  /* ================================================================
     着色：按指标与门限分档取色
     ================================================================ */
  function bucketIndex(val, th) {
    if (val == null) return -1;
    for (var i = 0; i < th.length; i++) {
      if (val >= th[i]) return i; // 门限严格降序，命中第一个即最佳档
    }
    return th.length; // 全部低于最差门限 -> 最差档
  }

  /** 判断信号值是否超出物理合理范围（异常值）。RSRP 不会 > 0，SINR 不会 > 100。 */
  function isAnomaly(val, mode) {
    if (val == null) return false;
    if (mode === 'rsrp') return val > 0;
    if (mode === 'sinr') return val > 100;
    return false;
  }

  function colorOf(p, mode) {
    if (p.valid === false) return UNKNOWN_COLOR;
    if (mode === 'pci') return p.pci == null ? UNKNOWN_COLOR : PASS_COLOR;
    if (mode === 'status') {
      if (p.rsrp == null && p.sinr == null) return UNKNOWN_COLOR;
      // 异常值优先判灰
      if (isAnomaly(p.rsrp, 'rsrp') || isAnomaly(p.sinr, 'sinr')) return ANOMALY_COLOR;
      if ((p.rsrp != null && p.rsrp < state.passRsrpMin) ||
          (p.sinr != null && p.sinr < state.passSinrMin)) {
        return FAIL_COLOR;
      }
      return PASS_COLOR;
    }
    var val = (mode === 'rsrp') ? p.rsrp : p.sinr;
    if (val == null) return UNKNOWN_COLOR;
    if (isAnomaly(val, mode)) return ANOMALY_COLOR;
    var idx = bucketIndex(val, state.thresholds[mode]);
    if (idx < 0) return UNKNOWN_COLOR; // 无信号值 -> 灰色
    return PALETTE[idx];
  }

  /** 线段颜色取两端点中较差的一个，避免坏点被前一个点“覆盖”成绿色。 */
  function segmentColorOf(a, b, mode) {
    if (mode === 'pci') {
      return (a.pci == null || b.pci == null || a.valid === false || b.valid === false)
        ? UNKNOWN_COLOR : PASS_COLOR;
    }
    if (mode === 'status') {
      var ca = colorOf(a, mode), cb = colorOf(b, mode);
      if (ca === ANOMALY_COLOR || cb === ANOMALY_COLOR) return ANOMALY_COLOR;
      if (ca === FAIL_COLOR || cb === FAIL_COLOR) return FAIL_COLOR;
      if (ca === UNKNOWN_COLOR && cb === UNKNOWN_COLOR) return UNKNOWN_COLOR;
      if (ca === UNKNOWN_COLOR) return cb;
      if (cb === UNKNOWN_COLOR) return ca;
      return PASS_COLOR;
    }
    var va = (mode === 'rsrp') ? a.rsrp : a.sinr;
    var vb = (mode === 'rsrp') ? b.rsrp : b.sinr;
    if (isAnomaly(va, mode) || isAnomaly(vb, mode)) return ANOMALY_COLOR;
    var ia = bucketIndex(va, state.thresholds[mode]);
    var ib = bucketIndex(vb, state.thresholds[mode]);
    if (ia < 0 && ib < 0) return UNKNOWN_COLOR;
    if (ia < 0) return PALETTE[ib];
    if (ib < 0) return PALETTE[ia];
    return PALETTE[Math.max(ia, ib)];
  }

  function buildLegend(mode) {
    if (mode === 'pci') {
      $('legendBody').innerHTML =
        '<div class="legend-row"><span class="swatch" style="background:' + PASS_COLOR +
        '"></span><span>已接入小区</span><span class="val">PCI 有数值</span></div>' +
        '<div class="legend-row"><span class="swatch" style="background:' + UNKNOWN_COLOR +
        '"></span><span>未接入 / 无 PCI</span></div>';
      $('legendTitle').textContent = '图例 · PCI 接入状态';
      return;
    }
    if (mode === 'status') {
      var rows = [
        [PASS_COLOR, '通过', '≥ ' + state.passRsrpMin + ' dBm · ≥ ' + state.passSinrMin + ' dB', ''],
        [FAIL_COLOR, '不通过', '< ' + state.passRsrpMin + ' dBm 或 < ' + state.passSinrMin + ' dB', ' dash'],
        [ANOMALY_COLOR, '异常值', 'RSRP > 0 或 SINR > 100', ''],
        [UNKNOWN_COLOR, '无数据', '', '']
      ];
      var html = '';
      for (var j = 0; j < rows.length; j++) {
        html += '<div class="legend-row"><span class="swatch' + rows[j][3] +
          '" style="background:' + rows[j][0] + ';color:' + rows[j][0] +
          '"></span><span>' + rows[j][1] + '</span>' +
          (rows[j][2] ? '<span class="val">' + rows[j][2] + '</span>' : '') +
          '</div>';
      }
      $('legendBody').innerHTML = html;
      $('legendTitle').textContent = '图例 · 通过 / 不通过';
      return;
    }
    var th = state.thresholds[mode];
    var unit = (mode === 'rsrp') ? ' dBm' : ' dB';
    var labels = [
      '≥ ' + th[0] + unit,
      th[1] + ' ~ ' + th[0] + unit,
      th[2] + ' ~ ' + th[1] + unit,
      th[3] + ' ~ ' + th[2] + unit,
      '< ' + th[3] + unit
    ];
    var html = '<div class="legend-grid">';
    for (var i = 0; i < PALETTE.length; i++) {
      html += '<div class="legend-row"><span class="swatch" style="background:' +
        PALETTE[i] + '"></span><span>' + labels[i] + '</span></div>';
    }
    html += '<div class="legend-row"><span class="swatch" style="background:' +
      ANOMALY_COLOR + '"></span><span>异常值（' +
      (mode === 'rsrp' ? '> 0' : '> 100') + unit + '）</span></div>';
    html += '</div>';
    $('legendBody').innerHTML = html;
    $('legendTitle').textContent = '图例 · ' + (mode === 'rsrp' ? 'RSRP' : 'SINR');
  }

  /* ================================================================
     状态栏 / 徽标 / 告警
     ================================================================ */
  function updateStatusBar(p) {
    $('stCount').textContent = engine.points.length;
    $('stDist').textContent = fmtDist(state.totalDist);
    $('stRsrp').textContent = (p.rsrp == null) ? '—' : p.rsrp + ' dBm';
    $('stSinr').textContent = (p.sinr == null) ? '—' : p.sinr + ' dB';
    $('stPci').textContent = (p.pci == null) ? '—' : p.pci;
    $('stTime').textContent = p.t || '—';

    var r = $('stRsrp'), s = $('stSinr');
    // 与轨迹着色用同一套门限，避免状态栏显示“好”而地图上却是红色
    r.className = 'v ' + ((p.rsrp != null) ? (p.rsrp >= state.passRsrpMin ? 'good' : (p.rsrp < state.weakAlarm ? 'bad' : '')) : '');
    s.className = 'v ' + ((p.sinr != null) ? (p.sinr >= state.passSinrMin ? 'good' : (p.sinr < -5 ? 'bad' : '')) : '');

    // 整体质量：符号 + 文字 + 颜色三重编码，不单纯依赖红绿
    var q = $('stQuality');
    if (q) {
      if (isAnomaly(p.rsrp, 'rsrp') || isAnomaly(p.sinr, 'sinr')) {
        q.textContent = '! 异常';
        q.className = 'v anomaly';
      } else if (p.rsrp == null && p.sinr == null) {
        q.textContent = '—';
        q.className = 'v';
      } else if ((p.rsrp != null && p.rsrp < state.passRsrpMin) ||
                 (p.sinr != null && p.sinr < state.passSinrMin)) {
        q.textContent = '✕ 不通过';
        q.className = 'v bad';
      } else {
        q.textContent = '✓ 通过';
        q.className = 'v good';
      }
    }
  }

  function updateEmpty() {
    var el = $('emptyHint');
    var pts = engine.points || [];
    // 区分「完全没数据」与「有数据但全无坐标」两种空态：后者在双 CPE / 无 GPS
    // 场景下很常见——状态栏点数在涨，但地图上一个点都画不出来，若只显示
    // 「等待采集数据」会让用户误以为程序坏了。
    var hasCoordPoint = false;
    for (var i = 0; i < pts.length; i++) {
      if (pts[i].lon != null && pts[i].lat != null) { hasCoordPoint = true; break; }
    }
    if (pts.length && !hasCoordPoint) {
      el.style.display = 'flex';
      el.querySelector('.txt').textContent =
        '已采集 ' + pts.length + ' 个信号点，但 GPS 尚未定位，地图无法绘制轨迹；' +
        '请确认天线已接好并处于露天环境（双 CPE 还需确认从 CPE 已连接并提供坐标）';
      return;
    }
    var empty = !pts.length;
    el.style.display = empty ? 'flex' : 'none';
    if (empty) {
      el.querySelector('.txt').textContent = state.sessionActive
        ? '等待采集数据…'
        : '点「开始路测」开始记录';
    }
  }

  function setBadge(el, cls, txt) {
    el.className = 'badge ' + cls;
    el.querySelector('.txt').textContent = txt;
  }

  function setNetBadge(online) {
    setBadge($('badgeNet'), online ? 'ok' : 'warn',
      online ? '网络 · 在线' : '网络 · 离线');
  }

  function setModeBadge(mode, dataDir) {
    var labels = {
      dev: '开发模式',
      source: '源码桌面',
      portable: '便携版',
      packaged: '发布版'
    };
    var label = labels[mode] || '模式';
    setBadge($('badgeMode'), mode === 'dev' ? 'warn' : 'ok', label);
    $('badgeMode').title = '运行模式：' + label + (dataDir ? '\n数据目录：' + dataDir : '');
  }

  function showAlert(level, msg, blink) {
    var bar = $('alertBar');
    bar.className = 'alert show ' + (level || 'info') + (blink ? ' blink' : '');
    $('alertText').textContent = msg;
  }

  function hideAlert() {
    $('alertBar').className = 'alert';
  }

  function toast(msg, kind) {
    var el = document.createElement('div');
    el.className = 'toast ' + (kind || '');
    el.textContent = msg;
    $('toasts').appendChild(el);
    setTimeout(function () { el.remove(); }, 2600);
  }

  function checkWeak(p) {
    if (p.rsrp == null) return;
    if (p.rsrp < state.weakAlarm) {
      showAlert('warning', '⚠ 弱覆盖区域：RSRP ' + p.rsrp + ' dBm @ ' + (p.t || ''), true);
      state.weakActive = true;
    } else if (state.weakActive) {
      hideAlert();
      state.weakActive = false;
    }
  }

  /* ================================================================
     最新采样滚动栏：只保留最近 5 条，字段与导出的 CSV 一致
     ================================================================ */
  var TICKER_MAX = 5;

  function fmtTickTime(t) {
    if (!t) return '—';
    var s = String(t);
    var i = s.indexOf('T');
    return i >= 0 ? s.slice(i + 1, i + 9) : s;
  }

  function fmtTickNum(v) {
    return (v == null) ? '—' : String(v);
  }

  function tickerCell(cls, text) {
    var el = document.createElement('span');
    el.className = cls;
    el.textContent = text;
    return el;
  }

  function buildTickerRow(p) {
    var unknown = (p.rsrp == null && p.sinr == null) || p.valid === false;
    var rsrpBad = p.rsrp != null && p.rsrp < state.passRsrpMin;
    var sinrBad = p.sinr != null && p.sinr < state.passSinrMin;
    var bad = !unknown && (rsrpBad || sinrBad);

    var row = document.createElement('div');
    row.className = 'tk-row ' + (unknown ? 'unknown' : (bad ? 'fail' : 'pass'));
    if (p.t) row.title = p.t;

    row.appendChild(tickerCell('tk-q', unknown ? '·' : (bad ? '✕' : '✓')));
    row.appendChild(tickerCell('tk-t', fmtTickTime(p.t)));
    row.appendChild(tickerCell(
      'tk-rsrp' + (rsrpBad ? ' bad' : (p.rsrp != null ? ' good' : '')), fmtTickNum(p.rsrp)));
    row.appendChild(tickerCell(
      'tk-sinr' + (sinrBad ? ' bad' : (p.sinr != null ? ' good' : '')), fmtTickNum(p.sinr)));
    row.appendChild(tickerCell('tk-rsrq', fmtTickNum(p.rsrq)));
    row.appendChild(tickerCell('tk-pci', fmtTickNum(p.pci)));
    row.appendChild(tickerCell('tk-lon', fmtTickCoord(p.lon)));
    row.appendChild(tickerCell('tk-lat', fmtTickCoord(p.lat)));
    return row;
  }

  function fmtTickCoord(v) {
    if (v == null) return '—';
    return (typeof v === 'number' && isFinite(v)) ? v.toFixed(6) : String(v);
  }

  function clearTicker() {
    var body = $('tickerBody');
    if (!body) return;
    while (body.children.length > 1) body.removeChild(body.lastElementChild);
    $('tickerHint').textContent = '等待数据';
  }

  function pushTicker(p) {
    var body = $('tickerBody');
    if (!body) return;
    // 新点插在表头之后，最旧的从底部溢出
    body.insertBefore(buildTickerRow(p), body.children[1] || null);
    while (body.children.length > TICKER_MAX + 1) body.removeChild(body.lastElementChild);
    $('tickerHint').textContent = '更新于 ' + fmtTickTime(p.t);
  }

  function resetTicker(points) {
    clearTicker();
    var start = Math.max(0, points.length - TICKER_MAX);
    for (var i = start; i < points.length; i++) pushTicker(points[i]);
  }

  /* ================================================================
     数据接入
     ================================================================ */
  function onPoint(p) {
    engine.addPoint(p, MAX_POINTS);
    if (state.sessionActive) {
      state.sessionPoints = (state.sessionPoints || 0) + 1;
      renderSessionHint();
    }
    var valid = p.valid !== false;
    var hasCoord = p.lon != null && p.lat != null;
    if (valid && hasCoord) {
      if (!p.gap && state.lastPt && state.lastPt.lon != null && state.lastPt.lat != null) {
        state.totalDist += Coord.distanceM(
          state.lastPt.lon, state.lastPt.lat, p.lon, p.lat);
      }
      // gap 点作为新一段的起点，但不把跨越断点的距离算进里程
      state.lastPt = p;
    }
    updateStatusBar(p);
    pushTicker(p);
    if (valid) checkWeak(p);
    updateEmpty();
  }

  function backfillHistory() {
    // 开机待机：没有会话就不回填上一次的轨迹，避免看起来像正在采集
    if (!state.sessionId) {
      engine.clear();
      clearTicker();
      state.lastPt = null;
      state.totalDist = 0;
      updateStatusBar({ rsrp: null, sinr: null, pci: null, t: null });
      updateEmpty();
      return;
    }
    var url = BASE + '/data/history?limit=' + MAX_POINTS;
    if (state.sessionId) {
      url += '&session_id=' + encodeURIComponent(state.sessionId);
    }
    getJson(url)
      .then(function (d) {
        if (d && d.points && d.points.length) {
          engine.setPoints(d.points);
          engine.fitPoints();
          state.lastPt = null;
          for (var k = d.points.length - 1; k >= 0; k--) {
            if (d.points[k].valid !== false) { state.lastPt = d.points[k]; break; }
          }
          // 里程从 0 重建（导入/回放场景下按现状估算即可）
          state.totalDist = 0;
          for (var i = 1; i < d.points.length; i++) {
            var a = d.points[i - 1], b = d.points[i];
            if (a.valid === false || b.valid === false || a.gap || b.gap) continue;
            state.totalDist += Coord.distanceM(a.lon, a.lat, b.lon, b.lat);
          }
          var last = d.points[d.points.length - 1];
          updateStatusBar(last);
          resetTicker(d.points);
          updateEmpty();
        }
      })
      .catch(function () { /* 离线或库空都不影响实时流 */ });
  }

  /* ================================================================
     WebSocket
     ================================================================ */
  function connect() {
    var proto = (location.protocol === 'https:') ? 'wss' : 'ws';
    setBadge($('badgeWs'), '', '连接中');
    ws = new WebSocket(proto + '://' + location.host + '/ws');

    ws.onopen = function () {
      wsRetry = 0;
      setBadge($('badgeWs'), 'ok', '已连接');
      // 服务端在 /ws 握手后立刻推一次 status；这里仅做保活心跳
      if (heartbeatTimer) clearInterval(heartbeatTimer);
      heartbeatTimer = setInterval(function () {
        if (ws && ws.readyState === WebSocket.OPEN) {
          try { ws.send('ping'); } catch (e) { /* 忽略 */ }
        }
      }, 25000);
    };

    ws.onmessage = function (ev) {
      var msg;
      try { msg = JSON.parse(ev.data); } catch (e) { return; }
      if (msg.type === 'point') onPoint(msg.data);
      else if (msg.type === 'status') onStatus(msg.data);
      else if (msg.type === 'system') onSystem(msg);
      else if (msg.type === 'syslog' || msg.type === 'syslog_status' ||
               msg.type === 'syslog_backfill') {
        try {
          window.dispatchEvent(new CustomEvent('cpe:syslog', { detail: msg }));
        } catch (e) { /* 日志工作区未打开时忽略 */ }
      }
    };

    ws.onclose = function () {
      setBadge($('badgeWs'), 'err', '已断开');
      if (heartbeatTimer) { clearInterval(heartbeatTimer); heartbeatTimer = null; }
      // 指数退避重连，封顶 15s
      var delay = Math.min(15000, 1000 * Math.pow(2, wsRetry));
      wsRetry++;
      setTimeout(connect, delay);
    };

    ws.onerror = function () { /* 由 onclose 统一处理重连 */ };
  }

  function onStatus(st) {
    state.lastStatus = st;
    state.paused = st.paused;
    updatePauseBtn();
    applySessionStatus(st);

    var ok = st.source_healthy;
    var idle = !st.session_active;
    // 已连上设备、但 GPS 还没定位（拿不到坐标）→ 单看「已连接」会误判成在采数据。
    // 双 CPE 下 gps_no_fix_streak 反映的是主 CPE 的定位状态，同样要纳入判断，
    // 否则双 CPE 主 CPE 无 GPS 时这里永远判 false，前端不给出任何「等待定位」提示。
    var noFix = ok && (st.source === 'cpe' || st.source === 'dual_cpe') &&
      st.gps_no_fix_streak > 0;
    if (idle) {
      setBadge($('badgeSource'), '', '数据源 · ' + srcLabel(st.source) + ' · 待机');
    } else {
      setBadge($('badgeSource'), ok ? (noFix ? 'warn' : 'ok') : 'err',
        '数据源 · ' + srcLabel(st.source)
        + (ok ? (noFix ? ' · 等待 GPS 定位' : '') : ' · 异常'));
    }

    if (noFix && !idle) {
      setCpeHint(
        '设备在线，等待 GPS 定位（已 ' + st.gps_no_fix_streak +
        ' 次）；请检查 GPS 天线是否接好、是否在露天环境', 'warn');
    }

    // 双 CPE：从 CPE 提供 GPS 时，把它的状态单独亮出来，否则「地图没点」
    // 用户完全不知道是从 CPE 没连上、还是没读到坐标。
    updateDualStatus(st.dual);

    // 采集间隔同步（用户未手动改动时才覆盖，避免抢占输入）
    if (document.activeElement !== $('selInterval') &&
        parseFloat($('selInterval').value) !== st.interval_sec) {
      $('selInterval').value = String(st.interval_sec);
    }
  }

  function onSystem(msg) {
    var level = msg.level || 'info';
    if (level === 'error') {
      showAlert('error', '⛔ ' + msg.msg, false);
      toast(msg.msg, 'err');
    } else if (level === 'warning') {
      toast(msg.msg, '');
    } else {
      toast(msg.msg, 'ok');
    }
  }

  /* ================================================================
     地图底图源
     ================================================================ */
  function pickDefaultSource(cfg) {
    var srcs = cfg.sources;
    function first(pred) {
      for (var i = 0; i < srcs.length; i++) if (pred(srcs[i])) return srcs[i];
      return null;
    }
    var mode = cfg.default_mode;
    if (mode === 'grid') return first(function (s) { return s.kind === 'grid'; });
    if (mode === 'online') {
      return first(function (s) { return s.kind === 'online' && s.available; }) ||
             first(function (s) { return s.kind === 'offline'; }) ||
             first(function (s) { return s.kind === 'grid'; });
    }
    // offline：优先本地瓦片，缺则网格
    // 多个本地源时选「级别跨度最大」的（矢量通常 z7-18，卫星只有几级），
    // 否则按目录名排序会先命中卫星图，缩放到没有卫星瓦片的级别就一片空白。
    var locals = srcs.filter(function (s) { return s.kind === 'offline'; });
    if (locals.length) {
      locals.sort(function (a, b) {
        var da = (a.max_zoom || 0) - (a.min_zoom || 0);
        var db = (b.max_zoom || 0) - (b.min_zoom || 0);
        if (db !== da) return db - da;
        return (b.max_zoom || 0) - (a.max_zoom || 0);
      });
      return locals[0];
    }
    return first(function (s) { return s.kind === 'grid'; });
  }

  function applyMapSource(s) {
    engine.setSource(toEngineSource(s));
    var hint = s.detail || '';
    if (s.kind === 'online' && !s.available) hint = '当前无外网，底图可能加载失败';
    $('mapSourceHint').textContent = (s.name || '') + (hint ? '：' + hint : '');
    $('selMapSource').value = s.id;
  }

  function refreshSourceOptions(sources, keepId) {
    var sel = $('selMapSource');
    sel.innerHTML = '';
    for (var i = 0; i < sources.length; i++) {
      var s = sources[i];
      var opt = document.createElement('option');
      opt.value = s.id;
      var tag = (s.kind !== 'grid' && !s.available) ? '（暂不可用）' : '';
      opt.textContent = s.name + tag;
      sel.appendChild(opt);
    }
    if (keepId) sel.value = keepId;
  }

  /* ================================================================
     离线地图：把当前中心这一片下载到本地
     ================================================================ */
  var dlTimer = null;        // 进度轮询定时器
  var dlRefreshTimer = null; // 视图变化后重新估算的防抖定时器

  /** 收集下载参数：当前地图中心 + 半径 + 级别。 */
  function dlOpts() {
    var c = engine.getCenter();                // [lon, lat]
    var zr = $('selDlZoom').value.split('-');
    return {
      lat: +c[1].toFixed(6),
      lon: +c[0].toFixed(6),
      radius_km: parseFloat($('selDlRadius').value),
      zoom_min: parseInt(zr[0], 10),
      zoom_max: parseInt(zr[1], 10),
      source: 'amap_vector'
    };
  }

  function fmtMB(b) {
    return b >= 1048576 ? (b / 1048576).toFixed(1) + ' MB'
      : Math.max(1, Math.round(b / 1024)) + ' KB';
  }

  function fmtDur(sec) {
    if (!sec) return '—';
    return sec < 60 ? Math.round(sec) + ' 秒' : Math.round(sec / 60) + ' 分钟';
  }

  function setDlHint(text, cls) {
    var el = $('tileDlHint');
    el.textContent = text;
    el.className = 'hint' + (cls ? ' ' + cls : '');
  }

  function refreshDlCenter() {
    if (!engine) return;
    var c = engine.getCenter();
    $('tileDlCenter').textContent = '中心 ' + c[1].toFixed(4) + ', ' + c[0].toFixed(4);
  }

  /** 只估算不下载：让用户下手前知道要多少张、多大、多久。 */
  function refreshDlPlan() {
    if (!engine) return;
    postJson(BASE + '/map/download/plan', dlOpts()).then(function (p) {
      if (p.too_big) {
        setDlHint('范围太大：' + p.total + ' 张，把半径调小或级别降一档', 'err');
        return;
      }
      setDlHint('约 ' + p.total + ' 张 / ' + fmtMB(p.est_bytes) + '，预计 ' + fmtDur(p.est_sec));
    }).catch(function (e) {
      setDlHint(e.message || '估算失败', 'err');
    });
  }

  /** 拖地图/缩放后重新估算，抖一下再算，免得每一帧都发请求。 */
  function scheduleDlRefresh() {
    refreshDlCenter();
    if (dlRefreshTimer) clearTimeout(dlRefreshTimer);
    dlRefreshTimer = setTimeout(refreshDlPlan, 350);
  }

  function renderDlStatus(st) {
    var running = st.state === 'running';
    $('btnTileDl').disabled = running;
    $('btnTileDlStop').disabled = !running;

    var wrap = $('tileDlProgWrap'), bar = $('tileDlProg');
    if (st.total > 0 && st.state !== 'idle') {
      wrap.hidden = false;
      bar.style.width = Math.min(100, st.done / st.total * 100).toFixed(1) + '%';
      bar.className = 'progress-bar' + (st.state === 'done' ? ' done'
        : (st.state === 'error' ? ' err' : ''));
    }

    if (running) {
      var pct = st.total ? Math.round(st.done / st.total * 100) : 0;
      setDlHint('下载中 ' + st.done + '/' + st.total + '（' + pct + '%）· ' +
        Math.round(st.rate || 0) + ' 张/秒 · 剩余 ' + fmtDur(st.eta_sec));
    } else if (st.state === 'done') {
      setDlHint(st.message, 'ok');
    } else if (st.state === 'cancelled') {
      setDlHint(st.message || '已取消', 'warn');
    } else if (st.state === 'error') {
      setDlHint(st.message, 'err');
    }
  }

  function startDlPoll() {
    if (dlTimer) return;
    dlTimer = setInterval(function () {
      getJson(BASE + '/map/download/status').then(function (st) {
        renderDlStatus(st);
        if (st.state !== 'running') {
          clearInterval(dlTimer);
          dlTimer = null;
          // 新下的瓦片要立刻显示：清掉「这格没有」的缓存，再换一版底图源信息
          engine.reloadTiles();
          getJson(BASE + '/map/config').then(function (cfg) {
            if (cfg && cfg.sources) refreshSourceOptions(cfg.sources, $('selMapSource').value);
          }).catch(function () {});
        }
      }).catch(function () {});
    }, 1000);
  }

  function startTileDl() {
    $('btnTileDl').disabled = true;
    setDlHint('正在提交…');
    postJson(BASE + '/map/download/start', dlOpts()).then(function (st) {
      renderDlStatus(st);
      startDlPoll();
    }).catch(function (e) {
      $('btnTileDl').disabled = false;
      setDlHint(e.message || '启动失败', 'err');
      toast('下载启动失败', 'err');
    });
  }

  function stopTileDl() {
    postJson(BASE + '/map/download/cancel', {}).then(function (st) {
      setDlHint('正在停止…', 'warn');
      renderDlStatus(st);
    }).catch(function () { toast('取消失败', 'err'); });
  }

  /* ================================================================
     控件绑定
     ================================================================ */
  function updatePauseBtn() {
    var btn = $('btnPause');
    // 没有进行中的路测时不存在「暂停」这回事，按钮隐藏，避免和「开始路测」看起来重复
    btn.hidden = !state.sessionActive;
    if (state.paused) {
      setButtonIcon(btn, 'i-play', '继续记录');
    } else {
      setButtonIcon(btn, 'i-pause', '暂停记录');
    }
  }

  function updateFollowBtn(on) {
    setButtonIcon($('btnFollow'), 'i-locate', on ? '跟随中' : '跟随');
    var locate = $('btnLocate');
    if (locate) locate.classList.toggle('active', !!on);
  }

  /** 回到最新一个有效采样点，并开启跟随。 */
  function locateMe() {
    var pts = engine.points;
    var last = null;
    for (var i = pts.length - 1; i >= 0; i--) {
      if (pts[i].lon != null && pts[i].lat != null && pts[i].valid !== false) {
        last = pts[i];
        break;
      }
    }
    if (!last) {
      toast('暂无定位数据，请先开始路测', 'err');
      return;
    }
    engine.setCenter(last.lon, last.lat);
    if (engine.zoom < 16) engine.setZoom(16);
    engine.followLatest = true;
    updateFollowBtn(true);
    engine.invalidate();
  }

  function applySessionInfo(s) {
    if (!s) return;
    state.sessionId = s.id || '';
    state.sessionName = s.name || '';
    state.sessionActive = !!s.active;
    state.sessionPaused = !!s.paused;
    state.sessionPoints = s.points || 0;

    $('btnStartSession').disabled = state.sessionActive;
    $('btnStopSession').disabled = !state.sessionActive;
    renderSessionHint();
    updatePauseBtn();
    updateEmpty();
  }

  function renderSessionHint() {
    var status = state.sessionActive
      ? (state.sessionPaused ? '已暂停' : '进行中')
      : '已结束';
    $('sessionHint').textContent = state.sessionId
      ? status + ' · ' + (state.sessionName || state.sessionId) + ' · ' + state.sessionPoints + ' 点'
      : '未开始 · 点「开始路测」后开始记录';
  }

  function applySessionStatus(st) {
    if (!st || !st.session_id) return;
    applySessionInfo({
      id: st.session_id,
      name: st.session_name,
      active: (st.session_active != null) ? st.session_active : !st.paused,
      paused: st.paused,
      points: st.session_points
    });
  }

  function loadSession() {
    return getJson(BASE + '/session/current')
      .then(applySessionInfo)
      .catch(function () { /* 后端未就绪时忽略 */ });
  }

  function startSession() {
    postJson(BASE + '/session/start', { name: '' })
      .then(function (s) {
        engine.clear();
        clearTicker();
        state.lastPt = null;
        state.totalDist = 0;
        state.weakActive = false;
        hideAlert();
        updateStatusBar({ rsrp: null, sinr: null, pci: null, t: null });
        updateEmpty();
        applySessionInfo(s);
        state.paused = false;
        updatePauseBtn();
        engine.followLatest = true;
        updateFollowBtn(true);
        toast('已开始新的路测', 'ok');
      })
      .catch(function (e) { toast(e.message || '开始路测失败', 'err'); });
  }

  function stopSession() {
    postJson(BASE + '/session/stop', {})
      .then(function (s) {
        applySessionInfo(s);
        state.paused = true;
        updatePauseBtn();
        toast('路测已结束，可导出本次 CSV', 'ok');
      })
      .catch(function (e) { toast(e.message || '结束路测失败', 'err'); });
  }

  /* ================================================================
     KML 导出：复用地图上的分段着色，可直接导入奥维 / Google Earth
     ================================================================ */
  function kmlColor(hex) {
    var h = String(hex || '').replace('#', '');
    if (h.length !== 6) return 'ff000000';
    // KML 颜色是 aabbggrr，与 CSS 的 rrggbb 顺序相反
    return 'ff' + h.slice(4, 6) + h.slice(2, 4) + h.slice(0, 2);
  }

  function xmlEsc(s) {
    return String(s == null ? '' : s)
      .replace(/&/g, '&amp;').replace(/</g, '&lt;')
      .replace(/>/g, '&gt;').replace(/"/g, '&quot;');
  }

  function kmlLegend(mode) {
    if (mode === 'pci') return 'PCI 接入状态：绿色为已接入小区，灰色为未接入或无 PCI。';
    if (mode === 'status') {
      return '通过：RSRP ≥ ' + state.passRsrpMin + ' dBm 且 SINR ≥ ' + state.passSinrMin
        + ' dB；不通过：紫色；红色为异常值（RSRP>0 或 SINR>100）或无数据。';
    }
    return (mode === 'rsrp' ? 'RSRP' : 'SINR') + ' 分档着色，阈值 '
      + state.thresholds[mode].join(' / ') + (mode === 'rsrp' ? ' dBm' : ' dB') + '。';
  }

  function kmlCoord(p) {
    if (p.lon == null || p.lat == null) return null;
    var lon = Number(p.lon), lat = Number(p.lat), alt = Number(p.alt);
    if (!isFinite(lon) || !isFinite(lat)) return null;
    if (!isFinite(alt)) alt = 0;
    return lon.toFixed(6) + ',' + lat.toFixed(6) + ',' + alt.toFixed(0);
  }

  function buildKml(points, title) {
    var mode = state.colorMode;
    var runs = [];
    var cur = null;

    // 按「相邻两点」切段：断点或颜色变化就结束当前段
    for (var i = 0; i < points.length; i++) {
      var p = points[i];
      if (i === 0) { cur = { color: null, pts: [p] }; continue; }
      var prev = points[i - 1];
      if (engine._isGap(prev, p)) { if (cur && cur.color) runs.push(cur); cur = { color: null, pts: [p] }; continue; }
      var c = segmentColorOf(prev, p, mode);
      if (!cur.color) cur.color = c;
      if (c !== cur.color) {
        runs.push(cur);
        cur = { color: c, pts: [prev, p] };
      } else {
        cur.pts.push(p);
      }
    }
    if (cur && cur.color) runs.push(cur);

    var styles = {};
    var styleXml = '';
    var body = '';
    var seq = 0;
    for (var r = 0; r < runs.length; r++) {
      var run = runs[r];
      if (!run.pts || run.pts.length < 2) continue;
      if (!styles[run.color]) {
        styles[run.color] = 's' + (seq++);
        styleXml += '  <Style id="' + styles[run.color] + '"><LineStyle><color>'
          + kmlColor(run.color) + '</color><width>4</width></LineStyle></Style>\n';
      }
      var coords = [];
      for (var k = 0; k < run.pts.length; k++) {
        var cc = kmlCoord(run.pts[k]);
        if (cc) coords.push(cc);
      }
      if (coords.length < 2) continue;
      body += '  <Placemark><styleUrl>#' + styles[run.color] + '</styleUrl>'
        + '<LineString><tessellate>1</tessellate><coordinates>'
        + coords.join(' ') + '</coordinates></LineString></Placemark>\n';
    }

    function marker(name, p) {
      var c = p ? kmlCoord(p) : null;
      if (!c) return '';
      return '  <Placemark><name>' + name + '</name><Point><coordinates>'
        + c + '</coordinates></Point></Placemark>\n';
    }

    return '<?xml version="1.0" encoding="UTF-8"?>\n'
      + '<kml xmlns="http://www.opengis.net/kml/2.2">\n<Document>\n'
      + '  <name>' + xmlEsc(title) + '</name>\n'
      + '  <description>' + xmlEsc(kmlLegend(mode)) + '</description>\n'
      + styleXml + body
      + marker('起点', points[0])
      + marker('终点', points[points.length - 1])
      + '</Document>\n</kml>\n';
  }

  function downloadText(text, filename, mime) {
    var blob = new Blob([text], { type: mime + ';charset=utf-8' });
    var url = URL.createObjectURL(blob);
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(function () { URL.revokeObjectURL(url); }, 1500);
  }

  // 与后端 CSV_HEADER 保持一致，保证导出->导入可完整还原
  var CSV_HEADER = ['timestamp', 'longitude', 'latitude', 'altitude', 'pci',
    'freq', 'rsrp', 'sinr', 'rsrq', 'rssi', 'accuracy_m', 'valid', 'gap',
    'session_id', 'device_sn', 'crs'];

  function csvCell(v) {
    if (v == null) return '';
    return String(v);
  }

  function buildCsv(points) {
    var rows = [CSV_HEADER.join(',')];
    for (var i = 0; i < points.length; i++) {
      var p = points[i];
      rows.push([
        csvCell(p.t || ''),
        p.lon == null ? '' : Number(p.lon).toFixed(7),
        p.lat == null ? '' : Number(p.lat).toFixed(7),
        csvCell(p.alt),
        csvCell(p.pci),
        csvCell(p.freq || ''),
        p.rsrp == null ? '' : Math.round(p.rsrp),
        p.sinr == null ? '' : Math.round(p.sinr),
        csvCell(p.rsrq),
        csvCell(p.rssi),
        csvCell(p.acc),
        p.valid === false ? '0' : '1',
        p.gap ? '1' : '0',
        csvCell(p.sid || ''),
        csvCell(p.sn || ''),
        csvCell(p.crs || '')
      ].join(','));
    }
    return rows.join('\n');
  }

  /**
   * 导入 CSV 轨迹：桌面窗口走系统「打开」对话框（WebKitGTK 不支持
   * <input type="file"> 弹框，点击会无反应），浏览器模式回退到文件选择框。
   */
  function importCsv() {
    var api = window.pywebview && window.pywebview.api;
    if (api && api.choose_open_path) {
      api.choose_open_path(['轨迹文件 (*.csv;*.xlsx)', '所有文件 (*.*)']).then(function (r) {
        if (!r || r.canceled) return;
        if (!r.ok) { toast('打开失败：' + (r.error || '未知错误'), 'err'); return; }
        fetch(BASE + '/data/import-path', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: r.path })
        })
          .then(function (resp) { return resp.json(); })
          .then(function (d) {
            if (d && d.points && d.points.length) {
              engine.setPoints(d.points);
              engine.fitPoints();
              state.lastPt = d.points[d.points.length - 1];
              state.totalDist = 0;
              updateEmpty();
              toast('已导入 ' + d.total + ' 个轨迹点', 'ok');
            } else {
              toast('未解析到有效数据', 'err');
            }
          })
          .catch(function () { toast('导入失败', 'err'); });
      }).catch(function () { toast('打开失败', 'err'); });
      return;
    }
    $('csvFile').click();
  }

  /**
   * 选保存位置：桌面窗口走系统「另存为」，浏览器走文件保存选择器，
   * 都不支持时退回普通下载。
   */
  async function pickSaveTarget(filename, mime) {
    var api = window.pywebview && window.pywebview.api;
    if (api && api.choose_save_path) {
      var r = await api.choose_save_path(filename);
      if (!r || r.canceled) return { canceled: true };
      if (!r.ok) throw new Error(r.error || '无法打开保存对话框');
      return { kind: 'desktop', path: r.path };
    }
    if (window.showSaveFilePicker) {
      try {
        var ext = '.' + filename.split('.').pop();
        var accept = {};
        accept[mime] = [ext];
        var handle = await window.showSaveFilePicker({
          suggestedName: filename,
          types: [{ description: filename.split('.').pop().toUpperCase(), accept: accept }]
        });
        return { kind: 'fsp', handle: handle };
      } catch (e) {
        if (e && e.name === 'AbortError') return { canceled: true };
        return { kind: 'download' };
      }
    }
    return { kind: 'download' };
  }

  async function writeExport(target, filename, mime, text) {
    if (target.kind === 'desktop') {
      var r = await window.pywebview.api.write_text(target.path, text);
      if (!r || !r.ok) throw new Error((r && r.error) || '写入文件失败');
      return r.path || target.path;
    }
    if (target.kind === 'fsp') {
      var w = await target.handle.createWritable();
      await w.write(text);
      await w.close();
      return target.handle.name;
    }
    downloadText(text, filename, mime);
    return '';
  }

  async function exportKml() {
    var sid = state.sessionId || 'current';
    var filename = 'track_' + sid + '.kml';
    var mime = 'application/vnd.google-earth.kml+xml';
    // 导出的是「地图上当前显示的点」；画布被清空后即为空，避免导出残留历史数据
    var pts = engine.points.slice();
    if (!pts.length) {
      toast('没有可导出的轨迹点', 'err');
      return;
    }
    try {
      var target = await pickSaveTarget(filename, mime);
      if (target.canceled) return;

      var name = (state.sessionName || 'CPE 路测轨迹') + ' · ' + sid;
      var saved = await writeExport(target, filename, mime, buildKml(pts, name));
      toast(saved ? '已导出：' + saved : '已导出 KML · ' + pts.length + ' 个点', 'ok');
    } catch (e) {
      toast((e && e.message) || '导出失败', 'err');
    }
  }

  /* ================================================================
     辐射扇区
     ================================================================ */
  function fmtAngle(v) {
    return Math.abs(v - Math.round(v)) < 1e-6 ? String(Math.round(v)) : v.toFixed(1);
  }

  /** 读取并校验扇区输入，返回 {spec} 或 {error}。 */
  function readSectorInputs() {
    var lon = parseFloat($('sectorLon').value);
    var lat = parseFloat($('sectorLat').value);
    var az = parseFloat($('sectorAzimuth').value);
    var angle = parseFloat($('sectorAngle').value);
    var radius = parseFloat($('sectorRadius').value);

    if (!isFinite(lon) || lon < -180 || lon > 180) return { error: '经度需在 -180 ~ 180 之间' };
    if (!isFinite(lat) || lat < -90 || lat > 90) return { error: '纬度需在 -90 ~ 90 之间' };
    if (!isFinite(az) || az < 0 || az > 360) return { error: '朝向角需在 0 ~ 360° 之间' };
    if (!isFinite(angle) || angle <= 0 || angle > 360) return { error: '夹角需在 0 ~ 360° 之间' };
    if (!isFinite(radius) || radius <= 0) return { error: '辐射距离需大于 0 米' };

    return {
      spec: { lon: lon, lat: lat, azimuth: az, angle: angle, radiusM: radius }
    };
  }

  /** 基点是否落在当前视口内（避免点了绘制却看不到扇区）。 */
  function sectorBaseVisible(spec) {
    var ll = Coord.convert(spec.lon, spec.lat, 'wgs84', engine.source.crs);
    var w = Coord.project(ll[0], ll[1]);
    var p = engine.worldToScreen(w[0], w[1]);
    return p[0] >= 0 && p[0] <= engine.width && p[1] >= 0 && p[1] <= engine.height;
  }

  /** 把扇区五个输入值登记到输入历史（空格/↓ 或聚焦可唤起复用）。 */
  function rememberSectorInputs() {
    rememberInput('sectorLon');
    rememberInput('sectorLat');
    rememberInput('sectorAzimuth');
    rememberInput('sectorAngle');
    rememberInput('sectorRadius');
  }

  /**
   * 宽松登记：不管扇区整体是否填完整，只要某个字段本身是有效数字就登记该字段。
   * 这样用户「只改了经度、角度还没填」时，经度也能被记住，而不是整组被丢弃。
   */
  function rememberSectorInputsLoose() {
    var defs = [
      { id: 'sectorLon', ok: function (v) { return v >= -180 && v <= 180; } },
      { id: 'sectorLat', ok: function (v) { return v >= -90 && v <= 90; } },
      { id: 'sectorAzimuth', ok: function (v) { return v >= 0 && v <= 360; } },
      { id: 'sectorAngle', ok: function (v) { return v > 0 && v <= 360; } },
      { id: 'sectorRadius', ok: function (v) { return v > 0; } }
    ];
    for (var i = 0; i < defs.length; i++) {
      var el = $(defs[i].id);
      if (!el) continue;
      var v = parseFloat(el.value);
      if (!isFinite(v) || !defs[i].ok(v)) continue;
      rememberInput(defs[i].id);
    }
  }

  /**
   * 应用扇区参数。
   * @param {Object} [opts] {notify:boolean 校验失败时弹提示, center:boolean 是否强制居中}
   * @returns {Object|null} 生效的扇区
   */
  function applySector(opts) {
    opts = opts || {};
    var hint = $('sectorHint');
    var r = readSectorInputs();

    if (r.error) {
      hint.textContent = r.error;
      hint.className = 'hint err';
      if (opts.notify) toast(r.error, 'err');
      return null;
    }

    var sec = engine.setSector(r.spec);
    if (!sec) {
      hint.textContent = '扇区参数无效';
      hint.className = 'hint err';
      if (opts.notify) toast('扇区参数无效', 'err');
      return null;
    }

    if (opts.center || !sectorBaseVisible(sec)) {
      engine.setCenter(sec.lon, sec.lat);
    }

    if (opts.notify) {
      rememberSectorInputs();
      // 点「绘制」是明确操作：落库持久化，重启后自动恢复；
      // 输入框实时预览（opts.notify 为空）不落库，避免频繁写库。
      persistSector(sec);
    }

    hint.className = 'hint ok';
    hint.textContent = '朝向 ' + fmtAngle(sec.azimuth) + '° · 夹角 ' +
      fmtAngle(sec.angle) + '° · 半径 ' + fmtDist(sec.radiusM);
    return sec;
  }

  /** 输入变化后延迟重绘；输入不完整时静默跳过，保留上一次扇区。 */
  function scheduleSectorApply() {
    if (sectorLiveTimer) clearTimeout(sectorLiveTimer);
    sectorLiveTimer = setTimeout(function () {
      sectorLiveTimer = null;
      // 不管扇区是否填完整，先把已输入的有效字段登记进历史，
      // 避免「只改了经度、角度还没填」时经度也被丢弃。
      rememberSectorInputsLoose();
      if (!readSectorInputs().error) {
        applySector({});
      }
    }, 250);
  }

  /** 写入默认基点/参数；用户改过经纬度后不再覆盖。 */
  function initSectorDefaults(lon, lat) {
    if (!sectorUserTouched) {
      $('sectorLon').value = lon.toFixed(6);
      $('sectorLat').value = lat.toFixed(6);
    }
    if (!$('sectorAzimuth').value) $('sectorAzimuth').value = '0';
    if (!$('sectorAngle').value) $('sectorAngle').value = '65';
    if (!$('sectorRadius').value) $('sectorRadius').value = '500';
  }

  function bindUI() {
    // 顶栏工作区切换：路测 / 日志诊断。日志资源首次进入时才加载。
    var wsBtns = $('workspaceSwitch').querySelectorAll('button');
    for (var wi = 0; wi < wsBtns.length; wi++) {
      wsBtns[wi].addEventListener('click', function () {
        switchWorkspace(this.dataset.ws);
      });
    }

    // 面板折叠
    var heads = document.querySelectorAll('.panel-head[data-toggle]');
    for (var i = 0; i < heads.length; i++) {
      heads[i].addEventListener('click', function () {
        var p = $(this.dataset.toggle);
        if (p) p.classList.toggle('collapsed');
      });
    }
    $('btnPanel').addEventListener('click', function () {
      $('ctrlPanel').classList.toggle('collapsed');
    });

    // 着色指标切换
    $('segMode').addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b) return;
      state.colorMode = b.dataset.mode;
      engine.colorMode = state.colorMode;
      setActive($('segMode'), b);
      buildLegend(state.colorMode);
      engine.invalidate();
    });

    // 采集间隔（需求②：默认 3 秒，可热调）
    $('selInterval').addEventListener('change', function () {
      var sec = parseFloat(this.value);
      postJson(BASE + '/collector/interval', { seconds: sec })
        .then(function () { toast('采集间隔设为 ' + sec + ' 秒'); })
        .catch(function () { toast('设置失败', 'err'); });
    });

    // 数据源切换（自动/设备/模拟/双CPE）
    $('segSource').addEventListener('click', function (e) {
      var b = e.target.closest('button');
      if (!b) return;
      var src = b.dataset.src;
      state.selectedSource = src;
      setActive($('segSource'), b);
      updateCpe2Form(src);
      postJson(BASE + '/collector/source', { source: src })
        .then(function () { toast('数据源：' + srcLabel(src)); })
        .catch(function () { toast('切换失败', 'err'); });
    });

    // CPE 连接：连接 = 保存参数 + 试连 + 切到该设备；测试 = 只验证不切换
    $('btnCpeConnect').addEventListener('click', function () { submitCpe(true); });
    $('btnCpeTest').addEventListener('click', function () { submitCpe(false); });
    $('btnCpe2Connect').addEventListener('click', function () { submitCpe2(true); });
    $('btnCpe2Test').addEventListener('click', function () { submitCpe2(false); });
    $('cpePass').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') submitCpe(true);
    });
    $('cpeHost').addEventListener('keydown', function (e) {
      if (e.key === 'Enter') submitCpe(true);
    });

    // 离线地图按需下载
    $('btnTileDl').addEventListener('click', startTileDl);
    $('btnTileDlStop').addEventListener('click', stopTileDl);
    $('selDlRadius').addEventListener('change', refreshDlPlan);
    $('selDlZoom').addEventListener('change', refreshDlPlan);

    // 暂停/恢复
    $('btnPause').addEventListener('click', function () {
      var next = !state.paused;
      postJson(BASE + '/collector/pause', { paused: next })
        .then(function () {
          state.paused = next;
          state.sessionPaused = next;
          updatePauseBtn();
          renderSessionHint();
        })
        .catch(function () { toast('操作失败', 'err'); });
    });

    // 路测会话
    $('btnStartSession').addEventListener('click', startSession);
    $('btnStopSession').addEventListener('click', stopSession);

    // 视图：跟随 / 连线
    $('btnFollow').addEventListener('click', function () {
      engine.followLatest = !engine.followLatest;
      updateFollowBtn(engine.followLatest);
    });
    $('btnLocate').addEventListener('click', locateMe);
    $('btnTicker').addEventListener('click', function () {
      document.body.classList.toggle('ticker-collapsed');
    });
    $('btnLine').addEventListener('click', function () {
      engine.showLine = !engine.showLine;
      engine.invalidate();
    });

    // 辐射扇区：任意输入变化即时预览，按钮/回车强制绘制并居中
    var sectorInputs = ['sectorLon', 'sectorLat', 'sectorAzimuth', 'sectorAngle', 'sectorRadius'];
    for (var si = 0; si < sectorInputs.length; si++) {
      (function (id) {
        var el = $(id);
        el.addEventListener('input', function () {
          if (id === 'sectorLon' || id === 'sectorLat') sectorUserTouched = true;
          scheduleSectorApply();
        });
        el.addEventListener('keydown', function (e) {
          if (e.key === 'Enter') applySector({ notify: true, center: true });
        });
      })(sectorInputs[si]);
    }
    $('btnSectorApply').addEventListener('click', function () {
      applySector({ notify: true, center: true });
    });
    $('btnSectorSave').addEventListener('click', saveCurrentSector);
    $('btnSectorClear').addEventListener('click', function () {
      engine.clearSectors();
      var h = $('sectorHint');
      h.className = 'hint';
      h.textContent = '已清除扇区，修改参数可重新绘制';
    });

    // 适配视野 / 清空 / 导入 / 导出
    $('btnFit').addEventListener('click', function () { engine.fitPoints(); });
    $('btnClear').addEventListener('click', function () {
      engine.clear();
      clearTicker();
      state.lastPt = null; state.totalDist = 0;
      updateStatusBar({ rsrp: null, sinr: null, pci: null, t: null });
      updateEmpty();
    });

    $('btnImport').addEventListener('click', importCsv);
    $('csvFile').addEventListener('change', function () {
      var f = this.files && this.files[0];
      if (!f) return;
      var fd = new FormData();
      fd.append('file', f);
      fetch(BASE + '/data/import', { method: 'POST', body: fd })
        .then(function (r) { return r.json(); })
        .then(function (d) {
          if (d && d.points && d.points.length) {
            engine.setPoints(d.points);
            engine.fitPoints();
            state.lastPt = d.points[d.points.length - 1];
            state.totalDist = 0;
            updateEmpty();
            toast('已导入 ' + d.total + ' 个轨迹点', 'ok');
          } else {
            toast('未解析到有效数据', 'err');
          }
        })
        .catch(function () { toast('导入失败', 'err'); });
      this.value = '';
    });

    $('btnExport').addEventListener('click', async function () {
      // 导出「地图上当前显示的点」，画布被清空后即为空；统一导出 xlsx
      var pts = engine.points.slice();
      if (!pts.length) {
        toast('没有可导出的轨迹点', 'err');
        return;
      }
      var api = window.pywebview && window.pywebview.api;
      var filename = 'track_export.xlsx';
      var body = {
        points: pts.map(function (p) {
          return {
            t: p.t, lon: p.lon, lat: p.lat, alt: p.alt, pci: p.pci, freq: p.freq,
            rsrp: p.rsrp, sinr: p.sinr, rsrq: p.rsrq, rssi: p.rssi, acc: p.acc,
            valid: p.valid, gap: p.gap, sid: p.sid, sn: p.sn, crs: p.crs
          };
        })
      };
      try {
        if (api && api.choose_save_path) {
          var r = await api.choose_save_path(filename);
          if (!r || r.canceled) return;
          if (!r.ok) throw new Error(r.error || '无法打开保存对话框');
          var d = await postJson(BASE + '/data/export-path', {
            path: r.path,
            format: 'xlsx',
            points: body.points
          });
          toast('已导出：' + (d && d.path ? d.path : r.path), 'ok');
          return;
        }
        var resp = await fetch(BASE + '/data/export', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ format: 'xlsx', points: body.points })
        });
        if (!resp.ok) throw new Error('导出失败 HTTP ' + resp.status);
        var blob = await resp.blob();
        var url = URL.createObjectURL(blob);
        var a = document.createElement('a');
        a.href = url; a.download = filename;
        document.body.appendChild(a); a.click();
        document.body.removeChild(a);
        setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
        toast('已导出轨迹 ' + pts.length + ' 点', 'ok');
      } catch (e) {
        toast((e && e.message) || '导出失败', 'err');
      }
    });

    $('btnExportKml').addEventListener('click', exportKml);

    // 统一导入导出（收藏 + 轨迹 + 扇区）
    $('btnBackupExport').addEventListener('click', exportBackup);
    $('btnBackupImport').addEventListener('click', importBackup);
    $('backupFile').addEventListener('change', function () {
      var f = this.files && this.files[0];
      if (!f) return;
      importBackupFile(f);
    });

    // 缩放控件
    $('btnZoomIn').addEventListener('click', function () { engine.setZoom(engine.zoom + 1); });
    $('btnZoomOut').addEventListener('click', function () { engine.setZoom(engine.zoom - 1); });

    // 检测网络（强制重探外网）
    $('btnProbeNet').addEventListener('click', function () {
      var btn = this;
      btn.disabled = true;
      getJson(BASE + '/map/probe')
        .then(function (probe) {
          setNetBadge(probe.online);
          return getJson(BASE + '/map/config').then(function (cfg) {
            return { online: probe.online, cfg: cfg };
          });
        })
        .then(function (res) {
          state.cfg = res.cfg;
          state.sources = res.cfg.sources;
          refreshSourceOptions(res.cfg.sources, $('selMapSource').value);
          toast(res.online ? '外网已连接，已刷新底图可用性' : '仍离线，已刷新底图可用性',
            res.online ? 'ok' : '');
        })
        .catch(function () { toast('检测失败', 'err'); })
        .finally(function () { btn.disabled = false; });
    });

    // 底图源下拉
    $('selMapSource').addEventListener('change', function () {
      var s = findSource(this.value);
      if (!s) return;
      if (s.kind === 'online' && !s.available) {
        toast('当前无外网，该底图可能加载失败', '');
      }
      applyMapSource(s);
    });

    // 轨迹点收藏弹窗
    $('btnFavoriteSave').addEventListener('click', saveFavorite);
    $('btnFavoriteDelete').addEventListener('click', deleteFavorite);
    $('btnFavoriteClose').addEventListener('click', closeFavoriteModal);
    $('btnFavoriteCancel').addEventListener('click', closeFavoriteModal);
    $('favoriteModal').addEventListener('click', function (e) {
      if (e.target === this) closeFavoriteModal();
    });
    document.addEventListener('keydown', function (e) {
      if (e.key === 'Escape' && !$('favoriteModal').hidden) closeFavoriteModal();
    });

    // 收藏导出/导入 + 下滑栏折叠
    $('btnFavExport').addEventListener('click', exportFavorites);
    $('btnFavImport').addEventListener('click', importFavorites);
    $('favFile').addEventListener('change', function () {
      if (this.files && this.files[0]) importFavoritesFile(this.files[0]);
    });
    $('btnFavToggle').addEventListener('click', function () {
      $('favoriteDropdown').classList.toggle('open');
    });

    // 告警条关闭
    $('alertClose').addEventListener('click', function () {
      hideAlert(); state.weakActive = false;
    });
  }

  function loadLogsWorkspace() {
    if (window.LogWorkspace) {
      window.LogWorkspace.init();
      return;
    }
    if (logsAssetsLoading) return;
    logsAssetsLoading = true;
    try { var el = $('logImportStatus'); if (el) el.textContent = '正在加载日志工作区…'; } catch (e) {}

    if (!document.querySelector('link[data-logs-css]')) {
      var link = document.createElement('link');
      link.rel = 'stylesheet';
      link.href = '/static/css/logs.css?v=20261130b';
      link.setAttribute('data-logs-css', '1');
      document.head.appendChild(link);
    }
    if (logsAssetsLoaded || document.querySelector('script[data-logs-js]')) return;
    var script = document.createElement('script');
    script.src = '/static/js/logs.js?v=20261128d';
    script.setAttribute('data-logs-js', '1');
    script.onload = function () {
      logsAssetsLoaded = true;
      logsAssetsLoading = false;
      if (window.LogWorkspace) window.LogWorkspace.init();
    };
    script.onerror = function () {
      logsAssetsLoading = false;
      script.remove();
      var el = $('logImportStatus');
      if (el) {
        el.textContent = '日志工作区加载失败，请刷新页面';
        el.className = 'log-import err';
      }
    };
    document.head.appendChild(script);
  }

  function switchWorkspace(name) {
    var isLogs = name === 'logs';
    document.body.classList.toggle('ws-logs', isLogs);
    var ws = $('logWorkspace');
    if (ws) ws.hidden = !isLogs;
    var btns = $('workspaceSwitch').querySelectorAll('button');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].dataset.ws === (isLogs ? 'logs' : 'map'));
    }
    try { localStorage.setItem('cpe_workspace', isLogs ? 'logs' : 'map'); } catch (e) {}
    if (isLogs) {
      loadLogsWorkspace();
      setTimeout(function () {
        window.dispatchEvent(new Event('resize'));
        if (window.LogWorkspace && window.LogWorkspace.refresh) window.LogWorkspace.refresh();
      }, 60);
    } else if (engine) {
      setTimeout(function () { engine.resize(); }, 30);
    }
  }

  function findSource(id) {
    var srcs = state.sources;
    for (var i = 0; i < srcs.length; i++) if (srcs[i].id === id) return srcs[i];
    return null;
  }

  /* ================================================================
     CPE 连接配置（IP / 账号 / 密码）
     ================================================================ */
  function setCpeHint(text, cls) {
    var el = $('cpeHint');
    el.textContent = text;
    el.className = 'hint' + (cls ? ' ' + cls : '');
  }

  /**
   * 双 CPE：展示从 CPE 的实时状态（连接 + 最近坐标 + 补坐标计数）。
   * 单 CPE（dual 为 null）时不显示任何内容。
   */
  function updateDualStatus(dual) {
    var el = $('cpe2Hint');
    if (!el) return;
    if (!dual) {
      // 非双 CPE 模式：清空从 CPE 提示
      el.textContent = '';
      el.className = 'hint';
      return;
    }
    var parts = [];
    if (!dual.configured) {
      parts.push('未配置从 CPE（先填从 CPE IP 并连接）');
    } else if (dual.ready) {
      parts.push('从 CPE 已连接');
      if (dual.last_lon != null && dual.last_lat != null) {
        parts.push('坐标 ' + Number(dual.last_lat).toFixed(6) + ', ' +
          Number(dual.last_lon).toFixed(6));
      }
      if (dual.gps_fix_count > 0) {
        parts.push('已补坐标 ' + dual.gps_fix_count + ' 次');
      } else {
        parts.push('尚未读到从 CPE 坐标');
      }
    } else {
      parts.push('从 CPE 未连接');
    }
    if (dual.error) {
      parts.push('原因：' + dual.error);
    }
    el.textContent = parts.join(' · ');
    el.className = 'hint' + (dual.ready ? ' ok' : ' err');
  }

  function syncSourceSeg(kind) {
    var b = document.querySelector('#segSource button[data-src="' + kind + '"]');
    if (!b) return;
    state.selectedSource = kind;
    setActive($('segSource'), b);
    updateCpe2Form(kind);
  }

  // 双 CPE 模式才显示从 CPE 表单
  function updateCpe2Form(kind) {
    var f = $('cpe2Form');
    if (f) f.hidden = (kind !== 'dual_cpe');
  }

  function loadCpeConfig() {
    return getJson(BASE + '/cpe/config')
      .then(function (c) {
        if (!c) return;
        if (document.activeElement !== $('cpeHost')) $('cpeHost').value = c.host || '';
        if (document.activeElement !== $('cpeUser')) $('cpeUser').value = c.username || '';
        $('cpePass').value = '';
        $('cpePass').placeholder = c.has_password ? '已存密码（留空沿用）' : '登录密码（填明文）';

        // 从 CPE（双 CPE）
        if (document.activeElement !== $('cpe2Host')) $('cpe2Host').value = c.cpe2_host || '';
        if (document.activeElement !== $('cpe2User')) $('cpe2User').value = c.cpe2_username || 'admin';
        $('cpe2Pass').value = '';
        $('cpe2Pass').placeholder = c.cpe2_has_password ? '已存从设备密码（留空沿用主设备）' : '从设备密码（留空沿用主设备）';

        var bits = [];
        if (c.has_password) bits.push('已存密码 ' + (c.password_hint || ''));
        else bits.push('请填写登录密码');
        if (c.device_sn) bits.push('设备 ' + c.device_sn);
        if ((c.source_type === 'cpe' || c.source_type === 'dual_cpe') && c.source_healthy) {
          var ls = state.lastStatus;
          if (ls && ls.gps_no_fix_streak > 0) {
            bits.push('等待 GPS 定位（已 ' + ls.gps_no_fix_streak + ' 次）');
          } else {
            bits.push('已连接');
          }
        }
        if (c.last_error) bits.push('最近错误：' + c.last_error);

        setCpeHint(bits.join(' · '), c.last_error ? 'err' : '');
        syncSourceSeg(c.source_type);
      })
      .catch(function () { setCpeHint('读取配置失败，后端可能还没就绪'); });
  }

  function submitCpe(connect) {
    var host = ($('cpeHost').value || '').trim();
    var user = ($('cpeUser').value || '').trim() || 'admin';
    var pass = $('cpePass').value || '';
    if (!host) {
      toast('请先填写设备 IP', 'err');
      $('cpeHost').focus();
      return;
    }

    var btns = [$('btnCpeConnect'), $('btnCpeTest')];
    for (var i = 0; i < btns.length; i++) btns[i].disabled = true;
    setCpeHint((connect ? '正在连接 ' : '正在测试 ') + host + ' …');

    postJson(BASE + '/cpe/config', {
      host: host,
      username: user,
      password: pass ? pass : null,
      connect: !!connect
    })
      .then(function (r) {
        setCpeHint(r.message, r.ok ? 'ok' : 'err');
        toast(r.message, r.ok ? 'ok' : 'err');
        if (r.ok) {
          rememberInput('cpeHost');
          rememberInput('cpeUser');
          $('cpePass').value = '';
          $('cpePass').placeholder = '已存密码（留空沿用）';
          // 连接主 CPE 后保持当前数据源：已在「双 CPE」下就继续双 CPE，
          // 否则才切回单 CPE。
          if (connect) {
            var keep = state.selectedSource === 'dual_cpe' ? 'dual_cpe' : 'cpe';
            syncSourceSeg(keep);
          }
          // 成功提示留在原地，不要立刻被「配置摘要」刷掉；
          // 设备状态由 WS 的 status 推送到顶栏徽标里持续反映
        }
      })
      .catch(function (e) {
        var msg = (e && e.message) ? e.message : '连接失败';
        setCpeHint(msg, 'err');
        toast(msg, 'err');
      })
      .finally(function () {
        for (var i = 0; i < btns.length; i++) btns[i].disabled = false;
      });
  }

  function submitCpe2(connect) {
    var host = ($('cpe2Host').value || '').trim();
    var user = ($('cpe2User').value || '').trim() || 'admin';
    var pass = $('cpe2Pass').value || '';
    if (!host) {
      toast('请先填写从 CPE 设备 IP', 'err');
      $('cpe2Host').focus();
      return;
    }
    var hint = $('cpe2Hint');
    var btn = connect ? $('btnCpe2Connect') : $('btnCpe2Test');
    var btns = [$('btnCpe2Connect'), $('btnCpe2Test')];
    for (var i = 0; i < btns.length; i++) btns[i].disabled = true;
    hint.textContent = (connect ? '正在连接从 CPE ' : '正在测试从 CPE ') + host + ' …';

    postJson(BASE + '/cpe2/config', {
      host: host,
      username: user,
      password: pass ? pass : null,
      connect: !!connect
    })
      .then(function (r) {
        hint.textContent = r.message;
        hint.className = 'hint ' + (r.ok ? 'ok' : 'err');
        toast(r.message, r.ok ? 'ok' : 'err');
        if (r.ok) {
          rememberInput('cpe2Host');
          rememberInput('cpe2User');
          $('cpe2Pass').value = '';
          // 连接从 CPE 成功后切到「双 CPE」数据源（测试则不动）
          if (connect) {
            syncSourceSeg('dual_cpe');
            postJson(BASE + '/collector/source', { source: 'dual_cpe' })
              .catch(function () { toast('切换数据源失败', 'err'); });
          }
        }
      })
      .catch(function (e) {
        var msg = (e && e.message) ? e.message : '连接失败';
        hint.textContent = msg;
        hint.className = 'hint err';
        toast(msg, 'err');
      })
      .finally(function () {
        for (var i = 0; i < btns.length; i++) btns[i].disabled = false;
      });
  }

  /* ================================================================
     轨迹点收藏：保存采样信息、参考点距离与用户备注
     ================================================================ */
  var favoriteItems = [];
  var favoriteDraft = null;
  var favoriteEditingId = null;

  function favoriteDetailText(f) {
    return '时间：' + (f.t || '—') +
      '\n坐标：' + Number(f.lat).toFixed(7) + ', ' + Number(f.lon).toFixed(7) + '（WGS84）' +
      '\nRSRP：' + (f.rsrp == null ? '—' : f.rsrp + ' dBm') +
      '    SINR：' + (f.sinr == null ? '—' : f.sinr + ' dB') +
      '\nPCI：' + (f.pci == null ? '未接入 / 无数据' : f.pci) +
      '    距参考点：' + (f.dist_m == null ? '未设置参考点' : fmtDist(f.dist_m));
  }

  function openFavoriteModal(data, editingId) {
    favoriteDraft = data;
    favoriteEditingId = editingId == null ? null : editingId;
    $('favoriteModalTitle').textContent = favoriteEditingId ? '编辑收藏备注' : '收藏轨迹点';
    $('favoriteDetail').textContent = favoriteDetailText(data);
    $('favoriteNote').value = data.note || '';
    $('btnFavoriteSave').textContent = favoriteEditingId ? '保存备注' : '保存收藏';
    $('btnFavoriteDelete').hidden = !favoriteEditingId;
    $('favoriteModal').hidden = false;
    setTimeout(function () { $('favoriteNote').focus(); }, 30);
  }

  function openPointFavorite(p) {
    var ll = pointInWgs84(p);
    openFavoriteModal({
      t: p.t || null,
      lon: ll.lon,
      lat: ll.lat,
      rsrp: p.rsrp == null ? null : p.rsrp,
      sinr: p.sinr == null ? null : p.sinr,
      pci: p.pci == null ? null : p.pci,
      dist_m: distanceToReference(p),
      note: ''
    }, null);
  }

  function closeFavoriteModal() {
    $('favoriteModal').hidden = true;
    favoriteDraft = null;
    favoriteEditingId = null;
  }

  function renderFavorites() {
    var list = $('favoriteList');
    list.innerHTML = '';
    $('favoriteCount').textContent = favoriteItems.length;
    if (!favoriteItems.length) {
      var empty = document.createElement('div');
      empty.className = 'favorite-empty';
      empty.textContent = '暂无收藏';
      list.appendChild(empty);
      syncFavoriteMarkers();
      return;
    }
    favoriteItems.forEach(function (f) {
      var item = document.createElement('div');
      item.className = 'favorite-item';
      item.tabIndex = 0;
      item.setAttribute('role', 'button');
      item.dataset.favId = f.id;

      // 列表项只显示备注信息（用户核心诉求）；无备注时给出简短摘要
      var note = (f.note || '').trim();
      if (note) {
        var noteEl = document.createElement('div');
        noteEl.className = 'favorite-item-note';
        noteEl.textContent = note;
        item.appendChild(noteEl);
      } else {
        var title = document.createElement('div');
        title.className = 'favorite-item-title';
        title.textContent = '（无备注）';
        item.appendChild(title);
        var meta = document.createElement('div');
        meta.className = 'favorite-item-meta';
        meta.textContent = (f.t ? fmtTickTime(f.t) : f.created_at) +
          ' · ' + Number(f.lat).toFixed(5) + ', ' + Number(f.lon).toFixed(5);
        item.appendChild(meta);
      }

      item.title = '点击查看详情；双击定位到该点；坐标 ' + Number(f.lon).toFixed(6) + ', ' +
        Number(f.lat).toFixed(6);
      // 单击/双击区分：click 会先于 dblclick 触发，若单击立即打开详情模态框
      // 会遮挡后续的 dblclick，导致双击定位失效。这里用短延时判断：若在延时
      // 窗口内发生了第二次点击（即双击），则取消「打开详情」，改走双击定位。
      var clickTimer = null;
      item.addEventListener('click', function () {
        if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; return; }
        clickTimer = setTimeout(function () {
          clickTimer = null;
          viewFavorite(f);
        }, 250);
      });
      item.addEventListener('dblclick', function () {
        if (clickTimer) { clearTimeout(clickTimer); clickTimer = null; }
        // 双击收藏点 -> 地图自动跳转定位到该点
        if (f.lon == null || f.lat == null) return;
        engine.setCenter(Number(f.lon), Number(f.lat));
        toast('已定位到收藏点 ' + Number(f.lat).toFixed(5) + ', ' +
          Number(f.lon).toFixed(5), 'ok');
      });
      item.addEventListener('keydown', function (e) {
        if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); viewFavorite(f); }
      });
      list.appendChild(item);
    });
    syncFavoriteMarkers();
  }

  /** 把收藏同步到地图标记图层，并在地图上高亮。 */
  function syncFavoriteMarkers() {
    engine.setMarkers(favoriteItems.map(function (f) {
      return {
        id: f.id,
        lon: f.lon,
        lat: f.lat,
        note: f.note || '',
        crs: 'wgs84'
      };
    }));
  }

  /** 查看收藏详情（点击列表项）：弹窗展示完整信息并可编辑备注。 */
  function viewFavorite(f) {
    openFavoriteModal({
      t: f.t || null,
      lon: f.lon,
      lat: f.lat,
      rsrp: f.rsrp == null ? null : f.rsrp,
      sinr: f.sinr == null ? null : f.sinr,
      pci: f.pci == null ? null : f.pci,
      dist_m: f.dist_m == null ? null : f.dist_m,
      note: f.note || ''
    }, f.id);
  }

  function loadFavorites() {
    return requestJson('GET', BASE + '/favorites')
      .then(function (d) {
        favoriteItems = (d && d.items) || [];
        renderFavorites();
      })
      .catch(function () { /* 后端未就绪时保留当前列表 */ });
  }

  /* ================================================================
     辐射扇区持久化：保存 / 启动恢复
     ================================================================ */
  function loadSectors() {
    return getJson(BASE + '/sectors')
      .then(function (d) {
        var items = (d && d.items) || [];
        if (!items.length) return;
        // 只恢复最近一个（与前端「唯一扇区」语义一致）
        var s = items[0];
        engine.setSector({
          lon: s.lon, lat: s.lat,
          azimuth: s.azimuth, angle: s.angle, radiusM: s.radius_m
        });
        $('sectorLon').value = Number(s.lon).toFixed(6);
        $('sectorLat').value = Number(s.lat).toFixed(6);
        $('sectorAzimuth').value = String(s.azimuth);
        $('sectorAngle').value = String(s.angle);
        $('sectorRadius').value = String(s.radius_m);
        var hint = $('sectorHint');
        hint.className = 'hint ok';
        hint.textContent = '已恢复扇区：朝向 ' + fmtAngle(s.azimuth) + '° · 夹角 ' +
          fmtAngle(s.angle) + '° · 半径 ' + fmtDist(s.radius_m);
      })
      .catch(function () { /* 后端未就绪时忽略 */ });
  }

  /** 把当前扇区持久化到后端（整体替换，保持唯一扇区语义）。 */
  function persistSector(sec) {
    postJson(BASE + '/sectors', {
      name: '',
      lon: sec.lon, lat: sec.lat,
      azimuth: sec.azimuth, angle: sec.angle, radius_m: sec.radiusM
    })
      .then(function () { /* 静默保存，不打断操作 */ })
      .catch(function () { /* 后端未就绪时忽略，扇区仍可正常绘制 */ });
  }

  function saveCurrentSector() {
    var sec = engine.sectors && engine.sectors[0];
    if (!sec) {
      toast('请先绘制扇区再保存', 'err');
      return;
    }
    var btn = $('btnSectorSave');
    btn.disabled = true;
    postJson(BASE + '/sectors', {
      name: '',
      lon: sec.lon, lat: sec.lat,
      azimuth: sec.azimuth, angle: sec.angle, radius_m: sec.radiusM
    })
      .then(function () { toast('扇区已保存，重启后自动恢复', 'ok'); })
      .catch(function (e) { toast((e && e.message) || '扇区保存失败', 'err'); })
      .finally(function () { btn.disabled = false; });
  }

  /* ================================================================
     统一导入导出（收藏 + 轨迹 + 扇区 → 一个 xlsx）
     ================================================================ */
  async function exportBackup() {
    var btn = $('btnBackupExport');
    btn.disabled = true;
    var api = window.pywebview && window.pywebview.api;

    // 导出的是「当前地图上正在显示」的三份数据，而非后端数据库里的历史：
    // 轨迹 = engine.points，收藏 = favoriteItems，扇区 = engine.sectors。
    var payload = {
      tracks: engine.points.map(function (p) {
        return {
          t: p.t, lon: p.lon, lat: p.lat, alt: p.alt, pci: p.pci, freq: p.freq,
          rsrp: p.rsrp, sinr: p.sinr, rsrq: p.rsrq, rssi: p.rssi, acc: p.acc,
          valid: p.valid, gap: p.gap, sid: p.sid, sn: p.sn, crs: p.crs
        };
      }),
      favorites: favoriteItems.map(function (f) {
        return {
          created_at: f.created_at, t: f.t, lon: f.lon, lat: f.lat,
          rsrp: f.rsrp, sinr: f.sinr, pci: f.pci, dist_m: f.dist_m, note: f.note
        };
      }),
      sectors: (engine.sectors || []).map(function (s) {
        return {
          name: s.name || '', lon: s.lon, lat: s.lat,
          azimuth: s.azimuth, angle: s.angle, radiusM: s.radiusM
        };
      })
    };

    try {
      var stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '');
      var filename = 'cpe_backup_' + stamp + '.xlsx';

      // 桌面窗口（WebKitGTK）：JS 处理二进制 blob/base64 不可靠，改为后端
      // 直接按路径落盘（/backup/export-path），前端只负责弹「另存为」拿路径。
      if (api && api.choose_save_path) {
        var r = await api.choose_save_path(filename);
        if (!r || r.canceled) return;
        if (!r.ok) throw new Error(r.error || '无法打开保存对话框');
        var d = await postJson(BASE + '/backup/export-path', {
          path: r.path,
          format: 'xlsx',
          favorites: payload.favorites,
          tracks: payload.tracks,
          sectors: payload.sectors
        });
        toast('已导出：' + (d && d.path ? d.path : r.path), 'ok');
        return;
      }

      // 浏览器环境：POST 同样带前端数据，后端返回字节流再下载
      var resp = await fetch(BASE + '/backup/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          format: 'xlsx',
          favorites: payload.favorites,
          tracks: payload.tracks,
          sectors: payload.sectors
        })
      });
      if (!resp.ok) {
        var ed = null;
        try { ed = await resp.json(); } catch (e) { /* 忽略 */ }
        throw new Error((ed && ed.detail) ? String(ed.detail) : ('HTTP ' + resp.status));
      }
      var blob = await resp.blob();
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url; a.download = filename;
      document.body.appendChild(a); a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      toast('已导出统一备份', 'ok');
    } catch (e) {
      toast((e && e.message) || '导出失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  function applyBackupImport(d) {
    // 轨迹：渲染到画布；文件无轨迹时清空画布，保证「文件内容 == 页面内容」
    if (d.tracks && d.tracks.length) {
      engine.setPoints(d.tracks);
      engine.fitPoints();
      state.lastPt = d.tracks[d.tracks.length - 1];
      state.totalDist = 0;
      updateEmpty();
    } else {
      engine.clear();
      state.lastPt = null;
      state.totalDist = 0;
      clearTicker();
      updateEmpty();
    }

    // 扇区：无论有无都同步，保证画布扇区与输入框都反映文件内容
    var hint = $('sectorHint');
    if (d.sectors && d.sectors.length) {
      var s = d.sectors[0];
      engine.setSector({
        lon: s.lon, lat: s.lat,
        azimuth: s.azimuth, angle: s.angle, radiusM: s.radius_m
      });
      // 回填扇区参数到输入框，与「启动恢复」保持一致
      $('sectorLon').value = Number(s.lon).toFixed(6);
      $('sectorLat').value = Number(s.lat).toFixed(6);
      $('sectorAzimuth').value = String(s.azimuth);
      $('sectorAngle').value = String(s.angle);
      $('sectorRadius').value = String(s.radius_m);
      hint.className = 'hint ok';
      hint.textContent = '已恢复扇区：朝向 ' + fmtAngle(s.azimuth) + '° · 夹角 ' +
        fmtAngle(s.angle) + '° · 半径 ' + fmtDist(s.radius_m);
    } else {
      // 文件无扇区：清空画布扇区与输入框，避免残留旧扇区
      engine.clearSectors();
      $('sectorLon').value = '';
      $('sectorLat').value = '';
      $('sectorAzimuth').value = '';
      $('sectorAngle').value = '';
      $('sectorRadius').value = '';
      hint.className = 'hint';
      hint.textContent = '经纬度为距离参考点；悬停轨迹点可查看直线距离';
    }

    // 收藏：重新拉取（后端已整体替换，这里读回完整列表）
    loadFavorites();
    toast('导入完成：收藏 ' + d.favorites + ' 条 · 轨迹 ' + d.track_count +
      ' 点 · 扇区 ' + d.sector_count + ' 个', 'ok');
  }

  async function importBackup() {
    var btn = $('btnBackupImport');
    var api = window.pywebview && window.pywebview.api;
    btn.disabled = true;
    try {
      if (api && api.choose_open_path) {
        var r = await api.choose_open_path(['备份文件 (*.xlsx;*.csv)', '所有文件 (*.*)']);
        if (!r || r.canceled) return;
        if (!r.ok) throw new Error(r.error || '打开失败');
        var d = await postJson(BASE + '/backup/import-path', { path: r.path });
        applyBackupImport(d);
      } else {
        $('backupFile').click();
      }
    } catch (e) {
      toast((e && e.message) || '导入失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  function importBackupFile(file) {
    if (!file) return;
    var fd = new FormData();
    fd.append('file', file);
    var btn = $('btnBackupImport');
    btn.disabled = true;
    fetch(BASE + '/backup/import', { method: 'POST', body: fd })
      .then(function (r) {
        return r.json().catch(function () { return null; }).then(function (d) {
          if (!r.ok) throw new Error((d && d.detail) ? String(d.detail) : ('HTTP ' + r.status));
          return d;
        });
      })
      .then(function (d) { applyBackupImport(d); })
      .catch(function (e) { toast((e && e.message) || '导入失败', 'err'); })
      .finally(function () {
        btn.disabled = false;
        $('backupFile').value = '';
      });
  }

  async function saveFavorite() {
    if (!favoriteDraft) return;
    var btn = $('btnFavoriteSave');
    var wasEditing = !!favoriteEditingId;
    btn.disabled = true;
    try {
      var note = $('favoriteNote').value || '';
      if (wasEditing) {
        await requestJson('PATCH', BASE + '/favorites/' + favoriteEditingId, { note: note });
      } else {
        var body = Object.assign({}, favoriteDraft, { note: note });
        await postJson(BASE + '/favorites', body);
      }
      closeFavoriteModal();
      await loadFavorites();
      toast(wasEditing ? '备注已保存' : '轨迹点已收藏', 'ok');
    } catch (e) {
      toast((e && e.message) || '收藏保存失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  async function deleteFavorite() {
    if (!favoriteEditingId) return;
    var btn = $('btnFavoriteDelete');
    btn.disabled = true;
    try {
      await requestJson('DELETE', BASE + '/favorites/' + favoriteEditingId);
      closeFavoriteModal();
      await loadFavorites();
      toast('收藏已删除', 'ok');
    } catch (e) {
      toast((e && e.message) || '删除失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  /** 导出当前收藏列表，默认 xlsx，按后缀可切 csv。 */
  async function exportFavorites() {
    var btn = $('btnFavExport');
    btn.disabled = true;
    var api = window.pywebview && window.pywebview.api;
    var items = favoriteItems.map(function (f) {
      return {
        created_at: f.created_at, t: f.t, lon: f.lon, lat: f.lat,
        rsrp: f.rsrp, sinr: f.sinr, pci: f.pci, dist_m: f.dist_m, note: f.note
      };
    });
    try {
      var stamp = new Date().toISOString().slice(0, 10).replace(/-/g, '');
      var filename = 'favorites_export_' + stamp + '.xlsx';
      if (api && api.choose_save_path) {
        var r = await api.choose_save_path(filename);
        if (!r || r.canceled) return;
        if (!r.ok) throw new Error(r.error || '无法打开保存对话框');
        var d = await postJson(BASE + '/favorites/export-path', {
          path: r.path,
          format: 'xlsx',
          items: items
        });
        toast('已导出：' + (d && d.path ? d.path : r.path), 'ok');
        return;
      }
      var resp = await fetch(BASE + '/favorites/export', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ format: 'xlsx', items: items })
      });
      if (!resp.ok) throw new Error('导出失败 HTTP ' + resp.status);
      var blob = await resp.blob();
      var url = URL.createObjectURL(blob);
      var a = document.createElement('a');
      a.href = url; a.download = filename;
      document.body.appendChild(a); a.click();
      document.body.removeChild(a);
      setTimeout(function () { URL.revokeObjectURL(url); }, 2000);
      toast('收藏已导出', 'ok');
    } catch (e) {
      toast((e && e.message) || '导出失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  /** 选择收藏文件（CSV/xlsx）并导入。桌面窗口走系统「打开」，浏览器回退文件框。 */
  async function importFavorites() {
    var api = window.pywebview && window.pywebview.api;
    if (api && api.choose_open_path) {
      var r = await api.choose_open_path(['收藏文件 (*.csv;*.xlsx)', '所有文件 (*.*)']);
      if (!r || r.canceled) return;
      if (!r.ok) { toast('打开失败：' + (r.error || '未知错误'), 'err'); return; }
      await importFavoritesByPath(r.path);
      return;
    }
    $('favFile').click();
  }

  /** 按本地路径导入收藏（桌面模式）。 */
  async function importFavoritesByPath(path) {
    if (!path) return;
    var btn = $('btnFavImport');
    btn.disabled = true;
    try {
      var d = await requestJson('POST', BASE + '/favorites/import-path', { path: path });
      favoriteItems = (d && d.items) || [];
      renderFavorites();
      toast('导入成功，共 ' + favoriteItems.length + ' 条收藏', 'ok');
    } catch (e) {
      toast((e && e.message) || '导入失败', 'err');
    } finally {
      btn.disabled = false;
    }
  }

  /** 浏览器模式：读取选择的收藏 CSV 文件并导入。 */
  function importFavoritesFile(file) {
    if (!file) return;
    var fd = new FormData();
    fd.append('file', file);
    var btn = $('btnFavImport');
    btn.disabled = true;
    fetch(BASE + '/favorites/import', { method: 'POST', body: fd })
      .then(function (r) {
        return r.json().catch(function () { return null; }).then(function (d) {
          if (!r.ok) throw new Error((d && d.detail) ? String(d.detail) : ('HTTP ' + r.status));
          return d;
        });
      })
      .then(function (d) {
        favoriteItems = (d && d.items) || [];
        renderFavorites();
        toast('导入成功，共 ' + favoriteItems.length + ' 条收藏', 'ok');
      })
      .catch(function (e) {
        toast((e && e.message) || '导入失败', 'err');
      })
      .finally(function () {
        btn.disabled = false;
        $('favFile').value = '';
      });
  }

  /* ================================================================
     引擎事件
     ================================================================ */
  function bindEngine() {
    engine.on('hover', function (e) {
      var tip = $('tooltip');
      if (!e) { tip.style.display = 'none'; return; }
      var p = e.point;
      var dist = distanceToReference(p);
      tip.innerHTML =
        '<b>坐标</b> ' + p.lat.toFixed(5) + ', ' + p.lon.toFixed(5) + '<br>' +
        '<span class="sig">RSRP</span> ' + (p.rsrp == null ? '—' : p.rsrp + ' dBm') +
        ' &nbsp; <span class="sig">SINR</span> ' + (p.sinr == null ? '—' : p.sinr + ' dB') + '<br>' +
        '<span class="sig">PCI</span> ' + (p.pci == null ? '—' : p.pci) +
        ' &nbsp; <span class="sig">距参考点</span> ' +
        (dist == null ? '请先输入有效经纬度' : fmtDist(dist)) + '<br>' +
        '<span class="sig">CRS</span> ' + (p.crs || 'wgs84') +
        (p.t ? ' &nbsp; ' + p.t : '') +
        '<br>单击此点可收藏并写备注';
      tip.style.display = 'block';
      tip.style.left = (e.x + 14) + 'px';
      tip.style.top = (e.y + 14) + 'px';
    });

    engine.on('pointclick', function (e) { openPointFavorite(e.point); });
    engine.on('markerclick', function (e) {
      // 点击地图上的收藏星星 -> 打开该收藏详情
      var m = e.marker;
      var item = null;
      for (var i = 0; i < favoriteItems.length; i++) {
        if (favoriteItems[i].id === m.id) { item = favoriteItems[i]; break; }
      }
      if (item) viewFavorite(item);
    });
    engine.on('followchange', function (on) { updateFollowBtn(on); });
    engine.on('tileerror', function () {
      toast('底图加载失败较多，建议切换底图源或检查网络', '');
    });
    engine.on('zoom', updateScaleBar);
    engine.on('render', updateScaleBar);
    // 视图动过就刷新「当前中心」并重新估算下载规模
    engine.on('move', scheduleDlRefresh);
    engine.on('zoom', scheduleDlRefresh);
  }

  function updateScaleBar() {
    var sb = engine.getScaleBar();
    $('scaleLabel').textContent = sb.label;
    $('scaleBarLine').style.width = Math.round(sb.px) + 'px';
  }

  /* ================================================================
     启动
     ================================================================ */
  function applyConfig(cfg) {
    state.cfg = cfg;
    state.sources = cfg.sources;
    setModeBadge(cfg.runtime_mode, cfg.data_dir);
    // 版本号动态来自后端 VERSION 文件，避免硬编码在 HTML 里漏更新
    if (cfg.version) {
      var ver = document.getElementById('appVer');
      if (ver) ver.textContent = 'v' + cfg.version;
      document.title = 'CPE 实时路测轨迹追踪系统 v' + cfg.version;
    }
    state.thresholds = {
      rsrp: cfg.rsrp_thresholds,
      sinr: cfg.sinr_thresholds
    };
    state.weakAlarm = cfg.weak_rsrp_alarm;
    state.passRsrpMin = (cfg.pass_rsrp_min != null) ? cfg.pass_rsrp_min : -90;
    state.passSinrMin = (cfg.pass_sinr_min != null) ? cfg.pass_sinr_min : 20;
    state.storeCrs = cfg.store_crs;

    refreshSourceOptions(cfg.sources, null);
    setNetBadge(cfg.online_available);

    var def = pickDefaultSource(cfg);
    if (def) applyMapSource(def);
    buildLegend(state.colorMode);

    // 初始默认定位：仅在还没有任何轨迹数据时生效，避免覆盖实时/历史数据的视图
    if (engine && engine.points.length === 0) {
      engine.setCenter(cfg.map_default_center_lon, cfg.map_default_center_lat);
    }

    // 扇区基点默认跟随地图默认中心；用户手动改过就不再覆盖
    initSectorDefaults(cfg.map_default_center_lon, cfg.map_default_center_lat);
  }

  function init() {
    // 先建引擎（用兜底配置），保证 UI 立即可交互；配置到位后再修正
    engine = new MapEngine($('mapCanvas'), {
      lon: FALLBACK_CFG.map_default_center_lon, lat: FALLBACK_CFG.map_default_center_lat, zoom: 15,
      storeCrs: state.storeCrs, colorOf: colorOf, segmentColorOf: segmentColorOf,
      colorMode: state.colorMode, failColor: FAIL_COLOR
    });
    engine.showGridOverlay = true; // 瓦片底图之上叠一层淡网格，离线也读得出坐标
    bindEngine();
    bindUI();
    bindInputHistory();
    document.addEventListener('keydown', function (e) {
      if (!e.ctrlKey && !e.metaKey) return;
      if (e.key === '1') { e.preventDefault(); switchWorkspace('map'); }
      if (e.key === '2') { e.preventDefault(); switchWorkspace('logs'); }
    });
    updateScaleBar();
    updatePauseBtn();
    updateFollowBtn(true);

    // 离线下载面板：先按当前中心算一版，并接管上次没跑完的任务
    refreshDlCenter();
    refreshDlPlan();
    getJson(BASE + '/map/download/status').then(function (st) {
      if (st && st.state === 'running') {
        renderDlStatus(st);
        startDlPoll();
      }
    }).catch(function () {});

    getJson(BASE + '/map/config')
      .then(function (cfg) { applyConfig(cfg || FALLBACK_CFG); })
      .catch(function () { applyConfig(FALLBACK_CFG); });

    loadSession().then(backfillHistory).catch(function () { backfillHistory(); });
    loadCpeConfig();
    // 收藏点与辐射扇区不再随窗口启动自动恢复，保证每次打开都是空白画布；
    // 历史数据仍保留在数据库中，可通过统一导入找回。
    connect();

    var initial = '';
    try { initial = localStorage.getItem('cpe_workspace') || ''; } catch (e) {}
    if (location.hash === '#logs') initial = 'logs';
    if (initial === 'logs') switchWorkspace('logs');
  }

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', init);
  } else {
    init();
  }

})(window);
