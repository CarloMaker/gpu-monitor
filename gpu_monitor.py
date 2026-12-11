#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""GPU Monitor — monitora GPU, VRAM e processi che la stanno impegnando su Windows.

Fonti dati:
  - NVML (nvidia-ml-py): utilizzazione, VRAM, temperatura e potenza NVIDIA.
  - PDH (pdh.dll via ctypes): memoria per adapter e per processo, utilizzazione per processo.
  - psutil: nome dei processi.

Uso:
    python gpu_monitor.py             # GUI
    python gpu_monitor.py --selftest  # 3 campioni, JSON in stdout, senza GUI
    python gpu_monitor.py --smoke N   # GUI per N secondi; exit != 0 se errori
"""

import argparse
import ctypes
import ctypes.wintypes as wt
import json
import os
import queue
import re
import struct
import subprocess
import sys
import threading
import time
from collections import deque

try:
    import psutil
except ImportError:
    psutil = None

try:
    import pynvml
except ImportError:
    pynvml = None

try:
    import pystray
except ImportError:
    pystray = None

try:
    import winreg
except ImportError:
    winreg = None

# ----------------------------------------------------------------------------
# PDH (Performance Data Helper) via ctypes
# ----------------------------------------------------------------------------

_pdh = ctypes.WinDLL("pdh.dll")


class PDH_FMT_COUNTERVALUE(ctypes.Structure):
    class _U(ctypes.Union):
        _fields_ = [
            ("doubleVal", ctypes.c_double),
            ("longLongVal", ctypes.c_longlong),
            ("lVal", ctypes.c_long),
            ("dwVal", ctypes.c_ulong),
        ]

    _anonymous_ = ("u",)
    _fields_ = [("CStatus", wt.DWORD), ("u", _U)]


PDH_FMT_NOCAP100 = 0x00000800
PDH_FMT_DOUBLE = 0x00000200
_PDH_FLAGS = PDH_FMT_NOCAP100 | PDH_FMT_DOUBLE

_pdh.PdhOpenQueryW.restype = wt.LONG
_pdh.PdhOpenQueryW.argtypes = [wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wt.HANDLE)]
_pdh.PdhAddEnglishCounterW.restype = wt.LONG
_pdh.PdhAddEnglishCounterW.argtypes = [
    wt.HANDLE, wt.LPCWSTR, ctypes.c_size_t, ctypes.POINTER(wt.HANDLE)]
_pdh.PdhCollectQueryData.restype = wt.LONG
_pdh.PdhCollectQueryData.argtypes = [wt.HANDLE]
_pdh.PdhGetFormattedCounterValue.restype = wt.LONG
_pdh.PdhGetFormattedCounterValue.argtypes = [
    wt.HANDLE, wt.DWORD, ctypes.POINTER(wt.DWORD), ctypes.POINTER(PDH_FMT_COUNTERVALUE)]
_pdh.PdhRemoveCounter.restype = wt.LONG
_pdh.PdhRemoveCounter.argtypes = [wt.HANDLE]


class PdhQuery:
    """Query PDH: gestisce l'insieme dei contatori aggiunti."""

    def __init__(self):
        self._q = wt.HANDLE()
        hr = _pdh.PdhOpenQueryW(None, 0, ctypes.byref(self._q))
        if hr != 0:
            raise RuntimeError(f"PdhOpenQueryW hr=0x{hr & 0xFFFFFFFF:08X}")
        self._handles = {}

    def add(self, path):
        """Aggiunge un contatore; ritorna True se l'istanza esiste."""
        if path in self._handles:
            return True
        h = wt.HANDLE()
        hr = _pdh.PdhAddEnglishCounterW(self._q, path, 0, ctypes.byref(h))
        if hr == 0:
            self._handles[path] = h
            return True
        return False

    def remove(self, path):
        h = self._handles.pop(path, None)
        if h is not None:
            _pdh.PdhRemoveCounter(h)

    def collect(self):
        return _pdh.PdhCollectQueryData(self._q) == 0

    def read(self, path):
        h = self._handles.get(path)
        if h is None:
            return None
        v = PDH_FMT_COUNTERVALUE()
        t = wt.DWORD()
        hr = _pdh.PdhGetFormattedCounterValue(
            h, _PDH_FLAGS, ctypes.byref(t), ctypes.byref(v))
        if hr != 0:
            return None
        return v.doubleVal


# ----------------------------------------------------------------------------
# Formattazione percorsi contatori e parsing istanze
# ----------------------------------------------------------------------------

PATH_ADAPTER_DED = r"\GPU Adapter Memory({key})\Dedicated Usage"
PATH_ADAPTER_SHARED = r"\GPU Adapter Memory({key})\Shared Usage"
# La VRAM per-process usa "Local Usage" (byte fisicamente in VRAM): su alcuni
# driver "Dedicated Usage" è incoerente coi totali dell'adapter (osservato:
# dwm che dichiara 12 GiB su una card da 16, somma > totale adapter).
PATH_PROC_DED = r"\GPU Process Memory(pid_{pid}_{key})\Local Usage"
PATH_PROC_SHARED = r"\GPU Process Memory(pid_{pid}_{key})\Shared Usage"
PATH_ENGINE = (r"\GPU Engine(pid_{pid}_{key}_eng_{eng}_engtype_{etype})"
               r"\Utilization Percentage")

RE_ADAPTER_INST = re.compile(r"^(luid_0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+_phys_\d+)$")
RE_PROC_INST = re.compile(
    r"^pid_(\d+)_(luid_0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+_phys_\d+)$")
RE_ENGINE_INST = re.compile(
    r"^pid_(\d+)_(luid_0x[0-9A-Fa-f]+_0x[0-9A-Fa-f]+_phys_\d+)"
    r"_eng_(\d+)_engtype_(\w+)$")

MINIMAL_ADAPTER_BYTES = 1 * 1024 * 1024  # sotto questa soglia l'adapter è ignorato


def typeperf_paths(object_name, timeout=30):
    """Elenca i percorsi completi di un object PDH tramite typeperf -qx."""
    out = subprocess.run(["typeperf", "-qx", object_name],
                         capture_output=True, timeout=timeout)
    text = out.stdout.decode("latin-1", errors="replace")
    paths = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("\\") and "\\" in line[1:]:
            paths.append(line)
    return paths


# ----------------------------------------------------------------------------
# Nomi degli adapter
# ----------------------------------------------------------------------------

_DISPLAY_CLASS_KEY = (r"SYSTEM\CurrentControlSet\Control\Class"
                      r"\{4d36e968-e325-11ce-bfc1-08002be10318}")
_RE_SUBKEY = re.compile(r"^\d{4}$")
_RE_SKIP_DESC = re.compile(r"basic render|virtual|remote", re.IGNORECASE)


def registry_display_names():
    """DriverDesc di tutte le schede video dal registro (es. 'AMD Radeon Graphics')."""
    if winreg is None:
        return []
    names = []
    try:
        with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, _DISPLAY_CLASS_KEY) as k:
            i = 0
            while True:
                try:
                    sub = winreg.EnumKey(k, i)
                except OSError:
                    break
                i += 1
                if not _RE_SUBKEY.match(sub):
                    continue
                try:
                    with winreg.OpenKey(k, sub) as sk:
                        desc, _ = winreg.QueryValueEx(sk, "DriverDesc")
                except OSError:
                    continue
                if desc and not _RE_SKIP_DESC.search(desc):
                    names.append(desc.strip())
    except OSError:
        pass
    return names


def identify_nvidia_luid(nvml_pids, nvml_used, pids_by_luid, ded_by_luid):
    """Trova il LUID NVIDIA incrociando i PID NVML con le istanze PDH per LUID."""
    best_key, best_score = None, 0.0
    for key, pids in pids_by_luid.items():
        overlap = len(nvml_pids & pids)
        score = overlap * 1000.0
        ded = ded_by_luid.get(key) or 0
        if nvml_used and ded > 0:
            rel = abs(ded - nvml_used) / max(nvml_used, 1)
            score += max(0.0, 100.0 - rel * 100.0)
        if score > best_score:
            best_key, best_score = key, score
    return best_key if best_score > 0 else None


# ----------------------------------------------------------------------------
# Sampler
# ----------------------------------------------------------------------------

class Sampler:
    """Thread che campiona PDH + NVML a 1 Hz e produce snapshot per la UI."""

    REFRESH_INTERVAL = 20.0   # re-scansione istanze GPU Engine / Process Memory
    ADAPTER_RECHECK = 60.0    # re-controllo istanze adapter
    NAME_TTL = 5.0
    HISTORY_MAXLEN = 7200     # 2 ore a 1 s

    def __init__(self, out_queue):
        self.out = out_queue
        self.stop_event = threading.Event()
        self.thread = None
        self.errors = deque(maxlen=8)
        self.snap_count = 0

        self.query = PdhQuery()
        self.adapters = {}        # key -> {name, luid, ded_path, shared_path}
        self.adapter_order = []   # key in ordine di discovery
        self.proc_paths = {}      # (pid, key) -> path ded
        self.engine_meta = {}     # path -> (pid, key)
        self.known_pids = set()
        self.history = {}         # key -> deque[(ts, util, mem_bytes)]
        self.names = {}           # pid -> (name, ts)
        self.proc_info = {}       # pid -> (descrizione, path, ts)
        self.nvml = None
        self.nvml_handles = []
        self.nvidia_key = None
        self.nvidia_index = None
        self._last_refresh = 0.0
        self._last_adapter_check = 0.0

    # -- ciclo di vita -------------------------------------------------------

    def start(self):
        self.thread = threading.Thread(target=self._run, daemon=True,
                                       name="gpu-sampler")
        self.thread.start()

    def _run(self):
        try:
            self._init_nvml()
            self._discover_adapters()
            self._discover_processes()
            self._discover_engines()
            self._name_adapters()
            self.query.collect()  # primo campionamento: prepara i contatori rate
        except Exception as e:  # noqa: BLE001
            self._error(f"init: {e}")
        time.sleep(1.0)
        # monotonic() è grande (uptime): senza questo la prima iteration
        # scatenerebbe subito refresh/rescan completi
        self._last_refresh = time.monotonic()
        self._last_adapter_check = time.monotonic()
        while not self.stop_event.is_set():
            t0 = time.monotonic()
            try:
                self._sample_once()
            except Exception as e:  # noqa: BLE001
                self._error(f"sample: {e}")
            now = time.monotonic()
            if now - self._last_refresh >= self.REFRESH_INTERVAL:
                self._last_refresh = now
                try:
                    self._discover_processes()
                    self._discover_engines()
                    self._synthesize_new_pids()
                except Exception as e:  # noqa: BLE001
                    self._error(f"refresh: {e}")
            if now - self._last_adapter_check >= self.ADAPTER_RECHECK:
                self._last_adapter_check = now
                try:
                    n_before = len(self.adapter_order)
                    self._discover_adapters(rescan=True)
                    if len(self.adapter_order) > n_before:
                        self._name_adapters()  # battezza i nuovi adapter
                except Exception as e:  # noqa: BLE001
                    self._error(f"adapter recheck: {e}")
            elapsed = time.monotonic() - t0
            self.stop_event.wait(max(0.05, 1.0 - elapsed))

    def _error(self, msg):
        self.errors.append(f"{time.strftime('%H:%M:%S')} {msg}")

    # -- NVML ------------------------------------------------------------------

    def _init_nvml(self):
        if pynvml is None:
            return
        try:
            pynvml.nvmlInit()
            self.nvml = True
            for i in range(pynvml.nvmlDeviceGetCount()):
                self.nvml_handles.append(pynvml.nvmlDeviceGetHandleByIndex(i))
        except Exception as e:  # noqa: BLE001
            self.nvml = None
            self._error(f"NVML non disponibile: {e}")

    def _nvml_snapshot(self, handle):
        info = {"util": None, "mem_used": None, "mem_total": None,
                "temp": None, "power_w": None, "pids": set()}
        if not self.nvml or handle is None:
            return info
        try:
            u = pynvml.nvmlDeviceGetUtilizationRates(handle)
            info["util"] = float(u.gpu)
            m = pynvml.nvmlDeviceGetMemoryInfo(handle)
            info["mem_used"] = m.used
            info["mem_total"] = m.total
            info["temp"] = pynvml.nvmlDeviceGetTemperature(
                handle, pynvml.NVML_TEMPERATURE_GPU)
            info["power_w"] = pynvml.nvmlDeviceGetPowerUsage(handle) / 1000.0
        except Exception:  # noqa: BLE001
            pass
        for getter in ("nvmlDeviceGetComputeRunningProcesses",
                       "nvmlDeviceGetGraphicsRunningProcesses"):
            try:
                fn = getattr(pynvml, getter)
                for p in fn(handle):
                    info["pids"].add(p.pid)
            except Exception:  # noqa: BLE001
                pass
        return info

    # -- discovery -----------------------------------------------------------

    def _discover_adapters(self, rescan=False):
        try:
            paths = typeperf_paths("GPU Adapter Memory")
        except Exception as e:  # noqa: BLE001
            if not rescan:
                self._error(f"typeperf adapter: {e}")
            return
        keys = set()
        for p in paths:
            m = re.search(r"GPU Adapter Memory\(([^)]+)\)", p)
            if m:
                inst = m.group(1)
                if RE_ADAPTER_INST.match(inst):
                    keys.add(inst)
        new = keys - set(self.adapter_order)
        if rescan and not new:
            return
        for key in sorted(new):
            ded_path = PATH_ADAPTER_DED.format(key=key)
            shared_path = PATH_ADAPTER_SHARED.format(key=key)
            self.query.add(ded_path)
            self.query.add(shared_path)
            self.adapter_order.append(key)
            self.adapters[key] = {"name": None, "luid": key.split("_")[2]}
            self.history.setdefault(key, deque(maxlen=self.HISTORY_MAXLEN))

    def _discover_processes(self):
        try:
            paths = typeperf_paths("GPU Process Memory")
        except Exception as e:  # noqa: BLE001
            self._error(f"typeperf proc mem: {e}")
            return
        seen = set()
        for p in paths:
            m = re.search(r"GPU Process Memory\(([^)]+)\)", p)
            if not m:
                continue
            inst = RE_PROC_INST.match(m.group(1))
            if not inst:
                continue
            pid, key = int(inst.group(1)), inst.group(2)
            if key not in self.adapters:
                continue
            seen.add((pid, key))
            ded_path = PATH_PROC_DED.format(pid=pid, key=key)
            if ded_path not in self.proc_paths:
                if self.query.add(ded_path):
                    self.query.add(PATH_PROC_SHARED.format(pid=pid, key=key))
                    self.proc_paths[(pid, key)] = ded_path
                else:
                    self.proc_paths[(pid, key)] = None  # istanza morta: riprova dopo
        # rimuove i contatori di processi terminati
        for pk in list(self.proc_paths):
            if pk not in seen:
                pid = pk[0]
                if psutil is None or not psutil.pid_exists(pid):
                    ded = self.proc_paths.pop(pk)
                    if ded:
                        self.query.remove(ded)
                        self.query.remove(
                            PATH_PROC_SHARED.format(pid=pid, key=pk[1]))
            elif self.proc_paths[pk] is None:
                # istanza riapparsa: riprova l'aggiunta
                ded_path = PATH_PROC_DED.format(pid=pk[0], key=pk[1])
                if self.query.add(ded_path):
                    self.proc_paths[pk] = ded_path
                    self.query.add(PATH_PROC_SHARED.format(pid=pk[0], key=pk[1]))
        self.known_pids = {pk[0] for pk in seen}

    def _discover_engines(self):
        try:
            paths = typeperf_paths("GPU Engine")
        except Exception as e:  # noqa: BLE001
            self._error(f"typeperf engine: {e}")
            return
        # l'object espone anche "Running Time" (cumulativo in 100ns):
        # sommarlo alle percentuali produrrebbe valori assurdi (>10^9).
        paths = [p for p in paths if p.endswith("\\Utilization Percentage")]
        seen = set()
        for p in paths:
            m = re.search(r"GPU Engine\(([^)]+)\)", p)
            if not m:
                continue
            inst = RE_ENGINE_INST.match(m.group(1))
            if not inst:
                continue
            pid, key = int(inst.group(1)), inst.group(2)
            if key not in self.adapters:
                continue
            seen.add(p)
            self.engine_meta[p] = (pid, key)
            self.query.add(p)
        for p in list(self.engine_meta):
            if p not in seen:
                pid = self.engine_meta[p][0]
                if psutil is None or not psutil.pid_exists(pid):
                    del self.engine_meta[p]
                    self.query.remove(p)

    def _synthesize_new_pids(self):
        """Prova ad aggiungere i contatori di memoria per i PID appena comparsi."""
        if psutil is None:
            return
        try:
            current = set(psutil.pids())
        except Exception:  # noqa: BLE001
            return
        fresh = current - self.known_pids
        for pid in sorted(fresh):
            if pid <= 4:
                continue
            name = self._proc_name(pid)
            if name in ("System", "Registry", "Secure System",
                        "Memory Compression", "Interrupt", "Idle"):
                continue
            for key in self.adapter_order:
                ded_path = PATH_PROC_DED.format(pid=pid, key=key)
                if self.query.add(ded_path):
                    self.query.add(PATH_PROC_SHARED.format(pid=pid, key=key))
                    self.proc_paths[(pid, key)] = ded_path
                    self.known_pids.add(pid)

    def _name_adapters(self):
        """Battezza gli adapter: NVML per la NVIDIA, registro per gli altri."""
        # ded current per LUID (per il fingerprint)
        ded_by_luid = {}
        pids_by_luid = {}
        for key in self.adapter_order:
            ded_by_luid[key] = self.query.read(
                PATH_ADAPTER_DED.format(key=key)) or 0
        for (pid, key) in self.proc_paths:
            pids_by_luid.setdefault(key, set()).add(pid)

        nvml_used = None
        nvml_pids = set()
        nvml_name = None
        if self.nvml and self.nvml_handles:
            try:
                nvml_name = pynvml.nvmlDeviceGetName(self.nvml_handles[0])
                if isinstance(nvml_name, bytes):
                    nvml_name = nvml_name.decode()
                info = self._nvml_snapshot(self.nvml_handles[0])
                nvml_used = info["mem_used"]
                nvml_pids = info["pids"]
            except Exception:  # noqa: BLE001
                nvml_name = None

        self.nvidia_key = None
        if nvml_name:
            self.nvidia_key = identify_nvidia_luid(
                nvml_pids, nvml_used, pids_by_luid, ded_by_luid)
            if self.nvidia_key:
                self.adapters[self.nvidia_key]["name"] = nvml_name
                for i, h in enumerate(self.nvml_handles):
                    try:
                        if pynvml.nvmlDeviceGetName(h) == nvml_name:
                            self.nvidia_index = i
                            break
                    except Exception:  # noqa: BLE001
                        pass

        # adapter "significativi" senza nome → nomi dal registro
        used_names = {self.adapters[k]["name"] for k in self.adapter_order}
        reg_names = [n for n in registry_display_names()
                     if n not in used_names and n != nvml_name]
        unnamed = []
        for key in self.adapter_order:
            if self.adapters[key]["name"] is not None:
                continue  # già battezzato, o nascosto ("")
            ded = ded_by_luid.get(key) or 0
            shared = self.query.read(PATH_ADAPTER_SHARED.format(key=key)) or 0
            if ded + shared < MINIMAL_ADAPTER_BYTES and key not in pids_by_luid:
                self.adapters[key]["name"] = ""  # adapter irrilevante: nascosto
                continue
            unnamed.append(key)
        if unnamed and reg_names:
            for key, name in zip(unnamed, reg_names):
                self.adapters[key]["name"] = name
        for key in unnamed:
            if self.adapters[key]["name"] is not None:
                continue
            ded = ded_by_luid.get(key) or 0
            shared = self.query.read(PATH_ADAPTER_SHARED.format(key=key)) or 0
            if ded + shared < MINIMAL_ADAPTER_BYTES:
                # senza nome dal registro e senza memoria rilevante:
                # adapter virtuale (es. basic render driver) → nascosto
                self.adapters[key]["name"] = ""
            else:
                self.adapters[key]["name"] = f"GPU (luid {key.split('_')[2]})"

    # -- nomi processo ---------------------------------------------------------

    def _proc_name(self, pid):
        if pid == 4:
            return "System"
        cached = self.names.get(pid)
        now = time.monotonic()
        if cached and now - cached[1] < self.NAME_TTL:
            return cached[0]
        name = f"pid {pid}"
        if psutil is not None:
            try:
                name = psutil.Process(pid).name()
            except Exception:  # noqa: BLE001
                pass
        self.names[pid] = (name, now)
        return name

    # -- descrizione e percorso del processo --------------------------------------

    def _file_description(self, path):
        """FileDescription dell'exe via version.dll (la «Descrizione» di Windows)."""
        try:
            ver = ctypes.windll.version
            size = ver.GetFileVersionInfoSizeW(path, None)
            if not size:
                return ""
            buf = ctypes.create_string_buffer(size)
            if not ver.GetFileVersionInfoW(path, 0, size, buf):
                return ""
            p_trans = ctypes.c_void_p()
            len_trans = ctypes.c_uint()
            if not ver.VerQueryValueW(buf, "\\VarFileInfo\\Translation",
                                      ctypes.byref(p_trans),
                                      ctypes.byref(len_trans)):
                return ""
            lang_id, codepage = struct.unpack(
                "<HH", ctypes.string_at(p_trans, len_trans.value))
            sub = (f"\\StringFileInfo\\{lang_id:04x}{codepage:04x}"
                   "\\FileDescription")
            p_str = ctypes.c_void_p()
            len_str = ctypes.c_uint()
            if ver.VerQueryValueW(buf, sub, ctypes.byref(p_str),
                                  ctypes.byref(len_str)) and len_str.value:
                return ctypes.cast(
                    p_str,
                    ctypes.POINTER(ctypes.c_wchar * len_str.value)
                ).contents.value
            return ""
        except Exception:  # noqa: BLE001
            return ""

    def _proc_info(self, pid):
        """(descrizione, percorso exe) del processo, con cache TTL."""
        if pid == 4:
            return "Processo di sistema", ""
        cached = self.proc_info.get(pid)
        now = time.monotonic()
        if cached and now - cached[2] < self.NAME_TTL:
            return cached[0], cached[1]
        path = ""
        if psutil is not None:
            try:
                path = psutil.Process(pid).exe() or ""
            except Exception:  # noqa: BLE001
                pass
        desc = self._file_description(path) if path else ""
        self.proc_info[pid] = (desc, path, now)
        return desc, path

    # -- campionamento ----------------------------------------------------------

    def _sample_once(self):
        ts = time.time()
        self.query.collect()

        nvml_info = [None] * len(self.nvml_handles)
        if self.nvml:
            for i, h in enumerate(self.nvml_handles):
                nvml_info[i] = self._nvml_snapshot(h)

        adapters_out = []
        for key in self.adapter_order:
            a = self.adapters[key]
            if not a["name"]:
                continue
            ded = self.query.read(PATH_ADAPTER_DED.format(key=key))
            shared = self.query.read(PATH_ADAPTER_SHARED.format(key=key))
            util = None
            mem_used = None
            mem_total = None
            temp = None
            power_w = None
            if key == self.nvidia_key and self.nvidia_index is not None \
                    and self.nvidia_index < len(nvml_info) \
                    and nvml_info[self.nvidia_index]:
                ni = nvml_info[self.nvidia_index]
                util = ni["util"]
                mem_used = ni["mem_used"]
                mem_total = ni["mem_total"]
                temp = ni["temp"]
                power_w = ni["power_w"]
            mem_plot = (ded or 0) if key == self.nvidia_key else \
                (ded or 0) + (shared or 0)
            self.history[key].append((ts, util, mem_plot))
            adapters_out.append({
                "key": key,
                "name": a["name"],
                "dedicated": ded,
                "shared": shared,
                "util": util,
                "mem_used": mem_used,
                "mem_total": mem_total,
                "temp": temp,
                "power_w": power_w,
            })

        # aggregazione per processo
        eng_util = {}
        for path, (pid, key) in self.engine_meta.items():
            v = self.query.read(path)
            if v is None:
                continue
            eng_util[(pid, key)] = eng_util.get((pid, key), 0.0) + v

        processes = {}
        for (pid, key), ded_path in self.proc_paths.items():
            if ded_path is None or not self.adapters[key]["name"]:
                continue  # istanza morta oppure adapter nascosto
            ded = self.query.read(ded_path)
            shared = self.query.read(
                PATH_PROC_SHARED.format(pid=pid, key=key))
            util = min(100.0, eng_util.get((pid, key), 0.0))
            if (ded or 0) < 1 and util < 0.05:
                continue  # processo tecnicamente presente ma inerte
            row = processes.setdefault(pid, {"pid": pid, "name": None,
                                             "entries": []})
            row["entries"].append({
                "key": key, "dedicated": ded or 0.0,
                "shared": shared or 0.0, "util": util,
            })
        for pid, row in processes.items():
            row["name"] = self._proc_name(pid)
            row["desc"], row["path"] = self._proc_info(pid)
        processes_out = sorted(processes.values(),
                               key=lambda r: -sum(e["dedicated"] + e["shared"]
                                                  for e in r["entries"]))

        snapshot = {
            "ts": ts,
            "adapters": adapters_out,
            "processes": processes_out,
            "errors": list(self.errors),
        }
        self.snap_count += 1
        try:
            self.out.put_nowait(snapshot)
        except queue.Full:
            pass

    def stop(self):
        self.stop_event.set()
        if self.thread is not None:
            self.thread.join(timeout=3)
        if self.nvml:
            try:
                pynvml.nvmlShutdown()
            except Exception:  # noqa: BLE001
                pass


# ----------------------------------------------------------------------------
# Formattazione ausiliaria
# ----------------------------------------------------------------------------

def fmt_bytes(n):
    if n is None:
        return "n/d"
    gb = n / (1024 ** 3)
    if gb >= 1:
        return f"{gb:.2f} GB".replace(".", ",")
    return f"{n / (1024 ** 2):.0f} MB"


def fmt_pct(v):
    if v is None:
        return "—"
    return f"{v:.1f}%".replace(".", ",")


# ----------------------------------------------------------------------------
# GUI (Tkinter)
# ----------------------------------------------------------------------------

def build_gui(args):
    import tkinter as tk
    from tkinter import messagebox, ttk

    # palette "Neon Matrix": nero profondo + verde neon
    BG = "#060a06"
    CARD = "#0d130d"
    CARD_EDGE = "#1e3a1e"
    FG = "#e6ffe6"
    SUB = "#6fbf73"
    ACCENT = "#39ff14"
    GRID = "#162816"
    BAR_GREEN = "#39ff14"
    BAR_YELLOW = "#ffe600"
    BAR_RED = "#ff3b5c"

    WINDOWS = [("1 m", 60), ("5 m", 300), ("10 m", 600),
               ("30 m", 1800), ("1 h", 3600), ("tutto", None)]

    class App:
        def __init__(self, root):
            self.root = root
            self.root.title("GPU Monitor")
            icon_path = os.path.join(
                os.path.dirname(os.path.abspath(__file__)),
                "assets", "app_icon.ico")
            try:
                self.root.iconbitmap(icon_path)
            except Exception:  # noqa: BLE001
                pass  # icona puramente estetica: mai bloccante
            self.root.geometry("1340x760")
            self.root.minsize(1080, 560)
            self.root.configure(bg=BG)
            self.latest = None
            self._exiting = False
            self.smoke_errors = []
            self.cards = {}
            self.sort_col = None
            self.sort_desc = True
            self._status_override = None
            self._last_status_txt = "avvio in corso…"
            self.tray = None
            self._tray_ready = threading.Event()
            self._ui_queue = queue.Queue()
            self._tray_notified = False
            self._tray_icon_sig = None
            self._tray_tooltip_cache = None

            style = ttk.Style(root)
            style.theme_use("clam")
            style.configure(".", background=BG, foreground=FG,
                            fieldbackground=CARD, borderwidth=0)
            style.configure("Treeview", background=CARD, fieldbackground=CARD,
                            foreground=FG, rowheight=24, borderwidth=0)
            style.configure("Treeview.Heading", background=CARD_EDGE,
                            foreground=FG, relief="flat", padding=4)
            style.map("Treeview", background=[("selected", "#14351a")],
                      foreground=[("selected", FG)])
            style.configure("TCheckbutton", background=BG, foreground=FG)
            style.map("TCheckbutton", background=[("active", BG)])
            style.configure("TCombobox", fieldbackground=CARD, foreground=FG)
            style.map("TCombobox", fieldbackground=[("readonly", CARD)])

            self._build_toolbar()
            self._build_cards_area()
            self._build_tree()
            self._build_statusbar()

            self.queue = queue.Queue(maxsize=4)
            self.sampler = Sampler(self.queue)
            self.sampler.start()
            self.root.protocol("WM_DELETE_WINDOW", self._on_close)
            self._setup_tray()
            if self.tray is not None:
                self.root.after(5000, self._tray_update)
            self.root.after(200, self._tick)
            if args.smoke:
                self.root.after(int(args.smoke * 1000), self.root.destroy)

        # -- costruzione widget --------------------------------------------

        def _build_toolbar(self):
            bar = tk.Frame(self.root, bg=BG)
            bar.pack(fill="x", padx=12, pady=(10, 4))
            tk.Label(bar, text="GPU Monitor", bg=BG, fg=FG,
                     font=("Segoe UI", 14, "bold")).pack(side="left")
            tk.Label(bar, text="storico sessione · campiona ogni 1 s",
                     bg=BG, fg=SUB, font=("Segoe UI", 9)).pack(
                side="left", padx=10, pady=(4, 0))

            right = tk.Frame(bar, bg=BG)
            right.pack(side="right")
            self.show_idle = tk.BooleanVar(value=False)
            ttk.Checkbutton(right, text="mostra inattivi",
                            variable=self.show_idle).pack(
                side="right", padx=(10, 0))
            tk.Label(right, text="finestra grafico:", bg=BG,
                     fg=SUB).pack(side="right", padx=(0, 6))
            self.window_var = tk.StringVar(value="10 m")
            cb = ttk.Combobox(right, textvariable=self.window_var, width=8,
                              state="readonly",
                              values=[w[0] for w in WINDOWS])
            cb.pack(side="right")
            cb.bind("<<ComboboxSelected>>", lambda e: self._redraw_charts())

        def _build_cards_area(self):
            self.cards_frame = tk.Frame(self.root, bg=BG)
            self.cards_frame.pack(fill="x", padx=12, pady=4)

        def _build_tree(self):
            cols = ("processo", "descrizione", "gpu", "vram_ded",
                    "vram_shared", "util", "pid", "path")
            headers = {"processo": "Processo", "descrizione": "Descrizione",
                       "gpu": "GPU", "vram_ded": "VRAM dedicata",
                       "vram_shared": "VRAM shared", "util": "Util. GPU",
                       "pid": "PID", "path": "Path"}
            wrap = tk.Frame(self.root, bg=BG)
            wrap.pack(fill="both", expand=True, padx=12, pady=4)
            self.tree = ttk.Treeview(wrap, columns=cols, show="headings")
            for c in cols:
                self.tree.heading(c, text=headers[c],
                                  command=lambda cc=c: self._sort_by(cc))
                anchor = "e" if c in ("vram_ded", "vram_shared", "util", "pid") else "w"
                width = {"processo": 180, "descrizione": 210, "gpu": 150,
                         "vram_ded": 105, "vram_shared": 105, "util": 80,
                         "pid": 60, "path": 340}[c]
                self.tree.column(c, width=width, anchor=anchor,
                                 stretch=(c in ("processo", "descrizione",
                                                "gpu", "path")))
            vsb = ttk.Scrollbar(wrap, orient="vertical", command=self.tree.yview)
            self.tree.configure(yscrollcommand=vsb.set)
            self.tree.pack(side="left", fill="both", expand=True)
            vsb.pack(side="right", fill="y")
            self.ctx_menu = tk.Menu(self.root, tearoff=0, bg=CARD, fg=FG,
                                    activebackground="#14351a",
                                    activeforeground=FG, relief="flat", bd=0)
            self.ctx_menu.add_command(label="Termina processo",
                                      command=self._kill_selected)
            self.tree.bind("<Button-3>", self._tree_right_click)
            self.tree.bind("<Delete>", lambda e: self._kill_selected())

        def _build_statusbar(self):
            self.status = tk.Label(self.root, text="avvio in corso…",
                                   bg=CARD, fg=SUB, anchor="w",
                                   font=("Segoe UI", 9), padx=10, pady=4)
            self.status.pack(fill="x", side="bottom")

        def _make_card(self, ad):
            frame = tk.Frame(self.cards_frame, bg=CARD,
                             highlightbackground=CARD_EDGE,
                             highlightthickness=1)
            frame.pack(side="left", fill="x", expand=True, padx=(0, 8), pady=2)
            inner = tk.Frame(frame, bg=CARD)
            inner.pack(fill="x", padx=12, pady=10)

            name_lbl = tk.Label(inner, text=ad["name"], bg=CARD, fg=FG,
                                font=("Segoe UI", 11, "bold"), anchor="w")
            name_lbl.pack(fill="x")
            big_lbl = tk.Label(inner, text="—", bg=CARD, fg=ACCENT,
                               font=("Consolas", 22, "bold"), anchor="w")
            big_lbl.pack(fill="x")
            detail_lbl = tk.Label(inner, text="", bg=CARD, fg=SUB,
                                  font=("Segoe UI", 9), anchor="w")
            detail_lbl.pack(fill="x")

            chart = tk.Canvas(inner, bg=CARD, height=64, highlightthickness=0)
            chart.pack(fill="x", pady=(6, 4))
            vram_bar = tk.Canvas(inner, bg=CARD, height=16, highlightthickness=0)
            vram_bar.pack(fill="x")
            vram_lbl = tk.Label(inner, text="", bg=CARD, fg=SUB,
                                font=("Segoe UI", 9), anchor="w")
            vram_lbl.pack(fill="x")

            self.cards[ad["key"]] = {
                "frame": frame, "name": name_lbl, "big": big_lbl,
                "detail": detail_lbl, "chart": chart,
                "vram_bar": vram_bar, "vram_lbl": vram_lbl,
            }

        # -- aggiornamento ------------------------------------------------------

        def _tick(self):
            try:
                got = None
                while True:
                    try:
                        got = self.queue.get_nowait()
                    except queue.Empty:
                        break
                if got is not None:
                    self.latest = got
                    self._update_ui(got)
            except Exception as e:  # noqa: BLE001
                self.smoke_errors.append(str(e))
            self._drain_ui()
            if self._exiting:
                # _drain_ui può aver chiamato _full_exit: root già distrutto,
                # toccare le widget qui genera TclError
                return
            self._apply_status()
            self.root.after(500, self._tick)

        def _update_ui(self, snap):
            # card: crea/rimuovi in base agli adapter presenti
            present = {a["key"] for a in snap["adapters"]}
            for key in list(self.cards):
                if key not in present:
                    self.cards[key]["frame"].destroy()
                    del self.cards[key]
            for ad in snap["adapters"]:
                if ad["key"] not in self.cards:
                    self._make_card(ad)
                self._update_card(ad)
            self._redraw_charts()
            self._update_tree(snap)
            errs = snap["errors"]
            txt = (f"Ultimo aggiornamento: {time.strftime('%H:%M:%S', time.localtime(snap['ts']))}"
                   f"  ·  {len(snap['processes'])} processi GPU"
                   f"  ·  {len(snap['adapters'])} adapter")
            if errs:
                txt += f"  ·  ⚠ {len(errs)} errori (vedi selftest)"
            self._last_status_txt = txt
            self._apply_status()

        def _update_card(self, ad):
            c = self.cards[ad["key"]]
            c["name"].configure(text=ad["name"])
            if ad["util"] is not None:
                c["big"].configure(text=f"{ad['util']:.0f}%".replace(".", ","),
                                   fg=ACCENT)
                detail = []
                if ad["temp"] is not None:
                    detail.append(f"{ad['temp']:.0f} °C")
                if ad["power_w"] is not None:
                    detail.append(f"{ad['power_w']:.0f} W")
                c["detail"].configure(text="  ·  ".join(detail))
            else:
                mem = (ad["dedicated"] or 0) + (ad["shared"] or 0)
                c["big"].configure(text=fmt_bytes(mem), fg=FG)
                c["detail"].configure(text="VRAM dedicata + shared")

            # barra VRAM
            bar = c["vram_bar"]
            bar.delete("all")
            w = max(bar.winfo_width(), 200)
            if ad["mem_total"]:
                frac = min(1.0, (ad["mem_used"] or 0) / ad["mem_total"])
                color = BAR_GREEN if frac < 0.6 else (
                    BAR_YELLOW if frac < 0.85 else BAR_RED)
                bar.create_rectangle(0, 2, w, 14, fill="#102010", outline="")
                if frac > 0:
                    bar.create_rectangle(0, 2, max(4, w * frac), 14,
                                         fill=color, outline="")
                bar.create_text(6, 8, anchor="w", fill=FG,
                                font=("Segoe UI", 8),
                                text=f"VRAM {fmt_bytes(ad['mem_used'])} / "
                                     f"{fmt_bytes(ad['mem_total'])}")
            else:
                c["vram_lbl"].configure(
                    text=f"dedicata {fmt_bytes(ad['dedicated'])}"
                         f" · shared {fmt_bytes(ad['shared'])}")

        def _window_seconds(self):
            for label, secs in WINDOWS:
                if self.window_var.get() == label:
                    return secs
            return 600

        def _redraw_charts(self):
            if self.latest is None:
                return
            now = self.latest["ts"]
            secs = self._window_seconds()
            t_from = now - secs if secs else None
            for ad in self.latest["adapters"]:
                c = self.cards.get(ad["key"])
                if not c:
                    continue
                hist = self.sampler.history.get(ad["key"])
                if not hist:
                    continue
                if ad["util"] is not None:
                    pts = [(t, v) for (t, v, _) in hist
                           if v is not None and (t_from is None or t >= t_from)]
                    self._draw_chart(c["chart"], pts, 0.0, 100.0, ACCENT,
                                     suffix="%")
                else:
                    pts = [(t, v) for (t, _, v) in hist
                           if (t_from is None or t >= t_from)]
                    vmax = max([v for _, v in pts], default=0)
                    self._draw_chart(c["chart"], pts, 0.0, max(vmax, 1),
                                     "#00e5ff", suffix="")

        def _draw_chart(self, canvas, pts, vmin, vmax, color, suffix=""):
            canvas.delete("all")
            w = canvas.winfo_width()
            h = 64
            if w < 20:
                return
            if len(pts) < 2:
                canvas.create_text(w // 2, h // 2, fill=SUB,
                                   font=("Segoe UI", 8),
                                   text="in attesa dei dati…")
                return
            t0, t1 = pts[0][0], pts[-1][0]
            span = max(t1 - t0, 1e-6)
            rng = max(vmax - vmin, 1e-9)

            def xy(t, v):
                x = (t - t0) / span * (w - 2) + 1
                y = h - 3 - (v - vmin) / rng * (h - 10)
                return x, y

            # griglia 50%
            if vmax == 100.0:
                for gv in (25, 50, 75):
                    _, gy = xy(t0, gv)
                    canvas.create_line(0, gy, w, gy, fill=GRID)
            poly = [xy(*pts[0])]
            for p in pts:
                poly.append(xy(*p))
            poly += [xy(t1, vmin), xy(t0, vmin)]
            flat = [coord for p in poly for coord in p]
            canvas.create_polygon(flat, fill=color, outline="", stipple="gray50")
            line = [xy(*p) for p in pts]
            flat_line = [coord for p in line for coord in p]
            canvas.create_line(flat_line, fill=color, width=2)
            last_v = pts[-1][1]
            canvas.create_text(w - 4, 4, anchor="ne", fill=FG,
                               font=("Consolas", 9),
                               text=fmt_pct(last_v) if suffix == "%"
                               else fmt_bytes(last_v))

        def _update_tree(self, snap):
            show_idle = self.show_idle.get()
            rows = []
            name_by_key = {a["key"]: a["name"] for a in snap["adapters"]}
            for prow in snap["processes"]:
                for e in prow["entries"]:
                    idle = (e["dedicated"] + e["shared"] < 1024 * 1024
                            and e["util"] < 0.5)
                    if idle and not show_idle:
                        continue
                    rows.append((prow["name"], prow.get("desc", ""),
                                 name_by_key.get(e["key"], "?"),
                                 e["dedicated"], e["shared"], e["util"],
                                 prow["pid"], prow.get("path", "")))
            if self.sort_col is not None:
                keymap = {"processo": 0, "descrizione": 1, "gpu": 2,
                          "vram_ded": 3, "vram_shared": 4, "util": 5,
                          "pid": 6, "path": 7}
                idx = keymap[self.sort_col]
                rows.sort(key=lambda r: (str(r[idx]).lower()
                                         if idx in (0, 1, 7) else r[idx]),
                          reverse=self.sort_desc)
            self.tree.delete(*self.tree.get_children())
            for r in rows:
                self.tree.insert("", "end", values=(
                    r[0], r[1], r[2], fmt_bytes(r[3]), fmt_bytes(r[4]),
                    fmt_pct(r[5]), r[6], r[7]))

        def _sort_by(self, col):
            if self.sort_col == col:
                self.sort_desc = not self.sort_desc
            else:
                self.sort_col = col
                self.sort_desc = col not in ("processo", "descrizione",
                                             "gpu", "path")
            if self.latest:
                self._update_tree(self.latest)

        # -- messaggi di stato --------------------------------------------------

        def _set_status(self, msg, secs=6.0):
            self._status_override = (msg, time.monotonic() + secs)
            self.status.configure(text=msg)

        def _apply_status(self):
            ov = self._status_override
            if ov is not None:
                if time.monotonic() < ov[1]:
                    if self.status.cget("text") != ov[0]:
                        self.status.configure(text=ov[0])
                    return
                self._status_override = None
            if self.status.cget("text") != self._last_status_txt:
                self.status.configure(text=self._last_status_txt)

        # -- coda UI cross-thread (pystray, worker di kill) ----------------------

        def _post_ui(self, kind, data=None):
            self._ui_queue.put((kind, data))

        def _drain_ui(self):
            while True:
                try:
                    kind, data = self._ui_queue.get_nowait()
                except queue.Empty:
                    break
                if kind == "tray_show":
                    self.root.deiconify()
                    self.root.attributes("-topmost", True)
                    self.root.after(300, lambda: self.root.attributes(
                        "-topmost", False))
                    self.root.lift()
                    self.root.focus_force()
                elif kind == "tray_quit":
                    self._full_exit()
                elif kind == "status":
                    self._set_status(data[0], data[1])

        # -- terminazione processo ------------------------------------------------

        def _tree_right_click(self, event):
            iid = self.tree.identify_row(event.y)
            if not iid:
                return
            if iid not in self.tree.selection():
                self.tree.selection_set(iid)
                self.tree.focus(iid)
            try:
                self.ctx_menu.tk_popup(event.x_root, event.y_root)
            finally:
                self.ctx_menu.grab_release()

        def _kill_selected(self):
            sel = self.tree.selection()
            if not sel:
                return
            vals = self.tree.item(sel[0], "values")
            if len(vals) < 7:
                return
            name, pid_s = str(vals[0]), str(vals[6])
            try:
                pid = int(pid_s)
            except ValueError:
                return
            if pid == 4:
                self._set_status("Impossibile terminare il processo "
                                 "System (PID 4).")
                return
            if psutil is None:
                self._post_ui("status", ("psutil non installato: termin "
                                         "processo non disponibile "
                                         "(pip install psutil).", 8))
                return
            if not messagebox.askyesno(
                    "Termina processo",
                    f"Terminare «{name}» (PID {pid})?\n\n"
                    "Eventuale lavoro non salvato verrà perso."):
                return
            threading.Thread(target=self._do_kill, args=(pid, name),
                             daemon=True).start()

        def _do_kill(self, pid, name):
            def report(msg):
                self._post_ui("status", (msg, 8))
            try:
                p = psutil.Process(pid)
                p.terminate()
                try:
                    p.wait(timeout=3)
                    report(f"Processo {name} (PID {pid}) terminato.")
                except psutil.TimeoutExpired:
                    p.kill()
                    p.wait(timeout=3)
                    report(f"Processo {name} (PID {pid}) terminato "
                           "forzatamente (kill).")
            except psutil.NoSuchProcess:
                report(f"Il processo (PID {pid}) non esiste più.")
            except psutil.AccessDenied:
                report(f"Accesso negato per {name} (PID {pid}): riprova da "
                       f"prompt come amministratore "
                       f"(taskkill /PID {pid} /F).")
            except Exception as e:  # noqa: BLE001
                report(f"Errore terminando PID {pid}: {e}")

        # -- tray icon -------------------------------------------------------------

        def _setup_tray(self):
            if args.smoke:
                return
            if pystray is None:
                self._post_ui("status", ("pystray non installato: tray icon "
                                         "disattivata (pip install pystray).",
                                         10))
                return
            try:
                menu = pystray.Menu(
                    pystray.MenuItem("Mostra GPU Monitor",
                                     lambda: self._post_ui("tray_show"),
                                     default=True),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem(lambda item: self._tray_info_label(),
                                     None, enabled=False),
                    pystray.Menu.SEPARATOR,
                    pystray.MenuItem("Uscita",
                                     lambda: self._post_ui("tray_quit")),
                )
                self.tray = pystray.Icon(
                    "gpu_monitor", self._make_tray_image(),
                    self._tray_tooltip(), menu)

                def tray_setup(ic):
                    # con setup custom pystray richiede visible=True esplicito
                    try:
                        ic.visible = True
                    finally:
                        self._tray_ready.set()

                self.tray.run_detached(setup=tray_setup)
            except Exception as e:  # noqa: BLE001
                self.tray = None
                self._post_ui("status",
                              (f"tray icon non disponibile: {e}", 10))

        def _primary_adapter(self):
            """L'adapter con più VRAM totale: è quello mostrato nel tray."""
            best = None
            for ad in (self.latest["adapters"] if self.latest else []):
                if ad["mem_total"] and (best is None
                                        or ad["mem_total"] > best["mem_total"]):
                    best = ad
            return best

        def _tray_tooltip(self):
            if not self.latest or not self.latest["adapters"]:
                return "GPU Monitor — in attesa dei dati…"
            lines = []
            for ad in self.latest["adapters"]:
                if ad["mem_total"]:
                    used = ad["mem_used"] or 0
                    lines.append(f"{ad['name']}: in uso {fmt_bytes(used)}"
                                 f" / {fmt_bytes(ad['mem_total'])}")
                else:
                    lines.append(f"{ad['name']}: dedicata "
                                 f"{fmt_bytes(ad['dedicated'])}")
            return "\n".join(["GPU Monitor — VRAM", *lines])

        def _tray_info_label(self):
            ad = self._primary_adapter()
            if ad is None or not ad["mem_total"]:
                return "VRAM: in attesa dei dati…"
            used = ad["mem_used"] or 0
            return (f"VRAM in uso: {fmt_bytes(used)}"
                    f" / {fmt_bytes(ad['mem_total'])}")

        def _make_tray_image(self):
            # La tray di Windows mostra le icone a ~16-20 px: il disegno è un
            # chip scuro con i GB di VRAM impegnati grandi e grassetto, che
            # resta leggibile dopo il downscale. "impegnata/totale" non ci
            # starebbe (4 glifi restano illeggibili a 16 px): valori esatti
            # nel tooltip e nella voce del menu.
            from PIL import Image, ImageDraw, ImageFont
            img = Image.new("RGBA", (32, 32), (0, 0, 0, 0))
            d = ImageDraw.Draw(img)
            d.rounded_rectangle((1, 1, 30, 30), radius=6,
                                fill=(13, 19, 13, 255))
            ad = self._primary_adapter()
            if ad is not None and ad["mem_total"]:
                used = ad["mem_used"] or 0
                frac = min(1.0, used / ad["mem_total"])
                # verde neon: a 16 px i toni medi spariscono sul fondo scuro
                color = (57, 255, 20) if frac < 0.6 else (
                    (255, 230, 0) if frac < 0.85 else (255, 59, 92))
                text = f"{used / (1024 ** 3):.0f}"
                size = 24 if len(text) <= 2 else 17
                try:
                    font = ImageFont.truetype("C:/Windows/Fonts/segoeuib.ttf",
                                              size)
                except OSError:
                    font = ImageFont.load_default(size=size)
                d.text((16, 16), text, font=font, fill=color, anchor="mm")
            return img

        def _tray_update(self):
            if self.tray is not None:
                try:
                    ad = self._primary_adapter()
                    sig = None
                    if ad is not None and ad["mem_total"]:
                        used = ad["mem_used"] or 0
                        frac = min(1.0, used / ad["mem_total"])
                        bucket = 0 if frac < 0.6 else (1 if frac < 0.85 else 2)
                        sig = (int(round(used / (1024 ** 3))), bucket)
                    tooltip = self._tray_tooltip()
                    if sig != self._tray_icon_sig:
                        self._tray_icon_sig = sig
                        self.tray.icon = self._make_tray_image()
                    if tooltip != self._tray_tooltip_cache:
                        self._tray_tooltip_cache = tooltip
                        self.tray.title = tooltip
                        self.tray.update_menu()
                except Exception:  # noqa: BLE001
                    pass
            self.root.after(5000, self._tray_update)

        # -- chiusura ----------------------------------------------------------------

        def _on_close(self):
            if self.tray is not None:
                self.root.withdraw()
                if not self._tray_notified:
                    self._tray_notified = True
                    try:
                        self.tray.notify(
                            "GPU Monitor continua a monitorare in "
                            "background.", "Minimizzato nel tray")
                    except Exception:  # noqa: BLE001
                        pass
                return
            self._full_exit()

        def _full_exit(self):
            if self._exiting:
                return
            self._exiting = True
            self.sampler.stop()
            if self.tray is not None:
                try:
                    # il thread di pystray non è daemon: va fermato esplicitamente
                    self._tray_ready.wait(timeout=3.0)
                    self.tray.stop()
                except Exception:  # noqa: BLE001
                    pass
            self.root.destroy()

    root = tk.Tk()
    app = App(root)
    if args.smoke:
        root.report_callback_exception = lambda *exc: (
            app.smoke_errors.append(repr(exc)), root.destroy())
    root.mainloop()
    return app


# ----------------------------------------------------------------------------
# Modalità CLI
# ----------------------------------------------------------------------------

def run_selftest():
    q = queue.Queue(maxsize=8)
    s = Sampler(q)
    s.start()
    last = None
    t_end = time.time() + 30
    while time.time() < t_end and s.snap_count < 3:
        try:
            last = q.get(timeout=5)
        except queue.Empty:
            if s.stop_event.is_set():
                break
    s.stop()
    if last is None:
        print(json.dumps({"error": "nessun campione ricevuto",
                          "sampler_errors": list(s.errors)},
                         ensure_ascii=False))
        return 1
    top = []
    for prow in last["processes"][:12]:
        top.append({"pid": prow["pid"], "name": prow["name"],
                    "descrizione": prow.get("desc", ""),
                    "path": prow.get("path", ""),
                    "entries": prow["entries"]})
    print(json.dumps({"ts": last["ts"], "adapters": last["adapters"],
                      "processi": top, "errori": last["errors"]},
                     ensure_ascii=False, indent=1))
    return 0


def main():
    # Senza AUMID esplicito Windows 11 raggruppa la finestra sotto
    # pythonw.exe e mostra l'icona dell'interprete, ignorando iconbitmap().
    if sys.platform == "win32":
        try:
            ctypes.windll.shell32.SetCurrentProcessExplicitAppUserModelID(
                "CarloMaker.GpuMonitor")
        except Exception:  # noqa: BLE001
            pass

    parser = argparse.ArgumentParser(description="Monitor GPU/VRAM/processi")
    parser.add_argument("--selftest", action="store_true",
                        help="3 campioni, JSON in stdout, senza GUI")
    parser.add_argument("--smoke", type=int, metavar="N", default=0,
                        help="avvia la GUI per N secondi e verifica")
    args = parser.parse_args()

    if args.selftest:
        return run_selftest()

    app = build_gui(args)
    if args.smoke:
        if app.smoke_errors:
            print("SMOKE FAILED:", app.smoke_errors)
            return 1
        if app.sampler.snap_count < max(2, args.smoke - 4):
            print(f"SMOKE FAILED: soli {app.sampler.snap_count} campioni in "
                  f"{args.smoke}s")
            return 1
        print(f"SMOKE OK: {app.sampler.snap_count} campioni in {args.smoke}s")
    return 0


if __name__ == "__main__":
    sys.exit(main())