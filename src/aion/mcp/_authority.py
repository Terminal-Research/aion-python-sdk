"""Request-only evidence for guarding nearest snapshots and dispatch."""

from dataclasses import dataclass
from hashlib import sha256

from aion.api.control_plane.resolution import _check, _headers, _owner
from aion.core.constants import AION_USAGE_ATTRIBUTION_HEADER
from aion.core.exceptions import AionCapabilityResolutionError
from aion.core.runtime.context._execution import _current


@dataclass(frozen=True, repr=False)
class _Stamp:
    """Invocation-only guard. Never put a carrier or bearer fingerprint into a shared key."""

    invocation: object
    owner: object
    execution: object
    carrier: bytes | None
    unknown_credential: bytes | None

    @classmethod
    def create(cls, manager, token, headers, execution):
        current = _current.get()
        owner = _owner(manager, token)
        carrier = headers.get(AION_USAGE_ATTRIBUTION_HEADER)
        return cls(current.identity if current else None, owner, execution,
                   sha256(carrier.encode()).digest() if carrier else None,
                   None if owner else sha256(token.encode()).digest())

    def current(self):
        invocation = _current.get()
        return self.invocation is (invocation.identity if invocation else None)

    @property
    def reusable(self):
        if not self.owner:
            return False
        if not self.carrier:
            return True
        return self.execution is not None and (
            self.execution.kind != "AionAgentIdentity" or self.execution.ion is not None
        )


async def _stamp(manager, token, context):
    headers = _headers(token, context)
    return _Stamp.create(manager, token, headers, await _check(manager, token, headers))


def _snapshot_guard(manager, token, headers, execution):
    expected = _Stamp.create(manager, token, headers, execution)

    async def guard(bearer, context):
        if not expected.current() or expected != await _stamp(manager, bearer, context):
            raise AionCapabilityResolutionError("Reload the nearest MCP snapshot for this invocation.")

    return guard
