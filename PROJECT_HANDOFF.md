# Memory 生产交接

项目说明、目录、接口、测试和 PWA 维护见 `README.md`。本文只记录生产环境相关信息。

## 生产环境

- GitHub：<https://github.com/finishy1995/clipboard>
- 生产地址：<https://memory.finishy1995.win/>
- 宿主机目录：`/Users/david/Desktop/clipboard`（macOS），应用端口 `8016`
- 生产 `compose.yaml` 额外包含 Cloudflare Tunnel 服务，并只把端口绑定到 `127.0.0.1:8016`。
  **不能用仓库中的 `compose.yaml` 覆盖它，也不能覆盖生产 `.env`。**
- Cloudflare、GitHub 和服务器凭据只保存在服务器私有配置中，不写入仓库、日志、Issue、提交信息或文档。

## 部署

1. 本地运行全部测试（见 README“测试与验证”）。
2. 检查生产容器、健康状态和记录数量。
3. 运行一次 `scripts/backup_memory.py`，并把 `Dockerfile`、`README.md`、`app`、`scripts`、`static`、`tests`
   备份到 `.deploy-backups/<时间戳>/`。
4. 只更新程序文件，不覆盖 `compose.yaml`、`.env`、部署备份或数据卷。首次上线 v0.1.0 时，把生产 `compose.yaml`
   的镜像标签改为 `memory:latest`，之后发版不再修改。
5. `docker compose up -d --build clipboard`，只重建应用服务。
6. 等容器变为 `healthy`，确认内部地址和公网 `/health` 返回的 `version` 是新版本。
   然后打上版本标签供回滚：`docker tag memory:latest memory:v$(python3 -c 'import app; print(app.__version__)')`。
7. 首次上线 v0.1.0 时执行 v51 迁移（见 README）：先 `--dry-run`，报告无缺失和校验错误后正式执行并保存 `--report`；
   核对 `entries` 数量与 `documents` 中带 `legacy.id` 的数量一致。
8. 检查公网 `/service-worker.js` 的缓存名带新版本号，以及 `/api/health/storage`。

## 回滚

1. 查看 `docker compose ps` 和 `docker compose logs clipboard`。
2. 二选一：
   - 从最近的 `.deploy-backups/<时间戳>/` 恢复程序文件，执行 `docker compose up -d --build clipboard`；
   - 把生产 `compose.yaml` 的镜像标签改为上一个版本（如 `memory:v0.1.0`，v51 为 `memory:50`），执行
     `docker compose up -d --no-build clipboard`。**必须加 `--no-build`**，否则会用当前代码重建并覆盖旧镜像。
4. 迁移没有改动 `entries` 和 `/data/uploads`，v51 可直接使用；切换后新增的记录只在 `documents` / `files` 中，需要时单独导出。

不要通过删除数据卷来排查应用问题。

## 当前状态

2026-11-29：完成 v0.1.0（MVP）重构（FastAPI、文字块 + 文件块、分片上传、幂等写入、可选 API Token、v51 迁移脚本、pytest）。

2026-11-30：v0.2.0，上传提速：图片默认在浏览器压缩（每张图可单独勾选原图）、分片改为 1 MB 并加超时重试、草稿存入
IndexedDB 支持刷新后续传。直传 S3 协议对象存储留作 TODO（见 README“后续计划”）。

2026-11-30：v0.2.1，历史记忆分为置顶栏（全部置顶）和最新栏（每页 20 条，`$lt` 键集分页，复用 `timeline_pinned`
索引）；历史在输入区显示后再加载；Service Worker 打开页面时优先返回缓存外壳。无需新建索引或迁移数据。

2026-11-30：v0.3.0，记录可编辑：编辑和回滚都追加新版本，旧版本保留并隐藏，部分唯一索引保证每条记录只有一个当前版本
（见 README“版本”）。首次启动会自动给旧文档补 `rootId`、`version`、`revisedAt`，新建 `active_per_root`、`root_version`、
`active_timeline`、`active_captured` 索引并删除 `timeline_pinned`、`captured_at`；部署前照常运行备份。
回滚到 v0.2.1 不需要处理数据：旧代码只读 `status: 'active'`，看到的就是各记录的当前版本，启动时会重建自己的旧索引；
再升级时会补齐期间新建记录的版本字段。已在 mongomock、独立 MongoDB 8.0 容器（含 8 路并发编辑）和 393／320 px
Chromium 视口验证；`tests/browser_smoke_test.cjs` 尚未覆盖编辑与历史页面。

v0.1.0 已验证：mongomock、独立 MongoDB 8.0 测试容器、只读根文件系统的 Docker 镜像、Chromium 桌面与移动视口模拟。
iOS Safari 和 Android 真机未实测。
