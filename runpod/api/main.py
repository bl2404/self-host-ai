import json
import os
import shlex
import socket
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal
from urllib.parse import quote, urlsplit

import httpx
from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse

RUNPOD_API_URL = "https://api.runpod.io/v2"
RUNPOD_OPENAPI_URL = f"{RUNPOD_API_URL}/openapi.json"
RUNPOD_PODS_URL = f"{RUNPOD_API_URL}/pods"
RUNPOD_GPU_CATALOG_URL = f"{RUNPOD_API_URL}/catalog/gpus"
CONFIG_FILE = Path(__file__).with_name("config.json")
RUNPOD_API_KEY_FILE = Path(
    os.environ.get(
        "RUNPOD_API_KEY_FILE", Path(__file__).with_name("runpod_api_key.txt")
    )
)
RUNPOD_SSH_PUBLIC_KEY_FILE = (
    Path(os.environ["RUNPOD_SSH_PUBLIC_KEY_FILE"])
    if os.environ.get("RUNPOD_SSH_PUBLIC_KEY_FILE")
    else None
)

app = FastAPI(title="Runpod API bridge")
_ssh_tunnels: dict[str, subprocess.Popen] = {}
SSH_TUNNEL_START_TIMEOUT_SECONDS = 10

DEFAULT_LOCAL_PORT = 11434
DEFAULT_REMOTE_PORT = 11434


def _local_port_is_open(port: int) -> bool:
    """True when something is actually accepting connections on the port."""
    try:
        with socket.create_connection(("127.0.0.1", port), timeout=0.5):
            return True
    except OSError:
        return False


@dataclass(frozen=True)
class PodProfile:
    """One named Pod definition: what to create it from and how to reach it."""

    name: str
    pod_config: dict[str, Any]
    gpu_preferences: dict[str, Any]
    startup_script_url: str
    tunnel_local_port: int = DEFAULT_LOCAL_PORT
    tunnel_remote_port: int = DEFAULT_REMOTE_PORT
    readiness_url: str | None = None
    readiness_list_key: str | None = None


def _get_runpod_api_key() -> str:
    try:
        api_key = RUNPOD_API_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail="Runpod API key is not configured"
        ) from exc

    if not api_key:
        raise HTTPException(status_code=503, detail="Runpod API key is not configured")

    return api_key


def _get_runpod_ssh_public_key() -> str | None:
    if RUNPOD_SSH_PUBLIC_KEY_FILE is None:
        return None

    try:
        public_key = RUNPOD_SSH_PUBLIC_KEY_FILE.read_text(encoding="utf-8").strip()
    except OSError as exc:
        raise HTTPException(
            status_code=503, detail="Runpod SSH public key is not configured"
        ) from exc

    key_parts = public_key.split()
    if len(key_parts) < 2 or not key_parts[0].startswith(("ssh-", "ecdsa-")):
        raise HTTPException(status_code=503, detail="Runpod SSH public key is invalid")

    return public_key


def _proxy_response(upstream: httpx.Response) -> Response:
    return Response(
        content=upstream.content,
        status_code=upstream.status_code,
        headers={
            "content-type": upstream.headers.get("content-type", "application/json")
        },
    )


def _validated_startup_url(value: Any) -> str:
    if not isinstance(value, str):
        raise HTTPException(status_code=500, detail="Pod startup script URL is invalid")

    parsed_startup_url = urlsplit(value)
    if (
        parsed_startup_url.scheme != "https"
        or not parsed_startup_url.netloc
        or any(
            placeholder in parsed_startup_url.path.split("/")
            for placeholder in ("OWNER", "REPOSITORY", "COMMIT")
        )
    ):
        raise HTTPException(status_code=500, detail="Pod startup script URL is invalid")

    return value


def _port_from(value: Any, fallback: int) -> int:
    if value is None:
        return fallback
    if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 65535:
        raise HTTPException(
            status_code=500, detail="Pod profile tunnel port is invalid"
        )
    return value


def _read_config() -> dict[str, Any]:
    try:
        config = json.loads(CONFIG_FILE.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise HTTPException(
            status_code=500, detail="Application config is unavailable"
        ) from exc

    if not isinstance(config, dict):
        raise HTTPException(status_code=500, detail="Application config is invalid")

    return config


def _profile_entries(config: dict[str, Any]) -> dict[str, Any]:
    """Returns the profile map, accepting the legacy single-Pod layout as-is."""
    profiles = config.get("profiles")
    if profiles is not None:
        if not isinstance(profiles, dict) or not profiles:
            raise HTTPException(status_code=500, detail="Application config is invalid")
        return profiles

    # Legacy layout: one Pod at the top level, named "default".
    name = config.get("default_profile") or "default"
    if not isinstance(name, str) or not name:
        raise HTTPException(status_code=500, detail="Application config is invalid")
    return {name: config}


def _resolve_profile_name(config: dict[str, Any], profile: str | None) -> str:
    entries = _profile_entries(config)
    if profile is not None:
        if profile not in entries:
            raise HTTPException(status_code=404, detail="Unknown Pod profile")
        return profile

    default = config.get("default_profile")
    if isinstance(default, str) and default in entries:
        return default

    return next(iter(entries))


def _load_app_config(profile: str | None = None) -> PodProfile:
    config = _read_config()
    entries = _profile_entries(config)
    name = _resolve_profile_name(config, profile)
    entry = entries.get(name)

    if not isinstance(entry, dict):
        raise HTTPException(status_code=500, detail="Application config is invalid")

    pod_config = entry.get("pod")
    gpu_preferences = entry.get("gpu_preferences", {})
    tunnel = entry.get("tunnel", {})
    readiness = entry.get("readiness", {})
    startup_script_url = entry.get(
        "startup_script_url", config.get("pod_startup_script_url")
    )

    if not isinstance(pod_config, dict) or not isinstance(gpu_preferences, dict):
        raise HTTPException(status_code=500, detail="Application config is invalid")
    if not isinstance(tunnel, dict) or not isinstance(readiness, dict):
        raise HTTPException(status_code=500, detail="Application config is invalid")

    readiness_url = readiness.get("url")
    readiness_list_key = readiness.get("json_list_key")

    return PodProfile(
        name=name,
        pod_config=pod_config.copy(),
        gpu_preferences=gpu_preferences,
        startup_script_url=_validated_startup_url(startup_script_url),
        tunnel_local_port=_port_from(tunnel.get("local_port"), DEFAULT_LOCAL_PORT),
        tunnel_remote_port=_port_from(tunnel.get("remote_port"), DEFAULT_REMOTE_PORT),
        readiness_url=readiness_url if isinstance(readiness_url, str) else None,
        readiness_list_key=(
            readiness_list_key if isinstance(readiness_list_key, str) else None
        ),
    )


def _pod_start_shell_command(script_url: str) -> str:
    return (
        "set -euo pipefail; "
        f"curl -fsSL {shlex.quote(script_url)} -o /tmp/pod-startup.sh; "
        "chmod 0700 /tmp/pod-startup.sh; "
        "exec bash /tmp/pod-startup.sh"
    )


# Fields the v2 CreatePodRequest understands. Everything else in a profile's
# `pod` block is either a v1 alias (translated below) or belongs to the bridge.
V2_POD_FIELDS = frozenset(
    {
        "name",
        "image",
        "cloud",
        "disk",
        "env",
        "ports",
        "gpu",
        "cpu",
        "args",
        "mounts",
        "dataCenterIds",
        "globalNetworking",
        "startJupyter",
        "startSsh",
        "templateId",
    }
)


def _build_pod_request(pod_config: dict[str, Any], script_url: str) -> dict[str, Any]:
    """Translates a profile's Pod config (v1-style keys included) into v2."""
    request = {k: v for k, v in pod_config.items() if k in V2_POD_FIELDS}

    if "imageName" in pod_config and "image" not in request:
        request["image"] = pod_config["imageName"]
    if "containerDiskInGb" in pod_config and "disk" not in request:
        request["disk"] = pod_config["containerDiskInGb"]
    if "cloudType" in pod_config and "cloud" not in request:
        request["cloud"] = pod_config["cloudType"]

    gpu_ids = pod_config.get("gpuTypeIds")
    if isinstance(gpu_ids, list) and gpu_ids and "gpu" not in request:
        request["gpu"] = {
            "id": gpu_ids[0],
            "count": pod_config.get("gpuCount", 1),
        }

    # v1's dockerStartCmd becomes v2's exec-form entrypoint + cmd.
    request["entrypoint"] = ["bash", "-lc"]
    request["cmd"] = [_pod_start_shell_command(script_url)]
    return request


def _list_pods(headers: dict[str, str]) -> list[dict[str, Any]] | Response:
    pods: list[dict[str, Any]] = []
    cursor: str | None = None

    for _ in range(20):
        params: dict[str, Any] = {"limit": 1000}
        if cursor:
            params["cursor"] = cursor
        try:
            upstream = httpx.get(
                RUNPOD_PODS_URL, headers=headers, params=params, timeout=10.0
            )
        except httpx.RequestError as exc:
            raise HTTPException(
                status_code=502, detail="Could not connect to the Runpod API"
            ) from exc

        if not 200 <= upstream.status_code < 300:
            return _proxy_response(upstream)

        try:
            body = upstream.json()
        except ValueError as exc:
            raise HTTPException(
                status_code=502, detail="Runpod API returned an invalid pod list"
            ) from exc

        if not isinstance(body, dict) or not isinstance(body.get("pods"), list):
            raise HTTPException(
                status_code=502, detail="Runpod API returned an invalid pod list"
            )

        pods.extend(pod for pod in body["pods"] if isinstance(pod, dict))

        pagination = body.get("pagination")
        if not isinstance(pagination, dict) or not pagination.get("hasNextPage"):
            break
        cursor = pagination.get("nextCursor")
        if not isinstance(cursor, str) or not cursor:
            break

    return pods


def _fetch_pod(headers: dict[str, str], pod_id: str) -> dict[str, Any] | Response:
    try:
        upstream = httpx.get(
            f"{RUNPOD_PODS_URL}/{quote(pod_id, safe='')}",
            headers=headers,
            timeout=10.0,
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502, detail="Could not connect to the Runpod API"
        ) from exc

    if not 200 <= upstream.status_code < 300:
        return _proxy_response(upstream)

    try:
        body = upstream.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=502, detail="Runpod API returned an invalid pod"
        ) from exc

    if not isinstance(body, dict) or not isinstance(body.get("id"), str):
        raise HTTPException(
            status_code=502, detail="Runpod API returned an invalid pod"
        )

    return body


# Filled by _fetch_gpu_catalog; the per-Pod hourly price is derived from here so
# that reading a Pod costs no extra upstream call.
_GPU_PRICES: dict[str, dict[str, float]] = {}


def _remember_gpu_prices(catalog: dict[str, Any]) -> None:
    for gpu in catalog.get("gpus", []):
        if not isinstance(gpu, dict):
            continue
        gpu_id = gpu.get("id")
        prices = gpu.get("price")
        if isinstance(gpu_id, str) and isinstance(prices, dict):
            _GPU_PRICES[gpu_id] = {
                cloud: float(value)
                for cloud, value in prices.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)
            }


def _normalize_pod(pod: dict[str, Any]) -> dict[str, Any]:
    """Flattens a v2 Pod into the shape the browser already consumes.

    v2 exposes SSH as `ssh.direct` (or `runtime.ports`) instead of v1's
    `publicIp` + `portMappings`, and the hourly price has to be looked up.
    """
    ssh = pod.get("ssh") if isinstance(pod.get("ssh"), dict) else {}
    direct = ssh.get("direct") if isinstance(ssh.get("direct"), dict) else {}
    runtime = pod.get("runtime") if isinstance(pod.get("runtime"), dict) else {}

    host = direct.get("host")
    port = direct.get("port")

    if not host or not port:
        for mapping in runtime.get("ports") or []:
            if not isinstance(mapping, dict) or mapping.get("private") != 22:
                continue
            host = host or mapping.get("ip")
            port = port or mapping.get("public")
            break

    normalized: dict[str, Any] = {
        "id": pod.get("id"),
        "name": pod.get("name"),
        "status": pod.get("status"),
        "publicIp": host if isinstance(host, str) and host else None,
        "portMappings": {},
        "raw": pod,
    }

    if isinstance(port, int) and not isinstance(port, bool) and port > 0:
        normalized["portMappings"] = {"22": port}

    gpu = pod.get("gpu") if isinstance(pod.get("gpu"), dict) else {}
    cloud = pod.get("cloud")
    price = None
    if isinstance(cloud, str):
        price = _GPU_PRICES.get(gpu.get("id"), {}).get(cloud)
    if isinstance(price, (int, float)) and not isinstance(price, bool):
        normalized["costPerHr"] = price

    return normalized


def _fetch_gpu_catalog(cloud: str, count: int) -> dict[str, Any] | Response:
    try:
        upstream = httpx.get(
            RUNPOD_GPU_CATALOG_URL,
            headers={"Authorization": f"Bearer {_get_runpod_api_key()}"},
            params={
                "include": "AVAILABILITY",
                "product": "POD",
                "cloud": cloud,
                "count": count,
            },
            timeout=10.0,
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the Runpod API",
        ) from exc

    if not 200 <= upstream.status_code < 300:
        return _proxy_response(upstream)

    try:
        catalog = upstream.json()
    except ValueError as exc:
        raise HTTPException(
            status_code=502, detail="Runpod API returned an invalid GPU catalog"
        ) from exc

    if not isinstance(catalog, dict) or not isinstance(catalog.get("gpus"), list):
        raise HTTPException(
            status_code=502, detail="Runpod API returned an invalid GPU catalog"
        )

    _remember_gpu_prices(catalog)
    return catalog


def _find_cheapest_available_gpu(
    catalog: dict[str, Any],
    min_vram: int,
    cloud: str,
    max_price: float | None,
    gpu_type_ids: set[str] | None = None,
) -> dict[str, Any] | None:
    price_field = cloud.lower()
    candidates = []
    for gpu in catalog["gpus"]:
        if not isinstance(gpu, dict):
            continue

        memory = gpu.get("memory")
        availability = gpu.get("availability")
        prices = gpu.get("price")
        price = prices.get(price_field) if isinstance(prices, dict) else None
        gpu_id = gpu.get("id")
        if (
            isinstance(memory, int)
            and not isinstance(memory, bool)
            and memory > min_vram
            and availability in {"LOW", "MEDIUM", "HIGH"}
            and isinstance(price, (int, float))
            and not isinstance(price, bool)
            and (max_price is None or price <= max_price)
            and isinstance(gpu_id, str)
            and (gpu_type_ids is None or gpu_id in gpu_type_ids)
        ):
            candidates.append((price, gpu))

    if not candidates:
        return None

    return min(candidates, key=lambda candidate: candidate[0])[1]


@app.get("/runpod/openapi.json")
def get_runpod_openapi() -> Response:
    try:
        upstream = httpx.get(RUNPOD_OPENAPI_URL, timeout=10.0)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the Runpod API",
        ) from exc

    return _proxy_response(upstream)


@app.post("/runpod/create-ssh-tunnel")
def create_ssh_tunnel(profile: str | None = Query(default=None)) -> Response:
    config = _load_app_config(profile)
    profile_name = config.name

    running = _ssh_tunnels.get(profile_name)
    if running is not None and running.poll() is None:
        if _local_port_is_open(config.tunnel_local_port):
            return JSONResponse(
                status_code=200,
                content={"status": "already_running", "pid": running.pid},
            )
        # The helper is alive but forwarding nothing: autossh keeps retrying the
        # address it was started with, so a recreated Pod leaves a dead forward
        # that never recovers on its own. Tear it down and reconnect.
        _remove_ssh_tunnel(profile_name)

    pod_name = config.pod_config.get("name")
    if not isinstance(pod_name, str) or not pod_name:
        raise HTTPException(status_code=500, detail="Pod name is not configured")

    pod = _find_runpod_pod_by_name(pod_name)
    if isinstance(pod, Response):
        return pod

    ssh_host = pod.get("publicIp")
    port_mappings = pod.get("portMappings")
    ssh_port = port_mappings.get("22") if isinstance(port_mappings, dict) else None
    ssh_key_file = os.environ.get("RUNPOD_SSH_KEY_FILE", "/runpod/id_ed25519")
    if not isinstance(ssh_host, str) or not ssh_host or not ssh_port:
        raise HTTPException(
            status_code=409,
            detail="Pod SSH address and port mapping are not available yet",
        )
    if not str(ssh_port).isdigit() or not 1 <= int(ssh_port) <= 65535:
        raise HTTPException(status_code=502, detail="Pod SSH port mapping is invalid")
    if not Path(ssh_key_file).is_file():
        raise HTTPException(status_code=503, detail="SSH private key is unavailable")

    environment = os.environ.copy()
    environment["RUNPOD_SSH_HOST"] = ssh_host
    environment["RUNPOD_SSH_PORT"] = str(ssh_port)
    environment["RUNPOD_SSH_KEY_FILE"] = ssh_key_file
    environment["TUNNEL_LOCAL_PORT"] = str(config.tunnel_local_port)
    environment["TUNNEL_REMOTE_PORT"] = str(config.tunnel_remote_port)
    try:
        process = subprocess.Popen(
            ["/usr/local/bin/tunnel-entrypoint"],
            env=environment,
        )
    except OSError as exc:
        raise HTTPException(
            status_code=500, detail="Could not start SSH tunnel"
        ) from exc

    _ssh_tunnels[profile_name] = process
    deadline = time.monotonic() + SSH_TUNNEL_START_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        if process.poll() is not None:
            _ssh_tunnels.pop(profile_name, None)
            raise HTTPException(
                status_code=502,
                detail="SSH tunnel process exited before the tunnel became available",
            )
        try:
            with socket.create_connection(
                ("127.0.0.1", config.tunnel_local_port), timeout=0.2
            ):
                return JSONResponse(
                    content={
                        "status": "connected",
                        "profile": profile_name,
                        "pid": process.pid,
                        "localPort": config.tunnel_local_port,
                        "remotePort": config.tunnel_remote_port,
                    }
                )
        except OSError:
            time.sleep(0.1)

    _remove_ssh_tunnel(profile_name)
    raise HTTPException(
        status_code=504,
        detail=(
            f"SSH tunnel did not start within "
            f"{SSH_TUNNEL_START_TIMEOUT_SECONDS} seconds"
        ),
    )


def _remove_ssh_tunnel(profile_name: str) -> str:
    process = _ssh_tunnels.get(profile_name)
    if process is None or process.poll() is not None:
        _ssh_tunnels.pop(profile_name, None)
        return "already_stopped"

    process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
    _ssh_tunnels.pop(profile_name, None)
    return "stopped"


def _remove_tunnels_for_pod(pod_name: str) -> None:
    """Closes every tunnel whose profile points at the deleted Pod."""
    for profile_name in list(_ssh_tunnels):
        try:
            config = _load_app_config(profile_name)
        except HTTPException:
            continue
        if config.pod_config.get("name") == pod_name:
            _remove_ssh_tunnel(profile_name)


@app.post("/runpod/remove-ssh-tunnel")
def remove_ssh_tunnel(profile: str | None = Query(default=None)) -> Response:
    config = _load_app_config(profile)
    return JSONResponse(
        content={"status": _remove_ssh_tunnel(config.name), "profile": config.name}
    )


@app.get("/runpod/profiles")
def list_profiles() -> Response:
    """Pod names and tunnel ports, so the UI does not have to hardcode them."""
    config = _read_config()
    entries = _profile_entries(config)
    default = _resolve_profile_name(config, None)

    profiles = []
    for name in entries:
        try:
            profile = _load_app_config(name)
        except HTTPException:
            continue
        profiles.append(
            {
                "name": profile.name,
                "podName": profile.pod_config.get("name"),
                "localPort": profile.tunnel_local_port,
                "remotePort": profile.tunnel_remote_port,
                "default": profile.name == default,
            }
        )

    return JSONResponse(content={"profiles": profiles})


@app.get("/runpod/profiles/{profile_name}/ready")
def get_profile_readiness(profile_name: str) -> Response:
    """Reports whether the profile's service answers *through the tunnel*.

    A Pod marked RUNNING is not the same as the service being usable: the video
    profile still has to finish provisioning its weights at first boot.
    """
    config = _load_app_config(profile_name)
    if config.readiness_url is None:
        raise HTTPException(
            status_code=500, detail="Pod profile has no readiness configuration"
        )

    process = _ssh_tunnels.get(config.name)
    if (
        process is None
        or process.poll() is not None
        or not _local_port_is_open(config.tunnel_local_port)
    ):
        return JSONResponse(
            content={
                "profile": config.name,
                "ready": False,
                "detail": "SSH tunnel is not connected",
            }
        )

    try:
        upstream = httpx.get(config.readiness_url, timeout=5.0)
    except httpx.RequestError:
        return JSONResponse(
            content={
                "profile": config.name,
                "ready": False,
                "detail": "Service is not answering yet",
            }
        )

    ready = 200 <= upstream.status_code < 300
    detail = None if ready else f"Service returned HTTP {upstream.status_code}"

    if ready and config.readiness_list_key is not None:
        try:
            body = upstream.json()
        except ValueError:
            body = None
        values = body.get(config.readiness_list_key) if isinstance(body, dict) else None
        if not isinstance(values, list) or not values:
            ready = False
            detail = f"{config.readiness_list_key} is still empty"

    return JSONResponse(
        content={
            "profile": config.name,
            "ready": ready,
            "status": upstream.status_code,
            "detail": detail,
        }
    )


@app.get("/runpod/gpus/cheapest")
def get_cheapest_available_gpu(
    min_vram: int = Query(ge=0),
    cloud: Literal["COMMUNITY", "SECURE"] = "COMMUNITY",
    count: int = Query(default=1, ge=1),
    max_price: float | None = Query(default=None, ge=0),
) -> Response:
    catalog = _fetch_gpu_catalog(cloud, count)
    if isinstance(catalog, Response):
        return catalog

    gpu = _find_cheapest_available_gpu(catalog, min_vram, cloud, max_price)
    if gpu is None:
        raise HTTPException(
            status_code=404,
            detail="No available GPUs meet the requested VRAM threshold",
        )

    price = gpu["price"][cloud.lower()]
    return JSONResponse(
        content={
            "gpuTypeId": gpu["id"],
            "name": gpu.get("name"),
            "vramGb": gpu["memory"],
            "cloud": cloud,
            "count": count,
            "pricePerGpuHour": price,
            "availability": gpu["availability"],
            "dataCenters": gpu.get("dataCenters", []),
        }
    )


def _find_runpod_pod_by_name(pod_name: str) -> dict[str, Any] | Response:
    headers = {"Authorization": f"Bearer {_get_runpod_api_key()}"}

    pods = _list_pods(headers)
    if isinstance(pods, Response):
        return pods

    matches = [pod for pod in pods if pod.get("name") == pod_name]
    if not matches:
        raise HTTPException(status_code=404, detail="Pod not found")
    if len(matches) > 1:
        raise HTTPException(
            status_code=409,
            detail="Multiple Pods have this name; use a unique Pod name",
        )

    pod = matches[0]
    pod_id = pod.get("id")
    if not isinstance(pod_id, str):
        raise HTTPException(status_code=502, detail="Pod response is missing its ID")

    # A list response omits the live SSH mapping, so read the single Pod.
    detail = _fetch_pod(headers, pod_id)
    if isinstance(detail, Response):
        return detail

    return _normalize_pod(detail)


@app.get("/runpod/pods/{pod_name}")
def get_pod(pod_name: str) -> Response:
    pod = _find_runpod_pod_by_name(pod_name)
    if isinstance(pod, Response):
        return pod
    return JSONResponse(content=pod)


# Runpod API docs: https://docs.runpod.io/api-reference/pods/POST/pods
@app.post("/runpod/pods")
def create_runpod_pod(
    pod_overrides: dict[str, Any] | None = None,
    profile: str | None = Query(default=None),
) -> Response:
    config = _load_app_config(profile)
    startup_script_url = config.startup_script_url
    gpu_preferences = config.gpu_preferences
    pod_config = config.pod_config.copy()
    if pod_overrides:
        pod_config.update(pod_overrides)

    pod_environment = pod_config.get("env", {})
    if not isinstance(pod_environment, dict) or any(
        not isinstance(name, str) or not isinstance(value, str)
        for name, value in pod_environment.items()
    ):
        raise HTTPException(status_code=500, detail="Pod environment config is invalid")
    public_key = _get_runpod_ssh_public_key()
    if public_key is not None:
        pod_environment = pod_environment.copy()
        pod_environment["RUNPOD_SSH_PUBLIC_KEY"] = public_key
        pod_config["env"] = pod_environment

    is_gpu = pod_config.get("computeType", "GPU") == "GPU"
    has_gpu = "gpu" in pod_config or bool(pod_config.get("gpuTypeIds"))

    if is_gpu and not has_gpu:
        cloud = pod_config.get("cloudType", gpu_preferences.get("cloud", "COMMUNITY"))
        count = pod_config.get("gpuCount", gpu_preferences.get("count", 1))
        min_vram = gpu_preferences.get("min_vram", 0)
        max_price = gpu_preferences.get("max_price")
        gpu_type_ids = gpu_preferences.get("gpu_type_ids")

        if cloud not in {"COMMUNITY", "SECURE"}:
            raise HTTPException(
                status_code=500, detail="GPU preference cloud is invalid"
            )
        if not isinstance(count, int) or isinstance(count, bool) or count < 1:
            raise HTTPException(
                status_code=500, detail="GPU preference count is invalid"
            )
        if not isinstance(min_vram, int) or isinstance(min_vram, bool) or min_vram < 0:
            raise HTTPException(
                status_code=500, detail="GPU preference min_vram is invalid"
            )
        if max_price is not None and (
            not isinstance(max_price, (int, float))
            or isinstance(max_price, bool)
            or max_price < 0
        ):
            raise HTTPException(
                status_code=500, detail="GPU preference max_price is invalid"
            )
        if gpu_type_ids is not None and (
            not isinstance(gpu_type_ids, list)
            or not gpu_type_ids
            or any(not isinstance(gpu_id, str) for gpu_id in gpu_type_ids)
        ):
            raise HTTPException(
                status_code=500, detail="GPU preference gpu_type_ids is invalid"
            )

        catalog = _fetch_gpu_catalog(cloud, count)
        if isinstance(catalog, Response):
            return catalog

        gpu = _find_cheapest_available_gpu(
            catalog,
            min_vram,
            cloud,
            max_price,
            set(gpu_type_ids) if gpu_type_ids is not None else None,
        )
        if gpu is None:
            raise HTTPException(
                status_code=404,
                detail="No available GPUs meet the configured preferences",
            )

        pod_config["gpu"] = {"id": gpu["id"], "count": count}
        pod_config.setdefault("cloud", cloud)

    try:
        upstream = httpx.post(
            RUNPOD_PODS_URL,
            headers={"Authorization": f"Bearer {_get_runpod_api_key()}"},
            json=_build_pod_request(pod_config, startup_script_url),
            timeout=10.0,
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the Runpod API",
        ) from exc

    return _proxy_response(upstream)


@app.delete("/runpod/pods/{pod_name}")
def delete_runpod_pod(pod_name: str) -> Response:
    pod = _find_runpod_pod_by_name(pod_name)
    if isinstance(pod, Response):
        return pod

    headers = {"Authorization": f"Bearer {_get_runpod_api_key()}"}
    pod_url = f"{RUNPOD_PODS_URL}/{quote(pod['id'], safe='')}"
    try:
        upstream = httpx.delete(pod_url, headers=headers, timeout=10.0)
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the Runpod API",
        ) from exc

    if 200 <= upstream.status_code < 300:
        pod_name = pod.get("name")
        if isinstance(pod_name, str):
            _remove_tunnels_for_pod(pod_name)
    return _proxy_response(upstream)


def _runpod_pod_action(pod_name: str, action: str) -> Response:
    pod = _find_runpod_pod_by_name(pod_name)
    if isinstance(pod, Response):
        return pod

    headers = {"Authorization": f"Bearer {_get_runpod_api_key()}"}
    action_url = f"{RUNPOD_PODS_URL}/{quote(pod['id'], safe='')}/action"
    try:
        upstream = httpx.post(
            action_url, headers=headers, json={"action": action}, timeout=10.0
        )
    except httpx.RequestError as exc:
        raise HTTPException(
            status_code=502,
            detail="Could not connect to the Runpod API",
        ) from exc

    return _proxy_response(upstream)


@app.post("/runpod/pods/{pod_name}/start")
def start_runpod_pod(pod_name: str) -> Response:
    return _runpod_pod_action(pod_name, "start")


@app.post("/runpod/pods/{pod_name}/stop")
def stop_runpod_pod(pod_name: str) -> Response:
    return _runpod_pod_action(pod_name, "stop")
