"""Hosting-footprint benchmark: zero-shot lung segmentation (SAM, PSPNet) vs a small local LLM.

Inference only. Pretrained checkpoints are used as-is. Not a clinical evaluation.

Usage:
    python sam_bench.py download        # fetch the Montgomery sample and verify SHA-256
    python sam_bench.py run [targets]   # download (if needed) + benchmark + overlays
    python sam_bench.py run --tag cpus2 sam-vit-base   # writes results/results_cpus2.json
    python sam_bench.py bench <target>  # one target, prints one JSON line (used by `run`)
    python sam_bench.py overlays        # rebuild results/overlays/*.png from results/masks/
"""

import argparse
import csv
import hashlib
import json
import logging
import math
import os
import platform
import resource
import statistics
import subprocess
import sys
import time
import urllib.request
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

import numpy as np
from PIL import Image, ImageDraw, ImageFilter

logger = logging.getLogger("sam_bench")

ROOT = Path(__file__).resolve().parent
DATA_DIR = ROOT / "data"
RESULTS_DIR = ROOT / "results"
MASKS_DIR = RESULTS_DIR / "masks"
OVERLAYS_DIR = RESULTS_DIR / "overlays"

DATASET_URL = (
    "https://data.lhncbc.nlm.nih.gov/public/Tuberculosis-Chest-X-ray-Datasets/"
    "Montgomery-County-CXR-Set/MontgomerySet"
)
# relative path -> SHA-256. Six de-identified public images with manual left/right lung masks.
SAMPLE_FILES: dict[str, str] = {
    "CXR_png/MCUCXR_0001_0.png": "754d3ef3986e8682624f2e1c2cd14aacd3a503869f965a38235b6b07465e12da",
    "CXR_png/MCUCXR_0002_0.png": "15d5fd2d870d166e1b95d51e0d62080057d7be66bebec49eb47cb1b92ea0c007",
    "CXR_png/MCUCXR_0003_0.png": "56fdf66348025487d6b18a9483b9cbc3ed9a12581abb207bb51f04faf37d2fc5",
    "CXR_png/MCUCXR_0004_0.png": "41b10c7b35613138f68fd8b7d3ad92589636304f0064f73dbc9d0c0e45e7644a",
    "CXR_png/MCUCXR_0005_0.png": "6ebc18fcd0528b8e9c36ca28d8c9a46dc303147d215542f91c79ea473752c630",
    "CXR_png/MCUCXR_0006_0.png": "5dccaecfc6c08341ec4ab4437085d65acf607e622c4b4f90df32a785d6891b4c",
    "ManualMask/leftMask/MCUCXR_0001_0.png": "40632f5b1f15bd2c711fcb09985d063e09422a7764e09a9fdc8d0169123a2e79",
    "ManualMask/leftMask/MCUCXR_0002_0.png": "045185e3f388b7a0f5006bf7c11764f5f29bf2466d23e12b07b1f312badc4e8a",
    "ManualMask/leftMask/MCUCXR_0003_0.png": "6a1a9ca42f9256fe7fd2c23775602c7c975580a5a1463cb0e95bf6f227ec534f",
    "ManualMask/leftMask/MCUCXR_0004_0.png": "c21bb33b2ce7aa9d26a36c7bf7d2c51572280f4923e6a53df7998b0050cf515a",
    "ManualMask/leftMask/MCUCXR_0005_0.png": "a51fb8df2f47ca15571ddd4972d6e11a69796bb67160590ea7064593076407a1",
    "ManualMask/leftMask/MCUCXR_0006_0.png": "2f7d731226cb0301ee6d1f569425ceb30fe345640585e1892417c09f9d5eb615",
    "ManualMask/rightMask/MCUCXR_0001_0.png": "aa075a4a0b6301904ae06b2575f71f4d624cb149aa0f7f1d48d14e34d2329ee2",
    "ManualMask/rightMask/MCUCXR_0002_0.png": "fbca965dd875a77f83b74235243f9d3c2a4f8900b886ea38288c1ee055b235b7",
    "ManualMask/rightMask/MCUCXR_0003_0.png": "51cd8b211710b1bf5cf69c4af698521c13db95901d9b7d80a0c21043fc361f58",
    "ManualMask/rightMask/MCUCXR_0004_0.png": "c3e57a5cc1e8064918f47d22685a3c20faea0373ffa2303ab6f7fc6b0085bbf7",
    "ManualMask/rightMask/MCUCXR_0005_0.png": "84abf1ce8b4360b8445b69996f4fdfbd4e17f7af4372bc98e82076af6876c289",
    "ManualMask/rightMask/MCUCXR_0006_0.png": "1b99f284526dd148b19862079183b3694a03343b2da2ab496c0ae1acdb089274",
}

# target -> (kind, Hugging Face repo, pinned commit SHA)
TARGETS: dict[str, tuple[str, str, str]] = {
    "sam-vit-base": ("sam", "facebook/sam-vit-base", "70c1a07f894ebb5b307fd9eaaee97b9dfc16068f"),
    "slimsam-77": ("sam", "Zigeng/SlimSAM-uniform-77", "79c09c1ce6b4ae51f00634ed171d9b8e888f6911"),
    "xrv-pspnet": ("pspnet", "torchxrayvision==1.4.0", "pspnet_chestxray_best_model_4.pth"),
    "qwen2.5-0.5b": (
        "llm",
        "Qwen/Qwen2.5-0.5B-Instruct",
        "7ae557604adf67be50417f59c2c2f167def9a775",
    ),
}

ENCODER_RUNS = 3  # per image
DECODER_RUNS = 20  # per box prompt
LLM_RUNS = 3
LLM_NEW_TOKENS = 64
OVERLAY_IMAGES = 4  # first N sample images get a saved label map and a PNG panel
OVERLAY_WIDTH = 384


@dataclass
class Result:
    target: str
    kind: str
    source: str
    revision: str
    platform: str = ""
    torch_threads: int = 0
    cpu_limit: float = 0.0  # cgroup CPU quota; 0 = unlimited
    mem_limit_mb: float = 0.0  # cgroup memory limit; 0 = unlimited
    dtype: str = ""
    params_total: int = 0
    params_heavy: int = 0  # SAM image encoder / whole network otherwise
    params_light: int = 0  # SAM prompt encoder + mask decoder
    weights_mb: float = 0.0
    load_s: float = 0.0
    rss_after_import_mb: float = 0.0
    peak_rss_load_mb: float = 0.0
    peak_rss_total_mb: float = 0.0
    heavy_ms_median: float = 0.0  # SAM image encoder / PSPNet forward / LLM time-to-first-token
    heavy_ms_p95: float = 0.0
    light_ms_median: float = 0.0  # SAM prompt+decoder per box / LLM per output token
    light_ms_p95: float = 0.0
    tokens_per_s: float = 0.0
    # left/right follow Montgomery mask names (image orientation, not patient anatomy)
    dice_left: float = 0.0
    dice_right: float = 0.0
    iou_left: float = 0.0
    iou_right: float = 0.0
    extra: dict[str, Any] = field(default_factory=dict)


def peak_rss_mb() -> float:
    peak = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss
    return peak / 1024 / 1024 if sys.platform == "darwin" else peak / 1024


def cgroup_cpu_limit() -> float:
    try:
        quota, period = Path("/sys/fs/cgroup/cpu.max").read_text().split()
    except (OSError, ValueError):
        return 0.0
    return 0.0 if quota == "max" else int(quota) / int(period)


def cgroup_mem_limit_mb() -> float:
    try:
        raw = Path("/sys/fs/cgroup/memory.max").read_text().strip()
    except OSError:
        return 0.0
    return 0.0 if raw == "max" else int(raw) / 1024 / 1024


def label_map(left: np.ndarray, right: np.ndarray) -> np.ndarray:
    """Downscaled uint8 map (0 background, 1 mask-left, 2 mask-right) kept for overlays."""
    labels = np.zeros(left.shape, dtype=np.uint8)
    labels[left] = 1
    labels[right] = 2
    h, w = labels.shape
    size = (OVERLAY_WIDTH, round(h * OVERLAY_WIDTH / w))
    return np.array(Image.fromarray(labels).resize(size, Image.Resampling.NEAREST))


def save_masks(target: str, maps: dict[str, np.ndarray]) -> None:
    folder = MASKS_DIR / target
    folder.mkdir(parents=True, exist_ok=True)
    for name, labels in maps.items():
        Image.fromarray(labels).save(folder / name)


def pct(values: list[float], q: float) -> float:
    return float(np.percentile(values, q))


def timed_ms(fn: Callable[[], Any]) -> float:
    start = time.perf_counter()
    fn()
    return (time.perf_counter() - start) * 1000


def sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def download() -> None:
    for rel, expected in SAMPLE_FILES.items():
        dest = DATA_DIR / rel
        if dest.exists() and sha256(dest) == expected:
            continue
        dest.parent.mkdir(parents=True, exist_ok=True)
        logger.info("downloading %s", rel)
        urllib.request.urlretrieve(f"{DATASET_URL}/{rel}", dest)
        if sha256(dest) != expected:
            dest.unlink()
            raise RuntimeError(f"checksum mismatch for {rel}")
    logger.info("sample ready: %d files verified in %s", len(SAMPLE_FILES), DATA_DIR)


def load_sample() -> list[tuple[str, Image.Image, np.ndarray, np.ndarray]]:
    sample = []
    for rel in sorted(k for k in SAMPLE_FILES if k.startswith("CXR_png/")):
        name = Path(rel).name
        image = Image.open(DATA_DIR / rel).convert("RGB")
        left = np.array(Image.open(DATA_DIR / "ManualMask/leftMask" / name)) > 0
        right = np.array(Image.open(DATA_DIR / "ManualMask/rightMask" / name)) > 0
        sample.append((name, image, left, right))
    return sample


def box_from_mask(mask: np.ndarray) -> list[float]:
    ys, xs = np.nonzero(mask)
    return [float(xs.min()), float(ys.min()), float(xs.max()), float(ys.max())]


def dice_iou(pred: np.ndarray, ref: np.ndarray) -> tuple[float, float]:
    inter = np.logical_and(pred, ref).sum()
    union = np.logical_or(pred, ref).sum()
    return float(2 * inter / (pred.sum() + ref.sum())), float(inter / union)


def set_quality(res: Result, scores: dict[str, list[tuple[float, float]]]) -> None:
    res.dice_left = statistics.mean(d for d, _ in scores["left"])
    res.iou_left = statistics.mean(i for _, i in scores["left"])
    res.dice_right = statistics.mean(d for d, _ in scores["right"])
    res.iou_right = statistics.mean(i for _, i in scores["right"])


def hf_snapshot(repo: str, revision: str) -> Path:
    from huggingface_hub import snapshot_download

    path = snapshot_download(
        repo, revision=revision, allow_patterns=["*.json", "*.safetensors", "*.txt"]
    )
    return Path(path)


def weights_mb(folder: Path) -> float:
    return sum(p.stat().st_size for p in folder.glob("*.safetensors")) / 1e6


def bench_sam(res: Result) -> None:
    import torch
    from transformers import SamModel, SamProcessor

    snapshot = hf_snapshot(res.source, res.revision)  # network fetch kept out of load timing
    res.weights_mb = weights_mb(snapshot)
    start = time.perf_counter()
    processor: Any = SamProcessor.from_pretrained(snapshot)
    model = SamModel.from_pretrained(snapshot).eval()
    res.load_s = time.perf_counter() - start
    res.peak_rss_load_mb = peak_rss_mb()

    def count(module: Any) -> int:
        return sum(p.numel() for p in module.parameters())

    res.params_total = count(model)
    res.params_heavy = count(model.vision_encoder)
    res.params_light = count(model.prompt_encoder) + count(model.mask_decoder)
    res.dtype = str(next(model.parameters()).dtype)

    encoder_ms: list[float] = []
    decoder_ms: list[float] = []
    scores: dict[str, list[tuple[float, float]]] = {"left": [], "right": []}
    maps: dict[str, np.ndarray] = {}
    sample = load_sample()
    with torch.inference_mode():
        for idx, (name, image, left, right) in enumerate(sample):
            boxes = [box_from_mask(left), box_from_mask(right)]
            inputs = processor(images=image, input_boxes=[boxes], return_tensors="pt")
            pixels = inputs["pixel_values"]
            if idx == 0:
                model.get_image_embeddings(pixels)  # warm-up
            embedding = model.get_image_embeddings(pixels)
            encoder_ms += [
                timed_ms(lambda px=pixels: model.get_image_embeddings(px))
                for _ in range(ENCODER_RUNS)
            ]
            # One image embedding is reused for every box prompt below.
            preds: dict[str, np.ndarray] = {}
            for k, side in enumerate(("left", "right")):
                box = inputs["input_boxes"][:, k : k + 1]

                def decode(emb: Any = embedding, box: Any = box) -> Any:
                    return model(image_embeddings=emb, input_boxes=box, multimask_output=False)

                out = decode()
                decoder_ms += [timed_ms(decode) for _ in range(DECODER_RUNS)]
                mask = processor.image_processor.post_process_masks(
                    out.pred_masks, inputs["original_sizes"], inputs["reshaped_input_sizes"]
                )[0][0, 0].numpy()
                preds[side] = mask
                scores[side].append(dice_iou(mask, left if side == "left" else right))
            if idx < OVERLAY_IMAGES:
                maps[name] = label_map(preds["left"], preds["right"])

    res.heavy_ms_median, res.heavy_ms_p95 = statistics.median(encoder_ms), pct(encoder_ms, 95)
    res.light_ms_median, res.light_ms_p95 = statistics.median(decoder_ms), pct(decoder_ms, 95)
    res.extra["embedding_shape"] = list(embedding.shape)
    res.extra["embedding_mb"] = embedding.numel() * embedding.element_size() / 1e6
    set_quality(res, scores)
    save_masks(res.target, maps)


def bench_pspnet(res: Result) -> None:
    import torch
    import torchxrayvision as xrv

    start = time.perf_counter()
    model = xrv.baseline_models.chestx_det.PSPNet().eval()
    res.load_s = time.perf_counter() - start
    res.peak_rss_load_mb = peak_rss_mb()
    res.weights_mb = Path(model.weights_filename_local).stat().st_size / 1e6
    res.params_total = res.params_heavy = sum(p.numel() for p in model.parameters())
    res.dtype = str(next(model.parameters()).dtype)
    # Montgomery leftMask is the lung on the image left (patient's right) and vice versa.
    left_idx, right_idx = model.targets.index("Right Lung"), model.targets.index("Left Lung")

    forward_ms: list[float] = []
    scores: dict[str, list[tuple[float, float]]] = {"left": [], "right": []}
    maps: dict[str, np.ndarray] = {}
    with torch.inference_mode():
        for idx, (name, image, left, right) in enumerate(load_sample()):
            gray = image.convert("L")
            w, h = gray.size
            side = max(w, h)
            square = Image.new("L", (side, side))
            square.paste(gray, (0, 0))
            small = np.array(square.resize((512, 512), Image.Resampling.BILINEAR))
            x = torch.from_numpy(xrv.datasets.normalize(small, 255)[None, None].astype(np.float32))
            if idx == 0:
                model(x)  # warm-up
            forward_ms += [timed_ms(lambda x=x: model(x)) for _ in range(ENCODER_RUNS)]
            probs = torch.sigmoid(model(x))[0].numpy()
            preds: dict[str, np.ndarray] = {}
            for side_name, ch, ref in (("left", left_idx, left), ("right", right_idx, right)):
                full = Image.fromarray((probs[ch] > 0.5).astype(np.uint8) * 255).resize(
                    (side, side), Image.Resampling.NEAREST
                )
                pred = np.array(full)[:h, :w] > 0
                preds[side_name] = pred
                scores[side_name].append(dice_iou(pred, ref))
            if idx < OVERLAY_IMAGES:
                maps[name] = label_map(preds["left"], preds["right"])

    res.heavy_ms_median, res.heavy_ms_p95 = statistics.median(forward_ms), pct(forward_ms, 95)
    set_quality(res, scores)
    save_masks(res.target, maps)


def bench_llm(res: Result) -> None:
    import torch
    from transformers import AutoModelForCausalLM, AutoTokenizer

    snapshot = hf_snapshot(res.source, res.revision)
    res.weights_mb = weights_mb(snapshot)
    start = time.perf_counter()
    tokenizer = AutoTokenizer.from_pretrained(snapshot)
    model = AutoModelForCausalLM.from_pretrained(snapshot, dtype=torch.float32).eval()
    res.load_s = time.perf_counter() - start
    res.peak_rss_load_mb = peak_rss_mb()
    res.params_total = res.params_heavy = sum(p.numel() for p in model.parameters())
    res.dtype = str(next(model.parameters()).dtype)

    text = "Summarize the following synthetic operations log in three bullet points. " * 16
    messages = [{"role": "user", "content": text}]
    prompt = tokenizer.apply_chat_template(
        messages, add_generation_prompt=True, return_tensors="pt"
    )
    gen = {"do_sample": False, "pad_token_id": tokenizer.eos_token_id}

    def generate(n: int) -> Any:
        return model.generate(prompt, max_new_tokens=n, min_new_tokens=n, **gen)

    ttft: list[float] = []
    per_token: list[float] = []
    with torch.inference_mode():
        generate(4)  # warm-up
        for _ in range(LLM_RUNS):
            first = timed_ms(lambda: generate(1))
            total = timed_ms(lambda: generate(LLM_NEW_TOKENS))
            ttft.append(first)
            per_token.append((total - first) / (LLM_NEW_TOKENS - 1))

    cfg = model.config
    head_dim = cfg.hidden_size // cfg.num_attention_heads
    kv_bytes_per_token = 2 * cfg.num_hidden_layers * cfg.num_key_value_heads * head_dim * 2  # fp16
    res.heavy_ms_median, res.heavy_ms_p95 = statistics.median(ttft), pct(ttft, 95)
    res.light_ms_median, res.light_ms_p95 = statistics.median(per_token), pct(per_token, 95)
    res.tokens_per_s = 1000 / res.light_ms_median
    res.extra["prompt_tokens"] = int(prompt.shape[-1])
    res.extra["kv_cache_kb_per_token_fp16"] = kv_bytes_per_token / 1024


def bench(target: str) -> Result:
    import torch

    kind, source, revision = TARGETS[target]
    res = Result(target=target, kind=kind, source=source, revision=revision)
    res.platform = f"{platform.system()} {platform.machine()} cpus={os.cpu_count()}"
    res.cpu_limit = cgroup_cpu_limit()
    res.mem_limit_mb = cgroup_mem_limit_mb()
    # torch sizes its pool from visible cores and ignores the cgroup quota (`docker --cpus`);
    # match the quota unless OMP_NUM_THREADS is set explicitly.
    if res.cpu_limit and "OMP_NUM_THREADS" not in os.environ:
        torch.set_num_threads(max(1, math.ceil(res.cpu_limit)))
    res.torch_threads = torch.get_num_threads()
    res.rss_after_import_mb = peak_rss_mb()
    {"sam": bench_sam, "pspnet": bench_pspnet, "llm": bench_llm}[kind](res)
    res.peak_rss_total_mb = peak_rss_mb()
    return res


def run(targets: list[str], tag: str) -> None:
    download()
    RESULTS_DIR.mkdir(exist_ok=True)
    rows: list[dict[str, Any]] = []
    for target in targets:
        # Fresh process per target: clean cold load and an isolated peak-RSS reading.
        logger.info("benchmarking %s", target)
        proc = subprocess.run(
            [sys.executable, __file__, "bench", target],
            check=True,
            stdout=subprocess.PIPE,
            text=True,
        )
        row = json.loads(proc.stdout.strip().splitlines()[-1])
        rows.append(row)
        logger.info("%s", json.dumps(row))
    stem = f"results_{tag}" if tag else "results"
    (RESULTS_DIR / f"{stem}.json").write_text(json.dumps(rows, indent=2))
    with (RESULTS_DIR / f"{stem}.csv").open("w", newline="") as fh:
        writer = csv.DictWriter(fh, fieldnames=list(rows[0]))
        writer.writeheader()
        writer.writerows(rows)
    logger.info("wrote %s", RESULTS_DIR / f"{stem}.json")
    if not tag:
        overlays()


COLORS = {1: (0, 200, 255), 2: (255, 160, 0)}  # mask-left cyan, mask-right orange


def outline(mask: np.ndarray) -> np.ndarray:
    img = Image.fromarray(mask.astype(np.uint8) * 255)
    return mask & ~(np.array(img.filter(ImageFilter.MinFilter(3))) > 0)


def tile(base: Image.Image, title: str) -> Image.Image:
    draw = ImageDraw.Draw(base)
    draw.rectangle((0, 0, base.width, 14), fill=(0, 0, 0))
    draw.text((4, 1), title, fill=(255, 255, 255))
    return base


def panel(name: str, models: dict[str, np.ndarray]) -> Image.Image:
    image = Image.open(DATA_DIR / "CXR_png" / name).convert("RGB")
    w, h = image.size
    scale = OVERLAY_WIDTH / w
    size = (OVERLAY_WIDTH, round(h * scale))
    gray = image.resize(size, Image.Resampling.BILINEAR)
    tiles = [tile(gray.copy(), "input")]

    pixels = np.array(gray)
    boxes = []
    for value, folder in ((1, "leftMask"), (2, "rightMask")):
        full = np.array(Image.open(DATA_DIR / "ManualMask" / folder / name)) > 0
        small = np.array(Image.fromarray(full).resize(size, Image.Resampling.NEAREST))
        pixels[outline(small)] = COLORS[value]
        boxes.append([v * scale for v in box_from_mask(full)])
    ref = Image.fromarray(pixels)
    draw = ImageDraw.Draw(ref)
    for box in boxes:
        draw.rectangle(box, outline=(255, 255, 0))
    tiles.append(tile(ref, "reference outline + box prompts"))

    for target, labels in models.items():
        base = np.array(gray).astype(np.float32)
        for value, color in COLORS.items():
            sel = labels == value
            base[sel] = 0.55 * base[sel] + 0.45 * np.array(color, dtype=np.float32)
        tiles.append(tile(Image.fromarray(base.astype(np.uint8)), target))

    out = Image.new("RGB", (sum(t.width for t in tiles) + 4 * (len(tiles) - 1), size[1]))
    x = 0
    for t in tiles:
        out.paste(t, (x, 0))
        x += t.width + 4
    return out


def overlays() -> None:
    """Per-image PNG panels plus a stacked summary.png; local files only, nothing uploaded."""
    loaded = {
        d.name: {p.name: np.array(Image.open(p)) for p in d.glob("*.png")}
        for d in sorted(MASKS_DIR.glob("*/"))
    }
    loaded = {target: masks for target, masks in loaded.items() if masks}
    if not loaded:
        logger.warning("no saved masks in %s; run a benchmark first", MASKS_DIR)
        return
    OVERLAYS_DIR.mkdir(parents=True, exist_ok=True)
    names = sorted(set.intersection(*(set(m) for m in loaded.values())))
    panels = []
    for name in names:
        img = panel(name, {target: masks[name] for target, masks in loaded.items()})
        dest = OVERLAYS_DIR / name
        img.save(dest)
        panels.append(img)
        logger.info("wrote %s", dest)
    summary = Image.new("RGB", (max(p.width for p in panels), sum(p.height + 4 for p in panels)))
    y = 0
    for p in panels:
        summary.paste(p, (0, y))
        y += p.height + 4
    summary.save(OVERLAYS_DIR / "summary.png")
    logger.info("wrote %s", OVERLAYS_DIR / "summary.png")


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stderr)
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    sub = parser.add_subparsers(dest="cmd", required=True)
    sub.add_parser("download")
    sub.add_parser("overlays")
    run_p = sub.add_parser("run")
    run_p.add_argument("targets", nargs="*", help=f"subset of {', '.join(TARGETS)} (default: all)")
    run_p.add_argument("--tag", default="", help="suffix for results file; skips overlays")
    bench_p = sub.add_parser("bench")
    bench_p.add_argument("target", choices=list(TARGETS))
    args = parser.parse_args()
    if args.cmd == "download":
        download()
    elif args.cmd == "run":
        unknown = set(args.targets) - set(TARGETS)
        if unknown:
            parser.error(f"unknown targets: {sorted(unknown)}")
        run(args.targets or list(TARGETS), args.tag)
    elif args.cmd == "overlays":
        overlays()
    else:
        sys.stdout.write(json.dumps(asdict(bench(args.target))) + "\n")


if __name__ == "__main__":
    main()
