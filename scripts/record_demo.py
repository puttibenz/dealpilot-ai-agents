"""
Automated Demo Video, GIF & Screenshot Recorder for DealPilot AI Agents.
Launches the FastAPI Web UI, drives the end-to-end pipeline via Playwright,
and exports MP4, GIF, and PNG screenshots into docs/assets/.
"""

from __future__ import annotations

import argparse
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from typing import Optional

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

import av
from PIL import Image
from playwright.sync_api import sync_playwright

ASSETS_DIR = _ROOT / "docs" / "assets"
DATA_DIR = _ROOT / "data"


def _find_free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


def _wait_for_server(url: str, timeout: float = 20.0) -> None:
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=2) as resp:
                if resp.status == 200:
                    return
        except Exception:
            time.sleep(0.25)
    raise RuntimeError(f"Server did not become ready at {url} within {timeout}s")


def _convert_webm_to_mp4_and_gif(
    webm_path: Path, mp4_path: Path, gif_path: Path
) -> None:
    """Transcode Playwright WebM video to H.264 MP4 and optimized README GIF via PyAV + Pillow."""
    frames: list[Image.Image] = []
    source_fps = 25.0

    with av.open(str(webm_path)) as in_container:
        in_stream = in_container.streams.video[0]
        if in_stream.average_rate:
            source_fps = float(in_stream.average_rate)
        width = in_stream.width
        height = in_stream.height

        with av.open(str(mp4_path), mode="w") as out_container:
            out_stream = out_container.add_stream("libx264", rate=int(round(source_fps)))
            out_stream.width = width
            out_stream.height = height
            out_stream.pix_fmt = "yuv420p"
            out_stream.options = {"crf": "23", "preset": "medium"}

            frame_idx = 0
            sample_stride = max(1, int(round(source_fps / 6.0)))
            for frame in in_container.decode(video=0):
                yuv_frame = frame.reformat(width=width, height=height, format="yuv420p")
                for packet in out_stream.encode(yuv_frame):
                    out_container.mux(packet)

                if frame_idx % sample_stride == 0:
                    pil_img = frame.to_image().convert("RGB")
                    pil_img.thumbnail((880, 495), Image.Resampling.LANCZOS)
                    frames.append(pil_img)
                frame_idx += 1

            for packet in out_stream.encode():
                out_container.mux(packet)

    if frames:
        # Cap total GIF frames to keep file size GitHub-friendly while showing full flow
        if len(frames) > 75:
            step = len(frames) / 75.0
            frames = [frames[int(i * step)] for i in range(75)]
        paletted = [
            f.quantize(colors=128, method=Image.Quantize.MEDIANCUT) for f in frames
        ]
        paletted[0].save(
            gif_path,
            save_all=True,
            append_images=paletted[1:],
            optimize=True,
            duration=160,
            loop=0,
        )


def _launch_browser(playwright, executable_path: Optional[str] = None):
    candidates = [
        executable_path,
        os.getenv("PLAYWRIGHT_CHROMIUM_EXECUTABLE"),
        "/usr/bin/google-chrome",
        "/usr/bin/chromium",
        "/usr/bin/chromium-browser",
    ]
    for candidate in candidates:
        if candidate and Path(candidate).exists():
            return playwright.chromium.launch(
                executable_path=candidate,
                headless=True,
                args=["--no-sandbox", "--disable-dev-shm-usage"],
            )
    return playwright.chromium.launch(
        headless=True,
        args=["--no-sandbox", "--disable-dev-shm-usage"],
    )


def record_demo(live: bool = False, search_mode: str = "mock") -> dict:
    ASSETS_DIR.mkdir(parents=True, exist_ok=True)
    port = _find_free_port()
    base_url = f"http://127.0.0.1:{port}"

    # Temporarily remove briefing_sdr001.html so empty dashboard state is captured first
    existing_briefing = DATA_DIR / "briefing_sdr001.html"
    if existing_briefing.exists():
        existing_briefing.unlink()

    env = os.environ.copy()
    env["PYTHONPATH"] = str(_ROOT)
    env["PORT"] = str(port)
    env["SEARCH_MODE"] = search_mode
    env["INTEGRATION_MODE"] = "mock"
    if not live:
        env.pop("GOOGLE_API_KEY", None)
        env.pop("GEMINI_API_KEY", None)

    server_proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "ui.app:app",
            "--host",
            "127.0.0.1",
            "--port",
            str(port),
        ],
        cwd=str(_ROOT),
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )

    webm_video_path: Optional[Path] = None
    try:
        _wait_for_server(f"{base_url}/health", timeout=25.0)
        with tempfile.TemporaryDirectory() as video_tmp:
            with sync_playwright() as pw:
                browser = _launch_browser(pw)
                context = browser.new_context(
                    viewport={"width": 1280, "height": 720},
                    record_video_dir=video_tmp,
                    record_video_size={"width": 1280, "height": 720},
                )
                page = context.new_page()

                # 1. Empty Dashboard
                page.goto(f"{base_url}/?sdr_id=sdr_001", wait_until="networkidle")
                page.wait_for_timeout(1200)
                page.screenshot(path=str(ASSETS_DIR / "demo_dashboard_empty.png"))

                # 2. Trigger Pipeline Runner
                page.click("#run-pipeline-link")
                page.wait_for_url("**/run**", timeout=10000)
                page.wait_for_selector(
                    "#btn-view", state="visible", timeout=180000
                )
                page.wait_for_timeout(1000)
                page.screenshot(path=str(ASSETS_DIR / "demo_pipeline_runner.png"))

                # 3. View Generated Briefing & Scroll Through Cards
                page.click("#btn-view")
                page.wait_for_selector("iframe", timeout=10000)
                page.wait_for_timeout(1500)
                page.screenshot(path=str(ASSETS_DIR / "demo_briefing_dashboard.png"))

                iframe_el = page.frame_locator("iframe")
                # Smoothly scroll report content for video showcase
                for scroll_y in (450, 1050, 1700):
                    page.evaluate(
                        f"document.querySelector('iframe').contentWindow.scrollTo({{top: {scroll_y}, behavior: 'smooth'}})"
                    )
                    page.wait_for_timeout(1100)
                _ = iframe_el

                raw_video = page.video
                context.close()
                if raw_video:
                    webm_video_path = Path(raw_video.path())
                browser.close()

            if webm_video_path and webm_video_path.exists():
                mp4_out = ASSETS_DIR / "dealpilot_demo.mp4"
                gif_out = ASSETS_DIR / "dealpilot_demo.gif"
                _convert_webm_to_mp4_and_gif(webm_video_path, mp4_out, gif_out)
                # Also remove raw webm temp copy inside video_tmp when context exits
            else:
                raise RuntimeError("Playwright did not produce a recorded video.")
    finally:
        server_proc.terminate()
        try:
            server_proc.wait(timeout=5)
        except subprocess.TimeoutExpired:
            server_proc.kill()

    return {
        "empty_screenshot": str(ASSETS_DIR / "demo_dashboard_empty.png"),
        "runner_screenshot": str(ASSETS_DIR / "demo_pipeline_runner.png"),
        "briefing_screenshot": str(ASSETS_DIR / "demo_briefing_dashboard.png"),
        "mp4": str(ASSETS_DIR / "dealpilot_demo.mp4"),
        "gif": str(ASSETS_DIR / "dealpilot_demo.gif"),
    }


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Record DealPilot Web UI & Briefing Demo (MP4, GIF, PNG screenshots)"
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Use live GOOGLE_API_KEY instead of deterministic MCP demo mode",
    )
    parser.add_argument(
        "--search-mode",
        choices=["auto", "live", "mock"],
        default="mock",
        help="Search mode during demo recording (default: mock for fast deterministic capture)",
    )
    args = parser.parse_args()
    outputs = record_demo(live=args.live, search_mode=args.search_mode)
    for k, v in outputs.items():
        size_kb = Path(v).stat().st_size / 1024.0
        print(f"Generated {k}: {v} ({size_kb:.1f} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
