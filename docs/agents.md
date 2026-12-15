# Agent 客户端接入与有限范围修复

将本地转发（`http://127.0.0.1:8080/v1`）或自建 HTTPS 网关接入常见 AI 编码客户端。示例默认指向 `qwen4-35b-a3b-heretic` 与本机转发地址 `http://127.0.0.1:8080/v1`；如部署了共用域名，将配置中的 `base_url` / `baseUrl` / `baseURL` 或环境变量 `QWEN4_BASE_URL` 改为自己的网关地址即可。

先导出已生成的密钥：

```bash
export QWEN4_API_KEY="$(tr -d '\r\n' < "$HOME/.config/colab-gpu-hunter/qwen4-heretic/config-state/openai.key")"
# 使用自建域名时可额外设置：
# export QWEN4_BASE_URL="https://your-domain.example/v1"
```

## 1. Codex CLI

Codex CLI 使用 HTTP/SSE Responses 协议。将 [examples/qwen4-g4.config.toml](../examples/qwen4-g4.config.toml) 与 [examples/qwen4-models.json](../examples/qwen4-models.json) 放入 `~/.codex/`，取消配置文件首行注释并填入 `qwen4-models.json` 的绝对路径，然后执行：

```bash
codex -p qwen4-g4
# 或直接用封装脚本（自动从默认密钥文件读取 QWEN4_API_KEY）
./examples/codex-qwen4
```

配置默认关闭网页搜索、Apps 与多 Agent 扩展，采用串行工具调用并将 `QWEN4_API_KEY` 排除在子 shell 环境变量之外，无需改动全局默认模型。

## 2. Pi Agent

Pi Agent 使用 Chat Completions 协议。将 [examples/pi-qwen4.models.json](../examples/pi-qwen4.models.json) 中的 `providers.qwen4` 合并到 `~/.pi/agent/models.json`（环境变量引用保留 `"$QWEN4_API_KEY"` 写法）：

```bash
pi --provider qwen4 --model qwen4-35b-a3b-heretic --thinking high
```

在非交互 JSON 模式下，除退出码外应同时检查最后一条助手消息的结束原因与实际落盘产物。

## 3. OpenCode

将 [examples/opencode-qwen4.json](../examples/opencode-qwen4.json) 合并进项目的 `opencode.json`。默认通过 `@ai-sdk/openai` 走 Responses 协议，建议保持默认推理配置：

```bash
opencode run --model qwen4/qwen4-35b-a3b-heretic "检查当前目录的测试"
```

## 4. Python Agents SDK

[examples/qwen4_python_agent.py](../examples/qwen4_python_agent.py) 提供 `run_turn` 辅助函数，支持传入本地 `@function_tool`、会话 ID 与本地 SQLite 历史库，采用串行工具调用并仅对网络错误与临时上游状态码（408/429/5xx）重试模型请求。对有副作用的本地工具建议加幂等键，避免进程中途退出导致重复写入。

## 5. 有限范围的代码修复与续跑工作流

[examples/qwen4_code_workflow.py](../examples/qwen4_code_workflow.py) 提供分阶段、可断点续跑的小范围代码修复入口（依赖 `openai` 与 `openai-agents`）：

```bash
python3 examples/qwen4_code_workflow.py \
  --workspace /path/to/project \
  --state ~/.local/state/qwen4-coding/example.json \
  --task "修复 total.py 的求和错误" \
  --edit total.py --read test_total.py -- python3 -m unittest test_total.py
```

执行机制：
1. 先在本机运行测试基线并记录源码指纹，再仅把 `--edit` 与 `--read` 列出的文件内容发给模型；
2. 模型只提交结构化精确替换，实际原子落盘与测试执行均由本机程序完成（测试子进程自动剥离 `QWEN4_API_KEY`）；
3. 首次复测失败时最多追加一轮修复；原命令复用同一 `--state` 日志文件即可在中断后核对文件指纹并安全续跑。状态文件请放在仓库外私有目录。
