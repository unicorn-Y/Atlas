"""Atlas-owned native transports for cloud model providers.

These modules speak vendor wire protocols directly (Bedrock ``Converse`` over
raw HTTPS, Google ``generateContent`` native, Vertex/Azure Entra keyless auth)
instead of routing through the OpenAI-compatible surface. They are deliberately
independent of the model proxy/CA settings in :mod:`atlas.models.network_transport`:
that module rejects their native API modes while a proxy or custom CA bundle is
configured, because those HTTPX hooks cannot reach these transports.

Optional SDKs (``boto3``/``botocore``, ``google.auth``, ``azure.identity``) are
imported lazily inside the functions that need them. Importing this package
never requires them and never performs network I/O.
"""

from __future__ import annotations

from atlas.models.cloud_transports.common import (
    CloudCompletion,
    CloudTransportError,
    HttpResponse,
    OptionalDependencyError,
    default_http_post,
    iter_sse_json,
    optional_available,
    require_optional,
)

__all__ = [
    "CloudCompletion",
    "CloudTransportError",
    "HttpResponse",
    "OptionalDependencyError",
    "default_http_post",
    "iter_sse_json",
    "optional_available",
    "require_optional",
]
