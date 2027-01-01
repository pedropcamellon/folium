# SAM lung segmentation: operating-footprint spike (issue #100)

Non-clinical learning spike. It measures what it takes to run pretrained, zero-shot SAM
on CPU in Docker, and compares that with hosting a local LLM. No diagnosis, no lesion or
nodule localization, no training. Images never leave the machine.

## Contents

- `sam_bench.py`: downloads the sample, benchmarks each model in a fresh process, writes
  `results/results*.json|csv`, per-model masks, and overlay PNGs.
- `sam_server.py`: minimal FastAPI server for SAM ViT-B (`POST /segment`), used by the load test.
- `load_test.py`: host-side concurrent load client (stdlib HTTP, Pillow for boxes).
- `REPORT.md`: findings.

## Data

Six images (`MCUCXR_0001_0` to `MCUCXR_0006_0`) plus manual left and right lung masks from
the public, de-identified NLM Montgomery County CXR set:
<https://data.lhncbc.nlm.nih.gov/public/Tuberculosis-Chest-X-ray-Datasets/Montgomery-County-CXR-Set/MontgomerySet/>.
`sam_bench.py download` fetches them into `data/` (git-ignored) and verifies each file's
SHA-256 against `SAMPLE_FILES` in `sam_bench.py`.

## Models (pinned)

| Target | Source | Pin |
| --- | --- | --- |
| `sam-vit-base` | `facebook/sam-vit-base` (transformers), box prompt per reference lung | `70c1a07` |
| `slimsam-77` | `Zigeng/SlimSAM-uniform-77`, same prompts | `79c09c1` |
| `xrv-pspnet` | `torchxrayvision==1.4.0` PSPNet, prompt-free baseline | package pin |
| `qwen2.5-0.5b` | `Qwen/Qwen2.5-0.5B-Instruct`, fp32 transformers, measured small-LLM datapoint | `7ae5576` |

Box prompts are the bounding boxes of the reference masks, so SAM scores are an upper bound.

## Reproduce

All commands run from this directory. Outputs land on the host under `results/`.

```bash
docker build -t folium-sam-bench:latest .
docker run --rm -v "$PWD/data:/app/data" -v "$PWD/results:/app/results" \
  -v folium-sam-cache:/cache folium-sam-bench:latest sam_bench.py run
```

View overlays: `open results/overlays/summary.png` (per-image panels sit next to it).

CPU and memory limits (one target, separate results file):

```bash
R='docker run --rm -v '"$PWD"'/data:/app/data -v '"$PWD"'/results:/app/results -v folium-sam-cache:/cache'
$R --cpus 2 folium-sam-bench:latest sam_bench.py run --tag cpus2 sam-vit-base
$R --memory 2g --memory-swap 2g folium-sam-bench:latest sam_bench.py bench sam-vit-base
```

Exit code 137 means the container was OOM-killed. torch ignores the `--cpus` quota when
sizing its thread pool, so the script sets threads to the quota unless `OMP_NUM_THREADS`
is set.

Load test (server bound to localhost only):

```bash
docker run -d --name folium-sam-server --cpus 4 -p 127.0.0.1:8000:8000 \
  -v folium-sam-cache:/cache folium-sam-bench:latest \
  -m uvicorn sam_server:app --host 0.0.0.0 --port 8000
curl -s 127.0.0.1:8000/health
uv run load_test.py --tag cpus4 --container folium-sam-server
docker rm -f folium-sam-server
```

`SAM_MAX_CONCURRENT` (default 1) sets how many inferences the server runs at once.

## Lint

```bash
uvx ruff check sam_bench.py sam_server.py load_test.py
uvx ruff format --check sam_bench.py sam_server.py load_test.py
uv sync && uvx ty check --python .venv/bin/python sam_bench.py sam_server.py load_test.py
```
