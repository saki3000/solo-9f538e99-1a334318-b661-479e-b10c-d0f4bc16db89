"""Runtime configuration.

The console can talk to a real cluster in three ways:

* ``in-cluster`` — the pod's service account (default when running in a pod).
* ``kubeconfig`` — a local kubeconfig file, for an operator workstation.
* ``host`` — an explicit API server URL plus bearer token, which is how the
  bundled simulator is wired up in docker compose.

Environment variables (all optional):

``QUOTA_KUBE_MODE``
    ``in-cluster`` | ``kubeconfig`` | ``host``.  Defaults to ``in-cluster``
    when a service account token exists, otherwise ``kubeconfig``.
``QUOTA_KUBE_HOST``
    API server URL for ``host`` mode.
``QUOTA_KUBE_TOKEN`` / ``QUOTA_KUBE_TOKEN_FILE``
    Bearer token for ``host`` mode.
``QUOTA_KUBE_INSECURE``
    ``1`` to skip TLS verification (simulator only).
``QUOTA_KUBE_CA_CERT``
    Path to a CA bundle for ``host`` mode.
``QUOTA_KUBECONFIG`` / ``QUOTA_KUBE_CONTEXT``
    For ``kubeconfig`` mode.
``QUOTA_SIDE_A`` / ``QUOTA_SIDE_B``
    ``namespace/quota-name`` of the two pre-registered ResourceQuotas.
    Defaults: ``batch-a/pods-quota`` and ``batch-b/pods-quota``.
``QUOTA_SIDE_A_LABEL`` / ``QUOTA_SIDE_B_LABEL``
    Display names for the two sides.
``QUOTA_STATE_FILE``
    Path to the JSON file where orders are persisted.
"""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path

from .models import QuotaSide

SERVICE_ACCOUNT_DIR = Path("/var/run/secrets/kubernetes.io/serviceaccount")


def _side(key: str, label: str) -> QuotaSide:
    raw = os.environ.get(f"QUOTA_SIDE_{key.upper()}") or f"batch-{key}/pods-quota"
    namespace, _, name = raw.partition("/")
    if not namespace or not name:
        raise ValueError(
            f"QUOTA_SIDE_{key.upper()} 必须是 namespace/quota-name 形式，当前为 {raw!r}"
        )
    return QuotaSide(
        key=key,
        label=os.environ.get(f"QUOTA_SIDE_{key.upper()}_LABEL") or label,
        namespace=namespace,
        name=name,
    )


@dataclass(frozen=True)
class Settings:
    mode: str
    host: str | None
    token: str | None
    insecure: bool
    ca_cert: str | None
    kubeconfig: str | None
    context: str | None
    side_a: QuotaSide
    side_b: QuotaSide
    title: str = "Pod 配额划转值班台"

    @property
    def sides(self) -> dict[str, QuotaSide]:
        return {"a": self.side_a, "b": self.side_b}

    @classmethod
    def from_env(cls) -> "Settings":
        mode = os.environ.get("QUOTA_KUBE_MODE")
        if not mode:
            if os.environ.get("QUOTA_KUBE_HOST"):
                mode = "host"
            elif SERVICE_ACCOUNT_DIR.joinpath("token").exists():
                mode = "in-cluster"
            else:
                mode = "kubeconfig"
        token = os.environ.get("QUOTA_KUBE_TOKEN")
        token_file = os.environ.get("QUOTA_KUBE_TOKEN_FILE")
        if not token and token_file:
            path = Path(token_file)
            if path.exists():
                token = path.read_text().strip()
        return cls(
            mode=mode,
            host=os.environ.get("QUOTA_KUBE_HOST"),
            token=token,
            insecure=os.environ.get("QUOTA_KUBE_INSECURE", "") in ("1", "true", "yes"),
            ca_cert=os.environ.get("QUOTA_KUBE_CA_CERT"),
            kubeconfig=os.environ.get("QUOTA_KUBECONFIG") or os.environ.get("KUBECONFIG"),
            context=os.environ.get("QUOTA_KUBE_CONTEXT"),
            side_a=_side("a", "A 端"),
            side_b=_side("b", "B 端"),
            title=os.environ.get("QUOTA_TITLE", "Pod 配额划转值班台"),
        )


def _sa(name: str) -> str | None:
    path = SERVICE_ACCOUNT_DIR / name
    return str(path) if path.exists() else None


def build_client(settings: Settings):
    """Construct the Kubernetes client for the configured mode."""
    from .kube import KubeClient, KubeError

    if settings.mode == "host":
        if not settings.host:
            raise KubeError("QUOTA_KUBE_MODE=host 需要设置 QUOTA_KUBE_HOST")
        return KubeClient.from_host(
            settings.host,
            token=settings.token,
            verify_ssl=not settings.insecure,
            ca_cert=settings.ca_cert or _sa("ca.crt"),
        )
    if settings.mode == "kubeconfig":
        return KubeClient.from_kubeconfig(settings.kubeconfig, settings.context)
    if settings.mode == "in-cluster":
        return KubeClient.from_incluster(
            token=settings.token, ca_cert=settings.ca_cert or _sa("ca.crt")
        )
    raise KubeError(f"未知的 QUOTA_KUBE_MODE: {settings.mode}")
