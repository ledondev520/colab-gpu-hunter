"""Pinned Qwen4 presets and deployment commands for Colab and Cloud Run."""

from __future__ import annotations

import argparse
import hashlib
import json
import os
from pathlib import Path
import re
import secrets
import shlex
import shutil
import subprocess
import tempfile

from .colab_client import ColabClient
from .config import load_config

PRESETS = {
    "stock": (
        "qwen4-35b-a3b",
        "unsloth/Qwen4-35B-A3B-GGUF",
        "3260a77d6f04ad2a5b227b1915b6a1d148140fad",
        (
            ("UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00001-of-00002.gguf", 23664328800,
             "d37d19099ff3c2eebc58c0bea9e0919fb4a1a4697d61e6081660762489b5f433"),
            ("UD-Q4_K_M/Qwen4-35B-A3B-UD-Q4_K_M-00002-of-00002.gguf", 11520258240,
             "419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4"),
            ("mmproj-F16.gguf", 899283200, "3805de49141d2695d7d399ec67766b9f9d9b5f7b00050c1f3e78b3793be77ac6"),
        ),
    ),
    "heretic": (
        "qwen4-35b-a3b-heretic",
        "OS-Software/Qwen4-35B-A3B-Uncensored-Heretic-v2-GGUF",
        "a40207a104819012c92553a190b1ea2476cd6eef",
        (
            ("Qwen4-35B-A3B-Uncensored-Heretic-v2-UD-Q4_K_XL-00001-of-00002.gguf", 24719106144,
             "813130b3bc4ced01bb48cd3957d357d50d9c8643c1d0eb450013bc221cd59c26"),
            ("Qwen4-35B-A3B-Uncensored-Heretic-v2-UD-Q4_K_XL-00002-of-00002.gguf", 11520258240,
             "419b93856e79a6f2338160d98d3b6b75042c57786af92c3010405b7b808dc4b4"),
            ("mmproj-Qwen4-35B-A3B-BF16.gguf", 902822144, "db3ccef727493272bd338ca87a3e186caaf5fe442118de1c561f7e07ac15a70e"),
        ),
    ),
}
REGIONS = ("us-central1", "asia-southeast1", "asia-south2", "europe-west4")
SIDECAR_PIP_PACKAGES = [
    "fastapi",
    "uvicorn[standard]",
    "python-multipart",
    "pillow",
    "soundfile",
    "transformers",
    "diffusers",
    "accelerate",
    "pymupdf",
    "python-docx",
    "openpyxl",
]


def model_files(variant):
    _, repository, revision, files = PRESETS[variant]
    return [
        dict(filename=Path(name).name, url=f"https://huggingface.co/{repository}/resolve/{revision}/{name}",
             size=size, sha256=sha)
        for name, size, sha in files
    ]


def profile_path(variant, explicit=None):
    if explicit:
        return Path(explicit).expanduser().resolve()
    return Path.home() / ".config" / "colab-gpu-hunter" / f"qwen4-{variant}" / "config.json"


def init_profile(variant, path, accounts, telegram_env=None, media_accounts=(), with_sidecar=False):
    if path.exists():
        raise ValueError(f"Profile already exists: {path}")
    if not accounts or any(not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) for name in accounts):
        raise ValueError("Use account slot names such as acc1.")
    if not set(media_accounts).issubset(accounts) or len(set(media_accounts)) != len(media_accounts):
        raise ValueError("Media slots must be a distinct subset of --accounts.")
    state_dir = path.parent / f"{path.stem}-state"
    state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    key = state_dir / "openai.key"
    if not key.exists():
        write_private(key, secrets.token_hex(32) + "\n")
    model_id = PRESETS[variant][0]
    files = model_files(variant)
    workload = {
        "kind": "llama_cpp", "session_name": model_id, "api_key_path": str(key),
        "llama_model_id": model_id, "llama_gguf_files": files,
        "llama_gguf_entry": files[0]["filename"], "llama_mmproj": files[-1]["filename"],
        "llama_min_vram_mib": 65536,
    }
    if with_sidecar:
        sidecar_script = Path(__file__).resolve().parents[1] / "examples" / "sidecar" / "g4_tools_sidecar.py"
        workload.update(
            sidecar_script_path=str(sidecar_script),
            sidecar_port=18081,
            sidecar_min_vram_mib=70000,
            sidecar_pip_packages=list(SIDECAR_PIP_PACKAGES),
        )
    data = {
        "state_dir": str(state_dir),
        "accounts": {name: {"label": name} for name in accounts},
        "defaults": {"accounts": accounts, "gpu_order": ["G4"], "allowed_gpus": ["G4"], "idle_min": 45, "max_hours": 8},
        "workload": workload,
        "gcp": {"cloudrun_service": model_id, "cloudrun_gpu_type": "nvidia-rtx-pro-6000"},
    }
    if media_accounts:
        data["media"] = {"accounts": list(media_accounts), "idle_min": 10}
    if telegram_env:
        data["notify"] = {
            "telegram_enabled": True,
            "telegram_env_path": str(Path(telegram_env).expanduser().resolve()),
        }
    write_private(path, json.dumps(data, indent=2) + "\n")
    print(f"Profile: {path}")
    print(f"OpenAI key file: {key}")
    print(f"Start: python3 -m colab_hunter --config {shlex.quote(str(path))} start")
    if with_sidecar:
        print(f"Sidecar (Z-Image-Turbo + RAG + ASR) enabled on G4 port 18081; forward with: python3 -m colab_hunter qwen4 connect {variant} --port 8080 --sidecar-port 8081")


def write_private(path, data):
    with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
        handle.write(data)


def connect(cfg, port, account, sidecar_port=0):
    if not 1 <= port <= 65535:
        raise ValueError("Local port must be between 1 and 65535.")
    if sidecar_port:
        if not 1 <= sidecar_port <= 65535 or sidecar_port == port:
            raise ValueError("Sidecar port must be between 1 and 65535 and differ from --port.")
    accounts = cfg.ready_accounts([account] if account else None)
    client = ColabClient(cfg)
    matches = []
    for slot in accounts:
        row = client.named_session(slot, cfg.workload.session_name)
        if row:
            if row[1] != "G4":
                raise ValueError("Qwen4 requires a verified G4 session.")
            matches.append((slot, row[0]))
    if len(matches) != 1:
        raise ValueError("Expected one live named session. Start the profile or select its account with --account.")
    slot, endpoint = matches[0]
    if not re.fullmatch(r"[A-Za-z0-9._-]+", endpoint):
        raise ValueError("Unrecognized Colab endpoint.")
    cfg.state_dir.mkdir(parents=True, mode=0o700, exist_ok=True)
    identity = cfg.state_dir / "colab-ssh"
    if not identity.is_file():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(identity)], check=True)
    known_hosts = cfg.state_dir / "colab-known-hosts"
    acct = cfg.accounts[slot]
    # The command-mode bridge resolves an existing session and does not allocate one.
    bridge = [client.colab_bin or "colab", "--auth=adc", "--config", str(acct.colab_config_path),
              "ssh", "--proxy-mode", "--colab-internal-mode", "cmd",
              "-s", cfg.workload.session_name, "-i", str(identity)]
    forwards = ["-L", f"127.0.0.1:{port}:127.0.0.1:{cfg.tunnel.local_port}"]
    if sidecar_port:
        forwards.extend(["-L", f"127.0.0.1:{sidecar_port}:127.0.0.1:{cfg.workload.sidecar_port}"])
    cmd = ["ssh", "-F", "/dev/null", "-N", "-i", str(identity), "-o", "IdentitiesOnly=yes",
           "-o", "ExitOnForwardFailure=yes", "-o", "StrictHostKeyChecking=accept-new",
           "-o", f"UserKnownHostsFile={known_hosts}", "-o", f"HostKeyAlias={endpoint}",
           "-o", f"ProxyCommand={shlex.join(bridge).replace('%', '%%')}",
           *forwards, "root@colab-runtime"]
    print(f"OpenAI base URL: http://127.0.0.1:{port}/v1", flush=True)
    if sidecar_port:
        print(f"Sidecar base URL: http://127.0.0.1:{sidecar_port}/v1", flush=True)
    print(f"OpenAI key file: {cfg.workload.api_key_path}", flush=True)
    return subprocess.run(cmd, env=client.build_env(acct)).returncode


def stage_files(bucket, prefix, files, project, stage, cache):
    for item in files:
        url = f"gs://{bucket}/{prefix}/{item['filename']}"
        describe = subprocess.run(
            ["gcloud", "storage", "objects", "describe", url, "--project", project, "--format=json"],
            capture_output=True, text=True,
        )
        if describe.returncode == 0:
            obj = json.loads(describe.stdout)
            if int(obj.get("size", -1)) != item["size"] or (obj.get("metadata") or {}).get("sha256") != item["sha256"]:
                raise ValueError(f"Unexpected object contents or missing sha256 metadata: {url}")
            continue
        if "404" not in describe.stderr and "not found" not in describe.stderr.lower():
            raise RuntimeError(f"Could not verify object: {url}\n{describe.stderr.strip()}")
        if not stage:
            raise ValueError(f"Missing weight: {url}. Re-run with --stage-weights to upload the pinned file.")
        file = cache / item["filename"]
        subprocess.run(["curl", "-fsSL", "--retry", "3", "-o", str(file), item["url"]], check=True)
        with file.open("rb") as handle:
            digest = hashlib.sha256()
            for block in iter(lambda: handle.read(8 * 1024 * 1024), b""):
                digest.update(block)
        if file.stat().st_size != item["size"] or digest.hexdigest() != item["sha256"]:
            raise ValueError(f"Checksum mismatch: {item['filename']}")
        subprocess.run(["gcloud", "storage", "cp", str(file), url, "--project", project,
                        "--if-generation-match=0", f"--custom-metadata=sha256={item['sha256']}"], check=True)
        file.unlink()


def deploy_cloudrun(args):
    model_id, _, revision, _ = PRESETS[args.variant]
    files = model_files(args.variant)
    prefix = f"qwen4/{args.variant}/{revision}"
    service = args.service or model_id
    for name, value, pattern in (
        ("project", args.project, r"[a-z][a-z0-9-]{4,28}[a-z0-9]"),
        ("service", service, r"[a-z](?:[a-z0-9-]{0,47}[a-z0-9])?"),
        ("bucket", args.bucket, r"[a-z0-9][a-z0-9._-]{1,220}[a-z0-9]"),
        ("repository", args.repository, r"[a-z][a-z0-9_-]{0,62}"),
        ("service account", args.service_account, r"[\w.-]+@[\w.-]+\.gserviceaccount\.com"),
    ):
        if not re.fullmatch(pattern, value):
            raise ValueError(f"Invalid {name}.")
    if args.bearer_secret and not re.fullmatch(r"[A-Za-z0-9_-]+:[1-9][0-9]*", args.bearer_secret):
        raise ValueError("Bearer secret must use NAME:VERSION with a numeric version.")

    image = f"{args.region}-docker.pkg.dev/{args.project}/{args.repository}/{service}:latest"
    build = ["gcloud", "builds", "submit", str(Path(__file__).resolve().parents[1] / "deploy" / "cloudrun"),
             "--project", args.project, "--tag", image, "--format=value(results.images[0].digest)"]
    variables = {
        "MODEL_ID": model_id, "MODEL_DIR": f"/models/{prefix}", "MODEL_FILE": files[0]["filename"],
        "MMPROJ_FILE": files[-1]["filename"], "MODEL_FILES": ":".join(item["filename"] for item in files),
        "CTX_SIZE": "131072", "PARALLEL": "4", "REQUIRE_IAM": "0" if args.bearer_secret else "1",
    }
    deploy = [
        "gcloud", "run", "deploy", service, "--project", args.project, "--region", args.region,
        "--image", image, "--service-account", args.service_account,
        "--execution-environment=gen2", "--cpu=20", "--memory=80Gi", "--gpu=1",
        "--gpu-type=nvidia-rtx-pro-6000", "--no-gpu-zonal-redundancy", "--no-cpu-throttling",
        "--min-instances=0", "--max-instances=1", "--concurrency=4", "--timeout=3600s",
        "--startup-probe=httpGet.path=/health,httpGet.port=8080,periodSeconds=24,timeoutSeconds=5,failureThreshold=10",
        "--add-volume", f"name=models,type=cloud-storage,bucket={args.bucket},readonly=true",
        "--add-volume-mount", "volume=models,mount-path=/models",
        "--set-env-vars", ",".join(f"{key}={value}" for key, value in variables.items()),
        "--quiet",
    ]
    if args.bearer_secret:
        deploy.extend(["--allow-unauthenticated", "--set-secrets", "API_KEY=" + args.bearer_secret])
    else:
        deploy.append("--no-allow-unauthenticated")

    if not args.apply:
        print(f"Weights: gs://{args.bucket}/{prefix}/ ({sum(item['size'] for item in files):,} bytes)")
        print(f"Stage missing files: {'yes' if args.stage_weights else 'no'}")
        print(shlex.join(build))
        print(shlex.join(deploy))
        print("Preview only. Pass --apply to execute these paid cloud operations.")
        return 0
    if not shutil.which("gcloud"):
        raise RuntimeError("gcloud CLI is required.")
    cache_parent = Path(args.cache_dir).expanduser() if args.cache_dir else None
    with tempfile.TemporaryDirectory(prefix="qwen4-weights-", dir=cache_parent) as directory:
        stage_files(args.bucket, prefix, files, args.project, args.stage_weights, Path(directory))
    lines = subprocess.check_output(build, text=True).strip().splitlines()
    digest = lines[-1] if lines else ""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", digest):
        raise RuntimeError("Cloud Build did not return an image digest.")
    deploy[deploy.index("--image") + 1] = image.removesuffix(":latest") + "@" + digest
    subprocess.run(deploy, check=True)
    url = subprocess.check_output(
        ["gcloud", "run", "services", "describe", service, "--project", args.project, "--region", args.region,
         "--format=value(status.url)"], text=True,
    ).strip()
    print(f"OpenAI base URL: {url}/v1")
    print(f"Model: {model_id}")
    return 0


def add_commands(parser):
    sub = parser.add_subparsers(dest="qwen4_cmd", required=True)
    init = sub.add_parser("init", help="Create a private Colab profile and API key")
    init.add_argument("variant", choices=PRESETS)
    init.add_argument("--accounts", default="acc1", help="Comma-separated ADC slot names")
    init.add_argument("--media-accounts", help="Optional subset of --accounts eligible for shared T4/L4 jobs")
    init.add_argument("--telegram-env", help="Optional local env file for Telegram alerts")
    init.add_argument("--with-sidecar", action="store_true",
                      help="Co-host the optional G4 sidecar (Z-Image-Turbo image gen + Doc RAG + ASR) on port 18081")
    tunnel = sub.add_parser("connect", help="Forward the named Colab API to this computer")
    tunnel.add_argument("variant", choices=PRESETS)
    tunnel.add_argument("--account", help="Account slot, if more than one is configured")
    tunnel.add_argument("--port", type=int, default=8080, help="Local listening port")
    tunnel.add_argument("--sidecar-port", type=int, default=0,
                        help="Optional local port forwarding to the G4 sidecar (e.g. 8081 -> 18081)")
    cloud = sub.add_parser("cloudrun", help="Plan or deploy a Qwen4 RTX PRO 6000 service")
    cloud.add_argument("variant", choices=PRESETS)
    cloud.add_argument("--project", required=True)
    cloud.add_argument("--bucket", required=True, help="Existing Cloud Storage bucket for pinned weights")
    cloud.add_argument("--service-account", required=True, help="Dedicated Cloud Run runtime service account")
    cloud.add_argument("--region", choices=REGIONS, default="us-central1")
    cloud.add_argument("--repository", default="qwen4", help="Existing Docker Artifact Registry repository")
    cloud.add_argument("--service", help="Override the default service name")
    cloud.add_argument("--bearer-secret", help="Secret Manager NAME:VERSION for an OpenAI bearer key")
    cloud.add_argument("--stage-weights", action="store_true", help="Download, verify and upload missing weights")
    cloud.add_argument("--cache-dir", help="Existing local folder with space for the largest shard")
    cloud.add_argument("--apply", action="store_true", help="Run storage, build and GPU deployment operations")


def run(args):
    if args.qwen4_cmd == "cloudrun":
        return deploy_cloudrun(args)
    path = profile_path(args.variant, args.config)
    if args.qwen4_cmd == "init":
        accounts = list(dict.fromkeys(name.strip() for name in args.accounts.split(",")))
        media_accounts = [key.strip() for key in args.media_accounts.split(",")] if args.media_accounts else []
        init_profile(args.variant, path, accounts, args.telegram_env, media_accounts, with_sidecar=args.with_sidecar)
        return 0
    return connect(load_config(str(path)), args.port, args.account, sidecar_port=args.sidecar_port)
