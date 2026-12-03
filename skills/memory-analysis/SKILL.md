---
name: memory-analysis
description: 整理私人 Memory 服务中尚未分析的当前记录，生成搜索标签、别名、摘要和图片文字，必要时追加思考。适用于批量补整理、手动运行和接入 cron 的每日整理任务。
---

# Memory 批量整理

运行本目录的 `scripts/run.py`。先用 `--dry-run` 查看待整理数量和批次。执行生产整理时移除该选项。

```sh
python3 scripts/run.py --env-file /path/to/clipboard/.secrets/memory.env --dry-run
```

脚本默认连接本机 `http://127.0.0.1:8016`，使用 `ASSISTANT_API_TOKENS` 中的第一个有效凭据，可从环境变量或 `--env-file` 读取。已有的 `section=all` 列表返回当前版本的 `analyzed`。脚本扫描所有分页，跳过已整理版本，把未整理版本分成每批十条，最后一批可以不足十条。

正式运行需要登录过的 Codex CLI。每批正文和 JPEG、PNG、WebP 图片作为该次 Codex 推理输入。脚本校验结果和版本，写入搜索整理字段及必要的思考，再回读确认。失败的记录会记入本次统计，后续批次继续，命令以非零状态报告未完成部分。下次运行按 API 的最新状态重试。

cron 可以直接运行同一脚本。请使用 Python、脚本、私有配置和 `--codex-bin` 的绝对路径。自动化只将 Memory 助手凭据用于服务 API。讨论或排查问题时，报告批次数量、完成数量及失败原因，避免在日志中输出记录原文或凭据。
