/**
 * 日志诊断工作区。
 *
 * 当前只做离线日志：导入 syslog.tar.gz / 单文件，浏览、筛选、高亮、
 * 收藏、AT 解析、信号曲线、回放。实时接收后续接入，数据接口已经按
 * “批次 + 时间轴”设计，接实时时只需要多一个批次来源。
 */
(function (global) {
  'use strict';

  var API = '/api/v1/syslog';
  var ROW_H = 26;
  var MAX_RENDER = 30000;
  var LEVELS = ['err', 'warning', 'notice', 'info', 'debug', 'unknown'];
  var LEVEL_LABEL = {
    err: 'ERR', warning: 'WARN', notice: 'NOTICE',
    info: 'INFO', debug: 'DEBUG', unknown: '—'
  };
  var LEVEL_CN = {
    err: '错误', warning: '警告', notice: '通知',
    info: '信息', debug: '调试', unknown: '未标注'
  };
  var CHART_CFG = {
    rsrp: {
      title: 'RSRP 接收信号功率', unit: 'dBm', zero: false,
      series: [{ key: 'rsrp', label: 'RSRP', color: '#00a854' }]
    },
    sinr: {
      title: '信号质量', unit: 'dB', zero: false,
      series: [
        { key: 'sinr', label: 'SINR', color: '#2563eb' },
        { key: 'rsrq', label: 'RSRQ', color: '#d97706' }
      ]
    },
    rate: {
      title: 'WAN 速率估算', unit: 'Mbps', zero: true,
      series: [
        { key: 'wan_tx_mbps', label: 'TX', color: '#2563eb' },
        { key: 'wan_rx_mbps', label: 'RX', color: '#d97706' }
      ]
    },
    temp: {
      title: '芯片最高温度', unit: '℃', zero: false,
      series: [{ key: 'chip_temp_max', label: '温度', color: '#dc2626' }]
    }
  };
  var REG_TEXT = { 0: '未注册', 1: '已注册', 2: '搜网中', 3: '拒绝', 4: '未知', 5: '漫游' };

  var state = {
    inited: false,
    loading: false,
    importing: false,
    pollTimer: null,
    batches: [],
    batch: null,
    events: [],
    filtered: [],
    display: [],
    stats: null,
    metrics: {},
    truncated: false,
    at: [],
    bookmarks: [],
    bookmarkByEvent: {},
    levels: { err: true, warning: true, notice: true, info: true, debug: true, unknown: true },
    host: '',
    proc: '',
    q: '',
    issueMode: false,
    from: null,
    to: null,
    hlTerms: [],
    hlRe: null,
    selectedId: null,
    detailType: 'event',
    selectedAt: null,
    chart: 'rsrp',
    chartRange: 0,
    hoverX: null,
    chartGeom: null,
    scrollLock: 0,
    renderReq: false,
    live: {
      running: false, batchId: null, bindIp: '0.0.0.0', port: 5515,
      status: null, addresses: [], pollTimer: null, refreshTimer: null,
      atSeq: 0, eventIds: {}
    },
    backfill: { running: false, status: null, pollTimer: null },
    replay: {
      active: false, playing: false, cursor: 0,
      start: 0, end: 0, speed: 60, follow: true, timer: null
    }
  };

  /* ================================================================
     基础工具
     ================================================================ */
  function $(id) { return document.getElementById(id); }

  function esc(text) {
    return String(text == null ? '' : text)
      .replace(/&/g, '&amp;')
      .replace(/</g, '&lt;')
      .replace(/>/g, '&gt;')
      .replace(/"/g, '&quot;')
      .replace(/'/g, '&#39;');
  }

  function escRe(text) {
    return String(text).replace(/[.*+?^${}()|[\]\\]/g, '\\$&');
  }

  function parseTs(text) {
    if (!text) return 0;
    var t = Date.parse(String(text).replace(' ', 'T'));
    return isNaN(t) ? 0 : t;
  }

  function pad2(n) { return n < 10 ? '0' + n : '' + n; }

  function fmtTime(ts, withDate) {
    if (!ts) return '—';
    var d = new Date(ts);
    if (isNaN(d.getTime())) return '—';
    var s = pad2(d.getHours()) + ':' + pad2(d.getMinutes()) + ':' + pad2(d.getSeconds());
    return withDate ? (pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) + ' ' + s) : s;
  }

  function fmtLocalInput(ts) {
    if (!ts) return '';
    var d = new Date(ts);
    if (isNaN(d.getTime())) return '';
    return d.getFullYear() + '-' + pad2(d.getMonth() + 1) + '-' + pad2(d.getDate()) +
      'T' + pad2(d.getHours()) + ':' + pad2(d.getMinutes());
  }

  function fmtNum(v, digits) {
    if (v == null || !isFinite(v)) return '—';
    return Number(v).toFixed(digits == null ? 1 : digits);
  }

  function clamp(v, a, b) { return v < a ? a : (v > b ? b : v); }

  function api(path, opts) {
    return fetch(API + path, opts).then(function (r) {
      return r.json().catch(function () { return null; }).then(function (d) {
        if (!r.ok) {
          throw new Error((d && d.detail) ? String(d.detail) : ('HTTP ' + r.status));
        }
        return d;
      });
    });
  }

  function toast(msg, kind) {
    var el = document.createElement('div');
    el.className = 'log-toast' + (kind ? ' ' + kind : '');
    el.textContent = msg;
    document.body.appendChild(el);
    setTimeout(function () { el.classList.add('out'); }, 2200);
    setTimeout(function () { el.remove(); }, 2600);
  }

  function debounce(fn, ms) {
    var t = null;
    return function () {
      var args = arguments, self = this;
      clearTimeout(t);
      t = setTimeout(function () { fn.apply(self, args); }, ms);
    };
  }

  /* ================================================================
     批次与加载
     ================================================================ */
  function loadBatches(selectId) {
    return api('/batches').then(function (data) {
      state.batches = (data && data.batches) || [];
      renderBatchOptions(selectId);
      if (!state.batches.length) {
        clearBatch();
        setImportStatus('离线模式 · 尚未导入', '');
        return;
      }
      var id = selectId;
      if (id == null && state.live.running && state.live.batchId) {
        id = state.live.batchId;
      }
      if (id == null && state.backfill.running && state.backfill.status &&
          state.backfill.status.batch_id) {
        id = state.backfill.status.batch_id;
      }
      if (id == null) {
        for (var i = 0; i < state.batches.length; i++) {
          if (state.batches[i].status === 'done' || state.batches[i].status === 'live') {
            id = state.batches[i].id;
            break;
          }
        }
      }
      if (id == null) id = state.batches[0].id;
      if (id != null) {
        $('logBatch').value = String(id);
        loadBatch(id);
      }
    }).catch(function (e) {
      setImportStatus('读取批次失败: ' + e.message, 'err');
    });
  }

  function renderBatchOptions(selectId) {
    var sel = $('logBatch');
    if (!state.batches.length) {
      sel.innerHTML = '<option value="">无批次</option>';
      sel.disabled = true;
      return;
    }
    sel.disabled = false;
    var html = '';
    for (var i = 0; i < state.batches.length; i++) {
      var b = state.batches[i];
      var tag;
      if (b.status === 'live') tag = '实时 · ' + (b.unique_count || 0).toLocaleString() + ' 条';
      else if (b.status === 'done') tag = (b.unique_count || 0).toLocaleString() + ' 条';
      else if (b.status === 'error') tag = '失败';
      else tag = '导入 ' + (b.progress || 0) + '%';
      html += '<option value="' + b.id + '">' + esc(b.name) + ' · ' + tag + '</option>';
    }
    sel.innerHTML = html;
    if (selectId != null) sel.value = String(selectId);
  }

  function clearBatch() {
    state.batch = null;
    state.events = [];
    state.filtered = [];
    state.display = [];
    state.stats = null;
    state.metrics = {};
    state.truncated = false;
    state.at = [];
    state.bookmarks = [];
    state.bookmarkByEvent = {};
    state.live.eventIds = {};
    state.selectedId = null;
    state.selectedAt = null;
    state.replay.active = false;
    state.replay.cursor = 0;
    state.replay.start = 0;
    state.replay.end = 0;
    state.levels = { err: true, warning: true, notice: true, info: true, debug: true, unknown: true };
    state.host = '';
    state.proc = '';
    state.q = '';
    state.issueMode = false;
    $('logLevels').innerHTML = '';
    $('logHost').innerHTML = '<option value="">全部</option>';
    $('logProc').innerHTML = '<option value="">全部</option>';
    $('logSearch').value = '';
    $('logRows').innerHTML = '';
    $('btnLogDelete').disabled = true;
    $('logProgressWrap').hidden = true;
    $('logCount').textContent = '0 条';
    $('logHint').textContent = '导入 syslog.tar.gz 开始';
    renderBookmarks();
    renderAt();
    drawChart();
    updateEmpty();
    updateReplay();
  }

  function loadBatch(id) {
    id = Number(id);
    if (!id) return;
    var summary = null;
    for (var i = 0; i < state.batches.length; i++) {
      if (Number(state.batches[i].id) === id) { summary = state.batches[i]; break; }
    }
    if (summary && summary.status !== 'done' && summary.status !== 'live') {
      if (summary.status === 'error') {
        setImportStatus('导入失败: ' + (summary.message || '未知错误'), 'err');
      } else {
        setImportStatus('导入中 ' + (summary.progress || 0) + '% · ' + (summary.message || ''), '');
        pollImport(id);
      }
      return;
    }

    state.loading = true;
    $('logHint').textContent = '正在加载日志…';
    setImportStatus('正在加载…', '');
    api('/batches/' + id + '/snapshot?limit=' + MAX_RENDER).then(function (data) {
      state.batch = data.batch;
      state.events = data.events || [];
      state.stats = data.stats || { total: 0, levels: {}, procs: [], hosts: [] };
      state.metrics = prepareMetrics(data.metrics || {});
      state.truncated = !!data.truncated;
      state.at = data.at || [];
      state.bookmarks = data.bookmarks || [];
      state.bookmarkByEvent = {};
      state.live.eventIds = {};
      for (var ei = 0; ei < state.events.length; ei++) {
        state.live.eventIds[state.events[ei].id] = 1;
      }
      for (var i = 0; i < state.bookmarks.length; i++) {
        state.bookmarkByEvent[state.bookmarks[i].event_id] = state.bookmarks[i];
      }
      state.selectedId = null;
      state.selectedAt = null;
      state.detailType = 'event';

      // 默认选事件最多的主机；曲线和日志同时过滤，避免两台设备混在一起
      var hosts = (state.stats.hosts || []).filter(function (x) { return x.name; });
      state.host = hosts.length ? hosts[0].name : '';
      state.proc = '';
      state.q = '';
      state.issueMode = false;
      state.from = null;
      state.to = null;
      state.levels = { err: true, warning: true, notice: true, info: true, debug: true, unknown: true };
      $('logSearch').value = '';
      $('logFrom').value = '';
      $('logTo').value = '';
      renderHostOptions();
      renderProcOptions();
      renderLevelChips();
      syncPreset('');

      var first = parseTs(state.batch.first_ts) || (state.events.length ? parseTs(state.events[0].ts) : 0);
      var last = parseTs(state.batch.last_ts) || (state.events.length ? parseTs(state.events[state.events.length - 1].ts) : 0);
      if (state.batch.status === 'live') {
        state.live.batchId = state.batch.id;
        if (!first || !last) {
          first = last = Date.now();
        }
      }
      state.replay.start = first;
      state.replay.end = last;
      state.replay.cursor = last;
      state.replay.active = false;
      state.replay.playing = false;
      stopReplayTimer();

      applyFilters(true);
      renderBookmarks();
      renderAt();
      updateReplay();
      drawChart();
      setImportStatus(
        (state.batch.status === 'live' ? '实时监听中' :
          (state.batch.status === 'done' ? '已加载' : '导入中')) + ' · ' +
        (state.batch.name || '') + ' · ' + (state.events.length).toLocaleString() + ' 条' +
        (state.truncated ? '（已截断）' : ''),
        'ok'
      );
      $('btnLogDelete').disabled = false;
      state.loading = false;
    }).catch(function (e) {
      state.loading = false;
      setImportStatus('加载失败: ' + e.message, 'err');
      toast('加载失败: ' + e.message, 'err');
    });
  }

  function setImportStatus(text, cls) {
    var el = $('logImportStatus');
    el.textContent = text || '';
    el.className = 'log-import' + (cls ? ' ' + cls : '');
  }

  function setImporting(on) {
    state.importing = on;
    $('btnLogImport').disabled = on;
    $('btnLogDelete').disabled = on;
    $('logBatch').disabled = on || !state.batches.length;
    $('btnLogEmptyImport').disabled = on;
  }

  /* ================================================================
     实时接收
     ================================================================ */
  function loadLiveInterfaces() {
    return api('/interfaces').then(function (d) {
      state.live.addresses = (d && d.addresses) || ['0.0.0.0'];
      var list = $('logLiveBindList');
      var html = '';
      for (var i = 0; i < state.live.addresses.length; i++) {
        var addr = state.live.addresses[i];
        html += '<option value="' + esc(addr) + '">' +
          (addr === '0.0.0.0' ? '0.0.0.0（全部网卡）' : esc(addr)) + '</option>';
      }
      list.innerHTML = html;
      var saved = '';
      var savedPort = '';
      try {
        saved = localStorage.getItem('cpe_live_bind') || '';
        savedPort = localStorage.getItem('cpe_live_port_v3') || '';
      } catch (e) {}
      var bind = saved || state.live.bindIp || '0.0.0.0';
      $('logLiveBind').value = bind;
      state.live.bindIp = bind;
      if (savedPort) $('logLivePort').value = savedPort;
    }).catch(function () {
      $('logLiveBindList').innerHTML =
        '<option value="0.0.0.0">0.0.0.0（全部网卡）</option>';
    });
  }

  function loadLiveStatus() {
    return api('/live/status').then(function (d) {
      applyLiveStatus(d || {});
    }).catch(function () {
      renderLiveStatus({ running: false, error: '' });
    });
  }

  function liveDisplayIp(st) {
    var ip = (st && st.bind_ip) || state.live.bindIp || '';
    if (ip && ip !== '0.0.0.0') return ip;
    for (var i = 0; i < state.live.addresses.length; i++) {
      var a = state.live.addresses[i];
      if (a && a !== '0.0.0.0' && a !== '127.0.0.1') return a;
    }
    return '本机 IP';
  }

  function renderLiveStatus(st) {
    st = st || {};
    var running = !!st.running;
    state.live.running = running;
    if (st.batch_id) state.live.batchId = st.batch_id;
    if (st.bind_ip) state.live.bindIp = st.bind_ip;
    if (st.port) state.live.port = st.port;

    $('logLiveDot').className = 'log-live-dot' +
      (running ? ' on' : (st.error ? ' err' : ''));
    $('btnLiveStart').disabled = running;
    $('btnLiveStop').disabled = !running;
    $('logLiveBind').disabled = running;
    $('logLivePort').disabled = running;
    $('logLiveStatus').className = 'log-live-status' +
      (running ? ' on' : (st.error ? ' err' : ''));
    if (running) {
      $('logLiveStatus').textContent =
        '监听中 · 收包 ' + (st.packets || 0) + ' · 日志 ' + (st.events || 0);
    } else if (st.error) {
      $('logLiveStatus').textContent = '失败：' + st.error;
    } else {
      $('logLiveStatus').textContent = '未启动';
    }
    var display = st;
    if (!running) {
      var bindVal = $('logLiveBind').value;
      var portVal = parseInt($('logLivePort').value, 10) || state.live.port;
      if (bindVal) display = { bind_ip: bindVal, port: portVal };
    }
    $('logLiveHint').textContent =
      '在 CPE 远程日志服务器填 ' + liveDisplayIp(display) + ':' +
      (display.port || state.live.port) + '（UDP/TCP）';
  }

  function applyLiveStatus(st) {
    var wasRunning = state.live.running;
    state.live.status = st || {};
    renderLiveStatus(st);
    if (state.live.running) {
      startLivePoll();
    } else {
      stopLivePoll();
      if (wasRunning && state.batch && state.batch.status === 'live') {
        loadBatches(state.batch.id);
      }
    }
  }

  function startLivePoll() {
    if (state.live.pollTimer) return;
    state.live.pollTimer = setInterval(function () {
      api('/live/status').then(function (d) {
        applyLiveStatus(d || {});
      }).catch(function () {});
    }, 1000);
  }

  function stopLivePoll() {
    if (state.live.pollTimer) {
      clearInterval(state.live.pollTimer);
      state.live.pollTimer = null;
    }
  }

  function startLive() {
    if (state.live.running) return;
    var bindIp = $('logLiveBind').value || '0.0.0.0';
    bindIp = String(bindIp).trim() || '0.0.0.0';
    if (!/^\d{1,3}(\.\d{1,3}){3}$/.test(bindIp)) {
      toast('监听 IP 格式不正确，请填本机 IPv4 地址', 'err');
      return;
    }
    var port = parseInt($('logLivePort').value, 10) || 5515;
    if (port < 1 || port > 65535) {
      toast('端口必须在 1-65535 之间', 'err');
      return;
    }
    try {
      localStorage.setItem('cpe_live_bind', bindIp);
      localStorage.setItem('cpe_live_port_v3', String(port));
    } catch (e) {}
    $('btnLiveStart').disabled = true;
    $('btnLiveStop').disabled = true;
    $('logLiveStatus').textContent = '正在启动监听…';
    api('/live/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ bind_ip: bindIp, port: port })
    }).then(function (d) {
      state.live.batchId = d.batch_id;
      applyLiveStatus(d.status || { running: true, batch_id: d.batch_id });
      loadBatches(d.batch_id);
      toast('实时监听已启动', 'ok');
    }).catch(function (e) {
      renderLiveStatus({ running: false, error: e.message });
      toast('启动监听失败: ' + e.message, 'err');
    });
  }

  function stopLive() {
    if (!state.live.running) return;
    $('btnLiveStop').disabled = true;
    $('logLiveStatus').textContent = '正在停止…';
    api('/live/stop', { method: 'POST' }).then(function (d) {
      applyLiveStatus(d.status || { running: false });
      toast('实时监听已停止', 'ok');
    }).catch(function (e) {
      toast('停止监听失败: ' + e.message, 'err');
      $('btnLiveStop').disabled = false;
    });
  }

  function appendMetricPoint(m) {
    if (!m || m.ts == null || !m.kind) return;
    var host = m.host || '';
    if (!state.metrics[host]) state.metrics[host] = {};
    var item = state.metrics[host][m.kind];
    if (!item) item = state.metrics[host][m.kind] = { unit: m.unit || '', pts: [] };
    item.pts.push({ t: parseTs(m.ts), v: Number(m.value) });
    if (item.pts.length > 5000) item.pts.splice(0, item.pts.length - 5000);
  }

  function bumpLiveStats(e) {
    var stats = state.stats;
    if (!stats) return;
    var lv = e.level || '';
    stats.levels = stats.levels || {};
    stats.levels[lv] = (stats.levels[lv] || 0) + 1;
    var host = e.host || '';
    var proc = e.proc || '';
    stats.hosts = stats.hosts || [];
    stats.procs = stats.procs || [];
    var h = null, p = null, i;
    for (i = 0; i < stats.hosts.length; i++) {
      if (stats.hosts[i].name === host) { h = stats.hosts[i]; break; }
    }
    if (h) h.count++;
    else stats.hosts.push({ name: host, count: 1 });
    for (i = 0; i < stats.procs.length; i++) {
      if (stats.procs[i].name === proc) { p = stats.procs[i]; break; }
    }
    if (p) p.count++;
    else stats.procs.push({ name: proc, count: 1 });
    state.live.statsDirty = true;
  }

  function scheduleLiveRefresh() {
    if (state.live.refreshTimer) return;
    state.live.refreshTimer = setTimeout(function () {
      state.live.refreshTimer = null;
      var list = $('logList');
      var wasBottom = list.scrollTop + list.clientHeight >= list.scrollHeight - 8;
      if (state.live.statsDirty) {
        state.live.statsDirty = false;
        var hostVal = $('logHost').value;
        var procVal = $('logProc').value;
        renderLevelChips();
        renderHostOptions();
        renderProcOptions();
        $('logHost').value = hostVal;
        $('logProc').value = procVal;
      }
      if (state.batch) {
        for (var bi = 0; bi < state.batches.length; bi++) {
          if (Number(state.batches[bi].id) === Number(state.batch.id)) {
            state.batches[bi].unique_count = state.batch.unique_count;
            state.batches[bi].metric_count = state.batch.metric_count;
            state.batches[bi].at_count = state.batch.at_count;
            state.batches[bi].status = state.batch.status;
            break;
          }
        }
        renderBatchOptions(state.batch.id);
      }
      applyFilters(false);
      renderAt();
      updateReplay();
      drawChart();
      if (state.replay.follow && (!state.replay.active || wasBottom)) {
        scrollToBottom();
      }
    }, 120);
  }

  function appendLiveData(d) {
    if (!state.batch || !d || Number(d.batch_id) !== Number(state.batch.id)) return;
    var events = d.events || [];
    var added = false;
    for (var i = 0; i < events.length; i++) {
      var e = events[i];
      if (state.live.eventIds[e.id]) continue;
      state.live.eventIds[e.id] = 1;
      state.events.push(e);
      bumpLiveStats(e);
      added = true;
    }
    if (added) {
      state.events.sort(function (a, b) {
        return (a.ts || '').localeCompare(b.ts || '') || (a.id - b.id);
      });
    }
    var metrics = d.metrics || [];
    for (var mi = 0; mi < metrics.length; mi++) appendMetricPoint(metrics[mi]);
    var ats = d.at || [];
    for (var ai = 0; ai < ats.length; ai++) {
      var a = ats[ai];
      a.id = 'live-' + (++state.live.atSeq);
      state.at.unshift(a);
    }
    if (state.at.length > 5000) state.at.length = 5000;

    var st = d.status || {};
    if (st.last_ts) {
      state.batch.last_ts = st.last_ts;
      var t = parseTs(st.last_ts);
      if (t && t > state.replay.end) {
        state.replay.end = t;
        if (!state.replay.active) state.replay.cursor = t;
      }
      if (t && (!state.replay.start || t < state.replay.start)) {
        state.replay.start = t;
      }
    }
    if (st.events != null) state.batch.unique_count = st.events;
    if (st.metrics != null) state.batch.metric_count = st.metrics;
    if (st.at != null) state.batch.at_count = st.at;
    if (st.packets != null) state.batch.total = st.packets;
    if (d.source !== 'backfill') {
      state.live.status = st;
      renderLiveStatus(st);
    }
    scheduleLiveRefresh();
  }

  function onSyslogEvent(ev) {
    var msg = ev && ev.detail;
    if (!msg) return;
    if (msg.type === 'syslog_status') {
      applyLiveStatus(msg.data || {});
      return;
    }
    if (msg.type === 'syslog_backfill') {
      renderBackfillStatus(msg.data || {});
      return;
    }
    if (msg.type === 'syslog') appendLiveData(msg.data || {});
  }

  /* ================================================================
     CPE 自动配置 + HTTP 补漏
     ================================================================ */
  function renderBackfillStatus(st) {
    st = st || {};
    state.backfill.status = st;
    state.backfill.running = !!st.running;
    var el = $('logBackfillStatus');
    $('btnBackfillStop').hidden = !state.backfill.running;
    el.className = 'log-live-status' + (st.running ? ' on' : (st.error ? ' err' : ''));
    if (st.running) {
      el.textContent = '补漏中 · 上次 +' + (st.last_new || 0) + ' 行' +
        (st.failures ? ' · 失败 ' + st.failures : '');
    } else if (st.error) {
      el.textContent = '补漏失败';
    } else {
      el.textContent = '补漏未启动';
    }
  }

  function loadBackfillStatus() {
    return api('/backfill/status').then(function (d) {
      renderBackfillStatus(d || {});
    }).catch(function () {
      renderBackfillStatus({ running: false });
    });
  }

  function stopBackfill() {
    api('/backfill/stop', { method: 'POST' }).then(function (d) {
      renderBackfillStatus(d.status || { running: false });
      toast('HTTP 补漏已停止');
    }).catch(function (e) {
      toast('停止补漏失败: ' + e.message, 'err');
    });
  }

  function openAutoModal() {
    $('logAutoModal').hidden = false;
    $('autoHint').textContent =
      '使用上方「日志服务器」IP/端口；同一个 IP 会写进 CPE 远程日志。';
    api('/cpe/config').then(function (d) {
      if (d) {
        if (!$('autoHost').value) $('autoHost').value = d.host || '';
        if (!$('autoUser').value) $('autoUser').value = d.username || 'admin';
        if (!d.has_password) {
          $('autoHint').textContent =
            '路测页还没有保存 CPE 密码，请在下面填一次设备登录密码。';
        }
      }
    }).catch(function () {});
  }

  function closeAutoModal() {
    $('logAutoModal').hidden = true;
    $('btnAutoRun').disabled = false;
  }

  function ensureLiveStarted() {
    if (state.live.running) {
      var existing = state.live.batchId ||
        ((state.batch && state.batch.status === 'live') ? state.batch.id : null);
      if (existing) {
        state.live.batchId = existing;
        return Promise.resolve({
          batch_id: existing,
          status: state.live.status || { running: true }
        });
      }
      return Promise.reject(new Error('实时监听已在运行，但当前批次未加载，请刷新后重试'));
    }
    var bindIp = $('logLiveBind').value || '0.0.0.0';
    var port = parseInt($('logLivePort').value, 10) || 5515;
    $('btnLiveStart').disabled = true;
    return api('/live/start', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ bind_ip: bindIp, port: port, name: '自动配置 ' + (port) })
    }).then(function (d) {
      state.live.batchId = d.batch_id;
      applyLiveStatus(d.status || { running: true, batch_id: d.batch_id });
      return d;
    });
  }

  function runAutoConfig() {
    var host = ($('autoHost').value || '').trim();
    var user = ($('autoUser').value || '').trim() || 'admin';
    var pass = $('autoPass').value || '';
    if (!host) {
      toast('请填写 CPE IP', 'err');
      return;
    }
    var bindIp = $('logLiveBind').value || '0.0.0.0';
    var port = parseInt($('logLivePort').value, 10) || 5515;
    var wantBackfill = $('autoBackfill').checked;
    $('btnAutoRun').disabled = true;
    $('autoHint').textContent = '正在启动监听并登录 CPE…';

    var started = null;
    ensureLiveStarted().then(function (liveResult) {
      started = liveResult;
      $('autoHint').textContent = '正在写 CPE 远程日志配置…';
      return api('/live/autoconfig', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          host: host, username: user, password: pass,
          bind_ip: bindIp, server_ip: bindIp,
          port: port, protocol: 'UDP'
        })
      });
    }).then(function (cfg) {
      var msg = (cfg && cfg.message) || '自动配置完成';
      if (cfg && cfg.ok) {
        toast('已配置 CPE：' + (cfg.server || '') + ':' + (cfg.port || port), 'ok');
      } else {
        toast('CPE 配置未确认：' + msg, 'err');
      }
      if (wantBackfill) {
        $('autoHint').textContent = '正在启动 HTTP 补漏…';
        return api('/backfill/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            host: host, username: user, password: pass,
            interval: 30, batch_id: started ? started.batch_id : null
          })
        }).then(function (bf) {
          renderBackfillStatus(bf.status || { running: true });
          return cfg;
        }).catch(function (e) {
          toast('HTTP 补漏启动失败：' + e.message, 'err');
          return cfg;
        });
      }
      return cfg;
    }).then(function (cfg) {
      $('autoPass').value = '';
      closeAutoModal();
      if (started && started.batch_id) loadBatches(started.batch_id);
      if (cfg && cfg.ok) {
        setImportStatus('已自动配置 CPE · 等待日志', 'ok');
      } else if (cfg) {
        setImportStatus('已启动监听/补漏；CPE 配置需确认', '');
      }
    }).catch(function (e) {
      $('autoHint').textContent = '失败：' + e.message;
      toast('自动配置失败：' + e.message, 'err');
      $('btnAutoRun').disabled = false;
      // 即使自动配置失败，若监听已启动，也允许 HTTP 补漏单独工作
      if (wantBackfill) {
        api('/backfill/start', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({
            host: host, username: user, password: pass,
            interval: 30, batch_id: started ? started.batch_id : null
          })
        }).then(function (bf) {
          renderBackfillStatus(bf.status || { running: true });
          closeAutoModal();
          if (bf.batch_id) loadBatches(bf.batch_id);
        }).catch(function () {});
      }
    });
  }

  /* ================================================================
     日志存储目录
     ================================================================ */
  function openStorageModal() {
    $('logStorageModal').hidden = false;
    $('storageHint').textContent = '';
    api('/storage').then(function (d) {
      $('storageCurrent').textContent = '当前：' + (d.dir || '—');
      $('storagePath').value = d.dir || '';
    }).catch(function (e) {
      $('storageCurrent').textContent = '读取失败：' + e.message;
    });
  }

  function closeStorageModal() {
    $('logStorageModal').hidden = true;
  }

  function browseStorageDir() {
    var api = window.pywebview && window.pywebview.api;
    var hint = $('storageBrowseHint');
    if (!api || !api.choose_directory) {
      hint.textContent = '当前为浏览器模式，请手动输入目录路径';
      return;
    }
    hint.textContent = '正在打开目录选择框…';
    api.choose_directory().then(function (r) {
      if (!r || r.canceled) {
        hint.textContent = '';
        return;
      }
      if (!r.ok) {
        hint.textContent = '打开失败：' + (r.error || '未知错误');
        return;
      }
      $('storagePath').value = r.path || '';
      hint.textContent = '';
    }).catch(function (e) {
      hint.textContent = '打开失败：' + e.message;
    });
  }

  function saveStorage() {
    var path = ($('storagePath').value || '').trim();
    if (!path) {
      toast('请填写目录', 'err');
      return;
    }
    $('btnStorageSave').disabled = true;
    api('/storage', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: path })
    }).then(function (d) {
      $('storageHint').textContent = (d.message || '已保存') + '（重启后生效）';
      $('storageCurrent').textContent = '当前运行目录：' + (d.db_path || '');
      toast('存储路径已保存，重启软件后生效', 'ok');
      $('btnStorageSave').disabled = false;
    }).catch(function (e) {
      $('storageHint').textContent = '保存失败：' + e.message;
      $('btnStorageSave').disabled = false;
    });
  }

  function resetStorage() {
    api('/storage/reset', { method: 'POST' }).then(function (d) {
      $('storageHint').textContent = (d.message || '已恢复默认') + '（重启后生效）';
      $('storageCurrent').textContent = '默认目录：' + (d.dir || '—');
      toast('已恢复默认存储路径，重启后生效', 'ok');
    }).catch(function (e) {
      $('storageHint').textContent = '恢复失败：' + e.message;
    });
  }

  /* ================================================================
     导出日志批次
     ================================================================ */
  function currentBatchId() {
    if (state.batch && state.batch.id != null) return state.batch.id;
    var sel = $('logBatch');
    var v = parseInt(sel.value, 10);
    return isFinite(v) ? v : null;
  }

  function exportBatch(format) {
    var id = currentBatchId();
    if (id == null) { toast('还没有可导出的日志批次', 'err'); return; }
    format = format || 'txt';
    var desktopApi = window.pywebview && window.pywebview.api;
    var suffix = format === 'xlsx' ? '.xlsx' : '.txt';
    var filename = 'syslog_batch_' + id + suffix;

    // 桌面窗口：弹系统「另存为」拿路径，后端直接落盘
    if (desktopApi && desktopApi.choose_save_path) {
      desktopApi.choose_save_path(filename).then(function (r) {
        if (!r || r.canceled) return;
        if (!r.ok) { toast('保存失败：' + (r.error || '未知错误'), 'err'); return; }
        var savePath = r.path || '';
        if (savePath && suffix && !savePath.toLowerCase().endsWith(suffix)) {
          savePath += suffix;
        }
        api('/batches/' + id + '/export-path', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ path: savePath, format: format })
        }).then(function (d) {
          toast('已导出 ' + (d.total || 0) + ' 条日志 → ' + (d.path || savePath), 'ok');
        }).catch(function (e) { toast('导出失败：' + e.message, 'err'); });
      }).catch(function () { toast('打开保存对话框失败', 'err'); });
      return;
    }

    // 浏览器：直接下载
    var url = API + '/batches/' + id + '/export?format=' + format;
    var a = document.createElement('a');
    a.href = url;
    a.download = filename;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    toast('已开始导出 ' + filename, 'ok');
  }

  /* ================================================================
     导入
     ================================================================ */
  function triggerImport() {
    if (state.importing) return;
    var desktopApi = window.pywebview && window.pywebview.api;
    if (desktopApi && desktopApi.choose_open_path) {
      desktopApi.choose_open_path(['日志包 (*.gz;*.tgz;*.tar;*.log;*.txt)', '所有文件 (*.*)']).then(function (r) {
        if (!r || r.canceled) return;
        if (!r.ok) { toast('打开失败：' + (r.error || '未知错误'), 'err'); return; }
        startImportByPath(r.path);
      }).catch(function () { toast('打开失败', 'err'); });
      return;
    }
    $('logFile').click();
  }

  function startImportByPath(path) {
    if (!path || state.importing) return;
    setImporting(true);
    $('logProgressWrap').hidden = false;
    $('logProgress').style.width = '2%';
    var name = (path || '').split('/').pop().split('\\').pop() || path;
    setImportStatus('正在导入 ' + name + '…', '');

    api('/import-path', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ path: path })
    })
      .then(function (d) {
        if (!d || !d.batch_id) throw new Error('服务端没有返回批次号');
        setImportStatus('已提交，正在解析…', '');
        pollImport(d.batch_id);
      })
      .catch(function (e) {
        setImporting(false);
        $('logProgressWrap').hidden = true;
        setImportStatus('导入失败: ' + e.message, 'err');
        toast('导入失败: ' + e.message, 'err');
      });
  }

  function uploadFile(file) {
    if (!file || state.importing) return;
    var fd = new FormData();
    fd.append('file', file, file.name);
    setImporting(true);
    $('logProgressWrap').hidden = false;
    $('logProgress').style.width = '2%';
    setImportStatus('正在上传 ' + file.name + '…', '');

    fetch(API + '/import', { method: 'POST', body: fd })
      .then(function (r) {
        return r.json().catch(function () { return null; }).then(function (d) {
          if (!r.ok) throw new Error((d && d.detail) || ('HTTP ' + r.status));
          return d;
        });
      })
      .then(function (d) {
        if (!d || !d.batch_id) throw new Error('服务端没有返回批次号');
        setImportStatus('已上传，正在解析…', '');
        pollImport(d.batch_id);
      })
      .catch(function (e) {
        setImporting(false);
        $('logProgressWrap').hidden = true;
        setImportStatus('导入失败: ' + e.message, 'err');
        toast('导入失败: ' + e.message, 'err');
      });
  }

  function pollImport(id) {
    if (state.pollTimer) clearTimeout(state.pollTimer);
    state.pollTimer = null;
    setImporting(true);
    $('logProgressWrap').hidden = false;

    function step() {
      api('/batches/' + id).then(function (d) {
        var b = d.batch;
        if (!b) throw new Error('批次不存在');
        $('logProgress').style.width = Math.max(2, b.progress || 0) + '%';
        if (b.status === 'done') {
          setImporting(false);
          $('logProgressWrap').hidden = true;
          setImportStatus('导入完成 · ' + (b.name || '') + ' · ' + (b.unique_count || 0).toLocaleString() + ' 条', 'ok');
          toast('日志导入完成', 'ok');
          state.pollTimer = null;
          loadBatches(id);
          return;
        }
        if (b.status === 'error') {
          setImporting(false);
          $('logProgressWrap').hidden = true;
          setImportStatus('导入失败: ' + (b.message || '未知错误'), 'err');
          toast('导入失败: ' + (b.message || '未知错误'), 'err');
          state.pollTimer = null;
          loadBatches(id);
          return;
        }
        setImportStatus((b.message || '导入中') + ' · ' + (b.progress || 0) + '%', '');
        state.pollTimer = setTimeout(step, 500);
      }).catch(function (e) {
        state.pollTimer = setTimeout(step, 1000);
        setImportStatus('查询导入状态失败，重试中…', 'err');
      });
    }
    step();
  }

  function deleteBatch() {
    if (!state.batch || state.importing) return;
    if (!confirm('删除批次「' + (state.batch.name || '') + '」及其收藏？原始日志文件不会被删除。')) return;
    var id = state.batch.id;
    api('/batches/' + id, { method: 'DELETE' }).then(function (d) {
      toast('已删除批次', 'ok');
      state.batch = null;
      // 后端删除时若停了监听/补漏，同步前端状态，避免按钮仍显示“监听中”
      if (d && d.stopped_live) {
        applyLiveStatus({ running: false });
        toast('已停止该批次的实时监听', '');
      }
      if (d && d.stopped_backfill) {
        renderBackfillStatus({ running: false });
        toast('已停止该批次的 HTTP 补漏', '');
      }
      loadBatches();
    }).catch(function (e) {
      toast('删除失败: ' + e.message, 'err');
    });
  }

  /* ================================================================
     筛选与列表
     ================================================================ */
  function renderHostOptions() {
    var sel = $('logHost');
    var hosts = (state.stats && state.stats.hosts) || [];
    var html = '<option value="">全部</option>';
    for (var i = 0; i < hosts.length; i++) {
      if (!hosts[i].name) continue;
      html += '<option value="' + esc(hosts[i].name) + '">' + esc(hosts[i].name) +
        ' · ' + (hosts[i].count || 0).toLocaleString() + '</option>';
    }
    sel.innerHTML = html;
    sel.value = state.host || '';
  }

  function renderProcOptions() {
    var sel = $('logProc');
    var procs = (state.stats && state.stats.procs) || [];
    var html = '<option value="">全部</option>';
    for (var i = 0; i < procs.length; i++) {
      if (!procs[i].name) continue;
      html += '<option value="' + esc(procs[i].name) + '">' + esc(procs[i].name) +
        ' · ' + (procs[i].count || 0).toLocaleString() + '</option>';
    }
    sel.innerHTML = html;
    sel.value = state.proc || '';
  }

  function levelCount(level) {
    var levels = (state.stats && state.stats.levels) || {};
    return level === 'unknown' ? (levels[''] || 0) : (levels[level] || 0);
  }

  function renderLevelChips() {
    var box = $('logLevels');
    var html = '';
    for (var i = 0; i < LEVELS.length; i++) {
      var lv = LEVELS[i];
      html += '<button data-level="' + lv + '"' + (state.levels[lv] ? ' class="active"' : '') + '>' +
        (LEVEL_LABEL[lv]) + '<span class="n">' + levelCount(lv).toLocaleString() + '</span></button>';
    }
    box.innerHTML = html;
  }

  function syncPreset(name) {
    var btns = $('logPresets').querySelectorAll('button');
    for (var i = 0; i < btns.length; i++) {
      btns[i].classList.toggle('active', btns[i].dataset.preset === name);
    }
  }

  function applyPreset(name) {
    state.issueMode = false;
    state.levels = { err: true, warning: true, notice: true, info: true, debug: true, unknown: true };
    state.q = '';
    state.proc = '';
    $('logSearch').value = '';
    $('logProc').value = '';
    if (name === 'all') {
      state.host = '';
      $('logHost').value = '';
    } else if (name === 'issue') {
      state.issueMode = true;
      state.levels = { err: true, warning: true, notice: true, info: false, debug: false, unknown: false };
      state.host = '';
      $('logHost').value = '';
    } else if (name === 'net') {
      state.q = 'reg';
      $('logSearch').value = 'reg';
    } else if (name === 'signal') {
      state.q = 'monsc';
      $('logSearch').value = 'monsc';
    } else if (name === 'dial') {
      state.q = 'ndis';
      $('logSearch').value = 'ndis';
    } else if (name === 'temp') {
      state.q = 'chiptemp';
      $('logSearch').value = 'chiptemp';
    }
    renderLevelChips();
    syncPreset(name);
    applyFilters(true);
    renderAt();
  }

  function hasFilters() {
    if (state.host || state.proc || state.q || state.from || state.to || state.issueMode) return true;
    for (var i = 0; i < LEVELS.length; i++) {
      if (!state.levels[LEVELS[i]]) return true;
    }
    return false;
  }

  function applyFilters(resetScroll) {
    if (!state.events.length) {
      state.filtered = [];
      state.display = [];
      renderList(resetScroll !== false);
      updateEmpty();
      updateChartHost();
      return;
    }
    var qTerms = state.q.trim().toLowerCase().split(/\s+/).filter(Boolean);
    var out = [];
    for (var i = 0; i < state.events.length; i++) {
      var e = state.events[i];
      var lv = e.level || 'unknown';
      if (state.issueMode) {
        if (!matchesIssue(e)) continue;
      } else if (!state.levels[lv]) {
        continue;
      }
      if (state.host && e.host !== state.host) continue;
      if (state.proc && e.proc !== state.proc) continue;
      if (state.from || state.to) {
        var t = parseTs(e.ts);
        if (state.from && t < state.from) continue;
        if (state.to && t > state.to) continue;
      }
      if (qTerms.length) {
        var hay = ((e.message || '') + ' ' + (e.proc || '') + ' ' + (e.at_cmd || '')).toLowerCase();
        var ok = true;
        for (var j = 0; j < qTerms.length; j++) {
          if (hay.indexOf(qTerms[j]) === -1) { ok = false; break; }
        }
        if (!ok) continue;
      }
      out.push(e);
    }
    state.filtered = out;
    $('btnLogClearFilters').hidden = !hasFilters();
    renderList(resetScroll !== false);
    updateEmpty();
    updateChartHost();
    drawChart();
  }

  function matchesIssue(e) {
    var lv = e.level || 'unknown';
    if (lv === 'err' || lv === 'warning' || lv === 'notice') return true;
    var text = (e.message || '') + ' ' + (e.proc || '');
    return /(静默|恢复|断链|failed|failure|error|timeout|refused|reset|异常)/i.test(text);
  }

  function updateChartHost() {
    // 主机筛选变化时，曲线也跟着换；选“全部”时用事件最多的主机
    var host = state.host || mainHost();
    if (host && state.metrics[host]) drawChart();
  }

  function mainHost() {
    var hosts = (state.stats && state.stats.hosts) || [];
    for (var i = 0; i < hosts.length; i++) if (hosts[i].name) return hosts[i].name;
    return state.events.length ? state.events[0].host : '';
  }

  function getDisplayEvents() {
    if (!state.replay.active) return state.filtered;
    var cutoff = state.replay.cursor;
    var arr = state.filtered;
    var lo = 0, hi = arr.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (parseTs(arr[mid].ts) <= cutoff) lo = mid + 1; else hi = mid;
    }
    return arr.slice(0, lo);
  }

  function renderList(force) {
    var list = $('logList');
    var rows = $('logRows');
    var display = getDisplayEvents();
    state.display = display;

    rows.style.height = Math.max(display.length * ROW_H, 1) + 'px';
    if (force) {
      list.scrollTop = 0;
    }
    if (!display.length) {
      rows.innerHTML = '';
      updateCount();
      updateEmpty();
      return;
    }
    if (state.replay.active && state.replay.follow) {
      list.scrollTop = list.scrollHeight;
      state.scrollLock = Date.now() + 120;
    }
    renderVisible();
    updateCount();
    updateEmpty();
  }

  function renderVisible() {
    var list = $('logList');
    var rows = $('logRows');
    var display = state.display || [];
    if (!display.length) {
      rows.innerHTML = '';
      return;
    }
    var start = Math.max(0, Math.floor(list.scrollTop / ROW_H) - 8);
    var end = Math.min(display.length, start + Math.ceil(list.clientHeight / ROW_H) + 16);
    var html = '';
    for (var i = start; i < end; i++) {
      html += rowHtml(display[i], i);
    }
    rows.innerHTML = html;
  }

  function rowHtml(e, index) {
    var lv = e.level || 'unknown';
    var selected = state.selectedId === e.id ? ' selected' : '';
    var star = state.bookmarkByEvent[e.id] ? '★' : '☆';
    var dir = (e.direction || '').toLowerCase();
    return '<div class="log-row lv-' + lv + selected + '" data-id="' + e.id +
      '" style="top:' + (index * ROW_H) + 'px">' +
      '<span class="log-time">' + fmtTime(parseTs(e.ts)) + '</span>' +
      '<span class="log-level lv-' + lv + '">' + (LEVEL_LABEL[lv] || lv) + '</span>' +
      '<span class="log-dir ' + dir + '">' + (e.direction || '') + '</span>' +
      '<span class="log-proc" title="' + esc(e.proc || '') + '">' + esc(e.proc || '') + '</span>' +
      '<span class="log-at" title="' + esc(e.at_cmd || '') + '">' + esc(e.at_cmd || '') + '</span>' +
      '<span class="log-msg" title="' + esc(e.message || '') + '">' + highlight(e.message || '') + '</span>' +
      '<button class="log-star' + (state.bookmarkByEvent[e.id] ? ' on' : '') +
      '" data-star="' + e.id + '" title="收藏">' + star + '</button>' +
      '</div>';
  }

  function highlight(text) {
    var s = String(text == null ? '' : text);
    if (!state.hlRe) return esc(s);
    var out = '', last = 0, m;
    state.hlRe.lastIndex = 0;
    while ((m = state.hlRe.exec(s)) !== null) {
      if (m[0].length === 0) { state.hlRe.lastIndex++; continue; }
      out += esc(s.slice(last, m.index));
      out += '<mark>' + esc(m[0]) + '</mark>';
      last = m.index + m[0].length;
    }
    out += esc(s.slice(last));
    return out;
  }

  function updateCount() {
    var display = state.display || [];
    var total = state.filtered.length;
    var all = state.events.length;
    var text = total.toLocaleString() + ' 条';
    if (total !== all) text += ' / ' + all.toLocaleString();
    if (state.truncated) text += '（仅前 3 万条）';
    if (state.batch && state.batch.status === 'live') text += ' · 实时';
    if (state.replay.active) text += ' · 已播放 ' + display.length.toLocaleString();
    $('logCount').textContent = text;

    if (!state.batch) {
      $('logHint').textContent = '导入 syslog.tar.gz 开始';
      return;
    }
    var hint = (state.batch.name || '') + ' · ' + fmtTime(state.replay.start, true) +
      ' → ' + fmtTime(state.replay.end, true);
    if (state.batch.status === 'live') {
      var live = state.live.status || {};
      hint = '实时 · ' + (live.packets || 0) + ' 包 · ' +
        (live.events || all) + ' 条 · 最后 ' +
        (live.last_packet ? fmtTime(parseTs(live.last_packet), true) : '等待报文');
    } else if (state.batch.status !== 'done') {
      hint += ' · ' + (state.batch.message || '导入中');
    }
    $('logHint').textContent = hint;
  }

  function updateEmpty() {
    var empty = $('logEmpty');
    var title = $('logEmptyTitle');
    var text = $('logEmptyText');
    var btn = $('btnLogEmptyImport');
    if (!state.batch) {
      empty.hidden = false;
      title.textContent = '还没有日志';
      text.innerHTML = '导入 <b>syslog.tar.gz</b> 或单个日志文件，开始诊断';
      btn.hidden = false;
      return;
    }
    if (state.display.length) {
      empty.hidden = true;
      return;
    }
    empty.hidden = false;
    btn.hidden = true;
    if (!state.filtered.length && state.events.length) {
      title.textContent = '没有匹配的日志';
      text.textContent = '调整级别、主机、进程、关键字或时间范围';
    } else if (state.replay.active) {
      title.textContent = '回放还没有到达第一条日志';
      text.textContent = '拖动下方时间轴，或点击播放';
    } else if (state.batch.status === 'live') {
      title.textContent = '实时监听中，等待 CPE 日志…';
      text.textContent = '在设备远程日志服务器填 ' +
        liveDisplayIp(state.live.status || {}) + ':' +
        ((state.live.status && state.live.status.port) || state.live.port) +
        '（UDP/TCP）';
    } else {
      title.textContent = '当前批次没有日志';
      text.textContent = '导入其他日志包，或检查文件格式';
    }
  }

  function scrollToBottom() {
    var list = $('logList');
    list.scrollTop = list.scrollHeight;
    state.scrollLock = Date.now() + 120;
    renderVisible();
  }

  function scrollToCursor() {
    if (!state.filtered.length) return;
    var cutoff = state.replay.cursor;
    var lo = 0, hi = state.filtered.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (parseTs(state.filtered[mid].ts) <= cutoff) lo = mid + 1; else hi = mid;
    }
    var idx = Math.max(0, lo - 1);
    var list = $('logList');
    list.scrollTop = Math.max(0, idx * ROW_H - list.clientHeight + ROW_H * 5);
    state.scrollLock = Date.now() + 120;
    renderVisible();
  }

  /* ================================================================
     详情与收藏
     ================================================================ */
  function findEvent(id) {
    for (var i = 0; i < state.events.length; i++) {
      if (Number(state.events[i].id) === Number(id)) return state.events[i];
    }
    return null;
  }

  function selectEvent(id) {
    var e = findEvent(id);
    if (!e) return;
    state.selectedId = e.id;
    state.selectedAt = null;
    state.detailType = 'event';
    switchTab('detail');
    renderList(false);
    renderDetail();
  }

  function selectAt(a) {
    state.selectedAt = a;
    state.selectedId = null;
    state.detailType = 'at';
    switchTab('detail');
    renderList(false);
    renderDetail();
  }

  function switchTab(name) {
    var tabs = $('logTabs').querySelectorAll('button');
    for (var i = 0; i < tabs.length; i++) {
      tabs[i].classList.toggle('active', tabs[i].dataset.tab === name);
    }
    $('logAtPane').hidden = name !== 'at';
    $('logDetailPane').hidden = name !== 'detail';
  }

  function renderDetail() {
    var detail = $('logDetail');
    var empty = $('logDetailEmpty');
    if (state.detailType === 'at' && state.selectedAt) {
      var a = state.selectedAt;
      empty.hidden = true;
      detail.hidden = false;
      $('logDetailMeta').innerHTML =
        '<span>' + fmtTime(parseTs(a.ts), true) + '</span>' +
        '<span>' + esc(a.host || '—') + '</span>' +
        '<span>' + esc(a.command || '—') + '</span>' +
        '<span>' + esc(a.status || '—') + '</span>';
      $('logDetailPre').textContent = a.response || '(空)';
      $('btnDetailBookmark').hidden = true;
      $('logNoteWrap').hidden = true;
      $('btnDetailReplay').hidden = !a.ts;
      return;
    }

    var e = state.selectedId ? findEvent(state.selectedId) : null;
    if (!e) {
      detail.hidden = true;
      empty.hidden = false;
      return;
    }
    empty.hidden = true;
    detail.hidden = false;
    $('btnDetailBookmark').hidden = false;
    $('btnDetailReplay').hidden = false;
    var bm = state.bookmarkByEvent[e.id];
    $('logDetailMeta').innerHTML =
      '<span>' + fmtTime(parseTs(e.ts), true) + '</span>' +
      '<span>' + esc(e.host || '—') + '</span>' +
      '<span>' + esc(e.level || '未标注') + '</span>' +
      '<span>' + esc(e.proc || '—') + '</span>' +
      (e.at_cmd ? '<span>' + esc(e.at_cmd) + '</span>' : '');
    $('logDetailPre').textContent = e.message || '';
    $('btnDetailBookmark').textContent = bm ? '★ 已收藏' : '☆ 收藏';
    $('logNoteWrap').hidden = !bm;
    $('logNote').value = bm ? (bm.note || '') : '';
  }

  function toggleBookmark(eventId) {
    var existing = state.bookmarkByEvent[eventId];
    if (existing) {
      return api('/bookmarks/' + existing.id, { method: 'DELETE' }).then(function () {
        delete state.bookmarkByEvent[eventId];
        state.bookmarks = state.bookmarks.filter(function (b) { return b.event_id !== eventId; });
        renderBookmarks();
        renderList(false);
        renderDetail();
        toast('已取消收藏');
      }).catch(function (e) { toast('操作失败: ' + e.message, 'err'); });
    }
    return api('/bookmarks', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ event_id: eventId, note: '' })
    }).then(function (d) {
      if (d && d.bookmark) {
        state.bookmarkByEvent[eventId] = d.bookmark;
        state.bookmarks.unshift(d.bookmark);
        renderBookmarks();
        renderList(false);
        renderDetail();
        toast('已收藏', 'ok');
      }
    }).catch(function (e) { toast('收藏失败: ' + e.message, 'err'); });
  }

  function renderBookmarks() {
    state.bookmarks.sort(function (a, b) { return (b.ts || '').localeCompare(a.ts || ''); });
    $('logBookmarkCount').textContent = state.bookmarks.length;
    var box = $('logBookmarks');
    if (!state.bookmarks.length) {
      box.innerHTML = '<div class="log-bookmark-empty">还没有收藏</div>';
      return;
    }
    var html = '';
    for (var i = 0; i < state.bookmarks.length; i++) {
      var b = state.bookmarks[i];
      html += '<div class="log-bookmark-item" data-event="' + b.event_id + '">' +
        '<div class="bm-time">' + fmtTime(parseTs(b.ts), true) + ' · ' + esc(b.host || '') + '</div>' +
        '<div class="bm-msg">' + esc((b.message || '').slice(0, 120)) + '</div>' +
        (b.note ? '<div class="bm-note">' + esc(b.note) + '</div>' : '') +
        '</div>';
    }
    box.innerHTML = html;
  }

  /* ================================================================
     AT / 指标
     ================================================================ */
  function prepareMetrics(raw) {
    var out = {};
    Object.keys(raw).forEach(function (host) {
      out[host] = {};
      Object.keys(raw[host]).forEach(function (kind) {
        var src = raw[host][kind] || {};
        var pts = (src.points || []).map(function (p) {
          return { t: parseTs(p[0]), v: Number(p[1]) };
        }).filter(function (p) {
          return p.t && isFinite(p.v);
        }).sort(function (a, b) { return a.t - b.t; });
        out[host][kind] = { unit: src.unit || '', pts: pts };
      });
    });
    return out;
  }

  function metricLast(host, kind, cutoff) {
    var d = state.metrics[host] && state.metrics[host][kind];
    if (!d || !d.pts.length) return null;
    var pts = d.pts;
    if (!cutoff) return pts[pts.length - 1];
    var lo = 0, hi = pts.length;
    while (lo < hi) {
      var mid = (lo + hi) >> 1;
      if (pts[mid].t <= cutoff) lo = mid + 1; else hi = mid;
    }
    return lo ? pts[lo - 1] : null;
  }

  function card(key, label, value, unit, cls) {
    return '<div class="log-at-card' + (cls ? ' ' + cls : '') + '">' +
      '<div class="k">' + esc(label) + '</div>' +
      '<div class="v">' + (value == null ? '—' : esc(value)) +
      (unit ? '<span class="u">' + esc(unit) + '</span>' : '') + '</div></div>';
  }

  function renderAt() {
    if (!state.batch) {
      $('logAtCards').innerHTML = '';
      $('logAtList').innerHTML = '<div class="log-at-more">加载日志后显示 AT 解析</div>';
      return;
    }
    var host = state.host || mainHost();
    var cutoff = state.replay.active ? state.replay.cursor : state.replay.end;
    var rsrp = metricLast(host, 'rsrp', cutoff);
    var sinr = metricLast(host, 'sinr', cutoff);
    var rsrq = metricLast(host, 'rsrq', cutoff);
    var temp = metricLast(host, 'chip_temp_max', cutoff);
    var rate = metricLast(host, 'wan_tx_mbps', cutoff);
    var reg = metricLast(host, 'reg_stat', cutoff);

    var rsrpCls = rsrp && rsrp.v <= -110 ? 'bad' : (rsrp && rsrp.v <= -100 ? 'warn' : '');
    var sinrCls = sinr && sinr.v < 0 ? 'bad' : (sinr && sinr.v < 10 ? 'warn' : '');
    var tempCls = temp && temp.v >= 75 ? 'bad' : (temp && temp.v >= 65 ? 'warn' : '');
    var regText = reg !== null ? (REG_TEXT[reg.v] || String(reg.v)) : null;

    $('logAtCards').innerHTML =
      card('RSRP', '接收功率', rsrp ? fmtNum(rsrp.v, 0) : null, 'dBm', rsrpCls) +
      card('SINR', '信噪比', sinr ? fmtNum(sinr.v, 1) : null, 'dB', sinrCls) +
      card('RSRQ', '信号质量', rsrq ? fmtNum(rsrq.v, 1) : null, 'dB', '') +
      card('温度', '芯片最高', temp ? fmtNum(temp.v, 1) : null, '℃', tempCls) +
      card('速率', 'TX 估算', rate !== null ? fmtNum(rate.v, 1) : null, 'Mbps', '') +
      card('注网', '注册状态', regText, '', '');

    var term = $('logAtSearch').value.trim().toLowerCase();
    var rows = state.at.filter(function (a) {
      if (state.host && a.host !== state.host) return false;
      if (state.replay.active && parseTs(a.ts) > state.replay.cursor) return false;
      if (!term) return true;
      return ((a.command || '') + ' ' + (a.response || '') + ' ' + (a.status || ''))
        .toLowerCase().indexOf(term) !== -1;
    });
    var html = '';
    var limit = Math.min(rows.length, 250);
    for (var i = 0; i < limit; i++) {
      var a = rows[i];
      var cls = a.status === 'OK' ? 'ok' : (a.status === 'ERROR' ? 'err' : (a.status === 'URC' ? 'urc' : 'timeout'));
      html += '<div class="log-at-row" data-at="' + a.id + '">' +
        '<span class="t">' + fmtTime(parseTs(a.ts)) + '</span>' +
        '<span class="c" title="' + esc(a.command) + '">' + esc(a.command || '—') + '</span>' +
        '<span class="s ' + cls + '">' + esc(a.status || '') + '</span>' +
        '</div>';
    }
    if (!rows.length) html = '<div class="log-at-more">没有匹配的 AT</div>';
    else if (rows.length > limit) html += '<div class="log-at-more">仅显示最近 ' + limit + ' 条 / 共 ' + rows.length + ' 条</div>';
    $('logAtList').innerHTML = html;
    state.atFiltered = rows;
  }

  function findAt(id) {
    var rows = state.atFiltered || state.at;
    for (var i = 0; i < rows.length; i++) {
      if (String(rows[i].id) === String(id)) return rows[i];
    }
    return null;
  }

  /* ================================================================
     曲线
     ================================================================ */
  function seriesFor(host, key) {
    return (state.metrics[host] && state.metrics[host][key] &&
      state.metrics[host][key].pts) || [];
  }

  function drawChart() {
    var canvas = $('logChart');
    var wrap = $('logChartWrap');
    if (!canvas || !wrap) return;
    var rect = wrap.getBoundingClientRect();
    if (rect.width < 20 || rect.height < 20) return;
    var dpr = global.devicePixelRatio || 1;
    canvas.width = Math.max(1, Math.round(rect.width * dpr));
    canvas.height = Math.max(1, Math.round(rect.height * dpr));
    var ctx = canvas.getContext('2d');
    ctx.setTransform(dpr, 0, 0, dpr, 0, 0);
    ctx.clearRect(0, 0, rect.width, rect.height);

    var cfg = CHART_CFG[state.chart];
    var host = state.host || mainHost();
    var data = state.metrics[host] || {};
    var allPts = [];
    var series = [];
    for (var i = 0; i < cfg.series.length; i++) {
      var s = cfg.series[i];
      var pts = (data[s.key] && data[s.key].pts) || [];
      series.push({ cfg: s, pts: pts });
      for (var j = 0; j < pts.length; j++) allPts.push(pts[j]);
    }
    if (!allPts.length) {
      $('logChartEmpty').hidden = false;
      $('logChartEmpty').textContent = state.batch ? '当前主机没有 ' + cfg.title + ' 数据' : '导入日志后显示曲线';
      $('logChartLegend').innerHTML = '';
      state.chartGeom = null;
      return;
    }
    $('logChartEmpty').hidden = true;

    var dataStart = Infinity, dataEnd = -Infinity;
    for (var di = 0; di < allPts.length; di++) {
      if (allPts[di].t < dataStart) dataStart = allPts[di].t;
      if (allPts[di].t > dataEnd) dataEnd = allPts[di].t;
    }
    var end = state.chartRange
      ? (state.replay.active ? state.replay.cursor : dataEnd)
      : dataEnd;
    var start = state.chartRange ? end - state.chartRange * 1000 : dataStart;
    if (!start || !end || start >= end) {
      start = dataStart;
      end = dataEnd;
    }
    if (start >= end) {
      end = start + 60000;
    }

    var visible = [];
    for (var k = 0; k < series.length; k++) {
      var arr = series[k].pts.filter(function (p) { return p.t >= start && p.t <= end; });
      series[k].visible = arr;
      for (var q = 0; q < arr.length; q++) visible.push(arr[q]);
    }
    if (!visible.length) {
      $('logChartEmpty').hidden = false;
      $('logChartEmpty').textContent = '当前时间范围没有数据';
      state.chartGeom = null;
      return;
    }
    $('logChartEmpty').hidden = true;

    var ymin = Infinity, ymax = -Infinity;
    for (var v = 0; v < visible.length; v++) {
      if (!isFinite(visible[v].v)) continue;
      if (visible[v].v < ymin) ymin = visible[v].v;
      if (visible[v].v > ymax) ymax = visible[v].v;
    }
    if (cfg.zero) ymin = Math.min(0, ymin);
    if (!isFinite(ymin) || !isFinite(ymax)) return;
    if (ymax - ymin < 0.5) { ymax += 0.5; ymin -= 0.5; }
    var pad = (ymax - ymin) * 0.12;
    ymin -= pad;
    ymax += pad;

    var M = { l: 48, r: 12, t: 12, b: 24 };
    var W = rect.width, H = rect.height;
    var x0 = M.l, x1 = W - M.r, y0 = M.t, y1 = H - M.b;
    var xSpan = end - start;
    var ySpan = ymax - ymin || 1;

    function px(t) { return x0 + (t - start) / xSpan * (x1 - x0); }
    function py(v) { return y1 - (v - ymin) / ySpan * (y1 - y0); }

    ctx.font = '10px ' + getComputedStyle(document.body).fontFamily;
    ctx.fillStyle = '#94a3b8';
    ctx.strokeStyle = '#e2e8f0';
    ctx.lineWidth = 1;

    // 横向网格 + y 轴
    for (var yi = 0; yi <= 4; yi++) {
      var val = ymin + ySpan * yi / 4;
      var yy = py(val);
      ctx.beginPath();
      ctx.moveTo(x0, yy);
      ctx.lineTo(x1, yy);
      ctx.stroke();
      ctx.textAlign = 'right';
      ctx.textBaseline = 'middle';
      ctx.fillText(fmtNum(val, Math.abs(ySpan) < 10 ? 1 : 0), x0 - 5, yy);
    }

    // 纵向时间刻度
    for (var xi = 0; xi <= 4; xi++) {
      var tt = start + xSpan * xi / 4;
      var xx = px(tt);
      ctx.beginPath();
      ctx.moveTo(xx, y0);
      ctx.lineTo(xx, y1);
      ctx.stroke();
      ctx.textAlign = xi === 0 ? 'left' : (xi === 4 ? 'right' : 'center');
      ctx.textBaseline = 'top';
      ctx.fillText(fmtTime(tt, false).slice(0, 5), xx, y1 + 5);
    }

    // 曲线
    for (var si = 0; si < series.length; si++) {
      var sr = series[si];
      if (!sr.visible.length) continue;
      ctx.strokeStyle = sr.cfg.color;
      ctx.lineWidth = 1.6;
      ctx.beginPath();
      var started = false, prevT = 0;
      for (var pi = 0; pi < sr.visible.length; pi++) {
        var p = sr.visible[pi];
        if (!started || p.t - prevT > 300000) {
          ctx.moveTo(px(p.t), py(p.v));
          started = true;
        } else {
          ctx.lineTo(px(p.t), py(p.v));
        }
        prevT = p.t;
      }
      ctx.stroke();
    }

    // 回放游标
    if (state.replay.active && state.replay.cursor >= start && state.replay.cursor <= end) {
      var cx = px(state.replay.cursor);
      ctx.save();
      ctx.strokeStyle = '#2563eb';
      ctx.lineWidth = 1.2;
      ctx.setLineDash([4, 3]);
      ctx.beginPath();
      ctx.moveTo(cx, y0);
      ctx.lineTo(cx, y1);
      ctx.stroke();
      ctx.restore();
    }

    // 鼠标悬停线
    if (state.hoverX && state.hoverX >= start && state.hoverX <= end) {
      var hx = px(state.hoverX);
      ctx.save();
      ctx.strokeStyle = '#94a3b8';
      ctx.lineWidth = 1;
      ctx.setLineDash([2, 3]);
      ctx.beginPath();
      ctx.moveTo(hx, y0);
      ctx.lineTo(hx, y1);
      ctx.stroke();
      ctx.restore();
    }

    state.chartGeom = {
      left: x0, right: x1, top: y0, bottom: y1,
      start: start, end: end, ymin: ymin, ymax: ymax,
      series: series, W: W, H: H
    };

    var legend = '';
    for (var li = 0; li < cfg.series.length; li++) {
      legend += '<span class="lg"><span class="sw" style="background:' + cfg.series[li].color +
        '"></span>' + esc(cfg.series[li].label) + '</span>';
    }
    $('logChartLegend').innerHTML = legend;
  }

  function chartMouseMove(ev) {
    var geom = state.chartGeom;
    if (!geom) return;
    var wrap = $('logChartWrap');
    var rect = wrap.getBoundingClientRect();
    var x = ev.clientX - rect.left;
    var y = ev.clientY - rect.top;
    if (x < geom.left || x > geom.right || y < geom.top || y > geom.bottom) {
      $('logChartTip').hidden = true;
      if (state.hoverX) { state.hoverX = null; drawChart(); }
      return;
    }
    var t = geom.start + (x - geom.left) / (geom.right - geom.left) * (geom.end - geom.start);
    state.hoverX = t;
    var lines = ['<b>' + fmtTime(t, true) + '</b>'];
    for (var i = 0; i < geom.series.length; i++) {
      var sr = geom.series[i];
      var pts = sr.visible;
      if (!pts.length) continue;
      var lo = 0, hi = pts.length;
      while (lo < hi) {
        var mid = (lo + hi) >> 1;
        if (pts[mid].t < t) lo = mid + 1; else hi = mid;
      }
      var idx = lo >= pts.length ? pts.length - 1 : lo;
      if (idx > 0 && Math.abs(pts[idx - 1].t - t) < Math.abs(pts[idx].t - t)) idx--;
      lines.push(sr.cfg.label + ': ' + fmtNum(pts[idx].v, 1) + ' ' + CHART_CFG[state.chart].unit);
    }
    var tip = $('logChartTip');
    tip.innerHTML = lines.join('<br>');
    tip.hidden = false;
    tip.style.left = x + 'px';
    tip.style.top = Math.max(14, y) + 'px';
    drawChart();
  }

  function chartMouseLeave() {
    $('logChartTip').hidden = true;
    if (state.hoverX) {
      state.hoverX = null;
      drawChart();
    }
  }

  /* ================================================================
     回放
     ================================================================ */
  function updateReplay() {
    var R = state.replay;
    $('btnReplayPlay').textContent = R.playing ? '❚❚' : '▶';
    $('logReplayTime').textContent = R.active ? fmtTime(R.cursor, true) : '最新';
    var span = R.end - R.start;
    var ratio = span > 0 ? clamp((R.cursor - R.start) / span, 0, 1) : 1;
    $('logReplayRange').value = String(Math.round(ratio * 1000));
    $('logReplayRangeLabel').textContent = fmtTime(R.start, true) + ' → ' + fmtTime(R.end, true);
    $('btnLogFollow').classList.toggle('active', R.follow);
  }

  function setCursor(ts, opts) {
    var R = state.replay;
    if (!R.end) return;
    R.cursor = clamp(ts, R.start, R.end);
    updateReplay();
    renderAt();
    drawChart();
    if (R.active) {
      renderList(false);
      if (R.follow && !opts) scrollToBottom();
    }
  }

  function stopReplayTimer() {
    if (state.replay.timer) {
      clearInterval(state.replay.timer);
      state.replay.timer = null;
    }
  }

  function startReplayTimer() {
    stopReplayTimer();
    state.replay.timer = setInterval(function () {
      if (!state.replay.playing) return;
      var next = state.replay.cursor + state.replay.speed * 100;
      if (next >= state.replay.end) {
        next = state.replay.end;
        state.replay.playing = false;
        stopReplayTimer();
      }
      setCursor(next);
    }, 100);
  }

  function toggleReplay() {
    var R = state.replay;
    if (!R.end) return;
    if (!R.active) {
      R.active = true;
      if (R.cursor >= R.end - 1000) R.cursor = R.start;
      R.playing = true;
      startReplayTimer();
      toast('回放开始 · ' + $('selReplaySpeed').value + '×');
    } else {
      if (!R.playing && R.cursor >= R.end - 1000) R.cursor = R.start;
      R.playing = !R.playing;
      if (R.playing) startReplayTimer(); else stopReplayTimer();
    }
    updateReplay();
    renderList(false);
    renderAt();
    drawChart();
  }

  function exitReplay() {
    var R = state.replay;
    R.active = false;
    R.playing = false;
    stopReplayTimer();
    R.cursor = R.end;
    updateReplay();
    renderList(false);
    renderAt();
    drawChart();
  }

  function replayFromRange(value) {
    var R = state.replay;
    if (!R.end) return;
    R.active = true;
    R.playing = false;
    stopReplayTimer();
    var ratio = Number(value) / 1000;
    setCursor(R.start + (R.end - R.start) * ratio, { noFollow: true });
    updateReplay();
  }

  /* ================================================================
     事件绑定
     ================================================================ */
  function bind() {
    $('btnLogImport').addEventListener('click', triggerImport);
    $('btnLogEmptyImport').addEventListener('click', triggerImport);
    $('logFile').addEventListener('change', function () {
      var f = this.files && this.files[0];
      this.value = '';
      if (f) uploadFile(f);
    });

    $('logBatch').addEventListener('change', function () {
      if (this.value) loadBatch(this.value);
    });
    $('btnLogRefresh').addEventListener('click', function () {
      if (state.batch) loadBatch(state.batch.id);
    });
    $('btnLogDelete').addEventListener('click', deleteBatch);

    // 实时监听
    $('btnLiveStart').addEventListener('click', startLive);
    $('btnLiveStop').addEventListener('click', stopLive);
    $('btnLiveAuto').addEventListener('click', openAutoModal);
    $('btnLogStorage').addEventListener('click', openStorageModal);
    $('btnBackfillStop').addEventListener('click', stopBackfill);
    $('btnLogExportTxt').addEventListener('click', function () { exportBatch('txt'); });
    $('btnLogExportXlsx').addEventListener('click', function () { exportBatch('xlsx'); });
    $('btnAutoClose').addEventListener('click', closeAutoModal);
    $('btnAutoCancel').addEventListener('click', closeAutoModal);
    $('btnAutoRun').addEventListener('click', runAutoConfig);
    $('btnStorageClose').addEventListener('click', closeStorageModal);
    $('btnStorageCancel').addEventListener('click', closeStorageModal);
    $('btnStorageSave').addEventListener('click', saveStorage);
    $('btnStorageBrowse').addEventListener('click', browseStorageDir);
    $('btnStorageReset').addEventListener('click', resetStorage);
    $('logLiveBind').addEventListener('change', function () {
      state.live.bindIp = this.value;
      try { localStorage.setItem('cpe_live_bind', this.value); } catch (e) {}
      renderLiveStatus(state.live.status || { running: false, bind_ip: this.value });
    });
    $('logLivePort').addEventListener('change', function () {
      var p = parseInt(this.value, 10) || 5515;
      state.live.port = p;
      try { localStorage.setItem('cpe_live_port_v3', String(p)); } catch (e) {}
      renderLiveStatus(state.live.status || { running: false, port: p });
    });
    window.addEventListener('cpe:syslog', onSyslogEvent);

    // 级别
    $('logLevels').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-level]');
      if (!b) return;
      var lv = b.dataset.level;
      state.issueMode = false;
      state.levels[lv] = !state.levels[lv];
      b.classList.toggle('active', state.levels[lv]);
      syncPreset('');
      applyFilters(true);
    });

    // 预设
    $('logPresets').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-preset]');
      if (!b) return;
      applyPreset(b.dataset.preset);
    });

    $('logHost').addEventListener('change', function () {
      state.host = this.value;
      applyFilters(true);
      renderAt();
    });
    $('logProc').addEventListener('change', function () {
      state.proc = this.value;
      applyFilters(true);
    });

    var doSearch = debounce(function () {
      state.q = $('logSearch').value.trim();
      syncPreset('');
      applyFilters(true);
    }, 180);
    $('logSearch').addEventListener('input', doSearch);

    var doHighlight = debounce(function () {
      setHighlight($('logHighlight').value);
      renderList(false);
    }, 160);
    $('logHighlight').addEventListener('input', doHighlight);

    $('btnLogTimeApply').addEventListener('click', function () {
      var from = $('logFrom').value ? Date.parse($('logFrom').value) : 0;
      var to = $('logTo').value ? Date.parse($('logTo').value) : 0;
      if (from && to && from > to) { toast('开始时间不能晚于结束时间', 'err'); return; }
      state.from = from || null;
      state.to = to || null;
      applyFilters(true);
    });
    $('btnLogTimeReset').addEventListener('click', function () {
      $('logFrom').value = '';
      $('logTo').value = '';
      state.from = null;
      state.to = null;
      applyFilters(true);
    });
    $('btnLogClearFilters').addEventListener('click', function () {
      state.host = '';
      state.proc = '';
      state.q = '';
      state.issueMode = false;
      state.from = null;
      state.to = null;
      $('logHost').value = '';
      $('logProc').value = '';
      $('logSearch').value = '';
      $('logFrom').value = '';
      $('logTo').value = '';
      state.levels = { err: true, warning: true, notice: true, info: true, debug: true, unknown: true };
      renderLevelChips();
      syncPreset('all');
      applyFilters(true);
      renderAt();
    });

    // 列表
    $('logList').addEventListener('scroll', function () {
      if ((state.replay.active || (state.batch && state.batch.status === 'live')) &&
          state.replay.follow && Date.now() > state.scrollLock) {
        var list = $('logList');
        var atBottom = list.scrollTop + list.clientHeight >= list.scrollHeight - 8;
        if (!atBottom) {
          state.replay.follow = false;
          updateReplay();
        }
      }
      if (!state.renderReq) {
        state.renderReq = true;
        requestAnimationFrame(function () {
          state.renderReq = false;
          renderList(false);
        });
      }
    });
    $('logRows').addEventListener('click', function (e) {
      var star = e.target.closest('[data-star]');
      if (star) {
        e.stopPropagation();
        toggleBookmark(Number(star.dataset.star));
        return;
      }
      var row = e.target.closest('.log-row');
      if (row) selectEvent(Number(row.dataset.id));
    });

    // 收藏
    $('logBookmarks').addEventListener('click', function (e) {
      var item = e.target.closest('[data-event]');
      if (!item) return;
      var id = Number(item.dataset.event);
      selectEvent(id);
      var ev = findEvent(id);
      if (ev) {
        state.replay.active = true;
        state.replay.playing = false;
        stopReplayTimer();
        setCursor(parseTs(ev.ts));
      }
    });

    // 详情
    $('logTabs').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-tab]');
      if (!b) return;
      switchTab(b.dataset.tab);
      if (b.dataset.tab === 'detail') renderDetail();
    });
    $('btnDetailBookmark').addEventListener('click', function () {
      if (state.selectedId) toggleBookmark(state.selectedId);
    });
    $('btnDetailCopy').addEventListener('click', function () {
      var text = $('logDetailPre').textContent || '';
      if (navigator.clipboard) {
        navigator.clipboard.writeText(text).then(function () { toast('已复制', 'ok'); });
      } else {
        var ta = document.createElement('textarea');
        ta.value = text;
        document.body.appendChild(ta);
        ta.select();
        try { document.execCommand('copy'); toast('已复制', 'ok'); } catch (e) {}
        ta.remove();
      }
    });
    $('btnDetailReplay').addEventListener('click', function () {
      var ts = 0;
      if (state.detailType === 'at' && state.selectedAt) ts = parseTs(state.selectedAt.ts);
      else {
        var e = state.selectedId ? findEvent(state.selectedId) : null;
        if (e) ts = parseTs(e.ts);
      }
      if (!ts) return;
      state.replay.active = true;
      state.replay.playing = false;
      stopReplayTimer();
      setCursor(ts);
      toast('已定位到回放时间');
    });
    $('btnNoteSave').addEventListener('click', function () {
      if (!state.selectedId) return;
      var bm = state.bookmarkByEvent[state.selectedId];
      if (!bm) return;
      api('/bookmarks/' + bm.id, {
        method: 'PATCH',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ note: $('logNote').value })
      }).then(function (d) {
        if (d && d.bookmark) {
          state.bookmarkByEvent[state.selectedId] = d.bookmark;
          for (var i = 0; i < state.bookmarks.length; i++) {
            if (state.bookmarks[i].id === d.bookmark.id) state.bookmarks[i] = d.bookmark;
          }
          renderBookmarks();
          renderDetail();
          toast('备注已保存', 'ok');
        }
      }).catch(function (e) { toast('保存失败: ' + e.message, 'err'); });
    });

    // AT
    $('logAtSearch').addEventListener('input', debounce(renderAt, 150));
    $('logAtList').addEventListener('click', function (e) {
      var row = e.target.closest('[data-at]');
      if (!row) return;
      var a = findAt(Number(row.dataset.at));
      if (a) selectAt(a);
    });

    // 曲线
    $('logChartTabs').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-chart]');
      if (!b) return;
      state.chart = b.dataset.chart;
      var btns = $('logChartTabs').querySelectorAll('button');
      for (var i = 0; i < btns.length; i++) btns[i].classList.toggle('active', btns[i] === b);
      drawChart();
    });
    $('logChartRange').addEventListener('click', function (e) {
      var b = e.target.closest('button[data-range]');
      if (!b) return;
      state.chartRange = Number(b.dataset.range) || 0;
      var btns = $('logChartRange').querySelectorAll('button');
      for (var i = 0; i < btns.length; i++) btns[i].classList.toggle('active', btns[i] === b);
      drawChart();
    });
    $('logChart').addEventListener('mousemove', chartMouseMove);
    $('logChart').addEventListener('mouseleave', chartMouseLeave);

    // 回放
    $('btnReplayPlay').addEventListener('click', toggleReplay);
    $('btnReplayExit').addEventListener('click', exitReplay);
    $('selReplaySpeed').addEventListener('change', function () {
      state.replay.speed = Number(this.value) || 60;
    });
    $('logReplayRange').addEventListener('input', function () {
      replayFromRange(this.value);
    });
    $('btnLogFollow').addEventListener('click', function () {
      state.replay.follow = !state.replay.follow;
      updateReplay();
      if (state.replay.follow &&
          (state.replay.active || (state.batch && state.batch.status === 'live'))) {
        scrollToBottom();
      }
    });

    // 拖放导入
    var ws = $('logWorkspace');
    ws.addEventListener('dragover', function (e) {
      e.preventDefault();
      if (!state.importing) $('logDrop').hidden = false;
    });
    ws.addEventListener('dragleave', function (e) {
      if (e.target === ws || e.target === $('logDrop')) $('logDrop').hidden = true;
    });
    ws.addEventListener('drop', function (e) {
      e.preventDefault();
      $('logDrop').hidden = true;
      var f = e.dataTransfer && e.dataTransfer.files && e.dataTransfer.files[0];
      if (f) uploadFile(f);
    });

    global.addEventListener('resize', function () {
      if (!$('logWorkspace').hidden) drawChart();
    });
    if (global.ResizeObserver) {
      new ResizeObserver(function () {
        if (!$('logWorkspace').hidden) drawChart();
      }).observe($('logChartWrap'));
    }
  }

  function setHighlight(text) {
    var terms = String(text || '').split(/[,，\s]+/).map(function (x) {
      return x.trim();
    }).filter(Boolean);
    state.hlTerms = terms;
    if (terms.length) {
      try {
        state.hlRe = new RegExp('(' + terms.map(escRe).join('|') + ')', 'gi');
      } catch (e) {
        state.hlRe = null;
      }
    } else {
      state.hlRe = null;
    }
    try { localStorage.setItem('cpe_log_highlight', terms.join(',')); } catch (e) {}
  }

  function init() {
    if (state.inited) return;
    state.inited = true;
    bind();
    var saved = '';
    try { saved = localStorage.getItem('cpe_log_highlight') || ''; } catch (e) {}
    if (!saved) saved = 'error,fail,timeout';
    $('logHighlight').value = saved;
    setHighlight(saved);
    switchTab('at');
    loadLiveInterfaces()
      .then(loadLiveStatus)
      .then(loadBackfillStatus)
      .then(function () { loadBatches(); });
    setInterval(loadBackfillStatus, 3000);
  }

  global.LogWorkspace = {
    init: init,
    refresh: function () {
      if (!state.inited) return;
      renderList(false);
      renderAt();
      updateReplay();
      drawChart();
    }
  };

})(window);
