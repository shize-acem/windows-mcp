"""Link to the Workflow Recorder (recorder/workflow_recorder.py), so agents can record training videos.

The recorder is a separate program with a window the person sees. While it runs it listens on 127.0.0.1 (random
port) and writes the port and a token to %LOCALAPPDATA%\\WorkflowRecorder\\control.json, readable only by this Windows
user. This module reads that file, sends commands, and starts the recorder when asked. It never writes there and
never touches the server's own data folder.
"""
from __future__ import annotations

import io
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SCRIPT = REPO / "recorder" / "workflow_recorder.py"


def control_file() -> Path:
    return Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "WorkflowRecorder" / "control.json"


class NotRunning(RuntimeError):
    pass


def _conn() -> dict:
    try:
        return json.loads(control_file().read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        raise NotRunning("The Workflow Recorder is not running; call recorder_open first.") from None


def call(cmd: str, timeout: float = 30, **args):
    """One command. Returns the JSON reply (dict) or, for 'frame', PPM bytes. Errors become RuntimeError."""
    c = _conn()
    req = urllib.request.Request(f"http://127.0.0.1:{c['port']}/cmd",
                                 data=json.dumps({"cmd": cmd, **args}).encode(),
                                 headers={"X-Recorder-Token": c["token"], "Content-Type": "application/json"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            body = r.read()
            if r.headers.get("Content-Type", "").startswith("image/"):
                return body
            return json.loads(body)
    except urllib.error.HTTPError as ex:
        try:
            msg = json.loads(ex.read()).get("error", str(ex))
        except Exception:  # noqa: BLE001
            msg = str(ex)
        raise RuntimeError(f"recorder: {msg}") from None
    except (urllib.error.URLError, ConnectionError, TimeoutError, OSError) as ex:
        raise NotRunning(f"The Workflow Recorder is not answering ({ex}); call recorder_open.") from None


def running() -> bool:
    try:
        call("status", timeout=3)
        return True
    except Exception:  # noqa: BLE001
        return False


def launch(wait_s: float = 15) -> None:
    """Start the recorder window (pythonw from this venv) and wait until it answers."""
    if sys.platform != "win32":
        raise RuntimeError("The Workflow Recorder is Windows-only.")
    exe = Path(sys.executable).with_name("pythonw.exe")
    if not exe.exists():
        exe = Path(sys.executable)
    subprocess.Popen([str(exe), str(SCRIPT)], cwd=str(REPO), stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, creationflags=0x00000008 | 0x00000200)  # DETACHED | NEW_GROUP
    t_end = time.time() + wait_s
    while time.time() < t_end:
        time.sleep(0.5)
        if running():
            return
    raise RuntimeError("The Workflow Recorder did not start within "
                       f"{wait_s:.0f} s (is ffmpeg installed and the venv complete?).")


def ppm_to_jpeg(ppm: bytes, max_width: int = 1400) -> tuple[bytes, int, int]:
    from PIL import Image as PILImage
    img = PILImage.open(io.BytesIO(ppm))
    if img.width > max_width:
        img = img.resize((max_width, round(img.height * max_width / img.width)), PILImage.LANCZOS)
    buf = io.BytesIO()
    img.convert("RGB").save(buf, format="JPEG", quality=82)
    return buf.getvalue(), img.width, img.height


def contact_sheet(frames: list[tuple[float, bytes]], cols: int = 3, cell_w: int = 420) -> bytes:
    """Several frames in one picture, each labelled with its time (mm:ss)."""
    from PIL import Image as PILImage, ImageDraw
    imgs = []
    for t, ppm in frames:
        im = PILImage.open(io.BytesIO(ppm)).convert("RGB")
        im = im.resize((cell_w, max(1, round(im.height * cell_w / im.width))), PILImage.LANCZOS)
        d = ImageDraw.Draw(im)
        label = f"{int(t) // 60:02d}:{int(t) % 60:02d}"
        d.rectangle([0, 0, 58, 20], fill=(0, 0, 0))
        d.text((6, 4), label, fill=(255, 255, 255))
        imgs.append(im)
    if not imgs:
        raise RuntimeError("no frames")
    cols = max(1, min(cols, len(imgs)))
    rows = (len(imgs) + cols - 1) // cols
    ch = max(im.height for im in imgs)
    sheet = PILImage.new("RGB", (cols * cell_w + (cols - 1) * 4, rows * ch + (rows - 1) * 4), (40, 40, 40))
    for i, im in enumerate(imgs):
        sheet.paste(im, ((i % cols) * (cell_w + 4), (i // cols) * (ch + 4)))
    buf = io.BytesIO()
    sheet.save(buf, format="JPEG", quality=80)
    return buf.getvalue()
