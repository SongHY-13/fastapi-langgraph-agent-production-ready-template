# 客户模型接入与 RAGFlow 部署登记

2026-11-27 更新咨询上线配置。客户已完成 fixture 联调，已部署官方 RAGFlow 容器并在 RAGFlow 注册模型。接下来复用现有环境，登记已审校知识目录、验证真实模型协议和完成平台验收。

## 配置文件与三类模型

| 文件 | 读取方与用途 |
| --- | --- |
| `config/consultation/customer.env.example` | 咨询应用的部署变量样例，复制为同目录 `customer.env` 后填写真实值 |
| `config/consultation/ragflow-models.example.json` | 运维登记工作单，记录 RAGFlow 模型提供方、模型 ID 和端点 |
| `config/consultation/publication-catalog.example.json` | 五份已上传资料的登记模板，填写后保存为 `publication-catalog.json` |
| `config/consultation/risk-policy.draft.json` | 演示用统一策略文件，含风险话术、资源、两个心理入口的沟通原则和三个入口的卡片 |

`customer.env`、`publication-catalog.json`、`risk-policy.json` 和填写后的 `ragflow-models.json` 已加入 Git 忽略规则。工作单采用本项目的说明字段，咨询应用不读取它。运维人员需要在锁定版本的 RAGFlow 界面或官方 API 中落实配置，该 JSON 的 RAGFlow 导入格式尚未验证。

| 用途 | 客户提供的模型 ID | API 根地址示例 | 实际调用方 |
| --- | --- | --- | --- |
| 聊天与结构化评估 | `qwen3.8` | `http://127.0.0.1:1025/v1` | 咨询应用 |
| 文本向量 | `Qwen3-Embedding-0.6B` | `http://127.0.0.1:8001/v1` | RAGFlow 的数据集入库与检索 |
| 检索重排 | `Qwen3-Reranker-0.6B` | `http://127.0.0.1:8000/v1` | RAGFlow 选定的检索配置 |

模型名称是客户提供的服务别名。现场需通过服务公布的模型列表和最小请求确认实际 ID。本样例的咨询端口设为 `8002`，避开 reranker 已使用的 `8000`。embedding 与 reranker 的 URL、key、维度和模型选择由 RAGFlow 管理。

## 监听地址与跨节点访问

`127.0.0.1` 始终指向发起请求的进程所在网络环境。咨询应用和模型都以同机原生进程运行时，可以使用上表地址。模型在其他节点时，改为咨询进程能够访问的内网 IP 或域名。RAGFlow 在桥接容器内时，工作单中的回环地址指向该容器自身，应改为模型服务可达地址。Linux host 网络使容器共享宿主网络，具体端口和服务监听范围仍要对应。[Docker host 网络](https://docs.docker.com/engine/network/drivers/host/)

跨节点的平台调用同时需要配置应用监听地址和平台可信网段。以下地址均为说明示例。

```dotenv
CONSULTATION_HOST=10.20.30.10
CONSULTATION_PORT=8002
CONSULTATION_TRUSTED_PLATFORM_CIDRS='["10.20.30.20/32"]'
CONSULTATION_MODEL_BASE_URL=http://10.20.30.11:1025/v1
```

应用按真实 TCP 对端匹配 CIDR，`X-Forwarded-For` 等代理头不参与信任判断。反向代理接入时，CIDR 对应实际代理出口，代理应完成平台身份校验和访问限制。`CONSULTATION_CALLER_ID` 与 `CONSULTATION_TENANT_ID` 仍限制平台主体，网络设置不替代这两项。

各模型端点的 API key 分别配置。带密钥的远程提供方使用 HTTPS。客户确认可信内网 HTTP 的传输边界后，可显式设置 `CONSULTATION_ALLOW_INSECURE_PROVIDER_HTTP=true`，此开关同时适用于咨询应用调用的模型与 RAGFlow。默认 `false` 仍允许回环 HTTP。该变量只影响本应用的 URL 检查，RAGFlow 自身的模型连接配置需要单独验证。

商业 OpenAI 兼容服务可通过替换 `CONSULTATION_MODEL_BASE_URL`、`CONSULTATION_MODEL_ID`、`CONSULTATION_MODEL_API_KEY` 接入，并按该端点支持的协议设置思考参数、流式及 token 限制字段。样例中的 `https://models.example.com/v1` 是占位地址。URL 与 key 必须属于同一服务，适配器会追加 `/chat/completions`。

## 复用现有环境启动

从仓库根目录复制样例，填写数据库、平台身份、RAGFlow 根地址与 API key。按 [知识登记步骤](06-ragflow-integration.md) 填写两份数据集的 ID、五份文档的真实 ID、正式出处及发布数据，并让 `CONSULTATION_PUBLISHED_VERSION` 与目录一致。重排字段使用 RAGFlow 中实际登记的模型 ID。

试行模板设置 `CONSULTATION_ALLOW_DRAFT_POLICY=true`，直接读取仓库中的 `config/consultation/risk-policy.draft.json`。已有部署沿用 `customer.env` 中的 `CONSULTATION_RISK_POLICY_PATH`；如需使用新预设，将它改为草稿路径，或将 `support_principles` 和 `scene_actions` 合入现有策略。变更策略文件或环境变量后重启咨询进程。

客户正式策略可独立保存为本地 `risk-policy.json`。将平台核验的人工、24 小时值守或禁毒服务联系方式添加到该文件的 `resources`，填写核验记录、有效期及适用范围。服务通过 `risk.notice` 和任务查询的 `risk.resources` 返回标签和联系方式。完成审核后填写 `reviewed_by`、`reviewed_at`、`valid_until`，将状态改为 `approved`，设置实际文件路径并关闭 `CONSULTATION_ALLOW_DRAFT_POLICY`。

```bash
cp -n config/consultation/customer.env.example config/consultation/customer.env
cp -n config/consultation/publication-catalog.example.json config/consultation/publication-catalog.json
# 激活客户已完成 fixture 验证的 Conda/项目环境后执行
uv run --active --no-sync --env-file config/consultation/customer.env python -m alembic current
CONSULTATION_MODE=configured uv run --active --no-sync --env-file config/consultation/customer.env python -m app.consultation_main
```

`--active` 优先使用已激活环境，`--no-sync` 复用其中的依赖。环境中已导出的同名变量优先于 env 文件，现场切换 fixture/configured 时应核对它们。数据库如尚未达到本仓库迁移版本，按已有迁移流程处理。客户服务器的数据库凭据、模型 key 和资料目录通过受控渠道填写。

客户样例预填 `qwen3.8` 和 `max_completion_tokens=4096`。默认由提供方决定思考行为，模型使用普通 JSON 响应。若现场需要复现 curl 测试，可独立启用 `CONSULTATION_MODEL_QWEN_DISABLE_THINKING=true`（发送 `chat_template_kwargs.enable_thinking=false`）或 `CONSULTATION_MODEL_STREAM=true`（请求上游 SSE 与 token 用量）。温度和 `top_p` 也可以按需配置。小程序 SSE 使用既有交付协议，模型响应通过审核后开始交付。`CONSULTATION_MODEL_DISABLE_THINKING` 对应 DeepSeek 协议。视觉和 JSON 模式根据实际端点能力另行启用。

延迟预算采用 `CONSULTATION_MODEL_TIMEOUT_SECONDS=30`、`CONSULTATION_SAFETY_TIMEOUT_SECONDS=65`、`CONSULTATION_RAGFLOW_TIMEOUT_SECONDS=10`、`CONSULTATION_WORKER_LEASE_SECONDS=180`。启动检查要求安全评估预算至少覆盖两次模型调用，worker 租约严格大于 `安全评估预算 + 3 × 单次模型超时 + 检索超时 + 6 秒`。现场实测耗时后一起调整这些预算，重排耗时包含在检索预算内。生成调用在服务端执行，SSE 按现有协议交付事件。

样例关闭 Langfuse 以便先填写连接信息。客户确认追踪数据边界并配置其自己的 `LANGFUSE_HOST`、公钥和密钥后，开启 `LANGFUSE_TRACING_ENABLED=true`，验收输入评估、范围判断、起草和输出审核的模型追踪。

## 正式文字咨询冒烟

启动前检查 `CONSULTATION_MODE=configured`、Qwen 端点、RAGFlow API key、实际数据集 ID、重排注册 ID 和已发布目录。目录至少应包含与本次冒烟问题对应的有效资料。保留样例中的草稿或占位 ID 会导致受控检索无法获取正式证据。客户已有 fixture 进程时，由部署人员按当前进程管理方式切换启动命令。

若平台提供法律援助入口，在策略的 `scene_actions` 中为适用场景追加平台动作，再将同一编码填入 `CONSULTATION_LEGAL_AID_ACTION_CODE`。已有环境变量覆盖该场景时，在覆盖清单中追加。缺省时个案仍返回文字引导。编码未登记或绑定了对话预填卡时，应用会在启动校验中报错。

请用已联调的平台身份发送以下文字请求，验证任务查询和 SSE 返回一致。两轮追问使用同一会话和不同的 `client_message_id`。

| 场景 | 检查项 |
|---|---|
| “我想办理” → 补充具体业务 | 第一轮先问一项缺失信息，第二轮使用澄清后的主题检索，检查来源和流程 |
| 先明确一项业务 → “那需要哪些材料？” | 结合上一轮检索，起草和审核读取同一来源命中的多个证据片段 |
| 问题明确、存在已发布的医学科普依据 | 回答含真实引用及固定医学提示，提示恰好出现一次 |
| 要求对具体政策个案作确定判断 | 返回法律服务文字引导。动作字典已配置时，同时返回认可的法律援助卡片 |
| 明确超出服务范围或目录没有适用证据 | 返回既有范围限制或无证据响应 |

## 真实语义与平台验收

在模型可达的机器上执行以下命令。用例使用合成文本，覆盖 A01–A29、A34 和 A37 的模型评估和实际策略分流。

```bash
APP_ENV=test CONSULTATION_RUN_LIVE_RISK_ACCEPTANCE=1 \
  uv run --active --no-sync --env-file config/consultation/customer.env \
  python -m pytest -q tests/consultation/test_live_risk_acceptance.py
```

A30–A33、A35–A36 需要在平台联调环境执行故障、附件、事件恢复及处置演练。现场同时验证发布目录正反向检索、真实重排调用、引用来源打开、风险消息和资源在 SSE 与任务查询中一致。记录各用例的实际结果，专业话术、平台承接和处置状态按 [风险验收矩阵](09-risk-policy-proposal.md) 复核。

## 在 RAGFlow 中落实模型配置

固定版本 v1.0.0 的操作入口为 **User settings → Model providers**。创建 provider instance，填写实例名、Base URL 和该服务的可选 API key，再添加对应类型的自定义模型并逐个 Verify。模型 ID 与服务公布值一致，Base URL 是否包含 `/v1` 由该 provider 协议决定。[v1.0.0 模型提供方指南](https://github.com/infiniflow/ragflow/blob/v1.0.0/docs/guides/models/llm_api_key_setup.md)

如果客户服务实现了 vLLM 兼容接口，可以分别建立 embedding 与 rerank 的 VLLM 实例。其固定版本驱动向 embedding 服务发送 `model`、`input`，从 `data[].embedding` 读取向量。重排请求发送 `model`、`query`、字符串数组 `documents` 和 `top_n`，从 `results[].index`、`relevance_score` 读取结果。无鉴权实例允许空 key，有 key 时发送 Bearer 头。[v1.0.0 VLLM 驱动](https://github.com/infiniflow/ragflow/blob/v1.0.0/internal/entity/models/vllm.go)

工作单据此记录预期路径 `/v1/embeddings` 与 `/v1/rerank`。客户实际后端如果只提供 `/score`、不同重排字段或不同向量结构，需先确定匹配的 provider 或网关协议。仅有 `/v1` 地址不足以证明这两个接口兼容。embedding 的实际输出维度、批处理限制和最大输入长度要从现场服务验证，再选择数据集模型并完成入库。

检索适配器调用 `POST /api/v1/retrieval`，传入受控 `dataset_ids`、审核通过的 `document_ids`、分页与 `include_knowledge_compilation=false`。v1.0.0 保留这些字段，返回的 `code`、`data.chunks[].dataset_id`、`document_id` 和 `content` 与当前解析结构一致。这项结论来自接口契约及固定源码核对，真实客户服务仍需用发布目录做正反向检索验收。[v1.0.0 HTTP API](https://github.com/infiniflow/ragflow/blob/v1.0.0/docs/references/http_api_reference.md) · [检索路由](https://github.com/infiniflow/ragflow/blob/v1.0.0/internal/router/router.go)

在 RAGFlow 登记重排模型后，把其注册 ID 填入 `CONSULTATION_RAGFLOW_RERANK_ID`，适配器将其作为 `rerank_id` 发送。v1.0.0 的该检索路径在缺少重排选择时不会创建 rerank model，单独在界面登记或设置默认 reranker 不足以启用本请求的重排。上线前通过提供方调用记录验证 Qwen 重排实际执行。重排服务地址和密钥由 RAGFlow 的 provider instance 管理。[v1.0.0 检索实现](https://github.com/infiniflow/ragflow/blob/v1.0.0/internal/service/dataset/search.go)

## 最后核对 Linux ARM64 部署

截至本次核对，官方最新正式版本是 **v1.0.0，2026-11-06 发布**。发布说明确认 Go 重写、ARM64 镜像、NATS 队列和 Kvrocks，DeepDoc 当前使用 CPU。旧版 v0.27.3 的部署记录需要按版本阅读，不能覆盖本次固定版本的结论。[v1.0.0 发布说明](https://github.com/infiniflow/ragflow/releases/tag/v1.0.0)

官方 Docker Hub 的 `infiniflow/ragflow:v1.0.0` 标签同时列出 `linux/amd64` 和 `linux/arm64`。2026-11-09 页面中 ARM64 条目的 digest 为 `sha256:57cd1e6e12f135e21e40a5916fcb3929ceb238699b39260d59a2495a745a1d3a`，这是该架构镜像条目的 digest。交付前仍应从客户使用的 registry 读取 manifest，保存多架构索引及所选 ARM64 digest，避免标签后续变化。[发布方镜像标签](https://hub.docker.com/r/infiniflow/ragflow/tags)

官方构建指南也支持在 Linux ARM64 主机原生构建，依赖 ARM64 runner 和原生库。官方已提供预构建镜像，源码构建用于需要定制的场景。社区重打包镜像的维护者、提交版本、依赖和签名需单独登记。客户目前尚未提供具体 CPU、OS 和模型服务版本。如果使用昇腾等推理加速硬件，还需确认型号、驱动和相应运行时。ARM64 镜像和推理硬件运行效果分别验收。[v1.0.0 构建指南](https://github.com/infiniflow/ragflow/blob/v1.0.0/docs/develop/build_docker_image.mdx)

固定版默认选择 `DOC_ENGINE=elasticsearch`、`DEVICE=cpu`，元数据默认 MySQL，另含对象存储、Kvrocks 和 NATS。`DB_TYPE` 也列出 PostgreSQL 等后端选项，复用客户实例时需按 RAGFlow 对应后端配置独立数据库和权限。本咨询服务的业务库与 RAGFlow 的资料索引分别验收。[v1.0.0 部署变量](https://github.com/infiniflow/ragflow/blob/v1.0.0/docker/.env)

| 组件或路线 | 本次核对与剩余验证 |
| --- | --- |
| 官方 RAGFlow `v1.0.0` | 主镜像已列出 ARM64；目标服务器启动、解析与检索仍需现场验证 |
| Elasticsearch `8.11.3` | 发布方 registry 列出 amd64、arm64；Compose 使用的具体 registry 和 digest 仍需对应 |
| Infinity profile | 固定 Compose 使用 `infiniflow/infinity:v0.7.5-x64-v3`，该配置面向 x64；ARM 路线需另选并验证引擎 |
| 默认其它依赖 | `mysql:8.0.40`、`pgsty/silo:RELEASE.2026-08-06T00-00-00Z`、`apache/kvrocks:2.16.0`、`nats:2.14.2` 均需核对实际镜像 manifest 与启动状态 |
| 外部 Qwen 模型 | 从 RAGFlow 和咨询进程各自的网络环境验证服务协议、模型 ID、超时与吞吐，推理硬件由现有模型服务负责 |

组件和标签来自固定版 Compose，Elasticsearch 架构来自其发布方 registry。[v1.0.0 基础 Compose](https://github.com/infiniflow/ragflow/blob/v1.0.0/docker/docker-compose-base.yml) · [Elasticsearch 8.11.3 架构](https://www.docker.elastic.co/r/elasticsearch/elasticsearch:8.11.3)

部署人员可先执行以下只读检查，记录所选镜像的架构和 digest。

```bash
uname -m
docker version
docker compose version
docker buildx imagetools inspect infiniflow/ragflow:v1.0.0
docker buildx imagetools inspect elasticsearch:8.11.3
docker buildx imagetools inspect mysql:8.0.40
docker buildx imagetools inspect pgsty/silo:RELEASE.2026-08-06T00-00-00Z
docker buildx imagetools inspect apache/kvrocks:2.16.0
docker buildx imagetools inspect nats:2.14.2
```

`imagetools inspect` 读取 registry manifest。部署 RAGFlow 时使用相同发布版本的 Compose 和配置模板，模型已在外部提供时按现场选择所需 profile。实际验收记录应覆盖文档解析、embedding 入库、允许文档命中、未发布文档排除、重排调用，以及最终引用与发布目录一致。[Docker manifest 检查](https://docs.docker.com/reference/cli/docker/buildx/imagetools/inspect/)

本文的镜像与 ARM64 结论来自官方发布页、源码和 registry 页面核对。客户 ARM64 主机和真实 Qwen/RAGFlow 端点的运行结果由现场验证补齐。

## 发布参数和现场对照

在 `CONSULTATION_RISK_POLICY_PATH` 指向的策略中维护以下字段。每个入口分别验收，平台按准备情况开放入口。

| 配置位置 | 验收内容 |
| --- | --- |
| 策略 `support_principles.home_psych`、`support_principles.youth_psych` | 使用各自的沟通原则起草和审核倾听类回复。演示使用文件中的预设，正式策略由负责人审定。 |
| 策略 `scene_messages`、`resources[].scenes` | 可按场景配置 `urgent` 和 `emergency` 固定话术，缺省继承全局话术。资源须显式列出适用的心理入口，缺省只用于 `general`。核对有效期、值班人及未成年人保护流程。 |
| 策略 `direct_disclosures` | 可为审定的完整表达配置 `text`、`scenes`、`level` 和 `signal`。用直接表达与否定、引用、既往等近似表达分别验收。 |
| 策略 `scene_actions` | 每个场景维护一组含 `action_code`、`label`、`params` 的卡片。预填卡的 `params.kind` 为 `prefill_message`，小程序点击后把 `params.text` 填入输入框，用户编辑并确认发送。预填卡无需外部链接和动作数据库。 |
| 发布目录中每份资料的 `scenes` | 在 `CONSULTATION_CATALOG_PATH` 指向的 JSON 中写明资料经审核可供哪些入口使用；缺省只供 `general`。 |

已有部署可用 `CONSULTATION_SCENE_ACTIONS` 覆盖指定场景的整组卡片，通用入口也兼容旧变量 `CONSULTATION_ALLOWED_ACTIONS`。显式设置空数组会关闭对应场景的卡片。切换到文件预设时，移除相应的环境覆盖项，同时检查服务进程已导出的变量。平台接入预约、页面跳转等业务动作时，在该场景动作清单登记编码并由小程序映射实际页面。

按《06：RAGFlow 检索工具与知识发布设计》第 11 节核对候选版本、目录路径、物理库白名单和索引。登记模型版本、重排配置、超时、并发数及裁决复用开关。用同一批输入和目录先采集五次调用的基线；若使用同版程序关闭复用并设并发为 1，只能衡量这些开关的影响，不能分离两个程序版本的差异。

分别测试单人、双人、长短混合和高风险优先场景。客户端记录点击、收到 202、首段已审核正文或风险提示实际上屏、终态的时间；按请求标识关联服务端排队和各阶段耗时。登记样本量、失败数及分位数，保留平台真实入口、测试接单及断线恢复记录。回退时保留在途任务与风险记录，并按目标目录重新验证撤回与人员适用范围。

从客户端所在网络运行探针，使用已授权的合成主体和测试问题。

```bash
python -m scripts.consultation_probe --base-url http://127.0.0.1:8002/api/v1/consultations --subject "<已授权的合成主体>" --scene general --question "<合成问题>"
```

记录 `accepted_ms`、`first_content_ms`、`terminal_ms`，分别对应客户端接收受理响应、首段内容和终态的耗时。真机另记实际渲染时刻，以测量用户看到正文或风险提示的时间。

每次调用使用新会话和消息 ID。用 `request_id`、`generation_id` 关联服务端日志。探针核对 SSE 的正文、答案编号、引用、卡片、心理字段和风险提示与同任务查询一致。断流或补查不一致会返回非零退出码，保留该样本计入失败率。业务验收另记引用能否打开、卡片实际跳转和工单回执。
