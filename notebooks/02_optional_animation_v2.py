# /// script
# requires-python = ">=3.12,<3.13"
# dependencies = [
#   "napari[pyqt6]==0.6.6",
#   "napari-animation==0.0.10",
#   "numpy==2.2.6",
#   "pandas==2.3.3",
#   "tifffile==2025.12.20",
#   "scipy==1.18.1",
#   "dask[array]==2026.8.0",
#   "imageio==2.37.4",
#   "imageio-ffmpeg==0.6.0",
#   "pillow==12.3.0",
#   "qtpy==2.4.3",
# ]
# [tool.uv]
# exclude-newer = "2026-09-10T23:59:59Z"
# ///
"""Export a smooth camera tour and a fixed-view acquired-time movie.

Run from any directory (keep this script inside the full workshop checkout)::

    uv run --locked /path/to/napari-workshop/notebooks/02_optional_animation_v2.py

For a quick preview, add ``--steps 4 --frames 3``. Use ``--help`` for options.
If the teaching data are missing, run the repository's scripts/download_data.py
with ``uv run`` and ``--dataset teaching`` first.

Outputs go to a fresh outputs/animation-* directory: rotation.mp4, native
camera-frames/*.png, acquired-time/time-series.mp4, endpoint PNGs, and JSON
provenance. Both movies are 640 x 480, aspect-preserving H.264. The camera tour
holds acquisition frame 10 (zero-based), eases between four views, and fades
DNA to reveal mitochondria and tracks. The second movie restores both channels
and advances acquired frames with a fixed camera.

Annotations (changes from 02_optional_animation.py)
---------------------------------------------------
* The canvas is resized to 4:3 before capture, so frames fill the 640 x 480 movie
  instead of being letterboxed from a near-square canvas with black side bars.
* The scale bar sits bottom-left, is labelled in source voxels, and has a fixed
  length (``--scale-bar-length``, default 100) so it does not jump between nice
  round numbers. It is exact only for structures parallel to the screen; the
  oblique views foreshorten it (about 6-9 % at these angles).
* The axes triad is white (the default cyan/magenta/yellow clashed with the
  magenta mitochondria and cyan particles), has larger bold X/Y/Z labels, and the
  Z label is offset so the end-on Z arrowhead no longer hides it.
* The caption moves to the top right, clear of the axes triad, which napari anchors at
  the volume origin in the top-left of the default view.
* A bottom-right timestamp shows elapsed acquisition time, with frame zero at
  0 s. ``--time-interval`` sets seconds per acquired frame. Without it the dataset
  has no calibrated interval, so 1 s per frame is assumed and the label says so
  ("assumed 1 s/frame") rather than presenting an assumption as a measurement.
  Playback fps is independent of this interval.

The adjacent .py.lock pins transitive dependencies and distribution hashes;
``uv lock --script <this-file>`` deliberately refreshes it. Runs record input
hashes, local helper hashes, installed versions, and view settings. Use the same
checkout, data, Python patch version, and graphics environment when comparing
runs: Qt/OpenGL output is not guaranteed bit-identical across GPUs or displays.
A working desktop/OpenGL session is required; the viewer closes after export.
"""

import argparse
import importlib.metadata
import json
import math
import os
import platform
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, cast

import numpy as np

if TYPE_CHECKING:
    import napari

ROOT = Path(__file__).resolve().parents[1]
MOVIE_ASPECT = 4 / 3  # Both movies are 640 x 480.
CANVAS_SIZE = (800, 600)  # Canvas (width, height) in screen points; keep it 4:3.


def fit_canvas_to_movie(
    viewer: "napari.Viewer", size: tuple[int, int] = CANVAS_SIZE
) -> tuple[int, int]:
    """Resize the 3D canvas to the movies' 4:3 aspect so frames need no padding.

    Parameters
    ----------
    viewer : napari.Viewer
        Open viewer. The layer list and layer controls docks are hidden, which
        has no effect on exported pixels.
    size : tuple of int
        Requested canvas (width, height) in screen points. Keep it 4:3.

    Returns
    -------
    canvas_wh : tuple of int
        Width and height in pixels of a real canvas screenshot, so the result is
        measured rather than assumed. A warning is printed if it is not 4:3.

    Notes
    -----
    Uses napari 0.6.6 private Qt attributes, which the script pins. If they are
    missing, the window is left as it was and the frames are padded as before.
    """
    from qtpy.QtWidgets import QApplication

    try:
        qt_viewer = viewer.window._qt_viewer
        for dock in (qt_viewer.dockLayerList, qt_viewer.dockLayerControls):
            dock.setVisible(False)
        QApplication.processEvents()
        window = viewer.window._qt_window
        current = qt_viewer.canvas.native.size()
        window.resize(
            window.width() + size[0] - current.width(),
            window.height() + size[1] - current.height(),
        )
        QApplication.processEvents()
    except AttributeError as error:
        print(f"Warning: could not resize canvas to 4:3 ({error}); frames will be padded")
    shot = viewer.screenshot(canvas_only=True, flash=False)
    height, width = shot.shape[:2]
    if abs(width / height - MOVIE_ASPECT) > 0.02:
        print(
            f"Warning: canvas is {width} x {height}, not 4:3 (the screen may be too small); "
            "frames will be padded with black bars"
        )
    return width, height


def style_axes(viewer: "napari.Viewer") -> dict[str, object]:
    """Show a white, larger X/Y/Z axes triad whose labels are never hidden.

    napari's default triad is cyan/magenta/yellow (clashing with the magenta
    mitochondria and cyan particles), uses 10 pt labels that become illegible
    after downscaling to 640 x 480, and draws the Z label underneath the
    end-on Z arrowhead in the default view.

    Parameters
    ----------
    viewer : napari.Viewer
        Open 3D viewer.

    Returns
    -------
    settings : dict
        The applied settings, for provenance.

    Notes
    -----
    Public settings (visibility, colour, labels) are always applied. Label size,
    weight, line width, and per-axis label offsets use napari 0.6.6 private vispy
    objects; if those are missing, napari's default sizes are kept.
    """
    viewer.dims.axis_labels = ("frame", "Z", "Y", "X")
    viewer.axes.visible = True
    viewer.axes.colored = False  # White in the dark theme.
    viewer.axes.dashed = False
    viewer.axes.arrows = True
    viewer.axes.labels = True
    # Label offsets from each arrow tip in axis lengths (rows: x, y, z). Z moves up and
    # left, away from the end-on arrowhead that sits on the origin in the default view.
    offsets = np.array([[0.16, 0.0, 0.0], [0.0, 0.16, 0.0], [-0.2, -0.2, 0.0]])
    settings: dict[str, object] = {"colored": False, "label_font_size": 16, "line_width": 4}
    try:
        visuals = viewer.window._qt_viewer.canvas._overlay_to_visual[viewer.axes]
        visual = visuals[0] if isinstance(visuals, list) else visuals
        node = visual.node
        node.text.font_size = 16
        node.text.bold = True
        node.line.set_data(width=4)
        original_set_data = node.set_data

        def set_data(*args: object, **kwargs: object) -> None:
            """Apply napari's data, then replace its uniform label offset."""
            original_set_data(*args, **kwargs)
            tips = np.asarray(node.text.pos, dtype=float) - node._text_offsets
            node.text.pos = tips + offsets[: len(tips)]

        node.set_data = set_data
        visual._on_data_change()
    except (AttributeError, KeyError, IndexError, TypeError) as error:
        print(f"Warning: using napari's default axes size and label placement ({error})")
        settings = {"colored": False, "label_font_size": "napari default"}
    return settings


def style_scale_bar(viewer: "napari.Viewer", length: float) -> dict[str, object]:
    """Show a fixed-length scale bar in source voxels at the bottom left.

    Parameters
    ----------
    viewer : napari.Viewer
        Open viewer whose world coordinates are source voxels.
    length : float
        Bar length in source voxels. A fixed length stops the bar from changing
        between automatically chosen round values during the camera tour.

    Returns
    -------
    settings : dict
        The applied settings, for provenance.

    Notes
    -----
    The bottom-right corner is reserved for the timestamp. The bar is exact only
    for structures parallel to the screen; oblique views foreshorten it. The unit
    label "voxels" is registered with napari's pint registry; if that fails the bar
    shows the bare number instead.
    """
    bar = viewer.scale_bar
    bar.visible = True
    bar.colored = False  # White in the dark theme.
    bar.ticks = True
    bar.box = False
    bar.position = "bottom_left"
    bar.font_size = 14
    bar.length = length
    unit: str | None = "voxel"
    try:
        import pint

        pint.get_application_registry().define("voxel = [voxel_length] = voxels")
        bar.unit = "voxel"
    except Exception as error:  # pint raises several unrelated types here.
        print(f"Warning: scale bar will show the bare number ({error})")
        bar.unit = unit = None
    return {"length_source_voxels": length, "unit_label": unit, "position": "bottom_left"}


def main() -> None:
    """Parse command-line options and export both notebook animations.

    This script entry point composes the workshop's data, rendering, and checksum
    helpers. It owns and closes the viewer, and never replaces existing outputs.

    Returns
    -------
    None
        Movies and provenance are written to the selected output directory.

    Raises
    ------
    SystemExit
        If arguments, the checkout, or dataset checksums are invalid.
    RuntimeError
        If the encoded camera movie fails frame-count, size, or fps validation.
    OSError
        If inputs cannot be read or outputs cannot be written.

    See Also
    --------
    napari_workshop.render.create_scene : Owns scene construction and data loading.
    napari_workshop.render.export_time_series : Exports acquired frames.

    Notes
    -----
    Requires Qt/OpenGL on the main thread. Partial files remain after a failed
    export for inspection, and run.json then records ``"status": "failed"`` with
    the error. The next run must use a fresh output directory.

    Examples
    --------
    Run ``uv run --locked notebooks/02_optional_animation_v2.py --steps 4 --frames 3``
    from the workshop root for a short real-data preview.
    """
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--data", type=Path, default=ROOT / "data/teaching")
    parser.add_argument("--output", type=Path, help="New output directory; never overwritten")
    parser.add_argument("--frame", type=int, default=10, help="Acquired frame for the camera tour")
    parser.add_argument(
        "--steps", type=int, default=40, help="Frames per camera transition (3 transitions)"
    )
    parser.add_argument("--frames", type=int, help="Export only the first N acquired frames")
    parser.add_argument("--camera-fps", type=float, default=20, help="Camera movie playback fps")
    parser.add_argument(
        "--time-fps", type=float, default=5, help="Acquired-time movie playback fps"
    )
    parser.add_argument(
        "--time-interval",
        type=float,
        help=(
            "Seconds per acquired frame for timestamps (frame zero is 0 s). Default: an assumed "
            "1 s, and the on-screen label then says 'assumed'"
        ),
    )
    parser.add_argument(
        "--scale-bar-length",
        type=float,
        default=100,
        help="Scale bar length in source voxels (default: 100)",
    )
    args = parser.parse_args()
    if args.steps < 1 or (args.frames is not None and args.frames < 1):
        parser.error("--steps and --frames must be positive")
    if any(not math.isfinite(fps) or fps <= 0 for fps in (args.camera_fps, args.time_fps)):
        parser.error("Playback fps must be finite and positive")
    interval_assumed = args.time_interval is None
    interval = 1.0 if interval_assumed else args.time_interval
    if not math.isfinite(interval) or interval <= 0:
        parser.error("--time-interval must be finite and positive")
    if not math.isfinite(args.scale_bar_length) or args.scale_bar_length <= 0:
        parser.error("--scale-bar-length must be finite and positive")
    if not (ROOT / "src/napari_workshop/render.py").is_file():
        parser.error("Keep this script in the notebooks directory of the full workshop checkout")
    args.data = args.data.expanduser().resolve()
    if not (args.data / "metadata.json").is_file():
        parser.error(f"Missing {args.data / 'metadata.json'}; download the teaching data first")
    output = (
        (
            args.output
            or ROOT
            / "outputs"
            / datetime.now(timezone.utc).strftime("animation-%Y%m%dT%H%M%S-%fZ")
        )
        .expanduser()
        .resolve()
    )
    if output.exists():
        parser.error(f"Output already exists: {output}. Choose a new --output directory")

    # Select the pinned Qt backend before importing napari/qtpy.
    os.environ["QT_API"] = "pyqt6"
    sys.path.insert(0, str(ROOT / "src"))
    import imageio.v2 as imageio
    import imageio_ffmpeg
    from imageio.plugins.ffmpeg import FfmpegFormat
    from napari.components.overlays import TextOverlay
    from napari.layers import Tracks
    from napari_animation import Animation
    from napari_animation.easing import Easing
    from qtpy.QtWidgets import QApplication

    from napari_workshop.data import image_path
    from napari_workshop.download import checksum, verified
    from napari_workshop.render import create_scene, export_time_series, fit_frame

    metadata = json.loads((args.data / "metadata.json").read_text())
    timepoints = metadata["timepoints"]
    if args.frame not in timepoints:
        parser.error(f"--frame must be one of the acquired frames: {timepoints}")
    if args.frames is not None and args.frames > len(timepoints):
        parser.error(f"--frames exceeds the {len(timepoints)} available frames")
    print("Checking dataset integrity...", flush=True)
    for spec in metadata.get("files", []):
        path = (args.data / spec["name"]).resolve()
        if not path.is_relative_to(args.data) or not verified(path, spec):
            parser.error(f"Dataset checksum/size mismatch or unsafe path: {spec['name']}")
    inputs = [args.data / name for name in ("metadata.json", "detections.csv", "tracks.csv")]
    inputs += [image_path(args.data, channel, t) for channel in (0, 1) for t in timepoints]
    source_files = [Path(__file__).resolve(), Path(__file__).with_suffix(".py.lock")]
    source_files += sorted((ROOT / "src/napari_workshop").glob("*.py"))
    report = {
        "status": "started",
        "created_utc": datetime.now(timezone.utc).isoformat(),
        "arguments": {
            key: str(value) if isinstance(value, Path) else value
            for key, value in vars(args).items()
        },
        "output": str(output),
        "python": sys.version,
        "platform": platform.platform(),
        "packages": dict(
            sorted(
                (d.metadata["Name"] or "unknown", d.version)
                for d in importlib.metadata.distributions()
            )
        ),
        "ffmpeg_version": imageio_ffmpeg.get_ffmpeg_version(),
        "input_sha256": {str(p.relative_to(args.data)): checksum(p, "sha256") for p in inputs},
        "source_sha256": {
            str(p.relative_to(ROOT)): checksum(p, "sha256") for p in source_files if p.is_file()
        },
        "dataset_metadata": metadata,
        "movie_size_wh": [640, 480],
        "easing": "SINE",
        "coordinate_note": "Source voxels; playback fps does not specify acquisition timing",
        "timestamp": {
            "interval_seconds": interval,
            "origin_frame": 0,
            "position": "bottom_right",
            "interval_source": (
                "assumed default of 1 s; not calibrated from the dataset (label says 'assumed')"
                if interval_assumed
                else "--time-interval"
            ),
        },
    }
    output.mkdir(parents=True, exist_ok=False)
    report_path = output / "run.json"
    report_path.write_text(json.dumps(report, indent=2) + "\n")
    viewer, _ = create_scene(args.data)
    try:
        viewer.theme = "dark"
        viewer.window.resize(1100, 850)
        report["canvas_size_wh"] = list(fit_canvas_to_movie(viewer))
        viewer.text_overlay.position = "top_right"
        viewer.text_overlay.font_size = 14
        viewer.text_overlay.color = "white"
        timestamp = TextOverlay(position="bottom_right", visible=True, font_size=16, color="white")
        # napari 0.6.6 exposes additional canvas overlays through this registry.
        # Keep the timestamp separate: export_time_series updates the main text.
        viewer._overlays["acquisition_timestamp"] = timestamp
        # Style after registering the timestamp: adding an overlay rebuilds napari's canvas
        # overlay visuals, which would discard the axes styling applied earlier.
        report["axes"] = style_axes(viewer)
        report["scale_bar"] = style_scale_bar(viewer, args.scale_bar_length)
        assumed = f" (assumed {interval:g} s/frame)" if interval_assumed else ""

        def update_timestamp(event: object = None) -> None:
            """Keep elapsed acquisition time synchronized with the displayed frame."""
            elapsed = viewer.dims.current_step[0] * interval
            timestamp.text = f"t = {elapsed:.2f} s{assumed}"

        viewer.dims.events.current_step.connect(update_timestamp)
        update_timestamp()
        tracks = cast(Tracks, viewer.layers["Tracks"])
        tracks.tail_width = 2.5
        tracks.tail_length = 7
        viewer.dims.set_current_step(0, args.frame)
        viewer.camera.angles = (0, 0, 90)
        QApplication.processEvents()
        viewer.reset_view()
        # Leave breathing room for the oblique views and the axes triad (0.85 before).
        viewer.camera.zoom *= 0.78
        viewer.text_overlay.text = (
            f"CAMERA TOUR | acquired frame {args.frame}\n"
            "DNA: green (fading) | mitochondria: magenta\n"
            "Tracks: supplied associations | source voxels"
        )
        animation = Animation(viewer)
        keyframes = [
            ((0, 0, 90), 1.0),
            ((15, 10, 100), 0.65),
            ((25, 15, 110), 0.0),
            ((0, 0, 90), 1.0),
        ]
        for angles, opacity in keyframes:
            viewer.camera.angles = angles
            viewer.layers["DNA"].opacity = opacity
            animation.capture_keyframe(steps=args.steps, ease=Easing.SINE)
        report["camera_keyframes"] = [
            {"angles": angles, "dna_opacity": opacity} for angles, opacity in keyframes
        ]
        report["camera_center"] = list(viewer.camera.center)
        report["camera_zoom"] = viewer.camera.zoom
        print(f"Rendering camera tour into {output} ...", flush=True)
        animation.animate(str(output / "camera-frames"), canvas_only=True)
        pngs = sorted((output / "camera-frames").glob("*.png"))
        movie = output / "rotation.mp4"
        writer = imageio.get_writer(
            movie,
            fps=args.camera_fps,
            codec="libx264",
            quality=8,
            pixelformat="yuv420p",
            macro_block_size=16,
        )
        with writer:
            for path in pngs:
                writer.append_data(fit_frame(imageio.imread(path)))
        reader = cast(FfmpegFormat.Reader, imageio.get_reader(movie))
        with reader:
            count, info = reader.count_frames(), reader.get_meta_data()
            if (
                count != 3 * args.steps + 1
                or tuple(info["size"]) != (640, 480)
                or not math.isclose(info["fps"], args.camera_fps, rel_tol=0.01, abs_tol=0.01)
            ):
                raise RuntimeError(
                    "Camera movie failed frame-count, dimensions, or fps validation"
                )
        report["camera_movie"] = {"frames": count, "fps": info["fps"], "size_wh": info["size"]}
        viewer.layers["DNA"].opacity = 1.0
        viewer.camera.angles = (15, 20, 100)
        print("Rendering acquired frames with a fixed camera...", flush=True)
        acquired = export_time_series(
            viewer, output / "acquired-time", timepoints[: args.frames], fps=args.time_fps
        )
        report["acquired_time"] = json.loads((acquired.parent / "export.json").read_text())
        report["status"] = "complete"
    except BaseException as error:
        report["status"] = "failed"
        report["error"] = f"{type(error).__name__}: {error}"
        raise
    finally:
        report_path.write_text(json.dumps(report, indent=2) + "\n")
        viewer.close()
    print(f"Verified movies and provenance saved in: {output}", flush=True)


if __name__ == "__main__":
    main()
