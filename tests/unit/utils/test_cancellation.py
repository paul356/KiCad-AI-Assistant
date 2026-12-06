"""Unit tests for cooperative routing cancellation."""

from __future__ import annotations

import pytest

from kcaa.router.router import RouteFailure
from kcaa.utils.cancellation import CancelToken, RouteCancelled, check_cancel


def test_check_is_noop_before_cancel_and_counts() -> None:
    token = CancelToken()
    assert token.is_set() is False
    token.check()
    token.check("astar")
    assert token.checks == 2


def test_cancelled_token_raises_with_checkpoint_label() -> None:
    token = CancelToken()
    token.cancel()
    assert token.is_set() is True
    with pytest.raises(RouteCancelled) as excinfo:
        token.check("astar")
    assert excinfo.value.where == "astar"
    assert "astar" in str(excinfo.value)


def test_check_cancel_none_is_noop() -> None:
    check_cancel(None, "candidate")


def test_check_cancel_forwards_to_token() -> None:
    token = CancelToken()
    check_cancel(token, "walkaround")
    assert token.checks == 1
    token.cancel()
    with pytest.raises(RouteCancelled, match="walkaround"):
        check_cancel(token, "walkaround")


def test_route_cancelled_is_not_a_route_failure() -> None:
    """A cancelled route must not be reported as a routing failure: the
    tool layer keys failure evidence / ``failed_path`` on ``RouteFailure``."""
    assert not issubclass(RouteCancelled, RouteFailure)
