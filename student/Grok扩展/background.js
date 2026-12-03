/* 擂台榜 · Grok Bot 用量上报（后台）
 * 每分钟读一次 grok.com 的逐条用量明细，只累计 grok-bot 的记录，发给榜单电脑。
 * 从学员填好榜单地址和名字、点“保存”的那一刻开始算；开营日之前就保存好的，从开营日 0 点开始算。
 * 不需要开着用量页：插件直接带着浏览器里的 grok.com 登录状态去读。
 * 万一浏览器不让后台带登录状态，就借一个打开着的 grok.com 页面去读（任意页面都行）。
 * 自动恢复（2.4 起）：借用的标签页设成“不被内存节省程序休眠”；被休眠了、没反应了就自动刷新唤醒；
 * 标签页被关了就重新开一个；Chrome 窗口全关了就开一个最小化的小窗口来读；某一次读取卡住，90 秒后放弃、下一分钟重来；
 * 定时器丢了会自己补上。学员装好、登录一次之后不用再动它。只有 grok.com 登录过期时，需要学员重新登录（会弹系统通知提醒）。 */
importScripts('usage.js');

const VER = 'grok-2.5';
const USAGE_URL = 'https://grok.com/dashboard/usage';
const POLL_TIMEOUT_MS = 90 * 1000;   // 一次读取超过 90 秒还没完，就当它卡住了，下一分钟重来
const DEFAULT_SINCE = '2026-11-17';   // 开营日；榜单电脑设置了 start_date 时以榜单电脑为准
const FREEZE_MS = 6 * 3600 * 1000;   // 6 小时前的记录视为不会再变，记进“已结算”，之后不再重复下载
const DEFAULTS = {
  server: '', key: '', name: '', since: '', device: '', startAt: '',
  frozenStart: '', frozenUntil: '', frozen: [0, 0, 0, 0, 0],   // [总量, 输入, 输出, 缓存, 条数]
  counted: 0, status: null, lastPost: null, ownTab: 0, notified: '', frozenVer: '',
};
const fmt = n => Number(n).toLocaleString('en-US');
const pad = n => String(n).padStart(2, '0');
const today = () => { const d = new Date(); return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())}`; };
const clock = () => new Date().toTimeString().slice(0, 8);
const short = n => n >= 1e8 ? (n / 1e8).toFixed(1) + '亿' : n >= 1e4 ? Math.round(n / 1e4) + '万' : String(n);

function badge(text, ok) {
  try { chrome.action.setBadgeText({ text }); chrome.action.setBadgeBackgroundColor({ color: ok ? '#1f6f43' : '#b3251a' }); } catch (e) { /* 忽略 */ }
}

function loaded(id, ms) {
  return new Promise(res => {
    let timer = 0;
    const done = () => { clearTimeout(timer); try { chrome.tabs.onUpdated.removeListener(f); } catch (e) { /* 忽略 */ } res(); };
    const f = (tid, info) => { if (tid === id && info.status === 'complete') done(); };
    chrome.tabs.onUpdated.addListener(f);
    timer = setTimeout(done, ms || 25000);
    chrome.tabs.get(id).then(t => { if (t && t.status === 'complete' && !t.discarded) done(); }, done);
  });
}
// 标签页被内存节省程序休眠了、或者没反应：刷新一下把它唤醒
async function wake(id) {
  try { await chrome.tabs.reload(id); } catch (e) { return false; }
  await loaded(id);
  return true;
}
// 不让 Chrome 的内存节省程序把这个标签页休眠
async function keepAwake(t) {
  try { if (t && t.autoDiscardable !== false) await chrome.tabs.update(t.id, { autoDiscardable: false }); } catch (e) { /* 忽略 */ }
}
// 自己开一个固定的 grok.com 小标签页（不抢焦点，缩在标签栏最左边）；Chrome 一个窗口都没有时，开一个最小化的小窗口
async function openOwn(c) {
  let t = null;
  try { t = await chrome.tabs.create({ url: USAGE_URL, active: false, pinned: true, index: 0 }); }
  catch (e) {
    try { const w = await chrome.windows.create({ url: USAGE_URL, focused: false, state: 'minimized' }); t = w && w.tabs && w.tabs[0]; }
    catch (e2) { return null; }
  }
  if (!t) return null;
  c.ownTab = t.id;
  await keepAwake(t);
  await loaded(t.id);
  return t;
}
async function tryTab(t, startISO, endISO) {
  for (const world of ['MAIN', 'ISOLATED']) {   // 先在页面自己的环境里读（和用量页读数据的方式完全一样）
    try {
      const run = chrome.scripting.executeScript({ target: { tabId: t.id }, world, func: collectGrokUsage, args: [startISO, endISO] });
      const stuck = new Promise(res => setTimeout(() => res('stuck'), 30000));   // 页面被冻住时可能一直没回应
      const out = await Promise.race([run, stuck]);
      if (out === 'stuck') return null;
      const r = out && out[0];
      if (r && r.result && (r.result.ok || r.result.why !== 'network')) return r.result;
    } catch (e) { /* 换一种方式 */ }
  }
  return null;
}
async function viaTab(c, startISO, endISO) {
  let tabs = [];
  try { tabs = await chrome.tabs.query({ url: 'https://grok.com/*' }); } catch (e) { /* 忽略 */ }
  tabs.sort((x, y) => (y.id === c.ownTab) - (x.id === c.ownTab));   // 先用插件自己开的那个
  let last = null;
  for (const t of tabs) {
    const mine = t.id === c.ownTab;
    if (mine || t.pinned) await keepAwake(t);
    if (t.discarded) await wake(t.id);              // 被休眠了：唤醒（休眠的页面学员反正没在看）
    let r = await tryTab(t, startISO, endISO);
    if (!r && mine && await wake(t.id)) r = await tryTab(t, startISO, endISO);   // 自己的标签页没反应：刷新再试；学员正在用的页面不去刷新
    if (r && r.ok) return r;
    if (r && !last) last = r;
  }
  if (!tabs.some(t => t.id === c.ownTab)) {        // 自己的标签页被关掉了（或者从来没开过）：重新开一个
    const t = await openOwn(c);
    if (t) {
      const r = await tryTab(t, startISO, endISO);
      if (r && r.ok) return r;
      if (r) last = r;
    }
  }
  return last;
}
function notify(c, kind, msg) {   // 只在状态变坏的那一刻提醒一次，不反复弹
  if (c.notified === kind) return;
  c.notified = kind;
  if (!kind) return;
  try { chrome.notifications.create('leitai-' + kind, { type: 'basic', iconUrl: 'icon128.png', title: '擂台榜 · Grok Bot 用量上报', message: msg, priority: 2 }); } catch (e) { /* 忽略 */ }
}

let running = null;
function poll(reason) {
  if (!running) {
    const cap = new Promise(res => setTimeout(() => res({ status: { ok: false, msg: '这一次读取太久没完成，下一分钟自动重试', at: Date.now() } }), POLL_TIMEOUT_MS));
    running = Promise.race([doPoll(reason), cap]).finally(() => { running = null; });
  }
  return running;
}

async function doPoll(reason) {
  const c = await chrome.storage.local.get(DEFAULTS);
  if (!c.device) c.device = 'grok-' + Math.random().toString(36).slice(2, 10);
  const now = Date.now();
  if (!c.startAt && c.server && c.name) c.startAt = new Date(now).toISOString();   // 第一次接上榜单的时刻
  if (!c.startAt) {
    c.status = { ok: false, msg: '还没开始计算：填好榜单地址、选好名字、点“保存”后，从那一刻开始计算 Grok Bot 用量。', at: now };
    await chrome.storage.local.set(c); badge('', true); return c;
  }
  // 一律从开营日 0 点开始算：grok.com 上的明细一直都在，扩展重装、换网络、断网之后都会把整段重新读回来
  const day = c.since || DEFAULT_SINCE;
  const dayISO = day ? new Date(day + 'T00:00:00').toISOString() : '';
  const startISO = dayISO || c.startAt;
  // 开营日变了，或者插件升级了：从开营日 0 点起整段重新读一遍，保证一条不漏
  if (c.frozenStart !== startISO || c.frozenVer !== VER) { c.frozenStart = startISO; c.frozenUntil = startISO; c.frozen = [0, 0, 0, 0, 0]; c.counted = 0; c.frozenVer = VER; }

  const endISO = new Date(now + 24 * 3600 * 1000).toISOString();
  let res = await collectGrokUsage(c.frozenUntil, endISO), via = '后台直接读取';
  if (!res.ok && res.why !== 'network') {   // Chrome 常常不让插件在后台带网站的登录状态：借 grok.com 页面去读
    const t = await viaTab(c, c.frozenUntil, endISO);
    if (t) { res = t; if (t.ok) via = '借 grok.com 页面读取（标签栏里那个固定的 grok.com 标签页请别关）'; }
  }
  if (!res.ok) {
    const msg = res.why === 'network' ? '连不上 grok.com，请检查网络'
      : res.why === 'auth' ? '这个 Chrome 里还没登录 grok.com，或者登录的不是 Grok Bot 用的账号：请在标签栏最左边那个 grok.com 标签页（或新开 grok.com）里登录，登录后点“立即读取一次”'
      : `grok.com 返回的内容看不懂（HTTP ${res.status}），请截图发给老师`;
    c.status = { ok: false, msg, at: now };
    if (res.why === 'auth') notify(c, 'auth', 'grok.com 的登录过期了，Grok Bot 用量暂停上报。请在 Chrome 标签栏最左边的 grok.com 标签页里重新登录。');
    await chrome.storage.local.set(c);
    badge('!', false);
    return c;
  }

  // 本次下载到的（“已结算”时间点之后的）grok-bot 记录：去重后求和
  const seen = new Set(), live = [0, 0, 0, 0, 0], cutoff = now - FREEZE_MS, move = [0, 0, 0, 0, 0];
  let newest = '';
  for (const [id, t, tot, inp, out, cac] of res.items) {
    if (id && seen.has(id)) continue; if (id) seen.add(id);
    const row = [tot, inp, out, cac, 1];
    row.forEach((v, i) => { live[i] += v; });
    if (Date.parse(t) < cutoff) row.forEach((v, i) => { move[i] += v; });
    if (t > newest) newest = t;
  }
  const total = c.frozen.map((v, i) => v + live[i]);
  if (!res.truncated && cutoff > Date.parse(c.frozenUntil)) {             // 把 6 小时前的记录挪进“已结算”，下次只下载之后的
    c.frozen = c.frozen.map((v, i) => v + move[i]);
    c.frozenUntil = new Date(cutoff).toISOString();
  }
  c.counted = Math.max(c.counted || 0, total[0]);
  notify(c, '', '');   // 恢复正常：下次再出问题时还会提醒
  const before = now < Date.parse(startISO);
  c.status = { ok: true, at: now, via, since: startISO, total: total[0], input: total[1], output: total[2], cached: total[3], count: total[4], newest, before };

  if (c.server && c.name) {
    try {
      const r = await fetch(c.server.replace(/\/+$/, '') + '/api/token', {
        method: 'POST', headers: { 'Content-Type': 'application/json; charset=utf-8' }, signal: AbortSignal.timeout(20000),
        body: JSON.stringify({ name: c.name, key: c.key, device: c.device, ver: VER, since: startISO,
          total: c.counted, input: total[1], output: total[2], cached: total[3], requests: total[4],
          sources: { grok: { total: c.counted, count: total[4], newest } } }),
      });
      const j = await r.json().catch(() => null);
      if (j && j.ok && j.since && j.since !== c.since) c.since = j.since;   // 跟着榜单电脑的开营日期走，下一分钟起生效
      c.lastPost = (r.ok && j && j.ok) ? { ok: true, msg: `${clock()} 已上报，计入 ${fmt(c.counted)} tokens`, at: now }
        : { ok: false, msg: `榜单电脑没有接受：${(j && j.error) || ('HTTP ' + r.status)}`, at: now };
    } catch (e) { c.lastPost = { ok: false, msg: `连不上榜单电脑 ${c.server}（用量不会丢，下一分钟再报）`, at: now }; }
  } else c.lastPost = { ok: false, msg: '还没填榜单地址和姓名：点插件图标填写', at: now };

  await chrome.storage.local.set(c);
  badge(c.lastPost.ok ? short(c.counted) : '!', c.lastPost.ok);
  return c;
}

chrome.alarms.onAlarm.addListener(a => { if (a.name === 'poll') poll('alarm'); });
function setup() { chrome.alarms.create('poll', { periodInMinutes: 1 }); poll('start'); }
// 后台每次被唤醒都检查一下：每分钟的定时器还在不在，不在就补上（防止 Chrome 更新、崩溃后定时器丢失）
try { chrome.alarms.get('poll').then(a => { if (!a) setup(); }, () => setup()); } catch (e) { /* 忽略 */ }
chrome.runtime.onInstalled.addListener(setup);
chrome.runtime.onStartup.addListener(setup);
chrome.runtime.onMessage.addListener((m, sender, send) => {
  if (m && m.type === 'poll') { poll('popup').then(send, e => send({ status: { ok: false, msg: '插件出错：' + (e && e.message) } })); return true; }
});
if (typeof module !== 'undefined') module.exports = { poll, doPoll };
