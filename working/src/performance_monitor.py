"""Low-overhead, metadata-only performance sampling for a bot process."""
from __future__ import annotations

import asyncio
import logging
import os
import resource
import time
from src import performance_events
from pathlib import Path

logger = logging.getLogger(__name__)


class PerformanceMonitor:
    def __init__(self, *, machine_id: str, enabled: bool = True, interval: float = 10.0):
        self.machine_id, self.enabled, self.interval = machine_id, enabled, max(5.0, interval)
        self.latest = {"machine_id": machine_id, "enabled": enabled, "available": False}
        self._last_cpu = self._last_cores = self._task = None

    @staticmethod
    def _read(path):
        try: return Path(path).read_text()
        except OSError: return None

    def sample(self, client, voice_service, _tts_manager, music_mode_guilds, mixed_mode_guilds):
        if not self.enabled: return self.latest
        rows = [x.split() for x in (self._read("/proc/stat") or "").splitlines() if x.startswith("cpu")]
        data = {"machine_id": self.machine_id, "enabled": True, "available": True, "collected_at": int(time.time())}
        if rows:
            pairs = []
            for row in rows:
                nums = [int(x) for x in row[1:] if x.isdigit()]; pairs.append((sum(nums), nums[3] + (nums[4] if len(nums) > 4 else 0)))
            if self._last_cpu:
                total, idle = pairs[0][0]-self._last_cpu[0], pairs[0][1]-self._last_cpu[1]
                if total > 0: data["cpu_percent"] = round(100*(total-idle)/total, 1)
            if self._last_cores:
                data["cpu_per_core_percent"] = [round(100*(1-(idle-oi)/(total-ot)),1) for (total,idle),(ot,oi) in zip(pairs[1:],self._last_cores, strict=False) if total > ot]
            self._last_cpu, self._last_cores = pairs[0], pairs[1:]
        mem = {}
        for line in (self._read("/proc/meminfo") or "").splitlines():
            key, _, value = line.partition(":"); part = value.split()
            if part and part[0].isdigit(): mem[key] = int(part[0])*1024
        if mem.get("MemTotal"):
            available = mem.get("MemAvailable", mem["MemTotal"])
            data.update(memory_total_bytes=mem["MemTotal"], memory_available_bytes=available, memory_used_percent=round(100*(mem["MemTotal"]-available)/mem["MemTotal"],1), swap_used_bytes=max(0,mem.get("SwapTotal",0)-mem.get("SwapFree",0)))
        try: data["load_average"] = list(os.getloadavg())
        except OSError: pass
        try:
            fs=os.statvfs("/"); data["storage"]={"path":"/","total_bytes":fs.f_blocks*fs.f_frsize,"free_bytes":fs.f_bavail*fs.f_frsize}
        except OSError: pass
        network={"rx_bytes":0,"tx_bytes":0}
        for row in (self._read("/proc/net/dev") or "").splitlines()[2:]:
            fields=row.partition(":")[2].split()
            if len(fields)>=9: network["rx_bytes"]+=int(fields[0]); network["tx_bytes"]+=int(fields[8])
        data["network"] = network
        queues=getattr(voice_service,"pending_counts",{})
        data["bot"]={"guild_count":len(client.guilds),"voice_connections":len(client.voice_clients),"tts_pending":sum(queues.values()),"tts_active":len(getattr(voice_service,"workers",{})),"music_voice_connections":len(music_mode_guilds),"mixing_voice_connections":len(mixed_mode_guilds),"gateway_latency_ms":round(client.latency*1000,1) if getattr(client,"latency",None) is not None else None}
        reporter = getattr(client, "yomiage_anomaly_reporter", None)
        task_states = getattr(reporter, "supervisor_states", {})
        data["bot"].update(
            task_degraded=sum(state.get("status") == "DEGRADED" for state in task_states.values()),
            task_unavailable=sum(state.get("status") == "UNAVAILABLE" for state in task_states.values()),
            task_restarts=sum(int(state.get("restarts", 0)) for state in task_states.values()),
        )
        registry = getattr(self, "ambient_registry", None)
        if registry is not None:
            ambient = registry.metrics()
            ambient["process_cpu_seconds"] = round(
                resource.getrusage(resource.RUSAGE_SELF).ru_utime +
                resource.getrusage(resource.RUSAGE_SELF).ru_stime, 2)
            ambient["process_peak_rss_bytes"] = resource.getrusage(resource.RUSAGE_SELF).ru_maxrss * 1024
            data["ambient"] = ambient
            data["bot"]["ambient_voice_connections"] = ambient["voice_connections"]
            data["bot"]["ambient_layers"] = ambient["layers"]
        data["boot_id"] = performance_events.BOOT_ID
        data["events"] = performance_events.snapshot()
        congestion = getattr(self, "congestion_snapshot", None)
        if congestion is not None:
            data["congestion"] = dict(congestion)
        self.latest=data; return data

    async def run(self, *args):
        while True:
            try: self.sample(*args)
            except asyncio.CancelledError: raise
            except Exception:
                self.latest = {**self.latest, "available": False}
                logger.exception("Performance sample failed")
            await asyncio.sleep(self.interval)

    def start(self, *args):
        if self.enabled and (self._task is None or self._task.done()): self._task=asyncio.create_task(self.run(*args),name="performance-monitor")
        return self._task
