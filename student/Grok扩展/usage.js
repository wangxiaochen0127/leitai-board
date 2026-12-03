/* 擂台榜 · 读取 Grok Bot 的逐条用量明细
 * 数据来自 grok.com 用量页底部明细列表用的同一个接口（query-billing-items），每次请求一条记录，
 * 带产品名、时间和各类 token 数。这里只保留 product 为 grok-bot 的记录，Cursor 等其他产品一律不算。
 * 这个函数必须自成一体（不引用外部变量）：后台直接调用它，必要时也会被注入到打开着的 grok.com 页面里运行。 */
async function collectGrokUsage(startISO, endISO) {
  const base = 'https://grok.com/dashboard/api/dashboard/v2/query-billing-items?scope=user&pageSize=100'
    + '&startTime=' + encodeURIComponent(startISO) + '&endTime=' + encodeURIComponent(endISO);
  const out = { ok: true, items: [], pages: 0, scanned: 0 };
  const n = v => { const x = Number(v); return isFinite(x) && x > 0 ? x : 0; };
  let url = base;
  for (let i = 0; i < 5000; i++) {   // 最多 50 万条记录
    let r, j;
    try { r = await fetch(url, { credentials: 'include', headers: { accept: 'application/json' }, signal: AbortSignal.timeout(25000) }); }
    catch (e) { return { ok: false, why: 'network', msg: String((e && e.message) || e) }; }
    if (r.status === 401 || r.status === 403) return { ok: false, why: 'auth', status: r.status };
    try { j = await r.json(); } catch (e) { return { ok: false, why: 'auth', status: r.status }; }   // 没登录时常返回登录页（不是 JSON）
    if (!r.ok || !j || !Array.isArray(j.data)) return { ok: false, why: 'format', status: r.status };
    out.pages++;
    for (const it of j.data) {
      out.scanned++;
      if (!it || it.product !== 'grok-bot') continue;
      const u = it.usage || {};
      const cached = n(u['cached-prompt-text-tokens']);
      const input = n(u['prompt-text-tokens']) + cached + n(u['cache-write-text-tokens']);
      const output = n(u['completion-text-tokens']);
      out.items.push([String(it.billingItemId || ''), String(it.eventTime || ''), n(it.totalTokens) || (input + output), input, output, cached]);
    }
    const p = j.pagination || {};
    if (!p.hasMore || !p.nextCursor) return out;
    url = base + '&cursor=' + encodeURIComponent(p.nextCursor);
  }
  out.truncated = true;   // 没读完：这一次不结算，免得漏掉的记录以后再也补不回来
  return out;
}
if (typeof module !== 'undefined') module.exports = { collectGrokUsage };
