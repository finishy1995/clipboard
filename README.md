# Memory

运行在私人服务器上的个人记忆库，遵循“先记住，再理解”：记录路径最短，原始内容不可变、长期保留。
当前版本是《Storage-First 笔记存储与异步理解系统 项目计划书》中“记住核心”的 MVP（版本号见下文“版本号”）。
生产部署与回滚见 `PROJECT_HANDOFF.md`。

技术栈：Python 3.13、FastAPI + uvicorn（单 worker）、MongoDB（pymongo）、原生 HTML/CSS/JS（无构建步骤）、Docker Compose。

## 功能

- 每条记录 = **文字块**（纯文本，最多 200 KB）+ **文件块**（0–20 个任意格式文件，单个最大 100 MB），
  至少一项非空，不做排版或图文混排。
- 输入区可写文字，添加、粘贴或拖入文件，点“存入 Memory”或 Ctrl／⌘＋回车保存。
- 图片（JPEG、PNG、WebP、HEIC、AVIF，不含 GIF）默认在浏览器里压缩为最长边 1280 px 的 JPEG（质量 0.72），
  压缩会丢失 EXIF（拍摄时间、位置等）；压缩后反而更大或浏览器无法解码时保留原图。每张图片在“移除”左侧有“原图”勾选框，勾选后该图不做处理。
- 文件按 1 MB 分片上传，显示已传字节数和百分比；单个分片 30 秒超时，自动重试 5 次。网络断开导致失败时，
  网络恢复后自动继续。
- 草稿（文字、文件、上传进度、幂等 key）保存在浏览器 IndexedDB，刷新页面或 PWA 被系统关闭后会恢复，
  再点保存从服务器已收到的位置续传；超过 20 小时的上传进度会丢弃并重新上传（服务端 24 小时清理）。
- “写今日日记”按 `static/index.html` 中的 `<template id="diary-template">` 填入文字块：
  `{{date}}`、`{{weekday}}` 自动替换，`{{cursor}}` 为光标位置。
- “快速拍照上传”用后置摄像头拍一张 JPEG（最长边 1280 px），与当前文字一起立即保存。
- 列表先显示置顶记录，再按最后修改时间倒序（未编辑过的就是记录时间），最多 100 条；搜索文字和文件名，多个关键词须全部命中并高亮。
- PNG、JPEG、WebP、GIF、AVIF 显示缩略图，可全屏缩放拖动；其他文件显示名称、大小和下载链接。
- 每条记录有“编辑”按钮，可在卡片里直接修改文字（文件块不变），⌘／Ctrl＋回车保存。保存时不覆盖原内容，
  而是生成新版本，旧版本完整保留；文字没变时不生成版本。编辑后的记录排到最新栏最前，时间线仍按最初的记录时间归日期。
- 编辑过的记录多一个“历史”按钮，打开全屏页面查看所有版本的时间和文字。每个旧版本底部有不显眼的“恢复为此版本”，
  确认后用旧文字生成新版本，旧版本本身不变。全部版本永久保留。
- 记录不可删除；可变状态只有置顶和版本切换。未完成的上传和未挂到记录的文件 24 小时后清理。
- PWA：可安装到主屏幕，离线时只显示应用外壳，不缓存用户内容。

本版不做：理解、冷热分层、备份 worker、连接器、每日回顾等可选 worker，以及 NAS、App、CLI。

## 后续计划

- TODO：浏览器直传国内 S3 协议对象存储。服务端签发预签名 URL，浏览器分片直传对象存储，
  服务器再从 S3 拉取文件，经 `app/filestore.py` 写入热层，最后仍通过 `ingest` 提交记录，避免大文件经过 Cloudflare。

## 目录

| 文件 | 作用 |
| --- | --- |
| `app/main.py` | 应用工厂、错误映射（503/507）、静态资源与安全响应头 |
| `app/api/routes.py` | REST 路由，只做参数解析 |
| `app/services/ingest.py` | 唯一写入路径：新建记录、编辑与回滚生成新版本；文件与元数据都提交后才返回成功，支持 `Idempotency-Key` |
| `app/services/uploads.py` | 分片上传会话与过期清理 |
| `app/services/documents.py` | 列表、搜索、时间线、历史版本、置顶 |
| `app/filestore.py` | 热层文件：先写 `.tmp`、边写边算 sha256、fsync 后原子 rename |
| `app/db.py`、`app/config.py` | MongoDB 索引、环境变量 |
| `static/index.html` | 单页界面，包含全部 CSS 与 JavaScript |
| `static/manifest.webmanifest`、`static/service-worker.js` | PWA 配置与应用外壳缓存 |
| `scripts/migrate_v51.py` | 从 v51 `entries` 集合一次性迁移 |
| `scripts/backup_memory.py` | 宿主机上的成套备份（数据库 + 文件） |
| `tests/` | pytest 单元／集成测试与 Playwright 冒烟测试 |

数据：MongoDB `memory` 库的 `documents`（记录）、`files`（文件元数据）、`upload_sessions`（上传会话）；
文件字节只存在数据卷 `lan-clipboard-8016-data` 的 `/data/hot/files`，multipart 临时文件在 `/data/hot/spool`。
v51 遗留的 `entries` 集合和 `/data/uploads` 只供迁移和回退读取。

### 版本

`documents` 里每个文档是一条记录的一个版本，同一记录的版本共享 `rootId`（第一个版本的 `_id`，也是接口里的记录 `id`），
`version` 从 1 递增，`previousVersionId` 指向上一版本，回滚生成的版本另记 `restoredFromVersionId`。
`status` 为 `active`（当前版本）、`superseded`（历史版本）或 `pending`（切换中）；`revisedAt` 是列表排序时间。

- 部分唯一索引 `active_per_root`（`rootId`，仅 `status: 'active'`）保证每条记录只有一个当前版本；
  唯一索引 `root_version`（`rootId + version`）保证基于同一版本的并发编辑只有一个成功，其余返回 409。
- 编辑顺序：插入 `pending` 新版本 → 旧版本改为 `superseded` → 新版本改为 `active`。不依赖事务；进程中途退出留下的
  `pending` 会在启动时和该记录下次编辑前补完。切换的几毫秒内这条记录可能暂时查不到。
- 列表、搜索、时间线、详情都只查 `status: 'active'`，排序用的 `active_timeline`、`active_captured` 是只含当前版本的部分索引，
  历史版本再多也不影响这些查询。
- 启动时自动给没有版本字段的旧文档补上 `rootId=_id`、`version=1`、`revisedAt=capturedAt`，并删除旧索引
  `timeline_pinned`、`captured_at`。

## REST API

完整文档在服务的 `/docs`。设置 `API_TOKENS` 后，所有 `/api/*` 需要 `Authorization: Bearer <token>`，
网页首次请求时会提示输入。

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/ingest` | 记录一条。JSON `{content, fileIds, capturedAt?}` 或 multipart `content` + `files` |
| `POST /api/uploads` | 创建分片上传会话 `{filename, size, mimeType}` |
| `HEAD /api/uploads/{id}` | 通过 `Upload-Offset` 响应头查询已接收字节数 |
| `PATCH /api/uploads/{id}` | 追加分片，需要 `Upload-Offset` 请求头 |
| `POST /api/uploads/{id}/complete` | 校验并提交文件，返回 `fileId` |
| `DELETE /api/uploads/{id}` | 取消未完成的上传 |
| `GET /api/documents?q=&limit=` | 列表与搜索（置顶在前，默认 100 条） |
| `GET /api/documents?section=pinned&q=` | 全部置顶记录，按置顶时间倒序 |
| `GET /api/documents?section=latest&q=&limit=20&before=` | 未置顶记录按最后修改时间倒序分页，返回 `{documents, nextCursor}`；把 `nextCursor` 作为 `before` 取下一页，为 `null` 时没有更多 |
| `GET /api/documents/{id}` | 单条记录的当前版本 |
| `POST /api/documents/{id}/versions` | 编辑：`{content, baseVersionId}`，可带 `Idempotency-Key`。生成新版本返回 201；文字没变或重放返回 200；`baseVersionId` 已不是当前版本返回 409 |
| `GET /api/documents/{id}/versions` | 全部版本，最新在前，带 `current`、`restoredFromVersion` |
| `POST /api/documents/{id}/versions/{versionId}/restore` | 回滚：`{baseVersionId}`，用该版本的文字生成新版本 |
| `PATCH /api/documents/{id}/pin` | `{pinned: true/false}`，置顶状态跟随记录，编辑后保留 |
| `GET /api/timeline?date=YYYY-MM-DD` | 某一天（按 `TIMEZONE`）的记录 |
| `GET /api/files/{id}/content[?download=1]` | 读取文件，支持 Range |
| `GET /health`、`GET /api/health/storage` | 健康检查（无需 Token） |

网页先分片上传再调用 `POST /api/ingest`；脚本可直接用 multipart：

```sh
curl -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: cli-$(date +%s)" \
  -F content='会议纪要' -F files=@slides.pdf -F files=@photo.jpg \
  https://memory.finishy1995.win/api/ingest
```

记录对外的 `id` 始终是 `rootId`，编辑后不变；每个版本另有 `versionId`、`version`，编辑过的记录带 `editedAt`。

网页的“我的记忆”分为置顶栏和最新栏，两栏独立加载，且在输入区显示之后才开始加载，不影响记录。最新栏每页 20 条，
按 `(revisedAt, _id)` 做 `$lt` 键集分页，复用 `active_timeline` 索引，不用 `skip` 也不计总数，翻到深页也不变慢。

错误统一返回 `{"error": "..."}`；数据库不可用返回 503，磁盘写满返回 507，不会返回假成功。
重试时带同一个 `Idempotency-Key` 只会产生一条记录。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONGO_URI` | 必填 | 包含数据库名，例如 `mongodb://user:pass@mongodb:27017/memory` |
| `HOT_ROOT` | `/data/hot/files` | 热层文件目录 |
| `MAX_FILE_MB` | `100` | 单个文件上限 |
| `MAX_FILES_PER_ENTRY` | `20` | 每条记录的文件数上限 |
| `UPLOAD_SESSION_TTL_HOURS` | `24` | 过期上传会话和未挂载文件在启动和新建上传时清理 |
| `API_TOKENS` | 空 | 逗号分隔；为空时不鉴权（生产环境前面有 Cloudflare） |
| `TIMEZONE` | `Asia/Shanghai` | 时间线按此时区划分日期 |
| `HOT_DISK_MIN_FREE_MB` | `1024` | `/api/health/storage` 中 `lowSpace` 的阈值 |

`.secrets/memory.env` 保存专用账号的 `MONGO_URI`；应用通过外部网络 `mongodb-shared` 连接 `mongodb:27017`。

## 运行

```sh
docker compose up -d --build
docker compose ps
docker compose logs -f
docker compose down
```

只运行一个 uvicorn worker（上传会话依赖进程内锁）。**不要执行 `docker compose down -v`，也不要删除数据卷
`lan-clipboard-8016-data`。**

## 从 v51 迁移

旧 `entries` 转为 `documents` / `files`：文字作为文字块，图片和附件按原顺序进入文件块（不再保留图文位置），
待办拼成每行一项的 `- [Stage n] 内容`。置顶、创建时间（作为 `capturedAt`）保留，旧 ID 记在 `legacy.id`。
文件复制进热层，旧集合和 `/data/uploads` 保持原样。

```sh
docker compose exec clipboard python scripts/migrate_v51.py --dry-run
docker compose exec clipboard python scripts/migrate_v51.py --report /data/migrate-v51.json
```

报告列出条目数、文件数、字节数，以及缺失文件、sha256 或大小不一致的清单；有问题时退出码为 1。
脚本可重复执行，已迁移的条目会跳过。

## 备份

用户 cron 每天 **03:25（Asia/Shanghai）** 运行 `scripts/backup_memory.py`：短暂停止应用，备份 `memory`
数据库（`memory.archive.gz`）和文件目录 `hot/`、`uploads/`（`files.tar.gz`），写入 SHA256 清单后恢复应用。
默认保留最近 7 天，位于 `backups/memory-daily/`（已被 git 和 Docker 忽略），可用 `--backup-dir` 或
`MEMORY_BACKUP_DIR` 修改。

## 测试与验证

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest                    # 单元测试，mongomock，无需数据库
.venv/bin/pytest --cov              # 覆盖率
TEST_MONGO_URI=mongodb://127.0.0.1:27017 .venv/bin/pytest -m integration   # 真实 MongoDB，随机库，结束后删除
git diff --check
```

修改 `static/index.html` 后检查内联脚本语法：

```sh
node -e 'const fs=require("fs"); const html=fs.readFileSync("static/index.html","utf8"); const m=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]; if(m.length!==1) throw new Error(m.length); new Function(m[0][1]); console.log("inline JavaScript syntax OK")'
```

浏览器冒烟测试会写入数据，**只能对隔离的测试实例运行**：

```sh
BASE_URL=http://127.0.0.1:8016 PLAYWRIGHT_MODULE=/path/to/playwright node tests/browser_smoke_test.cjs
```

它覆盖文字＋多文件保存、分片上传、图片压缩与原图、刷新后断点续传、大图预览、日记模板、置顶、搜索、
快速拍照（Chromium 虚拟摄像头）和
393 px 宽视口，不代表 iOS Safari 或 Android 真机。涉及界面时，另在 `393 × 852`、`432 × 960` 和 320 px
宽视口检查：没有横向滚动，Safari 聚焦输入框不自动放大，刘海和底部手势区不遮挡内容。

## PWA 维护

Safari 通过“分享 → 添加到主屏幕”安装，Chrome 通过菜单中的“安装应用”安装。Service Worker 只缓存 HTML、
manifest 和图标，不缓存 `/api/`、`/health` 或文件内容。打开页面时先返回缓存的页面外壳并在后台更新，网络慢时也能立即记录；
新版本通过新的 Service Worker 生效，首次安装不刷新页面，之后的更新只在输入区为空时刷新。

## 版本号

版本号采用语义化版本 `vX.Y.Z`，与旧版 `v51` 这类整数编号区分。**唯一来源是 `app/__init__.py` 的
`__version__`**（不带 `v`），发布新版本、或修改页面外壳、manifest、缓存策略时只改这一处。

- `index.html`、`manifest.webmanifest`、`service-worker.js` 中的 `__APP_VERSION__` 由后端在返回时替换，
  因此 Service Worker 缓存名和离线启动地址随版本变化，旧缓存在新版本激活时清理。静态文件必须经后端访问。
- `/health` 和 `/docs` 显示当前版本。
- `compose.yaml` 的镜像标签固定为 `memory:latest`；部署时另打 `memory:vX.Y.Z` 标签用于回滚（见 `PROJECT_HANDOFF.md`）。
- 图标查询参数（`?v=14`）独立编号，只在图标文件变化时递增。
