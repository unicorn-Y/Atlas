"""Small, pure contracts shared by native and PTC dispatch adapters.

The kernel remains the owner of dispatch and timeout scheduling. These helpers
only make the hook/result boundary explicit so that adapters cannot accidentally
run success hooks or output validation on a failed result.
"""

from .result_policy import DispatchResultKind, classify_dispatch_result, may_replace_result

__all__ = ["DispatchResultKind", "classify_dispatch_result", "may_replace_result"]
