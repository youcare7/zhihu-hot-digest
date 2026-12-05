# 热榜深潜简报：第一期数据库结构与迁移计划

> 状态（2026-12-06）：第一期三个迁移版本已在测试库和生产库执行并逐表回读。生产 CloudRun 已配置 PostgreSQL 状态影子写入，服务端使用 CloudBase 官方 PostgREST RPC；对象存储和静态 JSON 发布链路不变。数据库验收行的写入、回读、匿名拒绝、事务回滚及精确清理已通过；实际早晚定时任务的持续运行仍需按运行记录观察。**未回填历史。**

## 1. 架构边界

```text
CloudRun 生成流程                对象存储 / 静态镜像
  │ 生成候选与判定                       │
  ├─→ PostgreSQL 保存状态                ├─→ 继续提供 current.json / data.js
  │       ▲                              │
  │       │ 受保护的内部回报              │
云函数上传 / 镜像验证 ────────────────────┘
```

- 本期 PostgreSQL 保存审计和状态，不直接拖慢公开页面；后续搜索抓取与主题时间轴使用独立的数据模型。
- JSON 快照仍是前端读取格式，现有镜像结构不变。
- 数据库不可用时保留上一份可用快照；不能因数据库故障把网站数据清空。
- 数据库 URL 只允许出现在 CloudRun / 云函数的服务端环境变量中。

## 2. 九张业务表

本地直连迁移器设计使用 `digest.schema_migrations`；当前 CloudBase 测试实例统一以官方迁移历史记录版本、SHA-256 和应用时间，不创建或依赖这张本地账本。

### V001：抓取与运行

| 表 | 关键字段 | 用途 |
|---|---|---|
| `crawl_runs` | `captured_at`、`capture_time_precision`、原始 JSON、哈希、`is_demo/is_fallback/is_curated` | 保存完整抓取响应或历史归档，不用物理删除来“清洗” |
| `raw_hot_items` | `crawl_run_id + position` 唯一、原始 rank、标题、URL、问题 ID、条目 JSON、缺失字段 | 保留每次抓取的原始条目；历史没有的热度不补造 |
| `pipeline_runs` | 定时/手动、daily/enrichOnly、运行状态、`final_outcome`、跳过原因、配额前后值 | 区分任务执行成功、复用旧版、未发布和失败 |

`captured_at` 是真实抓取时间，`brief_date` 是本地简报日期。历史回填无法知道真实抓取时间，因此为 `NULL`，不是导入时间。

### V002：候选与 AI 尝试

| 表 | 关键字段 | 用途 |
|---|---|---|
| `generation_candidates` | 候选 JSON、哈希、新旧覆盖分、成功条数、榜单签名、`guard_stats`、接受/拒绝/复用、原因、冷却秒数 | 防劣化丢弃的候选也留下证据 |
| `ai_tasks` | 任务类型、幂等键、单依赖、配额阶段、状态 | 对应主生成、富化、核验等现有环节 |
| `ai_task_attempts` | 尝试次数、模型、prompt 版本、输入输出引用与哈希、配额、错误、耗时 | 复盘每次真实模型调用，不重复扣同一幂等任务 |

建议的原因代码包括：`quota_exhausted`、`zero_success`、`quality_regression`、`coverage_regression`、`curated_cache`、`hot_list_unchanged`、`generation_error`、`cache_reused`、`upload_failed`、`mirror_mismatch`。字段使用受格式约束的文本，后续可以增加新原因而不必改枚举。

### V003：上传、镜像与回滚

| 表 | 关键字段 | 用途 |
|---|---|---|
| `publish_snapshots` | 候选版本、内容哈希、发布清单、对象键、上传/验证时间、当前指针 | 一份可审计的发布产物 |
| `publication_events` | candidate/upload/origin_verify/mirror_verify/current_pointer/rollback、成功/跳过/失败、原因、操作者 | 追加式发布审计日志 |
| `mirror_verifications` | 定时窗口、目标站、期望/实际 SHA-256 或 MD5、逐文件结果、状态 | 即使字节没变化，也证明本次镜像同步执行并验证 |

只有 `verified` 快照可以设置 `is_current`，数据库约束保证最多一个当前指针。实际内容回滚仍需重新上传所选快照并验证镜像，不能只改数据库指针。

## 3. 一次定时任务应该留下什么

### 候选被防劣化门拒绝

```text
pipeline_runs.status = succeeded
pipeline_runs.final_outcome = reused
generation_candidates.decision = rejected
generation_candidates.skip_reason_code = coverage_regression
generation_candidates.old_coverage / new_coverage = 实际值
generation_candidates.guard_stats = 实际判定数据
publish_snapshots = 无新行，current.json 继续指向旧内容
```

### 候选通过、上传失败

```text
generation_candidates.decision = accepted
publish_snapshots.status = failed
publication_events：upload/started → upload/failed
pipeline_runs.final_outcome = failed
```

### 内容没有变化但镜像执行成功

```text
mirror_verifications.status = verified
expected_md5 = actual_md5
checked_files = 每个实际检查的文件及结果
scheduled_for = 本次定时窗口
```

这正好补上本次验收的缺口：相同 MD5 不再只是“无法区分是否执行”，而是有一行独立的云端验证记录。

## 4. 已完成的本地代码接入点

1. `app.py::_scheduled_digest_job`
   - 开始时创建带 UUID 关联 ID 的 `pipeline_runs`，并保存触发来源、计划时间与配额。
   - `/jobs/daily/result` 返回 `run_id`、结构化生成结果和原始富化报告。
   - 生成结束只写 `final_outcome=pending`；上传函数实际回报后才改为 `published` 或 `failed`。

2. `app.py::_background_refresh`
   - 新鲜缓存、人工快照、榜单未变、零成功、质量/覆盖劣化、异常和成功分支均产出 `RefreshOutcome`。
   - 候选 JSON、SHA-256、新旧覆盖分、成功条数、榜单签名、原因和冷却秒数写入 `generation_candidates`。
   - 补富化改变内容时另存最终候选；未改变时记录 `cache_reused` 或真实富化停止原因。

3. `cloudfunctions/zhihu-digest-sync/index.js`
   - 每个对象键上传后记录成功；失败时记录具体对象键和已上传清单。
   - 保存实际上传清单，不把“函数返回 ok”直接等同于所有对象都已验证。
   - 状态接口失败不会阻断或回滚业务上传，返回 `state_reported/state_errors`。

4. `cloudfunctions/zhihu-digest-mirror-sync/index.js`
   - `summary + published + checked + 逐文件哈希/HTTP 状态/重试次数` 通过受保护接口持久化。
   - `main` 接收触发来源和计划时间；无变化同步也写独立验证行，失败同样回报。
   - 无对应快照时保存明确的 `unmatched` 诊断，不补造候选或历史验证。

数据库写入通过受保护的内部接口与服务端模块完成，不向前端暴露连接信息。CI 使用内存实现，不访问真实数据库。

## 5. 历史归档回填

当前本地副本的真实 dry-run 结果：

- 11 份归档、110 条；
- 2 份人工整理快照；
- 0 份 demo、0 份 fallback；
- 11 份历史发布快照记录；
- **0 条历史镜像验证记录**，因为过去没有持久化证据，不能补造。

每日归档脚本只保留固定字段，因此 `punch/lou/vote/quotes/crosscheck/gap_link/item_generated_at/heat` 等缺失信息只记录在 `missing_fields` 和清单中，不能恢复。人工整理数据保留并标记 `publication_eligible=false`。

## 6. 本地文件与命令

```text
migrations/V001__ingest_and_runs.sql
migrations/V002__candidates_and_ai.sql
migrations/V003__publication_and_mirror.sql
migrate.py
backfill_archives.py
tests/test_phase1.py
ADR-001-phase1-postgresql-state.md
```

离线检查，不需要数据库驱动：

```bash
python migrate.py --check-files
python -m unittest discover -s tests -v
python backfill_archives.py --output ../verification/archive-backfill-plan.json
```

真实数据库操作需要单独安装 `requirements.txt`，并由操作者设置服务端环境变量。以下命令仅在未来明确批准的目标实例上执行：

```bash
python migrate.py --status
python migrate.py --apply
python backfill_archives.py --apply
```

默认状态检查和 dry-run 不会写业务表。`--apply` 才会改变数据库；密码不出现在命令行或项目文件中。

## 7. 上线与迁移顺序

1. 评审并通过 ADR；真正接入仓库时同步修改“零数据库”相关工程约束。
2. 在 CloudBase 控制台确认目标 PostgreSQL 实例、版本、网络与最小权限账号；不在生产库试跑。
3. 在测试实例运行 `migrate.py --status`，再显式 `--apply`。
4. 先部署“只写数据库、不从数据库读取”的影子模式；JSON 发布链路保持原样。
5. 验证正常发布、候选拒绝、上传失败、镜像无变化四种场景。
6. 对现有归档运行 dry-run，核对数量与哈希后再回填。
7. 至少观察一个完整的早晚定时周期，再考虑让其他模块读取数据库。
8. 后续单独迁移配额账本和主题结构，不与第一期同时切换。

## 8. 验收查询

```sql
SELECT
  pr.id, pr.trigger_source, pr.status, pr.final_outcome,
  gc.decision, gc.skip_reason_code, gc.old_coverage, gc.new_coverage,
  ps.status AS publish_status,
  mv.status AS mirror_status, mv.expected_md5, mv.actual_md5
FROM digest.pipeline_runs pr
LEFT JOIN digest.generation_candidates gc ON gc.pipeline_run_id = pr.id
LEFT JOIN digest.publish_snapshots ps ON ps.pipeline_run_id = pr.id
LEFT JOIN digest.mirror_verifications mv ON mv.snapshot_id = ps.id
ORDER BY pr.created_at DESC
LIMIT 20;
```

发布失败审计：

```sql
SELECT pipeline_run_id, snapshot_id, stage, outcome, reason_code, reason_detail, created_at
FROM digest.publication_events
WHERE outcome IN ('skipped', 'failed')
ORDER BY created_at DESC;
```

## 9. 回滚

- **应用回滚**：关闭数据库双写，恢复现有文件状态与 JSON 发布；表保留但不再读写。
- **内容回滚**：选择已验证快照，重新发布对象存储和静态镜像，完成逐字节验证后再更新当前指针。
- **迁移回滚**：第一期只新增表，不提供破坏性 `DROP`；生产环境如需变更，使用新的前向迁移，不直接删表。
- **回填回滚**：按 `crawl_runs.import_key` 精确定位本批导入，在确认无线上引用后通过受控迁移处理，不能按日期批量误删真实抓取数据。

## 10. 已验收能力与剩余边界

- 个人版测试库与生产库均已通过 CloudBase 官方迁移通道执行第一期三个版本；云端以官方迁移历史为账本，不重放已应用 SQL。
- 测试库已用明确标记的合成记录完成拒绝候选、上传失败、重复上传关联和镜像哈希不变的读写验收；含引号、中文与注入样式的文本原样往返，测试行按 UUID 精确清理。合成回报没有执行真实对象上传或镜像 HTTP 请求。
- `verification/cloudbase_mcp_sql.py` 使用操作者本机设备登录，**仅是迁移和验收通道，不是 CloudRun 生产传输**。生产使用服务端 API Key 调用受控 RPC，不持有本机设备会话。
- 生产已配置状态影子写入；RPC 隔离验收已验证读写、匿名 401、危险语句拒绝、失败事务回滚和验收行清理。早晚定时任务的持续写入需通过后续真实运行记录观察，不把部署成功等同于定时任务已运行。
- 未回填历史。第二期已增加搜索抓取批次、原始搜索结果、主题归并、事件、观点及来源关系；审计表与搜索知识库保持分层。
