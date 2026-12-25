"""Benchmark large-document editor workflows with synthetic PDFs and offscreen Qt.

Pass --source to run the same workload against a different RapidPDF checkout.
Use --fixtures to reuse the same files across runs. Each run uses fresh settings.
"""

import argparse
import ctypes
import gc
import json
import math
import os
from pathlib import Path
import statistics
import sys
import tempfile
import time

import fitz


def create_fixture(path: Path, page_count: int, kind: str):
    if path.exists():
        return
    images = []
    if kind == "scan":
        with fitz.open() as originals:
            for variant in range(8):
                page = originals.new_page(width=595, height=842)
                write_sample(page, variant)
                images.append(page.get_pixmap(dpi=175).tobytes("png"))

    with fitz.open() as doc:
        xrefs = [0] * len(images)
        for index in range(page_count):
            wide = kind == "drawing" and index > 0
            width, height = (1684, 2384) if wide else (595, 842)
            page = doc.new_page(width=width, height=height)
            if kind == "scan":
                variant = index % len(images)
                xrefs[variant] = page.insert_image(page.rect, stream=images[variant],
                                                   xref=xrefs[variant])
            else:
                write_sample(page, index)
            if wide:
                shape = page.new_shape()
                for offset in range(100):
                    x = 80 + offset * 15
                    shape.draw_line((x, 220), (x, 2280))
                    shape.draw_line((80, 220 + offset * 20), (1570, 220 + offset * 20))
                shape.finish(width=0.35)
                shape.commit()
        doc.save(path, garbage=3, deflate=True)


def write_sample(page, index: int):
    page.insert_text((42, 70), f"PUMP INSPECTION {index:04d}", fontsize=22)
    text = "Valve ID 417 Inspection route and equipment status"
    for line in range(18):
        page.insert_text((42, 122 + 23 * line), text, fontsize=11)


def memory_mib() -> dict:
    if os.name != "nt":
        return {}
    # PROCESS_MEMORY_COUNTERS uses pointer-sized integers for the byte counts.
    class Counters(ctypes.Structure):
        _fields_ = [("cb", ctypes.c_uint32), ("faults", ctypes.c_uint32)] + [
            (name, ctypes.c_size_t) for name in (
                "peak", "working_set", "peak_paged_pool", "paged_pool",
                "peak_nonpaged_pool", "nonpaged_pool", "page_file", "peak_page_file",
            )
        ]

    counters = Counters()
    counters.cb = ctypes.sizeof(counters)
    kernel = ctypes.WinDLL("kernel32")
    kernel.GetCurrentProcess.restype = ctypes.c_void_p
    query = ctypes.WinDLL("psapi").GetProcessMemoryInfo
    query.argtypes = [ctypes.c_void_p, ctypes.POINTER(Counters), ctypes.c_uint32]
    if not query(kernel.GetCurrentProcess(), ctypes.byref(counters), counters.cb):
        raise ctypes.WinError()
    return {"working_set": round(counters.working_set / 2**20, 1),
            "process_peak": round(counters.peak / 2**20, 1)}


def ms_since(start):
    return (time.perf_counter() - start) * 1000


def summary(times):
    return {"median": round(statistics.median(times), 1),
            "p95": round(sorted(times)[math.ceil(0.95 * len(times)) - 1], 1),
            "samples": len(times)}


def measure(source: Path, paths: dict, profile: Path, runs: int):
    sys.path.insert(0, str(source))
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtCore import QCoreApplication, QEvent
    from PySide6.QtWidgets import QApplication, QMessageBox
    from core.settings import Settings, set_settings
    from ui.main_window import MainWindow
    from ui.theme import apply_theme
    from ui.window_registry import WindowRegistry

    def drain():
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
        app.processEvents()

    def wait_until(predicate):
        start = time.perf_counter()
        while not predicate():
            app.processEvents()
            if ms_since(start) > 90_000:
                raise TimeoutError("RapidPDF did not finish the requested operation")
            time.sleep(0.001)

    app = QApplication([])
    app.setQuitOnLastWindowClosed(False)
    settings = Settings(profile / "settings.json", debounce_ms=0, migrate_legacy=False)
    settings.close.confirm_multiple_tabs = False
    set_settings(settings)
    theme = apply_theme(app)
    MainWindow._should_check_for_updates = lambda self: False
    WindowRegistry.instance().quit_on_last_window = False
    QMessageBox.question = lambda *_args, **_kwargs: QMessageBox.StandardButton.No
    report = {"initial_memory_mib": memory_mib(), "cases": {}}

    for case, path in paths.items():
        timings = {name: [] for name in (
            "open", "cold_page_turn", "warm_revisit", "zoom", "search_first_match",
            "search_complete", "ocr_start", "ocr_cancel",
        )}
        raster_mib = []
        for _ in range(runs):
            start = time.perf_counter()
            window = MainWindow(theme=theme)
            window.resize(1280, 850)
            window.show()
            view = window.view
            if not view.open_path(str(path)):
                raise RuntimeError(f"Could not open benchmark fixture {path}")
            drain()
            timings["open"].append(ms_since(start))
            count = view.page_count()
            turns = sorted({1, 3, count // 2, count - 3, count - 1})
            visited = set()
            for page in turns + [turns[-2], turns[-1]]:
                start = time.perf_counter()
                view.jump_to_page(page)
                view._canvas._flush_pending_render()
                drain()
                group = "warm_revisit" if page in visited else "cold_page_turn"
                timings[group].append(ms_since(start))
                visited.add(page)
                pix = view._canvas._bg_item.pixmap()
                raster_mib.append(pix.width() * pix.height() * 4 / 2**20)
                del pix
            start = time.perf_counter()
            view._canvas.set_fit_mode(None)
            view._canvas.set_view_scale(view.view_scale() * 1.1)
            window.repaint()
            drain()
            timings["zoom"].append(ms_since(start))
            if case.startswith("scan"):
                start = time.perf_counter()
                view.enhance_for_search()
                timings["ocr_start"].append(ms_since(start))
                start = time.perf_counter()
                view._ocr_worker.cancel()
                wait_until(lambda active_view=view: active_view._ocr_thread is None)
                timings["ocr_cancel"].append(ms_since(start))
            else:
                view.open_search()
                term = "PUMP INSPECTION"
                view._search_bar._edit.setText(term)
                start = time.perf_counter()
                view._search_step(1)
                first, complete = [], []
                searcher = view._searcher
                if hasattr(searcher, "first_matches"):
                    searcher.first_matches.connect(lambda *_: first.append(ms_since(start)))
                searcher.results_ready.connect(lambda *_: complete.append(ms_since(start)))
                wait_until(lambda: bool(complete))
                timings["search_first_match"].append(first[0] if first else complete[0])
                timings["search_complete"].append(complete[0])
            window.close()
            window.deleteLater()
            del view, window
            drain()
        gc.collect()
        report["cases"][case] = {
            "ms": {name: summary(values) for name, values in timings.items() if values},
            "max_page_raster_mib": round(max(raster_mib), 1),
            "after_close_memory_mib": memory_mib(),
        }

    window = MainWindow(theme=theme)
    window.show()
    window.open_paths([str(path) for path in paths.values()])
    views = window.document_area().views()
    for view in views:
        window.activate_view(view)
        drain()
    report["multi_tab"] = {"tabs": len(views), "memory_mib": memory_mib()}
    window.close()
    window.deleteLater()
    del view, views, window
    drain()
    gc.collect()
    report["final_memory_mib"] = memory_mib()
    return report


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--source", type=Path, default=Path(__file__).resolve().parents[1])
    parser.add_argument("--fixtures", type=Path, required=True)
    parser.add_argument("--runs", type=int, default=5)
    args = parser.parse_args()
    if args.runs < 1:
        parser.error("--runs must be at least 1")
    args.fixtures.mkdir(parents=True, exist_ok=True)
    cases = {f"{kind}_{count}": (kind, count)
             for kind in ("text", "scan") for count in (500, 1000)}
    cases["mixed_a4_a1"] = ("drawing", 16)
    paths = {case: args.fixtures.resolve() / f"{case}.pdf" for case in cases}
    for case, (kind, count) in cases.items():
        create_fixture(paths[case], count, kind)
    with tempfile.TemporaryDirectory(prefix="rapidpdf-benchmark-") as profile:
        result = measure(args.source.resolve(), paths, Path(profile), args.runs)
    print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
