"""Отдельный замер расстановки. Не входит в unittest discover: имя не test_*.py."""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay"))

from placement_math import cluster_boxes, compose_playground


def _median(action, repeats: int = 3) -> float:
    action()
    samples = []
    for _index in range(repeats):
        started = time.perf_counter()
        action()
        samples.append(time.perf_counter() - started)
    return statistics.median(samples)


def _column(count: int) -> list[tuple[float, float, float, float]]:
    return [(0.0, index * 2.0, 1.0, index * 2.0 + 1.0) for index in range(count)]


def _rectangle(width: float, depth: float) -> tuple[list, list]:
    return (
        [(0.0, 0.0, 0.0), (width, 0.0, 0.0), (width, depth, 0.0), (0.0, depth, 0.0)],
        [(0, 1, 2, 3)],
    )


def _concave() -> tuple[list, list]:
    return (
        [
            (0.0, 0.0, 0.0),
            (18.0, 0.0, 0.0),
            (18.0, 6.0, 0.0),
            (6.0, 6.0, 0.0),
            (6.0, 14.0, 0.0),
            (0.0, 14.0, 0.0),
        ],
        [(0, 1, 2, 3, 4, 5)],
    )


ASSETS = [
    {
        "id": "swing",
        "width": 2.0,
        "depth": 1.2,
        "clearance": [0.8, 0.8, 0.8, 0.8],
        "motion": "static",
        "role": "activity",
        "fall_height": 0.4,
    }
]


def main() -> None:
    print("cluster_boxes vertical gap=1.5, warmup + median of 3")
    for count in (1000, 2000, 4000):
        boxes = _column(count)
        elapsed = _median(lambda boxes=boxes: cluster_boxes(boxes, 1.5))
        print(f"  {count}: {elapsed:.4f}s")
    print("compose_playground seed=73 clearance_scale=0.75 layout=single, warmup + median of 3")
    for label, geometry in (
        ("18x14", _rectangle(18.0, 14.0)),
        ("40x30", _rectangle(40.0, 30.0)),
        ("concave", _concave()),
    ):
        vertices, faces = geometry
        elapsed = _median(
            lambda vertices=vertices, faces=faces: compose_playground(
                vertices, faces, ASSETS, seed=73, clearance_scale=0.75, layout="single",
            )
        )
        print(f"  {label}: {elapsed:.4f}s")


if __name__ == "__main__":
    main()
