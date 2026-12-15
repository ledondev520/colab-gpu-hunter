# 通用负载、24/7 云端托管与单文件 Cloud Run 兜底

若你需要托管自定义负载、在云端轻量 VM 上 24/7 运行抢卡守护、管理每月 GCP Developer 赠金，或部署自定义单文件 GGUF 的 Cloud Run 零待机服务，按本指南操作。千问四 35B 专用部署请直接看 [千问四与 Sidecar 指南](qwen4.md)。

## 1. 安装 CLI（`colab` + `gcloud`）

```bash
# Google 官方开源 google-colab-cli
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/googlecolab/google-colab-cli.git@v0.8.1

# gcloud CLI（macOS 示例；Linux 见 https://sdk.cloud.google.com）
brew install --cask google-cloud-sdk
```

## 2. 多号授权与 GCP 赠金初始化

```bash
chmod +x scripts/*.sh deploy/cloudrun/*.sh examples/*.sh
cp config.example.json config.json

# 多账号隔离授权 Colab（每个槽位独立 ADC 与配置目录）
./scripts/auth_account.sh acc1
./scripts/auth_account.sh acc2

# 初始化 GCP CLI、启用 Cloud Run / Monitoring API，并输出每月 Developer 赠金领取入口
./scripts/gcp_setup.sh acc1 YOUR_GCP_PROJECT_ID
```

月度赠金检查与巡检命令：

```bash
python3 -m colab_hunter gcp-check               # 查 gcloud、Cloud Run 实时实例与账单链接
python3 -m colab_hunter credit-remind --force   # 发送每月 Developer 赠金领取提醒（macOS / Telegram）
python3 -m colab_hunter credit-guard --dry-run  # 试跑赠金余额巡检与熔断逻辑
```

## 3. 启动持续抢卡（本机或云端 24/7）

```bash
# 只读预检，不申请 GPU
python3 -m colab_hunter doctor
python3 -m colab_hunter status --json

# 以下会实际申请 GPU 并消耗 CU，按需选一种方式：
python3 -m colab_hunter hunt --order G4 --once --idle-min 45          # 前台单轮
python3 -m colab_hunter start --order G4 --interval 180 --max-hours 8 # 本机后台常驻
./scripts/install_launchd.sh                                          # 可选：macOS 开机自启

# 托管到云端机器 24/7 无头抢卡（自带 systemd 守护 + 赠金巡检 / 领赠金定时器）
./scripts/deploy_cloud_hunter.sh --create-gce YOUR_GCP_PROJECT_ID     # 可选：创建免费层 e2-micro
./scripts/deploy_cloud_hunter.sh user@YOUR_CLOUD_VM                   # 同步代码、ADC 与定时器
```

支持三种内置 `workload.kind`：`llama_cpp`、`custom_script`（见 [examples/custom_workload.sh](../examples/custom_workload.sh)）与 `noop`。

## 4. 部署自定义单文件 GGUF 的 Cloud Run 零待机兜底（可选）

Cloud Run 最小实例数设为 0，仅在有流量时启动。Cloud Build、镜像存储、模型存储与 GPU 实例各自按项目结算：

```bash
PROJECT_ID=YOUR_GCP_PROJECT_ID \
GPU_TYPE=nvidia-l4 \
API_KEY="$(openssl rand -hex 24)" \
MODEL_URL=https://huggingface.co/.../model.gguf \
./deploy/cloudrun/deploy_cloudrun_fallback.sh
```

将返回的 Cloud Run URL 填入 [deploy/nginx-fallback.example.conf](../deploy/nginx-fallback.example.conf) 的 `@backup_backend`。当本月估算赠金低于 `hard_stop_usd` 时，`credit-guard` 自动写入 `cr_guard.conf` 暂停 Cloud Run 兜底（Colab 隧道不受影响），次月新赠金到账后执行 `python3 -m colab_hunter credit-guard --resume` 恢复。
