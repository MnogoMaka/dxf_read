"""Бенчмарк Q8B: снимок 300 экземпляров одного меша. Прогрев + медиана из 3. Запуск в Blender background."""

from __future__ import annotations

import statistics
import sys
import time
from pathlib import Path

import bpy

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "blender_addon"))
from dwgreader_underlay import scene_changes


def measure(fn, runs: int = 3) -> float:
    fn()
    samples = []
    for _ in range(runs):
        start = time.perf_counter()
        fn()
        samples.append(time.perf_counter() - start)
    return statistics.median(samples)


def main() -> None:
    scene = bpy.data.scenes.new("BenchQ8B")
    bpy.context.window.scene = scene
    mesh = bpy.data.meshes.new("BenchShared")
    coords = [(float(i), float(i % 13), float(i % 7)) for i in range(2000)]
    mesh.from_pydata(coords, [], [])
    mesh.update()
    for index in range(300):
        obj = bpy.data.objects.new(f"BenchInst{index}", mesh)
        scene.collection.objects.link(obj)
    bpy.context.view_layer.update()

    def cached():
        scene_changes.capture_scene(scene, {})

    def uncached():
        # старый путь: обход общего меша для каждого объекта отдельно
        for obj in scene.objects:
            scene_changes._object_record(obj, None)

    seconds_cached = measure(cached)
    seconds_uncached = measure(uncached)
    cache: dict = {}
    scene_changes.capture_scene(scene, cache)
    assert cache.get("mesh_walks") == 1, cache.get("mesh_walks")
    print(f"Blender {bpy.app.version_string}, python={sys.version.split()[0]}")
    print(f"Q8B capture_300_instances_2000verts: cached_median={seconds_cached:.4f}s uncached_median={seconds_uncached:.4f}s mesh_walks={cache.get('mesh_walks')}")
    print("BENCH_Q8B_OK")


if __name__ == "__main__":
    main()