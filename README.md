# Project Analysis: `proxmox-server` (Smith Node with 32 Cores)

IaC for a 14-VM home lab on Proxmox VE: **Terraform** (bpg/proxmox + ansible provider actions) defines the VMs and triggers deployment; **Ansible** playbooks (one per module) install and configure each service; a **Makefile** mirrors the Ansible side for day-2 runs.

## 1. VM inventory

| ID  | Name          | vCPU / RAM     | Role |
|-----|---------------|----------------|------|
| 220 | dns           | 1 / 2 GB       | dnsmasq (`*.lan`) + Unbound (DoT to Cloudflare 1.1.1.1/1.0.0.1:853) |
| 202 | nginx         | 4 / 4 GB       | TLS edge (local CA), reverse proxy, lua body capture |
| 201 | elk           | 2 / 6 GB       | OpenSearch 2.x + Dashboards (no auth, trusted LAN) |
| 200 | monitoring    | 2 / 4 GB       | Prometheus 3.14 + Grafana + blackbox exporter |
| 100 | llm           | 16 / 128 GB    | 2× RTX 3090 NVLink passthrough; llama.cpp CUDA chat on the GPUs, embed/STT/TTS/docling on CPU. 100 GB boot + 500 GB data virtio |
| 104 | postgres      | 8 / 16 GB      | PostgreSQL, `sysv` DSM (26.04 /dev/shm trap), 3 DBs from `database.yaml` |
| 101 | jenkins       | 2 / 8 GB       | Controller, JCasC, ~40 plugins, HTTP :8080 |
| 102 | jenkins-agent | 4 / 8 GB       | Java 21 + git + docker; SSH agent |
| 105 | taiga         | 2 / 4 GB       | Native Taiga 6.10 (back/async/protected/events/static) + local RabbitMQ |
| 103 | open-webui    | 2 / 8 GB       | uv venv (CPython 3.11), :8080, + 4 GiB swapfile (the app was OOM-killed at 4 GB); points at `code-assistent.llm.lan/v1` |
| 106 | git           | 1 / 2 GB       | Gitea — static binary + SQLite |
| 107 | qdrant        | 2 / 4 GB       | Qdrant vector store, REST :6333 behind an API key |
| 108 | langflow      | 2 / 4 GB       | Langflow visual agent/flow builder, :7860 |
| 109 | devbox        | 16 / 16 GB     | Dev workstation: C/C++, Rust, uv + Python, nvm + Node. SSH only, no vhost |

Total: **64 vCPU / 214 GB** across 14 VMs — sizing lives in root `variables.tf` defaults (tfvars carries no sizing).

## 2. Architecture & data flows

### Requests

Client → `*.lan` (dnsmasq, 37 static records) → nginx :443 (10-year local CA at `/etc/lan-ca`, 730-day SAN leaf covering 20 `.lan` names, daily renew timer) → backends. Nineteen service vhosts:

- `app.open-webui.lan` → open-webui :8080 (`client_max_body_size 20M` — no http-context default is set, so without it nginx's built-in 1M would 413 document uploads)
- `code-assistent.llm.lan` → llm :8001, the single chat shard (`proxy_buffering off`, lua body capture → `llm-request-body-*` / `llm-response-body-*`)
- `stt.llm.lan` / `stt-de.llm.lan` → whisper-server :8085 / :8089; `tts.llm.lan`, `tts-de-martin.llm.lan`, `tts-de-victoria.llm.lan` → Kokoro :8086 / :8087 / :8088; `embed.llm.lan` → llama-embed :8005
- `docling.llm.lan` → docling-serve :5001 (100M body; 3600 s timeouts because CPU OCR over a large scan is slow on a synchronous convert)
- `app.langflow.lan` → langflow :7860 (1024M body limit, `proxy_buffering off` so node-execution messages stream)
- `app.jenkins.lan` → jenkins :8080 (3600 s proxy timeouts)
- `app.taiga.lan` → taiga :8080 (front/static), :8000 (api/admin), :8003 (media), :8888 (events/SSE with 7-day timeouts); `/_protected/` resolves via X-Accel-Redirect to the in-VM static server
- `app.git.lan` → gitea :3000, `app.qdrant.lan` → qdrant :6333
- `deepseek.llm.lan` → api.deepseek.com (TLS upstream, body capture)
- `app.kibana.lan` / `app.elk.lan` → dashboards :5601, `app.elastic.lan` → opensearch :9200, `app.grafana.lan` → :3000, `app.prometheus.lan` → :9090
- default server 301s to https; HSTS enabled

### LLM inference

**2× RTX 3090 (24 GB each) bridged with NVLink**, passed through as four hostpci entries (GPU + audio function per card), driven through CUDA. One `llama-server-8001.service`: Qwen4-35B-A3B Q4 + mmproj + MTP draft, ctx 800000, `-np 2 --tensor-split 50,50` — a single server spanning both cards, not per-GPU shards. `nvidia-gpu-profile.service` turns on persistence mode at boot, ordered before the servers.

Ports 8002–8004 and the old `app.llm.lan` round-robin pool were retired 2026-09-13; the playbook stops, disables and deletes those units so a stale `llm_pool` upstream cannot break `nginx -t`.

Everything else on the VM is CPU-only and never competes for VRAM:

| Service | Port | Notes |
|---|---|---|
| llama-embed | 8005 | Qwen3-Embedding-0.6B GGUF, `--embedding`, build-cpu, 1024-dim. Separate instance because `--embedding` restricts a llama-server to that one use |
| whisper-server / `-de` | 8085 / 8089 | large-v3-turbo, build-cpu, pinned `-l en` / `-l de` — the endpoint *is* the language switch, since Open WebUI sends no per-request language |
| kokoro / `-de-martin` / `-de-victoria` | 8086 / 8087 / 8088 | Kokoro-FastAPI on CPU torch. German runs a second checkout carrying the `kokoro` + `misaki[de]` forks (base Kokoro has no `lang_code 'd'`) |
| docling-serve | 5001 | `docling.llm.lan`. docling-serve in its own uv venv, **CPU torch on purpose** — PyPI's default Linux torch wheel is the CUDA build and would claim VRAM the LLM needs. `DOCLING_SERVE_ARTIFACTS_PATH` stays unset: pointing it at a directory makes docling-serve demand pre-downloaded weights and exit at boot when any are missing, so the weights live in the standard caches under `$HOME` instead. `UVICORN_WORKERS=1`: the local orchestrator keeps its task list per worker, so a second worker loses tasks. This is the engine behind Open WebUI's Docling content extraction, which is what makes scanned PDFs indexable |

### Logs

- llama-server logs — **local only** (14-day logrotate on the LLM VM). Shipping to OpenSearch `llm-logs-*`
- nginx access (JSON `json_analytics` format) → Fluent Bit (nginx VM) → `nginx-access-*` (14d ISM)
- LLM request/response bodies
- ISM retention: 14d on `nginx-access-*` (matching 14-day logrotate on the LLM VM and Fluent Bit rotated-file exclusion), 90d on `llm-request-body-*` / `llm-response-body-*`
- Fluent Bit replaced Filebeat because Beats ≥7.13's unconditional `GET /_license` probe breaks against OpenSearch
- Five saved-object dashboards imported into Dashboards
- LLM body log browsing

### Metrics

- node_exporter 1.12.1 on all 13 VMs that run it (as `nobody`, :9100) — monitoring is the scraper, not a target
- `gpu-metrics.py` on LLM VM (15 s systemd timer, `nvidia-smi` → textfile: util, VRAM, temp, power, clocks, PCIe, NVLink)
- `unbound-metrics.py` on dns VM (15 s timer, `unbound-control` unix socket)
- postgres_exporter 0.20.1 (:9187), Jenkins prometheus plugin (:8080/prometheus/)
- blackbox probes from monitoring VM: open-webui:8080, elk:9200+5601, nginx:80, taiga:8080 (front/static — was 9000, a dead port, fixed 2026-09-09), plus UDP dns probe of dnsmasq :53
- Prometheus 3.14 (30 d retention) → Grafana with 3 dashboards; native `grafana-opensearch-datasource` plugin (stock elasticsearch datasource returns empty frames against OpenSearch)

## 3. Deployment — two parallel paths

1. **Terraform:** `terraform apply` creates/updates VMs, then runs each module's playbook via `action "ansible_playbook_run"` (`on_failure = halt`). Ordering: every module `depends_on` dns; taiga additionally depends on postgres.
2. **Makefile:** `deploy-all` runs the same playbooks in a fixed order — dns → llm → elk → postgres → git → jenkins → devbox → taiga → jenkins-agent → qdrant → nginx → langflow → open-webui → monitoring → exporters — pulling values from `proxmox.tfvars` via a `tfvar` grep function. `deploy-exporters` loops the 13 host groups running `exporters.yml` per host; it is the last step of `deploy-all` so a VM recreated by a stack change never comes back up unmonitored.

Playbooks double as the **update mechanism** — notably taiga: re-clone pinned tags (back 6.10.2 / protected 6.10.1 / events 6.10.0 / front-dist 6.10.3), reinstall deps, restart all 5 services on every run.

**Cloud-init immutability trap:** PVE can't update seed ISOs — any `cloud-init.yaml` edit forces full VM recreation. The jenkins module even documents "change hostname in the playbook," yet the playbook still sets the hostname (harmless redundancy, elk too).

**vCPU/RAM changes are not hot-plugged:** editing `llm_cpu_cores` / `*_memory_mb` in `variables.tf` and applying updates the PVE config, but the running guest keeps the old sizing until it reboots. The `after_update` action trigger fires the playbook against the *old* values in that window, so reboot the VM after applying a sizing change.

## 4. Secrets handling

- tokens delivered via `proxmox.tfvars`; declared in root `variables.tf`
- Delivery: `--extra-vars` on the Ansible command line (visible in `ps` while a play runs) — via both paths. The Makefile marks the secret-carrying targets `.SILENT` so `make` does not echo the recipe, but the values are still in `/proc/<pid>/cmdline` for the duration of a deploy.