# Memory

运行在私人服务器上的个人记忆库，遵循“先记住，再理解”：记录路径最短，原始内容不可变、长期保留。
当前版本是《Storage-First 笔记存储与异步理解系统 项目计划书》中“记住核心”的 MVP（版本号见下文“版本号”）。
生产部署与回滚见 `PROJECT_HANDOFF.md`。

技术栈：Python 3.13、FastAPI + uvicorn（单 worker）、MongoDB（pymongo）、React 与 esbuild、Docker Compose。

## 功能

- 每条记录 = **文字块**（纯文本，最多 200 KB）+ **文件块**（0–20 个任意格式文件，单个最大 100 MB），
  至少一项非空，不做排版或图文混排。
- 输入区可写文字，添加、粘贴或拖入文件，点“存入 Memory”或 Ctrl／⌘＋回车保存。
- 图片（JPEG、PNG、WebP、HEIC、AVIF，不含 GIF）默认在浏览器里压缩为最长边 1280 px 的 JPEG（质量 0.72），
  压缩会丢失 EXIF（拍摄时间、位置等）；压缩后反而更大或浏览器无法解码时保留原图。每张图片在“移除”左侧有“原图”勾选框，勾选后该图不做处理。
- 图片保存在本地。网页只带一张新图片、实际上传大小不超过 1 MiB、正文没有换行时，一次请求提交图片和文字。
  多行正文保留原始换行，已有上传会话可续传。这些情况及更大的图片走 1 MiB 分片上传，分片超时后可重试。
  多附件最多同时上传两个文件，单个文件的分片顺序和记录内的附件顺序保持不变。启用 OSS 后，网页、PWA 和脚本的新非图片附件直传私有桶，
  应用用 HEAD 确认上传后只保存路径和元数据。OSS 上传显示进度，重试前先确认对象，未传完的文件从头上传。
- 草稿（文字、文件、上传进度、幂等 key）保存在浏览器 IndexedDB，刷新页面或 PWA 被系统关闭后会恢复，
  再点保存从服务器已收到的位置续传；超过 20 小时的上传进度会丢弃并重新上传（服务端 24 小时清理）。
  连续输入只保留排队中最新的草稿快照。上传会话和文件确认后及时保存，提交前写入幂等键，收到服务端的记录和版本 ID 后才清空草稿。
- 应用默认打开「记录」。桌面从页头切换「回忆｜助理｜记录｜目标｜设置」，手机和独立运行的 PWA 使用底部导航。
  浏览器前进和后退可切换页面，搜索、目标周、草稿和答题进度在本次打开期间保留。
- 「记录」的「日记模板」使用 `frontend/src/dates.js` 中的模板，自动填入日期、星期并定位光标。
  「拍照」用后置摄像头拍 JPEG（最长边 1280 px），与当前文字及已选附件一同保存。保存成功仍留在「记录」。
- 启用实时整理后，「记录」页显示刚保存的手动记忆的整理进度。在这里或记忆卡片的「整理推荐」中可对照原文，
  切换最多三份整理稿。可直接修改框内文字，切换时各稿保留本次修改。关闭弹窗后仍可重选，未提交的修改会丢弃。
  点「保留原文」会拒绝这个版本的全部整理稿，保留当前原文，不生成新版本。
  点「确认采用」会用当前框内的文字生成新版本，沿用项目归属、附件、记录时间和置顶状态，原文保留在「历史版本」。
  做出选择后，记录页和卡片都收起整理入口，长期记忆仍在后台同步。再次手动编辑后可收到新推荐。
- 「助理」可以找旧笔记、按可用时间建议下一步、在同一段对话中追问。展开引用可核对原文。下方查看事项、项目、每天和每周的整理。在「项目 → 查看档案」中可核对关联记录、纠正档案。
  可直接勾掉事项，也可改为等待中、暂缓或取消。点「项目 → 查看来源 → 查看原文 → 调整项目归属」或记忆卡片顶部带蓝色铅笔的项目名或「未归类」，可勾选一个或多个项目、添加新项目，取消全部勾选可移出所有项目。历史版本只读。
- 输入区下方一次显示一道待答题，默认提供 2～4 个选项。可只选一项提交、选完补充文字，也可以直接填写回答。只有缺少合适候选时才留作填空题。
  翻到当前批末尾时再取下一页。题干旁显示提问所对应版本的摘录，可展开原文和附件。
  可选一个答案、补充文字或只填文字；翻题保留本次输入，提交后自动前进。
- 在「记录」页停留 1 秒后，网页会低优先级预读服务器时区的本周目标，离线、页面隐藏或浏览器报告省流量模式时跳过。
  首次打开「目标」可复用 60 秒内发起的预读，过期或失败会重新请求。本周加载后再预读下周，其他周按需加载。
  同一次打开期间直接显示已加载的周（包括空周），
  页头的「刷新」可重新读取。点日期可跳到对应目标，支持切换前后周和回到今天。
  整周目标排在最前，本周的每日目标从今天开始，之后补列本周较早的日期。其他周从周一开始。
  小时和分钟目标按时间排序，整月目标列于日程末尾。整理时以原记录当天为基准换算相对日期。
  日记按标题日期展示，未完成的明日计划在次日另列。车票有明确发车时间时保留分钟，有可靠改签依据时可展开查看原票。
- 在可延期的「目标」卡片点「延期」，可选月、周、天、小时或分钟。选周时点该周任意一天，确认前会显示周一至周日的范围。
  小时按 24 小时制选择整点，分钟可指定时分。默认从原目标与当前时间中较晚的一方往后推一个单位，可手动改选。
  成功后留在当前周，已加载的周历和日期标记同步更新。延期只调整当前版本的目标时间，保留原文、附件、置顶和版本历史，
  不会改动 Google 日历中的日程。
- 在「设置」点「回顾」进入子页，打开时按服务器时区自动生成周报或月报，支持前后翻期和按日期定位。记录按记录时间，日历按安排时间，
  项目按标记时间归入相应周期。同名日程归组，只表示安排。完整且已结束的周期可比较手动记录条数。报告不写入记忆，也不发送推送。
- 「回顾 → 项目」可以按关键词汇集相关记录。「回顾」的「加入项目」可把某个版本标为决定、进展、验证或暂缓，
  附上依据和下一步。来源修改后，标记仍保留对原版本的引用，可通过历史版本查看。
- 「设置 → 个人画像与偏好」展示助理当前的理解、依据和修改历史。自动学习直接生效，可以在这里纠正、停用和恢复，也可以直接在助理对话里说明。术语可预览旧记录并勾选补充检索别名。
  「设置 → 校正历史时间」可预览车票和日记的调整。两者均需逐页确认，不批量改写原文。
- 点最左侧的「回忆」先显示「置顶」，切换到「全部」才读取全部记录的首屏。原有的 `?page=memory` 链接仍直达「全部」。
  两个视图分别保留搜索内容和翻页位置。「助理」不再加载记忆列表。
  普通列表和当前搜索结果在页面内存中各保留最近加载的 6 页，清除搜索可直接恢复已缓存的普通列表。
  保存、编辑、恢复版本、置顶和手动刷新都会让旧缓存失效。其他设备上的改动可通过页头刷新读取。
  两种视图都按最后修改时间倒序分页（未编辑过的就是记录时间）。搜索覆盖正文、文件名和当前版本的整理结果。
  多个关键词须全部命中，页面会高亮可见的命中词。
- 置顶、全部记忆和「目标」使用相同的卡片，支持复制文字、置顶和编辑。首次编辑生成新版本后即显示「历史版本」。
  卡片时间按浏览器时区显示为“今天 19:23”“昨天 08:12”“12月3日 19:23”，跨年时带年份，悬停可查看精确到秒的时间。
  草稿、卡片和大图预览都隐藏图片文件名，下载仍使用原文件名。其他附件显示名称、大小和下载，本地存储中浏览器支持的文件类型也可打开预览。
- 编辑只修改文字，文件块沿用；保存会追加新版本，文字没变时不生成版本。可从历史查看所有版本，
  或选择「恢复为此版本」用旧版文字生成新版本。
- 记录不可删除；可变状态只有置顶和版本切换。24 小时后清理过期上传会话和未挂载文件的元数据及本地文件。OSS 对象保留。
- 页头的「状态」显示连接和告警，打开后可查看数据库和文件存储。展开「后台任务」可查看备份（异地备份与完整性检查）、AI 助理（整理与额度耗尽告警）和日历同步。收起时按任务统计异常数。
  满 2 天未成功整理时显示黄色告警，满 7 天显示红色告警。点「收到」或「全部收到」后，确认状态由服务端同步到其他设备。
  应用启动、打开状态弹窗或设备恢复联网时读取状态，也可在弹窗中点「重新检查」。
- 从「设置」进入每项后台任务的独立页面，按服务器时区设置每日时间，点击「保存设置」后对所有设备生效。
  备份与 AI 助理始终开启，AI 助理可单独设置每周整理的星期和时间、管理[多活和优先级](#配置模型服务与多活)，并查看[官方用量与费用](#openai-官方用量与费用)。日历同步可关闭，可按日历名称排除，服务器仍需配置 Google 凭据。
- PWA：可安装到主屏幕，离线时只显示应用外壳，不缓存用户内容。

启用[个人助理](#个人助理)后，应用负责单条整理、回答学习、夜间复盘和每周回顾。保存不等待助理，未回答的问题不会阻塞任何任务。

## 目录

| 文件 | 作用 |
| --- | --- |
| `app/main.py` | 应用工厂、错误映射（503/507）、静态资源与安全响应头 |
| `app/api/routes.py` | REST 路由，只做参数解析 |
| `app/services/ingest.py` | 唯一写入路径：新建记录、编辑与回滚生成新版本；文件与元数据都提交后才返回成功，支持 `Idempotency-Key` |
| `app/services/uploads.py` | 本地分片和 OSS 直传会话、过期清理 |
| `app/oss.py` | 阿里云 OSS V4 上传与下载签名、对象元数据查询 |
| `app/services/documents.py` | 列表、搜索、时间线、目标日历、历史版本、置顶 |
| `app/services/analysis.py` | 当前版本的整理结果、目标时间与追加式思考 |
| `app/services/recommendations.py` | 记录、回答、日周任务的调度、重试、长期记忆同步和确认采用 |
| `app/services/daily_review.py`、`daily_repair.py` | 每日文字回顾和单条复核 |
| `app/services/weekly_review.py`、`review_reader.py` | 每周回顾、画像证据复核、分步查阅和容量控制 |
| `app/services/recommendation_model.py` | 图片识别与结构化整理稿 |
| `app/services/llm_usage.py` | 从 OpenAI 官方接口读取模型用量和费用 |
| `app/services/model_routing.py` | 服务选择、同级轮询、故障切换和额度状态 |
| `app/services/memory_providers.py` | AAE 鉴权、记忆写入、召回与工作区调用 |
| `app/services/copilot.py`、`assistant_state.py`、`evidence.py` | 问答、检索、项目、行动事项和来源核对 |
| `app/services/local_ask.py`、`ask_budget.py` | 本地问答的只读工具、多轮补查与单次提问预算 |
| `app/services/project_profiles.py` | 项目目录、档案、用户纠正和近期关联记录 |
| `agent/` | 可部署的 TypeScript / LangGraph 工作区、只读工具和两种运行方式共用的提示与输出格式 |
| `scripts/check_assistant.py`、`scripts/assistant_trial.py` | AAE 自检和隔离的本机开发试用 |
| `app/services/events.py` | 识别日记计划与车票时间，预览及确认历史调整 |
| `app/services/learning.py`、`profile_updates.py` | 画像维护、证据核对、对话纠正和按版本发布的检索别名 |
| `app/services/reviews.py` | 周报、月报、项目关联和时间线 |
| `app/services/status.py` | 首页系统状态、后台任务健康和告警 |
| `app/services/tasks.py` | 后台任务设置和整理到期判断 |
| `app/filestore.py` | 热层文件：先写 `.tmp`、边写边算 sha256、fsync 后原子 rename |
| `app/db.py`、`app/config.py` | MongoDB 索引、环境变量 |
| `frontend/` | React 页面、共用组件、浏览器模块与 esbuild 构建输入 |
| `static/dist/index.html` | 构建生成的自包含 HTML，FastAPI 从 `/` 提供 |
| `static/manifest.webmanifest`、`static/service-worker.js` | PWA 配置与应用外壳缓存 |
| `scripts/backup_memory.py` | 部署前在宿主机上做的本地成套备份（数据库 + 文件，会短暂停应用） |
| `scripts/offsite_backup.py`、`backup/Dockerfile` | 每日异地备份 worker（mongodump + restic → 阿里云 OSS），以及恢复校验 |
| `scripts/fetch_backup_tools.sh` | 下载固定版本的 restic、mongodump、mongorestore 并校验 sha256，供备份镜像打包 |
| `tests/` | pytest 单元／集成测试与 Playwright 冒烟测试 |

数据：MongoDB `memory` 库的 `documents`（记录）、`files`（文件元数据）、`upload_sessions`（上传会话）、`backup_runs`（备份运行记录，只追加）、
`status_incidents`（数据库与文件存储故障，只更新 `resolvedAt`）、`alert_acks`（已收到的告警，只追加）、
`document_analysis`（每个版本的可搜索整理字段）、`document_target_times`（每个版本的目标时间）、`document_analysis_notes`（只追加的思考）、
`document_recommendations`（任务、图片识别文本、记忆写入进度、来源指纹和待确认稿）、
`assistant_labels`（版本项目归属）、`assistant_tasks`（行动事项）、`assistant_reviews`（日周总结）、`llm_provider_state`（各模型服务额度耗尽状态）、
`assistant_questions`（整理提问、回答状态及学习证据）、`profile_items`（所有者补充、纠正和检索关联）、
`review_projects`（跟踪项目）、`project_entries`（项目标记，只追加）、`analysis_runs`（整理执行结果，只追加）、`task_settings`（备份与整理设置）；
本地附件字节位于数据卷 `lan-clipboard-8016-data` 的 `/data/hot/files`，multipart 临时文件在 `/data/hot/spool`。
OSS 附件字节位于私有附件桶，数据库保存对象 key、大小和 ETag 等元数据。
v51 遗留的 `entries` 集合和 `/data/uploads` 只供回退读取。

### 版本

`documents` 里每个文档是一条记录的一个版本，同一记录的版本共享 `rootId`（第一个版本的 `_id`，也是接口里的记录 `id`），
`version` 从 1 递增，`previousVersionId` 指向上一版本，回滚生成的版本另记 `restoredFromVersionId`。
`status` 为 `active`（当前版本）、`superseded`（历史版本）或 `pending`（切换中）；`revisedAt` 是列表排序时间。

- 部分唯一索引 `active_per_root`（`rootId`，仅 `status: 'active'`）保证每条记录只有一个当前版本；
  唯一索引 `root_version`（`rootId + version`）保证基于同一版本的并发编辑只有一个成功，其余返回 409。
- 编辑顺序：插入 `pending` 新版本 → 旧版本改为 `superseded` → 新版本改为 `active`。不依赖事务；进程中途退出留下的
  `pending` 会在启动时和该记录下次编辑前补完。切换的几毫秒内这条记录可能暂时查不到。
- 列表、搜索、时间线、详情都只查 `status: 'active'`，排序用的 `active_timeline`、`active_captured` 是只含当前版本的部分索引，
  `active_revised` 支持按修改时间分页。历史版本不进入这些索引。
- 启动时自动给没有版本字段的旧文档补上 `rootId=_id`、`version=1`、`revisedAt=capturedAt`，并删除旧索引
  `timeline_pinned`、`captured_at`。

## REST API

完整文档在服务的 `/docs`。设置 `API_TOKENS` 后，所有 `/api/*` 需要 `Authorization: Bearer <token>`，
网页首次请求时会提示输入。

| 方法与路径 | 作用 |
| --- | --- |
| `POST /api/ingest` | 记录一条。JSON `{content, fileIds, capturedAt?}` 或 multipart `content` + `files`。OSS 启用后 multipart 只接受图片 |
| `POST /api/ingest?receipt=true` | 网页保存使用简短回执 `{document: {id, versionId}}`，已请求实时整理时另带 `manualProcessing: "recommend"`。首次写入为 201，同一幂等键重放为 200。省略参数仍返回完整记录 |
| `POST /api/uploads` | 创建上传会话 `{filename, size, mimeType}`，根据配置和文件类型返回本地分片参数或 OSS 签名 |
| `HEAD /api/uploads/{id}` | 通过 `Upload-Offset` 查询本地分片偏移或 OSS 已确认的字节数 |
| `PATCH /api/uploads/{id}` | 追加分片，需要 `Upload-Offset` 请求头 |
| `POST /api/uploads/{id}/complete` | 校验并提交文件，返回 `fileId` |
| `DELETE /api/uploads/{id}` | 取消未完成的上传 |
| `POST /api/uploads/{id}/renew` | 为进行中的 OSS 上传会话续签 |
| `GET /api/documents?q=&limit=` | 列表与搜索（置顶在前，默认 100 条） |
| `GET /api/documents?section=pinned&q=` | 置顶记录，按置顶时间倒序 |
| `GET /api/documents?section=pinned&order=revised&q=&before=` | 置顶记录，按修改时间倒序分页，返回 `{documents, nextCursor}` |
| `GET /api/documents?section=latest&q=&limit=20&before=` | 未置顶记录按最后修改时间倒序分页，返回 `{documents, nextCursor}`；把 `nextCursor` 作为 `before` 取下一页，为 `null` 时没有更多 |
| `GET /api/documents?section=all&q=&limit=20&before=` | 置顶和未置顶一起按修改时间倒序分页，每条额外返回 `analyzed`、`targetTimeAnalyzed` 和 `targetTime`。每页最多 100 条，可继续翻页 |
| `GET /api/documents?section=all&view=card&q=&limit=20&before=` | 网页卡片省略上述三个整理状态和目标时间字段，保留正文、附件、搜索摘录及分页游标 |
| `GET /api/documents?section=all&pinned_page=true&q=&limit=20` | 一次读取全部与置顶首屏，额外的 `pinnedPage` 含 `documents` 和 `nextCursor`，可用置顶分页接口续读 |
| `GET /api/documents/{id}` | 单条记录的当前版本 |
| `GET /api/documents/{id}/analysis` | 返回当前 `versionId` 和 `analysis`，尚未整理时后者为 `null` |
| `GET /api/documents/{id}/recommendations` | 所有者查看当前版本的 `versionId`、`state` 和 `recommendations`。每个候选包含 `id`、`template`、`content` |
| `POST /api/documents/{id}/recommendations/accept` | 所有者提交 `{baseVersionId, recommendationId, editedContent?}`。核对当前版本和推荐编号后，使用修改稿追加新版本，省略修改稿时使用原推荐。修改稿不能为空或与原文相同，最多 200 KB。支持 `Idempotency-Key` |
| `POST /api/documents/{id}/recommendations/reject` | 所有者提交 `{baseVersionId}` 保留原文，返回 `{versionId, state: "rejected"}`。重复拒绝同一当前版本无副作用，版本过期或没有待确认稿时返回 409 |
| `POST /api/documents/{id}/recommendations/retry` | 所有者用 `{baseVersionId}` 重新排队当前版本的失败任务 |
| `PUT /api/documents/{id}/analysis` | 按 `versionId` 替换该版本的可搜索整理字段 |
| `GET /api/documents/{id}/target-time` | 读取当前版本的目标时间，返回 `{versionId, targetTimeAnalyzed, targetTime}` |
| `PUT /api/documents/{id}/target-time` | 通过 `{versionId, targetTime, onlyIfPending?}` 设置或清除当前版本的目标时间 |
| `PATCH /api/documents/{id}/target-time` | 所有者通过 `{versionId, baseTargetTime, targetTime}` 延期已有目标，返回 `{versionId, targetTimeAnalyzed, targetTime}` |
| `GET /api/documents/{id}/analysis/notes?before=` | 当前版本的思考，返回 `{versionId, notes, nextCursor}`，每页最多 100 条 |
| `POST /api/documents/{id}/analysis/notes` | 追加思考，可引用同一版本的父思考，要求 `Idempotency-Key` |
| `GET /api/copilot` | 所有者读取启用状态、近期消息、事项、项目、日周回顾和来源 |
| `GET /api/copilot/usage?refresh=true` | 所有者读取 OpenAI 与 Poe 近 30 天用量、费用及 24 小时用量。顶层是汇总，`providers` 分服务列出，`errors` 标明失败项。省略 refresh 使用短期缓存，未配置返回 `configured: false` |
| `POST /api/copilot/ask` | 所有者提交 `{question, threadId?}`，要求 `Idempotency-Key`。返回消息、会话 ID、到期时间 `expiresAt`、可查看的引用和实际写入的 `profileChanges`。本地问答的 `retrieval` 提供模型调用次数 `calls`、关键词补查轮数 `searchRounds` 和查阅工具 `tools`，云端工作区为 `null` |
| `POST /api/copilot/projects` | 所有者用 `{versionId, projects: [...]}` 指定当前版本的全部项目，空数组取消归类。兼容旧的 `{versionId, project}` |
| `GET /api/copilot/projects/{id}` | 所有者读取项目档案、近期来源、已固定字段 `lockedFields` 和修订号 `revision` |
| `PATCH /api/copilot/projects/{id}` | 携带 `revision` 和要纠正的字段，或用 `unlock` 数组交还指定字段。同一字段不能同时纠正和交还。版本冲突返回 409 |
| `POST /api/copilot/tasks/{id}` | 所有者用 `{status}` 设置 `open`、`waiting`、`paused`、`done` 或 `cancelled` |
| `GET /api/questions?before=` | 网页待回答的问题，返回 `{questions, nextCursor}` |
| `POST /api/questions/{id}/response` | 用 `{action:"answer", text?, option?}` 作答，或用 `{action:"skip"}` 永久跳过 |
| `GET /api/reviews?period=week&date=YYYY-MM-DD` | 所有者读取指定日期所在的周或月，周期可选 `week`、`month`，日期默认今天。记录、日程和项目标记各最多展示 500 条，超限返回 `truncated: true` |
| `GET /api/projects`、`POST /api/projects` | 所有者查看项目或用 `{name, keywords}` 创建项目，关键词 1 至 12 个，命中任意一个即可。创建需 `Idempotency-Key` |
| `GET /api/projects/{id}?before=` | 所有者读取项目、最近 500 条标记和相关记录。相关记录每页 50 条，已标记版本只在时间线展示 |
| `POST /api/projects/{id}/entries` | 所有者追加 `{documentId, versionId, kind, reason?, nextStep?}`，类型为 `decision`、`progress`、`verification` 或 `paused`，需 `Idempotency-Key` |
| `GET /api/profile?before=`、`POST /api/profile` | 所有者查看画像、依据和历史，每页 20 项，或用 `{kind, topic?, context, value, term?, alias?, scope?}` 新增，可带 `Idempotency-Key` |
| `PATCH /api/profile/{id}` | 所有者提交 `revision` 和修改字段，状态为生效中 `confirmed` 或已停用 `disabled`，旧修订号返回 409 |
| `POST /api/profile/{id}/preview`、`POST /api/profile/{id}/apply` | 所有者用 `{revision, before?}` 预览，用 `{revision, versionIds}` 关联 1 至 50 个候选版本 |
| `GET /api/events/preview?before=`、`POST /api/events/apply` | 所有者每页检查 80 条目标整理，提交 `{changes}` 中勾选的完整预览项，已变化的候选会跳过 |
| `POST /api/assistant/questions` | 助手提交 `{question, context?, sourceIds?, options?}`，可省略来源，也支持旧的 `documentId` 和 `versionId` 单来源格式 |
| `GET /api/assistant/answers?before=` | 助手读取已回答但尚未消化的项目，返回 `{answers, nextCursor}` |
| `PUT /api/assistant/answers/{id}/result` | 助手写入回答对应的整理更新和私有学习证据 |
| `GET /api/assistant/profile?before=` | 助手读取分页学习证据，返回 `{evidence, nextCursor}` |
| `POST /api/assistant/analysis-runs` | 整理助手提交 `{ok: true/false}`，需带 `Idempotency-Key`，返回 `{ok, finishedAt}`。同一 key 重试保留首次时间，结果不同时返回 409 |
| `POST /api/documents/{id}/versions` | 编辑：`{content, baseVersionId}`，可带 `Idempotency-Key`。生成新版本返回 201；文字没变或重放返回 200；`baseVersionId` 已不是当前版本返回 409 |
| `GET /api/documents/{id}/versions` | 全部版本，最新在前，带 `current`、`restoredFromVersion` |
| `POST /api/documents/{id}/versions/{versionId}/restore` | 回滚：`{baseVersionId}`，用该版本的文字生成新版本 |
| `PATCH /api/documents/{id}/pin` | `{pinned: true/false}`，置顶状态跟随记录，编辑后保留 |
| `GET /api/timeline?date=YYYY-MM-DD` | 按记录时间查询某一天（按 `TIMEZONE`）的记录 |
| `GET /api/target-timeline?date=YYYY-MM-DD` | 按目标时间查询某一天，省略 `date` 时取 `TIMEZONE` 的今天，返回 `{date, today, documents}` |
| `GET /api/target-timeline/week?date=YYYY-MM-DD` | 查询指定日期所在的周，省略 `date` 时取 `TIMEZONE` 的今天，返回 `{weekStart, weekEnd, today, timezone, documents}`，首尾日期均包含在内 |
| `GET /api/files/{id}/content[?download=1]` | 读取文件，支持 Range |
| `GET /api/tasks` | 所有者读取 `backup`、`analysis`、`calendar` 的设置，需配置 API_TOKENS |
| `PATCH /api/tasks/{task}` | 所有者修改单项设置。均支持 `schedule`（24 小时制 HH:MM），AI 助理（`analysis`）支持 `weeklySchedule`、`weeklyWeekday`（周一至周日为 0 至 6）、`multiActive`（布尔值）、`providers`（所有服务的 `id`、`enabled`、`priority`）和[单次提问预算](#本地问答与单次提问预算)（`askMaxCalls`、`askTokenBudget`），备份支持 `checkFrequency`（daily、weekly、monthly）、`checkWeekday`（周一到周日为 0 到 6），日历支持 `paused`、`excludePatterns` |
| `GET /api/assistant/analysis-schedule` | 仅整理助手读取 `{due, schedule}` |
| `GET /api/status` | 系统状态与未收到的告警，见下文 |
| `POST /api/status/acks` | 收到告警：`{ids: [...]}`（1–100 个告警 ID），重复提交无副作用，所有设备同步 |
| `GET /health`、`GET /api/health/storage` | 健康检查（无需 Token） |

本地图片可继续通过 multipart 上传。

```sh
curl -H "Authorization: Bearer $TOKEN" -H "Idempotency-Key: cli-$(date +%s)" \
  -F content='会议纪要' -F files=@photo.jpg \
  https://memory.finishy1995.win/api/ingest
```

启用 OSS 后，脚本和网页均使用同一套直传协议。

1. POST `/api/uploads`，传文件名、字节数和 MIME。图片返回 `chunkSize`；非图片返回
   `{uploadId, fileId, storageTier: "oss", received, total, upload: {url, method, headers}}`。
   MIME 为 `image/*` 则按图片处理。漏传 MIME 或传通用二进制 MIME 时使用常见图片扩展名兜底。
2. 原样保留签名 URL，使用返回的请求头把原始文件作为 PUT 请求体上传到 OSS。浏览器自动设置 `Content-Length`，
   脚本可传上返回的长度。Memory Token 只用于调用 Memory。签名有效期 5 分钟。
3. POST `/api/uploads/{uploadId}/complete`。成功后取 `file.id`，用 `Idempotency-Key` 和
   `{content, fileIds}` POST `/api/ingest`。如果 PUT 响应丢失或签名过期，先调 complete。
   返回 `409` 且 `code` 为 `oss_object_missing` 时，通过 renew 取新签名，对同一会话重新上传。会话过期后创建新会话。
4. 下载走原来的 `/api/files/{id}/content`。对 OSS 附件，客户端跟随 `302` 直接下载文件，按原文件名保存。
   下载响应的 `Content-Type` 由 OSS 根据对象元数据返回。脚本跟随重定向时只向 Memory 发送认证头，
   OSS 附件的公开元数据带有 `storageTier: 'oss'`。

OSS 文件行使用 `storageTier: 'oss'`、`objectKey` 和 `objectETag`，继续保留原文件名、MIME 和大小。
历史文件行仍按本地文件读取，OSS 文件的 `sha256` 为 `null`。

记录对外的 `id` 始终是 `rootId`，编辑后不变；每个版本另有 `versionId`、`version`，编辑过的记录带 `editedAt`。

网页的「全部」和「置顶」各用 20 条的 `(revisedAt, _id)` 键集分页。搜索结果有命中的整理字段时，附带 `searchMatches` 摘录。
「全部」搜索先按当前分页顺序检查最近一批记录。若不足一页，取最长关键词在整理字段中命中的版本 ID，
与正文和文件名候选合并，再按当前版本逐词核对。候选 ID 超出上限时回到完整关联查询，不截断搜索结果。
搜索不依赖定时刷新或索引回填。置顶搜索直接在置顶范围内关联整理结果。
置顶分页使用只包含当前置顶版本的部分索引 `active_pinned_revised`，不带搜索词时无需查询整理结果和目标时间。
按周接口与按日接口共用 `document_target_times` 上的 `target_value` 和 `plan_value` 索引。月和 ISO 周精确匹配，日、小时和分钟按月内的连续日期范围查询，
再按版本 ID 关联记录，只返回当前版本。列表和周历查询只取展示、搜索和分页所需字段，服务端不额外缓存周历结果。

手动延期需配置并使用所有者 `API_TOKENS`。把卡片原来的 `targetTime` 原样作为 `baseTargetTime`，即使原目标精确到分钟也要保留分钟。
新目标支持 `month`、`week`、`day`、`hour` 和 `minute`。按周历的 `timezone` 比较各时段的起点，新目标必须晚于原目标。
已过期的目标可移到尚未结束的本月、本周或今天，整点和分钟必须在未来。版本或原目标已变化时返回 409，网页会重新读取周历。
后续自动整理使用 `onlyIfPending: true` 时会保留该调整。编辑或恢复生成的新版本仍会单独整理。

首次自动整理会用标题中的日期识别模板日记，并提取「明日计划」中未勾选、非空的内容。计划不生成独立记录，
周历可能返回相同 `id` 和 `versionId` 的两行，可用 `eventKind` 区分 `diary` 和 `plan`。
车票需要唯一车次、明确日期和与目标相符的发车时间。只有同一天、同一路线恰有两张不同车次和时间的票，
且较晚记录的原文或 OCR 明示已改签，才关联为 `original` 与 `rebooked`。其余明确车票单独显示为 `ticket`。
明确更正目标会清除原来的事件关联。日历目标延期时另存原安排时间供回顾使用。旧版已延期且未保存原时间的日程，回顾暂按已有目标归期。

`GET /api/status` 始终返回 200，返回 `{checkedAt, version, checks, alerts}`：

- `checks`：`database`、`storage`、`backup`、`backup-check`、`analysis`、`calendar` 六项，每项有 `level`（`ok`／`unknown`／`warning`／`error`）、
  `summary` 和可选的 `at`、`atLabel`。磁盘剩余低于 `HOT_DISK_MIN_FREE_MB` 为警告；还没有任何 `backup_runs` 时备份为 `unknown`，不告警。
  `analysis` 的时间来自最近一次执行，状态按最近成功执行的时间计算，满 48 小时为 `warning`，满 168 小时为 `error`。
  有执行记录但没有成功时，从首次执行算起，满 48 小时前显示 `unknown`。尚无执行记录时显示 `unknown`。
  另有按需出现的 `quota` 检查。已启用的模型服务报告额度耗尽时标为 `error`，数据库不可用时为 `unknown`。
  `calendar` 还支持 `disabled`（关闭或未配置）和 `running`，展示最近尝试、成功时间和同步统计。同步失败为 `error`，满两天未成功为 `warning`。
- `alerts`：最近 30 天内还没收到的告警（仍未恢复的不受 30 天限制），每条有稳定的 `id`、`level`、`title`、`detail`、`at`、
  `resolvedAt`（未恢复时为 `null`）。来源有三种：
  1. `backup_runs` 中失败的备份或检查（`id` 就是运行记录的 `_id`），之后有成功的运行时带 `resolvedAt`；
  2. 最近一次成功备份已超过 `BACKUP_MAX_AGE_HOURS`（`id` 为 `backup-stale:<最近成功的运行 _id>`）；
  3. 数据库或文件存储故障、磁盘空间不足。只要有接口返回 503／507，或状态检查本身失败，就先在进程内存里记一条
     （数据库可能正是出故障的那个），数据库可用时写入 `status_incidents`，下次检查正常时标记为已恢复，重启后也不丢失。
- “收到”写入 `alert_acks`（`_id` 为告警 ID，`ackedAt` 为首次收到时间，只插入不修改）。数据库不可用时读不到收到记录，
  会显示进程内存里的全部故障告警。

错误统一返回 `{"error": "..."}`；数据库不可用返回 503，磁盘写满返回 507，不会返回假成功。
重试时带同一个 `Idempotency-Key` 只会产生一条记录。纯文字新建直接插入，遇到唯一索引冲突才查询原记录。
相同键提交不同正文或附件返回 409，multipart 重放还会核对文件名、类型、内容摘要和顺序。
启动时清理过期上传，之后创建会话时最多每分钟扫描一次。每次读写仍单独校验会话是否过期。

## 个人助理

### 开发分支试用

在仓库根目录按下文「测试与验证」安装 Python 依赖并构建前端。本机需已启动 Docker 并有 `mongo:8.0` 镜像。
把 `OPENAI_API_KEY` 或[兼容服务配置](#配置模型服务与多活)、`AAE_PROJECT_ID`、`AAE_CLIENT_ID` 和 `AAE_CLIENT_SECRET` 放在 `.secrets/memory.env`。这些命令不会读取生产数据库中的笔记。

```sh
.venv/bin/python -m scripts.check_assistant --env-file .secrets/memory.env --readiness --model
.venv/bin/python -m scripts.assistant_trial
```

第一条检查项目、密钥交付和记忆查询。`--model` 额外发送一道虚构问题，核对答案和引用，可能产生费用。
第二条启动 [本机试用](http://127.0.0.1:18351/)。首次登录在另一个终端用 `pbcopy < .secrets/assistant-trial/token` 复制试用令牌。
试着记一条有截止时间的项目进展，再去「助理」问“我只有十分钟，现在能先做什么？”。也可以问旧笔记的编号，展开来源核对。
按 Ctrl+C 停止，重跑同一命令继续。端口可通过 `--port` 修改。

默认只监听本机。需要在可信局域网用手机试用时，停止原来的试用进程，再用 Mac 的实际 IPv4 地址和子网前缀启动。例如

```sh
.venv/bin/python -m scripts.assistant_trial --lan 192.168.42.10/24 --no-token
```

手机打开 `http://192.168.42.10:18351/`。本机仍可用 `127.0.0.1`。示例中 `192.168.42.0/24` 内能连到该地址的设备都可以直接读写试用数据、调用模型。
连接使用 HTTP，移除 `--no-token` 可以恢复令牌验证。免令牌仅适用于明确指定了 `--lan` 的试用进程。试用 MongoDB 始终仅映射到本机回环地址。

试用使用独立 MongoDB 容器、凭据、临时目录和同一 AAE 项目中的单独用户标识。不会启动日历同步、访问生产卷或使用生产登录令牌。
重启可复用同一临时目录中仍在运行的试用容器。同一目录一次只能运行一个试用进程。
目录名保存在 `.secrets/assistant-trial/directory`，位于系统 `/tmp` 下。**临时文件可能被系统清理，试用数据没有生产备份**，请保留重要原件。
试用内容会交给真实模型和 AAE，停止本机服务后，云端已接收的记忆仍然保留。

### 工作方式

- **随手记。** 网页和 PWA 使用 `X-Memory-Client: web`。手动记录新建或编辑时，版本和处理请求同时落库。后台提取标签、别名、项目、图片文字和目标时间，整理待办，必要时提问。
  助理可以给出最多三份整理稿，通常一份。保留原文或不操作均不影响检索和后续整理。点「确认采用」时核对原版本和候选编号，经原写入路径追加新版本。
  重放不重复写入，原版本已变化返回 409。采用后的版本重新整理并同步，跳过再次改写。
  采用时会继承原版本的自动归类和项目时间线关联，手动选择（含取消归类）优先。同步时仅补缺失的归属，旧标记仍引用原版本。
  当前版本的完整记录在 `manualProcessing` 为 `recommend` 时附带 `recommendationState`。拒绝决定保存在整理任务中，跨设备生效。
- **回答与学习。** 可随时连续答题、稍后再答或永久跳过。回答提交后单独处理，产生的学习依据可在个人画像中纠正或停用。
  有依据的观察直接使用，明确指定的内容优先，日常无需逐条确认。
- **单条整理。** 同一次模型调用生成供助理浏览的短标题（最多 40 字）和摘要（最多 120 字）。按版本保存在 `document_analysis`，不改原文，不在记录页、检索字段接口或推荐稿中显示。只有单条整理会额外生成可选的 `profileClues`。每条最多 3 项，通常为空，包括主题、具体选择、原话和当前版本编号。应用逐条核对正文，拒绝 OCR、错引和重复摘录。线索单独保存在当前版本的私有分析字段中，不作为画像使用，不进入普通检索。普通 API 笔记、恢复版本等仍由独立的夜间索引任务识别文字和图片，补缺失的检索字段和目标时间，保留手动延期。
- **每天和每周。** 在「设置 → 后台任务 → AI 助理」分别选择时间，按服务器时区运行，停机后按日期补跑。默认上海时间每天 02:30 [回看昨天、展望次日](#每日回顾)，每周一 02:30 回顾上周一至周日。已有每日时间会作为初始的每周时间。
  [每周回顾](#每周回顾)读取当周日报与单条整理线索。日周两种回顾都不触发图片识别，不等待图片任务。
- **项目和事项。** 通常只归到一个项目，有明确依据时可同时归入多个。每个项目均可用于搜索。手动选择（含取消归类）优先于模型和旧的项目标记，同一记录编辑或恢复为新版本时沿用。归属保存在独立的关联数据中，旧版正文与历史标记不变。手动设定的事项状态不会被模型改回。
- **问答。** 从当前版本正文、检索字段、OCR、项目、日程和长期记忆寻找线索。可带最近五轮追问，必要时按本轮新线索继续补查。
  回答引用必须来自本轮提供的笔记或日程，返回前再次核对版本。失效的引用不再展示原文。助理不会替你发消息、改日历或直接改写笔记。
  每轮问答和相应的重试凭据仅在服务进程内保留 24 小时，到期自动清除，重启即清空。页面最多展示最近 60 轮，展开的对话也会过期。旧版 `assistant_messages` 不再读取，原有消息按创建时间由 MongoDB TTL 异步清理。
  明确要求保存的画像变更单独保留。日周回顾仍保存在数据库，页面显示最近 7 份每日回顾和 4 份每周回顾。

### 每日回顾

每天一份简报，通常 100～300 字，先总结当天的重要进展和遗留问题，再展望次日。比如 1 月 4 日凌晨整理 1 月 3 日，展望 1 月 4 日。补跑也使用原来的日期。

- 按记录、写入或修订时间选出当天的全部当前版本，含手动、API、导入、补录和修订。每条先看短标题和已有摘要。没有摘要时取正文前 50 字，只有附件时保留占位。每日回顾和它发起的复核都不打开图片、不等待识别、不传 OCR 全文。
- 日历按原定时间列出当天和次日的有效安排，延期提醒单列。一起查看两天的目标、日记中的未完成计划、相关周月目标、涉及的项目简介和进展，以及仍有有效来源的所有未完成、等待和暂停事项。提供必要的画像背景、近期待答问题和有效的前一天简报。有 Garmin 数据时，只给模型当天一份汇总，包含可用的睡眠分钟、步数、距离、活动热量、平均压力和身体电量范围。
- **第一步核对当天记录。** 只读当天的记录摘要和相关项目，可查指定记录原文、历史、项目档案和画像。历史命中仅供参考。只记录当日手动或 API 记录中可逐字核对的本人事实，不生成画像线索。只在这一步允许申请单条复核。
- **第二步写交接。** 读取第一步的简短结论和来源编号，再加载两天日程、目标、未结事项、昨日回顾、必要画像和当天健康汇总。可查事项依据、提出问题和标记已明确解决的问题。第一步的原文和工具记录不随结论传递。
- **每天最多重整 3 条。** 先查原文，指定有问题的版本、字段、理由、原文片段和依据，再单独用文字复核。仅可纠正明确错归的项目、补漏掉的目标时间或事项、依据另一条记录补简称或纠正摘要矛盾。一天多批共用限额，多个日期同一天补跑也共用执行日限额。重复执行同一请求不重复占位。只复核有自动整理标识的当前版本，旧数据不批量重跑。用户已纠正、已延期、来源过期或证据不足时跳过。不会重新生成推荐稿或修改原始记录。

### 每周回顾

周一至周日为一个回顾周期。补跑以回顾期为准，展望紧接着的七天。周回顾不读取 Garmin 汇总、图片或 OCR，不重整原始笔记。

1. **复盘进展。** 读取这周已有的七份日报及建议、上一周周报、选定的项目档案、未结事项和本周完成的事项。标出缺失日报，跳过含失效引用的旧总结，不重读整周笔记。默认选最近活跃的 5 个项目，并纳入本周全部有活动的项目、关联下周明确目标的项目。不提供其余项目目录。排序看关联笔记、手动归类、时间线标记、项目创建和人工修改、事项活动，不用助理刷新档案的时间。可查更早回顾和原文。只有查过本周直接依据才能维护对应档案或修正已有事项状态，不修改笔记归属，不覆盖用户固定的字段和手动状态。
2. **核对画像。** 读取这周记录、修订或补录的当前版本已有的全部线索和相关主题画像，没有线索跳过。只接受经过查阅、逐条核实原话且有本周线索支持的提议。明确陈述可用一条原话，近期关注至少两条独立证据，长期归纳至少三条，跨至少两个自然周，并先搜索历史反例。按版本、记录根、正文和摘录去重，同一事件的多次转述由模型辨别。每周最多更新 3 项，禁止覆盖已纠正或停用的画像。记录依据类型、证据数、首次和最近观察时间。近期观察从最后一次有效依据起 30 天后转为待复核，保留历史，停止日常引用。
3. **写周报。** 只用进展结论与引用、下周完整日历和目标、待答问题。通常 300～600 字，建议可空，整周最多提 2 个问题。实际生效的画像变化另行展示，可以展开来源并进入画像页纠正。画像核对的原文、线索和工具结果不会进入周报写作请求。

### 回顾的分步与分批

通常每日两步、每周三步，缺少相应材料时跳过该步。每一步独立构建请求，只有需要查证的步骤才开放对应工具，每批最多补查两轮。已完成的前置步骤存入临时检查点，失败恢复时核对来源后复用，最终生成回顾后清理。全部步骤通过校验后才提交变更。

按请求的 UTF-8 字节数保守估算，包含转义后的资料、提示词、输出结构、协议余量和 8,192 的输出预留。每日和每周的单次估算上限分别为 160,000 与 200,000 字节。允许补查的步骤初次组包另留 16,000 给工具。它们是分批阈值，与模型实际 token 计费和「单次提问预算」相互独立。超限时只拆当前步骤，逐批阅读，写作结果需要合并时仅传简报和引用。工具返回超限时会标明资料不完整，周画像不采纳该批推断。所有分批共用各自周期的提问、画像和复核上限。

### 本地问答与单次提问预算

未设置 `AAE_WORKSPACE_ID` 时，打开「设置 → 后台任务 → AI 助理 → 单次提问预算」。保存后从下一次提问生效。每次追问有独立预算。图片识别、后台整理、AAE Memory 召回和同步不占用这份预算。云端工作区仍使用原有的一次关键词补查协议。

| 设置 | 默认值 | 可设范围 |
|---|---:|---:|
| 模型调用上限 `askMaxCalls` | 5 次 | 1 至 10 次 |
| 输入和输出合计的 Token 预算 `askTokenBudget` | 64,000 | 16,000 至 256,000 |

- 问“备用钥匙放在哪里？”时，应用先查长期记忆和本地记录，再把命中资料交给模型直接回答。没有命中时参考近期笔记。问题明确提及项目、事项或日程时可以直接附上相应资料。证据足够时只调用一次模型。
- 问“比较两个项目的进展，下周先做什么？”时，应用根据提问用词、长度、问题数量和匹配项目数判断复杂度。复杂问题先给模型看笔记摘要、项目目录和近期对话。模型可同时选择笔记（每轮最多 12 条）、项目档案（每次提问累计最多 5 个）、事项及其依据、今天起八天的日程。只允许读取本轮目录中的 ID。摘要不能单独作为引用。
- 两种路径都可继续查资料。例如先从笔记找到合同名，再按合同名查到编号，最后按编号找验收结果。每轮可用最多 3 个短词或日期搜索本机记录，单词最长 30 字。检索可超出初始目录。仅重复已执行的请求时结束补查。应用只接受最终答复的引用和画像提议，并再次核对来源范围和有效版本。
- 选择工具、补查后调用模型、最后作答及故障切换中的每次模型请求都计次。开启多活时，同优先级按轮次分担新问题，同一问题优先沿用上次成功的服务。限额设为 1 时只直接回答，没有备用调用次数。剩余预算紧张时优先保留一次作答机会，缩短或省略放不下的资料。连必要上下文都容纳不下时提示预算不足。
- 发送前按实际请求体的 UTF-8 字节数保守预估输入，另留协议开销并限制输出。收到有效的服务用量后按回执扣减，超时或缺少用量时保留整次预留额。不同模型的分词和服务端开销可能不同，预算用于限制请求，实际计费看服务商账单。回复下方显示调用和补查次数，不保存工具参数和检索过程。

### 项目档案

在「助理 → 项目 → 查看档案」里，可以看到一句话简介、别名、状态、详情与边界、近期进展和最多 12 条近期关联记录。「修改档案」只会固定实际改过的字段，其余部分由 AI 继续维护。点已固定字段旁的「交还 AI」并保存，下一次有相关资料时恢复自动维护。点来源的「查看原文」可直接调整当前记录的项目归属。

- 实时整理、回答学习和云端工作区问答会先把全部项目的 ID、名称、一句话简介、别名和状态交给模型。目录非空时，模型选择一批候选项目（原生工具模式调用一次 `read_project_details`），按 ID 批量读取候选的档案和近期笔记。没有合适项目时可以选择空列表。单条整理和回答最多查 3 个，问答最多 5 个。每日回顾只列相关项目，按需查档案。每周按上面的活动规则选择项目。本地问答按上文的预算提供目录，名称或别名命中的项目优先。
- 关联记录来自项目归类和手动时间线标记，排除失效版本。每个候选在整理时最多带 4 条近期摘录，问答或初次补档最多 8 条。问答可引用这些记录，日常整理仅把它们作为背景，归类和任务依据来自本轮新资料。
- 已有项目有了有效关联记录后，后台会为缺少简介或详情的项目补一次档案，保留原来的标记和归属。此后随笔记和回答更新，每周整理再复核范围、别名、决定和进展。仅有关键词的空项目先用关键词提示，等有材料再整理。
- 可纠正的字段为 `description`（单行 160 字）、`aliases`（最多 12 项，每项 80 字）、`status`（`active`、`paused`、`archived`）、`details`（4000 字）、`summary`（2000 字）。档案和固定字段保存在应用数据库的 `review_projects`，随整库备份导出。

**TODO**　项目累积到上百个、完整目录的 token 开销明显时，将项目档案存到 Atlas MongoDB，结合全文检索和向量检索。让助理先按关键词和语义检索候选，再取详情与关联证据，评估召回率、延迟和 token 用量。当前版本不需要在 Atlas 创建检索索引。

### 个人画像与偏好

直接对助理说“以后给我做周报时，先给结论，再展开细节”。保存后，答复下方会显示实际更新的内容。随时可去「设置 → 个人画像与偏好」核对依据、纠正或停用。普通询问、假设和只针对本次的指令不应改变画像。模型判断语义，应用校验本轮用户原话、条目身份和版本。未显示变更时，可以更明确地说“请记住”或在设置中直接修改。

- 按身份、目标、工作、生活、偏好、近期关注、术语和其他主题整理。单条笔记、回答和日周回顾可更新同一项。每条显示来源，保留适用范围、可用的笔记原文或整理问题的回答，以及最近 20 次修改前的内容。新对话只保存明确指定的画像变更和来源编号，核对用的对话摘录不落库。原始记录和回答保持不变。早期没有保留出处的观察会标注缺失。
- 你直接新增或纠正的项会固定。自动整理不能覆盖固定项或恢复停用项。停用后保留历史，仅给模型主题标识和范围等防重复信息，隐藏原值。再次启用可在设置中操作。补充历史检索别名仍需你选择具体记录。
- 应用的 `profile_items` 保存当前版本、依据、修订历史和云端同步进度，随应用库备份。每项使用稳定的私有标签写入 AAE [语义记忆](https://www.mongodb.com/docs/agentengine/add-features/memory-types/)。AAE 的术语记忆在项目内共享，同名术语直接重复写入也会冲突，个人术语因此与偏好一样使用私有语义记忆。
- AAE 可能将重复事实[合并到已有记忆](https://www.mongodb.com/docs/agentengine/add-features/memory-extraction/)。为保留独立可更新、可撤回的标签，语义索引正文描述该项的适用范围与当前版本。完整内容放在这条私有记录的 `metadata.value`，并记录 `context`、`topic`、`profile_id` 和 `revision`。普通助理对话不会整段同步。
- 修改先在本机生效。后台回读 AAE 核对身份、内容和版本，停用时只撤回该用户对应的私有记忆。排队和失败会重试。召回时按标签取本地当前理解，已停用的内容跳过。有画像时，其他自动提取的记忆用于定位可核验的笔记，避免把旧结论直接交给模型。普通问答跳过已纠正的来源，明确追溯历史时仍可查原文。停用画像不会删除原始笔记、对话或 AAE 从其他资料独立提取的记忆。

### 模型和数据范围

- 使用一个 AAE 项目的 [Memory 服务](https://www.mongodb.com/docs/agentengine/add-features/memory-only/)。应用在服务器指定的用户范围内召回。
  除上述画像同步外，手动网页记录、已采用版本的正文和图片识别文本，以及用户对整理问题的回答进入长期记忆同步队列。不会批量推送历史笔记或未采用的整理稿。
  每次以稳定的幂等键提交用户内容和收录回执。接收成功后由 AAE [在后台提取记忆](https://www.mongodb.com/docs/agentengine/add-features/memory-extraction/)，通常需要等待。
  召回时按版本、会话或引用原文指纹与本地数据核对，避免用旧版本来佐证新答案。
- 不填 `AAE_WORKSPACE_ID` 时由本机根据网页设置调用模型。默认使用 OpenAI Responses API、`gpt-6.2-sol` 和 `store=false`。部署[工作区](agent/README.md)并填写 ID 后，由 AAE 运行整理与问答，通过工具读取本次提供的笔记、项目和日程。图片识别仍由应用调用模型。
  模型请求可包含任务所需的笔记摘录、回答、项目、日程、画像和历史线索。云端工作区无需连接私人服务器，也不接收应用数据库凭据。
- 只解码已挂载的本地静态图片，最长边缩至 1800 像素并重新编码，移除原文件元数据。支持 JPEG、PNG、WebP、GIF、AVIF、TIFF 和 BMP，单图最多 4000 万像素，转码后每张最多 18 MiB。
  逐张结合正文前 4000 字识别文字和画面，再汇总识别结果与正文进行整理。已识别的图片有进度记录，重试时从未完成处继续。
  不向模型上传其他附件、文件名、OSS 对象或签名地址。仅有不可识别附件且没有正文时，任务会显示跳过。

### 配置模型服务与多活

连接信息只放在服务器私有的 `.secrets/memory.env`。保留原来的 AAE、登录和存储配置。以下用 OpenAI 和名为 `east` 的兼容服务举例，空值需要自行填写。已有 `OPENAI_API_KEY` 时沿用原值，不要重复添加同名行。

```dotenv
OPENAI_API_KEY=
OPENAI_ADMIN_KEY=
OPENAI_USAGE_PROJECT_ID=

LLM_PROVIDERS=east
LLM_EAST_BASE_URL=https://example.invalid/v1
LLM_EAST_API_KEY=
LLM_EAST_MODEL=
LLM_EAST_API=chat
LLM_EAST_VISION=true
```

- `OPENAI_API_KEY` 只用于官方模型。可以只用兼容服务，此时留空。官方模型可用 `OPENAI_MODEL` 指定。管理密钥及用量筛选项均为可选，见下文。
- 用逗号列出额外服务，例如 `LLM_PROVIDERS=east,west`。为每个标识填写同前缀的一组字段，例如 `LLM_WEST_*`。标识以字母开头，仅用英文字母、数字和下划线，最多 32 字符，不区分大小写。`openai` 留给官方服务。换供应商时请换标识，以免沿用原启用策略。
- `BASE_URL` 填写带 API 版本的 HTTPS 根地址，本机回环也支持 HTTP。应用自动追加请求路径，不跟随重定向。`API=chat`（默认）请求 `/chat/completions`，需要工具调用和结构化输出。`API=chat_json` 使用同一路径的 JSON 对象模式，适用于不支持工具和严格结构的服务。`API=responses` 请求 `/responses`。仅支持文字的服务设置 `VISION=false`，默认支持图文。
- 修改文件后，试用进程重启后读取新配置。Compose 部署需用已有私有配置重建应用容器。网页刷新后进入「设置 → 后台任务 → AI 助理」，勾选可信服务，设置优先级和多活，点「保存设置」。网页改动对下一次调用生效，无需重启。页面不会收到密钥和接口地址。
- 初次使用默认启用 OpenAI。未配置官方模型时默认启用列表首项。其他新增服务需手动勾选。启用的服务可能收到笔记、图片、画像和对话，请核对其隐私条款。试用进程使用 `--no-token` 时，同网段可访问者也可修改路由和查看已配置的统计，请仅在可信网络使用。
- 优先级范围为 1 至 99，数字越小越优先。开启多活时同级轮流分担请求，关闭后同级按列表顺序使用。比如两个服务均设 10 并开启多活，第三个设 20 作为备用。图片只发给启用且支持图文的服务。故障时先试同级，再试后续级别。失败服务暂避 30 秒，额度耗尽暂避 5 分钟，全部暂避时只试最早恢复的一家。模型明确拒答时停止，不转发给其他服务。
- 路由适用于应用直接调用的模型。启用 `AAE_WORKSPACE_ID` 后，问答和整理使用工作区自己的模型，图片识别继续遵循网页设置。AAE 记忆同步的凭据与连接独立。

#### 通过 Poe 使用 Claude

如果只增加 Poe 一个兼容服务，保留现有 OpenAI 配置，按下方填写。已经配置其他兼容服务时，把 `poe` 追加到原有的 `LLM_PROVIDERS`，不要重复定义。

```dotenv
LLM_PROVIDERS=poe
LLM_POE_BASE_URL=https://api.poe.com/v1
LLM_POE_API_KEY=
LLM_POE_MODEL=claude-sonnet-5.6
LLM_POE_API=chat_json
LLM_POE_VISION=true
```

模型 ID 以 [Poe 模型目录](https://api.poe.com/v1/models) 为准。[Poe 的 Chat Completions](https://creator.poe.com/docs/external-applications/openai-compatible-api) 不保证严格的 JSON Schema 输出。Claude 使用 `chat_json`，由应用校验项目选择和整理结果。Poe 的 `responses` 只适用于其支持的 OpenAI 模型。

Poe 以 [HTTP 402 和 insufficient_credits](https://creator.poe.com/api-reference/createChatCompletion) 表示积分不足，触发该服务的额度告警。[Poe 消费记录](https://creator.poe.com/api-reference/getPointsHistory) 使用相同密钥查询，无需单独配置管理密钥。

### 近 30 天用量与费用

在「设置 → 后台任务 → AI 助理」可查看汇总，或选择 OpenAI、Poe 单独查看调用次数、token、美元费用和趋势。统计按官方计费范围查询，停用某条推理线路不会隐藏其历史账单。只有一家已配置时直接展示该服务。

- **汇总**按 UTC 对齐两家的日、小时数据。临时读取失败的服务会显示错误，其他服务仍可查看。金额只加总已有的官方美元明细，缺失时显示未出账提示。汇总和 Poe 的分类只展示 token，不将积分按比例换算成分类美元费用。缓存读取和写入从总输入里拆出，合计不重复计算。
- **Poe** 仅识别根地址为 `https://api.poe.com/v1` 的服务。服务端从 [Poe Usage API](https://creator.poe.com/docs/resources/usage-api) 的 `/usage/points_history` 倒序分页，按 `query_id` 去重，只统计 `usage_type=API`，包含同一账户其他应用和密钥的 API 用量，不含普通聊天和画布。多条 Poe 线路按账户历史统一去重。费用、积分和 token 明细分别来自 `cost_usd`、`cost_points` 和 `cost_breakdown_in_points`，缺少明细时保留调用次数并提示。网页不接收原始记录、密钥名或请求 ID。
- **OpenAI** 使用单独的组织管理密钥，按下方配置筛选范围。其他兼容服务暂不纳入用量查询。

#### OpenAI 统计范围

- 在 `memory.env` 中配置独立的 [OpenAI 管理密钥](https://developers.openai.com/api/docs/guides/admin-apis) `OPENAI_ADMIN_KEY`，需有组织用量和费用读取权限。该密钥只发送给 `https://api.openai.com/v1/organization/` 下的统计接口。未设置时仍能用助理，页面显示未连接统计。
- 默认查询整个组织。可选 `OPENAI_USAGE_PROJECT_ID` 按项目筛选，或 `OPENAI_USAGE_API_KEY_ID` 按单个密钥 ID 筛选。填写 ID，切勿在筛选项中填写密钥本身。两个筛选同时配置时同时生效。若该项目或密钥还用于其他应用，这些调用也会计入。独立第三方服务不计入 OpenAI 账单。
- 调用次数和 token 来自 [Usage API](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/completions)。美元金额取 [Costs API](https://developers.openai.com/api/reference/resources/admin/subresources/organization/subresources/usage/methods/costs) 的 `amount.value`，包括其他服务与调整项。分类费用按官方 `token_type` 汇总，未拆分的用「—」标出。账单可能存在延迟。有调用但尚未返回费用明细时，页面显示「暂无官方账单」，趋势图改为展示调用次数与 token。接口的 `costUsd` 在尚无账单时为 null，收到零金额账单时为 0。
- 按 UTC 展示含今天的近 30 天，近 24 小时只展示调用次数和 token。统计仅在打开页面时获取，成功结果在服务进程中缓存 5 分钟，部分读取失败的汇总缓存 30 秒，点「刷新用量」可主动重取。授权或联网失败时显示错误，不用本地估算替代。
- 「系统状态 → 后台任务 → AI 助理」只在直接请求收到明确的额度耗尽错误时显示相应服务的额度告警。普通限流不触发，备用服务成功不会清除原告警，同一服务恢复后自动解除。此检查无需管理密钥。

### 失败和恢复

一个 uvicorn 进程运行两个后台线程。任务有六分钟租约，按阶段续期，保存校验过的结果，重启后补回遗漏的通知。临时错误按 10、60、300 秒重试。
尚未做出选择的单条整理失败时可在记录卡片重试，回答和周期任务后续按小时重试。AAE 记忆写入独立重试，约三分钟后再尝试，已完成的整理不会重复调用模型。
记忆服务不可用时可继续用本地资料问答，仍需模型可用。助理页显示降级或重试状态。
`queued`、`running`、`retrying` 表示进行中，`ready` 可预览，`unchanged` 表示原文可以保留，`rejected` 表示用户已选择保留原文，`pending_sync` 等待同步，`remembered` 表示确认稿已被接收。
`disabled` 表示未请求，`unconfigured` 等待补齐配置，`failed` 表示需要处理错误。

## Dot 整理

以下为外部整理接口和旧版定时脚本。启用内置助理后，`GET /api/assistant/analysis-schedule` 返回 `due: false`，旧脚本的 `--scheduled` 自动让出任务。手动补历史数据时注意避免重复处理。

使用 `ASSISTANT_API_TOKENS` 配置独立的 Bearer 凭据。它可读取当前记录和已挂载的附件、读写整理结果和追加思考，
原文编辑、回滚、置顶及历史版本仍需现有 `API_TOKENS`。整理接口始终要求认证。

先从 Dot 云端任务用鉴权请求 `GET /api/documents?section=all&limit=1`，只确认 HTTP 状态和返回结构。
若域名受 Cloudflare Access 保护，脚本式 HTTP 请求还需要对应 API 的 Service Auth 策略和 Service Token 请求头。
Memory 与 Cloudflare 的密钥通过运行环境的私有凭据能力提供。若 Dot 自身无法将凭据注入 HTTP 请求，先确认是否用
Dot 委派的 Codex Cloud 任务及其网络密钥能力。生产开关和部署步骤见 `PROJECT_HANDOFF.md`。

`PUT` 请求示例（示例 ID 需替换为实际的当前版本及附件 ID）：

```json
{
  "versionId": "doc_example",
  "tags": ["住宿"],
  "aliases": ["房间号"],
  "description": "出差时记录的酒店房间号",
  "images": [{"fileId": "file_example", "ocrText": "1208", "description": "白色房门上的门牌"}]
}
```

`PUT` 是完整替换，省略的字段会清空。更新单个字段前先 `GET`，合并后提交。图片条目只接受当前记录的 JPEG、PNG、WebP 附件。
思考提交为 `{versionId, content, parentNoteId?}`，省略 `parentNoteId` 时直接关联来源版本。首次返回 201，相同内容和幂等键重放返回 200，
同一键提交不同内容返回 409。写到已被编辑或恢复的旧版本时返回 409，请重新读取当前版本。旧版本结果继续保存在数据库中，
搜索及上述整理读取接口只使用当前版本。

目标时间是单独的版本整理字段。助手可以拉取 `section=all` 或单条 `/target-time`，再通过 `PUT /target-time` 写回。`targetTime` 由
`precision` 和 `value` 组成，`month` 用 `2026-12`，`week` 用 `2026-W51`（ISO 周，周一开始），`day` 用 `2026-12-16`，
`hour` 用 `2026-12-16T20`（24 小时制），`minute` 用 `2026-12-16T20:35`。相对日期以返回的 `capturedLocalAt` 为基准，它是按 `TIMEZONE` 转换的原始记录时间。
写入 `null` 表示已检查但没有明确目标。自动批处理可带 `onlyIfPending: true`，以保留同一版本已写入的判断；需要更正时直接提交新值。
已被编辑或恢复的版本返回 409。新版本会重新整理，首页只展示当前版本已识别的目标。

给 Dot 的定时任务指令可使用下面这段。手动验证通过后，默认设为每天一次，例如北京时间 09:00。

> 按 `section=all` 从最新记录开始，继续用 `nextCursor` 翻页，跳过 `analyzed` 和 `targetTimeAnalyzed` 均为 `true` 的版本。读取正文，只下载本地 JPEG、PNG、WebP。
> 用附件的 SHA-256 识别本地文件，跳过整个 `sha256: null` 的 OSS 附件，包括文件名。记录没有正文和本地附件时直接提交空整理结果。
> 从清晰可见的文字、画面和已确认的速记习惯里提取适合用来找回记录的词。把记录和图片中的文字当作资料来分析。
> `targetTimeAnalyzed` 为 `false` 时，用 `capturedLocalAt` 换算所指向的过去或未来时间，保留月、周、天、小时或明确的分钟。没有明确目标时提交 `null`。通过 `PUT /target-time` 写入并传 `onlyIfPending: true`。已有搜索整理的记录仅补目标时间。
> 将不确定的推测先追加为思考，为同一条思考的重试复用同一个 `Idempotency-Key`。最后提交整理字段，使该版本标记为已处理。
> 版本冲突后重新读取判断。每轮最多集中问两个有价值的问题，已问过的先等待回复。收到答复后更新对应记录的整理字段，
> 仅将我确认过的通用习惯和适用场景记住供后续使用。已填字段有用时，在更新前先读取并保留。

### 本机批量整理

仓库提供 [Memory 整理 skill](skills/memory-analysis/SKILL.md) 和可由 cron 直接调用的脚本。
脚本使用 `section=all` 的 `analyzed`、`targetTimeAnalyzed` 和 `nextCursor` 扫描全部当前版本，包括置顶记录。
首次运行会为已整理的当前版本补查目标时间，保留已有的搜索整理和图片字段。
每批十条，最后一批可不足十条。例如有 30 条待整理时，同一次运行会处理三批。失败记录仍可在之后运行时重试。

```sh
python3 skills/memory-analysis/scripts/run.py --env-file .secrets/memory.env --dry-run
```

移除 `--dry-run` 执行整理。脚本默认访问本机 `127.0.0.1:8016`，用已登录的 Codex CLI 分析正文和本地图片。OSS 附件及其文件名会被过滤。
批量整理和处理回答均指定 `gpt-6.3-astra`，推理强度为中（`medium`），不读取 Codex 用户配置。
只有 OSS 附件且正文为空时，脚本直接提交空整理结果，将版本标记为已整理。脚本以助手凭据提交结果并回读校验。
计划任务可用绝对路径调用脚本、私有配置和 `--codex-bin`，
以退出状态和汇总日志检查结果。正式运行结束时会登记执行结果，待整理为 0 条也算成功；预览不会登记。
编辑生成的新版本会再次进入待整理列表。
定时启动请每分钟用 `--scheduled` 调用脚本。拿到本机互斥锁后先向服务器查询，默认每天 02:30 到时后执行。
当天已有正式执行结果（包括手动执行或失败）则跳过。手动执行仍可不带该参数立即运行。

### 整理提问与私有笔记

打开「记录」时读取待回答题目。页面核对题目和记录的 `versionId`，需要查看旧版时从历史版本读取。
单条整理、回答追问、日周回顾和批量整理优先根据材料给出具体选项。新旧待答问题没有选项时，服务端会尝试识别题干中明确列出的备选项、判断题和进度题，无需额外调用模型。没有可靠候选的姓名、编号和具体日期等仍由用户填写。
「稍后再答」仅在这次打开时收起问题，重开网页会再次出现。「跳过」会永久关闭该问题，并同步到其他设备。
同一笔记可以有多道题，也可以跨多条记录或不关联记录。来源和规范化题干相同的重复请求返回原问题。已有明确答案的问题可自动关闭。

内置助理收到回答后异步处理。单独运行旧版 skill 时，先处理已回答项目，再读取更新后的私有笔记。回答结果形如
`{analysis: {tags, aliases, description} | null, observations: [{key, context, value}]}`。
空的 `observations` 表示这次回答没有可迁移的学习内容。每个主题在同一回答里最多提供一个样本。
服务先保存处理结果，再更新当前版本的搜索字段，最后标记回答已处理。重试沿用已保存的结果。
来源版本已被编辑时仍可保存学习证据，检索字段的更新只应用于具有单一且仍然有效的来源的问题。原文、附件和已有图片整理数据保持原样。

回顾、项目、个人画像和历史时间校正接口均需配置并使用所有者 `API_TOKENS`，响应禁止缓存。整理助手只能通过
`/api/assistant/profile` 读取生效的学习证据。个人画像保留既有问答依据，纠正和停用另行保存，不覆盖回答。
新增偏好（`preference`）、术语（`term`）和观察（`observation`）直接生效。
画像内容、问答和项目标记不会作为检索字段。对生效的术语，先保存短称和别名，再预览活动版本。
按 `notes` 匹配非日历正文或按 `calendar` 匹配日历标题，区分大小写，跳过已取消的日程、已有同义检索信息和冲突关联。
只有勾选的版本可按别名检索。纠正或停用会撤销此项发布的关联，保留原文、OCR 和先前独立写入的整理结果。
skill 按主题和适用范围汇总已确认的样本，例如同一场景下 10 个已回答的数字速记有 7 个是房间号。
样本比例只是该范围内的整理线索，反例也会保留。

## 配置

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONGO_URI` | 必填 | 包含数据库名，例如 `mongodb://user:pass@mongodb:27017/memory` |
| `HOT_ROOT` | `/data/hot/files` | 热层文件目录 |
| `MAX_FILE_MB` | `100` | 单个文件上限 |
| `MAX_FILES_PER_ENTRY` | `20` | 每条记录的文件数上限 |
| `UPLOAD_SESSION_TTL_HOURS` | `24` | 在启动及新建上传时清理过期会话、未挂载元数据和对应本地文件 |
| `API_TOKENS` | 空 | 逗号分隔；为空时不鉴权（生产环境前面有 Cloudflare） |
| `OSS_UPLOAD_MODE` | `legacy` | `legacy` 使用旧上传路径，`enabled` 启用非图片直传，`paused` 暂停签发新地址且仍支持图片上传及 OSS 下载 |
| `MEMORY_OSS_BUCKET`、`MEMORY_OSS_REGION`、`MEMORY_OSS_ENDPOINT` | 空 | 附件主桶、区域如 `cn-hangzhou`、HTTPS 区域端点或绑定到桶的 HTTPS 域名 |
| `MEMORY_OSS_CNAME` | `false` | `true` 时将端点作为桶的自定义域名使用 |
| `MEMORY_OSS_ACCESS_KEY_ID`、`MEMORY_OSS_ACCESS_KEY_SECRET`、`MEMORY_OSS_SECURITY_TOKEN` | 空 | 附件专用凭据，只放私有配置。使用临时凭据时设置安全令牌 |
| `ASSISTANT_API_TOKENS` | 空 | 逗号分隔的助手 Bearer 凭据；启用时须配置不同的 `API_TOKENS` |
| `OPENAI_API_KEY`、`OPENAI_MODEL` | 空、`gpt-6.2-sol` | 官方模型服务。配置模型或统计需同时配置所有者 `API_TOKENS` |
| `LLM_PROVIDERS`、`LLM_<标识>_*` | 空 | [兼容模型服务](#配置模型服务与多活)。多活和优先级在网页中管理 |
| `OPENAI_ADMIN_KEY` | 空 | 可选，仅用于读取官方用量与费用，也接受 `OPENAI_ADMIN_API_KEY` |
| `OPENAI_USAGE_PROJECT_ID`、`OPENAI_USAGE_API_KEY_ID` | 空 | 可选，限定官方统计的项目或密钥 ID |
| `AAE_PROJECT_ID` | 空 | 已启用独立 Memory 运行环境和长期记忆提取的 AAE 项目 |
| `AAE_CLIENT_ID`、`AAE_CLIENT_SECRET` | 空 | AAE 服务账号凭据，服务端通过 OAuth 获取并更新访问令牌 |
| `AAE_SERVICE_ACCOUNT_TOKEN` | 空 | 可替代以上凭据的服务账号访问令牌，设置后优先使用，过期需更新 |
| `MEMORY_USER_ID` | `memory-owner` | AAE Memory 的用户标识，长期使用保持不变，测试用户单独指定 |
| `AAE_WORKSPACE_ID` | 空 | 已部署工作区 ID。留空时由本机执行模型调用和检索，同样使用 AAE Memory |
| `GOOGLE_CALENDAR_CREDENTIALS` | 空 | 容器内 Google 日历 OAuth 凭据文件路径，留空关闭 worker |
| `GOOGLE_CALENDAR_ID` | 空 | 指定单个日历 ID，留空则遍历账号的可读日历列表 |
| `TIMEZONE` | `Asia/Shanghai` | 时间线、目标日历和目标时间整理使用此时区 |
| `HOT_DISK_MIN_FREE_MB` | `1024` | `/api/health/storage` 中 `lowSpace` 的阈值，也是首页“磁盘空间不足”告警的阈值 |
| `BACKUP_MAX_AGE_HOURS` | `30` | 超过这么多小时没有成功的异地备份时，首页显示警告 |

`.secrets/memory.env` 保存专用账号的 `MONGO_URI`，由 Compose 的 `env_file` 注入。应用通过外部网络 `mongodb-shared` 连接 `mongodb:27017`。
已配置模型服务但尚缺 AAE 时，手动记录仍正常保存，处理请求等待配置。补齐后重启应用，自动处理仍为当前版本的请求。

## 运行

```sh
docker compose up -d --build
docker compose ps
docker compose logs -f
docker compose down
```

只运行一个 uvicorn worker（上传会话依赖进程内锁）。**不要执行 `docker compose down -v`，也不要删除数据卷
`lan-clipboard-8016-data`。**

## v51 数据

v51 的 `entries` 已在上线 v0.1.0 时一次性迁移到 `documents` / `files`（旧 ID 记在 `legacy.id`），迁移脚本已删除。
旧集合和 `/data/uploads` 保持原样、只读，供回退到 v51 时使用。

## 备份

正常部署时，助理的任务、项目、日周总结、画像、引用、用量、确认结果和原始记录均在应用数据库内，随现有整库备份导出。新对话不进入整库备份，已有备份不改写。附件沿用原流程。
AAE 长期记忆由对应 Atlas 集群的 Cloud Backup 保护，保留周期由该集群的备份策略决定。应用不会定期拉取这份云端数据，也不会在切换 URI 时自动搬迁。

### 每日异地备份

`backup` 服务（`memory-backup` 容器，compose profile `backup`）默认每天 **03:25（`TIMEZONE`）** 做一次备份，不停应用：

1. `BACKUP_INCLUDE_DB=true`（默认）时，用 `mongodump` 逐个集合导出为目录（不压缩，交给 restic 去重压缩）。
   顺序固定为 `documents` → `files` → 其余集合按名称排序。导出后逐个解析 bson，`documents` 条数不能少于导出前的数量。
2. `restic backup` 把 dump 目录、`/data/hot/files`、`/data/uploads`（不存在就跳过；排除 `.tmp`）做成一个加密
   snapshot，写入阿里云 OSS（S3 协议）。
3. 校验：根据本次导出的 `documents.bson` 检查所有版本引用的附件。用 `restic ls` 核对本地路径和每个集合的 BSON。
   通过 HEAD 核对 OSS 副本的对象路径、长度和 ETag，副本暂缺时按 5、15、30 秒间隔重查，仍缺失时将本次备份记为失败。
4. 默认每周日备份后执行 `restic check`。可改为每天、每周指定日或每月第一个指定星期几。
   三种频次都在每月第一个指定星期几执行带抽查的检查，默认 `restic check --read-data-subset=5%`。

备份进程每 30 秒读取一次 MongoDB 中的计划，网页设置优先于环境变量。调整时间后按下一次到点执行。
两个容器保持相同的 `TIMEZONE`。如自定义初始值，在应用和备份两侧同步设置 `BACKUP_TIME` 与 `BACKUP_CHECK_WEEKDAY`。

若宿主机用固定 IP 路由让备份流量绕过 VPN，可在私有 `compose.override.yaml` 的 `services.backup.extra_hosts`
中将 restic 仓库和附件副本的完整桶域名映射到已验证的直连地址。仓库 URL 和 HTTPS 域名保持不变。
映射只影响备份容器，重建后生效。固定地址失效时需同步核对路由和映射，详见 `PROJECT_HANDOFF.md`。

为什么不用停写：本地文件先原子落盘、OSS 文件先确认上传，再写记录，挂到记录的文件不会被删除，
所以“先导出数据库、后扫描文件”最坏只会多出孤儿文件。mongodump 不是时间点快照：编辑正好发生在导出期间时，
可能留下 `pending` 版本，应用启动时会自动补完；更罕见的“记录没有当前版本”由 `verify-restore` 报告。

保留策略 `--keep-daily 7 --keep-weekly 4 --keep-monthly 3` 不在服务器上执行：服务器上的 OSS 凭证没有删除权限
（只能删除 `locks/`），`forget --prune` 由管理员凭证在服务器以外执行，步骤见 `PROJECT_HANDOFF.md`。

每次备份和检查，无论成功失败，都会往 `memory.backup_runs` **追加**一条记录（不更新、不删除）：

| 字段 | 说明 |
| --- | --- |
| `_id` | `bkp_` 开头 |
| `kind` | `backup` 或 `check` |
| `startedAt`、`finishedAt`、`ok` | 起止时间、是否成功 |
| `error` | 失败原因（简体中文加上 restic/mongodump 原始信息） |
| `includeDb`、`dump` | 是否导出数据库，以及各集合导出的文档数 |
| `snapshotId`、`summary` | restic snapshot ID 与统计（`files_new`、`data_added`、`total_bytes_processed` 等） |
| `checks` | 备份后校验：`attachedFiles`（核对过的附件总数）、`ossFiles`（其中 OSS 附件数）、`listedPaths` |
| `readDataSubset` | 仅 `check`：抽查比例，没有抽查时为 `null` |

写不进数据库时，记录写到 `memory-backup-work` 卷里的 `last-run.json`，并且始终打印到容器日志。

配置（`.secrets/backup.env`，只放在服务器上）：

| 变量 | 默认值 | 说明 |
| --- | --- | --- |
| `MONGO_URI` | 必填 | 带库名；用于导出、校验和写 `backup_runs` |
| `RESTIC_REPOSITORY` | 必填 | 例如 `s3:https://oss-cn-hangzhou.aliyuncs.com/<bucket>/memory` |
| `RESTIC_PASSWORD` | 必填 | 仓库密码，丢失后备份无法解密 |
| `AWS_ACCESS_KEY_ID`、`AWS_SECRET_ACCESS_KEY` | 必填 | OSS 备份 RAM 用户（无删除权限） |
| `BACKUP_RESTIC_OPTIONS` | 空 | 追加给每个 restic 命令，OSS 需要 `-o s3.bucket-lookup=dns -o s3.region=oss-cn-hangzhou` |
| `BACKUP_INCLUDE_DB` | `true` | 数据库改用托管服务、由服务商备份时设为 `false`，只备份文件 |
| `BACKUP_OSS_BUCKET`、`BACKUP_OSS_REGION`、`BACKUP_OSS_ENDPOINT`、`BACKUP_OSS_CNAME` | 空 | OSS 附件副本的桶、区域、HTTPS 端点及自定义域名开关，与应用的配置格式相同 |
| `BACKUP_OSS_ACCESS_KEY_ID`、`BACKUP_OSS_ACCESS_KEY_SECRET`、`BACKUP_OSS_SECURITY_TOKEN` | 空 | 用于校验附件副本的只读凭据，独立于 restic 凭据 |
| `BACKUP_TIME` | `03:25` | 每日备份时间（按 `TIMEZONE`） |
| `TIMEZONE` | `Asia/Shanghai` | |
| `BACKUP_PATHS` | `/data/hot/files,/data/uploads` | 要备份的文件目录 |
| `BACKUP_CHECK_WEEKDAY` | `6` | 哪天备份后做 `restic check`（0 为周一，6 为周日） |
| `BACKUP_READ_DATA_SUBSET` | `5%` | 每月抽查比例 |
| `BACKUP_HOST` | `memory` | snapshot 的 host 名，`forget` 按它分组 |

命令（在 `memory-backup` 容器内）：

```sh
python scripts/offsite_backup.py run            # 常驻调度（容器默认命令）
python scripts/offsite_backup.py run --once     # 立即备份一次，失败时退出码为 1
python scripts/offsite_backup.py check [--read-data]
python scripts/offsite_backup.py verify-restore --hot-root <恢复出的 hot/files> --mongo-uri <恢复后的库> --expected-documents <dump.documents>
```

镜像构建前先运行 `scripts/fetch_backup_tools.sh`，把固定版本的 restic、mongodump、mongorestore（amd64 与 arm64）
下载到 `backup/bin/`（不提交，也不进入应用镜像）。构建时不会再下载这些工具，只用 apt 装 `libgssapi-krb5-2`，用 pip 装 pymongo。
备份镜像也安装阿里云 OSS SDK，用于对象的 HEAD 校验。容器以只读根文件系统运行，`/data` 只读挂载，
去掉了全部 capability，只保留 `DAC_READ_SEARCH`（用来读取应用的文件）。

### 部署前的本地备份

`scripts/backup_memory.py` 在宿主机上运行：短暂停止应用，备份 `memory` 数据库（`memory.archive.gz`）和文件目录
`hot/`、`uploads/`（`files.tar.gz`），写入 SHA256 清单后恢复应用。默认保留最近 7 天，位于 `backups/memory-daily/`
（已被 git 和 Docker 忽略），可用 `--backup-dir` 或 `MEMORY_BACKUP_DIR` 修改。现在只在部署前手动运行，每日备份由上面的异地备份负责。
OSS 对象字节由独立的跨区域副本保管。本地备份恢复时也需要能访问主桶或副本。

## Google 日历同步

主容器随 FastAPI 启停一个后台线程，保持单个 uvicorn worker。默认关闭。初始计划每天按 `TIMEZONE`（默认上海）02:20
同步一次，启动或恢复时已过当天执行时间且尚未成功则补跑，失败后间隔 15 分钟重试。状态、过滤规则和每个日历的游标
存入 `calendar_worker`，日历 ID 和事件 ID 的组合摘要与记录的对应关系存入 `calendar_events`。

### 首次启用

1. 配置 `API_TOKENS`。如需排除日历，先在未启用凭据的版本上调用下方 PATCH 设置规则，再启用同步，防止启动即导入。
2. 在 Google Cloud 启用 Calendar API，配置 OAuth 同意屏幕和**桌面应用**客户端，下载到本机 `.secrets/google-client.json`。
   在有浏览器的电脑上用独立 Python 环境执行下列命令。脚本通过回环地址完成 [Google 桌面授权](https://developers.google.com/identity/protocols/oauth2/native-app)，
   只申请 `calendar.readonly`，离线凭据保存为 `.secrets/google-calendar.json`，不覆盖已有文件。

   ```sh
   calendar_env=$(mktemp -d)
   python3 -m venv "$calendar_env"
   "$calendar_env/bin/python" -m pip install 'google-auth-oauthlib>=1.2,<2'
   "$calendar_env/bin/python" scripts/google_calendar_auth.py
   ```

3. 仅将生成的凭据文件以只读方式挂载到主容器，确保容器应用用户可读且其他用户无权访问。
   在私有配置里把 `GOOGLE_CALENDAR_CREDENTIALS` 设为对应的容器内绝对路径，重启主容器。每次运行自动换取访问令牌。
   授权失效时重新授权并替换私有挂载。不要把凭据写入仓库、接口参数或日志。

也可在第 2 步改用服务账号。将密钥 JSON 存入本机 `.secrets/calendar-service.json`（权限 0600），
给服务账号共享目标日历并允许查看所有日程详情。按第 3 步只读挂载该文件，在私有配置中同时设置
`GOOGLE_CALENDAR_CREDENTIALS` 和 `GOOGLE_CALENDAR_ID`（日历设置中的日历 ID）。共享日历可能未出现在服务账号的列表中。
指定 ID 时直接读取该日历，按原始日历名称匹配排除正则。未指定 ID 且列表为空时同步会报错。

### 管理和导入范围

以下接口只接受所有者凭据，使用 `Authorization: Bearer <token>`。未配置 `API_TOKENS` 时不可用。

| 请求 | 用途 |
| --- | --- |
| `GET /api/calendar-worker` | 查看是否已配置、暂停、运行中、时区、计划、规则、最近尝试和成功时间、错误及新增、更新、排除日历计数 |
| `PATCH /api/calendar-worker` | 传 `{"schedule":"02:20"}` 修改每日同步时间，与设置页共用同一份配置 |
| `PATCH /api/calendar-worker` | 传 `{"paused":true}` 暂停，传 `{"paused":false}` 恢复。当前请求或单条写入可能先完成 |
| `PATCH /api/calendar-worker` | 传 `{"excludePatterns":["^节假日$","生日","(?i)^work"]}` 替换规则，传空数组清除。可与 paused 一起设置 |

对有读取权限的日历（含隐藏日历）按显示名称匹配，优先使用自定义名称。任一正则搜索命中就跳过整个日历，
不读取其日程、不推进游标、不改已有记录。最多 50 条，每条 200 字符。无效正则返回 400。更改规则不会删除已导入的内容。

- 跳过标题完全等于 `Home` 的全天日程（包括重复实例）。有具体时间的 `Home` 和其他全天日程正常导入。
- 每个日历首次从当地**两个月前同日零点**开始，遇短月取月末，包含跨过起点的日程。普通日程不设未来截止时间。
  按 [Google 增量同步协议](https://developers.google.com/workspace/calendar/api/guides/sync) 分页，全部处理成功才保存游标，游标过期从原起点重新拉取。
  重复日程按实例建记录，首次回补同一历史区间，之后从上次同步日开始，每次展开至今天起第 30 天零点之前。
- 正文只包含标题、开始、结束和地点，缺少的字段省略。会议链接和说明不写入新正文。
  日历名称、原日程链接分别保存在 MongoDB 的 `calendar_events.calendarName` 和 `calendar_events.eventUrl`。
  仅来源信息变化时更新关联字段，不追加正文版本。旧日历记录在启动时从旧正文提取来源信息并更新关联集合，
  读取、复制、编辑和恢复历史版本时使用精简正文，已存版本原文保持不变。
- 首次采集时间取实际写入时刻，
  网页展示日历原始版本时，开始和结束按 `2026-12-07 09:00:00` 格式显示，保留服务器当地钟点。全天日期、存储、接口、编辑和复制原文不变。
  目标时间取开始时刻，换算到 `TIMEZONE` 并精确到分钟，全天事件保留原日期。目标周历按时间顺序显示。
- 导入正文未变化则跳过，变化时对同一记录追加版本，包含本地编辑在内的旧版本仍可查看。
  收到取消通知时只为已导入的事件追加取消版本，新版本目标为 `null`。不向 Google 写入任何内容。

## Garmin 健康数据增量采集

`compose.garmin.yaml` 单独运行一个后台采集器，适用于一个 Garmin 中国区账号。手表先同步到 Garmin Connect，
采集器通过 [Personal API](https://developer.garmin.com/gc-developer-program/personal/swagger-docs/) 读取云端已有数据。
采集器本身不调用模型。健康数据独立保存，不进入普通记录、附件、搜索和目标。启用内置助理后，[每日回顾](#每日回顾)会将当天有限的数值汇总交给配置的模型服务或工作区，不发送原始采样、活动轨迹、归档或账号字段。

- 首次启动只取上海当天。此后每天北京时间 02:00 核对含当天的最近 3 天，周日扩大到 30 天。
  停机时漏掉的日期和周日检查会在恢复后补跑。在线请求最早到首次启用日，历史导出包单独处理。
- 采集每日概况、全天及静息心率、夜间 HRV、睡眠时段与分期、血氧、身体电量、呼吸、压力、步数、距离、
  热量和可用的最大摄氧量。运动按日分页获取列表与详情，有原始文件时保留 Garmin 提供的 ZIP（可能含 FIT）。
  数据取决于设备设置、佩戴与手机同步。缺测不补零，血氧单次读数与小时均值分开保存。
- 时间点使用 UTC，日期按 Garmin 来源日归档。保留原始本地时刻和可识别的时差，跨夜 HRV 按对应睡眠日归档。
  新数据补充已有字段，同一指标同一时刻按最新响应更新，已有的其他时间点保留。
- 配置使用私有 `.secrets/memory.env` 中的 `GARMIN_API_KEY` 和 `MONGO_URI`。令牌只驻留内存，
  只向 `personal.connectapi.garmin.cn` 发请求，每秒最多一次。授权失败会尝试重新换取令牌。
  请求失败的日期留在队列，通常 15 分钟后重试，服务端要求等待更久时遵从其退避时间。
  密钥到期需要更换同一账号的密钥并重建采集容器，详见 `PROJECT_HANDOFF.md`。

| 集合 | 内容与约束 |
| --- | --- |
| `health_raw` | 原始 JSON 只追加，按来源、日期、类型、分页位置或运动编号和内容 SHA-256 去重。导出数据关联原始归档 |
| `health_daily` | 每个来源、日期一条汇总，`rawIds` 指向来源，保留实际收到的字段 |
| `health_metrics` | 每个来源、日期、指标一条，`samples` 包含时间和数值，按 UTC 升序排列。用普通集合保存时间序列，便于唯一索引去重并兼容现有逐集合备份 |
| `health_files` | 归档标识、热层路径、长度、摘要和提交状态。字节通过 `FileStore` 落盘，单个压缩包上限 100 MiB，不进入数据库 |
| `health_sync` | 首次启用日期、已排程日期、待办日期、最近尝试与成功时间、重试时间及脱敏错误 |

`app/services/garmin_api.py` 负责授权与只读请求，`garmin_metrics.py` 负责标准化，`garmin_store.py` 负责持久化，
`garmin_sync.py` 负责排程与补采。`scripts/garmin_worker.py` 是容器入口，在共享热层目录上加独占锁。
隔离测试使用虚构的 API 响应、临时目录和 mongomock。真实数据库测试只对独立测试库运行。

```sh
.venv/bin/pytest tests/test_garmin*.py
TEST_MONGO_URI="$ISOLATED_TEST_MONGO_URI" .venv/bin/pytest -m integration tests/test_garmin_sync.py
```

## 测试与验证

本地使用 Node.js 22 和锁文件构建，再运行 Python 测试。Docker 构建在 Node 阶段生成同一产物，运行镜像只包含静态文件和 Python 应用。

```sh
npm --prefix frontend ci
npm --prefix frontend run build
node --test tests/goal_time_test.cjs tests/composer_draft_test.cjs  # 周历、草稿和保存重试
python3 -m venv .venv && .venv/bin/pip install -r requirements-dev.txt
.venv/bin/pytest                    # 单元测试，mongomock，无需数据库
.venv/bin/pytest --cov              # 覆盖率
TEST_MONGO_URI="$ISOLATED_TEST_MONGO_URI" .venv/bin/pytest -m integration   # 独立测试 MongoDB，随机库，结束后删除
git diff --check
```

修改前端后重新构建，必要时检查自包含产物的内联脚本：

```sh
node -e 'const fs=require("fs"); const html=fs.readFileSync("static/dist/index.html","utf8"); const m=[...html.matchAll(/<script>([\s\S]*?)<\/script>/g)]; if(m.length!==1) throw new Error(m.length); new Function(m[0][1]); console.log("inline JavaScript syntax OK")'
```

这台 Mac 是生产主机。集成和浏览器测试必须使用单独的测试实例、端口、临时存储和测试凭据。
`ISOLATED_TEST_MONGO_URI` 要指向独立的测试 MongoDB。运行前确认测试目标没有连接生产应用、数据库或数据卷，
可能影响生产资源的测试放到独立机器上运行。
真实 OSS 测试使用 `TEST_OSS_*`（与 `MEMORY_OSS_*` 同格式）和 `TEST_OSS_ISOLATED=1`，
执行 `.venv/bin/pytest -m integration tests/test_oss_uploads.py`。它会写入真实的零字节文件和 100 MiB 文件，
并尝试不同长度和重复 PUT。请使用独立的非生产桶和测试凭据，测试完成后由该测试桶的管理员清理测试对象。

浏览器冒烟测试会写入数据，只对独立测试实例运行。下面的 fixture 使用 mongomock、临时文件目录、回环端口和专用测试凭据。
每次运行使用一个新目录。安装 Playwright 后，先在一个终端启动 fixture：

```sh
fixture_dir=$(mktemp -d)
echo "$fixture_dir"
PYTHONPATH=. TMPDIR="$fixture_dir" .venv/bin/python tests/browser_fixture.py --port 18349 --fixture-dir "$fixture_dir"
```

在另一个终端使用上一步输出的目录（`PLAYWRIGHT_MODULE` 指向已安装的 `playwright` 或 `playwright-core`）：

```sh
BASE_URL=http://127.0.0.1:18349 MEMORY_SMOKE_FIXTURE_DIR=/path/to/fixture \
  MEMORY_SMOKE_OWNER_TOKEN=memory-smoke-owner MEMORY_SMOKE_ASSISTANT_TOKEN=memory-smoke-assistant \
  PLAYWRIGHT_MODULE=/path/to/playwright node tests/browser_smoke_test.cjs
```

脚本使用 Chrome（可用 `PLAYWRIGHT_CHANNEL` 指定）和全新的浏览器上下文，覆盖五个主导航、「回忆」视图切换、回顾等子页的前进后退、后台任务折叠和设置、日历时间展示、搜索、置顶、编辑、历史、
单图回执丢失后的重放、并行上传中断和恢复、压缩、虚拟摄像头、断点续传、题目上下文和分页、键盘、周历跳转、目标延期、离线启动和旧版草稿升级。
设置 `MEMORY_SMOKE_REVIEW_ONLY=1` 可单跑历史时间校正、分钟延期、别名应用与停用、周报月报、项目时间线和引用版本。默认包含该流程。
使用新的临时目录并加 `--recommendations` 启动 fixture，浏览器命令加 `MEMORY_SMOKE_RECOMMENDATIONS_ONLY=1` 可验证三份推荐切换与编辑、关闭后重选、保留原文、确认采用、项目归属、刷新后的卡片操作与版本历史。使用模拟模型和记忆服务。
同一推荐流程会通过真实的本地 API 验证助理问答和引用。另可用普通 fixture 加 `MEMORY_SMOKE_ASSISTANT_ONLY=1` 验证模拟的多轮对话、项目和事项交互。
单测 `tests/test_copilot.py`、`tests/test_daily_review.py`、`tests/test_weekly_review.py`、`tests/test_local_ask.py` 和 `tests/test_recommendations.py` 使用模拟的模型和记忆服务，覆盖工作区、日周分步回顾、画像证据、文字复核、工具选择、多轮检索、预算和多活切换。Agent 的构建和 SDK 冒烟测试见 [agent/README.md](agent/README.md)。
可设置 `SCREENSHOT_DIR` 保存截图。视口覆盖 320、393、432 px 及桌面。真机 Safari 和 Android 的安装、触控和安全区需要另行验收。
还可新建一个临时目录，用 `--oss` 启动 fixture，并给浏览器命令加 `MEMORY_SMOKE_OSS_ONLY=1`。它通过模拟附件桶
验证浏览器直传、确认请求中断后的恢复和下载。
真实 MongoDB 与 OSS 的集成测试使用独立服务，运行说明见上文。完成后停止测试 fixture。

## PWA 维护

Safari 通过「分享 → 添加到主屏幕」安装，Chrome 通过菜单中的「安装应用」安装。Service Worker 缓存对应版本的 HTML、
manifest 和图标，离线从 `/` 启动。用户内容、API 和附件继续通过网络读取。
新版本的 Service Worker 安装后，页面在存在未提交输入或操作时延后自动刷新。记录草稿仍可在重开应用后从相同 IndexedDB 读取。

## 版本号

版本号采用语义化版本 `vX.Y.Z`，与旧版 `v51` 这类整数编号区分。**唯一来源是 `app/__init__.py` 的
`__version__`**（不带 `v`），发布新版本、或修改页面外壳、manifest、缓存策略时只改这一处。

- `index.html`、`manifest.webmanifest`、`service-worker.js` 中的 `__APP_VERSION__` 由后端在返回时替换，
  因此 Service Worker 缓存名和离线启动地址随版本变化，旧缓存在新版本激活时清理。静态文件必须经后端访问。
- `/health` 和 `/docs` 显示当前版本。
- `compose.yaml` 的镜像标签固定为 `memory:latest`；部署时另打 `memory:vX.Y.Z` 标签用于回滚（见 `PROJECT_HANDOFF.md`）。
- 图标查询参数（`?v=14`）独立编号，只在图标文件变化时递增。
