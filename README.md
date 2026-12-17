# API429 Lancelot Video Pipeline (`lancelot-video`)

## Try it offline

Exercise polling and a simulated failure before submitting a video job.

```sh
python3 -B lancelot_video_pipeline.py --self-check
```

![Excerpt from the offline run](offline-preview.png)

[Open the guide](https://api429.com/video-api?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=quickstart)

**Генерация видео 720p со звуком за $0.01 через Video API — API429** / **Lancelot Video 720p + Audio Pipeline (`POST /v1/videos/generations`) — API429**

Zero-dependency Python 3.10+ CLI and importable module for generating **10-second 720p video clips with native audio** using **`lancelot-video`** on **API429** (`https://gateway.api429.com`) — built for vertical Reels/Shorts (`9:16`) and widescreen YouTube/ad creatives (`16:9`).

## Canonical Links & Documentation

- **Video Generation API Guide:** [https://api429.com/video-api](https://api429.com/video-api?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=guide)
- **AI Video Creatives Marketing Pipeline:** [https://api429.com/blog/ai-video-creatives-api-marketing-pipeline](https://api429.com/blog/ai-video-creatives-api-marketing-pipeline?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=guide)
- **Model Catalog:** [https://api429.com/models](https://api429.com/models?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=guide)
- **Pricing:** [https://api429.com/pricing](https://api429.com/pricing?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=guide)
- **Client Documentation:** [https://api429.com/docs](https://api429.com/docs?utm_source=github&utm_medium=readme&utm_campaign=api429-lancelot-video-pipeline&utm_content=guide)

---

## Verified `lancelot-video` Pricing & Formats on API429

| Tariff / Batch Size | Output Spec | Promo Rate (1 Month) | Post-Promo Rate | Billing Guarantee |
|---|---|---:|---:|---|
| **1 completed clip** | 10s · 720p · native audio (`16:9` or `9:16`) | **$0.01** | **$0.02** | Failed jobs refunded automatically |
| **100 completed clips** | Reels/Shorts or YouTube/ad creative batch | **$1.00** | **$2.00** | Pay only for completed outputs |
| **1,000 completed clips** | Full monthly performance-creative testing | **$10.00** | **$20.00** | Single API429 key and balance |

### Supported Generation Modes

| Mode | Request Fields | Typical Output |
|---|---|---|
| **Text → Video** | `model`, `prompt`, `aspect_ratio` (`16:9` or `9:16`) | 10s · 720p · native audio |
| **Image → Video (Start Frame)** | + `image_url` (`https://` or `data:image/...;base64,...`) | 10s · 720p · native audio |
| **Reference-Guided** | + `reference_images` (up to **10** images) | 10s · 720p · consistent subject/style |
| **First & Last Frame Transition** | + `image_url`, `last_frame_url` | 10s · 720p (audio) or 5–8s · 480p transition |

> **Payment & Test Balance Terms:** Russian bank card in the client dashboard, B2B bank transfer invoice with closing accounting documents, USDT and TON top-ups, and a **$10 test balance** for subscribing to our Telegram channel via [@api429bonus_bot](https://t.me/api429bonus_bot).

---

## Wire Contract

- **Create generation job:** `POST https://gateway.api429.com/v1/videos/generations`
  - Headers: `Authorization: Bearer $API429_API_KEY`, `Content-Type: application/json` (optional `Idempotency-Key`)
- **Poll job status:** `GET https://gateway.api429.com/v1/videos/generations/{id}`
  - Headers: `Authorization: Bearer $API429_API_KEY`
- **Asset download hygiene:** When a job finishes and returns an `https://` video URL, download the file separately and **never forward** your `Authorization` header to the asset host.

---

## Quick Start CLI (Python 3.10+ Stdlib Only)

No `pip install` required. The script uses only the Python standard library.

### 1. Offline Self-Check (0 Network Calls)

Verify payload validation, `Decimal` budget math (`$1.00` promo / `$2.00` post-promo for 100 clips), `429 Retry-After` polling backoff, and terminal failure refund handling without touching the network:

```bash
python3 -B lancelot_video_pipeline.py
# or explicitly:
python3 -B lancelot_video_pipeline.py --self-check
```

### 2. Dry-Run Payload & Cost Inspection (0 Network Calls)

Inspect the exact validated JSON request and batch budget before spending balance:

```bash
python3 -B lancelot_video_pipeline.py \
  --dry-run \
  --prompt "Vertical pour-over coffee in a sunlit cafe, rising steam, natural barista audio" \
  --aspect 9:16 \
  --clips 100
```

### 3. Live Generation (`9:16` Reels/Shorts or `16:9` YouTube/Ads)

Export `API429_API_KEY` silently (never hardcode keys in source files) and run a live generation:

```bash
read -rs -p "API429 Key: " API429_API_KEY && echo
export API429_API_KEY

# Vertical 9:16 clip for Reels & Shorts
python3 -B lancelot_video_pipeline.py \
  --prompt "Artisan sourdough loaf pulled from a wood-fired oven, rising steam, warm cinema light" \
  --aspect 9:16

# Widescreen 16:9 clip with start and end keyframes
python3 -B lancelot_video_pipeline.py \
  --prompt "Smooth camera glide from morning espresso cup to bustling city terrace" \
  --aspect 16:9 \
  --image-url "https://example.com/frames/start.jpg" \
  --last-frame-url "https://example.com/frames/end.jpg"
```

---

## Batch Reels/Shorts & YouTube Pipeline (Python Module)

Import `lancelot_video_pipeline.py` directly in your marketing or content automation script:

```python
import os
from lancelot_video_pipeline import (
    build_generation_payload,
    plan_batch,
    poll_until_done,
    submit_job,
)

# 1. Validate a mixed Reels (9:16) + YouTube (16:9) creative batch offline
campaign_plan = plan_batch(
    [
        {
            "prompt": "Vertical close-up pouring iced matcha latte, condensation droplets, cafe ambience",
            "aspect_ratio": "9:16",
        },
        {
            "prompt": "Consistent sneaker unboxing under studio key light, crisp box sound",
            "aspect_ratio": "9:16",
            "reference_images": [
                "https://example.com/brand/sneaker-front.png",
                "https://example.com/brand/sneaker-side.png",
            ],
        },
        {
            "prompt": "Aerial twilight glide over neon highway interchanges, cinematic traffic hum",
            "aspect_ratio": "16:9",
        },
    ]
)

print("Batch cost estimate:", campaign_plan["cost_estimate"])

# 2. Submit and poll each job with automatic Retry-After backoff and bounded timeout
api_key = os.environ["API429_API_KEY"]
for idx, payload in enumerate(campaign_plan["payloads"], start=1):
    job = submit_job(payload, api_key=api_key, idempotency_key=f"campaign-clip-{idx}")
    result = poll_until_done(job["id"], api_key=api_key, timeout_seconds=300)
    if result.ok:
        print(f"Clip #{idx} ready: {result.video_url}")
    else:
        print(f"Clip #{idx} failed (auto-refunded={result.refunded}): {result.error}")
```

---

## Safety & Reliability Features Built In

- **Strict input validation:** Rejects unsupported aspect ratios (only `16:9` and `9:16`), empty prompts, more than 10 `reference_images`, and non-HTTPS / unsafe URLs (`http://`, embedded credentials, non-image `data:` URIs) with `ValueError` before any request is sent.
- **Rate-limit handling:** Honors `HTTP 429` `Retry-After` headers (both delta-seconds and RFC 9110 HTTP-date) with capped exponential backoff and a strict wall-clock deadline.
- **Automatic failure refund visibility:** Surfaces terminal `failed` / `cancelled` jobs cleanly without infinite retries and flags `refunded=True` in accordance with API429's automatic refund policy for failed `lancelot-video` jobs.
- **100% offline testability:** Both `submit_job()` and `poll_until_done()` accept an injectable `opener`, `sleep_fn`, and `monotonic_fn` so unit tests verify the full lifecycle with zero network calls.

---

## License

MIT License — see [LICENSE](./LICENSE).
