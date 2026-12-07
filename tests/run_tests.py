#!/usr/bin/env python3
"""tests/run_tests.py · dealhot 新链路回归测试（无第三方依赖）

覆盖 task #1 验收要求的场景：
  1. 整批原子拒绝（一条不合格 → 0 条落库、非零退出）
  2. raw 引用不存在 / 日期错 / 状态不是 candidate
  3. 7 日去重对称窗口（title / url / content_hash，未来侧也要拦）
  4. 旧 build.py fetch 入口已禁用
  5. 校验失败零写入（三个目标文件 byte-unchanged、非零退出）
  6. 历史 replace 原子性（失败旧数据不动 / 成功一次替换）
  7. why 出现在 main + archive + post 三处
  8. UTC → 北京时间（UTC+8）事件日期换算
  9. 批内重复被拒（用**生产** hash 算法构造，不用手填 hash）
 10. replace 缺日期 / 日期越界 / 日期重复被拒
 11. post 也走发布闸门（坏数据 → 非零且不输出正文）
 12. 历史构建用 --archive-only，不动主页
 13. node --check 真语法检查（合法 '{' 不误杀，真语法错被拦）

用法：python3 tests/run_tests.py
"""
import json
import re
import os
import shutil
import sqlite3
import subprocess
import sys
import tempfile
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO / 'scripts'))
sys.path.insert(0, str(REPO))          # fetch_aihot.py 在仓库根目录
import pipeline  # noqa: E402  —— 复用生产 hash 算法，测试不许手填 hash

PY = sys.executable
PIPE = str(REPO / 'scripts' / 'pipeline.py')
BUILD = str(REPO / 'scripts' / 'build.py')

ITEMS_DDL = '''
CREATE TABLE items (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  date TEXT NOT NULL, t TEXT NOT NULL, src TEXT NOT NULL, cat TEXT NOT NULL,
  regions TEXT NOT NULL, score INTEGER NOT NULL, title TEXT NOT NULL, url TEXT,
  sum TEXT, ma_cap TEXT, tags TEXT, commit_sha TEXT, why TEXT,
  UNIQUE(date, src, title)
);
CREATE TABLE meta (k TEXT PRIMARY KEY, v TEXT);
'''


# ---------------------------------------------------------------- harness
def run(args, env=None):
    e = dict(os.environ)
    e.update(env or {})
    return subprocess.run([PY] + args, capture_output=True, text=True, env=e, cwd=str(REPO))


class Fixture:
    def __init__(self):
        self.tmp = Path(tempfile.mkdtemp(prefix='dealhot-test-'))
        self.db = self.tmp / 't.db'
        self.index = self.tmp / 'index.html'
        self.archive = self.tmp / 'archive'
        self.archive.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.db)
        conn.executescript(ITEMS_DDL)
        conn.commit()
        conn.close()
        self.index.write_text((REPO / 'index.html').read_text())
        (self.archive / 'index.html').write_text((REPO / 'archive' / 'index.html').read_text())
        self.env = {
            'DEALHOT_DB': str(self.db),
            'DEALHOT_INDEX': str(self.index),
            'DEALHOT_ARCHIVE': str(self.archive),
        }

    def conn(self):
        return sqlite3.connect(self.db)

    def migrate(self):
        r = run([PIPE, 'migrate'], self.env)
        assert r.returncode == 0, f'migrate 失败: {r.stdout}{r.stderr}'

    def mark_fetched(self, date, source='IT桔子', status='complete', detail=''):
        """记录日期级抓取状态（build/post 的闸门读它：failed/unknown 一律拒绝发布）。"""
        conn = self.conn()
        conn.execute("CREATE TABLE IF NOT EXISTS fetch_status ("
                     "date TEXT NOT NULL, source TEXT NOT NULL, status TEXT NOT NULL,"
                     " detail TEXT, updated_at TEXT NOT NULL, PRIMARY KEY (date, source))")
        conn.execute("INSERT OR REPLACE INTO fetch_status (date, source, status, detail, updated_at)"
                     " VALUES (?,?,?,?,?)",
                     (date, source, status, detail, '2026-01-01T00:00:00+00:00'))
        conn.commit()
        conn.close()

    def seed_item(self, date, title, url, why='推荐理由内容示例文本', score=80, cat='minority',
                  src='IT桔子', raw_id=None, sum_='摘要内容示例，长度足够通过字段闸门校验。'):
        # 种条目的同时把该日两个来源的抓取状态标成 complete ——
        # 真实流程里 fetch / import-aihot 会写这个状态，闸门据此决定能不能发布
        self.mark_fetched(date, 'IT桔子')
        self.mark_fetched(date, 'AIHOT')
        conn = self.conn()
        conn.execute(
            'INSERT INTO items (date, t, src, cat, regions, score, title, url, sum, why, ma_cap, tags, commit_sha, raw_id)'
            ' VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (date, f'{int(date[5:7])}月{int(date[8:10])}日', src, cat, '["中国"]', score, title, url,
             sum_, why, '', '[]', 'seed', raw_id))
        conn.commit()
        conn.close()

    def seed_raw(self, date, title, url, content_hash=None, source_id='sid-1', source='IT桔子',
                 status='candidate', subject='', amount='', round_name='', parties='', event_hash=None,
                 category='先进制造'):
        """用**生产算法**算 hash，不手填。"""
        party_list = parties.split('、') if parties else []
        if event_hash is None:
            event_hash = pipeline.event_hash(subject, amount, round_name, party_list, url, True)
        if content_hash is None:
            content_hash = pipeline.content_hash(source, title, amount, round_name, party_list)
        conn = self.conn()
        conn.execute('''
            INSERT INTO raw_candidates
              (source, source_id, url, event_date, published_at, fetched_at, title, summary, category,
               score, round_name, amount, parties, content_hash, event_hash, subject, raw_json, status)
            VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
        ''', (source, source_id, url, date, '', '2026-01-01T00:00:00+00:00', title, '', category,
              None, round_name, amount, parties, content_hash, event_hash, subject, '{}', status))
        conn.commit()
        conn.close()

    def seed_selected_item(self, date, title, url, why='推荐理由内容示例文本', score=88,
                           cat='minority', src='IT桔子', subject='测试主体', category='先进制造'):
        """播一条**带 raw 证据**的正式条目：候选 status=selected + items.raw_id 指向它。"""
        self.seed_raw(date, title, url, subject=subject, status='selected', category=category)
        conn = self.conn()
        rid = conn.execute("SELECT id FROM raw_candidates WHERE url=? ORDER BY id DESC LIMIT 1",
                           (url,)).fetchone()[0]
        conn.close()
        self.seed_item(date, title, url, why=why, score=score, cat=cat, src=src, raw_id=rid)

    def items_count(self, date=None):
        conn = self.conn()
        n = (conn.execute('SELECT COUNT(*) FROM items WHERE date=?', (date,)).fetchone()[0]
             if date else conn.execute('SELECT COUNT(*) FROM items').fetchone()[0])
        conn.close()
        return n

    def cleanup(self):
        shutil.rmtree(self.tmp, ignore_errors=True)


def write_json(path, payload):
    Path(path).write_text(json.dumps(payload, ensure_ascii=False, indent=2))
    return str(path)


def item(url, title='候选标题', score=88, cat='minority', why='这是一条足够长的推荐理由示例文本',
         sum_='这是一条足够长的摘要内容，长度足够通过字段闸门校验。', **extra):
    d = {'title': title, 'url': url, 'cat': cat, 'regions': ['中国'], 'score': score,
         'sum': sum_, 'why': why, 'tags': ['投融资']}
    d.update(extra)
    return d


# ---------------------------------------------------------------- tests
def t1_batch_atomic_reject(f):
    """整批原子拒绝：1 条合法 + 1 条非法 → 0 条落库，rc != 0，拒绝原因持久化"""
    f.migrate()
    f.seed_raw('2026-07-24', '候选一', 'https://example.com/a')
    f.seed_raw('2026-07-24', '候选二', 'https://example.com/b')
    payload = {'date': '2026-07-24', 'items': [
        dict(item('https://example.com/a', title='合法条目'), raw_id=1),
        dict(item('https://www.itjuzi.com/', title='非法条目'), raw_id=2),
    ]}
    p = write_json(f.tmp / 'bad.json', payload)
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0, '非法批次应当非零退出'
    assert f.items_count('2026-07-24') == 0, '整批拒绝时不应有任何条目落库'
    conn = f.conn()
    rejected = conn.execute("SELECT COUNT(*) FROM raw_candidates WHERE status='rejected'").fetchone()[0]
    note = conn.execute("SELECT note FROM raw_candidates WHERE status='rejected'").fetchone()[0]
    conn.close()
    assert rejected == 1, '拒绝原因应持久化到 raw_candidates'
    assert '首页 URL' in note, f'拒绝原因不对: {note}'


def t2_raw_link_validation(f):
    """raw 引用不存在 / 日期错 / 状态不是 candidate → 全部拒绝"""
    f.migrate()
    f.seed_raw('2026-07-24', '候选', 'https://example.com/a')
    f.seed_raw('2026-07-25', '别的日期', 'https://example.com/b')
    p = write_json(f.tmp / 'a.json', {'date': '2026-07-24', 'items': [dict(item('https://example.com/a'), raw_id=9999)]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '不存在' in r.stdout, f'raw_id 不存在应被拒: {r.stdout}'
    conn = f.conn()
    rid2 = conn.execute("SELECT id FROM raw_candidates WHERE event_date='2026-07-25'").fetchone()[0]
    conn.close()
    p = write_json(f.tmp / 'b.json', {'date': '2026-07-24', 'items': [dict(item('https://example.com/a'), raw_id=rid2)]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '日期不符' in r.stdout, f'日期错应被拒: {r.stdout}'
    conn = f.conn()
    conn.execute("UPDATE raw_candidates SET status='selected' WHERE event_date='2026-07-24'")
    conn.commit()
    conn.close()
    p = write_json(f.tmp / 'c.json', {'date': '2026-07-24', 'items': [dict(item('https://example.com/a'), raw_id=1)]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '状态不是 candidate' in r.stdout, f'状态不对应被拒: {r.stdout}'
    assert f.items_count('2026-07-24') == 0


def t3_dedupe_symmetric(f):
    """7 日对称窗口：过去侧 / 未来侧 / title / url / content_hash 都要拦"""
    f.migrate()
    f.seed_raw('2026-07-24', '候选', 'https://example.com/new')
    it = dict(item('https://example.com/new', title='重复的标题'), raw_id=1)
    f.seed_item('2026-07-27', '重复的标题', 'https://example.com/other')
    p = write_json(f.tmp / 'a.json', {'date': '2026-07-24', 'items': [it]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '重复' in r.stdout, f'未来侧重复应被拦: {r.stdout}'
    run([PIPE, 'reset', '--date', '2026-07-24'], f.env)
    f.seed_item('2026-07-21', '别的标题', 'https://example.com/new')
    p = write_json(f.tmp / 'b.json', {'date': '2026-07-24', 'items': [dict(it, title='新标题')]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '重复' in r.stdout, f'过去侧 url 重复应被拦: {r.stdout}'
    conn = f.conn()
    conn.execute('DELETE FROM items')
    conn.commit()
    conn.close()
    run([PIPE, 'reset', '--date', '2026-07-24'], f.env)
    f.seed_item('2026-07-26', '同事件不同措辞', 'https://example.com/dup', raw_id=1)
    p = write_json(f.tmp / 'c.json', {'date': '2026-07-24', 'items': [dict(it, title='新标题')]})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0 and '重复' in r.stdout, f'content_hash 重复应被拦: {r.stdout}'
    assert f.items_count('2026-07-24') == 0


def t4_old_fetch_disabled(f):
    """旧 build.py fetch 入口必须不存在（避免绕过新架构）"""
    r = run([BUILD, 'fetch', '--date', '2026-07-24'], f.env)
    assert r.returncode != 0, 'build.py fetch 应当被禁用（非零退出）'
    combined = r.stdout + r.stderr
    assert 'pipeline.py' in combined or 'invalid choice' in combined or 'unrecognized' in combined, \
        f'报错应指向 pipeline.py: {combined}'
    src = (REPO / 'scripts' / 'build.py').read_text()
    assert 'def fetch_itjuzi' not in src, '旧 fetch_itjuzi 函数不应存在'
    assert 'def import_itjuzi_to_db' not in src, '旧 import_itjuzi_to_db 函数不应存在'
    assert "add_parser('fetch'" not in src, "旧 fetch 子命令不应存在"


def t5_zero_write_on_failure(f):
    """校验失败 → 三个目标文件 byte-unchanged、非零退出"""
    f.migrate()
    # 发布闸门不过（首页 URL）→ build 在写盘前就停 → 零写入
    f.seed_item('2026-07-24', '首页链接条目', 'https://www.itjuzi.com/', why='推荐理由内容示例文本')
    targets = [f.index, f.archive / 'index.html', f.archive / '2026-07-24.html']
    before = {p: (p.read_bytes() if p.exists() else None) for p in targets}
    r = run([BUILD, 'build', '--date', '2026-07-24'], f.env)
    assert r.returncode != 0, '校验失败应当非零退出'
    for p, b in before.items():
        now = p.read_bytes() if p.exists() else None
        assert now == b, f'{p.name} 不应被写入'


def t6_replace_atomic(f):
    """历史 replace：中途失败 → 旧数据原样不动；全部通过 → 一次替换"""
    f.migrate()
    for i in range(3):
        f.seed_item('2026-07-24', f'旧条目{i}', f'https://example.com/old{i}')
    f.seed_raw('2026-07-24', '新候选', 'https://example.com/new')
    good = dict(item('https://example.com/new', title='新条目'), raw_id=1)
    bad = dict(good, title='坏条目', url='https://www.itjuzi.com/')
    p = write_json(f.tmp / 'r.json', {'date': '2026-07-24', 'items': [good, bad]})
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-24', '--files', p], f.env)
    assert r.returncode != 0, 'replace 失败应非零退出'
    assert f.items_count('2026-07-24') == 3, 'replace 失败时旧数据应原样不动'
    conn = f.conn()
    titles = [t[0] for t in conn.execute("SELECT title FROM items WHERE date='2026-07-24'")]
    conn.close()
    assert '旧条目0' in titles, '旧行应仍在'
    run([PIPE, 'reset', '--date', '2026-07-24'], f.env)
    p = write_json(f.tmp / 'r2.json', {'date': '2026-07-24', 'items': [good]})
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-24', '--files', p], f.env)
    assert r.returncode == 0, f'replace 应成功: {r.stdout}{r.stderr}'
    assert f.items_count('2026-07-24') == 1, '旧行应被替换为新行'


def t7_why_in_all_outputs(f):
    """why 必须出现在 main + archive + post 三处"""
    f.migrate()
    f.seed_selected_item('2026-07-24', '带推荐理由的条目', 'https://example.com/a',
                         why='这是唯一可识别的推荐理由标记XYZ', score=88)
    r = run([BUILD, 'build', '--date', '2026-07-24'], f.env)
    assert r.returncode == 0, f'build 应成功: {r.stdout}{r.stderr}'
    main = f.index.read_text()
    arch = (f.archive / '2026-07-24.html').read_text()
    assert '唯一可识别的推荐理由标记XYZ' in main, 'main 页面缺少 why'
    assert '唯一可识别的推荐理由标记XYZ' in arch, 'archive 页面缺少 why'
    assert '  why:' in main, 'main 页面缺少 why 字段'
    r = run([BUILD, 'post', '--date', '2026-07-24'], f.env)
    assert r.returncode == 0
    assert '唯一可识别的推荐理由标记XYZ' in r.stdout, 'post 缺少 why'


def t8_utc_to_beijing(f):
    """AIHOT publishedAt 是 UTC → 事件日期按北京时间 (UTC+8)"""
    f.migrate()
    payload = [
        {'id': 'a', 'title': '北京时间 07-27 07:30 的条目', 'url': 'https://example.com/a',
         'publishedAt': '2026-07-26T23:30:00.000Z', 'score': 80, 'category': 'ai', 'summary': ''},
        {'id': 'b', 'title': '北京时间 07-26 23:00 的条目', 'url': 'https://example.com/b',
         'publishedAt': '2026-07-26T15:00:00.000Z', 'score': 80, 'category': 'ai', 'summary': ''},
    ]
    p = write_json(f.tmp / 'aihot.json', payload)
    r = run([PIPE, 'import-aihot', '--date', '2026-07-27', '--file', p], f.env)
    assert r.returncode == 0, f'import-aihot 失败: {r.stdout}{r.stderr}'
    conn = f.conn()
    rows = dict(conn.execute("SELECT title, event_date FROM raw_candidates WHERE source='AIHOT'"))
    conn.close()
    assert rows.get('北京时间 07-27 07:30 的条目') == '2026-07-27', f"UTC 23:30 应换算成北京时间次日: {rows}"
    assert rows.get('北京时间 07-26 23:00 的条目') == '2026-07-26', f"UTC 15:00 应换算成北京时间当日: {rows}"


def t9_in_batch_duplicate_rejected(f):
    """批内重复被拒：两个**不同来源、不同标题/URL**但同一事件（生产 event_hash 算法）→ 只能进一条"""
    f.migrate()
    f.seed_raw('2026-07-24', '甲公司完成A轮融资', 'https://example.com/a1',
               source='IT桔子', source_id='sid-a', subject='甲公司', amount='1亿元',
               round_name='A轮', parties='乙基金')
    f.seed_raw('2026-07-24', '甲公司再获A轮融资', 'https://example.com/a2',
               source='另一来源', source_id='sid-b', subject='甲公司', amount='1亿元',
               round_name='A轮', parties='乙基金')
    conn = f.conn()
    h1, h2 = [r[0] for r in conn.execute("SELECT event_hash FROM raw_candidates ORDER BY id")]
    conn.close()
    assert h1 == h2, f'生产 event_hash 算法应给出相同指纹: {h1} vs {h2}'
    payload = {'date': '2026-07-24', 'items': [
        dict(item('https://example.com/a1', title='甲公司完成A轮融资'), raw_id=1),
        dict(item('https://example.com/a2', title='甲公司再获A轮融资'), raw_id=2),
    ]}
    p = write_json(f.tmp / 'dup.json', payload)
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0, '批内重复必须整批拒绝'
    assert '批内重复' in r.stdout, f'应报批内重复: {r.stdout}'
    assert f.items_count('2026-07-24') == 0, '批内重复时不应有任何条目落库'


def t10_replace_range_integrity(f):
    """replace 范围完整性：缺日期 / 日期越界 / 日期重复 → 拒绝且不动旧数据"""
    f.migrate()
    for d in ('2026-07-24', '2026-07-25'):
        f.seed_item(d, f'旧条目-{d}', f'https://example.com/old-{d}')
    f.seed_raw('2026-07-24', '新候选', 'https://example.com/new')
    good = dict(item('https://example.com/new', title='新条目'), raw_id=1)
    p24 = write_json(f.tmp / 'd24.json', {'date': '2026-07-24', 'items': [good]})
    # ① 区间 4 天只给 1 个文件 → 拒绝，其余日期不能被删空
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-27', '--files', p24], f.env)
    assert r.returncode != 0, '缺日期必须非零退出'
    assert '缺日期' in r.stdout, f'应报缺日期: {r.stdout}'
    assert f.items_count('2026-07-25') == 1, '缺日期时旧数据不能被删'
    # ② 单日区间 + 单文件 → 成功
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-24', '--files', p24], f.env)
    assert r.returncode == 0, f'单日区间应成功: {r.stdout}{r.stderr}'
    # ③ 同一日期两个文件 → 拒绝
    p24b = write_json(f.tmp / 'd24b.json', {'date': '2026-07-24', 'items': [good]})
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-24',
             '--files', f'{p24},{p24b}'], f.env)
    assert r.returncode != 0 and '重复' in r.stdout, f'日期重复必须拒绝: {r.stdout}'


def t11_post_respects_gate(f):
    """post 也必须过发布闸门：坏数据 → 非零退出且不输出 post 正文"""
    f.migrate()
    f.seed_item('2026-07-24', '首页链接条目', 'https://www.itjuzi.com/', why='推荐理由内容示例文本')
    r = run([BUILD, 'post', '--date', '2026-07-24'], f.env)
    assert r.returncode != 0, '坏数据时 post 必须非零退出'
    assert 'DealHOT' not in r.stdout, f'闸门不过时不得输出 post 正文: {r.stdout}'
    assert '发布闸门' in r.stdout, f'应说明是闸门拦截: {r.stdout}'


def t12_archive_only_keeps_homepage(f):
    """历史构建用 --archive-only → 主页文件 byte-unchanged"""
    f.migrate()
    f.seed_selected_item('2026-07-24', '条目', 'https://example.com/a', score=88)
    before = f.index.read_bytes()
    r = run([BUILD, 'build', '--date', '2026-07-24', '--archive-only'], f.env)
    assert r.returncode == 0, f'archive-only build 应成功: {r.stdout}{r.stderr}'
    assert f.index.read_bytes() == before, 'archive-only 不应改主页'
    assert (f.archive / '2026-07-24.html').exists(), 'archive-only 仍应写当天归档'


def t13_node_syntax_check(f):
    """node --check 真语法检查：真语法错被拦；字符串里合法的 '{' 不误杀

    直接单测模块级 check_page_content（build.py 的产物检查函数）——
    渲染器本身会正确转义，数据层面很难造出坏 JS；这里测的是**检查器本身**。
    """
    import build  # build.py 的模块级函数
    # 格式与 render_item 一致（每字段两空格缩进、字段名后跟冒号）
    good = ('const ITEMS = [\n'
            '{\n'
            '  t:"含花括号 { 的正常标题",\n'
            '  d:"2026-01-01",\n'
            '  src:"来源",\n'
            '  cat:"ai",\n'
            '  regions:["中国"],\n'
            '  score:80,\n'
            '  title:"标题",\n'
            '  url:"https://example.com/a",\n'
            '  why:"推荐理由"\n'
            '},\n'
            '];')
    ok, msg = build.check_page_content(good, True, '2026-01-01')
    assert ok is True, f'字符串里合法的 {{ 不该误杀: {msg}'
    broken = 'const ITEMS = [\n  t:"没闭合的数组",\n'
    ok, msg = build.check_page_content(broken, True, '2026-01-01')
    assert ok is False, f'真语法错必须被拦下（node --check）: {msg}'
    assert 'node' in msg or '语法' in msg, f'应说明是语法检查失败: {msg}'
    # 整页 build 也要用同一个检查器：数据合法时能过
    f.migrate()
    f.seed_selected_item('2026-07-24', '含花括号 { 的正常标题', 'https://example.com/a')
    r = run([BUILD, 'build', '--date', '2026-07-24'], f.env)
    assert r.returncode == 0, f'含 {{ 的合法标题应能构建: {r.stdout}{r.stderr}'


def t14_empty_batch_rejected(f):
    """空批次不算成功：accept 空 items → 非零；replace 每日空 → 非零且旧数据不动"""
    f.migrate()
    p = write_json(f.tmp / 'empty.json', {'date': '2026-07-24', 'items': []})
    r = run([PIPE, 'accept', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode != 0, '空批次 accept 必须非零退出'
    assert f.items_count() == 0, '空批次不应写入任何条目'
    # replace：四个日期文件齐全但内容全空 → 必须拒绝，不能把区间删空
    f.seed_item('2026-07-24', '旧条目', 'https://example.com/old')
    files = []
    for d in ('2026-07-24', '2026-07-25', '2026-07-26', '2026-07-27'):
        files.append(write_json(f.tmp / f'{d}.json', {'date': d, 'items': []}))
    r = run([PIPE, 'replace', '--from', '2026-07-24', '--to', '2026-07-27',
             '--files', ','.join(files)], f.env)
    assert r.returncode != 0, '空条目的 replace 必须非零退出'
    assert '没有有效条目' in r.stdout, f'应说明是空条目: {r.stdout}'
    assert f.items_count('2026-07-24') == 1, '空条目 replace 不能删旧数据'


def t15_gate_blocks_url_dup_and_missing_raw(f):
    """发布闸门：跨日 url 重复要拦；没有 raw 证据的条目要拦"""
    f.migrate()
    # ① 跨日 url 相同（标题不同）→ 拦
    f.seed_selected_item('2026-07-24', '甲条目', 'https://example.com/same', subject='甲主体')
    f.seed_selected_item('2026-07-21', '乙条目', 'https://example.com/same', subject='乙主体')
    r = run([BUILD, 'build', '--date', '2026-07-24'], f.env)
    assert r.returncode != 0, '跨日 url 重复必须被拦'
    assert 'url 重复' in r.stdout, f'应报 url 重复: {r.stdout}'
    # ② 没有 raw 证据的直写条目 → 拦
    conn = f.conn()
    conn.execute('DELETE FROM items')
    conn.execute("INSERT INTO items (date,t,src,cat,regions,score,title,url,sum,why,ma_cap,tags,commit_sha)"
                 " VALUES ('2026-07-24','7月24日','IT桔子','minority','[\"中国\"]',88,'直写条目',"
                 "'https://example.com/direct','摘要内容示例，长度足够通过字段闸门校验。',"
                 "'推荐理由内容示例文本','','[]','seed')")
    conn.commit()
    conn.close()
    r = run([BUILD, 'build', '--date', '2026-07-24'], f.env)
    assert r.returncode != 0, '没有 raw 证据的条目必须被拦'
    assert 'raw 证据' in r.stdout, f'应报缺 raw 证据: {r.stdout}'


def t16_partial_fetch_is_not_success(f):
    """抓取异常默认非零；失败端点被记录；**token 全失不算「部分」**（--allow-partial 无效）。

    2026-12-05 @Detong：token 都拿不到 = 当天一条 IT桔子 都没覆盖，这种「部分」没有意义，
    必须一律 failed + rc=5。partial_allowed 只留给「至少一个端点成功」的部分抓取。
    """
    f.migrate()
    env = dict(f.env)
    env['DEALHOT_ITJUZI_API'] = 'http://127.0.0.1:9'      # 不可达 → 连 token 都取不到
    r = run([PIPE, 'fetch', '--date', '2026-07-24'], env)
    assert r.returncode != 0, '端点全失败时 fetch 必须非零退出'
    assert '抓取不完整' in r.stdout, f'应说明抓取不完整: {r.stdout}'
    r = run([PIPE, 'fetch', '--date', '2026-07-24', '--allow-partial'], env)
    assert r.returncode == 5, '--allow-partial 对 token 全失无效（必须仍是 rc=5）'
    conn = f.conn()
    st = conn.execute("SELECT status FROM fetch_status WHERE date='2026-07-24' AND source='IT桔子'").fetchone()
    conn.close()
    assert st and st[0] == 'failed', f'token 失败的状态应是 failed：{st}'
    r = run([PIPE, 'stats', '--date', '2026-07-24', '--json'], f.env)
    assert 'last_fetch_errors' in r.stdout, 'stats 应报告上次抓取的失败端点'
    assert len(json.loads(r.stdout)['last_fetch_errors']) > 0, '失败端点应被记录'


def t14_aihot_parser_fail_closed(f):
    """fetch_aihot 解析器必须 fail-closed。

    每个坏 fixture 都要带**合法的 count header**并断言**具体错误信息** ——
    否则 fixture 会提前挂在「没声明条数」上，时间/schema 校验根本没被测到（假阳性）。
    """
    import fetch_aihot as fa
    from datetime import datetime
    now = datetime(2026, 11, 30, 9, 0, tzinfo=fa.BJ)
    S, E = fa.START_MARK, fa.END_MARK

    def header(n):
        return (f'# AIHOT 全部公开动态 · 最近 7 天\n\n{n} 条，从新到旧，时间为北京时间。\n\n')

    def entry(ts='11-30 00:30', summary='   摘要：正文摘要\n', origin='   原文：https://e.com/a\n'):
        return ('1. [标题](https://aihot.news/items/x)\n'
                f'   来源 · 发布于 {ts} · 观点\n'
                f'{summary}{origin}')

    # (名称, 响应体, 期望命中的错误信息片段)
    bad_cases = [
        # —— 计数核对 ——
        ('声明 2 条但只有 1 条（截断）', header(2) + S + '\n' + entry() + E, '声明'),
        ('缺 count header', '# AIHOT 全部公开动态 · 最近 7 天\n\n' + S + '\n' + entry() + E, '声明条数'),
        # —— 标记完整性 ——
        ('marker-only（起止标记都在但没有条目）', header(1) + S + '\n' + E, '没有任何条目'),
        ('只有起始 marker', header(1) + S + '\n', '结束标记'),
        ('截断（缺结束标记）', header(1) + S + '\n' + entry(), '结束标记'),
        ('缺起始标记', header(1) + '1. [标题](https://aihot.news/items/x)\n' + E, '起始标记'),
        # —— 逐条 schema（都带合法 header，确保走到 schema 校验）——
        ('坏时间', header(1) + S + '\n' + entry(ts='13-45 99:99') + E, '时间非法'),
        # meta 行格式不符 → 逐条 schema 先报缺字段（不是走时间分支：
        # meta 行能匹配就必然是 MM-DD HH:MM，坏时间由下一条覆盖）
        ('meta 行格式不符', header(1) + S + '\n' + entry(ts='11月30日 上午') + E, '缺字段'),
        ('缺 摘要 字段', header(1) + S + '\n'
         + entry(summary='') + E, '缺字段'),
        ('缺 原文 URL 字段', header(1) + S + '\n'
         + entry(origin='') + E, '缺字段'),
        # —— 分类可缺（2026-12-07 实测：源站有条目没给分类）——
        #    但发布时间/标题/原文/摘要仍必填：meta 行少了分类段落照样要能解析出时间

        # —— 非 Markdown ——
        ('旧端点 200 空数组（JSON 错误体）', '{"schemaVersion":1,"items":[],"page":{"count":0}}', 'JSON 错误体'),
        ('HTML 错误页', '<html><body>410 skill retired</body></html>', '起始标记'),
    ]
    # meta 行没有末尾分类（源站缺分类）→ 仍应解析成功，category 为空
    no_cat = ('1. [标题](https://aihot.news/items/x)\n'
              '   来源 · 发布于 11-30 00:30\n'
              '   摘要：正文摘要\n'
              '   原文：https://e.com/a\n')
    items = fa.parse_response(header(1) + S + '\n' + no_cat + E, now)
    assert items and items[0]['published_at'] == '11-30 00:30', items
    assert items[0]['category'] == '', items

    for name, body, expect in bad_cases:
        try:
            fa.parse_response(body, now)
            raise AssertionError(f'{name} 应当报错但解析成功了')
        except fa.AihotParseError as e:
            assert expect in str(e), f'{name} 的错误信息应包含「{expect}」，实际：{e}'

    # 正常条目：北京时间 00:30 的条目必须落在同一天（不能算前一天）
    items = fa.parse_response(header(1) + S + '\n' + entry() + E, now)
    assert len(items) == 1, f'应解析出 1 条，实际 {len(items)}'
    got = items[0]['published_dt']
    assert got.hour == 0 and got.minute == 30 and got.day == 30, f'北京时间跨日归档错误：{got.isoformat()}'
    assert got.utcoffset().total_seconds() == 8 * 3600, '时区应为 UTC+8'
    assert items[0]['url'] == 'https://e.com/a' and items[0]['source'] == '来源'
    assert items[0]['publishedAt'].startswith('2026-11-29T16:30'), \
        f'publishedAt 应为北京时间当日对应的 UTC：{items[0]["publishedAt"]}'


def t15_aihot_fetch_curl_fail_closed(f):
    """fetch() 必须因 curl 非零退出而报错，且 curl 命令确实带 --fail-with-body。"""
    import fetch_aihot as fa
    seen = {}

    class FakeResult:
        returncode = 22
        stdout = '<html><body>410 skill retired</body></html>'
        stderr = ''

    def fake_run(argv, **kwargs):
        seen['argv'] = argv
        return FakeResult()

    orig = fa.subprocess.run
    fa.subprocess.run = fake_run
    try:
        try:
            fa.fetch(hours=48)
            raise AssertionError('curl 非零退出时 fetch() 必须报错')
        except RuntimeError as e:
            assert 'rc=22' in str(e) or '410' in str(e), f'错误信息应带出原因：{e}'
        assert '--fail-with-body' in seen.get('argv', []), \
            f'curl 调用必须带 --fail-with-body：{seen.get("argv")}'
    finally:
        fa.subprocess.run = orig



# ────────────────────────────────────────────────────────────── 回归：正样本 / 反样本 / 重做样稿
def _load_module(path, name):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


BUILD_MOD = _load_module(REPO / 'scripts' / 'build.py', 'dealhot_build_for_tests')
PIPE_MOD = _load_module(REPO / 'scripts' / 'pipeline.py', 'dealhot_pipeline_for_tests')


def field_gate_errors(items):
    """用**闸门自己的常量**跑一遍字段闸门（CDATA / 未解析轮次 / 聚合标题 / 缺 url /
    首页 url / sum 过短 / why 为空 / 股票买卖话术 / 批量同分）。
    返回错误列表 —— 空列表 = 这批条目形状合格。"""
    import urllib.parse
    from collections import Counter
    errs = []
    for it in items:
        t = (it.get('title') or '').strip()
        u = (it.get('url') or '').strip()
        sm = (it.get('sum') or '').strip()
        w = (it.get('why') or '').strip()
        if not t:
            errs.append('title 为空')
            continue
        if BUILD_MOD.GATE_CDATA.search(t) or BUILD_MOD.GATE_CDATA.search(sm):
            errs.append(f'CDATA: {t[:24]}')
        if BUILD_MOD.GATE_UNRESOLVED_ROUND.search(t) or BUILD_MOD.GATE_UNRESOLVED_ROUND.search(sm):
            errs.append(f'轮次未解析: {t[:24]}')
        if t.startswith('AI HOT 日报'):
            errs.append(f'聚合日报标题: {t[:24]}')
        if not u:
            errs.append(f'缺 url: {t[:24]}')
        elif urllib.parse.urlparse(u).path in ('', '/'):
            errs.append(f'首页 URL: {t[:24]}')
        if len(sm) < 15:
            errs.append(f'sum 过短: {t[:24]}')
        if not w:
            errs.append(f'why 为空: {t[:24]}')
    for it in items:
        w = (it.get('why') or '').strip()
        sm = (it.get('sum') or '').strip()
        for pat in PIPE_MOD.ADVICE_PATTERNS:
            if pat in w or pat in sm:
                errs.append(f'股票买卖话术「{pat}」: {(it.get("title") or "")[:24]}')
    scores = Counter(it.get('score') or 0 for it in items)
    if len(items) >= 3 and scores.most_common(1)[0][1] == len(items):
        errs.append(f'批量同分：{len(items)} 条全部 {scores.most_common(1)[0][0]} 分')
    elif len(items) >= 5 and scores.most_common(1)[0][1] / len(items) > 0.6:
        errs.append(f'批量同分：{scores.most_common(1)[0][1]}/{len(items)} 条同分')
    return errs


def split_gate_errors(items):
    """把闸门错误分三类：
      · structural —— 内容完整性（CDATA / 轮次未解析 / 聚合标题 / 缺 url / 首页 url /
                     sum 过短 / why 为空）
      · advice    —— 股票买卖话术
      · scoreq    —— 批量同分（**质量**规则，不是内容完整性规则；
                     历史页面的分数是老链路打的，不在重做范围内，只钉住现状）
    """
    errs = field_gate_errors(items)
    advice = [e for e in errs if '股票买卖话术' in e]
    scoreq = [e for e in errs if '批量同分' in e]
    structural = [e for e in errs if e not in advice and e not in scoreq]
    return structural, advice, scoreq


def t17_regression_positive_samples(f):
    """正样本（2026-06-18 / 06-24）：**结构类**闸门必须一条都不报。

    另注：这两天的历史页面里残留了 5 条「对你持仓 GOOGL 相关」式的股票买卖话术
    （旧链路的推荐语），新链路的 ADVICE_PATTERNS 会把它们拦下 —— 这是**已知待重写**项，
    本测试把它钉住：只允许出现这一类话术，出现别的话术或结构错误即失败。
    """
    data = json.loads((REPO / 'tests' / 'fixtures' / 'regression_positive.json').read_text())
    for day, items in data['positive'].items():
        structural, advice, scoreq = split_gate_errors(items)
        assert not structural, f'{day} 是正样本，却报了 {len(structural)} 处结构错误：{structural[:5]}'
        for e in advice:
            assert '持仓' in e, f'{day} 出现了预期之外的股票买卖话术：{e}'
        # 已知：这两天的历史 IT桔子 行是老链路打的 80 分（批量同分属质量问题，
        # 历史页不在重做范围）—— 钉住现状，将来有人重做这两天时这条会自然失效
        if scoreq:
            assert all('全部 80 分' in e for e in scoreq), f'{day} 出现预期之外的同分问题：{scoreq}'


def t18_regression_negative_samples(f):
    """反样本（7/24–7/27 旧版）必须**每天至少报一处**字段闸门错误 ——
    旧版的毛病：20 条 IT桔子 自动条目 url 兜底成首页、摘要轮次写成 #数字、
    AIHOT 位是 CDATA 聚合日报标题。"""
    data = json.loads((REPO / 'tests' / 'fixtures' / 'regression_negative.json').read_text())
    for day, items in data['negative'].items():
        errs = field_gate_errors(items)
        assert errs, f'{day} 旧版本应被闸门拦下，却一条错误都没报'


def t19_regression_redo_samples_pass(f):
    """重做后的四天样稿 + 最新日期样稿（samples/*.json）必须一条都不报字段闸门错误。"""
    for day in ('2026-07-24', '2026-07-25', '2026-07-26', '2026-07-27',
                '2026-12-04', '2026-12-05'):
        payload = json.loads((REPO / 'samples' / f'{day}.json').read_text())
        errs = field_gate_errors(payload['items'])
        assert not errs, f'重做后的 {day} 仍报 {len(errs)} 处：{errs[:5]}'
        assert len(payload['items']) >= 3, f'{day} 少于 3 条'
        scores = [i['score'] for i in payload['items']]
        assert len(set(scores)) >= 2, f'{day} 分数全一样（批量同分）'
        for i in payload['items']:
            assert len(i['sum']) >= 15, f"{day} {i['title'][:20]} sum 过短"
            assert i['why'], f"{day} {i['title'][:20]} why 为空"
            assert 'CDATA' not in i['sum'] and 'CDATA' not in i['title'], f"{day} CDATA"
            assert not re.search(r'#\d+', i['title'] + i['sum']), f"{day} 轮次未解析"




def t20_redo_from_zero_raw_candidates(f):
    """「零 raw_candidates 的库」能不能靠 runbook 落地某一天的重做：
    seed-raw 把历史 AIHOT 条目登记成候选 → replace 整批替换成功。
    （2026-12-05 在生产库副本上实测发现：runbook 少了 seed-raw 这步，replace 会整批拒绝。）
    """
    f.migrate()
    day = '2026-07-24'
    # 旧数据（老链路的 20 条自动条目之一）
    f.seed_item(day, '旧条目', 'https://www.itjuzi.com/')
    # 样稿里那条 AIHOT 条目（source_id 来自 samples/seed/2026-07-24.json）
    seed = json.loads((REPO / 'samples' / 'seed' / f'{day}.json').read_text())
    aihot_item = next(i for i in json.loads((REPO / 'samples' / f'{day}.json').read_text())['items']
                      if i.get('raw_source') == 'AIHOT')
    # 未 seed 时：replace 必须整批拒绝（旧数据原样不动）
    p = write_json(f.tmp / 'r.json', {'date': day, 'items': [aihot_item]})
    r = run([PIPE, 'replace', '--from', day, '--to', day, '--files', p], f.env)
    assert r.returncode != 0, '没有 raw 候选时 replace 应整批拒绝'
    assert f.items_count(day) == 1, '拒绝时旧数据应原样不动'
    assert 'raw candidate 不存在' in (r.stdout + r.stderr), '错误信息应说明是缺 raw 候选'
    assert 'seed-raw' in (r.stdout + r.stderr), '错误信息应提示 seed-raw 这一步'
    # seed 之后：replace 必须成功
    sp = write_json(f.tmp / 'seed.json', seed)
    r = run([PIPE, 'seed-raw', '--date', day, '--file', sp], f.env)
    assert r.returncode == 0, f'seed-raw 失败: {r.stdout}{r.stderr}'
    r = run([PIPE, 'replace', '--from', day, '--to', day, '--files', p], f.env)
    assert r.returncode == 0, f'seed 后 replace 应成功: {r.stdout}{r.stderr}'
    conn = f.conn()
    titles = [t[0] for t in conn.execute(f"SELECT title FROM items WHERE date='{day}'")]
    conn.close()
    assert len(titles) == 1 and aihot_item['title'] in titles[0], f'应换成重做后的条目：{titles}'


def t21_failed_fetch_blocks_publish(f):
    """抓取失败（failed）→ build 与 post 必须非零退出且**零写入**；不得靠操作者停手。"""
    f.migrate()
    f.seed_raw('2026-12-05', '候选条目', 'https://example.com/a', status='selected')
    f.seed_item('2026-12-05', '候选条目', 'https://example.com/a', raw_id=1)
    f.mark_fetched('2026-12-05', 'IT桔子', 'failed', 'merger: HTTP 500')
    before = (f.index.read_bytes(), (f.archive / 'index.html').read_bytes())
    r = run([BUILD, 'build', '--date', '2026-12-05'], f.env)
    assert r.returncode != 0, '抓取失败时 build 必须非零退出'
    assert '抓取' in (r.stdout + r.stderr), f'报错应说明是抓取状态问题：{r.stdout}'
    after = (f.index.read_bytes(), (f.archive / 'index.html').read_bytes())
    assert before == after, '闸门不过时目标文件必须 byte-unchanged（零写入）'
    assert not (f.archive / '2026-12-05.html').exists(), '闸门不过时不应生成当天归档'
    r = run([BUILD, 'post', '--date', '2026-12-05'], f.env)
    assert r.returncode != 0, '抓取失败时 post 也必须非零退出'
    assert 'DealHOT' not in r.stdout, 'post 闸门不过时不得输出任何 post 正文'


def t22_partial_allowed_fetch_can_publish(f):
    """抓取有端点失败但操作者显式接受（partial_allowed）→ 允许发布，并在统计里标出来。"""
    f.migrate()
    f.seed_raw('2026-12-05', '候选条目', 'https://example.com/a', status='selected')
    f.seed_item('2026-12-05', '候选条目', 'https://example.com/a', raw_id=1)
    f.mark_fetched('2026-12-05', 'IT桔子', 'partial_allowed', 'merger: HTTP 500')
    r = run([BUILD, 'build', '--date', '2026-12-05'], f.env)
    assert r.returncode == 0, f'显式接受部分结果后应可发布：{r.stdout}{r.stderr}'
    assert 'partial_allowed' in r.stdout, f'统计里应标出抓取状态：{r.stdout}'
    assert (f.archive / '2026-12-05.html').exists(), '当天归档应生成'


def t23_unknown_fetch_status_blocks_publish(f):
    """完全没有抓取状态记录（unknown）→ 拒绝发布（不是「有就查、没有就放过」）。"""
    f.migrate()
    conn = f.conn()
    conn.execute(
        "INSERT INTO items (date, t, src, cat, regions, score, title, url, sum, why,"
        " ma_cap, tags, commit_sha, raw_id) VALUES"
        " ('2026-12-05','12月5日','IT桔子','minority','[\"中国\"]',88,'标题',"
        "'https://example.com/a','摘要内容示例，长度足够通过字段闸门校验。',"
        "'推荐理由内容示例文本','','[]','seed',NULL)")
    conn.commit()
    conn.close()
    r = run([BUILD, 'build', '--date', '2026-12-05'], f.env)
    assert r.returncode != 0, '没有抓取状态记录时必须拒绝发布'
    assert 'unknown' in (r.stdout + r.stderr), f'报错应说明是 unknown：{r.stdout}'


def t24_seed_raw_requires_date_and_items_key(f):
    """seed-raw / screen 的 --date 必须是真参数：
    - 不传 --date → argparse 非零退出（不再声称「默认今天」却 TypeError）
    - seed 文件缺 items 键 → 非零退出（不再假成功）
    - insert_candidates 只吞唯一键冲突：event_date=None 这类 NOT NULL 错误必须暴露"""
    f.migrate()
    r = run([PIPE, 'seed-raw', '--file', str(f.tmp / 'x.json')], f.env)
    assert r.returncode != 0, 'seed-raw 不传 --date 应非零退出'
    r = run([PIPE, 'screen'], f.env)
    assert r.returncode != 0, 'screen 不传 --date 应非零退出'
    bad = write_json(f.tmp / 'noitems.json', {'date': '2026-07-24'})
    r = run([PIPE, 'seed-raw', '--date', '2026-07-24', '--file', bad], f.env)
    assert r.returncode != 0, '种子文件缺 items 键应非零退出'
    # insert_candidates 的吞错边界：唯一键冲突 → 当「已存在」；其他完整性错误 → 必须报错
    snippet = (
        "import sys; sys.path.insert(0, %r)\n"
        "import pipeline\n"
        "row = dict(source='AIHOT', source_id='x1', url='https://example.com/x',\n"
        "           event_date=None, published_at='', title='标题', summary='摘要',\n"
        "           category='产品', score=80, round_name='', amount='', parties='',\n"
        "           content_hash='h1', event_hash='e1', subject='', raw_json='{}')\n"
        "try:\n"
        "    pipeline.insert_candidates([row])\n"
        "    print('NO_ERROR')\n"
        "except RuntimeError as e:\n"
        "    print('RAISED')\n" % str(REPO / 'scripts'))
    r = subprocess.run([sys.executable, '-c', snippet], env=f.env,
                       capture_output=True, text=True)
    assert 'RAISED' in r.stdout, f'event_date=None 这类完整性错误必须报错，不能假成功：{r.stdout}{r.stderr}'
    snippet2 = snippet.replace("event_date=None", "event_date='2026-07-24'")
    r2 = subprocess.run([sys.executable, '-c', snippet2], env=f.env,
                        capture_output=True, text=True)
    assert 'NO_ERROR' in r2.stdout, f'正常写入不应报错：{r2.stdout}{r2.stderr}'
    # 同一行再插一次 → 唯一键冲突 → 当「已存在」，不报错
    r3 = subprocess.run([sys.executable, '-c', snippet2], env=f.env,
                        capture_output=True, text=True)
    assert 'NO_ERROR' in r3.stdout, f'唯一键冲突应被当「已存在」吞掉：{r3.stdout}{r3.stderr}'




def t25_delivery_samples_exist(f):
    """交付声明里提到的样稿文件必须真的存在（防止「说交了其实没交」）。"""
    for name in ('2026-07-24', '2026-07-25', '2026-07-26', '2026-07-27',
                 '2026-12-04', '2026-12-05', '2026-11-13'):
        p_json = REPO / 'samples' / f'{name}.json'
        p_page = REPO / 'samples' / 'pages' / f'{name}.html'
        assert p_json.exists(), f'缺样稿输入 {p_json}'
        assert p_page.exists(), f'缺样稿页面 {p_page}'
        payload = json.loads(p_json.read_text())
        assert payload.get('items'), f'{name}.json 没有条目'
        assert payload['items'][0].get('url'), f'{name}.json 第一条没有 url'
    for name in ('2026-07-24', '2026-07-25', '2026-07-26', '2026-07-27',
                 '2026-12-04', '2026-12-05'):
        assert (REPO / 'samples' / 'seed' / f'{name}.json').exists(), f'缺种子文件 {name}.json'


def t26_stale_complete_cannot_mask_a_failed_retry(f):
    """旧 complete 不能掩盖本次失败：命令开始即写 running，失败即 failed。
    复现路径（@Detong 2026-12-05）：import-aihot 成功过一次 → 同日再 import 一个坏文件失败
    → 状态若仍是旧的 complete，build 就会放行。"""
    f.migrate()
    day = '2026-12-05'
    good = write_json(f.tmp / 'good.json', {'items': [
        {'id': 'a1', 'title': '标题一', 'summary': '摘要', 'source': '测试', 'url': 'https://example.com/a',
         'publishedAt': '2026-12-05T01:00:00Z', 'category': '产品', 'score': 80}]})
    r = run([PIPE, 'import-aihot', '--date', day, '--file', good], f.env)
    assert r.returncode == 0, f'第一次 import 应成功：{r.stdout}{r.stderr}'
    conn = f.conn()
    st = conn.execute("SELECT status FROM fetch_status WHERE date=? AND source='AIHOT'", (day,)).fetchone()
    conn.close()
    assert st and st[0] == 'complete', f'成功后状态应为 complete：{st}'
    # 同日再跑一个坏文件 → 必须失败，且状态不能还停在 complete
    bad = f.tmp / 'bad.json'
    bad.write_text('[{"id": "a2", "title": "截断的 JSON')
    r = run([PIPE, 'import-aihot', '--date', day, '--file', bad], f.env)
    assert r.returncode != 0, '坏文件必须非零退出'
    conn = f.conn()
    st = conn.execute("SELECT status FROM fetch_status WHERE date=? AND source='AIHOT'", (day,)).fetchone()
    conn.close()
    assert st and st[0] != 'complete', f'失败后不得保留旧的 complete：{st}'
    assert st and st[0] in ('failed', 'running'), f'失败后状态应是 failed/running：{st}'
    # 闸门必须因此拒绝发布
    f.seed_raw(day, '候选条目', 'https://example.com/b', status='selected')
    f.seed_item(day, '候选条目', 'https://example.com/b', raw_id=1)
    r = run([BUILD, 'build', '--date', day], f.env)
    assert r.returncode != 0, '上一次成功过不代表这次可以发布'


def t27_token_failure_is_never_partial(f):
    """token 全失 = 当天没有任何 IT桔子 覆盖 → 不允许 partial，一律 rc=5 + failed。"""
    f.migrate()
    env = dict(f.env)
    env['DEALHOT_ITJUZI_ENV'] = str(f.tmp / 'nonexistent.env')
    env['ITJUZI_APPID'] = ''
    env['ITJUZI_APPKEY'] = ''
    r = run([PIPE, 'fetch', '--date', '2026-12-05', '--allow-partial'], env)
    assert r.returncode == 5, f'token 失败必须 rc=5（哪怕给了 --allow-partial）：rc={r.returncode}'
    conn = f.conn()
    st = conn.execute("SELECT status FROM fetch_status WHERE date='2026-12-05' AND source='IT桔子'").fetchone()
    conn.close()
    assert st and st[0] == 'failed', f'token 失败的状态应是 failed：{st}'


def t28_running_status_blocks_publish(f):
    """抓取进行中（running）时不得发布 —— 状态没落定就放行等于没闸门。"""
    f.migrate()
    f.seed_raw('2026-12-05', '候选条目', 'https://example.com/a', status='selected')
    f.seed_item('2026-12-05', '候选条目', 'https://example.com/a', raw_id=1)
    f.mark_fetched('2026-12-05', 'IT桔子', 'running', '进行中（未完成）')
    r = run([BUILD, 'build', '--date', '2026-12-05'], f.env)
    assert r.returncode != 0, 'running 状态必须拒绝发布'
    assert 'running' in (r.stdout + r.stderr), f'报错应说明是 running：{r.stdout}'


def t29_stats_report_date_level_status(f):
    """stats 必须报告**当日**两个来源的抓取状态（last_fetch_errors 是全局的，可能来自另一天）。"""
    f.migrate()
    day = '2026-12-05'
    f.mark_fetched(day, 'IT桔子', 'complete', '12 条候选')
    f.mark_fetched(day, 'AIHOT', 'partial_allowed', 'merger: HTTP 500')
    r = run([PIPE, 'stats', '--date', day, '--json'], f.env)
    assert r.returncode == 0, f'stats 应成功：{r.stdout}{r.stderr}'
    payload = json.loads(r.stdout)
    fs = payload.get('fetch_status') or {}
    assert set(fs) == {'IT桔子', 'AIHOT'}, f'stats --json 应含两个来源的当日状态：{fs}'
    assert fs['IT桔子']['status'] == 'complete', fs
    assert fs['AIHOT']['status'] == 'partial_allowed', fs
    assert 'merger' in fs['AIHOT']['detail'], fs
    r = run([PIPE, 'stats', '--date', day], f.env)
    assert '当日抓取状态' in r.stdout, f'人类可读输出也要显示当日状态：{r.stdout}'
    assert 'partial_allowed' in r.stdout, r.stdout



def t30_import_aihot_rejects_bad_payloads(f):
    """import-aihot 的输入层必须 fail-closed：
    - 顶层是错误对象（{"error": "rate limited"}）→ 拒绝，不能当成「今天 0 条」
    - 条目缺 publishedAt → 拒绝，**不得用运行日期顶替**（那条就没有真实事件日期）
    - 任一条坏 → 整批非零、0 条新增、状态 failed（旧的 complete 立刻失效）"""
    f.migrate()
    day = '2026-12-05'
    # 先成功一次，让 AIHOT 状态是 complete
    good = write_json(f.tmp / 'good.json', {'items': [
        {'id': 'a1', 'title': '标题一', 'summary': '摘要', 'source': '测试',
         'url': 'https://example.com/a', 'publishedAt': '2026-12-05T01:00:00Z',
         'category': '产品', 'score': 80}]})
    r = run([PIPE, 'import-aihot', '--date', day, '--file', good], f.env)
    assert r.returncode == 0, f'第一次应成功：{r.stdout}{r.stderr}'
    # 顶层错误对象
    err = write_json(f.tmp / 'err.json', {'error': 'rate limited'})
    r = run([PIPE, 'import-aihot', '--date', day, '--file', err], f.env)
    assert r.returncode != 0, '错误对象必须非零退出'
    assert 'items' in (r.stdout + r.stderr), f'报错应说明顶层要有 items：{r.stdout}'
    # 缺 publishedAt
    notime = write_json(f.tmp / 'notime.json', [
        {'id': 'a2', 'title': '缺时间的条目', 'summary': '摘要', 'source': '测试',
         'url': 'https://example.com/b', 'category': '产品', 'score': 80}])
    r = run([PIPE, 'import-aihot', '--date', day, '--file', notime], f.env)
    assert r.returncode != 0, '缺 publishedAt 必须非零退出'
    assert 'publishedAt' in (r.stdout + r.stderr), f'报错应点名 publishedAt：{r.stdout}'
    # 状态必须已失效，且没有新增候选
    conn = f.conn()
    st = conn.execute("SELECT status FROM fetch_status WHERE date=? AND source='AIHOT'", (day,)).fetchone()
    n = conn.execute("SELECT COUNT(*) FROM raw_candidates WHERE source='AIHOT' AND event_date=?", (day,)).fetchone()[0]
    conn.close()
    assert st and st[0] == 'failed', f'失败后状态应是 failed：{st}'
    assert n == 1, f'坏批次不得写入新候选（应仍是 1 条）：{n}'


def t31_seed_raw_checks_payload_date(f):
    """seed-raw 必须核对 payload.date 与 --date 逐字相等：
    否则会把别的日期的条目改记成这一天（@Detong 2026-12-05）。"""
    f.migrate()
    p = write_json(f.tmp / 'seed.json', {
        'date': '2026-07-24',
        'items': [{'source': 'AIHOT', 'source_id': 'x1', 'title': '标题',
                   'url': 'https://example.com/x', 'summary': '摘要',
                   'category': '产品', 'score': 80}]})
    r = run([PIPE, 'seed-raw', '--date', '2026-07-25', '--file', p], f.env)
    assert r.returncode != 0, '日期不一致必须非零退出'
    conn = f.conn()
    n = conn.execute("SELECT COUNT(*) FROM raw_candidates WHERE event_date='2026-07-25'").fetchone()[0]
    st = conn.execute("SELECT status FROM fetch_status WHERE date='2026-07-25' AND source='AIHOT'").fetchone()
    conn.close()
    assert n == 0, f'日期不符时不得写入候选：{n}'
    assert st and st[0] == 'failed', f'状态应是 failed：{st}'
    # 日期一致时正常写入
    r = run([PIPE, 'seed-raw', '--date', '2026-07-24', '--file', p], f.env)
    assert r.returncode == 0, f'日期一致应成功：{r.stdout}{r.stderr}'


def t32_seed_raw_empty_items_is_explicit_declaration(f):
    """空 items 是「该日该来源确实没有候选」的**显式声明** → 允许，但状态记 archived。"""
    f.migrate()
    p = write_json(f.tmp / 'empty.json', {'date': '2026-07-26', 'note': '该日无单条候选', 'items': []})
    r = run([PIPE, 'seed-raw', '--date', '2026-07-26', '--file', p], f.env)
    assert r.returncode == 0, f'空 items 应允许：{r.stdout}{r.stderr}'
    conn = f.conn()
    st = conn.execute("SELECT status, detail FROM fetch_status WHERE date='2026-07-26' AND source='AIHOT'").fetchone()
    conn.close()
    assert st and st[0] == 'archived', f'空声明的状态应是 archived：{st}'




def t33_seed_raw_rejects_bad_items_and_dates(f):
    """seed-raw 的输入层：非空 items 里任一条坏 → 整批拒；只有 items:[] 才是合法空声明；
    payload.date 必须是**真实存在**的日期（2026-99-99 不该被正则放过）。"""
    f.migrate()
    bad = write_json(f.tmp / 'bad.json', {
        'date': '2026-07-24',
        'items': [{'source': 'AIHOT', 'source_id': 'x1', 'title': '坏种子', 'url': 'not-a-url'}]})
    r = run([PIPE, 'seed-raw', '--date', '2026-07-24', '--file', bad], f.env)
    assert r.returncode != 0, '非空文件里的坏条目必须整批拒（不能当「显式空声明」）'
    conn = f.conn()
    n = conn.execute("SELECT COUNT(*) FROM raw_candidates WHERE event_date='2026-07-24'").fetchone()[0]
    st = conn.execute("SELECT status FROM fetch_status WHERE date='2026-07-24' AND source='AIHOT'").fetchone()
    conn.close()
    assert n == 0, f'坏批次不得写入候选：{n}'
    assert st and st[0] == 'failed', f'状态应是 failed：{st}'
    # 不存在的日期
    bad2 = write_json(f.tmp / 'baddate.json', {'date': '2026-99-99', 'items': []})
    r = run([PIPE, 'seed-raw', '--date', '2026-07-24', '--file', bad2], f.env)
    assert r.returncode != 0, '不存在的日期必须被拒'
    assert '日期' in (r.stdout + r.stderr), f'报错应说明日期非法：{r.stdout}'



def t34_bigtech_misclassification_blocked(f):
    """bigtech 只能给大厂：医疗健康 / 企业服务（法律 SaaS 之类）的条目被归到 bigtech → 拒绝发布。
    闸门按 items.raw_id 联动 raw_candidates.category 判定。"""
    f.migrate()
    for industry, title in (('医疗健康', '某医疗 SaaS 完成 B 轮融资'),
                            ('企业服务', '某法律 SaaS 完成 A 轮融资')):
        day = '2026-12-05'
        f.seed_selected_item(day, title, f'https://example.com/{industry}',
                             cat='bigtech', category=industry)
        r = run([BUILD, 'build', '--date', day], f.env)
        assert r.returncode != 0, f'{industry} 的条目归到 bigtech 必须被拒'
        assert 'bigtech' in (r.stdout + r.stderr), f'报错应点名 bigtech 错分：{r.stdout}'
        conn = f.conn()
        conn.execute("DELETE FROM items WHERE date=?", (day,))
        conn.commit()
        conn.close()
    # 对照组：先进制造 的条目归 bigtech 是允许的
    f.seed_selected_item('2026-12-05', '某硬科技公司完成 B 轮融资',
                         'https://example.com/ok', cat='bigtech', category='先进制造')
    r = run([BUILD, 'build', '--date', '2026-12-05'], f.env)
    assert r.returncode == 0, f'大厂/硬科技归 bigtech 应放行：{r.stdout}{r.stderr}'


TESTS = [
    ('整批原子拒绝', t1_batch_atomic_reject),
    ('raw 引用校验', t2_raw_link_validation),
    ('7 日对称去重', t3_dedupe_symmetric),
    ('旧 fetch 入口禁用', t4_old_fetch_disabled),
    ('校验失败零写入', t5_zero_write_on_failure),
    ('replace 原子性', t6_replace_atomic),
    ('why 全链路', t7_why_in_all_outputs),
    ('UTC→北京时间', t8_utc_to_beijing),
    ('批内重复被拒', t9_in_batch_duplicate_rejected),
    ('replace 范围完整性', t10_replace_range_integrity),
    ('post 也走闸门', t11_post_respects_gate),
    ('archive-only 不动主页', t12_archive_only_keeps_homepage),
    ('node 真语法检查', t13_node_syntax_check),
    ('空批次被拒', t14_empty_batch_rejected),
    ('闸门拦 url 重复与缺 raw', t15_gate_blocks_url_dup_and_missing_raw),
    ('抓取不完整默认失败', t16_partial_fetch_is_not_success),
    ('AIHOT 解析器 fail-closed', t14_aihot_parser_fail_closed),
    ('AIHOT fetch 对 curl 非零退出 fail-closed', t15_aihot_fetch_curl_fail_closed),
    ('回归：正样本零错误', t17_regression_positive_samples),
    ('回归：反样本必被拦下', t18_regression_negative_samples),
    ('回归：重做样稿零错误', t19_regression_redo_samples_pass),
    ('零 raw_candidates 库的重做路径', t20_redo_from_zero_raw_candidates),
    ('抓取失败阻塞发布', t21_failed_fetch_blocks_publish),
    ('显式接受部分结果可发布', t22_partial_allowed_fetch_can_publish),
    ('抓取状态 unknown 阻塞发布', t23_unknown_fetch_status_blocks_publish),
    ('seed-raw/screen 的 date 必填与完整性错误', t24_seed_raw_requires_date_and_items_key),
    ('交付样稿文件确实存在', t25_delivery_samples_exist),
    ('旧 complete 不能掩盖本次失败', t26_stale_complete_cannot_mask_a_failed_retry),
    ('token 失败不算 partial', t27_token_failure_is_never_partial),
    ('running 状态阻塞发布', t28_running_status_blocks_publish),
    ('stats 报告当日抓取状态', t29_stats_report_date_level_status),
    ('import-aihot 输入层 fail-closed', t30_import_aihot_rejects_bad_payloads),
    ('seed-raw 核对 payload.date', t31_seed_raw_checks_payload_date),
    ('seed-raw 空 items 是显式声明', t32_seed_raw_empty_items_is_explicit_declaration),
    ('seed-raw 拒绝坏条目与假日期', t33_seed_raw_rejects_bad_items_and_dates),
    ('bigtech 错分被拦（医疗/法律 SaaS）', t34_bigtech_misclassification_blocked),
]


def main():
    failed = 0
    for name, fn in TESTS:
        f = Fixture()
        try:
            fn(f)
            print(f'  ✓ {name}')
        except AssertionError as e:
            failed += 1
            print(f'  ✗ {name}: {e}')
        except Exception as e:
            failed += 1
            print(f'  ✗ {name}: 异常 {type(e).__name__}: {e}')
        finally:
            f.cleanup()
    print(f'\n{len(TESTS) - failed}/{len(TESTS)} passed')
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(main())
