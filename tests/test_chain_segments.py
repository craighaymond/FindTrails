"""Regression tests for chain_segments (v1.0.30 CPU-freeze fix).

chain_segments orders/orients connected segments end-to-end, merging
segments whose endpoints are within merge_gap_m. Above 180 segments it
must bail out and return the segments unchanged instead of running the
O(N^2) ordering pass that froze the app on long Waymarked routes.
"""
import random
import time

from app.gpx_utils import chain_segments


def _seg(start_idx: int, count: int = 3):
    """Segment of `count` points heading north, 0.001 deg (~111 m) apart."""
    return [(33.400 + 0.001 * i, -111.900) for i in range(start_idx, start_idx + count)]


def test_shuffled_reversed_segments_merge_continuously():
    # Three connected segments covering point indices 0..6, endpoints shared.
    segments = [_seg(4, 3), list(reversed(_seg(0, 3))), _seg(2, 3)]
    chained = chain_segments(segments)

    assert len(chained) == 1
    lats = [round(p[0], 6) for p in chained[0]]
    expected = [round(33.400 + 0.001 * i, 6) for i in range(7)]
    # Continuous in one direction; which end it starts from is arbitrary.
    assert lats in (expected, list(reversed(expected)))


def test_distant_segments_stay_separate():
    near = _seg(0, 3)
    far = [(34.400, -111.900), (34.401, -111.900), (34.402, -111.900)]
    chained = chain_segments([near, far])
    assert len(chained) == 2


def test_over_cap_segments_returned_unchanged_quickly():
    # 500 segments > 180 cap: must not run the O(N^2) ordering pass.
    segments = [_seg(i * 2, 2) for i in range(500)]
    start = time.monotonic()
    chained = chain_segments(segments)
    elapsed = time.monotonic() - start

    assert len(chained) == 500
    assert chained[0] == segments[0]
    assert chained[-1] == segments[-1]
    assert elapsed < 2.0, f"over-cap chain_segments took {elapsed:.2f}s"


def test_long_connected_chain_completes_quickly():
    # 150 connected segments (under the cap), deterministically shuffled
    # and half reversed: ordering must still finish in seconds and
    # produce one continuous line.
    segments = []
    for i in range(150):
        seg = [(33.400 + 0.001 * i, -111.900), (33.400 + 0.001 * (i + 1), -111.900)]
        if i % 2:
            seg.reverse()
        segments.append(seg)
    random.Random(20261223).shuffle(segments)

    start = time.monotonic()
    chained = chain_segments(segments)
    elapsed = time.monotonic() - start

    assert elapsed < 5.0, f"150-segment chain took {elapsed:.2f}s"
    assert len(chained) == 1
    lats = [p[0] for p in chained[0]]
    # Continuous in one direction; starting end is arbitrary.
    assert lats == sorted(lats) or lats == sorted(lats, reverse=True)
    assert {round(lats[0], 6), round(lats[-1], 6)} == {33.400, 33.550}
