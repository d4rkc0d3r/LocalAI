These are my personal notes on using llama.cpp for a local LLM setup on windows.  
My hardware is a 4090 with 24GB of VRAM. This is my main gpu so it needs to run windows, unity & maybe a browser as well as the models. This means I have more like 20GB for the models to work with.

## Installation
easy install with vulkan backend on windows with
```
winget install llama.cpp
```
However I recommend to build with CUDA instead. much better performance and the build flags enable to use any combination of kv quant without speed cratering.

### Building with CUDA 12.4
needs prerequisites:
- Git
  - verify with `git --version`
- CUDA 12.4 toolkit
  - verify with `nvcc --version`
- Visual Studio 2022 Build Tools with Desktop development with C++ workload
  - verify with `cl` in `x64 Native Tools Command Prompt for VS 2022`
  - you might need to adjust the path to `vcvars64.bat` in `build.bat`
- [CMake](https://cmake.org/download/)
  - verify with `cmake --version`
- ccache (optional but recommended)
  - `winget install Ccache.Ccache`
  - verify with `ccache --version`
- ninja build system
  - `winget install Ninja-build.Ninja`
  - verify with `ninja --version`
- cudart-llama-bin-win-cuda-12.4-x64.dll
  - download from any llama.cpp release like: https://github.com/ggml-org/llama.cpp/releases/download/b9479/cudart-llama-bin-win-cuda-12.4-x64.zip

for first installation clone repo with `git clone https://github.com/ggml-org/llama.cpp.git llama.cpp-latest`  
then just run `pull_from_github.bat` and then `build.bat`  
pull script patches the log output with `apply_cached_tokens_patch.py` to mention cached tokens and build script runs `token_stats/test_parser.py` which will use `unsloth/gemma-4-12B-it-qat-GGUF:UD-Q4_K_XL` for verification that the cache log patch works. if you don't care for the token stats logging you should probably remove these from the scripts.  
if tests pass copy the files with `test_to_live.bat` to the main `llama.cpp-CUDA` folder for regular use.

## Using with llama-server
check `LaunchServer.bat` and `models.ini` to see how to launch the server with the models you want.

can use normal chat interface in browser WebUI by going to:
`127.0.0.1:8000`

## Using running llama server in vscode
open your `chatLanguageModels.json`:  
model picker -> gear (Mange Language Models) -> right click "Language Models" in top left -> Open Language Models (JSON)

then add the following:
```js
{
  "name": "Llama.cpp",
  "vendor": "customendpoint",
  "apiKey": "local",
  "apiType": "chat-completions",
  "models": [
    {
      "id": "Qwen3.8-27B-medium",
      "name": "Qwen3.8 27B (medium)",
      "url": "http://localhost:8000/v1/chat/completions",
      "toolCalling": true,
      "vision": false,
      "contextWindow": 131072,
      "maxOutputTokens": 31072,
      "modelOptions": {
        "temperature": null
      }
    },
    {
      "id": "Gemma4-26B-A4B",
      "name": "Gemma4 26B",
      "url": "http://localhost:8000/v1/chat/completions",
      "toolCalling": true,
      "vision": true,
      "contextWindow": 131072,
      "maxOutputTokens": 31072,
      "modelOptions": {
        "temperature": null
      }
    }
  ]
}
```
models should now be selectable in model picker.

add more models if you need them. match the ids to the [] names in models.ini  
vscode agent sends temp 0.1 with the request unless you specify null like this!

I tried responses endpoint too but that seems to fail on the second message, so chat completions it is for now.

## Random Notes
these are my notes in mostly chronological order. don't assume early entries are still valid.

---

models get automatically dl'd from hugging face when used with llama-cli or llama-server.

slightly lower context window on dense since that eats way more vram with kv cache.
I personally use the qwen moe 35B since its more than twice the token generation speed. ~110 tok/s vs ~43 tok/s with prompt "hi".  
Because of MTP the dense is now usably fast so I switched to mostly use that one now.

3bit weights + 8bit kv cache leave quite a bit of slack in vram for desktop & browsers n stuff

`--parallel 1` saves ~1gb of vram over the default 4 and I don't do parallel requests anyways  
with that I looked at spec-draft-n-max > 2 for MTP again. 3 is slightly faster on the two test 64t/s -> 67t/s & 76t/s -> 85t/s, 4 slower by quite a lot.
both tests are rather short context so maybe at larger context even 3 is too much but I'll go with 3 for now.

gemma4 31b eats too much vram so I dont use it.  
gemma4 26b is too unreliable for tool calls so I don't use it.  
qwen3.6 35b is a bit loopy so I'd rather not use it, but much better than gemma moe for sure.  
qwen3.6 27b is good and with MTP at a usable speed so I pretty much use just this one now.

trying the [IQ4-pure](https://huggingface.co/GianniDPC/Qwen3.6-27B-IQ4_XS-pure-with-MTP-GGUF) version instead of unsloth Q3_K_XL for 27B MTP since it seems to be basically same size for [better mean kld](https://www.reddit.com/r/LocalLLaMA/comments/1u7vdey/someone_awhile_ago_did_a_quant_shootout_for/os55ap9/).  
yup it's slightly smaller ~150mb and also runs significantly faster?? ~85t/s vs ~65t/s. I'll use this one for now.

I added `--no-mmap` to the server args. with it enabled you can kill the server and launch it again and the model will load quickly again but on the other hand it sits in RAM the whole time. I only have 32gb and with unity open as well ran into several crashes. with no mmap the model gets loaded into vram and ram stays free for all the other stuff.

Use `reasoning-preserve = true` for qwen models as they were trained with it on. This will increase context use faster so I'll look if I want to revert it. This is a pretty new general flag added [here](https://github.com/ggml-org/llama.cpp/pull/25105)

Switch 27B qwen to unsloth IQ4 version since I had a bit of extra VRAM and its bench numbers are better than the GianniDPC pure IQ4 version.
I did have some trouble downloading it with the bench or server but ended up doing it with a `llama.cpp-test/llama-cli -hf unsloth/Qwen3.6-27B-MTP-GGUF:IQ4_XS -c 10000 -p hi` command.

TODO: check out https://github.com/ggml-org/llama.cpp/pull/23869 for MTP benching (done, see `spec_bench.bat`)

Is there now a mmap for VRAM? I noticed that restarting the server doesn't need to load model from disk anymore if it was loaded before. (b9906)

Switch to `no-mmproj-offload` so that I do have vision support if needed. It's doing it on cpu and ram so quite slow at ~2 min for one 1440p image input.

Changed gemma4 models to QAT versions and enable MTP for them too. Load mmproj into vram for 26B and 12B since they are small enough.

https://anbeeld.com/articles/kv-cache-precision-tail-implementation-and-benchmarks

I tried out DFlash for qwen3.6-27B. Imo not worth it, it eats too much vram, speeds up things that are already fast (multiply two numbers 98 t/s vs 120 t/s) with MTP and seems to not win or even be slower where MTP speedup is also small (code review 59 t/s vs 55 t/s). Also maybe a small hit to pp ~1800 t/s vs ~1700 t/s. 

Trying out muse glimmer 30B as it seems to fit nicely into VRAM even with f16 kv cache. https://www.reddit.com/r/LocalLLaMA/comments/1vkm42m/muse_glimmer_actually_fits_on_a_single_rtx_3090/  
`spec-draft-n-max = 3` has the best speedup in my worst case test (code review) but runs into power limit on my gpu. using n-max 15 with p-min 0.4 is slightly worse in worst case but way faster in best case and doesn't hit power limit.

Trying Ling3 Tiny. its 8B 1.3B active which makes it really cheap to run. light testing shows its surprisingly capable for such a small model. small footprint makes this easily runnable even on 12gb vram cards.

Qwen3.8-27B good and fully replaces Qwen3.6-27B from now on. xhigh reasons a lot though but `reasoning-effort = medium` is very much an upgrade over 3.6 that I will happily use. did not encounter any issues with the model struggling to close its thinking. also reasoning is very adaptive. easy tasks the model basically thinks yep imma do the thing end reasoning. but on hard or just long stuff even medium is happy to spend 10k tokens reasoning for good quality.

Tried DFlash2 on Qwen3.8-27B. still not worth it. at q4 its ~1.5gb more vram, even bigger hit on prefill than dflash and wins only in synthetic oor non tool use multiplying of numbers. at q2 acceptance is so bad its just straight up slower. tried with `spec-draft-n-max = 4`

Tried `ngram-mod` with default values added on top of mtp spec decoding. Seems to either not impact speed at all or give massive boosts when copying stuff from previous turns or input. Looks like a small free speedup to me.

Looking forward to more tests for this: https://www.reddit.com/r/LocalLLaMA/comments/1wromzr/adding_logit_penalty_for_wait_maybe_and_perhaps/  
Applied it to the daily driver 3.8 medium preset for now.

since I always run some form of spec decode I dont use `bench_models.bat` anymore. added `spec_bench.bat` which uses the built in `speed_bench.py` from llama.cpp instead.

removed `no-mmproj-offload` vision offload to cpu. now models either have gpu vision or none. add a `Qwen3.8-27B-vision` with k cache down to q5_1 to make room for vision embedding in vram. also adjusted Gemma4-31B context down to 25k with vision enabled. its context was too low for agentic use anyways and in web ui chat 25k should be enough.

patch log output in server-context.cpp to mention cached token count and add parser for log to extract per request stats into a simple table. then add html dashboard to visualize stats. also added automatic test added to build script to ensure parsing works correctly after new build.

testing vram savings from [#31669](https://github.com/ggml-org/llama.cpp/pull/31669)  
| Model | before | after |
| :--- | ---: | ---: |
| Qwen3.8-27B-medium | 19.95 GiB | 19.53 GiB |
| Qwen3.8-27B-fast   | 20.50 GiB | 19.61 GiB |
| Qwen3.8-27B-vision | 20.40 GiB | 20.00 GiB |

Tested inkling 2 mini:
- pp 800 tg 50 (ub64) still very slow needs lots of optimizations.
- no dspark support merged yet either.
- lots of vram usage based on ubatch size.
- mmproj somehow took 10+ GiB, supposed to be like 0.6
- power draw was only 120W during tg, lol.
- very basic usage looked fine quality wise.

| ctx | ub | kv | mmproj | dspark-3 | vram |
| ---: | ---: | ---: | ---: | ---: | ---: |
| 131072 |  64 | q8_0 | false | false | 17.13 GiB |
| 131072 |  64 | q8_0 | false | true  | 18.38 GiB |
| 131072 |  64 | f16  | false | false | 19.14 GiB |
| 131072 | 128 | q8_0 | false | false | 18.73 GiB |
| 131072 |  64 | q8_0 | true  | false | 28.46 GiB |

dspark support for inkling just got merged but seems bad. probabilistic sampling makes speed 2.5x slower than no dspark while greedy is only like ~20% slower than no spec decode. still though both are slower. also something is using cpu but I dont know what. turned of backend sampling for spec decoding. now its faster than no spec. however I still have 75% cpu usage, very high. this all sounds like dspark is just running on cpu, no cuda implementation yet?  
tried dflash2 for inkling also has weird high cpu usage but even with greedy and no backend sampling slower than no draft.

bumped up kv cache quant on qwen3.8. medium is now 88 (was 85) while fast dflash2 variant is 85 (was 55). this bumped up vram usage to 20.15GiB & 20.24GiB respectively.  
still waiting on those native q8_0 in flash attention prs to get merged

inkling compute buffer fix got merged. dspark ubatch 64 entry is now 17.28 GiB. with default ubatch of 512 its still quite chonky at 18.91 GiB so using 256 for now

switch inkling top-k to 64. disabled top-k is what made probabilistic spec decode so very slow. with top-k 64 its faster than greedy.

[#34357](https://github.com/ggml-org/llama.cpp/pull/34357) fixed high cpu load for inkling dspark

**Qwen4 35B A3B** is here. couple gb of lazy loaded ple file, works fine even on sata ssd. should do an experiment with it fully loaded into ram for comparison.  
* its quite big in vram: UD-IQ3_S is 20.7 GiB at 131k q8_0 ctx. without MTP 19.45 GiB but obviously I want the MTP. quick test was ~85 tps without and ~110 tps with MTP.
* I tried q8_0 ple file and saw no noticeable speed loss so keep using that now.
* qwen updated MTP head its even faster now.  
  dont make the mistake of specifying an external spec-draft-model if the main file already has MTP, it will load tensors from both files!

love me some free vram to download: [#34202](https://github.com/ggml-org/llama.cpp/pull/34202)  
see [vram.md](vram.md) for change numbers

Muse Glimmer 1.5 is out and it has crazy good benchmark scores. also first party int4 QAD gguf that nicely fits in 20gb vram like with 1.0

### KV Cache Quant
* https://www.reddit.com/r/LocalLLaMA/comments/1mhlj69/whats_the_verdict_on_using_quantized_kv_cache/n71q12e/
* https://www.reddit.com/r/LocalLLaMA/comments/1tp9d1w/kv_cache_quant_benchmarks_q5_q6_are_underrated/
* https://www.reddit.com/r/LocalLLaMA/comments/1txlhxu/i_implemented_kvarn_in_my_llamacpp_fork_and_ran/

resources show k needs 8_0 and v is fine with 5_1. in my own test v5_1 was slower token generation speed ~~so I just go with 8_0 for v too~~.
turns out you need to rebuild llama.cpp with `-DGGML_CUDA_FA_ALL_QUANTS=ON` for it to work at full speed. this is now deprecated due to [this pr](https://github.com/ggml-org/llama.cpp/pull/28079). I'm switching to `-DGGML_CUDA_FA_QUANTS=f16-f16;bf16-bf16;q8_0-q8_0;q8_0-q5_1;q5_1-q5_1` to only compile very few fa variants.

dense qwen model might be more resistant to kv cache quant so its the only one I use 8_0/5_1 on. the others stay at 8_0/8_0 for now.
I hope the kvarn gets something like 5_1/5_1 to a similar quality for some extra vram savings in the future.

don't quantize kv cache for MTP layers as there is VRAM overhead that doesn't get amortized like with the main model.

### Model Quant Impact Resources
qwen3.6 seems pretty resistant to even 3bit quants: https://kaitchup.substack.com/p/summary-of-qwen36-gguf-evals-updating

https://quanteval.ai/leaderboards.html

## MTP (Multi-Token Prediction) adventures

First MTP tests with version b9209 CUDA 12.4
works fine except for crash when dense model gets woken up from sleep again. updated to b9253 and it doesn't crash anymore on wake up.

MTP does eat some vram (so less context budget) but especially for the 27B model the speedup is very significant. 35B moe has less speedup but also a bit more vram overhead so its just a bit better for basically no tradeoff.

spec-draft-n-max > 2 might increase speed even more on dense but it also eats more vram.

## Token Prefill and Decode Speeds

As a test I asked the models to "review this script" with CreateAV3ToggleMenu.cs attached. All data points are a single run each.  
Input token count is 8.8k for Qwen3.6 and 10.6k for Gemma4.  
Output token count is 5.5k to 7k for Qwen3.6 and 2k for Gemma4.  

| Model | Backend | Version | Prefill Speed | Decode Speed |
| :--- | :--- | :---| ---: | ---: |
| **Qwen3.6-27B-Q4** | Vulkan | | 1,186 t/s | 35.9 t/s |
| | CUDA | b9209 | 1,982 t/s | 37.1 t/s |
| | CUDA | b9253 | 2,146 t/s | 37.0 t/s |
| | CUDA | b9509 | 2,132 t/s | 37.8 t/s |
| **Qwen3.6-27B-Q3-MTP** | CUDA | b9209 | 1,774 t/s | 59.7 t/s |
| | CUDA | b9253 | 1,778 t/s | 59.5 t/s |
| | CUDA | b9509 | 1,802 t/s | 62.5 t/s |
| **Qwen3.6-27B-IQ4-pure-MTP** | CUDA | b9627 | 2,055 t/s | 82.5 t/s |
| **Qwen3.6-35B-A3B-Q3** | Vulkan | | 3,189 t/s | 102.0 t/s |
| | CUDA | b9209 | 3,946 t/s | 113.0 t/s |
| | CUDA | b9253 | 4,680 t/s | 113.6 t/s |
| | CUDA | b9509 | 4,461 t/s | 114.9 t/s |
| **Qwen3.6-35B-A3B-Q3-MTP** | CUDA | b9209 | 3,710 t/s | 135.0 t/s |
| | CUDA | b9253 | 3,869 t/s | 131.7 t/s |
| | CUDA | b9509 | 4,069 t/s | 139.5 t/s |
| **Gemma4-31B-Q3** | Vulkan | | 877 t/s | 27.9 t/s |
| | CUDA | b9209 | 1,409 t/s | 33.8 t/s |
| | CUDA | b9253 | 1,450 t/s | 30.5 t/s |
| | CUDA | b9509 | 1,692 t/s | 32.0 t/s |
| **Gemma4-26B-A4B-Q4** | CUDA | b9209 | 5,500 t/s | 90.0 t/s |
| | CUDA | b9253 | 5,329 t/s | 90.1 t/s |
| | CUDA | b9509 | 5,574 t/s | 91.2 t/s |

### CUDA Performance Delta over Vulkan

| Model | Prefill | Decode |
| :--- | :---: | :---: |
| **Qwen3.6-27B-Q4** | +67.1% | +3.3% |
| **Qwen3.6-35B-A3B-Q3** | +23.7% | +10.8% |
| **Gemma4-31B-Q3** | +60.7% | +21.2% |

### MTP Performance Delta with Version b9209 CUDA

| Model | Prefill | Decode |
| :--- | :---: | :---: |
| **Qwen3.6-27B-Q3-MTP** | -10.5% | +61.2% |
| **Qwen3.6-35B-A3B-Q3-MTP** | -5.9% | +19.5% |