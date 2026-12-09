# 免责声明与安全提示 (Disclaimer & Security Notice)

使用本项目（`colab-gpu-hunter`）前请仔细阅读以下条款；克隆、部署或运行本仓库代码即视为你已理解并接受全部风险。

## 1. 平台服务条款与账号风控风险

- 本项目仅作为个人学习、研发实验与自动化运维架构参考，调用 Google 官方开源 `google-colab-cli` 及 `gcloud` CLI，不包含任何破解、绕过认证或逆向协议代码。
- **合规提醒**：Google Colab 与 Google Cloud Platform（GCP）服务条款对**多账号规避配额、绕过空闲限制、高频自动化请求、通过反向代理/隧道长期承载对外服务或批量套取赠金**存在明确限制。
- 在生产或高频场景下使用本工具，可能触发平台风控策略，导致运行时被强制回收、算力单元（CU）失效，甚至导致对应 Google / Colab / GCP 账号权限受限或封禁。**是否使用及如何配置参数由使用者自行评估并承担全部后果。**

## 2. 账单与云资源费用免责

- 本项目的 `credit-guard` 仅基于 Cloud Monitoring 指标做辅助估算，存在统计延迟，且不涵盖网络出网流量（Egress）、存储、构建及其他云服务费用。
- 本工具**不能替代** Google Cloud Console 官方的 **Budgets & Alerts（预算与预警）** 配置；一切实际产生的云服务费用均由使用者自行承担。

## 3. 安全加固建议

- **凭据隔离**：切勿将 `config.json`、`application_default_credentials.json`、`*.env`、`API_KEY` 或 SSH 私钥提交到任何代码仓库或共享给他人。
- **SSH 隧道最小权限**：若启用 VPS 反向隧道，请使用独立无 shell 登录权限的低权限隧道账号，并在 VPS `sshd_config` 中限制 `AllowTcpForwarding remote`、`PermitTTY no`、`ForceCommand /usr/sbin/nologin` 及允许监听的回环端口。
- **Cloud Run 鉴权**：部署 Cloud Run 兜底时务必配置高强度 `API_KEY` 或启用 `REQUIRE_IAM=1`，避免公网裸奔导致算力被盗刷。

## 4. 无担保声明 (AS-IS)

本项目按 MIT 协议以“现状（AS IS）”提供，不附带任何明示或暗示的适用性、稳定性或合规性担保。作者及贡献者不对因使用或无法使用本软件引发的任何账号受限、数据丢失、业务中断、云账单扣费或其他直接、间接损失承担任何责任。

---

*English Summary: This project is provided "AS IS" under the MIT License for personal research and educational automation only. Automated multi-account orchestration, reverse tunneling, or serving persistent workloads on Google Colab may violate Google Colab / GCP Terms of Service and risk runtime termination or account suspension. Built-in credit guards are best-effort estimates and do not replace official GCP Billing Budgets. Users assume all legal, compliance, security, and billing responsibilities.*
