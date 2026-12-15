# 部署千问四 35B

| 参数 | 模型来源 | API 模型名 |
| --- | --- | --- |
| `stock` | [Qwen 官方权重](https://huggingface.co/Qwen/Qwen4-35B-A3B)的 [Unsloth GGUF](https://huggingface.co/unsloth/Qwen4-35B-A3B-GGUF) | `qwen4-35b-a3b` |
| `heretic` | [OS-Software 的 Heretic v2 GGUF](https://huggingface.co/OS-Software/Qwen4-35B-A3B-Uncensored-Heretic-v2-GGUF) | `qwen4-35b-a3b-heretic` |

两版使用同一个 [llama.cpp b13044 CUDA 运行时](https://github.com/ggml-org/llama.cpp/releases/tag/b13044)，含两片 GGUF 和对应视觉投影文件。按公开文件元数据合计，`stock` 约 36.1 GB，`heretic` 约 37.1 GB。G4 和 Cloud Run 全卡是默认目标。Colab 预设在加载前要求至少 64 GiB VRAM。双后端默认总上下文 131,072，4 个并行槽位的名义上限是各 32,768 token，输入和输出共用每个槽位。

在仓库根目录执行以下命令，要求 Python 3.10 或更新版本。示例选 `stock`，改为 `heretic` 时，同时替换配置路径和 API 模型名。

## Colab

用支持 `G4` 和 SSH ProxyCommand 的 [Google Colab CLI](https://github.com/googlecolab/google-colab-cli)。安装 `gcloud` 和 OpenSSH，再为自己控制且有权限使用的 Colab 账户完成授权。

```bash
uv tool install git+https://github.com/googlecolab/google-colab-cli.git@v0.8.1
./scripts/auth_account.sh acc1
python3 -m colab_hunter qwen4 init stock

cfg="$HOME/.config/colab-gpu-hunter/qwen4-stock/config.json"
python3 -m colab_hunter --config "$cfg" doctor
python3 -m colab_hunter --config "$cfg" start
python3 -m colab_hunter --config "$cfg" status
```

等日志显示模型健康，再在另一终端保持转发运行。它只监听本机，绑定已命名的原实例。连接断开后，可查状态并再次转发。要增加同样已授权的槽位，初始化时加 `--accounts acc1,acc2`，并分别授权。

```bash
python3 -m colab_hunter qwen4 connect stock --port 8080
```

客户端使用以下地址和初始化生成的密钥。

```bash
key_file="$HOME/.config/colab-gpu-hunter/qwen4-stock/config-state/openai.key"
curl -fsS http://127.0.0.1:8080/v1/models \
  -H "Authorization: Bearer $(cat "$key_file")"
```

OpenAI 兼容客户端的 Base URL 为 `http://127.0.0.1:8080/v1`。用毕释放此配置的 Colab 会话。

```bash
python3 -m colab_hunter --config "$cfg" stop
```

两个预设的 Colab 主守护只申请 G4。空闲 45 分钟回收，最长运行 8 小时。`--jitter` 默认值为 0.15，`--max-wait` 控制等待申请的秒数。

第一次初始化时，可同时划分辅助任务的账号范围。把上面的初始化命令换成下面这一条，并分别授权各槽位。

```bash
python3 -m colab_hunter qwen4 init stock --accounts acc1,acc2,acc3 --media-accounts acc1,acc2
```

这里三个账号都可以接力 G4，只有前两个可以执行 T4 和 L4 作业。省略 `--media-accounts` 时关闭辅助工位。已有配置可按[调度指南](scheduling.md#升级已有配置)修改，保留原密钥。

## Cloud Run

在自己的 GCP 项目启用结算、Cloud Run、Cloud Build、Artifact Registry 和 Cloud Storage，准备目标地区的 RTX PRO 6000 配额。支持地区见 [Cloud Run GPU 指南](https://docs.cloud.google.com/run/docs/configuring/services/gpu)。在相同地区准备私有 Cloud Storage 桶和名为 `qwen4` 的 Docker Artifact Registry 仓库。部署身份需要构建、发布和使用运行服务账号的权限。运行服务账号需要桶的 Storage Object Viewer，构建身份需要镜像仓库的写权限。用 `gcloud auth login` 登录你的部署身份。

```bash
project=your-gcp-project
bucket=your-private-model-bucket
runtime_sa="qwen4-runtime@$project.iam.gserviceaccount.com"
python3 -m colab_hunter qwen4 cloudrun stock \
  --project "$project" --bucket "$bucket" --service-account "$runtime_sa" \
  --region us-central1 --stage-weights
```

先核对预览。加 `--apply` 后，命令只上传缺失文件，在本机逐片验 SHA-256 后写入版本目录，再构建镜像并按镜像摘要部署。需要能容纳最大分片的临时空间，可用 `--cache-dir` 选磁盘。桶中已有且元数据匹配的文件可复用。默认 IAM 鉴权、最小实例数 0、最大实例数 1、请求期限 3,600 秒。首次启动需读入模型，可能比热请求慢。执行构建、存储和 GPU 推理会按项目结算。

用命令返回的 Base URL 调用。调用身份需要 `roles/run.invoker`。

```bash
service_url="$(gcloud run services describe qwen4-35b-a3b \
  --project "$project" --region us-central1 --format='value(status.url)')"
curl -fsS "$service_url/v1/models" \
  -H "Authorization: Bearer $(gcloud auth print-identity-token)"
```

## 共用域名与自动切换

有独立 VPS 时可让 Colab 和 Cloud Run 共享一个 HTTPS 域名及 OpenAI Bearer Key。单独使用 Colab 本机转发或 Cloud Run IAM 时可跳过本节。

1. 在 VPS 准备仅供该实例反向转发的 SSH 账户和专用密钥。核实 VPS 主机密钥指纹，把主机键保存到本机 `known_hosts` 文件。在 Colab 配置的 `tunnel` 中设置 `enabled`、`vps_host`、`vps_user`、`tunnel_key_path`、`known_hosts_path` 和 `remote_port`，例如 `18942`。转发在 VPS 上监听 `127.0.0.1`。
2. 将初始化生成的 `openai.key` 存为 Google Secret Manager 的一个版本。这个文件以换行结尾，可用 `tr -d '\n' < "$key_file" | gcloud secrets create qwen4-api --project "$project" --data-file=-` 写入首次版本。给运行服务账号授予这条密钥的 Secret Accessor。用同一模型部署 Cloud Run 时，加 `--bearer-secret qwen4-api:1`。此模式在 HTTPS 应用层校验 Bearer Key，允许 Cloud Run 请求到达模型服务器。
3. 用 [Nginx 示例](../deploy/nginx-fallback.example.conf) 中的 Colab 端口、Cloud Run 主机名和你自己的 TLS 证书生成站点配置。模板中的 `cr_guard.conf` 是预算守护开关，初始可建空文件。执行 `nginx -t` 后重载。配置 `public_probe_url` 为 `https://你的域名/health/colab`，`public_probe_header` 为 `X-Backend`，`public_probe_expect` 为 `colab`。该探针只检查 Colab，避免把兜底在线误报成 Colab 已上线。
4. 调用 `https://你的域名/v1/models` 和一次短的 `/v1/chat/completions`，检查 `X-Backend` 和模型名。Nginx 在上游尚未开始响应且返回 502、503 或 504 时可切到 Cloud Run。已开始发送的流要由客户端按实际结果处理。

两个版本若要同时运行，各自用独立配置、VPS 端口、域名和 Cloud Run 服务。选定模型以后保持主备同版。

## G4 同卡多模态 Sidecar（Z-Image-Turbo 生图 + RAG + ASR）

在 96 GiB 显存的 Colab G4 上，运行 Qwen4-35B-A3B 后仍有可观剩余显存，可通过可选 Sidecar（[examples/sidecar/g4_tools_sidecar.py](../examples/sidecar/g4_tools_sidecar.py)）在同一张 G4 上挂载多模态工具，监听 `127.0.0.1:18081` 并复用同一份 Bearer Key，不影响主模型端口（`18080`）：

| 能力 | 默认开源模型 | 接口 | 说明 |
| --- | --- | --- | --- |
| 快速生图 / 图生图 | `Tongyi-MAI/Z-Image-Turbo`（Apache 2.0） | `POST /v1/images/generations`、`POST /v1/tools/image/generate` | 无审查快速扩散，9 步出图，支持文生图与 `image_b64` 图生图，显存不足时自动切 CPU offload |
| 文档检索（RAG） | `Qwen/Qwen3-Embedding-0.6B` + `Qwen/Qwen3-Reranker-0.6B` | `POST /v1/embeddings` | 供本地文档检索与初筛 |
| 语音识别（ASR） | `Qwen/Qwen3-ASR-1.7B-hf` | `POST /v1/audio/transcriptions` | 仅开启转写；TTS 与声音克隆默认关闭 |

在初始化配置时加 `--with-sidecar` 即可启用（显存低于 `70000 MiB` 的实例会自动跳过挂载）：

```bash
python3 -m colab_hunter qwen4 init heretic --accounts acc1,acc2 --with-sidecar
```

上线后在 `connect` 命令加上 `--sidecar-port` 同时转发主服务与 Sidecar：

```bash
python3 -m colab_hunter qwen4 connect heretic --port 8080 --sidecar-port 8081
```

验证 Sidecar 健康状态并生成一张测试图：

```bash
key="$(tr -d '\r\n' < "$HOME/.config/colab-gpu-hunter/qwen4-heretic/config-state/openai.key")"
curl -fsS http://127.0.0.1:8081/health
curl -fsS http://127.0.0.1:8081/v1/images/generations \
  -H "Authorization: Bearer $key" \
  -H "Content-Type: application/json" \
  -d '{"prompt":"Minimalist ceramic tea cup on sunlit linen table, editorial photography","size":"1024x1024","steps":9}'
```

通过环境变量（如 `CGH_ENABLE_IMAGE=0`、`CGH_ENABLE_RAG=0`、`CGH_ENABLE_ASR=0` 或 `CGH_IMAGE_MODEL=...`）可按需裁剪或替换 Sidecar 加载的模型。

## Agent 客户端接入

Codex CLI、Pi Agent、OpenCode、Python Agents SDK 以及断点续跑的小范围代码修复工作流见 [Agent 客户端接入指南](agents.md)。

## Telegram 告警

建立自己的 Telegram 机器人并获取目标聊天 ID，先给该机器人发一条消息或将它加入目标群。在仓库之外放一个只允许本人读取的 env 文件，例如 `~/.config/colab-gpu-hunter/telegram.env`。

```dotenv
TG_BOT_TOKEN=填入自己的机器人令牌
TG_CHAT_ID=填入目标聊天ID
```

给文件设置 `chmod 600`。初始化时加 `--telegram-env ~/.config/colab-gpu-hunter/telegram.env`。已有配置可以手动设置 `notify.telegram_enabled=true` 和 `notify.telegram_env_path`。主动试发用 `python3 -m colab_hunter --config "$cfg" test-notify`。

同一通道会发送拿卡、启动恢复等待、上线、路由异常或恢复、释放的通知。仓库原有的 `credit-remind` 与 `credit-guard` 可用同一通道报告赠金和兜底状态。Token 与 Chat ID 保存在自己的机器上。

## 进阶推理引擎

- 原权重路线的 Blackwell 高速方案可用 [NiNfer](https://github.com/Neroued/ninfer) 与 [匹配的 .ninfer 工件](https://huggingface.co/neroued/Qwen4-35B-A3B-NInfer)。按上游构建相应 GPU 的 `ninfer-serve` 并核对其配置示例。
- Heretic 高速方案可用 [Infernix](https://github.com/Wallawalla47/Infernix/releases) 和 [匹配的 NVFP4 工件](https://huggingface.co/yanauto/Qwen4-35B-A3B-Heretic-NVFP4-Dense8-Infernix)。需要时从该模型卡取得兼容的推测解码工件。
- Colab 可把自行构建并授权使用的引擎接到 `workload.kind=custom_script`，脚本监听 `127.0.0.1:18080` 并提供 `/health` 和 `/v1`。用 `CGH_API_KEY` 作为应用层鉴权。Cloud Run 自建镜像需监听 `0.0.0.0:$PORT`，用同地区私有桶和 RTX PRO 6000 配置。部署时先实测兼容性、上下文和显存，再调整参数。
