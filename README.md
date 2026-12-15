<p align="left">
  <img src="assets/logo.png" width="80" height="80" alt="colab-gpu-hunter" />
</p>

# colab-gpu-hunter

简体中文 | [English](README_EN.md)

多账号 Google Colab GPU 调度与按需抢卡套件，内置千问四 35B（官方版 / Heretic v2 破限版）与 G4 同卡生图 Sidecar 一键部署、T4/L4 辅助作业槽位、Cloud Run 零待机兜底及 GCP 月度赠金守卫。核心包仅依赖 Python 3.10+ 标准库，零私有配置。

## 核心能力

- **多账号分轨调度**：主服务锁定指定卡型（默认 G4）并自动校验归属与空闲回收；辅助工位按需串行执行 T4/L4 作业，支持 `--fallback-gpu` 缺货回退与 HTTP 412/429/503 统一退避。
- **千问四 35B 与 G4 同卡 Sidecar**：内置官方 `stock` 与破限 `heretic`（Heretic v2）双预设（按固定版本与 SHA-256 校验），可部署至 Colab G4 或 Cloud Run（RTX PRO 6000）；可选同卡挂载 `Z-Image-Turbo` 快速生图/图生图、文档检索（Qwen3-Embedding/Reranker）与语音识别（Qwen3-ASR）。
- **0-CU 按需待机与限时窗口**：空闲超时自动释放并转入零消耗待机，新流量到来时自动唤醒；支持最长 20 小时的限时生产保留窗口与脱敏 JSONL 生命周期事件日志。
- **Cloud Run 兜底与 Agent 直连**：换卡期间可由零待机 Cloud Run 无缝承接请求，配合月度 GCP Developer 赠金提醒与熔断；提供 Codex CLI / Pi / OpenCode / Python Agents SDK 开箱接入示例。

## 按场景选入口

| 使用场景 | 推荐文档 |
| --- | --- |
| 部署千问四 35B（官方版 / Heretic v2 破限版）与 G4 同卡 Z-Image-Turbo 生图 | [千问四与 Sidecar 指南](docs/qwen4.md) |
| 多账号配置、T4/L4 媒体作业、限时窗口、事件日志与故障恢复 | [调度与运维指南](docs/scheduling.md) |
| 接入 Codex CLI / Pi / OpenCode / Python Agents SDK 与可续跑修复流 | [Agent 接入指南](docs/agents.md) |
| 通用自定义负载、24/7 云端托管、GCP 赠金守卫与单文件 Cloud Run 兜底 | [通用托管与 Cloud Run 指南](docs/cloudrun-custom.md) |

## 快速开始

### 方式一：一句话交给你的 AI Agent（推荐）

把下面这句话直接发给 Claude Code / Codex / OpenCode / Cursor / Antigravity 等任意 Agent，即可自动读懂项目并带你完成预检与部署：

```text
请阅读 https://github.com/ledondev520/colab-gpu-hunter 并按文档帮我检查本机环境，带我一步步完成 Colab GPU 抢卡与千问四（含可选 Z-Image-Turbo 生图 Sidecar）部署，涉及账号授权或申请 GPU 前先向我确认。
```

### 方式二：手动命令行部署

<details>
<summary>展开查看 3 步手动命令（千问四 Heretic v2 + 可选 Z-Image-Turbo 生图 Sidecar）</summary>

1. 安装 CLI 并隔离授权账号槽位：

```bash
git clone https://github.com/ledondev520/colab-gpu-hunter.git
cd colab-gpu-hunter
chmod +x scripts/*.sh deploy/cloudrun/*.sh examples/*.sh examples/codex-qwen4

curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/googlecolab/google-colab-cli.git@v0.8.1

./scripts/auth_account.sh acc1
./scripts/auth_account.sh acc2
```

2. 初始化并启动 G4 守护（如需官方版将 `heretic` 改为 `stock`）：

```bash
python3 -m colab_hunter qwen4 init heretic --accounts acc1,acc2 --with-sidecar

cfg="$HOME/.config/colab-gpu-hunter/qwen4-heretic/config.json"
python3 -m colab_hunter --config "$cfg" doctor    # 只读预检，不申请 GPU
python3 -m colab_hunter --config "$cfg" start     # 后台启动（实际申请 G4 并消耗 CU）
python3 -m colab_hunter --config "$cfg" status
```

3. 转发至本机 OpenAI 兼容 API（`8080`: Qwen4，`8081`: Sidecar 生图/RAG/ASR）：

```bash
python3 -m colab_hunter qwen4 connect heretic --port 8080 --sidecar-port 8081

key="$(tr -d '\r\n' < "$HOME/.config/colab-gpu-hunter/qwen4-heretic/config-state/openai.key")"
curl -fsS http://127.0.0.1:8080/v1/models -H "Authorization: Bearer $key"
```

用毕执行 `python3 -m colab_hunter --config "$cfg" stop` 释放本次 Colab 会话。

</details>

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `python3 -m colab_hunter doctor` | 只读检查 `colab` / `gcloud` CLI、各槽位 ADC 与配置合法性 |
| `python3 -m colab_hunter status --json` | 只读输出脱敏槽位库存、CU、生产窗口、媒体锁与剩余退避秒数 |
| `python3 -m colab_hunter qwen4 init <stock\|heretic> [--with-sidecar]` | 生成私有千问四配置与随机 OpenAI Key（可选挂载 G4 Sidecar） |
| `python3 -m colab_hunter qwen4 connect <stock\|heretic> [--sidecar-port 8081]` | 经 SSH ProxyCommand 将已上线 G4 服务转发至本机回环端口 |
| `python3 -m colab_hunter qwen4 cloudrun <stock\|heretic> ... [--apply]` | 预览或部署 Cloud Run（RTX PRO 6000，`min-instances=0`） |
| `python3 -m colab_hunter media run --gpu T4 --fallback-gpu L4 ./job.py` | 按需串行执行 T4 辅助作业，全槽位缺货后自动回退 L4 |
| `python3 -m colab_hunter media reap` | 核验并回收空闲到期且由本调度器创建的辅助实例 |
| `python3 -m colab_hunter stop` | 停止主守护并经核验释放当前配置的已命名会话 |
| `python3 -m colab_hunter credit-guard --dry-run` | 试跑 GCP 月度赠金巡检与 Cloud Run 兜底熔断逻辑 |

## 安全与免责声明

- **合规与风险**：本项目仅供个人学习与研发测试。多账号自动化调度、反向隧道或高频轮询可能触及 Google Colab / GCP 服务条款并引发运行时回收或账号受限，请自行评估并遵守平台条款。完整说明见 [DISCLAIMER.md](DISCLAIMER.md)。
- **凭据与预算隔离**：切勿提交 `config.json`、ADC 凭据、SSH 私钥或 `openai.key`；`credit-guard` 仅作辅助估算，请同时在 GCP 控制台开启官方预算预警。
- **测试**：`python3 -m unittest discover -s tests -v`
