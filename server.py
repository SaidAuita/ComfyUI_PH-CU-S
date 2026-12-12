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


def _read_os_clipboard_sync(mode: str = "import") -> dict:
    """Reads OS clipboard (files, raw PNG stream, bitmap screenshot, or text) safely via temp UTF-8 files."""
    import tempfile
    import shutil

    max_file_bytes = 35 * 1024 * 1024
    allowed_exts = (
        {".png", ".jpg", ".jpeg", ".webp", ".bmp"}
        if mode == "image"
        else {".png", ".json"}
    )
    tmp_dir = tempfile.mkdtemp(prefix="phcus_clip_")
    try:
        files_json = os.path.join(tmp_dir, "files.json")
        raw_png = os.path.join(tmp_dir, "raw.png")
        img_png = os.path.join(tmp_dir, "img.png")
        txt_file = os.path.join(tmp_dir, "text.txt")

        if sys.platform == "win32":
            ps_script = (
                "Add-Type -AssemblyName System.Windows.Forms; "
                "Add-Type -AssemblyName System.Drawing; "
                "$utf8 = New-Object System.Text.UTF8Encoding $false; "
                "if ([System.Windows.Forms.Clipboard]::ContainsFileDropList()) { "
                "  $list = @([System.Windows.Forms.Clipboard]::GetFileDropList()); "
                "  [System.IO.File]::WriteAllText($env:PHCUS_F, ($list | ConvertTo-Json -Compress), $utf8); "
                "  exit 0 "
                "}; "
                "if ([System.Windows.Forms.Clipboard]::ContainsData('PNG')) { "
                "  $ms = [System.Windows.Forms.Clipboard]::GetData('PNG'); "
                "  if ($ms -is [System.IO.Stream]) { "
                "    $fsOut = [System.IO.File]::Create($env:PHCUS_P); "
                "    $ms.CopyTo($fsOut); $fsOut.Close(); exit 0 "
                "  } "
                "}; "
                "if ([System.Windows.Forms.Clipboard]::ContainsImage()) { "
                "  $img = [System.Windows.Forms.Clipboard]::GetImage(); "
                "  if ($img -ne $null) { "
                "    $img.Save($env:PHCUS_I, [System.Drawing.Imaging.ImageFormat]::Png); "
                "    $img.Dispose(); exit 0 "
                "  } "
                "}; "
                "if ([System.Windows.Forms.Clipboard]::ContainsText()) { "
                "  [System.IO.File]::WriteAllText($env:PHCUS_T, [System.Windows.Forms.Clipboard]::GetText(), $utf8); "
                "  exit 0 "
                "}; "
                "exit 1"
            )
            env = dict(os.environ)
            env["PHCUS_F"] = files_json
            env["PHCUS_P"] = raw_png
            env["PHCUS_I"] = img_png
            env["PHCUS_T"] = txt_file
            creation_flags = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
            subprocess.run(
                ["powershell", "-NoProfile", "-Sta", "-Command", ps_script],
                env=env,
                timeout=8,
                capture_output=True,
                creationflags=creation_flags,
            )
        elif sys.platform == "darwin":
            env = dict(os.environ)
            env["PHCUS_P"] = raw_png
            subprocess.run(
                [
                    "osascript",
                    "-e", "try",
                    "-e", "set pngData to the clipboard as «class PNGf»",
                    "-e", 'set fRef to open for access POSIX file (system attribute "PHCUS_P") with write permission',
                    "-e", "set eof fRef to 0",
                    "-e", "write pngData to fRef",
                    "-e", "close access fRef",
                    "-e", "end try",
                ],
                env=env,
                timeout=6,
                capture_output=True,
            )
            if not os.path.exists(raw_png) and mode != "image":
                res_txt = subprocess.run(["pbpaste"], timeout=4, capture_output=True)
                if res_txt.returncode == 0 and res_txt.stdout:
                    with open(txt_file, "wb") as fh:
                        fh.write(res_txt.stdout)

        if os.path.exists(files_json):
            try:
                raw_list = json.loads(Path(files_json).read_text(encoding="utf-8").strip() or "[]")
            except Exception:
                raw_list = []
            if isinstance(raw_list, str):
                raw_list = [raw_list]
            out_files = []
            for fp in (raw_list or [])[:20]:
                if not fp or not os.path.isfile(fp):
                    continue
                ext = os.path.splitext(fp)[1].lower()
                if ext not in allowed_exts:
                    continue
                try:
                    sz = os.path.getsize(fp)
                    if sz <= 0 or sz > max_file_bytes:
                        continue
                    data = Path(fp).read_bytes()
                    out_files.append({
                        "name": os.path.basename(fp),
                        "ext": ext.lstrip("."),
                        "b64": base64.b64encode(data).decode("ascii"),
                    })
                except Exception:
                    continue
            if out_files:
                return {"ok": True, "kind": "files", "files": out_files}
            return {"ok": True, "kind": "empty"}

        if os.path.exists(raw_png) and os.path.getsize(raw_png) > 24:
            data = Path(raw_png).read_bytes()
            if len(data) <= max_file_bytes:
                return {"ok": True, "kind": "png", "ext": "png", "b64": base64.b64encode(data).decode("ascii")}

        if os.path.exists(img_png) and os.path.getsize(img_png) > 24:
            data = Path(img_png).read_bytes()
            if len(data) <= max_file_bytes:
                return {"ok": True, "kind": "image", "ext": "png", "b64": base64.b64encode(data).decode("ascii")}

        if os.path.exists(txt_file):
            txt = Path(txt_file).read_text(encoding="utf-8", errors="replace")
            if txt.strip():
                return {"ok": True, "kind": "text", "text": txt}

        return {"ok": True, "kind": "empty"}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
    finally:
        shutil.rmtree(tmp_dir, ignore_errors=True)


@PromptServer.instance.routes.options("/phcus/clipboard")
async def clipboard_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.get("/phcus/clipboard")
async def clipboard_get_handler(request):
    mode = str(request.rel_url.query.get("mode") or "import").strip().lower()
    if mode not in ("import", "image"):
        mode = "import"
    result = await asyncio.to_thread(_read_os_clipboard_sync, mode)
    return web.json_response(result, headers=_CORS_HEADERS)


@PromptServer.instance.routes.options("/phcus/fs_delete")
async def fs_delete_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/fs_delete")
async def fs_delete_post_handler(request):
    """Fallback local file removal for UXP workflow trash/rename operations (scoped strictly to workflow JSON/images)."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=_CORS_HEADERS)
    raw_path = str((body or {}).get("path") or "").strip()
    if not raw_path:
        return web.json_response({"ok": False, "error": "missing path"}, status=400, headers=_CORS_HEADERS)
    try:
        target = Path(raw_path).resolve()
        ext = target.suffix.lower()
        norm_parts = [p.lower() for p in target.parts]
        allowed_ext = ext in {".json", ".png", ".jpg", ".jpeg", ".webp", ".bmp"}
        allowed_scope = ("workflows" in norm_parts) or ("photoshop" in norm_parts) or ("modellibrary" in norm_parts)
        if not (allowed_ext and allowed_scope):
            return web.json_response({"ok": False, "error": "path outside workflow scope"}, status=403, headers=_CORS_HEADERS)
        if target.is_file():
            os.remove(target)
        return web.json_response({"ok": not target.exists()}, headers=_CORS_HEADERS)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500, headers=_CORS_HEADERS)


@PromptServer.instance.routes.options("/phcus/fs_stat")
async def fs_stat_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/fs_stat")
async def fs_stat_post_handler(request):
    """Batch mtime lookup for workflow JSON files on disk (used by UXP Model Library)."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=_CORS_HEADERS)
    raw_paths = (body or {}).get("paths")
    if not isinstance(raw_paths, list):
        return web.json_response({"ok": False, "error": "paths list required"}, status=400, headers=_CORS_HEADERS)

    def _collect_stats(paths_list):
        out = {}
        for rp in paths_list[:500]:
            s = str(rp or "").strip()
            if not s:
                continue
            try:
                target = Path(s).resolve()
                ext = target.suffix.lower()
                norm_parts = [p.lower() for p in target.parts]
                if ext in {".json", ".png", ".jpg", ".jpeg", ".webp"} and (
                    ("workflows" in norm_parts) or ("photoshop" in norm_parts) or ("modellibrary" in norm_parts)
                ):
                    if target.is_file():
                        st = os.stat(target)
                        out[s] = int(round(st.st_mtime * 1000))
            except Exception:
                continue
        return out

    stats_map = await asyncio.to_thread(_collect_stats, raw_paths)
    return web.json_response({"ok": True, "stats": stats_map}, headers=_CORS_HEADERS)


@PromptServer.instance.routes.options("/phcus/fs_rmdir")
async def fs_rmdir_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/fs_rmdir")
async def fs_rmdir_post_handler(request):
    """Remove empty workflow subfolders (bottom-up) after physical folder rename/move/delete in UXP."""
    try:
        body = await request.json()
    except Exception:
        return web.json_response({"ok": False, "error": "invalid json"}, status=400, headers=_CORS_HEADERS)
    raw_path = str((body or {}).get("path") or "").strip()
    if not raw_path:
        return web.json_response({"ok": False, "error": "missing path"}, status=400, headers=_CORS_HEADERS)
    try:
        target = Path(raw_path).resolve()
        norm_parts = [p.lower() for p in target.parts]
        protected_leaves = {"workflows", "photoshop", "base", "canvas", "txt-img", "zoom", "unconnected", "workflow_images", "_trash"}
        if ("workflows" not in norm_parts and "photoshop" not in norm_parts) or (target.name.lower() in protected_leaves):
            return web.json_response({"ok": False, "error": "protected or out-of-scope directory"}, status=403, headers=_CORS_HEADERS)
        if target.is_dir():
            for root, dirs, files in os.walk(target, topdown=False):
                rp = Path(root)
                if not any(rp.iterdir()):
                    os.rmdir(rp)
        return web.json_response({"ok": not target.exists()}, headers=_CORS_HEADERS)
    except Exception as exc:
        return web.json_response({"ok": False, "error": str(exc)}, status=500, headers=_CORS_HEADERS)


def _discover_local_llm_models_sync(provider: str, custom_dir: str = "") -> dict:
    """Safely reads LM Studio (~/.lmstudio/settings.json) and Ollama (OLLAMA_MODELS env/registry) relocated model folders."""
    prov = (provider or "lms").strip().lower()
    home = Path.home()
    models: list[str] = []
    resolved_dir = ""
    source = "default"

    if prov == "ollama":
        cand_dir = (custom_dir or "").strip()
        if cand_dir and os.path.isdir(cand_dir):
            resolved_dir = cand_dir
            source = "custom"
        if not resolved_dir:
            env_dir = (os.environ.get("OLLAMA_MODELS") or "").strip()
            if env_dir and os.path.isdir(env_dir):
                resolved_dir = env_dir
                source = "config"
        if not resolved_dir and sys.platform == "win32":
            try:
                import winreg
                for hive, subkey in (
                    (winreg.HKEY_CURRENT_USER, r"Environment"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                ):
                    try:
                        with winreg.OpenKey(hive, subkey) as k:
                            val, _ = winreg.QueryValueEx(k, "OLLAMA_MODELS")
                            val_s = os.path.expandvars(str(val or "").strip())
                            if val_s and os.path.isdir(val_s):
                                resolved_dir = val_s
                                source = "config"
                                break
                    except OSError:
                        continue
            except Exception:
                pass
        if not resolved_dir:
            def_ol = home / ".ollama" / "models"
            resolved_dir = str(def_ol)
            source = "default"

        root_p = Path(resolved_dir)
        man_root = root_p / "manifests"
        if not man_root.is_dir() and (root_p / "models" / "manifests").is_dir():
            man_root = root_p / "models" / "manifests"
        if man_root.is_dir():
            for dirpath, _, filenames in os.walk(man_root):
                for fn in filenames:
                    if fn.startswith("."):
                        continue
                    rel_parts = Path(dirpath).relative_to(man_root).parts + (fn,)
                    if len(rel_parts) >= 3:
                        org = rel_parts[-3]
                        name = rel_parts[-2]
                        tag = rel_parts[-1]
                        mid = f"{name}:{tag}" if org.lower() == "library" else f"{org}/{name}:{tag}"
                        if mid not in models:
                            models.append(mid)
                    elif len(rel_parts) == 2:
                        mid = f"{rel_parts[0]}:{rel_parts[1]}"
                        if mid not in models:
                            models.append(mid)
    else:
        cand_dir = (custom_dir or "").strip()
        if cand_dir and os.path.isdir(cand_dir):
            resolved_dir = cand_dir
            source = "custom"
        if not resolved_dir:
            settings_p = home / ".lmstudio" / "settings.json"
            if settings_p.is_file():
                try:
                    st_data = json.loads(settings_p.read_text(encoding="utf-8", errors="replace"))
                    for key in ("downloadsFolder", "modelsDirectory", "modelsPath"):
                        v = str((st_data or {}).get(key) or "").strip()
                        if v and os.path.isdir(v):
                            resolved_dir = v
                            source = "config"
                            break
                except Exception:
                    pass
        if not resolved_dir:
            def_lms = home / ".lmstudio" / "models"
            resolved_dir = str(def_lms)
            source = "default"

        root_p = Path(resolved_dir)
        if root_p.is_dir():
            for dirpath, _, filenames in os.walk(root_p):
                for fn in filenames:
                    low = fn.lower()
                    if not low.endswith(".gguf"):
                        continue
                    if low.startswith("mmproj-") or low.startswith("mtp-") or "embed" in low:
                        continue
                    full_f = Path(dirpath) / fn
                    try:
                        rel_id = full_f.relative_to(root_p).as_posix()
                    except ValueError:
                        rel_id = fn
                    if rel_id not in models:
                        models.append(rel_id)

    models.sort(key=lambda m: (1 if "embed" in m.lower() else 0, m.lower()))
    return {"ok": True, "provider": prov, "models": models, "models_dir": resolved_dir, "source": source}


@PromptServer.instance.routes.options("/phcus/llm_models")
async def llm_models_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.get("/phcus/llm_models")
async def llm_models_get_handler(request):
    provider = str(request.rel_url.query.get("provider") or "lms").strip().lower()
    custom_dir = str(request.rel_url.query.get("custom_dir") or "").strip()
    result = await asyncio.to_thread(_discover_local_llm_models_sync, provider, custom_dir)
    return web.json_response(result, headers=_CORS_HEADERS)


def _fetch_live_llm_models_local(provider: str, port: int, timeout: float = 1.5) -> tuple[bool, list[str]]:
    import urllib.request
    prov = (provider or "lms").strip().lower()
    url = f"http://127.0.0.1:{port}/api/tags" if prov == "ollama" else f"http://127.0.0.1:{port}/v1/models"
    try:
        req = urllib.request.Request(url, method="GET")
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            if resp.status != 200:
                return False, []
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            out: list[str] = []
            if prov == "ollama" and isinstance(data.get("models"), list):
                for m in data["models"]:
                    nm = str((m or {}).get("name") or "").strip()
                    if nm and nm not in out:
                        out.append(nm)
            elif isinstance(data.get("data"), list):
                for m in data["data"]:
                    mid = str((m or {}).get("id") or "").strip()
                    if mid and mid not in out:
                        out.append(mid)
            out.sort(key=lambda s: (1 if "embed" in s.lower() else 0, s.lower()))
            return True, out
    except Exception:
        return False, []


def _ensure_local_llm_server_sync(provider: str, port: int = 0) -> dict:
    import shutil
    prov = (provider or "lms").strip().lower()
    use_port = int(port or (11434 if prov == "ollama" else 1234))
    ok, live = _fetch_live_llm_models_local(prov, use_port, timeout=1.2)
    if ok:
        return {"ok": True, "already_running": True, "provider": prov, "port": use_port, "models": live}

    creation_flags = 0x08000000 if sys.platform == "win32" else 0
    if prov == "ollama":
        ollama_bin = shutil.which("ollama")
        if not ollama_bin and sys.platform == "win32":
            cand = Path(os.environ.get("LOCALAPPDATA", "")) / "Programs" / "Ollama" / "ollama.exe"
            if cand.is_file():
                ollama_bin = str(cand)
        if not ollama_bin:
            return {"ok": False, "error": "ollama executable not found", "provider": prov, "port": use_port}
        env = os.environ.copy()
        if not env.get("OLLAMA_MODELS") and sys.platform == "win32":
            try:
                import winreg
                for hive, subkey in (
                    (winreg.HKEY_CURRENT_USER, r"Environment"),
                    (winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                ):
                    try:
                        with winreg.OpenKey(hive, subkey) as k:
                            val, _ = winreg.QueryValueEx(k, "OLLAMA_MODELS")
                            val_s = os.path.expandvars(str(val or "").strip())
                            if val_s and os.path.isdir(val_s):
                                env["OLLAMA_MODELS"] = val_s
                                break
                    except OSError:
                        continue
            except Exception:
                pass
        try:
            detached = (0x00000008 | creation_flags) if sys.platform == "win32" else 0
            subprocess.Popen(
                [ollama_bin, "serve"],
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                creationflags=detached,
                close_fds=(sys.platform != "win32"),
            )
        except Exception as e:
            return {"ok": False, "error": f"Failed to start ollama: {e}", "provider": prov, "port": use_port}
        deadline = time.time() + 10.0
        while time.time() < deadline:
            time.sleep(0.5)
            ok2, live2 = _fetch_live_llm_models_local("ollama", use_port, timeout=1.2)
            if ok2:
                return {"ok": True, "started": True, "provider": prov, "port": use_port, "models": live2}
        return {"ok": False, "error": "Ollama server did not respond in time", "provider": prov, "port": use_port}

    lms_bin = shutil.which("lms")
    if not lms_bin:
        cand = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if sys.platform == "win32" else "lms")
        if cand.is_file():
            lms_bin = str(cand)
    if not lms_bin:
        return {"ok": False, "error": "lms CLI not found (start LM Studio Local Server manually)", "provider": prov, "port": use_port}
    try:
        subprocess.run(
            [lms_bin, "server", "start", "--port", str(use_port)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=25,
            creationflags=creation_flags,
        )
    except Exception as e:
        return {"ok": False, "error": f"lms server start failed: {e}", "provider": prov, "port": use_port}

    deadline = time.time() + 12.0
    while time.time() < deadline:
        ok2, live2 = _fetch_live_llm_models_local("lms", use_port, timeout=1.5)
        if ok2:
            return {"ok": True, "started": True, "provider": prov, "port": use_port, "models": live2}
        time.sleep(0.6)
    return {"ok": False, "error": "LM Studio server did not respond after start", "provider": prov, "port": use_port}


@PromptServer.instance.routes.options("/phcus/llm_ensure_server")
async def llm_ensure_server_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/llm_ensure_server")
async def llm_ensure_server_post_handler(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    provider = str((body or {}).get("provider") or "lms").strip().lower()
    try:
        port = int((body or {}).get("port") or 0)
    except Exception:
        port = 0
    result = await asyncio.to_thread(_ensure_local_llm_server_sync, provider, port)
    return web.json_response(result, headers=_CORS_HEADERS)


def _unload_local_llm_sync(provider: str = "all", port: int = 0, model: str = "") -> dict:
    import shutil
    import urllib.request
    prov = (provider or "all").strip().lower()
    creation_flags = 0x08000000 if sys.platform == "win32" else 0
    unloaded: list[str] = []
    errors: list[str] = []

    if prov in ("lms", "all"):
        lms_bin = shutil.which("lms")
        if not lms_bin:
            cand = Path.home() / ".lmstudio" / "bin" / ("lms.exe" if sys.platform == "win32" else "lms")
            if cand.is_file():
                lms_bin = str(cand)
        if lms_bin:
            try:
                proc = subprocess.run(
                    [lms_bin, "unload", "--all"],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    timeout=20,
                    creationflags=creation_flags,
                )
                if proc.returncode == 0:
                    unloaded.append("lms")
                else:
                    err_s = (proc.stderr or proc.stdout or b"").decode("utf-8", errors="replace").strip()
                    errors.append(f"lms: {err_s[:160]}")
            except Exception as e:
                errors.append(f"lms: {e}")

    if prov in ("ollama", "all"):
        ol_port = int(port or 11434)
        try:
            req = urllib.request.Request(f"http://127.0.0.1:{ol_port}/api/ps", method="GET")
            with urllib.request.urlopen(req, timeout=2.0) as resp:
                ps_data = json.loads(resp.read().decode("utf-8", errors="replace"))
                for m in (ps_data.get("models") or []):
                    nm = str((m or {}).get("name") or (m or {}).get("model") or "").strip()
                    if not nm:
                        continue
                    payload = json.dumps({"model": nm, "keep_alive": 0}).encode("utf-8")
                    u_req = urllib.request.Request(
                        f"http://127.0.0.1:{ol_port}/api/generate",
                        data=payload,
                        headers={"Content-Type": "application/json"},
                        method="POST",
                    )
                    with urllib.request.urlopen(u_req, timeout=3.0):
                        unloaded.append(f"ollama:{nm}")
        except Exception:
            pass
        if model and prov == "ollama":
            try:
                payload = json.dumps({"model": model, "keep_alive": 0}).encode("utf-8")
                u_req = urllib.request.Request(
                    f"http://127.0.0.1:{ol_port}/api/generate",
                    data=payload,
                    headers={"Content-Type": "application/json"},
                    method="POST",
                )
                with urllib.request.urlopen(u_req, timeout=3.0):
                    unloaded.append(f"ollama:{model}")
            except Exception:
                pass

    return {"ok": len(unloaded) > 0 or len(errors) == 0, "unloaded": unloaded, "errors": errors}


@PromptServer.instance.routes.options("/phcus/llm_unload")
async def llm_unload_options_handler(request):
    return web.Response(status=204, headers=_CORS_HEADERS)


@PromptServer.instance.routes.post("/phcus/llm_unload")
async def llm_unload_post_handler(request):
    try:
        body = await request.json()
    except Exception:
        body = {}
    provider = str((body or {}).get("provider") or "all").strip().lower()
    model = str((body or {}).get("model") or "").strip()
    try:
        port = int((body or {}).get("port") or 0)
    except Exception:
        port = 0
    result = await asyncio.to_thread(_unload_local_llm_sync, provider, port, model)
    return web.json_response(result, headers=_CORS_HEADERS)
