# Hoover4 ai_services: the optional GPU tier

GPU-backed embeddings / NER / reranking (`hoover4-ai-server`), the language model
(`hoover4-vllm`), GPU EasyOCR (`hoover4-easyocr-gpu`), and the proxy of the AI server and
EasyOCR (`hoover4-ai-balancer`).

> **Standalone.** This tier is fully optional and has **no
> dependencies on anything else**: no external network, nothing here calls into
> `main_services`. The MCP servers and research agents live in
> [`main_services/agents/`](../main_services/agents/README.md) instead. They read
> ClickHouse and Manticore directly, so they belong to the always-on stack. `main_services`
> reaches this tier over the published ports only, using the `[ai_services] host` and
> `*_port` values from an **identical copy** of `hoover4.ini` (copied by hand to both
> hosts).

> **SECURITY (hard requirement).** The two hosts must share a **private network or
> VPN**. NER, embeddings and EasyOCR are UNAUTHENTICATED, and vLLM's API key is its
> only protection. An exposed `hoover4-vllm` is a free GPU for the internet; an
> exposed EasyOCR endpoint is a free DoS surface. Set `[ai_services] bind_ip` in
> `hoover4.ini` to the private interface.

## What runs here

Every service is an optional overlay under [compose/](compose), selected by `hoover4.ini` flags:

| Overlay | Service | Port (ini key) | Enabled by | Purpose |
|---|---|---|---|---|
| [compose/ai-server.yaml](compose/ai-server.yaml) | `hoover4-ai-server` | 21963 (`ai_server_backend_port`) | `ai_server_enabled` | Embeddings, reranking, NER. Also serves the pipeline's P4 stage (`NER_URL`). |
| [compose/vllm.yaml](compose/vllm.yaml) | `hoover4-vllm` | 21960 (`vllm_port`) | `llm_enabled` | The language model (**Qwen4-35B-A3B**, NVFP4) on vLLM, OpenAI-compatible. It serves agent turns and every short call. The switch is off by default, and the stack then has no language model. See [The model server](#the-model-server). |
| [compose/easyocr.yaml](compose/easyocr.yaml) | `hoover4-easyocr-gpu` | 21964 (`easyocr_backend_port`) | `easyocr_enabled` | GPU OCR over HTTP ([`easyocr_server/`](easyocr_server/README.md)). Speaks the same request contract as the CPU twin `main_services/ocr_tesseract`, so [tasks/ocr_client.py](../main_services/processing/tasks/ocr_client.py) posts one request shape to either. |
| [compose/balancer.yaml](compose/balancer.yaml) | `hoover4-ai-balancer` | 21961 (`ai_server_port`), 21962 (`easyocr_port`) | `ai_server_enabled` or `easyocr_enabled` | The proxy of the AI server and EasyOCR. It sends each request to the next GPU host of `balancer_targets`. See [The proxy of the AI server and EasyOCR](#the-proxy-of-the-ai-server-and-easyocr). |

## Deploy

From the repo root, with `hoover4.ini` in place (`[ai_services] enabled = true`):

```bash
./deploy --ai-services                 # start the enabled overlays
./deploy --ai-services --build         # rebuild images (force-recreates)
./deploy --ai-services --down
./deploy --ai-services --reset         # empty the volume folders; model caches preserved
./deploy --ai-services --print-command # show what would run
```

When `llm_enabled` is true, [deploy.py](../deploy.py) starts the tier in stages, because the model server
cannot start while the other GPU services hold memory, and its load takes more memory than
its steady state.

1. It stops every GPU container of the tier.
2. It starts `hoover4-vllm` alone and waits until `/health` answers, for at most 3,600 s.
   It stops with an error when the container exits first.
3. It asks "What is the capital of France?" with thinking off. It stops with an error when
   no answer names Paris within 60 s of attempts.
4. It starts the other enabled services.

The overlays `ai-server-after-llm.yaml` and `easyocr-after-llm.yaml` make `compose up` start
those services only after `hoover4-vllm` is healthy. The Docker daemon restarts containers
after a host restart by their restart policy, and it does not read `depends_on`. Run
`./deploy --ai-services` after a host restart to get the staged order.

[deploy.py](../deploy.py) preflights the GPU before anything starts: `nvidia-smi` must work, and on
podman a CDI spec must exist (`sudo nvidia-ctk cdi generate
--output=/etc/cdi/nvidia.yaml` if not). It also prunes stale CDI mounts. A partial
driver upgrade leaves `/etc/cdi/nvidia.yaml` entries pointing at files that were never
installed, and crun refuses to start the GPU containers over the missing bind source,
which looks like a GPU problem and is not. **The durable fix is to bring every
`nvidia-*` package to the same version**; until then `nvidia-ctk cdi generate` will
reintroduce the bad entries.

The private `ai_services` network is created by [deploy.py](../deploy.py) with explicit DNS
settings. Fresh podman networks have no DNS until resolvers are attached. It is created
carrying the `com.docker.compose.project` / `com.docker.compose.network` labels compose
would have set itself, because docker compose refuses to adopt a network that lacks them
and fails the whole `up`; podman-compose does not check, so the labels only start
mattering on plain docker.

### Model caches

The cache folders under `[storage] volumes_path` are `ai_models_cache` (~6 GB),
`qwen_flash_hf` (~96 GiB), `qwen_flash_cache` and `easyocr_models_cache` (~100 MB).
`./deploy --ai-services --reset` keeps them. Pass `--reset-caches` to empty them too.
EasyOCR keeps its own folder rather than sharing the ai-server's: the two hold
different model layouts, and overlaying EasyOCR's flat `*.pth` files on a HuggingFace
`hub/` tree works only for as long as the two never pick the same name.

### CUDA and GPU architecture

Both images take their torch wheels from the **CUDA 13 index**
(`download.pytorch.org/whl/cu130`), not from PyPI and not from cu126. That index is the
first one that publishes, for **x86_64 and aarch64 alike**, wheels carrying `sm_120`
kernels, which is what a Blackwell card needs. A GB10 reports compute capability
**12.1** and runs those `sm_120` cubins; the cu126 index has no aarch64 build of the
pinned torch at all, so on ARM the build fails outright at dependency resolution rather
than at first inference.

`torch`, `torchvision` and `torchaudio` move as a set, and the set is chosen as the
newest one published for **both** architectures: torchvision's aarch64 wheels lag torch
by one minor, so it is torchvision that decides which triple is available, not torch.

### Podman specifics

* GPUs are requested with `devices: nvidia.com/gpu=all` (CDI). The
  `deploy.resources.reservations.devices` block docker-compose uses is **silently
  ignored** by podman-compose. Services appeared to start and then ran on CPU.
* `HEALTHCHECK` in a Dockerfile is dropped for OCI images, so healthchecks are declared
  in the compose overlays.
* The GPU services share one device. The KV pool of the model server is a byte cap in
  [compose/vllm.yaml](compose/vllm.yaml). See [Memory](#memory).

### Testing

Python here runs **in containers only**. The host has almost no tooling.

```bash
cd ai_services/hoover4_ai_server
docker run --rm --network ai_services -v "$PWD":/w -w /w \
    -e AI_SERVER_TEST_URL=http://hoover4-ai-server:8000 \
    --entrypoint sh hoover4-ai-server:local \
    -c 'pip -q install pytest requests && python -m pytest tests/ -q'
```

The runtime image carries the server module and nothing else (no `tests/`, no pytest)
so the suite is mounted in rather than run with `docker exec`. `AI_SERVER_TEST_URL`
defaults to `http://localhost:21961`; point it at a container name on the `ai_services`
network as above, or at a remote GPU host.

## The proxy of the AI server and EasyOCR

`hoover4-ai-balancer` is an nginx container on the host network. It listens on
`ai_server_port` and `easyocr_port` of `bind_ip`, the ports that the main side calls. It sends
each request to the next address of `[ai_services] balancer_targets`, on
`ai_server_backend_port` or `easyocr_backend_port`. A tier of one GPU host runs the proxy with
one target. The model server does not go through the proxy.

With two GPU hosts, `host` names one host, and only its proxy gets requests. Set
`balancer_targets` on that host to the private addresses of both hosts. Leave it empty on the
other host. An empty value serves the containers of the host itself. The proxy uses the host
network, so it reaches the containers of its own host on their published ports. Both hosts
run the same revision, so the two EasyOCR servers report the same language list.

[deploy.py](../deploy.py) renders `ai-balancer.conf` from `hoover4.ini` and refuses an invalid address.
The rendered file holds the proxy settings, which
[the configuration reference](../docs/operations/Configuration_Reference.md#the-proxy-of-the-ai-server-and-easyocr)
explains. Read the proxy log with `docker logs hoover4-ai-balancer`. Each line names the target
in `$upstream_addr`. A request that went to a second target names both targets. The proxy
keeps idle connections to the backends. When the first target closes the connection, or does
not answer within 15 s, the proxy sends the request to a second target.

A deployment that moves the workloads to the backend ports starts the proxy on the ports that
the earlier workload containers held. The proxy can restart until compose has recreated those
containers. Remove `hoover4-ai-server` and `hoover4-easyocr-gpu` before the first
`./deploy --ai-services` to start the proxy at once.

## The model server

hoover4 supports one language model on the Spark (GB10): Qwen4-35B-A3B at NVFP4, served by
vLLM in `hoover4-vllm`. `[ai_services] llm_enabled` starts it. It serves agent turns and every
short call. `QWEN_ENV` in [deploy.py](../deploy.py) holds the identity of the model, and the engine
arguments are literals of [compose/vllm.yaml](compose/vllm.yaml). A change of either is a code change.

| value | |
|---|---|
| checkpoint | `RadixArk/Qwen4-35B-A3B-NVFP4` (NVFP4 experts, FP8 n-gram table) |
| checkpoint commit | `7d83fac3c8f038eebf69d6373e332853fb5001a7` |
| served name | `qwen4-35b-a3b` |
| base image | `vllm/vllm-openai:qwen4`, pinned by digest |
| image | `hoover4-qwen4:vllm-63a160da` |
| context | 262,144 tokens |
| sequences | 16 on one GPU, 32 on two |
| KV pool | FP8, 54 GiB on one GPU, 58 GiB on each of two (`--kv-cache-memory-bytes`) |
| speculative decoding | the MTP layer of the checkpoint, 3 tokens |
| container memory limit | 90g |

`QWEN_ENV` is part of `HOOVER4_CONFIG_FINGERPRINT`, so two hosts with different
[deploy.py](../deploy.py) revisions report different fingerprints.

### The image

[qwen/Dockerfile](qwen/Dockerfile) starts from `vllm/vllm-openai:qwen4` and adds a label. The
upstream image carries the Qwen4 model, its `qwen4` reasoning and tool parsers, and kernels
for GB10. To move the build, change `QWEN_BASE_IMAGE` and `QWEN_IMAGE` in
[deploy.py](../deploy.py), and run `./deploy --ai-services --build`.

### The n-gram table

The checkpoint holds an n-gram embedding table of 20B parameters at FP8.
`--engram-config '{"disk_offload":true}'` keeps the table in the checkpoint files on NVMe.
The engine reads the rows of each step from those files and allocates no table in memory.
The reads use `io_uring`, which the default seccomp profile refuses. The service therefore
runs with `seccomp=unconfined` and `apparmor=unconfined`.

### The weights and the caches

The engine downloads the checkpoint at the pinned commit into the folder `qwen4_hf` under
`[storage] volumes_path` on its first start, about 44 GiB. It compiles its kernels into the
folder `qwen4_cache`. `VLLM_ENGINE_READY_TIMEOUT_S` allows 3,600 s for a first start.

### The KV cache

vLLM keeps one paged KV pool for every request. `--enable-prefix-caching` keeps the cached
prefix of a conversation. A short call, such as a title or a board label, uses a few blocks
and does not remove the cached prefix of a conversation. The oldest free blocks go first when
the pool is full.

10 of the 40 layers use full attention with 2 KV heads, and the other 30 use linear
attention. The KV cache and the indexer cache of the sparse attention are FP8. On two GPUs
each rank holds one KV head. A rank measured 7,253 bytes a token: a pool of 56 GiB held
8,289,855 tokens, 31.6 sequences at the full context. The pool of 58 GiB holds every one of
the 32 sequences at 262,144 tokens. The pool of 54 GiB on one GPU is an estimate for 16
sequences at the full context, because no one-GPU start measured it.

### Memory

On GB10 the GPU allocations come from host memory, and they cannot go to swap. A GPU
allocation fails before the kernel stops a process. `mem_limit` bounds only the host pages
of the container, so it does not cap the GPU memory of the engine. On two GPUs the weights
take 13.4 GiB on each rank. `--kv-cache-memory-bytes` sets the pool. The pool size leaves
room for `hoover4-ai-server` and GPU EasyOCR at their highest use.

### Speed

Measured on two GB10 ranks with thinking off and 512 output tokens a request. A short prompt
has about 100 tokens, and a medium prompt about 8,200. Each value is output tokens a second
for all requests together, with the median time to the first token in brackets.

| requests at once | prose, short | prose, medium | code, short | code, medium |
|---:|---:|---:|---:|---:|
| 1 | 57 (0.2 s) | 52 (2.3 s) | 70 (0.2 s) | 60 (1.6 s) |
| 8 | 243 (1.5 s) | 160 (6.6 s) | 309 (0.4 s) | 170 (6.9 s) |
| 32 | 491 (0.9 s) | 216 (24 s) | 591 (0.8 s) | 224 (25 s) |

The MTP layer adds about 1.0 accepted token a step for prose and about 1.6 for code.

The templates set the limits of `[main_services]` below. Each is a time that a person
waits, and neither is a bound of the model.
[Known defects](../docs/development/Known_Defects.md#chat-context-handling-depends-on-model-information)
gives the consequences.

| key | what it limits | value, s |
|---|---|---:|
| `llm_request_timeout_seconds` | one model call, its wait in the model server's queue included | 3,600 |
| `agent_queue_wait_seconds` | the wait of one step for a free slot | 5,400 |
| `title_request_timeout_seconds` | the title request | 120 |

### The GPU key

The model server, the AI server and EasyOCR check one GPU key. Each reads it from
`HOOVER4_GPU_API_KEY` and refuses to start without it. Each asks for
`Authorization: Bearer <key>` on every route except `/health`. The compose wrapper of each
service sets the variable from the key file that `[ai_services] vllm_api_key_file` names,
and the model server wrapper passes it to `vllm serve --api-key`.
With an empty `vllm_api_key_file`, `./deploy` writes a new key to `ai_services/gpu-api-key`
once. The GPU host and the main host need the same key file, so copy it to the other host,
or name one shared file on both hosts. The main side mounts the file and sends the key.
A cluster installation shows its key on the operator portal. A Compose GPU host that serves
the cluster needs that key in its key file.

### Requests

The server parses reasoning and tool calls with the `qwen4` parsers. A request can send
`chat_template_kwargs` with `enable_thinking` false to turn thinking off. Qwen4 accepts the
reasoning efforts `xhigh`, `high`, `low` and `off`, and uses `high` when a request sends none.
It refuses `enable_thinking` false together with any effort except `off`, so the server sets
no default effort. `LLM_SEND_TEMPERATURE = false`, which [deploy.py](../deploy.py) always renders, makes the
agents, their compaction summary and the title call leave `temperature` out. The server then
applies the sampling values of the checkpoint's `generation_config.json`: temperature 1.0,
top_k 20 and top_p 0.95. The model reads images.

### Token streaming

`LLM_STREAMING=true` is the default of the research agents. An earlier vLLM sent streamed
tool-call deltas with no `arguments`, and the agent then made no tool call.
[research_agent/agent.py](../main_services/agents/research_agent/research_agent/agent.py) keeps the `disable_streaming` workaround and its comment. The
symptom to look for is an agent that answers with no tool calls.

### Serve one model on two Sparks

Set `llm_distributed = true` in the AI services section on the main host and both Sparks.
Set `llm_rank_addresses` to the head and worker addresses on the direct RoCE link, in that order.
Restrict distributed traffic to the trusted peers. Use each Spark's private API interface for `bind_ip`.
Set `host` to the head's API address on all three hosts.
Keep a local copy of the checkpoint on each Spark. Each rank reads its n-gram rows from it.
Start both AI deployments together. Each rank waits for its peer.
The head serves the authenticated API. Both ranks use the head's health endpoint.

Each rank defaults to 58 GiB of FP8 KV. Set `llm_kv_cache_bytes_per_gpu` to override this capacity.
An empty main-service `chat_model_concurrency` selects 32 slots in distributed mode and 16 on
one GPU. An explicit setting takes precedence. The engine admits 32 sequences across both ranks.
