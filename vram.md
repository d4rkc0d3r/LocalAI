| Model | Context | K | V | UBatch | Vision | Spec | VRAM |
|---|---:|---:|---:|---:|---:|---:|---:|
| Qwen4-35B-A3B | 131072 | q8_0 | q8_0 | 512 | no | MTP | 20.30 GiB |
| Qwen3.8-27B-medium | 131072 | q8_0 | q8_0 | 512 | no | MTP | 19.79 GiB |
| Qwen3.8-27B-fast | 131072 | q8_0 | q5_1 | 512 | no | DFlash2 | 19.69 GiB |
| Qwen3.8-27B-vision | 131072 | q5_1 | q5_1 | 512 | yes | MTP | 19.65 GiB |
| Inkling-2-Mini-medium | 131072 | q8_0 | q8_0 | 512 | yes | DSpark | 18.42 GiB |
| Gemma4-12B | 131072 | q8_0 | q8_0 | 512 | yes | MTP | 9.94 GiB |
| Gemma4-26B-A4B | 131072 | q8_0 | q8_0 | 512 | yes | MTP | 18.16 GiB |
| Gemma4-31B | 25000 | q8_0 | q8_0 | 512 | yes | MTP | 21.11 GiB |
| Muse-Glimmer-1.5 | 131072 | f16 | f16 | 512 | no | DFlash2 | 19.61 GiB |
| Muse-Glimmer-30B | 131072 | f16 | f16 | 512 | no | DFlash | 20.25 GiB |
| Qwen3.6-35B-A3B | 131072 | q8_0 | q8_0 | 512 | no | MTP | 20.07 GiB |

---

## VRAM change summary (2026-12-16)

Measured VRAM vs previous values:

| Model | Old | New | Δ |
|---|---:|---:|---:|
| Qwen4-35B-A3B | 20.50 GiB | 20.30 GiB | -0.20 GiB |
| Qwen3.8-27B-medium | 20.14 GiB | 19.79 GiB | -0.35 GiB |
| Qwen3.8-27B-fast | 20.24 GiB | 19.69 GiB | -0.55 GiB |
| Qwen3.8-27B-vision | 20.01 GiB | 19.65 GiB | -0.36 GiB |
| Inkling-2-Mini-medium | 19.60 GiB | 18.42 GiB | -1.18 GiB |
| Gemma4-12B | 10.49 GiB | 9.94 GiB | -0.55 GiB |
| Gemma4-26B-A4B | 19.01 GiB | 18.16 GiB | -0.85 GiB |
| Gemma4-31B | 21.52 GiB | 21.11 GiB | -0.41 GiB |

Most likely all due to [#34202](https://github.com/ggml-org/llama.cpp/pull/34202)