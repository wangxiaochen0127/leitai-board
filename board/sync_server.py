#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
且曼大冰小屋 AI 擂台榜 · 飞书多维表格同步程序
零依赖，Python 3.8 以上直接运行： python3 sync_server.py

做三件事：
1. 定时读取飞书多维表格里的学员记录，按姓名汇总笔记 / 作业 / 考勤 / token
2. 在本机开一个网页服务，打开 http://localhost:8765 就是擂台榜大屏
3. 大屏每隔几秒来问一次最新数据（/api/data），有变化就播动画和音效

配置都在同一文件夹的 config.json 里，填法见《使用说明.md》。
App Secret 只留在这台电脑上，网页服务不会把 config.json 发出去。
"""
import csv
import datetime
import io
import json
import math
import mimetypes
import os
import re
import socket
import sys
import threading
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HERE = os.path.dirname(os.path.abspath(__file__))
HTML_NAME = '且曼大冰小屋AI擂台榜.html'
CONFIG_PATH = os.path.join(HERE, 'config.json')
BASELINE_PATH = os.path.join(HERE, '.baseline.json')
BONUS_BASE_PATH = os.path.join(HERE, '.bonus_baseline.json')
ASSETS_DIR = os.path.join(HERE, 'assets')
AVATAR_DIR = os.path.join(ASSETS_DIR, '头像')
AVATAR_EXT = ('.jpg', '.jpeg', '.png', '.webp')
REPORT_PATH = os.path.join(HERE, '.token_reports.json')
SHEET_CACHE_PATH = os.path.join(HERE, '.sheet_cache.json')

DEFAULTS = {
    'feishu': {'app_id': '', 'app_secret': '', 'bitable_url': '', 'app_token': '', 'table_id': '', 'view_id': '',
               'sheet_url': '', 'base_url': 'https://open.feishu.cn'},
    'sheet_daily_at': '12:00',
    'bonus_reset_at': '00:00',   # 每天几点把大屏上的「课堂额外加分」一列换到新的一天（之前的加分已经计入总分，不会丢）
    'export_at': '20:30',        # 每天几点自动导出一份成绩表（.xlsx，放在「每日导出」文件夹）；留空则不导出
    'csv_path': '',
    'fields': {'name': '姓名', 'city': '分舵', 'notes': '笔记', 'hw': '作业', 'att': '考勤', 'bonus': '课堂额外加分', 'tok': 'token', 'date': '日期'},
    'rules': {'note': 1, 'homework': 1, 'attendance': 1, 'bonus': 1, 'token_per_point': 50000000},
    'sheet_mode': 'score',
    'sheet_day_max': 0,   # 每天每项最多几分；0 = 不封顶
    'title': '大冰小屋 AI 集训营',
    'start_date': '',
    'poll_seconds': 20,
    'port': 8765,
    'open_browser': True,
    'report_key': '',
    'token_metric': 'total',
}


class SyncError(Exception):
    """能直接显示给老师看的错误说明。"""


def log(msg):
    print('[%s] %s' % (datetime.datetime.now().strftime('%H:%M:%S'), msg), flush=True)


# ---------------------------------------------------------------- 配置

def load_config():
    cfg = json.loads(json.dumps(DEFAULTS))
    if not os.path.exists(CONFIG_PATH):
        return cfg
    try:
        with open(CONFIG_PATH, encoding='utf-8-sig') as f:
            user = json.load(f)
    except ValueError as e:
        raise SyncError('config.json 格式有误（多半是少了逗号或引号）：%s' % e)
    for k, v in user.items():
        if isinstance(v, dict) and isinstance(cfg.get(k), dict):
            cfg[k].update({a: b for a, b in v.items() if b is not None})
        else:
            cfg[k] = v
    return cfg


# ---------------------------------------------------------------- 飞书字段值 → 文本 / 数字 / 日期

NO_WORDS = {'', '0', '否', '无', '没有', '缺勤', '缺席', '旷课', '未到', '未交', '未完成', '请假', '×', 'x', 'no', 'false', 'n'}


def to_text(v):
    if v is None:
        return ''
    if isinstance(v, str):
        return v.strip()
    if isinstance(v, bool):
        return '是' if v else ''
    if isinstance(v, (int, float)):
        return str(int(v)) if float(v).is_integer() else str(v)
    if isinstance(v, dict):
        if 'value' in v:
            return to_text(v['value'])
        for k in ('text', 'name', 'full_name', 'en_name', 'link'):
            if v.get(k):
                return str(v[k]).strip()
        return ''
    if isinstance(v, list):
        if all(isinstance(x, dict) and 'text' in x for x in v):
            return ''.join(str(x.get('text') or '') for x in v).strip()
        for x in v:
            t = to_text(x)
            if t:
                return t
    return ''


def to_num(v):
    """数字列直接取数；复选框勾上算 1；附件 / 关联 / 多选按个数算；
    文本里写了数字就取数字（支持 3.5万、20k），写了“已交 / 出勤”之类算 1，写“未交 / 缺勤 / 请假”算 0。"""
    if v is None:
        return 0
    if isinstance(v, bool):
        return 1 if v else 0
    if isinstance(v, (int, float)):
        return 0 if isinstance(v, float) and math.isnan(v) else v
    if isinstance(v, dict):
        if 'value' in v:
            return to_num(v['value'])
        if 'link_record_ids' in v:
            return len(v.get('link_record_ids') or [])
        return to_num(to_text(v))
    if isinstance(v, list):
        if not v:
            return 0
        if all(isinstance(x, dict) and 'text' in x and 'file_token' not in x for x in v):
            return to_num(''.join(str(x.get('text') or '') for x in v))
        if all(isinstance(x, (int, float)) and not isinstance(x, bool) for x in v):
            return sum(v)
        return len(v)
    s = str(v).strip().replace(',', '').replace('，', '')
    m = re.match(r'^[-+]?\d+(\.\d+)?', s)
    if m:
        n = float(m.group())
        unit = s[m.end():].strip().lower()[:1]
        n *= {'万': 1e4, 'w': 1e4, '亿': 1e8, 'k': 1e3, 'm': 1e6}.get(unit, 1)
        return n
    return 0 if s.lower() in NO_WORDS else 1


def to_date(v):
    if v is None or isinstance(v, bool):
        return None
    if isinstance(v, dict) and 'value' in v:
        return to_date(v['value'])
    if isinstance(v, list):
        return to_date(v[0]) if v else None
    if isinstance(v, (int, float)):
        try:
            return datetime.datetime.fromtimestamp(v / 1000 if v > 1e11 else v).date()
        except (ValueError, OverflowError, OSError):
            return None
    m = re.search(r'(\d{4})\D(\d{1,2})\D(\d{1,2})', to_text(v))
    if m:
        try:
            return datetime.date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
        except ValueError:
            return None
    return None


NAME_HEADS = ('学员姓名', '学生姓名', '姓名', '学员', '名字')
EMPTY_MARKS = {'', '-', '—', '/', '无', '未交', '缺', '缺交', '×', 'x', 'X'}


def norm_name(v):
    """去掉名字后面括号里的备注、去掉空格：「李伟(防火)」→「李伟」。"""
    return re.sub(r'\s+', '', re.sub(r'[（(][^）)]*[）)]', '', to_text(v)))


def filled(v):
    t = to_text(v).strip()
    return bool(t) and t not in EMPTY_MARKS


def is_bonus(h, F=None):
    """表头是不是「课堂额外加分」这一类：课堂额外加分、额外加分、课堂加分、加分……"""
    h = str(h or '').strip()
    if F and F.get('bonus') and h == F['bonus']:
        return True
    return '加分' in h and not any(w in h for w in ('今日', '合计', '总', '累计', '排名', '小计'))


BONUS_DATE_RE = re.compile(r'(?:(\d{4})\s*[年/.\-])?\s*(\d{1,2})\s*[月/.\-]\s*(\d{1,2})')


def bonus_date(h):
    """「课堂额外加分（11/19）」这类表头里的日期 → '11-19'（只比月日）；没写日期返回空。"""
    m = BONUS_DATE_RE.search(str(h or ''))
    if not m:
        return ''
    mo, d = int(m.group(2)), int(m.group(3))
    return '%02d-%02d' % (mo, d) if 1 <= mo <= 12 and 1 <= d <= 31 else ''


SCORE_WORDS = ('评分', '分数', '得分', '打分')
PURE_NUM = re.compile(r'^\s*\d+(\.\d+)?\s*$')


def sheet_summary(groups, head, col_date):
    """把表格识别结果写成一句话，记进运行记录，方便核对：每天认出了哪几项、各用的是哪一列。"""
    days, undated = {}, []
    for kind, links, scores, d in groups:
        cols = scores or links
        txt = '、'.join(head[c] for c in cols) + ('' if scores or kind in ('att', 'bonus') else '（没有评分列，交了按满分）')
        if d:
            days.setdefault(d, []).append(txt)
        else:
            undated.append(txt)
    parts = ['%s月%s日：%s' % (d[:2].lstrip('0'), d[3:].lstrip('0'), '｜'.join(v)) for d, v in sorted(days.items())]
    if undated:
        parts.append('没认出日期的列（照样计入总分，但不算进昨日 / 今日加分）：' + '｜'.join(undated))
    return {'days': sorted(days), 'text': '；'.join(parts)}


def col_letter(n):
    s = ''
    while n > 0:
        n, r = divmod(n - 1, 26)
        s = chr(65 + r) + s
    return s


def tidy(n):
    return int(n) if float(n).is_integer() else round(float(n), 2)


# ---------------------------------------------------------------- 飞书接口

ERROR_HINTS = {
    10003: 'App ID 或 App Secret 填得不对',
    10014: 'App Secret 填得不对',
    99991672: '应用还没开通读取表格的权限：到飞书开放平台 → 权限管理，开通「查看、评论和导出多维表格」或「查看、评论和导出电子表格」（知识库里的表格还要开通「查看知识库」），并发布版本',
    99991679: '应用还没开通读取表格的权限：到飞书开放平台 → 权限管理，开通「查看、评论和导出多维表格」或「查看、评论和导出电子表格」（知识库里的表格还要开通「查看知识库」），并发布版本',
    1310213: '应用没有这张电子表格的权限：在电子表格右上角「…」→「更多」→「添加文档应用」里把应用加进去',
    1310214: '找不到这张电子表格，请检查 sheet_url 是否完整',
    1310215: '找不到这张电子表格，请检查 sheet_url 是否完整',
    1254302: '应用没被加进这张表：在多维表格右上角「…」→「更多」→「添加文档应用」里把应用加进去',
    91403: '应用没被加进这张表：在多维表格右上角「…」→「更多」→「添加文档应用」里把应用加进去',
    1254040: '找不到这张多维表格，请检查 bitable_url 是否完整',
    1254041: '找不到数据表，请检查链接里的 table= 部分',
    1254045: '表里没有配置中写的某个列名，请核对 config.json 的 fields',
    131006: '应用没有这篇知识库文档的阅读权限：把应用加为知识库文档的协作者',
}


class Feishu:
    def __init__(self):
        self.token = None
        self.token_until = 0
        self.token_key = None
        self.resolved = {}
        self.summary = None

    def _call(self, base, method, path, body=None, token=None, params=None):
        url = base.rstrip('/') + path
        if params:
            url += '?' + urllib.parse.urlencode({k: v for k, v in params.items() if v})
        data = json.dumps(body).encode('utf-8') if body is not None else None
        req = urllib.request.Request(url, data=data, method=method)
        req.add_header('Content-Type', 'application/json; charset=utf-8')
        if token:
            req.add_header('Authorization', 'Bearer ' + token)
        try:
            with urllib.request.urlopen(req, timeout=15) as r:
                raw = r.read().decode('utf-8', 'replace')
        except urllib.error.HTTPError as e:
            raw = e.read().decode('utf-8', 'replace')
            if not raw.lstrip().startswith('{'):
                raise SyncError('飞书接口返回 HTTP %s' % e.code)
        except (urllib.error.URLError, socket.timeout, OSError) as e:
            raise SyncError('连不上飞书，请检查这台电脑的网络（%s）' % getattr(e, 'reason', e))
        try:
            j = json.loads(raw)
        except ValueError:
            raise SyncError('飞书接口返回了看不懂的内容')
        code = j.get('code', 0)
        if code != 0:
            if code in (99991663, 99991661, 99991668):
                self.token = None
            hint = ERROR_HINTS.get(code)
            detail = '飞书错误码 %s：%s' % (code, j.get('msg', ''))
            raise SyncError('%s（%s）' % (hint, detail) if hint else detail)
        return j

    def _token(self, fs):
        key = (fs['app_id'], fs['app_secret'])
        if self.token and self.token_key == key and time.time() < self.token_until:
            return self.token
        j = self._call(fs['base_url'], 'POST', '/open-apis/auth/v3/tenant_access_token/internal',
                       {'app_id': fs['app_id'], 'app_secret': fs['app_secret']})
        self.token = j['tenant_access_token']
        self.token_key = key
        self.token_until = time.time() + max(60, int(j.get('expire', 7200)) - 300)
        return self.token

    def _resolve(self, fs, token):
        """从表格链接里认出 app_token / table_id；知识库（/wiki/）链接要多问一步。"""
        key = (fs.get('bitable_url'), fs.get('app_token'), fs.get('table_id'))
        if key in self.resolved:
            return self.resolved[key]
        app, table = fs.get('app_token') or '', fs.get('table_id') or ''
        url = (fs.get('bitable_url') or '').strip()
        if url:
            u = urllib.parse.urlparse(url)
            q = urllib.parse.parse_qs(u.query)
            table = table or (q.get('table') or [''])[0]
            m = re.search(r'/(base|wiki)/([A-Za-z0-9]+)', u.path)
            if not m:
                raise SyncError('bitable_url 看起来不是多维表格链接，应当形如 https://xxx.feishu.cn/base/…?table=tbl…')
            if not app:
                if m.group(1) == 'base':
                    app = m.group(2)
                else:
                    j = self._call(fs['base_url'], 'GET', '/open-apis/wiki/v2/spaces/get_node', token=token,
                                   params={'token': m.group(2)})
                    node = (j.get('data') or {}).get('node') or {}
                    if node.get('obj_type') != 'bitable':
                        raise SyncError('这个知识库链接指向的不是多维表格')
                    app = node.get('obj_token') or ''
        if not app:
            raise SyncError('config.json 里还没填 bitable_url')
        if not table:
            j = self._call(fs['base_url'], 'GET', '/open-apis/bitable/v1/apps/%s/tables' % app, token=token,
                           params={'page_size': 20})
            items = (j.get('data') or {}).get('items') or []
            if not items:
                raise SyncError('这份多维表格里没有数据表')
            table = items[0]['table_id']
        self.resolved[key] = (app, table)
        return app, table

    def sheet(self, fs, url, fields):
        """读飞书电子表格（/sheets/ 链接，或知识库里的 /wiki/ 链接），返回每位学员一条 {姓名, 笔记, 作业, 考勤}。
        支持两种表：
        1) 每人一行累计数：表头里直接有「笔记」「作业」「考勤」列；
        2) 按天横排：每天几列「笔记链接、评分、作业链接、评分、考勤」，一直往右排。
           某天的笔记链接或评分填了就算 1 篇，作业同理；考勤填了（不是缺勤 / 请假 / 0）就算出勤 1 次。"""
        token = self._token(fs)
        u = urllib.parse.urlparse(url)
        m = re.search(r'/(sheets|wiki)/([A-Za-z0-9]+)', u.path)
        if not m:
            raise SyncError('sheet_url 看起来不是飞书电子表格链接，应当形如 https://xxx.feishu.cn/sheets/… 或知识库里的 https://xxx.feishu.cn/wiki/…')
        st = m.group(2)
        if m.group(1) == 'wiki':   # 知识库链接：先问出它背后电子表格的 token
            j = self._call(fs['base_url'], 'GET', '/open-apis/wiki/v2/spaces/get_node', token=token, params={'token': st, 'obj_type': 'wiki'})
            node = (j.get('data') or {}).get('node') or {}
            if node.get('obj_type') != 'sheet':
                raise SyncError('这个知识库链接指向的不是电子表格（是 %s）' % (node.get('obj_type') or '未知类型'))
            st = node.get('obj_token') or ''
        want_sid = (urllib.parse.parse_qs(u.query).get('sheet') or [''])[0]
        j = self._call(fs['base_url'], 'GET', '/open-apis/sheets/v3/spreadsheets/%s/sheets/query' % st, token=token)
        sheets = (j.get('data') or {}).get('sheets') or []
        if not sheets:
            raise SyncError('这个电子表格里没有工作表')
        sheets.sort(key=lambda x: x.get('index', 0))
        sh = next((x for x in sheets if x.get('sheet_id') == want_sid), None) if want_sid else None
        sh = sh or sheets[0]
        gp = sh.get('grid_properties') or {}
        ncol = min(max(int(gp.get('column_count') or 26), 26), 702)
        nrow = min(max(int(gp.get('row_count') or 2000), 50), 10000)
        rng = '%s!A1:%s%d' % (sh.get('sheet_id') or '', col_letter(ncol), nrow)
        j = self._call(fs['base_url'], 'GET', '/open-apis/sheets/v2/spreadsheets/%s/values/%s' % (st, urllib.parse.quote(rng)),
                       token=token, params={'valueRenderOption': 'ToString', 'dateTimeRenderOption': 'FormattedString'})
        rows = ((j.get('data') or {}).get('valueRange') or {}).get('values') or []
        heads = (fields['name'],) + tuple(h for h in NAME_HEADS if h != fields['name'])
        hi = ni = None
        for i, r in enumerate(rows[:20]):
            cells = [to_text(c) for c in (r or [])]
            hit = next((h for h in heads if h in cells), None)
            if not hit:   # 「学生姓名」「学员名字」这类：表头里含「姓名」就认
                hit = next((c for c in cells if '姓名' in c), None)
            if hit:
                hi, ni = i, cells.index(hit)
                break
        if hi is None:
            first = '、'.join(t for t in (to_text(c) for c in (rows[0] if rows else [])) if t) or '（空）'
            raise SyncError('电子表格前 20 行里没找到姓名列（%s）。现在第一行是：%s' % ('、'.join(heads), first))
        head = [to_text(c) for c in rows[hi]]
        F = fields
        out = []
        simple = [k for k in ('notes', 'hw', 'att', 'bonus') if F.get(k) and F[k] in head]
        bonus_cols = [k for k, h in enumerate(head) if k != ni and h and is_bonus(h, F)]
        width = max([len(head)] + [len(rr or []) for rr in rows[max(0, hi - 3):hi]])
        col_date, cur = [''] * width, ''
        for k in range(width):
            above = ''
            for rr in rows[max(0, hi - 3):hi]:
                cells = list(rr or [])
                if not above and k < len(cells):
                    above = bonus_date(to_text(cells[k]))
            if above:
                cur = above
            col_date[k] = (bonus_date(head[k]) if k < len(head) else '') or cur
        dated = any(col_date)
        bonus_dated = any(col_date[k] for k in bonus_cols)

        def days_of(r, cols):   # {‘11-19’: 当天加分}，看不出日期的列不算进任何一天
            days = {}
            for c in cols:
                d = col_date[c] if c < len(col_date) else ''
                if d and c < len(r) and filled(r[c]):
                    days[d] = days.get(d, 0) + to_num(r[c])
            return days
        repeated = any(head.count(F[k]) > 1 for k in simple)
        if simple and not dated and not repeated and not any('链接' in h or any(w in h for w in SCORE_WORDS) for h in head):   # 每人一行累计数
            for r in rows[hi + 1:]:
                r = list(r or [])
                name = norm_name(r[ni] if ni < len(r) else '')
                if name:
                    rec = {F['name']: name}
                    for k in simple:
                        if k == 'bonus':
                            continue
                        c = head.index(F[k])
                        rec[F[k]] = r[c] if c < len(r) else None
                    rec['_bonus_dated'] = bonus_dated
                    rec[F['bonus']] = tidy(sum(to_num(r[c]) for c in bonus_cols if c < len(r) and filled(r[c])))
                    rec['_bonus_days'] = days_of(r, bonus_cols)
                    rec['_days'] = {d: {'bonus': v} for d, v in rec['_bonus_days'].items()}
                    rec['_dated'] = bonus_dated
                    out.append(rec)
            return out
        # 按天横排：每一组 = [类别, 链接列, 评分列, 日期]。「笔记评分」「作业评分」这类表头本身就是评分列；
        # 「笔记链接」后面紧跟一列「评分」时，评分并到前面的笔记 / 作业里
        groups = []
        for k, h in enumerate(head):
            if k == ni or not h or any(w in h for w in ('合计', '总', '累计', '排名', '小计')):
                continue
            d = col_date[k] if k < len(col_date) else ''
            sc = any(w in h for w in SCORE_WORDS) and '链接' not in h
            if is_bonus(h, F):   # 课堂额外加分：每天一列也好、只有一列也好，全部相加
                kind, sc = 'bonus', True
            elif '笔记' in h:
                kind = 'notes'
            elif '作业' in h:
                kind = 'hw'
            elif any(w in h for w in ('考勤', '出勤', '签到', '到课')):
                kind, sc = 'att', True
            elif sc and groups and groups[-1][0] in ('notes', 'hw'):
                groups[-1][2].append(k)
                continue
            else:
                continue
            last = groups[-1] if groups else None
            if sc and last and last[0] == kind and kind in ('notes', 'hw') and last[3] == d and not last[2]:
                last[2].append(k)   # 「笔记链接」后面的「笔记评分」
                continue
            groups.append([kind, [] if sc else [k], [k] if sc else [], d])
        self.summary = sheet_summary(groups, head, col_date)
        if not groups:
            raise SyncError('电子表格的表头里没找到笔记、作业、考勤、课堂额外加分相关的列。现在的表头是：%s' % '、'.join(h for h in head if h))
        cap = to_num(fields.get('_day_max'))   # 0 或不填 = 不封顶
        full = cap if cap > 0 else 20          # 只有链接、没有评分列时，交了按这个分算
        by_score = fields.get('_mode', 'score') != 'count'
        for r in rows[hi + 1:]:
            r = list(r or [])
            name = norm_name(r[ni] if ni < len(r) else '')
            if not name:
                continue
            cnt = {'notes': 0, 'hw': 0, 'att': 0, 'bonus': 0}
            day = {}   # {'11-18': {'notes': 17, 'hw': 15, 'att': 20, 'bonus': 5}}
            for kind, links, scores, d in groups:
                lv = [r[c] if c < len(r) else None for c in links]
                sv = [r[c] if c < len(r) else None for c in scores]
                before = cnt[kind]
                self._add(kind, lv, sv, bool(scores), cnt, by_score, cap, full)
                if d and cnt[kind] != before:
                    dd = day.setdefault(d, {})
                    dd[kind] = dd.get(kind, 0) + cnt[kind] - before
            out.append({F['name']: name, F['notes']: tidy(cnt['notes']), F['hw']: tidy(cnt['hw']), F['att']: tidy(cnt['att']), F['bonus']: tidy(cnt['bonus']),
                        '_bonus_days': days_of(r, [c for g in groups if g[0] == 'bonus' for c in g[2]]), '_bonus_dated': bonus_dated,
                        '_days': day, '_dated': dated})
        return out

    @staticmethod
    def _add(kind, lv, sv, has_score, cnt, by_score, cap, full):
        """把某一天某一项（笔记 / 作业 / 考勤 / 课堂额外加分）的分数加进 cnt。lv = 链接列的值，sv = 评分列的值。"""
        vals = list(sv) + list(lv)
        if kind == 'bonus':   # 填多少加多少，不封顶
            cnt['bonus'] += sum(to_num(x) for x in vals if filled(x))
            return
        if by_score:   # 用表格里填的分数
            if kind == 'att' or has_score:   # 有评分列：只看评分（只交了链接、没填评分，算 0）
                v = sum(to_num(x) for x in (vals if kind == 'att' else sv) if filled(x))
            else:   # 没有评分列：格子里填的是数字就按数字算，填的是链接就按满分算
                nums = [x for x in lv if filled(x) and PURE_NUM.match(to_text(x))]
                v = sum(to_num(x) for x in nums) if nums else (full if any(filled(x) for x in lv) else 0)
            v = max(0.0, float(v))
            cnt[kind] += min(cap, v) if cap > 0 else v
        elif kind == 'att':
            if any(filled(v) and to_num(v) > 0 for v in vals):
                cnt['att'] += 1
        elif any(filled(v) for v in vals):
            cnt[kind] += 1

    def records(self, fs):
        token = self._token(fs)
        app, table = self._resolve(fs, token)
        out, page_token = [], ''
        for _ in range(200):  # 最多 10 万条，足够用
            body = {'automatic_fields': False}
            if fs.get('view_id'):
                body['view_id'] = fs['view_id']
            j = self._call(fs['base_url'], 'POST',
                           '/open-apis/bitable/v1/apps/%s/tables/%s/records/search' % (app, table),
                           body, token=token, params={'page_size': 500, 'page_token': page_token})
            data = j.get('data') or {}
            out.extend((it.get('fields') or {}) for it in (data.get('items') or []))
            page_token = data.get('page_token') or ''
            if not data.get('has_more') or not page_token:
                break
        return out


# ---------------------------------------------------------------- 汇总计分

def points(one, rules):
    per = float(rules.get('token_per_point') or 1000000)
    return int(round(one['notes'] * float(rules.get('note', 10)) + one['hw'] * float(rules.get('homework', 20))
                     + one['att'] * float(rules.get('attendance', 10))
                     + one.get('bonus', 0) * float(rules.get('bonus', 1)) + math.floor(one['tok'] / per)))


def aggregate(records, fields, rules, today=None):
    """同一个姓名的多行相加：既支持「一人一行累计」，也支持「每人每天一行」的流水表。"""
    today = today or datetime.date.today()
    people, seen_cols, has_date = {}, set(), False
    for f in records:
        seen_cols.update(f.keys())
        name = to_text(f.get(fields['name']))
        if not name:
            continue
        p = people.setdefault(name, {'name': name, 'city': '', 'notes': 0, 'hw': 0, 'att': 0, 'bonus': 0, 'tok': 0, '_today': 0})
        city = to_text(f.get(fields['city']))
        if city:
            p['city'] = city
        one = {k: to_num(f.get(fields.get(k) or '')) for k in ('notes', 'hw', 'att', 'bonus', 'tok')}
        for k, n in one.items():
            p[k] += n
        d = to_date(f.get(fields.get('date') or '')) if fields.get('date') else None
        if d:
            has_date = True
            if d == today:
                p['_today'] += points(one, rules)
    if records and not people:
        raise SyncError('表里没找到「%s」这一列，或这一列全是空的。现在读到的列有：%s。请把 config.json 的 fields 改成和表头一致'
                        % (fields['name'], '、'.join(sorted(seen_cols)) or '（无）'))
    missing = [fields[k] for k in ('notes', 'hw', 'att', 'tok') if fields[k] not in seen_cols]
    students = []
    for p in people.values():
        s = {k: (tidy(p[k]) if k != 'name' and k != 'city' else p[k]) for k in ('name', 'city', 'notes', 'hw', 'att', 'bonus', 'tok')}
        s['bonus_today'] = s['bonus']
        s['bonus_yesterday'] = 0
        s['yesterday'] = 0
        s['score'] = points(p, rules)
        s['today'] = p['_today'] if has_date else None
        students.append(s)
    return students, has_date, missing


def bonus_period(hhmm, now=None):
    """「课堂额外加分」这一轮从哪天的几点开始：每天到 hhmm 换新的一轮。返回这一轮开始那天的日期。"""
    now = now or datetime.datetime.now()
    try:
        h, m = [int(x) for x in str(hhmm).strip().split(':')[:2]]
    except (TypeError, ValueError):
        h, m = 9, 0
    start = now.replace(hour=h % 24, minute=m % 60, second=0, microsecond=0)
    if now < start:
        start -= datetime.timedelta(days=1)
    return start.date().isoformat()


def bonus_of_day(students, hhmm, now=None, records=None, name_field='姓名'):
    """大屏上「昨日加分」「今日加分」两列；表格里所有加分照常计入总分。
    飞书表格的加分列表头写了日期（如「课堂额外加分（11/19）」）：今日 = 今天那一列，昨日 = 昨天那一列；
    每天 hhmm（默认 0 点）往后挪一天。没写日期时，退回到每天快照、算差值的办法。"""
    period = bonus_period(hhmm, now)
    dated = [r for r in (records or []) if r.get('_bonus_dated')]
    if dated:
        key = period[5:]   # 'MM-DD'
        ykey = (datetime.date.fromisoformat(period) - datetime.timedelta(days=1)).isoformat()[5:]
        day, yday = {}, {}
        for r in dated:
            n = norm_name(r.get(name_field))
            ds = r.get('_bonus_days') or {}
            day[n] = day.get(n, 0) + ds.get(key, 0)
            yday[n] = yday.get(n, 0) + ds.get(ykey, 0)
        for s in students:
            s['bonus_today'] = tidy(day.get(s['name'], 0))
            s['bonus_yesterday'] = tidy(yday.get(s['name'], 0))
        return
    bonus_by_snapshot(students, period)


def by_sheet_dates(students, records, cfg):
    """飞书表格按天分好了列、标了日期（如表头上方「第2天（11月18日）」）：
    今日加分 = 今天那几列的得分（笔记 + 作业 + 考勤 + 课堂额外加分），昨日加分 = 昨天那几列的得分。
    token 带来的加分在 with_reports 里按实际上报时间再加上去。每天 bonus_reset_at（默认 0 点）往后挪一天。"""
    dated = [r for r in records if r.get('_dated')]
    if not dated:
        return
    period = bonus_period(cfg.get('bonus_reset_at') or '00:00')
    tkey = period[5:]
    ykey = (datetime.date.fromisoformat(period) - datetime.timedelta(days=1)).isoformat()[5:]
    rules, nf = cfg['rules'], cfg['fields']['name']

    def pts(c):
        return (c.get('notes', 0) * float(rules.get('note', 1)) + c.get('hw', 0) * float(rules.get('homework', 1))
                + c.get('att', 0) * float(rules.get('attendance', 1)) + c.get('bonus', 0) * float(rules.get('bonus', 1)))
    td, yd = {}, {}
    for r in dated:
        n = norm_name(r.get(nf))
        ds = r.get('_days') or {}
        td[n] = td.get(n, 0) + pts(ds.get(tkey) or {})
        yd[n] = yd.get(n, 0) + pts(ds.get(ykey) or {})
    for s in students:
        s['today'] = tidy(round(td.get(s['name'], 0), 1))
        s['yesterday'] = tidy(round(yd.get(s['name'], 0), 1))


def bonus_by_snapshot(students, period):
    """大屏「课堂额外加分」一列只显示这一轮（今天 hhmm 之后）新加的分；表格里的累计加分照常计入总分。
    做法：每轮开始时记下每人当时的累计加分，之后的差值就是这一轮的加分。"""
    base = {}
    try:
        with open(BONUS_BASE_PATH, encoding='utf-8') as f:
            base = json.load(f)
    except (OSError, ValueError):
        pass
    if base.get('period') != period:   # 新的一轮：记下此刻的累计数，今日从 0 开始；上一轮刚好是昨天的话，它的加分就是「昨日」
        old, oldb = base.get('period'), base.get('base') or {}
        is_prev = bool(old) and (datetime.date.fromisoformat(period) - datetime.date.fromisoformat(old)).days == 1
        prev = {s['name']: tidy(max(0, (s.get('bonus') or 0) - oldb.get(s['name'], 0))) for s in students} if is_prev else {}
        base = {'period': period, 'base': {s['name']: s.get('bonus') or 0 for s in students}, 'prev': prev}
        changed = True
    else:
        changed = False
    b = base.setdefault('base', {})
    for s in students:
        cur = s.get('bonus') or 0
        if s['name'] not in b:   # 这一轮中途新出现的学员：他的加分都算这一轮的
            b[s['name']] = 0
            changed = True
        if cur < b[s['name']]:   # 表格里的累计加分被改小了（改错、删了）：起点跟着降，列上不出现负数
            b[s['name']] = cur
            changed = True
        s['bonus_today'] = tidy(cur - b[s['name']])
        s['bonus_yesterday'] = (base.get('prev') or {}).get(s['name'], 0)
    if changed:
        try:
            with open(BONUS_BASE_PATH, 'w', encoding='utf-8') as f:
                json.dump(base, f, ensure_ascii=False)
        except OSError:
            pass


def today_from_baseline(students, today=None):
    """表里没有日期列时：每天第一次同步记下各人分数，之后的差值就是「今日」加分。"""
    day = (today or datetime.date.today()).isoformat()
    base = {}
    try:
        with open(BASELINE_PATH, encoding='utf-8') as f:
            base = json.load(f)
    except (OSError, ValueError):
        pass
    scores = base.get('scores') if base.get('date') == day else None
    changed = scores is None
    prev = base.get('prev') or {} if base.get('date') == day else {}
    if scores is None:
        scores = {}
        y = (datetime.date.fromisoformat(day) - datetime.timedelta(days=1)).isoformat()
        if base.get('date') == y:   # 换了一天：昨天一天涨的分 = 昨天最后一次的分 − 昨天开始时的分
            prev = {n: max(0, v - (base.get('scores') or {}).get(n, v)) for n, v in (base.get('last') or {}).items()}
    for s in students:
        if s['name'] not in scores:
            scores[s['name']] = s['score']
            changed = True
        s['today'] = max(0, s['score'] - scores[s['name']])
        s['yesterday'] = prev.get(s['name'], 0)
    last = {s['name']: s['score'] for s in students}
    if changed or last != base.get('last'):
        try:
            with open(BASELINE_PATH, 'w', encoding='utf-8') as f:
                json.dump({'date': day, 'scores': scores, 'last': last, 'prev': prev}, f, ensure_ascii=False)
        except OSError:
            pass


def read_csv(path, fields):
    if not os.path.isabs(path):
        path = os.path.join(HERE, path)
    try:
        with open(path, encoding='utf-8-sig', newline='') as f:
            return [dict(r) for r in csv.DictReader(io.StringIO(f.read()))]
    except OSError as e:
        raise SyncError('读不到 CSV 文件：%s' % e)


# ---------------------------------------------------------------- 同步循环

STATE = {'mode': 'starting', 'students': [], 'error': None, 'stamp': '', 'cfg': json.loads(json.dumps(DEFAULTS))}
LOCK = threading.Lock()
FEISHU = Feishu()


SHEET = {'records': None, 'fetched': '', 'next': 0.0, 'key': None, 'ignored': [], 'status': None}
REFRESH = threading.Event()   # 大屏上按 O：立刻重新读一次表格


def next_daily(hhmm, now=None):
    now = now or datetime.datetime.now()
    try:
        h, m = [int(x) for x in str(hhmm).split(':')[:2]]
    except ValueError:
        h, m = 12, 0
    t = now.replace(hour=h % 24, minute=m % 60, second=0, microsecond=0)
    if t <= now:
        t += datetime.timedelta(days=1)
    return t.timestamp()


def sheet_records(cfg):
    """飞书电子表格：启动时读一次，之后每天 sheet_daily_at（默认 12:00）读一次；中间一直用上次读到的数据。"""
    fs = cfg['feishu']
    url = (fs.get('sheet_url') or '').strip()
    if not url:
        return None
    if not (fs.get('app_id') and fs.get('app_secret')):
        SHEET['status'] = {'ok': False, 'msg': 'config.json 里还没填飞书应用的 app_id 和 app_secret', 'at': time.time()}
        if SHEET.get('warned') != url:
            log('config.json 里填了 sheet_url，但还没填飞书应用的 app_id 和 app_secret，暂不读取电子表格')
            SHEET['warned'] = url
        return None
    key = (url, fs.get('app_id'))
    if SHEET['key'] != key:
        SHEET.update(records=None, fetched='', next=0.0, key=key)
        try:
            with open(SHEET_CACHE_PATH, encoding='utf-8') as f:
                c = json.load(f)
            if c.get('url') == url:
                SHEET['cache'] = c
        except (OSError, ValueError):
            pass
    now = time.time()
    if SHEET['records'] is None or now >= SHEET['next']:
        try:
            recs = FEISHU.sheet(fs, url, dict(cfg['fields'], _mode=cfg.get('sheet_mode') or 'score', _day_max=cfg.get('sheet_day_max', 0)))
            SHEET['records'] = recs
            SHEET['fetched'] = datetime.datetime.now().strftime('%m-%d %H:%M')
            SHEET['next'] = next_daily(cfg.get('sheet_daily_at') or '12:00')
            try:
                with open(SHEET_CACHE_PATH, 'w', encoding='utf-8') as f:
                    json.dump({'url': url, 'fetched': SHEET['fetched'], 'records': recs}, f, ensure_ascii=False)
            except OSError:
                pass
            sm = getattr(FEISHU, 'summary', None) or {}
            ds = sm.get('days') or []
            dmsg = '，%d 天（%s～%s）' % (len(ds), ds[0].replace('-', '/'), ds[-1].replace('-', '/')) if ds else ''
            SHEET['status'] = {'ok': True, 'msg': '读到 %d 位学员%s' % (len(recs), dmsg), 'time': datetime.datetime.now().strftime('%H:%M:%S'), 'at': time.time()}
            if sm.get('text') and SHEET.get('summary') != sm['text']:
                SHEET['summary'] = sm['text']
                log('表格识别结果 → ' + sm['text'])
            log('已读取飞书电子表格：%d 行；下次读取 %s' % (len(recs), datetime.datetime.fromtimestamp(SHEET['next']).strftime('%m-%d %H:%M')))
        except SyncError as e:
            SHEET['status'] = {'ok': False, 'msg': str(e), 'at': time.time()}
            if SHEET['records'] is None and SHEET.get('cache'):
                SHEET['records'] = SHEET['cache'].get('records') or []
                SHEET['fetched'] = SHEET['cache'].get('fetched') or ''
            SHEET['next'] = now + 600
            if SHEET['records'] is None:
                if cfg.get('csv_path'):   # 有名单时不让表格出错拖垮整个大屏：名单照常显示，成绩等表格读通了再加上
                    if SHEET.get('lasterr') != str(e):
                        log('读取飞书电子表格失败（大屏先只显示名单，10 分钟后重试）：%s' % e)
                        SHEET['lasterr'] = str(e)
                    return None
                raise SyncError('读取飞书电子表格失败：%s' % e)
            log('读取飞书电子表格失败，先用 %s 读到的数据，10 分钟后重试：%s' % (SHEET['fetched'] or '上次', e))
    return SHEET['records']


def sync_once():
    cfg = load_config()
    fs = cfg['feishu']
    sheet = sheet_records(cfg)
    if cfg.get('csv_path'):
        source, records = 'csv', read_csv(cfg['csv_path'], cfg['fields'])
        if sheet is not None:   # 名单和分舵以 CSV 为准，成绩从电子表格按姓名加上去
            nf = cfg['fields']['name']
            names = {to_text(r.get(nf)) for r in records} - {''}
            if names:
                SHEET['ignored'] = sorted({to_text(r.get(nf)) for r in sheet} - names)
                sheet = [r for r in sheet if to_text(r.get(nf)) in names]
            records = records + sheet
            source = 'csv+sheet'
    elif sheet is not None:
        source, records = 'sheet', sheet
    elif fs.get('app_id') and fs.get('app_secret') and (fs.get('bitable_url') or fs.get('app_token')):
        source, records = 'feishu', FEISHU.records(fs)
    else:
        raise SyncError('config.json 里还没设置学员名单（csv_path）或飞书表格，没有数据可显示')
    students, has_date, missing = aggregate(records, cfg['fields'], cfg['rules'])
    if not has_date:
        today_from_baseline(students)
    bonus_of_day(students, cfg.get('bonus_reset_at') or '00:00', records=records, name_field=cfg['fields']['name'])
    by_sheet_dates(students, records, cfg)
    return cfg, source, students, len(records), missing


def sync_loop():
    last_note = None
    while True:
        wait = 20
        try:
            cfg, source, students, n, missing = sync_once()
            wait = cfg.get('poll_seconds') or 20
            with LOCK:
                STATE['cfg'] = cfg
                STATE['mode'] = 'demo' if source == 'demo' else 'live'
                if source != 'demo':
                    STATE['students'] = students
                    STATE['stamp'] = datetime.datetime.now().strftime('%H:%M:%S')
                STATE['error'] = None
            if source == 'demo':
                note = 'config.json 里还没填飞书应用信息，大屏先播放演示数据'
            else:
                label = {'feishu': '飞书多维表格', 'csv': 'CSV 文件', 'sheet': '飞书电子表格', 'csv+sheet': 'CSV 名单 + 飞书电子表格'}.get(source, source)
                if 'sheet' in source:
                    label += '（成绩读取于 %s，每天 %s 更新）' % (SHEET['fetched'] or '—', cfg.get('sheet_daily_at') or '12:00')
                note = '同步正常：%s，%d 条记录，%d 位学员' % (label, n, len(students))
                if source == 'csv+sheet' and SHEET['ignored']:
                    note += '；电子表格里这些名字不在名单里，已忽略：' + '、'.join(SHEET['ignored'][:15])
                if missing:
                    note += '；注意：表里没看到这些列（按 0 计）：' + '、'.join(missing)
        except SyncError as e:
            note = '同步失败：%s' % e
            with LOCK:
                STATE['mode'] = 'live'
                STATE['error'] = str(e)
        except Exception as e:  # 不让同步线程因为意外而停掉
            note = '同步程序出了意外：%r' % (e,)
            with LOCK:
                STATE['mode'] = 'live'
                STATE['error'] = '同步程序出了意外，请看运行窗口里的提示'
        if note != last_note:
            log(note)
            last_note = note
        try:
            REFRESH.wait(max(5, float(wait)))   # 平时按间隔等；按了 O 就提前醒来
            REFRESH.clear()
        except (TypeError, ValueError):
            time.sleep(20)


def scan_avatars():
    """assets/头像/ 里按“姓名.jpg”放的照片：返回 {姓名: (文件名, 修改时间)}。"""
    out = {}
    try:
        for fn in os.listdir(AVATAR_DIR):
            stem, ext = os.path.splitext(fn)
            if fn.startswith('.') or ext.lower() not in AVATAR_EXT:
                continue
            full = os.path.join(AVATAR_DIR, fn)
            if os.path.isfile(full):
                out[unicodedata.normalize('NFC', stem).strip()] = (fn, int(os.path.getmtime(full)))
    except OSError:
        pass
    return out


# ---------------------------------------------------------------- 学员电脑上报的实时 token

REPORTS = {}   # {姓名: {设备: {total, input, output, cached, requests, seen, day, base}}}
REPORT_LOCK = threading.Lock()
_report_saved = [0.0]
REPORT_FIELDS = ('total', 'input', 'output', 'cached', 'requests')


def load_reports():
    try:
        with open(REPORT_PATH, encoding='utf-8') as f:
            data = json.load(f)
        if isinstance(data, dict):
            REPORTS.update(data)
    except (OSError, ValueError):
        pass


def save_reports(force=False):
    if not force and time.time() - _report_saved[0] < 5:
        return
    _report_saved[0] = time.time()
    try:
        tmp = REPORT_PATH + '.tmp'
        with open(tmp, 'w', encoding='utf-8') as f:
            json.dump(REPORTS, f, ensure_ascii=False)
        os.replace(tmp, REPORT_PATH)
    except OSError:
        pass


def metric_of(d, metric):
    """计分用哪种 token：total=各平台自己显示的总量（默认）；effective=输出+未命中缓存的输入；output=只算输出。"""
    if metric == 'total':
        return int(d.get('total') or 0)
    if metric == 'output':
        return int(d.get('output') or 0)
    return int(d.get('output') or 0) + max(0, int(d.get('input') or 0) - int(d.get('cached') or 0))


def accept_report(raw, cfg):
    try:
        j = json.loads(raw.decode('utf-8'))
        assert isinstance(j, dict)
    except Exception:
        return 400, {'ok': False, 'error': '上报内容格式不对'}
    key = str(cfg.get('report_key') or '')
    if key and str(j.get('key') or '') != key:
        return 403, {'ok': False, 'error': '上报口令不对'}
    name = unicodedata.normalize('NFC', str(j.get('name') or '')).strip()
    with LOCK:
        names = {s['name'] for s in STATE['students']}
    if not name or (names and name not in names):
        return 404, {'ok': False, 'error': '名单里没有「%s」' % name}
    device = re.sub(r'[^A-Za-z0-9_-]', '', str(j.get('device') or ''))[:40] or 'default'
    vals = {}
    for k in REPORT_FIELDS:
        try:
            vals[k] = max(0, min(int(j.get(k) or 0), 10 ** 13))
        except (TypeError, ValueError):
            vals[k] = 0
    today = datetime.date.today().isoformat()
    metric = cfg.get('token_metric') or 'total'
    with REPORT_LOCK:
        devs = REPORTS.setdefault(name, {})
        fresh = device not in devs
        d = devs.setdefault(device, {})
        if d.get('day') != today:   # 今天第一次上报：记下此前的数，当作“今日加分”的起点；上一天的起点留着算“昨日加分”
            if not fresh:
                d['ybase'], d['yday'] = d.get('base'), d.get('day')
            d['base'] = {k: int(d.get(k) or 0) for k in REPORT_FIELDS} if not fresh else dict(vals)
            d['day'] = today
        for k, v in vals.items():   # 只增不减：学员清了本机记录也不会掉分
            d[k] = max(v, int(d.get(k) or 0))
        d['seen'] = time.time()
        counted = metric_of(d, metric)
        save_reports(force=fresh)
    if fresh:
        log('token 上报接入：%s' % name)
    return 200, {'ok': True, 'metric': metric, 'counted': counted, 'since': cfg.get('start_date') or ''}


def combine(devs, pick):
    """一个学员名下所有设备的用量：不同电脑的上报程序相加；Grok 扩展（设备名 grok-…）读的是同一个 grok.com 账号，
    扩展重装后会换一个设备名、再从开营日重读一遍，所以只取其中最大的一份，避免重复计入。"""
    local = sum(pick(d) for k, d in devs.items() if not k.startswith('grok-'))
    grok = max([pick(d) for k, d in devs.items() if k.startswith('grok-')] or [0])
    return local + grok


def y_end(d, metric, today, yday):
    """这台设备昨天结束时的用量。"""
    if d.get('day') == today:
        return metric_of(d.get('base') or d, metric)
    return metric_of(d, metric)


def y_start(d, metric, today, yday):
    """这台设备昨天开始时的用量（昨天没上报过就当作没涨）。"""
    if d.get('day') == today and d.get('yday') == yday and d.get('ybase'):
        return metric_of(d['ybase'], metric)
    if d.get('day') == yday:
        return metric_of(d.get('base') or d, metric)
    return y_end(d, metric, today, yday)


def with_reports(students, cfg):
    """把实时上报的 token 加到表里的 token 上，重新算分。"""
    metric = cfg.get('token_metric') or 'total'
    rules = cfg['rules']
    per = float(rules.get('token_per_point') or 1000000)
    today = datetime.date.today().isoformat()
    yday = (datetime.date.today() - datetime.timedelta(days=1)).isoformat()
    now = time.time()
    out, online, total = [], 0, 0
    with REPORT_LOCK:
        for s in students:
            devs = REPORTS.get(s['name'])
            if not devs:
                out.append(s)
                continue
            total += 1
            val = combine(devs, lambda d: metric_of(d, metric))
            if any(now - float(d.get('seen') or 0) < 90 for d in devs.values()):
                online += 1
            t = dict(s)
            t['tok'] = tidy(s['tok'] + val)
            t['score'] = points(t, rules)
            # 昨日 / 今日加分只算飞书表格里那一天的笔记、作业、考勤、课堂额外加分；token 的分只进总分
            out.append(t)
    return out, {'online': online, 'total': total}


def payload():
    with LOCK:
        cfg = STATE['cfg']
        if STATE['mode'] in ('demo', 'starting'):   # 第一轮同步还没完成：让大屏等着，不放演示数据
            return {'mode': 'starting'}
        students, reporters = with_reports(STATE['students'], cfg)
        return {
            'mode': 'live',
            'students': students,
            'reporters': reporters,
            'error': STATE['error'],
            'stamp': STATE['stamp'],
            'rules': cfg['rules'],
            'title': cfg.get('title') or '',
            'start_date': cfg.get('start_date') or '',
            'avatars': {k: v[1] for k, v in scan_avatars().items()},
            'sheet': SHEET.get('status'),
            'board_poll_seconds': min(5, max(3, int(float(cfg.get('poll_seconds') or 20) // 2))),
        }


# ---------------------------------------------------------------- 网页服务

class Handler(BaseHTTPRequestHandler):
    server_version = 'LeitaiBoard/1.0'

    def log_message(self, *a):
        pass

    def _send(self, code, body, ctype):
        self.send_response(code)
        self.send_header('Content-Type', ctype)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self._cors()
        self.end_headers()
        if self.command != 'HEAD':
            self.wfile.write(body)

    def _cors(self):
        # 只对浏览器扩展放行跨域（学员浏览器里读 Grok Bot 用量页的扩展要往这里上报）
        origin = self.headers.get('Origin') or ''
        if origin.startswith('chrome-extension://') or origin.startswith('moz-extension://'):
            self.send_header('Access-Control-Allow-Origin', origin)
            self.send_header('Access-Control-Allow-Methods', 'GET, POST, OPTIONS')
            self.send_header('Access-Control-Allow-Headers', 'Content-Type')
            self.send_header('Access-Control-Allow-Private-Network', 'true')
            self.send_header('Vary', 'Origin')

    def do_OPTIONS(self):
        self.send_response(204)
        self._cors()
        self.send_header('Content-Length', '0')
        self.end_headers()

    def do_GET(self):
        path = urllib.parse.unquote(urllib.parse.urlparse(self.path).path)
        try:
            if path in ('/', '/index.html', '/' + HTML_NAME):
                with open(os.path.join(HERE, HTML_NAME), 'rb') as f:
                    return self._send(200, f.read(), 'text/html; charset=utf-8')
            if path == '/api/data':
                return self._send(200, json.dumps(payload(), ensure_ascii=False).encode('utf-8'),
                                  'application/json; charset=utf-8')
            if path == '/api/names':   # 上报程序用：让学员从名单里选自己
                with LOCK:
                    cfg = STATE['cfg']
                    names = [s['name'] for s in STATE['students']]
                key = str(cfg.get('report_key') or '')
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                if key and (q.get('key') or [''])[0] != key:
                    return self._send(403, json.dumps({'ok': False, 'error': '上报口令不对'}, ensure_ascii=False).encode('utf-8'),
                                      'application/json; charset=utf-8')
                body = {'ok': True, 'names': names, 'since': cfg.get('start_date') or '',
                        'metric': cfg.get('token_metric') or 'total'}
                return self._send(200, json.dumps(body, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
            if path.startswith('/avatar/'):
                hit = scan_avatars().get(unicodedata.normalize('NFC', os.path.basename(path)).strip())
                if hit:  # 只发放 头像 文件夹里扫描到的文件
                    with open(os.path.join(AVATAR_DIR, hit[0]), 'rb') as f:
                        return self._send(200, f.read(), mimetypes.guess_type(hit[0])[0] or 'image/jpeg')
            if path.startswith('/assets/'):
                name = os.path.basename(path)  # 只认 assets 文件夹里的文件名，不接受子路径
                full = os.path.join(ASSETS_DIR, name)
                if name and not name.startswith('.') and os.path.isfile(full):
                    with open(full, 'rb') as f:
                        return self._send(200, f.read(), mimetypes.guess_type(name)[0] or 'application/octet-stream')
        except OSError:
            pass
        except (BrokenPipeError, ConnectionResetError):
            return
        self._send(404, '没有这个页面'.encode('utf-8'), 'text/plain; charset=utf-8')

    do_HEAD = do_GET

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        try:
            n = int(self.headers.get('Content-Length') or 0)
            if path == '/api/refresh-sheet':   # 大屏上按 O：马上重新读一次飞书电子表格
                with LOCK:
                    cfg = STATE['cfg']
                if not (cfg.get('feishu') or {}).get('sheet_url'):
                    obj = {'ok': False, 'msg': 'config.json 里没有填 sheet_url（飞书电子表格地址）'}
                elif time.time() - SHEET.get('asked', 0) < 10:
                    obj = {'ok': True, 'msg': '刚刚已经在读了，请稍等'}
                else:
                    SHEET['asked'] = time.time()
                    SHEET['next'] = 0.0
                    REFRESH.set()
                    log('大屏上按了 O：马上重新读取飞书电子表格')
                    obj = {'ok': True, 'msg': '正在重新读取飞书表格…'}
                return self._send(200, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
            if path != '/api/token' or not 0 < n <= 8192:
                return self._send(404, '没有这个接口'.encode('utf-8'), 'text/plain; charset=utf-8')
            with LOCK:
                cfg = STATE['cfg']
            code, obj = accept_report(self.rfile.read(n), cfg)
            self._send(code, json.dumps(obj, ensure_ascii=False).encode('utf-8'), 'application/json; charset=utf-8')
        except (BrokenPipeError, ConnectionResetError, ValueError):
            return


# ---------------------------------------------------------------- 每天定时导出成绩表（.xlsx）

EXPORT_DIR = os.path.join(HERE, '每日导出')


def _xml(v):
    return (str(v).replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;').replace('"', '&quot;'))


def write_xlsx(path, title, head, rows, widths):
    """不依赖任何第三方库，直接写一个 Excel 能打开的 .xlsx：表头加粗、冻结首行。"""
    import zipfile
    title = re.sub(r'[\\/?*\[\]:]', '', title)[:31] or 'Sheet1'

    def cell(ref, v, style=0):
        st = ' s="%d"' % style if style else ''
        if isinstance(v, (int, float)) and not isinstance(v, bool):
            return '<c r="%s"%s><v>%s</v></c>' % (ref, st, repr(v) if isinstance(v, float) else v)
        return '<c r="%s" t="inlineStr"%s><is><t xml:space="preserve">%s</t></is></c>' % (ref, st, _xml(v))
    lines = []
    for i, r in enumerate([head] + rows, 1):
        lines.append('<row r="%d">%s</row>' % (i, ''.join(cell('%s%d' % (col_letter(j + 1), i), v, 1 if i == 1 else 0) for j, v in enumerate(r))))
    cols = ''.join('<col min="%d" max="%d" width="%s" customWidth="1"/>' % (j + 1, j + 1, w) for j, w in enumerate(widths))
    sheet = ('<?xml version="1.0" encoding="UTF-8" standalone="yes"?>'
             '<worksheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main">'
             '<sheetViews><sheetView workbookViewId="0"><pane ySplit="1" topLeftCell="A2" activePane="bottomLeft" state="frozen"/></sheetView></sheetViews>'
             '<cols>%s</cols><sheetData>%s</sheetData></worksheet>') % (cols, ''.join(lines))
    files = {
        '[Content_Types].xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Types xmlns="http://schemas.openxmlformats.org/package/2006/content-types"><Default Extension="rels" ContentType="application/vnd.openxmlformats-package.relationships+xml"/><Default Extension="xml" ContentType="application/xml"/><Override PartName="/xl/workbook.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet.main+xml"/><Override PartName="/xl/worksheets/sheet1.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.worksheet+xml"/><Override PartName="/xl/styles.xml" ContentType="application/vnd.openxmlformats-officedocument.spreadsheetml.styles+xml"/></Types>',
        '_rels/.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/officeDocument" Target="xl/workbook.xml"/></Relationships>',
        'xl/workbook.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><workbook xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main" xmlns:r="http://schemas.openxmlformats.org/officeDocument/2006/relationships"><sheets><sheet name="%s" sheetId="1" r:id="rId1"/></sheets></workbook>' % _xml(title[:31]),
        'xl/_rels/workbook.xml.rels': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><Relationships xmlns="http://schemas.openxmlformats.org/package/2006/relationships"><Relationship Id="rId1" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/worksheet" Target="worksheets/sheet1.xml"/><Relationship Id="rId2" Type="http://schemas.openxmlformats.org/officeDocument/2006/relationships/styles" Target="styles.xml"/></Relationships>',
        'xl/styles.xml': '<?xml version="1.0" encoding="UTF-8" standalone="yes"?><styleSheet xmlns="http://schemas.openxmlformats.org/spreadsheetml/2006/main"><fonts count="2"><font><sz val="11"/><name val="Calibri"/></font><font><b/><sz val="11"/><name val="Calibri"/></font></fonts><fills count="2"><fill><patternFill patternType="none"/></fill><fill><patternFill patternType="gray125"/></fill></fills><borders count="1"><border/></borders><cellStyleXfs count="1"><xf numFmtId="0" fontId="0" fillId="0" borderId="0"/></cellStyleXfs><cellXfs count="2"><xf numFmtId="0" fontId="0" fillId="0" borderId="0" xfId="0"/><xf numFmtId="0" fontId="1" fillId="0" borderId="0" xfId="0" applyFont="1"/></cellXfs><cellStyles count="1"><cellStyle name="Normal" xfId="0" builtinId="0"/></cellStyles></styleSheet>',
        'xl/worksheets/sheet1.xml': sheet,
    }
    tmp = path + '.tmp'
    with zipfile.ZipFile(tmp, 'w', zipfile.ZIP_DEFLATED) as z:
        for k, v in files.items():
            z.writestr(k, v)
    os.replace(tmp, path)


def roster_info(cfg):
    """从学员名单 CSV 里取学号、地区（大屏不显示，导出时要用）。"""
    info = {}
    if not cfg.get('csv_path'):
        return info
    try:
        for r in read_csv(cfg['csv_path'], cfg['fields']):
            n = norm_name(r.get(cfg['fields']['name']))
            if n:
                info[n] = {'id': to_text(r.get('学号')), 'region': to_text(r.get('地区'))}
    except SyncError:
        pass
    return info


def export_now(tag=''):
    """把此刻大屏上的成绩按排名导出成 .xlsx，返回文件路径。"""
    with LOCK:
        cfg = STATE['cfg']
        base = list(STATE['students'])
    if not base:
        raise SyncError('还没读到学员数据，没法导出')
    students, _ = with_reports(base, cfg)
    students.sort(key=lambda x: (-(x.get('score') or 0), -(x.get('hw') or 0), -(x.get('notes') or 0), x['name']))
    info = roster_info(cfg)
    now = datetime.datetime.now()
    head = ['排名', '学号', '姓名', '分舵', '地区', 'token 消耗量', '笔记', '作业', '考勤', '昨日加分', '今日加分', '课堂额外加分（累计）', '总分']
    rows = []
    for i, x in enumerate(students, 1):
        sid = info.get(x['name'], {}).get('id', '')
        rows.append([i, int(sid) if sid.isdigit() else sid, x['name'], x.get('city') or '', info.get(x['name'], {}).get('region', ''),
                     int(x.get('tok') or 0), x.get('notes') or 0, x.get('hw') or 0, x.get('att') or 0,
                     x.get('yesterday') or 0, x.get('today') or 0, x.get('bonus') or 0, x.get('score') or 0])
    os.makedirs(EXPORT_DIR, exist_ok=True)
    path = os.path.join(EXPORT_DIR, '擂台榜成绩_%s%s.xlsx' % (now.strftime('%Y-%m-%d_%H%M'), tag))
    write_xlsx(path, now.strftime('%m月%d日%H点%M分'), head, rows, [6, 6, 10, 16, 8, 16, 8, 8, 8, 16, 10, 20, 8])
    return path


def export_loop():
    """每天 export_at（默认 20:30）导出一次。那个时刻电脑没开着的话，当天开机后补导一次。"""
    done = None
    try:
        names = os.listdir(EXPORT_DIR)
    except OSError:
        names = []
    while True:
        time.sleep(20)
        try:
            with LOCK:
                cfg, ready = STATE['cfg'], STATE['mode'] == 'live' and bool(STATE['students'])
            at = str(cfg.get('export_at') or '').strip()
            if not at or not ready:
                continue
            now = datetime.datetime.now()
            h, m = [int(v) for v in at.split(':')[:2]]
            today = now.strftime('%Y-%m-%d')
            if now < now.replace(hour=h, minute=m, second=0, microsecond=0) or done == today:
                continue
            if any(n.startswith('擂台榜成绩_%s_' % today) and not n.endswith('手动.xlsx') for n in names):
                done = today
                continue
            path = export_now()
            done = today
            names.append(os.path.basename(path))
            log('已导出今天的成绩表：%s' % os.path.relpath(path, HERE))
        except Exception as e:  # 导出失败不影响大屏
            log('自动导出成绩表失败：%r' % (e,))
            time.sleep(300)


def lan_ip():
    try:
        s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        s.connect(('10.255.255.255', 1))
        ip = s.getsockname()[0]
        s.close()
        return ip
    except OSError:
        return ''


def main():
    try:
        cfg = load_config()
    except SyncError as e:
        print(e)
        sys.exit(1)
    port = int(cfg.get('port') or 8765)
    try:
        httpd = ThreadingHTTPServer(('0.0.0.0', port), Handler)
    except OSError:
        print('端口 %d 已被占用：擂台榜可能已经在运行了。直接打开 http://localhost:%d ，或把 config.json 里的 port 换一个数字。' % (port, port))
        sys.exit(1)
    httpd.daemon_threads = True
    load_reports()
    threading.Thread(target=sync_loop, daemon=True).start()
    threading.Thread(target=export_loop, daemon=True).start()
    url = 'http://localhost:%d' % port
    print('且曼大冰小屋 AI 擂台榜 已启动')
    print('  本机打开：            %s' % url)
    ip = lan_ip()
    if ip:
        print('  同一网络的电视/电脑：  http://%s:%d' % (ip, port))
    if ip:
        print('  学员上报程序填的地址：  http://%s:%d' % (ip, port))
    print('  关闭：在这个窗口按 Ctrl+C')
    print()
    if cfg.get('open_browser') and '--no-browser' not in sys.argv:
        try:
            import webbrowser
            threading.Timer(1.0, lambda: webbrowser.open(url)).start()
        except Exception:
            pass
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print('\n已停止')


if __name__ == '__main__':
    main()
