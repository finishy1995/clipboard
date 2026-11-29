# Memory

Memory 是一个运行在私人服务器上的个人记忆库，遵循“先记住，再理解”：
记录路径最短，原始内容不可变、长期保留。设计依据见
《Storage-First 笔记存储与异步理解系统 项目计划书》；当前版本是其中
“记住核心”的 MVP。

## MVP 功能

- 每条记录由两块组成：**文字块**（纯文本，最多 200 KB）和**文件块**
  （0–20 个任意格式文件，单个最大 100 MB）。两者至少一项非空，不做排版或图文混排。
- 网页输入区：写文字，点“添加文件”、粘贴或拖入文件，点击“存入 Memory”或
  Ctrl／⌘＋回车保存。文件分 8 MB 分片上传，断网后重试会从已接收的位置续传。
- “写今日日记”按 `static/index.html` 中的 `<template id="diary-template">` 填入
  文字块；`{{date}}`、`{{weekday}}` 自动替换，`{{cursor}}` 为光标位置。已添加的文件保留。
- “快速拍照上传”用后置摄像头拍一张照片（最长边 1280 px 的 JPEG），并与当前文字一起立即保存。
- 置顶／取消置顶；列表先显示置顶记录，再按记录时间倒序显示，最多 100 条。
- 搜索文字和文件名：多个关键词须全部命中，命中处高亮。
- 图片文件显示缩略图，点击后全屏查看（支持缩放和拖动）；其他文件显示名称、大小和下载链接。
- 记录不可编辑、不可删除；置顶是唯一会变化的状态。
- PWA：可安装到主屏幕，离线时只显示应用外壳，不缓存任何用户内容。

本版不做：任何可选 worker（理解、冷热分层、备份 worker、连接器、每日回顾）、NAS、App、CLI。

## 架构

- `app/main.py`：FastAPI 应用工厂、错误映射、静态资源。
- `app/filestore.py`：热层文件。先写 `.tmp`，边写边算 sha256，fsync 后原子 rename 到
  `/data/hot/files/{分片}/{分片}/{fileId}`。
- `app/services/uploads.py`：分片上传会话。
- `app/services/ingest.py`：唯一写入路径。文件和 MongoDB 元数据都提交成功后才返回成功；
  支持 `Idempotency-Key`。
- `app/services/documents.py`：列表、搜索、时间线、置顶。
- `scripts/migrate_v51.py`：从 v51 的 `entries` 集合一次性迁移。

MongoDB 集合：`documents`（记录）、`files`（文件元数据）、`upload_sessions`（上传会话）。
文件字节只存在磁盘上，不存进 MongoDB。

## REST API

完整接口文档在服务的 `/docs`（OpenAPI）。设置 `API_TOKENS` 后，所有 `/api/*`
都需要 `Authorization: Bearer <token>`；网页第一次请求时会提示输入一次 Token。

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/ingest` | 记录一条。JSON `{content, fileIds, capturedAt?}` 或 multipart `content` + `files` |
| `POST /api/uploads` | 创建分片上传会话 `{filename, size, mimeType}` |
| `HEAD /api/uploads/{id}` | 通过 `Upload-Offset` 响应头查询已接收字节数 |
| `PATCH /api/uploads/{id}` | 追加分片，需要 `Upload-Offset` 请求头 |
| `POST /api/uploads/{id}/complete` | 校验并提交文件，返回 `fileId` |
| `DELETE /api/uploads/{id}` | 取消未完成的上传 |
| `GET /api/documents?q=&limit=` | 列表与搜索 |
| `GET /api/documents/{id}` | 单条记录 |
| `PATCH /api/documents/{id}/pin` | `{pinned: true/false}` |
| `GET /api/timeline?date=YYYY-MM-DD` | 某一天（`TIMEZONE`，默认 Asia/Shanghai）的记录 |
| `GET /api/files/{id}/content[?download=1]` | 读取文件，支持 Range |
| `GET /health`、`GET /api/health/storage` | 健康检查（无需 Token） |

示例：

```sh
curl -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: cli-$(date +%s)" \
  -F content='会议纪要' -F files=@slides.pdf -F files=@photo.jpg \
  https://memory.example.org/api/ingest
```

错误统一返回 `{"error": "..."}`。数据库不可用时返回 503，磁盘写满时返回 507，
都不会返回假成功。重试时带上同一个 `Idempotency-Key` 只会产生一条记录。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONGO_URI` | 必填 | 包含数据库名，例如 `mongodb://user:pass@mongodb:27017/memory` |
| `HOT_ROOT` | `/data/hot/files` | 热层文件目录 |
| `MAX_FILE_MB` | `100` | 单个文件上限 |
| `MAX_FILES_PER_ENTRY` | `20` | 每条记录的文件数上限 |
| `UPLOAD_SESSION_TTL_HOURS` | `24` | 过期的上传会话和未挂到记录的文件会在启动和新建上传时清理 |
| `API_TOKENS` | 空 | 逗号分隔；为空时不鉴权（生产环境前面有 Cloudflare） |
| `TIMEZONE` | `Asia/Shanghai` | 时间线按此时区划分日期 |
| `HOT_DISK_MIN_FREE_MB` | `1024` | `/api/health/storage` 中 `lowSpace` 的阈值 |

## 管理

```sh
docker compose up -d --build
docker compose ps
docker compose logs -f
docker compose down
```

数据保存在 Docker 数据卷 `lan-clipboard-8016-data` 中：新文件在 `/data/hot/files`，
v51 的旧附件仍在 `/data/uploads`（迁移只读取，不修改）。不要执行
`docker compose down -v`，也不要删除这个数据卷。应用只运行一个 uvicorn worker。

`.secrets/memory.env` 保存专用账号的 `MONGO_URI`；应用通过外部网络 `mongodb-shared`
连接 `mongodb:27017`。

## 从 v51 迁移

迁移把旧 `entries` 集合转换为新的 `documents` / `files`：文字作为文字块；图片和附件
按原顺序进入文件块（图片在文字中的位置不再保留）；待办拼成纯文本，每项一行
`- [Stage n] 内容`。置顶状态、创建时间（作为 `capturedAt`）都会保留，旧数字 ID
记在 `legacy.id` 中。文件是复制进热层，旧集合和 `/data/uploads` 保持原样。

```sh
docker compose exec clipboard python scripts/migrate_v51.py --dry-run
docker compose exec clipboard python scripts/migrate_v51.py --report /data/migrate-v51.json
```

报告包含条目数、文件数、字节数，以及缺失文件、sha256 不一致和大小不一致的清单；
有任何问题时退出码为 1。脚本可以重复执行，已迁移的条目会跳过。

回退：旧 `entries` 集合和 `/data/uploads` 没有被改动，可以直接用旧镜像启动 v51；
但切换后新增的记录只存在于 `documents` / `files` 中。

## 备份

用户 cron 每天 **03:25（Asia/Shanghai）** 运行 `scripts/backup_memory.py`：短暂停止
Memory 后，成套备份 `memory` 数据库（`memory.archive.gz`）和文件目录 `hot/`、
`uploads/`（`files.tar.gz`），写入 SHA256 清单后再恢复应用。最近 7 天的备份默认保存在
项目目录下的 `backups/memory-daily/`（已被 git 和 Docker 构建忽略），可用
`--backup-dir` 或环境变量 `MEMORY_BACKUP_DIR` 改到其他位置。

## 测试

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest                              # 单元测试，使用 mongomock，不需要数据库
.venv/bin/pytest --cov                        # 覆盖率
TEST_MONGO_URI=mongodb://127.0.0.1:27017 .venv/bin/pytest -m integration   # 真实 MongoDB，随机库，结束后删除
BASE_URL=http://127.0.0.1:8016 PLAYWRIGHT_MODULE=/path/to/playwright node tests/browser_smoke_test.cjs
```

浏览器冒烟测试会写入数据，只能对隔离的测试实例运行。它覆盖文字＋多文件保存、
分片上传、大图预览、日记模板、置顶、搜索、快速拍照（Chromium 虚拟摄像头）和
393 px 宽视口；不代表 iOS Safari 或 Android 真机验证。

## 手机与 PWA

页面适配 iPhone、iPad 和安卓手机，支持安全区域、动态视口和独立窗口。Safari 中通过
“分享 → 添加到主屏幕”安装；Chrome 中通过菜单中的“安装应用”或“添加到主屏幕”安装。
修改页面外壳、manifest 或图标时，需要按 `PROJECT_HANDOFF.md` 递增缓存版本。

## memory1 独立实例（已停用）

`compose.memory1.yaml` 只用于恢复已停用的 `memory1-8019` 实例，不随本版本更新，
也不作为日常部署步骤。请勿对其执行 `down -v`。
