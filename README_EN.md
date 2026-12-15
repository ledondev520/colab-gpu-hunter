<p align="left">
  <img src="assets/logo.png" width="72" height="72" alt="colab-gpu-hunter" />
</p>

# colab-gpu-hunter

[简体中文](README.md) | English

A multi-account Google Colab GPU scheduler and on-demand hunter with reproducible Qwen4-35B-A3B presets (official `stock` and uncensored `heretic` v2), an optional G4 co-hosted multimodal sidecar (`Z-Image-Turbo` + Doc RAG + ASR), demand-only T4/L4 worker slots, zero-idle Cloud Run GPU fallback, and monthly GCP credit guards. Built with the Python 3.10+ standard library and zero private configuration.

## Key Capabilities

- **Split-Track Multi-Account Scheduling**: Reserves the primary daemon for verified G4 (or configured) sessions with ownership checks and idle release; runs auxiliary T4/L4 Python jobs serially on demand with `--fallback-gpu` failover and unified HTTP 412/429/503 backoff.
- **Qwen4-35B-A3B + G4 Co-Hosted Sidecar**: Pinned `stock` and `heretic` (Heretic v2) presets verified by revision and SHA-256 for both Colab G4 and Cloud Run (RTX PRO 6000). Optionally co-hosts an Apache 2.0 `Tongyi-MAI/Z-Image-Turbo` image generation / img2img endpoint, `Qwen3-Embedding/Reranker-0.6B` RAG, and `Qwen3-ASR-1.7B` on the same 96 GiB G4.
- **0-CU Standby, Bounded Hold Windows & JSONL Events**: Automatically releases idle GPUs into 0-CU standby and wakes on incoming traffic; supports operator-bounded production hold windows (hard-capped at 20 hours, `0600` file checks) and sanitized lifecycle JSONL logs (`events.jsonl`).
- **Cloud Run Fallback & Agent Integrations**: Optional VPS Nginx failover to scale-to-zero Cloud Run during GPU rotation, monthly GCP Developer credit reminders/guards, and ready-to-use examples for Codex CLI, Pi Agent, OpenCode, and Python Agents SDK.

## Choose Your Guide

| Goal | Documentation |
| --- | --- |
| Deploy Qwen4-35B (`stock` / `heretic` v2) and the G4 `Z-Image-Turbo` sidecar | [Qwen4 & Sidecar Guide (CN)](docs/qwen4.md) |
| Multi-account routing, T4/L4 media jobs, hold windows & recovery | [Scheduling & Operations (CN)](docs/scheduling.md) |
| Connect Codex CLI, Pi Agent, OpenCode, or Python Agents SDK | [Agent Client Setup (CN)](docs/agents.md) |
| Custom workloads, 24/7 Cloud VM hosting, GCP credit guard & single-file Cloud Run | [Custom Hosting & Cloud Run (CN)](docs/cloudrun-custom.md) |

## Quick Start

### Option 1: One-Line Agent Setup (Recommended)

Paste this single sentence into Claude Code, Codex, OpenCode, Cursor, or any coding agent to inspect your environment and guide deployment automatically:

```text
Read https://github.com/ledondev520/colab-gpu-hunter and its docs, check my local environment, and walk me through setting up Colab GPU hunting and Qwen4 (with the optional Z-Image-Turbo sidecar) — ask before authorizing accounts or allocating any GPU.
```

### Option 2: Manual CLI Setup

<details>
<summary>Expand 3-step manual commands (Qwen4 Heretic v2 + optional Z-Image-Turbo sidecar)</summary>

1. Install CLI and authorize isolated account slots:

```bash
git clone https://github.com/ledondev520/colab-gpu-hunter.git
cd colab-gpu-hunter
chmod +x scripts/*.sh deploy/cloudrun/*.sh examples/*.sh examples/codex-qwen4

curl -LsSf https://astral.sh/uv/install.sh | sh
uv tool install git+https://github.com/googlecolab/google-colab-cli.git@v0.8.1

./scripts/auth_account.sh acc1
./scripts/auth_account.sh acc2
```

2. Initialize and start the G4 daemon (use `stock` for official weights or `heretic` for Heretic v2):

```bash
python3 -m colab_hunter qwen4 init heretic --accounts acc1,acc2 --with-sidecar

cfg="$HOME/.config/colab-gpu-hunter/qwen4-heretic/config.json"
python3 -m colab_hunter --config "$cfg" doctor    # Read-only preflight (0 CU)
python3 -m colab_hunter --config "$cfg" start     # Requests a G4 and consumes CU while active
python3 -m colab_hunter --config "$cfg" status
```

3. Forward to local OpenAI-compatible APIs (`8080`: Qwen4, `8081`: Sidecar):

```bash
python3 -m colab_hunter qwen4 connect heretic --port 8080 --sidecar-port 8081

key="$(tr -d '\r\n' < "$HOME/.config/colab-gpu-hunter/qwen4-heretic/config-state/openai.key")"
curl -fsS http://127.0.0.1:8080/v1/models -H "Authorization: Bearer $key"
```

Run `python3 -m colab_hunter --config "$cfg" stop` when finished to release the Colab session.

</details>

## Common Commands

| Command | Purpose |
| --- | --- |
| `python3 -m colab_hunter doctor` | Read-only check for `colab` / `gcloud`, ADC slots, and config validity |
| `python3 -m colab_hunter status --json` | Read-only sanitized inventory (slots, CU, hold window, media lock, backoff) |
| `python3 -m colab_hunter qwen4 init <stock\|heretic> [--with-sidecar]` | Generate a private Qwen4 config and OpenAI bearer key (optional G4 sidecar) |
| `python3 -m colab_hunter qwen4 connect <stock\|heretic> [--sidecar-port 8081]` | Forward the active G4 LLM (and optional sidecar) to local loopback ports |
| `python3 -m colab_hunter qwen4 cloudrun <stock\|heretic> ... [--apply]` | Preview or deploy scale-to-zero Cloud Run on RTX PRO 6000 |
| `python3 -m colab_hunter media run --gpu T4 --fallback-gpu L4 ./job.py` | Run a demand-only T4 job, falling back to L4 only after all slots report T4 unavailable |
| `python3 -m colab_hunter media reap` | Verify and release expired auxiliary runtimes owned by this scheduler |
| `python3 -m colab_hunter stop` | Stop the primary daemon and verify release of the configured named session |
| `python3 -m colab_hunter credit-guard --dry-run` | Dry-run monthly GCP credit budget checks and fallback circuit breaker |

## Safety & Disclaimer

- **Compliance**: Intended for personal research and testing only. Multi-account automation, reverse tunnels, or aggressive polling may violate Google Colab or GCP Terms of Service and result in runtime termination or account restrictions. See [DISCLAIMER.md](DISCLAIMER.md).
- **Credentials & Spend**: Never commit `config.json`, ADC files, SSH private keys, or `openai.key`. `credit-guard` is an estimate only; configure official GCP Billing Budgets alongside it.
- **Tests**: `python3 -m unittest discover -s tests -v`
