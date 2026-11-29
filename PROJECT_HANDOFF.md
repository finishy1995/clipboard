# Memory 项目交接文档

## 1. 项目概况

- 项目名称：Memory
- GitHub：`https://github.com/1989roben-lab/clipboard`
- 生产地址：`https://memory.s1242624.org`
- 生产端口：`8016`
- 技术栈：Python 3.13、FastAPI + uvicorn（单 worker）、MongoDB（pymongo）、原生 HTML/CSS/JavaScript、Docker Compose
- 前端没有构建步骤；运行依赖见 `requirements.txt`，测试依赖见 `requirements-dev.txt`

Memory 是部署在私人服务器上的个人记忆库，当前为《Storage-First 笔记存储与异步理解系统
项目计划书》的“记住核心” MVP：每条记录 = 文字块 + 文件块，原始内容不可变。
界面以移动端和 PWA 为主要使用场景。

## 2. 目录与核心文件

| 文件 | 作用 |
| --- | --- |
| `app/main.py` | FastAPI 应用工厂、错误映射（503/507）、静态资源与安全响应头 |
| `app/api/routes.py` | REST 路由，只做参数解析 |
| `app/services/ingest.py` | 唯一写入路径与幂等 |
| `app/services/uploads.py` | 分片上传会话与过期清理 |
| `app/services/documents.py` | 列表、搜索、时间线、置顶 |
| `app/filestore.py` | 热层文件写入、校验、原子提交 |
| `app/db.py`、`app/config.py` | MongoDB 索引、环境变量 |
| `static/index.html` | 单页界面、全部 CSS 与前端 JavaScript |
| `static/manifest.webmanifest`、`static/service-worker.js` | PWA 配置与应用外壳缓存 |
| `scripts/migrate_v51.py` | v51 `entries` 到 MVP 的一次性迁移 |
| `scripts/backup_memory.py` | 宿主机上的成套备份（数据库 + 文件） |
| `tests/` | pytest 单元/集成测试与 Playwright 冒烟测试 |

## 3. 功能与限制

- 文字块最多 200 KB；文件块最多 20 个文件，单个文件最大 100 MB，按 8 MB 分片上传。
- 支持任意文件格式；PNG、JPEG、WebP、GIF、AVIF 显示缩略图和大图预览。
- 保留置顶、日记模板、快速拍照、搜索高亮；列表最多显示 100 条，更早的记录继续保留。
- 不支持编辑、删除、清空；v51 的待办和图文混排已改为普通文字与文件块。
- 未完成上传和未挂到记录的文件 24 小时后清理。

## 4. 数据与持久化

- MongoDB：共享实例中的 `memory` 数据库，集合 `documents`、`files`、`upload_sessions`。
- 文件：数据卷 `lan-clipboard-8016-data` 的 `/data/hot/files`；multipart 请求的临时文件写到 `/data/hot/spool`。
- v51 遗留：`entries` 等旧集合和 `/data/uploads` 只供迁移和回退读取，新代码不会写入它们。

日常停止可以执行 `docker compose down`，数据卷会保留。不要执行
`docker compose down -v`，也不要手动删除 `lan-clipboard-8016-data`。

## 5. 主要 HTTP 接口

完整列表见 README 的“REST API”一节，或服务上的 `/docs`。网页使用
`POST /api/uploads` 分片上传，再调用 `POST /api/ingest`；脚本可以直接用 multipart 调用 `POST /api/ingest`。

## 6. PWA 与图标维护

Service Worker 只缓存 HTML、manifest 和应用图标，不缓存 `/api/`、`/health` 或任何文件内容。
首次安装 Service Worker 不会刷新页面；之后的更新也只会在输入区为空时刷新。

修改页面外壳、manifest、图标或缓存策略时，应同时递增以下版本：

1. `static/service-worker.js` 的 `CACHE_NAME`。
2. Service Worker 中的版本化离线启动地址。
3. `static/index.html` 注册 Service Worker 的查询参数。
4. `static/manifest.webmanifest` 的 `start_url` 和图标查询参数。

当前应用外壳版本为 `v52`，图标资源查询参数为 `v14`。

## 7. 本地运行与验证

```sh
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest
TEST_MONGO_URI=mongodb://127.0.0.1:27017 .venv/bin/pytest -m integration
node -e 'const fs=require("fs"); const html=fs.readFileSync("static/index.html","utf8"); const m=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]; if(m.length!==1) throw new Error(m.length); new Function(m[0][1]); console.log("inline JavaScript syntax OK")'
git diff --check
```

涉及界面时，对隔离实例运行 `node tests/browser_smoke_test.cjs`（见 README），并在约
`393 × 852`、`432 × 960` 和 `320px` 宽的视口检查：页面没有横向滚动，Safari 聚焦输入框时
不自动放大，刘海和底部手势区不遮挡内容。

## 8. 生产部署

生产目录为 `/Users/david/Desktop/clipboard`（macOS 宿主机）。生产环境的 `compose.yaml` 包含额外的
Cloudflare Tunnel 服务，并只把应用端口绑定到 `127.0.0.1:8016`，因此不能
使用仓库中的通用 `compose.yaml` 覆盖生产文件，也不能覆盖生产 `.env`。

推荐流程：

1. 本地运行全部测试。
2. 检查生产容器、健康状态和记录数量。
3. 先运行一次 `scripts/backup_memory.py`，并在 `.deploy-backups/<时间戳>/` 备份
   `Dockerfile`、`README.md`、`app`、`scripts`、`static` 和 `tests`。
4. 只更新程序文件，不覆盖 `compose.yaml`、`.env`、部署备份或数据卷。
   本版生产 `compose.yaml` 只需把镜像标签改为 `memory:mvp-1`。
5. 执行 `docker compose up -d --build clipboard`，只重建应用服务。
6. 等待容器变为 `healthy`，验证内部地址和公网 `/health`。
7. 首次上线 MVP 时执行迁移：先 `--dry-run`，确认报告无缺失和校验错误后正式执行，
   并保存 `--report` 输出；对比 `entries` 数量与 `documents` 中 `legacy.id` 的数量。
8. 检查公网 manifest、Service Worker 版本与 `/api/health/storage`。

Cloudflare、GitHub 或服务器授权信息只保存在服务器的私有配置中，不应写入仓库、
日志、Issue、提交信息或交接文档。

## 9. 回滚

如果新版本异常：

1. 先查看 `docker compose ps` 和 `docker compose logs clipboard`。
2. 从最近的 `.deploy-backups/<时间戳>/` 恢复程序文件，或直接把镜像标签改回 `memory:50`。
3. 再次执行 `docker compose up -d --build clipboard`。
4. v51 读取的 `entries` 和 `/data/uploads` 没有被迁移改动，可以直接使用；切换后新增的记录只在
   `documents` / `files` 中，需要时再单独导出。

不要通过删除容器数据卷来排查应用代码问题。

## 10. 当前交接状态

2026-11-29：完成 MVP 重构（FastAPI、文字块 + 文件块、分片上传、幂等写入、可选 API Token、
v51 迁移脚本、pytest）。尚未部署到生产，生产迁移尚未执行。

验证使用 mongomock、独立的 MongoDB 8.0 测试容器、只读根文件系统的 Docker 镜像，以及
Chromium 桌面和移动视口模拟；iOS Safari 和 Android 真机未实测。
