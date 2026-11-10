# 04：AI 咨询 v0.4 研发交接

更新于 2026-11-10。接手时从本页和 [v0.4 接口协议](08-miniprogram-mvp-api.md) 开始，新增部署与风险工作见 [本轮计划](../superpowers/plans/2026-11-09-consultation-deployment-and-risk.md)。代码以当前检出为准。

## 本项目负责的业务

平台后端使用自己分配的会话 ID，向 AI 服务发送本轮问题和可选图片。AI 服务处理问答、受控知识检索、安全检查、生成任务及风险状态。平台保存用户可见的历史，负责上传、语音转写、窗口交互、FAQ、反馈、人工工单和通知。高风险返回 `human_handoff_required`，平台按规则承接。

## 当前进度

| 模块 | 状态 | 代码入口 |
| --- | --- | --- |
| 协议与 mock | 可供小程序同事预开发 | [接口协议](08-miniprogram-mvp-api.md)、[mock](mock/consultation-v04.json) |
| 可信主体、会话隔离与持久化 | 支持同机和内网跨节点，监听地址与可信 CIDR 独立配置。平台校验会话归属并设置用户标识 | `app/services/consultation/network.py`、`app/services/consultation/repository.py` |
| 提问、任务查询、SSE、取消 | 已实现。使用隔离 PostgreSQL 和本地 ASGI 验证 | `app/api/v1/consultations.py`、`app/services/consultation/generations.py` |
| 工作流与风险 | 新增可配置策略模块，结合最近六条用户文本、结构校验和信号升级下限返回固定话术。四档服务分流草案需客户与专业人员审核并验收模型效果 | [风险方案](09-risk-policy-proposal.md)、`app/services/consultation/risk_policy.py` |
| 图片、RAGFlow 和模型 | 中文提示词，可配置 OpenAI 兼容本地、跨节点与商业端点。已登记客户聊天、embedding、reranker，并支持检索显式选择 rerank_id。真实端点、图片授权和发布目录待验收 | [客户部署](10-model-and-ragflow-deployment.md)、`app/services/consultation/retrieval.py` |
| 重新生成与续聊 | 已实现。复用原问题，成功时原子替换，失败或取消保留原答案，后续只读取有效版本 | `app/api/v1/consultations.py`、`app/services/consultation/repository.py` |
| 启动接线与平台验收 | 专用入口默认关闭。显式启用合成模式即可本地联调，配置模式接入审核后的适配器 | `app/consultation_main.py`、[本地开发](02-local-development.md) |

## 联调资料

- 平台同事提供测试环境、用户标识和会话 ID 样例、SSE 转发与取消的真机结果、受控图片域名和按 `file_id` 读取原文件的授权方式、功能编码及高风险接收流程。
- 客户提供审校后的戒毒知识、政策法规和办理流程，明确适用地区及政策时效，并提供审批后的风险话术、紧急资源、未成年人通知和数据留存要求。
- 团队确认 RAGFlow 部署版本、已发布知识目录、客户模型端点、模型 ID、能力和加密与追踪范围。DeepSeek 与自部署 vLLM 的配置示例见 [咨询运行配置](02-local-development.md#6-咨询运行配置)。

## 验证记录

2026-11-10 全套 `pytest -q` 在隔离 PostgreSQL 上通过 106 项，Ruff 检查及格式检查通过，Pyright 0 错误、0 警告。覆盖可信跨节点网络、客户模型请求契约、仅元数据的模型追踪、显式重排选择、风险策略分流、过期资源过滤及多轮用户上下文隔离。模型和 RAGFlow HTTP 响应使用替身。风险提案的 37 个真实语义验收场景待客户模型与专业人员联合验收。

客户反馈已在服务器准备 Conda、uv、Docker 和 PostgreSQL，使用 `fixture` 完成小程序模拟联调。真实模型已经由客户部署，本地到客户服务的网络尚未打通。

2026-11-04 在 Windows x64 启动专用咨询服务和隔离 PostgreSQL。真实 HTTP 冒烟覆盖提问、SSE 回放、引用与卡片、结果查询、跨用户拒绝、幂等、重新生成、取消、高风险抢占、普通人工建议、拒答和 PNG。供应商响应均为合成数据。

2026-11-03 使用隔离 PostgreSQL 和 HTTP 替身运行 `pytest tests/consultation`，47 项通过。Ruff 检查与格式检查通过，Pyright 0 错误、0 警告。复现命令与数据库隔离要求见 [本地自测](02-local-development.md)。真实 DeepSeek、RAGFlow、真机和人工承接仍待验收，本轮使用合成数据，付费模型调用数为 0。

模型兼容修复后，咨询离线回归 44 项通过，5 项 PostgreSQL 集成测试因未配置隔离库而跳过。DeepSeek 与自部署端点请求使用 HTTP 替身验证，真实目标模型仍待联调。

## 下次接手从这里继续

按 [客户部署说明](10-model-and-ragflow-deployment.md)配置模型和 RAGFlow，使用 [风险提案](09-risk-policy-proposal.md) 对齐客户与专业团队。接通网络、真实文件重读、审核后的发布目录和动作编码后，执行真实资料验收。生产开放条件见 [材料与验收](07-materials-and-acceptance.md)。

用户提供的《戒毒条例-公安部网站》PDF 为 2011 年转载文本。现行版本包含 2018 年修订，入库候选使用[司法部行政法规库现行文本](https://xzfg.moj.gov.cn/front/law/detail?LawID=324&Query=)及其[官方 PDF](https://xzfg.moj.gov.cn/law/download?LawID=324&type=pdf)。发布前登记 RAGFlow 实际数据集和文档 ID、版本、生效日期和国家层级适用范围，由资料负责人审核后加入发布目录。
