# Compose parity of the cluster render

This table names every service of the Compose files and its form in the cluster.
[manifests.py](hoover/manifests.py) holds the same classification in `SERVICES`.
The render suite compares the two, and it compares both with the Compose files of both sides.
A Compose service without a row stops the render with an error that names the service and its file.

The render has two store layouts. The zone state sets the layout of each Hoover installation.
See [the k3s Readme](Readme.md) for the zone state.

- The local layout runs the Compose stores, and Temporal on Cassandra and Elasticsearch, in the Hoover namespace on
  claims of one node, as Compose runs them.
- The site layout (column "Zone layout") uses the shared ClickHouse, Garage, Manticore and Temporal of the site
  ([hoover/stores/shared.py](hoover/stores/shared.py), [hoover/stores/temporal.py](hoover/stores/temporal.py)), and
  the processing pools of the site ([hoover/pools.py](hoover/pools.py)).

## Services

| Service | Role | Compose file | Local layout | Zone layout | Notes |
|---|---|---|---|---|---|
| `hoover4-website` | app | `docker-compose.yaml`, `website-release.yaml` | Deployment `hoover-website` | Deployment `hoover-website` | Release image, `/app/server`. oauth2-proxy sends the browser requests with the proxy secret. The workers, the collections server and the research agents call the agent API at `AGENT_API_BASE_URL`, which the render sets to `http://hoover-website:8080`. Upload space on the claim `upload-tmp`. |
| `hoover4-worker` | app | `docker-compose.yaml` | StatefulSet `hoover-workers` on the node of the store claims, and Deployment `hoover-singletons` | Deployment `hoover-workers` spread over the nodes, and Deployment `hoover-singletons` | Plan files on one claim for each worker pod in the local layout. `hoover-singletons` runs the migrations, the index planner, the email graph and the chat worker once. |
| `hoover4-ops` | app | `docker-compose.yaml` | Deployment `hoover-operations` with `/backups` and the store claims | Deployment `hoover-operations` with `/backups` | The zone layout has no `/stores` mounts. The site layout writes the ClickHouse part of a collection export into the bucket `<zone>-exports`, and the schema proxy reads and writes the Manticore part. |
| `hoover4-pdf-search` | app | `docker-compose.yaml` | Deployment and Service on port 13500 | ExternalName to the pool of the site in `hoover-pools` | |
| `hoover4-tika` | app | `tika.yaml` | Deployment, ConfigMap `tika-config` | ExternalName to the pool of the site in `hoover-pools`, which has the ConfigMap | The tika configuration comes from deploy.py. |
| `hoover4-regex-entity-scanner` | app | `regex-entity-scanner.yaml` | Deployment | ExternalName to the pool of the site in `hoover-pools` | |
| `hoover4-tesseract-cpu` | app | `tesseract-cpu.yaml` | Deployment when `tesseract_cpu_enabled` | ExternalName to the pool of the site in `hoover-pools` when `tesseract_cpu_enabled` | |
| `hoover4-ocr-pdf` | app | `ocr-pdf.yaml` | Deployment when `ocr_pdf_enabled` | ExternalName to the pool of the site in `hoover-pools` when `ocr_pdf_enabled` | The pool holds no object store key. The workers send the source and write the answer (`OCR_PDF_TRANSFER=inline`). |
| `hoover4-clamav` | app | `clamav.yaml` | Deployment on a public node when `clamav_enabled` | ExternalName to the pool of the site in `hoover-pools`, on a public node, when `clamav_enabled` | It loads its signatures from the internet. |
| `hoover4-mcp-collections` | app | `agents.yaml` | Deployment | Same | The shared secret comes from the Secret `hoover-runtime`. |
| `hoover4-mcp-todo` | app | `agents.yaml` | Deployment | Same | Same as above. |
| `hoover4-mcp-whois` | app | `internet-tools.yaml` | Deployment on a public node when `internet_tools_enabled` | Same | |
| `hoover4-mcp-metasearch` | app | `internet-tools.yaml` | Deployment on a public node when `internet_tools_enabled` | Same | |
| `hoover4-mcp-browser` | app | `internet-tools.yaml` | Deployment on a public node when `internet_tools_enabled` | Same | Memory `/dev/shm` of 2 GiB. It reaches ClickHouse and Garage only. |
| `hoover4-web-tor` | app | `web-tor.yaml` | Deployment on a public node when both internet switches are on | Same | Read-only root file system, memory `/tmp`. |
| `hoover4-internal-search-agent` | app | `research-agents.yaml` | Deployment when the model server is on | Same | |
| `hoover4-full-research-agent` | app | `research-agents.yaml` | Deployment when the model server is on | Same | |
| `clickhouse` | store | `docker-compose.yaml` | StatefulSet on the claim `clickhouse-data`, with `ops-backups` | ExternalName to the ClickHouse of the site, which writes a collection export into the bucket `<zone>-exports` with the zone key | The users override and the rendered server override are a ConfigMap. |
| `manticore` | store | `docker-compose.yaml` | StatefulSet on the claim `manticore-data` | ExternalName to the Manticore of the site, with a read, a write and a schema user for each zone and the schema proxy `manticore-schema`. The collection export and restore read and write the table files through the file service of the text daemon pod, where Compose mounts the data folder in the operations worker | An init container seeds `auth.json` as deploy.py does. |
| `manticore-vectors` | store | `docker-compose.yaml` | StatefulSet on the claim `manticore-vectors-data` | ExternalName to the Manticore vectors daemon of the site | Same as above. |
| `garage` | store | `docker-compose.yaml` | StatefulSet on the claims `garage-meta` and `garage-data` | ExternalName to the Garage of the site, which keeps one copy of each object | `garage.toml` is a ConfigMap. |
| `zookeeper` | store | `docker-compose.yaml` | StatefulSet without a claim | Not rendered | The ClickHouse override names it. The zone ClickHouse has its own configuration. |
| `garage-init` | store-init | `docker-compose.yaml` | Job for each source revision | setup.py creates the buckets and keys | The capacity follows the size of the claim `garage-data`. |
| `temporal` | temporal | `docker-compose.yaml` | Deployment on Cassandra and Elasticsearch | Not rendered. The ExternalName Service `temporal` names the Temporal of the site, and the zone uses its own namespace and key. | The dynamic configuration is a ConfigMap. In the local layout a Job sets the retention of the namespace `default`. |
| `temporal-cassandra` | temporal-store | `docker-compose.yaml` | StatefulSet on the claim `temporal-cassandra` | Not rendered. The site runs one Cassandra cluster for its Temporal, with one copy of each row. | Same image as Compose. |
| `temporal-elasticsearch` | temporal-store | `docker-compose.yaml` | StatefulSet on the claim `temporal-elasticsearch` | Not rendered. The site runs one OpenSearch cluster for the Temporal visibility index, without replica shards. | Same image as Compose. |
| `temporal-ui` | ui | `docker-compose.yaml` | Deployment and Service, no ingress | Not rendered | The development relay of a later stage makes the interfaces reachable. |
| `clickhouse-monitoring` | ui | `docker-compose.yaml` | Deployment on the claim `clickhouse-monitoring` | Not rendered | The zone layout has no operator user of its stores. |
| `ch-ui` | ui | `docker-compose.yaml` | Deployment and Service, no ingress | Not rendered | Same as above. |
| `hoover4-vllm` | gpu | `ai_services/compose/vllm.yaml` | Forwarder `gpu`, port 21960 | Same | The shared GPU pool serves it. The pool checks the key of the model server. |
| `hoover4-ai-server` | gpu | `ai_services/compose/ai-server.yaml` | Forwarder `gpu`, port 21961 | Same | NER, embeddings and reranking. |
| `hoover4-easyocr-gpu` | gpu | `ai_services/compose/easyocr.yaml` | Forwarder `gpu`, port 21962 | Same | |
| `hoover4-ai-balancer` | excluded | `ai_services/compose/balancer.yaml` | Not rendered | Not rendered | The gateway of each GPU node serves the ports of the shared GPU pool. |
| `redis` | excluded | `docker-compose.yaml` | Not rendered | Not rendered | No Hoover service connects to Redis. |
| `hoover4-processing-pdf-to-html` | excluded | `docker-compose.yaml` | Not rendered | Not rendered | No Hoover service calls it. The website names its address only. |
| `hoover4-development-auth-backdoor` | excluded | `development-auth-backdoor.yaml` | Not rendered | Not rendered | oauth2-proxy with Keycloak signs in every user. |

The removed services `hoover4-ner-spacy` and `serena` have no form in the cluster. The backend ports of the AI server and EasyOCR behind `hoover4-ai-balancer` have no form in the cluster.

## Volume folders

Each folder of `[storage] volumes_path` in deploy.py has one form in the cluster.
The operator settings `volume.<claim>` hold the claim sizes.

| Folder | Compose use | Cluster form |
|---|---|---|
| `clickhouse_data` | ClickHouse data, read by the operations worker | Claim `clickhouse-data` in the local layout |
| `clickhouse_monitoring` | Data of `clickhouse-monitoring` | Claim `clickhouse-monitoring` in the local layout |
| `manticore_data_v14` | Manticore data, read and restored by the operations worker | Claim `manticore-data` in the local layout |
| `manticore_vectors_data_v14` | Manticore vectors data | Claim `manticore-vectors-data` in the local layout |
| `temporal_cassandra` | Temporal history | Claim `temporal-cassandra` with the `cassandra` backend |
| `temporal_elasticsearch` | Temporal visibility | Claim `temporal-elasticsearch` with the `cassandra` backend |
| `garage_meta` | Garage metadata and node key | Claim `garage-meta` in the local layout |
| `garage_data` | Garage blocks | Claim `garage-data` in the local layout |
| `ops_backups` | Backup root of the operations worker and ClickHouse | Claim `ops-backups` |
| `hoover4-website-target` | Build folder of the development website | Not rendered. The release image holds the server. |
| `worker_temp_files` | Plan files of the worker | Claim of each worker pod in the local layout, emptyDir in the zone layout |
| `easyocr_models_cache` | EasyOCR models of the worker, and of the GPU side | emptyDir, a cache |
| `hoover4-upload-tmp` | Upload space of the website | Claim `upload-tmp` |
| `ai_models_cache` | Models of the GPU AI server | GPU pool |
| `qwen4_hf` | Checkpoint of the model server | GPU pool |
| `qwen4_cache` | Compile caches of the model server | GPU pool |

## Other mounts

| Compose mount | Cluster form |
|---|---|
| `[dataset_mount.<name>]` | `/data/<name>`: the claims `dataset-testdata` and `dataset-uploads` on a single-node site, else NFS folders of the data node. The Compose import copies a dataset folder into its claim and moves the dataset rows from the Compose container path to `/data/<name>`. |
| `chat_control_dir` at `/control` | Left out. A cluster installation has no chat control folder. |
| Key files below `/run/secrets` | Items of the Secret `hoover-runtime` |
| Source folders of a built service | Left out. The image of the same commit holds them. |
| `/mirror/processing-tasks`, `/mirror/website-backend-src` | ConfigMap `mirror` with the three files that the services read |
