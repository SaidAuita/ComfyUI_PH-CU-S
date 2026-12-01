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


class BridgeServer:
    """Manages active WebSocket connections from Photoshop and the ComfyUI browser."""

    def __init__(self):
        self._sessions: dict[str, dict] = {}
        self._ps_clients:  list[str] = []
        self._ui_clients:  list[str] = []

    def register(self, client_id: str, ws, role: str):
        self._sessions[client_id] = {"ws": ws, "role": role}
        if role == "ps":
            self._ps_clients.append(client_id)
        elif role == "cm":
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
    def _write_binary(filename: str, data_b64: str, client_id: str = ""):
        suffix = f"_{client_id}" if client_id else ""
        dot = filename.rfind(".")
        if dot != -1:
            actual_name = filename[:dot] + suffix + filename[dot:]
        else:
            actual_name = filename + suffix
        (EXCHANGE_DIR / actual_name).write_bytes(base64.b64decode(data_b64))

    @staticmethod
    def _write_text(filename: str, text: str, client_id: str = ""):
        suffix = f"_{client_id}" if client_id else ""
        dot = filename.rfind(".")
        if dot != -1:
            actual_name = filename[:dot] + suffix + filename[dot:]
        else:
            actual_name = filename + suffix
        (EXCHANGE_DIR / actual_name).write_text(text, encoding="utf-8")

    async def handle_ps_message(self, payload: dict, client_id: str = ""):
        if "canvasBase64" in payload:
            self._write_binary("canvas.png", payload["canvasBase64"], client_id)
        if "maskBase64" in payload:
            self._write_binary("mask.png", payload["maskBase64"], client_id)
        if "prompt" in payload:
            self._write_text("prompt.txt", payload["prompt"], client_id)
            print(f"[PH-CU-S] prompt{f'_{client_id}' if client_id else ''} ← {payload['prompt'][:60]!r}")
        if "negative_prompt" in payload:
            self._write_text("negative.txt", payload["negative_prompt"], client_id)

        workflow_path = payload.get("workflowPath")
        if workflow_path:
            try:
                workflow_json = json.loads(Path(workflow_path).read_text(encoding="utf-8"))
                print(f"[PH-CU-S] workflow ← {workflow_path}")
                if payload.get("queue"):
                    print("[PH-CU-S] Queue trigger (with workflow load) →")
                    await self.broadcast(self._ui_clients, "loadAndQueue", workflow_json)
                else:
                    await self.broadcast(self._ui_clients, "loadWorkflow", workflow_json)
                return
            except Exception as exc:
                print(f"[PH-CU-S] Cannot load workflow '{workflow_path}': {exc}")

        if payload.get("queue"):
            print("[PH-CU-S] Queue trigger →")
            await self.broadcast(self._ui_clients, "queue", True)

    async def handle_cm_message(self, payload: dict):
        await self.broadcast(self._ps_clients, "", json.dumps(payload))


_bridge = BridgeServer()


@PromptServer.instance.routes.get("/phcus/ws")
async def ws_handler(request):
    ws = web.WebSocketResponse()
    await ws.prepare(request)

    client_id = request.query.get("clientId") or str(uuid.uuid4())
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
    filename = request.rel_url.query.get("filename")
    client_id = request.rel_url.query.get("client_id")
    if not filename:
        return web.Response(status=400, text="filename required")
    try:
        img_path = Path(folder_paths.get_temp_directory()) / filename
        encoded  = base64.b64encode(img_path.read_bytes()).decode()
        print(f"[PH-CU-S] Delivering result ({len(encoded)} bytes) to client_id={client_id}")
        if client_id:
            await _bridge.broadcast([client_id], "render", encoded)
        else:
            await _bridge.broadcast(_bridge._ps_clients, "render", encoded)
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
    if any(k in upper for k in ("VEGA 56", "VEGA 64", "RADEON VII", "TITAN V")):
        return "HBM2"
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
        snap = k32.CreateToolhelp32Snapshot(0x00000002, 0)  # TH32CS_SNAPPROCESS
        if snap and snap != wintypes.HANDLE(-1).value:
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
        try:
            pdh = ctypes.WinDLL("pdh")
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
            if pdh.PdhGetFormattedCounterArrayW(hc, 0x00000400, ctypes.byref(buf_size), ctypes.byref(item_count), buf) != 0:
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
