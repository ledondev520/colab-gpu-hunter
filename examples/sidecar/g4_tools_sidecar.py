#!/usr/bin/env python3
"""Optional G4 co-hosted sidecar: Z-Image-Turbo image generation, Doc RAG, and ASR.

Designed to share a 96 GiB Colab G4 alongside Qwen4-35B-A3B without affecting
primary LLM traffic. Listens on loopback (127.0.0.1:18081 by default) and
authenticates every request against the shared OpenAI bearer key.

Models (all Apache 2.0 / open weights, overridable via environment variables):
  - Image Gen / Img2Img: Tongyi-MAI/Z-Image-Turbo (uncensored fast diffusion, 9 steps)
  - Doc Retrieval (RAG): Qwen/Qwen3-Embedding-0.6B + Qwen/Qwen3-Reranker-0.6B
  - Speech Recognition : Qwen/Qwen3-ASR-1.7B-hf (TTS / voice clone disabled)
"""

from __future__ import annotations

import asyncio
import base64
import gc
import hmac
import io
import os
import tempfile
import threading
import time
from typing import Optional

os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")

from fastapi import FastAPI, File, Form, Header, HTTPException, UploadFile
from fastapi.responses import JSONResponse
import torch
import uvicorn

HOST = os.environ.get("CGH_SIDECAR_HOST", "127.0.0.1")
PORT = int(os.environ.get("CGH_SIDECAR_PORT", "18081"))
API_KEY_FILE = os.environ.get("CGH_API_KEY_FILE", "/tmp/cgh_api_key")

IMAGE_MODEL_ID = os.environ.get("CGH_IMAGE_MODEL", "Tongyi-MAI/Z-Image-Turbo")
EMBED_MODEL_ID = os.environ.get("CGH_EMBED_MODEL", "Qwen/Qwen3-Embedding-0.6B")
RERANK_MODEL_ID = os.environ.get("CGH_RERANK_MODEL", "Qwen/Qwen3-Reranker-0.6B")
ASR_MODEL_ID = os.environ.get("CGH_ASR_MODEL", "Qwen/Qwen3-ASR-1.7B-hf")

ENABLE_IMAGE = os.environ.get("CGH_ENABLE_IMAGE", "1") == "1"
ENABLE_RAG = os.environ.get("CGH_ENABLE_RAG", "1") == "1"
ENABLE_ASR = os.environ.get("CGH_ENABLE_ASR", "1") == "1"

ASPECT_SIZES = {
    "1:1": (1024, 1024),
    "16:9": (1280, 720),
    "9:16": (720, 1280),
    "4:3": (1152, 864),
    "3:4": (864, 1152),
    "3:2": (1200, 800),
    "2:3": (800, 1200),
}
SIZE_TO_ASPECT = {f"{w}x{h}": k for k, (w, h) in ASPECT_SIZES.items()}

app = FastAPI(title="colab-gpu-hunter G4 Sidecar", docs_url=None, redoc_url=None)

_state: dict = {
    "img_pipe": None,
    "img2img_pipe": None,
    "embed_tok": None,
    "embed_model": None,
    "rerank_tok": None,
    "rerank_model": None,
    "asr_pipe": None,
    "ready_image": False,
    "ready_rag": False,
    "ready_asr": False,
    "errors": {},
    "image_mode": "",
}
_img_lock = threading.Lock()
_rag_lock = threading.Lock()
_asr_lock = threading.Lock()


def _expected_key() -> str:
    env_key = os.environ.get("CGH_API_KEY", "").strip()
    if env_key:
        return env_key
    try:
        if os.path.isfile(API_KEY_FILE):
            return open(API_KEY_FILE, "r", encoding="utf-8").read().strip()
    except OSError:
        pass
    return ""


def _require_auth(authorization: Optional[str]) -> None:
    expected = _expected_key()
    if not expected:
        raise HTTPException(status_code=503, detail="Sidecar API key not configured")
    token = (authorization or "").removeprefix("Bearer ").strip()
    if not token or not hmac.compare_digest(token, expected):
        raise HTTPException(status_code=401, detail="Unauthorized")


def _vram_stats() -> dict:
    if not torch.cuda.is_available():
        return {}
    free_b, total_b = torch.cuda.mem_get_info()
    return {
        "vram_free_gb": round(free_b / (1024**3), 2),
        "vram_total_gb": round(total_b / (1024**3), 2),
    }


def _load_models_bg() -> None:
    if ENABLE_RAG:
        try:
            from transformers import AutoModel, AutoModelForCausalLM, AutoTokenizer

            etok = AutoTokenizer.from_pretrained(EMBED_MODEL_ID, padding_side="left")
            emdl = AutoModel.from_pretrained(
                EMBED_MODEL_ID, torch_dtype=torch.bfloat16, device_map="cuda:0", attn_implementation="sdpa"
            ).eval()
            rtok = AutoTokenizer.from_pretrained(RERANK_MODEL_ID, padding_side="left")
            rmdl = AutoModelForCausalLM.from_pretrained(
                RERANK_MODEL_ID, torch_dtype=torch.bfloat16, device_map="cuda:0", attn_implementation="sdpa"
            ).eval()
            _state.update(embed_tok=etok, embed_model=emdl, rerank_tok=rtok, rerank_model=rmdl, ready_rag=True)
            print(f"[sidecar] Doc RAG ready ({EMBED_MODEL_ID} + {RERANK_MODEL_ID})", flush=True)
        except Exception as exc:
            _state["errors"]["rag"] = f"{type(exc).__name__}: {exc}"
            print(f"[sidecar] Doc RAG load failed: {exc}", flush=True)

    if ENABLE_IMAGE:
        try:
            from diffusers import ZImageImg2ImgPipeline, ZImagePipeline

            free_gb = _vram_stats().get("vram_free_gb", 0.0)
            pipe = ZImagePipeline.from_pretrained(IMAGE_MODEL_ID, torch_dtype=torch.bfloat16)
            if free_gb >= 24.0:
                pipe.to("cuda:0")
                _state["image_mode"] = "gpu_resident"
            else:
                pipe.enable_model_cpu_offload()
                pipe.vae.enable_slicing()
                _state["image_mode"] = "cpu_offload"
            _state["img_pipe"] = pipe
            try:
                i2i = ZImageImg2ImgPipeline.from_pipe(pipe, torch_dtype=torch.bfloat16)
                if _state["image_mode"] == "cpu_offload":
                    i2i.enable_model_cpu_offload()
                _state["img2img_pipe"] = i2i
            except Exception as exc_i2i:
                print(f"[sidecar] Img2Img warning: {exc_i2i}", flush=True)
            _state["ready_image"] = True
            print(f"[sidecar] Image gen ready ({IMAGE_MODEL_ID}, mode={_state['image_mode']})", flush=True)
        except Exception as exc:
            _state["errors"]["image"] = f"{type(exc).__name__}: {exc}"
            print(f"[sidecar] Image gen load failed: {exc}", flush=True)

    if ENABLE_ASR:
        try:
            from transformers import pipeline

            asr = pipeline(
                "automatic-speech-recognition",
                model=ASR_MODEL_ID,
                torch_dtype=torch.bfloat16,
                device=0 if torch.cuda.is_available() else -1,
            )
            _state["asr_pipe"] = asr
            _state["ready_asr"] = True
            print(f"[sidecar] ASR ready ({ASR_MODEL_ID})", flush=True)
        except Exception as exc:
            _state["errors"]["asr"] = f"{type(exc).__name__}: {exc}"
            print(f"[sidecar] ASR load failed: {exc}", flush=True)


@app.on_event("startup")
def _on_startup() -> None:
    threading.Thread(target=_load_models_bg, daemon=True).start()


@app.get("/health")
def health() -> dict:
    return {
        "ok": True,
        "image_gen": _state["ready_image"],
        "image_model": IMAGE_MODEL_ID if ENABLE_IMAGE else "",
        "image_mode": _state["image_mode"],
        "doc_rag": _state["ready_rag"],
        "embed_model": EMBED_MODEL_ID if ENABLE_RAG else "",
        "rerank_model": RERANK_MODEL_ID if ENABLE_RAG else "",
        "asr": _state["ready_asr"],
        "asr_model": ASR_MODEL_ID if ENABLE_ASR else "",
        "tts": False,
        "voice_clone": False,
        "errors": _state["errors"],
        **_vram_stats(),
    }


def _generate_image_sync(
    prompt: str,
    aspect: str = "1:1",
    steps: int = 9,
    seed: Optional[int] = None,
    image_b64: Optional[str] = None,
    strength: float = 0.65,
) -> dict:
    from PIL import Image

    t0 = time.perf_counter()
    w, h = ASPECT_SIZES.get(aspect, (1024, 1024))
    steps = max(4, min(14, int(steps or 9)))
    used_seed = int(seed) if seed is not None else int(time.time() * 1000) % (2**31 - 1)
    str_val = max(0.25, min(0.95, float(strength or 0.65)))
    init_img = None
    if image_b64 and _state["img2img_pipe"] is not None:
        raw_b64 = image_b64.split(",", 1)[1] if "," in image_b64 else image_b64
        init_img = Image.open(io.BytesIO(base64.b64decode(raw_b64))).convert("RGB")
        iw, ih = init_img.size
        scale = min(1024 / max(iw, ih), 1.0)
        nw = max(256, int(round(iw * scale / 16) * 16))
        nh = max(256, int(round(ih * scale / 16) * 16))
        init_img = init_img.resize((nw, nh), Image.LANCZOS)

    img = None
    mode = "i2i" if init_img is not None else "t2i"
    for attempt in range(2):
        try:
            with _img_lock, torch.inference_mode():
                gen = torch.Generator(device="cuda:0").manual_seed(used_seed)
                if init_img is not None:
                    out = _state["img2img_pipe"](
                        prompt=prompt, image=init_img, strength=str_val,
                        num_inference_steps=steps, guidance_scale=0.0, generator=gen,
                    )
                else:
                    out = _state["img_pipe"](
                        prompt=prompt, height=h, width=w,
                        num_inference_steps=steps, guidance_scale=0.0, generator=gen,
                    )
                img = out.images[0]
                w, h = img.size
                del out
                break
        except torch.cuda.OutOfMemoryError:
            gc.collect()
            torch.cuda.empty_cache()
            if attempt == 0:
                _state["img_pipe"].vae.enable_tiling()
                continue
            raise

    buf = io.BytesIO()
    img.save(buf, format="PNG")
    b64_out = base64.b64encode(buf.getvalue()).decode("ascii")
    return {
        "b64_json": b64_out,
        "image_url": f"data:image/png;base64,{b64_out}",
        "width": w,
        "height": h,
        "seed": used_seed,
        "mode": mode,
        "model": IMAGE_MODEL_ID,
        "ms": round((time.perf_counter() - t0) * 1000),
    }


@app.post("/v1/images/generations")
async def openai_images_generations(body: dict, authorization: Optional[str] = Header(default=None)):
    _require_auth(authorization)
    if not _state["ready_image"]:
        raise HTTPException(status_code=503, detail="Image model warming up")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    size = str(body.get("size") or "1024x1024")
    aspect = str(body.get("aspect") or SIZE_TO_ASPECT.get(size, "1:1"))
    res = await asyncio.to_thread(
        _generate_image_sync, prompt, aspect, int(body.get("steps") or 9),
        body.get("seed"), body.get("image_b64"), float(body.get("strength") or 0.65),
    )
    return JSONResponse({
        "created": int(time.time()),
        "model": res["model"],
        "data": [{"b64_json": res["b64_json"], "revised_prompt": prompt}],
    })


@app.post("/v1/tools/image/generate")
async def tool_image_generate(body: dict, authorization: Optional[str] = Header(default=None)):
    _require_auth(authorization)
    if not _state["ready_image"]:
        raise HTTPException(status_code=503, detail="Image model warming up")
    prompt = str(body.get("prompt") or "").strip()
    if not prompt:
        raise HTTPException(status_code=400, detail="prompt is required")
    res = await asyncio.to_thread(
        _generate_image_sync, prompt, str(body.get("aspect") or "1:1"),
        int(body.get("steps") or 9), body.get("seed"),
        body.get("image_b64"), float(body.get("strength") or 0.65),
    )
    return JSONResponse(res)


def _embed_sync(texts: list[str]) -> list[list[float]]:
    import torch.nn.functional as F

    with _rag_lock, torch.inference_mode():
        tok, mdl = _state["embed_tok"], _state["embed_model"]
        batch = tok(texts, padding=True, truncation=True, max_length=2048, return_tensors="pt").to("cuda:0")
        out = mdl(**batch)
        last = out.last_hidden_state[:, -1]
        vecs = F.normalize(last, p=2, dim=1)
        return vecs.float().cpu().tolist()


@app.post("/v1/embeddings")
async def openai_embeddings(body: dict, authorization: Optional[str] = Header(default=None)):
    _require_auth(authorization)
    if not _state["ready_rag"]:
        raise HTTPException(status_code=503, detail="Embedding model warming up")
    raw = body.get("input")
    texts = [raw] if isinstance(raw, str) else list(raw or [])
    if not texts or any(not isinstance(t, str) for t in texts):
        raise HTTPException(status_code=400, detail="input must be a string or list of strings")
    vecs = await asyncio.to_thread(_embed_sync, texts)
    return JSONResponse({
        "object": "list",
        "model": EMBED_MODEL_ID,
        "data": [{"object": "embedding", "index": i, "embedding": v} for i, v in enumerate(vecs)],
    })


@app.post("/v1/audio/transcriptions")
async def openai_transcriptions(
    file: UploadFile = File(...),
    language: Optional[str] = Form(default=None),
    authorization: Optional[str] = Header(default=None),
):
    _require_auth(authorization)
    if not _state["ready_asr"]:
        raise HTTPException(status_code=503, detail="ASR model warming up")
    raw = await file.read()
    with tempfile.NamedTemporaryFile(suffix=".wav", delete=True) as tmp:
        tmp.write(raw)
        tmp.flush()

        def _run_asr() -> str:
            with _asr_lock:
                kwargs = {"generate_kwargs": {"language": language}} if language else {}
                out = _state["asr_pipe"](tmp.name, **kwargs)
                return str(out.get("text") or "").strip() if isinstance(out, dict) else str(out).strip()

        text = await asyncio.to_thread(_run_asr)
    return JSONResponse({"text": text, "model": ASR_MODEL_ID})


if __name__ == "__main__":
    uvicorn.run(app, host=HOST, port=PORT, log_level="warning")
