"""Pluggable remote Colab bootstrap builders and liveness/route probes."""

from __future__ import annotations

import base64
import json
import re
import subprocess
import time
import urllib.request
from pathlib import Path

from .config import HunterConfig, TunnelConfig

_SAFE_SSH_TOKEN = re.compile(r"^[A-Za-z0-9._:-]+$")


def _build_tunnel_forwards(tunnel: TunnelConfig) -> list[tuple[int, int]]:
    pairs = [(tunnel.remote_port, tunnel.local_port)]
    for item in tunnel.extra_forwards:
        rp = int(item.get("remote_port", 0))
        lp = int(item.get("local_port", 0))
        if rp > 0 and lp > 0:
            pairs.append((rp, lp))
    return pairs


def build_remote_bootstrap_py(cfg: HunterConfig) -> str:
    """Build the self-contained Python bootstrap script executed inside Colab VM."""
    wl = cfg.workload
    tun = cfg.tunnel

    api_key = ""
    if wl.api_key_path and wl.api_key_path.is_file():
        api_key = wl.api_key_path.read_text(encoding="utf-8").strip()
    if wl.llama_min_vram_mib and not api_key:
        raise ValueError("The Qwen4 profile requires a readable, non-empty API key file.")
    api_key_b64 = base64.b64encode(api_key.encode("utf-8")).decode("ascii")

    tun_key_b64 = ""
    known_hosts_b64 = ""
    if tun.enabled:
        if not tun.tunnel_key_path or not tun.tunnel_key_path.is_file():
            raise FileNotFoundError(f"SSH tunnel key not found: {tun.tunnel_key_path}")
        if not tun.vps_host or not tun.vps_user:
            raise ValueError("tunnel.vps_host and tunnel.vps_user are required when tunnel.enabled=true")
        if not _SAFE_SSH_TOKEN.match(tun.vps_host) or not _SAFE_SSH_TOKEN.match(tun.vps_user):
            raise ValueError("Invalid characters in tunnel.vps_host or tunnel.vps_user")
        tun_key_b64 = base64.b64encode(tun.tunnel_key_path.read_bytes()).decode("ascii")
        if tun.known_hosts_path:
            known_hosts_b64 = base64.b64encode(tun.known_hosts_path.read_bytes()).decode("ascii")
        if wl.llama_min_vram_mib and not known_hosts_b64:
            raise ValueError("The Qwen4 reverse tunnel requires an independently verified tunnel.known_hosts_path.")

    custom_b64 = ""
    custom_is_py = False
    if wl.kind == "custom_script":
        if not wl.custom_script_path or not wl.custom_script_path.is_file():
            raise FileNotFoundError(f"Custom workload script not found: {wl.custom_script_path}")
        custom_b64 = base64.b64encode(wl.custom_script_path.read_bytes()).decode("ascii")
        custom_is_py = wl.custom_script_path.suffix.lower() == ".py"

    sidecar_b64 = ""
    if wl.sidecar_script_path:
        if not wl.sidecar_script_path.is_file():
            raise FileNotFoundError(f"Sidecar script not found: {wl.sidecar_script_path}")
        sidecar_b64 = base64.b64encode(wl.sidecar_script_path.read_bytes()).decode("ascii")

    forwards = _build_tunnel_forwards(tun) if tun.enabled else []
    llama_tag = wl.llama_release_tag
    llama_tar = f"https://github.com/ggml-org/llama.cpp/releases/download/{llama_tag}/llama-{llama_tag}-bin-ubuntu-cuda-12.8-x64.tar.gz"
    llama_cudart = f"https://github.com/ggml-org/llama.cpp/releases/download/{llama_tag}/cudart-llama-{llama_tag}-bin-ubuntu-cuda-12.8-x64.tar.gz"

    spec = {
        "kind": wl.kind,
        "health_url": wl.health_url,
        "local_port": tun.local_port,
        "api_key_b64": api_key_b64,
        "extra_env": wl.extra_env,
        "custom_b64": custom_b64,
        "custom_is_py": custom_is_py,
        "llama_tar": llama_tar,
        "llama_cudart": llama_cudart,
        "llama_model_id": wl.llama_model_id,
        "llama_gguf_files": wl.llama_gguf_files,
        "llama_gguf_entry": wl.llama_gguf_entry,
        "llama_mmproj": wl.llama_mmproj,
        "llama_min_vram_mib": wl.llama_min_vram_mib,
        "sidecar_b64": sidecar_b64,
        "sidecar_port": wl.sidecar_port,
        "sidecar_min_vram_mib": wl.sidecar_min_vram_mib,
        "sidecar_pip_packages": wl.sidecar_pip_packages,
        "tunnel_enabled": tun.enabled,
        "tunnel_key_b64": tun_key_b64,
        "known_hosts_b64": known_hosts_b64,
        "vps_host": tun.vps_host,
        "vps_user": tun.vps_user,
        "forwards": forwards,
    }
    spec_json = json.dumps(spec)

    return f"""
import base64, collections, fcntl, glob, hashlib, json, os, shlex, shutil, subprocess, threading, time, urllib.request

SPEC = json.loads({spec_json!r})
bootstrap_lock = open("/tmp/cgh-bootstrap.lock", "a")
fcntl.flock(bootstrap_lock, fcntl.LOCK_EX)
T0 = time.time()
STAGE = {{"name": "init"}}
HB_STOP = threading.Event()

def write_secret(path, raw_bytes):
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "wb") as fh:
        fh.write(raw_bytes)

def _hb():
    while not HB_STOP.wait(10):
        print(f"[hb] {{STAGE['name']}} ({{int(time.time() - T0)}}s)", flush=True)

threading.Thread(target=_hb, daemon=True).start()

def run_cmd(stage, cmd, shell=False, ignore_fail=False):
    STAGE["name"] = stage
    print(f"[step] {{stage}}...", flush=True)
    p = subprocess.Popen(
        cmd, shell=shell, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
        text=True, errors="replace", bufsize=1,
    )
    tail = collections.deque(maxlen=40)
    last_emit = time.time()
    for ln in p.stdout:
        s = ln.rstrip()
        if s:
            tail.append(s)
            if time.time() - last_emit >= 12:
                print(f"  [{{stage}}] {{s[:160]}}", flush=True)
                last_emit = time.time()
    rc = p.wait()
    if rc != 0 and not ignore_fail:
        raise RuntimeError(f"Step '{{stage}}' failed (rc={{rc}}):\\n" + "\\n".join(tail))
    return rc

def wait_health(url, proc=None, timeout_sec=300):
    if not url:
        return
    STAGE["name"] = "waiting-health"
    deadline = time.time() + timeout_sec
    while time.time() < deadline:
        if proc is not None and proc.poll() is not None:
            tail = ""
            if os.path.exists("/tmp/cgh_worker.log"):
                tail = open("/tmp/cgh_worker.log", errors="replace").read()[-2000:]
            raise RuntimeError(f"Worker exited early (rc={{proc.returncode}}):\\n{{tail}}")
        try:
            with urllib.request.urlopen(url, timeout=2) as r:
                if r.status == 200:
                    print(f"HEALTH_OK={{url}}", flush=True)
                    return
        except Exception:
            pass
        time.sleep(2)
    tail = open("/tmp/cgh_worker.log", errors="replace").read()[-2000:] if os.path.exists("/tmp/cgh_worker.log") else ""
    raise RuntimeError(f"Worker health check timed out after {{timeout_sec}}s ({{url}}):\\n{{tail}}")

def serves_selected_model(key):
    url = f"http://127.0.0.1:{{SPEC['local_port']}}/v1/models"
    request = urllib.request.Request(url, headers={{"Authorization": "Bearer " + key}})
    try:
        with urllib.request.urlopen(request, timeout=5) as response:
            available = json.load(response).get("data", [])
        return any(model.get("id") == SPEC["llama_model_id"] for model in available)
    except (OSError, ValueError):
        return False

try:
    API_KEY = base64.b64decode(SPEC["api_key_b64"]).decode("utf-8").strip() if SPEC["api_key_b64"] else ""
    if API_KEY:
        write_secret("/tmp/cgh_api_key", API_KEY.encode("utf-8"))

    gpu = subprocess.check_output(
        ["nvidia-smi", "--query-gpu=name,memory.total,driver_version", "--format=csv,noheader"],
        text=True,
    ).strip()
    vram_mib = int(subprocess.check_output(
        ["nvidia-smi", "--query-gpu=memory.total", "--format=csv,noheader,nounits"],
        text=True,
    ).strip().splitlines()[0])
    ram = subprocess.check_output(["free", "-h"], text=True).splitlines()[1]
    disk = shutil.disk_usage("/content")
    print(f"HW_GPU={{gpu}}", flush=True)
    print(f"HW_VRAM_MIB={{vram_mib}}", flush=True)
    print(f"HW_RAM={{ram}}", flush=True)
    print(f"HW_DISK_FREE_GB={{disk.free/1e9:.1f}}", flush=True)

    if vram_mib < SPEC["llama_min_vram_mib"]:
        raise RuntimeError(f"GPU has {{vram_mib}} MiB; profile requires {{SPEC['llama_min_vram_mib']}} MiB")

    if os.path.isfile("/tmp/cgh_bootstrap_ready") and SPEC.get("health_url"):
        try:
            with urllib.request.urlopen(SPEC["health_url"], timeout=2) as existing:
                worker_ready = existing.status == 200
        except OSError:
            worker_ready = False
        tunnel_ready = not SPEC["tunnel_enabled"] or subprocess.run(
            ["pgrep", "-f", "/tmp/cgh_tun_loop.sh"], stdout=subprocess.DEVNULL,
        ).returncode == 0
        if worker_ready and tunnel_ready and (not SPEC["llama_min_vram_mib"] or serves_selected_model(API_KEY)):
            print("BOOTSTRAP_OK", flush=True)
            raise SystemExit(0)
    subprocess.run("pkill -f 'llama-server|cgh_tun_loop|cgh_custom_worker|cgh_sidecar' || true", shell=True)
    time.sleep(1)

    need_apt = []
    if SPEC["tunnel_enabled"]:
        need_apt.append("openssh-client")
    if SPEC["kind"] == "llama_cpp":
        need_apt.extend(["aria2", "libcurl4", "libgomp1"])
    if need_apt:
        run_cmd("apt-deps", f"apt-get -qq update && apt-get -qq install -y {{' '.join(sorted(set(need_apt)))}}", shell=True, ignore_fail=True)

    env = os.environ.copy()
    env.update(SPEC.get("extra_env") or {{}})
    if API_KEY:
        env["CGH_API_KEY"] = API_KEY

    kind = SPEC["kind"]
    worker_proc = None

    if kind == "noop":
        print("WORKLOAD_KIND=noop", flush=True)

    elif kind == "custom_script":
        script_path = "/tmp/cgh_custom_worker.py" if SPEC["custom_is_py"] else "/tmp/cgh_custom_worker.sh"
        open(script_path, "wb").write(base64.b64decode(SPEC["custom_b64"]))
        os.chmod(script_path, 0o755)
        cmd = ["python3", script_path] if SPEC["custom_is_py"] else ["bash", script_path]
        STAGE["name"] = "starting-custom-script"
        log_f = open("/tmp/cgh_worker.log", "w")
        worker_proc = subprocess.Popen(cmd, env=env, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
        print(f"WORKLOAD_KIND=custom_script pid={{worker_proc.pid}}", flush=True)
        wait_health(SPEC.get("health_url"), proc=worker_proc, timeout_sec=300)

    elif kind == "llama_cpp":
        os.makedirs("/tmp/llamabin", exist_ok=True)
        if not os.path.exists("/tmp/llamabin/.ready"):
            for idx, u in enumerate((SPEC["llama_tar"], SPEC["llama_cudart"])):
                tf = f"/tmp/llama_{{idx}}.tar.gz"
                run_cmd(f"download-llama-{{idx}}", ["curl", "-fSL", "--retry", "3", u, "-o", tf])
                run_cmd(f"extract-llama-{{idx}}", ["tar", "-xzf", tf, "-C", "/tmp/llamabin"])
                os.remove(tf)
            open("/tmp/llamabin/.ready", "w").write("ok")

        srv_hits = glob.glob("/tmp/llamabin/**/llama-server", recursive=True)
        if not srv_hits:
            raise RuntimeError("llama-server binary not found after unpack")
        llama_bin = srv_hits[0]
        llama_dir = os.path.dirname(llama_bin)
        so_dirs = sorted({{os.path.dirname(p) for p in glob.glob("/tmp/llamabin/**/*.so*", recursive=True)}})
        env["LD_LIBRARY_PATH"] = ":".join([d for d in [llama_dir] + so_dirs + [env.get("LD_LIBRARY_PATH", "")] if d])

        STAGE["name"] = "preflight-cuda"
        dev_chk = subprocess.run([llama_bin, "--list-devices"], env=env, capture_output=True, text=True, timeout=30)
        dev_out = (dev_chk.stdout + "\\n" + dev_chk.stderr).strip()
        if dev_chk.returncode != 0 or "CUDA" not in dev_out:
            run_cmd("install-cuda-compat", "apt-get -qq install -y cuda-compat-12-8", shell=True, ignore_fail=True)
            compat_dirs = [d for d in ("/usr/local/cuda-12.8/compat", "/usr/local/cuda/compat") if os.path.isdir(d)]
            if compat_dirs:
                env["LD_LIBRARY_PATH"] = ":".join(compat_dirs) + ":" + env["LD_LIBRARY_PATH"]
            dev_chk = subprocess.run([llama_bin, "--list-devices"], env=env, capture_output=True, text=True, timeout=30)
            dev_out = (dev_chk.stdout + "\\n" + dev_chk.stderr).strip()
            if dev_chk.returncode != 0 or "CUDA" not in dev_out:
                raise RuntimeError(f"llama-server CUDA preflight failed: {{dev_out[-500:]}}")
        print(f"PREFLIGHT_CUDA_OK={{dev_out.splitlines()[-1][:120]}}", flush=True)

        os.makedirs("/content/models", exist_ok=True)
        for item in SPEC["llama_gguf_files"]:
            url = item["url"]
            fname = item["filename"]
            dest = f"/content/models/{{fname}}"
            expected_size = item.get("size")
            if not os.path.exists(dest) or os.path.getsize(dest) < (expected_size or 50 * 1024 * 1024) or os.path.exists(dest + ".aria2"):
                cmd = [
                    "aria2c", "-x16", "-s16", "-k16M", "--file-allocation=none",
                    "--continue=true", "--max-tries=5", "--retry-wait=3", "--summary-interval=10",
                    "-d", "/content/models", "-o", fname,
                ]
                if item.get("sha256"):
                    cmd.append("--checksum=sha-256=" + item["sha256"])
                run_cmd(f"download-{{fname[:28]}}", cmd + [url])
            if expected_size and os.path.getsize(dest) != expected_size:
                raise RuntimeError(f"Wrong artifact size for {{fname}}")
            if item.get("sha256"):
                STAGE["name"] = "verify-artifact"
                with open(dest, "rb") as artifact:
                    digest = hashlib.sha256()
                    for block in iter(lambda: artifact.read(8 * 1024 * 1024), b""):
                        digest.update(block)
                if digest.hexdigest() != item["sha256"]:
                    raise RuntimeError(f"Artifact checksum mismatch for {{fname}}")

        ctx_sz = "131072" if vram_mib >= 70000 else ("65536" if vram_mib >= 35000 else "32768")
        par_sz = "4" if vram_mib >= 70000 else "2"
        cmd = [
            llama_bin,
            "-m", f"/content/models/{{SPEC['llama_gguf_entry']}}",
            "--host", "127.0.0.1", "--port", str(SPEC["local_port"]),
            "--alias", SPEC["llama_model_id"],
            "--jinja", "--flash-attn", "on", "-ngl", "99",
            "--ctx-size", ctx_sz, "-ctk", "q8_0", "-ctv", "q8_0",
            "--parallel", par_sz, "--metrics",
        ]
        if SPEC.get("llama_mmproj"):
            cmd.extend(["--mmproj", f"/content/models/{{SPEC['llama_mmproj']}}"])
        if API_KEY:
            cmd.extend(["--api-key", API_KEY])
        STAGE["name"] = "loading-llama-server"
        log_f = open("/tmp/cgh_worker.log", "w")
        worker_proc = subprocess.Popen(cmd, env=env, stdout=log_f, stderr=subprocess.STDOUT, start_new_session=True)
        print(f"WORKLOAD_KIND=llama_cpp ctx={{ctx_sz}} par={{par_sz}}", flush=True)
        wait_health(SPEC.get("health_url") or f"http://127.0.0.1:{{SPEC['local_port']}}/health", proc=worker_proc, timeout_sec=300)
        if SPEC["llama_min_vram_mib"] and not serves_selected_model(API_KEY):
            raise RuntimeError("The authenticated API does not list the selected Qwen4 model")

    else:
        raise ValueError(f"Unsupported workload.kind: {{kind}}")

    if SPEC["tunnel_enabled"]:
        STAGE["name"] = "starting-tunnel"
        write_secret("/tmp/cgh_tun_key", base64.b64decode(SPEC["tunnel_key_b64"]))
        host_options = "-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null"
        if SPEC["known_hosts_b64"]:
            write_secret("/tmp/cgh_known_hosts", base64.b64decode(SPEC["known_hosts_b64"]))
            host_options = "-o StrictHostKeyChecking=yes -o UserKnownHostsFile=/tmp/cgh_known_hosts"
        fwd_flags = " ".join(f"-R 127.0.0.1:{{int(rp)}}:127.0.0.1:{{int(lp)}}" for rp, lp in SPEC["forwards"])
        ssh_target = shlex.quote(f"{{SPEC['vps_user']}}@{{SPEC['vps_host']}}")
        tun_script = (
            "#!/usr/bin/env bash\\n"
            "while true; do\\n"
            f"  ssh -N -o BatchMode=yes {{host_options}} "
            "-o ServerAliveInterval=20 -o ServerAliveCountMax=3 -o ExitOnForwardFailure=yes "
            f"-i /tmp/cgh_tun_key {{fwd_flags}} {{ssh_target}}\\n"
            "  sleep 3\\n"
            "done\\n"
        )
        open("/tmp/cgh_tun_loop.sh", "w").write(tun_script)
        os.chmod("/tmp/cgh_tun_loop.sh", 0o700)
        subprocess.Popen(["/tmp/cgh_tun_loop.sh"], stdout=open("/tmp/cgh_tun.log", "w"), stderr=subprocess.STDOUT, start_new_session=True)
        time.sleep(4)
        print(f"TUNNEL_STARTED={{SPEC['forwards']}}", flush=True)

    if SPEC.get("sidecar_b64") and vram_mib >= SPEC.get("sidecar_min_vram_mib", 70000):
        STAGE["name"] = "starting-sidecar"
        open("/tmp/cgh_sidecar.py", "wb").write(base64.b64decode(SPEC["sidecar_b64"]))
        os.chmod("/tmp/cgh_sidecar.py", 0o755)
        pkgs = " ".join(shlex.quote(p) for p in (SPEC.get("sidecar_pip_packages") or []))
        install_line = f"python3 -m pip install -q {{pkgs}}\\n" if pkgs else ""
        sidecar_boot = (
            "#!/usr/bin/env bash\\nset -e\\n"
            f"{{install_line}}"
            "pkill -f '/tmp/cgh_sidecar.py' || true\\n"
            f"CGH_SIDECAR_PORT={{int(SPEC['sidecar_port'])}} CGH_API_KEY_FILE=/tmp/cgh_api_key "
            "CGH_ENABLE_TTS=0 CGH_ENABLE_VOICE_CLONE=0 PYTORCH_CUDA_ALLOC_CONF=expandable_segments:True "
            "nohup python3 /tmp/cgh_sidecar.py >/tmp/cgh_sidecar.log 2>&1 &\\n"
        )
        open("/tmp/cgh_sidecar_boot.sh", "w").write(sidecar_boot)
        os.chmod("/tmp/cgh_sidecar_boot.sh", 0o700)
        subprocess.Popen(["/tmp/cgh_sidecar_boot.sh"], stdout=open("/tmp/cgh_sidecar_boot.log", "w"), stderr=subprocess.STDOUT, start_new_session=True)
        print(f"SIDECAR_BOOTSTRAPPED=127.0.0.1:{{int(SPEC['sidecar_port'])}}", flush=True)

    open("/tmp/cgh_bootstrap_ready", "w").close()
    print("BOOTSTRAP_OK", flush=True)
finally:
    HB_STOP.set()
    bootstrap_lock.close()
"""


def build_probe_script(cfg: HunterConfig) -> str:
    """Return a short Python snippet executed inside Colab to check worker & tunnel liveness."""
    kind = cfg.workload.kind
    health_url = cfg.workload.health_url if kind != "noop" else ""
    check_tun = cfg.tunnel.enabled
    return (
        "import subprocess, urllib.request\n"
        "from pathlib import Path\n"
        f"kind = {kind!r}\n"
        f"hurl = {health_url!r}\n"
        f"need_tun = {check_tun!r}\n"
        "alive = True if kind == 'noop' else (subprocess.run('pgrep -f \"llama-server|cgh_custom_worker\"', shell=True).returncode == 0)\n"
        "tun = True if not need_tun else (subprocess.run('pgrep -f \"cgh_tun_loop\"', shell=True).returncode == 0)\n"
        "ok = True if not hurl else False\n"
        "if hurl:\n"
        "    try:\n"
        "        with urllib.request.urlopen(hurl, timeout=2) as r:\n"
        "            ok = (r.status == 200)\n"
        "    except Exception:\n"
        "        ok = False\n"
        "reqs = 0\n"
        "try:\n"
        "    reqs = sum(1 for ln in open('/tmp/cgh_worker.log') if 'POST /v1/' in ln or '/v1/chat/completions' in ln or 'req#' in ln)\n"
        "except Exception:\n"
        "    pass\n"
        "inflight = 'unknown'\n"
        "if kind == 'llama_cpp' and ok:\n"
        "    try:\n"
        "        key_file = Path('/tmp/cgh_api_key')\n"
        "        key = key_file.read_text().strip() if key_file.is_file() else ''\n"
        "        headers = {'Authorization': 'Bearer ' + key} if key else {}\n"
        "        url = urllib.request.urljoin(hurl, '/metrics')\n"
        "        request = urllib.request.Request(url, headers=headers)\n"
        "        with urllib.request.urlopen(request, timeout=2) as r:\n"
        "            wanted = {'llamacpp:requests_processing', 'llamacpp:requests_deferred'}\n"
        "            metrics = {parts[0]: int(parts[1]) for line in r.read(524288).decode().splitlines()\n"
        "                       if (parts := line.split()) and parts[0] in wanted}\n"
        "        if wanted == metrics.keys() and min(metrics.values()) >= 0:\n"
        "            inflight = sum(metrics.values())\n"
        "    except (OSError, ValueError, IndexError):\n"
        "        pass\n"
        "print(f'PROBE alive={alive} tun={tun} ok={ok} reqs={reqs} inflight={inflight}')\n"
    )


def check_vps_port(tunnel: TunnelConfig) -> dict:
    if not tunnel.enabled or not tunnel.vps_ssh_alias:
        return {"skipped": True, "open": False}
    port = tunnel.remote_port
    try:
        out = subprocess.check_output(
            [
                "ssh",
                "-o",
                "BatchMode=yes",
                "-o",
                "ConnectTimeout=6",
                tunnel.vps_ssh_alias,
                f"ss -tln | grep -E ':{port}\\b' || true",
            ],
            text=True,
            timeout=12,
        )
        return {"skipped": False, "open": f":{port}" in out, "port": port}
    except Exception as exc:
        return {"skipped": False, "open": False, "error": str(exc)}


def verify_public_route(tunnel: TunnelConfig, api_key_path: Path | None = None, *, attempts: int = 4, timeout: int = 12) -> tuple[bool, str]:
    if not tunnel.enabled or not tunnel.public_probe_url:
        return True, "probe_disabled"
    headers = {}
    if api_key_path and api_key_path.is_file():
        headers["Authorization"] = f"Bearer {api_key_path.read_text(encoding='utf-8').strip()}"
    url = tunnel.public_probe_url
    probe_url = url + ("&" if "?" in url else "?") + "probe=1"
    last_err = ""
    for attempt in range(attempts):
        req = urllib.request.Request(probe_url, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                hdr = r.headers.get(tunnel.public_probe_header) if tunnel.public_probe_header else "200"
                if r.status == 200 and (not tunnel.public_probe_expect or hdr == tunnel.public_probe_expect):
                    return True, str(hdr)
                last_err = f"status={r.status}, header={hdr}"
        except Exception as exc:
            last_err = str(exc)
        if attempt + 1 < attempts:
            time.sleep(2)
    return False, last_err
