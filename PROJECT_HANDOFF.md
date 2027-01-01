# Memory 生产交接

项目说明、目录、接口、测试和 PWA 维护见 `README.md`。本文只记录生产环境相关信息。

## 生产环境

- GitHub：<https://github.com/finishy1995/clipboard>
- 生产地址：<https://memory.finishy1995.win/>
- 宿主机目录：`/Users/david/Desktop/clipboard`（macOS），应用端口 `8016`
- 公网入口由 Cloudflare 保护。本机健康检查用 `http://127.0.0.1:8016`。
  **不能用仓库中的 `compose.yaml` 覆盖它，也不能覆盖生产 `.env`。**
- Cloudflare、GitHub 和服务器凭据只保存在服务器私有配置中，不写入仓库、日志、Issue、提交信息或文档。
- 2026-12-06：生产 Mac 的 `com.cloudflare.cloudflared` LaunchDaemon 已固定使用 HTTP/2（TCP 7844）。
  原配置由管理员备份在 `/var/root/cloudflared-config-backups/`。重载时先等旧服务完全卸载，再加载配置。
  本机 `http://127.0.0.1:20241/ready` 返回 HTTP 200 且 `readyConnections` 大于 0 时，表示隧道已连接。

## 部署

1. 在隔离环境运行测试（见 README“测试与验证”）。生产应用、数据库、凭据和数据卷都不能作为测试目标。
2. 从生产宿主机只读检查容器、健康状态和记录数量。
3. 运行一次 `scripts/backup_memory.py`，并把 `Dockerfile`、`.dockerignore`、`AGENTS.md`、`README.md`、
   `app`、`agent/prompts`、`scripts`、`static`、`frontend`（如存在）和 `tests` 的版本化文件备份到 `.deploy-backups/<时间戳>/`。
4. 只更新程序文件，不覆盖 `compose.yaml`、`.env`、部署备份或数据卷。首次上线 v0.1.0 时，把生产 `compose.yaml`
   的镜像标签改为 `memory:latest`，之后发版不再修改。
5. `docker compose up -d --build clipboard`，只重建应用服务。
6. 等容器变为 `healthy`，确认本机 `/health` 返回的 `version` 是新版本。
   然后打上版本标签供回滚：`docker tag memory:latest memory:v$(python3 -c 'import app; print(app.__version__)')`。
7. 从生产宿主机只读检查 `/service-worker.js` 的缓存名和 `/api/health/storage`。公网和最终验收由用户负责。

### AAE 个人助理与官方用量

- 为 AAE Memory 配置专用数据库用户，授权范围按项目需求单独核对。
  用虚构数据验证接收、跨会话召回和引用核对。
  生产应用在 Mac 上直连模型，使用 AAE 云端独立记忆服务，未启用 Agent 工作区。
  2027-01-01 用户已确认当前 Atlas 集群的 Cloud Backup 已开启，无需重复核实。
- 服务器私有配置见 README「个人助理」。使用稳定的 `MEMORY_USER_ID` 和 AAE 服务账号。应用的 `MONGO_URI` 仍指向自己的记录库。
  AAE 项目的 `MONGODB_URI` 独立配置。本地增加一个 URI 不会触发切换或迁移。后续更换集群前应核对连接、备份和存量记忆。
- 上线镜像必须包括 `agent/prompts/`，保留单 uvicorn 进程。默认应用调用模型，AAE 提供长期记忆。
  需要使用云端工具时，先按 [Agent 部署说明](agent/README.md) 验证工作区，再设置 `AAE_WORKSPACE_ID`。
  删除这一项即可切回应用调用模型。不要将服务器私有目录或整个仓库上传到工作区。
- 日周分步回顾需同时打包 `stage.txt`、`stages.json`、`day.json`、`week.json` 和新版单条整理协议。若使用云端工作区，先更新对应 Agent。旧笔记不会自动重跑生成画像线索。上线前确认没有运行中的旧回顾，回滚前等待带 `reviewStages` 的回顾结束。旧应用不识别近期画像的参考期限。
- 每日文字回顾上线时要包含 `day.json` 和配套提示词。使用工作区的实例需同步更新 Agent。启动时创建 `active_created` 索引，旧记录按需使用正文开头，不批量补摘要。每日回顾会把 [Garmin 当天的有限汇总](README.md#每日回顾)交给已配置的模型，无需给应用 Garmin 密钥。回滚前检查 `document_recommendations` 中 `kind=repair` 的任务，等有 `dueAt` 的任务处理完毕，旧版无法处理这些任务。
- v0.19.0 起问答只在单进程内保留 24 小时。旧 `assistant_messages` 会按 `createdAt` 建立一天 TTL，过期消息由 MongoDB 异步清理，回滚程序无法恢复已过期的消息。升级前确认备份，原有备份、笔记和已保存的画像不变。
- 新的 `assistant_labels.projects` 支持多选，同时保留首个项目的 `project` 字段。旧客户端保存归属时只提交单个项目。每周时间默认沿用原每日时间，可在「设置 → AI 助理」单独调整。使用云端工作区时同步更新 Agent 以支持多项目和临时会话。
- 整理推荐修复版启动时会检查已采用的当前版本。仅在缺少项目归属且上一版有明确关联时补写 `assistant_labels`，跳过已有归属、手动取消归类和已有时间线关联的版本。回滚应用会保留这些关联和 `document_recommendations` 中的拒绝状态。旧版「保留原文」仅关闭窗口，无法追溯之前的拒绝操作。
- v0.20.0 起由服务器私有 `memory.env` 提供[模型连接与管理密钥](README.md#配置模型服务与多活)，网页只设置启用、多活和优先级。试用和生产分别保存策略，变更服务标识后需重新核对。兼容服务的地址和密钥不下发到网页。上线前确认生产的访问控制，避免免令牌试用暴露组织统计。
- v0.21.0 从 OpenAI 和 Poe 官方接口读取近 30 天统计，管理密钥只用于 OpenAI。Poe 使用已配置的官方接口密钥。上线后从宿主机用所有者身份只读核对 `/api/copilot/usage` 的 `providers`、`errors` 和汇总。接口只返回已知费用，未出账时检查页面提示。旧的本地计数及余额校准数据不再读取，保留原数据。重建应用容器后核对服务列表、日周计划与额度告警。回滚至 v0.19.0 会恢复旧估算和单模型路径，需保留有效的官方模型配置。
- 项目档案保存在 `review_projects`。首次启动后自动为已有来源的旧项目补档，保留用户固定的字段。使用工作区时必须同步更新对应版本的 Agent，确保支持先选项目再读取档案的两次调用。
- 画像升级会将已处理回答的学习项和旧观察整理进 `profile_items`，保留已停用和纠正的内容。启用内置助理时，当前画像自动同步到同一用户的 AAE 私有语义记忆。先确认用户标识和备份，避免在试用与生产之间复用用户标识。工作区需同步支持 `profileItems` 与 `profileChanges`。回滚应用不会撤回已同步的云端版本。
- 内置助理配置完整后，旧整理脚本的 `--scheduled` 自动跳过。检查既有定时入口，避免同时运行未带该参数的旧脚本。日历和 Garmin 不变。
  应用新增集合随现有整库备份导出。隔离试用入口仅用于开发，使用临时存储，不参与生产备份。
- **回滚注意**　启动时将 `assistant_questions` 旧的按版本唯一索引换为按问题内容和来源去重，保留旧问题和回答。
  一旦同一版本有多个问题或有多道无来源题，旧镜像重建 `question_version` 会失败。回滚前在独立恢复库验证，旧版本程序需保留新索引逻辑并兼容无来源的问题。
  也可以先停用内置助理配置、保留当前应用版本。不得为回滚删除问题或版本。回滚应用不会撤销云端已接收的内容。

### 启用 Dot 整理

1. 按上述步骤发版。应用启动时创建整理用索引，历史记录无需迁移；每日备份自动纳入新增集合。
2. 在服务端私有环境配置独立的 `ASSISTANT_API_TOKENS`，并确认已配置与其不同的 `API_TOKENS`。若 Cloudflare Zero Trust
   已对 API 启用 Access，给 API 的 Access 策略添加对应的 Service Token，沿用原有网页登录策略。凭据通过私有配置传递。
3. 在 Dot 云端手动验证 API 读取和整理写回，确认网页按图片文字和简写展开能搜到记录，再启用定时任务。接口和任务指令见 README“Dot 整理”。
4. 暂停定时任务即可停止后续运行。需要撤销助手访问时，从服务端私有配置移除其 token 并重建应用服务，有单独的 Cloudflare Service Token 时一并撤销。
   回滚程序可以保留整理和提问集合，旧版本仍可访问原始记录和文件。

### 上线整理提问

v0.6.0 启动时会为 `assistant_questions` 建索引，原记录无需迁移，备份自动纳入该集合。
先部署应用，再更新本机 `memory-analysis` skill 或 cron 调用的脚本。部署后用独立助手凭据核对
`GET /api/assistant/answers` 与 `GET /api/assistant/profile`，用网页凭据核对待回答区。
回滚应用时，暂停依赖新接口的 skill 或定时任务。

v0.12.0 之前，生产 Mac 使用用户级 LaunchAgent `com.finishy.memory-analysis`，每天按本机时间 02:30 执行本机
`memory-analysis` skill。运行摘要见 `~/.codex/memory-analysis.log`。后台任务从 Codex 的私有配置读取
专用助手凭据，轮换时需同步更新这份配置。2026-12-04 已手动触发并确认成功退出。

部署 v0.6.1 时，先更新服务，再同步本机 `memory-analysis` skill。新版本会创建 `analysis_runs` 的索引，
每次正式执行由脚本登记结果。可在隔离环境验证登记流程，生产宿主机可只读查看最近一次正式运行的结果。

### 上线目标时间整理

部署 v0.8.0 后，将仓库的 `skills/memory-analysis` 同步到 02:30 LaunchAgent 调用的本机 skill 路径。首次夜间运行会补查
已整理条目的目标时间，现有记录版本无需迁移。可用 `--dry-run` 查看待处理数量。备份自动纳入 `document_target_times` 集合。
若回滚到早于 v0.8.0 的应用镜像，同时恢复与应用匹配的 skill 版本。目标时间集合可保留供重新升级后使用。

### v0.9.0 前端构建

v0.9.0 增加 `frontend/index.html`、`frontend/src/`、`frontend/build.mjs`、`frontend/package.json` 和
`frontend/package-lock.json`。部署前确认上一版本镜像已有独立标签（v0.8.0 可用 `memory:v0.8.0`），
并按部署流程备份程序和数据。保留旧版备份中的 `static/index.html`。新版 Docker 构建用 Node.js 22 与 `npm ci`
生成 `static/dist/index.html`，再复制到 Python 运行镜像。备份只需构建输入，不包含 `node_modules` 或生成的 `static/dist/`。
周历新接口为只读，沿用现有目标时间数据和索引，数据库无需迁移。

回滚 v0.9.0 时，优先使用已保留的 v0.8.0 镜像并按下文执行 `--no-build`。若从备份重建，成套恢复上一版本的
`Dockerfile`、`.dockerignore`、`app/` 和 `static/`，并按对应版本恢复前端源文件；v0.8.0 的 FastAPI 直接读取
`static/index.html`。回滚后在宿主机只读核对 `/health` 和 `/service-worker.js` 的版本。浏览器等新版或回滚版的
Service Worker 接管页面后刷新，记录草稿沿用同一个 IndexedDB。

### v0.11.0 日历同步

2026-12-13，生产已部署 `aae7b4c`。184 项隔离单元测试通过，9 项集成测试未运行。Node.js 22 按锁文件生成前端，
基于 `memory:v0.10.1` 和预下载的依赖包离线构建。宿主机核对首页、PWA、存储和同步状态通过，MongoDB 和备份容器未重启。
程序快照在 `.deploy-backups/v0.11.0-20261213-134322.eh07Q2/`，数据库和附件配套备份在
`backups/predeploy-v0.11.0-20261213-134322.eh07Q2/20261213-134337/`，已校验两份文件的 SHA-256。

- 本机 `compose.override.yaml` 由 Compose 自动加载，追加 `.secrets/calendar.env` 和独立外部卷
  `memory-calendar-private-20261213`，以只读方式挂到 `/run/secrets`。使用默认 Compose 命令时保留这两个私有配置文件。
  显式指定配置时要同时提供 `-f compose.yaml -f compose.override.yaml`。不要把凭据放入应用镜像、数据卷或版本库。
- 桌面目录直接挂载曾阻塞容器创建。恢复或轮换凭据时，从受保护的 `.secrets/calendar-service.json` 通过标准输入
  写到新建的独立私有卷，文件名为 `calendar-service.json`，属主为镜像中的 app 用户，权限 0400。更新本机覆盖配置中的外部卷名，
  仅重建应用。凭据卷不在数据库和附件备份内。回滚可将 `memory:v0.10.1` 重新标记为 `memory:latest`，
  执行 `docker compose up -d --no-deps --no-build clipboard`。旧版本不运行日历同步，也不支持分钟级目标展示，保留记录和游标。
- 上海时间每天 02:20 同步。首次同步从 2026-10-13 00:00 开始，2026-12-13 13:46 成功，已保存增量游标。
  新增 108 条，全部附有分钟级目标时间，未导入全天 Home。有效记录从 134 增至 242，版本从 142 增至 250。
  用所有者身份读取 `GET /api/calendar-worker` 查看状态，暂停和恢复见 README。

### v0.11.1 日历来源字段

2026-12-13，已上线 `9cb1a47`。186 项隔离单元测试通过，9 项集成测试未运行。基于 `memory:v0.11.0` 离线构建，
保留该镜像供回滚。程序快照在 `.deploy-backups/v0.11.1-20261213-135554.CusUFa/`，
数据库和附件备份在 `backups/predeploy-v0.11.1-20261213-135554.CusUFa/20261213-135627/`，已校验 SHA-256。

启动时已将 108 条旧日程的日历名称、原日程链接和精简正文指纹回填到 `calendar_events`。
宿主机只读核对全部 108 条的来源和正文，32 条保留地点。原文及目标时间校验值一致，仍有 242 条有效记录、250 个版本。
首页、PWA、存储和同步状态正常，MongoDB 和备份容器未重启。回滚到 v0.11.0 前先暂停同步，
避免旧版按包含来源的正文重新生成版本。

### v0.12.0 后台任务

2026-12-13，生产已部署 `637dc23`。193 项隔离单元测试和 Chromium 冒烟测试通过，9 项集成测试未运行。
宿主机用 Node.js 22 构建前端，应用与备份镜像分别基于 `memory:v0.11.1`、`memory-backup:v0.7.0` 离线构建，
保留这两个旧标签用于回滚。程序、全局脚本、LaunchAgent 原件与构建配方保存在
`.deploy-backups/v0.12.0-20261213-142028.MfIRCq/`，配套数据备份位于
`backups/predeploy-v0.12.0-20261213-142028.MfIRCq/20261213-142113/`，两个压缩包均已复核 SHA-256 和 gzip 完整性。
宿主机只读核对首页、PWA、存储和后台任务状态正常，MongoDB 未重启。部署前后均有 242 条有效记录、250 个版本。
日历同步已开启，108 条日历关联保留。日历时间仅在网页中格式化。整理脚本和 LaunchAgent 已更新，沿用原有执行时间。

- 应用与备份容器均需升级。原有时区与默认时间不变，保持两侧时区和初始备份配置一致。
  备份服务沿用只读权限读取 `task_settings`，运行结果仍追加到 `backup_runs`。不修改生产 Compose、私有环境文件或数据卷。
- 备份旧版应用、备份镜像、全局整理脚本和用户 LaunchAgent。应用上线后同步仓库的
  `skills/memory-analysis/scripts/run.py` 到全局同名路径。为 `com.finishy.memory-analysis` 增加
  `--scheduled`，把固定时间的 `StartCalendarInterval` 改成 `StartInterval` 60 秒，保留已有路径、私有配置和日志设置，重载用户任务。
  未到时间仅查询，默认上海时间日历 02:20、整理 02:30、备份 03:25。所有者在「设置」调整计划。
- 回滚时先恢复原 LaunchAgent 和全局脚本，再恢复备份镜像和应用镜像标签，使用
  `docker compose --profile backup up -d --no-deps --no-build clipboard backup`。旧版会忽略新计划，保留数据库中的设置。

### v0.12.1 置顶和周历性能

2026-12-13，已上线 `340bdbb`。195 项隔离单元测试、8 项独立 MongoDB 8 集成测试和 Chrome 冒烟测试通过。
宿主机用 Node.js 22 按锁文件构建，产物与测试版本一致。基于 `memory:v0.12.0` 离线构建，仅重建应用容器。
程序快照与构建配方位于 `.deploy-backups/v0.12.1-20261213-145126.nD9ls7/`，配套数据备份位于
`backups/predeploy-v0.12.1-20261213-145126.nD9ls7/20261213-145222/`，已复核两份压缩包的 SHA-256 和 gzip 完整性。

宿主机核对应用健康、首页、PWA、存储和索引均正常。部署前后均有 243 条有效记录、251 个版本、108 条日历关联，
没有待完成版本。MongoDB 和备份容器未重启。公网验收由用户负责。
回滚时执行 `docker tag memory:v0.12.0 memory:latest` 和 `docker compose up -d --no-deps --no-build clipboard`，
保留新增的 `active_pinned_revised` 部分索引，无需迁移数据。

### 记忆整理模型

2026-12-16，本机 `memory-analysis` 脚本将批量整理和处理回答的模型固定为 `gpt-6.3-astra`，推理强度为中（`medium`）。
LaunchAgent 每次启动时读取脚本，沿用原有计划，无需重启应用。

### v0.13.0 目标延期和周历

2026-12-26 生产主应用已部署 `3045bce`，包含 `4f6979c` 的目标延期和周历改动。采用 Node.js 22 按锁文件构建，
基于 `memory:v0.12.1` 和已验证的静态文件离线打包，保留原镜像供回退。226 项单元测试、9 项隔离 MongoDB 测试、
4 项 Node 测试、Chrome 常规及模拟 OSS 冒烟测试通过。上线后从宿主机核对首页、PWA 缓存、manifest、
目标延期路由与核心存储，普通记录和健康集合数量保持一致。仅重建主应用，MongoDB、备份与 Garmin 容器未重启。

程序、构建配方和私有覆盖配置原件保存在 `.deploy-backups/v0.13.0-20261226-205048.q4r0l5dh/`，
配套备份位于 `backups/predeploy-v0.13.0-20261226-205048.q4r0l5dh/20261226-205226/`。
已验证压缩包完整性、文件摘要以及热层备份内的健康归档。应用回退时保留当前私有配置中的 Garmin 密钥隔离，
执行 `docker tag memory:v0.12.1 memory:latest` 和 `docker compose up -d --no-deps --no-build --pull never clipboard`。

### v0.13.1 记录写入和回忆搜索

2026-12-26 主应用已上线 `8ac525a`。233 项单元测试、11 项独立 MongoDB 8 集成测试、6 项 Node 测试以及
Chrome 常规与模拟 OSS 冒烟测试均通过。用 Node.js 22 从提交按锁文件重新构建，产物与浏览器测试版本一致。
基于 `memory:v0.13.0` 离线打包，核对镜像内程序和静态文件摘要后只重建主应用，已标记 `memory:v0.13.1`。

程序快照及构建配方保存在 `.deploy-backups/v0.13.1-20261226-221804.5SgsY5CX/`，配套备份位于
`backups/predeploy-v0.13.1-20261226-221804.5SgsY5CX/20261226-221944/`。数据库与文件归档的 SHA-256 和 gzip 完整性均已验证，
同时核对了热层内的健康归档。宿主机只读检查通过，首页、manifest、Service Worker、存储和新接口参数均符合预期。
部署前后均为 294 条有效记录、318 个版本、48 条文件元数据，无待切换版本。MongoDB、备份和 Garmin 容器未重启。
公网与实际使用验收由用户负责。

本次无数据或索引迁移。回退时执行 `docker tag memory:v0.13.0 memory:latest` 和
`docker compose up -d --no-deps --no-build --pull never clipboard`，沿用现有生产配置和数据卷。

### v0.21.0 内置助理与多服务用量

2027-01-01 主分支已从 v0.14.0 升级到 v0.21.0。内置助理接管定时整理，已同步本机 `memory-analysis` 脚本并核对旧计划返回无需执行。统计按服务分别读取，未出账时只汇总已知金额。

442 项单元测试、19 项隔离 MongoDB 8 集成测试、8 项 Node 测试及 Chrome 完整流程、推荐、多活和模拟 OSS 场景通过。未使用真实 OSS 桶做写入测试。前端从发布提交按锁文件构建，基于上一版镜像离线安装锁定的 Pillow，并核对镜像中 68 个文件的摘要、提示词及图片解码。上线前核实 AAE Memory 和密钥交付均已就绪。本次部署前的本机备份只覆盖本机记录库和本地文件，AAE 长期记忆由 Atlas Cloud Backup 单独保护。

程序、旧镜像标识、定时脚本和构建配方保存在本机部署快照中。见 `.deploy-backups/v0.21.0-*/data-backup-path.txt` 定位配套备份。已校验两份归档的 SHA-256、gzip 完整性以及本地文件的大小和摘要。切换前后记录、版本和文件数量一致，无待切换版本。MongoDB、备份和 Garmin 容器未重启。宿主机只读核对健康、存储、页面与 PWA、权限、模型配置、双方统计和汇总通过。核实正式版后已停止 18351 试用进程及其独立数据库，保留原临时目录，未将试用内容迁入生产。公网与最终验收由用户负责。

回退时保留全部业务数据。优先按上方「AAE 个人助理与官方用量」的索引兼容说明处理，先在隔离恢复库验证问题索引及无来源问题。原镜像 `memory:v0.14.0` 和旧脚本均保留，不可在未验证兼容性时直接用旧程序重建索引。

### v0.14.0 回顾、项目和个人画像

2026-12-29 主应用已上线 `5d13d96`，已同步本机定时任务使用的 `memory-analysis` 脚本和提示词，未手动触发整理。
301 项单元测试、14 项隔离 MongoDB 8 集成测试、8 项 Node 测试、Chrome 完整流程和模拟 OSS 测试通过。
使用 Node.js 22 从提交按锁文件重新构建，页面与浏览器测试版本一致。基于 `memory:v0.13.1` 离线打包，
镜像内 41 个程序和静态文件的摘要与构建目录一致。只重建主应用，标记为 `memory:v0.14.0`。

程序、上一版整理脚本和构建配方在 `.deploy-backups/v0.14.0-20261229-115414.mPi6M0tI/`，配套数据备份在
`backups/predeploy-v0.14.0-20261229-115414.mPi6M0tI/20261229-115538/`。已验证数据库和文件归档的 SHA-256 与 gzip 完整性，
并核对了其中 49 个本地附件和 1 份健康归档的大小及摘要。切换前后均为 317 条有效记录、345 个版本和 52 条文件元数据，
无待切换版本。MongoDB、备份和 Garmin 容器未重启。宿主机只读核对首页、PWA、核心存储、索引、回顾、项目、
个人画像、历史时间预览和助手画像接口通过。公网及最终验收由用户负责。

启动会为 `profile_items`、`review_projects`、`project_entries` 建索引，为 `document_target_times` 增加
`plan_value` 和 `calendar_event_time` 稀疏索引。报告随页面读取生成，无新增定时任务。所有者接口需要配置
`API_TOKENS`，整理助手继续使用独立凭据。历史记录没有启动迁移，所有者可在设置里分别预览并确认别名和时间调整。
已有的手动延期和日历原时间无法一概从旧数据判断，缺乏依据时保留现有值。

回退前暂停整理任务，从程序快照中的 `previous-skill.tar.gz` 恢复上一版本机整理脚本。执行
`docker tag memory:v0.13.1 memory:latest` 和 `docker compose up -d --no-deps --no-build --pull never clipboard`，
保留私有配置、数据卷、新增集合、索引和目标整理字段。旧服务读取原始回答时会忽略新版画像的纠正和停用状态，
恢复整理前需核对这部分差异。回退期间避免在旧版延期已关联的目标，防止再次升级时显示过期关联。

### Garmin 独立采集器

2026-12-26 已在生产 Mac 启用 `memory-garmin`。健康数据与普通记录分开存放。历史数据仅从用户提供的
Garmin 导出包一次性提取，过滤账号资料、头像和设备设置等内容。健康归档通过热层保存，按原始日界处理
每日统计，按睡眠窗口归属夜间 HRV。FIT 使用 Garmin 官方 SDK 离线解析，常驻服务不依赖 FIT SDK。
上线时核对了账号匹配、原始文件摘要、采样去重和引用完整性。首次在线采集成功，起点为启用日。
应用、数据库、备份容器及它们的配置保持不变。上线前程序快照在 `.deploy-backups/garmin-20261226-203544/`，
不停机导出的本地备份在 `backups/predeploy-garmin-20261226-203544/`。
程序快照内的 `offline/rebuild.py` 仅用于这次导出格式。使用 Python 3.12 和同目录的 `requirements.txt`，
传入恢复出的健康 ZIP 路径可在内存中复算历史汇总和序列。脚本只打印数量，不连接数据库。
这批数据的离线重算已与导入前的投影逐项比对，在线增量另由 `health_raw` 保留。

采集器使用独立 Compose 项目，无监听端口。首次部署前需要本机已有 `memory:latest` 镜像、数据库网络和热层卷。
在权限为 0600 的 `.secrets/memory.env` 中配置同一账号的 `GARMIN_API_KEY` 与现有 `MONGO_URI`。
主应用也读取该文件，生产私有 `compose.override.yaml` 在 `services.clipboard.environment` 中将
`GARMIN_API_KEY` 设为空字符串，避免重建网页服务时将密钥传给它。独立的 Garmin 项目只加载自己的编排文件。
确保 shell 没有同名变量覆盖。不要打印 Compose 展开结果、容器环境或原始数据。
在仓库根目录执行以下命令，只更新采集器。更换密钥时跳过构建，重新执行启动命令。

```sh
docker build --network=none --pull=false -f garmin/Dockerfile -t memory-garmin:local .
docker compose -f compose.garmin.yaml --env-file .secrets/memory.env up -d --no-deps --no-build --pull never garmin
```

宿主机只读检查可用以下命令。确认 `lastSuccess` 时间与计划相符、`pending` 为空、`error` 为空。
`scheduledThrough` 只代表日期已经入队。失败时先看阶段和 HTTP 状态，再查授权、网络或存储。

```sh
docker logs --tail 10 memory-garmin
docker exec memory-garmin python -c "import os; from app.db import connect; print(connect(os.environ['MONGO_URI']).health_sync.find_one({'_id':'garmin'}, {'lastSuccess':1,'pending':1,'retryAt':1,'error':1}))"
```

暂停或撤回本次接入只需 `docker stop memory-garmin`。恢复用 `docker start memory-garmin`。
更新前给现有镜像另打标签，版本回退时将旧镜像重新标记为 `memory-garmin:local` 再执行上面的启动命令。
保留健康集合、队列和热层文件。整库恢复时先停采集器，恢复后再启用。
现有异地备份覆盖普通集合和热层，附件计数只核对普通记录引用。恢复时另按 `health_files` 中已提交文件的
路径、长度和 SHA-256 核对健康归档，并检查 `health_daily`、`health_metrics` 到原始记录的引用。

## 回滚

1. 查看 `docker compose ps` 和 `docker compose logs clipboard`。
2. 二选一：
   - 从最近的 `.deploy-backups/<时间戳>/` 恢复程序文件，执行 `docker compose up -d --build clipboard`；
   - 把生产 `compose.yaml` 的镜像标签改为上一个版本（如 `memory:v0.1.0`，v51 为 `memory:50`），执行
     `docker compose up -d --no-build clipboard`。**必须加 `--no-build`**，否则会用当前代码重建并覆盖旧镜像。
4. 迁移没有改动 `entries` 和 `/data/uploads`，v51 可直接使用；切换后新增的记录只在 `documents` / `files` 中，需要时单独导出。

不要通过删除数据卷来排查应用问题。

## 异地备份（restic + 阿里云 OSS）

流程和配置见 README“备份”。restic 仓库密码存进密码管理器，另存一份到 Google Drive；**密码丢失后备份无法解密**。

### 生产 Mac 上的 OSS 直连路由与备份容器域名映射

2026-12-22 至 24 日，备份按时启动，但访问上海 restic 仓库时 TLS 握手超时。杭州附件副本也无法完成握手。
12 月 24 日在 macOS 的 Wi-Fi 服务上为两个桶当时各自解析出的 IPv4 地址添加了经本地网关的 `/32` 路由。
Astrill 保持连接，站点过滤和应用配置未改。15:39（上海时间）补备成功，快照 `9e4335d8` 包含 316 个记录版本，
48 个附件校验通过。另用 `restic --no-lock --no-cache check --read-data` 读完仓库数据，21 个快照检查通过。

2026-12-25 凌晨备份再次超时。两条路由仍在，上海桶的 DNS 已返回另一个走 VPN 的地址。
在备份容器里对照验证，使用同一桶域名时新地址握手超时，原直连地址证书校验通过。
生产私有 `compose.override.yaml` 的 `services.backup.extra_hosts` 现将两个桶的完整域名分别映射到上述直连地址，
保留 HTTPS、证书校验和签名域名。只重建了 `memory-backup`，未修改 Astrill、系统 DNS、路由、应用或数据库配置。
06:49（上海时间）补备成功，快照 `6577340e` 包含 317 个记录版本，48 个附件校验通过，22 个快照全量检查通过。

- Wi-Fi 的两条 `/32` 路由对本机所有应用生效，域名映射只在备份容器内生效。公网 DNS 轮换时无需跟随变更。
  如果 OSS 停用原 IP，或局域网网关改变，需重新核对映射和路由。用 `docker inspect --format '{{json .HostConfig.ExtraHosts}}' memory-backup`
  和容器内的 `getent ahostsv4 <桶域名>` 核对实际目标，再用宿主机的 `networksetup -getadditionalroutes Wi-Fi`
  和 `route -n get <目标 IPv4>` 核对出口。仅查询区域端点或宿主机 DNS 不能反映容器实际访问的 IP。
- 更新映射时使用原桶域名校验证书，保留其他服务设置。回滚映射时只撤销 `backup.extra_hosts` 中的这两项，
  改动前的私有配置备份在 `.deploy-backups/backup-oss-direct-20261225-vauvdj2n/`。确认无备份或检查在运行后，
  执行 `docker compose --profile backup up -d --no-deps --no-build --pull never backup`，再核对下一次调度。
  撤销后容器重新使用 DNS，若解析结果未命中直连路由，可能再次超时。
- 调整或撤销前先保存现有路由列表。`networksetup -setadditionalroutes` 会替换整个列表，撤销时只移除本次的两条，
  保留其他路由。仅当列表里只有这两条时才可用 `networksetup -setadditionalroutes Wi-Fi` 清空附加路由。
- 更改 Wi-Fi 路由会重新应用网络偏好。12 月 24 日添加路由时，DNS 从 Astrill 临时配置切回了 Wi-Fi 已保存的配置，
  当时到两台 DNS 服务器的路由仍经 VPN。12 月 25 日更新容器前后，系统均使用 Astrill 的 DNS。
  路由调整后用 `scutil --dns` 核对，勿将 VPN 内部 DNS 固定写入 Wi-Fi。

### 启用非图片 OSS 直传

1. 预备独立的私有附件主桶和跨区域私有副本桶，与 restic 仓库分开。两桶保持从未启用版本控制，开启阻止公共访问，
   保持 `attachments/` 无自动过期规则。主桶的禁止覆盖参数依赖其未启用版本控制的状态。
2. 配置跨区域复制规则，只复制 `attachments/` 下的新增和修改，并关闭删除复制。使用独立的复制角色。
   应用凭据只授予主桶该前缀的 `oss:PutObject` 和 `oss:GetObject`，备份 worker 使用副本桶该前缀的
   `oss:GetObject` 只读凭据。HEAD 使用 `oss:GetObject` 权限。生产凭据只保存在服务器私有配置。
3. 绑定附件桶的 HTTPS 端点。中国内地新 OSS 用户按阿里云要求用已备案的自定义域名、TLS 证书，并配置
   `MEMORY_OSS_CNAME=true`。主桶的 CORS 只允许实际 Memory 网页来源，允许 PUT、`Content-Type` 和
   `x-oss-forbid-overwrite`。应用自身的 CSP 由 `MEMORY_OSS_ENDPOINT` 生成准确的 OSS 来源。
4. 按部署流程更新应用和备份镜像。在服务器私有环境设置 `MEMORY_OSS_*`、`API_TOKENS` 和 `BACKUP_OSS_*`，
   保持 `BACKUP_INCLUDE_DB=true`。初次部署使用 `OSS_UPLOAD_MODE=legacy`，完成隔离桶签名、跨区域副本和恢复验收后切到
   `enabled`。使用 multipart 的脚本按 README 改成直传协议。生产环境最终验收由用户负责。
5. 故障时改用 `OSS_UPLOAD_MODE=paused` 暂停新授权和续签，保留 OSS 下载、既有上传确认及图片上传。首条 OSS 记录写入后，
   回滚到支持 OSS 读取和备份校验的版本。避免用早于该版本的镜像读取现存数据。

### 首次启用

1. OSS 新建私有 bucket，开启**版本控制**。生命周期规则：历史版本 30 天后删除，同时清理过期的删除标记。
   30 天内被覆盖或删除的对象都能找回。
2. 新建两个 RAM 用户：
   - **备份用户**（凭证放在服务器的 `.secrets/backup.env`）：只授权下面的策略，不给 `DeleteObjectVersion`、
     `PutBucket*` 或任何管理权限。
     ```json
     {"Version": "1", "Statement": [
       {"Effect": "Allow", "Action": ["oss:GetObject", "oss:PutObject"], "Resource": ["acs:oss:*:*:<bucket>/memory/*"]},
       {"Effect": "Allow", "Action": ["oss:ListObjects", "oss:GetBucketInfo"], "Resource": ["acs:oss:*:*:<bucket>"]},
       {"Effect": "Allow", "Action": ["oss:DeleteObject"], "Resource": ["acs:oss:*:*:<bucket>/memory/locks/*"]}
     ]}
     ```
   - **管理用户**（只放在你自己的电脑上，不放服务器）：拥有这个 bucket 的完整读写权限，用于 `forget --prune` 和恢复。
3. 给备份单独建一个 Mongo 账号：对 `memory` 只读，另加 `backup_runs` 集合的 `insert` 权限（自定义角色）。
4. 在服务器创建 `.secrets/backup.env`（变量见 README），`chmod 600`。
5. 在仓库目录运行 `scripts/fetch_backup_tools.sh`。把仓库 `compose.yaml` 里的 `backup` 服务和 `backup-work`、
   `backup-cache` 两个卷**手工合并**进生产 `compose.yaml`（不要覆盖整个文件），然后执行
   `docker compose --profile backup build backup`。
6. 初始化仓库（只做一次）：`docker compose --profile backup run --rm backup sh -c 'restic $BACKUP_RESTIC_OPTIONS init'`。
7. 先试跑：`docker compose --profile backup run --rm backup python scripts/offsite_backup.py run --once`，
   再执行 `... check --read-data`。确认 `backup_runs` 里有 `ok: true` 的记录，用 `restic snapshots` 能看到 snapshot。
   运行结束时出现 `Remove(<lock/...>) failed` 说明备份用户缺少 `locks/*` 的删除权限：残留锁会让 `check` 失败。
   补上权限后，在没有 restic 运行时执行 `restic $BACKUP_RESTIC_OPTIONS unlock --remove-all` 清理
   （不带 `--remove-all` 不会删除 30 分钟内的锁，每次 `run --rm` 的容器主机名都不同），再用 `list locks --no-lock` 确认为空。
   构建时 pip 需要联网；默认代理是 `http://host.docker.internal:7897`，可用 `BACKUP_BUILD_PROXY` 覆盖，不读 shell 的 `HTTPS_PROXY`。
8. `docker compose --profile backup up -d backup` 常驻。`scripts/backup_memory.py` 只在部署前手动运行，不配置定时任务
   （2026-12-03 核实：服务器上的用户和 root crontab、launchd 中都没有它的定时任务，此前只在 11-29 部署时手动运行过一次）。

### 保留策略（管理用户，在你的电脑上执行）

每周或每月执行一次。这里需要用管理用户的 AK，并使用同一个 `RESTIC_REPOSITORY`、`RESTIC_PASSWORD`：

```sh
restic -o s3.bucket-lookup=dns -o s3.region=oss-cn-<region> forget --host memory --tag daily \
  --keep-daily 7 --keep-weekly 4 --keep-monthly 3 --prune
```

被 prune 掉的对象在 OSS 的历史版本里还会保留 30 天。服务器上的备份用户删不掉数据，所以备份不会被服务器上的误操作或勒索软件清空。

### 恢复

1. 从成功的 `backup_runs` 选择 `kind=backup`、`ok=true`、`includeDb=true` 的最新 `snapshotId`，新备份的
   `checks.ossFiles` 记录通过副本校验的对象数。使用有读权限的账号恢复到空目录。仓库只读时加 `--no-lock`。
   执行 `restic restore <snapshotId> --no-lock --target /restore`。
   恢复出的目录是 `/restore/work/dump/memory/`（数据库）、`/restore/data/hot/files`、`/restore/data/uploads`。
2. 先导入到新库核对。mongorestore 的 URI 只指定连接和认证参数，数据库名由命名空间参数指定。
   执行 `mongorestore --uri=<不带库名的连接地址> --dir=/restore/work/dump --nsFrom='memory.*' --nsTo='memory_restore.*'`。
3. 给恢复进程提供用于读取该附件桶的 `BACKUP_OSS_*`，再执行
   `python scripts/offsite_backup.py verify-restore --hot-root /restore/data/hot/files --mongo-uri <mongo>/memory_restore --expected-documents <dump.documents>`。
   主桶丢失时，从跨区域副本按原 key 复制到新的私有主桶，核对长度和 ETag，绑定 HTTPS 域名并恢复 CORS 和复制规则，
   再用新桶配置验证一次后切换应用。恢复读库时可以先指向副本做只读校验。
   报告 `ok: true` 才继续；`pendingVersions` 会在应用启动时自动补完。
4. 停应用，把文件拷回数据卷的 `hot/files`、`uploads`，再把数据导入正式的 `memory` 库，然后启动应用并检查 `/api/health/storage`。
   导入正式库前，先用 `scripts/backup_memory.py` 备份现有数据。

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

2026-12-03：新增每日异地备份 worker（`scripts/offsite_backup.py`、`backup/Dockerfile`，restic 0.20.0 + MongoDB
Database Tools 100.20.1），不停写，结果写入 `backup_runs`；应用代码与版本号未变。已用 mongomock 单元测试、本地
MongoDB 8.0 容器和本地文件系统 restic 仓库验证备份、增量、`check --read-data-subset`、恢复和 `verify-restore`。
同日在生产启用：仓库 `s3:https://oss-cn-shanghai.aliyuncs.com/david-memory/memory`（`s3.region=oss-cn-shanghai`），
首个 snapshot `00cabc53`（64 个文档版本、15 个已挂载文件全部核对通过），`check --read-data-subset=5%` 通过。
默认外网域名可直接访问，不需要 CNAME。v51 迁移早已完成，`scripts/migrate_v51.py` 及其测试已删除。

2026-12-03：v0.4.0，首页状态按钮可点击，进入“系统状态”子页面；数据库、文件存储、磁盘空间、异地备份和备份检查
出现异常时显示橙色或红色告警，用户点“收到”后才变回绿色，所有设备同步（见 README“功能”和 `GET /api/status`）。
状态只在打开页面时查一次，之后在子页面手动“重新检查”。新增接口 `GET /api/status`、`POST /api/status/acks`，
可选配置 `BACKUP_MAX_AGE_HOURS`（默认 30），新集合 `status_incidents`、`alert_acks` 首次写入时自动创建，不需要索引或迁移。
应用的 Mongo 账号需要能读 `backup_runs`、读写这两个新集合。异地备份启用前，备份项显示“还没有备份记录”，不告警。
已通过 mongomock 单元测试，并在 393 px 的 Chromium 视口用两个独立浏览器上下文验证：一台点“收到”后，另一台
“重新检查”即变绿，新打开的设备直接是绿色；打开页面只请求一次状态，打开子页面不会再请求。

2026-12-04：v0.6.0 已在生产上线并更新本机 `memory-analysis` skill。生产容器健康，现有 71 条有效记录、74 个版本。
已核对首页、PWA 缓存版本、存储健康、待回答接口及助手私有笔记的权限。
旧镜像保留为 `memory:pre-v0.6.0`，部署前备份位于 `.deploy-backups/v0.6.0-20261204-075047/`。

2026-12-04：v0.6.1 已在生产上线并已同步本机 `memory-analysis` skill。容器健康，部署前后均为 72 条有效记录、75 个版本。
通过生产宿主机核对存储、首页和 PWA 缓存版本，并手动触发 LaunchAgent，确认“记忆整理”显示 09:01 的成功执行时间。
公网入口仍受 Cloudflare Access 保护。程序备份位于 `.deploy-backups/v0.6.1-20261204-085904/`，数据备份位于
`backups/memory-daily/20261204-085919/`，可用 `memory:v0.6.0` 回滚应用镜像。

2026-12-04：v0.7.1（`1ad0ad0`）已在生产上线，修复 OSS 附件下载。隔离单元测试 163 项通过。
宿主机确认容器、存储和 PWA 缓存正常，部署后有 76 条有效记录、79 个版本。部署只替换应用容器，
`memory-backup` 容器未重建或重启。部署前快照位于 `.deploy-backups/v0.7.1-20261204.0CFt7bTX/`，
可用 `memory:v0.7.0` 回滚应用镜像。

2026-12-12：v0.8.0（`6509403`）已在生产上线，并已同步 02:30 LaunchAgent 使用的全局 `memory-analysis` skill。
171 项隔离单元测试和隔离 Chromium 冒烟测试通过。宿主机确认应用、存储、PWA 和目标日历接口正常，部署前后均为
128 条有效记录和 136 个版本。MongoDB 和 `memory-backup` 容器保持运行。只读预览发现 128 条待整理，共 13 批，留待夜间任务处理。
旧程序及全局 skill 快照在 `.deploy-backups/v0.8.0-20261212-153453.JqKFzD/`，配套数据备份在
`backups/predeploy-v0.8.0-20261212-153453.JqKFzD/20261212-153457/`。回滚应用使用 `memory:v0.7.1`。

2026-12-12：v0.9.0（`190bea3`）已在生产上线。175 项隔离单元测试和 Chromium 冒烟测试通过。
Node 基础镜像拉取阻塞，本次在宿主机按锁文件构建前端并校验产物 SHA-256，运行镜像复用 v0.8.0 的 Python 依赖。
临时构建配方保存在部署快照中。宿主机核对首页、PWA 缓存、存储健康、按日和按周接口均正常。
部署前后均为 128 条有效记录和 136 个版本，MongoDB 和备份容器保持运行。可用 `memory:v0.8.0` 回滚应用。
部署快照位于 `.deploy-backups/v0.9.0-20261212-170922.hoOvcf/`，配套数据备份位于
`backups/predeploy-v0.9.0-20261212-170922.hoOvcf/20261212-171604/`。

2026-12-12：v0.9.1（`2fe4300`）已在生产上线。176 项隔离单元测试和 Chromium 冒烟测试通过。
前端在宿主机按锁文件构建，候选镜像以本地 `memory:v0.9.0` 为基础，构建配方和前端 SHA-256 已保存到部署快照。
宿主机核对首页与构建产物一致，确认 PWA 缓存、存储健康、回忆列表与目标周历正常。
部署前后均为 129 条有效记录和 137 个版本，MongoDB 和备份容器保持运行。可用 `memory:v0.9.0` 回滚应用。
部署快照位于 `.deploy-backups/v0.9.1-20261212-184433.DcBF8F/`，配套数据备份位于
`backups/predeploy-v0.9.1-20261212-184433.DcBF8F/20261212-184552/`。

2026-12-12：v0.10.0（`ce781fc`）已在生产上线。176 项隔离单元测试和 Chromium 冒烟测试通过。
宿主机用 Node.js 22 按锁文件构建前端，基于 `memory:v0.9.1` 离线构建镜像。该旧镜像保留供回滚。
应用容器健康，宿主机核对首页与构建产物一致，PWA 缓存版本和存储检查通过。部署前后均为 130 条有效记录和
138 个版本，MongoDB 和备份容器未重启。部署快照位于 `.deploy-backups/v0.10.0-20261212-194029.PF62dz/`，
配套数据备份位于 `backups/predeploy-v0.10.0-20261212-194029.PF62dz/20261212-194212/`。

2026-12-12：v0.10.1（`6ef9983`）已在生产上线。首次编辑后显示「历史版本」，界面隐藏图片文件名。
176 项隔离单元测试和 Chromium 冒烟测试通过。宿主机按锁文件构建前端，基于 `memory:v0.10.0` 离线构建应用镜像，旧镜像保留供回滚。
应用容器健康，宿主机核对首页、PWA 缓存版本和核心存储。部署前后均为 130 条有效记录和 138 个版本，MongoDB 和备份容器未重启。
程序备份位于 `.deploy-backups/v0.10.1-20261212-201205.1rxH1L/`，配套数据备份位于
`backups/predeploy-v0.10.1-20261212-201205.1rxH1L/20261212-201208/`。

v0.1.0 已验证：mongomock、独立 MongoDB 8.0 测试容器、只读根文件系统的 Docker 镜像、Chromium 桌面与移动视口模拟。
iOS Safari 和 Android 真机未实测。
