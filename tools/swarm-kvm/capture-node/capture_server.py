"""Capture-node HTTP service: on-demand V4L2 frame grabs for swarm KVM.

Exposes:
    GET /frame   JPEG grab (optional settle=true frame-diff stabilization)
    GET /ocr     Optional lightweight OCR (graceful 503 if unavailable)
    GET /health  Liveness probe

Run with --mock for hardware-free operation (scripted frames, fake OCR).
"""

from __future__ import annotations

import argparse
import os
import shutil
from typing import Optional

from fastapi import FastAPI, HTTPException, Query, Response
from fastapi.responses import JSONResponse

try:
    from capture import (
        FrameSource,
        MockFrameSource,
        V4L2FrameSource,
        grab_frame,
    )
except ImportError:
    from tools_swarm_kvm_capture.capture import (
        FrameSource,
        MockFrameSource,
        V4L2FrameSource,
        grab_frame,
    )


def _mock_frames():
    """Generate a simple 640x480 solid-color frame for mock mode."""
    try:
        import cv2
        import numpy as np

        img = np.zeros((480, 640, 3), dtype=np.uint8)
        img[:] = (64, 64, 128)
        cv2.putText(img, "MOCK CAPTURE", (150, 240), cv2.FONT_HERSHEY_SIMPLEX, 1.0, (255, 255, 255), 2)
        _, buf = cv2.imencode(".jpg", img)
        return buf.tobytes()
    except ImportError:
        return b"\xff\xd8\xff\xe0" + b"\x00" * 100  # minimal JPEG marker


def _mock_ocr(frame: bytes) -> str:
    """Return a canned OCR string in mock mode."""
    return "MOCK OCR: BIOS SETUP UTILITY"


def create_app(
    frame_source: Optional[FrameSource] = None,
    ocr_enabled: Optional[bool] = None,
    mock: bool = False,
) -> FastAPI:
    """Factory for the capture-node FastAPI app."""
    app = FastAPI(title="Swarm KVM Capture Node", version="1.0.0")

    if frame_source is None:
        if mock:
            frame_source = MockFrameSource([_mock_frames()])
        else:
            device = os.environ.get("CAPTURE_DEVICE", "/dev/video0")
            frame_source = V4L2FrameSource(device=device)

    if ocr_enabled is None:
        ocr_enabled = shutil.which("tesseract") is not None

    @app.get("/frame")
    def get_frame(
        settle: bool = Query(False, description="Wait for two consecutive frames to match"),
        threshold: float = Query(2.0, ge=0.0, le=255.0, description="Max pixel diff to consider settled"),
        poll_interval: float = Query(0.15, ge=0.01, le=2.0, description="Polling interval in seconds"),
        timeout: float = Query(5.0, ge=0.1, le=30.0, description="Max wait time in seconds"),
    ) -> Response:
        result = grab_frame(
            frame_source,
            settle=settle,
            threshold=threshold,
            poll_interval=poll_interval,
            timeout=timeout,
        )
        return Response(
            content=result.frame,
            media_type="image/jpeg",
            headers={
                "X-Settled": str(result.settled).lower(),
                "X-Polls": str(result.polls),
                "X-Elapsed-Ms": str(int(result.elapsed_s * 1000)),
            },
        )

    @app.get("/ocr")
    def get_ocr() -> JSONResponse:
        if not ocr_enabled:
            raise HTTPException(status_code=503, detail="OCR unavailable (tesseract not installed)")
        # Grab a frame
        result = grab_frame(frame_source, settle=True)
        if mock:
            text = _mock_ocr(result.frame)
        else:
            try:
                import pytesseract
                from PIL import Image
                import io

                img = Image.open(io.BytesIO(result.frame))
                text = pytesseract.image_to_string(img)
            except ImportError:
                raise HTTPException(status_code=503, detail="OCR dependencies not available")
            except Exception as e:
                raise HTTPException(status_code=500, detail=f"OCR failed: {e}")
        return JSONResponse({"text": text})

    @app.get("/health")
    def health() -> JSONResponse:
        return JSONResponse(
            {
                "status": "healthy",
                "mock": mock,
                "ocr_enabled": ocr_enabled,
                "device": getattr(frame_source, "device", "mock"),
            }
        )

    return app


def main():
    parser = argparse.ArgumentParser(description="Swarm KVM Capture Node")
    parser.add_argument("--mock", action="store_true", help="Run in mock mode (no hardware)")
    parser.add_argument("--host", default="0.0.0.0", help="Bind address")
    parser.add_argument("--port", type=int, default=8095, help="Listen port")
    parser.add_argument("--device", default="/dev/video0", help="V4L2 device path")
    parser.add_argument("--ocr", action="store_true", help="Enable OCR (requires tesseract)")
    args = parser.parse_args()

    if not args.mock and not os.path.exists(args.device):
        print(f"Warning: {args.device} not found; use --mock for testing")

    app = create_app(
        frame_source=V4L2FrameSource(device=args.device) if not args.mock else None,
        ocr_enabled=args.ocr,
        mock=args.mock,
    )

    import uvicorn

    uvicorn.run(app, host=args.host, port=args.port, log_level="info")


if __name__ == "__main__":
    main()
