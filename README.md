# colab-gpu-hunter

多账号 Google Colab GPU 持续抢卡 + GCP CLI 赠金管理 + 云端 24/7 托管 + Cloud Run 零待机兜底套件（Python 3.10+ 标准库，零私有配置）。

Hunter 按业务需求申请 Colab GPU、核对已命名的会话，并在达到空闲阈值后释放本次实例。配置了公网探针时，验真成功才报告上线。Cloud Run 可在换卡期间承接请求。

## 1. 安装 CLI（`colab` + `gcloud`）

```bash
# 安装 Google 官方开源 google-colab-cli
curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/googlecolab/google-colab-cli.git

# 安装 gcloud CLI（macOS 示例；Linux 用 https://sdk.cloud.google.com）
brew install --cask google-cloud-sdk
```

## 2. 多号授权 + GCP 赠金初始化

```bash
chmod +x scripts/*.sh deploy/cloudrun/*.sh examples/*.sh
cp config.example.json config.json

# 多账号隔离授权 Colab（每个槽位独立目录，互不覆盖）
./scripts/auth_account.sh acc1
./scripts/auth_account.sh acc2

# 初始化 GCP CLI、启用 Cloud Run / Monitoring API，并输出每月 Developer 赠金领取入口
./scripts/gcp_setup.sh acc1 YOUR_GCP_PROJECT_ID
```

每月 Developer 赠金领取与余额检查：

```bash
python3 -m colab_hunter gcp-check               # 查 gcloud、Cloud Run 实时实例与官方账单链接
python3 -m colab_hunter credit-remind --force   # 发送每月 Developer 赠金领取提醒（macOS / Telegram）
python3 -m colab_hunter credit-guard --dry-run  # 试跑赠金余额巡检与熔断逻辑
```

## 3. 启动 Colab 持续抢卡（本机或云端 24/7）

```bash
# 本机自检与单轮测试（默认 workload=noop，无需 VPS 即可直接跑）
python3 -m colab_hunter doctor
python3 -m colab_hunter hunt --order G4,A100,L4 --once

# 本机后台常驻（支持 custom_script / llama_cpp / noop 三种负载）
python3 -m colab_hunter start --order G4 --interval 180 --max-hours 8.0
./scripts/install_launchd.sh                    # 可选：macOS 开机自启

# 托管到云端机器 24/7 无头抢卡（自带 systemd 守护 + 赠金巡检/月度领赠金定时器）
./scripts/deploy_cloud_hunter.sh --create-gce YOUR_GCP_PROJECT_ID   # 可选：开一台免费层 e2-micro
./scripts/deploy_cloud_hunter.sh user@YOUR_CLOUD_VM                 # 一键同步代码、ADC 与定时器
```

### 申请和释放如何判定

- 建议为 Hunter 配置独立的 `workload.session_name`。重新启动或申请超时后，Hunter 核对 CLI 会话名和 GPU 类型。服务端显示为 `[?]` 的实例需要在 Colab 会话列表中人工核实归属。
- Colab 返回 HTTP 429 或 503 时，本轮所有槽位一起暂停。CLI 提供 `Retry-After` 时取它与配置间隔的较大值；否则使用 `interval_sec`。
- 已启动的工作进程遇到短暂公网路由故障时，Hunter 报告路由不可用并定期复验。远端探针无响应时继续观测；连续三次取得明确的健康检查失败结果才按故障释放。正常的空闲和最长运行时间仍然生效。

## 4. 部署 Cloud Run GPU 零待机兜底（可选）

Colab 在线时自动缩零（$0/h），Colab 换卡或休眠期间由 Nginx 自动切到 Cloud Run 接住流量：

```bash
PROJECT_ID=YOUR_GCP_PROJECT_ID \
GPU_TYPE=nvidia-l4 \
API_KEY="$(openssl rand -hex 24)" \
MODEL_URL=https://huggingface.co/.../model.gguf \
./deploy/cloudrun/deploy_cloudrun_fallback.sh
```

将返回的 Cloud Run URL 填入 [deploy/nginx-fallback.example.conf](deploy/nginx-fallback.example.conf) 的 `@backup_backend`。当本月赠金低于 `hard_stop_usd` 时，`credit-guard` 会自动写入 `cr_guard.conf` 暂停 Cloud Run 兜底（Colab 隧道不受影响），次月新赠金到账后执行 `python3 -m colab_hunter credit-guard --resume` 恢复。

## 常用命令

| 命令 | 作用 |
| --- | --- |
| `python3 -m colab_hunter doctor` | 检查 `colab` / `gcloud` CLI、各账号 ADC 与配置 |
| `python3 -m colab_hunter status` | 查看守护进程、各账号 CU 余额/耗率与隧道状态 |
| `python3 -m colab_hunter hunt --order G4 --idle-min 45` | 前台运行，复用本配置的已命名会话；连续空闲 45 分钟后进入待机 |
| `python3 -m colab_hunter stop` | 停止守护并释放本次已确认的实例；守护未运行时按配置会话名核对后释放 |
| `python3 -m colab_hunter gcp-check` | 查询 Cloud Run 计费时长、实例状态与赠金直达链接 |
| `python3 -m colab_hunter credit-remind` | 每月自动去重触发 Developer 赠金领取通知 |
| `python3 -m colab_hunter credit-guard --daily` | 每日赠金巡检，触达阈值自动熔断 Cloud Run 兜底 |

## 免责声明与安全须知

- **合规风险**：本项目仅用于个人学习与研发测试；多账号自动化调度、反向隧道对外提供服务或高频轮询可能触及 Google Colab / GCP 服务条款并引发运行时回收或账号受限风险，请自行评估并遵守平台条款。
- **费用与安全**：`credit-guard` 仅作辅助估算，请同时在 GCP 控制台开启官方预算预警；切勿提交 `config.json` / ADC / 私钥，部署 Cloud Run 务必保留 `API_KEY` 或 `REQUIRE_IAM=1`。完整条款见 [DISCLAIMER.md](DISCLAIMER.md)。
- **测试**：`python3 -m unittest discover -s tests -v`
