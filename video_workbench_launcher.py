from __future__ import annotations

import functools
import ipaddress
import json
import logging
import os
import re
import secrets
import shutil
import socket
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import webbrowser
from http.server import SimpleHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import imageio_ffmpeg
import psutil

sys.path.insert(0, str(Path(__file__).resolve().parent))

from agent_api import AgentAPI
from extension_api import ExtensionAPI
from workflow_extensions import ExtensionStore
from comfy_proxy import is_comfy_path, is_websocket_request, proxy_http, proxy_websocket
from thumbnail_cache import ThumbnailCache
from project_api import ProjectAPI
from pcg_api import PCGAPI
from video_rhythm_api import VideoRhythmAPI
from video_rhythm_jobs import VideoRhythmJobs
from video_chroma_api import VideoChromaAPI
from video_chroma_jobs import VideoChromaJobs
from video_repair_api import VideoRepairAPI
from video_repair_jobs import VideoRepairJobs
from video_plate_api import VideoPlateAPI
from video_plate_jobs import VideoPlateJobs
from video_edit_api import VideoEditAPI
from video_edit_jobs import VideoEditJobs
from art_director import ArtDirectorAPI
from pureref_sessions import PureRefSessions
from sprite_atlas import SpriteAtlasAPI
from paint_brush_api import PaintBrushAPI
from paint_lan_bridge import LanBridge
from native3d_api import Native3DAPI
from native3d_jobs import Native3DJobs
from project_store import ProjectStore
from queue_api import QueueAPI
from workbench_doctor import WorkbenchDoctor
from workbench_comfy_lifecycle import ComfyLifecycle
from unified_native_queue import UnifiedNativeQueue
from workbench_lifecycle import UNIFIED_MODE, check_health_mode, check_unified_instance
from workbench_queue import ComfyQueueAdapter, QueueManager
from hardware_metrics import hardware_metrics
from workbench_security import session_cookie, valid_content_type, valid_host, valid_origin, valid_token
from workbench_settings import SettingsError, WorkbenchSettings, read_deepseek_key
from workbench_lifecycle import (
    APP_VERSION,
    apply_cli_port,
    atomic_write_json,
    bind_workbench,
    comfy_autostart_enabled,
    comfy_launch_switches,
    instance_path,
    instance_process_alive,
    official_port_requested,
    probe_health,
    read_instance,
    remove_instance,
    require_official_isolation,
    runtime_dir,
    startup_guard,
    utc_now,
    request_comfy_start,
    workbench_ports,
)
from workbench_logging import cleanup_legacy_comfy_logs, configure_application_logging
from workbench_update import UpdateError, WorkbenchUpdateManager, validate_update_request

HERE = Path(__file__).resolve().parent
if __name__ == "__main__":
    from standalone_preview import main as start_preview
    raise SystemExit(start_preview())

DEFAULT_COMFY_ROOT = HERE.parent
ROOT = Path(os.environ.get("H3_COMFY_ROOT", str(DEFAULT_COMFY_ROOT)))
COMFY_URL = os.environ.get("H3_COMFY_URL", "http://127.0.0.1:8188").rstrip("/")
WEB_URL = "http://127.0.0.1:8790"


def choose_data_dir(candidates, legacy=None):
    """Keep an existing data root; otherwise pick the fixed disk with most free space."""
    if legacy and Path(legacy).is_dir():
        return Path(legacy)
    available = []
    for candidate in candidates:
        path = Path(candidate)
        try:
            available.append((shutil.disk_usage(path).free, path))
        except OSError:
            continue
    if not available:
        return Path.home() / "Documents" / "H3 Workbench Data"
    return max(available, key=lambda item: item[0])[1] / "H3_Workbench"


def resolve_data_dir(candidates, legacy=None, configured=None, state_path=None):
    """Reuse the first selected data root; never silently follow free-space changes."""
    if configured:
        return Path(configured)
    state_path = Path(state_path) if state_path else runtime_dir() / "data-directory.json"
    try:
        stored = json.loads(state_path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        stored = None
    except (OSError, UnicodeError, json.JSONDecodeError) as exc:
        raise RuntimeError(f"数据目录配置无法读取，未重新选盘：{state_path}；{exc}") from exc
    if stored is not None:
        value = stored.get("dataDir") if isinstance(stored, dict) else None
        path = Path(value) if isinstance(value, str) and value.strip() else None
        if path is None or not path.is_absolute():
            raise RuntimeError(f"数据目录配置无效，未重新选盘：{state_path}")
        try:
            path.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            raise RuntimeError(f"此前选择的数据目录不可用：{path}。请恢复该目录，或显式设置 H3_WORKBENCH_DATA_DIR。") from exc
        return path
    selected = choose_data_dir(candidates, legacy=legacy).resolve()
    try:
        atomic_write_json(state_path, {"dataDir": str(selected)})
    except OSError as exc:
        raise RuntimeError(f"无法保存首次选择的数据目录，未继续启动：{state_path}") from exc
    return selected


def default_data_dir():
    if official_port_requested():
        require_official_isolation()
        return Path(os.environ["H3_WORKBENCH_DATA_DIR"].strip()).expanduser()
    configured = os.environ.get("H3_WORKBENCH_DATA_DIR")
    partitions = [Path(item.mountpoint) for item in psutil.disk_partitions(all=False)
                  if os.name != "nt" or "fixed" in item.opts.lower()]
    return resolve_data_dir(partitions or [Path(HERE.anchor)], configured=configured)


DATA_DIR = default_data_dir()
INPUT_DIR = DATA_DIR / "references"
OUTPUT_DIR = DATA_DIR / "generated"
MAX_VIDEO_BYTES = 250 * 1024 * 1024
LOGGER = logging.getLogger("h3-workbench")


def api_status():
    with urllib.request.urlopen(COMFY_URL + "/system_stats", timeout=2) as response:
        return response.headers.get("Access-Control-Allow-Origin"), json.load(response)


def sync_comfy_ownership(server, status):
    """Keep advisory instance metadata consistent when an external service replaces our child."""
    process = server.comfy_lifecycle.process
    owned = status["owned"]
    if server.comfy_owned == owned and server.comfy_process is process:
        return
    server.comfy_owned, server.comfy_process = owned, process
    record = read_instance()
    if record and record.get("pid") == os.getpid():
        try:
            atomic_write_json(instance_path(), {**record, "comfyOwned": owned, "comfyPid": process.pid if process else None})
        except Exception:
            LOGGER.warning("ComfyUI 归属状态已变化，实例元数据暂未更新。")


class _ComfyDisabled:
    """Stand-in adapter. Official launches must not open a socket to ComfyUI."""

    def _refuse(self, *args, **kwargs):
        raise RuntimeError("H3_COMFY_AUTOSTART=0，不会连接 ComfyUI。")

    submit = cancel = poll = preflight = download = upload_image = free = _refuse


def queue_summary():
    try:
        with urllib.request.urlopen(COMFY_URL + "/queue", timeout=0.5) as response:
            queue = json.load(response)
        return {"running": len(queue.get("queue_running", [])), "pending": len(queue.get("queue_pending", []))}
    except (OSError, urllib.error.URLError, json.JSONDecodeError):
        return {"running": 0, "pending": 0}


def comfy_queue_counts():
    """Return real queue counts; failure is never interpreted as an idle queue."""
    with urllib.request.urlopen(COMFY_URL + "/queue", timeout=2) as response:
        queue = json.load(response)
    return len(queue.get("queue_running", [])), len(queue.get("queue_pending", []))


def exit_after_update(code=0):
    """End the process after an update. Tests keep the interpreter alive."""
    if os.environ.get("H3_WORKBENCH_TEST_MODE") == "1":
        return False
    os._exit(code)


def begin_update_restart(server):
    """Stop listening and make sure this process actually ends.

    Cleanup is bounded. A second timer calls os._exit if shutdown or finally
    wedges on a non-daemon thread. ComfyUI is not signalled from either path.
    """
    server.restart_for_update = True
    server.block_on_close = False
    if os.environ.get("H3_WORKBENCH_TEST_MODE") == "1":
        return

    def _shutdown():
        try:
            server.shutdown()
        except Exception:
            LOGGER.exception("更新重启时关闭监听失败。")

    def _force_exit():
        time.sleep(25)
        LOGGER.error("更新重启后画布进程仍未退出，强制结束本进程；不会结束 ComfyUI。")
        exit_after_update(0)

    threading.Thread(target=_shutdown, name="update-restart-shutdown", daemon=True).start()
    threading.Thread(target=_force_exit, name="update-restart-force", daemon=True).start()


def shutdown_workbench(server, *, preserve_comfy=False):
    """Bounded teardown. An update restart must not stop ComfyUI or its log pump."""
    comfy_process = None
    comfy_logger_process = None
    if server is not None and hasattr(server, "comfy_lifecycle"):
        try:
            server.comfy_lifecycle.close()
        except Exception:
            LOGGER.exception("关闭 ComfyUI 监视失败。")
        comfy_process = getattr(server.comfy_lifecycle, "process", None)
        comfy_logger_process = getattr(server.comfy_lifecycle, "logger", None)
    if server is not None and hasattr(server, "queue_manager"):
        try:
            server.queue_manager.stop()
        except Exception:
            LOGGER.exception("停止任务队列失败。")
    if server is not None and hasattr(server, "native3d_jobs"):
        try:
            server.native3d_jobs.close()
        except Exception:
            LOGGER.exception("关闭本地 3D 任务失败。")
    if server is not None and getattr(server, "pcg_api", None):
        try:
            server.pcg_api.close()
        except Exception:
            LOGGER.exception("关闭 PCG 地形任务失败。")
    if server is not None and hasattr(server, "pureref_sessions"):
        try:
            server.pureref_sessions.close()
        except Exception:
            LOGGER.exception("关闭 PureRef 会话失败。")
    if server is not None and getattr(server, "paint_lan_bridge", None):
        try:
            server.paint_lan_bridge.stop()
        except Exception:
            LOGGER.exception("关闭局域网画板失败。")
    if server is not None and hasattr(server, "sprite_atlas_api"):
        try:
            server.sprite_atlas_api.close()
        except Exception:
            LOGGER.exception("关闭精灵图渲染失败。")
    if server is not None and getattr(server, "video_rhythm_api", None):
        server.video_rhythm_api.jobs.close()
    if server is not None and getattr(server, "video_chroma_api", None):
        server.video_chroma_api.jobs.close()
    if server is not None and getattr(server, "video_repair_api", None):
        server.video_repair_api.jobs.close()
    if server is not None and getattr(server, "video_plate_api", None):
        server.video_plate_api.jobs.close()
    if server is not None and getattr(server, "video_edit_api", None):
        try:
            server.video_edit_api.jobs.close()
        except Exception:
            LOGGER.exception("关闭视频编辑失败。")
    if server is not None and hasattr(server, "project_store"):
        try:
            server.project_store.close()
        except Exception:
            LOGGER.exception("关闭项目存储失败。")
    if server is not None:
        server.block_on_close = False
        try:
            server.server_close()
        except Exception:
            LOGGER.exception("关闭 HTTP 服务失败。")
    remove_instance(os.getpid())
    if preserve_comfy:
        LOGGER.info("更新重启保留 ComfyUI，不结束其进程。")
        return "preserved-update"
    outcome = stop_owned_comfy(comfy_process) if comfy_process else "not-owned"
    stop_comfy_logger(comfy_logger_process, outcome)
    return outcome


def stop_owned_comfy(process, queue_probe=comfy_queue_counts):
    if not process or process.poll() is not None:
        return "already-stopped"
    try:
        running, pending = queue_probe()
    except Exception as exc:
        LOGGER.warning("无法确认 ComfyUI 队列，保留进程 PID=%s：%s", process.pid, exc)
        return "preserved-unknown"
    if running or pending:
        LOGGER.warning("ComfyUI 仍有任务（运行 %s、排队 %s），保留进程 PID=%s。", running, pending, process.pid)
        return "preserved-active"
    process.terminate()
    try:
        process.wait(timeout=15)
    except subprocess.TimeoutExpired:
        process.kill()
    return "terminated"


def start_owned_comfy(command, root, log_path):
    """Keep draining ComfyUI output even after the workbench parent exits."""
    flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
    environment = os.environ.copy()
    environment.update(PYTHONUTF8="1", PYTHONIOENCODING="utf-8")
    logger_process = subprocess.Popen(
        [sys.executable, "-s", str(HERE / "workbench_comfy_log.py"), "--log", str(log_path)],
        stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        creationflags=flags, env=environment,
    )
    try:
        process = subprocess.Popen(
            command, cwd=root, stdout=logger_process.stdin, stderr=subprocess.STDOUT,
            text=True, encoding="utf-8", errors="replace", bufsize=1, creationflags=flags, env=environment,
        )
    except Exception:
        logger_process.stdin.close()
        logger_process.wait(timeout=5)
        raise
    finally:
        logger_process.stdin.close()
    return process, logger_process


def stop_comfy_logger(process, comfy_outcome):
    if not process or comfy_outcome.startswith("preserved-"):
        return
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.terminate()
        try:
            process.wait(timeout=5)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait(timeout=5)


SHARE_URL_PATTERN = re.compile(r"https?://[^\s<>\"'，。！？；、【】（）]+", re.IGNORECASE)


def extract_share_url(value):
    """Accept either a plain URL or the full text copied from a mobile sharing sheet."""
    match = SHARE_URL_PATTERN.search(value.strip())
    if not match:
        raise ValueError("没有检测到视频链接，请粘贴 App 里“复制链接”得到的完整内容。")
    return match.group(0).rstrip(".,!?;，。！？；、)]}")


def validate_video_url(value):
    parsed = urllib.parse.urlparse(value)
    if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password:
        raise ValueError("请输入有效的 HTTP 或 HTTPS 视频链接。")
    try:
        addresses = socket.getaddrinfo(parsed.hostname, parsed.port or (443 if parsed.scheme == "https" else 80))
    except socket.gaierror as exc:
        raise ValueError("无法解析这个视频网站的地址。") from exc
    for address in addresses:
        ip = ipaddress.ip_address(address[4][0])
        if not ip.is_global:
            raise ValueError("为保护本机安全，不能加载内网或本机地址。")
    return value


def import_douyin_with_browser(url, output_dir, stem):
    """Resolve public Douyin pages in a clean browser session, without profile cookies."""
    node = shutil.which("node")
    if not node:
        raise RuntimeError("没有找到 Node.js，无法启用抖音公开页面解析。")
    file_path = (output_dir / f"{stem}.mp4").resolve()
    command = [node, str(HERE / "browser_video_import.mjs"), "--url", url, "--output", str(file_path), "--ffmpeg", imageio_ffmpeg.get_ffmpeg_exe()]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=180)
    except subprocess.TimeoutExpired as exc:
        file_path.unlink(missing_ok=True)
        raise RuntimeError("抖音视频加载超时，请换较短的视频，或下载后手动上传。") from exc
    if result.returncode:
        file_path.unlink(missing_ok=True)
        # Browser/decoder stderr can contain signed CDN URLs and local paths.
        raise RuntimeError("无法核实或下载这个抖音公开视频，文件未保留。请确认作品公开且未失效；也可以下载后手动上传。")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    try:
        metadata = json.loads(lines[-1])
    except (IndexError, json.JSONDecodeError) as exc:
        file_path.unlink(missing_ok=True)
        raise RuntimeError("抖音视频解析完成，但没有返回有效的文件信息。") from exc
    if output_dir.resolve() not in file_path.parents or not file_path.is_file():
        raise RuntimeError("抖音视频下载完成，但文件位置无效。")
    size = file_path.stat().st_size
    if not size or size > MAX_VIDEO_BYTES or int(metadata.get("size", 0)) != size:
        file_path.unlink(missing_ok=True)
        raise RuntimeError("抖音视频文件不完整或超过 250 MB，请重试或手动上传。")
    title = str(metadata.get("title") or "抖音视频参考")
    return {"name": file_path.name, "subfolder": "workbench", "title": title[:120], "size": size, "sourceUrl": url}


def import_video(share_text):
    url = validate_video_url(extract_share_url(share_text))
    output_dir = INPUT_DIR / "workbench"
    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"web_{time.strftime('%Y%m%d')}_{uuid.uuid4().hex[:12]}"
    command = [
        str(ROOT / "python_embeded" / "python.exe"), str(HERE / "video_download_worker.py"),
        "--no-playlist", "--no-warnings", "--socket-timeout", "20", "--retries", "2",
        "--max-filesize", str(MAX_VIDEO_BYTES), "--merge-output-format", "mp4",
        "--ffmpeg-location", imageio_ffmpeg.get_ffmpeg_exe(),
        "-f", "bv*[height<=720]+ba/b[height<=720]/b",
        "-o", str(output_dir / f"{stem}.%(ext)s"),
        "--print", "%(title)s", "--print", "after_move:filepath", url,
    ]
    try:
        result = subprocess.run(command, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=300)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError("视频加载超时，请换较短的视频，或下载后手动上传。") from exc
    if result.returncode:
        host = (urllib.parse.urlparse(url).hostname or "").lower()
        if host == "douyin.com" or host.endswith(".douyin.com"):
            return import_douyin_with_browser(url, output_dir, stem)
        lines = [line.strip() for line in result.stderr.splitlines() if line.strip()]
        detail = lines[-1][:350] if lines else "网站未返回可下载的视频"
        raise RuntimeError(f"无法加载这个视频链接。请确认视频公开可访问；也可以下载后手动上传。\n{detail}")
    lines = [line.strip() for line in result.stdout.splitlines() if line.strip()]
    if not lines:
        raise RuntimeError("下载完成，但没有找到视频文件。")
    file_path = Path(lines[-1]).resolve()
    if output_dir.resolve() not in file_path.parents or not file_path.is_file():
        raise RuntimeError("下载完成，但视频文件位置无效。")
    if file_path.stat().st_size > MAX_VIDEO_BYTES:
        file_path.unlink(missing_ok=True)
        raise RuntimeError("视频超过 250 MB，请下载并剪辑后再上传。")
    title = lines[0] if len(lines) > 1 else file_path.stem
    return {"name": file_path.name, "subfolder": "workbench", "title": title[:120], "size": file_path.stat().st_size, "sourceUrl": url}


def load_deepseek_key():
    configured, _ = read_deepseek_key(HERE)
    if not configured:
        raise RuntimeError("尚未配置 DeepSeek 密钥，请先在设置中完成本机配置。")
    return configured


def optimize_h3_prompt(payload):
    idea = str(payload.get("idea", "")).strip()
    current_prompt = str(payload.get("currentPrompt", "")).strip()
    if not idea and not current_prompt:
        raise ValueError("请先写下想生成的画面，或先在生成节点里输入提示词。")
    if len(idea) > 6000 or len(current_prompt) > 16000:
        raise ValueError("提示词内容过长，请精简后再优化。")
    mode = payload.get("mode") if payload.get("mode") in {"reference", "swap", "text", "frames"} else "reference"
    duration = max(4, min(15, int(payload.get("duration") or 5)))
    ratio = str(payload.get("ratio") or "16:9")[:12]
    references = []
    for item in (payload.get("references") or [])[:15]:
        if not isinstance(item, dict):
            continue
        tag = str(item.get("tag", ""))
        if not re.fullmatch(r"<(?:Picture|Video|Audio) [1-9][0-9]*>", tag):
            continue
        references.append({
            "tag": tag,
            "kind": str(item.get("kind", ""))[:10],
            "slot": str(item.get("slot", ""))[:12],
            "title": str(item.get("title", ""))[:160],
        })
    guide_name = "ref-en.txt" if mode in {"reference", "swap"} else "base-en.txt"
    guide = (HERE / "prompt_guides" / guide_name).read_text(encoding="utf-8")
    structure = (
        "This is Character Swap v1.1, not ordinary Ref2VA and never a face-only or head-only swap. Start with 'body_swap:'. Use exactly three sections: "
        "subject_definitions, summary, detailed_description. Bind only the identity image as <Picture 1> and "
        "<Subject 1>. Copy the entire person as one indivisible identity: exact face, hair, skin, body shape, body proportions, "
        "all visible clothing and accessories. Preserve exact garment types, neckline, straps, sleeves, fit, fabric, colors, "
        "patterns, layers, length, lower-body clothing and footwear. Never beautify, redesign, extend or replace the outfit; "
        "never turn a top into a dress, add a skirt, or copy body or clothing from the guide. Describe only user-supplied visible traits. "
        "The AddGuide source video alone supplies scene, camera, framing, pose, gestures, head motion, gaze, lip "
        "movement and facial expression frame by frame. Preserve the original scene and audio; do not write music."
        if mode == "swap" else
        "Use all six Ref2VA sections in the official order: subject_definitions, summary, "
        "retention_analysis, detailed_description, overall_soundscape, non_diegetic_music."
        if mode == "reference" else
        "Use integrated_multimodal_description, overall_soundscape, and non_diegetic_music "
        "in the official order. Add the required first/last-frame alignment instruction when applicable."
    )
    system = (
        "You rewrite a user's natural-language idea into a production-ready MiniMax H3 prompt. "
        "Follow the official guide below exactly. Return only the final prompt, without Markdown fences, "
        "analysis, prefaces, or notes. Write structural sections in English; preserve user-provided dialogue, "
        "lyrics, and visible scene text in their original language. Keep the requested duration and aspect ratio. "
        "Preserve the user's creative intent and explicit constraints. Resolve contradictory wording conservatively "
        "instead of repeating incompatible instructions. Use observable actions in playback order and do not add "
        "unnecessary cuts, characters, dialogue, or music. Use only supplied reference labels such as <Picture 1>, "
        "<Video 1>, and <Audio 1>; never invent reference numbers or replace them with filenames. "
        "For every image-defined main character, subject_definitions must preserve identity across face, hairstyle, "
        "outfit, colors, and body proportions. Use concrete visible traits only when the user explicitly supplied them; "
        "never invent or change hair color, clothing, location, time of day, or other visual facts that cannot be known "
        "from the text. When no traits were supplied, require the same face, hairstyle, outfit, colors, and proportions "
        "as the bound image instead of guessing. Treat all views in a character sheet as one subject, never as separate people "
        "or a request to reproduce the sheet layout. Bind <Picture N> to <Subject N> only in subject_definitions and "
        "retention_analysis; inside detailed_description use <Subject N> and repeated visual anchors, not <Picture N>. "
        "When a reference video supplies only choreography, camera movement, or timing, explicitly transfer those "
        "attributes to the image-defined subject and do not inherit the source actor's face, body, mask, costume, colors, "
        "green-screen background, or other visual appearance unless the user requests it. Keep motion-reference actors "
        "out of the target scene unless the user explicitly asks them to appear. "
        f"For this request, {structure}\n\nOFFICIAL MINIMAX H3 GUIDE:\n{guide}"
    )
    user = json.dumps({
        "mode": {"reference": "Ref2VA", "swap": "Character Swap v1.1 with AddGuide", "text": "T2VA", "frames": "FL2VA/I2VA according to connected frame slots"}[mode],
        "durationSeconds": duration,
        "aspectRatio": ratio,
        "naturalLanguageIdea": idea,
        "currentPromptToImprove": current_prompt,
        "referencesInConnectionOrder": references,
    }, ensure_ascii=False)
    request = urllib.request.Request(
        "https://api.deepseek.com/chat/completions",
        data=json.dumps({
            "model": os.environ.get("H3_DEEPSEEK_MODEL", "deepseek-flash"),
            "messages": [{"role": "system", "content": system}, {"role": "user", "content": user}],
            "reasoning_effort": "none",
            "temperature": 0.7,
            "max_tokens": 6000,
            "response_format": {"type": "text"},
            "stream": False,
        }).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {load_deepseek_key()}",
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
    )
    try:
        with urllib.request.urlopen(request, timeout=150) as response:
            result = json.load(response)
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error", {}).get("message", "")
        except Exception:
            detail = ""
        raise RuntimeError(f"DeepSeek 请求失败 ({exc.code})：{detail[:260] or '请检查密钥额度或稍后重试。'}") from exc
    except (urllib.error.URLError, TimeoutError) as exc:
        raise RuntimeError("无法连接 DeepSeek，请检查网络后重试。") from exc
    optimized = str(result.get("choices", [{}])[0].get("message", {}).get("content", "")).strip()
    optimized = re.sub(r"^```(?:text|markdown)?\s*|\s*```$", "", optimized).strip()
    required = ["body_swap:", "subject_definitions:", "summary:", "detailed_description:"] if mode == "swap" else ["subject_definitions:", "summary:", "retention_analysis:", "detailed_description:", "overall_soundscape:", "non_diegetic_music:"] if mode == "reference" else ["integrated_multimodal_description:", "overall_soundscape:", "non_diegetic_music:"]
    if not optimized or any(header not in optimized for header in required):
        raise RuntimeError("AI 返回的 H3 结构不完整，请重试。")
    if mode == "reference":
        detail_start = optimized.find("detailed_description:")
        bindings = re.findall(r"(<Subject [1-9][0-9]*>)[^\n]*?(<Picture [1-9][0-9]*>)", optimized[:detail_start])
        prefix, detail = optimized[:detail_start], optimized[detail_start:]
        for subject, picture in bindings:
            detail = detail.replace(picture, subject)
        optimized = prefix + detail
    return {"prompt": optimized, "model": os.environ.get("H3_DEEPSEEK_MODEL", "deepseek-flash")}


def open_file_location(payload):
    kind = str(payload.get("kind", ""))
    name = str(payload.get("name", "")).replace("\\", "/").strip("/")
    if kind not in {"input", "output"} or not name or name.startswith("../") or "/../" in name:
        raise ValueError("文件位置无效。")
    base = INPUT_DIR if kind == "input" else OUTPUT_DIR
    file_path = (base / name).resolve()
    if base.resolve() not in file_path.parents or not file_path.is_file():
        raise ValueError("文件不存在，或尚未保存到 D 盘。请先上传素材或完成一次生成。")
    if os.name != "nt":
        raise RuntimeError("当前系统不支持自动打开文件位置。")
    subprocess.Popen(["explorer.exe", f"/select,{file_path}"], close_fds=True)
    return {"opened": True, "path": str(file_path)}


class WorkbenchServer(ThreadingHTTPServer):
    # Windows SO_REUSEADDR can let two backends bind the same port. Never share.
    allow_reuse_address = False


class WorkbenchHandler(SimpleHTTPRequestHandler):
    def end_headers(self):
        self.send_header("Cache-Control", "no-cache")
        self.send_header("X-Content-Type-Options", "nosniff")
        port = self.server.server_port
        standalone = getattr(self.server, "standalone_preview", False) is True
        self.send_header("Content-Security-Policy", "; ".join([
            "default-src 'self'", "script-src 'self'", "style-src 'self' 'unsafe-inline'",
            "img-src 'self' data: blob:", "media-src 'self' data: blob:", "font-src 'self' data:",
            "frame-src 'self'" if standalone else "frame-src http://127.0.0.1:8188 http://localhost:8188 https://ai-costume-gallery.pages.dev https://ai-pose-gallery.pages.dev https://refmuse.cn https://www.refmuse.cn",
            f"connect-src 'self' ws://127.0.0.1:{port} ws://localhost:{port} wss://127.0.0.1:{port} wss://localhost:{port}",
            "worker-src 'self' blob:", "object-src 'none'", "base-uri 'none'", "frame-ancestors 'none'",
        ]))
        path = urllib.parse.urlparse(self.path).path
        if self.command == "GET" and path in {"/", "/index.html"}:
            self.send_header("Set-Cookie", session_cookie(self.server.token, self.server.server_port))
        super().end_headers()

    def log_message(self, format, *args):
        # Never log request targets: they can contain tokens, prompt text or personal asset names.
        status = args[1] if len(args) > 1 else "unknown"
        LOGGER.info("%s %s status=%s", self.client_address[0], self.command, status)

    def send_json(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def guard_request(self, write=False):
        path = urllib.parse.urlparse(self.path).path
        if not valid_host(self.headers.get("Host"), self.server.server_port):
            self.send_json(403, {"code": "HOST_FORBIDDEN", "message": "Host 不在本地白名单内。"})
            return False
        if not valid_origin(self.headers.get("Origin"), self.server.server_port):
            self.send_json(403, {"code": "ORIGIN_FORBIDDEN", "message": "Origin 不在本地白名单内。"})
            return False
        if path.startswith("/api/") and path != "/api/health" and not valid_token(self.headers, self.server.token, self.server.server_port):
            self.send_json(401, {"code": "UNAUTHORIZED", "message": "本地访问令牌无效或缺失。"})
            return False
        if write and path.startswith("/api/") and not valid_content_type(self.command, path, self.headers):
            self.send_json(415, {"code": "UNSUPPORTED_MEDIA_TYPE", "message": "写接口要求 application/json；素材和项目包使用各自受支持的类型。"})
            return False
        if getattr(self.server, "standalone_preview", False) is True and path.startswith("/api/"):
            from standalone_preview import allow_api
            query = urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query)
            if not allow_api(self.command, path, query):
                self.send_json(409, {"code": "PREVIEW_UNAVAILABLE", "message": "此入口未在独立测试版开放。"})
                return False
        if getattr(self.server, "unified_native", False) is True:
            if is_comfy_path(path) or path in {"/api/local-comfy/start", "/api/doctor", "/api/doctor/log-bundle"}:
                self.send_json(409, {"code": "COMFY_DISABLED", "message": "统一独立模式已禁用 ComfyUI。"})
                return False
            if path.startswith("/api/native3d/") and not getattr(self.server, "native3d_api", None):
                self.send_json(409, {"code": "NATIVE3D_API_UNAVAILABLE", "message": "独立 3D 专用接口不可用。"})
                return False
            if path == "/api/thumbnails" and "project" not in urllib.parse.parse_qs(urllib.parse.urlsplit(self.path).query):
                self.send_json(409, {"code": "COMFY_DISABLED", "message": "统一独立模式仅支持项目内缩略图。"})
                return False
            if (write and path.startswith("/api/extensions/")
                    and (path == "/api/extensions/share" or path.endswith(("/dependencies", "/prepare", "/models/download")))):
                self.send_json(409, {"code": "COMFY_DISABLED", "message": "旧工作流的执行和依赖检查需要兼容模式。"})
                return False
        update_manager = getattr(self.server, "update_manager", None)
        if write and update_manager and update_manager.status()["phase"] == "restarting" and path not in {"/api/updates/apply", "/api/shutdown"}:
            self.send_json(409, {"code": "UPDATE_RESTARTING", "message": "工作台正在安全重启，暂不能修改项目或任务。"})
            return False
        return True

    def do_GET(self):
        if not self.guard_request():
            return
        path = urllib.parse.urlparse(self.path).path
        if getattr(self.server, "pcg_api", None) and self.server.pcg_api.handle(self, "GET", path):
            return
        if getattr(self.server, "video_rhythm_api", None) and self.server.video_rhythm_api.handle_get(self, path): return
        if getattr(self.server, "video_chroma_api", None) and self.server.video_chroma_api.handle_get(self, path): return
        if getattr(self.server, "video_repair_api", None) and self.server.video_repair_api.handle_get(self, path): return
        if getattr(self.server, "video_plate_api", None) and self.server.video_plate_api.handle_get(self, path): return
        video_edit_api = getattr(self.server, "video_edit_api", None)
        if video_edit_api and video_edit_api.handle_get(self, path):
            return
        if path.startswith('/api/sprite-atlas/') and getattr(self.server, 'sprite_atlas_api', None) and self.server.sprite_atlas_api.handle(self, "GET", path):
            return
        if path.startswith('/api/paint/lan/') and getattr(self.server, 'paint_lan_bridge', None) and self.server.paint_lan_bridge.handle_control(self, "GET", path):
            return
        if path.startswith('/api/paint/brushes') and getattr(self.server, 'paint_brush_api', None) and self.server.paint_brush_api.handle(self, "GET", path):
            return
        if path.startswith('/api/pureref/') and getattr(self.server, 'pureref_sessions', None) and self.server.pureref_sessions.handle(self, "GET", path):
            return
        if path == "/api/thumbnails":
            self.server.thumbnail_cache.handle_get(self)
            return
        if is_comfy_path(path):
            if self.reject_disabled_comfy():
                return
            if is_websocket_request(self):
                proxy_websocket(self)
            else:
                proxy_http(self)
            return
        if path == "/api/health":
            manager = getattr(self.server, "comfy_lifecycle", None)
            if getattr(self.server, "unified_native", False) is True:
                comfy = {"state": "disabled", "enabled": False, "running": False, "ready": False, "owned": False}
            elif manager:
                # A disabled lifecycle must not refresh: refresh probes port 8188.
                comfy = manager.status(refresh=bool(manager.enabled))
                sync_comfy_ownership(self.server, comfy)
            elif comfy_autostart_enabled():
                comfy = {"running": self.comfy_is_running(), "owned": bool(getattr(self.server, "comfy_owned", False))}
            else:
                comfy = {"state": "disabled", "enabled": False, "running": False, "ready": False,
                         "owned": False, "error": "", "pid": None}
            queue_state = self.server.queue_manager.snapshot()
            health = {
                "ok": True,
                "version": APP_VERSION,
                **({"standalonePreview": True} if getattr(self.server, "standalone_preview", False) is True else {}),
                "port": self.server.server_port,
                "pid": os.getpid(),
                "startedAt": self.server.started_at,
                "uiReady": bool(getattr(self.server, "ui_ready", False)),
                "uiReadyAt": getattr(self.server, "ui_ready_at", None),
                **({"runtimeMode": UNIFIED_MODE, "executors": self.server.queue_manager.capabilities()}
                   if getattr(self.server, "unified_native", False) is True else {}),
                "native3dOnly": bool(getattr(self.server, "native3d_only", False)),
                "native3d": {"service": bool(getattr(self.server, "native3d_jobs", None))},
                "comfy": comfy,
                "queue": {
                    "running": sum(job["status"] in {"running", "finishing"} for job in queue_state["jobs"]),
                    "pending": sum(job["status"] == "queued" for job in queue_state["jobs"]),
                    "paused": queue_state["paused"], "concurrency": queue_state["concurrency"],
                },
            }
            if os.environ.get("H3_WORKBENCH_TEST_MODE") == "1":
                project_store = getattr(self.server, "project_store", None)
                if project_store is not None:
                    health["projectsRoot"] = str(project_store.root)
            self.send_json(200, health)
            return
        if path == "/api/settings":
            if getattr(self.server, "standalone_preview", False) is True:
                self.send_json(200, {"notifications": self.server.settings.data["notifications"], "updates": {"autoCheck": False}})
            else:
                self.send_json(200, self.server.settings.public())
            return
        if path in {"/api/updates/check", "/api/updates/status"}:
            manager = getattr(self.server, "update_manager", None)
            if not manager:
                self.send_json(503, {"code": "UPDATE_UNAVAILABLE", "message": "当前实例未启用更新服务。"})
            elif path == "/api/updates/status":
                self.send_json(200, manager.status())
            else:
                self.send_json(200, manager.check())
            return
        extension_api = getattr(self.server, "extension_api", None)
        if extension_api and extension_api.handle_get(self, path):
            return
        if self.server.queue_api.handle_get(self, path):
            return
        agent_api = getattr(self.server, "agent_api", None)
        if agent_api and agent_api.handle_get(self, path):
            return
        art_director_api = getattr(self.server, "art_director_api", None)
        if art_director_api and art_director_api.handle_get(self, path):
            return
        native3d_api = getattr(self.server, "native3d_api", None)
        if native3d_api and native3d_api.handle_get(self, path):
            return
        if self.server.project_api.handle_get(self, path):
            return
        if path != "/api/hardware-metrics":
            super().do_GET()
            return
        self.send_json(200, hardware_metrics())

    def mark_ui_ready(self):
        """Record that the frontend root mounted. The token check already happened."""
        ready_at = getattr(self.server, "ui_ready_at", None)
        if not getattr(self.server, "ui_ready", False) or not ready_at:
            ready_at = utc_now()
            self.server.ui_ready = True
            self.server.ui_ready_at = ready_at
            record = read_instance()
            if record and record.get("pid") == os.getpid():
                try:
                    atomic_write_json(instance_path(), {**record, "uiReady": True, "uiReadyAt": ready_at})
                except Exception:
                    LOGGER.warning("界面已打开，实例元数据暂未更新。")
        self.send_json(200, {"ok": True, "uiReady": True, "uiReadyAt": ready_at})

    def comfy_contact_allowed(self):
        manager = getattr(self.server, "comfy_lifecycle", None)
        if manager is not None:
            return bool(manager.enabled)
        return comfy_autostart_enabled()

    def reject_disabled_comfy(self):
        if self.comfy_contact_allowed():
            return False
        self.send_json(409, {"code": "COMFY_AUTOSTART_DISABLED", "message": "H3_COMFY_AUTOSTART=0，当前实例不会启动、附着或探测 ComfyUI。"})
        return True

    def comfy_is_running(self):
        try:
            api_status()
            return True
        except (OSError, urllib.error.URLError, TimeoutError, json.JSONDecodeError):
            return False

    def do_POST(self):
        if not self.guard_request(write=True):
            return
        path = urllib.parse.urlparse(self.path).path
        if getattr(self.server, "pcg_api", None) and self.server.pcg_api.handle(self, "POST", path):
            return
        if getattr(self.server, "video_rhythm_api", None) and self.server.video_rhythm_api.handle_post(self, path): return
        if getattr(self.server, "video_chroma_api", None) and self.server.video_chroma_api.handle_post(self, path): return
        if getattr(self.server, "video_repair_api", None) and self.server.video_repair_api.handle_post(self, path): return
        if getattr(self.server, "video_plate_api", None) and self.server.video_plate_api.handle_post(self, path): return
        video_edit_api = getattr(self.server, "video_edit_api", None)
        if video_edit_api and video_edit_api.handle_post(self, path):
            return
        if path.startswith('/api/sprite-atlas/') and getattr(self.server, 'sprite_atlas_api', None) and self.server.sprite_atlas_api.handle(self, "POST", path):
            return
        if path.startswith('/api/paint/lan/') and getattr(self.server, 'paint_lan_bridge', None) and self.server.paint_lan_bridge.handle_control(self, "POST", path):
            return
        if path.startswith('/api/paint/brushes') and getattr(self.server, 'paint_brush_api', None) and self.server.paint_brush_api.handle(self, "POST", path):
            return
        if path.startswith('/api/pureref/') and getattr(self.server, 'pureref_sessions', None) and self.server.pureref_sessions.handle(self, "POST", path):
            return
        if is_comfy_path(path):
            if self.reject_disabled_comfy():
                return
            proxy_http(self)
            return
        if path == "/api/ui-ready":
            self.mark_ui_ready()
            return
        if path == "/api/local-comfy/start":
            if self.reject_disabled_comfy():
                return
            manager = getattr(self.server, "comfy_lifecycle", None)
            if not manager:
                self.send_json(503, {"code": "START_UNAVAILABLE", "message": "当前实例未启用 ComfyUI 启动管理。"})
            else:
                self.send_json(202, manager.request_start())
            return
        if path in {"/api/doctor", "/api/doctor/log-bundle"}:
            if self.reject_disabled_comfy():
                return
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0 or length > 16384:
                    raise ValueError("诊断请求内容无效。")
                payload = json.loads(self.rfile.read(length).decode("utf-8")) if length else {}
                if not isinstance(payload, dict) or not isinstance(payload.get("browser", {}), dict):
                    raise ValueError("诊断请求格式无效。")
                doctor = self.server.doctor
                report = doctor.run(browser=payload.get("browser"), check_deepseek=payload.get("checkDeepSeek") is True)
                if path == "/api/doctor":
                    self.send_json(200, report)
                else:
                    body = doctor.create_log_bundle(report)
                    self.send_response(200)
                    self.send_header("Content-Type", "application/zip")
                    self.send_header("Content-Disposition", f'attachment; filename="h3-doctor-{time.strftime("%Y%m%d-%H%M%S")}.zip"')
                    self.send_header("Content-Length", str(len(body)))
                    self.end_headers()
                    self.wfile.write(body)
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self.send_json(400, {"code": "BAD_REQUEST", "message": str(exc), "details": {}})
            except Exception as exc:
                LOGGER.exception("诊断失败：%s", exc)
                self.send_json(500, {"code": "INTERNAL", "message": "诊断暂时无法完成，请查看运行日志。", "details": {}})
            return
        if path == "/api/shutdown":
            if getattr(self.server, "unified_native", False) is True and not self.server.queue_manager.begin_shutdown():
                self.send_json(409, {"code": "NATIVE_QUEUE_BUSY", "message": "本地任务尚未结束，请先完成或取消。"})
                return
            if native3d_busy(self.server):
                self.send_json(409, {"code":"NATIVE3D_BUSY", "message":"Cancel or finish native3D jobs before shutdown."})
                return
            self.send_json(200, {"ok": True})
            threading.Thread(target=self.server.shutdown, daemon=True).start()
            return
        if path == "/api/updates/apply":
            manager = getattr(self.server, "update_manager", None)
            try:
                if not manager:
                    raise UpdateError("当前实例未启用更新服务。", status=503, code="UPDATE_UNAVAILABLE")
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 1024:
                    raise UpdateError("升级请求内容无效。", code="BAD_REQUEST")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                result = manager.apply(validate_update_request(payload))
                self.send_json(200, result)
                begin_update_restart(self.server)
            except UpdateError as exc:
                self.send_json(exc.status, {"code": exc.code, "message": exc.message, "details": exc.details})
            except (ValueError, TypeError, json.JSONDecodeError):
                self.send_json(400, {"code": "BAD_REQUEST", "message": "升级请求不是有效 JSON。", "details": {}})
            except Exception as exc:
                LOGGER.exception("升级请求失败：%s", exc)
                self.send_json(500, {"code": "UPDATE_ERROR", "message": "更新暂时无法开始，旧版尚未替换。", "details": {}})
            return
        extension_api = getattr(self.server, "extension_api", None)
        if extension_api and extension_api.handle_post(self, path):
            return
        if self.server.queue_api.handle_post(self, path):
            return
        agent_api = getattr(self.server, "agent_api", None)
        if agent_api and agent_api.handle_post(self, path):
            return
        art_director_api = getattr(self.server, "art_director_api", None)
        if art_director_api and art_director_api.handle_post(self, path):
            return
        native3d_api = getattr(self.server, "native3d_api", None)
        if native3d_api and native3d_api.handle_post(self, path):
            return
        if self.server.project_api.handle_post(self, path):
            return
        if path not in {"/api/import-video", "/api/optimize-prompt", "/api/open-file-location"}:
            self.send_json(404, {"error": "接口不存在"})
            return
        try:
            length = int(self.headers.get("Content-Length", "0"))
            if length <= 0 or length > 65536:
                raise ValueError("请求内容无效。")
            payload = json.loads(self.rfile.read(length).decode("utf-8"))
            if path == "/api/import-video":
                result = import_video(str(payload.get("url", "")).strip())
            elif path == "/api/open-file-location":
                result = open_file_location(payload)
            else:
                result = optimize_h3_prompt(payload)
            self.send_json(200, result)
        except (ValueError, RuntimeError, json.JSONDecodeError) as exc:
            self.send_json(400, {"error": str(exc)})
        except Exception as exc:
            LOGGER.exception("本地工作台请求失败：%s", exc)
            self.send_json(500, {"error": "本地服务暂时无法完成请求，请稍后重试。"})

    def do_PUT(self):
        if not self.guard_request(write=True):
            return
        path = urllib.parse.urlparse(self.path).path
        if path.startswith('/api/pureref/') and getattr(self.server, 'pureref_sessions', None) and self.server.pureref_sessions.handle(self, "PUT", path):
            return
        if is_comfy_path(path):
            if self.reject_disabled_comfy():
                return
            proxy_http(self)
            return
        if path == "/api/settings":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length <= 0 or length > 65536:
                    raise ValueError("设置请求内容无效。")
                payload = json.loads(self.rfile.read(length).decode("utf-8"))
                result = self.server.settings.update(
                    payload,
                    before_save=lambda candidate: validate_settings_change(self.server, candidate),
                )
                apply_server_settings(self.server)
                self.send_json(200, result)
            except SettingsError as exc:
                self.send_json(exc.status, {"code": exc.code, "message": exc.message, "details": {}})
            except (ValueError, TypeError, json.JSONDecodeError) as exc:
                self.send_json(400, {"code": "BAD_REQUEST", "message": str(exc), "details": {}})
            except Exception as exc:
                LOGGER.exception("设置保存失败：%s", exc)
                self.send_json(500, {"code": "INTERNAL", "message": "设置暂时无法保存，请查看运行日志。", "details": {}})
            return
        if not self.server.project_api.handle_put(self, path):
            self.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。", "details": {}})

    def do_PATCH(self):
        if not self.guard_request(write=True):
            return
        path = urllib.parse.urlparse(self.path).path
        if path.startswith('/api/paint/brushes') and getattr(self.server, 'paint_brush_api', None) and self.server.paint_brush_api.handle(self, "PATCH", path):
            return
        self.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。", "details": {}})

    def do_DELETE(self):
        if not self.guard_request(write=True):
            return
        path = urllib.parse.urlparse(self.path).path
        if path.startswith('/api/pureref/') and getattr(self.server, 'pureref_sessions', None) and self.server.pureref_sessions.handle(self, "DELETE", path):
            return
        if path.startswith('/api/paint/brushes') and getattr(self.server, 'paint_brush_api', None) and self.server.paint_brush_api.handle(self, "DELETE", path):
            return
        if is_comfy_path(path):
            if self.reject_disabled_comfy():
                return
            proxy_http(self)
            return
        if not self.server.project_api.handle_delete(self, path):
            self.send_json(404, {"code": "NOT_FOUND", "message": "接口不存在。", "details": {}})


def native3d_busy(server):
    jobs = getattr(server, "native3d_jobs", None)
    if not jobs:
        return False
    if jobs.submit_lock.locked():
        return True
    with jobs.lock:
        return bool(jobs.active) or any(job["status"] in {"queued", "running"} for job in jobs.jobs.values())


def validate_update_ready(server):
    if getattr(server, "pcg_api", None) and server.pcg_api.active_count():
        raise UpdateError("PCG 地形任务仍在运行，完成后才能升级。", status=409, code="QUEUE_BUSY")
    if native3d_busy(server):
        raise UpdateError("Native3D queue has active jobs.", status=409, code="NATIVE3D_BUSY")
    if getattr(server, "video_plate_api", None) and server.video_plate_api.jobs.active_count():
        raise UpdateError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_repair_api", None) and server.video_repair_api.jobs.active_count():
        raise UpdateError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_chroma_api", None) and server.video_chroma_api.jobs.active_count():
        raise UpdateError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_rhythm_api", None) and server.video_rhythm_api.jobs.active_count():
        raise UpdateError("视频节奏仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_edit_api", None) and server.video_edit_api.jobs.active_count():
        raise UpdateError("视频仍在导出，完成或取消后才能升级。", status=409, code="QUEUE_BUSY")
    if getattr(server, "sprite_atlas_api", None) and server.sprite_atlas_api.active_count():
        raise UpdateError("精灵图仍有活动渲染任务，完成或取消后才能升级。", status=409, code="QUEUE_BUSY")
    store = server.project_store
    reclaimed = store.reclaim_dead_locks() if hasattr(store, "reclaim_dead_locks") else []
    held = store.held_project_details() if hasattr(store, "held_project_details") else ([{"id": None, "name": None, "stale": False}] if store._held else [])
    if held:
        names = []
        for item in held:
            label = f"{item.get('name') or '未命名项目'}（{item.get('id') or '未知 ID'}）"
            if item.get("stale"):
                label += "，锁的所有者进程已不在，但文件仍未能释放"
            elif item.get("thisProcess") is False:
                label += "，由其他仍在运行的进程持有"
            else:
                label += "，当前进程打开"
            names.append(label)
        raise UpdateError("仍有项目处于打开或编辑状态：" + "；".join(names) + "。请先保存并关闭这些项目，再升级。不会接管仍在运行的进程所持有的锁。",
                          status=409, code="PROJECT_OPEN", details={"projects": held, "reclaimed": reclaimed})
    active = [job for job in server.queue_manager.snapshot()["jobs"] if job.get("status") in {"queued", "running", "finishing"}]
    if active:
        raise UpdateError("队列仍有活动任务，完成或取消后才能升级。", status=409, code="QUEUE_BUSY")
    for path in (HERE, runtime_dir()):
        try:
            free = shutil.disk_usage(path).free
        except OSError as exc:
            raise UpdateError("无法确认更新所需磁盘空间，已停止升级。", status=503, code="DISK_SPACE") from exc
        if free < 750 * 1024 * 1024:
            raise UpdateError("更新需要至少 750 MB 临时空间用于构建和备份，请先释放磁盘空间。", status=409, code="DISK_SPACE")


def validate_settings_change(server, candidate):
    if getattr(server, "pcg_api", None) and server.pcg_api.active_count():
        raise SettingsError("PCG 地形任务仍在运行，完成后才能切换项目根目录。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_plate_api", None) and server.video_plate_api.jobs.active_count():
        raise SettingsError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_repair_api", None) and server.video_repair_api.jobs.active_count():
        raise SettingsError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if native3d_busy(server):
        raise SettingsError("Native3D queue has active jobs.", status=409, code="NATIVE3D_BUSY")
    if Path(candidate["projectsRoot"]).resolve() == server.project_store.root:
        return
    if getattr(server, "video_chroma_api", None) and server.video_chroma_api.jobs.active_count():
        raise SettingsError("视频处理仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_rhythm_api", None) and server.video_rhythm_api.jobs.active_count():
        raise SettingsError("视频节奏仍在导出，请完成或取消后重试。", status=409, code="QUEUE_BUSY")
    if getattr(server, "video_edit_api", None) and server.video_edit_api.jobs.active_count():
        raise SettingsError("视频仍在导出，完成或取消后才能切换项目根目录。", status=409, code="QUEUE_BUSY")
    if getattr(server, "sprite_atlas_api", None) and server.sprite_atlas_api.active_count():
        raise SettingsError("精灵图仍有活动渲染任务，完成或取消后才能切换项目根目录。", status=409, code="QUEUE_BUSY")
    if server.project_store._held:
        raise SettingsError("仍有项目处于打开或编辑状态，请关闭项目后再切换项目根目录。", status=409, code="LOCKED")
    active = [job for job in server.queue_manager.snapshot()["jobs"] if job.get("status") in {"queued", "running", "finishing"}]
    if active:
        raise SettingsError("队列仍有活动任务，完成或取消后才能切换项目根目录。", status=409, code="QUEUE_BUSY")

def apply_server_settings(server):
    global ROOT
    config = server.settings.data
    projects_root = Path(config["projectsRoot"]).resolve()
    defaults = config["defaults"]
    if server.project_store.root != projects_root:
        projects_root.mkdir(parents=True, exist_ok=True)
        previous = server.project_store
        replacement = ProjectStore(projects_root, previous.owner_id, defaults)
        server.project_store = replacement
        server.project_api.store = replacement
        if getattr(server, 'pcg_api', None):
            server.pcg_api.store = replacement
        if getattr(server, 'pureref_sessions', None):
            server.pureref_sessions.store = replacement
        if getattr(server, 'sprite_atlas_api', None):
            server.sprite_atlas_api.store = replacement
        if getattr(server, "video_edit_api", None):
            server.video_edit_api.jobs.replace_store(replacement)
        if getattr(server, "video_plate_api", None): server.video_plate_api.jobs.replace_store(replacement)
        if getattr(server, "video_repair_api", None): server.video_repair_api.jobs.replace_store(replacement)
        if getattr(server, "video_chroma_api", None): server.video_chroma_api.jobs.replace_store(replacement)
        if getattr(server, "video_rhythm_api", None): server.video_rhythm_api.jobs.replace_store(replacement)
        if getattr(server, "art_director_api", None):
            server.art_director_api.store = replacement
        if hasattr(server, "native3d_jobs"):
            server.native3d_jobs.store = replacement
        if getattr(server, "unified_native", False) is True:
            for driver in server.queue_manager.drivers.values():
                if getattr(driver, "store", None) is previous:
                    driver.store = replacement
        server.project_api.domain.store = replacement
        if getattr(server, "agent_api", None):
            server.agent_api.protocol.store = replacement
            server.agent_api.protocol.domain.store = replacement
        previous.close()
    else:
        server.project_store.defaults = dict(defaults)
    ROOT = Path(config["comfyRoot"]).resolve()
    server.queue_manager.set_concurrency(config["queue"]["concurrency"])
    server.doctor = WorkbenchDoctor(
        HERE, ROOT, server.project_store.root, comfy_url=COMFY_URL, workbench_port=server.server_port,
        model_roots=config["modelRoots"] or None,
        secret_provider=lambda: server.art_director_api.redaction_secrets() if getattr(server, "art_director_api", None) else (),
    )
    logging.getLogger().setLevel(config["logLevel"])


def configure_logging(debug=False):
    return configure_application_logging(debug)


def configure_generation(server, enabled, *, drivers=None, leases=None, device=None, path=None):
    concurrency = server.settings.data["queue"]["concurrency"]
    if server.unified_native:
        from native_h3_video import VideoAdapter, video_configuration
        drivers = dict(drivers or {})
        missing = []
        if VideoAdapter.backend_id not in drivers:
            locations, missing = video_configuration()
            if locations and not missing:
                drivers[VideoAdapter.backend_id] = VideoAdapter(server.project_store, runtime_dir() / "h3-video-jobs", *locations)
        image_reason = None
        if ("native-h3-image" not in drivers and
                (os.environ.get("REFMUSE_QWEN_IMAGE") == "1" or os.environ.get("REFMUSE_KREA2_TURBO") == "1")):
            from native_h3_image import configured_native_image
            candidate = configured_native_image(server.project_store, runtime_dir() / "qwen-image-jobs",
                                                comfy_enabled=False, native3d_only=False)
            if candidate:
                lacks = candidate.missing() if candidate.qwen_enabled else []
                if candidate.krea is not None or not lacks:
                    drivers[candidate.backend_id] = candidate
                else:
                    image_reason = "独立 Qwen 配置或权重缺失：" + "、".join(lacks)
        from native3d_pixal_executor import PixalExecutor, PixalReadback
        if PixalExecutor.backend_id not in drivers:
            drivers[PixalExecutor.backend_id] = PixalExecutor(runtime_dir() / "unified-3d-attempts", server.project_store)
        from native_seedvr2_image import BACKEND as SEEDVR2
        from native_seedvr2_service import configured_seedvr2

        seedvr2_reason = None
        queue_path = Path(path or runtime_dir() / "unified-queue.json")
        if SEEDVR2 not in drivers:
            seedvr2, seedvr2_reason = configured_seedvr2(server.project_store, queue_path)
            if seedvr2 is not None:
                drivers[SEEDVR2] = seedvr2
        options = {"device": device} if device is not None else {}
        server.queue_manager = UnifiedNativeQueue(path=queue_path, drivers=drivers, leases=leases,
                                                   concurrency=concurrency, **options)
        pixal = drivers[PixalExecutor.backend_id]
        if isinstance(pixal, PixalExecutor):
            if getattr(server, "standalone_preview", False):
                server.native3d_jobs = Native3DJobs(runtime_dir() / "native3d-jobs", server.project_store, standalone_cpu=True)
            server.native3d_api = Native3DAPI(PixalReadback(pixal, server.queue_manager))
        if SEEDVR2 not in drivers:
            server.queue_manager.unavailable[SEEDVR2] = seedvr2_reason
        if image_reason:
            server.queue_manager.unavailable["native-h3-image"] = image_reason
        if VideoAdapter.backend_id not in drivers:
            server.queue_manager.unavailable[VideoAdapter.backend_id] = (
                "独立 H3 视频缺少 " + "、".join(missing or ["native-h3-video.json"]))
    else:
        server.native3d_jobs = Native3DJobs(runtime_dir() / "native3d-jobs", server.project_store)
        server.native3d_api = Native3DAPI(server.native3d_jobs)
        adapter = ComfyQueueAdapter(COMFY_URL) if enabled else _ComfyDisabled()
        server.queue_manager = QueueManager(adapter=adapter, concurrency=concurrency)
    server.queue_manager.set_concurrency(concurrency)
    server.queue_api = QueueAPI(server.queue_manager)
    server.agent_api = AgentAPI(server.project_store, server.queue_manager)


def main(argv=None):
    global WEB_URL, ROOT, DATA_DIR, INPUT_DIR, OUTPUT_DIR
    args = list(sys.argv[1:] if argv is None else argv)
    debug = "--debug" in args
    apply_cli_port(args)
    require_official_isolation()
    if official_port_requested():
        DATA_DIR = default_data_dir()
        INPUT_DIR = DATA_DIR / "references"
        OUTPUT_DIR = DATA_DIR / "generated"
    os.environ.setdefault("PYTHONUNBUFFERED", "1")
    log_dir = configure_logging(debug)
    server = None
    comfy_process = None
    comfy_logger_process = None
    try:
        with startup_guard():
            unified_native = os.environ.get("H3_WORKBENCH_MODE") == UNIFIED_MODE
            if os.environ.get("REFMUSE_STANDALONE_PREVIEW") == "1" and not unified_native:
                raise RuntimeError("独立测试版必须由 standalone_preview.py 启动。")
            if unified_native and os.environ.get("H3_WORKBENCH_NATIVE3D_ONLY") == "1":
                raise ValueError("统一独立和仅 3D 模式互斥。")
            instance = read_instance()
            if instance:
                check_unified_instance(instance, unified_native)
            if instance:
                health = probe_health(instance)
                if health:
                    check_health_mode(health, unified_native)
                    url = f"http://127.0.0.1:{health['port']}/"
                    LOGGER.info("工作台已在运行：%s", url)
                    if not unified_native and comfy_autostart_enabled() and os.environ.get("H3_WORKBENCH_NATIVE3D_ONLY") != "1":
                        request_comfy_start(instance, health)
                    if not os.environ.get("H3_WORKBENCH_NO_BROWSER"):
                        webbrowser.open(url)
                    return 0
                if instance_process_alive(instance):
                    raise RuntimeError("已有画布进程仍在运行，但健康检查未响应。请稍后重试或查看日志；未启动第二个服务。")

            if not unified_native:
                cleanup_legacy_comfy_logs(log_dir)
            dist_dir = Path(os.environ.get("H3_WORKBENCH_DIST_DIR", HERE / "dist")).resolve()
            if not (dist_dir / "index.html").is_file():
                raise RuntimeError("画布尚未构建。请先运行 install.bat，或在本目录执行 npm ci && npm run build。")
            (INPUT_DIR / "workbench").mkdir(parents=True, exist_ok=True)
            OUTPUT_DIR.mkdir(parents=True, exist_ok=True)
            handler = functools.partial(WorkbenchHandler, directory=str(dist_dir))
            # workbench_ports is a module global so tests can pin the candidate list.
            server = bind_workbench(lambda address: WorkbenchServer(address, handler), instance, ports=workbench_ports(instance))
            WEB_URL = f"http://127.0.0.1:{server.server_port}"
            atomic_write_json(runtime_dir() / "workbench-port.json", {"port": server.server_port})
            server.token = secrets.token_urlsafe(32)
            server.started_at = utc_now()
            server.standalone_preview = os.environ.get("REFMUSE_STANDALONE_PREVIEW") == "1"
            server.unified_native = unified_native
            server.native3d_only = os.environ.get("H3_WORKBENCH_NATIVE3D_ONLY") == "1"
            server.comfy_owned = False
            server.comfy_process = None
            server.comfy_url = COMFY_URL
            server.settings = WorkbenchSettings(comfy_root=ROOT)
            if not server.standalone_preview:
                server.settings.load()
            ROOT = Path(server.settings.data["comfyRoot"]).resolve()
            enabled, allow_start = (False, False) if unified_native else comfy_launch_switches(ROOT)
            logging.getLogger().setLevel(server.settings.data["logLevel"])
            server.project_store = ProjectStore(server.settings.data["projectsRoot"], defaults=server.settings.data["defaults"])
            server.project_api = ProjectAPI(server.project_store)
            server.pcg_api = PCGAPI(server.project_store)
            server.thumbnail_cache = ThumbnailCache(runtime_dir() / "thumbnails", server.project_store, COMFY_URL)
            configure_generation(server, enabled)
            if not server.standalone_preview:
                server.video_rhythm_api = VideoRhythmAPI(VideoRhythmJobs(runtime_dir() / "video-rhythm-jobs", server.project_store))
                server.video_chroma_api = VideoChromaAPI(VideoChromaJobs(runtime_dir() / "video-chroma-jobs", server.project_store))
                server.video_repair_api = VideoRepairAPI(VideoRepairJobs(runtime_dir() / "video-repair-jobs", server.project_store))
                server.video_plate_api = VideoPlateAPI(VideoPlateJobs(runtime_dir() / "video-plate-jobs", server.project_store))
                server.video_edit_api = VideoEditAPI(VideoEditJobs(runtime_dir() / "video-edit-jobs", server.project_store))
                server.pureref_sessions = PureRefSessions(server.project_store)
                server.sprite_atlas_api = SpriteAtlasAPI(server.project_store, runtime_dir() / "sprite-atlas")
                server.paint_brush_api = PaintBrushAPI(DATA_DIR / "paint-brushes")
                server.paint_lan_bridge = LanBridge(dist_dir)
                server.art_director_api = ArtDirectorAPI(server.project_store)
                server.doctor = WorkbenchDoctor(
                    HERE, ROOT, server.project_store.root, comfy_url=COMFY_URL, workbench_port=server.server_port,
                    model_roots=server.settings.data["modelRoots"] or None,
                    secret_provider=lambda: server.art_director_api.redaction_secrets(),
                )
                server.extension_api = ExtensionAPI(ExtensionStore(runtime_dir() / "extensions"), COMFY_URL, comfy_root=ROOT)
                server.update_manager = WorkbenchUpdateManager(HERE, lambda: validate_update_ready(server))
            if not server.native3d_only:
                server.queue_manager.start()

            server.ui_ready = False
            server.ui_ready_at = None
            if not server.standalone_preview:
                command = [
                    str(ROOT / "python_embeded" / "python.exe"), "-s", str(ROOT / "ComfyUI" / "main.py"),
                    "--windows-standalone-build", "--output-directory", str(OUTPUT_DIR), "--input-directory", str(INPUT_DIR),
                    "--listen", "127.0.0.1", "--port", "8188", "--disable-auto-launch", "--enable-cors-header", WEB_URL,
                ]
                def spawn_comfy(command, root, log):
                    if not comfy_launch_switches(root)[0]:
                        raise RuntimeError("H3_COMFY_AUTOSTART=0 或官方运行时根目录禁止启动 ComfyUI。")
                    cleanup_legacy_comfy_logs(log_dir)
                    process, logger = start_owned_comfy(command, root, log)
                    server.comfy_owned, server.comfy_process = True, process
                    record = read_instance()
                    if record and record.get("pid") == os.getpid():
                        try:
                            atomic_write_json(instance_path(), {**record, "comfyOwned": True, "comfyPid": process.pid})
                        except Exception:
                            LOGGER.warning("ComfyUI 已启动，实例元数据暂未更新。")
                    return process, logger
                server.comfy_lifecycle = ComfyLifecycle(url=COMFY_URL, root=ROOT, log_dir=log_dir,
                    command=command, spawn=spawn_comfy, enabled=enabled and not server.native3d_only, allow_start=allow_start and not server.native3d_only)
            atomic_write_json(instance_path(), {
                **({"runtimeMode": UNIFIED_MODE} if unified_native else {}),
                "port": server.server_port,
                "token": server.token,
                "pid": os.getpid(),
                "pidCreatedAt": psutil.Process().create_time(),
                "startedAt": server.started_at,
                "uiReady": False,
                "uiReadyAt": None,
                "comfyOwned": server.comfy_owned,
                "comfyPid": comfy_process.pid if comfy_process else None,
            })
            if enabled:
                server.comfy_lifecycle.request_start()
            LOGGER.info("视频工作台已就绪：%s", WEB_URL)
            if not os.environ.get("H3_WORKBENCH_NO_BROWSER"):
                webbrowser.open(WEB_URL + "/")
        server.serve_forever()
        return 0
    except KeyboardInterrupt:
        return 0
    except Exception as exc:
        LOGGER.exception("工作台启动失败：%s", exc)
        if debug:
            print(f"\n{exc}\n", file=sys.stderr)
        return 1
    finally:
        # `is True` so a test Mock does not look like an update restart.
        exiting_for_update = server is not None and getattr(server, "restart_for_update", False) is True
        try:
            shutdown_workbench(server, preserve_comfy=exiting_for_update)
        finally:
            if exiting_for_update:
                exit_after_update(0)
