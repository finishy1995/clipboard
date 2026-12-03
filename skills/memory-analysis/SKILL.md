---
name: memory-analysis
description: 整理私人 Memory 服务的当前记录，按需提问、处理网页回答并积累私有学习证据。适用于批量补整理、手动运行和接入 cron 的每日整理任务。
---

# Memory 批量整理

运行本目录的 `scripts/run.py`。先用 `--dry-run` 查看待整理数量和批次。执行生产整理时移除该选项。

```sh
python3 scripts/run.py --env-file /path/to/clipboard/.secrets/memory.env --dry-run
```

脚本默认连接本机 `http://127.0.0.1:8016`，使用 `ASSISTANT_API_TOKENS` 中的第一个有效凭据，可从环境变量或 `--env-file` 读取。正式运行需要具有提问与私有笔记接口的 Memory v0.6.0 或兼容版本。

先处理网页上已提交的回答，写回来源版本的搜索整理，并将回答明确支持的习惯、偏好或速记用法保存为私有证据。然后读取最新证据，参考适用范围与样本计数。用 `section=all` 的 `analyzed` 扫描全部分页，把未整理版本分成每批十条，最后一批可以不足十条。

每批正文和 JPEG、PNG、WebP 图片是已登录 Codex CLI 的推理输入。脚本校验结果和版本，写入搜索字段及必要的思考或提问，再回读确认。问题出现在网页待回答区。私有笔记保留在服务端，只供助手读取。失败项会记入统计，后续批次继续，下次运行按 API 状态重试。

cron 可以直接运行同一脚本。请使用 Python、脚本、私有配置和 `--codex-bin` 的绝对路径。自动化只将 Memory 助手凭据用于服务 API。讨论或排查问题时，报告批次数量、完成数量及失败原因，避免在日志中输出记录原文或凭据。
