# Maintainer-Copilot

[![CI](https://img.shields.io/badge/CI-placeholder-lightgrey)](#)
[![Python](https://img.shields.io/badge/Python-3.12%2B-blue)](#)
[![License](https://img.shields.io/badge/license-placeholder-lightgrey)](#)

Maintainer-Copilot 是一个轻量级、事件驱动的 GitHub 自动化管家微服务。它使用可切换的多模型调度器，为开源维护者提供两阶段 PR 架构审查，以及结构化的 Issue 分类、优先级分级、标签建议和回复草稿。

## 系统架构

```mermaid
graph LR
    GH[GitHub Webhooks] --> API[FastAPI Webhook API]
    API --> HMAC[HMAC SHA-256 Verification]
    HMAC --> BG[Async BackgroundTasks]
    BG --> PR[PR Review Chain]
    BG --> IT[Issue Triage Chain]
    PR --> DISPATCH[Multi-LLM Dispatcher]
    IT --> DISPATCH
    DISPATCH --> OPENAI[OpenAI / Codex]
    DISPATCH --> ANTHROPIC[Anthropic Claude]
    DISPATCH --> GEMINI[Google Gemini]
    DISPATCH --> LOCAL[OpenAI-Compatible Qwen / Local Model]
    PR --> GHAPI[GitHub API]
    IT --> GHAPI
    GHAPI --> GH
```

## 核心特性

- **统一多模型调度**：通过环境变量选择 OpenAI、Codex、Anthropic、Gemini 或 OpenAI 协议兼容服务，统一输入输出模型。
- **重试与降级**：对超时、网络错误、429 和 5xx 响应执行指数退避重试；主模型耗尽重试后自动切换到可选备用模型。
- **两阶段 PR 审查**：第一阶段分析模块耦合、公共契约与破坏性变更；第二阶段检查依赖、敏感配置、输入边界、授权和异常处理风险。
- **结构化 Issue 分诊**：固定输出 `Bug/Feature/Docs/Question`、`P0/P1/P2/P3`、标签数组和回复草稿 JSON。
- **安全 Webhook 接入**：使用原始请求体和 HMAC SHA-256 校验 `X-Hub-Signature-256`，无效请求不会进入后台任务。
- **非阻塞事件处理**：Webhook 在完成认证和基本校验后返回 `202`，GitHub API 与模型调用在 FastAPI 后台任务中执行。
- **容器安全默认值**：镜像以非 root 用户运行，Compose 使用只读根文件系统、临时文件系统和丢弃 Linux capabilities。

## 快速启动

### 1. 准备配置

```bash
cp .env.example .env
```

至少设置以下变量：

- `GITHUB_WEBHOOK_SECRET`：GitHub Webhook 页面配置的同一份随机密钥。
- `GITHUB_TOKEN`：拥有目标仓库读取 PR、读取 Issue、评论和添加标签权限的 GitHub Token。
- `OPENAI_API_KEY`，或所选主模型对应的 API Key。

### 2. 使用 Docker Compose 启动

```bash
docker compose up --build -d
```

检查服务：

```bash
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz
```

`/healthz` 表示进程存活；`/readyz` 只有在 GitHub Token 和至少一个已配置的模型候选可用时才返回 `200`。

### 3. 配置 GitHub Webhook

在目标仓库的 **Settings > Webhooks > Add webhook** 中填写：

- **Payload URL**：`https://<your-domain>/webhooks/github`
- **Content type**：`application/json`
- **Secret**：与 `GITHUB_WEBHOOK_SECRET` 完全一致
- **Events**：选择 `Issues` 和 `Pull requests`
- **Active**：开启

PR 工作流处理 `opened`、`reopened`、`synchronize` 和 `ready_for_review`。Issue 工作流处理 `opened`、`reopened` 和 `edited`，并跳过 Pull Request 对应的 Issue 事件。

GitHub Token 建议使用 Fine-grained Personal Access Token，并仅授予目标仓库的 Metadata read、Contents read、Pull requests read/write、Issues read/write 权限。生产环境更推荐使用 GitHub App 安装令牌，并由部署系统注入短期令牌。

## 环境变量

| 变量 | 必填 | 默认值 | 说明 |
| --- | --- | --- | --- |
| `APP_NAME` | 否 | `Maintainer-Copilot` | 服务名称 |
| `ENVIRONMENT` | 否 | `development` | `development`、`staging` 或 `production` |
| `HOST` | 否 | `0.0.0.0` | 应用监听地址 |
| `PORT` | 否 | `8000` | 应用监听端口 |
| `LOG_LEVEL` | 否 | `INFO` | `DEBUG`、`INFO`、`WARNING`、`ERROR` 或 `CRITICAL` |
| `GITHUB_WEBHOOK_SECRET` | 是 | 无 | Webhook HMAC 密钥 |
| `GITHUB_TOKEN` | 是 | 无 | GitHub API 令牌 |
| `GITHUB_API_URL` | 否 | `https://api.github.com` | GitHub Enterprise 可改为对应 API 根地址 |
| `GITHUB_USER_AGENT` | 否 | `Maintainer-Copilot/0.1.0` | GitHub API User-Agent |
| `GITHUB_BOT_LOGIN` | 否 | 空 | 配置后忽略该登录名发出的 Webhook，避免 Bot 自触发 |
| `WEBHOOK_MAX_BODY_BYTES` | 否 | `2000000` | Webhook 请求体上限，超过后返回 `413` |
| `PR_MAX_FILES` | 否 | `100` | 从 GitHub 获取并送入审查的最大文件数 |
| `LLM_PRIMARY_PROVIDER` | 否 | `openai` | `openai`、`codex`、`anthropic`、`gemini` 或 `openai_compatible` |
| `LLM_FALLBACK_PROVIDER` | 否 | 空 | 主 Provider 失败后的备用 Provider |
| `LLM_TIMEOUT_SECONDS` | 否 | `45` | 单次模型 HTTP 请求超时 |
| `LLM_MAX_RETRIES` | 否 | `2` | 每个 Provider 的额外重试次数 |
| `LLM_RETRY_BASE_DELAY_SECONDS` | 否 | `0.75` | 指数退避基数 |
| `LLM_TEMPERATURE` | 否 | `0.1` | 模型采样温度 |
| `LLM_MAX_TOKENS` | 否 | `4096` | 单次模型输出上限 |
| `PR_DIFF_MAX_CHARACTERS` | 否 | `45000` | 发送给 PR 审查模型的最大上下文字符数 |
| `OPENAI_API_KEY` | 视 Provider | 无 | OpenAI API Key |
| `OPENAI_BASE_URL` | 否 | `https://api.openai.com/v1` | OpenAI Chat Completions 根地址 |
| `OPENAI_MODEL` | 否 | `gpt-4o-mini` | OpenAI 模型名 |
| `CODEX_API_KEY` | 视 Provider | 空 | Codex 兼容端点 Key；为空时回退使用 OpenAI Key |
| `CODEX_BASE_URL` | 否 | `https://api.openai.com/v1` | Codex Chat Completions 根地址 |
| `CODEX_MODEL` | 否 | `gpt-4o-mini` | Codex 模型名 |
| `ANTHROPIC_API_KEY` | 视 Provider | 空 | Anthropic API Key |
| `ANTHROPIC_BASE_URL` | 否 | `https://api.anthropic.com` | Anthropic API 根地址，不要包含 `/v1` |
| `ANTHROPIC_MODEL` | 否 | `claude-3-5-sonnet-latest` | Anthropic 模型名 |
| `GOOGLE_API_KEY` | 视 Provider | 空 | Google AI API Key |
| `GEMINI_BASE_URL` | 否 | `https://generativelanguage.googleapis.com/v1beta` | Gemini API 根地址 |
| `GEMINI_MODEL` | 否 | `gemini-1.5-flash` | Gemini 模型名 |
| `OPENAI_COMPATIBLE_API_KEY` | 否 | 空 | 本地服务可为空，托管服务通常需要设置 |
| `OPENAI_COMPATIBLE_BASE_URL` | 否 | `http://localhost:8000/v1` | Qwen、vLLM、Ollama 网关等服务地址 |
| `OPENAI_COMPATIBLE_MODEL` | 否 | `Qwen/Qwen2.5-7B-Instruct` | 兼容服务模型名 |

`hmac` 和 `hashlib` 是 Python 标准库模块，不应作为 pip 依赖单独安装；Webhook 验签由 `app/services/github_service.py` 完成。

## 本地开发

```bash
python -m venv .venv
# macOS/Linux
source .venv/bin/activate
# Windows PowerShell
# .venv\Scripts\Activate.ps1
pip install -r requirements.txt
cp .env.example .env
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

应用不会在启动时主动调用模型或 GitHub。只有收到经过签名的支持事件后，才会执行对应工作流。模型访问通过 `httpx` 直接调用各厂商 HTTP API，因此无需额外安装厂商 SDK。

## 项目结构

```text
app/
├── api/webhook.py             # 签名校验、事件过滤和后台任务调度
├── chains/pr_reviewer.py      # 两阶段 PR 架构/安全审查
├── chains/issue_triage.py     # Issue JSON 分诊与回复草稿
├── core/config.py             # Pydantic Settings 环境配置
├── core/dispatcher.py         # Provider 适配、重试和降级
├── services/github_service.py # PyGithub API 与 HMAC 验签
├── services/delivery_tracker.py # 单进程 delivery 幂等
└── main.py                    # FastAPI 生命周期与健康检查
```

## 运维与安全说明

- 不要把 `.env`、GitHub Token、模型 API Key 或 Webhook Secret 提交到仓库。
- Webhook 认证使用原始字节请求体；不要在反向代理或中间件中重写请求体后再验签。
- 建议在反向代理层启用 HTTPS、限制 `/webhooks/github` 的请求体大小，并配置访问日志脱敏。
- 模型输出是维护建议，不是自动合并门禁。服务只会发布评论、回复和建议标签，不会修改代码或合并 PR。
- 当前 MVP 的 BackgroundTasks 适合单实例和中小规模仓库；服务已在单进程内按 `X-GitHub-Delivery` 做 TTL 幂等和请求体限流。需要跨实例可靠投递时，应把 `background_tasks.add_task` 替换为持久队列消费者，并将 delivery ID 幂等记录放入共享存储。
<!-- PR review webhook test -->
