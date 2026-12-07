# 热榜深潜

[![CI](https://github.com/youcare7/zhihu-hot-digest/actions/workflows/test.yml/badge.svg)](https://github.com/youcare7/zhihu-hot-digest/actions/workflows/test.yml)

> 持续运转的热榜深潜引擎：自动采集、证据绑定、独立终审、跨天归档。

每天两班云端任务生成知乎热点简报，PostgreSQL 留存原始搜索与审核关系，独立 Kimi 终审决定深读主题能否公开。读者用翻卡扫读，按需查看观点、证据缺口和知乎原回答；公开页面读取静态快照，不直接依赖数据库。

[在线体验](https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com/) · [合订本](https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com/#archive) · [宣传视频](https://github.com/youcare7/zhihu-hot-digest/releases/download/showcase-media/zhihu-hot-digest-promo.mp4) · [测试文档](./docs/testing.md) · [运维手册](./docs/ops.md)

## 评委 90 秒导览

1. **0–20 秒｜看真实热点。** 打开[今日首页](https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com/)，任选一张卡片，查看「真分歧／已共识／待验证」、双方出处和证据缺口，再沿链接回到知乎原回答。
2. **20–50 秒｜看审核如何阻断幻觉。** 打开任一卡片的深读，查看事件、观点及来源绑定。[公开审核索引](https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com/deep-read/timeline.json)只发布 `final_review.decision = "pass"` 的主题；引文错配、伪造来源 ID 或非法时间会判为 `revise`，保留旧快照而不是公开问题产物。[审核实现](./backend/kimi_audit.py) · [发布门](./backend/reviewed_export.py)
3. **50–90 秒｜看持续运行与工程证据。** 打开[合订本](https://zhihu-hot-digest-348140-5-1533039364.sh.run.tcloudbase.com/#archive)回看每日简报与每周回顾，再查看[数据库与审核契约](./database-phase2/README.md)、[测试说明](./docs/testing.md)和[持续集成](./.github/workflows/test.yml)。

| 不是一次性 Demo 的证据 | 可核验实现 |
| --- | --- |
| 云端双班自动运行 | 每天 09:12、20:12（Asia/Shanghai）触发生成，镜像同步另行验证，不依赖本机开机 |
| 持久化与公开读取分层 | PostgreSQL 保存原始响应、事件、观点、来源关系与审核记录；前端只读静态 JSON，数据库故障不清空既有简报 |
| 独立 Kimi 终审 | 输入分析、证据关系校验与终审分离，只有 `pass` 的整包产物才可公开 |
| 可重复验证 | 62 个 Python 测试文件、15 项数据库检查、前端行为测试、两个云函数测试及 19 项线上契约；以当前 CI 与实测结果为准 |

**边界**：AI 解读用于拆解争议结构和标注证据缺口，不替代原帖，也不对事实本身下终局裁决。

![桌面首页，热点标题与简短判断在左，编号卡片与翻页按钮在右](./docs/images/readme-card-desktop.png)

## 从翻卡到深读

```mermaid
flowchart LR
    A["翻卡 · 看标题和判断"] --> B["深读 · 对照观点和出处"]
    B --> C["核对 · 回到知乎原文"]
    A --> D["回看 · 合订本与每周回顾"]
    classDef action fill:#eff3ff,stroke:#173bd7,color:#102a9f;
    class A,B,C,D action;
```

以演示条目「原味鸡为何传下架？」为例。卡片先把问题摆出来：传闻和出餐效率、成本有关，还是与限时话题策略有关？打开深读，可以看到两种解释各自依据什么，以及还缺哪些资料，例如品牌方是否公开过销量、成本和菜单计划。

手机可以左右拖动卡组，桌面也可用方向键。「今日目录」可直接跳到一条热点。「合订本」按日期打开往期简报，「每周回顾」汇总近期讨论状态与争议话题。

## 产品与视觉设计

- **先扫读，再按需展开。** 首屏同时给出当前标题、一句判断和榜单位置。深读用全屏阅读层承载长内容，把观点和出处放在一起，退出后焦点回到打开深读的位置。
- **状态同时用颜色和文字表达。** 红色标记「真分歧」，蓝色标记「已共识」，黄色标记「待验证」。同一状态色贯穿首页卡片、深读和统计，状态名称始终随内容出现。
- **用瑞士风格组织版面。** 以醒目的大字、明确的网格和留白建立阅读顺序。桌面让标题和卡组并置，深读中两方观点可并排对照。手机把内容纵向展开，长标题和引用各有独立的阅读空间。
- **用交互反馈帮助定位。** 当前卡片始终显示榜单位置和翻阅进度，长页顶部保留阅读进度。按钮支持键盘焦点，页面响应系统的减少动态效果设置。

```mermaid
flowchart LR
    S["本次检索材料"] --> D["真分歧 · 两方观点与出处"]
    S --> C["已共识 · 材料中的共同判断"]
    S --> V["待验证 · 关键证据仍有缺口"]
    classDef dispute fill:#ffebee,stroke:#c32237,color:#98172a;
    classDef consensus fill:#edf2ff,stroke:#173bd7,color:#102a9f;
    classDef verify fill:#fff4cc,stroke:#ae7900,color:#654400;
    class D dispute;
    class C consensus;
    class V verify;
```

<img src="./docs/images/readme-deep-read-mobile.png" width="375" alt="手机深读页，双方观点向下排列，各自带有原文出处">

<sub>两张截图使用同一期演示数据。</sub>

## 一张热点卡片如何生成

```mermaid
flowchart LR
    A["知乎热榜"] --> B["知乎站内搜索"]
    B --> C["知乎直答生成结构化解读"]
    C --> D["校验状态、观点与候选出处"]
    D --> E["写入当日简报 JSON"]
    classDef data fill:#eff3ff,stroke:#173bd7,color:#102a9f;
    class E data;
```

1. **选题和找材料。** 读取知乎开放平台热榜，为入榜问题检索站内回答，把候选材料交给知乎直答生成背景、判断、观点和证据缺口。
2. **给结论标状态。** 「真分歧」表示材料里存在可以对照的两方观点。「已共识」描述本次检索材料中的共同判断。「待验证」用于材料不足或关键说法仍待核实的热点。
3. **把出处接回原文。** 模型用候选编号指向回答，程序从搜索结果回填实际链接并校验。默认要求真分歧的两方各绑定独立的知乎回答，无法绑定时降为「待验证」。
4. **按材料丰富呈现。** 锐评、站队、创作灵感和平台引证按条目已有内容展示。全网核验受配置和配额控制，默认关闭。卡片中的判断由 AI 基于本次材料整理，读者可沿出处继续核对。

## 前端、后端与归档

```mermaid
flowchart LR
    J["CloudBase 云函数"] --> B["Flask 生成任务"]
    B --> C["JSON 缓存与云存储"]
    C --> R["Flask 页面与数据接口"]
    C --> A["GitHub Actions 每日归档"]
    A --> W["每日快照、时间线索引、周报"]
    W --> R
    R --> F["浏览器 · 首页、合订本、每周回顾"]
    classDef storage fill:#fff4cc,stroke:#ae7900,color:#654400;
    classDef browser fill:#ffebee,stroke:#c32237,color:#98172a;
    class C,W storage;
    class F browser;
```

| 层 | 怎么实现 |
| --- | --- |
| **前端** | [HTML、CSS 和原生 JavaScript](./demo/index.html) 负责卡组、目录、深读和往期界面，从 `/data.js`、`/timeline.js` 和 `/weekly/data.js` 读取数据。文本和链接通过 DOM API 构建，服务端对脚本中的 JSON 作安全转义。 |
| **后端** | [Flask](./app.py) 提供页面与数据路由，[离线生成任务](./jobs/run_digest.py) 支持整批生成、增量更新和补齐字段。[后台富化与配额账本](./backend/) 负责控制上游预算，按条目补齐缺失内容。 |
| **缓存与降级** | 当日缓存按问题复用已生成条目。遇到限流、生成异常或刷新结果质量下降时，服务可继续提供旧缓存或标记过的兜底快照。缓存与归档使用 JSON 文件和原子写入。 |
| **归档与部署** | [Docker 镜像](./Dockerfile) 运行于 CloudBase 云托管。[云函数](./cloudfunctions/zhihu-digest-sync/) 触发生成任务并同步简报到云存储。[GitHub Actions](./.github/workflows/daily_archive.yml) 读取共享 JSON，构建 `data/archive/` 每日快照、时间线索引和每周回顾。 |

## 本地运行

### 预览前端

在仓库根目录使用 Node.js 20 启动本地前端预览：

```bash
npm run dev
```

打开 [http://127.0.0.1:7100](http://127.0.0.1:7100)，查看热点卡片、目录和深读。

### 启动 Flask 模拟模式

使用 Python 3.11 安装依赖。模拟模式使用示例数据，无需知乎密钥。

```bash
python -m pip install -r requirements.txt
MOCK_MODE=1 python app.py
```

在 Windows PowerShell 中，先执行 `$env:MOCK_MODE = "1"`，再运行 `python app.py`。服务默认监听 [http://127.0.0.1:5000](http://127.0.0.1:5000)。

### 配置、测试与部署

- **真实数据模式**通过环境变量 `ZHIHU_ACCESS_SECRET` 读取知乎开放平台密钥。其他配置见 [`.env.example`](./.env.example)。
- **前端测试**运行 `npm run test:frontend`。Python 测试、持续集成与冒烟检查见[测试文档](./docs/testing.md)。
- **部署和排障**见 [Dockerfile](./Dockerfile) 与[运维手册](./docs/ops.md)。

## 项目索引

| 目录 | 内容 |
| --- | --- |
| [`demo/`](./demo/) | 应用前端入口、静态资源与本地预览数据 |
| [`backend/`](./backend/)、[`core/`](./core/)、[`storage/`](./storage/) | 富化调度、配额账本、知乎客户端与文件存储 |
| [`jobs/`](./jobs/)、[`scripts/`](./scripts/)、[`data/`](./data/) | 离线生成、归档运维脚本与每日简报归档 |
| [`cloudfunctions/`](./cloudfunctions/)、[`database-phase1/`](./database-phase1/)、[`database-phase2/`](./database-phase2/) | 云端定时触发、镜像同步与 PostgreSQL 迁移脚本 |
| [`tests/`](./tests/) | 前后端检查与回归测试 |

## 数据归档与审核时间轴

- CloudBase PostgreSQL 保存运行审计、候选与跳过原因、上传和镜像验证，以及知乎搜索原始响应、主题事件、观点和来源关系。公开页面仍只读静态 JSON，数据库故障不清空或阻断原简报。
- 深读后端提供 `/deep-read/timeline.json`、`/deep-read/timeline.js` 和 `/deep-read/<topic_key>.json`。输入分析、入库、候选组装和独立终审分层处理，只有通过终审的整包产物才可发布。
- 生产已开启运行审计、搜索归档、Kimi 深读审核（单次最多 1 个候选）和自动向量化（`DIGEST_SEARCH_EMBEDDING_ENABLED=1`）；Kimi 与 TokenHub 密钥仅在服务端配置。引文来源错配的候选会判为 `revise` 并阻止公开，只有 `pass` 的主题才能发布；数据库通过记录、完整产物上传与公开 JSON 须分别核验。
- 生成任务每天 09:12、20:12 执行，镜像验证每天 09:30、20:30 执行，均为 Asia/Shanghai；云端运行不依赖本机开机。

## 测试与验收

测试规模：**62 个 Python 测试文件（逐文件独立运行）+ 15 项数据库配套检查 + 前端行为测试 + 两个云函数测试**。本地核心检查：

```bash
for f in tests/test_*.py; do python "$f" || echo "FAIL $f"; done
python database-phase1/tests/test_phase1.py
python database-phase2/tests/test_phase2.py
npm run test:frontend
node --test cloudfunctions/zhihu-digest-sync/test.js cloudfunctions/zhihu-digest-mirror-sync/test.js
```

测试说明见[测试文档](./docs/testing.md)。生产部署另需执行 `python scripts/verify_live.py`，检查真实公开站点的 19 项契约，包括逐条深读、独立时间轴入口移除、深读内时间轴保留与终审主题接口。

## 文档

| 文档 | 内容 |
| --- | --- |
| [产品说明计划书](./docs/产品说明计划书_v2.7修订版.md) | 产品定位、实现边界与固定基线复算 |
| [用户调研报告](./docs/research/survey-report-2026-12.html) | 27 份探索性反馈、样本边界与改进方向 |
| [测试文档](./docs/testing.md) | 本地测试、持续集成与线上验证说明 |
| [运维手册](./docs/ops.md) | 部署、环境变量、缓存、数据库开关与排障 |
| [第一期数据库设计](./database-phase1/README.md) | 运行审计、候选、上传与镜像验证 |
| [第二期数据库设计](./database-phase2/README.md) | 搜索归档、主题时间轴接口与审核契约 |
| [浏览器插件](./extension/README.md) | 知乎热榜求真印章的安装与离线数据更新 |

代码按 [MIT 许可证](./LICENSE) 发布。内容来源和判断依据见各条简报中的原文入口。