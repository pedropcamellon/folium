"""Minimal SAM ViT-B HTTP server for the load test. One process, model loaded once at startup.

POST /segment?x0=&y0=&x1=&y1=   body: raw PNG/JPEG bytes   -> JSON with PNG mask + timings.
Non-clinical learning spike: no diagnosis, no lesion localization. Bind to localhost only.
"""

import base64
import io
import logging
import os
import threading
import time
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from typing import Any

import numpy as np
import torch
from fastapi import FastAPI, HTTPException, Request
from fastapi.concurrency import run_in_threadpool
from PIL import Image, UnidentifiedImageError
from transformers import SamModel, SamProcessor

from sam_bench import TARGETS, cgroup_cpu_limit, hf_snapshot

logger = logging.getLogger("sam_server")

# Inferences allowed at once. 1 = requests queue; torch already uses every permitted core.
MAX_CONCURRENT = int(os.environ.get("SAM_MAX_CONCURRENT", "1"))
_slots = threading.Semaphore(MAX_CONCURRENT)
_state: dict[str, Any] = {}  # processor + model, set once at startup


@asynccontextmanager
async def lifespan(_: FastAPI) -> AsyncGenerator[None]:
    cpu_limit = cgroup_cpu_limit()
    if cpu_limit and "OMP_NUM_THREADS" not in os.environ:
        torch.set_num_threads(max(1, int(np.ceil(cpu_limit))))
    repo, revision = TARGETS["sam-vit-base"][1:]
    snapshot = hf_snapshot(repo, revision)
    start = time.perf_counter()
    _state["processor"] = SamProcessor.from_pretrained(snapshot)
    _state["model"] = SamModel.from_pretrained(snapshot).eval()
    logger.info(
        "loaded %s in %.1fs threads=%d max_concurrent=%d",
        repo,
        time.perf_counter() - start,
        torch.get_num_threads(),
        MAX_CONCURRENT,
    )
    yield


app = FastAPI(lifespan=lifespan)


@app.get("/health")
def health() -> dict[str, str]:
    return {"status": "ok"}


@app.post("/segment")
async def segment(
    request: Request, x0: float, y0: float, x1: float, y1: float
) -> dict[str, object]:
    body = await request.body()
    # Inference runs in the threadpool; the semaphore bounds how many run at once.
    return await run_in_threadpool(infer, body, [x0, y0, x1, y1])


def infer(body: bytes, box: list[float]) -> dict[str, object]:
    try:
        image = Image.open(io.BytesIO(body)).convert("RGB")
    except UnidentifiedImageError as exc:
        raise HTTPException(status_code=400, detail="body must be a PNG or JPEG image") from exc
    processor, model = _state["processor"], _state["model"]

    wait_start = time.perf_counter()
    with _slots:
        start = time.perf_counter()
        inputs = processor(images=image, input_boxes=[[box]], return_tensors="pt")
        with torch.inference_mode():
            embedding = model.get_image_embeddings(inputs["pixel_values"])
            encoded = time.perf_counter()
            out = model(
                image_embeddings=embedding,
                input_boxes=inputs["input_boxes"],
                multimask_output=False,
            )
        decoded = time.perf_counter()
    mask = processor.image_processor.post_process_masks(
        out.pred_masks, inputs["original_sizes"], inputs["reshaped_input_sizes"]
    )[0][0, 0].numpy()
    png = io.BytesIO()
    Image.fromarray(mask.astype(np.uint8) * 255).save(png, format="PNG")
    done = time.perf_counter()
    return {
        "mask_png_b64": base64.b64encode(png.getvalue()).decode(),
        "width": image.width,
        "height": image.height,
        "queue_ms": (start - wait_start) * 1000,
        "encoder_ms": (encoded - start) * 1000,
        "decoder_ms": (decoded - encoded) * 1000,
        "server_ms": (done - wait_start) * 1000,
    }
