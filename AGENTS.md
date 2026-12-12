# AGENTS.md

Memory：私人服务器上的个人记忆库 MVP，每条记录 = 文字块 + 文件块，编辑生成新版本，已写入的内容不可变。
项目说明、目录、接口、配置、测试见 `README.md`；生产部署与回滚见 `PROJECT_HANDOFF.md`。

## 命令

```sh
npm --prefix frontend ci && npm --prefix frontend run build
.venv/bin/pytest                    # 单元测试，mongomock，默认跳过 integration
TEST_MONGO_URI="$ISOLATED_TEST_MONGO_URI" .venv/bin/pytest -m integration
git diff --check
```

修改前端后运行构建，并按 README“测试与验证”验证生成的页面。
`tests/browser_smoke_test.cjs` 会写入数据，只能指向隔离的测试实例。

## 生产主机上的测试与验证

- 这台 Mac 是 Memory 生产主机。单元测试使用 mongomock，集成和浏览器测试只使用独立实例、测试数据、测试凭据、临时存储和单独端口。
  执行前确认目标未连接生产 MongoDB、应用或数据卷。可能影响生产资源的测试放到独立机器上跑。
- 部署后通过宿主机做只读检查。公网和最终验收由用户负责，助手无需访问公网入口验证。

## 不可破坏的约束

- 版本内容不可变：“编辑”和“回滚”都是追加新版本，旧版本只把 `status` 从 `active` 改为 `superseded`，
  不改内容、不删除。可变状态只有置顶（`pinnedAt`）和版本切换时的 `status`。不要新增删除、清空或覆盖内容的接口。
- 每条记录只能有一个 `active` 版本，由部分唯一索引 `active_per_root` 保证；正常读取必须带 `status: 'active'`，
  历史版本只通过 `/api/documents/{id}/versions` 暴露。
- `app/services/ingest.py` 是唯一写入路径（新建与新版本都在这里）：文件落盘且 MongoDB 元数据提交后才返回成功；
  保持 `Idempotency-Key` 语义（同一 key 只产生一条记录或版本，内容不同返回 409）。
- 不返回假成功：数据库不可用为 503，磁盘写满为 507（`app/main.py`）。
- 文件字节只存在热层磁盘或私有 OSS，不进 MongoDB。本地文件必须走 `app/filestore.py` 的 `.tmp` → fsync → 原子 rename。
  OSS 直传对象用服务端分配的 key 和防覆盖签名，HEAD 确认后才能挂到记录；应用不下载、代理或删除对象。
- 只运行一个 uvicorn worker：上传会话依赖进程内锁。
- v51 遗留的 `entries` 集合和 `/data/uploads` 只读。
- 不要执行 `docker compose down -v` 或删除数据卷 `lan-clipboard-8016-data`；不要用仓库的 `compose.yaml` 覆盖生产配置或 `.env`。
- 密钥只放在 `.secrets/` 或服务器私有配置中，不得写入代码、日志、提交信息或文档。

## 代码约定

- `app/api/routes.py` 只做参数解析，业务逻辑放 `app/services/`，通用原语在 `app/core.py`。
- 校验用 `require(condition, message, status)`，业务错误抛 `ApiError`；用户可见的错误信息用简体中文。
- ID 用 `new_id(prefix)`，时间用 `utcnow()`，输出用 `iso()`。
- 风格与现有代码一致：`from __future__ import annotations`、单引号、类型注解。仓库未配置 ruff 规则，不做无关的格式化。
- 新功能和修复要补 pytest，复用 `tests/conftest.py` 的 `client`、`make_client`、`upload()`。
- React 前端源文件位于 `frontend/`，按页面和共用模块组织。使用 Node.js 22、npm 锁文件与 esbuild 生成一个包含内联脚本和样式的
  `static/dist/index.html`。构建产物不提交，Docker 构建阶段生成，FastAPI 从 `/` 提供。以手机和 PWA 为主要场景。
- 版本号只在 `app/__init__.py` 的 `__version__` 定义。修改页面外壳、manifest 或缓存策略时递增它；
  静态文件中用占位符 `__APP_VERSION__`，不要写死版本号。

## 仓库

- `.gitignore` 是白名单模式：新增需要提交的文件必须加 `!路径`。
- 行为、接口、配置变化时更新 `README.md`；部署流程或交接状态变化时更新 `PROJECT_HANDOFF.md`。文档用简体中文。
