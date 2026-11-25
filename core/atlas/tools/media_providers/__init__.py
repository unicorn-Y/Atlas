"""Media provider capability matrix and request pruning.

Public surface:

* :class:`MediaGenProvider` — one image/video provider family and its capability bits.
* :func:`capability_matrix` — family → provider → capability flag map.
* :func:`prune_params` — drop parameters a provider family does not support.
* :func:`record_provider_usage` — hand token-billed usage to a duck-typed meter.
"""

from atlas.tools.media_providers.base import (
    BILLING_REQUEST,
    BILLING_TOKEN,
    CAPABILITY_FLAGS,
    FAMILY_IMAGE,
    FAMILY_VIDEO,
    MediaGenProvider,
)
from atlas.tools.media_providers.pruning import (
    PruneResult,
    prune_params,
    record_provider_usage,
)
from atlas.tools.media_providers.registry import (
    DEFAULT_IMAGE_PROVIDER,
    DEFAULT_VIDEO_PROVIDER,
    MediaProviderRegistry,
    OPENAI_IMAGE_PROVIDER,
    capability_matrix,
    get_provider,
    registry,
    resolve_provider,
)

__all__ = [
    "BILLING_REQUEST",
    "BILLING_TOKEN",
    "CAPABILITY_FLAGS",
    "DEFAULT_IMAGE_PROVIDER",
    "DEFAULT_VIDEO_PROVIDER",
    "FAMILY_IMAGE",
    "FAMILY_VIDEO",
    "MediaGenProvider",
    "MediaProviderRegistry",
    "OPENAI_IMAGE_PROVIDER",
    "PruneResult",
    "capability_matrix",
    "get_provider",
    "prune_params",
    "record_provider_usage",
    "registry",
    "resolve_provider",
]