#!/usr/bin/env python3
"""pipeline.py · dealhot 原始候选层 + 精选入库 + 统计

目标架构（task #1）：
    fetch → raw_candidates(DB) → 硬筛/去重 → 逐条精选写 sum/why → items(DB)
          → build → index.html + archive/ + channel post

与旧 build.py fetch 的区别（旧实现的三处硬错误）：
  1. 旧实现用 `?d=<date>&d=<date>&limit=20` —— `d` 不是该接口的参数，返回的是「最新 20 条」，
     不是当天事件；同一天被写进多天时，四天内容完全一样。
  2. 旧实现抓完直接 INSERT items —— 原始候选与正式条目没有分离，也没有去重闸门。
  3. 旧实现 url 兜底成 `https://www.itjuzi.com/`（首页），违反「正式条目保留具体原文 URL」。
  （旧 build.py 的 fetch 子命令已删除 —— 抓取只有本文件这一条路径。）

命令：
  migrate                     建 raw_candidates 表 + items.raw_id 列（幂等，可重复跑）
  fetch --date D              抓 IT桔子 4 端点当天事件 → raw_candidates（绝不直写 items）
  import-aihot --date D       把 AIHOT 候选（fetch_aihot.py --json）写进 raw_candidates
  list --date D               列出当天候选，供人工挑选
  accept --date D --file F    精选结果 → items（整批校验 + 单事务写入 + 7 日对称去重，fail-closed）
  replace --from D --to D --files F1,F2
                              历史替换：整批校验通过后单事务 DELETE 旧行 + INSERT 新行，失败整批回滚
  stats --date D [--json]     raw/selected/published、来源、板块、score 分布、拒绝原因、字段失败

环境变量：
  DEALHOT_DB        覆盖 DB 路径（默认 <repo>/dealhot.db）
  DEALHOT_ITJUZI_ENV  覆盖凭证 env 路径（默认 <repo>/.secrets/itjuzi.env）
"""
import argparse
import hashlib
import json
import os
import re
import sqlite3
import sys
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

DEALHOT_DIR = Path(__file__).resolve().parent.parent
DB_PATH = Path(os.environ.get('DEALHOT_DB', DEALHOT_DIR / 'dealhot.db'))
ITJUZI_ENV = Path(os.environ.get('DEALHOT_ITJUZI_ENV', DEALHOT_DIR / '.secrets' / 'itjuzi.env'))

API_BASE = os.environ.get('DEALHOT_ITJUZI_API', 'https://openapi.itjuzi.com')
BJ = timezone(timedelta(hours=8))

ALLOWED_CATS = {'minority', 'ma', 'ipo', 'bigtech', 'ai', 'frontier'}
ALLOWED_REGIONS = {'中国', '美国', '亚太', '中东', '巴西', '欧洲', '全球'}

# 首页 URL 判定：path 为空或 '/' 即为首页（正式条目必须有具体原文链接）
HOMEPAGE_HOSTS = {'www.itjuzi.com', 'itjuzi.com', 'aihot.virxact.com', 'aihot.news'}

# why / sum 里不允许出现的股票买卖话术（task #1：不要股票买卖意见）
ADVICE_PATTERNS = [
    '建议买入', '建议卖出', '建议增持', '建议减持', '加仓', '减仓', '建仓', '满仓', '空仓',
    '目标价', '持仓', '重仓', '抄底', '追高', '配置比例',
]

ROUND_UNRESOLVED = re.compile(r'#\d+')
CDATA = re.compile(r'<!\[CDATA\[', re.I)


# ---------------------------------------------------------------- helpers
def now_iso():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')


def get_conn():
    return sqlite3.connect(DB_PATH)


def canonical_url(url):
    """规范化 URL：去 www、去追踪参数与 fragment。"""
    if not url:
        return ''
    try:
        pr = urllib.parse.urlparse(url)
    except ValueError:
        return url.strip().lower()
    host = (pr.netloc or '').lower()
    if host.startswith('www.'):
        host = host[4:]
    keep = [(k, v) for k, v in urllib.parse.parse_qsl(pr.query or '')
            if not k.lower().startswith(('utm_', 'spm', 'from', 'scene', 'xtrack', 'chksm',
                                         'poc_token', 'share', '__biz'))]
    keep.sort()
    path = (pr.path or '').rstrip('/')
    return f'{host}{path}?{urllib.parse.urlencode(keep)}'


def event_hash(subject, amount, round_name, parties, url, structured):
    """**跨来源**的事件指纹。

    - 结构化 deal（投资/收购/合并）：主体 + 金额 + 轮次 + 参与方 → 同一事件换来源仍是同一个 hash
    - 新闻：canonical URL（去 www / 去追踪参数）→ 同一链接换标题仍是同一个 hash
    跨来源的同一事件，再由 dedupe_key（主体名）补强。
    """
    if structured:
        raw = '|'.join([
            (subject or '').strip(),
            (amount or '').strip().replace(' ', ''),
            (round_name or '').strip(),
            '、'.join(sorted(p for p in (parties or []) if p)),
        ])
    else:
        raw = canonical_url(url) or (subject or '').strip()
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def content_hash(source, title, amount, round_name, parties):
    raw = '|'.join([
        (source or '').strip(),
        (title or '').strip(),
        (amount or '').strip(),
        (round_name or '').strip(),
        '、'.join(sorted(p for p in (parties or []) if p)),
    ])
    return hashlib.sha256(raw.encode('utf-8')).hexdigest()


def load_itjuzi_env():
    if ITJUZI_ENV.exists():
        for line in ITJUZI_ENV.read_text().strip().split('\n'):
            if '=' in line:
                k, v = line.split('=', 1)
                os.environ.setdefault(k.strip(), v.strip())


def itjuzi_token():
    load_itjuzi_env()
    appid = os.environ.get('ITJUZI_APPID')
    appkey = os.environ.get('ITJUZI_APPKEY')
    if not appid or not appkey:
        raise RuntimeError('缺少 ITJUZI_APPID / ITJUZI_APPKEY（%s）' % ITJUZI_ENV)
    data = urllib.parse.urlencode({
        'appid': appid, 'appkey': appkey, 'granttype': 'client_credentials'
    }).encode()
    req = urllib.request.Request(f'{API_BASE}/oauth2.0/get_access_token', data=data)
    payload = json.loads(urllib.request.urlopen(req, timeout=20).read())
    return payload['data']['access_token']


def itjuzi_get(token, path, params):
    """调 IT桔子 API。**任何异常都当成错误返回**（绝不把错误当成「今天没数据」）。

    实测（2026-12-05）：
      · code=1000 才是成功；code=1001 = Invalid Parameter（例如 date_start == date_end）
      · 旧实现直接 `payload.get('data') or []` → code=1001 的错误响应被静默变成「0 条」，
        看起来像「那天没有交易」，实际是请求写错了。
    """
    url = f'{API_BASE}/{path}?' + urllib.parse.urlencode(params)
    req = urllib.request.Request(url, headers={'AUTHORIZATION': f'Bearer {token}'})
    try:
        raw = urllib.request.urlopen(req, timeout=30).read()
    except Exception as e:
        return None, f'{path}: {e}'
    if not raw.strip():
        return None, f'{path}: 空响应'
    try:
        payload = json.loads(raw)
    except Exception as e:
        return None, f'{path}: JSON 解析失败 {e}'
    code = payload.get('code')
    if code != 1000:
        return None, f'{path}: API code={code} info={payload.get("info")}'
    data = payload.get('data')
    if not isinstance(data, list):
        return None, f'{path}: data 不是数组（{type(data).__name__}）'
    return data, None


def names_of(value):
    out = []
    if isinstance(value, list):
        for v in value:
            if isinstance(v, dict):
                n = v.get('name') or v.get('com_legal_name') or v.get('com_name')
                if n:
                    out.append(str(n))
            elif isinstance(v, str) and v.strip():
                out.append(v.strip())
    elif isinstance(value, str) and value.strip():
        out.append(value.strip())
    return out


def first_news_url(row):
    news = row.get('news')
    if isinstance(news, list):
        for n in news:
            if isinstance(n, dict):
                for k in ('url', 'news_url', 'link'):
                    u = (n.get(k) or '').strip()
                    if u.startswith('http'):
                        return u
            elif isinstance(n, str) and n.startswith('http'):
                return n
    for k in ('news_url', 'url', 'source_url', 'link'):
        u = (row.get(k) or '').strip()
        if isinstance(u, str) and u.startswith('http'):
            return u
    return None


def event_date_of(row, yk, mk, dk):
    y, m, d = row.get(yk), row.get(mk), row.get(dk)
    try:
        return f'{int(y):04d}-{int(m):02d}-{int(d):02d}'
    except (TypeError, ValueError):
        return None


def utc_to_bj_date(iso_ts):
    """UTC 时间戳 → 北京时间日期（UTC+8）。00:00–07:59 UTC 的条目属于北京时间次日。"""
    if not iso_ts:
        return None
    try:
        dt = datetime.fromisoformat(str(iso_ts).replace('Z', '+00:00'))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(BJ).strftime('%Y-%m-%d')


# ---------------------------------------------------------------- migrate
def cmd_migrate(args):
    conn = get_conn()
    c = conn.cursor()
    c.execute('''
        CREATE TABLE IF NOT EXISTS raw_candidates (
            id INTEGER PRIMARY KEY AUTOINCREMENT,
            source TEXT NOT NULL,
            source_id TEXT,
            url TEXT,
            event_date TEXT NOT NULL,
            published_at TEXT,
            fetched_at TEXT NOT NULL,
            title TEXT NOT NULL,
            summary TEXT,
            category TEXT,
            score REAL,
            round_name TEXT,
            amount TEXT,
            parties TEXT,
            content_hash TEXT NOT NULL,
            event_hash TEXT,
            subject TEXT,
            raw_json TEXT,
            status TEXT NOT NULL DEFAULT 'candidate',
            selected_item_id INTEGER,
            note TEXT,
            UNIQUE(source, content_hash)
        )
    ''')
    c.execute('CREATE INDEX IF NOT EXISTS idx_raw_date ON raw_candidates(event_date)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_raw_status ON raw_candidates(status)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_raw_url ON raw_candidates(url)')
    raw_cols = {r[1] for r in c.execute('PRAGMA table_info(raw_candidates)')}
    for col, decl in (('event_hash', 'TEXT'), ('subject', 'TEXT')):
        if col not in raw_cols:
            c.execute(f'ALTER TABLE raw_candidates ADD COLUMN {col} {decl}')
            print(f'raw_candidates: 新增列 {col}')
    # 索引要在列存在之后建
    c.execute('CREATE INDEX IF NOT EXISTS idx_raw_event_hash ON raw_candidates(event_hash)')
    c.execute('CREATE INDEX IF NOT EXISTS idx_raw_subject ON raw_candidates(subject)')
    cols = {r[1] for r in c.execute('PRAGMA table_info(items)')}
    if not cols:
        # 全新 DB：先建 items 表再迁 raw_candidates（测试用空库也能跑通）
        c.execute('''
            CREATE TABLE items (
              id INTEGER PRIMARY KEY AUTOINCREMENT,
              date TEXT NOT NULL,
              t TEXT NOT NULL,
              src TEXT NOT NULL,
              cat TEXT NOT NULL,
              regions TEXT NOT NULL,
              score INTEGER NOT NULL,
              title TEXT NOT NULL,
              url TEXT,
              sum TEXT,
              ma_cap TEXT,
              tags TEXT,
              commit_sha TEXT,
              why TEXT,
              UNIQUE(date, src, title)
            )
        ''')
        for idx, ddl in (('idx_date', 'CREATE INDEX IF NOT EXISTS idx_date ON items(date)'),
                         ('idx_src', 'CREATE INDEX IF NOT EXISTS idx_src ON items(src)'),
                         ('idx_cat', 'CREATE INDEX IF NOT EXISTS idx_cat ON items(cat)'),
                         ('idx_date_score', 'CREATE INDEX IF NOT EXISTS idx_date_score ON items(date, score DESC)')):
            c.execute(ddl)
        print('items: 新建表（空库）')
        cols = {r[1] for r in c.execute('PRAGMA table_info(items)')}
    if 'why' not in cols:
        c.execute('ALTER TABLE items ADD COLUMN why TEXT')
        print('items: 新增列 why')
    if 'raw_id' not in cols:
        c.execute('ALTER TABLE items ADD COLUMN raw_id INTEGER')
        print('items: 新增列 raw_id')
    conn.commit()
    print(f'✓ schema 就绪（DB: {DB_PATH}）')
    conn.close()
    return 0


# ---------------------------------------------------------------- fetch
def fetch_window(token, path, date_pattern, d_from, d_to, orders=(1, 2)):
    """取一个日期窗口。

    实测（2026-12-05）：
      · `date_start == date_end` → API code=1001 Invalid Parameter（**不是** 0 条）
      · `date_end` 是**排他**的：[D, D+1) 只返回 D 披露的数据
      · `date_pattern=1` 按**披露时间**(create_time) 过滤 —— 唯一可靠的硬过滤
      · `date_pattern=2` 按**事件发生日**排序/过滤，能补上事件日==D 但披露时间在窗口外的老单
      · `date_pattern=3` 语义不稳（宽窗口直接返回 0 条），且 merger 端点用它会 HTTP 500 → 不用
      · `offset` 参数**无效**（offset=0 与 offset=10 返回同一批）；单次上限 limit=100
      · **快讯端点不接受 order=2**（code=1001）→ orders 要按端点区分
    第一遍 order=1 失败 = 硬错误；后续补充遍失败 = 警告（端点本身成功，只是少了一个切片）。
    """
    out, warns = [], []
    for order in orders:
        rows, err = itjuzi_get(token, path, {
            'date_pattern': date_pattern, 'date_start': d_from, 'date_end': d_to,
            'limit': 100, 'order': order, 'order_rules': 1,
        })
        if err:
            if order == orders[0]:
                return [], err, warns
            warns.append(f'{path}[order={order}] {err}')
            continue
        out.extend(rows)
    return out, None, warns


def normalize_itjuzi(kind, row, target_date):
    if kind == 'investevent':
        title = (row.get('event_title') or '').strip()
        event_date = event_date_of(row, 'invest_year', 'invest_month', 'invest_day')
        parties = names_of(row.get('leading_investor')) + names_of(row.get('following_investor'))
        amount = (row.get('approximate_amount_name') or '').strip()
        if not amount or amount == '未透露':
            detail = (row.get('detail_amount') or '').strip()
            currency = (row.get('currency_name') or '').strip()
            amount = f'{detail}{currency}' if detail else ''
        category = row.get('com_industry_name') or row.get('com_sub_industry_name') or ''
        summary = (row.get('event_des') or '').strip()
        round_name = (row.get('round_name') or '').strip()
        source_id = str(row.get('event_id') or '')
        published = row.get('create_time')
    elif kind in ('acquisition', 'merger'):
        title = (row.get('event_tilte') or row.get('event_title') or '').strip()  # API 字段拼写有 typo
        event_date = event_date_of(row, 'purchase_year', 'purchase_month', 'purchase_day')
        parties = names_of(row.get('purchaser'))
        amount = (row.get('approximate_amount_name') or '').strip()
        if not amount or amount == '未透露':
            detail = (row.get('detail_amount') or '').strip()
            currency = (row.get('currency_name') or '').strip()
            amount = f'{detail}{currency}' if detail else ''
        category = row.get('com_industry_name') or row.get('com_sub_industry_name') or ''
        summary = (row.get('event_des') or '').strip()
        round_name = ''
        source_id = str(row.get('event_id') or '')
        published = row.get('create_time')
    elif kind == 'news':
        title = (row.get('news_title') or '').strip()
        event_date = (row.get('news_time') or '')[:10] or None
        parties = names_of(row.get('related_party'))
        amount = ''
        # category 是**行业/题材**，不是媒体名 —— 媒体名放进 summary（闸门按行业查 bigtech 错分）
        category = '快讯'
        media = (row.get('news_source') or '').strip()
        summary = f'来源媒体：{media}' if media else ''
        round_name = ''
        source_id = str(row.get('news_id') or row.get('id') or '')
        published = row.get('news_time')
    else:
        return None

    if not title or not event_date or event_date != target_date:
        return None

    url = first_news_url(row)
    structured = kind in ('investevent', 'acquisition', 'merger')
    # 主体 = 公司/机构名。新闻类**不**用媒体名当主体（那是来源，不是主体，会误拦同一家媒体的两条新闻）
    subject = (row.get('com_name') or '').strip() if structured else ''
    return {
        'source': 'IT桔子',
        'source_id': source_id,
        'url': url,
        'event_date': event_date,
        'published_at': published,
        'title': title,
        'summary': summary,
        'category': category,
        'score': None,
        'round_name': round_name,
        'amount': amount,
        'parties': '、'.join(parties),
        'content_hash': content_hash('IT桔子', title, amount, round_name, parties),
        'event_hash': event_hash(subject, amount, round_name, parties, url, structured),
        'subject': subject,
        'raw_json': json.dumps(row, ensure_ascii=False),
    }


def insert_candidates(rows):
    conn = get_conn()
    c = conn.cursor()
    added = existed = 0
    fetched = now_iso()
    for r in rows:
        try:
            c.execute('''
                INSERT INTO raw_candidates
                    (source, source_id, url, event_date, published_at, fetched_at, title, summary,
                     category, score, round_name, amount, parties, content_hash, event_hash, subject,
                     raw_json, status)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?, 'candidate')
            ''', (r['source'], r['source_id'], r['url'], r['event_date'], r['published_at'], fetched,
                  r['title'], r['summary'], r['category'], r['score'], r['round_name'], r['amount'],
                  r['parties'], r['content_hash'], r.get('event_hash'), r.get('subject'), r['raw_json']))
            added += 1
        except sqlite3.IntegrityError as e:
            # **只吞唯一键冲突**（同一条候选重复抓到了）。其他完整性错误（NOT NULL / CHECK…）
            # 必须响亮地失败 —— 旧实现一律当「已存在」，把 event_date=None 这类真错误
            # 变成 rc=0 的假成功（2026-12-05 @Detong 验收指出）。
            msg = str(e)
            if 'UNIQUE constraint failed' in msg and 'content_hash' in msg:
                existed += 1
                continue
            conn.rollback()
            conn.close()
            raise RuntimeError(f'写入 raw_candidates 失败（不是唯一键冲突，是真的写错了）：{msg}') from e
    conn.commit()
    conn.close()
    return added, existed


def cmd_fetch(args):
    # 开始即写 running：旧的 complete 立刻失效，闸门在本命令跑完前不放行
    fetch_status_start(args.date, 'IT桔子')
    try:
        token = itjuzi_token()
    except Exception as e:
        # token 拿不到 = **一条 IT桔子 都没覆盖**，不能算「部分抓取」→ 一律失败
        print(f'✗ 抓取不完整：取 token 失败（{e}）')
        _record_fetch_errors([f'token: {e}'])
        record_fetch_status(args.date, 'IT桔子', 'failed', f'token: {e}')
        print('   → token 全失等于当天没有任何 IT桔子 覆盖，不接受部分结果（--allow-partial 对此无效）')
        return 5
    target = args.date
    d0 = datetime.strptime(target, '%Y-%m-%d')
    d_prev = (d0 - timedelta(days=1)).strftime('%Y-%m-%d')
    d_next = (d0 + timedelta(days=1)).strftime('%Y-%m-%d')
    # dp1（按披露时间，硬过滤）看前一天的披露 + 当天的披露；dp2（按事件发生日）看 ±1 天，
    # 补上「事件日==D 但披露时间落在窗口外」的老单。dp3 不用（语义不稳 + merger 端点 500）。
    windows_dp1 = [(d_prev, target), (target, d_next)]
    windows_dp2 = [(d_prev, d_next)]
    endpoints = [
        # (kind, path, date_patterns, orders) —— 快讯端点只接受 order=1
        ('investevent', 'investevent/get_investevent_list_v2', (1, 2), (1, 2)),
        ('acquisition', 'merger/get_acquisition_list_v2', (1, 2), (1, 2)),
        ('merger', 'merger/get_merger_list_v2', (1, 2), (1, 2)),
        ('news', 'news/get_spider_news_list_v2', (1,), (1,)),
    ]
    all_rows, errors, warnings = [], [], []
    try:
      for kind, path, patterns, orders in endpoints:
        got = []
        for pattern in patterns:
            wins = windows_dp1 if pattern == 1 else windows_dp2
            for w_from, w_to in wins:
                rows, err, warns = fetch_window(token, path, pattern, w_from, w_to, orders)
                warnings.extend(warns)
                if err:
                    errors.append(err)
                    break
                got.extend(rows)
            if errors:
                break
        seen = set()
        n_raw = len(got)
        for row in got:
            norm = normalize_itjuzi(kind, row, target)
            if not norm:
                continue
            key = norm['content_hash']
            if key in seen:
                continue
            seen.add(key)
            all_rows.append(norm)
        print(f'  {kind:11s} 原始 {n_raw:4d} 条 → 事件日=={target} 且去重后 {len(seen):3d} 条')
    except Exception as e:
        record_fetch_status(args.date, 'IT桔子', 'failed', f'抓取异常：{e}')
        print(f'✗ 抓取异常：{e}')
        raise
    try:
        added, existed = insert_candidates(all_rows)
    except Exception as e:
        # 写入 raw_candidates 失败（不是唯一键冲突）→ 同样是 failed，不能停在 running
        record_fetch_status(args.date, 'IT桔子', 'failed', f'写入候选失败：{e}')
        print(f'✗ 写入候选失败：{e}')
        raise
    print(f'\n✓ raw_candidates 新增 {added}，已存在 {existed}（DB: {DB_PATH}）')
    if warnings:
        print('⚠️ 补充切片告警（端点本身成功，只少了一个 order 切片）：')
        for w in sorted(set(warnings)):
            print('   ', w)
    failed = sorted(set(errors))
    if failed:
        print('✗ 抓取不完整（端点异常）：')
        for e in failed:
            print('   ', e)
        _record_fetch_errors(failed)
        if not args.allow_partial:
            # 记 failed —— build/post 会因此拒绝发布（fail-closed 不只靠操作者停手）
            record_fetch_status(args.date, 'IT桔子', 'failed', '; '.join(failed))
            print('   → 默认按**失败**处理（不当作完整抓取）；要接受部分结果请显式加 --allow-partial')
            return 5
        record_fetch_status(args.date, 'IT桔子', 'partial_allowed', '; '.join(failed))
        print('   → 已用 --allow-partial：接受部分结果（失败端点已记入 meta.fetch_errors 与 fetch_status）')
    else:
        _record_fetch_errors([])
        record_fetch_status(args.date, 'IT桔子', 'complete', f'{len(all_rows)} 条候选')
    return 0


def _record_fetch_errors(errors):
    """把本次抓取失败的端点记进 meta 表，stats / 运行报告可查。"""
    try:
        conn = get_conn()
        # 用独立表：生产库的 meta 表列名是 key/value，与这里假设的 k/v 不同
        conn.execute('CREATE TABLE IF NOT EXISTS fetch_state (k TEXT PRIMARY KEY, v TEXT)')
        conn.execute('INSERT OR REPLACE INTO fetch_state (k, v) VALUES (?, ?)',
                     ('fetch_errors', json.dumps(errors, ensure_ascii=False)))
        conn.commit()
        conn.close()
    except sqlite3.Error:
        pass


# ── 抓取完整性状态（日期 + 来源）──────────────────────────────────────────
# build/post 必须读它：抓取失败却照样发页，等于「fail-closed 只靠操作者停手」。
FETCH_STATUS_TABLE = '''CREATE TABLE IF NOT EXISTS fetch_status (
    date TEXT NOT NULL,
    source TEXT NOT NULL,
    status TEXT NOT NULL,          -- complete | partial_allowed | archived | failed
    detail TEXT,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (date, source)
)'''

# 允许发布的状态（其余一律拒绝发布）
FETCH_STATUS_OK = ('complete', 'partial_allowed', 'archived')
# 抓取来源（每个发布日都必须有这两类的记录）
FETCH_SOURCES = ('IT桔子', 'AIHOT')


def record_fetch_status(date_str, source, status, detail=''):
    """记录某日某来源的抓取完整性状态。

    状态机（2026-12-05 @Detong 对抗测试两次指出）：
      · 命令**开始时**必须先写 `running`（闸门不放行 running），
        否则上一次留下的 `complete` 会掩盖本次失败 —— 这就是「旧 complete 掩盖新失败」的绕过。
      · 整条命令成功后，才覆盖成 complete / partial_allowed / archived。
      · 任何解析、插入、网络、文件异常 → `failed`，且**不得保留旧的成功状态**。
    """
    conn = get_conn()
    conn.execute(FETCH_STATUS_TABLE)
    conn.execute('''INSERT OR REPLACE INTO fetch_status (date, source, status, detail, updated_at)
                    VALUES (?,?,?,?,?)''',
                 (date_str, source, status, detail, now_iso()))
    conn.commit()
    conn.close()


def fetch_status_start(date_str, source):
    """命令开始：先把状态置为 running（旧的成功状态立刻失效）。"""
    record_fetch_status(date_str, source, 'running', '进行中（未完成）')


def read_fetch_status(date_str):
    """读某日各来源的抓取状态 → {source: (status, detail)}。表不存在 = 空。"""
    try:
        conn = get_conn()
        rows = conn.execute('SELECT source, status, detail FROM fetch_status WHERE date = ?',
                            (date_str,)).fetchall()
        conn.close()
    except sqlite3.Error:
        return {}
    return {r[0]: (r[1], r[2] or '') for r in rows}


def cmd_import_aihot(args):
    """把 AIHOT 候选（fetch_aihot.py --json 的数组）写进 raw_candidates。

    publishedAt 是 UTC → 事件日期按北京时间 (UTC+8) 计算，避免北京时间 00:00–07:59
    的条目被归到前一天。
    """
    fetch_status_start(args.date, 'AIHOT')
    try:
        return _cmd_import_aihot(args)
    except ValueError as e:
        # schema 不合规（错误对象 / 缺 publishedAt …）→ 整批拒绝，0 条新增
        record_fetch_status(args.date, 'AIHOT', 'failed', f'输入不合规：{e}')
        print(f'✗ import-aihot 输入不合规（0 条新增）：{e}')
        return 2
    except Exception as e:
        record_fetch_status(args.date, 'AIHOT', 'failed', f'import 异常：{e}')
        print(f'✗ import-aihot 失败：{e}')
        return 5


def _cmd_import_aihot(args):
    payload = json.loads(Path(args.file).read_text())
    # 严格 schema：顶层只能是数组，或**显式含 items 数组**的对象。
    # （`{"error": "rate limited"}` 这种错误对象必须报错，不能当成「今天 0 条」）
    if isinstance(payload, dict):
        if 'items' not in payload:
            raise ValueError('顶层对象必须含 items 数组（收到的是：%s）'
                             % ', '.join(list(payload)[:5]))
        data = payload['items']
    elif isinstance(payload, list):
        data = payload
    else:
        raise ValueError('顶层必须是数组，或含 items 数组的对象')
    if not isinstance(data, list):
        raise ValueError('items 必须是数组')
    rows = []
    bad = []
    for it in data:
        if not isinstance(it, dict):
            bad.append(('条目不是对象', str(it)[:30]))
            continue
        title = (it.get('title') or '').strip()
        if not title:
            bad.append(('缺 title', str(it)[:30]))
            continue
        pub = (it.get('publishedAt') or '').strip()
        # **不得用运行日期顶替**：publishedAt 缺/不可解析 = 这条没有真实事件日期，整批拒
        event_date = utc_to_bj_date(pub)
        if not pub or not event_date:
            bad.append(('缺/不可解析 publishedAt', title[:30]))
            continue
        url = it.get('url') or ''
        rows.append({
            'source': 'AIHOT',
            'source_id': str(it.get('id') or ''),
            'url': url if url.startswith('http') else None,
            'event_date': event_date,
            'published_at': pub,
            'title': title,
            'summary': (it.get('summary') or '').strip(),
            'category': it.get('category') or '',
            'score': it.get('score'),
            'round_name': '',
            'amount': '',
            'parties': '',
            'content_hash': content_hash('AIHOT', title, '', '', []),
            'event_hash': event_hash('', '', '', [], url, False),
            'subject': (it.get('category') or '').strip(),
            'raw_json': json.dumps(it, ensure_ascii=False),
        })
    if bad:
        raise ValueError(f'{len(bad)} 条不合格（整批拒绝，0 条新增）：{bad[:5]}')
    added, existed = insert_candidates(rows)
    print(f'✓ AIHOT 候选新增 {added}，已存在 {existed}（事件日期按北京时间 UTC+8 计算）')
    # 抓取成功（哪怕 0 条候选）→ 该日 AIHOT 来源是完整的
    record_fetch_status(args.date, 'AIHOT', 'complete', f'{len(rows)} 条候选（新增 {added}）')
    return 0


# ---------------------------------------------------------------- screen（硬筛 + 去重预检）
# SKILL.md §4 的硬筛口径：IT桔子按「金额门槛 / 知名机构 / 明星公司 / AI·硬科技相关性」，
# 通常一天只剩 3–5 条值得人读；其余是噪音，不要为了凑数收录。
# 快讯（news）另设更严的门槛：必须是「交易/资本动作」类，且主体是知名公司或 AI·硬科技公司。

KNOWN_PARTIES = {
    # 国际 VC / 基金
    'a16z', 'Andreessen Horowitz', '红杉', 'Sequoia', 'Khosla', 'Founders Fund', 'General Catalyst',
    'Lightspeed', 'Bessemer', 'Thrive', 'Accel', 'Coatue', 'IVP', 'Battery', 'Greylock',
    'Altimeter', 'Sands Capital', 'D. E. Shaw', 'Conviction', 'General Atlantic', '泛大西洋',
    'Sound Ventures', 'Sapphire', 'Insight', 'GV', 'Google Ventures', 'Google', '谷歌', '英伟达', 'NVIDIA',
    'Amazon', '微软', 'Microsoft', 'Meta', 'Facebook', 'Apple', '苹果', 'OpenAI', 'Anthropic',
    'Advent', 'TPG', 'Warburg', 'Mayfield', 'Bowery', 'Susa', 'IA Ventures',
    'IDG', 'SoftBank', '软银', '淡马锡', 'GIC', 'Temasek', '红杉中国', 'Accel中国', 'Warburg Pincus',
    'Dragoneer', 'Fidelity', 'Fidelity Investments', 'Baillie Gifford', 'BaillieGifford',
    # 中国一线机构
    '高瓴', '高瓴创投', '红杉中国', 'IDG中国', '深创投', '中芯聚源', '张江科投', '浦科投资',
    '元生资本', '源码资本', '启明创投', '鼎晖', '中信资本', '君联资本', 'GGV', '经纬创投',
    '招商局资本', '国投创益', '国家集成电路产业投资基金', '大基金', '哈勃投资', '华为',
    '阿里巴巴', '阿里', '蚂蚁', '腾讯', '美团', '字节跳动', '字节', '京东', '小米', '网易', '百度',
    '快手', '拼多多', '滴滴', '滴滴出行', '蔚来', '小鹏', '理想汽车', '宁德时代', '比亚迪',
    '顺为', '顺为资本', '联想之星', '同创伟业', '中国互联网投资基金', '国新', '国投科创',
    '赛富', '毅达', '光谷产投', '光谷产业投资', '远致投资', '东方国资', '元禾', '元禾控股',
    # 产业资本 / 上市公司战投
    'Intel', '英特尔', 'Qualcomm', '高通', 'MediaTek', '联发科', 'Samsung', '三星', 'TSMC', '台积电',
    'SK hynix', 'SK海力士', 'Micron', '美光', 'Broadcom', '博通', 'AMD', 'ASML', 'ARM',
    'CoreWeave', 'Oracle', '甲骨文', 'Salesforce', 'Adobe', 'SAP', 'Cisco', 'Dell', '联想',
    '中信证券', '中金', '华泰', '招商证券', '广发', '国泰海通', '兴业', 'CICC',
    # 外资主权 / 养老金
    'ADIA', '阿布扎比投资局', 'ADQ', 'QIA', 'PIF', '沙特', '穆巴拉克', 'Mubadala', 'G42', 'MGX',
    'CPP', 'Norges', '主权基金', '养老金',
}

# AI / 硬科技题材关键词（行业名、公司名、标题里出现即算相关）
RELEVANCE_KEYWORDS = [
    '人工智能', 'AI', '大模型', '模型', '智能体', '算力', '芯片', '半导体', '集成电路', '晶圆',
    '先进封装', '光刻', '装备', '机器人', '具身', '自动驾驶', '智驾', '无人机', '量子', '核聚变',
    '航天', '卫星', '火箭', '储能', '电池', '光伏', '氢能', '碳中和', '新材料', '传感器',
    '生物科技', '合成生物', '创新药', '医疗器械', '生命科学', '脑机', '云计算', '数据库', '软件',
    '操作系统', '基础软件', '工业软件', '光通信', '光模块', '数据中心', '液冷', '数控',
]

# 交易/资本动作关键词
DEAL_KEYWORDS = [
    '融资', '轮', '上市', 'IPO', '递表', '挂牌', '收购', '并购', '投资', '增资',
    '估值', '募资', '定增', '配售', '控股', '合资', '分拆',
]

# 产品 / 模型发布类（页面的 ai 板块要覆盖「产品、模型/技术」，不能只收交易）
PRODUCT_KEYWORDS = [
    '发布', '推出', '上线', '开源', '首发', '亮相', '开售', '迭代', '升级', '正式',
    '模型', '版本', '内测', '公测',
]

# 政策 / 监管类
POLICY_KEYWORDS = [
    '政策', '监管', '反垄断', '处罚', '法案', '标准', '管制', '关税', '审查', '禁令',
    '备案', '登记', '出口', '反内卷',
]

# 供应链 / 产能 / 合作类（AI 产业链的重要信号）
SUPPLY_KEYWORDS = [
    '供应链', '产能', '订单', '供货', '采购', '合作', '签署', '协议', '中标', '授权',
    '量产', '交付', '建厂', '工厂',
]

# 聚合日报/盘点类标题 —— 一条里塞多件事，不能当一条新闻收录
AGGREGATE_MARKERS = ['早知道', '一图', '盘点', '汇总', '合集', '早报', '晚报', '午间']

# 股价/盘面评论 —— 不是一级市场动态
MARKET_COMMENTARY_MARKERS = [
    '股价', '跌至', '大涨', '暴跌', '目标价', '投资评级', '盘中', '收盘', '开盘',
    '涨停', '跌停', '市值蒸发',
]


def _amount_wan(raw):
    """把金额字符串折成「万」为单位的数字（拿不到就 None）。"""
    s = (raw or '').strip()
    if not s:
        return None
    if s.isdigit():
        return float(s)
    return None


def _approx_big(amount_text):
    """模糊大额词 → True。**只认「亿」级**（数千万/千万级不到 1 亿门槛，不算达标）。"""
    return any(tok in (amount_text or '') for tok in
               ('数亿', '数十亿', '亿元', '十亿', '百亿', '亿级'))


def _party_hit(party_text):
    low = (party_text or '').lower()
    for name in KNOWN_PARTIES:
        if name.lower() in low:
            return name
    return None


def _relevance_hit(*texts):
    blob = ' '.join(t for t in texts if t)
    for kw in RELEVANCE_KEYWORDS:
        if kw.lower() in blob.lower():
            return kw
    return None


def _deal_hit(text):
    for kw in DEAL_KEYWORDS:
        if kw in (text or ''):
            return kw
    return None


def screen_candidate(row):
    """给一条 raw candidate 打硬筛分。返回 dict（pass/flags/reasons/suggested_score）。"""
    raw = {}
    try:
        raw = json.loads(row['raw_json'] or '{}')
    except (TypeError, ValueError):
        raw = {}
    title = row['title'] or ''
    amount = row['amount'] or ''
    parties = row['parties'] or ''
    category = row['category'] or ''
    source = row.get('source') or ''
    # 三类候选三套口径：
    #   deal  —— IT桔子结构化事件（投资/收购/合并）：金额门槛 + 知名机构 + 题材
    #   news  —— IT桔子快讯：必须是交易/产品/政策/供应链类，且主体知名或题材相关
    #   aihot —— AIHOT 接口本身就是**编辑精选过的** AI 新闻流，只需剔除聚合标题与盘面评论
    kind = 'aihot' if source == 'AIHOT' else ('news' if category == '快讯' else 'deal')
    reasons, flags = [], []

    amount_wan = _amount_wan(raw.get('detail_amount'))
    currency = (raw.get('currency_name') or '').strip()
    approx = (raw.get('approximate_amount_name') or '').strip()
    amount_ok = False
    if kind == 'deal':
        # SKILL：投资事件 ≥1 亿元人民币；收购/合并 ≥5 亿元或一方知名；美元按 5000 万门槛
        if amount_wan is not None:
            if currency in ('美元', 'USD'):
                amount_ok = amount_wan >= 5000
            elif currency in ('人民币', 'CNY', '元'):
                amount_ok = amount_wan >= 10000
            else:
                amount_ok = amount_wan >= 5000
        if _approx_big(approx) or _approx_big(amount):
            amount_ok = True
    party = _party_hit(parties)
    rel = _relevance_hit(category, title, parties, (raw.get('com_slogan') or ''))
    deal_kw = _deal_hit(title)

    # 「明星公司」判据：题材相关 **且** 轮次已经到机构轮（或金额不小）——
    # 否则任何一家 AI 种子公司都能过筛，一天会剩下 50 条噪音。
    round_name = (raw.get('round_name') or '').strip()
    notable = round_name in ('A轮', 'A+轮', 'B轮', 'B+轮', 'C轮', 'C+轮', 'D轮', 'D+轮', 'E轮',
                             'Pre-IPO', 'IPO上市', '新三板', '战略投资') or \
        (amount_wan is not None and amount_wan >= 1000)
    if kind == 'deal':
        if amount_ok:
            flags.append('金额达门槛')
        if party:
            flags.append(f'知名机构（{party}）')
        if rel:
            flags.append(f'AI/硬科技相关（{rel}）' + ('（机构轮）' if notable else '（早期轮）'))
        passed = amount_ok or bool(party) or (bool(rel) and notable)
        if not passed:
            reasons.append('金额不足门槛、无知名机构、题材相关但只是早期轮')
    else:
        passed = False
        # 聚合日报（一条里塞多件事）直接排除
        # 聚合日报：一句话里塞多件事。判据 = 有 '｜'/'丨'，或**两个以上**「；」
        # （正常单条新闻最多一个分号；三个分号就是三件事的合集）
        if (any(m in title for m in AGGREGATE_MARKERS) or '｜' in title or '丨' in title
                or title.count('；') >= 2):
            reasons.append('聚合日报/盘点标题（一条多件事，不能当一条新闻）')
        elif any(m in title for m in MARKET_COMMENTARY_MARKERS):
            reasons.append('股价/盘面评论（不是一级市场动态）')
        elif not (party or rel):
            reasons.append('主体既非知名公司也非 AI/硬科技公司')
        else:
            kinds = []
            if deal_kw:
                kinds.append(f'交易/资本动作（{deal_kw}）')
            prod = next((k for k in PRODUCT_KEYWORDS if k in title), None)
            if prod:
                kinds.append(f'产品/模型（{prod}）')
            pol = next((k for k in POLICY_KEYWORDS if k in title), None)
            if pol:
                kinds.append(f'政策/监管（{pol}）')
            sup = next((k for k in SUPPLY_KEYWORDS if k in title), None)
            if sup:
                kinds.append(f'供应链/合作（{sup}）')
            if not kinds:
                reasons.append('既非交易/资本动作，也非产品、模型、政策或供应链事件')
            if party:
                flags.append(f'知名主体（{party}）')
            if rel:
                flags.append(f'AI/硬科技相关（{rel}）')
            flags.extend(kinds)
            passed = bool(kinds)

    if kind == 'aihot':
        # AIHOT 已经是编辑精选流，硬筛只负责剔除「聚合日报」与「盘面评论」两类垃圾
        # 聚合日报：一句话里塞多件事。判据 = 有 '｜'/'丨'，或**两个以上**「；」
        # （正常单条新闻最多一个分号；三个分号就是三件事的合集）
        if (any(m in title for m in AGGREGATE_MARKERS) or '｜' in title or '丨' in title
                or title.count('；') >= 2):
            passed = False
            reasons.append('聚合日报/盘点标题（一条多件事，不能当一条新闻）')
        elif any(m in title for m in MARKET_COMMENTARY_MARKERS):
            passed = False
            reasons.append('股价/盘面评论（不是一级市场动态）')
        else:
            passed = True
            flags.append(f'AIHOT 已编辑精选（{category or "未分类"}）')
            if party:
                flags.append(f'知名主体（{party}）')
            if rel:
                flags.append(f'AI/硬科技相关（{rel}）')
        base_by_cat = {'产品': 80, '模型': 82, '论文': 76, '观点': 72, '教程': 72,
                       '行业': 78, '政策': 78, '投融资': 80, '研究': 78}
        score = base_by_cat.get(category, 76)
        blob = f'{title} {row.get("summary") or ""}'
        if re.search(r'[0-9]', blob):
            score += 4
        if party:
            score += 3
        if rel:
            score += 2
        score = max(60, min(92, score))
        return {'pass': passed, 'flags': flags, 'reasons': reasons, 'suggested_score': score,
                'kind': kind, 'amount_text': '', 'party': party, 'relevance': rel}

    # 建议分（rubric：90+ 改变格局 / 80-89 十亿美元级 / 70-79 数亿美元 / 60-69 补充）
    score = 68
    if amount_wan is not None and currency in ('美元', 'USD'):
        if amount_wan >= 100000:
            score = 88
        elif amount_wan >= 30000:
            score = 84
        elif amount_wan >= 10000:
            score = 80
        elif amount_wan >= 5000:
            score = 76
    elif amount_wan is not None and currency in ('人民币', 'CNY', '元'):
        if amount_wan >= 100000:
            score = 86
        elif amount_wan >= 30000:
            score = 82
        elif amount_wan >= 10000:
            score = 78
    if _approx_big(approx):
        score = max(score, 76)
    if party:
        score += 3
    if rel:
        score += 2
    if (raw.get('round_name') or '').strip() in ('Pre-IPO', 'IPO上市', '新三板'):
        score += 1
    score = max(60, min(92, score))
    return {'pass': passed, 'flags': flags, 'reasons': reasons, 'suggested_score': score,
            'kind': kind, 'amount_text': (amount or approx or ''), 'party': party, 'relevance': rel}


def cmd_screen(args):
    """硬筛 + 去重预检：把当天的 raw 候选筛成「值得人读」的一小撮，并标出跨日重复。"""
    conn = get_conn()
    c = conn.cursor()
    rows = c.execute('''SELECT id, source, source_id, url, event_date, title, summary, category,
                               amount, parties, content_hash, event_hash, raw_json
                        FROM raw_candidates WHERE event_date = ? ORDER BY source, id''',
                     (args.date,)).fetchall()
    cols = ['id', 'source', 'source_id', 'url', 'event_date', 'title', 'summary', 'category',
            'amount', 'parties', 'content_hash', 'event_hash', 'raw_json']
    d = datetime.strptime(args.date, '%Y-%m-%d')
    lo = (d - timedelta(days=7)).strftime('%Y-%m-%d')
    hi = (d + timedelta(days=7)).strftime('%Y-%m-%d')
    survivors, blocked, stats = [], [], {'raw': len(rows), 'no_url': 0, 'dup': 0, 'field_fail': 0}
    by_source = {}
    for r in rows:
        row = dict(zip(cols, r))
        by_source[row['source']] = by_source.get(row['source'], 0) + 1
        if not (row['url'] or '').strip():
            stats['no_url'] += 1
        if not (row['title'] or '').strip() or not (row['event_date'] or '').strip():
            stats['field_fail'] += 1
        sc = screen_candidate(row)
        dup_hit = None
        if row['url']:
            d1 = c.execute('SELECT date FROM items WHERE date BETWEEN ? AND ? AND date != ? AND url = ? LIMIT 1',
                           (lo, hi, args.date, row['url'])).fetchone()
            dup_hit = d1[0] if d1 else None
        if not dup_hit and row['title']:
            d2 = c.execute('''SELECT date FROM items WHERE date BETWEEN ? AND ? AND date != ? AND title = ? LIMIT 1''',
                           (lo, hi, args.date, row['title'])).fetchone()
            dup_hit = d2[0] if d2 else None
        if dup_hit:
            stats['dup'] += 1
        no_url = not (row['url'] or '').strip()
        if sc['pass'] and not dup_hit and not no_url:
            survivors.append((row, sc))
        else:
            if no_url and sc['pass'] and not dup_hit:
                sc['reasons'] = ['无原文 URL（正式条目必须有具体原文链接，不能用首页兜底）']
            blocked.append((row, sc, dup_hit))
    # ── 同一天内的**跨来源重复**：同一笔交易既是结构化条目、又被快讯报道了一遍 ──
    # 结构化条目的字段更全（含轮次/投资方/估值），有 URL 时优先用结构化那条；
    # 结构化那条没 URL（不能收录）时，保留快讯那条作为可发布版本。
    structured_subject = {}
    for r in rows:
        row = dict(zip(cols, r))
        if row['category'] == '快讯':
            continue
        try:
            raw = json.loads(row['raw_json'] or '{}')
        except (TypeError, ValueError):
            raw = {}
        subj = (raw.get('com_name') or '').strip()
        if subj:
            structured_subject[subj] = row
    kept, dropped_dup = [], []
    for row, sc in survivors:
        dup_of = None
        if row['category'] == '快讯':
            for name in (row['parties'] or '').split('、'):
                name = name.strip()
                if len(name) < 3:
                    continue
                cand = structured_subject.get(name)
                if cand and (cand['url'] or '').strip():
                    dup_of = cand['id']
                    break
        if dup_of:
            dropped_dup.append((row, sc, dup_of))
        else:
            kept.append((row, sc))
    survivors = kept
    stats['same_day_dup'] = len(dropped_dup)
    stats['survivors'] = len(survivors)
    stats['blocked'] = len(blocked) + len(dropped_dup)
    print(f'=== screen {args.date} ===')
    print('raw 候选 %d 条（来源：%s）' % (
        stats['raw'], '、'.join(f'{k} {v}' for k, v in sorted(by_source.items()))))
    print('硬筛通过 %d 条 · 拦下 %d 条（其中无 URL %d、跨日重复 %d、同日跨来源重复 %d、字段缺失 %d）' % (
        stats['survivors'], stats['blocked'], stats['no_url'], stats['dup'],
        stats['same_day_dup'], stats['field_fail']))
    print('\n--- 通过硬筛（建议分仅供参考，最终分由编辑定） ---')
    for row, sc in sorted(survivors, key=lambda x: -x[1]['suggested_score']):
        print(f"  [{sc['suggested_score']}] #{row['id']} [{row['source']}] {row['title'][:66]}")
        print(f"        {row['amount'] or '—'} | {(row['parties'] or '—')[:50]} | {'、'.join(sc['flags'])}")
        if row['url']:
            print(f"        {row['url'][:100]}")
    if dropped_dup:
        print('\n--- 同日跨来源重复（结构化条目更全，已优先保留） ---')
        for row, sc, dup in dropped_dup:
            print(f'  ✗ #{row["id"]} {row["title"][:52]} —— 与 #{dup} 同一笔交易')
    if args.verbose:
        print('\n--- 被拦下（前 40 条） ---')
        for row, sc, dup in blocked[:40]:
            why = ('跨日重复（' + dup + ' 已发）') if dup else '；'.join(sc['reasons'])
            print(f"  ✗ #{row['id']} [{row['source']}] {row['title'][:56]} —— {why}")
    if args.json:
        Path(args.json).write_text(json.dumps({
            'date': args.date, 'stats': stats,
            'survivors': [{'id': r['id'], 'source': r['source'], 'title': r['title'], 'url': r['url'],
                           'amount': r['amount'], 'parties': r['parties'], 'category': r['category'],
                           'raw_json': r['raw_json'], 'suggested_score': s['suggested_score'],
                           'flags': s['flags']} for r, s in survivors],
        }, ensure_ascii=False, indent=1))
        print(f'\n→ {args.json}')
    conn.close()
    return 0


# ---------------------------------------------------------------- seed-raw（历史候选回填）
# 场景：AIHOT 的接口**无法回溯**（只有 24h / 7d 窗口），某一天的历史条目抓不回来；
#       IT桔子 也不能保证每一天都还能按事件日查到（周日的披露量常常是 0）。
# 这时唯一诚实的来源是 **repo 里的历史归档页**（当天真的发过的条目，带原文链接与当时的摘要）。
# 本命令把这些条目登记成 raw_candidates（status='candidate'），
# 让它们走和正常候选**完全相同**的 screen → accept → build 链路 —— 不绕过闸门，也不编造。
#
# 用法：
#   python3 scripts/pipeline.py seed-raw --date 2026-07-24 --file hist.json
#   hist.json: {"date": "...", "items": [{"source","source_id","title","url","summary","category","score"}]}

def cmd_seed_raw(args):
    fetch_status_start(args.date, 'AIHOT')
    try:
        return _cmd_seed_raw(args)
    except ValueError as e:
        record_fetch_status(args.date, 'AIHOT', 'failed', f'输入不合规：{e}')
        print(f'✗ seed-raw 输入不合规（0 条新增）：{e}')
        return 2
    except Exception as e:
        record_fetch_status(args.date, 'AIHOT', 'failed', f'seed-raw 异常：{e}')
        print(f'✗ seed-raw 失败：{e}')
        return 5


def _cmd_seed_raw(args):
    payload = json.loads(Path(args.file).read_text())
    if not isinstance(payload, dict) or 'items' not in payload:
        raise ValueError('种子文件需要 {"date": "...", "items": [...]}（items 可以是空数组，'
                         '表示「该日该来源确实没有候选」）')
    items = payload.get('items')
    if not isinstance(items, list):
        raise ValueError('种子文件里的 items 不是数组')
    # **payload.date 必须逐字等于 --date** —— 否则会把别的日期的条目改记成这一天。
    # 用真实日期解析校验（正则会放过 2026-99-99 这种不存在的日期）
    payload_date = (payload.get('date') or '').strip()
    try:
        datetime.strptime(payload_date, '%Y-%m-%d')
    except ValueError:
        raise ValueError(f'种子文件的 date 不是合法日期：date={payload_date!r}')
    if payload_date != args.date:
        raise ValueError(f'种子文件的 date（{payload_date}）与 --date（{args.date}）不一致 —— '
                         f'不允许把别的日期的条目记到这一天')
    rows = []
    bad = []
    for it in items:
        # **非空文件里的坏条目不能等价成「显式空声明」** —— 整批拒，否则
        # 「一个坏种子 + rc=0 + archived」就成了另一条 fail-open 通道
        if not isinstance(it, dict):
            bad.append(('条目不是对象', str(it)[:40]))
            continue
        title = (it.get('title') or '').strip()
        url = (it.get('url') or '').strip()
        if not title:
            bad.append(('缺 title', str(it)[:40]))
            continue
        if not url.startswith(('http://', 'https://')):
            bad.append(('url 不是 http(s)', f'{title[:28]} → {url[:30]}'))
            continue
        if not (it.get('source') or '').strip():
            bad.append(('缺 source', title[:30]))
            continue
        src = (it.get('source') or 'AIHOT').strip()
        source_id = str(it.get('source_id') or '').strip()
        d = args.date
        rows.append({
            'source': src,
            'source_id': source_id,
            'url': url,
            'event_date': d,
            'published_at': it.get('published_at') or '',
            'title': title,
            'summary': (it.get('summary') or '').strip(),
            'category': (it.get('category') or '').strip(),
            'score': it.get('score'),
            'round_name': '',
            'amount': '',
            'parties': '',
            'content_hash': content_hash(src, title, '', '', []),
            'event_hash': event_hash('', '', '', [], url, False),
            'subject': (it.get('subject') or '').strip(),
            'raw_json': json.dumps(it, ensure_ascii=False),
        })
    if bad:
        raise ValueError(f'{len(bad)} 条种子条目不合格（整批拒绝，0 条新增）：{bad[:5]}')
    added, existed = insert_candidates(rows)
    print(f'✓ 历史种子候选：新增 {added}，已存在 {existed}（{args.date}）')
    print('   提醒：这些条目只登记为候选，仍要过 screen 硬筛 + accept 闸门才能发布。')
    # 该日的 AIHOT 来源**无法从 API 回溯**，候选来自 repo 归档页 → 状态 archived（允许发布，但如实标出）
    note = (payload.get('note') or '').strip()
    detail = f'seed-raw 回填 {len(rows)} 条（API 无法回溯历史）'
    if note:
        detail += f'；{note}'
    record_fetch_status(args.date, 'AIHOT', 'archived', detail)
    return 0


# ---------------------------------------------------------------- list
def cmd_list(args):
    conn = get_conn()
    c = conn.cursor()
    rows = c.execute('''
        SELECT id, source, source_id, category, round_name, amount, url, title, status, note
        FROM raw_candidates WHERE event_date = ? ORDER BY source, id
    ''', (args.date,)).fetchall()
    conn.close()
    if not rows:
        print(f'(no raw candidates for {args.date} — 先跑 fetch)')
        return 0
    print(f'raw_candidates for {args.date}: {len(rows)}')
    for (rid, source, source_id, category, round_name, amount, url, title, status, note) in rows:
        flag = '' if url else '  ⚠️ 无原文 URL（不能收录）'
        print(f'\n  #{rid} [{source}] {category} {round_name} {amount}{flag}  status={status}')
        print(f'      {title[:90]}')
        if url:
            print(f'      {url[:110]}')
        if note:
            print(f'      note: {note}')
    return 0


# ---------------------------------------------------------------- accept
RAW_COLS = ('id, source, source_id, url, event_date, title, content_hash, event_hash, subject, status')
RAW_KEYS = ['id', 'source', 'source_id', 'url', 'event_date', 'title', 'content_hash',
            'event_hash', 'subject', 'status']


def _raw_select(conn, where, params):
    """读候选行；DB 还没迁移（缺 event_hash/subject 列）时降级查询。"""
    try:
        return conn.execute(f'SELECT {RAW_COLS} FROM raw_candidates WHERE {where}', params).fetchone()
    except sqlite3.OperationalError:
        return conn.execute(
            'SELECT id, source, source_id, url, event_date, title, content_hash, NULL, NULL, status '
            f'FROM raw_candidates WHERE {where}', params).fetchone()


def resolve_raw(conn, it, target_date, allow_selected=False):
    """按稳定键解析 raw candidate。返回 (row_dict, error_msg)。

    稳定键优先级：raw_content_hash → raw_source+raw_source_id → raw_url → raw_id。
    raw_id 只是自增号，跨 DB 重建不保证一致，因此只作最后手段，且必须逐项校验。
    """
    row = None
    if it.get('raw_content_hash'):
        cur = _raw_select(conn, 'content_hash = ? AND source = ?',
                          (it['raw_content_hash'], it.get('raw_source') or 'IT桔子'))
        if cur is None:
            return None, 'raw candidate 不存在（content_hash 对不上）'
        row = cur
    elif it.get('raw_source') and it.get('raw_source_id'):
        cur = _raw_select(conn, 'source = ? AND source_id = ?',
                          (it['raw_source'], str(it['raw_source_id'])))
        if cur is None:
            hint = ''
            if it['raw_source'] == 'AIHOT':
                hint = ('（AIHOT 的接口只有 24h/7d 窗口、**无法回溯历史** —— '
                        '历史日期的 AIHOT 条目要先用 `pipeline.py seed-raw --date <D> --file samples/seed/<D>.json` '
                        '登记成候选，见 SKILL.md §2.6）')
            return None, f'raw candidate 不存在（source + source_id 对不上）{hint}'
        row = cur
    elif it.get('raw_url'):
        cur = _raw_select(conn, 'url = ?', (it['raw_url'],))
        if cur is None:
            return None, 'raw candidate 不存在（url 对不上）'
        row = cur
    elif it.get('raw_id'):
        cur = _raw_select(conn, 'id = ?', (it['raw_id'],))
        if cur is None:
            return None, 'raw candidate 不存在（id 对不上）'
        row = cur
    elif it.get('url'):
        # 兜底：用条目的 url 去找候选 —— 找不到就说明这条不是抓回来的候选
        cur = _raw_select(conn, 'url = ?', (it['url'],))
        if cur is None:
            return None, 'raw candidate 不存在（url 对不上）'
        row = cur
    else:
        return None, '缺少 raw 引用（raw_url / raw_source+raw_source_id / raw_content_hash / raw_id / url）'

    d = dict(zip(RAW_KEYS, row))
    if d['event_date'] != target_date:
        return None, f"raw candidate 日期不符（{d['event_date']} != {target_date}）"
    if d['status'] != 'candidate' and not (allow_selected and d['status'] == 'selected'):
        return None, f"raw candidate 状态不是 candidate（{d['status']}）"
    if it.get('raw_content_hash') and it['raw_content_hash'] != d['content_hash']:
        return None, 'content_hash 与 raw candidate 不一致'
    if it.get('raw_source') and it.get('raw_source_id'):
        if it['raw_source'] != d['source'] or str(it['raw_source_id']) != str(d['source_id']):
            return None, 'source/source_id 与 raw candidate 不一致'
    if it.get('raw_url') and it['raw_url'] != d['url']:
        return None, 'url 与 raw candidate 不一致'
    return d, None


def dedupe_reason(conn, target_date, title, url, raw_hash, exclude_dates=(),
                  event_hash=None, subject=None):
    """7 日**对称**窗口去重：target-7d ~ target+7d，跨 title / url / content_hash / event_hash / 主体。

    - event_hash 是**跨来源**的事件指纹（主体+金额+轮次+参与方，或 canonical URL），
      换来源、换标题也认得出是同一件事
    - subject（主体名）用于补强：同一家公司同周内不该发两次
    历史回填时窗口必须对称 —— 只查过去会漏掉「同一事件在目标日之后又发过」。
    """
    d = datetime.strptime(target_date, '%Y-%m-%d')
    lo = (d - timedelta(days=7)).strftime('%Y-%m-%d')
    hi = (d + timedelta(days=7)).strftime('%Y-%m-%d')
    excl_i = excl_p = ''
    params = []
    if exclude_dates:
        lo_s, hi_s = min(exclude_dates), max(exclude_dates)
        excl_i = ' AND NOT (i.date BETWEEN ? AND ?)'
        excl_p = ' AND NOT (date BETWEEN ? AND ?)'
        params = [lo_s, hi_s]
    rows = conn.execute(
        f'SELECT date, title FROM items WHERE date BETWEEN ? AND ?{excl_p} AND (title = ? OR url = ?)',
        [lo, hi] + params + [title, url]).fetchall()
    if rows:
        return f'跨日重复（{rows[0][0]} 已发过）'
    if raw_hash:
        q = (f'SELECT i.date, i.title FROM items i JOIN raw_candidates r ON r.id = i.raw_id '
             f'WHERE i.date BETWEEN ? AND ?{excl_i} AND r.content_hash = ?')
        rows = conn.execute(q, [lo, hi] + params + [raw_hash]).fetchall()
        if rows:
            return f'内容重复（{rows[0][0]} 已发过同一事件）'
    if event_hash:
        q = (f'SELECT i.date, i.title FROM items i JOIN raw_candidates r ON r.id = i.raw_id '
             f'WHERE i.date BETWEEN ? AND ?{excl_i} AND r.event_hash = ?')
        rows = conn.execute(q, [lo, hi] + params + [event_hash]).fetchall()
        if rows:
            return f'事件重复（{rows[0][0]} 已发过同一事件，跨来源指纹一致）'
    # ⚠️ 这里**不做**「主体名出现在标题里」的跨日去重 —— 会误拦不同事件
    #（例：11/06「国星宇航今起招股」与 11/13「国星宇航今日上市」是同一主体的两件事）。
    # 跨日同一事件由 event_hash（主体+金额+轮次+参与方）识别；批内同主体由 PlanDeduper 拦。
    return None


class PlanDeduper:
    """**批内**去重：整批还没进库时，条目之间看不见彼此 → 必须自己盯住。

    title / url / event_hash / dedupe_key（主体）四个维度。
    """

    def __init__(self):
        self.titles = set()
        self.urls = set()
        self.event_hashes = set()
        self.subjects = set()

    def check(self, title, url, event_hash, subject):
        if title and title in self.titles:
            return f'批内重复标题（{title[:24]}）'
        if url and url in self.urls:
            return f'批内重复 url（{url[:40]}）'
        if event_hash and event_hash in self.event_hashes:
            return '批内重复事件（event_hash 相同）'
        if subject and subject in self.subjects:
            return f'批内重复主体（{subject}）'
        return None

    def add(self, title, url, event_hash, subject):
        if title:
            self.titles.add(title)
        if url:
            self.urls.add(url)
        if event_hash:
            self.event_hashes.add(event_hash)
        if subject:
            self.subjects.add(subject)


def validate_item(it, target_date, conn, exclude_dates=(), deduper=None, allow_selected=False):
    """返回 (ok, reason, cleaned, raw_dict)。任何一条不满足即拒（fail-closed）。"""
    title = (it.get('title') or '').strip()
    url = (it.get('url') or '').strip()
    summary = (it.get('sum') or '').strip()
    why = (it.get('why') or '').strip()
    cat = (it.get('cat') or '').strip()
    regions = it.get('regions') or []
    score = it.get('score')
    tags = it.get('tags') or []

    raw, raw_err = resolve_raw(conn, it, target_date, allow_selected=allow_selected)
    if raw_err:
        return False, raw_err, None, None

    if not title:
        return False, 'title 为空', None, raw
    if CDATA.search(title) or CDATA.search(summary):
        return False, '含 CDATA', None, raw
    if ROUND_UNRESOLVED.search(title) or ROUND_UNRESOLVED.search(summary):
        return False, '轮次未解析（#数字）', None, raw
    if title.startswith('AI HOT 日报'):
        return False, 'daily RSS 聚合标题（不得当新闻条目）', None, raw
    if not url:
        return False, '缺 url（没有出处的条目不可信）', None, raw
    if not url.startswith('http'):
        return False, 'url 非 http(s)', None, raw
    if urllib.parse.urlparse(url).path in ('', '/'):
        return False, '首页 URL（必须具体原文链接）', None, raw
    if raw.get('url') and url != raw['url']:
        return False, 'url 与 raw candidate 不一致（正式链接必须是候选的原文链接）', None, raw
    if len(summary) < 15:
        return False, 'sum 过短（需 2-3 句事实摘要）', None, raw
    if len(why) < 10:
        return False, 'why 为空或过短', None, raw
    for pat in ADVICE_PATTERNS:
        if pat in why or pat in summary:
            return False, f'含股票买卖话术「{pat}」', None, raw
    if cat not in ALLOWED_CATS:
        return False, f'cat 非法（{cat}）', None, raw
    if not isinstance(regions, list) or not regions:
        return False, 'regions 为空', None, raw
    bad = [r for r in regions if r not in ALLOWED_REGIONS]
    if bad:
        return False, f'regions 非法值 {bad}', None, raw
    if not isinstance(score, int) or not (1 <= score <= 100):
        return False, f'score 非法（{score}）', None, raw
    if not isinstance(tags, list):
        return False, 'tags 必须是数组', None, raw

    # dedupe_key 由策展人显式指定（通常是主体/公司名）；不从候选的 subject 自动继承
    # —— 自动继承会把「同一家媒体的两条不同新闻」或「同一家公司的两笔不同融资」误拦
    subject = (it.get('dedupe_key') or '').strip()
    dup = dedupe_reason(conn, target_date, title, url, raw['content_hash'], exclude_dates,
                         event_hash=raw.get('event_hash'), subject=subject or None)
    if dup:
        return False, dup, None, raw
    if deduper is not None:
        in_plan = deduper.check(title, url, raw.get('event_hash'), subject or None)
        if in_plan:
            return False, in_plan, None, raw

    cleaned = {
        'title': title, 'url': url, 'sum': summary, 'why': why, 'cat': cat,
        'regions': regions, 'score': score, 'tags': tags,
        'ma_cap': (it.get('ma_cap') or '').strip(),
        'src': (it.get('src') or raw['source'] or '').strip(),
        't': it.get('t'),
        'subject': subject,
        'event_hash': raw.get('event_hash'),
    }
    return True, '', cleaned, raw


def _insert_items(conn, target_date, plan, commit_sha):
    c = conn.cursor()
    for cleaned, raw in plan:
        # 区间重做 = 重新选中这条候选（清掉上一轮的拒绝原因）
        c.execute('UPDATE raw_candidates SET note=NULL WHERE id=?', (raw['id'],))
        t = cleaned['t'] or f'{int(target_date[5:7])}月{int(target_date[8:10])}日'
        cur = c.execute('''
            INSERT INTO items (date, t, src, cat, regions, score, title, url, sum, why, ma_cap, tags, commit_sha, raw_id)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ''', (target_date, t, cleaned['src'], cleaned['cat'],
              json.dumps(cleaned['regions'], ensure_ascii=False), cleaned['score'],
              cleaned['title'], cleaned['url'], cleaned['sum'], cleaned['why'], cleaned['ma_cap'],
              json.dumps(cleaned['tags'], ensure_ascii=False), commit_sha, raw['id']))
        c.execute('UPDATE raw_candidates SET status=?, selected_item_id=? WHERE id=?',
                  ('selected', cur.lastrowid, raw['id']))


def _persist_rejections(conn, failures):
    """把拒绝原因持久化到 raw_candidates（status=rejected + note），让 stats 可审计。"""
    c = conn.cursor()
    for title, reason, raw in failures:
        if raw:
            c.execute('UPDATE raw_candidates SET status=?, note=? WHERE id=?',
                      ('rejected', reason[:200], raw['id']))


def cmd_accept(args):
    payload = json.loads(Path(args.file).read_text())
    items = payload.get('items') if isinstance(payload, dict) else payload
    if not isinstance(items, list):
        print('✗ 输入需要是 {"items": [...]} 或数组')
        return 2
    if not items:
        print('✗ 精选结果为空（items 为空数组）—— **不当作成功**')
        return 2
    conn = get_conn()
    # ① 先整批校验（不写库）—— 任一条不过，整批不落库；批内重复由 PlanDeduper 盯住
    plan, failures = [], []
    deduper = PlanDeduper()
    for it in items:
        ok, reason, cleaned, raw = validate_item(it, args.date, conn, deduper=deduper)
        if ok:
            deduper.add(cleaned['title'], cleaned['url'], cleaned.get('event_hash'),
                        cleaned.get('subject') or None)
            plan.append((cleaned, raw))
        else:
            failures.append((it.get('title', '')[:40], reason, raw))
    if failures:
        _persist_rejections(conn, failures)
        conn.commit()
        print(f'✗ 整批拒绝（{len(failures)}/{len(items)} 条不合格）：**0 条落库**')
        for title, reason, _ in failures:
            print(f'   ✗ [{reason}] {title}')
        conn.close()
        return 3
    # ② 校验全过 → 单事务写入
    commit_sha = f"accept-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    try:
        with conn:
            _insert_items(conn, args.date, plan, commit_sha)
    except sqlite3.Error as e:
        conn.rollback()
        print(f'✗ 写入失败，整批回滚（0 条落库）：{e}')
        conn.close()
        return 4
    print(f'✓ 收录 {len(plan)} 条（单事务提交，失败整批回滚）')
    conn.close()
    return 0


# ---------------------------------------------------------------- replace
def cmd_replace(args):
    """历史替换：整批校验通过后，单事务 DELETE 旧行 + INSERT 新行。

    失败（任何一条不合格 / 写入异常）→ 整批回滚，**旧数据原样不动**。
    """
    files = [f for f in args.files.split(',') if f.strip()]
    by_date, file_of_date, range_errors = {}, {}, []
    d0 = datetime.strptime(args.from_, '%Y-%m-%d')
    d1 = datetime.strptime(args.to, '%Y-%m-%d')
    span = []
    cur = d0
    while cur <= d1:
        span.append(cur.strftime('%Y-%m-%d'))
        cur += timedelta(days=1)
    for f in files:
        payload = json.loads(Path(f.strip()).read_text())
        items = payload.get('items') if isinstance(payload, dict) else payload
        d = payload.get('date') if isinstance(payload, dict) else None
        d = d or (items[0].get('date') if items else None)
        if not d:
            range_errors.append(f'{f}: payload 缺 date')
            continue
        if d not in span:
            range_errors.append(f'{f}: 日期 {d} 不在区间 {args.from_}~{args.to} 内')
            continue
        if d in file_of_date:
            range_errors.append(f'{f}: 日期 {d} 重复（已有 {file_of_date[d]}）')
            continue
        file_of_date[d] = f
        by_date.setdefault(d, []).extend(items or [])
    # 「文件齐全」不等于「有效数据齐全」：区间内每一天都必须真的有条目
    empty_days = [d for d, its in by_date.items() if not its]
    if empty_days and not args.allow_missing:
        range_errors.append(f'这些日期的文件没有有效条目：{", ".join(sorted(empty_days))}'
                            '（要跳过请显式加 --allow-missing，生产 runbook 禁止）')
    thin_days = [d for d, its in by_date.items() if 0 < len(its) < args.min_items]
    if thin_days:
        range_errors.append(f'这些日期的条目少于 --min-items {args.min_items}：'
                            f'{", ".join(f"{d}({len(by_date[d])})" for d in sorted(thin_days))}')
    missing = [d for d in span if d not in by_date]
    if missing and not args.allow_missing:
        range_errors.append(f'区间缺日期的文件：{", ".join(missing)}'
                            '（要跳过请显式加 --allow-missing，生产 runbook 禁止）')
    if range_errors:
        print('✗ 替换范围校验未通过，**未做任何改动**：')
        for e in range_errors:
            print('   -', e)
        return 3

    conn = get_conn()
    plan_all, failures = {}, []
    deduper = PlanDeduper()          # 跨 4 个文件共用一个去重器
    for d, items in sorted(by_date.items()):
        plan = []
        for it in items:
            ok, reason, cleaned, raw = validate_item(it, d, conn, exclude_dates=(args.from_, args.to),
                                                     deduper=deduper, allow_selected=True)
            if ok:
                deduper.add(cleaned['title'], cleaned['url'], cleaned.get('event_hash'),
                            cleaned.get('subject') or None)
                plan.append((cleaned, raw))
            else:
                failures.append((d, it.get('title', '')[:40], reason, raw))
        plan_all[d] = plan
    if failures:
        _persist_rejections(conn, [(t, r, raw) for _, t, r, raw in failures])
        conn.commit()
        print(f'✗ 整批拒绝（{len(failures)} 条不合格）：**旧数据保持原样，0 条落库**')
        for d, title, reason, _ in failures:
            print(f'   ✗ [{d}] [{reason}] {title}')
        conn.close()
        return 3

    before = conn.execute(
        'SELECT COUNT(*) FROM items WHERE date BETWEEN ? AND ?', (args.from_, args.to)).fetchone()[0]
    commit_sha = f"replace-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
    try:
        with conn:
            conn.execute('DELETE FROM items WHERE date BETWEEN ? AND ?', (args.from_, args.to))
            for d, plan in plan_all.items():
                _insert_items(conn, d, plan, commit_sha)
    except sqlite3.Error as e:
        conn.rollback()
        after = conn.execute('SELECT COUNT(*) FROM items WHERE date BETWEEN ? AND ?',
                             (args.from_, args.to)).fetchone()[0]
        print(f'✗ 写入失败，整批回滚：{e}（区间行数 {before} → {after}，旧数据未动）')
        conn.close()
        return 4
    after = conn.execute('SELECT COUNT(*) FROM items WHERE date BETWEEN ? AND ?',
                         (args.from_, args.to)).fetchone()[0]
    print(f'✓ 区间 {args.from_} ~ {args.to} 已替换：{before} → {after} 行（单事务提交）')
    for d, plan in sorted(plan_all.items()):
        print(f'   {d}: {len(plan)} 条')
    conn.close()
    return 0


# ---------------------------------------------------------------- reset
def cmd_reset(args):
    """把候选状态复位（默认回到 candidate）。

    被拒的候选会持久化 status=rejected + note；改完 sum/why 后想重新收录，
    先 reset 再 accept（否则会因「状态不是 candidate」被拒）。
    """
    conn = get_conn()
    c = conn.cursor()
    sql = ("UPDATE raw_candidates SET status='candidate', note=NULL, selected_item_id=NULL "
           "WHERE {where}")
    if args.status == 'all':
        where = "status != 'candidate'" + (" AND event_date = ?" if args.date else "")
        params = (args.date,) if args.date else ()
    else:
        where = "status = ?" + (" AND event_date = ?" if args.date else "")
        params = (args.status, args.date) if args.date else (args.status,)
    c.execute(sql.format(where=where), params)
    n = c.rowcount
    conn.commit()
    conn.close()
    print(f'✓ 已把 {n} 条候选复位为 candidate'
          + (f'（限定 {args.date}）' if args.date else ''))
    return 0


# ---------------------------------------------------------------- stats
def cmd_stats(args):
    conn = get_conn()
    c = conn.cursor()
    d = args.date
    raw = c.execute('SELECT COUNT(*) FROM raw_candidates WHERE event_date = ?', (d,)).fetchone()[0]
    raw_by_src = c.execute(
        'SELECT source, COUNT(*) FROM raw_candidates WHERE event_date = ? GROUP BY source', (d,)).fetchall()
    selected = c.execute("SELECT COUNT(*) FROM raw_candidates WHERE event_date = ? AND status = 'selected'",
                         (d,)).fetchone()[0]
    rejected = c.execute("SELECT COUNT(*) FROM raw_candidates WHERE event_date = ? AND status = 'rejected'",
                         (d,)).fetchone()[0]
    reject_reasons = c.execute(
        "SELECT note, COUNT(*) FROM raw_candidates WHERE event_date = ? AND status = 'rejected' "
        "GROUP BY note ORDER BY 2 DESC", (d,)).fetchall()
    pub = c.execute('SELECT COUNT(*) FROM items WHERE date = ?', (d,)).fetchone()[0]
    srcs = c.execute('SELECT src, COUNT(*) FROM items WHERE date = ? GROUP BY src ORDER BY 2 DESC', (d,)).fetchall()
    cats = c.execute('SELECT cat, COUNT(*) FROM items WHERE date = ? GROUP BY cat ORDER BY 2 DESC', (d,)).fetchall()
    scores = c.execute('SELECT score, COUNT(*) FROM items WHERE date = ? GROUP BY score ORDER BY score DESC',
                       (d,)).fetchall()
    no_url = c.execute(
        'SELECT COUNT(*) FROM raw_candidates WHERE event_date = ? AND (url IS NULL OR url = ?)',
        (d, '')).fetchone()[0]
    dup_rows = c.execute('''
        SELECT title, COUNT(DISTINCT date) n FROM items
        WHERE date >= date(?, '-7 day') AND date <= ? GROUP BY title HAVING n > 1
    ''', (d, d)).fetchall()
    field_fail = c.execute(
        'SELECT COUNT(*) FROM items WHERE date = ? AND (sum IS NULL OR sum = ? OR why IS NULL OR why = ?)',
        (d, '', '')).fetchone()[0]
    fetch_errors = []
    try:
        row = c.execute("SELECT v FROM fetch_state WHERE k='fetch_errors'").fetchone()
        if row:
            fetch_errors = json.loads(row[0])
    except (sqlite3.Error, ValueError):
        pass
    # 当日两个来源的抓取状态（**闸门读的就是这个**；last_fetch_errors 是全局的，可能来自另一天）
    day_status = {}
    try:
        for src, st, det in c.execute(
                'SELECT source, status, detail FROM fetch_status WHERE date = ?', (d,)).fetchall():
            day_status[src] = {'status': st, 'detail': det or ''}
    except sqlite3.Error:
        day_status = {}
    for src in FETCH_SOURCES:
        day_status.setdefault(src, {'status': 'unknown', 'detail': '没有抓取状态记录'})
    conn.close()

    report = {
        'date': d,
        'raw_candidates': raw,
        'raw_by_source': dict(raw_by_src),
        'selected': selected,
        'rejected': rejected,
        'rejected_reasons': [{'reason': n or '', 'count': c} for n, c in reject_reasons],
        'published': pub,
        'sources': dict(srcs),
        'categories': dict(cats),
        'score_distribution': {str(s): n for s, n in scores},
        'candidates_without_url': no_url,
        'cross_day_duplicate_titles': [{'title': t, 'days': n} for t, n in dup_rows],
        'field_failures': field_fail,
        'last_fetch_errors': fetch_errors,
        'fetch_status': day_status,
    }
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    print(f'=== stats {d} ===')
    print(f'raw candidates      : {raw}' + ('  (' + ' / '.join(f'{s} {n}' for s, n in raw_by_src) + ')' if raw_by_src else ''))
    print(f'selected (候选已选)  : {selected}')
    print(f'rejected (已拒收)    : {rejected}' + ('  ' + ' / '.join(f'{n}×{c}' for n, c in reject_reasons) if reject_reasons else ''))
    print(f'published (items)   : {pub}')
    print('来源分布            : ' + (' / '.join(f'{s} {n}' for s, n in srcs) or '-'))
    print('板块分布            : ' + (' / '.join(f'{c} {n}' for c, n in cats) or '-'))
    print('score 分布          : ' + (' '.join(f'{s}({n})' for s, n in scores) or '-'))
    print(f'候选无原文 URL      : {no_url}（这些候选不能收录）')
    print(f'7 日内跨日重复标题  : {len(dup_rows)}')
    for t, n in dup_rows[:5]:
        print(f'    ×{n} {t[:50]}')
    print(f'published 字段失败   : {field_fail}')
    print('当日抓取状态       : ' + ' / '.join(f'{k}={v["status"]}' for k, v in sorted(day_status.items())))
    for k, v in sorted(day_status.items()):
        if v['detail']:
            print(f'    {k}: {v["detail"][:90]}')
    if fetch_errors:
        print('上次抓取失败端点   : ' + ' / '.join(fetch_errors))
    return 0


# ---------------------------------------------------------------- main
def main():
    p = argparse.ArgumentParser(description='dealhot 原始候选层 / 精选入库 / 统计')
    sub = p.add_subparsers(dest='cmd', required=True)

    m = sub.add_parser('migrate', help='建 raw_candidates 表 + items.raw_id 列')
    m.set_defaults(func=cmd_migrate)

    f = sub.add_parser('fetch', help='抓 IT桔子 4 端点当天事件 → raw_candidates')
    f.add_argument('--date', required=True)
    f.add_argument('--allow-partial', action='store_true',
                   help='端点异常时仍接受部分结果（默认：非零退出，不当作完整抓取）')
    f.set_defaults(func=cmd_fetch)

    ia = sub.add_parser('import-aihot', help='AIHOT 候选 → raw_candidates（事件日期按北京时间）')
    ia.add_argument('--date', required=True)
    ia.add_argument('--file', required=True)
    ia.set_defaults(func=cmd_import_aihot)

    sc = sub.add_parser('screen', help='硬筛 + 去重预检：当天候选 → 值得人读的一小撮')
    sc.add_argument('--date', required=True)
    sc.add_argument('--json', help='把通过的候选写成 JSON（供编辑写 sum/why 用）')
    sc.add_argument('--verbose', action='store_true', help='同时打印被拦下的候选与原因')
    sc.set_defaults(func=cmd_screen)
    sr = sub.add_parser('seed-raw', help='把 repo 历史归档里的条目登记成候选（AIHOT 无法回溯时的唯一诚实来源）')
    sr.add_argument('--date', required=True)
    sr.add_argument('--file', required=True, help='历史条目 JSON')
    sr.set_defaults(func=cmd_seed_raw)
    li = sub.add_parser('list', help='列出当天候选')
    li.add_argument('--date', required=True)
    li.set_defaults(func=cmd_list)

    ac = sub.add_parser('accept', help='精选结果 → items（整批校验 + 单事务 + 7 日对称去重）')
    ac.add_argument('--date', required=True)
    ac.add_argument('--file', required=True)
    ac.set_defaults(func=cmd_accept)

    rp = sub.add_parser('replace', help='历史替换：整批校验后单事务 DELETE 旧 + INSERT 新')
    rp.add_argument('--from', dest='from_', required=True)
    rp.add_argument('--to', required=True)
    rp.add_argument('--files', required=True, help='逗号分隔的精选 JSON 列表')
    rp.add_argument('--allow-missing', action='store_true',
                    help='允许区间内有日期没有对应文件或没有有效条目（生产 runbook 禁止，仅调试用）')
    rp.add_argument('--min-items', type=int, default=1,
                    help='区间内每天至少几条（默认 1；历史重做建议 3）')
    rp.set_defaults(func=cmd_replace)

    rs = sub.add_parser('reset', help='把被拒候选复位回 candidate')
    rs.add_argument('--date', help='限定日期（默认全部）')
    rs.add_argument('--status', default='rejected', help='要复位的原状态（默认 rejected；all = 所有非 candidate）')
    rs.set_defaults(func=cmd_reset)

    st = sub.add_parser('stats', help='统计')
    st.add_argument('--date', required=True)
    st.add_argument('--json', action='store_true', help='输出结构化 JSON 验收报告')
    st.set_defaults(func=cmd_stats)

    args = p.parse_args()
    sys.exit(args.func(args))


if __name__ == '__main__':
    main()
