/*
 * crank-monitor.js — draws the dashboard from energy_bridge.py's /api/dashboard.
 *
 * URL options:
 *   ?api=http://<pi-ip>:8080   read from another host (default: same origin)
 *   ?poll=500                   poll interval in ms
 */
(function () {
  'use strict';

  var params = new URLSearchParams(location.search);
  var API = (params.get('api') || '').replace(/\/$/, '') + '/api/dashboard';
  var POLL_MS = Number(params.get('poll')) || 500;

  var INK = '#EDE8DF', WARN = '#F28B82';
  var X0 = 60, X1 = 980;                     // chart plot left/right
  var R_TOP = 30, R_BOT = 250;               // speed chart plot top/bottom
  var P_TOP = 12, P_BOT = 84;                // power chart plot top/bottom

  var $ = function (id) { return document.getElementById(id); };
  var last = null;          // last dashboard payload
  var lastAt = 0;           // performance.now() when it arrived
  var failures = 0;

  // ---- helpers --------------------------------------------------------------
  function fmtTime(t) {
    var m = Math.floor(t / 60), s = (t % 60).toFixed(1);
    return String(m).padStart(2, '0') + ':' + s.padStart(4, '0');
  }
  function num(v, d) { return v == null || isNaN(v) ? '—' : Number(v).toFixed(d); }
  function f1(v) { return v.toFixed(1); }
  function ago(sec) { return sec < 90 ? Math.round(sec) + ' s ago' : Math.round(sec / 60) + ' min ago'; }

  // ---- alerts ---------------------------------------------------------------
  // An alert is { level: 'error' | 'action' | 'notice', title, detail, meta } or null.
  // 'action' is for things the person has to do (unlock, tap Trust): calmer.
  // 'notice' is a passing state (phone re-enumerating): one quiet line.
  var ICONS = {
    error: '<svg viewBox="0 0 16 16" aria-hidden="true"><path d="M8 1.8 15 14.2H1Z" fill="none" stroke="#F28B82" stroke-width="1.5" stroke-linejoin="round"/>' +
           '<line x1="8" y1="6.2" x2="8" y2="10" stroke="#F28B82" stroke-width="1.6"/><circle cx="8" cy="12.1" r=".95" fill="#F28B82"/></svg>',
    action: '<svg viewBox="0 0 16 16" aria-hidden="true"><circle cx="8" cy="8" r="6.5" fill="none" stroke="#EDE8DF" stroke-width="1.5"/>' +
            '<circle class="pulse" cx="8" cy="8" r="3" fill="#EDE8DF"/></svg>',
    notice: '<svg viewBox="0 0 16 16" aria-hidden="true"><circle class="spin" cx="8" cy="8" r="5" fill="none" stroke="#8C877F" ' +
            'stroke-width="1.5" stroke-dasharray="22 10" stroke-linecap="round"/></svg>'
  };
  function esc(t) {
    return String(t).replace(/[&<>"]/g, function (c) { return { '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]; });
  }
  // Show shell commands in messages (e.g. "sudo apt install adb") as code.
  function withCode(t) {
    return esc(t).replace(/\b(sudo [a-z-]+(?: [\w.@-]+)+|idevicepair pair)/g, '<code>$1</code>');
  }
  var shown = {};
  function setAlert(id, a) {
    var el = $(id);
    var key = a ? [a.level, a.title, a.detail, a.meta].join('|') : '';
    if (shown[id] === key) return;          // don't rebuild (and re-announce) every poll
    shown[id] = key;
    if (!a) { el.hidden = true; el.innerHTML = ''; return; }
    el.className = 'alert' + (a.level !== 'error' ? ' ' + a.level : '') + (id === 'link' ? ' alert-global' : '');
    if (a.level === 'notice') {
      el.innerHTML = '<span class="alert-icon">' + ICONS.notice + '</span><span>' + esc(a.title) +
        (a.meta ? ' <span class="alert-meta">· ' + esc(a.meta) + '</span>' : '') + '</span>';
      el.hidden = false;
      return;
    }
    el.innerHTML = '<span class="alert-icon">' + ICONS[a.level] + '</span><div class="alert-body">' +
      '<div class="alert-title">' + esc(a.title) + '</div>' +
      (a.detail ? '<div class="alert-detail" title="' + esc(a.detail) + '">' + withCode(a.detail) + '</div>' : '') +
      (a.meta ? '<div class="alert-meta">' + esc(a.meta) + '</div>' : '') + '</div>';
    el.hidden = false;
  }

  // "<urlopen error [Errno 61] Connection refused>" -> "Connection refused"
  function cleanErr(e) {
    return String(e).replace(/^<urlopen error (.*)>$/, '$1').replace(/\[Errno -?\d+\]\s*/g, '').trim();
  }

  // The phone alert sits under the battery bar. Shorten the bar by the alert's
  // height so Fig. 4 stays the same height and the page never grows.
  var BATT_H = 354, BATT_MIN = 200, ALERT_GAP = 12;
  function fitBattery() {
    var a = $('phone-alert');
    var h = a.hidden ? 0 : a.offsetHeight + ALERT_GAP;
    $('fig-batt').classList.toggle('compact', !a.hidden);
    $('fig-batt').style.setProperty('--batt-h', Math.max(BATT_MIN, BATT_H - h) + 'px');
  }
  window.addEventListener('resize', fitBattery);

  var MAGNET_HINT = {
    'no magnet': 'No magnet detected. Check it is fixed to the end of the shaft, centred over the chip.',
    'too strong': 'Magnet field too strong. Move the magnet farther from the sensor.'
  };
  function encoderAlert(d) {
    var addr = d.sensor.address || '0x36', cur = d.sensor.current;
    if (!d.reader.ok) {
      return { level: 'error', title: 'No encoder data',
               detail: 'The sensor reader is not responding' + (d.reader.error ? ': ' + cleanErr(d.reader.error) : '.'),
               meta: 'Source · ' + d.reader.url };
    }
    if (!d.sensor.connected) {
      return { level: 'error', title: 'Encoder disconnected',
               detail: d.sensor.error ? String(d.sensor.error)
                 : 'AS5600 is not answering on I²C. Check the SDA, SCL and power wires.',
               meta: 'AS5600 · ' + addr + ' · speed and angle paused' };
    }
    // "too weak" still reads angles fine on this rig, so it isn't flagged.
    if (cur && cur.magnet && cur.magnet !== 'ok' && cur.magnet !== 'too weak') {
      return { level: 'error', title: 'Encoder magnet ' + cur.magnet,
               detail: MAGNET_HINT[cur.magnet] || 'Magnet status: ' + cur.magnet + '.',
               meta: 'Angle readings may be wrong' };
    }
    return null;
  }

  function phoneAlert(d) {
    var dev = d.device, b = d.battery, err = d.battery_error;
    var stale = b && b.source !== 'simulated' ? 'Showing last reading · ' + ago(b.age) : null;
    if (dev.shown && !dev.attached) {
      // Phones drop off USB briefly when the crank slows; usually it comes back
      // on its own, so this is a quiet note rather than a fault.
      return { level: 'notice', title: 'Phone reconnecting…',
               meta: b && b.source !== 'simulated' ? 'last reading ' + ago(b.age) : null };
    }
    if (err) {
      // Messages asking for a tap/unlock/allow on the phone are steps, not faults.
      var ask = /\b(tap|unlock|waiting|allow)\b/i.test(err) && !/not installed/i.test(err);
      return { level: ask ? 'action' : 'error',
               title: ask ? 'Action needed on phone' : 'Phone battery not readable',
               detail: err, meta: stale };
    }
    return null;
  }

  // Light moving-average, then a Catmull-Rom curve through the points.
  function smoothPath(pts, lo, hi) {
    if (!pts.length) return '';
    if (pts.length === 1) return 'M' + f1(pts[0][0]) + ' ' + f1(pts[0][1]);
    var avg = pts.map(function (p, i) {
      var a = 0, n = 0;
      for (var j = Math.max(0, i - 1); j <= Math.min(pts.length - 1, i + 1); j++) { a += pts[j][1]; n++; }
      return [p[0], a / n];
    });
    var cl = function (v) { return Math.max(lo, Math.min(hi, v)); };
    var d = 'M' + f1(avg[0][0]) + ' ' + f1(avg[0][1]);
    for (var i = 0; i < avg.length - 1; i++) {
      var p0 = avg[i - 1] || avg[i], p1 = avg[i], p2 = avg[i + 1], p3 = avg[i + 2] || p2;
      d += ' C' + f1(p1[0] + (p2[0] - p0[0]) / 6) + ' ' + f1(cl(p1[1] + (p2[1] - p0[1]) / 6)) +
           ' ' + f1(p2[0] - (p3[0] - p1[0]) / 6) + ' ' + f1(cl(p2[1] - (p3[1] - p1[1]) / 6)) +
           ' ' + f1(p2[0]) + ' ' + f1(p2[1]);
    }
    return d;
  }

  // ---- static parts that depend on config ----------------------------------
  var configured = false;
  function applyConfig(cfg) {
    if (configured) return;
    configured = true;
    var max = cfg.rpm_axis_max, win = cfg.window_seconds, ticks = '';
    for (var i = 0; i <= 4; i++) {
      var v = Math.round(max * (4 - i) / 4);
      ticks += '<text x="52" y="' + (R_TOP + 4 + i * 55) + '">' + v + '</text>';
    }
    $('rpm-ticks').innerHTML = ticks;
    var y = R_BOT - Math.min(cfg.dropout_rpm, max) / max * (R_BOT - R_TOP);
    $('dropout-line').setAttribute('y1', y.toFixed(1));
    $('dropout-line').setAttribute('y2', y.toFixed(1));
    $('dropout-text').setAttribute('y', (y - 6).toFixed(1));
    $('dropout-text').textContent = 'Dropout Threshold · ' + cfg.dropout_rpm + ' rev/min';
    $('x0').textContent = '−' + win + ' s';
    $('x1').textContent = '−' + (win * 0.75);
    $('x2').textContent = '−' + (win * 0.5);
    $('x3').textContent = '−' + (win * 0.25);
    $('pwr-max').textContent = cfg.power_axis_max_w.toFixed(1);
    // Fig. 4 is the last figure, so hiding it leaves Figs. 1-3 numbered as they are.
    // With it gone, Fig. 1 and Fig. 2 (flex: 999) take the whole row.
    $('fig-batt').hidden = !!cfg.hide_battery_figure;
  }

  // ---- render ---------------------------------------------------------------
  function render(d) {
    var cfg = d.config;
    applyConfig(cfg);

    // Alerts: connection to the dashboard server on top; encoder faults under
    // Fig. 3, phone faults under Fig. 4.
    setAlert('link', null);
    setAlert('enc-alert', encoderAlert(d));
    setAlert('phone-alert', phoneAlert(d));
    fitBattery();
    $('enc-dial').classList.toggle('stale', !d.reader.ok || !d.sensor.connected);
    $('batt').classList.toggle('stale', !!(d.device.shown && d.device.attached && d.battery_error && d.battery));

    // Readouts
    $('energy').textContent = d.session.energy_mwh.toFixed(2);
    // Elapsed time is ticked in animate() so it runs smoothly between polls.
    $('elapsed').style.opacity = d.session.active ? 1 : 0.45;
    $('energy').style.opacity = d.session.active ? 1 : 0.45;

    // Fig. 1 + Fig. 2: x by time across the window
    var win = cfg.window_seconds, now = d.time;
    var x = function (t) { return X0 + (t - (now - win)) / win * (X1 - X0); };
    var yR = function (r) { return R_BOT - Math.min(r, cfg.rpm_axis_max) / cfg.rpm_axis_max * (R_BOT - R_TOP); };
    var yP = function (w) { return P_BOT - Math.min(w / cfg.power_axis_max_w, 1) * (P_BOT - P_TOP); };
    var s = d.series;
    var rpmPts = s.map(function (p) { return [x(p.t), yR(p.rpm)]; });
    var pwrPts = s.map(function (p) { return [x(p.t), yP(p.w)]; });
    $('rpm-path').setAttribute('d', smoothPath(rpmPts, R_TOP, R_BOT));
    var pl = smoothPath(pwrPts, P_TOP, P_BOT);
    $('pwr-line').setAttribute('d', pl);
    $('pwr-area').setAttribute('d', pl && pwrPts.length > 1
      ? pl + ' L' + f1(pwrPts[pwrPts.length - 1][0]) + ' ' + P_BOT + ' L' + f1(pwrPts[0][0]) + ' ' + P_BOT + ' Z' : '');
    if (s.length) {
      var tail = s.slice(-3), mean = tail.reduce(function (a, p) { return a + p.rpm; }, 0) / tail.length;
      var dot = $('rpm-dot');
      dot.setAttribute('cx', f1(x(s[s.length - 1].t)));
      dot.setAttribute('cy', f1(yR(mean)));
    }
    var src = '· EST. FROM RPM';
    var zero = d.session.active && d.power.zero_reason;   // explain a flat 0 W while cranking
    $('power-src').textContent = zero ? src + ' · 0 W: ' + d.power.zero_reason.toUpperCase() : src;
    $('power-src').style.color = zero ? WARN : '';

    // Fig. 4: battery
    var dev = d.device, b = d.battery, pr = d.projection;
    $('dev-name').textContent = dev.shown
      ? (dev.name || dev.usb_id) : 'No device';
    $('batt-cap').innerHTML = dev.capacity_mah
      ? Number(dev.capacity_mah).toLocaleString() + ' mAh<br>' + num(dev.capacity_wh, 2) + ' Wh' : '—';
    $('horizon').textContent = pr.minutes;
    var level = b && b.level != null ? b.level : null;
    $('batt-fill').style.height = (level || 0).toFixed(2) + '%';
    var hasProj = level != null && pr.pct != null;
    $('batt-proj').style.height = (hasProj ? pr.pct : 0).toFixed(2) + '%';
    $('batt-proj').style.borderTopWidth = hasProj ? '2px' : '0';
    $('batt-level').textContent = level != null ? level.toFixed(2) + ' %' : '— %';
    $('proj-pct').textContent = pr.pct != null ? '+' + pr.pct.toFixed(2) + ' %' : '—';
    $('proj-wh').textContent = hasProj ? pr.wh.toFixed(3) + ' Wh' : '— Wh';
    $('proj-level').textContent = level != null && pr.pct != null ? (level + pr.pct).toFixed(1) + ' %' : '— %';
    $('batt-src').textContent = !b ? (!dev.shown ? '' : d.battery_error ? 'waiting for phone' : 'reading…')
      : b.source === 'simulated' ? 'simulated'
      : 'phone reports ' + b.reported.toFixed(0) + ' %' + (b.error ? ' · ' + ago(b.age) : '');

    // Table A
    $('t-device').textContent = dev.shown ? (dev.name || '—') : '—';
    $('t-model').textContent = dev.model || (dev.usb_id ? 'USB ' + dev.usb_id : '—');
    $('t-batt').textContent = dev.capacity_mah
      ? Number(dev.capacity_mah).toLocaleString() + ' mAh / ' + num(dev.capacity_wh, 2) + ' Wh' : '—';
    $('t-cell').textContent = dev.cell || '—';
    var est = ' (est.)';
    $('t-vbus').textContent = d.power.vbus == null ? '—' : d.power.vbus.toFixed(2) + 'V' + est;
    $('t-ma').textContent = d.power.ma == null ? '—' : d.power.ma.toFixed(0) + ' mA' + est;
    var st = $('t-state');
    st.textContent = dev.state;
    st.style.color = dev.state === 'Detached' ? WARN : dev.state === 'Dropout' ? '#8C877F' : INK;

    // Fig. 3 text (needle is animated separately)
    var cur = d.sensor.current;
    $('revs').textContent = cur ? Math.floor(Math.abs(cur.total_revs)) : '0';
    var i2c = (d.sensor.address || '0x36') + ' · ' +
      (!d.sensor.connected ? 'NO RESPONSE' : 'MAGNET ' + String(cur ? cur.magnet : '—').toUpperCase());
    $('i2c').textContent = i2c;
    var magnetOk = cur && (cur.magnet === 'ok' || cur.magnet === 'too weak');
    $('i2c').style.color = d.sensor.connected && magnetOk ? INK : WARN;
  }

  // Needle: extrapolate between polls from the latest angle and RPM so the
  // dial turns smoothly instead of jumping every 0.5 s.
  function animate() {
    if (last) {
      var ses = last.session;
      var el = ses.active ? ses.elapsed + (performance.now() - lastAt) / 1000 : 0;
      $('elapsed').textContent = fmtTime(el);
    }
    if (last && last.sensor.current) {
      var c = last.sensor.current;
      var dt = Math.min(1, (performance.now() - lastAt) / 1000);
      var ang = ((c.angle + (last.sensor.connected ? c.rpm * 6 * dt : 0)) % 360 + 360) % 360;
      $('needle').setAttribute('transform', 'rotate(' + ang.toFixed(1) + ' 60 60)');
      $('deg').textContent = ang.toFixed(1).padStart(5, '0');
      $('raw').textContent = String(Math.round(ang / 360 * 4096) % 4096).padStart(4, '0');
    }
    requestAnimationFrame(animate);
  }

  // ---- polling --------------------------------------------------------------
  function poll() {
    fetch(API, { cache: 'no-store' })
      .then(function (r) { if (!r.ok) throw new Error('HTTP ' + r.status); return r.json(); })
      .then(function (d) {
        failures = 0;
        last = d; lastAt = performance.now();
        render(d);
      })
      .catch(function (e) {
        if (++failures >= 3) {
          setAlert('link', { level: 'error', title: 'Dashboard offline',
            detail: 'Can\'t reach the monitor service, so every figure is frozen. Check that run.sh is still running.',
            meta: e.message });
        }
      })
      .then(function () { setTimeout(poll, POLL_MS); });
  }

  poll();
  requestAnimationFrame(animate);
})();
