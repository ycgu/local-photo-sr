#!/usr/bin/env python3
"""便携式照片修复桌面应用。所有配置、缓存和成品均保存在程序目录内。"""
from __future__ import annotations

import argparse
import gc
import io
import json
import logging
import math
import os
import re
import secrets
import subprocess
import sys
import tempfile
import threading
import time
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, quote, unquote, urlsplit

APP_DIR = (Path(sys.executable).resolve().parent if getattr(sys, "frozen", False)
           else Path(__file__).resolve().parent)

MODELS = ("gemini-nano-banana-2.1", "gemini-2.5-flash-image", "gemini-3-pro-image")
MAX_UPLOAD = 100 * 1024 * 1024
SIZES = {"1K", "2K", "4K", "6K", "8K"}


def configure_portable_environment() -> None:
    temp = APP_DIR / ".cache" / "temp"
    temp.mkdir(parents=True, exist_ok=True)
    for name in ("TEMP", "TMP", "TMPDIR"):
        os.environ[name] = str(temp)
    tempfile.tempdir = str(temp)
    sys.dont_write_bytecode = True


# 在导入图像库前设置缓存位置；直接导入本模块进行测试时不会启动窗口。
if __name__ == "__main__":
    try:
        configure_portable_environment()
    except OSError as exc:
        message = f"无法写入程序文件夹，请将整个程序移动到可写的文件夹后重试。\n\n{APP_DIR}\n{exc}"
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, message, "照片修复", 0x10)
        elif sys.stderr:
            print(message, file=sys.stderr)
        sys.exit(1)

if str(APP_DIR) not in sys.path:
    sys.path.insert(0, str(APP_DIR))

import restore_photo as engine
from dotenv import dotenv_values, set_key
from PIL import Image


class AppError(Exception):
    def __init__(self, message: str, status: int = 400):
        super().__init__(message)
        self.status = status


def safe_name(value: str) -> str:
    name = value.replace("\\", "/").split("/")[-1]
    name = re.sub(r'[<>:"/\\|?*\x00-\x1f]', "_", name).strip(" .")
    stem, suffix = os.path.splitext(name)
    stem = stem[:100] or "photo"
    if stem.split(".")[0].upper() in {
        "CON", "PRN", "AUX", "NUL",
        *(f"COM{i}" for i in range(1, 10)),
        *(f"LPT{i}" for i in range(1, 10)),
    }:
        stem = "_" + stem
    return stem + suffix.lower()


def valid_key(key: str) -> bool:
    return bool(key and key != engine.KEY_PLACEHOLDER and key.upper() not in {
        "YOUR_API_KEY", "YOUR_GEMINI_API_KEY", "API_KEY"
    })


class LogHandler(logging.Handler):
    def __init__(self, state: "State"):
        super().__init__(logging.INFO)
        self.state = state

    def emit(self, record: logging.LogRecord) -> None:
        try:
            self.state.log(record.getMessage(), record.levelname)
        except Exception:
            self.handleError(record)


class State:
    def __init__(self, root: Path = APP_DIR, output: Path | None = None,
                 dry_run: bool = False):
        self.root = Path(root).resolve()
        self.root.mkdir(parents=True, exist_ok=True)
        self.output = Path(output).resolve() if output else self.root / "output"
        cache = self.root / ".cache"
        cache.mkdir(parents=True, exist_ok=True)
        self.temp = tempfile.TemporaryDirectory(prefix="session-", dir=cache)
        self.work = Path(self.temp.name)
        self.dry_run = dry_run
        self.token = secrets.token_urlsafe(32)
        self.lock = threading.RLock()
        self.photos: dict[str, dict] = {}
        self.job: dict | None = None
        self.counter = 0
        self.worker: threading.Thread | None = None
        self.last_seen = time.monotonic()
        self.connected = False
        self.closing_at: float | None = None
        self.secret_values: set[str] = set()
        self.handler = LogHandler(self)
        self.logger = engine.LOG
        self.logger.setLevel(logging.INFO)
        self.logger.addHandler(self.handler)

    @property
    def env_path(self) -> Path:
        return self.root / ".env"

    def settings(self) -> tuple[str, str]:
        with self.lock:
            values = dotenv_values(self.env_path, encoding="utf-8-sig") if self.env_path.exists() else {}
            key = (values.get("GEMINI_API_KEY") or "").strip()
            if not valid_key(key):
                key = (os.getenv("GEMINI_API_KEY") or os.getenv("GOOGLE_API_KEY") or "").strip()
            if not valid_key(key):
                key = ""
            model = (values.get("GEMINI_MODEL") or os.getenv("GEMINI_MODEL")
                     or engine.DEFAULT_MODEL).strip()
            if key:
                self.secret_values.add(key)
            return key, model

    def config(self) -> dict:
        key, model = self.settings()
        models = list(MODELS)
        if model not in models:
            models.append(model)
        return {
            "has_key": bool(key),
            "model": model,
            "models": models,
            "output": str(self.output),
            "portable": True,
            "dry_run": self.dry_run,
            "defaults": {
                "mode": "direct", "size": "2K", "format": "png",
                "remove_watermark": False, "color_strength": 0.95,
            },
        }

    def save_config(self, data: dict) -> dict:
        with self.lock:
            model = str(data.get("model") or engine.DEFAULT_MODEL).strip()
            if model not in self.config()["models"]:
                raise AppError("请选择支持的模型。")
            key = data.get("api_key", "")
            if not isinstance(key, str):
                raise AppError("API 密钥格式不正确。")
            key = key.strip()
            if key:
                if not valid_key(key) or not key.isascii() or any(
                    c.isspace() or ord(c) < 33 or ord(c) == 127 or c in "'\"\\"
                    for c in key
                ):
                    raise AppError("API 密钥格式不正确，请检查是否包含空格或多余字符。")
            self.root.mkdir(parents=True, exist_ok=True)
            if not self.env_path.exists():
                fd = os.open(self.env_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
                os.close(fd)
            try:
                if key:
                    set_key(self.env_path, "GEMINI_API_KEY", key, encoding="utf-8-sig",
                            quote_mode="never")
                    self.secret_values.add(key)
                old = dotenv_values(self.env_path, encoding="utf-8-sig")
                # 同一模型无需重写，减少对本地配置的改动。
                if old.get("GEMINI_MODEL") != model:
                    set_key(self.env_path, "GEMINI_MODEL", model, encoding="utf-8-sig",
                            quote_mode="never")
            except UnicodeError as exc:
                raise AppError("无法读取 .env 文件，请将其保存为 UTF-8 编码。") from exc
            return self.config()

    def redact(self, message: str) -> str:
        for secret in tuple(self.secret_values):
            message = message.replace(secret, "[已隐藏密钥]")
        return message

    def add_photo(self, name: str, data: bytes) -> dict:
        name = safe_name(name)
        if Path(name).suffix.lower() not in engine.EXTENSIONS:
            raise AppError(
                f"不支持此文件格式，请选择 {engine.SUPPORTED_FORMATS_TEXT} 图片。"
            )
        if not data:
            raise AppError("文件内容为空。")
        pid = secrets.token_hex(12)
        folder = self.work / pid
        folder.mkdir()
        try:
            path = folder / name
            path.write_bytes(data)
            # 只要 Pillow 能打开并解码即可，兼容被存成 .jpg/.webp 的 MPO、AVIF 等。
            image = engine.load_image(path)
            if min(image.size) < 16:
                raise AppError("图片太小，每一边至少需要 16 像素。")
            preview = image.copy()
            preview.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
            preview.save(folder / "before.jpg", quality=92, icc_profile=engine.SRGB_BYTES)
            thumb = image.copy()
            thumb.thumbnail((160, 160), Image.Resampling.LANCZOS)
            thumb.save(folder / "thumb.jpg", quality=85, icc_profile=engine.SRGB_BYTES)
        except Exception as exc:
            shutil_rmtree(folder)
            if isinstance(exc, AppError):
                raise
            raise AppError(f"无法读取图片：{self.redact(str(exc))}") from exc

        with self.lock:
            self.photos[pid] = {
                "id": pid, "name": name, "width": image.width, "height": image.height,
                "path": path, "folder": folder, "status": "ready",
                "result": None, "error": "", "result_size": None,
            }
            return self.public_photo(self.photos[pid])

    def public_photo(self, p: dict) -> dict:
        result = p.get("result")
        return {
            "id": p["id"], "name": p["name"], "width": p["width"], "height": p["height"],
            "status": p["status"], "error": p["error"],
            "result_name": result.name if result else "",
            "result_path": str(result) if result else "",
            "result_size": p["result_size"],
            "revision": p.get("revision", 0),
            "cost_usd": (p.get("usage") or {}).get("cost_usd"),
            "cost_jpy": (p.get("usage") or {}).get("cost_jpy_approx"),
            "cost_cny": (p.get("usage") or {}).get("cost_cny_approx"),
            "calls": (p.get("usage") or {}).get("calls", 0),
            "estimated_only": (p.get("usage") or {}).get("estimated_only", False),
            "tokens_summary": {
                k: p["usage"][k]
                for k in ("input_tokens", "output_image_tokens", "output_text_tokens")
            } if p.get("usage") else None,
        }

    def photo(self, pid: str) -> dict:
        with self.lock:
            p = self.photos.get(pid)
            if p is None:
                raise AppError("找不到这张图片。", 404)
            return p

    def remove_photo(self, pid: str) -> None:
        with self.lock:
            if self.busy():
                raise AppError("正在处理图片，请等待处理完成。", 409)
            p = self.photo(pid)
            del self.photos[pid]
            shutil_rmtree(p["folder"])

    def busy(self) -> bool:
        return bool(self.job and self.job["status"] == "running")

    def snapshot(self, since: int = 0) -> dict:
        with self.lock:
            job = None
            if self.job:
                job = {k: v for k, v in self.job.items() if k not in {"logs"}}
                logs = self.job["logs"]
                job["logs"] = [entry for entry in logs if entry["n"] >= since]
                job["next"] = logs[-1]["n"] + 1 if logs else 0
                job["elapsed"] = round(
                    (self.job.get("finished") or time.time()) - self.job["started"], 1
                )
            return {"job": job, "photos": [self.public_photo(p) for p in self.photos.values()]}

    def log(self, message: str, level: str = "INFO") -> None:
        with self.lock:
            job = self.job
            if not job or job["status"] != "running":
                return
            message = self.redact(message)
            n = job["logs"][-1]["n"] + 1 if job["logs"] else 0
            job["logs"].append({
                "n": n, "time": time.strftime("%H:%M:%S"),
                "level": level, "message": message,
            })
            if len(job["logs"]) > 2000:
                del job["logs"][:500]
            frac = None
            if "正在生成整图" in message:
                frac = 0.12
            elif "正在对齐整图" in message:
                frac = 0.55 if job["mode"] == "direct" else 0.35
            elif "开始并行修复" in message:
                frac = 0.40
            elif match := re.search(r"分块 (\d+)/(\d+)", message):
                if any(w in message for w in ("完成：", "处理失败", "已弃用")):
                    job["tiles_done"] += 1
                    frac = 0.40 + 0.45 * job["tiles_done"] / max(1, int(match[2]))
            elif "正在无缝融合" in message:
                frac = 0.87
            elif "正在进行轻微" in message:
                frac = 0.93
            if frac is not None:
                current = job["completed"]
                progress = 100 * (current + frac) / max(1, job["total"])
                job["progress"] = max(job["progress"], min(99, round(progress)))
            job["message"] = message.splitlines()[0][:180] if message else ""

    def start_job(self, data: dict) -> dict:
        with self.lock:
            if self.busy():
                raise AppError("已有图片正在处理，请稍候。", 409)
            ids = data.get("ids")
            if not isinstance(ids, list) or not ids or not all(isinstance(i, str) for i in ids):
                raise AppError("请先添加照片。")
            ids = list(dict.fromkeys(ids))
            for pid in ids:
                self.photo(pid)

            mode = data.get("mode", "direct")
            size = data.get("size", "2K")
            fmt = data.get("format", "png")
            if mode not in ("direct", "tiled") or size not in SIZES:
                raise AppError("修复模式或分辨率无效。")
            if fmt not in ("png", "jpg"):
                raise AppError("输出格式无效。")
            try:
                strength = float(data.get("color_strength", 0.95))
            except (TypeError, ValueError) as exc:
                raise AppError("色彩还原强度无效。") from exc
            if not math.isfinite(strength) or not 0 <= strength <= 1:
                raise AppError("色彩还原强度必须在 0 到 1 之间。")

            key, saved_model = self.settings()
            model = str(data.get("model") or saved_model)
            if model not in self.config()["models"]:
                raise AppError("请选择支持的模型。")
            if not key and not self.dry_run:
                raise AppError("请先填写并保存 Gemini API 密钥。")

            argv = ["photo.png", "--mode", mode, "--size", size, "--format", fmt,
                    "--color-strength", str(strength), "--model", model]
            if mode == "tiled":
                argv += ["--grid", "2x2"]
            watermark = bool(data.get("remove_watermark", False))
            if watermark:
                argv.append("--remove-watermark")
                boxes = str(data.get("wm_box") or "").strip()
                if boxes:
                    for box in re.split(r"[;；\n]+", boxes):
                        if not box.strip():
                            continue
                        try:
                            engine.parse_wm_box(box.strip())
                        except argparse.ArgumentTypeError as exc:
                            raise AppError(str(exc)) from exc
                        argv += ["--wm-box", box.strip()]
            args = engine.build_parser().parse_args(argv)
            args.grid = (2, 2)
            args.model = model
            args.dry_run_local = self.dry_run

            try:
                self.output.mkdir(parents=True, exist_ok=True)
                with tempfile.TemporaryFile(dir=self.output):
                    pass
            except OSError as exc:
                raise AppError(f"无法写入输出文件夹：{self.output}\n{exc}") from exc

            for pid in ids:
                try:
                    p = self.photos[pid]
                    engine.target_size((p["width"], p["height"]), args)
                except engine.RestoreError as exc:
                    raise AppError(str(exc)) from exc

            self.counter += 1
            self.job = {
                "id": self.counter, "status": "running", "mode": mode,
                "total": len(ids), "completed": 0, "success": 0, "failed": 0,
                "progress": 0, "message": "准备处理……", "logs": [],
                "started": time.time(), "finished": None, "tiles_done": 0,
            }
            for pid in ids:
                p = self.photos[pid]
                p.update(status="queued", error="", result=None, result_size=None, usage=None)
                p["revision"] = p.get("revision", 0) + 1
            self.worker = threading.Thread(
                target=self.run_job, args=(ids, args, key), daemon=True, name="restore-job"
            )
            self.worker.start()
            return {"job_id": self.counter}

    def run_job(self, ids: list[str], args: argparse.Namespace, key: str) -> None:
        editor = None
        job = self.job
        assert job is not None
        try:
            if self.dry_run:
                self.logger.warning("离线测试模式：不会调用 API，也不会生成新的修复细节。")
                editor = engine.dry_run_editor
            else:
                editor = engine.GeminiEditor(key, args.model, retries=args.retries)
            if args.size != "1K" and args.model == "gemini-2.5-flash-image":
                self.logger.warning("此模型仅原生生成约 1K 图片，较大的输出尺寸将通过本地缩放得到。")

            stop_remaining = False
            for pid in ids:
                with self.lock:
                    p = self.photos[pid]
                    if stop_remaining:
                        p.update(status="error", error="前一张图片遇到 API 错误，已停止处理。")
                        job["failed"] += 1
                        job["completed"] += 1
                        continue
                    p["status"] = "processing"
                    job["tiles_done"] = 0
                engine.reset_usage(editor)
                try:
                    self.logger.info("开始处理：%s", p["name"])
                    original = engine.load_image(p["path"])
                    result = engine.restore_image(original, args, editor)
                    output, _ = engine.reserve_names(p["path"], self.output, args, set())
                    engine.save_image(result, output, args.format)

                    result_size = result.size
                    preview = result.copy()
                    preview.thumbnail((1800, 1800), Image.Resampling.LANCZOS)
                    preview.save(p["folder"] / "after.jpg", quality=92,
                                 icc_profile=engine.SRGB_BYTES)
                    del result, preview
                    before = engine.resize_image(original, result_size)
                    before.save(p["folder"] / "before_full.png", icc_profile=engine.SRGB_BYTES,
                                compress_level=2)
                    with self.lock:
                        p.update(status="done", result=output,
                                 result_size=list(result_size), error="")
                        job["success"] += 1
                    self.logger.info("已保存：%s", output)
                    del original, before
                except Exception as exc:
                    if isinstance(exc, MemoryError):
                        message = "内存不足，请降低分辨率后重试。"
                    else:
                        message = self.redact(str(exc)) or type(exc).__name__
                    self.logger.error("处理失败 %s：%s", p["name"], message)
                    with self.lock:
                        p.update(status="error", error=message)
                        job["failed"] += 1
                    if isinstance(exc, engine.FatalAPIError):
                        stop_remaining = True
                finally:
                    tracker = getattr(editor, "cost_tracker", None)
                    usage = tracker.log_summary() if isinstance(tracker, engine.CostTracker) else None
                    if usage is None and self.dry_run:
                        usage = engine.CostTracker().summary()
                    with self.lock:
                        p["usage"] = usage
                        total_cost = sum(
                            (self.photos[i].get("usage") or {}).get("cost_usd", 0.0)
                            for i in ids if i in self.photos
                        )
                        job["total_cost_usd"] = round(total_cost, 8)
                        job["completed"] += 1
                        job["progress"] = round(100 * job["completed"] / job["total"])
        except Exception as exc:
            message = self.redact(str(exc)) or type(exc).__name__
            self.logger.error("无法开始处理：%s", message)
            with self.lock:
                for pid in ids:
                    p = self.photos[pid]
                    if p["status"] in ("queued", "processing"):
                        p.update(status="error", error=message)
                        job["failed"] += 1
                        job["completed"] += 1
        finally:
            if isinstance(editor, engine.GeminiEditor):
                try:
                    editor.close()
                except Exception:
                    pass
            with self.lock:
                job["status"] = (
                    "done" if job["failed"] == 0 else
                    "partial" if job["success"] else "error"
                )
                job["progress"] = 100
                job["finished"] = time.time()
                job["message"] = f"处理结束：成功 {job['success']} 张，失败 {job['failed']} 张。"

    def image_path(self, pid: str, kind: str) -> tuple[Path, str]:
        with self.lock:
            p = self.photo(pid)
            if kind == "before":
                path = p["folder"] / "before.jpg"
            elif kind == "thumb":
                path = p["folder"] / "thumb.jpg"
            elif kind in ("after", "before_full", "full"):
                if p["status"] != "done" or not p["result"]:
                    raise AppError("成品尚未生成。", 404)
                if kind == "after":
                    path = p["folder"] / "after.jpg"
                elif kind == "before_full":
                    path = p["folder"] / "before_full.png"
                else:
                    path = p["result"]
            else:
                raise AppError("未知的图片类型。", 404)
            if not path.is_file():
                raise AppError("文件不存在，可能已被移动或删除。", 404)
            mime = "image/png" if path.suffix.lower() == ".png" else "image/jpeg"
            return path, mime

    def open_output(self, pid: str | None = None) -> None:
        self.output.mkdir(parents=True, exist_ok=True)
        selected = None
        if pid:
            p = self.photo(pid)
            if p["result"] and p["result"].exists():
                selected = p["result"]
        if os.name == "nt":
            if selected:
                subprocess.Popen(["explorer.exe", "/select,", str(selected)])
            else:
                os.startfile(str(self.output))  # type: ignore[attr-defined]
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(self.output)])
        else:
            subprocess.Popen(["xdg-open", str(self.output)])

    def close(self) -> None:
        try:
            self.logger.removeHandler(self.handler)
        except Exception:
            pass
        worker = self.worker
        if worker is not None and worker.is_alive() and worker is not threading.current_thread():
            worker.join()
        with self.lock:
            self.photos.clear()
            self.job = None
        gc.collect()
        work = self.work
        try:
            self.temp.cleanup()
        except Exception:
            pass
        if work.exists():
            for _ in range(5):
                shutil_rmtree(work)
                if not work.exists():
                    break
                time.sleep(0.2)


def shutil_rmtree(path: Path) -> None:
    import shutil
    shutil.rmtree(path, ignore_errors=True)


class Server(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = False

    def __init__(self, address: tuple[str, int], state: State):
        self.state = state
        super().__init__(address, Handler)


class Handler(BaseHTTPRequestHandler):
    server: Server
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args) -> None:
        # 不记录请求内容，避免密钥等敏感信息进入日志。
        pass

    def send_bytes(self, data: bytes, mime: str, status: int = 200,
                   extra: dict | None = None) -> None:
        self.send_response(status)
        self.send_header("Content-Type", mime)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header(
            "Content-Security-Policy",
            "default-src 'self'; img-src 'self' blob: data:; "
            "style-src 'self' 'unsafe-inline'; script-src 'self' 'unsafe-inline'; "
            "connect-src 'self'; frame-ancestors 'none'; base-uri 'none'"
        )
        for key, value in (extra or {}).items():
            self.send_header(key, value)
        self.end_headers()
        try:
            self.wfile.write(data)
        except (BrokenPipeError, ConnectionResetError, ConnectionAbortedError):
            pass

    def json_response(self, data: dict, status: int = 200) -> None:
        self.send_bytes(
            json.dumps(data, ensure_ascii=False).encode("utf-8"),
            "application/json; charset=utf-8", status,
        )

    def check_access(self, require_token: bool = False) -> None:
        port = self.server.server_address[1]
        hosts = {f"127.0.0.1:{port}", f"localhost:{port}"}
        host = self.headers.get("Host", "")
        if host not in hosts:
            raise AppError("拒绝访问：无效的本地地址。", 403)
        origin = self.headers.get("Origin")
        if origin and origin not in {f"http://{h}" for h in hosts}:
            raise AppError("拒绝来自其他网页的请求。", 403)
        if require_token:
            query = parse_qs(urlsplit(self.path).query)
            token = self.headers.get("X-App-Token") or query.get("token", [""])[0]
            if not secrets.compare_digest(token, self.server.state.token):
                raise AppError("会话已失效，请重新打开程序窗口。", 403)

    def body_length(self, limit: int) -> int:
        if self.headers.get("Transfer-Encoding"):
            raise AppError("不支持此传输方式。", 400)
        try:
            length = int(self.headers.get("Content-Length", "0"))
        except ValueError as exc:
            raise AppError("请求长度无效。") from exc
        if length < 0 or length > limit:
            raise AppError("文件或请求过大。单张图片不能超过 100 MB。", 413)
        return length

    def do_GET(self) -> None:
        state = self.server.state
        try:
            self.check_access()
            url = urlsplit(self.path)
            path = url.path
            query = parse_qs(url.query)
            if path == "/":
                ui = state.root / "ui.html"
                if not ui.is_file():
                    ui = APP_DIR / "ui.html"
                if not ui.is_file():
                    bundled = Path(getattr(sys, "_MEIPASS", APP_DIR)) / "ui.html"
                    ui = bundled
                html = ui.read_text(encoding="utf-8").replace("__APP_TOKEN__", state.token)
                with state.lock:
                    state.last_seen = time.monotonic()
                    state.connected = True
                    state.closing_at = None
                self.send_bytes(html.encode("utf-8"), "text/html; charset=utf-8")
            elif path == "/api/config":
                self.json_response(state.config())
            elif path in ("/api/status", "/api/state"):
                self.check_access(True)
                with state.lock:
                    # 关闭窗口后迟到的轮询结果不应推迟退出。
                    if state.closing_at is None:
                        state.last_seen = time.monotonic()
                try:
                    since = max(0, int(query.get("since", ["0"])[0]))
                except ValueError:
                    since = 0
                data = state.snapshot(since)
                # 新任务的日志从零开始；客户端切换任务时应重新请求。
                self.json_response(data)
            elif path.startswith("/api/image/"):
                self.check_access(True)
                parts = path.split("/")
                if len(parts) != 5:
                    raise AppError("找不到图片。", 404)
                file, mime = state.image_path(parts[3], parts[4])
                extra = {}
                if query.get("download") == ["1"]:
                    extra["Content-Disposition"] = (
                        "attachment; filename*=UTF-8''" + quote(file.name)
                    )
                self.send_bytes(file.read_bytes(), mime, extra=extra)
            elif path in ("/favicon.ico", "/favicon.png"):
                name, mime = (
                    ("app_icon.ico", "image/x-icon") if path == "/favicon.ico"
                    else ("app_icon.png", "image/png")
                )
                for folder in (state.root, APP_DIR, Path(getattr(sys, "_MEIPASS", APP_DIR))):
                    icon = folder / name
                    if icon.is_file():
                        self.send_bytes(icon.read_bytes(), mime)
                        break
                else:
                    raise AppError("找不到应用图标。", 404)
            else:
                raise AppError("找不到页面。", 404)
        except AppError as exc:
            self.json_response({"error": state.redact(str(exc))}, exc.status)
        except Exception as exc:
            self.json_response({"error": state.redact(str(exc))}, 500)

    def do_POST(self) -> None:
        state = self.server.state
        try:
            self.check_access(True)
            path = urlsplit(self.path).path
            if path == "/api/upload":
                length = self.body_length(MAX_UPLOAD)
                data = self.rfile.read(length)
                name = unquote(self.headers.get("X-Filename", "photo.png"))
                self.json_response({"photo": state.add_photo(name, data)}, 201)
                return

            length = self.body_length(128 * 1024)
            try:
                data = json.loads(self.rfile.read(length) or b"{}")
            except (ValueError, UnicodeError) as exc:
                raise AppError("请求内容无效。") from exc
            if not isinstance(data, dict):
                raise AppError("请求内容无效。")

            if path == "/api/config":
                self.json_response(state.save_config(data))
            elif path == "/api/jobs":
                self.json_response(state.start_job(data), 202)
            elif path == "/api/remove":
                state.remove_photo(str(data.get("id", "")))
                self.json_response({"ok": True})
            elif path == "/api/open-output":
                state.open_output(data.get("id"))
                self.json_response({"ok": True})
            elif path in ("/api/heartbeat", "/api/ping"):
                with state.lock:
                    state.last_seen = time.monotonic()
                    state.connected = True
                    state.closing_at = None
                self.json_response({"ok": True})
            elif path == "/api/window-closed":
                with state.lock:
                    if state.connected:
                        state.closing_at = time.monotonic()
                self.json_response({"ok": True})
            elif path == "/api/shutdown":
                # 给刷新页面的重连留出短暂时间；正在运行的任务会先完成。
                with state.lock:
                    state.connected = True
                    state.closing_at = time.monotonic()
                self.json_response({"ok": True})
        except AppError as exc:
            # 未读取的请求体不能留在持久连接中。
            self.close_connection = True
            self.send_bytes(
                json.dumps({"error": state.redact(str(exc))}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8", exc.status, {"Connection": "close"},
            )
        except Exception as exc:
            self.close_connection = True
            self.send_bytes(
                json.dumps({"error": state.redact(str(exc))}, ensure_ascii=False).encode(),
                "application/json; charset=utf-8", 500, {"Connection": "close"},
            )


def browser_candidates() -> list[Path]:
    import shutil
    candidates: list[Path] = []
    if os.name == "nt":
        bases = [
            os.environ.get("PROGRAMFILES", r"C:\Program Files"),
            os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
            os.environ.get("LOCALAPPDATA", ""),
        ]
        for relative in (
            Path("Microsoft/Edge/Application/msedge.exe"),
            Path("Google/Chrome/Application/chrome.exe"),
        ):
            for base in bases:
                if base:
                    candidates.append(Path(base) / relative)
            located = shutil.which(relative.name)
            if located:
                candidates.append(Path(located))
    else:
        for name in ("microsoft-edge", "google-chrome", "chromium", "chromium-browser"):
            located = shutil.which(name)
            if located:
                candidates.append(Path(located))
    return candidates



def apply_windows_taskbar_icon(title_keyword: str = "Photo Restore") -> None:
    """用 Win32 WM_SETICON 把高清 256x256 app_icon.ico 直接设到独立窗口任务栏，避免 Edge --app 缩放模糊。"""
    if os.name != "nt":
        return
    ico_path = None
    for folder in (APP_DIR, Path(getattr(sys, "_MEIPASS", APP_DIR))):
        cand = folder / "app_icon.ico"
        if cand.is_file():
            ico_path = str(cand)
            break
    if not ico_path:
        return

    def _worker() -> None:
        try:
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.windll.user32
            IMAGE_ICON = 1
            LR_LOADFROMFILE = 0x00000010
            WM_SETICON = 0x0080
            ICON_SMALL = 0
            ICON_BIG = 1

            hicon_big = user32.LoadImageW(None, ico_path, IMAGE_ICON, 256, 256, LR_LOADFROMFILE)
            hicon_small = user32.LoadImageW(None, ico_path, IMAGE_ICON, 32, 32, LR_LOADFROMFILE)
            if not hicon_big and not hicon_small:
                return

            EnumWindowsProc = ctypes.WINFUNCTYPE(wintypes.BOOL, wintypes.HWND, wintypes.LPARAM)

            def find_hwnd() -> int:
                found = []
                def cb(hwnd, _):
                    if user32.IsWindowVisible(hwnd):
                        length = user32.GetWindowTextLengthW(hwnd)
                        if length > 0:
                            buf = ctypes.create_unicode_buffer(length + 1)
                            user32.GetWindowTextW(hwnd, buf, length + 1)
                            if title_keyword in buf.value:
                                found.append(hwnd)
                                return False
                    return True
                user32.EnumWindows(EnumWindowsProc(cb), 0)
                return found[0] if found else 0

            # Edge --app 打开后会在加载完页面时用 favicon 覆盖一次图标，所以前几秒多刷几次确保高清图标生效。
            applied = 0
            for _ in range(30):
                hwnd = find_hwnd()
                if hwnd:
                    if hicon_big:
                        user32.SendMessageW(hwnd, WM_SETICON, ICON_BIG, hicon_big)
                    if hicon_small:
                        user32.SendMessageW(hwnd, WM_SETICON, ICON_SMALL, hicon_small)
                    applied += 1
                    if applied >= 6:
                        break
                time.sleep(0.4)
        except Exception:
            pass

    threading.Thread(target=_worker, name="win-icon", daemon=True).start()


def stop_spawned_browser(proc: subprocess.Popen | None, timeout: float = 4.0) -> None:
    """Wait for the app browser to exit, then tear down leftover Chromium children."""
    if proc is None:
        return
    deadline = time.monotonic() + timeout
    while proc.poll() is None and time.monotonic() < deadline:
        time.sleep(0.1)
    if proc.poll() is not None:
        return
    try:
        if os.name == "nt":
            subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                check=False,
            )
        else:
            proc.terminate()
    except OSError:
        pass
    try:
        proc.wait(timeout=3)
        return
    except Exception:
        pass
    try:
        proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=2)
    except Exception:
        pass


def open_window(url: str) -> subprocess.Popen | None:
    profile = APP_DIR / ".cache" / "browser"
    for browser in browser_candidates():
        if browser.is_file():
            try:
                profile.mkdir(parents=True, exist_ok=True)
                proc = subprocess.Popen([
                    str(browser), f"--app={url}", f"--user-data-dir={profile}",
                    "--no-first-run", "--no-default-browser-check",
                    "--disable-background-mode",
                    "--disable-background-timer-throttling",
                    "--disable-renderer-backgrounding",
                    "--disable-backgrounding-occluded-windows", "--window-size=1280,860",
                    f"--disk-cache-dir={profile / 'cache'}",
                ])
                apply_windows_taskbar_icon("Photo Restore")
                return proc
            except OSError:
                continue
    try:
        webbrowser.open(url)
    except Exception:
        pass
    return None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="便携式照片修复桌面应用")
    parser.add_argument("--port", type=int, default=0, help=argparse.SUPPRESS)
    parser.add_argument("--no-browser", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--dry-run-local", action="store_true", help=argparse.SUPPRESS)
    parser.add_argument("--output", type=Path, default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    state = State(APP_DIR, output=args.output, dry_run=args.dry_run_local)
    server = Server(("127.0.0.1", args.port), state)
    url = f"http://127.0.0.1:{server.server_address[1]}/"
    stopped = threading.Event()
    browser_proc: subprocess.Popen | None = None

    def monitor() -> None:
        while not stopped.wait(0.5):
            with state.lock:
                now = time.monotonic()
                closed = state.closing_at is not None and now - state.closing_at >= 2
                expired = state.connected and now - state.last_seen > 6
                should_stop = (closed or expired) and not state.busy()
            if should_stop:
                server.shutdown()
                return

    try:
        if sys.stdout:
            print(f"照片修复已启动：{url}", flush=True)
        if not args.no_browser:
            browser_proc = open_window(url)
            threading.Thread(target=monitor, daemon=True).start()
        server.serve_forever(poll_interval=0.3)
    except KeyboardInterrupt:
        pass
    finally:
        stopped.set()
        server.server_close()
        if state.worker and state.worker.is_alive():
            state.worker.join()
        stop_spawned_browser(browser_proc)
        state.close()
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except SystemExit:
        raise
    except Exception as error:
        detail = f"{type(error).__name__}: {error}"
        if os.name == "nt":
            import ctypes
            ctypes.windll.user32.MessageBoxW(None, detail, "照片修复启动失败", 0x10)
        else:
            traceback = __import__("traceback")
            traceback.print_exc()
        sys.exit(1)
