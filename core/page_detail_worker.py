"""Private process for clipped PDF rendering. Its stdin/stdout are binary pipes."""

import json
import os
import struct
import sys
import time

import fitz


DETAIL_WORKER_ARG = "--rapid-pdf-detail-worker"
TILE_EDGE = 384
TILE_REPLY = struct.Struct("<iiiiidd")  # x, y, width, height, stride, setup ms, raster ms


def file_stamp(path):
    if not path:
        return None
    try:
        stat = os.stat(path)
    except OSError:
        return None
    return os.path.abspath(path), stat.st_dev, stat.st_ino, stat.st_size, stat.st_mtime_ns


def raster_tile(source, scale, pixels):
    clip = fitz.Rect(*(coordinate / scale for coordinate in pixels))
    return source.get_pixmap(matrix=fitz.Matrix(scale, scale), clip=clip, alpha=False)


def _binary_stream(stream, windows_handle, mode):
    if stream is not None:
        return stream.buffer
    # PyInstaller's Windows GUI build leaves sys.stdin/out unset even with a
    # redirected standard handle. QProcess still provides the native pipe.
    import ctypes
    import msvcrt

    get_handle = ctypes.windll.kernel32.GetStdHandle
    get_handle.restype = ctypes.c_void_p
    handle = get_handle(windows_handle)
    fd = msvcrt.open_osfhandle(handle, os.O_BINARY)
    return os.fdopen(fd, mode)


def run():
    fitz.TOOLS.mupdf_display_errors(False)
    fitz.TOOLS.mupdf_display_warnings(False)
    incoming = _binary_stream(sys.stdin, -10, "rb")
    outgoing = _binary_stream(sys.stdout, -11, "wb")
    doc = None
    source = None
    while line := incoming.readline():
        start = time.perf_counter()
        raster_start = start
        try:
            request = json.loads(line)
            if "snapshot_size" in request or "path" in request:
                source = None
                if doc is not None:
                    doc.close()
                    doc = None
                if "snapshot_size" in request:
                    snapshot = incoming.read(request["snapshot_size"])
                    doc = fitz.open("pdf", snapshot)
                    del snapshot
                else:
                    path = request["path"]
                    if file_stamp(path) != tuple(request["stamp"]):
                        raise ValueError("PDF changed before page detail was rendered")
                    doc = fitz.open(path)
                source = doc[request["page"]].get_displaylist()
            if source is None:
                raise ValueError("No page detail source")
            pixels = request["pixels"]
            if not (0 < pixels[2] - pixels[0] <= TILE_EDGE
                    and 0 < pixels[3] - pixels[1] <= TILE_EDGE):
                raise ValueError("Invalid detail tile")
            raster_start = time.perf_counter()
            tile = raster_tile(source, request["scale"], pixels)
            end = time.perf_counter()
            outgoing.write(TILE_REPLY.pack(tile.x, tile.y, tile.width, tile.height, tile.stride,
                                           (raster_start - start) * 1000, (end - raster_start) * 1000))
            outgoing.write(tile.samples_mv)
        except (RuntimeError, ValueError, IndexError, TypeError, KeyError):
            outgoing.write(TILE_REPLY.pack(0, 0, 0, 0, 0, 0, 0))
        outgoing.flush()
    if doc is not None:
        doc.close()


if __name__ == "__main__":
    run()
