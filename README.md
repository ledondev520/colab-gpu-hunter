# colab-gpu-hunter

多账号 Google Colab GPU 协同抢卡与生命周期编排守护程序（零第三方 Python 依赖，基于官方开源 `google-colab-cli`）。

核心目标：把多个 Google 账号的 Colab 算力单元（CU）协同成一条稳定的可插拔 GPU 算力池，在**不浪费空闲 CU**的前提下实现自动轮询抢卡、孤儿实例接管与清理、任务自举、SSH 反向隧道挂载、按需省电待机与到期自动轮换。

---

## 核心特性

- **多账号阶梯轮询**：支持配置 `acc1 / acc2 / acc3 ...` 任意数量账号及 GPU 优先级阶梯（如 `G4 -> A100 -> L4`）；运行期间新增授权账号自动热加入轮询池，无需重启守护进程。
- **0-CU 等待与孤儿实例自动接管/清理**：等待抢卡期间零 CU 消耗；若请求本地超时（`ReadTimeout`）但 Google 服务端实际已分配卡，自动通过 `colab_cli` 状态接口接管（防止无人管理的孤儿卡白烧 CU）；异常退出、手动停止或超时自动双层释放。
- **无感热接管（Hot-Reattach）**：本机重启守护时若远端服务与隧道仍健康，直接接管不重下模型、不中断服务。
- **按需省电熔断（0-CU Standby）**：可选接入业务活跃状态接口（返回 `{"activity":{"lastTs":...,"idleSec":...}}`）；连续 `idle_min` 分钟无业务调用即自动释卡归零，收到新请求后数秒内自动唤醒抢卡。
- **可插拔远程负载（Workloads）**：
  - `noop`：仅抢卡保活并可选建立 SSH 反向隧道（适合直接 `colab exec` / 自定义接入）。
  - `custom_script`：自动上传并启动你本地任意 `.sh` / `.py` 脚本（vLLM / ComfyUI / Ollama / 训练脚本等）并等待 `/health`。
  - `llama_cpp`：内置 `llama.cpp` CUDA 预检、`aria2c` 并行拉取 GGUF 与按显存自适应上下文启动模板。
- **反误判探活与自动轮换**：连续 3 次探活失败（且结合 VPS 隧道端口复核）才判定掉线；支持 `--max-hours` 到期优雅释放并轮换下一张卡。
- **可选通知**：macOS 原生通知中心 + 可选 Telegram Bot 告警（支持可选 SSH 跳板机中继）。

---

## 工作流架构

```text
[Local Mac / Linux Daemon: colab-gpu-hunter]
   |-- Round-robin ADC auth (acc1 -> acc2 -> acc3) via google-colab-cli
   |-- Orphan check & adoption (zero unmanaged CU burn)
   |-- Demand gate (optional: poll status_url -> 0-CU standby when idle)
   v
[Acquired Colab GPU VM (G4 / A100 / L4)]
   |-- Bootstrap workload (noop / custom_script / llama_cpp)
   |-- Auto-reconnecting SSH reverse tunnel (-R 127.0.0.1:18942 -> 127.0.0.1:18080)
   v
[Optional VPS Nginx Upstream]
   |-- Primary: 127.0.0.1:18942 (Colab GPU)
   |-- Backup : fallback server (<1ms failover when Colab rotates or sleeps)
```

---

## 5 分钟快速上手

### 1. 安装前置工具

需要 Python 3.10+、`gcloud` CLI（用于一次性多账号 ADC 授权）以及 Google 官方开源 `google-colab-cli`：

```bash
# 安装 uv（如尚未安装）
curl -LsSf https://astral.sh/uv/install.sh | sh

# 安装官方 google-colab-cli
uv tool install git+https://github.com/googlecolab/google-colab-cli.git

# 确认 colab 命令可用
colab --help
```

### 2. 为每个 Google 账号做隔离授权

脚本会使用独立的 `CLOUDSDK_CONFIG=~/.config/gcloud-<slot>` 目录保存凭据，多个 Google 账号互不覆盖：

```bash
chmod +x scripts/auth_account.sh scripts/install_launchd.sh
./scripts/auth_account.sh acc1
./scripts/auth_account.sh acc2   # 可选：添加更多账号
```

### 3. 创建本地配置并自检

```bash
cp config.example.json config.json
# 按需编辑 config.json（默认 workload=noop, tunnel=false, demand=false，无需 VPS 即可直接跑通）

python3 -m colab_hunter doctor
python3 -m colab_hunter status
```

### 4. 启动抢卡守护

```bash
# 前台测试单轮（抢到即按 workload 启动，Ctrl+C 自动释卡）
python3 -m colab_hunter hunt --order G4,A100,L4 --once

# 前台持续运行（最多挂机 8 小时后轮换，空闲熔断关闭）
python3 -m colab_hunter hunt --order G4 --interval 180 --max-hours 8.0 --idle-min 0

# 后台守护运行（PID 跟踪，日志输出到 ~/.config/colab-gpu-hunter/hunter.log）
python3 -m colab_hunter start --order G4 --interval 180 --max-hours 8.0

# 查看状态 / 优雅停止并清理全部孤儿卡
python3 -m colab_hunter status
python3 -m colab_hunter stop
```

---

## 进阶配置

### 接入自有 VPS 反向隧道与 Nginx 无缝切换

1. 在本地生成专用无密码隧道密钥，并把公钥放到 VPS 受限隧道用户的 `~/.ssh/authorized_keys`（建议限制 `no-pty,permitopen` 或独立低权限账号）：
   ```bash
   mkdir -p ~/.config/colab-gpu-hunter
   ssh-keygen -t ed25519 -N "" -f ~/.config/colab-gpu-hunter/tunnel_ed25519
   ```
2. 在 `config.json` 中开启 `tunnel.enabled = true`，填入 `vps_host`、`vps_user`、`remote_port`、`local_port`。
3. 参考 [deploy/nginx-fallback.example.conf](deploy/nginx-fallback.example.conf) 配置 Nginx 主备路由：Colab 隧道在线时优先走 Colab，释放或轮换瞬间自动回落到备用后端。

### 开启按需省电待机（0-CU Standby）

若你的后端提供一个返回如下 JSON 的轻量状态接口：

```json
{
  "ts": 1700000000,
  "activity": {
    "lastTs": 1700000000,
    "idleSec": 120
  }
}
```

在 `config.json` 中设置：
- `demand.enabled = true`、`demand.status_url = "https://your-domain.example/api/status"`
- `defaults.idle_min = 45`

无流量超过 45 分钟后守护会自动释放 Colab GPU 并进入 0-CU 待机；一旦状态接口的 `lastTs` 刷新，会在 `demand.poll_sec`（默认 20 秒）内自动唤醒抢卡。

### 开启 Telegram 告警（可选）

创建 `~/.config/colab-gpu-hunter/telegram.env`（权限 `600`）：

```env
TG_BOT_TOKEN=123456:replace_with_your_bot_token
TG_CHAT_ID=123456789
```

将 `config.json` 中 `notify.telegram_enabled` 设为 `true`，运行 `python3 -m colab_hunter test-notify` 测试连通性。

### 开机自启（macOS LaunchAgent / Linux systemd）

- **macOS**：
  ```bash
  ./scripts/install_launchd.sh
  ```
- **Linux**：参考 [deploy/colab-gpu-hunter.service](deploy/colab-gpu-hunter.service) 修改路径后放到 `~/.config/systemd/user/` 并启用。

---

## 运行测试

```bash
python3 -m unittest discover -s tests -v
```

---

## 注意事项与合规提示

- 本仓库**不包含任何凭据、私钥、个人域名、服务器地址或模型权重**；`.gitignore` 已默认排除 `config.json`、`*.env`、`*_ed25519*` 与日志。
- 请合理设置 `interval_sec`（建议 `>= 180` 秒）与 `max_hours`（建议 `<= 8` 小时），遵守 Google Colab 服务条款，切勿高频刷接口。
