# ##########################################################
# FlatCAM Evo: 2D Post-processing for Manufacturing        #
# File by:  Marius Adrian Stanciu (c)                      #
# Date:     11/26/2026                                     #
# License:  MIT Licence                                    #
# ##########################################################

# The page of the web pendant, a constant so that a frozen build needs no data file.
PAGE_HTML = b"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, user-scalable=no">
<title>FlatCAM Pendant</title>
<style>
:root { --bg:#16181c; --fg:#e8eaed; --card:#23272e; --ok:#2e7d32; --warn:#f9a825; --bad:#c62828; --btn:#37404d; }
* { box-sizing: border-box; }
body { margin:0; padding:10px; background:var(--bg); color:var(--fg); font:16px system-ui, sans-serif; }
.card { background:var(--card); border-radius:8px; padding:10px; margin-bottom:10px; }
#state { font-size:26px; font-weight:bold; }
#alarm { color:var(--bad); min-height:1.2em; }
.pos { font-family:monospace; font-size:18px; display:grid; grid-template-columns:auto 1fr 1fr; gap:2px 12px; }
.row { display:flex; gap:8px; margin-bottom:8px; }
button { flex:1; min-height:56px; font-size:18px; border:0; border-radius:8px; color:#fff; background:var(--btn); touch-action:manipulation; }
button:active { filter:brightness(1.4); }
fieldset { margin:0; padding:0; border:0; }
button:disabled { opacity:.4; }
.hold { background:var(--warn); color:#000; } .resume { background:var(--ok); }
.stop { background:#6d4c41; } .estop { background:var(--bad); font-weight:bold; }
.pad { display:grid; grid-template-columns:repeat(4,1fr); gap:6px; }
.pad button { min-height:52px; }
input { width:100%; font-size:18px; padding:8px; border-radius:6px; border:0; }
#offline { display:none; background:var(--bad); text-align:center; padding:8px; border-radius:8px; margin-bottom:10px; font-weight:bold; }
.dim { opacity:.6; }
.grey { color:#8a8f98 !important; }
#recovery { display:none; background:var(--bad); text-align:center; padding:8px; border-radius:8px; margin-bottom:10px; font-weight:bold; }
#refusal { display:none; background:var(--warn); color:#000; text-align:center; padding:8px; border-radius:8px; margin-bottom:10px; }
</style>
</head>
<body>
<div id="offline">Pendant link unavailable</div>
<div class="card">
  <div id="state">-</div>
  <div id="alarm"></div>
  <div class="dim" id="machine"></div>
</div>
<div class="card">
  <div class="pos" id="pos"></div>
</div>
<div class="card">
  <div id="progress">-</div>
  <div class="dim" id="times"></div>
  <div class="dim" id="ovs"></div>
</div>
<div id="recovery"></div>
<div id="refusal"></div>
<div id="permissions" class="card">Waiting for pendant status</div>
<!-- Outside the fieldset: a stale or lost status must never block a stop. -->
<div class="row">
  <button class="stop" id="stop" data-a="stop">Stop</button>
  <button class="estop" id="estop" data-a="estop">E-Stop</button>
</div>
<fieldset id="controls" disabled>
<div class="row">
  <button class="hold" data-a="hold">Hold</button>
  <button class="resume" data-a="resume">Resume</button>
</div>
<div class="row">
  <button data-a="feed_ov" data-v="-10">Feed -10</button>
  <button data-a="feed_ov" data-v="100">Feed 100</button>
  <button data-a="feed_ov" data-v="+10">Feed +10</button>
</div>
<div class="card" id="motion" style="display:none">
  <label>Step <span id="stepunit"></span> <input id="step" type="number" inputmode="decimal" min="0.001" step="any" value="1"></label>
  <div class="pad" style="margin-top:8px">
    <button data-j="xminus_yplus">X- Y+</button><button data-j="yplus">Y+</button>
    <button data-j="xplus_yplus">X+ Y+</button><button data-j="zplus">Z+</button>
    <button data-j="xminus">X-</button><button data-z="all">Zero all</button>
    <button data-j="xplus">X+</button><button data-j="zminus">Z-</button>
    <button data-j="xminus_yminus">X- Y-</button><button data-j="yminus">Y-</button>
    <button data-j="xplus_yminus">X+ Y-</button><button data-j="aplus" class="aonly">A+</button>
    <button data-z="x">Zero X</button><button data-z="y">Zero Y</button>
    <button data-z="z">Zero Z</button><button data-j="aminus" class="aonly">A-</button>
  </div>
  <div class="row" style="margin-top:8px">
    <button data-z="a" class="aonly">Zero A</button>
    <button data-a="home">Home</button>
  </div>
</div>
</fieldset>
<script>
var token = new URLSearchParams(location.search).get('t') || '';
try {
  if (token) { sessionStorage.setItem('pendantToken', token); }
  else { token = sessionStorage.getItem('pendantToken') || ''; }
} catch (e) { }
if (location.search) { history.replaceState(null, '', location.pathname); }
var $ = function (id) { return document.getElementById(id); };
function api(path, body, signal) {
  var opt = { headers: { 'X-Token': token } };
  if (body) { opt.method = 'POST'; opt.body = JSON.stringify(body); }
  if (signal) { opt.signal = signal; }
  return fetch(path, opt).then(function (r) {
    if (!r.ok) { return r.json().then(function (msg) { throw new Error('Refused: ' + msg.error); }); }
    return r.json();
  });
}
var latest = 0, pending = null, units = null, aLinear = null, stateSeq = null, machine = null;
function feedback(text) { $('refusal').textContent = text; $('refusal').style.display = 'block'; }
function send(body) {
  var attempt = ++latest;
  pending = null;
  feedback(body.action + ': sending');
  body.seq = stateSeq;
  body.machine = machine;
  // A late Stop or Hold must still arrive: only the other requests are aborted.
  var controller = ['stop', 'estop', 'hold'].indexOf(body.action) < 0 ? new AbortController() : null;
  setTimeout(function () {
    if (controller) { controller.abort(); }
    if (attempt === latest && $('refusal').textContent === body.action + ': sending') { lost(body); }
  }, statusTimeout);
  api('/cmd', body, controller && controller.signal).then(function (receipt) {
    if (attempt !== latest) { return; }
    pending = {id:receipt.id, action:body.action, since:performance.now()};
    feedback(body.action + ': queued');
  }).catch(function (err) {
    if (attempt !== latest) { return; }
    if (err.message.startsWith('Refused:')) { feedback(body.action + ': ' + err.message); } else { lost(body); }
  });
}
function lost(body) {
  feedback(body.action + ': NOT CONFIRMED, no answer from FlatCAM. Check the machine and use its own controls.');
}
function fmt(n) { return (typeof n === 'number') ? n.toFixed(3) : '-'; }
function clock(s) {
  if (typeof s !== 'number' || s < 0) { return '-'; }
  s = Math.round(s);
  return Math.floor(s / 3600) + ':' + ('0' + Math.floor(s / 60) % 60).slice(-2) + ':' + ('0' + s % 60).slice(-2);
}
function show(s) {
  $('offline').style.display = 'none';
  // a step typed for other units is never kept
  var hasA = (s.axes || '').indexOf('A') >= 0 && typeof s.a_linear === 'boolean';
  var nextLinear = hasA ? s.a_linear : null;
  if (s.units && (s.units !== units || nextLinear !== aLinear)) {
    units = s.units;
    aLinear = nextLinear;
    $('step').value = units === 'IN' ? '0.05' : '1';
    $('stepunit').textContent = (units === 'IN' ? '(inch)' : '(mm)') + (aLinear === false ? ' (A: degrees)' : '');
  }
  var live = s.connected && s.fresh === true;
  $('controls').disabled = !live || s.monitor_only;
  $('permissions').textContent = s.monitor_only ? 'Monitor only: no commands.' :
    'Hold, Resume (can restart motion), Stop, E-Stop and feed override.' + (s.motion ? ' Jog, zero and home enabled.' : '');
  $('stop').disabled = $('estop').disabled = !!s.monitor_only;
  document.querySelectorAll('#controls button').forEach(function (b) {
    var action = b.dataset.a || (b.dataset.j ? 'jog' : 'zero');
    b.disabled = !(s.available || []).includes(action);
  });
  $('state').textContent = !s.connected ? 'Not connected' : (live ? (s.state || '-') : 'No live status');
  $('state').className = live ? '' : 'grey';
  $('pos').className = live ? 'pos' : 'pos grey';
  $('recovery').textContent = s.recovery_text || '';
  $('recovery').style.display = s.recovery ? 'block' : 'none';
  if (pending) {
    var result = (s.results || {})[pending.id];
    if (result || performance.now() - pending.since > 10000) {
      feedback(pending.action + ': ' + (!result ? 'outcome unknown' : result.status === 'refused' ?
        'refused: ' + result.reason : 'sent to desktop handler; machine execution unconfirmed'));
      pending = null;
    }
  }
  $('alarm').textContent = s.alarm || '';
  $('machine').textContent = (s.units || '') + (s.wcs ? '  ' + s.wcs : '');
  var w = s.wpos || [], m = s.mpos || [], names = ['X', 'Y', 'Z', 'A'], rows = '';
  var n = (w.length === 4 || m.length === 4) ? 4 : 3;
  for (var i = 0; i < n; i++) {
    rows += '<span>' + names[i] + '</span><span>' + fmt(w[i]) + '</span><span class="dim">' + fmt(m[i]) + '</span>';
  }
  $('pos').innerHTML = rows;
  $('progress').textContent = 'Lines ' + (s.done == null ? '-' : s.done) + ' / ' + (s.total == null ? '-' : s.total);
  $('times').textContent = 'Elapsed ' + clock(s.elapsed) + '   Remaining ' + clock(s.remaining);
  $('ovs').textContent = 'Feed ' + (s.feed_ov == null ? '-' : s.feed_ov) + '%  Rapid ' +
    (s.rapid_ov == null ? '-' : s.rapid_ov) + '%  Spindle ' + (s.spindle_ov == null ? '-' : s.spindle_ov) + '%';
  $('motion').style.display = s.motion === true ? 'block' : 'none';
  var aOnly = document.querySelectorAll('.aonly');
  for (var k = 0; k < aOnly.length; k++) { aOnly[k].style.visibility = hasA ? 'visible' : 'hidden'; }
}
var polling = false, lastStatus = null;
var statusTimeout = 2000, statusStaleAge = 3000;
function markStatusUnavailable() {
  $('controls').disabled = true;
  $('permissions').textContent = 'No pendant status. Only Stop and E-Stop can be tried.';
  $('ovs').textContent = '';
  $('offline').style.display = 'block';
  $('state').textContent = lastStatus === null ? 'Not connected' : 'No live status';
  $('state').className = 'grey';
  $('pos').className = 'pos grey';
  $('motion').style.display = 'none';
}
function poll() {
  // Age the display even while a request is still pending.
  if (lastStatus !== null && performance.now() - lastStatus >= statusStaleAge) { markStatusUnavailable(); }
  if (polling) { return; }
  polling = true;
  var controller = new AbortController(), timer;
  var deadline = new Promise(function (_, reject) {
    timer = setTimeout(function () {
      reject(new Error('status timeout'));
      controller.abort();
    }, statusTimeout);
  });
  Promise.race([api('/state', null, controller.signal), deadline]).then(function (s) {
    show(s);
    stateSeq = s.seq;
    machine = s.machine;
    lastStatus = performance.now();
  }).catch(function (err) {
    $('offline').textContent = err.message === 'Refused: forbidden' ?
      'Access refused. Open the full pendant link again.' : 'Pendant link unavailable';
    markStatusUnavailable();
  }).finally(function () {
    clearTimeout(timer);
    polling = false;
  });
}
document.addEventListener('click', function (e) {
  var b = e.target.closest('button');
  if (!b || b.matches(':disabled')) { return; }
  if (b.dataset.a === 'feed_ov') { send({ action: 'feed_ov', value: b.dataset.v }); }
  else if (b.dataset.a) { send({ action: b.dataset.a }); }
  else if (b.dataset.j) {
    var step = parseFloat($('step').value);
    if (step > 0) { send({ action: 'jog', direction: b.dataset.j, step: step, units: units, a_linear: aLinear }); }
  } else if (b.dataset.z) { send({ action: 'zero', axis: b.dataset.z }); }
});
poll();
setInterval(poll, 250);
</script>
</body>
</html>
"""
