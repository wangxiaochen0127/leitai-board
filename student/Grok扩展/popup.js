const $ = id => document.getElementById(id);
const fmt = n => Number(n || 0).toLocaleString('en-US');
let since = '';
function fill(names, cur) {
  const sel = $('name'); sel.innerHTML = '';
  const o0 = document.createElement('option'); o0.value = ''; o0.textContent = '请选择你的名字'; sel.appendChild(o0);
  names.forEach(n => { const o = document.createElement('option'); o.value = n; o.textContent = n; if (n === cur) o.selected = true; sel.appendChild(o); });
}
function show(c) {
  const s = c && c.status, el = $('state'), L = [];
  if (!s) { el.className = ''; el.textContent = '还没读过，点“立即读取一次”。'; return; }
  if (!s.ok) { el.className = 'bad'; el.textContent = s.msg; return; }
  const from = new Date(s.since).toLocaleString('zh-CN', { hour12: false });
  L.push(`Grok Bot 用量（${from} 起）：${fmt(s.total)} tokens，共 ${fmt(s.count)} 次请求`);
  if (s.before) L.push(`还没到开营时间，从 ${from} 开始计算，之前的用量不计入`);
  if (s.newest) L.push(`最近一次请求：${new Date(s.newest).toLocaleString('zh-CN', { hour12: false })}`);
  L.push(`读取时间：${new Date(s.at).toTimeString().slice(0, 8)}（每分钟自动读一次，只算 Grok Bot，不算 Cursor）`);
  if (c.lastPost) L.push((c.lastPost.ok ? '上报正常：' : '上报失败：') + c.lastPost.msg);
  el.className = c.lastPost && c.lastPost.ok ? 'ok' : '';
  el.textContent = L.join('\n');
}
async function refresh() {
  $('state').textContent = '正在读取…'; $('state').className = '';
  try { show(await chrome.runtime.sendMessage({ type: 'poll' })); } catch (e) { $('state').textContent = '插件后台没有回应：' + (e && e.message); }
}
async function load(cur) {
  const server = $('server').value.trim().replace(/\/+$/, '');
  if (/grok\.com|cursor\.com|x\.ai/i.test(server)) { $('msg').textContent = '这里要填榜单电脑的地址（老师给的），不是 Grok 的网址'; return false; }
  if (!/^https?:\/\/\S+$/.test(server)) { $('msg').textContent = '地址要以 http:// 开头'; return false; }
  $('msg').textContent = '正在连接…';
  try {
    const r = await fetch(server + '/api/names?key=' + encodeURIComponent($('key').value));
    const j = await r.json().catch(() => null);
    if (r.status === 403) { $('msg').textContent = '上报口令不对'; return false; }
    if (!r.ok || !j || !Array.isArray(j.names)) { $('msg').textContent = '这个地址不是榜单电脑，请向老师确认地址'; return false; }
    since = j.since || ''; fill(j.names, cur); $('msg').textContent = `已连上，共 ${j.names.length} 人。选好名字后点保存`; return true;
  } catch (e) { $('msg').textContent = '连不上榜单电脑，请确认地址，并确认和它连着同一个 Wi‑Fi'; return false; }
}
(async () => {
  const c = await chrome.storage.local.get({ server: '', key: '', name: '', since: '', status: null, lastPost: null });
  $('server').value = c.server; $('key').value = c.key; since = c.since;
  if (c.name) fill([c.name], c.name);
  show(c);
  $('now').addEventListener('click', refresh);
  $('load').addEventListener('click', () => load($('name').value));
  $('save').addEventListener('click', async () => {
    const server = $('server').value.trim().replace(/\/+$/, ''), name = $('name').value;
    if (!server || !name) { $('msg').textContent = '请先获取名单并选好名字'; return; }
    await chrome.storage.local.set({ server, key: $('key').value, name, since });
    $('msg').textContent = '已保存，正在读取并上报…';
    await refresh();
    $('msg').textContent = '已保存。以后每分钟自动上报，不用开着任何网页。';
  });
})();
