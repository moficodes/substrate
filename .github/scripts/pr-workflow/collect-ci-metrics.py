#!/usr/bin/env python3
# Copyright 2026 The Agent Substrate Authors
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#      http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

"""Lightweight CI resource utilization collector for GitHub Actions runners.

Samples /proc/meminfo, /proc/stat, /proc/loadavg, /proc/pressure/*, disk,
process RSS buckets (including containerized processes), and (in e2e mode)
Kubernetes pod states including deletionTimestamp-based Terminating counts.
"""
import csv
import json
import os
import re
import signal
import subprocess
import sys
import time

MODE = sys.argv[1] if len(sys.argv) > 1 else "unit"  # "e2e" or "unit"
OUT_DIR = sys.argv[2] if len(sys.argv) > 2 else "/tmp/telemetry"
os.makedirs(OUT_DIR, exist_ok=True)

STOP = False


def handle_stop(signum, frame):
    global STOP
    STOP = True


signal.signal(signal.SIGTERM, handle_stop)
signal.signal(signal.SIGINT, handle_stop)


def read_meminfo():
    out = {}
    with open("/proc/meminfo") as f:
        for line in f:
            parts = line.split()
            if len(parts) >= 2:
                out[parts[0].rstrip(":")] = int(parts[1])  # KiB
    return out


def read_cpu_stat():
    with open("/proc/stat") as f:
        parts = f.readline().split()[1:]
    vals = [int(x) for x in parts[:8]]
    # user, nice, system, idle, iowait, irq, softirq, steal
    idle = vals[3] + vals[4]
    total = sum(vals)
    user = vals[0] + vals[1]
    sys_t = vals[2] + vals[5] + vals[6] + vals[7]
    iowait = vals[4]
    return total, idle, user, sys_t, iowait


def read_psi(kind):
    path = f"/proc/pressure/{kind}"
    res = {"some10": 0.0, "full10": 0.0, "some_us": 0, "full_us": 0}
    if not os.path.exists(path):
        return res
    try:
        with open(path) as f:
            for line in f:
                parts = line.split()
                if not parts:
                    continue
                prefix = parts[0]
                kv = dict(p.split("=", 1) for p in parts[1:] if "=" in p)
                if prefix in ("some", "full"):
                    res[f"{prefix}10"] = float(kv.get("avg10", 0.0))
                    res[f"{prefix}_us"] = int(kv.get("total", 0))
    except Exception:
        pass
    return res


def read_disk_mb(path="/"):
    try:
        st = os.statvfs(path)
        total = (st.f_blocks * st.f_frsize) / (1024 * 1024)
        avail = (st.f_bavail * st.f_frsize) / (1024 * 1024)
        used = total - (st.f_bfree * st.f_frsize) / (1024 * 1024)
        return round(used, 1), round(avail, 1)
    except Exception:
        return 0.0, 0.0


def read_procs():
    buckets = {
        "ko": [0, 0],
        "go": [0, 0],
        "testbin": [0, 0],
        "chv": [0, 0],
        "runsc": [0, 0],
        "atelet": [0, 0],
        "ateapi": [0, 0],
        "envoy": [0, 0],
        "pg": [0, 0],
        "containerd": [0, 0],
    }
    total_procs = 0
    top_seen = {}  # comm -> max_rss_kb
    try:
        out = subprocess.check_output(
            ["ps", "-eo", "rss=,comm=,args="], text=True, stderr=subprocess.DEVNULL
        )
        for line in out.splitlines():
            line = line.strip()
            if not line:
                continue
            parts = line.split(None, 2)
            if len(parts) < 2:
                continue
            rss_kb = int(parts[0])
            comm = parts[1]
            args = parts[2] if len(parts) > 2 else comm
            total_procs += 1
            if rss_kb > top_seen.get(comm, 0):
                top_seen[comm] = rss_kb

            if comm == "ko" or " ko " in f" {args} " or "/ko " in args:
                buckets["ko"][0] += 1
                buckets["ko"][1] += rss_kb
            elif comm.endswith(".test") or ".test " in args:
                buckets["testbin"][0] += 1
                buckets["testbin"][1] += rss_kb
            elif comm in ("go", "compile", "link", "cgo", "asm"):
                buckets["go"][0] += 1
                buckets["go"][1] += rss_kb
            elif "cloud-hyperviso" in comm or "cloud-hypervisor" in args:
                buckets["chv"][0] += 1
                buckets["chv"][1] += rss_kb
            elif comm.startswith("runsc"):
                buckets["runsc"][0] += 1
                buckets["runsc"][1] += rss_kb
            elif comm.startswith("atelet") or comm.startswith("ateworker"):
                buckets["atelet"][0] += 1
                buckets["atelet"][1] += rss_kb
            elif comm.startswith("ate-api") or comm == "ateapi":
                buckets["ateapi"][0] += 1
                buckets["ateapi"][1] += rss_kb
            elif comm == "envoy":
                buckets["envoy"][0] += 1
                buckets["envoy"][1] += rss_kb
            elif comm == "postgres":
                buckets["pg"][0] += 1
                buckets["pg"][1] += rss_kb
            elif "containerd" in comm or comm == "dockerd":
                buckets["containerd"][0] += 1
                buckets["containerd"][1] += rss_kb
    except Exception:
        pass

    docker_cnt = 0
    try:
        dout = subprocess.check_output(
            ["docker", "ps", "-q"], text=True, stderr=subprocess.DEVNULL, timeout=3
        )
        docker_cnt = len([x for x in dout.splitlines() if x.strip()])
    except Exception:
        pass

    return total_procs, buckets, docker_cnt, top_seen


def read_pods():
    res = {
        "total": 0,
        "running": 0,
        "pending": 0,
        "creating": 0,
        "terminating": 0,
        "failed": 0,
        "oom": 0,
        "worker_total": 0,
        "worker_terminating": 0,
    }
    try:
        out = subprocess.check_output(
            [
                "kubectl",
                "--context",
                "kind-kind",
                "get",
                "pods",
                "-A",
                "-o",
                'jsonpath={range .items[*]}{.metadata.namespace}|{.metadata.name}|{.status.phase}|{.metadata.deletionTimestamp}|{.metadata.labels.ate\\.dev/worker-pool}|{range .status.containerStatuses[*]}{.state.waiting.reason},{.lastState.terminated.reason},{.state.terminated.reason};{end}{"\\n"}{end}',
            ],
            text=True,
            stderr=subprocess.DEVNULL,
            timeout=5,
        )
        for line in out.splitlines():
            if not line.strip():
                continue
            parts = line.split("|")
            if len(parts) < 6:
                continue
            _, _, phase, del_ts, wp_lbl, reasons = parts[:6]
            res["total"] += 1
            is_term = bool(del_ts.strip())
            is_worker = bool(wp_lbl.strip())
            if is_worker:
                res["worker_total"] += 1
                if is_term:
                    res["worker_terminating"] += 1
            if is_term:
                res["terminating"] += 1
            elif phase == "Running":
                res["running"] += 1
            elif phase == "Pending":
                res["pending"] += 1
            elif phase in ("Failed", "Unknown"):
                res["failed"] += 1
            if "ContainerCreating" in reasons or "PodInitializing" in reasons:
                res["creating"] += 1
            if "OOMKilled" in reasons:
                res["oom"] += 1
    except Exception:
        pass
    return res


def main():
    start_t = time.monotonic()
    prev_cpu = read_cpu_stat()
    init_psi_mem = read_psi("memory")
    init_psi_cpu = read_psi("cpu")
    init_psi_io = read_psi("io")

    sys_f = open(os.path.join(OUT_DIR, "sys.csv"), "w", newline="")
    sys_w = csv.writer(sys_f)
    sys_w.writerow([
        "ts_sec", "mem_total_mb", "mem_avail_mb", "mem_used_mb", "mem_used_pct",
        "mem_free_mb", "cached_mb", "anon_mb", "shmem_mb", "slab_mb",
        "swap_total_mb", "swap_used_mb",
        "cpu_busy_pct", "cpu_user_pct", "cpu_sys_pct", "cpu_iowait_pct", "load1",
        "psi_mem_some10", "psi_mem_full10", "psi_mem_some_us", "psi_mem_full_us",
        "psi_cpu_some10", "psi_cpu_some_us",
        "psi_io_some10", "psi_io_full10", "psi_io_some_us", "psi_io_full_us",
        "disk_used_mb", "disk_avail_mb",
    ])

    procs_f = open(os.path.join(OUT_DIR, "procs.csv"), "w", newline="")
    procs_w = csv.writer(procs_f)
    procs_w.writerow([
        "ts_sec", "total_procs", "docker_cnt",
        "ko_cnt", "ko_rss_mb", "go_cnt", "go_rss_mb",
        "testbin_cnt", "testbin_rss_mb", "chv_cnt", "chv_rss_mb",
        "runsc_cnt", "runsc_rss_mb", "atelet_cnt", "atelet_rss_mb",
        "ateapi_cnt", "ateapi_rss_mb",
        "envoy_cnt", "envoy_rss_mb", "pg_cnt", "pg_rss_mb",
        "containerd_cnt", "containerd_rss_mb",
    ])

    pods_f = None
    pods_w = None
    if MODE == "e2e":
        pods_f = open(os.path.join(OUT_DIR, "pods.csv"), "w", newline="")
        pods_w = csv.writer(pods_f)
        pods_w.writerow([
            "ts_sec", "pods_total", "pods_running", "pods_pending",
            "pods_creating", "pods_terminating", "pods_failed", "pods_oom",
            "worker_pods_total", "worker_pods_terminating",
        ])

    global_top_rss = {}
    tick = 0
    while not STOP:
        now = time.monotonic() - start_t
        m = read_meminfo()
        mt = m.get("MemTotal", 0) / 1024.0
        ma = m.get("MemAvailable", 0) / 1024.0
        mu = mt - ma
        mp = (mu / mt * 100.0) if mt > 0 else 0.0
        mf = m.get("MemFree", 0) / 1024.0
        mc = (m.get("Cached", 0) + m.get("Buffers", 0)) / 1024.0
        manon = m.get("AnonPages", 0) / 1024.0
        mshm = m.get("Shmem", 0) / 1024.0
        mslab = m.get("Slab", 0) / 1024.0
        st = m.get("SwapTotal", 0) / 1024.0
        su = (m.get("SwapTotal", 0) - m.get("SwapFree", 0)) / 1024.0

        cur_cpu = read_cpu_stat()
        dt = max(1, cur_cpu[0] - prev_cpu[0])
        cpu_busy = (1.0 - (cur_cpu[1] - prev_cpu[1]) / dt) * 100.0
        cpu_user = ((cur_cpu[2] - prev_cpu[2]) / dt) * 100.0
        cpu_sys = ((cur_cpu[3] - prev_cpu[3]) / dt) * 100.0
        cpu_iow = ((cur_cpu[4] - prev_cpu[4]) / dt) * 100.0
        prev_cpu = cur_cpu

        with open("/proc/loadavg") as lf:
            load1 = float(lf.read().split()[0])

        pm = read_psi("memory")
        pc = read_psi("cpu")
        pi = read_psi("io")
        du, da = read_disk_mb("/")

        sys_w.writerow([
            round(now, 1), round(mt, 1), round(ma, 1), round(mu, 1), round(mp, 2),
            round(mf, 1), round(mc, 1), round(manon, 1), round(mshm, 1), round(mslab, 1),
            round(st, 1), round(su, 1),
            round(cpu_busy, 1), round(cpu_user, 1), round(cpu_sys, 1), round(cpu_iow, 1), round(load1, 2),
            pm["some10"], pm["full10"], pm["some_us"] - init_psi_mem["some_us"], pm["full_us"] - init_psi_mem["full_us"],
            pc["some10"], pc["some_us"] - init_psi_cpu["some_us"],
            pi["some10"], pi["full10"], pi["some_us"] - init_psi_io["some_us"], pi["full_us"] - init_psi_io["full_us"],
            du, da,
        ])
        sys_f.flush()

        if tick % 2 == 0:  # every 4s
            tp, b, dc, top_seen = read_procs()
            for k, v in top_seen.items():
                if v > global_top_rss.get(k, 0):
                    global_top_rss[k] = v
            procs_w.writerow([
                round(now, 1), tp, dc,
                b["ko"][0], round(b["ko"][1] / 1024.0, 1),
                b["go"][0], round(b["go"][1] / 1024.0, 1),
                b["testbin"][0], round(b["testbin"][1] / 1024.0, 1),
                b["chv"][0], round(b["chv"][1] / 1024.0, 1),
                b["runsc"][0], round(b["runsc"][1] / 1024.0, 1),
                b["atelet"][0], round(b["atelet"][1] / 1024.0, 1),
                b["ateapi"][0], round(b["ateapi"][1] / 1024.0, 1),
                b["envoy"][0], round(b["envoy"][1] / 1024.0, 1),
                b["pg"][0], round(b["pg"][1] / 1024.0, 1),
                b["containerd"][0], round(b["containerd"][1] / 1024.0, 1),
            ])
            procs_f.flush()

            if pods_w is not None:
                pd = read_pods()
                pods_w.writerow([
                    round(now, 1), pd["total"], pd["running"], pd["pending"],
                    pd["creating"], pd["terminating"], pd["failed"], pd["oom"],
                    pd["worker_total"], pd["worker_terminating"],
                ])
                pods_f.flush()

        tick += 1
        for _ in range(10):
            if STOP:
                break
            time.sleep(0.2)

    sys_f.close()
    procs_f.close()
    if pods_f is not None:
        pods_f.close()

    post = {
        "mode": MODE,
        "duration_sec": round(time.monotonic() - start_t, 1),
        "nproc": os.cpu_count(),
        "top_rss_mb": [
            {"comm": k, "max_rss_mb": round(v / 1024.0, 1)}
            for k, v in sorted(global_top_rss.items(), key=lambda x: -x[1])[:20]
        ],
    }
    try:
        res = subprocess.run(
            ["sudo", "-n", "dmesg", "-T"], text=True, capture_output=True, timeout=5
        )
        if res.returncode != 0:
            res = subprocess.run(["dmesg", "-T"], text=True, capture_output=True, timeout=5)
        oom_lines = [
            l for l in res.stdout.splitlines()
            if re.search(r"oom|killed process|out of memory|memory cgroup", l, re.I)
        ]
        post["dmesg_oom_count"] = len(oom_lines)
        post["dmesg_oom_lines"] = oom_lines[-20:]
    except Exception as e:
        post["dmesg_err"] = str(e)

    try:
        ds = subprocess.run(
            ["docker", "stats", "--no-stream", "--format", "{{.Name}}|{{.MemUsage}}|{{.MemPerc}}|{{.CPUPerc}}"],
            text=True, capture_output=True, timeout=5,
        )
        post["docker_stats_post"] = [l for l in ds.stdout.splitlines() if l.strip()]
    except Exception:
        pass

    if MODE == "e2e":
        try:
            ev = subprocess.run(
                ["kubectl", "--context", "kind-kind", "get", "events", "-A", "--no-headers"],
                text=True, capture_output=True, timeout=10,
            ).stdout
            bad_ev = [
                l for l in ev.splitlines()
                if re.search(r"OOM|Evict|SystemOOM|FailedScheduling|BackOff|Killing", l, re.I)
            ]
            post["k8s_pressure_events_count"] = len(bad_ev)
            post["k8s_pressure_events"] = bad_ev[-40:]
        except Exception as e:
            post["k8s_events_err"] = str(e)

    with open(os.path.join(OUT_DIR, "post.json"), "w") as pf:
        json.dump(post, pf, indent=2)


if __name__ == "__main__":
    main()
