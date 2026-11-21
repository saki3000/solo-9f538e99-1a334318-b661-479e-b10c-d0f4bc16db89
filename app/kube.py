"""Kubernetes access layer.

Everything the console knows about the cluster comes through this adapter.
The simulator in ``simulator/`` speaks the same API shapes, so the console
can be exercised end to end without a real control plane.

Two behaviours are deliberate:

* Reads and writes are limited to the two pre-registered ResourceQuotas, and
  the only write is a merge patch of ``spec.hard.pods``.  The console never
  touches ``status`` — the control plane owns the effective limit.
* A lost or failed write raises :class:`KubeError`.  Because every write is
  "set pods to an absolute target", the caller can always re-read the quota
  and safely decide whether the write already landed.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

from kubernetes import client, config
from kubernetes.client.rest import ApiException

from .models import Quota


class KubeError(RuntimeError):
    pass


def _quantity_int(value: object) -> int | None:
    """Parse a Kubernetes quantity such as ``10`` or ``"10"``."""
    if value is None:
        return None
    try:
        return int(str(value))
    except (TypeError, ValueError):
        return None


def _status_message(exc: ApiException) -> str:
    body = exc.body
    if isinstance(body, bytes):
        try:
            body = body.decode()
        except UnicodeDecodeError:
            body = ""
    if isinstance(body, str) and body:
        try:
            parsed = json.loads(body)
        except ValueError:
            return body[:200]
        if isinstance(parsed, dict) and parsed.get("message"):
            return str(parsed["message"])
    return exc.reason or f"HTTP {exc.status}"


class KubeClient:
    def __init__(self, api: client.ApiClient):
        self._api = api
        self.core = client.CoreV1Api(api)

    # -- construction ------------------------------------------------------
    @classmethod
    def in_cluster(cls) -> "KubeClient":
        try:
            config.load_incluster_config()
        except Exception as exc:  # pragma: no cover - environment dependent
            raise KubeError(f"无法加载集群内配置: {exc}") from exc
        return cls(client.ApiClient())

    @classmethod
    def from_incluster(
        cls, host: str | None = None, token: str | None = None, ca_cert: str | None = None
    ) -> "KubeClient":
        """In-cluster config, with optional explicit host/token for tests."""
        host = host or os.environ.get("KUBERNETES_SERVICE_HOST")
        port = os.environ.get("KUBERNETES_SERVICE_PORT", "443")
        base = f"https://{host}:{port}" if host and not host.startswith("http") else host
        sa_dir = Path("/var/run/secrets/kubernetes.io/serviceaccount")
        sa_token = sa_dir / "token"
        if not token and sa_token.exists():
            token = sa_token.read_text().strip()
        sa_ca = sa_dir / "ca.crt"
        if not ca_cert and sa_ca.exists():
            ca_cert = str(sa_ca)
        if not base:
            try:
                config.load_incluster_config()
                return cls(client.ApiClient())
            except Exception as exc:
                raise KubeError(f"无法加载集群内配置: {exc}") from exc
        if not token:
            raise KubeError("集群内模式缺少 service account token")
        return cls.from_host(base, token=token, ca_cert=ca_cert)

    @classmethod
    def from_kubeconfig(
        cls, path: str | None = None, context: str | None = None
    ) -> "KubeClient":
        try:
            config.load_kube_config(config_file=path, context=context)
        except Exception as exc:
            raise KubeError(f"无法加载 kubeconfig: {exc}") from exc
        return cls(client.ApiClient())

    @classmethod
    def from_host(
        cls,
        host: str,
        token: str | None = None,
        verify_ssl: bool = True,
        ca_cert: str | None = None,
    ) -> "KubeClient":
        conf = client.Configuration(host=host)
        conf.verify_ssl = verify_ssl
        if ca_cert:
            conf.ssl_ca_cert = ca_cert
        if token:
            conf.api_key["authorization"] = token
            conf.api_key_prefix["authorization"] = "Bearer"
        return cls(client.ApiClient(conf))

    # -- ResourceQuota -----------------------------------------------------
    def get_quota(self, namespace: str, name: str) -> Quota | None:
        """Read one ResourceQuota; ``None`` when it does not exist."""
        try:
            rq = self.core.read_namespaced_resource_quota(name, namespace)
        except ApiException as exc:
            if exc.status == 404:
                return None
            raise KubeError(
                f"读取配额 {namespace}/{name} 失败: {exc.status} {_status_message(exc)}"
            ) from exc
        except Exception as exc:  # connection dropped, no response at all
            raise KubeError(f"读取配额 {namespace}/{name} 时未收到应答: {exc}") from exc
        hard = (rq.spec.hard or {}) if rq.spec else {}
        status = rq.status
        status_hard = (status.hard or {}) if status else {}
        used = (status.used or {}) if status else {}
        return Quota(
            namespace=namespace,
            name=name,
            spec_pods=_quantity_int(hard.get("pods")),
            status_pods=_quantity_int(status_hard.get("pods")),
            used_pods=_quantity_int(used.get("pods")) or 0,
        )

    def set_quota_pods(self, namespace: str, name: str, pods: int) -> None:
        """Set ``spec.hard.pods`` to an absolute value (merge patch).

        Only the pods limit is touched; every other hard resource in the
        quota is left as-is.  A lost response raises :class:`KubeError` —
        the write may or may not have landed, and the caller must re-read
        before deciding to retry.
        """
        try:
            self.core.patch_namespaced_resource_quota(
                name,
                namespace,
                {"spec": {"hard": {"pods": str(pods)}}},
                _content_type="application/merge-patch+json",
            )
        except ApiException as exc:
            raise KubeError(
                f"修改配额 {namespace}/{name} 的 pods 上限失败: "
                f"{exc.status} {_status_message(exc)}"
            ) from exc
        except Exception as exc:  # response lost after the server saved
            raise KubeError(
                f"修改配额 {namespace}/{name} 的 pods 上限时未收到应答: {exc}"
            ) from exc
