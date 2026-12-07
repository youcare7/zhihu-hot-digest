# GitHub Copilot 协作入口

本仓库的协作约束统一维护在根目录 [AGENTS.md](../AGENTS.md)，开始工作前必须完整阅读。本入口不复制产品样式、配额数字或历史版本结论，避免多份守则 drift。

## 开发边界

- 先检查当前代码、测试与远端状态，再做最小范围修改；不随手重构或格式化无关文件。
- 保留 `QuotaGuard`、原子写入、安全转义、前端路由和深读发布门等既有防线。
- 数据库负责持久状态与知识关系，对象存储负责发布快照；公开前端不直接依赖数据库。
- 独立话题时间轴已移除，深读卡片内时间轴必须保留；不得恢复旧 `#timeline` 页面或导航。
- 从最新 `main` 建分支，经 PR 且当前提交的三组 CI 全部通过后才能合并与部署；不得直推 `main` 或重写公开历史。

## 验证命令

```bash
# 与 CI 一致：逐文件独立进程运行，不能用 unittest discover 替代
for f in tests/test_*.py; do python "$f" || exit 1; done

python database-phase1/tests/test_phase1.py
python database-phase2/tests/test_phase2.py
npm run test:frontend
node --test cloudfunctions/zhihu-digest-sync/test.js cloudfunctions/zhihu-digest-mirror-sync/test.js
```

生产部署后另运行 `python scripts/verify_live.py`，须实际达到 19/19；模拟数据、兜底内容或历史成功记录不能替代当次验收。

## 交接

说明当前分支、修改文件、真实测试结果与环境限制。未执行的检查明确写“未运行”，不得把计划、固定基线或 mock 结果描述为生产事实。
