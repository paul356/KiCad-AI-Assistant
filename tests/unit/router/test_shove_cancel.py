"""Cancellation inside the O(n^2) track-chain merge in the shove engine."""

from __future__ import annotations

import threading

import pytest

from kcaa.router.pns.shove import TrackObstacle, _merge_track_chain, shove_path
from kcaa.utils.cancellation import CancelToken, RouteCancelled


def _chain(n: int, net: str = "N") -> list[TrackObstacle]:
    return [
        TrackObstacle(
            points=((float(i), 0.0), (float(i + 1), 0.0)), width=0.25, net=net, layer="F.Cu"
        )
        for i in range(n)
    ]


def test_merge_chain_is_cancelled_inside_the_merge_stage():
    tracks = _chain(1500)
    token = CancelToken()
    timer = threading.Timer(0.05, token.cancel)
    timer.start()
    try:
        with pytest.raises(RouteCancelled) as excinfo:
            _merge_track_chain(tracks[0], tracks, cancel=token)
    finally:
        timer.cancel()
    assert excinfo.value.where == "shove-merge"


def test_merge_chain_output_is_unchanged_by_the_token():
    tracks = _chain(200)
    plain, plain_group = _merge_track_chain(tracks[0], tracks)
    monitored, monitored_group = _merge_track_chain(tracks[0], tracks, cancel=CancelToken())
    assert monitored.points == plain.points
    assert [id(t) for t in monitored_group] == [id(t) for t in plain_group]


def test_shove_path_output_is_unchanged_by_the_token():
    tracks = _chain(200)
    path = [(100.5, -5.0), (100.5, 5.0)]
    plain = shove_path(path, tracks, width=0.25, clearance=0.2)
    monitored = shove_path(path, tracks, width=0.25, clearance=0.2, cancel=CancelToken())
    assert [t.points for t in monitored.pushed] == [t.points for t in plain.pushed]
    assert [(o.points, d.points) for o, d in monitored.moved_pairs] == [
        (o.points, d.points) for o, d in plain.moved_pairs
    ]
