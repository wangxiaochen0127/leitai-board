#!/usr/bin/env node
/*
 * 擂台榜 · token 上报程序（装在学员电脑上）
 *
 * 每 10 秒读一次本机四个平台的用量记录，把累计 token 相加后发给榜单电脑：
 *   WorkBuddy   ~/.workbuddy/projects/…/*.jsonl                每次请求的真实 token
 *   Claude      ~/.claude/projects/…/*.jsonl（Claude Code）以及桌面版的本机会话记录   真实 token
 *   Codex       ~/.codex/sessions/…/rollout-*.jsonl             真实 token
 *   Grok Bot    真实 token 只记在云端账号的用量页里，本机没有记录，所以不计入（不做估算）
 * 只读「用了多少 token」这些数字，不上传任何对话内容。
 * 用 WorkBuddy 自带的 Node 运行，不需要另外安装东西。
 *
 * 用法：双击同文件夹里的「启动上报」。也可以命令行运行：
 *   node token-reporter.js            正常运行
 *   node token-reporter.js --dry      只在本机显示各平台用量，不上报（排查用）
 *   node token-reporter.js --once     上报一次就退出（测试用）
 *   node token-reporter.js --probe    探测本机各平台把用量记在哪里、是什么格式，结果存成「探测结果.txt」
 *                                     （只输出文件位置、字段名和数字，不含任何对话内容）
 *   可选参数：--name=张三 --server=http://192.168.1.8:8765 --key=口令
 *             --home=WorkBuddy目录 --claude=Claude目录 --codex=Codex目录 --grok=GrokBot数据目录
 */
'use strict';
const fs = require('fs'), path = require('path'), os = require('os'), readline = require('readline'), crypto = require('crypto'), zlib = require('zlib');

const VER = '2.0';
const CFG_PATH = path.join(__dirname, '上报配置.json');
const GROK_STATE = path.join(os.homedir(), '.leitai-grok-seen.json');
const ARG = {};
process.argv.slice(2).forEach(a => { const m = a.match(/^--([a-z]+)(?:=(.*))?$/); if (m) ARG[m[1]] = m[2] === undefined ? true : m[2]; });
const SCAN_MS = 10000, HEARTBEAT_MS = 30000;
const HOME = os.homedir(), APPDATA = process.env.APPDATA || path.join(HOME, 'AppData', 'Roaming');

function now() { const d = new Date(), p = n => String(n).padStart(2, '0'); return `${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`; }
function whenText(ms) { const d = new Date(ms), p = n => String(n).padStart(2, '0'); return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`; }
function say(s) { console.log(`[${now()}] ${s}`); }
function wan(n) { return n >= 1e8 ? (n / 1e8).toFixed(2) + ' 亿' : n >= 1e4 ? (n / 1e4).toFixed(1) + ' 万' : String(Math.round(n)); }
const zero = () => ({ total: 0, input: 0, output: 0, cached: 0, requests: 0 });
function tsOf(v) { if (typeof v === 'number') return v < 1e11 ? v * 1000 : v; const t = Date.parse(v); return isNaN(t) ? 0 : t; }
const num = v => (typeof v === 'number' && isFinite(v) && v > 0) ? v : 0;

/* ---------- 配置 ---------- */
function loadCfg() {
  let c = {};
  try { c = JSON.parse(fs.readFileSync(CFG_PATH, 'utf8').replace(/^\uFEFF/, '')); } catch (e) { /* 第一次运行还没有配置 */ }
  if (ARG.name) c.name = String(ARG.name);
  if (ARG.server) c.server = String(ARG.server);
  if (ARG.key) c.key = String(ARG.key);
  c.server = String(c.server || '').trim().replace(/\/+$/, '');
  if (/榜单电脑|x\.x/.test(c.server)) c.server = '';
  c.name = String(c.name || '').trim();
  c.key = String(c.key || '');
  return c;
}
// 从开营日 0 点开始算（榜单电脑 config.json 的 start_date）。本机记录一直都在，所以重装、换网络、关掉再开都会把整段补回来。
function sinceOf(c) {
  const d = c.since ? Date.parse(c.since + 'T00:00:00') : NaN;
  return isFinite(d) ? d : (Date.parse(c.startAt || '') || 0);
}
function saveCfg(c) {
  if (ARG.once || ARG.dry) return;
  try { fs.writeFileSync(CFG_PATH, JSON.stringify({ server: c.server, key: c.key, name: c.name, since: c.since || '', startAt: c.startAt || '' }, null, 2), 'utf8'); } catch (e) { say('配置没能保存：' + e.message); }
}
function ask(q) {
  return new Promise(res => { const rl = readline.createInterface({ input: process.stdin, output: process.stdout }); rl.question(q, a => { rl.close(); res(a.trim()); }); });
}
async function http(method, url, body) {
  const ctl = new AbortController(), t = setTimeout(() => ctl.abort(), 6000);
  try {
    const r = await fetch(url, { method, signal: ctl.signal, headers: body ? { 'Content-Type': 'application/json; charset=utf-8' } : {}, body: body ? JSON.stringify(body) : undefined });
    let j = null; try { j = await r.json(); } catch (e) { /* 不是 JSON */ }
    return { status: r.status, json: j };
  } finally { clearTimeout(t); }
}

/* ---------- 通用：增量读取一批 .jsonl 文件 ---------- */
const SKIP_DIR = new Set(['node_modules', '.git', 'outputs', 'uploads', 'mnt', 'skills', 'Cache', 'Code Cache', 'GPUCache', 'blob_storage']);
function listFiles(dir, depth, maxDepth, want, out) {
  if (out.length > 60000) return out;
  let ents = [];
  try { ents = fs.readdirSync(dir, { withFileTypes: true }); } catch (e) { return out; }
  for (const e of ents) {
    const p = path.join(dir, e.name);
    if (e.isDirectory()) { if (depth < maxDepth && !SKIP_DIR.has(e.name)) listFiles(p, depth + 1, maxDepth, want, out); }
    else if (want(e.name)) out.push(p);
  }
  return out;
}
const tails = new Map();   // 文件 → {off, rest, st（各平台自己的状态）}
function readNew(file, onLine) {
  let st; try { st = fs.statSync(file); } catch (e) { return; }
  let rec = tails.get(file);
  if (!rec || st.size < rec.off) { rec = { off: 0, rest: '', st: (rec && rec.st) || {} }; tails.set(file, rec); }   // 新文件，或文件被重写：从头再读（各平台自己去重）
  if (st.size === rec.off) return;
  let fd;
  try {
    fd = fs.openSync(file, 'r');
    const buf = Buffer.alloc(Math.min(st.size - rec.off, 64 * 1024 * 1024));
    const n = fs.readSync(fd, buf, 0, buf.length, rec.off);
    const text = rec.rest + buf.toString('utf8', 0, n), cut = text.lastIndexOf('\n');
    if (cut >= 0) { for (const line of text.slice(0, cut).split('\n')) if (line) onLine(line, rec.st); rec.rest = text.slice(cut + 1); }
    else rec.rest = text;   // 最后一行还没写完，留到下次
    rec.off += n;
  } catch (e) { /* 文件正被占用，下次再读 */ } finally { if (fd !== undefined) try { fs.closeSync(fd); } catch (e) { /* 忽略 */ } }
}

/* ---------- 四个平台 ---------- */
const SUM = { workbuddy: zero(), claude: zero(), codex: zero(), grok: zero() };
const FOUND = { workbuddy: 0, claude: 0, codex: 0, grok: 0 };
let SINCE = 0;

// WorkBuddy：每次请求一行，providerData.usage；inputTokens 已包含缓存命中的部分
const WB_HOME = ARG.home ? String(ARG.home) : (process.env.WORKBUDDY_HOME || path.join(HOME, '.workbuddy'));
const wbSeen = new Set();
function wbLine(line) {
  if (line.indexOf('"usage"') < 0) return;
  let o; try { o = JSON.parse(line); } catch (e) { return; }
  const pd = o && o.providerData, u = pd && pd.usage;
  if (!u || typeof u !== 'object') return;
  const id = pd.messageId || o.id || line.length + ':' + o.timestamp;
  if (wbSeen.has(id)) return; wbSeen.add(id);
  if (SINCE && tsOf(o.timestamp) < SINCE) return;
  const inp = num(u.inputTokens), out = num(u.outputTokens);
  let cached = 0;
  if (Array.isArray(u.inputTokensDetails)) for (const d of u.inputTokensDetails) cached += num(d && d.cached_tokens);
  else if (pd.rawUsage) cached = num(pd.rawUsage.prompt_cache_hit_tokens);
  const s = SUM.workbuddy; s.total += num(u.totalTokens) || (inp + out); s.input += inp; s.output += out; s.cached += Math.min(cached, inp); s.requests += 1;
}

// Claude：type=assistant 的行里有 message.usage；同一条消息会写多行，按 message.id + requestId 去重
const CLAUDE_HOME = ARG.claude ? String(ARG.claude) : (process.env.CLAUDE_CONFIG_DIR || path.join(HOME, '.claude'));
const CLAUDE_ROOTS = ARG.claude ? [CLAUDE_HOME] : [
  path.join(CLAUDE_HOME, 'projects'),
  path.join(HOME, 'Library', 'Application Support', 'Claude', 'local-agent-mode-sessions'),
  path.join(HOME, 'Library', 'Application Support', 'Claude-3p', 'local-agent-mode-sessions'),
  path.join(APPDATA, 'Claude', 'local-agent-mode-sessions'),
  path.join(APPDATA, 'Claude-3p', 'local-agent-mode-sessions'),
  path.join(HOME, '.config', 'Claude', 'local-agent-mode-sessions'),
];
const clSeen = new Map();   // 消息 ID → 已计入的 [input, output, cached]
const CL_CHECK = { input: 0, output: 0, turns: 0 }, clTurnSeen = new Set();   // 桌面版每个回合结束时记的汇总数，只用来核对
function claudeLine(line) {
  if (line.indexOf('"usage"') < 0) return;
  if (line.indexOf('"model_usage_since_last_result"') >= 0 || line.indexOf('"modelUsage"') >= 0) {
    let r; try { r = JSON.parse(line); } catch (e) { return; }
    if (r && r.modelUsage && !r.message) {
      const id = r.uuid || (r.session_id + ':' + r.duration_api_ms + ':' + r.total_cost_usd);
      if (clTurnSeen.has(id)) return; clTurnSeen.add(id);
      if (SINCE && tsOf(r.timestamp || r._audit_timestamp) < SINCE) return;
      const mu = r.model_usage_since_last_result || r.modelUsage;
      for (const k in mu) { const x = mu[k] || {}; CL_CHECK.input += num(x.inputTokens) + num(x.cacheReadInputTokens) + num(x.cacheCreationInputTokens); CL_CHECK.output += num(x.outputTokens); }
      CL_CHECK.turns += 1;
    }
    return;
  }
  if (line.indexOf('"assistant"') < 0) return;
  let o; try { o = JSON.parse(line); } catch (e) { return; }
  const m = o && o.message, u = m && m.usage;
  if (!u || typeof u !== 'object' || o.type !== 'assistant') return;
  if (SINCE && tsOf(o.timestamp) < SINCE) return;
  const fresh = num(u.input_tokens) + num(u.cache_creation_input_tokens), cached = num(u.cache_read_input_tokens), out = num(u.output_tokens);
  if (!fresh && !cached && !out) return;
  const key = m.id || o.uuid || '', prev = clSeen.get(key), s = SUM.claude;   // 桌面版同一条消息会同时记在 audit.jsonl 和会话记录里，所以只按消息 ID 去重
  const cur = [fresh + cached, out, cached];
  if (!prev) { clSeen.set(key, cur); s.requests += 1; s.input += cur[0]; s.output += cur[1]; s.cached += cur[2]; s.total += cur[0] + cur[1]; return; }
  // 同一条消息的后续行：只补上增加的部分
  const d = cur.map((v, i) => Math.max(0, v - prev[i]));
  if (d[0] || d[1] || d[2]) { clSeen.set(key, cur.map((v, i) => Math.max(v, prev[i]))); s.input += d[0]; s.output += d[1]; s.cached += d[2]; s.total += d[0] + d[1]; }
}

// Codex：event_msg / token_count 里的 total_token_usage 是整场会话的累计数，要取相邻两次的差；input_tokens 已包含 cached_input_tokens
const CODEX_HOME = ARG.codex ? String(ARG.codex) : (process.env.CODEX_HOME || path.join(HOME, '.codex'));
function codexLine(line, st) {
  if (line.indexOf('token_count') < 0) return;
  let o; try { o = JSON.parse(line); } catch (e) { return; }
  const p = o && o.payload, info = p && p.type === 'token_count' ? p.info : null;
  if (!info || typeof info !== 'object') return;
  const tot = info.total_token_usage, last = info.last_token_usage;
  const pick = x => x ? [num(x.input_tokens), num(x.output_tokens), num(x.cached_input_tokens), num(x.total_tokens) || (num(x.input_tokens) + num(x.output_tokens))] : null;
  const T = pick(tot), L = pick(last);
  if (!T && !L) return;
  let d;
  if (!st.hi) { d = L || T; st.hi = T || L; }          // 这个文件里的第一条：只算刚完成的这一次（续接的会话会带着以前的累计数）
  else if (T) { d = T.map((v, i) => Math.max(0, v - st.hi[i])); st.hi = T.map((v, i) => Math.max(v, st.hi[i])); }
  else { d = L; }
  if (!d || !(d[0] || d[1])) return;
  if (SINCE && tsOf(o.timestamp) < SINCE) return;
  const s = SUM.codex; s.requests += 1; s.input += d[0]; s.output += d[1]; s.cached += Math.min(d[2], d[0]); s.total += d[3] || (d[0] + d[1]);
}

// Grok Bot：桌面版的本机数据里没有 token，只能把本机留存的对话文字按字数折算（中文 1 字≈1 token，其余 4 个字符≈1 token）。
// 本机只留最近一部分对话，而且以学员自己说的话为主，所以这个数会明显低于真实用量。
function grokDir() {
  if (ARG.grok) return String(ARG.grok);
  if (process.env.GROK_BOT_USER_DATA) return path.join(process.env.GROK_BOT_USER_DATA, 'sand-client-persistence');
  const c = [path.join(HOME, 'Library', 'Application Support', 'Grok Bot'), path.join(APPDATA, 'Grok Bot'), path.join(HOME, '.config', 'Grok Bot')];
  for (const d of c) if (fs.existsSync(path.join(d, 'sand-client-persistence'))) return path.join(d, 'sand-client-persistence');
  return path.join(c[0], 'sand-client-persistence');
}
const GROK_DIR = grokDir();
function b32decode(s) {
  const A = 'ABCDEFGHIJKLMNOPQRSTUVWXYZ234567'; let bits = 0, val = 0; const out = [];
  for (const ch of s.toUpperCase().replace(/=+$/, '')) { const i = A.indexOf(ch); if (i < 0) return ''; val = (val << 5) | i; bits += 5; if (bits >= 8) { bits -= 8; out.push((val >> bits) & 255); } }
  return Buffer.from(out).toString('utf8');
}
function estTokens(t) { let cjk = 0; for (const ch of t) { const c = ch.codePointAt(0); if ((c >= 0x3400 && c <= 0x9fff) || (c >= 0x3000 && c <= 0x30ff) || (c >= 0xac00 && c <= 0xd7af)) cjk++; } return cjk + Math.ceil(([...t].length - cjk) / 4); }
function textOf(v, depth) {
  if (typeof v === 'string') return v;
  if (!v || depth > 4) return '';
  if (Array.isArray(v)) return v.map(x => textOf(x, depth + 1)).join('');
  if (typeof v === 'object') return textOf(v.text !== undefined ? v.text : v.content !== undefined ? v.content : v.message !== undefined ? v.message : v.body, depth + 1);
  return '';
}
let grok = null; const grokMtime = new Map();
function loadGrok() {
  if (grok) return;
  grok = { seen: {}, input: 0, output: 0, requests: 0, primed: false };
  if (ARG.dry) return;
  try { const j = JSON.parse(fs.readFileSync(GROK_STATE, 'utf8')); if (j && j.seen) grok = Object.assign(grok, j); } catch (e) { /* 第一次 */ }
}
function grokWalk(v, depth, firstScan) {
  if (!v || typeof v !== 'object' || depth > 12) return;
  if (Array.isArray(v)) { for (const x of v) grokWalk(x, depth + 1, firstScan); return; }
  const who = v.role || v.author || (v.kind === 'send-message' ? 'user' : '');
  if (who === 'user' || who === 'assistant' || who === 'human' || who === 'ai') {
    const text = textOf(v, 0);
    if (text) {
      let ts = 0; for (const k of ['timestampMs', 'createdAtMs', 'sentAtMs', 'atMs', 'timestamp', 'createdAt', 'ts']) if (v[k]) { ts = tsOf(v[k]); break; }
      const id = String(v.id || v.messageId || v.uuid || crypto.createHash('sha1').update(who + '|' + ts + '|' + text).digest('hex').slice(0, 16));
      if (!grok.seen[id]) {
        grok.seen[id] = 1; grok.dirty = true;
        // 有时间的按开营日期算；没有时间的，第一次扫描时已存在的不算，之后新出现的才算
        const count = ts ? (!SINCE || ts >= SINCE) : !firstScan;
        if (count) { const n = estTokens(text); if (who === 'user' || who === 'human') { grok.input += n; grok.requests += 1; } else grok.output += n; }
      }
      return;
    }
  }
  for (const k in v) grokWalk(v[k], depth + 1, firstScan);
}
function scanGrok() {
  loadGrok();
  let names = [];
  try { names = fs.readdirSync(GROK_DIR).filter(n => n.endsWith('.blob')); } catch (e) { FOUND.grok = 0; return; }
  let n = 0; const first = !grok.primed;
  for (const name of names) {
    if (b32decode(name.slice(0, -5)).indexOf('transcript') < 0) continue;
    n++;
    const f = path.join(GROK_DIR, name);
    let st; try { st = fs.statSync(f); } catch (e) { continue; }
    if (grokMtime.get(f) === st.mtimeMs) continue;
    grokMtime.set(f, st.mtimeMs);
    try { const j = JSON.parse(fs.readFileSync(f, 'utf8')); grokWalk(j && j.value !== undefined ? j.value : j, 0, first); } catch (e) { /* 读不了就跳过 */ }
  }
  FOUND.grok = n;
  if (n) grok.primed = true;
  const s = SUM.grok; s.input = grok.input; s.output = grok.output; s.cached = 0; s.total = grok.input + grok.output; s.requests = grok.requests;
  if (grok.dirty && !ARG.dry) {
    grok.dirty = false;
    const ids = Object.keys(grok.seen); if (ids.length > 60000) for (const k of ids.slice(0, ids.length - 40000)) delete grok.seen[k];
    try { fs.writeFileSync(GROK_STATE, JSON.stringify(grok), 'utf8'); } catch (e) { /* 写不了不影响本次 */ }
  }
}

// Codex 会把旧会话压缩成 .jsonl.zst：整份解压后照常处理（靠每个文件记住的累计数避免重复计入）
const zstSeen = new Map();
function readZst(file, onLine) {
  if (typeof zlib.zstdDecompressSync !== 'function') return;
  let st; try { st = fs.statSync(file); } catch (e) { return; }
  let rec = zstSeen.get(file);
  if (rec && rec.mtime === st.mtimeMs) return;
  if (!rec) { const plain = tails.get(file.slice(0, -4)); rec = { mtime: 0, st: plain ? plain.st : {} }; zstSeen.set(file, rec); }   // 原来的 .jsonl 读过的话，接着它的累计数
  rec.mtime = st.mtimeMs;
  try { for (const line of zlib.zstdDecompressSync(fs.readFileSync(file)).toString('utf8').split('\n')) if (line) onLine(line, rec.st); } catch (e) { /* 解不开就跳过 */ }
}
function scanAll() {
  const jsonl = n => n.endsWith('.jsonl');
  let fl = listFiles(path.join(WB_HOME, 'projects'), 0, 3, jsonl, []); FOUND.workbuddy = fl.length; for (const f of fl) readNew(f, wbLine);
  fl = []; for (const r of CLAUDE_ROOTS) listFiles(r, 0, 9, jsonl, fl); FOUND.claude = fl.length; for (const f of fl) readNew(f, claudeLine);
  fl = []; for (const r of [path.join(CODEX_HOME, 'sessions'), path.join(CODEX_HOME, 'archived_sessions')]) listFiles(r, 0, 5, n => n.endsWith('.jsonl') || n.endsWith('.jsonl.zst'), fl);
  FOUND.codex = fl.length; const plainSet = new Set(fl);
  for (const f of fl) { if (!f.endsWith('.zst')) readNew(f, codexLine); else if (!plainSet.has(f.slice(0, -4))) readZst(f, codexLine); }
  if (ARG.grokest) scanGrok();   // 按字数估算 Grok Bot：默认关闭，只在加了 --grokest 时才算
  const t = zero();
  for (const k in SUM) for (const f in t) t[f] += SUM[k][f];
  return t;
}
const LABEL = { workbuddy: 'WorkBuddy', claude: 'Claude', codex: 'Codex', grok: 'Grok Bot（估算）' };
const SHOWN = () => Object.keys(SUM).filter(k => k !== 'grok' || ARG.grokest);
const eff = s => s.output + Math.max(0, s.input - s.cached);

/* ---------- 探测：各平台在本机把用量记在哪里、长什么样（只看结构，不看内容） ---------- */
const SHOW_STR = new Set(['type', 'kind', 'role', 'event', 'subtype', 'model', 'object', 'status']);
function shape(v, depth, key) {
  if (v === null || v === undefined) return null;
  if (Array.isArray(v)) return v.length ? [shape(v[0], depth + 1, key)] : [];
  if (typeof v === 'object') { if (depth > 6) return '{…}'; const o = {}; for (const k of Object.keys(v).slice(0, 40)) o[k] = shape(v[k], depth + 1, k); return o; }
  if (typeof v === 'string') return SHOW_STR.has(key) && v.length <= 40 ? v : `<文字${v.length}>`;
  return v;
}
function tokenPaths(v, pre, out, depth) {
  if (!v || typeof v !== 'object' || depth > 8) return out;
  if (Array.isArray(v)) { if (v.length) tokenPaths(v[0], pre + '[]', out, depth + 1); return out; }
  for (const k of Object.keys(v)) {
    const p = pre ? pre + '.' + k : k;
    if (typeof v[k] === 'number' && /token|credit|cost/i.test(k)) out.push(p);
    else if (v[k] && typeof v[k] === 'object') tokenPaths(v[k], p, out, depth + 1);
  }
  return out;
}
function maskSeg(x) { return /^[0-9a-f-]{12,}$/i.test(x) || x.length > 28 || /[^\x20-\x7e]/.test(x) ? '<…>' : /^\d+$/.test(x) ? '<数字>' : x.replace(/[0-9a-f]{8}-[0-9a-f-]{20,}/ig, '<id>').replace(/\d{4}-\d{2}-\d{2}T[\d-]+/g, '<时间>'); }
function probe() {
  const L = [], out = s => { L.push(s); console.log(s); };
  const LOCAL = process.env.LOCALAPPDATA || path.join(HOME, 'AppData', 'Local'), AS = path.join(HOME, 'Library', 'Application Support');
  const groups = {
    'WorkBuddy': [WB_HOME],
    'Claude': [CLAUDE_HOME, path.join(AS, 'Claude'), path.join(AS, 'Claude-3p'), path.join(APPDATA, 'Claude'), path.join(APPDATA, 'Claude-3p'), path.join(LOCAL, 'AnthropicClaude'), path.join(HOME, '.config', 'Claude')],
    'Codex': [CODEX_HOME, path.join(AS, 'Codex'), path.join(AS, 'com.openai.codex'), path.join(AS, 'OpenAI', 'Codex'), path.join(APPDATA, 'Codex'), path.join(LOCAL, 'Codex'), path.join(LOCAL, 'OpenAI', 'Codex'), path.join(HOME, '.config', 'Codex')],
    'Grok Bot': [path.join(AS, 'Grok Bot'), path.join(APPDATA, 'Grok Bot'), path.join(HOME, '.config', 'Grok Bot'), path.join(HOME, '.grok')],
  };
  out(`擂台榜 token 上报 v${VER} 探测结果　系统：${process.platform}　时间：${new Date().toISOString()}`);
  out('说明：下面只有文件位置、字段名和数字，没有任何对话内容。');
  for (const g in groups) {
    out(`\n===== ${g} =====`);
    let any = false;
    for (const root of groups[g]) {
      if (!fs.existsSync(root)) continue;
      any = true;
      const shown = root.startsWith(HOME) ? '~' + root.slice(HOME.length) : root;
      const files = listFiles(root, 0, 9, () => true, []);
      const byExt = {}; for (const f of files) { const e = (path.extname(f) || '(无后缀)').toLowerCase(); byExt[e] = (byExt[e] || 0) + 1; }
      out(`[目录] ${shown}　共 ${files.length} 个文件：` + Object.entries(byExt).sort((a, b) => b[1] - a[1]).slice(0, 10).map(([e, n]) => `${e}×${n}`).join('  '));
      const dbs = files.filter(f => /\.(db|sqlite|sqlite3|leveldb|ldb)$/i.test(f)).slice(0, 8);
      if (dbs.length) out('  数据库文件：' + dbs.map(f => path.relative(root, f).split(path.sep).map(maskSeg).join('/')).join('，'));
      if (g === 'Grok Bot') {   // 这个平台的会话记录里没有 token，所以把目录下所有小文件都扫一遍，看有没有任何用量数字
        let hit = 0;
        for (const f of files) {
          let st; try { st = fs.statSync(f); } catch (e) { continue; }
          if (st.size > 8 * 1024 * 1024 || /\.(zip|png|jpg|jpeg|ico|v8|dat)$/i.test(f)) continue;
          let text = ''; try { text = fs.readFileSync(f, 'latin1'); } catch (e) { continue; }
          const keys = new Map(), re = /["']?([A-Za-z_.]*(?:token|usage|credit|percent|quota)[A-Za-z_.]*)["']?\s*[:=]\s*(-?\d+(?:\.\d+)?)/gi; let m;
          while ((m = re.exec(text)) && keys.size < 24) { const r = keys.get(m[1]); if (r) r.n++; else keys.set(m[1], { n: 1, v: m[2] }); }
          let label = path.relative(root, f).split(path.sep).map(maskSeg).join('/');
          if (f.endsWith('.blob')) label += '（切片名：' + b32decode(path.basename(f, '.blob')).replace(/account\.[^.]+\./i, 'account.<账号>.').replace(/[0-9a-f-]{12,}/ig, '<id>').replace(/[^\s@]+@[^\s.]+\.[a-z.]+/ig, '<邮箱>').slice(0, 80) + '）';
          if (keys.size) { hit++; if (hit <= 25) out(`  含用量字样的文件：${label}　` + [...keys.entries()].map(([k, r]) => `${k}=${r.v}${r.n > 1 ? '(×' + r.n + ')' : ''}`).join('，').slice(0, 900)); }
          else if (f.endsWith('.blob')) out(`  切片文件（无用量数字）：${label}`);
        }
        out(hit ? `  共 ${hit} 个文件里出现了用量相关的数字` : '  扫过全部小文件，没有发现任何 token 或用量数字');
      }
      const jl = files.filter(f => /\.(jsonl|ndjson)$/i.test(f)).map(f => { try { return [f, fs.statSync(f)]; } catch (e) { return null; } }).filter(Boolean).sort((a, b) => b[1].mtimeMs - a[1].mtimeMs);
      const pats = new Map();
      for (const [f] of jl) { const pat = path.relative(root, f).split(path.sep).map(maskSeg).join('/'); pats.set(pat, (pats.get(pat) || 0) + 1); }
      [...pats.entries()].slice(0, 8).forEach(([pat, n]) => out(`  记录文件位置：${pat}　×${n}`));
      const sigs = new Map(); let lines = 0, tokLines = 0;
      for (const [f, st] of jl.slice(0, 300)) {
        if (st.size > 40 * 1024 * 1024) continue;
        let text = ''; try { text = fs.readFileSync(f, 'utf8'); } catch (e) { continue; }
        for (const line of text.split('\n')) {
          if (!line) continue; lines++;
          if (!/token/i.test(line)) continue;
          let o; try { o = JSON.parse(line); } catch (e) { continue; }
          const tp = tokenPaths(o, '', [], 0); if (!tp.length) continue;
          tokLines++;
          const sig = tp.sort().join(' | ');
          const r = sigs.get(sig); if (r) r.n++; else if (sigs.size < 8) sigs.set(sig, { n: 1, sample: o });
        }
      }
      if (jl.length) out(`  读了 ${Math.min(jl.length, 300)} 个记录文件、${lines} 行，其中 ${tokLines} 行带 token 数字，共 ${sigs.size} 种结构：`);
      let i = 0;
      for (const [sig, r] of sigs) { i++; out(`  结构 ${i}（${r.n} 行）token 字段：${sig}`); out('    样例：' + JSON.stringify(shape(r.sample, 0, '')).slice(0, 1600)); }
    }
    if (!any) out('本机没找到这个平台的数据目录');
  }
  const file = path.join(__dirname, '探测结果.txt');
  try { fs.writeFileSync(file, L.join('\n'), 'utf8'); console.log('\n已保存到：' + file + '　把这个文件发给老师即可。'); } catch (e) { console.log('\n结果没能存成文件，请直接复制上面的内容。'); }
}

/* ---------- 主流程 ---------- */
(async function main() {
  console.log('擂台榜 token 上报  v' + VER);
  if (ARG.probe) { probe(); return; }
  const cfg = loadCfg();
  if (ARG.dry) {
    SINCE = sinceOf(cfg);
    scanAll();
    const D = [], log = console.log; console.log = x => { D.push(String(x)); log(x); };
    console.log(`擂台榜 token 上报 v${VER} 用量核对　系统：${process.platform}　时间：${new Date().toISOString()}`);
    console.log(SINCE ? `从 ${whenText(SINCE)} 起本机各平台用量：` : '本机各平台用量（全部历史）：');
    for (const k of SHOWN()) {
      const s = SUM[k];
      console.log(`  ${LABEL[k]}：` + (FOUND[k] ? `找到 ${FOUND[k]} 个记录文件，请求 ${s.requests} 次，总量 ${wan(s.total)}，输入 ${wan(s.input)}（缓存命中 ${wan(s.cached)}），输出 ${wan(s.output)}，有效 ${wan(eff(s))}` : '本机没找到记录'));
    }
    const t = zero(); for (const k in SUM) for (const f in t) t[f] += SUM[k][f];
    if (CL_CHECK.turns) console.log(`  （核对用）Claude 桌面版按回合汇总的数：${CL_CHECK.turns} 个回合，输入 ${wan(CL_CHECK.input)}，输出 ${wan(CL_CHECK.output)}；逐条相加应当不小于它`);
    if (!ARG.grokest) console.log('  Grok Bot：真实 token 只在账号的网页用量页里，由 Chrome 扩展读取后单独上报，不在这里统计');
    console.log(`  合计：总量 ${wan(t.total)}，有效 token（输出 + 未命中缓存的输入）${wan(eff(t))}`);
    console.log('  精确数字：' + JSON.stringify({ sum: SUM, claudeCheck: CL_CHECK, found: FOUND }));
    console.log = log;
    try { fs.writeFileSync(path.join(__dirname, '用量核对.txt'), D.join('\n'), 'utf8'); log('\n已保存到「用量核对.txt」'); } catch (e) { /* 存不了就看屏幕 */ }
    return;
  }
  while (!cfg.server) {
    const a = await ask('\n请输入榜单电脑的地址（老师会告诉你，形如 http://192.168.1.8:8765）：');
    if (/^https?:\/\/\S+$/.test(a)) cfg.server = a.replace(/\/+$/, ''); else console.log('地址要以 http:// 开头，再输一次。');
  }
  // 向榜单电脑要名单，让学员从里面选自己，避免名字打错
  let roster = null;
  for (let i = 0; i < 3 && !roster; i++) {
    try {
      const r = await http('GET', cfg.server + '/api/names?key=' + encodeURIComponent(cfg.key));
      if (r.status === 403) { if (ARG.once) { say('上报口令不对'); process.exit(4); } cfg.key = await ask('请输入上报口令（老师会告诉你）：'); i = -1; continue; }
      if (r.status === 200 && r.json && Array.isArray(r.json.names)) roster = r.json;
      else say('榜单电脑回应异常（' + r.status + '），请确认地址。');
    } catch (e) { say('连不上榜单电脑 ' + cfg.server + ' ，请确认和它连的是同一个 Wi‑Fi。'); }
    if (!roster && i < 2) await new Promise(r => setTimeout(r, 2000));
  }
  let offline = false;
  if (!roster && cfg.name && cfg.since && !ARG.once) {
    // 以前连上过：先按上次保存的名字继续运行，等回到能连上榜单电脑的网络后自动补报
    offline = true; roster = { names: [cfg.name], since: cfg.since };
  }
  if (!roster) {
    console.log('\n没连上榜单电脑。请检查：1) 地址是否正确；2) 是否和榜单电脑连着同一个 Wi‑Fi；3) 榜单程序是否已启动。');
    if (!ARG.once) await ask('按回车关闭');
    process.exit(3);
  }
  if (roster.names.length && !roster.names.includes(cfg.name)) {
    if (cfg.name) console.log(`\n名单里没有「${cfg.name}」，请重新选择。`);
    if (ARG.once) process.exit(5);
    console.log('\n你是哪一位？');
    roster.names.forEach((n, i) => console.log(`  ${String(i + 1).padStart(2, ' ')}. ${n}`));
    for (;;) {
      const a = await ask('输入你名字前面的编号，按回车：'), i = parseInt(a, 10);
      if (i >= 1 && i <= roster.names.length) { cfg.name = roster.names[i - 1]; break; }
      if (roster.names.includes(a)) { cfg.name = a; break; }
    }
  } else if (!cfg.name) cfg.name = await ask('请输入你的姓名：');
  // 从哪天开始算：以榜单电脑设置的开营日期为准；没设置就从第一次运行这天算起
  const d = new Date(), p = n => String(n).padStart(2, '0');
  cfg.since = roster.since || cfg.since || `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())}`;
  // 从这台电脑第一次接入榜单的那一刻开始算；开营日之前就接入的，从开营日 0 点开始算
  if (!cfg.startAt && !offline) cfg.startAt = new Date().toISOString();
  saveCfg(cfg);
  SINCE = sinceOf(cfg);
  const device = crypto.createHash('sha1').update(os.hostname() + '|' + os.userInfo().username).digest('hex').slice(0, 10);
  console.log(offline ? `\n${cfg.name}，现在连不上榜单电脑（可能不在教室的网络里）。没关系：用量都记在本机，回到教室的网络后会自动补报。` : `\n${cfg.name}，已连上榜单。`);
  console.log(`从 ${whenText(SINCE)} 起，本机 WorkBuddy、Claude、Codex 的真实用量会自动相加上报（Grok Bot 由 Chrome 扩展单独上报）。在这之前用掉的不计入。`);
  console.log('这个窗口请保持打开（可以最小化）；关掉它就停止上报。\n');

  let lastKey = '', lastPost = 0, failing = false, sinceWarned = false;
  async function tick() {
    const t = scanAll(), key = t.requests + ':' + t.total;
    if (key === lastKey && Date.now() - lastPost < HEARTBEAT_MS && !failing) return true;
    try {
      const r = await http('POST', cfg.server + '/api/token', { name: cfg.name, key: cfg.key, device, ver: VER, since: cfg.since, ...t, sources: SUM });
      if (r.status === 200 && r.json && r.json.ok) {
        if (r.json.since && r.json.since !== cfg.since && !sinceWarned) {
          sinceWarned = true; cfg.since = r.json.since; saveCfg(cfg);
          say(`榜单电脑的开营日期改成了 ${r.json.since}：请关掉这个窗口，重新双击「启动上报」，用量会从这天 0 点重新算。`);
        }
        if (key !== lastKey || failing) {
          const parts = SHOWN().filter(k => SUM[k].total).map(k => `${LABEL[k]} ${wan(SUM[k].total)}`);
          say(`已上报：这台电脑计入 ${wan(r.json.counted)} token` + (parts.length ? `（${parts.join('，')}）` : '（各平台暂时还没有用量）'));
        }
        lastKey = key; lastPost = Date.now(); failing = false; return true;
      }
      say('榜单电脑没有接受：' + ((r.json && r.json.error) || ('HTTP ' + r.status))); failing = true; return false;
    } catch (e) {
      if (!failing) say('暂时连不上榜单电脑，会自动重试。用量不会丢。'); failing = true; return false;
    }
  }
  const ok = await tick();
  if (ARG.once) process.exit(ok ? 0 : 1);
  setInterval(tick, SCAN_MS);
})().catch(e => { console.error('上报程序出错：', e && e.message); process.exit(1); });
