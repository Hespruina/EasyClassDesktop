"""易字数本地识别引擎（桌面端自研 ONNX 推理封装）。

模型：YOLO11n 单类字符检测器（``models/textcounter/model.onnx``）。
流程：解码图片 → 超大图先等比缩小 → 1024 切片（85% 重叠）→ 居中灰边填充 →
ONNX 推理 → 跨片 NMS → 字符尺寸一致性过滤 + 中心距去重（两轮）→ 阅读顺序排序。
"""
from __future__ import annotations

import os
import threading
import time
from io import BytesIO
from typing import Any, Dict, List, Optional, Tuple

import numpy as np
from PIL import Image, ImageOps

Image.MAX_IMAGE_PIXELS = 50_000_000

SIDE = 1024
TILE = 1024
STEP = int(TILE * 0.85)
TILE_LIMIT = 24
PAD_GRAY = 114
NMS_IOU = 0.5
MAX_BYTES = 8 * 1024 * 1024
MAX_PIXELS = 50_000_000
THUMB_SIDE = 360
THUMB_QUALITY = 75

THRESHOLDS = {"standard": 0.25, "strict": 0.50, "loose": 0.10}


class EngineError(Exception):
    status = 400

    def __init__(self, message: str, status: Optional[int] = None):
        super().__init__(message)
        if status is not None:
            self.status = status


class ModelMissing(EngineError):
    status = 503


class EngineBusy(EngineError):
    status = 429


class TextCounterEngine:
    def __init__(self, model_path):
        self.model_path = str(model_path)
        self._session = None
        self._lock = threading.Lock()
        self._infer_lock = threading.BoundedSemaphore(2)

    # ---------- 模型会话 ----------

    def _ensure_session(self):
        if self._session is not None:
            return self._session
        with self._lock:
            if self._session is not None:
                return self._session
            if not os.path.isfile(self.model_path):
                raise ModelMissing("识别模型未安装，请联系管理员")
            import onnxruntime as ort

            options = ort.SessionOptions()
            options.intra_op_num_threads = min(4, os.cpu_count() or 4)
            options.inter_op_num_threads = 1
            options.graph_optimization_level = ort.GraphOptimizationLevel.ORT_ENABLE_ALL
            self._session = ort.InferenceSession(
                self.model_path, sess_options=options, providers=["CPUExecutionProvider"]
            )
        return self._session

    def warmup(self) -> bool:
        try:
            self._ensure_session()
            return True
        except Exception:
            return False

    # ---------- 图像预处理 ----------

    @staticmethod
    def _decode(blob: bytes) -> Image.Image:
        if not blob:
            raise EngineError("图片为空，请重新选择")
        if len(blob) > MAX_BYTES:
            raise EngineError("图片超过 8MB，请压缩后重试", 413)
        try:
            with Image.open(BytesIO(blob)) as raw:
                if raw.width * raw.height > MAX_PIXELS:
                    raise EngineError("图片像素过大，请缩小后重试", 413)
                img = ImageOps.exif_transpose(raw).convert("RGB")
                img.load()
                return img
        except EngineError:
            raise
        except Image.DecompressionBombError:
            raise EngineError("图片像素过大，请缩小后重试", 413)
        except Exception:
            raise EngineError("无法识别该图片，请换一张 JPG / PNG 图片", 415)

    @staticmethod
    def _origins(length: int) -> List[int]:
        if length <= TILE:
            return [0]
        starts = list(range(0, length - TILE + 1, STEP))
        if starts[-1] + TILE < length:
            starts.append(length - TILE)
        return starts

    def _work_image(self, img: Image.Image) -> Tuple[Image.Image, float]:
        scale = 1.0
        while scale > 0.2:
            w = max(1, int(round(img.width * scale)))
            h = max(1, int(round(img.height * scale)))
            tiles = len(self._origins(w)) * len(self._origins(h))
            if tiles <= TILE_LIMIT:
                break
            scale *= 0.9
        if scale < 0.999:
            img = img.resize(
                (max(1, int(round(img.width * scale))), max(1, int(round(img.height * scale)))),
                Image.LANCZOS,
            )
            return img, scale
        return img, 1.0

    @staticmethod
    def _letterbox(tile: Image.Image):
        ratio = min(SIDE / tile.width, SIDE / tile.height)
        nw = max(1, int(round(tile.width * ratio)))
        nh = max(1, int(round(tile.height * ratio)))
        resized = tile.resize((nw, nh), Image.BILINEAR)
        canvas = Image.new("RGB", (SIDE, SIDE), (PAD_GRAY, PAD_GRAY, PAD_GRAY))
        dx = (SIDE - nw) // 2
        dy = (SIDE - nh) // 2
        canvas.paste(resized, (dx, dy))
        arr = np.asarray(canvas, dtype=np.float32)
        chw = np.ascontiguousarray(arr.transpose(2, 0, 1)[None] / 255.0)
        return chw, ratio, dx, dy

    # ---------- 后处理 ----------

    @staticmethod
    def _nms(xyxy: np.ndarray, scores: np.ndarray, iou_thr: float) -> List[int]:
        if len(xyxy) == 0:
            return []
        x1, y1, x2, y2 = xyxy[:, 0], xyxy[:, 1], xyxy[:, 2], xyxy[:, 3]
        areas = np.maximum(0.0, x2 - x1) * np.maximum(0.0, y2 - y1)
        order = list(np.argsort(-scores))
        keep: List[int] = []
        while order:
            i = order.pop(0)
            keep.append(int(i))
            if not order:
                break
            rest = np.asarray(order, dtype=np.int64)
            ix1 = np.maximum(x1[i], x1[rest])
            iy1 = np.maximum(y1[i], y1[rest])
            ix2 = np.minimum(x2[i], x2[rest])
            iy2 = np.minimum(y2[i], y2[rest])
            inter = np.maximum(0.0, ix2 - ix1) * np.maximum(0.0, iy2 - iy1)
            union = areas[i] + areas[rest] - inter + 1e-9
            iou = inter / union
            order = [int(rest[k]) for k in range(len(rest)) if iou[k] <= iou_thr]
        return keep

    @staticmethod
    def _refine(xywh: np.ndarray, scores: np.ndarray,
                lo: float = 0.5, hi: float = 1.9, center_ratio: float = 0.42):
        if len(xywh) < 3:
            return xywh, scores
        boxes = xywh.astype(np.float64)
        conf = scores.astype(np.float64)
        for _ in range(2):
            widths, heights = boxes[:, 2], boxes[:, 3]
            med_w, med_h = float(np.median(widths)), float(np.median(heights))
            aspect = widths / np.maximum(heights, 1e-6)
            mask = (
                (widths > med_w * lo) & (widths < med_w * hi)
                & (heights > med_h * lo) & (heights < med_h * hi)
                & (aspect > 0.45) & (aspect < 2.6)
            )
            boxes, conf = boxes[mask], conf[mask]
            if len(boxes) < 3:
                break
            med_w, med_h = float(np.median(boxes[:, 2])), float(np.median(boxes[:, 3]))
            centers_x = boxes[:, 0] + boxes[:, 2] / 2
            centers_y = boxes[:, 1] + boxes[:, 3] / 2
            chosen: List[int] = []
            for idx in np.argsort(-conf):
                idx = int(idx)
                cx, cy = centers_x[idx], centers_y[idx]
                ok = True
                for j in chosen:
                    if abs(cx - centers_x[j]) <= med_w * center_ratio and \
                       abs(cy - centers_y[j]) <= med_h * center_ratio:
                        ok = False
                        break
                if ok:
                    chosen.append(idx)
            boxes, conf = boxes[chosen], conf[chosen]
        return boxes, conf

    @staticmethod
    def _reading_order(boxes: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
        if len(boxes) < 2:
            return boxes
        line_h = max(1.0, float(np.median([b["h"] for b in boxes])))
        order = sorted(range(len(boxes)), key=lambda i: boxes[i]["y"] + boxes[i]["h"] / 2.0)
        rows: List[List[int]] = [[order[0]]]
        for idx in order[1:]:
            prev = rows[-1][-1]
            cy = boxes[idx]["y"] + boxes[idx]["h"] / 2.0
            pcy = boxes[prev]["y"] + boxes[prev]["h"] / 2.0
            if abs(cy - pcy) > line_h * 0.6:
                rows.append([idx])
            else:
                rows[-1].append(idx)
        ordered: List[Dict[str, Any]] = []
        for row in rows:
            row.sort(key=lambda i: boxes[i]["x"])
            ordered.extend(boxes[i] for i in row)
        return ordered

    @staticmethod
    def _thumbnail(img: Image.Image) -> bytes:
        thumb = img.copy()
        thumb.thumbnail((THUMB_SIDE, THUMB_SIDE), Image.LANCZOS)
        buf = BytesIO()
        thumb.save(buf, "JPEG", quality=THUMB_QUALITY, optimize=True)
        return buf.getvalue()

    # ---------- 推理入口 ----------

    def count(self, blob: bytes, sensitivity: str = "standard", want_thumbnail: bool = False) -> Dict[str, Any]:
        if sensitivity not in THRESHOLDS:
            raise EngineError("未知的灵敏度档位")
        if not self._infer_lock.acquire(blocking=False):
            raise EngineBusy("识别服务正忙，请稍后重试")
        try:
            started = time.perf_counter()
            img = self._decode(blob)
            orig_w, orig_h = img.width, img.height
            work, scale = self._work_image(img)
            session = self._ensure_session()
            input_name = session.get_inputs()[0].name
            threshold = THRESHOLDS[sensitivity]

            raw_boxes: List[List[float]] = []
            raw_scores: List[float] = []
            for oy in self._origins(work.height):
                for ox in self._origins(work.width):
                    tile = work.crop(
                        (ox, oy, min(ox + TILE, work.width), min(oy + TILE, work.height))
                    )
                    tensor, ratio, pad_x, pad_y = self._letterbox(tile)
                    output = session.run(None, {input_name: tensor})[0]
                    pred = np.asarray(output)[0].T  # (N, 5): cx, cy, w, h, conf
                    if pred.size == 0:
                        continue
                    conf = pred[:, 4]
                    mask = conf >= threshold
                    if not mask.any():
                        continue
                    pred = pred[mask]
                    conf = conf[mask]
                    cx, cy, bw, bh = pred[:, 0], pred[:, 1], pred[:, 2], pred[:, 3]
                    x1 = (cx - bw / 2.0 - pad_x) / ratio + ox
                    y1 = (cy - bh / 2.0 - pad_y) / ratio + oy
                    x2 = (cx + bw / 2.0 - pad_x) / ratio + ox
                    y2 = (cy + bh / 2.0 - pad_y) / ratio + oy
                    for k in range(len(pred)):
                        raw_boxes.append([float(x1[k]), float(y1[k]), float(x2[k]), float(y2[k])])
                        raw_scores.append(float(conf[k]))

            boxes: List[Dict[str, Any]] = []
            if raw_boxes:
                xyxy = np.asarray(raw_boxes, dtype=np.float64)
                scores = np.asarray(raw_scores, dtype=np.float64)
                kept = self._nms(xyxy, scores, NMS_IOU)
                xyxy, scores = xyxy[kept], scores[kept]
                xywh = np.column_stack([
                    xyxy[:, 0], xyxy[:, 1],
                    np.maximum(0.0, xyxy[:, 2] - xyxy[:, 0]),
                    np.maximum(0.0, xyxy[:, 3] - xyxy[:, 1]),
                ])
                xywh, scores = self._refine(xywh, scores)
                inv = 1.0 / scale if scale else 1.0
                for (x, y, w, h), s in zip(xywh, scores):
                    fx = min(max(0.0, x * inv), float(orig_w))
                    fy = min(max(0.0, y * inv), float(orig_h))
                    fw = max(0.0, min(w * inv, orig_w - fx))
                    fh = max(0.0, min(h * inv, orig_h - fy))
                    boxes.append({
                        "x": int(round(fx)), "y": int(round(fy)),
                        "w": int(round(fw)), "h": int(round(fh)),
                        "conf": round(float(s), 4),
                    })
                boxes = self._reading_order(boxes)

            thumb = self._thumbnail(img) if want_thumbnail else b""
            return {
                "count": len(boxes),
                "boxes": boxes,
                "width": orig_w,
                "height": orig_h,
                "sensitivity": sensitivity,
                "threshold": threshold,
                "elapsed_ms": int((time.perf_counter() - started) * 1000),
                "thumb": thumb,
            }
        finally:
            self._infer_lock.release()
