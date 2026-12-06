# 回滚与生产切换手册（dealhot 新链路）

配套分支：**只有 `fix/dealhot-raw-candidates-pipeline`**（流水线 + 闸门 + SKILL + 回归测试）。
早先的 `hotfix/skill-aihot-v1-2026-11-13`（AIHOT 地址）与 `docs/dealhot-sop-2026-11-13`（口径写错）**已删除** ——
前者内容被 SKILL.md 全文取代，两个分支都改 SKILL.md 会互相冲突，合一个就够。
本文档只讲**怎么回滚**和**验收通过后怎么切生产**，顺序不可颠倒。

## 1. Schema 迁移的回滚

`python3 scripts/pipeline.py migrate` 只做两件**纯增量**的事：

| 动作 | 影响 |
|---|---|
| `CREATE TABLE IF NOT EXISTS raw_candidates (...)` | 新增表，不动已有表 |
| `ALTER TABLE items ADD COLUMN raw_id INTEGER` | 新增**可空**列，不改已有行 |

因此回滚也是纯减法：

```bash
# ① 先备份（务必）
cp dealhot.db "dealhot.db.bak.$(date +%Y%m%d-%H%M%S)"

# ② 回滚（SQLite ≥ 3.35 支持 DROP COLUMN；本机 3.51）
sqlite3 dealhot.db "DROP TABLE IF EXISTS raw_candidates;"
sqlite3 dealhot.db "ALTER TABLE items DROP COLUMN raw_id;"
```

- 校验：`SELECT COUNT(*) FROM items;` 应与迁移前一致，且 `PRAGMA table_info(items)` 里不再有 `raw_id`
- 若 SQLite < 3.35（无 DROP COLUMN）：直接用备份还原 `dealhot.db`，再重跑 migrate
- ⚠️ **候选不一定能重抓**：IT桔子按日期窗口能重抓，但 **AIHOT 公开 API 只有 7 天窗口** ——
  超过 7 天的 AIHOT 候选**重抓不回来**。所以**完整回滚 = 还原 DB 备份**，不是「删表重抓」

## 2. 发布回滚（页面层）

`build.py build` 只写三个文件：`index.html`、`archive/<date>.html`、`archive/index.html` → 都进 git，回滚就是 revert：

```bash
git revert <commit>          # 或 git revert --no-commit <commit> 后手工调整
git push origin main         # GitHub Pages 约 1 分钟重新发布
```

注意：**页面回滚不改 DB**；反过来若只回滚了 DB，必须重新 `build` 才能让页面与 DB 一致。

## 3. 生产切换 runbook（验收通过后按序执行）

### 3.1 合分支（先记回滚点）

**只合一个分支**：`fix/dealhot-raw-candidates-pipeline`。它已包含 AIHOT v1 的 SKILL.md 全文重写，
早先那个 `hotfix/skill-aihot-v1-2026-11-13`（同样改 SKILL.md）已被内容取代并删除 ——
两个分支都改 SKILL.md 会冲突，合一个就够。

**顺序很重要**（2026-12-05 @Detong 验收指出：原来「先在 main 上跑测试 → merge → 直接迁生产库」，
merge 之后、迁库之前没有再跑一次新分支的回归）：

```bash
# ① 在**分支**上先跑回归（此时还没动 main，也没动生产库）
git checkout fix/dealhot-raw-candidates-pipeline && git pull --ff-only origin fix/dealhot-raw-candidates-pipeline
python3 tests/run_tests.py                  # 分支回归（36 类场景）—— 不过就不往下走

# ② merge 冲突自检（merge-tree 里不应有冲突标记）
git checkout main && git pull --ff-only origin main
git merge-base main origin/fix/dealhot-raw-candidates-pipeline
git merge-tree $(git merge-base main origin/fix/dealhot-raw-candidates-pipeline) \
    main origin/fix/dealhot-raw-candidates-pipeline | grep -c '<<<<<<<'   # 期望 0

# ③ 记回滚点 → merge → **merge 之后再跑一次全量回归**
git rev-parse HEAD > /tmp/dealhot_cutover_rollback_point.txt   # 回滚点
git merge --no-ff fix/dealhot-raw-candidates-pipeline
python3 tests/run_tests.py                  # ← merge 后的 36 项必须再过一遍（合并可能带进冲突/覆盖）

# ④ 备份生产库 → migrate（此时**还没**动生产数据）
cp dealhot.db "dealhot.db.bak.pre-cutover.$(date +%Y%m%d-%H%M%S)"
python3 scripts/pipeline.py migrate        # 生产 DB 加表 + 加列（幂等）

# ⑤ 重做历史四天（见 §3.2）→ 四天 archive-only 重建 → **当日正常 build 验主页**
# ⑥ 全部验证通过后，**最后一步**才切 reminder / 日常 job（见 §3.3）
```

> ⚠️ **reminder / 日常 job 是最后一步**：在 §3.2、§3.3 全部跑通、主页验证过之前就切 job，
> 等于让日常发布直接跑在没验证过的链路上。
### 3.2 把 7/24–7/27 的旧数据换成重做后的 22 条

**用事务化的 `replace`，不要手写 DELETE** —— 中途失败会留下半迁移状态（旧行已删、新行没进）。

```bash
cp dealhot.db "dealhot.db.bak.pre-redo.$(date +%Y%m%d-%H%M%S)"

# ① 先把候选抓进 raw_candidates（不碰 items）
for D in 2026-07-24 2026-07-25 2026-07-26 2026-07-27; do
  python3 scripts/pipeline.py fetch --date $D
done

# ①-b 历史 AIHOT 条目要单独回填：AIHOT 接口只有 24h/7d 窗口、**无法回溯**，
#      7/24 那天的 4 条 AIHOT（FLUX 3 / Kimi K3 / OvisOCR2 / Runway Media Router）
#      只能来自 repo 历史归档页 —— seed-raw 把它们登记成**候选**，仍要过同一套闸门。
#      （不做这一步，② 的 replace 会因「raw candidate 不存在」整批拒绝 —— 这是设计行为）
for D in 2026-07-24 2026-07-25 2026-07-26 2026-07-27; do
  [ -f "samples/seed/$D.json" ] && python3 scripts/pipeline.py seed-raw --date $D --file "samples/seed/$D.json"
done

# ② 一次事务替换（先整批校验 → 通过后 DELETE 旧 + INSERT 新；失败整批回滚、旧数据不动）
python3 scripts/pipeline.py replace --from 2026-07-24 --to 2026-07-27 --min-items 3 \
  --files samples/2026-07-24.json,samples/2026-07-25.json,samples/2026-07-26.json,samples/2026-07-27.json

# ③ 重新渲染四天 —— 必须用 --archive-only：**历史日的 build 不能改主页**
#    （否则主页 header / 今日导读会退回 2026-07-27，线上首页日期倒退）
for D in 2026-07-24 2026-07-25 2026-07-26 2026-07-27; do
  python3 scripts/pipeline.py stats --date $D
  python3 scripts/build.py build   --date $D --archive-only
done

# ④ 主页：走 §3.2.1 的 A / B 二选一 —— A 在下一个未发布日期手工跑一次完整新链路再切 reminder，
#    B 本次只验证归档、主页留旧版、下一次 fire 首次生产验证
```

- **样稿里的 raw 引用是稳定键**（`raw_source` + `raw_source_id` = IT桔子 event_id / AIHOT item id），
  重新 fetch 后 id 可能变，稳定键不会 → 不用改样稿
- **零 raw_candidates 的库能不能落地这四天**：能 —— 但必须按 ①（fetch）+ ①-b（seed-raw）两步把候选铺好，
  否则 `replace` 会整批拒绝（2026-12-05 在生产库副本上实测过：跳过 ①-b 时 4 条 AIHOT 条目报
  「raw candidate 不存在」，**0 条落库、旧数据原样不动**，闸门行为正确）
- 这会改变 `archive/2026-07-2*.html` 与主页：那四天从 21/25 条变成 **22 条（7/5/4/6）**（旧内容是「最新 20 条」被重复写了四天 + 1 条日报聚合）
- `build` 的零写入保证：校验不过就退出，三个目标文件 byte-unchanged
- 完成后 `git add -A && git commit -m "dealhot 7/24-7/27 重做（精选 22 条）" && git push origin main`

### 3.2.1 主页验证：cutover 的 A / B 二选一（**必须显式选一个，不能默认**）

四天重做只动 `archive/2026-07-2*.html`。**主页要不要在这次切换里重建，是两件事**，取决于
「已有旧链路当日 items（`raw_id` 为空）在新闸门下能不能正常 build」：

> ⚠️ **旧链路写的 items 没有 `raw_id`** → 新链路的「raw 证据闸门」会把它们判为
> 「绕过 raw→精选→published」而拒绝发布。所以**不能**拿一个已经有旧条目的日期直接跑新 build
> 来验证主页（例如切换当天如果已经有旧链路发的当天条目，那一天的新 build 会以 raw 证据闸门失败退出）。

**A（推荐）—— 在下一个**还没发布**的日期，手工完整跑一次新日常链路，成功后再切 reminder**

```bash
# ① D 必须**人工指定**，而且是**北京时区日历上的那天**：
#    ⚠️ 不要用 `date -v+1d` 之类去猜 —— 那是本机 PST 的日历，不是北京日历；
#       而且**未来日期源站还没披露**，fetch 只会得到 0 条，端到端根本验证不了。
D=2026-12-06                        # ← 人工指定
date -j -f '%Y-%m-%d' "$D" '+%Y-%m-%d %A'          # macOS 核日历：2026-12-06 Sunday
TZ=Asia/Shanghai date '+当前北京时间 %F %T (UTC%z)'   # 现在几点了（北京时间）
python3 -c "import sqlite3;print('DB 该日 items:', sqlite3.connect('dealhot.db').execute(\"select count(*) from items where date='$D'\").fetchone()[0])"
#   → 必须是 0（该日还没被旧链路发布过）；不为 0 就换一天

# ② 跑的时候选「该日候选已经攒够」的时机（例如当天晚些时候）：
#    刚过 08:10 时当天候选很少，24h 窗口里可能只有几条，验证不出东西。
python3 scripts/pipeline.py fetch --date $D
python3 fetch_aihot.py 24 --mode=both --json > /tmp/aihot.json
python3 scripts/pipeline.py import-aihot --date $D --file /tmp/aihot.json
python3 scripts/pipeline.py screen --date $D --verbose --json /tmp/screen.json
#   → 人工从 screen 幸存里挑 3–5 条（IT桔子）+ 3–5 条（AIHOT），逐条写 sum/why，写成 samples/<D>.json
python3 scripts/pipeline.py accept --date $D --file samples/$D.json
python3 scripts/pipeline.py stats --date $D
python3 scripts/build.py build --date $D          # 主页 + 当天归档 + 往期索引
python3 scripts/build.py post --date $D > /tmp/post.txt   # 看看 post 文本长什么样
#   ↑ 以上全部成功（build rc=0、闸门通过、post 正常出文本）之后，才去改 reminder（§3.3）
```

A 的含义：**这次切换就完成一次真实的端到端验证**，reminder 指向的是一条已经跑通过的链路。

⚠️ **候选不足就不算 A 方案成功**（2026-12-06 @Detong 强调）：12/07 早上到 08:10 时，
当天候选可能还没攒够（`screen` 幸存只有个位数甚至 0 条）。这种情况下：
**不得凑数**（不得把旧数据或边缘候选塞进去）、**不得把「少候选/空候选」当成 A 方案成功**、
**不得切常态 reminder 文案** —— 保持 CUTOVER-PENDING，改到一个**候选已攒够的明确时点**
再手工完成 A 方案。reminder 在这段期间保持 CUTOVER-PENDING 安全文案（禁止旧 8 步）。

**B —— 本次只验证归档，主页留在旧版，下一次 fire 是首次生产验证**

- §3.2 的四天重做 + `archive-only` 重建照做，但**不跑**当天的正常 build，主页继续是旧版；
- 在 §3.3 里记一行：「主页的新链路首次验证 = 下一次 fire；失败则按 §3.5 回滚」；
- 代价：reminder 切过去之后，第一次生产日才发现问题 → 必须准备好回滚路径（DB 备份 + revert 点已在 §1/§3.1 备好）。

> 我建议 **A**：reminder 是最后一步，而 A 让「reminder 之前」就已经有一次成功的生产验证，
> 与「reminder 最后」不冲突 —— A 只是把验证提前到切换之前的一次手工运行。

### 3.3 切日常 job（**整个切换的最后一步**）

⚠️ **这一步必须放在最后**：§3.1（merge + merge 后回归）、§3.2（四天重做 + archive-only 重建）、
§3.3 之前的「当日正常 build 验主页」全部通过之前，不要动 reminder —— 否则日常发布会直接跑在没验证过的链路上。

reminder 里的每日流程换成（**多了 screen 硬筛这一段**）：

```
pipeline.py fetch → fetch_aihot.py 24 --mode=both → pipeline.py import-aihot
→ pipeline.py screen（硬筛 + 去重预检）→ 人工精选写 JSON → pipeline.py accept
→ pipeline.py stats → build.py build → build.py post → 发 #dealhot → 回报 #all → reminder ack
```

reminder 文案改成「先读 SKILL.md，再执行上面的命令链」（旧文案指向已删除的
`scripts/build.py fetch` 入口，跑会直接报错退出）：

```bash
raft reminder update --id 4d2c06ea-7f01-47b6-9465-3f6f58c05f84 --revision <rev> \
  --text "先读 SKILL.md，按 §1 的命令链执行：fetch → import-aihot → screen → accept → build → post；跑完 ack。"
```

⚠️ **必须 accept 才能 build**：`fetch` 只落 raw_candidates；当天没有 accept 的条目时，`build` 会以「当日没有任何条目」退出 2（这是设计，不是 bug）。

⚠️ **主页由这一步重建**：日常 job 的 `build`（不带 `--archive-only`）会用**当天日期**从 DB 重新渲染整个主页 ——
此时 DB 里已是重做后的 7/24–7/27 条目，主页头部日期 = 当天，不会倒退。
**绝不能**用历史日期的 build 去重建主页（那会把头部日期退回 7/27）。

### 3.4 回滚

⚠️ **代码回滚必须撤掉「回滚点之后的全部 main 提交」，不只是 merge commit 那个**
（2026-12-06 @Detong 指出）：merge 之后还会再落「四天历史页重建」这类提交
（本次是 `b461257`），只 revert merge 会把新格式的历史页留在仓库里、与还原后的 DB 对不上。

**本次 cutover 的历史与逆序回滚序列**（已在临时分支上实跑：撤完后与回滚点 `62a3b9e` **完全一致**）：

```
62a3b9e（回滚点 = 12/06 日常发布）
  └ d31b1ac  chore: 生产库备份文件不进版本库
  └ 3fdfafc  merge: dealhot 新链路            ← 用 -m 1 撤
  └ b461257  dealhot 7/24-7/27 重做（22 条）   ← 必须**先撤**（它在 merge 之后）
```

**执行口径必须是「动态枚举 + 逆序全撤」，不能写死提交号** —— 修复本身还会继续产生提交
（例如本文档这次改动就又落一笔），fire 之前若再有提交也必须排在最前一起撤：

```bash
ROLLBACK_POINT=$(cat /tmp/dealhot_cutover_rollback_point.txt)   # 62a3b9e
# ① 先看清要撤哪些（first-parent，按新→旧；merge 提交在列表里，撤时要带 -m 1）
git rev-list --first-parent "$ROLLBACK_POINT"..HEAD | while read c; do
  printf '  %s %s\n' "$c" "$(git log -1 --format=%s "$c")"
done
# ② 逆序全撤（新→旧；merge 用 -m 1）
MERGES=$(git rev-list --merges --first-parent "$ROLLBACK_POINT"..HEAD)
for c in $(git rev-list --first-parent "$ROLLBACK_POINT"..HEAD); do
  if echo "$MERGES" | grep -qx "$c"; then git revert --no-edit -m 1 "$c"
  else                                            git revert --no-edit "$c"; fi
done
git push origin main
cp dealhot.db.bak.pre-cutover.20261205-162046 dealhot.db    # ③ 还原生产库
# ④ 把 reminder 文案换回旧链路描述（cutover 期间它被临时改成 CUTOVER-PENDING 安全文案）
```

**验证过**：在 `f7e612b` 这个 HEAD 上按上面的动态规则撤完后，`git diff --quiet 62a3b9e` 成立
（与回滚点**完全一致**，包括这份 ROLLBACK 文档自己的提交也被撤掉）。
写死三个提交号的写法会漏掉它 —— 那正是 @Detong 2026-12-06 指出的尾项。

| 层 | 动作 |
|---|---|
| 页面 | `git revert <commit> && git push origin main`（**每个**回滚点之后的提交都要撤） |
| 数据 | 用 `dealhot.db.bak.*` 还原，再重新 build |
| 代码 | 逆序 revert 回滚点之后的全部 main 提交（含 merge：`git revert -m 1 <merge commit>`），push 后再按 §1 回滚 schema |
| 提醒 | 回滚后把 `#4d2c06ea` 的文案换回**旧链路**描述；出问题时按老步骤跑 |

### 3.5 旧日期为什么不能直接重建（不是 bug）

`publish_gate` 现在要求正式条目**有 raw 溯源**（`raw_id` → 同日候选 → `status='selected'`）。
旧链路写进生产的条目**没有 raw_id**，所以：

- 用新链路重建**旧日期**会被闸门拦下（实测旧数据 86 项拦截）→ 这是预期行为
- 已提交的 `archive/<旧日期>.html` **不需要重建**，它们在 git 里
- 确需重建某个旧日期 → 必须用新链路重新抓取 + 重新精选（`pipeline.py fetch` → `accept` → `build --archive-only`）

## 4. 切前检查清单（每项都要实测跑一遍）

- [ ] `python3 tests/run_tests.py` → **36/36 passed**（分支上跑一次，merge 后再跑一次）
- [ ] `python3 scripts/pipeline.py migrate` 跑两次，结果一致（幂等）
- [ ] `fetch` 之后 `items` 行数**不变**（只进 raw_candidates）
- [ ] `accept` 前后 `items` 行数差 = 精选条数；一条不合格时**整批 0 条落库**且退出码非 0
- [ ] `replace` 失败时区间行数不变（旧 84 行原样）；成功时一次替换完成
- [ ] `replace` 区间缺日期 / 日期重复 / 日期越界 / 某天空文件 → 拒绝且**不删任何旧数据**（生产禁用 --allow-missing）
- [ ] `accept` 空 items → 非零退出、0 条落库
- [ ] 批内重复（同 event_hash 的两条）→ 整批拒绝、0 条落库
- [ ] `post` 在坏数据上 → 非零退出且**不输出 post 正文**
- [ ] 缺 raw 证据（raw_id 为空 / 指向的候选不存在 / 状态不是 selected）的条目 → 闸门拦下
- [ ] 跨日 url / content_hash / event_hash 重复（标题不同）→ 闸门拦下
- [ ] `fetch` 端点异常 → 非零退出（rc=5），失败端点出现在 `stats` 的 last_fetch_errors
- [ ] 在**旧数据**上 `build` → exit 3 且**不写任何文件**（11/13 旧数据实测拦 61 项：首页 URL / 空 why /
      未解析轮次 / 批量同分，跨日重复 0 —— 旧数据的重复出现在更早的日期对之间，不在 11/13 自己身上）
- [ ] JS 结构校验失败时 `build` → exit 4 且三个目标文件 byte-unchanged
- [ ] 在样稿上 `build` → 闸门通过、JS check 三行 OK（node --check 通过）、Archive page items = 5
- [ ] 历史日 build 用 `--archive-only` → `index.html` byte-unchanged（主页日期不倒退）
- [ ] 切 job 后**第一次日常发布**（当天日期、不带 --archive-only）→ 主页重建，头部日期 = 当天，
      且主页里的 7/24–7/27 已是重做后的 22 条（7/5/4/6）
- [ ] `why` 同时出现在 `index.html` / `archive/<date>.html` / post 文本里
- [ ] `post` 文案里是「北京时间 (UTC+8)」，没有裸 `CST`
- [ ] `git status` 干净；`.secrets/` 未被 stage
