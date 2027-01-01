# Memory 的 AAE 助理

这个目录是一个 TypeScript / LangGraph 工作区。主应用只向云端发出请求，云端工具不需要连接私人服务器。主应用仍负责计时、重试、版本核对和写入。部署此工作区后，在主应用配置 `AAE_WORKSPACE_ID` 才会调用它。

## 本地验证

在 `agent/` 下使用 Node.js 24.22.3 及以上、npm 11.10 及以上。前端仍按主项目使用 Node.js 22。

```sh
npm ci --ignore-scripts --no-fund --no-audit
npm test
npm run smoke
```

- `npm test` 在内存中模拟模型传输，验证真实 LangChain 的工具参数、响应格式和全部六种任务。覆盖项目选择、画像保护和纠正、档案与当次证据的区分、并发读取隔离、未授权的工具、无效引用、二次检索和长输入。
- `npm run smoke` 只用随机回环端口、临时凭据和虚构笔记，启动实际 SDK 入口。模拟编排器回复模型结果，检查工具调度、回传证据和最终 JSON。不会连接数据库、实际模型或云端。
- 这两项测试均不验证云上镜像、托管工作流持久化、记忆提取或召回质量。

## 云端设置

### 1. 绑定工作区

按 [AAE 安装和登录](https://www.mongodb.com/docs/agentengine/build/install-authenticate/) 安装 CLI。在当前 `agent/` 目录执行下列命令，确认绑定的是用于 Memory 的那个项目。已有对应工作区时可在 `init` 时指定 `--workspace-id`。

```sh
agentengine auth login
agentengine init
```

在 AAE 确认项目已连接 Atlas，所需的 `MONGODB_URI`、`VOYAGE_API_KEY` 和 `LLM_API_KEY` 已在项目私有配置中设置。若确需新增模型凭据，使用交互式 `agentengine secret set LLM_API_KEY --project-scope`，避免将值写入命令行或项目文件。工作区需能够调用 OpenAI Responses API、工具和结构化输出。默认使用 `gpt-6.2-sol`。如需换模型，设置 `MEMORY_MODEL`，并在 `agent.yaml` 的两个 `secrets` 列表中同时添加该名称，再重新部署。

### 2. 核对项目记忆服务

先运行 `agentengine memory status`。若已有可用服务并启用了所需提取类型，沿用现有设置。否则按 [项目级 Memory 配置](https://www.mongodb.com/docs/agentengine/add-features/memory/)准备专用的 `project-config.yaml`。配置对整个 AAE 项目生效，有现有配置时保留原来的嵌入模型、维度及其他设置。下列片段仅说明这里用到的字段。

```yaml
memory:
  voyage:
    model: voyage-4-large
    dimension: 1024
  extraction_llm:
    provider: openai
    api_key_secret: LLM_API_KEY
  extraction:
    enabled: [semantic, episodic, procedural, taxonomic]
```

仅需变更项目配置时，指定准备好的配置文件，等待服务就绪。

```sh
agentengine memory configure "$PROJECT_CONFIG_PATH"
agentengine memory apply --wait
agentengine memory status
```

`agent.yaml` 保持 `features.memory: false`。每个工作区请求都含调度指令、候选笔记和已有推断。Memory 主应用主动调用同一项目的记忆接口，在用户范围内召回并选择性写入，避免平台把这些请求整包当成日常对话进行提取。平台仍可能保存执行检查点和追踪数据。长期提取在后台完成，写入成功仅表示已接收，效果要通过后续召回来验证。详见 [Memory 提取机制](https://www.mongodb.com/docs/agentengine/add-features/memory-extraction/)。

### 3. 部署并验证

[构建目录](https://www.mongodb.com/docs/agentengine/deploy/agent-image/)应为 `agent/`。先检查所选工作区、Atlas 连接和所需变更。下面的命令会[构建并部署](https://www.mongodb.com/docs/agentengine/cli/agentengine_deploy/)当前目录的代码，随后用虚构资料发起一次真实的模型调用。

```sh
agentengine deploy --build
agentengine invoke '{"kind":"ask","now":"2027-01-01T10:00:00+08:00","question":"那份练习材料做到哪了？","notes":[{"id":"example1","capturedAt":"2027-01-01T09:00:00+08:00","text":"练习材料初稿完成，等同事反馈。"}]}' --json
```

检查答复中的 `sourceIds` 是否包含 `example1`，且没有把等待反馈说成全部完成。主应用需要同一项目的服务账号、项目 ID 和工作区 ID，具体变量见[主文档](../README.md)。切换前保留上一个可用构建 ID。如果需要回退本工作区，核对 ID 后运行 `agentengine deploy --build-id "$PREVIOUS_BUILD_ID"`。回退不会撤销已有的记忆写入。

## 运行协议

主应用用 [invoke](https://www.mongodb.com/docs/agentengine/deploy/invoke-agent/) 提交 `message`，内容是一个 JSON 字符串。成功时 `response` 也是 JSON 字符串。每次请求单独运行，历史由主应用显式携带。成功后调用 `finishSession()` 释放占用。单个输入校验上限为 2 MiB，仍受平台和模型实际限制。

主应用按需携带最近 24 小时内的上下文。工作区不为图配置会话检查点，模型请求关闭存储。主应用内的临时对话策略与外部服务自身的数据保留策略各自生效。

从 v0.19.0 起，主应用发送 `includeUsage: true` 时，工作区在结构化结果旁附上 `_usage`，只包含模型名称和各次调用返回的用量数字。无此参数时沿用原响应格式。v0.20.0 起主应用直接读取 OpenAI 官方统计，不再请求用量回执。管理密钥只配置在主应用。工作区使用自己的模型，网页多活与优先级作用于服务器直接调用的模型。笔记的 `projects` 列出所有归属，`project` 兼容首个项目。需要同步更新工作区才能完整支持这些字段。

单条整理、回答、项目补档与问答可先查项目档案，再整理或答复。两个阶段分别使用一次工作区请求。日周回顾使用下方的分步查阅流程。

1. 主应用发送 `selectProjects: true`、`projectLimit`、本轮所需的简要材料及完整 `projects` 目录。目录只有 ID、名称、简介、别名和状态。模型按[项目选择规则](prompts/select_projects.txt)调用一次 `read_project_details`。工作区按相关性保留首次出现的 ID，检查目录和数量限制，只返回 `{"projectIds":["p1"]}` 这样的读取请求。没有相关项目时返回 `{"projectIds":[]}`。
2. 主应用在本地读取所选项目，发送目录、任务材料和 `projectDetails`，省略 `selectProjects`。每份档案附上详细说明、近期进展、用户锁定的字段和关联笔记。模型据此区分相近项目。无需读取档案时，主应用可直接进入这一步，`projectDetails` 为空数组。

| kind | 主要输入 | 输出约定 |
|---|---|---|
| `ask` | 问题、近期对话、可读取的资料 | [ask.json](prompts/ask.json) |
| `note` | 当前笔记、图片识别和可选的改写请求，或纯文字 `repair` 复核 | [review.json](prompts/review.json) 加 [note.json](prompts/note.json)，包含内部使用的 `analysis.title`、`summary` 和仅由单条整理生成的 `profileClues` |
| `day` | `records` 核对记录和项目，`brief` 结合交接结论、日历、事项、必要画像和当天健康摘要 | [day.json](prompts/day.json) 和 [review.json](prompts/review.json) 中当前步骤允许的字段 |
| `week` | `progress` 复盘日报、上周周报和选定项目及事项，`profile` 核对线索和画像，`brief` 结合进展结论和下周日历写周报 | [week.json](prompts/week.json) 和 [review.json](prompts/review.json) 中当前步骤允许的字段，画像另附依据类型与逐条原话 |
| `answer` | 用户回答和可选的原始笔记 | [review.json](prompts/review.json) 加 [answer.json](prompts/answer.json) |
| `project` | `context` 指定的已有项目及关联笔记 | 按[档案初始化规则](prompts/project.txt)使用 [review.json](prompts/review.json) |

日周整理使用 [stages.json](prompts/stages.json) 定义每一步的提示、输出字段和工具白名单。每次工作区调用只接收当前 `stage` 的资料，前序结论用 `findings` 传递。只读请求由主应用执行，同一步当前批次最多补查两轮，`toolResults` 不跨步骤。只有每日的 `records` 可以申请 `request_reanalysis`。只有每周的 `profile` 可以归纳长期偏好，需用 `read_records` 查原文，按 `sourceIds` 顺序提供 `quotes`，`basis` 取 `explicit`、`recent` 或 `inferred`。每周不接收健康汇总和图片。分批合并时 `stage=merge`，只允许输出摘要、建议和引用。请同步更新主应用与工作区。

问答阶段会保留已读取的项目档案。模型先看简短目录，从 `read_notes`、`read_projects`、`read_schedule` 中选用本次有资料的工具。工具在 Agent 沙箱读取当前请求的笔记、事项与日程，不接受网址、凭据和任意查询。模型调用走工具沙箱。若原始证据不足，可通过 `searches` 请求主应用补查最多三个关键词。补查后的请求带 `extended: true`，直接依据补充后的资料答复。

每次只输出结构化结果。来源 ID 必须来自本次读取的顶层笔记或日程，日周简报还可沿用本批资料中的原始来源编号。只有问答还可以引用档案内关联笔记的版本 ID。项目 ID 不能作为来源。整理会更新检索信息和项目档案，记录改写仍需所有者在 Memory 明确采用。

### 画像维护与纠正

`profileItems` 提供稳定的 ID、主题标识、分类、适用范围、内容、保护和停用状态以及版本号。停用条目的值为空，仅用于防止重复创建。项目选择和问答工具选取阶段不需要画像。

- 笔记、日整理、周整理在 `observations` 中提出有新证据的变化。每项必须能追溯到本轮直接查阅的记录。处理用户回答时还可直接以本次回答为证。后台整理不能修改用户保护或停用的主题。初始化项目档案不产生画像提议。
- 问答只在最终答复的 `profileChanges` 中提出最多四项变更，普通提问和补查请求返回空数组。用户明确说明今后适用的信息、纠正原内容或要求记住时可用 `set`，明确要求停用已有项时用 `disable`。恢复停用项需用户明确说明当前内容。每项都要引用本轮问题中的连续原文。
- 模型判断原话的含义和适用范围。工作区核对来源、原文、主题标识与 ID，丢弃无效提议并保留正常答复。实际写入由主应用复核和执行，模型不能提前宣称修改成功。
