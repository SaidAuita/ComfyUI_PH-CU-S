import os
import re
import json
import random
import shutil
import threading
import time
import hashlib
import urllib.parse
import urllib.request
import struct
import zlib
from pathlib import Path
from io import BytesIO

import torch
import torch.nn.functional as F
import numpy as np
from PIL import Image, ImageOps
import folder_paths
from nodes import SaveImage

PLUGIN_ROOT  = Path(os.path.dirname(os.path.abspath(__file__)))
EXCHANGE_DIR = PLUGIN_ROOT / "exchange"

__version__ = "4.00.01"
print(f"[PH-CU-S] Custom node version {__version__} loaded.")


class _AnyType(str):
    """Wildcard socket type compatible with both modern ComfyUI IO.AnyType and legacy != checks."""
    def __ne__(self, __value: object) -> bool:
        return False


ANY_TYPE = _AnyType("*")

_DEBUG_CACHE = {"ts": 0.0, "enabled": False, "client_id": ""}
_MAX_DEBUG_LOG_BYTES = 2 * 1024 * 1024


def _sanitize_client_id(client_id: str) -> str:
    if not client_id:
        return ""
    return re.sub(r"[^a-zA-Z0-9_-]", "", str(client_id).strip())[:64]


def _is_debug_enabled(client_id: str = "") -> bool:
    cid = _sanitize_client_id(client_id)
    now = time.monotonic()
    if (now - _DEBUG_CACHE["ts"]) < 2.0 and _DEBUG_CACHE["client_id"] == cid:
        return _DEBUG_CACHE["enabled"]
    enabled = False
    candidates = []
    if cid:
        candidates.append(EXCHANGE_DIR / f"debug_nodes_{cid}.txt")
    candidates.append(EXCHANGE_DIR / "debug_nodes.txt")
    for p in candidates:
        if p.exists():
            try:
                val = p.read_text(encoding="utf-8").strip().lower()
                enabled = val in ("1", "true", "yes", "on", "+")
                break
            except OSError:
                pass
    _DEBUG_CACHE["ts"] = now
    _DEBUG_CACHE["enabled"] = enabled
    _DEBUG_CACHE["client_id"] = cid
    return enabled


def log_debug(msg, client_id: str = ""):
    if not _is_debug_enabled(client_id):
        return
    try:
        EXCHANGE_DIR.mkdir(parents=True, exist_ok=True)
        log_path = EXCHANGE_DIR / "debug_nodes.log"
        try:
            if log_path.exists() and log_path.stat().st_size > _MAX_DEBUG_LOG_BYTES:
                old_path = EXCHANGE_DIR / "debug_nodes.log.old"
                os.replace(log_path, old_path)
        except OSError:
            pass
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(f"[{time.strftime('%Y-%m-%d %H:%M:%S')}] {msg}\n")
    except Exception as e:
        print(f"Error writing to debug log: {e}")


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


def _atomic_write_text(dest: Path, text: str):
    _atomic_write_bytes(dest, str(text).encode("utf-8"))


def _atomic_copy2(src: Path, dest: Path):
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.parent / f".{dest.name}.tmp_{os.getpid()}_{threading.get_ident()}"
    try:
        shutil.copy2(src, tmp)
        os.replace(tmp, dest)
    except OSError:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        shutil.copy2(src, dest)


class FileWatcher:
    """Tracks file content changes via MD5 when explicit change detection is requested."""
    _cache: dict[str, str] = {}

    @classmethod
    def has_changed(cls, path: str) -> bool:
        try:
            with open(path, "rb") as fh:
                digest = hashlib.md5(fh.read()).hexdigest()
        except OSError:
            return True
        prev = cls._cache.get(path)
        cls._cache[path] = digest
        return prev != digest


def _read_text(path: Path, fallback: str = "") -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return fallback


def _read_int(path: Path, default: int = 0) -> int:
    raw = _read_text(path, "")
    if not raw:
        return default
    try:
        return int(float(raw))
    except (TypeError, ValueError):
        return default


def _read_float(path: Path, default: float = 0.0) -> float:
    raw = _read_text(path, "")
    if not raw:
        return default
    try:
        return float(raw)
    except (TypeError, ValueError):
        return default


def _read_exchange_params(client_id: str = "") -> tuple[dict, str]:
    """Reads universal programmable parameters from params[_client_id].json in EXCHANGE_DIR."""
    cid = _sanitize_client_id(client_id)
    suffix = f"_{cid}" if cid else ""
    p = EXCHANGE_DIR / f"params{suffix}.json"
    if not p.exists() and cid:
        p = EXCHANGE_DIR / "params.json"
    try:
        raw = p.read_text(encoding="utf-8").strip()
        if not raw:
            return {}, "{}"
        parsed = json.loads(raw)
        if isinstance(parsed, dict):
            return parsed, raw
        return {}, "{}"
    except Exception:
        return {}, "{}"


def _coerce_param_value(val, value_type: str = "auto"):
    """Converts a dynamic parameter value to the target Python type for ComfyUI sockets."""
    vt = (value_type or "auto").strip().lower()
    if vt == "string":
        return "" if val is None else str(val)
    if vt == "int":
        if isinstance(val, bool):
            return int(val)
        try:
            return int(float(val))
        except (TypeError, ValueError):
            return 0
    if vt == "float":
        if isinstance(val, bool):
            return float(int(val))
        try:
            return float(val)
        except (TypeError, ValueError):
            return 0.0
    if vt == "bool":
        if isinstance(val, bool):
            return val
        if isinstance(val, (int, float)):
            return val != 0
        s = str(val).strip().lower()
        return s in ("1", "true", "yes", "on")

    # auto
    if isinstance(val, (bool, int, float)):
        return val
    s = "" if val is None else str(val).strip()
    low = s.lower()
    if low in ("true", "false"):
        return low == "true"
    try:
        if s and all(c in "-0123456789" for c in s) and s.count("-") <= 1 and not s.endswith("-"):
            return int(s)
    except ValueError:
        pass
    try:
        if s and any(c.isdigit() for c in s):
            f = float(s)
            if f.is_integer() and "." not in s and "e" not in low:
                return int(f)
            return f
    except ValueError:
        pass
    return "" if val is None else str(val)


def _read_image(path: Path, retries: int = 3) -> Image.Image:
    last_exc = None
    for attempt in range(max(1, retries)):
        try:
            raw = path.read_bytes()
            if not raw:
                raise OSError("Empty image file")
            img = Image.open(BytesIO(raw))
            img.verify()
            reopened = Image.open(BytesIO(raw))
            reopened.load()
            return reopened
        except Exception as exc:
            last_exc = exc
            if attempt + 1 < retries and path.exists():
                time.sleep(0.1)
    print(f"[PH-CU-S] Cannot read {path.name}: {last_exc}")
    return Image.new("RGB", (256, 256), 0)


def _image_to_tensor(img: Image.Image):
    img = ImageOps.exif_transpose(img)
    if "A" in img.getbands():
        arr = np.array(img.convert("RGBA"), dtype=np.float32) / 255.0
    else:
        arr = np.array(img.convert("RGB"), dtype=np.float32) / 255.0
    return torch.from_numpy(arr)[None]


def _mask_to_tensor(img: Image.Image):
    img = ImageOps.exif_transpose(img)
    if "A" in img.getbands():
        bg = Image.new("RGBA", img.size, "BLACK")
        bg.paste(img, mask=img)
        grey = bg.convert("L")
    else:
        grey = img.convert("L")
    arr = np.array(grey, dtype=np.float32) / 255.0
    arr[arr <= 1.0 / 255.0] = 0.0
    return torch.from_numpy(arr)


def _load_extra_image(idx: int, client_id: str = "") -> torch.Tensor:
    cid = _sanitize_client_id(client_id)
    suffix = f"_{cid}" if cid else ""
    # 1. Search directly in EXCHANGE_DIR first (from 3.60.14)
    direct_path = EXCHANGE_DIR / f"extra_img_{idx}{suffix}.png"
    if direct_path.exists():
        print(f"[PH-CU-S] Images slot {idx}: found direct → {direct_path}")
        return _image_to_tensor(_read_image(direct_path))
    elif cid:
        direct_path_fallback = EXCHANGE_DIR / f"extra_img_{idx}.png"
        if direct_path_fallback.exists():
            print(f"[PH-CU-S] Images slot {idx}: found fallback direct → {direct_path_fallback}")
            return _image_to_tensor(_read_image(direct_path_fallback))

    # 2. Fallback to txt file
    txt_path = EXCHANGE_DIR / f"extra_img_{idx}{suffix}.txt"
    if not txt_path.exists() and cid:
        txt_path = EXCHANGE_DIR / f"extra_img_{idx}.txt"
    raw_path = _read_text(txt_path, "").strip()
    if not raw_path:
        print(f"[PH-CU-S] Images slot {idx}: empty")
        return torch.zeros(1, 1, 1, 3)

    # 3. Try raw path as absolute path
    img_path = Path(raw_path)
    if img_path.exists():
        print(f"[PH-CU-S] Images slot {idx}: found absolute → {img_path}")
        return _image_to_tensor(_read_image(img_path))

    # 4. Resolve path relative to exchange folder (from 3.60.11)
    base_name = os.path.basename(raw_path.replace("\\", "/"))
    exchange_fallback = EXCHANGE_DIR / base_name
    if exchange_fallback.exists():
        print(f"[PH-CU-S] Images slot {idx}: resolved via exchange → {exchange_fallback}")
        return _image_to_tensor(_read_image(exchange_fallback))

    # 5. Resolve relative paths if ComfyUI is launched via bat-files (from 3.60.13)
    comfy_root = PLUGIN_ROOT.parent.parent
    normalized_rel = raw_path.replace("\\", "/")
    if normalized_rel.startswith("ComfyUI/"):
        normalized_rel = normalized_rel[len("ComfyUI/"):]
    elif normalized_rel.startswith("/ComfyUI/"):
        normalized_rel = normalized_rel[len("/ComfyUI/"):]

    rel_path = comfy_root / normalized_rel
    if rel_path.exists():
        print(f"[PH-CU-S] Images slot {idx}: resolved relative to ComfyUI root → {rel_path}")
        return _image_to_tensor(_read_image(rel_path))

    if "custom_nodes/" in normalized_rel:
        custom_node_rel = normalized_rel.split("custom_nodes/", 1)[1]
        resolved_custom = PLUGIN_ROOT / custom_node_rel
        if resolved_custom.exists():
            print(f"[PH-CU-S] Images slot {idx}: resolved relative to custom_nodes → {resolved_custom}")
            return _image_to_tensor(_read_image(resolved_custom))

    print(f"[PH-CU-S] Images slot {idx}: not found → {raw_path}")
    return torch.zeros(1, 1, 1, 3)


class PHCUSInput:
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "client_id": ("STRING", {"default": ""})
            }
        }

    RETURN_TYPES  = ("IMAGE", "MASK", "STRING", "STRING", "INT", "INT", "INT", "INT", "FLOAT",
                     "IMAGE", "IMAGE", "IMAGE", "INT",
                     ANY_TYPE, ANY_TYPE, ANY_TYPE, ANY_TYPE, "STRING")
    RETURN_NAMES  = ("Canvas", "Mask", "Prompt", "Negative Prompt",
                     "Width", "Height", "Seed", "Custom Step", "CFG",
                     "Image 1", "Image 2", "Image 3", "Zoom",
                     "Param 1", "Param 2", "Param 3", "Param 4", "Params JSON")
    FUNCTION  = "execute"
    CATEGORY  = "🎨 PH-CU-S"

    def execute(self, client_id=""):
        cid = _sanitize_client_id(client_id)
        log_debug(f"execute() called with client_id={cid!r}", cid)
        ex = EXCHANGE_DIR
        suffix = f"_{cid}" if cid else ""

        canvas_path = ex / f"canvas{suffix}.png"
        for _ in range(5):
            if canvas_path.exists():
                break
            time.sleep(0.25)
        if not canvas_path.exists() and cid:
            fallback_canvas = ex / "canvas.png"
            if fallback_canvas.exists():
                canvas_path = fallback_canvas

        canvas_img = _read_image(canvas_path)
        w, h = canvas_img.size
        canvas_t = _image_to_tensor(canvas_img)

        mask_path = ex / f"mask{suffix}.png"
        if not mask_path.exists() and cid:
            mask_path = ex / "mask.png"
        if mask_path.exists():
            mask_t = _mask_to_tensor(_read_image(mask_path))
        else:
            mask_t = torch.zeros((h, w), dtype=torch.float32)

        prompt_path = ex / f"prompt{suffix}.txt"
        if not prompt_path.exists() and cid:
            prompt_path = ex / "prompt.txt"
        prompt   = _read_text(prompt_path)
        log_debug(f"execute() prompt path: {prompt_path.name}, content: {prompt!r}", cid)

        neg_path = ex / f"negative{suffix}.txt"
        if not neg_path.exists() and cid:
            neg_path = ex / "negative.txt"
        negative = _read_text(neg_path)
        log_debug(f"execute() negative path: {neg_path.name}, content: {negative!r}", cid)

        seed_fixed_path = ex / f"seed_fixed{suffix}.txt"
        if not seed_fixed_path.exists() and cid:
            seed_fixed_path = ex / "seed_fixed.txt"
        seed_fixed = _read_int(seed_fixed_path, 0)

        seed_in_path = ex / f"seed_in{suffix}.txt"
        if not seed_in_path.exists() and cid:
            seed_in_path = ex / "seed_in.txt"
        seed_val   = _read_int(seed_in_path, 0)

        if seed_fixed == 0:
            seed_val = random.randint(0, 2**32 - 1)
            print(f"[PH-CU-S] Random seed: {seed_val}")
        else:
            print(f"[PH-CU-S] Fixed seed: {seed_val}")
        log_debug(f"execute() seed_fixed={seed_fixed}, seed_val={seed_val}", cid)

        step_path = ex / f"step{suffix}.txt"
        if not step_path.exists() and cid:
            step_path = ex / "step.txt"
        custom_step = _read_int(step_path, 0)

        cfg_path = ex / f"cfg{suffix}.txt"
        if not cfg_path.exists() and cid:
            cfg_path = ex / "cfg.txt"
        cfg_val     = _read_float(cfg_path, 1.0)
        print(f"[PH-CU-S] Step={custom_step}  CFG={cfg_val}")

        zoom_path = ex / f"zoom_resolution{suffix}.txt"
        if not zoom_path.exists() and cid:
            zoom_path = ex / "zoom_resolution.txt"
        zoom_res = _read_int(zoom_path, 0)
        print(f"[PH-CU-S] Zoom={zoom_res}")

        params_dict, params_raw = _read_exchange_params(cid)

        def read_param_slot(slot_idx: int, fallback):
            key = f"p{slot_idx}"
            if key in params_dict and params_dict[key] is not None:
                return params_dict[key]
            txt_p = ex / f"param_{slot_idx}{suffix}.txt"
            if not txt_p.exists() and cid:
                txt_p = ex / f"param_{slot_idx}.txt"
            if txt_p.exists():
                return _coerce_param_value(_read_text(txt_p, ""), "auto")
            return fallback

        p1 = read_param_slot(1, "")
        p2 = read_param_slot(2, 0)
        p3 = read_param_slot(3, 0.0)
        p4 = read_param_slot(4, "")
        log_debug(f"execute() params: p1={p1!r}, p2={p2!r}, p3={p3!r}, p4={p4!r}", cid)

        return (canvas_t, mask_t.unsqueeze(0), prompt, negative,
                w, h, seed_val, custom_step, cfg_val,
                _load_extra_image(1, cid), _load_extra_image(2, cid), _load_extra_image(3, cid),
                zoom_res, p1, p2, p3, p4, params_raw)

    @classmethod
    def IS_CHANGED(cls, client_id=""):
        return float("NaN")


class PHCUSSaveSeed:
    """Writes the resolved seed to seed_result.txt and passes it downstream."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "seed": ("INT", {"default": 0, "min": 0, "max": 2**32 - 1}),
                "client_id": ("STRING", {"default": ""})
            }
        }

    RETURN_TYPES = ("INT",)
    RETURN_NAMES = ("seed",)
    FUNCTION     = "execute"
    CATEGORY     = "🎨 PH-CU-S"
    OUTPUT_NODE  = True

    def execute(self, seed: int, client_id=""):
        cid = _sanitize_client_id(client_id)
        suffix = f"_{cid}" if cid else ""
        dest = EXCHANGE_DIR / f"seed_result{suffix}.txt"
        try:
            _atomic_write_text(dest, str(seed))
            if suffix:
                try:
                    _atomic_write_text(EXCHANGE_DIR / "seed_result.txt", str(seed))
                except Exception:
                    pass
            print(f"[PH-CU-S] seed_result{suffix}.txt ← {seed}")
        except OSError as exc:
            print(f"[PH-CU-S] Cannot write seed_result.txt: {exc}")
        return (seed,)

    @classmethod
    def IS_CHANGED(cls, seed=0, client_id=""):
        return float("NaN")


def embed_png_dpi(file_path, dpi):
    try:
        p = Path(file_path)
        if not p.exists() or not dpi or dpi <= 0:
            return
        data = p.read_bytes()
        if len(data) < 33 or data[:8] != b'\x89PNG\r\n\x1a\n':
            return
        ppm = int(round(dpi / 0.0254))
        phys_data = struct.pack('>IIB', ppm, ppm, 1)
        phys_crc = zlib.crc32(b'pHYs' + phys_data) & 0xffffffff
        phys_chunk = struct.pack('>I', 9) + b'pHYs' + phys_data + struct.pack('>I', phys_crc)
        
        new_chunks = [data[:8]]
        pos = 8
        ihdr_found = False
        while pos < len(data):
            if pos + 8 > len(data):
                break
            length, = struct.unpack('>I', data[pos:pos+4])
            ctype = data[pos+4:pos+8]
            chunk = data[pos:pos+8+length+4]
            pos += 8 + length + 4
            if ctype == b'pHYs':
                continue
            new_chunks.append(chunk)
            if ctype == b'IHDR':
                new_chunks.append(phys_chunk)
                ihdr_found = True
        if ihdr_found:
            _atomic_write_bytes(p, b''.join(new_chunks))
    except Exception as exc:
        log_debug(f"embed_png_dpi error on {file_path}: {exc}")


class PHCUSOutput(SaveImage):

    def __init__(self):
        self.output_dir     = folder_paths.get_temp_directory()
        self.type           = "temp"
        self.prefix_append  = "_phcus_"
        self.compress_level = 4

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "output_image": ("IMAGE",),
                "client_id": ("STRING", {"default": ""})
            },
            "hidden":   {"prompt": "PROMPT", "extra_pnginfo": "EXTRA_PNGINFO"},
        }

    FUNCTION    = "execute"
    CATEGORY    = "🎨 PH-CU-S"
    OUTPUT_NODE = True

    def _signal_ready(self, filename: str, client_id=""):
        try:
            from . import server as _phcus_srv
            cid = _sanitize_client_id(client_id)
            if not _phcus_srv.has_ps_ws_listeners(cid):
                return "no_ws_listeners"
            from server import PromptServer
            port = PromptServer.instance.port
            q_fn = urllib.parse.quote(os.path.basename(filename), safe="")
            q_cid = urllib.parse.quote(cid, safe="")
            url  = f"http://127.0.0.1:{port}/phcus/renderdone?filename={q_fn}&client_id={q_cid}"
            with urllib.request.urlopen(urllib.request.Request(url), timeout=3) as resp:
                return resp.read().decode()
        except Exception as exc:
            print(f"[PH-CU-S] Signal failed: {exc}")

    def execute(self, output_image: torch.Tensor, client_id="",
                filename_prefix="PF_OUT", prompt=None, extra_pnginfo=None):
        cid = _sanitize_client_id(client_id)
        height = int(output_image.shape[1])
        width = int(output_image.shape[2])
        suffix = f"_{cid}" if cid else ""
        width_path = EXCHANGE_DIR / f"output_width{suffix}.txt"
        height_path = EXCHANGE_DIR / f"output_height{suffix}.txt"

        if width > 0 and height > 0:
            try:
                _atomic_write_text(width_path, str(width))
                _atomic_write_text(height_path, str(height))
                print(f"[PH-CU-S] output_width{suffix}.txt ← {width}")
                print(f"[PH-CU-S] output_height{suffix}.txt ← {height}")
            except OSError as exc:
                print(f"[PH-CU-S] Cannot write output dimensions: {exc}")
        else:
            for path in (width_path, height_path):
                if path.exists():
                    try:
                        path.unlink()
                    except OSError:
                        pass

        # Backup plan: Corner pixels clamp for transparent images
        # Controlled dynamically via exchange file (corner_pixels.txt)
        enable_corner_pixels = False
        corner_flag_file = EXCHANGE_DIR / f"corner_pixels{suffix}.txt"
        if not corner_flag_file.exists() and cid:
            corner_flag_file = EXCHANGE_DIR / "corner_pixels.txt"

        if corner_flag_file.exists():
            try:
                val = corner_flag_file.read_text(encoding="utf-8").strip().lower()
                enable_corner_pixels = val in ("1", "true", "on", "yes", "+")
            except Exception:
                pass

        if enable_corner_pixels and output_image.shape[-1] == 4:
            log_debug("PHCUSOutput.execute: applying backup corner pixels fix (min_alpha=1/255)")
            output_image = output_image.clone()
            min_alpha = 1.0 / 255.0
            output_image[:, 0, 0, 3] = torch.clamp(output_image[:, 0, 0, 3], min=min_alpha)
            output_image[:, 0, -1, 3] = torch.clamp(output_image[:, 0, -1, 3], min=min_alpha)
            output_image[:, -1, 0, 3] = torch.clamp(output_image[:, -1, 0, 3], min=min_alpha)
            output_image[:, -1, -1, 3] = torch.clamp(output_image[:, -1, -1, 3], min=min_alpha)

        result   = self.save_images(output_image, filename_prefix, prompt, extra_pnginfo)
        filename = result["ui"]["images"][0]["filename"]
        
        log_debug(f"PHCUSOutput.execute: filename={filename}")
        log_debug(f"PHCUSOutput.execute: self.output_dir={self.output_dir}")

        # Copy the result image to exchange folder for the plugin to read
        temp_path = Path(self.output_dir) / filename
        log_debug(f"PHCUSOutput.execute: temp_path={temp_path} (exists={temp_path.exists()})")

        def read_param(name, default=""):
            p_path = EXCHANGE_DIR / f"{name}{suffix}.txt"
            if p_path.exists():
                try:
                    return p_path.read_text(encoding="utf-8").strip()
                except Exception:
                    pass
            p_path_nosuf = EXCHANGE_DIR / f"{name}.txt"
            if p_path_nosuf.exists():
                try:
                    return p_path_nosuf.read_text(encoding="utf-8").strip()
                except Exception:
                    pass
            return default

        # Read DPI from exchange (dpi.txt or canvas.png) and embed into temp_path
        try:
            dpi_val = None
            dpi_str = read_param("dpi", "")
            if dpi_str:
                dpi_val = float(dpi_str)
            else:
                canvas_path = EXCHANGE_DIR / f"canvas{suffix}.png"
                if not canvas_path.exists() and suffix:
                    canvas_path = EXCHANGE_DIR / "canvas.png"
                if canvas_path.exists():
                    with Image.open(canvas_path) as im_c:
                        c_dpi = im_c.info.get("dpi")
                        if c_dpi and c_dpi[0] > 0:
                            dpi_val = float(c_dpi[0])
            if dpi_val and dpi_val > 0:
                embed_png_dpi(temp_path, dpi_val)
                log_debug(f"PHCUSOutput.execute: Embedded DPI {dpi_val} into {temp_path}")
        except Exception as exc:
            log_debug(f"PHCUSOutput.execute: Error embedding DPI: {exc}")

        result_path = EXCHANGE_DIR / f"result{suffix}.png"
        try:
            _atomic_copy2(temp_path, result_path)
            print(f"[PH-CU-S] result{suffix}.png ← {filename} ({width}x{height})")
        except Exception as exc:
            print(f"[PH-CU-S] Cannot copy result to exchange: {exc}")

        # --- Save copy to disk based on output settings ---
        try:
            output_mode = read_param("output_mode", "photoshop").lower()
            
            # Determine base output dir
            base_out_dir_str = read_param("output_dir", "")
            log_debug(f"PHCUSOutput.execute: output_mode={output_mode}, base_out_dir_str={base_out_dir_str}")
            if not base_out_dir_str:
                base_out_dir = Path(folder_paths.get_output_directory())
            else:
                base_out_dir = Path(base_out_dir_str)
            log_debug(f"PHCUSOutput.execute: base_out_dir={base_out_dir}")

            # Clean up name to be a safe directory/file name
            def make_safe(name):
                for char in r'<>:"/\|?*':
                    name = name.replace(char, '-')
                return name.strip()

            big_batch_filename = read_param("big_batch_filename", "").strip()
            big_batch_subfolder = read_param("big_batch_subfolder", "").strip()

            if big_batch_filename:
                final_out_dir = base_out_dir
                if big_batch_subfolder:
                    clean_parts = [make_safe(p) for p in big_batch_subfolder.replace("\\", "/").split("/") if p]
                    if clean_parts:
                        final_out_dir = final_out_dir.joinpath(*clean_parts)
                try:
                    final_out_dir.mkdir(parents=True, exist_ok=True)
                    log_debug(f"PHCUSOutput.execute: Big batch dir={final_out_dir}")
                except Exception as exc:
                    log_debug(f"PHCUSOutput.execute: Cannot create big batch dir {final_out_dir}: {exc}")
                    final_out_dir = base_out_dir

                safe_name = make_safe(big_batch_filename)
                if not safe_name.lower().endswith(".png"):
                    safe_name += ".png"
                final_file_path = final_out_dir / safe_name
                log_debug(f"PHCUSOutput.execute: Big batch target file path={final_file_path}")
                try:
                    _atomic_copy2(temp_path, final_file_path)
                    print(f"[PH-CU-S] Big Batch saved: {final_file_path}")
                    log_debug(f"[PH-CU-S] Big Batch saved: {final_file_path}", cid)
                except Exception as exc:
                    print(f"[PH-CU-S] Failed to save Big Batch copy: {exc}")
                    log_debug(f"[PH-CU-S] Failed to save Big Batch copy: {exc}", cid)

                last_saved_folder_file = EXCHANGE_DIR / f"last_saved_folder{suffix}.txt"
                try:
                    _atomic_write_text(last_saved_folder_file, str(final_out_dir))
                except Exception:
                    pass
            elif output_mode in ("folder", "all"):
                output_folder_date = read_param("output_folder_date", "false").lower() == "true"
                log_debug(f"PHCUSOutput.execute: output_folder_date={output_folder_date}")

                target_subfolder = ""
                if output_folder_date:
                    target_subfolder = time.strftime("%Y-%m-%d")

                final_out_dir = base_out_dir
                if target_subfolder:
                    final_out_dir = final_out_dir / target_subfolder
                log_debug(f"PHCUSOutput.execute: final_out_dir={final_out_dir}")

                try:
                    final_out_dir.mkdir(parents=True, exist_ok=True)
                    log_debug(f"PHCUSOutput.execute: Created/verified final_out_dir={final_out_dir}")
                except Exception as exc:
                    log_debug(f"PHCUSOutput.execute: Cannot create output directory {final_out_dir}: {exc}")
                    final_out_dir = base_out_dir



                # Build filename
                job_name = make_safe(read_param("job_name", "Workflow"))
                slot_info = read_param("slot_info", "")
                
                seed_used = ""
                seed_file = EXCHANGE_DIR / f"seed_result{suffix}.txt"
                if seed_file.exists():
                    try:
                        seed_used = seed_file.read_text(encoding="utf-8").strip()
                    except Exception:
                        pass
                if not seed_used:
                    seed_used = read_param("seed_in", "")

                slot_part = ""
                if slot_info:
                    slot_part = f" {slot_info.replace(':', '-')}"
                seed_part = f" s-{seed_used}" if seed_used else ""
                out_filename = f"{job_name}{slot_part}{seed_part}.png"

                out_filename = make_safe(out_filename)
                if not out_filename.lower().endswith(".png"):
                    out_filename += ".png"

                stem = Path(out_filename).stem
                counter = 1
                final_file_path = final_out_dir / out_filename
                while final_file_path.exists():
                    final_file_path = final_out_dir / f"{stem}_{counter}.png"
                    counter += 1

                log_debug(f"PHCUSOutput.execute: target file path={final_file_path}", cid)
                try:
                    _atomic_copy2(temp_path, final_file_path)
                    log_debug(f"[PH-CU-S] Saved copy to disk: {final_file_path}", cid)
                except Exception as exc:
                    log_debug(f"[PH-CU-S] Failed to save copy to disk: {exc}", cid)
            else:
                # photoshop mode: write the base_out_dir to last_saved_folder file
                last_saved_folder_file = EXCHANGE_DIR / f"last_saved_folder{suffix}.txt"
                try:
                    _atomic_write_text(last_saved_folder_file, str(base_out_dir))
                except Exception:
                    pass
        except Exception as exc:
            print(f"[PH-CU-S] Error in output settings execution: {exc}")

        self._signal_ready(filename, cid)
        return result

    @classmethod
    def IS_CHANGED(cls, output_image=None, client_id="", **kwargs):
        return float("NaN")


def _gaussian_blur_tensor(t: torch.Tensor, radius: int) -> torch.Tensor:
    if radius <= 0:
        return t
    sigma = max(0.5, radius / 2.0)
    ksize = int(2 * radius + 1)
    x = torch.arange(ksize, dtype=torch.float32, device=t.device) - radius
    kernel_1d = torch.exp(-0.5 * (x / sigma) ** 2)
    kernel_1d = kernel_1d / kernel_1d.sum()
    k1 = kernel_1d.view(1, 1, 1, -1)
    k2 = kernel_1d.view(1, 1, -1, 1)
    pad = radius
    padded = F.pad(t, (pad, pad, pad, pad), mode="replicate")
    blurred = F.conv2d(padded, k1)
    blurred = F.conv2d(blurred, k2)
    return blurred


class PHCUSInpaintCrop:
    """
    PH-CU-S Inpaint Crop: Extracts the masked selection area from the Photoshop Canvas,
    adds customizable context padding, and scales the region to model-friendly dimensions (e.g. 1024).
    Outputs cropped image, cropped mask, crop_info metadata wire, and crop dimensions.
    """
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "Full image from Photoshop (Canvas output of PHCUSInput)"}),
                "mask": ("MASK", {"tooltip": "Selection mask from Photoshop (Mask output of PHCUSInput)"}),
                "target_size": ("INT", {"default": 1024, "min": 64, "max": 8192, "step": 8, "tooltip": "Target resolution (long side) in px"}),
                "context_px": ("INT", {"default": 64, "min": 0, "max": 1024, "step": 8, "tooltip": "Padding pixels around selection bounding box"}),
                "context_pct": ("FLOAT", {"default": 10.0, "min": 0.0, "max": 100.0, "step": 1.0, "tooltip": "Extra context percentage of bbox"}),
                "mask_grow": ("INT", {"default": 8, "min": 0, "max": 256, "step": 1, "tooltip": "Dilate/expand mask by N pixels"}),
                "mask_blur": ("INT", {"default": 4, "min": 0, "max": 256, "step": 1, "tooltip": "Feather blur on cropped mask for sampling"}),
                "softness": ("INT", {"default": 16, "min": 0, "max": 150, "step": 1, "tooltip": "Seam feather width for seamless blend in PHCUSInpaintStitch"}),
                "invert_mask": ("BOOLEAN", {"default": False, "tooltip": "Invert mask (inpaint outside selection)"}),
                "multiple_of": ([8, 16, 32, 64], {"default": 8, "tooltip": "Align dimensions to multiple of N"}),
            }
        }

    RETURN_TYPES = ("IMAGE", "MASK", "PHCUS_CROP_INFO", "INT", "INT")
    RETURN_NAMES = ("image", "mask", "crop_info", "width", "height")
    FUNCTION = "execute"
    CATEGORY = "🎨 PH-CU-S"

    def execute(self, image, mask, target_size=1024, context_px=64, context_pct=10.0,
                mask_grow=8, mask_blur=4, softness=16, invert_mask=False, multiple_of=8):
        B, H, W, C = image.shape

        # Normalize mask to 4D tensor [B, 1, H, W]
        if mask is None:
            mask = torch.zeros((B, 1, H, W), dtype=torch.float32, device=image.device)
        elif mask.dim() == 2:
            mask = mask.unsqueeze(0).unsqueeze(0).to(image.device)
        elif mask.dim() == 3:
            mask = mask.unsqueeze(1).to(image.device)
        else:
            mask = mask.to(image.device)

        if mask.shape[-2:] != (H, W):
            mask = F.interpolate(mask, size=(H, W), mode="nearest")

        if invert_mask:
            mask = 1.0 - mask

        # Optional mask grow (morphological dilation)
        if mask_grow > 0:
            k = int(2 * mask_grow + 1)
            mask = F.max_pool2d(mask, kernel_size=k, stride=1, padding=mask_grow)

        # Detect bounding box of mask
        m_bool = (mask[0, 0] > 0.5)
        indices = torch.nonzero(m_bool)
        if indices.numel() == 0:
            x0, y0, x1, y1 = 0, 0, W, H
        else:
            y0 = int(indices[:, 0].min().item())
            x0 = int(indices[:, 1].min().item())
            y1 = int(indices[:, 0].max().item()) + 1
            x1 = int(indices[:, 1].max().item()) + 1

        bw = max(1, x1 - x0)
        bh = max(1, y1 - y0)
        ctx = max(int(context_px), int(softness))
        pad_w = int(ctx * 2 + bw * (float(context_pct) / 100.0))
        pad_h = int(ctx * 2 + bh * (float(context_pct) / 100.0))
        rw = min(W, bw + pad_w)
        rh = min(H, bh + pad_h)

        cx = (x0 + x1) / 2.0
        cy = (y0 + y1) / 2.0
        rx = max(0, min(W - rw, int(round(cx - rw / 2.0))))
        ry = max(0, min(H - rh, int(round(cy - rh / 2.0))))

        # Calculate model target size preserving crop aspect ratio and multiple_of alignment
        aspect = rw / float(rh)
        mult = max(1, int(multiple_of))
        aligned_target = max(mult, int(round(int(target_size) / mult) * mult))
        if rw >= rh:
            out_w = aligned_target
            out_h = int(round((aligned_target / aspect) / mult) * mult)
        else:
            out_h = aligned_target
            out_w = int(round((aligned_target * aspect) / mult) * mult)
        out_w = max(mult, out_w)
        out_h = max(mult, out_h)

        crop_img = image[:, ry:ry+rh, rx:rx+rw, :]
        crop_mask = mask[:, :, ry:ry+rh, rx:rx+rw]
        sub_mask_clean = crop_mask.detach().cpu().clone()

        if mask_blur > 0:
            crop_mask = _gaussian_blur_tensor(crop_mask, int(mask_blur))

        crop_img_out = F.interpolate(crop_img.permute(0, 3, 1, 2), size=(out_h, out_w), mode="bilinear", align_corners=False, antialias=True).permute(0, 2, 3, 1)
        crop_mask_out = F.interpolate(crop_mask, size=(out_h, out_w), mode="bilinear", align_corners=False, antialias=True).squeeze(1)

        crop_info = {
            "orig_image": image.detach().cpu(),
            "sub_mask": sub_mask_clean,
            "rx": rx, "ry": ry, "rw": rw, "rh": rh,
            "orig_w": W, "orig_h": H,
            "out_w": out_w, "out_h": out_h,
            "softness": int(softness),
            "blend_mode": "mask",
        }
        return (crop_img_out, crop_mask_out, crop_info, out_w, out_h)


class PHCUSInpaintStitch:
    """
    PH-CU-S Inpaint Stitch: Takes the inpainted crop and seamlessly stitches it back into
    the original full-resolution Photoshop canvas with soft feathered edge blending.
    """
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "Inpainted crop from VAE Decode"}),
                "crop_info": ("PHCUS_CROP_INFO", {"tooltip": "Metadata wire from PHCUSInpaintCrop"}),
            },
            "optional": {
                "softness": ("INT", {"default": -1, "min": -1, "max": 150, "step": 1, "tooltip": "Override seam softness (-1 = use from crop)"}),
                "blend_mode": (["mask", "whole_crop"], {"default": "mask", "tooltip": "'mask' = replace only painted area; 'whole_crop' = replace entire crop region"}),
            }
        }

    RETURN_TYPES = ("IMAGE",)
    RETURN_NAMES = ("image",)
    FUNCTION = "execute"
    CATEGORY = "🎨 PH-CU-S"

    def execute(self, image, crop_info, softness=-1, blend_mode="mask"):
        if not isinstance(crop_info, dict) or "orig_image" not in crop_info:
            return (image,)

        rx = crop_info["rx"]
        ry = crop_info["ry"]
        rw = crop_info["rw"]
        rh = crop_info["rh"]
        s = int(softness) if softness >= 0 else int(crop_info.get("softness", 16))

        dev = image.device
        orig_image = crop_info["orig_image"].to(dev)

        # Support alpha channel (RGBA):
        # If either the model output (e.g. background removal) or original canvas has alpha (4 channels),
        # preserve transparency so it returns a 4-channel RGBA tensor.
        has_alpha = (image.shape[-1] == 4) or (orig_image.shape[-1] == 4)

        if has_alpha:
            if image.shape[-1] == 3:
                alpha_img = torch.ones((*image.shape[:-1], 1), device=dev, dtype=image.dtype)
                image = torch.cat([image, alpha_img], dim=-1)
            elif image.shape[-1] > 4:
                image = image[..., :4]

            if orig_image.shape[-1] == 3:
                alpha_orig = torch.ones((*orig_image.shape[:-1], 1), device=dev, dtype=orig_image.dtype)
                orig_image = torch.cat([orig_image, alpha_orig], dim=-1)
            elif orig_image.shape[-1] > 4:
                orig_image = orig_image[..., :4]
        else:
            if image.shape[-1] > 3:
                image = image[..., :3]
            if orig_image.shape[-1] > 3:
                orig_image = orig_image[..., :3]

        inpaint_back = F.interpolate(
            image.permute(0, 3, 1, 2),
            size=(rh, rw),
            mode="bilinear",
            align_corners=False,
            antialias=True
        ).permute(0, 2, 3, 1)
        bm = str(blend_mode).lower().replace(" ", "_")

        if bm == "whole_crop":
            alpha_patch = torch.ones((1, 1, rh, rw), device=dev)
            if s > 0 and rh > 2 * s and rw > 2 * s:
                alpha_patch = F.pad(alpha_patch[:, :, s:-s, s:-s], (s, s, s, s), mode="constant", value=0.0)
                alpha_patch = _gaussian_blur_tensor(alpha_patch, s)
        else:
            sub_mask = crop_info["sub_mask"].to(dev)
            core_mask = (sub_mask > 0.5).float()
            if s > 0:
                r = max(1, (s + 1) // 2)
                dilated = F.max_pool2d(core_mask, kernel_size=2 * r + 1, stride=1, padding=r)
                alpha_patch = torch.clamp(_gaussian_blur_tensor(dilated, r), 0.0, 1.0)
            else:
                alpha_patch = core_mask

        alpha_4d = alpha_patch.permute(0, 2, 3, 1)
        batch_out = inpaint_back.shape[0]
        if orig_image.shape[0] == 1 and batch_out > 1:
            result = orig_image.expand(batch_out, -1, -1, -1).clone()
        else:
            result = orig_image.clone()
        orig_patch = result[:, ry:ry+rh, rx:rx+rw, :]

        if has_alpha:
            fg_rgb = inpaint_back[..., :3]
            fg_a   = inpaint_back[..., 3:4]
            bg_rgb = orig_patch[..., :3]
            bg_a   = orig_patch[..., 3:4]
            out_a  = fg_a * alpha_4d + bg_a * (1.0 - alpha_4d)
            out_rgb = (fg_rgb * fg_a * alpha_4d + bg_rgb * bg_a * (1.0 - alpha_4d)) / torch.clamp(out_a, min=1e-6)
            result[:, ry:ry+rh, rx:rx+rw, :3] = torch.where(out_a > 1e-6, out_rgb, torch.zeros_like(out_rgb))
            result[:, ry:ry+rh, rx:rx+rw, 3:4] = out_a
        else:
            result[:, ry:ry+rh, rx:rx+rw, :] = inpaint_back * alpha_4d + orig_patch * (1.0 - alpha_4d)

        return (result,)


class PHCUSImageResize:
    """
    PH-CU-S Image Resize: Resizes image to exact target dimensions (width × height).
    Used to restore original Photoshop document dimensions after model processing.
    """
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "image": ("IMAGE", {"tooltip": "Image from VAE Decode"}),
                "width": ("INT", {"default": 1024, "min": 1, "max": 16384, "step": 1, "tooltip": "Target width in pixels"}),
                "height": ("INT", {"default": 1024, "min": 1, "max": 16384, "step": 1, "tooltip": "Target height in pixels"}),
            },
            "optional": {
                "mode": (["bicubic", "bilinear", "nearest"], {"default": "bicubic"}),
            }
        }

    RETURN_TYPES = ("IMAGE", "INT", "INT")
    RETURN_NAMES = ("image", "width", "height")
    FUNCTION = "execute"
    CATEGORY = "🎨 PH-CU-S"

    def execute(self, image, width, height, mode="bicubic"):
        target_w = int(width)
        target_h = int(height)
        if target_w <= 0 or target_h <= 0:
            return (image, image.shape[2], image.shape[1])
        if image.shape[2] == target_w and image.shape[1] == target_h:
            return (image, target_w, target_h)
        use_aa = mode in ("bilinear", "bicubic")
        align_corners = False if use_aa else None
        resized = F.interpolate(
            image.permute(0, 3, 1, 2),
            size=(target_h, target_w),
            mode=mode,
            align_corners=align_corners,
            antialias=use_aa
        ).permute(0, 2, 3, 1)
        return (resized, target_w, target_h)


DEFAULT_QWEN_PROMPT_FORMULA = (
    "You are an image prompt writer for the Qwen Image 2.1 model. "
    "Turn the request below into one long English paragraph that describes the finished image as if you were looking at it. "
    "You are not talking to the user and not talking to a renderer: you are an observer reporting what is in the frame.\n\n"
    "Work through these steps in order:\n"
    "1. Read the request and keep every named object, text string, stated colour, position, and count unchanged.\n"
    "2. Decide medium and style: if unspecified, make it a realistic photograph.\n"
    "3. Write an opening sentence: 'The image is a <style> <medium> of <subject>, <the background and its palette>.'\n"
    "4. Describe key elements and their positions (upper-left, center, lower third, etc.).\n"
    "5. Detail surfaces, materials, lighting, colors, and shadows.\n"
    "6. Present tense, third person, declarative. Never address anyone, never add quality buzzwords like 'masterpiece' or '8K'.\n"
    "7. Write the description in English whatever language the request is in. Return only the paragraph: no title, no notes, no preamble.\n\n"
    "REQUEST:\n"
)


class PHCUSPromptEnhancer:
    """
    PH-CU-S Prompt Enhancer: Uses the loaded VLM / CLIP model (e.g. Qwen3-VL) to expand
    and enhance user prompts for Qwen Image 2.1, completely independent of external plugins.
    """
    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "clip": ("CLIP", {"tooltip": "VLM / CLIP model from CLIPLoader"}),
                "prompt": ("STRING", {"forceInput": True, "tooltip": "Input prompt from PHCUSInput"}),
            },
            "optional": {
                "system_instruction": ("STRING", {
                    "multiline": True,
                    "default": DEFAULT_QWEN_PROMPT_FORMULA,
                    "tooltip": "System prompt / template for expansion"
                }),
                "max_length": ("INT", {"default": 512, "min": 64, "max": 2048, "step": 16}),
                "temperature": ("FLOAT", {"default": 0.3, "min": 0.0, "max": 2.0, "step": 0.05}),
                "seed": ("INT", {"default": 1, "min": 0, "max": 0xffffffffffffffff}),
                "client_id": ("STRING", {"default": "", "tooltip": "Client ID for multi-client routing"}),
            }
        }

    RETURN_TYPES = ("STRING",)
    RETURN_NAMES = ("prompt",)
    FUNCTION = "enhance"
    CATEGORY = "🎨 PH-CU-S"

    def enhance(self, clip, prompt, system_instruction=DEFAULT_QWEN_PROMPT_FORMULA, max_length=512, temperature=0.3, seed=1, client_id=""):
        cid = _sanitize_client_id(client_id)
        if not prompt or not str(prompt).strip():
            return ("",)

        user_text = str(prompt).strip()
        full_text = f"{system_instruction.strip()}\n{user_text}\n"

        try:
            tokens = clip.tokenize(
                full_text,
                min_length=1,
                thinking=False,
            )
            generated_ids = clip.generate(
                tokens,
                do_sample=(temperature > 0),
                max_length=max_length,
                temperature=temperature,
                top_k=64,
                top_p=0.95,
                repetition_penalty=1.05,
                seed=seed,
            )
            out = clip.decode(generated_ids)
            if not isinstance(out, str):
                out = str(out or "")

            if "</think>" in out:
                out = out.split("</think>")[-1].strip()

            out = out.strip()
            if not out:
                out = user_text

            # Write enhanced prompt to exchange folder for PH-CU-S history logging
            try:
                suffix = f"_{cid}" if cid else ""
                dest = EXCHANGE_DIR / f"enhanced_prompt{suffix}.txt"
                _atomic_write_text(dest, out)
                if suffix:
                    try:
                        _atomic_write_text(EXCHANGE_DIR / "enhanced_prompt.txt", out)
                    except Exception:
                        pass
                print(f"[PH-CU-S] enhanced_prompt{suffix}.txt ← {out[:60]}...")
            except Exception as exc:
                log_debug(f"PHCUSPromptEnhancer cannot write enhanced_prompt.txt: {exc}", cid)

            log_debug(f"PHCUSPromptEnhancer: enhanced prompt to {len(out)} chars", cid)
            return (out,)
        except Exception as e:
            log_debug(f"PHCUSPromptEnhancer fallback to raw prompt: {e}", cid)
            return (user_text,)

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("NaN")


class PHCUSParam:
    """Reads any named parameter from PHCUSInput Params JSON (or exchange/params.json) with typed fallback."""

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "key": ("STRING", {"default": "kandin_scale"}),
                "default_value": ("STRING", {"default": "4x"}),
                "value_type": (["auto", "string", "int", "float", "bool"], {"default": "auto"}),
            },
            "optional": {
                "params_json": ("STRING", {"default": "", "forceInput": True}),
                "client_id": ("STRING", {"default": ""}),
            },
        }

    RETURN_TYPES = (ANY_TYPE,)
    RETURN_NAMES = ("Value",)
    FUNCTION = "execute"
    CATEGORY = "🎨 PH-CU-S"

    def execute(self, key: str, default_value: str = "", value_type: str = "auto", params_json: str = "", client_id: str = ""):
        data = {}
        if params_json and params_json.strip():
            try:
                parsed = json.loads(params_json)
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        if not data:
            data, _ = _read_exchange_params(client_id)

        cur = data
        found = False
        if key:
            parts = [p for p in key.split(".") if p]
            ok = bool(parts)
            for part in parts:
                if isinstance(cur, dict) and part in cur:
                    cur = cur[part]
                else:
                    ok = False
                    break
            if ok and cur is not None and cur != "":
                found = True

        raw_val = cur if found else default_value
        return (_coerce_param_value(raw_val, value_type),)

    @classmethod
    def IS_CHANGED(cls, key="", default_value="", value_type="auto", params_json="", client_id=""):
        return float("NaN")


class PHCUSIdeogramZonePrompt:
    """Builds an Ideogram 4.6 structured compositional JSON prompt from Photoshop selection bbox/zones."""

    _QUOTED_RE = re.compile(r'"([^"\n]{1,160})"|«([^»\n]{1,160})»|“([^”\n]{1,160})”|(?<!\w)\'([^\'\n]{1,160})\'(?!\w)')

    @classmethod
    def INPUT_TYPES(cls):
        return {
            "required": {
                "prompt": ("STRING", {"default": "", "forceInput": True}),
                "zone_type": (["auto", "text", "obj"], {"default": "auto"}),
                "background_hint": (
                    "STRING",
                    {
                        "default": "Keep the rest of the image, lighting, and surrounding details identical to the reference image.",
                        "multiline": True,
                    },
                ),
            },
            "optional": {
                "mask": ("MASK",),
                "params_json": ("STRING", {"default": "", "forceInput": True}),
                "client_id": ("STRING", {"default": ""}),
                "high_level_description": ("STRING", {"default": "", "multiline": True}),
            },
        }

    RETURN_TYPES = ("STRING", "STRING")
    RETURN_NAMES = ("caption", "bbox_info")
    FUNCTION = "execute"
    CATEGORY = "🎨 PH-CU-S"

    @staticmethod
    def _clamp_bbox(bb):
        if not isinstance(bb, (list, tuple)) or len(bb) != 4:
            return None
        try:
            y0, x0, y1, x1 = [int(round(float(v))) for v in bb]
        except (TypeError, ValueError):
            return None
        y0 = max(0, min(1000, y0))
        x0 = max(0, min(1000, x0))
        y1 = max(0, min(1000, y1))
        x1 = max(0, min(1000, x1))
        if y0 > y1:
            y0, y1 = y1, y0
        if x0 > x1:
            x0, x1 = x1, x0
        if y1 <= y0 or x1 <= x0:
            return None
        return [y0, x0, y1, x1]

    @staticmethod
    def _bbox_from_mask(mask):
        if mask is None:
            return None
        m = mask[0] if mask.dim() == 3 else mask
        if m.dim() != 2:
            return None
        h, w = int(m.shape[0]), int(m.shape[1])
        if h <= 0 or w <= 0:
            return None
        nz = (m > 0.1).nonzero(as_tuple=False)
        if nz.numel() == 0:
            return None
        y0 = int(round(nz[:, 0].min().item() / h * 1000))
        y1 = int(round((nz[:, 0].max().item() + 1) / h * 1000))
        x0 = int(round(nz[:, 1].min().item() / w * 1000))
        x1 = int(round((nz[:, 1].max().item() + 1) / w * 1000))
        return PHCUSIdeogramZonePrompt._clamp_bbox([y0, x0, y1, x1])

    @classmethod
    def _extract_quoted_text(cls, text: str) -> str:
        if not text:
            return ""
        m = cls._QUOTED_RE.search(text)
        if not m:
            return ""
        for g in m.groups():
            if g:
                return g.strip()
        return ""

    def execute(
        self,
        prompt: str = "",
        zone_type: str = "auto",
        background_hint: str = "",
        mask=None,
        params_json: str = "",
        client_id: str = "",
        high_level_description: str = "",
    ):
        user_prompt = (prompt or "").strip()

        # Pass through if user already supplied a raw Ideogram JSON caption
        if user_prompt.startswith("{"):
            try:
                parsed_user = json.loads(user_prompt)
                if isinstance(parsed_user, dict) and (
                    "compositional_deconstruction" in parsed_user or "instruction_caption" in parsed_user
                ):
                    return (user_prompt, "passthrough-json")
            except Exception:
                pass

        data = {}
        if params_json and params_json.strip():
            try:
                parsed = json.loads(params_json)
                if isinstance(parsed, dict):
                    data = parsed
            except Exception:
                data = {}
        if not data:
            data, _ = _read_exchange_params(client_id)

        raw_zones = data.get("zones") if isinstance(data.get("zones"), list) else []
        zones = []
        for z in raw_zones:
            if not isinstance(z, dict):
                continue
            bb = self._clamp_bbox(z.get("bbox"))
            if bb is None:
                continue
            z_prompt = str(z.get("prompt") or user_prompt).strip()
            z_type = str(z.get("type") or zone_type or "auto").strip().lower()
            z_text = str(z.get("text") or "").strip()
            z_pal = [str(c).upper() for c in (z.get("color_palette") or []) if c][:5]
            zones.append({"bbox": bb, "prompt": z_prompt, "type": z_type, "text": z_text, "palette": z_pal})

        if not zones:
            mask_bb = self._bbox_from_mask(mask)
            if mask_bb is not None:
                zones.append({"bbox": mask_bb, "prompt": user_prompt, "type": zone_type, "text": "", "palette": []})

        if not zones:
            log_debug("PHCUSIdeogramZonePrompt: no zones/mask, passing raw prompt", client_id)
            return (user_prompt, "no-mask")

        elements = []
        info_parts = []
        for z in zones:
            z_prompt = z["prompt"] or user_prompt
            quoted = z["text"] or self._extract_quoted_text(z_prompt)
            if z["type"] in ("text", "obj"):
                etype = z["type"]
            else:
                etype = "text" if quoted else "obj"

            elem = {"type": etype, "bbox": z["bbox"]}
            if etype == "text":
                elem["text"] = quoted or z_prompt
            elem["desc"] = z_prompt
            if z["palette"]:
                elem["color_palette"] = z["palette"]
            elements.append(elem)
            info_parts.append(f"{etype}:{z['bbox']}")

        hld = (high_level_description or "").strip()
        if not hld:
            hld = f"Edit only the specified region(s) of the reference image: {user_prompt}"

        bg = (background_hint or "").strip() or (
            "Keep the rest of the image, lighting, and surrounding details identical to the reference image."
        )

        caption = {
            "high_level_description": hld,
            "compositional_deconstruction": {
                "background": bg,
                "elements": elements,
            },
        }
        out_json = json.dumps(caption, ensure_ascii=False, separators=(",", ":"))
        info_str = " | ".join(info_parts)
        log_debug(f"PHCUSIdeogramZonePrompt: {info_str} -> {out_json[:180]}", client_id)
        return (out_json, info_str)

    @classmethod
    def IS_CHANGED(cls, **kwargs):
        return float("NaN")


NODE_CLASS_MAPPINGS = {
    "PHCUSInput":               PHCUSInput,
    "PHCUSOutput":              PHCUSOutput,
    "PHCUSSaveSeed":            PHCUSSaveSeed,
    "PHCUSInpaintCrop":         PHCUSInpaintCrop,
    "PHCUSInpaintStitch":       PHCUSInpaintStitch,
    "PHCUSImageResize":         PHCUSImageResize,
    "PHCUSPromptEnhancer":      PHCUSPromptEnhancer,
    "PHCUSParam":               PHCUSParam,
    "PHCUSIdeogramZonePrompt":  PHCUSIdeogramZonePrompt,
}

NODE_DISPLAY_NAME_MAPPINGS = {
    "PHCUSInput":               "🎨 PH-CU-S Input",
    "PHCUSOutput":              "🎨 PH-CU-S Output",
    "PHCUSSaveSeed":            "🎨 PH-CU-S Save Seed",
    "PHCUSInpaintCrop":         "🎨 PH-CU-S Inpaint Crop",
    "PHCUSInpaintStitch":       "🎨 PH-CU-S Inpaint Stitch",
    "PHCUSImageResize":         "🎨 PH-CU-S Image Resize",
    "PHCUSPromptEnhancer":      "🎨 PH-CU-S Prompt Enhancer",
    "PHCUSParam":               "🎨 PH-CU-S Param",
    "PHCUSIdeogramZonePrompt":  "🎨 PH-CU-S Ideogram Zone Prompt",
}
