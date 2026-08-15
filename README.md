# Maintainer-Copilot

[![CI](https://github.com/EchoJohn/Maintainer-Copilot/actions/workflows/ci.yml/badge.svg)](https://github.com/EchoJohn/Maintainer-Copilot/actions/workflows/ci.yml)
[![Python](https://img.shields.io/badge/Python-3.12%2B-blue)](#)
[![License: MIT](https://img.shields.io/badge/license-MIT-green)](LICENSE)

Maintainer-Copilot 是一个面向开源维护者的 GitHub 自动化管家。它会在收到 Issue 或 Pull Request 后，调用可配置的大语言模型，给出 Issue 分诊结果和 PR 架构审查意见，并将结果发布回 GitHub。

## 项目定位

Maintainer-Copilot 适合个人项目、小型团队和开源仓库的日常维护。它把重复的分类、优先级判断、标签建议和第一轮代码变更检查交给自动化流程，维护者仍然保留最终判断权。

## 核心功能

- Issue 自动分诊：分类为 Bug、Feature、Docs 或 Question，并给出 P0 到 P3 优先级。
- Issue 回复草稿：根据 Issue 内容生成可直接修改的回复建议。
- PR 架构审查：从模块耦合、公共边界和兼容性角度分析代码变更。
- PR 安全检查：关注依赖、配置、输入边界、授权和异常处理风险。
- 多模型选择：支持 OpenAI、Codex、Anthropic、Gemini 和 OpenAI-compatible 服务。
- GitHub 原生协作：结果直接发布在 Issue 或 PR 对话中，不需要额外管理后台。

## 工作方式

```mermaid
graph LR
    GH[GitHub Issue / Pull Request] --> HOOK[Webhook]
    HOOK --> VERIFY[Signature Check]
    VERIFY --> FLOW[Background Processing]
    FLOW --> TRIAGE[Issue Triage]
    FLOW --> REVIEW[PR Review]
    TRIAGE --> MODEL[Selected LLM]
    REVIEW --> MODEL
    MODEL --> COMMENT[GitHub Comment and Labels]
    COMMENT --> GH
```

## 快速开始

### 1. 获取项目

```bash
git clone https://github.com/EchoJohn/Maintainer-Copilot.git
cd Maintainer-Copilot
```

### 2. 准备配置

项目已经提供了公开的配置模板：[`.env.example`](.env.example)。复制一份作为本地配置：

```bash
cp .env.example .env
```

Windows PowerShell 可以使用：

```powershell
Copy-Item .env.example .env
```

最小配置需要准备：

```dotenv
GITHUB_WEBHOOK_SECRET=随机生成的Webhook密钥
GITHUB_TOKEN=GitHub Fine-grained Token
LLM_PRIMARY_PROVIDER=openai
OPENAI_API_KEY=模型服务API Key
```

GitHub Token 需要能够读取目标仓库的 PR 和 Issue，并发布评论、添加标签。详细的 Provider 示例和模型地址写法都放在 [`.env.example`](.env.example) 中，README 不重复展开完整变量清单。

如果使用 OpenAI-compatible 中转或本地模型，地址应填写服务的 API 根地址，例如 `https://example.com/v1`，不要把 `/chat/completions` 再写进去；模型名称必须以该服务实际提供的模型列表为准。

### 3. 启动服务

使用 Docker Compose：

```bash
docker compose up --build -d
```

检查服务是否可用：

```bash
curl http://localhost:8000/healthz
curl http://localhost:8000/readyz
```

看到 `healthz` 返回 `ok`、`readyz` 返回 `ready` 后，就可以配置 GitHub Webhook。

### 4. 配置 GitHub Webhook

在目标仓库打开 **Settings > Webhooks > Add webhook**：

- Payload URL：`https://你的域名/webhooks/github`
- Content type：`application/json`
- Secret：与本地配置中的 Webhook 密钥保持一致
- Events：选择 **Issues** 和 **Pull requests**
- Active：保持开启

没有域名时可以先用服务器地址和端口测试，例如：

```text
http://服务器地址:8000/webhooks/github
```

这种方式只适合临时验证，正式使用应换成 HTTPS 地址。

### 5. 做第一次验证

先在目标仓库创建一个测试 Issue。成功时，Webhook 页面会显示 `200` 或 `202`，Issue 下会出现 Maintainer-Copilot 的分诊评论。

然后创建一个测试分支并修改 README，在 GitHub 中打开 Pull Request。成功时，PR 对话区会出现两阶段审查评论。

服务器日志可以这样查看：

```bash
docker compose logs -f --tail 100 maintainer-copilot
```

完整的实际验证内容见：[测试记录](docs/test-results.md)。

## 实际测试结果

项目已经完成两条真实 GitHub 流程验证：

| 流程 | 输入 | 结果 |
| --- | --- | --- |
| Issue Triage | 临时验证 Issue | `Question`、`P3`，建议标签为 `testing`、`triage` |
| PR Review | `README.md` 文档变更 | 识别为低耦合、无破坏性变更、无安全告警 |

测试评论保留在 GitHub 的 Issue 和 PR 中，完整文本同时记录在 [`docs/test-results.md`](docs/test-results.md)，便于后续回归测试和项目展示。

## 本地开发

```bash
python -m venv .venv
```

macOS/Linux：

```bash
source .venv/bin/activate
```

Windows PowerShell：

```powershell
.venv\Scripts\Activate.ps1
```

安装依赖并启动：

```bash
pip install -r requirements.txt
uvicorn app.main:app --reload --host 0.0.0.0 --port 8000
```

## 项目结构

```text
app/
├── api/webhook.py               # GitHub 事件接入
├── chains/pr_reviewer.py        # 两阶段 PR 审查
├── chains/issue_triage.py       # Issue 分诊
├── core/config.py               # 配置加载
├── core/dispatcher.py           # 多模型调度
├── services/github_service.py   # GitHub API 封装
├── services/delivery_tracker.py # 重复事件跟踪
└── main.py                      # FastAPI 入口
```

## 发布

当前版本为 `0.1.0` MVP。版本变化记录见 [`CHANGELOG.md`](CHANGELOG.md)。每次提交到 `main` 或创建 Pull Request 时，GitHub Actions 会执行 Python 校验和 Docker 构建。

## 许可证

本项目以 MIT License 发布，详情见 [`LICENSE`](LICENSE)。

## 使用声明与隐私提醒

Maintainer-Copilot 生成的分类、标签、回复和审查意见都是辅助建议，不替代维护者的人工判断，也不会自动合并代码。

Issue、PR 描述和代码变更会发送到你选择的模型服务进行分析。使用前请确认该模型服务符合项目参与者和仓库的隐私要求。请不要把密码、Token、API Key 或其他敏感信息放入公开 Issue、测试内容或仓库文件中。真实运行配置只应保留在本地或服务器的私有配置文件中，公开仓库只使用 [`.env.example`](.env.example) 模板。
