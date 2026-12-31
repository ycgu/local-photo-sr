#!/usr/bin/env python3
"""本地照片修复与超分辨率工具：Gemini 图像编辑 + 原图色彩还原。"""
from __future__ import annotations

import argparse
import io
import logging
import math
import os
import random
import re
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable

import cv2
import numpy as np
from dotenv import load_dotenv
from PIL import Image, ImageCms, ImageOps, UnidentifiedImageError

APP_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent)
DEFAULT_MODEL = "gemini-nano-banana-2.1"
KEY_PLACEHOLDER = "把你的API密钥填在这里"
EXTENSIONS = {
    ".jpg", ".jpeg", ".png", ".webp", ".tif", ".tiff", ".bmp",
    ".avif", ".mpo", ".gif", ".jp2", ".j2k",
}
SUPPORTED_FORMATS_TEXT = "JPG、PNG、WEBP、TIFF、BMP、AVIF、MPO、GIF、JPEG 2000"
LONG_SIDE = {"1K": 1280, "2K": 2560, "4K": 3840, "6K": 5120, "8K": 7680}
DEFAULT_WM_BOX = (0.68, 0.88, 1.0, 1.0)
MAX_PIXELS = 100_000_000
SRGB_PROFILE = ImageCms.ImageCmsProfile(ImageCms.createProfile("sRGB"))
SRGB_BYTES = SRGB_PROFILE.tobytes()
BASE_RATIOS = ("1:1", "2:3", "3:2", "3:4", "4:3", "4:5", "5:4", "9:16", "16:9", "21:9")
WIDE_RATIOS = ("1:4", "4:1", "1:8", "8:1")

LOG = logging.getLogger("restore_photo")


def _register_optional_image_plugins() -> None:
    """若已安装可选解码库，则向 Pillow 注册对应格式。"""
    try:
        from pillow_heif import register_heif_opener
    except Exception:
        return
    try:
        register_heif_opener()
    except Exception:
        LOG.debug("pillow_heif is installed but could not be registered.", exc_info=True)


_register_optional_image_plugins()


class RestoreError(Exception):
    """可直接向用户显示的错误。"""


class FatalAPIError(RestoreError):
    """继续调用也不会成功的错误，例如密钥无效。"""


class NoImageError(RestoreError):
    pass


class SafetyBlockError(RestoreError):
    pass


# ---------------------------------------------------------------------------
# 图像读取、色彩管理与保存
# ---------------------------------------------------------------------------

def convert_to_srgb(source: Image.Image) -> Image.Image:
    """先纠正 EXIF 方向，再把内嵌 ICC 色彩空间转换为 sRGB。"""
    # exif_transpose 在部分 Pillow 版本中会保留 info，仍提前保存 ICC。
    icc = source.info.get("icc_profile")
    im = ImageOps.exif_transpose(source)
    icc = icc or im.info.get("icc_profile")

    alpha = None
    if "A" in im.getbands() or "transparency" in im.info:
        alpha = im.convert("RGBA").getchannel("A")

    if icc:
        try:
            src_profile = ImageCms.ImageCmsProfile(io.BytesIO(icc))
            space = src_profile.profile.xcolor_space.strip().upper()
            if space == "RGB":
                pixels = im if im.mode == "RGB" else im.convert("RGB")
            elif space == "CMYK":
                pixels = im if im.mode == "CMYK" else im.convert("CMYK")
            elif space == "GRAY":
                pixels = im if im.mode == "L" else im.convert("L")
            else:
                pixels = im
            result = ImageCms.profileToProfile(
                pixels, src_profile, SRGB_PROFILE, outputMode="RGB"
            )
            if result is None:
                raise ValueError("ICC 转换没有返回图像")
        except Exception as exc:
            raise RestoreError(
                f"无法读取或转换图片内嵌的 ICC 色彩配置，已停止处理以避免颜色错误：{exc}"
            ) from exc
    else:
        if im.mode.startswith("I;16") or im.mode == "I":
            arr = np.asarray(im, dtype=np.float32)
            arr8 = np.uint8(np.clip(np.round(arr / 257.0), 0, 255))
            result = Image.fromarray(arr8).convert("RGB")
        else:
            result = im.convert("RGB")

    if alpha is not None:
        # 模型输入统一为不透明照片；透明区域使用白色背景。
        if alpha.getextrema()[0] < 255:
            bg = Image.new("RGB", result.size, (255, 255, 255))
            result = Image.composite(result, bg, alpha)
            LOG.info("图片含透明区域，已合成为白色背景。")
    result = result.copy()
    result.info.clear()
    return result


def load_image(path: Path | io.BytesIO) -> Image.Image:
    with Image.open(path) as im:
        # MPO、GIF 等多帧图片只读取第一帧。
        n_frames = getattr(im, "n_frames", 1) or 1
        if n_frames > 1:
            im.seek(0)
        im.load()
        return convert_to_srgb(im)


def to_array(im: Image.Image) -> np.ndarray:
    if im.width * im.height > 12_000_000:
        a = np.asarray(im if im.mode == "RGB" else im.convert("RGB"))
        out = a.astype(np.float32)
        out /= 255.0
        return out
    return np.asarray(im.convert("RGB"), dtype=np.float32) / 255.0


def to_image(a: np.ndarray) -> Image.Image:
    if a.shape[0] * a.shape[1] > 12_000_000:
        out = np.empty(a.shape, dtype=np.uint8)
        for y in range(0, a.shape[0], 256):
            out[y:y + 256] = np.uint8(np.clip(np.round(a[y:y + 256] * 255.0), 0, 255))
        return Image.fromarray(out)
    return Image.fromarray(np.uint8(np.clip(np.round(a * 255.0), 0, 255)))


def resize_image(im: Image.Image, size: tuple[int, int]) -> Image.Image:
    return im if im.size == size else im.resize(size, Image.Resampling.LANCZOS)


def lab(a: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(np.clip(a, 0, 1).astype(np.float32), cv2.COLOR_RGB2LAB)


def rgb(a: np.ndarray) -> np.ndarray:
    return np.clip(cv2.cvtColor(a.astype(np.float32), cv2.COLOR_LAB2RGB), 0, 1)


def gb(a: np.ndarray, sigma: float) -> np.ndarray:
    return cv2.GaussianBlur(
        np.asarray(a, dtype=np.float32), (0, 0), max(float(sigma), 0.1),
        borderType=cv2.BORDER_REPLICATE,
    )


def smooth(t: np.ndarray) -> np.ndarray:
    t = np.clip(t, 0, 1)
    return t * t * (3 - 2 * t)


def target_size(size: tuple[int, int], args: argparse.Namespace) -> tuple[int, int]:
    w, h = size
    if args.scale is not None:
        factor = args.scale
        if args.max_side is not None:
            factor = min(factor, args.max_side / max(w, h))
    else:
        factor = (args.max_side or LONG_SIDE[args.size]) / max(w, h)
    out = (max(1, int(round(w * factor))), max(1, int(round(h * factor))))
    if min(out) < 16:
        raise RestoreError("输出图片太小，每一边至少需要 16 像素。")
    if out[0] * out[1] > MAX_PIXELS or max(out) > 16000:
        raise RestoreError(
            f"输出尺寸 {out[0]}×{out[1]} 过大，请减小 --scale 或 --max-side。"
        )
    return out


# ---------------------------------------------------------------------------
# 水印掩码、几何对齐与融合
# ---------------------------------------------------------------------------

Box = tuple[int, int, int, int]


def normalized_box_to_pixels(
    box: tuple[float, float, float, float], size: tuple[int, int]
) -> Box:
    w, h = size
    x0, y0, x1, y1 = box
    return (
        max(0, min(w - 1, int(math.floor(x0 * w)))),
        max(0, min(h - 1, int(math.floor(y0 * h)))),
        max(1, min(w, int(math.ceil(x1 * w)))),
        max(1, min(h, int(math.ceil(y1 * h)))),
    )


def watermark_mask(
    size: tuple[int, int], boxes: list[tuple[float, float, float, float]]
) -> np.ndarray:
    w, h = size
    mask = np.zeros((h, w), np.uint8)
    for b in boxes:
        x0, y0, x1, y1 = normalized_box_to_pixels(b, size)
        mask[y0:y1, x0:x1] = 1
    if boxes:
        r = max(1, int(round(7 * max(w, h) / 2560)))
        mask = cv2.dilate(mask, np.ones((2 * r + 1, 2 * r + 1), np.uint8))
    return mask


def masked_transfer(
    target: np.ndarray, reference: np.ndarray, valid: np.ndarray, sigma: float = 32
) -> np.ndarray:
    h, w = valid.shape
    if h * w <= 12_000_000 or sigma <= 12:
        return _masked_transfer_full(target, reference, valid, sigma)

    # 大图上的低频色彩变化使用缩小图像计算。
    k = max(2, int(sigma // 8))
    small_h, small_w = (h + k - 1) // k, (w + k - 1) // k
    sv = np.zeros((small_h, small_w), np.float32)
    sd = np.zeros((small_h, small_w, 3), np.float32)
    total = np.zeros(3, np.float64)
    count = 0.0
    for block in range(small_h):
        y0, y1 = block * k, min(h, (block + 1) * k)
        v = valid[y0:y1].astype(np.float32, copy=False)
        d = (reference[y0:y1] - target[y0:y1]) * v[..., None]
        total += d.sum(axis=(0, 1), dtype=np.float64)
        count += float(v.sum(dtype=np.float64))
        sv[block] = cv2.resize(np.ascontiguousarray(v), (small_w, 1), interpolation=cv2.INTER_AREA)[0]
        sd[block] = cv2.resize(np.ascontiguousarray(d), (small_w, 1), interpolation=cv2.INTER_AREA)[0]
    if count == 0:
        return np.zeros_like(target, dtype=np.float32)

    ss = sigma / k
    den = gb(sv, ss)
    out = gb(sd, ss) / np.maximum(den[..., None], 1e-6)
    large_den = gb(sv, ss * 4)
    large = gb(sd, ss * 4) / np.maximum(large_den[..., None], 1e-6)
    large[large_den < 1e-6] = (total / count).astype(np.float32)
    alpha = np.clip(den / 0.15, 0, 1)[..., None]
    small = (out * alpha + large * (1 - alpha)).astype(np.float32)
    if small_h * k != h or small_w * k != w:
        full = cv2.resize(small, (small_w * k, small_h * k), interpolation=cv2.INTER_LINEAR)
        return np.ascontiguousarray(full[:h, :w])
    return cv2.resize(small, (w, h), interpolation=cv2.INTER_LINEAR)


def _masked_transfer_full(
    target: np.ndarray, reference: np.ndarray, valid: np.ndarray, sigma: float = 32
) -> np.ndarray:
    """归一化加权高斯模糊；排除区域完全不参与色彩统计。"""
    v = valid.astype(np.float32)
    if not np.any(v):
        return np.zeros_like(target, dtype=np.float32)
    den = gb(v, sigma)
    diff = (reference - target) * v[..., None]
    num = gb(diff, sigma)
    out = num / np.maximum(den[..., None], 1e-6)

    large_den = gb(v, sigma * 4)
    large = gb(diff, sigma * 4) / np.maximum(large_den[..., None], 1e-6)
    # 超大排除区域使用有效区域的全局均值，避免校正值跳回零。
    mean = diff.sum(axis=(0, 1), dtype=np.float64) / float(v.sum())
    missing = large_den < 1e-6
    if np.any(missing):
        large[missing] = mean.astype(np.float32)
    alpha = np.clip(den / 0.15, 0, 1)[..., None]
    return (out * alpha + large * (1 - alpha)).astype(np.float32)


def color_match(
    tile: np.ndarray,
    mask: np.ndarray,
    reference_lab: np.ndarray,
    wm: np.ndarray,
    sigma: float = 24,
    strength: float = 0.95,
) -> np.ndarray:
    if strength <= 0:
        return tile.copy()
    if tile.shape[0] * tile.shape[1] > 12_000_000:
        valid = ((mask > 0) & (wm == 0)).astype(np.float32)
        valid = cv2.erode(valid, np.ones((5, 5), np.uint8))
        out = np.empty_like(tile, dtype=np.float32)
        for y in range(0, tile.shape[0], 256):
            out[y:y + 256] = lab(tile[y:y + 256])
        d = masked_transfer(out, reference_lab, valid, sigma)
        del valid
        for y in range(0, tile.shape[0], 256):
            out[y:y + 256] = rgb(out[y:y + 256] + strength * d[y:y + 256])
        return out
    tl = lab(tile)
    valid = ((mask > 0) & (wm == 0)).astype(np.float32)
    valid = cv2.erode(valid, np.ones((5, 5), np.uint8))
    d = masked_transfer(tl, reference_lab, valid, sigma)
    return rgb(tl + strength * d)


def feather(mask: np.ndarray, box: Box, full_size: tuple[int, int], width: float) -> np.ndarray:
    """只羽化内部拼接边缘；整张画布的外边界不衰减。"""
    x0, y0, x1, y1 = box
    w, h = full_size
    m = np.ascontiguousarray((mask > 0).astype(np.uint8))
    p = np.pad(m, 1, mode="edge")
    if x0 > 0:
        p[:, 0] = 0
    if x1 < w:
        p[:, -1] = 0
    if y0 > 0:
        p[0, :] = 0
    if y1 < h:
        p[-1, :] = 0
    if np.all(p):
        return m.astype(np.float32)
    dist = cv2.distanceTransform(p, cv2.DIST_L2, 5)[1:-1, 1:-1]
    q = np.clip(dist / max(width, 1.0), 0, 1)
    weight = smooth(q) ** 2
    return (weight * m).astype(np.float32)


def interior_distance(
    mask: np.ndarray,
    box: Box,
    full_size: tuple[int, int],
) -> np.ndarray:
    """计算像素到分块内部边界的距离（整张画布外边界不计为缝隙）。"""
    x0, y0, x1, y1 = box
    w, h = full_size
    m = np.ascontiguousarray((mask > 0).astype(np.uint8))
    p = np.pad(m, 1, mode="edge")
    if x0 > 0:
        p[:, 0] = 0
    if x1 < w:
        p[:, -1] = 0
    if y0 > 0:
        p[0, :] = 0
    if y1 < h:
        p[-1, :] = 0
    if np.all(p):
        return np.full(m.shape, float(max(w, h)), np.float32) * m
    dist = cv2.distanceTransform(p, cv2.DIST_L2, 5)[1:-1, 1:-1]
    return (dist * m).astype(np.float32)


def scaling_matrix(src: tuple[int, int], dst: tuple[int, int]) -> np.ndarray:
    """Pillow 缩放采用的像素中心坐标变换。"""
    sx, sy = dst[0] / src[0], dst[1] / src[1]
    return np.array(
        [[sx, 0, 0.5 * sx - 0.5], [0, sy, 0.5 * sy - 0.5], [0, 0, 1]],
        dtype=np.float64,
    )


def homogeneous(a: np.ndarray) -> np.ndarray:
    return np.vstack([np.asarray(a, dtype=np.float64), [0, 0, 1]])


@dataclass
class Alignment:
    image: np.ndarray
    mask: np.ndarray
    method: str
    error: float
    confident: bool


def alignment_gray(a: np.ndarray) -> np.ndarray:
    return cv2.cvtColor(to_rgb8(a), cv2.COLOR_RGB2GRAY)


def to_rgb8(a: np.ndarray) -> np.ndarray:
    return np.uint8(np.clip(np.round(a * 255.0), 0, 255))


def plausible(a: np.ndarray, w: int, h: int) -> bool:
    if a is None or not np.all(np.isfinite(a)):
        return False
    linear = np.asarray(a, dtype=np.float64)[:, :2]
    if np.linalg.det(linear) <= 0:
        return False
    singular = np.linalg.svd(linear, compute_uv=False)
    if singular.min() < 0.85 or singular.max() > 1.15:
        return False
    angle = abs(math.degrees(math.atan2(linear[1, 0], linear[0, 0])))
    if angle > 8:
        return False
    corners = np.array([[0, 0], [w - 1, 0], [0, h - 1], [w - 1, h - 1]], np.float64)
    moved = corners @ linear.T + a[:, 2]
    delta = np.abs(moved - corners)
    return bool(np.all(delta <= np.array([w, h]) * 0.12))


def feature_transform(
    moving: np.ndarray, reference: np.ndarray, valid: np.ndarray, kind: str
) -> np.ndarray | None:
    if kind == "ORB":
        detector = cv2.ORB_create(nfeatures=5000, fastThreshold=10)
        norm = cv2.NORM_HAMMING
    elif kind == "AKAZE":
        if not hasattr(cv2, "AKAZE_create"):
            return None
        detector = cv2.AKAZE_create()
        norm = cv2.NORM_HAMMING
    elif kind == "SIFT":
        if not hasattr(cv2, "SIFT_create"):
            return None
        detector = cv2.SIFT_create(nfeatures=4000, contrastThreshold=0.015)
        norm = cv2.NORM_L2
    else:
        return None

    km, dm = detector.detectAndCompute(moving, valid)
    kr, dr = detector.detectAndCompute(reference, valid)
    if dm is None or dr is None or len(km) < 8 or len(kr) < 8:
        return None
    pairs = cv2.BFMatcher(norm).knnMatch(dm, dr, k=2)
    good = [
        pair[0] for pair in pairs
        if len(pair) == 2 and pair[0].distance < 0.75 * pair[1].distance
    ]
    if len(good) < 10:
        return None
    src = np.float32([km[m.queryIdx].pt for m in good])
    dst = np.float32([kr[m.trainIdx].pt for m in good])
    h, w = reference.shape
    threshold = max(2.0, max(w, h) * 0.003)
    a, inliers = cv2.estimateAffinePartial2D(
        src, dst, method=cv2.RANSAC, ransacReprojThreshold=threshold,
        maxIters=3000, confidence=0.995,
    )
    if a is None or inliers is None:
        return None
    keep = inliers.ravel().astype(bool)
    count = int(keep.sum())
    if count < 10 or count / len(good) < 0.25 or not plausible(a, w, h):
        return None

    # 特征点不能只集中在一个角落。
    extent = np.ptp(dst[keep], axis=0)
    if extent[0] < w * 0.15 or extent[1] < h * 0.15:
        return None

    full, full_inliers = cv2.estimateAffine2D(
        src[keep], dst[keep], method=cv2.RANSAC,
        ransacReprojThreshold=threshold, maxIters=3000, confidence=0.995,
    )
    if (
        full is not None and full_inliers is not None
        and int(full_inliers.sum()) >= max(10, int(count * 0.6))
        and plausible(full, w, h)
    ):
        return full.astype(np.float64)
    return a.astype(np.float64)


def ecc_transform(
    moving: np.ndarray,
    reference: np.ndarray,
    valid: np.ndarray,
    initial: np.ndarray | None = None,
) -> np.ndarray | None:
    h, w = reference.shape
    template = cv2.GaussianBlur(reference.astype(np.float32) / 255, (0, 0), 1.5)
    source = cv2.GaussianBlur(moving.astype(np.float32) / 255, (0, 0), 1.5)
    if float(template.std()) < 0.012 or float(source.std()) < 0.012:
        return None

    forward = np.eye(3, dtype=np.float64) if initial is None else homogeneous(initial)
    # OpenCV ECC 返回从参考图到待对齐图的逆映射。
    inverse = np.linalg.inv(forward)[:2].astype(np.float32)
    criteria = (cv2.TERM_CRITERIA_EPS | cv2.TERM_CRITERIA_COUNT, 80, 1e-5)
    try:
        cc, inverse = cv2.findTransformECC(
            template, source, inverse, cv2.MOTION_AFFINE, criteria,
            inputMask=valid, gaussFiltSize=5,
        )
    except cv2.error:
        return None
    if not np.isfinite(cc) or cc < 0.70:
        return None
    try:
        result = np.linalg.inv(homogeneous(inverse))[:2]
    except np.linalg.LinAlgError:
        return None
    return result.astype(np.float64) if plausible(result, w, h) else None


def align_image(
    generated: Image.Image,
    reference: np.ndarray,
    exclude: np.ndarray | None = None,
    box: Box | None = None,
    full_size: tuple[int, int] | None = None,
) -> Alignment:
    """把生成图对齐到 reference；reference 和返回值均为 RGB 浮点数组。"""
    h, w = reference.shape[:2]
    if full_size is None:
        full_size = (w, h)
    if box is None:
        box = (0, 0, w, h)
    x0, y0, x1, y1 = box

    factor = min(1.0, 1200.0 / max(w, h))
    sw, sh = max(8, int(round(w * factor))), max(8, int(round(h * factor)))
    ref_small = cv2.resize(reference, (sw, sh), interpolation=cv2.INTER_AREA)
    gen_small = to_array(resize_image(generated, (sw, sh)))
    ref_g = cv2.GaussianBlur(alignment_gray(ref_small), (3, 3), 0)
    gen_g = cv2.GaussianBlur(alignment_gray(gen_small), (3, 3), 0)

    if exclude is None:
        valid = np.full((sh, sw), 255, np.uint8)
    else:
        ex = cv2.resize(exclude.astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST)
        valid = np.uint8(ex == 0) * 255
        if np.count_nonzero(valid) < valid.size * 0.1:
            valid[:] = 255

    # 去除低频亮度差，使颜色变化不影响结构匹配评分。
    def structure(g: np.ndarray) -> np.ndarray:
        f = cv2.GaussianBlur(g.astype(np.float32) / 255.0, (0, 0), 1.5)
        return f - cv2.GaussianBlur(f, (0, 0), 12.0)

    ref_s, gen_s = structure(ref_g), structure(gen_g)
    ones = np.ones((sh, sw), np.uint8)

    def score(a: np.ndarray) -> float:
        warped = cv2.warpAffine(
            gen_s, a.astype(np.float64), (sw, sh), flags=cv2.INTER_LINEAR,
            borderMode=cv2.BORDER_CONSTANT,
        )
        covered = cv2.warpAffine(
            ones, a.astype(np.float64), (sw, sh), flags=cv2.INTER_NEAREST,
            borderMode=cv2.BORDER_CONSTANT,
        )
        use = (covered > 0) & (valid > 0)
        if use.sum() < max(16, use.size * 0.5):
            return float("inf")
        return float(np.mean(np.abs(warped[use] - ref_s[use])))

    identity = np.array([[1.0, 0, 0], [0, 1.0, 0]], np.float64)
    best = identity.copy()
    best_error = score(identity)
    method = "identity"
    confident = False

    for kind in ("ORB", "AKAZE", "SIFT", "ECC"):
        try:
            if kind == "ECC":
                candidate = ecc_transform(gen_g, ref_g, valid)
            else:
                candidate = feature_transform(gen_g, ref_g, valid, kind)
        except cv2.error:
            candidate = None
        if candidate is None or not plausible(candidate, sw, sh):
            continue
        err = score(candidate)
        if err <= best_error * 1.03 + 0.0005:
            best, best_error = candidate, err
            method = kind
            confident = True
            break

    if confident and method != "ECC":
        refined = ecc_transform(gen_g, ref_g, valid, best)
        if refined is not None:
            err = score(refined)
            if err < best_error:
                best, best_error = refined, err
                method += "+ECC"

    # 低纹理图：只要结构误差很小，使用原位置也是合理的。
    if not confident and best_error < 0.018:
        confident = True

    small = scaling_matrix((w, h), (sw, sh))
    full_correction = np.linalg.inv(small) @ homogeneous(best) @ small
    transform = full_correction @ scaling_matrix(generated.size, (w, h))

    source = to_array(generated)
    linear = transform[:2, :2]
    shrink = float(abs(np.linalg.det(linear)) ** 0.5)
    if shrink < 0.95:
        source = gb(source, float(0.42 * math.sqrt(1 / shrink**2 - 1)))

    aligned = cv2.warpAffine(
        source, transform[:2], (w, h), flags=cv2.INTER_CUBIC,
        borderMode=cv2.BORDER_REPLICATE,
    )

    # 内部拼接边缘去掉几像素，避免生成图边缘污染；整图外边界保留。
    gh, gw = source.shape[:2]
    src_mask = np.ones((gh, gw), np.uint8)
    cover = cv2.warpAffine(
        src_mask, transform[:2], (w, h), flags=cv2.INTER_NEAREST,
        borderMode=cv2.BORDER_CONSTANT, borderValue=0,
    )

    # 对齐后外边界若只有很窄的缺口，用复制边缘填补，保持整图边界完整。
    gap_limit = max(2, int(round(max(full_size) * 0.025)))
    if np.any(cover == 0) and np.any(cover):
        outside = (cover == 0).astype(np.uint8)
        distance = cv2.distanceTransform(outside, cv2.DIST_L2, 3)
        # 只填补靠近整张画布外边界的缺口。
        yy, xx = np.ogrid[:h, :w]
        outer_distance = np.full((h, w), np.inf, np.float32)
        if x0 == 0:
            outer_distance = np.minimum(outer_distance, xx)
        if x1 == full_size[0]:
            outer_distance = np.minimum(outer_distance, w - 1 - xx)
        if y0 == 0:
            outer_distance = np.minimum(outer_distance, yy)
        if y1 == full_size[1]:
            outer_distance = np.minimum(outer_distance, h - 1 - yy)
        fill = (
            (cover == 0) & (distance <= gap_limit)
            & (outer_distance <= gap_limit)
        )
        cover[fill] = 1

    # 生成局部块时，切除其内部边界上的少量像素。
    edge = max(2, int(round(4 * max(full_size) / 2560)))
    if x0 > 0:
        cover[:, :min(edge, w)] = 0
    if x1 < full_size[0]:
        cover[:, max(0, w - edge):] = 0
    if y0 > 0:
        cover[:min(edge, h), :] = 0
    if y1 < full_size[1]:
        cover[max(0, h - edge):, :] = 0

    return Alignment(np.clip(aligned, 0, 1), cover, method, best_error, confident)


def tile_boxes(
    size: tuple[int, int], grid: tuple[int, int], overlap: float = 0.30
) -> list[Box]:
    """返回 (x0,y0,x1,y1)；grid=(列数, 行数)。"""
    def axis(length: int, count: int) -> list[tuple[int, int]]:
        if count == 1:
            return [(0, length)]
        tile = length / (1 + (count - 1) * (1 - overlap))
        step = tile * (1 - overlap)
        result = []
        for i in range(count):
            start = 0 if i == 0 else int(round(i * step))
            end = length if i == count - 1 else int(round(i * step + tile))
            result.append((start, min(length, end)))
        return result

    w, h = size
    cols, rows = grid
    boxes = [
        (x0, y0, x1, y1)
        for y0, y1 in axis(h, rows)
        for x0, x1 in axis(w, cols)
    ]
    if any(x1 - x0 < 16 or y1 - y0 < 16 for x0, y0, x1, y1 in boxes):
        raise RestoreError("分块后的图片太小，请减少 --grid 的分块数量。")
    return boxes


def polish(a: np.ndarray) -> np.ndarray:
    """轻微增强亮度细节，并抑制平坦背景和暗部噪点。"""
    h, w = a.shape[:2]
    if h * w > 12_000_000:
        out = np.empty_like(a, dtype=np.float32)
        for y in range(0, h, 256):
            stop = min(h, y + 256)
            top, bottom = max(0, y - 24), min(h, stop + 24)
            block = _polish_full(a[top:bottom])
            out[y:stop] = block[y - top:stop - top]
        return out
    return _polish_full(a)


def _polish_full(a: np.ndarray) -> np.ndarray:
    r = lab(a)
    hp = r[..., 0] - gb(r[..., 0], 1.1)
    texture = np.clip(np.sqrt(np.maximum(gb(hp * hp, 3), 0)) / 2.0, 0, 1)
    dark = smooth((r[..., 0] - 3.0) / 17.0)
    r[..., 0] += 0.12 * np.clip(hp, -4, 4) * texture * dark
    return rgb(r)


# ---------------------------------------------------------------------------
# Gemini API
# ---------------------------------------------------------------------------

@dataclass
class EditRequest:
    image: Image.Image
    prompt: str
    aspect_ratio: str
    size: str
    label: str
    box: Box


def ratio_value(ratio: str) -> float:
    a, b = ratio.split(":")
    return float(a) / float(b)


def supported_ratios(model: str) -> tuple[str, ...]:
    name = model.removeprefix("models/")
    if name.startswith(("gemini-nano-banana-2.1", "gemini-nano-banana-3", "gemini-3.1-flash-image")):
        if "lite" not in name:
            return BASE_RATIOS + WIDE_RATIOS
    return BASE_RATIOS


def choose_ratio(size: tuple[int, int], model: str) -> str:
    actual = size[0] / size[1]
    return min(
        supported_ratios(model),
        key=lambda r: abs(math.log(actual / ratio_value(r))),
    )


def prepare_aspect(
    im: Image.Image, model: str
) -> tuple[Image.Image, str, Box]:
    """比例不匹配时添加临时边缘，生成后裁掉，避免拉伸人物。"""
    ratio = choose_ratio(im.size, model)
    desired = ratio_value(ratio)
    w, h = im.size
    actual = w / h
    if abs(math.log(actual / desired)) < 0.003:
        return im, ratio, (0, 0, w, h)
    if actual < desired:
        pw, ph = max(w, int(round(h * desired))), h
    else:
        pw, ph = w, max(h, int(round(w / desired)))
    left, top = (pw - w) // 2, (ph - h) // 2
    arr = np.asarray(im)
    padded = cv2.copyMakeBorder(
        arr, top, ph - h - top, left, pw - w - left, cv2.BORDER_REFLECT_101
    )
    return Image.fromarray(padded), ratio, (left, top, left + w, top + h)


def encode_upload(im: Image.Image, size: str) -> tuple[bytes, str]:
    # 限制上传体积；API 单次内联请求应小于 20 MB。
    limit = {"1K": 1536, "2K": 3072, "4K": 4096}[api_image_size(size)]
    if max(im.size) > limit:
        f = limit / max(im.size)
        im = im.resize(
            (max(1, round(im.width * f)), max(1, round(im.height * f))),
            Image.Resampling.LANCZOS,
        )
    buf = io.BytesIO()
    im.save(buf, format="PNG", icc_profile=SRGB_BYTES, compress_level=3)
    if buf.tell() <= 12 * 1024 * 1024:
        return buf.getvalue(), "image/png"
    buf = io.BytesIO()
    im.save(buf, format="JPEG", quality=97, subsampling=0, icc_profile=SRGB_BYTES)
    return buf.getvalue(), "image/jpeg"


def status_code(exc: Exception) -> int | None:
    for attr in ("code", "status_code"):
        value = getattr(exc, attr, None)
        if isinstance(value, int):
            return value
        if isinstance(value, str) and value.isdigit():
            return int(value)
    response = getattr(exc, "response", None)
    value = getattr(response, "status_code", None)
    return value if isinstance(value, int) else None


def is_network_error(exc: Exception) -> bool:
    if isinstance(exc, (TimeoutError, ConnectionError)):
        return True
    module = type(exc).__module__.split(".")[0]
    name = type(exc).__name__.lower()
    if module in {"httpx", "httpx2", "httpcore", "httpcore2", "requests", "urllib3", "aiohttp"}:
        return any(
            word in name
            for word in (
                "timeout", "connect", "network", "transport", "protocol",
                "readerror", "writeerror", "proxy", "disconnect", "chunked",
                "ssl", "pool",
            )
        )
    return False


def get_api_key() -> str:
    key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
    if not key or key == KEY_PLACEHOLDER or key.upper() in {
        "YOUR_API_KEY", "YOUR_GEMINI_API_KEY", "API_KEY"
    }:
        raise FatalAPIError(
            f"未设置 Gemini API 密钥。请用记事本打开 {APP_DIR / '.env'}，"
            "把 GEMINI_API_KEY= 后面的内容替换为你的密钥并保存。\n"
            "获取密钥：https://aistudio.google.com/apikey"
        )
    if not key.isascii() or any(c.isspace() for c in key):
        raise FatalAPIError("API 密钥格式不正确，请检查 .env 中是否有多余空格或中文字符。")
    return key



# ---------------------------------------------------------------------------
# 分辨率档位与 API 用量统计
# ---------------------------------------------------------------------------

def api_image_size(size: str) -> str:
    """6K/8K 使用 4K 生成结果进行本地放大或分块拼接。"""
    if size in ("6K", "8K"):
        return "4K"
    if size not in LONG_SIDE:
        raise ValueError(f"不支持的分辨率：{size}")
    return size


# 美元 / 百万 tokens：(输入, 文本及思考输出, 图像输出, 缺少图像 token 时的每张价格)
MODEL_PRICING = {
    "gemini-nano-banana-2.1": (1.50, 7.50, 30.00, {"1K": 0.0336, "2K": 0.0504, "4K": 0.113}),
    "gemini-3-pro-image": (2.00, 12.00, 120.00, {"1K": 0.134, "2K": 0.134, "4K": 0.240}),
    "gemini-2.5-flash-image": (0.30, 2.50, 30.00, {"1K": 0.039, "2K": 0.039, "4K": 0.039}),
}
JPY_PER_USD = 155.0
CNY_PER_USD = 7.2


def _get(obj, name: str, default=None):
    if obj is None:
        return default
    if isinstance(obj, dict):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _count(obj, name: str) -> int:
    return max(0, int(_get(obj, name, 0) or 0))


def _pricing(model: str):
    name = model.removeprefix("models/")
    for key in sorted(MODEL_PRICING, key=len, reverse=True):
        if name == key or name.startswith(key + "-") and "lite" not in name:
            return MODEL_PRICING[key], True
    return MODEL_PRICING[DEFAULT_MODEL], False


@dataclass
class UsageRecord:
    model: str
    input_tokens: int = 0
    output_image_tokens: int = 0
    output_text_tokens: int = 0
    cost_usd: float = 0.0
    estimated_only: bool = False


@dataclass
class CostTracker:
    records: list[UsageRecord] = field(default_factory=list)
    calls: int = 0
    lock: Any = field(default_factory=threading.Lock, repr=False, compare=False)

    def begin_call(self) -> None:
        with self.lock:
            self.calls += 1

    def add_response(self, model: str, size: str, response) -> None:
        (p_in, p_text, p_image, fallback), known = _pricing(model)
        tier = api_image_size(size)
        if model.removeprefix("models/").startswith("gemini-2.5-flash-image"):
            tier = "1K"
        usage = _get(response, "usage_metadata")
        image_parts = 0
        for candidate in _get(response, "candidates", None) or []:
            content = _get(candidate, "content")
            for part in _get(content, "parts", None) or []:
                inline = _get(part, "inline_data")
                if inline is not None and _get(inline, "data") and not _get(part, "thought", False):
                    mime = _get(inline, "mime_type", "") or "image/"
                    if str(mime).startswith("image/"):
                        image_parts += 1

        estimated = not known
        if usage is None:
            rec = UsageRecord(
                model=model,
                cost_usd=fallback[tier] * image_parts,
                estimated_only=True,
            )
        else:
            inputs = _count(usage, "prompt_token_count") + _count(usage, "tool_use_prompt_token_count")
            candidates = _count(usage, "candidates_token_count")
            thoughts = _count(usage, "thoughts_token_count")
            details = _get(usage, "candidates_tokens_details", None) or []
            images = text = other = 0
            for d in details:
                modality = _get(d, "modality", "")
                modality = str(getattr(modality, "value", modality)).upper()
                n = _count(d, "token_count")
                if modality == "IMAGE":
                    images += n
                elif modality == "TEXT":
                    text += n
                else:
                    other += n

            image_cost = images * p_image / 1_000_000
            remainder = max(0, candidates - images - text)
            if images > 0:
                text += remainder
            elif image_parts > 0:
                estimated = True
                image_cost = fallback[tier] * image_parts
                # 未提供模态明细时，用对应档位的典型图像 token 数区分文本输出。
                typical = round(fallback[tier] * 1_000_000 / p_image) * image_parts
                if model.removeprefix("models/").startswith("gemini-nano-banana-2.1"):
                    typical = {"1K": 1120, "2K": 1680, "4K": 2520}[tier] * image_parts
                images = min(remainder, typical)
                text += max(0, remainder - images)
            else:
                text += remainder

            text += thoughts
            cost = inputs * p_in / 1_000_000 + text * p_text / 1_000_000 + image_cost
            rec = UsageRecord(model, inputs, images, text, cost, estimated)
        with self.lock:
            self.records.append(rec)

    def summary(self) -> dict:
        with self.lock:
            inputs = sum(r.input_tokens for r in self.records)
            images = sum(r.output_image_tokens for r in self.records)
            text = sum(r.output_text_tokens for r in self.records)
            cost = sum(r.cost_usd for r in self.records)
            return {
                "calls": self.calls,
                "input_tokens": inputs,
                "output_image_tokens": images,
                "output_text_tokens": text,
                "cost_usd": round(cost, 8),
                "cost_jpy_approx": round(cost * JPY_PER_USD, 4),
                "cost_cny_approx": round(cost * CNY_PER_USD, 4),
                "estimated_only": any(r.estimated_only for r in self.records),
            }

    def log_summary(self) -> dict:
        s = self.summary()
        prefix = "本次 API 费用（估算）" if s["estimated_only"] else "本次 API 费用"
        LOG.info(
            "%s：约 $%.3f（≈ JP¥%.0f，调用 %d 次，输入 %s / 图像输出 %s tokens）",
            prefix, s["cost_usd"], s["cost_jpy_approx"], s["calls"],
            f'{s["input_tokens"]:,}', f'{s["output_image_tokens"]:,}',
        )
        return s


def reset_usage(editor) -> None:
    if isinstance(getattr(editor, "cost_tracker", None), CostTracker):
        editor.cost_tracker = CostTracker()

class GeminiEditor:
    def __init__(self, api_key: str, model: str, retries: int = 3, client=None):
        try:
            from google import genai
            from google.genai import types
        except ImportError as exc:
            raise FatalAPIError(
                "缺少 google-genai，请先双击运行 setup_windows.bat 安装依赖。"
            ) from exc
        self.types = types
        self.model = model
        self.retries = retries
        self.api_key = api_key
        self.cost_tracker = CostTracker()
        self.stop = threading.Event()
        if "image_size" not in types.ImageConfig.model_fields:
            raise FatalAPIError("google-genai 版本过旧，请重新运行 setup_windows.bat 更新依赖。")
        self.client = client or genai.Client(
            api_key=api_key,
            vertexai=False,
            http_options=types.HttpOptions(
                timeout=300_000,
                retry_options=types.HttpRetryOptions(attempts=1),
            ),
        )

    def safe_message(self, exc: Exception) -> str:
        message = str(exc)
        if self.api_key:
            message = message.replace(self.api_key, "[已隐藏密钥]")
        return message[:700]

    def close(self) -> None:
        close = getattr(self.client, "close", None)
        if callable(close):
            close()

    def __call__(self, request: EditRequest) -> Image.Image:
        types = self.types
        data, mime = encode_upload(request.image, request.size)
        image_options = {"aspect_ratio": request.aspect_ratio}
        # 旧版 Gemini 2.5 Flash Image 仅支持约 1K 输出。
        if not self.model.removeprefix("models/").startswith("gemini-2.5-flash-image"):
            image_options["image_size"] = api_image_size(request.size)
        safety_settings = [
            types.SafetySetting(category=cat, threshold="OFF")
            for cat in (
                "HARM_CATEGORY_HATE_SPEECH",
                "HARM_CATEGORY_DANGEROUS_CONTENT",
                "HARM_CATEGORY_HARASSMENT",
                "HARM_CATEGORY_SEXUALLY_EXPLICIT",
                "HARM_CATEGORY_CIVIC_INTEGRITY",
            )
        ]
        config = types.GenerateContentConfig(
            response_modalities=["TEXT", "IMAGE"],
            image_config=types.ImageConfig(**image_options),
            safety_settings=safety_settings,
        )
        contents = [
            request.prompt,
            types.Part.from_bytes(data=data, mime_type=mime),
        ]

        for attempt in range(self.retries + 1):
            if self.stop.is_set():
                raise FatalAPIError("处理已停止。")
            try:
                self.cost_tracker.begin_call()
                response = self.client.models.generate_content(
                    model=self.model, contents=contents, config=config
                )
                self.cost_tracker.add_response(self.model, request.size, response)
                return self.extract_image(response)
            except FatalAPIError:
                raise
            except Exception as exc:
                code = status_code(exc)
                detail = self.safe_message(exc)
                retryable = (
                    code in {408, 429, 500, 502, 503, 504, 529}
                    or is_network_error(exc)
                    or isinstance(exc, NoImageError)
                    or (isinstance(exc, SafetyBlockError) and attempt < 2)
                )

                if code == 429:
                    reason = "API 请求过于频繁或额度不足"
                elif is_network_error(exc) or code == 408:
                    reason = "网络连接失败或请求超时"
                elif code is not None and code >= 500:
                    reason = "Gemini 服务器暂时不可用"
                elif isinstance(exc, NoImageError):
                    reason = "模型没有返回可用图片"
                elif code in {400, 401, 403}:
                    if code == 400 and "API_KEY" not in detail.upper() and "API key" not in detail:
                        raise RestoreError(
                            f"API 拒绝了请求，请检查模型名称和输出尺寸。原始信息：{detail}"
                        ) from exc
                    self.stop.set()
                    raise FatalAPIError(
                        f"API 密钥无效或没有权限。请检查 .env、结算账号和当前网络所在地区。"
                        f"原始信息：{detail}"
                    ) from exc
                elif code == 404:
                    self.stop.set()
                    raise FatalAPIError(
                        f"找不到模型 {self.model}，请检查 .env 中的 GEMINI_MODEL 或 --model。"
                        f"原始信息：{detail}"
                    ) from exc
                elif isinstance(exc, RestoreError):
                    raise
                else:
                    raise RestoreError(f"调用 Gemini 失败：{type(exc).__name__}：{detail}") from exc

                # 空响应最多额外尝试一次，避免重复消耗额度。
                max_retries = min(self.retries, 1) if isinstance(exc, NoImageError) else self.retries
                if retryable and attempt < max_retries:
                    delay = min(30.0, 2.0 * (2 ** attempt)) + random.uniform(0, 0.5)
                    LOG.warning(
                        "%s：%s，%.1f 秒后重试（%d/%d）……",
                        request.label, reason, delay, attempt + 1, max_retries,
                    )
                    if self.stop.wait(delay):
                        raise FatalAPIError("处理已停止。")
                    continue

                hint = ""
                if code == 429:
                    hint = " 请到 https://aistudio.google.com/billing 检查余额和额度，或稍后重试。"
                    self.stop.set()
                    raise FatalAPIError(f"{request.label}：{reason}。{hint}\n原始信息：{detail}") from exc
                if is_network_error(exc):
                    hint = " 请检查网络或代理设置。"
                raise RestoreError(
                    f"{request.label}：{reason}。{hint}\n原始信息：{detail}"
                ) from exc
        raise RestoreError("调用 Gemini 失败。")

    def extract_image(self, response) -> Image.Image:
        images: list[bytes] = []
        texts: list[str] = []
        reasons: list[str] = []
        for candidate in getattr(response, "candidates", None) or []:
            reason = getattr(candidate, "finish_reason", None)
            if reason:
                reasons.append(str(getattr(reason, "value", reason)))
            content = getattr(candidate, "content", None)
            for part in (getattr(content, "parts", None) or []):
                if getattr(part, "thought", False):
                    continue
                inline = getattr(part, "inline_data", None)
                if inline is not None and inline.data:
                    mime = getattr(inline, "mime_type", None) or "image/"
                    if mime.startswith("image/"):
                        images.append(inline.data)
                elif getattr(part, "text", None):
                    texts.append(part.text)

        for data in reversed(images):
            try:
                return load_image(io.BytesIO(data))
            except (OSError, ValueError, UnidentifiedImageError):
                continue

        feedback = getattr(response, "prompt_feedback", None)
        blocked = getattr(feedback, "block_reason", None)
        if blocked:
            reasons.append(str(getattr(blocked, "value", blocked)))
        detail = "；".join(reasons + texts)[:500]
        if self.api_key:
            detail = detail.replace(self.api_key, "[已隐藏密钥]")
        if not blocked and any(r in {"IMAGE_SAFETY", "IMAGE_OTHER", "SAFETY"} for r in reasons):
            raise SafetyBlockError(f"Gemini 未处理这张图片（内容审核或安全限制）：{detail}")
        if blocked or any(
            r in {"PROHIBITED_CONTENT", "BLOCKLIST", "RECITATION", "IMAGE_PROHIBITED_CONTENT"}
            for r in reasons
        ):
            raise RestoreError(f"Gemini 未处理这张图片（内容审核或安全限制）：{detail}")
        raise NoImageError(detail or "响应中没有图片。")


def dry_run_editor(request: EditRequest) -> Image.Image:
    """离线测试：仅返回缩放后的输入图，不调用 API，也不生成新细节。"""
    long_side = LONG_SIDE[request.size]
    w, h = request.image.size
    # 保持测试速度，同时验证生成尺寸与目标尺寸不同时的后处理。
    f = min(1.0, long_side / max(w, h))
    return resize_image(
        request.image, (max(1, round(w * f)), max(1, round(h * f)))
    ).copy()


# ---------------------------------------------------------------------------
# 完整处理流程
# ---------------------------------------------------------------------------

def build_prompt(
    boxes: list[tuple[float, float, float, float]],
    remove_watermark: bool,
    tile: bool = False,
    padded: bool = False,
) -> str:
    prompt = (
        "Restore and enhance this photograph into a natural, high-resolution, photorealistic image. "
        "Strictly preserve the identity, facial features, expression, pose, clothing, objects, "
        "composition, framing, and positions of everything in the input image. "
        "Preserve the original warm or cool color tone, white balance, exposure, and lighting. "
        "Recover fine natural camera detail: skin pores, eyelashes, eyebrows, individual hair strands, "
        "and fabric texture where present. Keep skin natural; do not use beauty filters or plastic-looking smoothing. "
        "Do not add, remove, or redesign any objects, accessories, or clothing structures. "
        "Do not crop, zoom, rotate, or extend the scene. Fill the entire frame with the photograph "
        "and return one image without added borders, text, or logos."
    )
    if tile:
        prompt += (
            " This image is a cropped section of a larger photograph. Restore only the visible section "
            "and keep its exact boundaries and content so it can be blended back into the larger photograph."
        )
    if padded:
        prompt += (
            " The outer edges contain temporary padding; keep the central photograph in exactly "
            "the same position and proportions."
        )
    if boxes:
        coords = "; ".join(
            f"[{b[0] * 100:.1f}%, {b[1] * 100:.1f}%, {b[2] * 100:.1f}%, {b[3] * 100:.1f}%]"
            for b in boxes
        )
        prompt += (
            " Clean up any overlaid corner text or compression artifacts in the following region(s), given as "
            "[left, top, right, bottom] percentages of this image: " + coords + ". "
            "Fill those areas naturally by continuing the surrounding background texture and lighting."
        )
    elif remove_watermark and tile:
        prompt += " Keep this section clean and do not introduce any watermarks or text."
    return prompt



def check_tile_consistency(
    aligned_rgb: np.ndarray,
    aligned_mask: np.ndarray,
    reference_rgb: np.ndarray,
    exclude: np.ndarray | None = None,
) -> tuple[bool, float, float]:
    """自适应粗结构一致性检查：
    1) 在粗尺度（过滤掉高频毛孔/发丝/纹理）上计算灰度归一化相关系数 (NCC)，天然不受图片反差和明暗影响；
    2) 在 8x8 粗网格上检查是否存在局部成片结构突变（如凭空多出衣物或异物），避免整体高相关掩盖局部幻觉。
    返回: (passed, coarse_ncc, worst_patch_delta)
    """
    h, w = reference_rgb.shape[:2]
    # 缩放到粗尺度（长边约 160px），完全过滤高频细节，只保留五官位置、轮廓与明暗布局
    scale = min(1.0, 160.0 / max(h, w))
    sw, sh = max(24, int(round(w * scale))), max(24, int(round(h * scale)))
    ref_s = cv2.resize(reference_rgb, (sw, sh), interpolation=cv2.INTER_AREA)
    gen_s = cv2.resize(aligned_rgb, (sw, sh), interpolation=cv2.INTER_AREA)
    valid = cv2.resize((aligned_mask > 0).astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
    if exclude is not None and np.any(exclude):
        ex = cv2.resize((exclude > 0).astype(np.uint8), (sw, sh), interpolation=cv2.INTER_NEAREST) > 0
        valid = valid & (~ex)
    # 去掉最外圈 3px 避免边缘插值干扰
    if sh > 10 and sw > 10:
        valid[:3, :] = False; valid[-3:, :] = False; valid[:, :3] = False; valid[:, -3:] = False
    if int(valid.sum()) < 64:
        return True, 1.0, 0.0

    # 轻度高斯模糊进一步抑制中高频锐化差异，并统一归一化到 [0, 1]
    ref_g = cv2.GaussianBlur(alignment_gray(ref_s).astype(np.float32), (5, 5), 1.2)
    gen_g = cv2.GaussianBlur(alignment_gray(gen_s).astype(np.float32), (5, 5), 1.2)
    if float(max(ref_g.max(), gen_g.max())) > 1.5:
        ref_g /= 255.0
        gen_g /= 255.0

    rv = ref_g[valid].astype(np.float64)
    gv = gen_g[valid].astype(np.float64)
    r_std = float(rv.std())
    g_std = float(gv.std())

    # 低反差/近纯色块：直接比对中低频亮度差异，不做相关系数除零
    if r_std < 0.03:
        mean_diff = float(np.mean(np.abs(gv - rv)))
        p95 = float(np.percentile(np.abs(gv - rv), 95))
        return (mean_diff < 0.08 and p95 < 0.16), 1.0 - mean_diff, p95

    r_norm = (rv - rv.mean()) / (r_std + 1e-6)
    g_norm = (gv - gv.mean()) / (g_std + 1e-6)
    ncc = float(np.mean(r_norm * g_norm))

    # 局部成片异常检测：先把生成图按全局均值/方差对齐到参考图，再按 8x8 粗网格看最大局部偏移
    gen_matched = (gen_g - gv.mean()) * (r_std / (g_std + 1e-6)) + rv.mean()
    diff_map = np.abs(gen_matched - ref_g)
    worst_patch = 0.0
    gy_edges = np.linspace(0, sh, 9, dtype=int)
    gx_edges = np.linspace(0, sw, 9, dtype=int)
    for yi in range(8):
        for xi in range(8):
            pm = valid[gy_edges[yi]:gy_edges[yi + 1], gx_edges[xi]:gx_edges[xi + 1]]
            if int(pm.sum()) >= 12:
                patch_err = float(diff_map[gy_edges[yi]:gy_edges[yi + 1], gx_edges[xi]:gx_edges[xi + 1]][pm].mean())
                if patch_err > worst_patch:
                    worst_patch = patch_err

    # 归一化局部偏移（相对于图像自身反差与底噪的自适应尺度）
    norm_patch = worst_patch / max(r_std, 0.12)
    passed = (ncc >= 0.92) and (worst_patch <= 0.10) and (norm_patch <= 0.45)
    return passed, ncc, worst_patch


def relative_watermark_boxes(
    boxes: list[tuple[float, float, float, float]],
    tile: Box,
    full_size: tuple[int, int],
    padded_size: tuple[int, int],
    content: Box,
) -> list[tuple[float, float, float, float]]:
    x0, y0, x1, y1 = tile
    fw, fh = full_size
    pw, ph = padded_size
    left, top, right, bottom = content
    result = []
    for a, b, c, d in boxes:
        ix0, iy0 = max(a * fw, x0), max(b * fh, y0)
        ix1, iy1 = min(c * fw, x1), min(d * fh, y1)
        if ix1 <= ix0 or iy1 <= iy0:
            continue
        result.append((
            (left + (ix0 - x0) / (x1 - x0) * (right - left)) / pw,
            (top + (iy0 - y0) / (y1 - y0) * (bottom - top)) / ph,
            (left + (ix1 - x0) / (x1 - x0) * (right - left)) / pw,
            (top + (iy1 - y0) / (y1 - y0) * (bottom - top)) / ph,
        ))
    return result


def edit_region(
    editor: Callable[[EditRequest], Image.Image],
    image: Image.Image,
    args: argparse.Namespace,
    label: str,
    box: Box,
    full_size: tuple[int, int],
    wm_boxes: list[tuple[float, float, float, float]],
    tile: bool = False,
) -> Image.Image:
    prepared, ratio, content = prepare_aspect(image, args.model)
    padded = prepared.size != image.size
    local_boxes = relative_watermark_boxes(
        wm_boxes, box, full_size, prepared.size, content
    )
    prompt = build_prompt(local_boxes, args.remove_watermark, tile=tile, padded=padded)
    request = EditRequest(prepared, prompt, ratio, args.size, label, box)
    generated = editor(request)
    if not isinstance(generated, Image.Image):
        raise RestoreError(f"{label}：图像编辑器没有返回图片。")
    if padded:
        gw, gh = generated.size
        pw, ph = prepared.size
        # 转成临时扩展画布，再无损地裁出原始内容对应区域。
        left, top, right, bottom = content
        crop = (
            left * gw / pw, top * gh / ph,
            right * gw / pw, bottom * gh / ph,
        )
        out_w = max(1, round((right - left) * gw / pw))
        out_h = max(1, round((bottom - top) * gh / ph))
        generated = generated.resize(
            (out_w, out_h), Image.Resampling.LANCZOS, box=crop
        )
    return generated


def restore_image(
    original: Image.Image,
    args: argparse.Namespace,
    editor: Callable[[EditRequest], Image.Image],
) -> Image.Image:
    reset_usage(editor)
    size = target_size(original.size, args)
    w, h = size
    unit = max(w, h) / 2560.0
    wm_boxes = list(args.wm_box or ([DEFAULT_WM_BOX] if args.remove_watermark else []))
    wm = watermark_mask(size, wm_boxes)
    reference = to_array(resize_image(original, size))
    if w * h > 12_000_000:
        reference_lab = np.empty_like(reference)
        for y in range(0, h, 256):
            reference_lab[y:y + 256] = lab(reference[y:y + 256])
    else:
        reference_lab = lab(reference)
    whole = (0, 0, w, h)

    LOG.info("输出尺寸：%d × %d；模式：%s；模型：%s", w, h, args.mode, args.model)
    if args.size in ("6K", "8K"):
        if args.mode == "direct":
            LOG.warning("%s 整图直出会将 4K 生成结果在本地放大；建议使用分块精修以获得更多细节。", args.size)
        else:
            LOG.info("%s 将使用 4K 分块生成并拼接；处理大图会占用较多内存。", args.size)
    if wm_boxes:
        LOG.info("将移除水印；颜色校正会跳过指定的水印区域。")
    LOG.info("正在生成整图修复底图……")

    # 保留原图更多的像素；若原图远大于输出，则适度缩小以减少上传量。
    base_input = original
    if max(original.size) > max(size) * 1.5:
        base_input = resize_image(original, size)
    generated = edit_region(
        editor, base_input, args, "整图", whole, size, wm_boxes
    )
    LOG.info("正在对齐整图并还原原图色调……")
    aligned = align_image(generated, reference, wm)
    LOG.info("整图对齐方式：%s", aligned.method)
    if not aligned.confident and aligned.error > 0.06:
        raise RestoreError(
            "生成的整图与原图差异过大，已停止输出以避免保存错误照片。"
            "可以重新运行，或更换模型重试。"
        )
    if aligned.method == "identity":
        LOG.info("整图使用原始位置（无需校正，或自动对齐置信度不足）。")

    base = color_match(
        aligned.image, aligned.mask, reference_lab, wm,
        sigma=40 * unit, strength=args.color_strength,
    )
    del aligned, generated

    if args.mode == "tiled":
        boxes = tile_boxes(size, args.grid)
        acc = np.zeros((h, w, 3), np.float32)
        weights = np.zeros((h, w), np.float32)
        high_acc = np.zeros((h, w, 3), np.float32)
        best_dist = np.full((h, w), -1.0, np.float32)
        base_u8 = to_image(base)

        # 所有分块优先使用原始细节；水印区域改用已经清理的底图。
        jobs = []
        for i, box in enumerate(boxes, 1):
            x0, y0, x1, y1 = box
            tile_ref = reference[y0:y1, x0:x1]
            gray = alignment_gray(tile_ref)
            # 纯色背景无需额外调用 API，直接保留一致的底图。
            small_gray = cv2.resize(
                gray, (min(256, gray.shape[1]), min(256, gray.shape[0])),
                interpolation=cv2.INTER_AREA,
            ).astype(np.float32)
            if float(small_gray.std()) < 1.5:
                LOG.info("分块 %d/%d 为平坦背景，保留整图底图。", i, len(boxes))
                continue

            ow, oh = original.size
            src_box = (
                x0 * ow / w, y0 * oh / h,
                x1 * ow / w, y1 * oh / h,
            )
            # 从原图裁剪，保留原始细节。
            crop_w = max(x1 - x0, int(round(src_box[2] - src_box[0])))
            crop_h = max(y1 - y0, int(round(src_box[3] - src_box[1])))
            if max(crop_w, crop_h) > 4096:
                factor = 4096 / max(crop_w, crop_h)
                crop_w = max(1, int(round(crop_w * factor)))
                crop_h = max(1, int(round(crop_h * factor)))
            crop = original.resize(
                (crop_w, crop_h), Image.Resampling.LANCZOS, box=src_box
            )

            local_wm = wm[y0:y1, x0:x1]
            if np.any(local_wm):
                # 将底图中的干净区域贴入分块，防止局部重建再次带回水印。
                clean = to_array(resize_image(base_u8.crop(box), crop.size))
                crop_arr = to_array(crop)
                alpha = cv2.resize(
                    local_wm.astype(np.float32), crop.size,
                    interpolation=cv2.INTER_LINEAR,
                )[..., None]
                crop = to_image(crop_arr * (1 - alpha) + clean * alpha)
            jobs.append((i, box, crop))

        LOG.info("开始并行修复 %d 个分块（并发数 %d）……", len(jobs), args.workers)

        def run_tile(job):
            i, box, crop = job
            started = time.monotonic()
            img = edit_region(
                editor, crop, args, f"分块 {i}/{len(boxes)}",
                box, size, wm_boxes, tile=True,
            )
            return img, time.monotonic() - started

        failures = 0
        accepted = 0
        with ThreadPoolExecutor(max_workers=args.workers, thread_name_prefix="gemini") as pool:
            futures = {pool.submit(run_tile, job): job for job in jobs}
            try:
                for future in as_completed(futures):
                    i, box, _ = futures[future]
                    x0, y0, x1, y1 = box
                    try:
                        img, elapsed = future.result()
                    except FatalAPIError:
                        for other in futures:
                            other.cancel()
                        raise
                    except RestoreError as exc:
                        failures += 1
                        LOG.warning(
                            "分块 %d/%d 处理失败，该区域保留整图底图。原因：%s",
                            i, len(boxes), exc,
                        )
                        continue

                    sl = np.s_[y0:y1, x0:x1]
                    local_wm = wm[sl]

                    def evaluate_tile(candidate_img: Image.Image) -> tuple[Alignment, bool, float, float]:
                        t_aligned = align_image(candidate_img, reference[sl], local_wm, box, size)
                        ok, ncc, w_patch = check_tile_consistency(
                            t_aligned.image, t_aligned.mask, reference[sl], local_wm
                        )
                        # 水印附近同时用干净底图复核一次，避免水印本身拉低相关性。
                        if not ok and np.any(local_wm):
                            clean_t = align_image(candidate_img, base[sl], None, box, size)
                            ok2, ncc2, w_patch2 = check_tile_consistency(
                                clean_t.image, clean_t.mask, base[sl], None
                            )
                            if ok2 or ncc2 > ncc:
                                t_aligned, ok, ncc, w_patch = clean_t, ok2, ncc2, w_patch2
                        return t_aligned, ok, ncc, w_patch

                    tile, ok, ncc, w_patch = evaluate_tile(img)
                    if not ok:
                        LOG.warning(
                            "分块 %d/%d 检测到结构漂移（相关度 %.3f，最大局部偏差 %.3f），自动重试 1 次……",
                            i, len(boxes), ncc, w_patch,
                        )
                        try:
                            retry_img, retry_elapsed = run_tile(futures[future])
                            elapsed += retry_elapsed
                            retry_tile, retry_ok, retry_ncc, retry_patch = evaluate_tile(retry_img)
                            if retry_ok or retry_ncc > ncc:
                                img, tile, ok, ncc, w_patch = retry_img, retry_tile, retry_ok, retry_ncc, retry_patch
                        except RestoreError as exc:
                            LOG.warning("分块 %d/%d 自动重试失败：%s", i, len(boxes), exc)

                    if not ok:
                        failures += 1
                        LOG.warning(
                            "分块 %d/%d 重试后仍存在结构漂移（相关度 %.3f，局部偏差 %.3f），已弃用并保留整图底图。",
                            i, len(boxes), ncc, w_patch,
                        )
                        continue

                    corrected = color_match(
                        tile.image, tile.mask, reference_lab[sl], local_wm,
                        sigma=28 * unit, strength=args.color_strength,
                    )
                    weight = feather(tile.mask, box, size, 110 * unit)
                    low_sigma = max(4.0, 10.0 * unit)
                    low = cv2.GaussianBlur(corrected, (0, 0), low_sigma, borderType=cv2.BORDER_REPLICATE)
                    high = corrected - low
                    acc[sl] += low * weight[..., None]
                    weights[sl] += weight

                    # 高频纹理仅在极窄中线过渡，其余重叠区域直接采用离边界更远的那一块，避免细纹理互相平均变糊。
                    dist_in = interior_distance(tile.mask, box, size)
                    prev_dist = best_dist[sl]
                    valid_hf = tile.mask > 0
                    band = max(4.0, 4.0 * unit)
                    first_here = valid_hf & (prev_dist < 0)
                    blend_here = valid_hf & (prev_dist >= 0)
                    if np.any(first_here):
                        high_acc[sl][first_here] = high[first_here]
                        prev_dist[first_here] = dist_in[first_here]
                    if np.any(blend_here):
                        t = smooth((dist_in[blend_here] - prev_dist[blend_here] + band) / (2.0 * band))
                        high_acc[sl][blend_here] = (
                            high_acc[sl][blend_here] * (1.0 - t[..., None])
                            + high[blend_here] * t[..., None]
                        )
                        prev_dist[blend_here] = np.maximum(prev_dist[blend_here], dist_in[blend_here])
                    best_dist[sl] = prev_dist

                    accepted += 1
                    LOG.info(
                        "分块 %d/%d 完成：对齐 %s，生成耗时 %.1f 秒。",
                        i, len(boxes), tile.method, elapsed,
                    )
                    del tile, corrected, low, high, weight, dist_in, img
            except BaseException:
                stop = getattr(editor, "stop", None)
                if isinstance(stop, threading.Event):
                    stop.set()
                for future in futures:
                    future.cancel()
                raise

        if jobs and accepted == 0:
            raise RestoreError("所有分块都未能成功修复，未保存结果。可以使用 --mode direct 重试。")
        if failures:
            LOG.warning("共有 %d 个分块使用了整图底图。", failures)

        LOG.info("正在无缝融合分块（高低频分离）……")
        low_sigma = max(4.0, 10.0 * unit)
        base_low = cv2.GaussianBlur(base, (0, 0), low_sigma, borderType=cv2.BORDER_REPLICATE)
        base_high = base - base_low
        if w * h > 12_000_000:
            for y in range(0, h, 256):
                rows = slice(y, min(h, y + 256))
                bw = np.clip(1 - weights[rows], 0, 1)
                denom = (weights[rows] + bw)[..., None]
                low_blend = (acc[rows] + base_low[rows] * bw[..., None]) / denom
                hf_alpha = np.clip(weights[rows], 0, 1)[..., None]
                high_blend = high_acc[rows] * hf_alpha + base_high[rows] * (1.0 - hf_alpha)
                acc[rows] = np.clip(low_blend + high_blend, 0, 1)
            result = acc
            del weights, high_acc, best_dist, base_low, base_high
        else:
            base_weight = np.clip(1 - weights, 0, 1)
            low_blend = (acc + base_low * base_weight[..., None]) / (weights + base_weight)[..., None]
            hf_alpha = np.clip(weights, 0, 1)[..., None]
            high_blend = high_acc * hf_alpha + base_high * (1.0 - hf_alpha)
            result = np.clip(low_blend + high_blend, 0, 1)
            del acc, weights, base_weight, high_acc, best_dist, base_low, base_high

        if wm_boxes:
            inner = np.zeros((h, w), np.uint8)
            for b in wm_boxes:
                x0, y0, x1, y1 = normalized_box_to_pixels(b, size)
                inner[y0:y1, x0:x1] = 1
            r = max(1, int(round(10 * unit)))
            inner = cv2.dilate(
                inner, cv2.getStructuringElement(cv2.MORPH_ELLIPSE, (2 * r + 1, 2 * r + 1))
            )
            dist = cv2.distanceTransform(1 - inner, cv2.DIST_L2, 5)
            if w * h > 12_000_000:
                for y in range(0, h, 256):
                    rows = slice(y, min(h, y + 256))
                    alpha = (1 - smooth(dist[rows] / max(1.0, 65 * unit)))[..., None]
                    result[rows] = result[rows] * (1 - alpha) + base[rows] * alpha
            else:
                alpha = (1 - smooth(dist / max(1.0, 65 * unit)))[..., None]
                result = result * (1 - alpha) + base * alpha
    else:
        result = base

    LOG.info("正在进行轻微的细节优化……")
    return to_image(polish(result))


# ---------------------------------------------------------------------------
# 文件与命令行
# ---------------------------------------------------------------------------

def parse_grid(value: str) -> tuple[int, int]:
    m = re.fullmatch(r"\s*(\d+)\s*[xX×*]\s*(\d+)\s*", value)
    if not m:
        raise argparse.ArgumentTypeError("分块格式应为 列数x行数，例如 2x2 或 3x2。")
    cols, rows = int(m[1]), int(m[2])
    if not (1 <= cols <= 6 and 1 <= rows <= 6):
        raise argparse.ArgumentTypeError("每行或每列的分块数必须在 1 到 6 之间。")
    return cols, rows


def parse_wm_box(value: str) -> tuple[float, float, float, float]:
    try:
        values = tuple(float(v.strip()) for v in value.split(","))
    except ValueError as exc:
        raise argparse.ArgumentTypeError("水印坐标格式应为 x0,y0,x1,y1。") from exc
    if (
        len(values) != 4 or not all(math.isfinite(v) and 0 <= v <= 1 for v in values)
        or values[0] >= values[2] or values[1] >= values[3]
    ):
        raise argparse.ArgumentTypeError(
            "水印坐标必须是 0 到 1 之间的四个数，且 x0 < x1、y0 < y1。"
        )
    return values  # type: ignore[return-value]


def positive_float(value: str) -> float:
    try:
        n = float(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请输入正数。") from exc
    if not math.isfinite(n) or n <= 0:
        raise argparse.ArgumentTypeError("请输入大于 0 的有限数值。")
    return n


def positive_int(value: str) -> int:
    try:
        n = int(value)
    except ValueError as exc:
        raise argparse.ArgumentTypeError("请输入正整数。") from exc
    if n <= 0:
        raise argparse.ArgumentTypeError("请输入正整数。")
    return n


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        description="使用 Gemini 修复照片并提升分辨率，保留原图色调。",
        formatter_class=argparse.ArgumentDefaultsHelpFormatter,
    )
    p.add_argument("inputs", nargs="+", type=Path, metavar="图片或文件夹",
                   help="一张或多张图片，或包含图片的文件夹（不递归子文件夹）")
    p.add_argument("-o", "--output", type=Path, default=None,
                   help="输出文件夹；默认保存在程序目录下的 output 文件夹")
    p.add_argument("--mode", choices=("direct", "tiled"), default="direct",
                   help="direct：整图一次修复；tiled：整图加分块细节修复")
    p.add_argument("--grid", type=parse_grid, default=None, metavar="列x行",
                   help="分块数量，默认 2x2；指定此参数时使用 tiled 模式")
    p.add_argument("--size", type=str.upper, choices=("1K", "2K", "4K", "6K", "8K"), default="2K",
                   help="输出分辨率档位；长边分别为 1280、2560、3840、5120、7680 像素，6K/8K 建议使用 tiled 模式")
    p.add_argument("--scale", type=positive_float, default=None,
                   help="按原图尺寸的指定倍数输出，例如 1.5 或 2")
    p.add_argument("--max-side", type=positive_int, default=None, metavar="像素",
                   help="设置输出长边；与 --scale 同用时作为上限")
    p.add_argument("--model", default=None, help="Gemini 模型；默认读取 .env 的 GEMINI_MODEL")
    p.add_argument("--color-strength", type=float, default=0.95, metavar="0-1",
                   help="还原原图色彩的强度：0 不校正，1 完全贴近原图")
    watermarks = p.add_mutually_exclusive_group()
    watermarks.add_argument("--remove-watermark", action="store_true",
                            help="移除可见水印，默认排除右下角区域参与色彩校正")
    watermarks.add_argument("--keep-watermark", action="store_true",
                            help="保留水印，可覆盖拖拽脚本的默认去水印设置")
    p.add_argument("--wm-box", type=parse_wm_box, action="append", default=None,
                   metavar="X0,Y0,X1,Y1",
                   help="指定水印的归一化坐标并启用去水印；可重复指定多个区域")
    p.add_argument("--format", choices=("png", "jpg"), default="png", help="输出格式")
    p.add_argument("--save-closeup", action="store_true",
                   help="额外保存一张中上部区域的 100%% 原始像素裁剪图")
    p.add_argument("--workers", type=int, choices=range(1, 9), default=4, metavar="1-8",
                   help="分块模式的最大并发请求数")
    p.add_argument("--retries", type=int, choices=range(0, 11), default=3, metavar="0-10",
                   help="临时 API 错误的最大重试次数")
    p.add_argument("--overwrite", action="store_true",
                   help="覆盖同名输出文件；仍会保护原始输入文件")
    p.add_argument("--dry-run-local", action="store_true", help=argparse.SUPPRESS)
    return p


def configure_environment(args: argparse.Namespace, parser: argparse.ArgumentParser) -> None:
    load_dotenv(APP_DIR / ".env", override=False, encoding="utf-8-sig")
    args.model = (args.model or os.getenv("GEMINI_MODEL") or DEFAULT_MODEL).strip()
    if not args.model:
        args.model = DEFAULT_MODEL
    if not math.isfinite(args.color_strength) or not 0 <= args.color_strength <= 1:
        parser.error("--color-strength 必须在 0 到 1 之间。")
    if args.grid is not None:
        if args.mode != "tiled":
            # 拖拽分块模式总会传入 tiled；显式 direct 与 grid 冲突时提示用户。
            if getattr(args, "_explicit_direct", False):
                parser.error("--grid 只能用于 --mode tiled。")
            args.mode = "tiled"
    else:
        args.grid = (2, 2)
    if args.keep_watermark:
        if args.wm_box:
            parser.error("--keep-watermark 不能与 --wm-box 同时使用。")
        args.remove_watermark = False
    elif args.wm_box:
        args.remove_watermark = True

    model = args.model.removeprefix("models/")
    if args.size != "1K" and (
        model.startswith("gemini-2.5-flash-image")
        or model.startswith("gemini-3.1-flash-lite-image")
    ):
        LOG.warning(
            "模型 %s 仅支持约 1K 的原生图像输出；本次仍可输出指定尺寸，"
            "但最终图片会在本地缩放。建议改用 %s 或 --size 1K。",
            args.model, DEFAULT_MODEL,
        )


def collect_inputs(inputs: list[Path]) -> list[tuple[Path, Path]]:
    found: list[tuple[Path, Path]] = []
    seen: set[Path] = set()
    for item in inputs:
        item = item.expanduser().resolve()
        if item.is_dir():
            files = [
                p for p in sorted(item.iterdir(), key=lambda q: q.name.casefold())
                if p.is_file() and p.suffix.lower() in EXTENSIONS
                and not p.name.startswith(".")
            ]
            default_out = APP_DIR / "output"
        elif item.is_file():
            if item.suffix.lower() not in EXTENSIONS:
                raise RestoreError(
                    f"不支持的文件格式：{item.name}。"
                    f"支持 {SUPPORTED_FORMATS_TEXT}；iPhone HEIC 请先转换为 JPG。"
                )
            files = [item]
            default_out = APP_DIR / "output"
        else:
            raise RestoreError(f"找不到文件或文件夹：{item}")
        for f in files:
            resolved = f.resolve()
            if resolved not in seen:
                seen.add(resolved)
                found.append((resolved, default_out))
    if not found:
        raise RestoreError("没有找到可处理的图片。")
    return found


def reserve_names(
    source: Path, out_dir: Path, args: argparse.Namespace, protected: set[Path]
) -> tuple[Path, Path | None]:
    suffix = "dryrun" if args.dry_run_local else f"restored_{args.mode}"
    stem = f"{source.stem}_{suffix}"
    ext = "." + args.format
    n = 1
    while True:
        name = stem if n == 1 else f"{stem}_{n}"
        main = out_dir / (name + ext)
        close = out_dir / (name + "_closeup" + ext) if args.save_closeup else None
        candidates = [main] + ([close] if close else [])
        collision = any(
            p.resolve() in protected or (p.exists() and not args.overwrite)
            for p in candidates
        )
        if not collision:
            return main, close
        n += 1


def save_image(im: Image.Image, path: Path, fmt: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp = tempfile.mkstemp(prefix=".restore-", suffix=".tmp", dir=path.parent)
    os.close(fd)
    try:
        if fmt == "jpg":
            im.save(
                temp, format="JPEG", quality=96, subsampling=0,
                icc_profile=SRGB_BYTES, optimize=True,
            )
        else:
            im.save(temp, format="PNG", icc_profile=SRGB_BYTES, compress_level=4)
        os.replace(temp, path)
    finally:
        if os.path.exists(temp):
            os.unlink(temp)


def closeup(im: Image.Image) -> Image.Image:
    w, h = im.size
    cw, ch = min(w, 640), min(h, 640)
    # 竖图取中上部，横图取中心；不缩放，便于检查真实像素。
    cx = w // 2
    cy = int(round(h * (0.28 if h > w else 0.5)))
    x0 = max(0, min(w - cw, cx - cw // 2))
    y0 = max(0, min(h - ch, cy - ch // 2))
    return im.crop((x0, y0, x0 + cw, y0 + ch))


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        if hasattr(stream, "reconfigure"):
            try:
                stream.reconfigure(encoding="utf-8", errors="replace")
            except (OSError, ValueError):
                pass
    logging.basicConfig(
        level=logging.INFO, format="%(asctime)s  %(message)s",
        datefmt="%H:%M:%S", force=True,
    )
    # 避免第三方库输出过多请求日志。
    for name in ("httpx", "httpx2", "httpcore", "google", "google_genai"):
        logging.getLogger(name).setLevel(logging.WARNING)

    parser = build_parser()
    actual_argv = list(sys.argv[1:] if argv is None else argv)
    args = parser.parse_args(actual_argv)
    for i, token in enumerate(actual_argv):
        if token == "--mode" and i + 1 < len(actual_argv):
            args._explicit_direct = actual_argv[i + 1] == "direct"
        elif token.startswith("--mode="):
            args._explicit_direct = token.split("=", 1)[1] == "direct"
    configure_environment(args, parser)

    editor = None
    success = failed = 0
    try:
        files = collect_inputs(args.inputs)
        protected = {p for p, _ in files}
        if args.dry_run_local:
            LOG.warning("离线测试模式：不会调用 API，也不会生成新的修复细节。")
            editor = dry_run_editor
        else:
            key = get_api_key()
            editor = GeminiEditor(key, args.model, retries=args.retries)
            calls = 1 if args.mode == "direct" else 1 + args.grid[0] * args.grid[1]
            LOG.info(
                "共 %d 张图片，每张最多常规调用 %d 次 API（重试会增加调用次数）。",
                len(files), calls,
            )

        for index, (source, default_out) in enumerate(files, 1):
            LOG.info("[%d/%d] 读取图片：%s", index, len(files), source)
            start = time.monotonic()
            reset_usage(editor)
            try:
                original = load_image(source)
                if min(original.size) < 16:
                    raise RestoreError("输入图片太小，每一边至少需要 16 像素。")
                with Image.open(source) as raw:
                    icc = raw.info.get("icc_profile")
                if icc:
                    try:
                        desc = ImageCms.getProfileDescription(
                            ImageCms.ImageCmsProfile(io.BytesIO(icc))
                        ).strip()
                    except Exception:
                        desc = "内嵌 ICC"
                    LOG.info("已将色彩配置 %s 转换为 sRGB。", desc)
                else:
                    LOG.info("原图未内嵌 ICC，按 sRGB 处理。")

                out_dir = args.output.expanduser().resolve() if args.output else default_out
                out_dir.mkdir(parents=True, exist_ok=True)
                # 在付费调用前验证尺寸，并确认输出目录可写。
                planned = target_size(original.size, args)
                with tempfile.TemporaryFile(dir=out_dir):
                    pass
                if args.scale is not None or args.max_side is not None:
                    if max(planned) > LONG_SIDE[args.size] * 1.25:
                        LOG.warning(
                            "指定的输出尺寸大于当前 %s 档位，细节不会因此增加；"
                            "可改用更高的 --size。", args.size,
                        )

                result = restore_image(original, args, editor)
                output, crop_path = reserve_names(source, out_dir, args, protected)
                save_image(result, output, args.format)
                protected.add(output.resolve())
                LOG.info(
                    "已保存：%s（%d × %d，耗时 %.1f 秒）",
                    output, result.width, result.height, time.monotonic() - start,
                )
                if crop_path:
                    save_image(closeup(result), crop_path, args.format)
                    protected.add(crop_path.resolve())
                    LOG.info("已保存 100%% 特写：%s", crop_path)
                success += 1
                del original, result
            except FatalAPIError as exc:
                failed += 1
                LOG.error("错误：%s", exc)
                if index < len(files):
                    LOG.error("已停止后续图片，避免重复失败。")
                break
            except (RestoreError, OSError, ValueError, cv2.error, Image.DecompressionBombError, MemoryError) as exc:
                failed += 1
                message = "内存不足，请降低分辨率后重试。" if isinstance(exc, MemoryError) else str(exc)
                LOG.error("处理失败 %s：%s", source.name, message)
            finally:
                tracker = getattr(editor, "cost_tracker", None)
                if isinstance(tracker, CostTracker):
                    tracker.log_summary()
        LOG.info("处理结束：成功 %d 张，失败 %d 张。", success, failed)
        return 0 if failed == 0 else 1
    except KeyboardInterrupt:
        LOG.error("用户已取消处理。")
        return 130
    except RestoreError as exc:
        LOG.error("错误：%s", exc)
        return 1
    finally:
        if isinstance(editor, GeminiEditor):
            editor.close()


if __name__ == "__main__":
    _portable_temp = APP_DIR / ".cache" / "temp"
    _portable_temp.mkdir(parents=True, exist_ok=True)
    tempfile.tempdir = str(_portable_temp)
    sys.exit(main())
