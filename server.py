import os
import sys
import re
import json
import time
import base64
import uuid
import asyncio
import subprocess
import threading
from pathlib import Path

import folder_paths
from aiohttp import web, WSMsgType
from server import PromptServer

PLUGIN_ROOT  = Path(os.path.dirname(os.path.abspath(__file__)))
EXCHANGE_DIR = PLUGIN_ROOT / "exchange"
EXCHANGE_DIR.mkdir(parents=True, exist_ok=True)


def _sanitize_client_id(client_id: str) -> str:
    if not client_id:
        return ""
    return re.sub(r"[^a-zA-Z0-9_-]", "", str(client_id).strip())[:64]


def _atomic_write_bytes(dest: Path, data: bytes):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp_{os.getpid()}_{threading.get_ident()}"
    try:
        tmp.write_bytes(data)
        os.replace(tmp, dest)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        dest.write_bytes(data)


class BridgeServer:
    """Manages active WebSocket connections from Photoshop and the ComfyUI browser."""

    def __init__(self):
        self._sessions: dict[str, dict] = {}
        self._ps_clients:  list[str] = []
        self._ui_clients:  list[str] = []

    def register(self, client_id: str, ws, role: str):
        self._sessions[client_id] = {"ws": ws, "role": role}
        if role == "ps":
            if client_id not in self._ps_clients:
                self._ps_clients.append(client_id)
        elif role == "cm":
            if client_id not in self._ui_clients:
                self._ui_clients.append(client_id)
        print(f"[PH-CU-S] + {role} {client_id[:8]}")

    def unregister(self, client_id: str):
        session = self._sessions.pop(client_id, None)
        if not session:
            return
        role = session["role"]
        if role == "ps" and client_id in self._ps_clients:
            self._ps_clients.remove(client_id)
            print(f"[PH-CU-S] - ps {client_id[:8]}")
        elif role == "cm" and client_id in self._ui_clients:
            self._ui_clients.remove(client_id)
            print(f"[PH-CU-S] - cm {client_id[:8]}")

    def get_ps_targets(self, client_id: str = "") -> list[str]:
        cid = _sanitize_client_id(client_id)
        if cid:
            return [cid] if cid in self._sessions else []
        return [c for c in self._ps_clients if c in self._sessions]

    async def broadcast(self, targets: list[str], key: str, payload=True):
        if not targets:
            return
        data = json.dumps({key: payload}) if key else payload
        for cid in list(targets):
            session = self._sessions.get(cid)
            if session:
                try:
                    await session["ws"].send_str(data)
                except Exception as exc:
                    print(f"[PH-CU-S] Send error {cid[:8]}: {exc}")

    @staticmethod
    def _safe_exchange_target(filename: str, client_id: str = "") -> Path:
        base = os.path.basename(filename)
        cid = _sanitize_client_id(client_id)
        suffix = f"_{cid}" if cid else ""
        dot = base.rfind(".")
        actual_name = (base[:dot] + suffix + base[dot:]) if dot != -1 else (base + suffix)
        target = (EXCHANGE_DIR / actual_name).resolve()
        ex_resolved = EXCHANGE_DIR.resolve()
        if target.parent != ex_resolved:
            raise ValueError("Invalid exchange target path")
        return target

    @classmethod
    def _write_binary(cls, filename: str, data_b64: str, client_id: str = ""):
        target = cls._safe_exchange_target(filename, client_id)
        _atomic_write_bytes(target, base64.b64decode(data_b64))

    @classmethod
    def _write_text(cls, filename: str, text: str, client_id: str = ""):
        target = cls._safe_exchange_target(filename, client_id)
        _atomic_write_bytes(target, str(text).encode("utf-8"))

    async def handle_ps_message(self, payload: dict, client_id: str = ""):
        cid = _sanitize_client_id(client_id)
        if "canvasBase64" in payload:
            self._write_binary("canvas.png", payload["canvasBase64"], cid)
        if "maskBase64" in payload:
            self._write_binary("mask.png", payload["maskBase64"], cid)
        if "prompt" in payload:
            self._write_text("prompt.txt", payload["prompt"], cid)
            print(f"[PH-CU-S] prompt{f'_{cid}' if cid else ''} ← {payload['prompt'][:60]!r}")
        if "negative_prompt" in payload:
            self._write_text("negative.txt", payload["negative_prompt"], cid)

        workflow_path = payload.get("workflowPath")
        if workflow_path:
            try:
                wf_p = Path(str(workflow_path)).resolve()
                if wf_p.suffix.lower() != ".json" or not wf_p.is_file():
                    raise ValueError("Workflow path must be an existing .json file")
                workflow_json = json.loads(wf_p.read_text(encoding="utf-8"))
                print(f"[PH-CU-S] workflow ← {wf_p}")
                if payload.get("queue"):
                    print("[PH-CU-S] Queue trigger (with workflow load) →")
                    # Send loadAndQueue to a single active UI client to avoid duplicate enqueue across tabs
                    await self.broadcast(self._ui_clients[:1], "loadAndQueue", workflow_json)
                    if len(self._ui_clients) > 1:
                        await self.broadcast(self._ui_clients[1:], "loadWorkflow", workflow_json)
                else:
                    await self.broadcast(self._ui_clients, "loadWorkflow", workflow_json)
                return
            except Exception as exc:
                print(f"[PH-CU-S] Cannot load workflow '{workflow_path}': {exc}")

        if payload.get("queue"):
            print("[PH-CU-S] Queue trigger →")
            await self.broadcast(self._ui_clients[:1], "queue", True)

    async def handle_cm_message(self, payload: dict):
        await self.broadcast(self._ps_clients, "", json.dumps(payload))


_bridge = BridgeServer()


def has_ps_ws_listeners(client_id: str = "") -> bool:
    return len(_bridge.get_ps_targets(client_id)) > 0


@PromptServer.instance.routes.get("/phcus/ws")
async def ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    raw_cid = request.query.get("clientId") or ""
    client_id = _sanitize_client_id(raw_cid) or str(uuid.uuid4())
    role       = request.query.get("platform", "unknown")

    _bridge.register(client_id, ws, role)

    if role == "ps" and _bridge._ui_clients:
        await _bridge.broadcast(_bridge._ui_clients, "photoshopConnected", True)
    elif role == "cm" and _bridge._ps_clients:
        await _bridge.broadcast(_bridge._ui_clients, "photoshopConnected", True)

    try:
        async for msg in ws:
            if msg.type == WSMsgType.TEXT:
                try:
                    data = json.loads(msg.data)
                except json.JSONDecodeError:
                    print(f"[PH-CU-S] Bad JSON from {client_id[:8]}")
                    continue
                if role == "ps":
                    await _bridge.handle_ps_message(data, client_id)
                elif role == "cm":
                    await _bridge.handle_cm_message(data)
            elif msg.type == WSMsgType.ERROR:
                print(f"[PH-CU-S] WS error: {ws.exception()}")
    finally:
        _bridge.unregister(client_id)

    return ws


@PromptServer.instance.routes.get("/phcus/renderdone")
async def renderdone_handler(request):
    filename = request.rel_url.query.get("filename") or ""
    client_id = _sanitize_client_id(request.rel_url.query.get("client_id") or "")
    safe_name = os.path.basename(filename)
    if not safe_name or safe_name != filename or ".." in filename:
        return web.Response(status=400, text="valid filename required")
    try:
        temp_root = Path(folder_paths.get_temp_directory()).resolve()
        img_path = (temp_root / safe_name).resolve()
        if img_path.parent != temp_root or not img_path.is_file():
            return web.Response(status=404, text="result file not found")
        targets = _bridge.get_ps_targets(client_id)
        if not targets:
            return web.Response(text="ok")
        raw_bytes = await asyncio.to_thread(img_path.read_bytes)
        encoded = base64.b64encode(raw_bytes).decode()
        print(f"[PH-CU-S] Delivering result ({len(encoded)} bytes) to client_id={client_id}")
        await _bridge.broadcast(targets, "render", encoded)
        return web.Response(text="ok")
    except Exception as exc:
        print(f"[PH-CU-S] renderdone error: {exc}")
        return web.Response(status=500, text=str(exc))


_VRAM_PDH_LOCK = threading.Lock()
_VRAM_PDH_STATE = {"query": None, "counter": None}
_VRAM_GPU_CACHE = {"ts": 0.0, "data": None}


def _detect_vram_type(gpu_name: str) -> str:
    upper = (gpu_name or "").upper()
    if any(k in upper for k in ("RADEON(TM) GRAPHICS", "RADEON GRAPHICS", "IRIS", "UHD GRAPHICS", "HD GRAPHICS", "INTEL GRAPHICS", "680M", "780M", "890M")):
        return "Shared"
    if any(k in upper for k in ("VEGA 56", "VEGA 64", "RADEON VII", "TITAN V", "H100", "A100")):
        return "HBM2"
    if any(k in upper for k in ("5090", "5080", "5070 TI", "5070", "5060", "RTX 50", "RTX PRO 6000")):
        return "GDDR7"
    if "LAPTOP" not in upper and "MOBILE" not in upper:
        if any(k in upper for k in ("4090", "4080", "4070 TI", "4070 SUPER", "RTX 4070", "3090", "3080", "3070 TI")):
            return "GDDR6X"
    if any(k in upper for k in ("1080 TI", "GTX 1080", "TITAN X")):
        return "GDDR5X"
    if any(k in upper for k in ("GTX 1070", "GTX 1060", "GTX 1050", "GTX 9", "GTX 7", "RX 5", "RX 4")):
        return "GDDR5"
    return "GDDR6"


def _format_vram_size(num_bytes: int) -> str:
    gb = num_bytes / (1024.0 * 1024.0 * 1024.0)
    if gb >= 1.0:
        return f"{gb:.1f} GB"
    mb = num_bytes / (1024.0 * 1024.0)
    return f"{mb:.0f} M"


def _snapshot_win_pid_names() -> dict[int, str]:
    """Reads pid -> exe_name via CreateToolhelp32Snapshot (works even for protected processes like dwm.exe)."""
    if sys.platform != "win32":
        return {}
    mapping: dict[int, str] = {}
    try:
        import ctypes
        from ctypes import wintypes

        class PROCESSENTRY32W(ctypes.Structure):
            _fields_ = [
                ("dwSize", wintypes.DWORD),
                ("cntUsage", wintypes.DWORD),
                ("th32ProcessID", wintypes.DWORD),
                ("th32DefaultHeapID", ctypes.c_size_t),
                ("th32ModuleID", wintypes.DWORD),
                ("cntThreads", wintypes.DWORD),
                ("th32ParentProcessID", wintypes.DWORD),
                ("pcPriClassBase", ctypes.c_long),
                ("dwFlags", wintypes.DWORD),
                ("szExeFile", wintypes.WCHAR * 260),
            ]

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateToolhelp32Snapshot.argtypes = [wintypes.DWORD, wintypes.DWORD]
        k32.CreateToolhelp32Snapshot.restype = wintypes.HANDLE
        k32.Process32FirstW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32FirstW.restype = wintypes.BOOL
        k32.Process32NextW.argtypes = [wintypes.HANDLE, ctypes.POINTER(PROCESSENTRY32W)]
        k32.Process32NextW.restype = wintypes.BOOL
        k32.CloseHandle.argtypes = [wintypes.HANDLE]
        k32.CloseHandle.restype = wintypes.BOOL

        invalid_handle = wintypes.HANDLE(-1).value
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if snap and snap != invalid_handle:
            try:
                pe = PROCESSENTRY32W()
                pe.dwSize = ctypes.sizeof(PROCESSENTRY32W)
                if k32.Process32FirstW(snap, ctypes.byref(pe)):
                    while True:
                        mapping[int(pe.th32ProcessID)] = pe.szExeFile
                        if not k32.Process32NextW(snap, ctypes.byref(pe)):
                            break
            finally:
                k32.CloseHandle(snap)
    except Exception:
        pass
    return mapping


def _resolve_win_process_info(pid: int, snap_names: dict[int, str] | None = None) -> tuple[str, str, str]:
    """Returns (friendly_name, exe_name, tag) for a Windows PID."""
    exe_path = ""
    if sys.platform == "win32":
        try:
            import ctypes
            from ctypes import wintypes
            k32 = ctypes.WinDLL("kernel32", use_last_error=True)
            k32.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
            k32.OpenProcess.restype = wintypes.HANDLE
            k32.QueryFullProcessImageNameW.argtypes = [wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)]
            k32.QueryFullProcessImageNameW.restype = wintypes.BOOL
            k32.CloseHandle.argtypes = [wintypes.HANDLE]
            h = k32.OpenProcess(0x1000, False, pid)
            if h:
                try:
                    sz = wintypes.DWORD(520)
                    buf = ctypes.create_unicode_buffer(520)
                    if k32.QueryFullProcessImageNameW(h, 0, buf, ctypes.byref(sz)):
                        exe_path = buf.value
                finally:
                    k32.CloseHandle(h)
        except Exception:
            pass

    exe_name = os.path.basename(exe_path) if exe_path else ((snap_names or {}).get(pid) or f"pid_{pid}")
    low_exe = exe_name.lower()
    low_path = exe_path.lower()

    if low_exe == "dwm.exe":
        return "Desktop Window Manager", exe_name, "DWM"
    if low_exe in ("python.exe", "pythonw.exe"):
        if "comfy" in low_path:
            return "ComfyUI (Python)", exe_name, "PY"
        return "Python", exe_name, "PY"
    if low_exe == "photoshop.exe":
        ym = re.search(r"photoshop\s+(20\d{2})", low_path)
        return (f"Adobe Photoshop {ym.group(1)}" if ym else "Adobe Photoshop"), exe_name, "Ps"
    if low_exe == "illustrator.exe":
        ym = re.search(r"illustrator\s+(20\d{2})", low_path)
        return (f"Adobe Illustrator {ym.group(1)}" if ym else "Adobe Illustrator"), exe_name, "Ai"
    if low_exe == "afterfx.exe":
        return "Adobe After Effects", exe_name, "Ae"
    if low_exe == "adobe premiere pro.exe":
        return "Adobe Premiere Pro", exe_name, "Pr"
    if low_exe == "max.exe":
        return "Max", exe_name, "MAX"
    if "lm studio" in low_exe or "lmstudio" in low_path:
        return "LM Studio", exe_name, "LM"
    if "llama-server" in low_exe:
        return "llama-server (LLM)", exe_name, "LLM"
    if "ollama" in low_exe:
        return "Ollama (LLM)", exe_name, "OL"
    if low_exe == "chrome.exe":
        return "Google Chrome", exe_name, "CHR"
    if low_exe == "msedge.exe":
        return "Microsoft Edge", exe_name, "EDG"
    if low_exe == "firefox.exe":
        return "Firefox", exe_name, "FF"
    if low_exe == "explorer.exe":
        return "Windows Explorer", exe_name, "EXP"
    if "antigravity" in low_exe:
        return "Antigravity IDE", exe_name, "AG"
    if low_exe == "telegram.exe":
        return "Telegram", exe_name, "TG"

    stem = os.path.splitext(exe_name)[0] if "." in exe_name else exe_name
    friendly = stem.replace("_", " ").strip() or f"PID {pid}"
    if friendly.islower():
        friendly = friendly.capitalize()
    tag = re.sub(r"[^A-Za-z0-9]", "", stem)[:3].upper() or "APP"
    return friendly, exe_name, tag


def _sample_win_vram_processes(total_bytes: int) -> list[dict]:
    if sys.platform != "win32":
        return []
    import ctypes
    from ctypes import wintypes

    class PDH_FMT_COUNTERVALUE_ITEM_W(ctypes.Structure):
        _fields_ = [
            ("szName", wintypes.LPCWSTR),
            ("CStatus", wintypes.DWORD),
            ("pad", wintypes.DWORD),
            ("largeValue", ctypes.c_int64),
        ]

    with _VRAM_PDH_LOCK:
        pdh = None
        try:
            pdh = ctypes.WinDLL("pdh")
            pdh.PdhOpenQueryW.argtypes = [wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhOpenQueryW.restype = wintypes.LONG
            pdh.PdhAddEnglishCounterW.argtypes = [wintypes.HANDLE, wintypes.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wintypes.HANDLE)]
            pdh.PdhAddEnglishCounterW.restype = wintypes.LONG
            pdh.PdhCollectQueryData.argtypes = [wintypes.HANDLE]
            pdh.PdhCollectQueryData.restype = wintypes.LONG
            pdh.PdhGetFormattedCounterArrayW.argtypes = [
                wintypes.HANDLE,
                wintypes.DWORD,
                ctypes.POINTER(wintypes.DWORD),
                ctypes.POINTER(wintypes.DWORD),
                ctypes.c_void_p,
            ]
            pdh.PdhGetFormattedCounterArrayW.restype = wintypes.LONG
            pdh.PdhCloseQuery.argtypes = [wintypes.HANDLE]
            pdh.PdhCloseQuery.restype = wintypes.LONG

            if not _VRAM_PDH_STATE["query"]:
                hq = wintypes.HANDLE()
                hc = wintypes.HANDLE()
                if pdh.PdhOpenQueryW(None, 0, ctypes.byref(hq)) != 0:
                    return []
                if pdh.PdhAddEnglishCounterW(hq, r"\GPU Process Memory(*)\Dedicated Usage", 0, ctypes.byref(hc)) != 0:
                    pdh.PdhCloseQuery(hq)
                    return []
                _VRAM_PDH_STATE["query"] = hq
                _VRAM_PDH_STATE["counter"] = hc

            hq = _VRAM_PDH_STATE["query"]
            hc = _VRAM_PDH_STATE["counter"]
            if pdh.PdhCollectQueryData(hq) != 0:
                pdh.PdhCloseQuery(hq)
                _VRAM_PDH_STATE["query"] = None
                _VRAM_PDH_STATE["counter"] = None
                return []

            buf_size = wintypes.DWORD(0)
            item_count = wintypes.DWORD(0)
            pdh.PdhGetFormattedCounterArrayW(hc, 0x00000400, ctypes.byref(buf_size), ctypes.byref(item_count), None)
            if buf_size.value == 0 or item_count.value == 0:
                return []
            buf = ctypes.create_string_buffer(buf_size.value)
            if pdh.PdhGetFormattedCounterArrayW(hc, 0x00000400, ctypes.byref(buf_size), ctypes.byref(item_count), ctypes.cast(buf, ctypes.c_void_p)) != 0:
                return []

            items = (PDH_FMT_COUNTERVALUE_ITEM_W * item_count.value).from_buffer(buf)
            pid_map: dict[int, int] = {}
            for i in range(item_count.value):
                name = items[i].szName or ""
                val = int(items[i].largeValue)
                if val <= 0:
                    continue
                idx = name.lower().find("pid_")
                if idx >= 0:
                    end = name.find("_", idx + 4)
                    if end > idx + 4:
                        try:
                            pid = int(name[idx + 4 : end])
                            if pid > 0:
                                pid_map[pid] = pid_map.get(pid, 0) + val
                        except ValueError:
                            pass

            out = []
            snap_names = _snapshot_win_pid_names()
            for pid, vbytes in sorted(pid_map.items(), key=lambda kv: kv[1], reverse=True):
                if vbytes < 10 * 1024 * 1024:
                    continue
                friendly, exe_name, tag = _resolve_win_process_info(pid, snap_names)
                pct = round((vbytes * 100.0 / total_bytes), 1) if total_bytes > 0 else 0.0
                out.append({
                    "pid": pid,
                    "name": friendly,
                    "exe": exe_name,
                    "tag": tag,
                    "vram_bytes": vbytes,
                    "vram_percent": pct,
                    "vram_formatted": _format_vram_size(vbytes),
                })
                if len(out) >= 5:
                    break
            return out
        except Exception:
            old_hq = _VRAM_PDH_STATE.get("query")
            if pdh is not None and old_hq:
                try:
                    pdh.PdhCloseQuery(old_hq)
                except Exception:
                    pass
            _VRAM_PDH_STATE["query"] = None
            _VRAM_PDH_STATE["counter"] = None
            return []


def _collect_vram_stats_sync() -> dict:
    now = time.monotonic()
    if _VRAM_GPU_CACHE["data"] is not None and (now - _VRAM_GPU_CACHE["ts"]) < 1.2:
        return _VRAM_GPU_CACHE["data"]

    gpu_name = "GPU"
    total_bytes = 0
    used_bytes = 0
    gpu_load = 0.0

    # 1. Try nvidia-smi for real system-wide GPU VRAM & utilization
    try:
        kwargs = {"capture_output": True, "text": True, "timeout": 2}
        if sys.platform == "win32":
            kwargs["creationflags"] = 0x08000000
        res = subprocess.run(
            ["nvidia-smi", "--query-gpu=name,memory.total,memory.used,utilization.gpu", "--format=csv,noheader,nounits"],
            **kwargs,
        )
        if res.returncode == 0 and res.stdout.strip():
            first_line = res.stdout.strip().splitlines()[0]
            parts = [p.strip() for p in first_line.split(",")]
            if len(parts) >= 4:
                gpu_name = parts[0]
                total_bytes = int(float(parts[1]) * 1024 * 1024)
                used_bytes = int(float(parts[2]) * 1024 * 1024)
                gpu_load = float(parts[3])
    except Exception:
        pass

    # 2. Fallback to PyTorch CUDA stats if nvidia-smi unavailable
    if total_bytes <= 0:
        try:
            import torch
            if torch.cuda.is_available():
                free_b, tot_b = torch.cuda.mem_get_info(0)
                gpu_name = torch.cuda.get_device_name(0)
                total_bytes = int(tot_b)
                used_bytes = int(max(0, tot_b - free_b))
        except Exception:
            pass

    vram_pct = round((used_bytes * 100.0 / total_bytes), 1) if total_bytes > 0 else 0.0
    procs = _sample_win_vram_processes(total_bytes)

    payload = {
        "gpu_name": gpu_name,
        "vram_type": _detect_vram_type(gpu_name),
        "vram_total_bytes": total_bytes,
        "vram_used_bytes": used_bytes,
        "vram_percent": vram_pct,
        "gpu_load": round(gpu_load, 1),
        "processes": procs,
    }
    _VRAM_GPU_CACHE["ts"] = now
    _VRAM_GPU_CACHE["data"] = payload
    return payload


@PromptServer.instance.routes.get("/phcus/vram_stats")
async def vram_stats_handler(request):
    try:
        data = await asyncio.to_thread(_collect_vram_stats_sync)
        return web.json_response(data, headers={"Access-Control-Allow-Origin": "*"})
    except Exception as exc:
        return web.json_response({"error": str(exc), "processes": []}, status=500, headers={"Access-Control-Allow-Origin": "*"})


_OPEN_WF_LOCK = threading.Lock()
_OPEN_WF_STORE: dict[str, dict] = {}
_OPEN_WF_LAST_ID: str = ""
_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Methods": "GET, POST, OPTIONS",
    "Access-Control-Allow-Headers": "Content-Type",
}


def _resolve_server_workflow_json(rel_path: str, workflow_path: str):
    """Best-effort read of workflow JSON on the ComfyUI server if client did not inline it."""
    candidates: list[Path] = []
    if rel_path:
        clean_rel = rel_path.replace("\\", "/").lstrip("/")
        if clean_rel.startswith("workflows/"):
            clean_rel = clean_rel[len("workflows/"):]
        if ".." not in clean_rel.split("/"):
            try:
                user_dir = Path(folder_paths.get_user_directory()).resolve()
                wf_root = (user_dir / "default" / "workflows").resolve()
                cand = (wf_root / clean_rel).resolve()
                if wf_root in cand.parents and cand.suffix.lower() == ".json":
                    candidates.append(cand)
            except Exception:
                pass
    if workflow_path:
        try:
            wp = Path(workflow_path).resolve()
            if wp.suffix.lower() == ".json" and wp.is_file():
                candidates.append(wp)
        except Exception:
            pass
    for c in candidates:
        try:
            if c.is_file():
                return json.loads(c.read_text(encoding="utf-8"))
        except Exception:
            continue
    return None


@PromptServer.instance.routes.options("/phcus/open_workflow")
async def open_workflow_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/open_workflow")
async def open_workflow_post_handler(request):
    global _OPEN_WF_LAST_ID
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=_CORS_HEADERS)

    req_id = _sanitize_client_id(body.get("reqId") or "") or uuid.uuid4().hex[:12]
    rel_path = str(body.get("relPath") or "").replace("\\", "/").lstrip("/")
    if rel_path.startswith("workflows/"):
        rel_path = rel_path[len("workflows/"):]
    wf_name = str(body.get("workflowName") or os.path.basename(rel_path) or "Workflow.json")
    wf_path = str(body.get("workflowPath") or "")
    wf_json = body.get("workflow")

    if not isinstance(wf_json, dict):
        wf_json = await asyncio.to_thread(_resolve_server_workflow_json, rel_path, wf_path)

    entry = {
        "reqId": req_id,
        "relPath": rel_path,
        "workflowName": wf_name,
        "workflow": wf_json if isinstance(wf_json, dict) else None,
        "ts": time.time(),
    }

    with _OPEN_WF_LOCK:
        now = time.time()
        expired = [k for k, v in _OPEN_WF_STORE.items() if now - v.get("ts", 0) > 600]
        for k in expired:
            _OPEN_WF_STORE.pop(k, None)
        if len(_OPEN_WF_STORE) >= 16:
            oldest_key = min(_OPEN_WF_STORE, key=lambda k: _OPEN_WF_STORE[k].get("ts", 0))
            _OPEN_WF_STORE.pop(oldest_key, None)
        _OPEN_WF_STORE[req_id] = entry
        _OPEN_WF_LAST_ID = req_id

    print(f"[PH-CU-S] Prepared workflow for UI open: {rel_path or wf_name} (id={req_id})")
    if body.get("broadcast") and _bridge._ui_clients:
        await _bridge.broadcast(_bridge._ui_clients[:1], "openWorkflow", entry)

    return web.json_response(
        {"ok": True, "reqId": req_id, "uiClients": len(_bridge._ui_clients)},
        headers=_CORS_HEADERS,
    )


@PromptServer.instance.routes.get("/phcus/open_workflow")
async def open_workflow_get_handler(request):
    req_id = _sanitize_client_id(request.rel_url.query.get("id") or "")
    with _OPEN_WF_LOCK:
        target_id = req_id or _OPEN_WF_LAST_ID
        entry = _OPEN_WF_STORE.get(target_id) if target_id else None
    if not entry:
        return web.json_response({"ok": False, "error": "not found"}, status=404, headers=_CORS_HEADERS)
    return web.json_response({"ok": True, **entry}, headers=_CORS_HEADERS)
