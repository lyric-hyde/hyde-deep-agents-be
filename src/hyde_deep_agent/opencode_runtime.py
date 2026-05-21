from __future__ import annotations

import os
import re
import signal
import subprocess
import time
from pathlib import Path
from typing import Any, Dict, Optional

import httpx

from hyde_deep_agent.api_models import ControlPlaneResource, RuntimeInstance
from hyde_deep_agent.config import Settings, get_settings
from hyde_deep_agent.opencode_render import render_workspace
from hyde_deep_agent.runtime_security import runtime_url, trusted_runtime_url, validate_loopback_host, validate_runtime_base_url
from hyde_deep_agent.store import store


SAFE_SUBPROCESS_ENV_KEYS = {
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "REQUESTS_CA_BUNDLE",
    "NODE_EXTRA_CA_CERTS",
    "TMPDIR",
}
RUNTIME_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def runtime_aws_env(settings: Settings) -> Dict[str, str]:
    return {
        "AWS_REGION": settings.aws_region,
        "AWS_DEFAULT_REGION": settings.aws_region,
        "AWS_EC2_METADATA_DISABLED": "true",
    }


def is_relative_to(path: Path, root: Path) -> bool:
    try:
        path.relative_to(root)
        return True
    except ValueError:
        return False


def validate_workspace_root(settings: Settings) -> Path:
    workspace_root = settings.workspace_root.expanduser().resolve()
    data_root = Path(settings.data_root).expanduser().resolve()
    if workspace_root == data_root or is_relative_to(workspace_root, data_root):
        raise ValueError("workspace_root must be separate from data_root")
    return workspace_root


def validate_runtime_id(runtime_id: str) -> str:
    if not RUNTIME_ID_RE.match(runtime_id):
        raise ValueError("runtime_id must match %s" % RUNTIME_ID_RE.pattern)
    return runtime_id


class RuntimeManager:
    def __init__(self, settings: Optional[Settings] = None) -> None:
        self.settings = settings or get_settings()

    def workspace_for(self, runtime_id: str) -> Path:
        root = validate_workspace_root(self.settings)
        runtime_id = validate_runtime_id(runtime_id)
        workspace = (root / runtime_id).resolve()
        if not is_relative_to(workspace, root) or workspace == root:
            raise ValueError("runtime workspace escapes workspace_root")
        return workspace

    def render(self, control_plane: ControlPlaneResource, runtime_id: str = "default") -> Dict[str, Any]:
        return render_workspace(control_plane, self.workspace_for(runtime_id))

    def instance(self, runtime_id: str = "default") -> RuntimeInstance:
        if runtime_id in store.runtimes:
            return store.runtimes[runtime_id]
        url = trusted_runtime_url(self.settings)
        instance = RuntimeInstance(id=runtime_id, url=url)
        store.runtimes[runtime_id] = instance
        return instance

    def get_instance(self, runtime_id: str = "default") -> Optional[RuntimeInstance]:
        return store.runtimes.get(runtime_id)

    def start(self, control_plane: ControlPlaneResource, runtime_id: str = "default") -> RuntimeInstance:
        workspace = self.workspace_for(runtime_id)
        host = validate_loopback_host(self.settings.runtime_host)
        port = self.settings.runtime_port
        config = self.render(control_plane, runtime_id)
        config["server"] = {"hostname": host, "port": port}
        instance = self.instance(runtime_id)
        instance.url = trusted_runtime_url(self.settings)
        if self.health(runtime_id).get("healthy"):
            if instance.config == config:
                instance.status = "running"
                return instance
            self.stop(runtime_id)
        env = {key: value for key, value in os.environ.items() if key in SAFE_SUBPROCESS_ENV_KEYS}
        env["OPENCODE_DISABLE_AUTOUPDATE"] = "1"
        env["OPENCODE_CONFIG_CONTENT"] = json_dumps(config)
        env["HYDE_TOOL_BASE_URL"] = runtime_url("127.0.0.1", self.settings.api_port)
        env.update(runtime_aws_env(self.settings))
        command = [
            self.settings.opencode_command,
            "serve",
            "--hostname",
            host,
            "--port",
            str(port),
        ]
        proc = subprocess.Popen(
            command,
            cwd=str(workspace),
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        instance.pid = proc.pid
        instance.status = "starting"
        instance.config = config
        store.runtimes[runtime_id] = instance
        for _ in range(30):
            time.sleep(0.5)
            if self.health(runtime_id).get("healthy"):
                instance.status = "running"
                return instance
            if proc.poll() is not None:
                instance.status = "failed"
                return instance
        return instance

    def stop(self, runtime_id: str = "default") -> RuntimeInstance:
        instance = self.get_instance(runtime_id)
        if instance is None:
            raise KeyError("unknown runtime: %s" % runtime_id)
        if instance.pid:
            try:
                os.kill(instance.pid, signal.SIGTERM)
            except ProcessLookupError:
                pass
        instance.status = "stopped"
        return instance

    def restart(self, control_plane: ControlPlaneResource, runtime_id: str = "default") -> RuntimeInstance:
        self.stop(runtime_id)
        return self.start(control_plane, runtime_id)

    def health(self, runtime_id: str = "default") -> Dict[str, Any]:
        instance = self.instance(runtime_id)
        try:
            base_url = validate_runtime_base_url(instance.url)
            response = httpx.get(base_url + "/global/health", timeout=2)
            if response.status_code == 200:
                return {"healthy": True, "runtime": response.json()}
            return {"healthy": False, "status_code": response.status_code}
        except Exception as exc:
            return {"healthy": False, "error": str(exc)}


def json_dumps(value: Any) -> str:
    import json

    return json.dumps(value)
