# GPU tier compose overlays

One overlay per service in the standalone GPU tier. [deploy.py](../../deploy.py) selects them from
`hoover4.ini`; they are never run by hand with a bare `up -d`.

| file | service |
|---|---|
| [ai-server.yaml](ai-server.yaml) | embeddings, reranking and NER |
| [easyocr.yaml](easyocr.yaml) | GPU OCR |
| [vllm.yaml](vllm.yaml) | the language model, Qwen4 on vLLM |
| [ai-server-after-llm.yaml](ai-server-after-llm.yaml) | `hoover4-ai-server` waits for the healthy model server |
| [easyocr-after-llm.yaml](easyocr-after-llm.yaml) | `hoover4-easyocr-gpu` waits for the healthy model server |
| [balancer.yaml](balancer.yaml) | `hoover4-ai-balancer`, the proxy of the AI server and EasyOCR, on the host network |

`ai-server.yaml` and `easyocr.yaml` publish the backend ports. `balancer.yaml` mounts
`ai_services/ai-balancer.conf`, which [deploy.py](../../deploy.py) renders, and listens on the
service ports. See [the tier Readme](../README.md#the-proxy-of-the-ai-server-and-easyocr).

Relative paths in these files resolve against the **project directory** (the first compose
file's directory) not against the overlay's own location. Render the merged configuration
and read the absolute paths whenever an overlay is added or moved.

A service whose build context does not exist takes the whole tier down, because compose
builds everything before starting anything. Disabling a service in the configuration is the
way to skip it.
