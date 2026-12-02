#!/usr/bin/env python3
"""
OS stress test: CPU + RAM + page-fault + scheduler + disk I/O, with logging.

Install:  pip install psutil numpy        (numpy optional but much heavier)

Profiles:
  standard : 1 CPU worker per core, parallel RAM bandwidth/random-access workers
  heavy    : standard + 2x CPU oversubscription + page-fault storm + pipe ping-pong
  max      : 4x CPU oversubscription + page-fault storm + lots of pipe ping-pong
             + disk I/O. Intended to make the OS struggle or freeze.

Examples:
  python stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
  python stress_test_max.py --profile heavy --duration 300

RUN THIS IN A VM (or on a machine with a snapshot / nothing unsaved).
The CSV is flushed + fsync'd every second, so after a hard freeze the last
row shows how long the OS survived. loop_jitter_ms shows how badly the
scheduler was starved (a 1 s sleep that took 9 s -> jitter 8000 ms).
"""

import os

# One BLAS thread per worker process; we create the parallelism ourselves.
os.environ.setdefault("OMP_NUM_THREADS", "1")
os.environ.setdefault("OPENBLAS_NUM_THREADS", "1")
os.environ.setdefault("MKL_NUM_THREADS", "1")

import argparse
import csv
import hashlib
import mmap
import multiprocessing as mp
import shutil
import tempfile
import time
import zlib

import psutil

try:
    import numpy as np
except ImportError:
    np = None

PAGE = 4096
PF_SIZE = 64 * 1024 * 1024  # per page-fault worker


# --------------------------------------------------------------------------
# CPU: matrix math (FMA/AVX) + transcendental floats + hashing + compression
# --------------------------------------------------------------------------
def cpu_worker(stop, size):
    blob = os.urandom(1 << 20)
    if np is not None:
        rng = np.random.default_rng()
        a = rng.random((size, size))
        b = rng.random((size, size))
        v = rng.random(2_000_000)
        while not stop.is_set():
            c = a @ b
            a = c / (np.abs(c).max() + 1e-9)
            if stop.is_set():
                break
            np.sin(v, out=v)
            np.exp(-np.abs(v), out=v)
            zlib.compress(blob, 6)
            hashlib.sha256(blob).digest()
    else:
        x = 123456789
        small = blob[:65536]
        while not stop.is_set():
            for _ in range(200_000):
                x = (x * 1664525 + 1013904223) & 0xFFFFFFFF
            hashlib.sha256(small).digest()
            zlib.compress(small, 6)


# --------------------------------------------------------------------------
# RAM: each worker owns a slice of the memory, copies it around (bandwidth)
# and scatter/gathers at random addresses (cache/TLB thrash)
# --------------------------------------------------------------------------
def mem_worker(stop, nbytes, ok, fail):
    try:
        if np is not None:
            arr = np.ones(nbytes, dtype=np.uint8)  # writes every page -> committed
        else:
            arr = bytearray(nbytes)
            arr[::PAGE] = b"\x01" * len(range(0, nbytes, PAGE))
    except MemoryError:
        with fail.get_lock():
            fail.value += 1
        return
    with ok.get_lock():
        ok.value += 1

    half = nbytes // 2
    if half < (2 << 20):
        while not stop.is_set():
            time.sleep(0.2)
        return
    chunk = min(32 << 20, half)

    if np is not None:
        a, b = arr[:half], arr[half:2 * half]
        while not stop.is_set():
            for i in range(0, half, chunk):
                if stop.is_set():
                    return
                np.copyto(a[i:i + chunk], b[i:i + chunk])
                np.copyto(b[i:i + chunk], a[i:i + chunk])
            idx = np.random.randint(0, nbytes, size=1_000_000)
            for _ in range(8):
                if stop.is_set():
                    return
                arr[idx] = arr[idx[::-1]] ^ 0x5A
    else:
        mv = memoryview(arr)
        while not stop.is_set():
            for i in range(0, half - chunk + 1, chunk):
                if stop.is_set():
                    return
                mv[i:i + chunk] = mv[half + i:half + i + chunk]
            for i in range(0, half - chunk + 1, chunk):
                if stop.is_set():
                    return
                mv[half + i:half + i + chunk] = mv[i:i + chunk]


# --------------------------------------------------------------------------
# Page-fault storm: map, touch every page, unmap, repeat (stresses the VM
# subsystem / page allocator / zeroing, not just RAM bandwidth)
# --------------------------------------------------------------------------
def pagefault_worker(stop):
    while not stop.is_set():
        try:
            m = mmap.mmap(-1, PF_SIZE)
            for i in range(0, PF_SIZE, PAGE):
                m[i] = 1
                if (i & 0xFFFFF) == 0 and stop.is_set():
                    break
            m.close()
        except (MemoryError, OSError, ValueError):
            time.sleep(0.1)


# --------------------------------------------------------------------------
# Scheduler / IPC: process pairs bouncing a message over a pipe forever
# (huge number of context switches + blocking/wakeups)
# --------------------------------------------------------------------------
def pipe_worker(stop, conn, starter):
    try:
        if starter:
            conn.send(b"x" * 64)
        while not stop.is_set():
            if conn.poll(0.2):
                conn.send(conn.recv())
    except (EOFError, OSError):
        pass


# --------------------------------------------------------------------------
# Disk: write a big file, fsync, read it back, repeat
# --------------------------------------------------------------------------
def io_worker(stop, mb, tmpdir):
    path = os.path.join(tmpdir, f"stress_io_{os.getpid()}.bin")
    data = os.urandom(1 << 20)
    try:
        while not stop.is_set():
            with open(path, "wb") as f:
                for _ in range(mb):
                    if stop.is_set():
                        break
                    f.write(data)
                f.flush()
                os.fsync(f.fileno())
            with open(path, "rb") as f:
                while not stop.is_set() and f.read(1 << 20):
                    pass
    except OSError:
        pass
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# --------------------------------------------------------------------------
# Sensors
# --------------------------------------------------------------------------
def read_cpu_temp():
    fn = getattr(psutil, "sensors_temperatures", None)
    if fn is None:
        return None
    try:
        temps = fn()
    except Exception:
        return None
    for name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
        if temps.get(name):
            return max(t.current for t in temps[name])
    vals = [t.current for entries in temps.values() for t in entries]
    return max(vals) if vals else None


def read_cpu_freq():
    try:
        f = psutil.cpu_freq()
        return f.current if f else None
    except Exception:
        return None


def raise_priority():
    try:
        p = psutil.Process()
        if os.name == "nt":
            p.nice(psutil.HIGH_PRIORITY_CLASS)
        else:
            p.nice(-10)
    except Exception:
        print("\n(could not raise monitor priority - needs root/admin)")


# --------------------------------------------------------------------------
# Main
# --------------------------------------------------------------------------
def main():
    ap = argparse.ArgumentParser(description="OS stress test (CPU/RAM/VM/scheduler/disk)")
    ap.add_argument("--duration", type=int, default=120, help="seconds (default 120)")
    ap.add_argument("--profile", choices=["standard", "heavy", "max"], default="heavy")
    ap.add_argument("--ram-percent", type=int, default=90,
                    help="percent of AVAILABLE RAM to allocate (default 90, max 100)")
    ap.add_argument("--temp-limit", type=float, default=95.0,
                    help="abort at this CPU temp in C (0 = disabled)")
    ap.add_argument("--workers", type=int, default=0,
                    help="override CPU worker count (default: cores x profile multiplier)")
    ap.add_argument("--mem-workers", type=int, default=0,
                    help="parallel RAM workers (default: cores/2, max 16)")
    ap.add_argument("--matrix-size", type=int, default=1024)
    ap.add_argument("--io-mb", type=int, default=512, help="disk test file size per I/O worker (MB)")
    ap.add_argument("--no-ram", action="store_true", help="skip RAM stress")
    ap.add_argument("--no-io", action="store_true", help="skip disk I/O even in max profile")
    ap.add_argument("--monitor-high-priority", action="store_true",
                    help="run the logger at high priority (needs root/admin); "
                         "default is normal priority so jitter reflects what normal apps see")
    ap.add_argument("--log", default="stress_log.csv")
    args = ap.parse_args()

    cores = psutil.cpu_count(logical=True) or 1
    mult, pf_n, pair_n, io_n = {
        "standard": (1, 0, 0, 0),
        "heavy":    (2, 2, max(1, cores // 2), 0),
        "max":      (4, 4, cores, 1),
    }[args.profile]
    if args.no_io:
        io_n = 0
    workers = args.workers or cores * mult
    mem_n = 0 if args.no_ram else (args.mem_workers or max(1, min(16, cores // 2)))
    args.ram_percent = max(1, min(100, args.ram_percent))

    print("=== OS stress test ===")
    print(f"Profile     : {args.profile}")
    print(f"CPU workers : {workers} ({'numpy matrix+float+hash' if np else 'pure Python - install numpy for heavier load'})")
    print(f"RAM workers : {mem_n}  ({args.ram_percent}% of available RAM)")
    print(f"Page-fault  : {pf_n} | Pipe pairs: {pair_n} | Disk I/O workers: {io_n}")
    print(f"Duration    : {args.duration}s | Temp limit: {args.temp_limit or 'DISABLED'} C")
    print("NOTE: every worker process also has its own interpreter overhead, so total")
    print("      RAM use will be above the requested percent in heavy/max profiles.")
    print("Run in a VM / save your work. Starting in 5 seconds - Ctrl+C to cancel.")
    try:
        time.sleep(5)
    except KeyboardInterrupt:
        print("Cancelled.")
        return

    stop = mp.Event()
    procs = []
    tmpdir = tempfile.mkdtemp(prefix="stress_io_") if io_n else None
    peak_temp = 0.0
    reason = "duration reached"

    try:
        # ---- RAM first (so allocation finishes before CPU load starts) ----
        if mem_n:
            avail = psutil.virtual_memory().available
            alloc = max(0, avail * args.ram_percent // 100 - pf_n * PF_SIZE)
            per = alloc // mem_n
            print(f"Allocating {alloc // 2**20} MB across {mem_n} processes "
                  f"({avail // 2**20} MB available)...")
            ok = mp.Value("i", 0)
            fail = mp.Value("i", 0)
            for _ in range(mem_n):
                p = mp.Process(target=mem_worker, args=(stop, per, ok, fail), daemon=True)
                p.start()
                procs.append(p)
            t0 = time.monotonic()
            while ok.value + fail.value < mem_n and time.monotonic() - t0 < 120:
                if not any(p.is_alive() for p in procs):
                    break
                time.sleep(0.5)
            print(f"  RAM workers ready: {ok.value}, failed: {fail.value}")

        # ---- the rest ----
        for _ in range(workers):
            p = mp.Process(target=cpu_worker, args=(stop, args.matrix_size), daemon=True)
            p.start()
            procs.append(p)
        for _ in range(pf_n):
            p = mp.Process(target=pagefault_worker, args=(stop,), daemon=True)
            p.start()
            procs.append(p)
        for _ in range(pair_n):
            c1, c2 = mp.Pipe()
            for conn, starter in ((c1, True), (c2, False)):
                p = mp.Process(target=pipe_worker, args=(stop, conn, starter), daemon=True)
                p.start()
                procs.append(p)
        for _ in range(io_n):
            p = mp.Process(target=io_worker, args=(stop, args.io_mb, tmpdir), daemon=True)
            p.start()
            procs.append(p)

        total = len(procs)
        if args.monitor_high_priority:
            raise_priority()  # after spawning, so children don't inherit it

        print(f"Running {total} stress processes. Ctrl+C to stop early.\n")
        start = time.monotonic()

        with open(args.log, "w", newline="") as fh:
            w = csv.writer(fh)
            w.writerow(["elapsed_s", "cpu_percent", "cpu_temp_c", "cpu_freq_mhz",
                        "ram_percent", "swap_percent", "load_1m",
                        "loop_jitter_ms", "alive_workers"])
            while True:
                t0 = time.monotonic()
                time.sleep(1)
                now = time.monotonic()
                jitter = (now - t0 - 1) * 1000
                elapsed = now - start

                cpu = psutil.cpu_percent(interval=None)
                temp = read_cpu_temp()
                freq = read_cpu_freq()
                ram = psutil.virtual_memory().percent
                swap = psutil.swap_memory().percent
                try:
                    load = os.getloadavg()[0]
                except (AttributeError, OSError):
                    load = None
                alive = sum(p.is_alive() for p in procs)

                w.writerow([f"{elapsed:.0f}", cpu,
                            "" if temp is None else f"{temp:.1f}",
                            "" if freq is None else f"{freq:.0f}",
                            ram, swap,
                            "" if load is None else f"{load:.2f}",
                            f"{jitter:.0f}", alive])
                fh.flush()
                try:
                    os.fsync(fh.fileno())  # survive a hard freeze / power cut
                except OSError:
                    pass

                if temp is not None:
                    peak_temp = max(peak_temp, temp)
                print(f"\r[{elapsed:5.0f}s] CPU {cpu:5.1f}%  "
                      f"Temp {'%.0f C' % temp if temp is not None else 'n/a':>6}  "
                      f"RAM {ram:4.1f}%  Swap {swap:4.1f}%  "
                      f"Jitter {jitter:6.0f} ms  Alive {alive}/{total}  ",
                      end="", flush=True)

                if args.temp_limit and temp is not None and temp >= args.temp_limit:
                    reason = f"THERMAL LIMIT hit ({temp:.0f} C >= {args.temp_limit:.0f} C)"
                    break
                if alive == 0:
                    reason = "all workers died (OOM-killed?)"
                    break
                if elapsed >= args.duration:
                    break

    except KeyboardInterrupt:
        reason = "stopped by user"
    finally:
        stop.set()
        for p in procs:
            p.join(timeout=3)
        for p in procs:
            if p.is_alive():
                p.terminate()
        if tmpdir:
            shutil.rmtree(tmpdir, ignore_errors=True)
        print(f"\n\nStopped: {reason}")
        if peak_temp:
            print(f"Peak CPU temperature: {peak_temp:.1f} C")
        print(f"Log saved to: {args.log}")


if __name__ == "__main__":
    mp.freeze_support()
    main()
