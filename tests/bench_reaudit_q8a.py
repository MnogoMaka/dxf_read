"""Бенчмарк Q8A: cluster_boxes. Прогрев + медиана из 3. Запуск в .venv, без Blender."""

from __future__ import annotations

import statistics
import sys
import time
import tracemalloc
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "blender_addon" / "dwgreader_underlay"))
from placement_math import cluster_boxes


def measure(fn, runs: int = 3) -> float:
    fn()  # прогрев
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def vertical_row(count: int):
    return [(0.0, float(i) * 3.0, 2.0, float(i) * 3.0 + 2.0) for i in range(count)]


def main() -> None:
    print(f"python={sys.version.split()[0]} platform={sys.platform}")
    for count in (1000, 2000, 4000):
        boxes = vertical_row(count)
        seconds = measure(lambda: cluster_boxes(boxes, 1.0))
        groups = cluster_boxes(boxes, 1.0)
        assert groups == [list(range(count))], "вертикальный ряд должен остаться одной группой"
        print(f"Q8A vertical_row n={count}: median={seconds:.4f}s groups={len(groups)}")

    single = [(0.0, 0.0, 300.0, 300.0)]
    seconds = measure(lambda: cluster_boxes(single, 1.0))
    tracemalloc.start()
    cluster_boxes(single, 1.0)
    _current, peak = tracemalloc.get_traced_memory()
    tracemalloc.stop()
    print(f"Q8A single_bbox_300x300: median={seconds:.4f}s peak={peak / 1024 / 1024:.3f}MiB")

    mixed = [(0.0, 0.0, 300.0, 300.0), (-1000.0, -50.0, 1000.0, -45.0)] + vertical_row(500)
    seconds = measure(lambda: cluster_boxes(mixed, 1.0))
    print(f"Q8A mixed_large_small n={len(mixed)}: median={seconds:.4f}s")
    print("BENCH_Q8A_OK")


if __name__ == "__main__":
    main()