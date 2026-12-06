# 第二阶段：知乎搜索归档、主题时间轴与深读后端

本阶段面向队友的前端深读页提供**后端数据与 JSON 契约**，不包含页面实现。现有 `data.js`、`timeline.js` 和 `topic_timeline.json` 不变。

## 1. 数据流

```text
知乎站内搜索 Data 原始响应
  → search_ingests / raw_search_items（原始 JSON、哈希、真实抓取时间）
  → 精确问题／回答／URL 身份的确定性归并
  → topics / topic_events / event_sources
  → TokenHub Embedding（可选，1024 维）
  → topic_candidate_links（向量只产生 proposed，不自动合并）
  → Kimi 生成与证据审计
  → viewpoints / viewpoint_sources
  → 数据库组装 deep_read.v1 候选 JSON
  → Kimi 独立终审
  → 通过后才原子写入静态 JSON；失败保留旧文件
```

- 公开前端继续读取静态 JSON，不直接连接 PostgreSQL。
- `EditTime` 仅表示来源编辑时间，绝不能自动成为事件发生时间。
- 事件和观点不凑数量；无证据时摘要为空、来源数组为空或发布门拒绝。
- 测试数据必须带 `acceptance_only=true`，公开导出默认排除这些数据。

## 2. 云端迁移

- 测试环境：`zhihu-digest-test-d5d4b292a0fcfe`
- CloudBase 版本：`20261205000201`
- 名称：`phase_two_search_and_timeline`
- 本地源：`migrations/V001__search_and_timeline.sql`
- CloudBase 源：`../cloudbase/migrations/20261205000201_phase_two_search_and_timeline.sql`
- 两份 SQL 必须逐字节一致；云端以官方迁移历史为账本，不运行本地 `migrate.py --apply`。

| 表 | 用途 |
|---|---|
| `search_ingests` | 每次搜索的完整 Data 响应、查询、抓取时间、幂等键、哈希与验收标记 |
| `raw_search_items` | 每条搜索结果的完整原始 JSON、可选标准化字段、来源时间与可选向量 |
| `topics` | 主题标题、AI 总结、主／副论点、讨论入口及模型溯源 |
| `topic_events` | 同一主题下的事件；发生时间与精度分开保存 |
| `event_sources` | 事件与原始知乎来源之间的多对多证据关系 |
| `topic_candidate_links` | 确定性接受或向量／AI／人工待核验关联；向量候选不自动合并 |
| `viewpoints` | 主／副／A／B／其他观点，不设置凑数下限 |
| `viewpoint_sources` | 观点对应的原始来源、支持关系和摘录 |

`vector` 扩展版本为 0.8.2；向量列是 `vector(1024)`，允许 `NULL`。没有真实 Embedding 响应时，向量、模型名和输入哈希均为 `NULL`。

## 3. 后端模块

| 模块（位于 `backend/`） | 责任 |
|---|---|
| `topic_archive.py` | 原始搜索入库、幂等、确定性归并、向量候选、AI 结果入库 |
| `tokenhub_embedding.py` | `/v1/embeddings`、128 条批限制、2000 字符限制、1024 维响应校验 |
| `kimi_audit.py` | Kimi 生成／审计与独立终审；拒绝伪造事件键、来源 ID 和非法时间 |
| `deep_read.py` | 从数据库组装 `deep_read.v1`，过滤不安全 URL，原子写出普通验收产物 |
| `reviewed_export.py` | 最终发布门：只有终审 `pass` 且无阻断问题才替换 JSON |
| `search_integration.py` | 可选搜索归档钩子；归档异常不影响原生成链路 |

生产 CloudRun 通过 `backend/database_transport.py` 选择通道：配置 `DIGEST_DATABASE_URL` 时使用 `backend/cloudrun_sql.py` 的有界 PostgreSQL 连接池；否则使用 `backend/cloudbase_rdb.py` 的 CloudBase 官方 PostgREST RPC。当前生产采用 RPC，以 `CLOUDBASE_ENV_ID` 和服务端 `CLOUDBASE_APIKEY` 鉴权，只开放迁移中定义的受控查询／事务函数。本机 MCP 仍只用于迁移和管理验收，不是生产运行时依赖。

### CloudRun 生产接入边界

- `DIGEST_STATE_ENABLED=1` 开启第一期审计影子写入；`DIGEST_SEARCH_ARCHIVE_ENABLED=1` 独立开启搜索归档。两项均已在生产配置，公开页面仍只读 JSON，归档异常不影响知乎搜索响应。
- `DIGEST_DEEP_READ_ENABLED=1`、`DIGEST_DEEP_READ_MAX_TOPICS=1`：Kimi 密钥已配置在服务端，真实隔离验收和生产审核均已执行。引文来源错配的候选会判为 `revise` 并阻止公开；只有 `pass` 才能进入发布产物，且须另行验证完整上传和公开 JSON。
- `DIGEST_SEARCH_EMBEDDING_ENABLED=1`：TokenHub 密钥已配置，真实 1024 维 Embedding 验收已通过，常规生产任务已开启自动向量化。可选直连时的连接池、超时与最小权限要求仍适用于 `DIGEST_DATABASE_URL`。
- 生产只保存服务端密钥，不写入仓库、日志或前端。数据库不可用时保留旧 JSON；回滚相应开关无需删表。
- 生产已依次执行 V001 与 `20261206000102`～`20261206000106`。不得重放或合并已应用的迁移；新变更只能新增前向迁移。

### 一条真实搜索的受控联调

工具：`../scripts/controlled_search.py`。默认只输出计划，不写文件、不联网、不访问数据库或模型：

```bash
# 在仓库根目录执行
python scripts/controlled_search.py --query "一个明确热点关键词" --count 3
```

确认已配置服务端 `ZHIHU_ACCESS_SECRET` 后，`--live` 才允许一次真实站内搜索；每次运行最多调用一次，无自动重试，并计入现有 `data/quota_ledger.json` 的 Search 日配额：

```bash
python scripts/controlled_search.py --query "一个明确热点关键词" --count 3 --live
```

完整 `Data` 响应先原子保存到 `../verification/controlled-search-capture.json`，再执行任何可选写库，所以数据库失败不会丢掉已抓取原文。真实响应中的未知字段原样保留。

如需写入测试库，必须另配 **`DIGEST_TEST_DATABASE_URL`**，并同时显式传入 `--write-test-db` 和固定测试环境 ID：

```bash
python scripts/controlled_search.py \
  --query "一个明确热点关键词" --count 3 --live \
  --write-test-db --test-env-id zhihu-digest-test-d5d4b292a0fcfe
```

工具不会回退使用生产 `DIGEST_DATABASE_URL`。写库后回读校验完整 Data、逐条原始 JSON、条目数及 `acceptance_only=true`；这些数据默认不进入公开导出。本工具不会自动清理真实联调数据、回填历史、调用 TokenHub／Kimi 或发布前端 JSON。CloudBase MCP 会把 JSON／JSONB 和布尔值序列化为字符串，回读时先解析 JSON，并把字符串 `true` 显式还原为布尔真，再做与直连通道相同的完整比较。

当前个人版共享测试实例的控制台显示内网地址为 `-`，外网 IPv4 与安全组入口不可用，因此本轮不构造或猜测直连 URL，也不重置数据库密码。没有直连入口时，可显式改用**仅限本机验收**的设备授权受管通道：

```bash
python scripts/controlled_search.py \
  --query "一个明确热点关键词" --count 3 --live \
  --write-test-db --use-test-mcp \
  --test-env-id zhihu-digest-test-d5d4b292a0fcfe
```

`--use-test-mcp` 必须与 `--write-test-db` 同时使用，仍固定校验测试环境并执行相同回读检查；它不需要 `DIGEST_TEST_DATABASE_URL`，但绝不能部署为 CloudRun 生产 transport。

本次真实验收使用关键词“人工智能”、返回 3 条，Search 网络调用恰好 1 次、模型调用 0 次。测试库 `ingest_id=7`，完整 Data 与逐条原始 JSON 回读一致，`stored_item_count=3`，`acceptance_only=true`，原始响应 SHA-256 为 `d4bd557ceebe64e1fb7dc102e9cb20b5657ffae94ff592278d8ec78712195b62`。首次数据库提交实际已成功，但 MCP 字符串类型导致回读误报；修正适配后仅基于已保存响应幂等回读，`deduplicated=true`，没有再次搜索或新增 ingest。若以后在提交后遇到同类校验中断，只运行 `python verification/resume_controlled_archive.py` 恢复已保存的归档校验，不要重新执行 `--live`。

## 4. 深读 JSON v1 字段契约

文件建议路径：`data/deep_read/<topic_key>.json`。实际发布必须经过 `ReviewedDeepReadExporter`。

```json
{
  "schema_version": "deep_read.v1",
  "topic": {
    "topic_key": "topic-...",
    "title": "主题标题",
    "normalized_title": "规范化标题"
  },
  "summary": "AI 总结，无内容时为空字符串",
  "main_claim": "主论点，无内容时为空字符串",
  "secondary_claim": "副论点，无内容时为空字符串",
  "events": [
    {
      "event_key": "event-...",
      "title": "事件标题",
      "summary": "事件极简摘要",
      "occurred_on": "2026-01-02",
      "occurred_at": null,
      "time_precision": "day",
      "sources": [
        {
          "raw_item_id": 11,
          "title": "知乎来源标题",
          "url": "https://www.zhihu.com/question/123/answer/456",
          "content_text": "来源原文或摘要",
          "question_id": "123",
          "answer_id": "456",
          "author_name": "作者",
          "vote_up_count": 42,
          "authority_level": "normal",
          "source_updated_at": null,
          "source_updated_on": null,
          "source_time_precision": "unknown",
          "captured_at": "真实抓取时间",
          "raw_payload_sha256": "64 位哈希",
          "relation": "primary",
          "evidence_note": "证据说明"
        }
      ]
    }
  ],
  "viewpoints": [
    {
      "viewpoint_key": "view-...",
      "label": "甲派",
      "claim": "这一派的主张",
      "stance": "a",
      "sources": []
    }
  ],
  "discussion": {
    "prompt": "讨论引导语",
    "url": null
  },
  "generated_at": "UTC ISO 时间",
  "provenance": {
    "storage": "cloudbase-postgresql",
    "topic_ai": {},
    "event_ai": {},
    "viewpoint_ai": {},
    "search_ingests": [],
    "final_review": {
      "decision": "pass",
      "issues": [],
      "provider": "moonshot-ai",
      "model": "实际配置模型",
      "prompt_version": "deep_read_final_review.v1",
      "input_sha256": "被审核候选 JSON 的 SHA-256",
      "usage": {},
      "reviewed_at": "实际审核完成时间"
    }
  }
}
```

### 时间规则

| `time_precision` | `occurred_on` | `occurred_at` | 含义 |
|---|---|---|---|
| `unknown` | `null` | `null` | 不知道事件发生时间；应排在已知日期之后 |
| `day` | 日期 | `null` | 只知道发生日期 |
| `minute` | 日期 | ISO 时间 | 精确到分钟 |
| `second` | 日期 | ISO 时间 | 精确到秒 |

`source_updated_*` 与 `source_time_precision` 只描述来源编辑时间。前端不要把它显示成事件发生时间。

### 前端展示建议的字段边界

- 时间轴按 `occurred_on ASC NULLS LAST, occurred_at ASC NULLS LAST` 排序；方向可另做展示切换，不改源数据。
- `sources[]` 是跳原帖与展示作者／正文的依据；`url=null` 时不可渲染成可点击链接。
- `viewpoints[]` 按数组顺序展示；没有观点时隐藏观点区块，不生成占位观点。
- `discussion.url=null` 时不显示外部讨论按钮；`discussion.prompt` 仍可用于页面讨论区。
- `provenance.final_review` 只记录终审证据，不代表人工审核。

## 5. 服务端配置

`.env.example` 只保存空密钥占位：

```text
TOKENHUB_API_KEY=
TOKENHUB_BASE_URL=https://tokenhub.tencentmaas.com/v1
TOKENHUB_EMBEDDING_MODEL=kinfra-text-embedding-0.6b
MOONSHOT_API_KEY=
MOONSHOT_BASE_URL=https://api.moonshot.cn/v1
MOONSHOT_MODEL=kimi-k3.1-pro
```

密钥只允许放在服务端环境。构造客户端不会联网；单元测试使用 mock 保证离线可重复，另行执行的真实 TokenHub／Kimi 验收会按实际调用计费，不得把两类结果混为一谈。

## 6. 验收与边界

- 测试库和生产库均已执行第二期迁移；生产版本为 `20261205000201`、`20261206000102`～`20261206000106`，不重放已应用 SQL。
- `verification/apply_phase2_migration.py` 默认只 plan，显式 `--apply` 才迁移固定测试库；生产通过 `apply_authorized_migrations.py --env production --stage phase2-all --apply` 应用经审核的迁移。
- `verification/accept_cloudbase_phase2.py` 用合成 UUID 数据验收原始字段、幂等、归并、时间、观点来源、公开过滤和原子 JSON，结束后精确清理。
- 生产搜索归档与运行审计已开启；真实 Kimi 输入分析、独立终审和 TokenHub 1024 维 Embedding 已完成隔离端到端验收，验收数据未发布到时间轴，未回填历史。
- 生产已对真实证据执行多轮 Kimi 审核；引文来源错配会判为 `revise` 并阻止公开，只有 `pass` 才能进入发布产物。正式自动 Embedding 已由 `DIGEST_SEARCH_EMBEDDING_ENABLED=1` 开启；终审失败不会覆盖上一份有效 JSON。离线导出会从同一批已通过记录重建索引与主题详情，避免容器重建后只恢复索引；公开状态仍以实时 JSON 和上传记录为准。
