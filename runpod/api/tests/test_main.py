import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import MagicMock, Mock, patch

import httpx
from fastapi.testclient import TestClient

from main import (
    RUNPOD_GPU_CATALOG_URL,
    RUNPOD_OPENAPI_URL,
    RUNPOD_PODS_URL,
    PodProfile,
    app,
)

STARTUP_SCRIPT_URL = "https://example.com/pod-startup.sh"


def pod_start_shell(script_url: str) -> str:
    return (
        "set -euo pipefail; "
        f"curl -fsSL {script_url} -o /tmp/pod-startup.sh; "
        "chmod 0700 /tmp/pod-startup.sh; "
        "exec bash /tmp/pod-startup.sh"
    )


POD_START_SHELL = pod_start_shell(STARTUP_SCRIPT_URL)


def create_body(**fields) -> dict:
    """The v2 CreatePodRequest body the bridge is expected to send."""
    body = dict(fields)
    body["entrypoint"] = ["bash", "-lc"]
    body["cmd"] = [POD_START_SHELL]
    return body


def pod_list(*pods: dict) -> Mock:
    return Mock(
        json=Mock(
            return_value={
                "pods": list(pods),
                "pagination": {"hasNextPage": False, "nextCursor": None},
            }
        ),
        status_code=200,
    )


def pod_detail(pod: dict) -> Mock:
    return Mock(json=Mock(return_value=pod), status_code=200)


def v2_pod(pod_id: str = "pod-1", name: str = "training-pod", **extra) -> dict:
    pod = {"id": pod_id, "name": name, "status": "RUNNING"}
    pod.update(extra)
    return pod


def profile(name: str = "default") -> PodProfile:
    return PodProfile(
        name=name,
        pod_config={"name": "configured-pod"},
        gpu_preferences={},
        startup_script_url=STARTUP_SCRIPT_URL,
    )


class HelloTest(unittest.TestCase):
    def setUp(self) -> None:
        self.client = TestClient(app)

    @patch("main.httpx.get")
    def test_openapi_route_returns_runpod_schema(self, get: Mock) -> None:
        get.return_value = Mock(
            content=b'{"openapi":"3.0.3"}',
            status_code=200,
            headers={"content-type": "application/json"},
        )

        response = self.client.get("/runpod/openapi.json")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"openapi": "3.0.3"})
        get.assert_called_once_with(RUNPOD_OPENAPI_URL, timeout=10.0)

    @patch("main.httpx.get", side_effect=httpx.ConnectError("offline"))
    def test_openapi_route_reports_upstream_connection_failure(self, get: Mock) -> None:
        response = self.client.get("/runpod/openapi.json")

        self.assertEqual(response.status_code, 502)
        self.assertEqual(
            response.json(), {"detail": "Could not connect to the Runpod API"}
        )
        get.assert_called_once()

    @patch("main.socket.create_connection")
    @patch("main.subprocess.Popen")
    @patch("main._find_runpod_pod_by_name")
    @patch("main._load_app_config")
    def test_create_ssh_tunnel_starts_helper_with_configured_connection(
        self, load_config: Mock, find_pod: Mock, popen: Mock, connect: Mock
    ) -> None:
        process = Mock(pid=123, poll=Mock(return_value=None))
        popen.return_value = process
        load_config.return_value = profile()
        find_pod.return_value = {
            "id": "pod-id",
            "name": "configured-pod",
            "publicIp": "60.249.37.148",
            "portMappings": {"22": 26380},
        }

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "id_ed25519"
            key_file.write_text("private-key", encoding="utf-8")
            with (
                patch.dict("main._ssh_tunnels", {}),
                patch.dict(
                    "main.os.environ",
                    {
                        "RUNPOD_SSH_KEY_FILE": str(key_file),
                    },
                ),
            ):
                response = self.client.post("/runpod/create-ssh-tunnel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "status": "connected",
                "profile": "default",
                "pid": 123,
                "localPort": 11434,
                "remotePort": 11434,
            },
        )
        find_pod.assert_called_once_with("configured-pod")
        popen.assert_called_once()
        self.assertEqual(
            popen.call_args.args[0], ["/usr/local/bin/tunnel-entrypoint"]
        )
        self.assertEqual(
            popen.call_args.kwargs["env"]["RUNPOD_SSH_HOST"], "60.249.37.148"
        )
        self.assertEqual(popen.call_args.kwargs["env"]["RUNPOD_SSH_PORT"], "26380")
        self.assertEqual(popen.call_args.kwargs["env"]["TUNNEL_LOCAL_PORT"], "11434")
        self.assertEqual(popen.call_args.kwargs["env"]["TUNNEL_REMOTE_PORT"], "11434")
        connect.assert_called_once_with(("127.0.0.1", 11434), timeout=0.2)

    @patch("main.SSH_TUNNEL_START_TIMEOUT_SECONDS", 0)
    @patch("main.subprocess.Popen")
    @patch("main._find_runpod_pod_by_name")
    @patch("main._load_app_config")
    def test_create_ssh_tunnel_terminates_helper_on_timeout(
        self, load_config: Mock, find_pod: Mock, popen: Mock
    ) -> None:
        process = Mock(pid=123, poll=Mock(return_value=None))
        popen.return_value = process
        load_config.return_value = profile()
        find_pod.return_value = {
            "id": "pod-id",
            "name": "configured-pod",
            "publicIp": "60.249.37.148",
            "portMappings": {"22": 26380},
        }

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "id_ed25519"
            key_file.write_text("private-key", encoding="utf-8")
            with (
                patch.dict("main._ssh_tunnels", {}),
                patch.dict(
                    "main.os.environ",
                    {"RUNPOD_SSH_KEY_FILE": str(key_file)},
                ),
            ):
                response = self.client.post("/runpod/create-ssh-tunnel")

        self.assertEqual(response.status_code, 504)
        self.assertEqual(
            response.json(),
            {"detail": "SSH tunnel did not start within 0 seconds"},
        )
        process.terminate.assert_called_once()

    @patch("main.socket.create_connection")
    @patch("main.subprocess.Popen")
    @patch("main._load_app_config")
    def test_create_ssh_tunnel_is_idempotent_while_helper_is_running(
        self, load_config: Mock, popen: Mock, connect: Mock
    ) -> None:
        process = Mock(pid=123, poll=Mock(return_value=None))
        load_config.return_value = profile()

        with patch.dict("main._ssh_tunnels", {"default": process}):
            response = self.client.post("/runpod/create-ssh-tunnel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"status": "already_running", "pid": 123}
        )
        popen.assert_not_called()

    @patch("main._load_app_config")
    def test_remove_ssh_tunnel_terminates_running_helper(
        self, load_config: Mock
    ) -> None:
        process = Mock(pid=123, poll=Mock(return_value=None))
        load_config.return_value = profile()

        with patch.dict("main._ssh_tunnels", {"default": process}):
            response = self.client.post("/runpod/remove-ssh-tunnel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"status": "stopped", "profile": "default"}
        )
        process.terminate.assert_called_once()
        process.wait.assert_called_once_with(timeout=5)

    @patch("main._load_app_config")
    def test_remove_ssh_tunnel_is_idempotent_when_not_running(
        self, load_config: Mock
    ) -> None:
        load_config.return_value = profile()

        with patch.dict("main._ssh_tunnels", {}):
            response = self.client.post("/runpod/remove-ssh-tunnel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"status": "already_stopped", "profile": "default"}
        )

    @patch("main._load_app_config")
    def test_remove_ssh_tunnel_targets_only_the_requested_profile(
        self, load_config: Mock
    ) -> None:
        chat = Mock(pid=1, poll=Mock(return_value=None))
        video = Mock(pid=2, poll=Mock(return_value=None))
        load_config.return_value = profile("video")

        with patch.dict("main._ssh_tunnels", {"chat": chat, "video": video}):
            response = self.client.post("/runpod/remove-ssh-tunnel?profile=video")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(), {"status": "stopped", "profile": "video"}
        )
        video.terminate.assert_called_once()
        chat.terminate.assert_not_called()
        load_config.assert_called_once_with("video")

    @patch("main.httpx.get")
    @patch("main.httpx.post")
    def test_create_pod_uses_the_requested_profile(
        self, post: Mock, get: Mock
    ) -> None:
        post.return_value = Mock(
            content=b'{"id":"pod-created"}',
            status_code=201,
            headers={"content-type": "application/json"},
        )
        get.return_value = Mock(
            json=Mock(
                return_value={
                    "gpus": [
                        {
                            "id": "NVIDIA GeForce RTX 4090",
                            "memory": 24,
                            "price": {"community": 0.34},
                            "availability": "HIGH",
                        },
                        {
                            "id": "NVIDIA L40S",
                            "memory": 48,
                            "price": {"community": 0.79},
                            "availability": "HIGH",
                        },
                        {
                            "id": "gpu-not-allowlisted",
                            "memory": 24,
                            "price": {"community": 0.10},
                            "availability": "HIGH",
                        },
                    ]
                }
            ),
            status_code=200,
        )

        video_script = "https://example.com/video.sh"
        config = {
            "pod_startup_script_url": STARTUP_SCRIPT_URL,
            "default_profile": "chat",
            "profiles": {
                "chat": {"pod": {"name": "chat-pod"}, "gpu_preferences": {}},
                "video": {
                    "startup_script_url": video_script,
                    "pod": {
                        "name": "video-pod",
                        "computeType": "GPU",
                        "cloudType": "COMMUNITY",
                    },
                    "gpu_preferences": {
                        "min_vram": 23,
                        "max_price": 1.0,
                        "cloud": "COMMUNITY",
                        "count": 1,
                        "gpu_type_ids": [
                            "NVIDIA GeForce RTX 4090",
                            "NVIDIA L40S",
                        ],
                    },
                },
            },
        }

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods?profile=video")

        self.assertEqual(response.status_code, 201)
        get.assert_called_once_with(
            RUNPOD_GPU_CATALOG_URL,
            headers={"Authorization": "Bearer test-key"},
            params={
                "include": "AVAILABILITY",
                "product": "POD",
                "cloud": "COMMUNITY",
                "count": 1,
            },
            timeout=10.0,
        )
        post.assert_called_once_with(
            RUNPOD_PODS_URL,
            headers={"Authorization": "Bearer test-key"},
            json={
                "name": "video-pod",
                "cloud": "COMMUNITY",
                "gpu": {"id": "NVIDIA GeForce RTX 4090", "count": 1},
                "entrypoint": ["bash", "-lc"],
                "cmd": [pod_start_shell(video_script)],
            },
            timeout=10.0,
        )

    def test_create_pod_rejects_unknown_profile(self) -> None:
        config = {
            "pod_startup_script_url": STARTUP_SCRIPT_URL,
            "profiles": {
                "chat": {"pod": {"name": "chat-pod"}, "gpu_preferences": {}},
            },
        }

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods?profile=video")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Unknown Pod profile"})

    def test_profiles_route_lists_configured_profiles(self) -> None:
        config = {
            "pod_startup_script_url": STARTUP_SCRIPT_URL,
            "default_profile": "chat",
            "profiles": {
                "chat": {
                    "pod": {"name": "chat-pod"},
                    "gpu_preferences": {},
                },
                "video": {
                    "pod": {"name": "video-pod"},
                    "gpu_preferences": {},
                    "tunnel": {"local_port": 18188, "remote_port": 8188},
                },
            },
        }

        with TemporaryDirectory() as temp_dir:
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(json.dumps(config), encoding="utf-8")
            with patch("main.CONFIG_FILE", config_file):
                response = self.client.get("/runpod/profiles")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "profiles": [
                    {
                        "name": "chat",
                        "podName": "chat-pod",
                        "localPort": 11434,
                        "remotePort": 11434,
                        "default": True,
                    },
                    {
                        "name": "video",
                        "podName": "video-pod",
                        "localPort": 18188,
                        "remotePort": 8188,
                        "default": False,
                    },
                ]
            },
        )

    @patch("main.socket.create_connection")
    @patch("main.subprocess.Popen")
    @patch("main._find_runpod_pod_by_name")
    @patch("main._load_app_config")
    def test_create_ssh_tunnel_restarts_a_stale_forward(
        self, load_config: Mock, find_pod: Mock, popen: Mock, connect: Mock
    ) -> None:
        stale = Mock(pid=1, poll=Mock(return_value=None))
        fresh = Mock(pid=2, poll=Mock(return_value=None))
        popen.return_value = fresh
        load_config.return_value = profile()
        find_pod.return_value = {
            "id": "pod-id",
            "name": "configured-pod",
            "publicIp": "193.183.22.62",
            "portMappings": {"22": 1167},
        }
        # First probe is the health check (nothing listening), then the forward.
        connect.side_effect = [OSError("refused"), MagicMock()]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "id_ed25519"
            key_file.write_text("private-key", encoding="utf-8")
            with (
                patch.dict("main._ssh_tunnels", {"default": stale}),
                patch.dict("main.os.environ", {"RUNPOD_SSH_KEY_FILE": str(key_file)}),
            ):
                response = self.client.post("/runpod/create-ssh-tunnel")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["pid"], 2)
        stale.terminate.assert_called_once()
        popen.assert_called_once()

    @patch("main.socket.create_connection", side_effect=OSError("refused"))
    @patch("main._load_app_config")
    def test_readiness_reports_not_ready_when_the_forward_is_dead(
        self, load_config: Mock, connect: Mock
    ) -> None:
        load_config.return_value = PodProfile(
            name="video",
            pod_config={"name": "video-pod"},
            gpu_preferences={},
            startup_script_url=STARTUP_SCRIPT_URL,
            readiness_url="http://127.0.0.1:18188/system_stats",
        )

        alive = Mock(pid=1, poll=Mock(return_value=None))
        with patch.dict("main._ssh_tunnels", {"video": alive}):
            response = self.client.get("/runpod/profiles/video/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "profile": "video",
                "ready": False,
                "detail": "SSH tunnel is not connected",
            },
        )

    @patch("main._load_app_config")
    def test_readiness_reports_not_ready_without_a_tunnel(
        self, load_config: Mock
    ) -> None:
        load_config.return_value = PodProfile(
            name="video",
            pod_config={"name": "video-pod"},
            gpu_preferences={},
            startup_script_url=STARTUP_SCRIPT_URL,
            readiness_url="http://127.0.0.1:18188/system_stats",
        )

        with patch.dict("main._ssh_tunnels", {}):
            response = self.client.get("/runpod/profiles/video/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "profile": "video",
                "ready": False,
                "detail": "SSH tunnel is not connected",
            },
        )
        load_config.assert_called_once_with("video")

    @patch("main.socket.create_connection")
    @patch("main.httpx.get")
    @patch("main._load_app_config")
    def test_readiness_reports_ready_when_the_service_answers(
        self, load_config: Mock, get: Mock, connect: Mock
    ) -> None:
        load_config.return_value = PodProfile(
            name="video",
            pod_config={"name": "video-pod"},
            gpu_preferences={},
            startup_script_url=STARTUP_SCRIPT_URL,
            readiness_url="http://127.0.0.1:18188/system_stats",
        )
        get.return_value = Mock(status_code=200, json=Mock(return_value={}))

        tunnels = {"video": Mock(poll=Mock(return_value=None))}
        with patch.dict("main._ssh_tunnels", tunnels):
            response = self.client.get("/runpod/profiles/video/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {"profile": "video", "ready": True, "status": 200, "detail": None},
        )
        get.assert_called_once_with("http://127.0.0.1:18188/system_stats", timeout=5.0)

    @patch("main.socket.create_connection")
    @patch("main.httpx.get")
    @patch("main._load_app_config")
    def test_readiness_waits_for_the_list_key_to_fill(
        self, load_config: Mock, get: Mock, connect: Mock
    ) -> None:
        load_config.return_value = PodProfile(
            name="chat",
            pod_config={"name": "chat-pod"},
            gpu_preferences={},
            startup_script_url=STARTUP_SCRIPT_URL,
            readiness_url="http://127.0.0.1:11434/api/tags",
            readiness_list_key="models",
        )
        get.return_value = Mock(status_code=200, json=Mock(return_value={"models": []}))

        tunnels = {"chat": Mock(poll=Mock(return_value=None))}
        with patch.dict("main._ssh_tunnels", tunnels):
            response = self.client.get("/runpod/profiles/chat/ready")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "profile": "chat",
                "ready": False,
                "status": 200,
                "detail": "models is still empty",
            },
        )

    @patch("main.httpx.get")
    def test_cheapest_gpu_obeys_vram_availability_and_cloud_criteria(
        self, get: Mock
    ) -> None:
        get.return_value = Mock(
            json=Mock(
                return_value={
                    "gpus": [
                        {
                            "id": "gpu-none",
                            "memory": 80,
                            "price": {"community": 0.1},
                            "availability": "NONE",
                        },
                        {
                            "id": "gpu-below-threshold",
                            "memory": 32,
                            "price": {"community": 0.2},
                            "availability": "HIGH",
                        },
                        {
                            "id": "gpu-more-expensive",
                            "name": "More expensive GPU",
                            "memory": 48,
                            "price": {"community": 0.8, "secure": 0.5},
                            "availability": "MEDIUM",
                            "dataCenters": [],
                        },
                        {
                            "id": "gpu-cheapest",
                            "name": "Cheapest GPU",
                            "memory": 48,
                            "price": {"community": 0.4, "secure": 0.7},
                            "availability": "LOW",
                            "dataCenters": [
                                {
                                    "id": "US-KS-2",
                                    "name": "US Kansas 2",
                                    "availability": "LOW",
                                }
                            ],
                        },
                    ]
                }
            ),
            status_code=200,
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.get(
                    "/runpod/gpus/cheapest?min_vram=32&cloud=COMMUNITY&count=2&max_price=0.5"
                )

        self.assertEqual(response.status_code, 200)
        self.assertEqual(
            response.json(),
            {
                "gpuTypeId": "gpu-cheapest",
                "name": "Cheapest GPU",
                "vramGb": 48,
                "cloud": "COMMUNITY",
                "count": 2,
                "pricePerGpuHour": 0.4,
                "availability": "LOW",
                "dataCenters": [
                    {
                        "id": "US-KS-2",
                        "name": "US Kansas 2",
                        "availability": "LOW",
                    }
                ],
            },
        )
        get.assert_called_once_with(
            RUNPOD_GPU_CATALOG_URL,
            headers={"Authorization": "Bearer test-key"},
            params={
                "include": "AVAILABILITY",
                "product": "POD",
                "cloud": "COMMUNITY",
                "count": 2,
            },
            timeout=10.0,
        )

    @patch("main.httpx.get")
    def test_cheapest_gpu_returns_not_found_when_no_candidate_matches(
        self, get: Mock
    ) -> None:
        get.return_value = Mock(
            json=Mock(
                return_value={
                    "gpus": [
                        {
                            "id": "gpu-over-budget",
                            "memory": 80,
                            "price": {"community": 0.6},
                            "availability": "HIGH",
                        }
                    ]
                }
            ),
            status_code=200,
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.get(
                    "/runpod/gpus/cheapest?min_vram=32&max_price=0.5"
                )

        self.assertEqual(response.status_code, 404)
        self.assertEqual(
            response.json(),
            {"detail": "No available GPUs meet the requested VRAM threshold"},
        )

    def test_list_all_pods_route_is_removed(self) -> None:
        response = self.client.get("/runpod/pods")

        self.assertEqual(response.status_code, 405)

    @patch("main.httpx.get")
    def test_get_pod_by_name_returns_exact_match(self, get: Mock) -> None:
        detail = v2_pod(
            "pod-1",
            "training-pod",
            cloud="COMMUNITY",
            ssh={"direct": {"host": "60.249.37.148", "port": 26380}},
        )
        get.side_effect = [
            pod_list(v2_pod("pod-1", "training-pod")),
            pod_detail(detail),
        ]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.get("/runpod/pods/training-pod")

        self.assertEqual(response.status_code, 200)
        body = response.json()
        self.assertEqual(body["id"], "pod-1")
        self.assertEqual(body["name"], "training-pod")
        self.assertEqual(body["status"], "RUNNING")
        self.assertEqual(body["publicIp"], "60.249.37.148")
        self.assertEqual(body["portMappings"], {"22": 26380})
        self.assertNotIn("costPerHr", body)
        self.assertEqual(get.call_args_list[0].kwargs["params"], {"limit": 1000})
        self.assertEqual(
            get.call_args_list[1].args[0], f"{RUNPOD_PODS_URL}/pod-1"
        )

    @patch("main.httpx.get")
    def test_get_pod_by_name_returns_not_found(self, get: Mock) -> None:
        get.side_effect = [pod_list()]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.get("/runpod/pods/missing-pod")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Pod not found"})
        self.assertEqual(get.call_count, 1)

    @patch("main.httpx.get")
    def test_get_pod_by_name_rejects_ambiguous_name(self, get: Mock) -> None:
        get.side_effect = [
            pod_list(
                v2_pod("pod-1", "shared-name"),
                v2_pod("pod-2", "shared-name"),
            )
        ]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.get("/runpod/pods/shared-name")

        self.assertEqual(response.status_code, 409)
        self.assertEqual(
            response.json(),
            {"detail": "Multiple Pods have this name; use a unique Pod name"},
        )
        self.assertEqual(get.call_count, 1)

    @patch("main.httpx.post")
    def test_create_pod_forwards_payload_and_runpod_response(self, post: Mock) -> None:
        post.return_value = Mock(
            content=b'{"id":"pod-created","desiredStatus":"RUNNING"}',
            status_code=201,
            headers={"content-type": "application/json"},
        )
        pod_config = {
            "name": "test-pod",
            "imageName": "runpod/pytorch:latest",
            "gpuTypeIds": ["NVIDIA GeForce RTX 4090"],
            "gpuCount": 1,
        }

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(
                '{"pod": {}, "gpu_preferences": {}, '
                f'"pod_startup_script_url": "{STARTUP_SCRIPT_URL}"' + "}",
                encoding="utf-8",
            )
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods", json=pod_config)

        self.assertEqual(response.status_code, 201)
        self.assertEqual(
            response.json(), {"id": "pod-created", "desiredStatus": "RUNNING"}
        )
        post.assert_called_once_with(
            RUNPOD_PODS_URL,
            headers={"Authorization": "Bearer test-key"},
            json=create_body(
                name="test-pod",
                image="runpod/pytorch:latest",
                gpu={"id": "NVIDIA GeForce RTX 4090", "count": 1},
            ),
            timeout=10.0,
        )

    @patch("main.httpx.post")
    def test_create_pod_injects_ssh_public_key_into_configured_environment(
        self, post: Mock
    ) -> None:
        post.return_value = Mock(
            content=b'{"id":"pod-created"}',
            status_code=201,
            headers={"content-type": "application/json"},
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            public_key_file = Path(temp_dir) / "id_ed25519.pub"
            public_key_file.write_text(
                "ssh-ed25519 AAAATEST key-comment\n", encoding="utf-8"
            )
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(
                '{"pod":{"name":"configured-pod","gpuTypeIds":'
                '["NVIDIA A40"],"env":{"OLLAMA_MODEL":"qwen3:8b"}},'
                '"gpu_preferences":{},'
                f'"pod_startup_script_url":"{STARTUP_SCRIPT_URL}"' + "}",
                encoding="utf-8",
            )
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.RUNPOD_SSH_PUBLIC_KEY_FILE", public_key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods")

        self.assertEqual(response.status_code, 201)
        post.assert_called_once_with(
            RUNPOD_PODS_URL,
            headers={"Authorization": "Bearer test-key"},
            json=create_body(
                name="configured-pod",
                gpu={"id": "NVIDIA A40", "count": 1},
                env={
                    "OLLAMA_MODEL": "qwen3:8b",
                    "RUNPOD_SSH_PUBLIC_KEY": "ssh-ed25519 AAAATEST key-comment",
                },
            ),
            timeout=10.0,
        )

    @patch("main.httpx.get")
    @patch("main.httpx.post")
    def test_create_pod_uses_explicit_gpu_type_ids_from_config(
        self, post: Mock, get: Mock
    ) -> None:
        post.return_value = Mock(
            content=b'{"id":"pod-created"}',
            status_code=201,
            headers={"content-type": "application/json"},
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(
                '{"pod":{"name":"configured-pod","gpuTypeIds":'
                '["NVIDIA A40"]},"gpu_preferences":{"min_vram":64},'
                f'"pod_startup_script_url":"{STARTUP_SCRIPT_URL}"' + "}",
                encoding="utf-8",
            )
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods")

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"id": "pod-created"})
        get.assert_not_called()
        post.assert_called_once_with(
            RUNPOD_PODS_URL,
            headers={"Authorization": "Bearer test-key"},
            json=create_body(
                name="configured-pod",
                gpu={"id": "NVIDIA A40", "count": 1},
            ),
            timeout=10.0,
        )

    @patch("main.httpx.post")
    @patch("main.httpx.get")
    def test_create_pod_uses_cheapest_gpu_from_config_when_not_specified(
        self, get: Mock, post: Mock
    ) -> None:
        get.return_value = Mock(
            json=Mock(
                return_value={
                    "gpus": [
                        {
                            "id": "gpu-expensive",
                            "name": "Expensive GPU",
                            "memory": 48,
                            "price": {"community": 0.8},
                            "availability": "HIGH",
                        },
                        {
                            "id": "gpu-cheapest",
                            "name": "Cheapest GPU",
                            "memory": 48,
                            "price": {"community": 0.4},
                            "availability": "LOW",
                        },
                    ]
                }
            ),
            status_code=200,
        )
        post.return_value = Mock(
            content=b'{"id":"pod-created"}',
            status_code=201,
            headers={"content-type": "application/json"},
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            config_file = Path(temp_dir) / "config.json"
            config_file.write_text(
                '{"pod":{"name":"configured-pod","computeType":"GPU",'
                '"cloudType":"COMMUNITY","imageName":"test/image",'
                '"containerDiskInGb":30},"gpu_preferences":'
                '{"min_vram":32,"max_price":0.5,"cloud":"COMMUNITY",'
                '"count":1},'
                f'"pod_startup_script_url":"{STARTUP_SCRIPT_URL}"' + "}",
                encoding="utf-8",
            )
            with (
                patch("main.RUNPOD_API_KEY_FILE", key_file),
                patch("main.CONFIG_FILE", config_file),
            ):
                response = self.client.post("/runpod/pods")

        self.assertEqual(response.status_code, 201)
        self.assertEqual(response.json(), {"id": "pod-created"})
        get.assert_called_once_with(
            RUNPOD_GPU_CATALOG_URL,
            headers={"Authorization": "Bearer test-key"},
            params={
                "include": "AVAILABILITY",
                "product": "POD",
                "cloud": "COMMUNITY",
                "count": 1,
            },
            timeout=10.0,
        )
        post.assert_called_once_with(
            RUNPOD_PODS_URL,
            headers={"Authorization": "Bearer test-key"},
            json=create_body(
                name="configured-pod",
                image="test/image",
                cloud="COMMUNITY",
                disk=30,
                gpu={"id": "gpu-cheapest", "count": 1},
            ),
            timeout=10.0,
        )

    @patch("main._remove_tunnels_for_pod")
    @patch("main.httpx.delete")
    @patch("main.httpx.get")
    def test_delete_pod_by_name_deletes_only_matching_pod(
        self, get: Mock, delete: Mock, remove_tunnels_for_pod: Mock
    ) -> None:
        get.side_effect = [
            pod_list(
                v2_pod("pod-1", "target-pod"),
                v2_pod("pod-2", "other-pod"),
            ),
            pod_detail(v2_pod("pod-1", "target-pod")),
        ]
        delete.return_value = Mock(
            content=b"", status_code=204, headers={"content-type": "application/json"}
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.delete("/runpod/pods/target-pod")

        self.assertEqual(response.status_code, 204)
        self.assertEqual(get.call_args_list[0].kwargs["params"], {"limit": 1000})
        self.assertEqual(get.call_args_list[1].args[0], f"{RUNPOD_PODS_URL}/pod-1")
        delete.assert_called_once_with(
            f"{RUNPOD_PODS_URL}/pod-1",
            headers={"Authorization": "Bearer test-key"},
            timeout=10.0,
        )
        remove_tunnels_for_pod.assert_called_once_with("target-pod")

    @patch("main.httpx.post")
    @patch("main.httpx.get")
    def test_start_pod_by_name_starts_matching_pod(self, get: Mock, post: Mock) -> None:
        get.side_effect = [
            pod_list(
                v2_pod("pod-1", "training-pod"),
                v2_pod("pod-2", "other-pod"),
            ),
            pod_detail(v2_pod("pod-1", "training-pod")),
        ]
        post.return_value = Mock(
            content=b'{"id":"pod-1","status":"STARTING"}',
            status_code=200,
            headers={"content-type": "application/json"},
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.post("/runpod/pods/training-pod/start")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"id": "pod-1", "status": "STARTING"})
        self.assertEqual(get.call_args_list[0].kwargs["params"], {"limit": 1000})
        self.assertEqual(get.call_args_list[1].args[0], f"{RUNPOD_PODS_URL}/pod-1")
        post.assert_called_once_with(
            f"{RUNPOD_PODS_URL}/pod-1/action",
            headers={"Authorization": "Bearer test-key"},
            json={"action": "start"},
            timeout=10.0,
        )

    @patch("main.httpx.post")
    @patch("main.httpx.get")
    def test_start_pod_by_name_returns_not_found_for_missing_name(
        self, get: Mock, post: Mock
    ) -> None:
        get.side_effect = [pod_list()]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.post("/runpod/pods/missing-pod/start")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Pod not found"})
        post.assert_not_called()

    @patch("main.httpx.post")
    @patch("main.httpx.get")
    def test_stop_pod_by_name_stops_matching_pod(self, get: Mock, post: Mock) -> None:
        get.side_effect = [
            pod_list(
                v2_pod("pod-1", "training-pod"),
                v2_pod("pod-2", "other-pod"),
            ),
            pod_detail(v2_pod("pod-1", "training-pod")),
        ]
        post.return_value = Mock(
            content=b'{"id":"pod-1","status":"EXITED"}',
            status_code=200,
            headers={"content-type": "application/json"},
        )

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.post("/runpod/pods/training-pod/stop")

        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"id": "pod-1", "status": "EXITED"})
        self.assertEqual(get.call_args_list[0].kwargs["params"], {"limit": 1000})
        self.assertEqual(get.call_args_list[1].args[0], f"{RUNPOD_PODS_URL}/pod-1")
        post.assert_called_once_with(
            f"{RUNPOD_PODS_URL}/pod-1/action",
            headers={"Authorization": "Bearer test-key"},
            json={"action": "stop"},
            timeout=10.0,
        )

    @patch("main.httpx.post")
    @patch("main.httpx.get")
    def test_stop_pod_by_name_returns_not_found_for_missing_name(
        self, get: Mock, post: Mock
    ) -> None:
        get.side_effect = [pod_list()]

        with TemporaryDirectory() as temp_dir:
            key_file = Path(temp_dir) / "runpod_api_key.txt"
            key_file.write_text("test-key", encoding="utf-8")
            with patch("main.RUNPOD_API_KEY_FILE", key_file):
                response = self.client.post("/runpod/pods/missing-pod/stop")

        self.assertEqual(response.status_code, 404)
        self.assertEqual(response.json(), {"detail": "Pod not found"})
        post.assert_not_called()
