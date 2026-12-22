"""Backtracking resolution for micropip clients."""

from typing import override

from .._vendored.packaging.src.packaging.requirements import Requirement
from ..resolution import Resolution
from ..resolver import BaseResolver, parse_requirement
from ..wheelinfo import WheelInfo

type Roots = list[tuple[str, Requirement]]


class NabResolver(BaseResolver):
    """Resolve one installation request using the bundled nab resolver."""

    @override
    async def resolve(self) -> Resolution:
        roots: Roots = []
        for text in self.request.requirements:
            req = parse_requirement(text)
            if req is None:
                name = WheelInfo.from_url(text).name
                req = Requirement(f"{name} @ {text}")

            if not req.marker or req.marker.evaluate(self.ctx):
                roots.append((text, req))

        # Import the solver only when the client resolves a request.
        from ._catalogue import Catalogue
        from ._search import resolve

        return await resolve(Catalogue(self), roots)
