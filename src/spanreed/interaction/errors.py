"""Surface-neutral interaction exceptions.

Plugins must catch these (never ``telegram.error`` types): each surface
adapter translates its transport-specific errors at the boundary, so plugin
code stays unaware of which surface it is talking to.
"""

import datetime


def seconds_of(wait: float | datetime.timedelta) -> float:
    """Return a wait as seconds, whether it is a number or a duration.

    Telegram's library gives the wait of its flood control as a number, and
    from a later version on as a ``timedelta``.
    """
    if isinstance(wait, datetime.timedelta):
        return wait.total_seconds()
    return float(wait)


class UserInteractionPreempted(Exception):
    """The current interaction was preempted by a higher-priority one.

    Raised out of the ``user_interaction()`` context manager (when
    ``propagate_preemption=True``) so background loops can back off and
    retry later.
    """


class SurfaceBusyError(Exception):
    """A surface refused delivery because it is rate-limited or banned.

    The Telegram surface raises this in place of ``telegram.error.RetryAfter``
    (the dispatcher's flood-control fast-fail). ``retry_after`` is the
    suggested wait in seconds before retrying.
    """

    def __init__(self, retry_after: float):
        super().__init__(f"Surface busy; retry after {retry_after:.0f}s")
        self.retry_after = retry_after


class PromptDeliveryError(Exception):
    """No in-scope surface could deliver a prompt to the user."""
