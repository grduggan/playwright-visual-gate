#!/usr/bin/env python3
"""Zero-LLM-token headless Chromium visual & functional QA gate.

Captures mobile (390x844) and desktop (1440x900) screenshots via Playwright
against a target URL, static directory (--dir), or preview command (--cmd),
and fails closed on console errors, uncaught pageerror exceptions, HTTP >= 400
responses, horizontal overflow (scrollWidth > innerWidth), broken <img> tags,
or Pillow pixel-diff regressions exceeding --threshold.
"""

from __future__ import annotations

import argparse
import functools
import http.server
import json
import os
import shutil
import signal
import socketserver
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from PIL import Image, ImageChops
from playwright.sync_api import sync_playwright

VIEWPORTS: tuple[tuple[str, int, int], ...] = (
    ("mobile", 390, 844),
    ("desktop", 1440, 900),
)


class QuietHTTPRequestHandler(http.server.SimpleHTTPRequestHandler):
    """Static file handler that suppresses noisy stderr request logs."""

    def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
        return


class ThreadedTCPServer(socketserver.ThreadingMixIn, http.server.HTTPServer):
    daemon_threads = True
    allow_reuse_address = True


@dataclass
class ViewportResult:
    viewport: str
    route: str
    width: int
    height: int
    screenshot: str
    console_errors: list[str] = field(default_factory=list)
    page_errors: list[str] = field(default_factory=list)
    http_errors: list[str] = field(default_factory=list)
    horizontal_overflow: bool = False
    scroll_width: int = 0
    inner_width: int = 0
    broken_images: list[dict[str, Any]] = field(default_factory=list)
    baseline_diff_ratio: float | None = None
    baseline_error: str | None = None

    @property
    def passed(self) -> bool:
        return (
            not self.console_errors
            and not self.page_errors
            and not self.http_errors
            and not self.horizontal_overflow
            and not self.broken_images
            and self.baseline_error is None
        )


def sanitize_route_prefix(route: str) -> str:
    """Return a filename prefix for non-root routes, or empty string for '/'."""
    cleaned = route.strip().strip("/")
    if not cleaned:
        return ""
    safe = "".join(ch if ch.isalnum() or ch in ("-", "_") else "-" for ch in cleaned)
    return f"{safe.strip('-')}-" if safe.strip("-") else ""


def screenshot_filename(route: str, label: str, width: int, height: int) -> str:
    prefix = sanitize_route_prefix(route)
    return f"{prefix}{label}-{width}x{height}.png"


def compute_pixel_diff_ratio(current_path: Path, baseline_path: Path) -> tuple[float, str | None]:
    """Compare two PNGs with Pillow and return (diff_ratio, error_message_if_size_mismatch)."""
    with Image.open(current_path) as cur_raw, Image.open(baseline_path) as base_raw:
        cur = cur_raw.convert("RGBA")
        base = base_raw.convert("RGBA")
        if cur.size != base.size:
            return 1.0, (
                f"Screenshot size mismatch for {current_path.name}: "
                f"current={cur.size[0]}x{cur.size[1]} vs baseline={base.size[0]}x{base.size[1]}"
            )
        diff = ImageChops.difference(cur, base).convert("L")
        mask = diff.point(lambda p: 255 if p > 0 else 0)
        changed_pixels = mask.histogram()[255]
        total_pixels = cur.size[0] * cur.size[1]
        if total_pixels == 0:
            return 0.0, None
        return changed_pixels / total_pixels, None


def wait_for_url(url: str, timeout: float) -> None:
    """Poll an HTTP URL until it responds or timeout expires."""
    deadline = time.monotonic() + timeout
    last_exc: Exception | None = None
    while time.monotonic() < deadline:
        try:
            with urllib.request.urlopen(url, timeout=1.5) as resp:
                if resp.status < 500:
                    return
        except urllib.error.HTTPError as exc:
            if exc.code < 500:
                return
            last_exc = exc
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
        time.sleep(0.2)
    raise TimeoutError(f"Timed out waiting for {url} after {timeout:.1f}s ({last_exc})")


def start_static_server(directory: Path) -> tuple[ThreadedTCPServer, threading.Thread, str]:
    """Serve a static directory on 127.0.0.1 with an ephemeral port."""
    if not directory.is_dir():
        raise FileNotFoundError(f"Static directory does not exist: {directory}")
    handler = functools.partial(QuietHTTPRequestHandler, directory=str(directory))
    server = ThreadedTCPServer(("127.0.0.1", 0), handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return server, thread, f"http://127.0.0.1:{port}"


def terminate_process_group(proc: subprocess.Popen[str]) -> None:
    """Cleanly terminate a spawned server process and its process group."""
    if proc.poll() is not None:
        return
    try:
        os.killpg(os.getpgid(proc.pid), signal.SIGTERM)
        proc.wait(timeout=5)
    except Exception:  # noqa: BLE001
        try:
            os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
            proc.wait(timeout=3)
        except Exception:  # noqa: BLE001
            pass


def run_qa(
    *,
    base_url: str,
    slug: str,
    out_dir: Path,
    routes: list[str],
    baseline_dir: Path | None,
    threshold: float,
    update_baselines: bool,
    wait_ms: int,
    full_page: bool,
) -> list[ViewportResult]:
    """Run Playwright headless Chromium checks across mobile and desktop viewports."""
    shot_dir = out_dir / slug
    shot_dir.mkdir(parents=True, exist_ok=True)
    if update_baselines and baseline_dir is not None:
        baseline_dir.mkdir(parents=True, exist_ok=True)

    results: list[ViewportResult] = []
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=True)
        try:
            for route in routes:
                target_url = urllib.parse.urljoin(base_url.rstrip("/") + "/", route.lstrip("/"))
                for label, width, height in VIEWPORTS:
                    filename = screenshot_filename(route, label, width, height)
                    shot_path = shot_dir / filename
                    res = ViewportResult(
                        viewport=label,
                        route=route,
                        width=width,
                        height=height,
                        screenshot=str(shot_path),
                    )
                    context = browser.new_context(viewport={"width": width, "height": height})
                    try:
                        page = context.new_page()
                        page.on(
                            "console",
                            lambda msg, r=res: r.console_errors.append(msg.text)
                            if msg.type == "error"
                            else None,
                        )
                        page.on(
                            "pageerror",
                            lambda exc, r=res: r.page_errors.append(str(exc)),
                        )
                        page.on(
                            "response",
                            lambda resp, r=res: r.http_errors.append(f"{resp.status} {resp.url}")
                            if resp.status >= 400
                            else None,
                        )

                        nav_resp = page.goto(target_url, wait_until="load", timeout=30000)
                        if nav_resp is None:
                            res.http_errors.append(f"No response returned for {target_url}")
                        page.evaluate("() => document.fonts ? document.fonts.ready : Promise.resolve()")
                        if wait_ms > 0:
                            page.wait_for_timeout(wait_ms)

                        dom_metrics = page.evaluate(
                            """() => {
                                const scrollWidth = document.documentElement.scrollWidth;
                                const innerWidth = window.innerWidth;
                                const brokenImages = Array.from(document.querySelectorAll('img'))
                                    .map(img => ({
                                        src: img.currentSrc || img.getAttribute('src') || '',
                                        complete: img.complete,
                                        naturalWidth: img.naturalWidth
                                    }))
                                    .filter(img => !img.complete || img.naturalWidth === 0);
                                return { scrollWidth, innerWidth, brokenImages };
                            }"""
                        )
                        res.scroll_width = int(dom_metrics["scrollWidth"])
                        res.inner_width = int(dom_metrics["innerWidth"])
                        res.horizontal_overflow = res.scroll_width > res.inner_width
                        res.broken_images = list(dom_metrics["brokenImages"])

                        page.screenshot(path=str(shot_path), full_page=full_page)
                    finally:
                        context.close()

                    if baseline_dir is not None:
                        base_path = baseline_dir / filename
                        if update_baselines:
                            shutil.copy2(shot_path, base_path)
                            res.baseline_diff_ratio = 0.0
                        elif not base_path.is_file():
                            res.baseline_error = f"Missing baseline screenshot: {base_path}"
                        else:
                            diff_ratio, size_err = compute_pixel_diff_ratio(shot_path, base_path)
                            res.baseline_diff_ratio = diff_ratio
                            if size_err is not None:
                                res.baseline_error = size_err
                            elif diff_ratio > threshold:
                                res.baseline_error = (
                                    f"Visual diff {diff_ratio:.6f} exceeds threshold {threshold:.6f} "
                                    f"against {base_path}"
                                )

                    results.append(res)
        finally:
            browser.close()
    return results


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Headless Chromium visual & functional QA harness."
    )
    parser.add_argument("--url", default=None, help="Target URL to inspect.")
    parser.add_argument("--dir", default=None, help="Static directory to auto-serve over HTTP.")
    parser.add_argument(
        "--cmd",
        default=None,
        help="Shell command to start a preview/dev server (requires --url).",
    )
    parser.add_argument(
        "--slug",
        default="default",
        help="Slug for screenshot output subdirectory (.tmp/qa-screenshots/<slug>/).",
    )
    parser.add_argument(
        "--out-dir",
        default=".tmp/qa-screenshots",
        help="Root directory for captured PNG screenshots (default: .tmp/qa-screenshots).",
    )
    parser.add_argument(
        "--routes",
        nargs="+",
        default=["/"],
        help="One or more route paths to capture (default: /).",
    )
    parser.add_argument(
        "--baseline-dir",
        default=None,
        help="Optional directory containing baseline PNGs for Pillow pixel-diff.",
    )
    parser.add_argument(
        "--threshold",
        type=float,
        default=0.005,
        help="Maximum allowed pixel-diff ratio (default: 0.005).",
    )
    parser.add_argument(
        "--update-baselines",
        action="store_true",
        help="Write/overwrite baseline PNGs in --baseline-dir instead of failing on diff.",
    )
    parser.add_argument(
        "--wait-ms",
        type=int,
        default=250,
        help="Post-load/fonts-ready settle delay in milliseconds (default: 250).",
    )
    parser.add_argument(
        "--startup-timeout",
        type=float,
        default=20.0,
        help="Seconds to wait for --cmd server readiness (default: 20.0).",
    )
    parser.add_argument(
        "--no-full-page",
        action="store_true",
        help="Capture viewport-only screenshots instead of fullPage.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON report to stdout.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.dir and args.url:
        parser.error("Pass either --dir or --url (not both).")
    if args.dir and args.cmd:
        parser.error("Pass either --dir or --cmd (not both).")
    if args.cmd and not args.url:
        parser.error("--cmd requires --url so the harness knows where to connect.")
    if not args.dir and not args.url:
        parser.error("Must provide --url or --dir.")
    if args.update_baselines and not args.baseline_dir:
        parser.error("--update-baselines requires --baseline-dir.")

    static_server: ThreadedTCPServer | None = None
    cmd_proc: subprocess.Popen[str] | None = None
    try:
        if args.dir:
            static_server, _, target_url = start_static_server(Path(args.dir).resolve())
        elif args.cmd:
            cmd_proc = subprocess.Popen(
                args.cmd,
                shell=True,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                text=True,
                start_new_session=True,
            )
            target_url = args.url
            wait_for_url(target_url, timeout=args.startup_timeout)
        else:
            target_url = args.url

        results = run_qa(
            base_url=target_url,
            slug=args.slug,
            out_dir=Path(args.out_dir),
            routes=args.routes,
            baseline_dir=Path(args.baseline_dir) if args.baseline_dir else None,
            threshold=args.threshold,
            update_baselines=args.update_baselines,
            wait_ms=args.wait_ms,
            full_page=not args.no_full_page,
        )
    finally:
        if static_server is not None:
            static_server.shutdown()
            static_server.server_close()
        if cmd_proc is not None:
            terminate_process_group(cmd_proc)

    all_passed = all(r.passed for r in results)
    if args.json:
        payload = {
            "slug": args.slug,
            "passed": all_passed,
            "results": [asdict(r) | {"passed": r.passed} for r in results],
        }
        print(json.dumps(payload, indent=2))
    else:
        for r in results:
            status = "PASS" if r.passed else "FAIL"
            diff_str = f" diff={r.baseline_diff_ratio:.6f}" if r.baseline_diff_ratio is not None else ""
            print(f"[{status}:{args.slug}] {r.route} {r.viewport} ({r.width}x{r.height}){diff_str} -> {r.screenshot}")
            if not r.passed:
                for err in r.console_errors:
                    print(f"  console.error: {err}", file=sys.stderr)
                for err in r.page_errors:
                    print(f"  pageerror: {err}", file=sys.stderr)
                for err in r.http_errors:
                    print(f"  http>=400: {err}", file=sys.stderr)
                if r.horizontal_overflow:
                    print(
                        f"  overflow: scrollWidth={r.scroll_width} > innerWidth={r.inner_width}",
                        file=sys.stderr,
                    )
                for img in r.broken_images:
                    print(f"  broken_img: {img}", file=sys.stderr)
                if r.baseline_error:
                    print(f"  baseline: {r.baseline_error}", file=sys.stderr)

    return 0 if all_passed else 1


if __name__ == "__main__":
    raise SystemExit(main())
