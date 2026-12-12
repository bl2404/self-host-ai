# Requirements
- one-click pod on/off
- no charge / little charge when gpu pod is not running
- llm can be used in vscode github copilot
- llm can be used as a chat via open-webUI


# Diagram 
```
Client (Mobile / Browser / vscode agent) -> Cloudflare tunnel -> Local Fedora Server -> runpod pod

```

# To do
- [x] api cerating, starting, stoping container
- [x] startup script for newly started pod
- [x] script for local ssh tunnel for copilot
- [x] integration to vscode
- [x] upgrade qwen to 32b
- [x] poll until ollama responsive
- [x] frontend
- [ ] choose good model
- [ ] ensure warmup time is low
- [ ] ensure it works fast
- [ ] speedup deployment time
- [ ] no activity auto-off
- [ ] integration to alabamalab compose


https://chatgpt.com/c/6aca3f7b-8ef0-83eb-a099-c65d5b29bbc3


# gpu pod
Configure the pod with these environment variables and settings:

- `OLLAMA_MODEL=qwen3:8b`
- `OLLAMA_MODELS=/workspace/ollama` (mount a network volume at `/workspace` to
    retain models when the pod is replaced)
- `OLLAMA_HOST=127.0.0.1:11434` (the SSH tunnel reaches the pod's loopback)
- Optional: `RUNPOD_SSH_PUBLIC_KEY=<contents of ~/.ssh/runpod.pub>`
- Configure SSH access and expose its TCP port if the selected image does not
    already provide Runpod SSH access. Do not expose `11434/http`; Ollama has no
    built-in authentication and is intended to be reached through the SSH tunnel.

Set this as the container start command, replacing the placeholders with the
public repository and an immutable commit SHA:

```bash
bash -lc 'curl -fsSL https://raw.githubusercontent.com/<owner>/<repo>/<commit>/runpod/pod-startup.sh | bash'
```

The script installs Ollama if needed, adds the optional public key to
`/root/.ssh/authorized_keys`, starts Ollama, waits for its API, pulls the model,
and keeps the server running. The container image must already provide a working
SSH server if you rely on that key; adding `authorized_keys` alone does not start
or configure `sshd`. Prefer Runpod's registered SSH key support when available.

**Better long-term:** bake Ollama and this startup script into a pinned custom
Docker image, then use a network volume for `/workspace/ollama`. Downloading and
executing a mutable remote script at every boot adds a network dependency and a
supply-chain risk; pin the raw URL to a commit even for this bootstrap approach.


# local
- Generate key-pair
    `ssh-keygen -t ed25519 -C "bruleb24@gmail.com" -f ~/.ssh/runpod`

- _now setup pod_

- turn on ssh tunnl
    `ssh root@194.68.245.106 -f -N -p 22036 -i ~/.ssh/id_ed25519 -L 11434:127.0.0.1:11434`

- test
    `curl http://127.0.0.1:11434/api/tags`

- close ssh tunnel
    `pgrep -af 'ssh.*11434'`
    `kill <PID>`


# startup order
- py api receives (private, call from HA)
- py api sends start command to pod
- py api polls until pod is running
- py api creates ssh tunnel
- py api polls until model is loaded an ollama is runing (everything is ready)
- open ui is accessable because ssh tunnel is separate container and can be use by both py api and open webUI. 
- py api receives stop request
- pod stops, ssh tunnel terminates

```
I’ll sanity-check this against Runpod’s pod lifecycle guidance, then map the startup flow to your local API, pod, and tunnel responsibilities.

The key design question is whether the “pod” should report readiness back to the API or whether the local side can discover readiness itself. I’m checking Runpod’s lifecycle and networking details because that affects restart handling and whether the tunnel needs a poller.

Runpod confirms two important constraints: “pod running” is not app-ready, and public HTTP proxy URLs are unauthenticated. I’ll compare that with your current API/compose setup so the suggestions fit what you’ve already built.

One concrete integration detail surfaced: the compose file currently points Open WebUI at `127.0.0.1:11434`, which only works if the tunnel shares that exact network namespace. I’m checking the tunnel launcher before recommending whether it should live inside the UI container or beside it.

The shape is good, but I’d simplify it to **one local controller that owns the lifecycle**. The pod shouldn’t need to call back to your API: the controller already has the Runpod API key and can poll pod state, then test the actual service through the tunnel.

**Suggested flow**

1. An authenticated start request reaches the local API.
2. The API checks the desired state. If the pod is stopped, it asks Runpod to start it; if it’s already running, that’s a no-op.
3. The API waits for Runpod’s pod state, then refreshes the SSH connection details.
4. It starts or reconnects the tunnel and checks Ollama’s health endpoint through it. Report “ready” only after that check passes; a pod marked `RUNNING` isn’t necessarily serving yet.
5. On stop, stop the pod and mark the service unavailable. Make start and stop idempotent so retries are safe.

The main thing to account for is **changed SSH connection details after a reset**. `autossh` reconnects to its configured host and port, but it won’t discover a new mapping. Your current tunnel configuration is fixed in `compose.yml`; a local controller/reconciler should refresh those values and restart the tunnel when they change. The tunnel launcher already uses `autossh` and keepalives in `tunnel-entrypoint.sh`, which is a solid base.

A few important omissions to plan for:

- **Readiness and failure states:** starting, waiting for capacity, connecting, ready, stopping, and failed, with timeouts and useful logs.
- **Access control:** “simple auth” still needs to protect every lifecycle endpoint. Also, the current pod-list route in `main.py` has no caller authentication; don’t expose it publicly without a guard. Cloudflare Access or a strong bearer token would be a better boundary.
- **Idle shutdown:** stopping a pod releases GPU billing, but storage can still cost money. If you add auto-off, track in-flight requests and start the idle timer after they finish, so you don’t stop during generation.
- **Tunnel/UI separation:** your current tunnel and Open WebUI share a container, so `127.0.0.1:11434` works. If you split them into separate containers later, that address won’t; use a shared network namespace or connect to the tunnel service by name.

So: **no pod callback, no pod-side poller**. Keep the controller local, let it reconcile Runpod state and tunnel state, and treat a successful Ollama health check as the definition of ready.
```


# Pod profiles

`api/config.json` now describes named profiles instead of a single Pod. The
legacy top-level `pod` / `gpu_preferences` layout is still accepted (it loads as
a profile called `default`), so existing configs keep working.

| | `chat` | `video` |
|---|---|---|
| Pod name | `my-first-pod` | `seedvr-render` |
| Runs | Ollama, model kept resident | ComfyUI + native SeedVR2 |
| GPU rule | cheapest card with `min_vram > 32` | allowlist: 4090 / RTX PRO 4500 Blackwell / 5090 / L40S |
| Tunnel | `11434 -> 11434` | `18188 -> 8188` |
| Ready when | `/api/tags` lists a model | `/system_stats` answers |
| Cost | ~$0.34–1.50/hr, long-lived | ~$0.34–0.79/hr, delete when done |
| Lifetime | start/stop | create, run, **delete** |

Both can run at the same time: the Pod names differ, so
`_find_runpod_pod_by_name` resolves each independently and `_ssh_tunnels` holds
one process per profile.

Endpoints (all take `?profile=<name>`, defaulting to `default_profile`):

- `POST /runpod/pods`
- `POST /runpod/create-ssh-tunnel`, `POST /runpod/remove-ssh-tunnel`
- `GET /runpod/profiles` — names, Pod names and tunnel ports
- `GET /runpod/profiles/{name}/ready` — readiness **through the tunnel**

`GET/DELETE /runpod/pods/{name}` and the start/stop routes stay name-addressed
and are unchanged.

## The pinned startup script

`startup_script_url` is per profile. The Pod fetches it at boot and caches
nothing, so a profile pointing at a commit SHA keeps booting that commit.

- `chat` is pinned to a known-good commit.
- `video` points at the `feat/video-pod` branch while it is being developed.
  **Bump it to a commit SHA before merging**, or a later push silently changes
  what every new video Pod runs.

`POD_ROLE` selects the branch inside `pod-startup.sh` (`chat` | `video`);
`chat` is the default, so an unset variable keeps the old behaviour.

## Rendering a clip (v1)

The Pod is provisioned, not orchestrated. No job endpoint exists yet — the
render is driven from a terminal:

```bash
# once the video card says Ready
ssh -p <sshPort> root@<publicIp>            # key: ~/.ssh/id_ed25519
# from the client machine
rsync -avP -e "ssh -p <sshPort>" ./clip.mp4 root@<publicIp>:/workspace/in/
```

ComfyUI answers on `http://127.0.0.1:18188` through the tunnel, so a workflow
can be submitted with `curl` or the ComfyUI API instead of the browser.

## Known gaps

- **No network volume.** Terminating the video Pod discards `/workspace`, so the
  ~4 GB of SeedVR2 weights are re-downloaded on every run (about 10 minutes).
  Add a volume mounted at `/workspace` to remove that cost. It is a time
  problem, not a correctness one: clips are capped at ~5 minutes, so a failed
  run only means restarting one clip.
- **No auto-terminate.** A forgotten video Pod bills until it is deleted.
- ComfyUI is bound to `127.0.0.1` on the Pod and reached only through the SSH
  tunnel — do not add an `8188/http` port.

# Runpod API version

The bridge talks to **`api.runpod.io/v2`**. The old `rest.runpod.io/v1` host is
gone: it no longer resolves on public DNS and `api.runpod.io/v1/pods` answers
404. Everything below assumes v2.

What changed in the migration, and why the bridge keeps its own shape:

| Concern | v1 | v2 | Bridge |
|---|---|---|---|
| List pods | `GET /pods?name=` | `GET /pods` + `?limit`/`?cursor`, filter client-side | `_list_pods` walks the cursor |
| Pod fields | `publicIp`, `portMappings` | `ssh.direct.{host,port}` (list responses omit it) | `_normalize_pod` flattens back to the v1 names |
| Hourly price | `costPerHr` on the Pod | not on the Pod at all | derived from the GPU catalog cache |
| Start / stop | `POST /pods/{id}/start` | `POST /pods/{id}/action` `{"action":"start"}` | `_runpod_pod_action` |
| Delete | `DELETE /pods/{id}` | same | — |
| Image / disk / cloud | `imageName`, `containerDiskInGb`, `cloudType` | `image`, `disk`, `cloud` | translated by `_build_pod_request` |
| GPU | `gpuTypeIds: [id]`, `gpuCount` | `gpu: {id, count}` | translated |
| Start command | `dockerStartCmd: [argv]` | `entrypoint` + `cmd` | translated |
| Create response | `201` immediately | `201` Pod, or `202` QueuedPod when capacity is short | passed through |

Consequences worth knowing:

- Reading a Pod costs **two** upstream calls (list, then detail) because the
  list response does not carry the live SSH mapping. The browser polls this
  every 5 s while a Pod is coming up.
- `costPerHr` comes from a cache that is filled whenever the GPU catalog is
  read — that is, when a Pod is created. After a bridge restart, the price line
  stays hidden until the next create or a `GET /runpod/gpus/cheapest`.
- A `202` queued pod is not a running pod; the card keeps showing "Pod
  deploying" until the Pod appears in the list with a public mapping.
- `ssh.direct` can be present on a stopped Pod, so the UI treats a Pod as
  reachable only when `status == "RUNNING"`.

## GPU hosts: verify CUDA before trusting a Pod

Two RTX 4090 community machines were found with a broken `/dev/nvidia-uvm`:
`cuInit(0)` returned `999` and opening `/dev/nvidia-uvm` gave `EIO`, while
`nvidia-smi` answered normally. `torch.cuda.is_available()` was `False`. The
image is not at fault — the same image reports `True` on an L40S — so this is a
host fault, and no start command can work around it.

`pod-startup.sh` now preflights CUDA and exits within seconds with the reason in
the Pod log instead of spending ~15 minutes cloning and downloading first. A Pod
that logs `FATAL: CUDA is not usable` must be **terminated and recreated**; it
will not recover on restart.

The video profile is pinned to `NVIDIA L40S` until each other GPU class is
verified. To verify one, create a probe Pod and ask it directly:

```bash
# create with entrypoint ["sleep"], cmd ["infinity"] (see the API notes above)
curl -s -X POST -H "Authorization: Bearer $KEY" -H 'Content-Type: application/json' \
  -d '{"command":["python3","-c","import torch;print(torch.cuda.is_available(),torch.cuda.get_device_name(0) if torch.cuda.is_available() else None)"],"timeoutSeconds":20}' \
  "https://api.runpod.io/v2/pods/$POD_ID/exec"
```

## Tunnels must be verified, not remembered

`autossh` reconnects to the address it was started with; it cannot discover a new
Pod mapping. A Pod that is recreated out of band therefore leaves a helper that
stays alive forever while forwarding nothing — and "process is running" was the
old definition of a healthy tunnel.

Both ends now check for an actual forward:

- `POST /runpod/create-ssh-tunnel` probes the local port. A helper that is alive
  but not listening is torn down and reconnected with the current Pod details.
- `GET /runpod/profiles/{p}/ready` reports `SSH tunnel is not connected` when the
  port is dead, even if the helper process is still running.
- The page re-posts the tunnel while it waits: when readiness says the tunnel is
  gone, and every sixth poll regardless.

`127.0.0.1:18188` is published by `compose.yml`, so ComfyUI is reachable from the
host through the tunnel, not only from inside the API container.
