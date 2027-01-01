# Report: operating SAM for lung-field segmentation on CPU (issue #100)

Non-clinical learning spike. Pretrained, zero-shot, inference only. No diagnosis and no
lesion or nodule localization. All numbers were measured in Docker on one host (see
Limitations) unless marked "reference".

## Operating requirements

SAM ViT-B (`facebook/sam-vit-base`), CPU-only torch 2.9.1, fp32, one box prompt per lung.

| Item | Value |
| --- | --- |
| GPU | Not needed. CPU works; latency is seconds per image, not milliseconds. |
| Minimum CPU | 1 vCPU runs (20 s per image). 2 vCPU is the practical minimum (8.8 s). 4 vCPU is the sweet spot (4.1 s). |
| RAM | ~400 MB resident after model load; 3.2 GB peak RSS during inference. Budget 4 GB per container. Smallest safe `--memory` is not yet measured (deferred). |
| Disk | Docker image 1.46 GB (315 MB compressed). Weights 375 MB (ViT-B), 39 MB (SlimSAM-77), 273 MB (PSPNet). |
| Cold start | Weights load in < 0.2 s from a warm local cache (0.04-0.19 s measured); Python + torch import adds ~236 MB RSS. First run downloads weights once into the cache volume. |
| Per-image latency | Image encoder dominates: 2.5 s (14 threads) to 20 s (1 thread). Each extra box prompt on a cached embedding costs 33-280 ms. |
| Scaling | Add replicas, sized at 2-4 vCPU and 4 GB each. Batching is unlikely to help on CPU because one request already keeps all allowed cores busy; this was not measured (load test deferred). Cache the 4.2 MB image embedding and reuse it for every prompt on the same image. |
| Threads | Set torch/OMP threads equal to the container CPU limit. torch ignores `docker --cpus`; 14 threads on 2 CPUs made the encoder 2x slower (17.5 s vs 8.8 s) and the run took > 8 min. `sam_bench.py` and `sam_server.py` now match threads to the cgroup quota. |
| Cost to keep warm | One idle replica holds ~0.4 GB RAM and no GPU. A 4 vCPU / 8 GB CPU VM class hosts one replica with headroom. |

Compared with a 7-8B LLM (reference values, see below), SAM ViT-B needs about a quarter of
the RAM of a 4-bit 8B model, has no context-dependent KV cache, and needs no GPU. Its cost
is a fixed few CPU-seconds per image instead of per-token latency.

## CPU limit sweep (SAM ViT-B)

`docker run --cpus N`, torch threads = N. 6 images, 3 encoder runs per image after warm-up,
20 decoder runs per prompt. Peak RSS was 3.19-3.21 GB in every row.

| CPU limit | Threads | Encoder median | Encoder p95 | Decoder median | Decoder p95 | CPU-seconds per image |
| --- | --- | --- | --- | --- | --- | --- |
| 1 | 1 | 20.0 s | 21.2 s | 279 ms | 309 ms | 20.0 |
| 2 | 2 | 8.8 s | 9.0 s | 181 ms | 194 ms | 17.6 |
| 4 | 4 | 4.1 s | 4.2 s | 80 ms | 89 ms | 16.4 |
| unlimited (14) | 14 | 2.5 s | 2.7 s | 33 ms | 49 ms | 34.8 |
| 2 (oversubscribed, 14 threads) | 14 | 17.5 s | 18.5 s | 294 ms | 382 ms | 35.0 |

Scaling is near-linear up to 4 cores and flattens after that. For throughput per core,
several 2-4 vCPU replicas beat one large container.

## Model footprint (default CPUs, 14 threads)

Each model ran in a fresh process. Peak RSS includes ~0.6 GB of decoded full-resolution
sample images and masks held by the benchmark, so it overstates a single-request server.

| Model | Params | Weights | Load | Peak RSS after load | Peak RSS total | Heavy step median / p95 | Light step median / p95 |
| --- | --- | --- | --- | --- | --- | --- | --- |
| SAM ViT-B | 93.7 M (encoder 89.7 M, prompt enc + decoder 4.1 M) | 375 MB | 0.19 s | 396 MB | 3.18 GB | encoder 2.49 / 2.68 s | decoder 33 / 49 ms |
| SlimSAM-77 | 9.7 M (encoder 5.7 M, prompt enc + decoder 4.1 M) | 39 MB | 0.06 s | 366 MB | 2.78 GB | encoder 1.48 / 1.57 s | decoder 34 / 57 ms |
| PSPNet (torchxrayvision) | 68.1 M | 273 MB | 0.35 s | 872 MB | 1.72 GB | forward 1.20 / 1.31 s | n/a |
| Qwen2.5-0.5B (fp32, transformers) | 494 M | 988 MB | 0.83 s | 3.22 GB | 3.22 GB | TTFT 509 / 875 ms (238-token prompt) | 207 / 222 ms per token (4.8 tok/s) |

Why SAM peaks near 3 GB: the ViT-B encoder works on a fixed 1024x1024 input (64x64 = 4096
tokens) and has global-attention blocks. One fp32 attention matrix is 12 heads x 4096 x 4096
x 4 B = ~0.8 GB. SlimSAM prunes channels but keeps the token count, so its peak drops only
~0.4 GB. Memory does not grow with input resolution or number of prompts.

The Qwen row is a measured small-LLM datapoint using plain transformers fp32 on CPU. It is
not a tuned LLM runtime (llama.cpp, vLLM) and understates achievable token rates.

## Side by side with a 7-8B LLM (reference)

Reference values are computed from published model configs, not measured here.

| | SAM ViT-B (measured) | 7-8B LLM fp16 (reference) | 7-8B LLM 4-bit (reference) |
| --- | --- | --- | --- |
| Weight memory | 375 MB | ~14-16 GB (2 B/param) | ~4.1-4.9 GB (Q4_K_M GGUF of Llama-3-8B is 4.9 GB) |
| Working memory | ~2.5-3 GB, fixed per image | KV cache grows with context | same KV growth |
| KV cache | none | Llama-3-8B / Mistral-7B (32 layers, 8 KV heads, head dim 128): 128 KB per token fp16; 1 GB at 8k, 4 GB at 32k context | same, unless KV is also quantized |
| GPU | not needed | effectively needed (16 GB+ VRAM) | optional; CPU is memory-bandwidth bound, roughly 5-15 tok/s on desktop CPUs |
| Latency shape | fixed 2.5-20 s per image by CPU count | per-token, scales with output length | per-token |
| Minimum practical host | 2-4 vCPU, 4 GB RAM | 1 GPU 16-24 GB | 8 vCPU, 8-16 GB RAM |

Folium's configured local LLM (shared local LLM inference work) is MediPhi-Clinical Q4_K_S
GGUF: 2.19 GB on disk, `n_ctx` 8192. Its base (Phi-3.5-mini, 3.8 B, 32 layers, 32 KV heads,
head dim 96) needs ~384 KB of fp16 KV cache per token, about 3 GB at the full 8192 context
(reference math). That LLM alone needs more RAM than SAM ViT-B.

## Quality (secondary)

Mean over 6 Montgomery images. "Left" and "right" follow the dataset mask names (image
orientation). SAM uses the reference-mask bounding box as its prompt, so SAM scores are an
upper bound for box-prompted use.

| Model | Dice left | Dice right | IoU left | IoU right |
| --- | --- | --- | --- | --- |
| SAM ViT-B | 0.947 | 0.955 | 0.900 | 0.914 |
| SlimSAM-77 | 0.945 | 0.954 | 0.897 | 0.912 |
| PSPNet (prompt-free) | 0.885 | 0.819 | 0.795 | 0.695 |

SlimSAM matches ViT-B quality at 10% of the parameters and ~60% of the encoder latency.
PSPNet needs no prompt but its lung masks extend behind the heart and below the
diaphragm outline used by the Montgomery annotators, so its lower score partly reflects a
different label definition.

## Overlays

Panels: input, reference outline with box prompts (yellow), then each model's mask
(cyan = mask-left, orange = mask-right). `results/` is git-ignored; regenerate with the
README commands.

- [results/overlays/summary.png](results/overlays/summary.png)
- [results/overlays/MCUCXR_0001_0.png](results/overlays/MCUCXR_0001_0.png)
- [results/overlays/MCUCXR_0002_0.png](results/overlays/MCUCXR_0002_0.png)
- [results/overlays/MCUCXR_0003_0.png](results/overlays/MCUCXR_0003_0.png)
- [results/overlays/MCUCXR_0004_0.png](results/overlays/MCUCXR_0004_0.png)

## Deferred follow-ups

- Memory limit: smallest `--memory` (4g, 2g, 1g, with `--memory-swap` equal) that runs
  SAM ViT-B without OOM. Not run; the command is in the README.
- Load test: `sam_server.py` (one worker, model loaded once, `POST /segment`) and
  `load_test.py` (concurrency 1, 2, 4, 8; throughput, p50/p95/max, errors, `docker stats`
  peak memory) exist and pass lint, but have not been run. Expected shape: with
  `SAM_MAX_CONCURRENT=1`, throughput stays near 1 / encoder latency and latency grows
  linearly with concurrency. This is unverified.

## Limitations

- One host: Docker Desktop Linux VM on an arm64 Mac, 14 vCPUs and 7.7 GB RAM visible to
  containers. x86 servers will differ in absolute latency.
- Peak RSS is a per-process high-water mark over the whole run (model plus six decoded
  full-resolution images plus masks), not a per-request figure.
- Six images from one public dataset. Quality numbers are indicative only.
- Box prompts come from reference masks; real use would need another source of boxes.
- fp32 only; no quantization, ONNX, or compiled runtimes were tried.
- Cold start excludes container start and Python import time, which were not timed separately.
