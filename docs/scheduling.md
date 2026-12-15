# Colab 账号与任务调度

一份本地配置可以同时管理主服务和一个辅助工位。启动主守护只处理主服务，运行 `media run` 才会申请辅助卡。两者都使用本机已授权的 Colab CLI，均不会充值或另行部署云服务。

## 升级已有配置

保留原有配置、密钥和 ADC。下面是需要合并的字段示例。保留原 `defaults` 中其他参数。换成自己已授权的账号槽位，确保每个槽位的 `adc_path` 和 `colab_config_path` 分别独立。新装可以直接复制 [config.example.json](../config.example.json)。

```json
{
  "defaults": {
    "accounts": ["acc1", "acc2", "acc3"],
    "gpu_order": ["G4"],
    "allowed_gpus": ["G4"],
    "min_cu": 0
  },
  "media": {
    "accounts": ["acc1", "acc2"],
    "session_prefix": "hunter-media",
    "idle_min": 10
  }
}
```

- `defaults.accounts` 限制主守护可用账号。`--accounts` 只能从中选择。`defaults.gpu_order` 与 `--order` 中的每个卡型都必须在 `allowed_gpus` 内。旧示例的顺序含 A100，升级时一并改成上面的 G4。两个千问四预设固定使用 G4。
- `media.accounts` 是辅助任务的独立名单。缺省或为空时关闭。名单中的账号可以按需运行 T4 或 L4。两个账号都不可用时等待，不扩大范围。账号槽位只写别名，不要使用邮箱、密钥或个人信息。
- `min_cu` 是新申请及复用辅助工位前的余额门槛。余额必须严格高于它。示例的 0 要求余额为正。余额查询失败时跳过该账号。该门槛不会锁定价格，也不能保证作业运行中余额始终高于门槛。监控数值来自整个账号，不能把多份同时运行的作业各算一次账号总耗率。
- 使用同一台 Mac 或 Linux 主机、同一 `state_dir` 和会话前缀，保证锁和回执共享。独立主机之间没有分布式互斥。运行中保留原配置与状态目录。给不同的主服务使用独立的会话名和状态目录。

## 先检查账号

```bash
python3 -m colab_hunter -c ./config.json doctor
python3 -m colab_hunter -c ./config.json status --json
```

`status --json` 只查询用量和会话。工作台可读 `primary`、`media` 的 `eligible_accounts`、`eligible_gpus`、`account`、`gpu`、`state`。只有确认唯一匹配时才显示当前归属。在线表示已查到实例，模型健康和任务完成仍需另验。媒体栏的 `busy` 表示本机工位锁被持有，`owned` 表示实例与本次创建记录匹配，`last_phase` 是最近一次操作。全局 `retry_in_sec` 是剩余退避秒数。

该输出保留账号别名和余额，适合私有工作台。它不返回实例地址、日志、凭据路径或账号备注。普通 `status` 包含本机诊断信息，勿直接对外展示。

## 执行辅助作业

只传入已审核、允许在 Colab 执行的独立 Python 文件。命令会把文件正文发给所选实例执行，脚本的本地依赖和素材不会自动上传。脚本不要包含令牌、私钥或个人资料。以下命令分别演示不同的用法，每次调用都是一次实际作业。

```bash
# 默认 T4，只检查一轮。适合由现有队列调用
python3 -m colab_hunter media run --once ./approved_job.py

# 明确需要 L4，最多等待 600 秒，脚本执行超时设为 1200 秒
python3 -m colab_hunter media run --gpu L4 --max-wait 600 --timeout 1200 ./approved_job.py

# 优先尝试 T4；仅当所有合规账号明确回报 T4 缺货时，同轮回退尝试 L4
python3 -m colab_hunter media run --gpu T4 --fallback-gpu L4 --once ./approved_job.py

# 限定已授权的一个账号
python3 -m colab_hunter media run --account acc2 --once ./approved_job.py
```

优先复用卡型（含 `--fallback-gpu`）与账号都匹配的唯一具名实例。需要新卡时，先考虑有余额的空闲账号，在同等条件下轮换。T4 和 L4 共用一把锁。指定 `--fallback-gpu` 时，只有所有合规账号对主卡型都明确返回缺货（`unavailable`），才会在本轮尝试备选卡型；收到 HTTP 412、429、503、超时或归属不明时立即停止并遵守退避，不切卡也不换号绕限。派发脚本前核对实例和 `nvidia-smi` 型号。脚本提交后不会自动重跑。

默认在当前进程等待，退出进程不会留下新的后台排队任务。可使用 `--once` 或 `--max-wait` 控制等待。已经发出的网络请求可能晚于等待时限返回。`--timeout` 默认 900 秒。

| 作业结果 | 调用方处理 |
| --- | --- |
| 0 | 已收到成功退出和原实例回读。按业务验收产物 |
| 2 且提示 `Media pending` | 尚未提交，原任务可保留排位。参数错误也可能返回 2，先核对错误信息 |
| 1 或执行期间断联 | 先查原任务和已有产物。不要按失败码自动再投一份 |

## 申请、释放判定与限时生产窗口

- **余额与归属**：新申请只使用余额明确且严格高于 `defaults.min_cu` 的账号，优先空闲账号；申请超时后先查同名会话并在 `admission.json` 记录跨重启退避。服务端显示为 `[?]` 的实例须人工核实归属。
- **退避策略**：普通轮询间隔默认在 `interval_sec` 上随机浮动 ±15%（`--jitter 0` 可关闭）。收到 HTTP 429 或 503 时暂停所有槽位并遵守服务端 `Retry-After`；收到 HTTP 401/403/412 或并发受限时进入长退避（`restricted`），不换号绕限。
- **启动恢复与空闲排空**：启动未通过时，默认从拿卡起保留原实例最多 45 分钟并重试一次。已上线的 `llama.cpp` 在存在生成中、排队请求或探针无法确认时暂停空闲计时，排空后重新计时并在释放前复查一次。`max_hours` 最长持卡时长独立生效。
- **限时生产保留窗口**：在需要连续批处理、暂缓空闲熔断时，可在 `demand.window_path`（默认 `<state_dir>/production-window.json`）写入权限为 `0600` 的普通 JSON 文件（硬顶上限 20 小时，超时或权限过宽自动忽略）：

```json
{
  "enabled": true,
  "scope": "colab-gpu-hunter",
  "from_epoch": 1765700000,
  "until_epoch": 1765736000
}
```

窗口生效期间，`status --json` 的 `production_window_active` 为 `true`，主守护不会因空闲进入待机或触发空闲熔断，到期后自动恢复省电策略。
- **结构化事件日志（`events.jsonl`）**：主守护会在 `<state_dir>/events.jsonl` 追加脱敏 JSONL 生命周期事件（`acquired`、`online`、`released`，上限 500 条），仅记录槽位别名、GPU、原因与用量变化，不含实例地址或凭据，方便外部监控脚本零 Token 消费。
- **多账号蓝绿切卡原则**：若通过自建网关（如 Nginx）把主服务从备用账号迁移回主力账号，建议先在目标槽位预热新 G4、校验 `/health` 与推理冒烟，再原子切换上游端口并等待旧实例在途请求排空后再执行释放，避免中断长流式响应。

## 回收与异常恢复

辅助卡没有常驻抢卡进程。Hunter 确认是自己新建的实例后，会启动仅负责空闲回收的临时进程。最后一次作业结束后，默认空闲 10 分钟才释放。配置为 0 时，作业成功后立即核验并回收。复用外部已有实例不会取得它的释放权。释放前核对账号、会话、卡型和实例指纹，释放后再查服务端。主守护的 `stop` 只处理主会话。

主机重启或清理进程退出后，可手动执行 `python3 -m colab_hunter media reap` 核验到期的辅助实例。状态为 `uncertain` 或异常中断遗留的 `running` 时，先确认原作业已结束、产物已保全、工位锁已空闲，再在空闲期满后执行 `python3 -m colab_hunter media reap --confirm-idle`。确认操作不会释放外部工位。无法确认身份、账号权限或释放结果时，保留实例并在 Colab 会话列表核查，期间仍可能消耗 CU。
