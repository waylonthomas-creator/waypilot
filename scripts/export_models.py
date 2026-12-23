#!/usr/bin/env python3
"""Export desktop/game UI detection models to static-shape raw-YOLO ONNX
matching the Strix Halo XDNA 2 FlexMLRT sidecar contract:
  - Single float32 NCHW input: [1, 3, H, W] (static)
  - Single float32 raw YOLO output: [1, 4+C, N] with 4+C >= 6 (no embedded NMS)
  - Opset 17, no external data files

Models exported:
  1. omniparser-icon-320.onnx  (Microsoft OmniParser v2 icon_detect, nc padded 1->2)
  2. omniparser-icon-640.onnx  (Microsoft OmniParser v2 icon_detect, higher res)
  3. yolov8n-320.onnx          (COCO 80-class baseline/game-object detector)
"""
from __future__ import annotations

import shutil
from pathlib import Path

import numpy as np
import onnx
import onnxruntime as ort
import torch
import torch.nn as nn
from huggingface_hub import hf_hub_download
from ultralytics import YOLO

ROOT = Path(__file__).resolve().parent.parent
MODELS_DIR = ROOT / "models"
MODELS_DIR.mkdir(parents=True, exist_ok=True)


def pad_detect_head_nc1_to_nc2(yolo_model: YOLO) -> None:
    """Expand a 1-class Ultralytics Detect head (nc=1) to nc=2 in-place.

    Class 0 keeps exact trained weights/bias; class 1 gets zero weights and
    bias=-20.0 (sigmoid(-20) ~ 2e-9) so predictions are mathematically
    identical while satisfying the XDNA sidecar's [1, >=6, N] contract with
    zero extra ONNX ops.
    """
    detect = yolo_model.model.model[-1]
    if getattr(detect, "nc", None) != 1:
        return
    with torch.no_grad():
        for branch in detect.cv3:
            last_conv = branch[-1]
            assert isinstance(last_conv, nn.Conv2d) and last_conv.out_channels == 1
            new_conv = nn.Conv2d(
                in_channels=last_conv.in_channels,
                out_channels=2,
                kernel_size=last_conv.kernel_size,
                stride=last_conv.stride,
                padding=last_conv.padding,
                dilation=last_conv.dilation,
                groups=last_conv.groups,
                bias=True,
            )
            new_conv.weight.zero_()
            new_conv.weight[0].copy_(last_conv.weight[0])
            new_conv.bias[0].copy_(last_conv.bias[0])
            new_conv.bias[1].fill_(-20.0)
            branch[-1] = new_conv
        detect.nc = 2
        detect.no = detect.nc + detect.reg_max * 4


def verify_onnx_contract(path: Path, expected_h: int, expected_w: int) -> None:
    m = onnx.load(str(path))
    onnx.checker.check_model(m)
    assert len(m.graph.input) == 1
    assert len(m.graph.output) == 1
    in_dims = [d.dim_value for d in m.graph.input[0].type.tensor_type.shape.dim]
    out_dims = [d.dim_value for d in m.graph.output[0].type.tensor_type.shape.dim]
    assert in_dims == [1, 3, expected_h, expected_w], f"Bad input shape: {in_dims}"
    assert len(out_dims) == 3 and out_dims[0] == 1 and out_dims[1] >= 6 and out_dims[2] >= 100, (
        f"Bad output shape: {out_dims}"
    )

    sess = ort.InferenceSession(str(path), providers=["CPUExecutionProvider"])
    dummy = np.zeros((1, 3, expected_h, expected_w), dtype=np.float32)
    out = sess.run(None, {sess.get_inputs()[0].name: dummy})[0]
    assert list(out.shape) == out_dims
    # If nc==2 padded from OmniParser, verify dummy class 1 stays near 0
    if out_dims[1] == 6:
        max_dummy = float(out[0, 5, :].max())
        assert max_dummy < 1e-6, f"Dummy class leaked: {max_dummy}"
    print(f"VERIFIED {path.name}: in={in_dims} out={out_dims} size={path.stat().st_size / 1e6:.2f} MB")


def export_omniparser(imgsz: int, out_name: str, pt_path: str) -> None:
    out_path = MODELS_DIR / out_name
    if out_path.is_file():
        verify_onnx_contract(out_path, imgsz, imgsz)
        return
    model = YOLO(pt_path)
    pad_detect_head_nc1_to_nc2(model)
    exported = Path(
        model.export(
            format="onnx",
            imgsz=imgsz,
            opset=17,
            dynamic=False,
            simplify=True,
            nms=False,
        )
    )
    shutil.move(str(exported), str(out_path))
    verify_onnx_contract(out_path, imgsz, imgsz)


def export_yolov8n(imgsz: int = 320) -> None:
    out_path = MODELS_DIR / f"yolov8n-{imgsz}.onnx"
    if out_path.is_file():
        verify_onnx_contract(out_path, imgsz, imgsz)
        return
    pt_file = MODELS_DIR / "yolov8n.pt"
    model = YOLO(str(pt_file))
    exported = Path(
        model.export(
            format="onnx",
            imgsz=imgsz,
            opset=17,
            dynamic=False,
            simplify=True,
            nms=False,
        )
    )
    shutil.move(str(exported), str(out_path))
    verify_onnx_contract(out_path, imgsz, imgsz)


def main() -> None:
    print("Downloading Microsoft OmniParser-v2.0 icon_detect/model.pt...")
    omni_pt = hf_hub_download(
        repo_id="microsoft/OmniParser-v2.0",
        filename="icon_detect/model.pt",
    )
    print(f"Downloaded: {omni_pt}")
    export_omniparser(320, "omniparser-icon-320.onnx", omni_pt)
    export_omniparser(640, "omniparser-icon-640.onnx", omni_pt)
    export_yolov8n(320)


if __name__ == "__main__":
    main()
