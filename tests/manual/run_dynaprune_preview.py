# tests/manual/run_dynaprune_preview.py
"""Runs Stage 1 Ingestion + Stage 2 DynaPrune side-by-side over WebSocket (port 8766)."""

from __future__ import annotations
import asyncio
import base64
import json
import time
import cv2
import numpy as np
import websockets
from websockets.asyncio.server import ServerConnection

import dynaprune
from src.schema import ALL_GRAPH_EDGES, SCHEMA
from src.ingestion import RawHolisticIngestor


def build_pruner(threshold: float = 0.05) -> dynaprune.DynaPrune:
    """Initializes DynaPrune with Echo-Sync's named 75-vertex semantic groups."""
    groups = [
        dynaprune.VertexGroup(
            name="pose",
            indices=list(range(0, 25)),
            weight=0.4,
            threshold_override=None,
        ),
        dynaprune.VertexGroup(
            name="left_hand",
            indices=list(range(25, 46)),
            weight=1.5,
            threshold_override=None,
        ),
        dynaprune.VertexGroup(
            name="right_hand",
            indices=list(range(46, 67)),
            weight=1.5,
            threshold_override=None,
        ),
        dynaprune.VertexGroup(
            name="face",
            indices=list(range(67, 75)),
            weight=0.6,
            threshold_override=None,
        ),
    ]

    return dynaprune.DynaPrune(
        num_vertices=SCHEMA.total_vertices,
        channels=SCHEMA.channels,
        threshold=threshold,
        min_confidence=0.3,
        scale_anchor_pair=(11, 12),
        groups=groups,
        max_consecutive_drops=15,
    )


async def listen_commands(websocket: ServerConnection, pruner: dynaprune.DynaPrune) -> None:
    """Allows live threshold tuning from the browser slider."""
    try:
        async for raw in websocket:
            msg = json.loads(raw)
            if msg.get("type") == "set_threshold":
                pruner.set_threshold(float(msg["value"]))
    except websockets.ConnectionClosed:
        pass


async def stream_telemetry(websocket: ServerConnection) -> None:
    pruner = build_pruner(threshold=0.05)
    cmd_task = asyncio.create_task(listen_commands(websocket, pruner))

    await websocket.send(json.dumps({
        "type": "topology",
        "num_vertices": SCHEMA.total_vertices,
        "edges": ALL_GRAPH_EDGES,
        "threshold": pruner.threshold,
    }))

    ingestor = RawHolisticIngestor(camera_id=0, model_complexity=0, include_image=True)
    input_frames = 0
    kept_frames = 0
    dropped_frames = 0

    try:
        for packet in ingestor.stream():
            input_frames += 1

            t0 = time.perf_counter()
            decision = pruner.evaluate(packet.landmarks)
            prune_us = (time.perf_counter() - t0) * 1_000_000.0

            if decision.keep:
                kept_frames += 1
            else:
                dropped_frames += 1

            img_b64 = None
            if packet.bgr_image is not None:
                ok, buf = cv2.imencode(".jpg", packet.bgr_image, [cv2.IMWRITE_JPEG_QUALITY, 75])
                if ok:
                    img_b64 = base64.b64encode(buf.tobytes()).decode("ascii")

            payload = {
                "type": "telemetry",
                "input_frames": input_frames,
                "kept_frames": kept_frames,
                "dropped_frames": dropped_frames,
                "drop_ratio": round(pruner.drop_ratio(), 4),
                "keep": decision.keep,
                "global_score": round(decision.global_score, 4),
                "triggered_by": decision.triggered_by_group,
                "threshold": round(pruner.threshold, 4),
                "ingest_ms": round(packet.timestamp_ms, 2),
                "prune_us": round(prune_us, 1),
                "landmarks": np.round(packet.landmarks, 4).tolist(),
                "image_jpeg_b64": img_b64,
            }
            await websocket.send(json.dumps(payload))
            await asyncio.sleep(0)
    except websockets.ConnectionClosed:
        pass
    finally:
        cmd_task.cancel()
        ingestor.close()


async def main() -> None:
    print("[*] Stage 1 + Stage 2 (DynaPrune v0.1.0) Monitor active at ws://127.0.0.1:8766")
    print("[*] Open tests/manual/dynaprune_monitor.html in your browser.")
    print("[*] Press Ctrl+C to stop.")

    async with websockets.serve(stream_telemetry, "127.0.0.1", 8766):
        await asyncio.Future()


if __name__ == "__main__":
    try:
        asyncio.run(main())
    except KeyboardInterrupt:
        print("\n[*] Monitor stopped.")