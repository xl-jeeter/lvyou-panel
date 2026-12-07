const API = '/api';
let smsPage = 1, logPage = 1;
let _apiKey = localStorage.getItem('api_key') || '';
let _smsDevId = ''; // device id currently open in the send-SMS modal

// ── API helpers ────────────────────────────────────────────────
function apiHeaders(extra) {
  const h = {'Content-Type':'application/json', ...extra};
  if (_apiKey) h['X-API-Key'] = _apiKey;
  return h;
}
async function apiFetch(url, opts) {
  opts = opts || {};
  opts.headers = apiHeaders(opts.headers);
  const r = await fetch(url, opts);
  if (r.status === 401) {
    localStorage.removeItem('api_key');
    _apiKey = '';
    setApiBadge(true); // server demands a key → auth is enabled
    showLoginPage();
    throw new Error('Unauthorized');
  }
  return r;
}
// Like apiFetch but returns parsed JSON and throws Error(detail) on failure
async function apiJson(url, opts) {
  const r = await apiFetch(url, opts);
  const d = await r.json().catch(() => ({}));
  if (!r.ok) throw new Error(d.detail || ('请求失败 (' + r.status + ')'));
  return d;
}

// ── Busy state (disable button + spinner while a request runs) ─
async function withBusy(btn, fn) {
  if (btn && btn.disabled) return; // guard against double click
  if (btn) { btn.disabled = true; btn.classList.add('loading'); }
  try {
    return await fn();
  } finally {
    if (btn) { btn.disabled = false; btn.classList.remove('loading'); }
  }
}

// ── Login page ────────────────────────────────────────────────
function showLoginPage() {
  document.querySelector('main').innerHTML = `
    <div style="max-width:420px;margin:80px auto;text-align:center">
      <h2 style="margin-bottom:16px">🔐 需要登录</h2>
      <p style="font-size:13px;color:var(--sub);margin-bottom:24px">
        首次部署的 API 密钥已自动生成并打印在服务日志中。
        查看方式：<code>docker logs &lt;容器名&gt;</code> 或 <code>journalctl -u lvyou-panel</code>。
      </p>
      <form onsubmit="doLogin(event)">
        <div class="form-group" style="margin-bottom:16px">
          <input id="loginKey" type="password" placeholder="输入 API 密钥" required autofocus style="text-align:center;font-size:16px;padding:12px">
        </div>
        <button class="btn btn-p" type="submit" style="padding:10px 32px;font-size:15px">登录</button>
      </form>
    </div>`;
}
async function doLogin(e) {
  e.preventDefault();
  const btn = e.target.querySelector('button[type=submit]');
  const key = document.getElementById('loginKey').value.trim();
  if (!key) return;
  await withBusy(btn, async () => {
    try {
      const r = await fetch(API+'/auth', {
        method:'POST',
        headers:{'Content-Type':'application/json'},
        body:JSON.stringify({api_key:key})
      });
      const d = await r.json().catch(() => ({}));
      if (r.ok && d.ok) {
        _apiKey = key;
        localStorage.setItem('api_key', key);
        toast('登录成功');
        location.reload(); // login page replaced #main content — restore it
      } else {
        toast(d.detail || '密钥错误', false);
      }
    } catch(err) { toast('连接失败: ' + (err.message||''), false); }
  });
}

// ── Nav highlight ─────────────────────────────────────────────
(function(){
  const links = document.querySelectorAll('nav a');
  const path = location.pathname;
  links.forEach(a => {
    if (a.pathname === path) a.classList.add('active');
  });
})();

// ── API auth status badge (top bar) ────────────────────────────
function setApiBadge(on) {
  const b = document.getElementById('apiBadge');
  const t = document.getElementById('apiBadgeText');
  if (!t) return;
  t.textContent = on ? 'API 认证已启用' : 'API 认证未启用';
  if (b) b.classList.toggle('on', !!on);
}
function goSettings() {
  if (location.pathname === '/') {
    expandSettings();
  } else {
    location.href = '/?focus=settings';
  }
}
function expandSettings() {
  const body = document.getElementById('settingsBody');
  if (!body) return;
  body.classList.remove('mr');
  const hint = document.getElementById('settingsHint');
  if (hint) hint.textContent = '▼ 收起设置';
  body.scrollIntoView({behavior:'smooth', block:'center'});
}

// ── Toast ─────────────────────────────────────────────────────
function toast(msg, ok=true) {
  const t = document.getElementById('toast');
  t.textContent = msg;
  t.className = 'toast show ' + (ok?'ok':'err');
  setTimeout(() => t.classList.remove('show'), 2500);
}

// ── Formatting ────────────────────────────────────────────────
function fmtTime(ts) { if(!ts) return '-'; return ts.replace('T',' ').substring(0,19); }
function fmtUptime(m) { if(!m&&m!==0) return '-'; m=parseInt(m); const d=Math.floor(m/1440),h=Math.floor((m%1440)/60),s=m%60; let r=''; if(d>0) r+=d+'天'; if(h>0||d>0) r+=h+'时'; r+=s+'分'; return r; }
function signalBars(dbm) {
  let v = parseInt(dbm)||0, bars='';
  for(let i=1;i<=5;i++) bars += `<span class="bar${i*20>v?' gray':''}" style="height:${i*4}px"></span>`;
  return bars;
}
// HTML-escape for text and attribute contexts (including >)
function esc(s) { return (s||'').replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;').replace(/"/g,'&quot;').replace(/'/g,'&#39;'); }
function encPath(s) { return encodeURIComponent(s || ''); }

// ══════════ Dashboard ══════════════════════════════════════════
async function refreshAll(btn) {
  const grid = document.getElementById('deviceGrid');
  if (window._devCache) {
    renderDevices(window._devCache);
    document.getElementById('lastRefresh').textContent = (new Date()).toLocaleTimeString() + ' (缓存)';
  } else {
    grid.innerHTML = '<div class="empty-state"><span class="spin"></span><div class="empty-text" style="margin-top:12px">加载中...</div></div>';
  }
  await withBusy(btn, async () => {
    try {
      const ctrl = new AbortController();
      const timeout = setTimeout(() => ctrl.abort(), 6000);
      const r = await apiFetch(API+'/devices/status/all', {signal: ctrl.signal});
      clearTimeout(timeout);
      const data = await r.json();
      if (!r.ok) throw new Error(data.detail || ('请求失败 (' + r.status + ')'));
      window._devCache = data;
      renderDevices(data);
      document.getElementById('lastRefresh').textContent = new Date().toLocaleTimeString();
    } catch(e) {
      if (window._devCache) {
        document.getElementById('lastRefresh').textContent = new Date().toLocaleTimeString() + ' (刷新失败，显示缓存)';
        toast('刷新失败: ' + e.message, false);
      } else {
        grid.innerHTML = '<div class="empty-state"><div class="empty-icon">⚠️</div><div class="empty-text">加载失败</div><div class="empty-hint">' + esc(e.message) + '</div><button class="btn btn-p" onclick="refreshAll(this)">点击重试</button></div>';
      }
    }
  });
}

function renderDevices(data) {
  let online = 0, offline = 0;
  let html = '';
  if (!data || data.length === 0) {
    html = `<div class="empty-state">
      <div class="empty-icon">📡</div>
      <div class="empty-text">暂无设备</div>
      <div class="empty-hint">添加设备后即可在这里查看状态、收发短信</div>
      <a class="btn btn-p" href="/devices">＋ 去添加设备</a>
    </div>`;
    document.getElementById('deviceGrid').innerHTML = html;
    loadDashboardStats(0, 0);
    return;
  }
  data.forEach(d => {
    const s = d.status || {};
    const ok = s.code === 0;
    ok ? online++ : offline++;
    const wifi = s.wifi || {};
    const si = s.slotInfo || {};
    const simNet = s.simNet || [false, false];

    html += `<div class="device-card">
      <div class="head">
        <div>
          <div class="name"><span class="name-edit" data-act="editName" data-id="${esc(d.device.id)}" data-old="${esc(d.device.name)}" tabindex="0" role="button" title="点击改名（回车编辑）">${esc(d.device.name)}</span> <span style="font-weight:400;color:var(--sub);font-size:12px">${esc(d.device.ip)}</span></div>
          <div class="ip">${ok ? esc(wifi.ssid||'-') : '离线'} · ${ok ? esc(s.hwVer||'') : ''} · 运行${fmtUptime(s.uptime)}</div>
        </div>
        <span class="status-dot ${ok?'online':'offline'}"></span>
      </div>
      <div class="body">`;

    for(let sl=1; sl<=2; sl++) {
      const sta = si[`slot${sl}_sta`] || 'NOSIM';
      const dbmv = si[`sim${sl}_dbm`] || '0';
      const phone = si[`sim${sl}_msIsdn`] || '';
      const scName = si[`sim${sl}_scName`] || '';
      const netOn = simNet[sl-1];
      const label = sta === 'NOSIM' ? '无卡' : sta === 'OK' ? (scName || '在线') : sta;

      html += `<div class="sim-row">
        <span class="sim-name">卡${sl}</span>
        <span class="sim-status" style="color:${sta==='NOSIM'?'var(--sub)':netOn?'var(--c)':'var(--warn)'}">${esc(label)}</span>
        <span class="sim-phone">${esc(phone)||'-'}</span>
        <span class="sim-signal">${signalBars(dbmv)} ${esc(String(dbmv))}%</span>
      </div>`;
    }

    html += `</div>
      <div class="foot">
        <button class="btn btn-p btn-sm" data-act="sendSMS" data-id="${esc(d.device.id)}">📩 发短信</button>
        <button class="btn btn-sm" data-act="toggleNet" data-slot="sim1" data-id="${esc(d.device.id)}">卡1联网</button>
        <button class="btn btn-sm" data-act="toggleNet" data-slot="sim2" data-id="${esc(d.device.id)}">卡2联网</button>
        <button class="btn btn-sm btn-d" data-act="restart" data-id="${esc(d.device.id)}" title="重启设备">🔄 重启</button>
        <button class="btn btn-sm" data-act="refreshSMS" data-id="${esc(d.device.id)}">📥 同步短信</button>
      </div>
      <div class="sms-store-row">
        📦 短信存储：<span id="sms-store-${esc(d.device.id)}" style="color:var(--warn)">查询中...</span>
      </div>
    </div>`;
  });

  document.getElementById('deviceGrid').innerHTML = html;
  data.forEach(d => { if (d.status&&d.status.code===0) checkSmsStore(d.device); });
  // Fetch stats for additional cards
  loadDashboardStats(online, offline);
}

async function loadDashboardStats(online, offline) {
  let smsTotal = 0, callTotal = 0;
  try {
    const s = await apiJson(API+'/stats');
    smsTotal = s.sms_total || 0;
    callTotal = s.call_total || 0;
  } catch(e) {}
  document.getElementById('statsCards').innerHTML =
    statCard(online, '在线设备', 'var(--c)') +
    statCard(offline, '离线设备', 'var(--danger)') +
    statCard(smsTotal, '短信总数', '#3b82f6') +
    statCard(callTotal, '通话总数', '#8b5cf6');
}

function statCard(num, label, color) {
  return `<div class="stat-card"><div class="num" style="color:${color}">${num}</div><div class="label">${label}</div></div>`;
}

// ── Inline name edit ──────────────────────────────────────────
function editName(el, devId, oldName) {
  const input = document.createElement('input');
  input.value = oldName;
  input.onblur = async () => {
    const newName = input.value.trim();
    if (newName && newName !== oldName) {
      try {
        await apiJson(API+'/devices/'+encPath(devId), {method:'PUT',headers:{'Content-Type':'application/json'},body:JSON.stringify({name:newName})});
        toast('改名成功');
      } catch(e) { toast('改名失败: '+e.message, false); }
    }
    refreshAll();
  };
  input.onkeydown = ev => { if (ev.key==='Enter') input.blur(); if (ev.key==='Escape') { input.value=oldName; input.blur(); } };
  el.innerHTML = '';
  el.appendChild(input);
  input.focus();
  input.select();
}

async function checkSmsStore(dev) {
  const el = document.getElementById('sms-store-'+dev.id);
  if (!el) return;
  try {
    const d = await apiJson(API+'/devices/'+encPath(dev.id)+'/cmd/storesmsen', {method:'POST'});
    if (d.code===0 && d.val) {
      const parts = String(d.val).split(';');
      let h = '';
      parts.forEach(p => { const [s,v]=p.split(':'); h += `卡${esc(s)}:<span style="color:${v==='on'?'var(--c)':'var(--danger)'}">${v==='on'?'✅':'❌'}</span> `; });
      h += `<button class="btn btn-sm" style="margin-left:4px;padding:2px 6px;font-size:10px" data-act="toggleSmsStore" data-id="${esc(dev.id)}">${String(d.val).includes('off')?'开启':'关闭'}</button>`;
      el.innerHTML = h;
    }
  } catch(e) {}
}

async function toggleSmsStore(devId, btn) {
  if (!confirm('切换短信存储后需要重启设备才能生效。继续？')) return;
  await withBusy(btn, async () => {
    try {
      const d1 = await apiJson(API+'/devices/'+encPath(devId)+'/cmd/storesmsen', {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify({p1:'0',p2:'on'})});
      if (d1.code!==0) { toast('设置失败: '+(d1.note||''), false); return; }
      toast('已开启，正在重启设备...');
      await apiJson(API+'/devices/'+encPath(devId)+'/cmd/restart', {method:'POST'});
      setTimeout(refreshAll, 10000);
    } catch(e) { toast('操作失败: '+e.message, false); }
  });
}

// ══════════ Commands ═══════════════════════════════════════════
async function cmdAction(devId, cmd, confirmMsg, params, btn) {
  if (confirmMsg && !confirm(confirmMsg)) return;
  try {
    const opts = params ? {method:'POST',headers:{'Content-Type':'application/json'},body:JSON.stringify(params)} : {method:'POST'};
    const d = await withBusy(btn, () => apiJson(API+'/devices/'+encPath(devId)+'/cmd/'+encPath(cmd), opts));
    toast(d.code===0 ? '执行成功' : '失败: '+(d.note||''), d.code===0);
    if (d.code===0) setTimeout(refreshAll, 1000);
  } catch(e) { toast('请求失败: '+e.message, false); }
}

async function toggleNet(devId, slot, btn) {
  await withBusy(btn, async () => {
    try {
      const d = await apiJson(API+'/devices/'+encPath(devId)+'/status');
      const s = d.status || {};
      const simNet = s.simNet || [false, false];
      const idx = slot==='sim1'?0:1;
      const newVal = simNet[idx] ? 0 : 1;
      const label = newVal ? '开启' : '关闭';
      if (!confirm(`确定${label} ${slot} 联网？`)) return;
      await cmdAction(devId, 'slotnet', null, {sid: slot, v: String(newVal)});
    } catch(e) { toast('获取状态失败: '+e.message, false); }
  });
}

async function refreshSMS(devId, btn) {
  try {
    const d = await withBusy(btn, () => apiJson(API+'/sms/refresh/'+encPath(devId), {method:'POST'}));
    toast('同步完成', d.ok);
  } catch(e) { toast('同步失败: '+e.message, false); }
}

// ══════════ Send SMS Modal ═════════════════════════════════════
function sendSMSModal(devId) {
  _smsDevId = devId;
  const html = `
    <div class="modal-box">
      <h3>📩 发送短信</h3>
      <form onsubmit="sendSMS(event)">
        <div class="form-group" style="margin-bottom:12px">
          <label>卡槽</label>
          <select id="smsSlot"><option value="sim1">SIM卡1</option><option value="sim2">SIM卡2</option></select>
        </div>
        <div class="form-group" style="margin-bottom:12px">
          <label>目标号码 *</label><input id="smsTarget" placeholder="手机号" required>
        </div>
        <div class="form-group" style="margin-bottom:12px">
          <label>短信内容 *</label><input id="smsContent" placeholder="短信内容" required>
        </div>
        <div class="actions">
          <button type="button" class="btn" onclick="closeModal()">取消</button>
          <button type="submit" class="btn btn-p">发送</button>
        </div>
      </form>
    </div>`;
  showModal(html);
}

function showModal(html) {
  let o = document.getElementById('modal');
  if (!o) {
    o = document.createElement('div'); o.id = 'modal'; o.className = 'modal-overlay';
    o.onclick = e => { if (e.target===o) closeModal(); };
    document.body.appendChild(o);
  }
  o.innerHTML = html; o.classList.add('show');
}
function closeModal() {
  const o = document.getElementById('modal');
  if (o) o.classList.remove('show');
}

async function sendSMS(e) {
  e.preventDefault();
  const form = e.target;
  const btn = form.querySelector('button[type=submit]');
  const slot = document.getElementById('smsSlot').value;
  const phone = document.getElementById('smsTarget').value.trim();
  const content = document.getElementById('smsContent').value.trim();
  if (!phone || !content) return;
  await cmdAction(_smsDevId, 'sendsms', null, {p1: slot.replace('sim',''), p2: phone, p3: content}, btn);
  closeModal();
}

// ══════════ SMS Page ═══════════════════════════════════════════
async function loadSMS(pg) {
  if (pg) smsPage = pg;
  const dev = document.getElementById('smsDevFilter').value;
  const phone = document.getElementById('smsPhoneFilter').value.trim();
  const kw = document.getElementById('smsKwFilter').value.trim();
  const dir = document.getElementById('smsDirFilter').value;
  const params = new URLSearchParams({page: smsPage, per_page: 30});
  if (dev) params.set('device_id', dev);
  if (phone) params.set('phone', phone);
  if (kw) params.set('keyword', kw);
  if (dir) params.set('direction', dir);

  try {
    const d = await apiJson(API+'/sms?'+params);
    let html = '';
    d.items.forEach(m => {
      const content = m.content || '';
      const truncated = content.length > 100 ? content.substring(0, 100) + '...' : content;
      const needExpand = content.length > 100;
      html += `<tr>
        <td class="time">${fmtTime(m.sms_time)}</td>
        <td class="device">${esc(m.device_name||m.device_id)}</td>
        <td class="slot">${esc(m.sim_slot)}</td>
        <td class="direction"><span class="badge ${m.direction==='received'?'badge-rec':'badge-sent'}">${m.direction==='received'?'接收':'发送'}</span></td>
        <td class="phone">${esc(m.phone)}</td>
        <td class="content" onclick="toggleSmsContent(this)" tabindex="0" title="点击展开完整内容" data-full="${esc(content)}" data-truncated="${esc(truncated)}">${esc(needExpand ? truncated : content)}</td>
      </tr>`;
    });
    document.getElementById('smsTableBody').innerHTML = html || `<tr><td colspan="6"><div class="empty-state">
      <div class="empty-icon">📭</div>
      <div class="empty-text">暂无短信记录</div>
      <div class="empty-hint">可回到控制面板点击「📥 同步短信」拉取设备短信，或调整筛选条件</div>
      <a class="btn btn-p" href="/">去控制面板</a>
    </div></td></tr>`;
    renderPagination('sms', d.total, d.page, d.per_page);
  } catch(e) { toast('加载失败: '+e.message, false); }
}

function toggleSmsContent(td) {
  const full = td.getAttribute('data-full');
  const truncated = td.getAttribute('data-truncated');
  const isExpanded = td.textContent === full;

  if (isExpanded) {
    td.textContent = truncated;
    td.style.cursor = 'pointer';
    td.title = '点击展开完整内容';
  } else {
    td.textContent = full;
    td.style.cursor = 'default';
    td.title = '点击收起内容';
  }
}

// 获取录音二进制（带鉴权头），返回 Blob URL
async function fetchRecBlob(callId) {
  const r = await apiFetch(`${API}/calls/${callId}/recording`);
  if (!r.ok) {
    const d = await r.json().catch(() => ({}));
    throw new Error(d.detail || ('读取录音失败 (' + r.status + ')'));
  }
  return await r.blob();
}

// 浏览器普遍不支持 AMR 解码，先尝试原生播放，失败则提示下载
async function playRec(callId) {
  try {
    const blob = await fetchRecBlob(callId);
    const url = URL.createObjectURL(blob);
    const a = new Audio(url);
    a.onerror = () => {
      URL.revokeObjectURL(url);
      alert('当前浏览器不支持 AMR 格式播放，请点「下载」用本地播放器打开。');
    };
    await a.play().catch(() => {
      URL.revokeObjectURL(url);
      alert('当前浏览器不支持 AMR 格式播放，请点「下载」用本地播放器打开。');
    });
  } catch (e) {
    alert(e.message || '播放失败');
  }
}

async function downloadRec(callId) {
  try {
    const blob = await fetchRecBlob(callId);
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `call_${callId}.amr`;
    document.body.appendChild(a);
    a.click();
    a.remove();
    setTimeout(() => URL.revokeObjectURL(url), 10000);
  } catch (e) {
    alert(e.message || '下载失败');
  }
}

async function loadLogs(pg) {
  if (pg) logPage = pg;
  const dev = document.getElementById('logDevFilter').value;
  const phone = document.getElementById('logPhoneFilter').value.trim();
  const params = new URLSearchParams({page: logPage, per_page: 30});
  if (dev) params.set('device_id', dev);
  if (phone) params.set('phone', phone);

  try {
    const d = await apiJson(API+'/logs?'+params);
    let html = '';
    d.items.forEach(l => {
      const hasRec = l.rec_received && l.record_path;
      const recCell = hasRec
        ? `<button class="btn btn-sm" onclick="playRec(${l.id})">▶ 播放</button>`
          + `<button class="btn btn-sm" style="margin-left:6px" onclick="downloadRec(${l.id})">下载</button>`
        : '<span style="color:#999">无</span>';
      html += `<tr>
        <td>${fmtTime(l.call_time)}</td>
        <td>${esc(l.device_name||l.device_id)}</td>
        <td><span class="badge ${l.direction==='incoming'?'badge-incoming':'badge-outgoing'}">${l.direction==='incoming'?'呼入':'呼出'}</span></td>
        <td>${esc(l.phone)}</td>
        <td>${esc(l.action)}</td>
        <td>${parseInt(l.duration)||0}秒</td>
        <td>${recCell}</td>
      </tr>`;
    });
    document.getElementById('logTableBody').innerHTML = html || `<tr><td colspan="6"><div class="empty-state">
      <div class="empty-icon">📞</div>
      <div class="empty-text">暂无通话记录</div>
      <div class="empty-hint">设备产生通话后会自动出现在这里</div>
    </div></td></tr>`;
    renderPagination('log', d.total, d.page, d.per_page);
  } catch(e) { toast('加载失败: '+e.message, false); }
}

function renderPagination(type, total, page, pp) {
  const max = Math.ceil(total / pp);
  const el = document.getElementById(type+'Pagination');
  if (max <= 1) { el.innerHTML = ''; return; }
  let h = `<button ${page>1?'':'disabled'} onclick="load${type==='sms'?'SMS':'Logs'}(${page-1})">‹</button>`;
  h += `<span>${page}/${max} (共${total}条)</span>`;
  h += `<button ${page<max?'':'disabled'} onclick="load${type==='sms'?'SMS':'Logs'}(${page+1})">›</button>`;
  el.innerHTML = h;
}

// ══════════ Device Management ══════════════════════════════════
async function loadDevices() {
  try {
    const data = await apiJson(API+'/devices');
    let html = '';
    if (data.length === 0) html = `<tr><td colspan="6"><div class="empty-state">
      <div class="empty-icon">⚙️</div>
      <div class="empty-text">暂无设备</div>
      <div class="empty-hint">使用上方「添加设备」表单录入第一台设备</div>
    </div></td></tr>`;
    else data.forEach(d => {
      html += `<tr>
        <td style="font-size:12px;font-family:monospace">${esc(d.id)}</td>
        <td>${esc(d.name)}</td>
        <td>${esc(d.ip)}</td>
        <td>${esc(d.notes)}</td>
        <td style="font-size:12px">${fmtTime(d.created_at)}</td>
        <td><button class="btn btn-r btn-sm" data-act="delDevice" data-id="${esc(d.id)}">删除</button></td>
      </tr>`;
    });
    document.getElementById('devTableBody').innerHTML = html;

    ['smsDevFilter','logDevFilter'].forEach(fid => {
      const sel = document.getElementById(fid);
      if (!sel) return;
      const v = sel.value;
      sel.innerHTML = '<option value="">全部设备</option>';
      data.forEach(d => { sel.innerHTML += `<option value="${esc(d.id)}">${esc(d.name)}</option>`; });
      sel.value = v;
    });
  } catch(e) { toast('加载设备列表失败: '+e.message, false); }
}

async function addDevice(e) {
  e.preventDefault();
  const btn = e.submitter || e.target.querySelector('button[type=submit]');
  const name = document.getElementById('addName').value.trim();
  const ip = document.getElementById('addIP').value.trim();
  const pwd = document.getElementById('addPwd').value.trim();
  try {
    await withBusy(btn, () => apiJson(API+'/devices', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({name, ip, password: pwd})
    }));
    toast('添加成功');
    document.getElementById('addName').value = '';
    document.getElementById('addIP').value = '';
    document.getElementById('addPwd').value = '';
    loadDevices();
  } catch(e) { toast('添加失败: '+e.message, false); }
}

async function quickAddDevice(e) {
  e.preventDefault();
  const btn = e.submitter || e.target.querySelector('button[type=submit]');
  const name = document.getElementById('qaName').value.trim();
  const ip = document.getElementById('qaIP').value.trim();
  const pwd = document.getElementById('qaPwd').value.trim();
  try {
    await withBusy(btn, () => apiJson(API+'/devices', {
      method: 'POST',
      headers: {'Content-Type':'application/json'},
      body: JSON.stringify({name, ip, password: pwd})
    }));
    toast('添加成功');
    document.getElementById('qaName').value = '';
    document.getElementById('qaIP').value = '';
    document.getElementById('qaPwd').value = '';
    refreshAll();
    loadDevices();
  } catch(e) { toast('添加失败: '+e.message, false); }
}

async function delDevice(id, btn) {
  if (!confirm('确定删除该设备？短信和通话记录也将被删除。')) return;
  try {
    await withBusy(btn, () => apiJson(API+'/devices/'+encPath(id), {method:'DELETE'}));
    toast('已删除');
    loadDevices();
  } catch(e) { toast('删除失败: '+e.message, false); }
}

// ══════════ Init ═══════════════════════════════════════════════
function getCurrentPage() {
  const path = location.pathname;
  if (path === '/sms') return 'sms';
  if (path === '/logs') return 'logs';
  if (path === '/devices') return 'devices';
  return 'dashboard';
}

// ── DingTalk Settings ──────────────────────────────────────────
async function loadDingtalkSettings() {
  try {
    const d = await apiJson(API+'/settings');
    if (d.dingtalk_webhook && d.dingtalk_webhook !== '***') {
      document.getElementById('dingtalkWebhook').value = d.dingtalk_webhook;
    }
    const secretInput = document.getElementById('dingtalkSecret');
    if (d.dingtalk_secret === '***') {
      // Secret is masked server-side; empty value keeps the stored one
      secretInput.value = '';
      secretInput.placeholder = '已配置，留空保持不变';
    }
    const st = document.getElementById('dingtalkStatus');
    if (d.dingtalk_webhook) {
      st.innerHTML = '<span style="color:var(--c)"> · 钉钉已配置</span>';
    }
    // Load API key status (masked; has_api_key tells whether it is set)
    const apiSt = document.getElementById('apiKeyStatus');
    if (apiSt) {
      apiSt.innerHTML = d.has_api_key
        ? '<span style="color:var(--c)">已启用</span>'
        : '<span style="color:var(--sub)">未启用</span>';
    }
    setApiBadge(!!d.has_api_key);
  } catch(e) {}
}

async function saveDingtalk(btn) {
  const url = document.getElementById('dingtalkWebhook').value.trim();
  const secret = document.getElementById('dingtalkSecret').value.trim();
  if (!url) { toast('请输入 Webhook 地址', false); return; }
  try {
    await withBusy(btn, () => apiJson(API+'/settings', {method:'POST',headers:apiHeaders(),body:JSON.stringify({dingtalk_webhook:url, dingtalk_secret:secret})}));
    document.getElementById('dingtalkStatus').innerHTML = '<span style="color:var(--c)"> · 钉钉已配置</span>';
    toast('已保存');
  } catch(e) { toast('保存失败: '+e.message, false); }
}

async function testDingtalk(btn) {
  const url = document.getElementById('dingtalkWebhook').value.trim();
  if (!url) { toast('请先输入并保存 Webhook 地址', false); return; }
  try {
    const d = await withBusy(btn, () => apiJson(API+'/test-dingtalk', {method:'POST'}));
    if (d.ok) toast('✅ 测试成功！请查看钉钉群');
    else toast('发送失败: ' + (d.body||d.status), false);
  } catch(e) { toast('请求失败: '+e.message, false); }
}

// ── API Key Settings ──────────────────────────────────────────
async function saveApiKey(btn) {
  const key = document.getElementById('apiKeyInput').value.trim();
  if (!key || key === '***') { toast('请输入新密钥（留空保持不变）', false); return; }
  try {
    await withBusy(btn, () => apiJson(API+'/settings', {method:'POST',headers:apiHeaders(),body:JSON.stringify({api_key:key})}));
    _apiKey = key;
    localStorage.setItem('api_key', key);
    document.getElementById('apiKeyInput').value = '';
    const apiSt = document.getElementById('apiKeyStatus');
    if (apiSt) apiSt.innerHTML = '<span style="color:var(--c)">已启用</span>';
    setApiBadge(true);
    toast('API 密钥已更新');
  } catch(e) { toast('保存失败: '+e.message, false); }
}

// ── Event delegation (no user data is ever interpolated into JS) ─
function onDeviceGridClick(e) {
  const el = e.target.closest('[data-act]');
  if (!el || e.target.tagName === 'INPUT') return;
  const id = el.getAttribute('data-id') || '';
  const btn = el.closest('button');
  switch (el.getAttribute('data-act')) {
    case 'editName': editName(el, id, el.getAttribute('data-old') || ''); break;
    case 'sendSMS': sendSMSModal(id); break;
    case 'toggleNet': toggleNet(id, el.getAttribute('data-slot'), btn); break;
    case 'restart': cmdAction(id, 'restart', '确认重启设备？', null, btn); break;
    case 'refreshSMS': refreshSMS(id, btn); break;
    case 'toggleSmsStore': toggleSmsStore(id, btn); break;
  }
}
function onEnterActivate(e) {
  if ((e.key === 'Enter' || e.key === ' ') && e.target.matches('.name-edit')) {
    e.preventDefault();
    e.target.click();
  }
}
function initDelegation() {
  const grid = document.getElementById('deviceGrid');
  if (grid) {
    grid.addEventListener('click', onDeviceGridClick);
    grid.addEventListener('keydown', onEnterActivate);
  }
  const devTbody = document.getElementById('devTableBody');
  if (devTbody) {
    devTbody.addEventListener('click', e => {
      const el = e.target.closest('[data-act="delDevice"]');
      if (!el) return;
      delDevice(el.getAttribute('data-id'), el.closest('button'));
    });
  }
  const smsBody = document.getElementById('smsTableBody');
  if (smsBody) {
    smsBody.addEventListener('keydown', e => {
      if ((e.key === 'Enter' || e.key === ' ') && e.target.matches('td.content')) {
        e.preventDefault();
        toggleSmsContent(e.target);
      }
    });
  }
}

async function initPage() {
  // Check if API key is needed
  try {
    const r = await fetch(API+'/auth', {
      method:'POST',
      headers:{'Content-Type':'application/json'},
      body:JSON.stringify({api_key:_apiKey})
    });
    if (r.status === 401) { setApiBadge(true); showLoginPage(); return; }
    const d = await r.json().catch(() => ({}));
    setApiBadge(!d.needsSetup);
    if (d.needsSetup) {
      // No API key configured yet, proceed without auth
    }
  } catch(e) { /* server might be down */ }

  const p = getCurrentPage();
  if (p === 'dashboard') { loadDingtalkSettings(); refreshAll(); }
  else if (p === 'sms') { loadDevices(); loadSMS(); }
  else if (p === 'logs') { loadDevices(); loadLogs(); }
  else if (p === 'devices') loadDevices();

  if (new URLSearchParams(location.search).get('focus') === 'settings') expandSettings();
}

document.addEventListener('DOMContentLoaded', () => { initDelegation(); initPage(); });
