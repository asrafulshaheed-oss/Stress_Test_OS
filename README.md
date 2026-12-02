# stress_test_max.py

An automatic OS stress test. It detects your CPU cores, RAM, swap and zram, then tries to use **all of them at once** with several kinds of load. It keeps adding load while the OS is still responsive, and prints a detailed report at the end.

Made for testing how an operating system behaves when CPU and memory are pushed to the limit: does it stay smooth, lag, kill processes, or freeze completely?

> **Warning:** the `max` profile is designed to make the OS struggle and can **hard-freeze or crash the machine**. Run it in a VM, or on a machine with nothing unsaved. If the OS hard-freezes, no report can be printed, but the CSV log is fsync'd every second, so its last row shows exactly when the OS died.

---

## Requirements

- Python 3.9 or newer
- `psutil` (required)
- `numpy` (optional, but gives a much heavier CPU and RAM load)

```
pip install psutil numpy
```

Platforms: Linux, macOS, Windows. See [Platform support](#platform-support).

## Quick start

### For Linux or Mac: 
```
python stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
```

```
python3 stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
```

### For windows: 
```
python.exe stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
```

```
pythonw.exe stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
```

That is: hold full load for 100 s, try to take 100% of available RAM + swap + zram, never stop for temperature, use every stressor with auto-escalation.

A gentler first run:

```
python stress_test_max.py --profile heavy --duration 60 --ram-percent 70
```

## What it does

1. **Detects** the machine: logical/physical cores, total and available RAM, swap devices (`/proc/swaps`), zram devices (`/sys/block/zram*`), disk space, temperature sensor.
2. **Plans** the load from what it found. Nothing is hardcoded to a machine size.
3. **Ramps up:** starts all workers. Memory workers acquire RAM in chunks while CPU and other stressors are already running.
4. **Holds** full load for `--duration` seconds. In `max`, it escalates every few seconds as long as the OS stays responsive.
5. **Reports:** prints a summary and saves it to `stress_report.txt`; per-second data goes to `stress_log.csv`.

### Memory target

```
target = ram-percent x (available RAM + free swap/zram) - page-fault buffers
```

- Swap and zram are counted because psutil includes them in swap totals. Use `--no-swap` to count RAM only.
- On macOS, swap files are created on demand, so up to half of the free disk (capped at 2x RAM) is counted as potential swap.
- The data is **random (incompressible)**, so zram and memory compression can't hide it. Zram has to hold it at roughly 1:1, which uses real RAM.
- Workers keep whatever they can get. If an allocation fails they keep the partial amount, and they retry later if memory is freed.
- `--ram-percent` can go above 100 (up to 200) to ask for more than exists and force OOM behavior.
- The worker processes' own interpreter overhead is **not** included in the target, so real memory use ends up a bit higher.

### Stressors

| Stressor | What it hits |
|---|---|
| CPU workers | Matrix multiply (FMA/AVX), transcendental float math, SHA-256, zlib compression |
| RAM workers | Chunk-to-chunk copies (bandwidth), touching every page of random chunks, random scatter/gather (cache/TLB thrash), swap/zram traffic |
| Page-fault workers | Map 64 MB, touch every page, unmap, repeat (virtual memory subsystem) |
| Pipe pairs | Two processes bouncing messages forever (context-switch storm) |
| Syscall/fork workers | Tight syscall loops plus fork/exit churn (fork on POSIX only) |
| Disk I/O workers | Sequential write + fsync, random 4K synced writes, sequential read |

Without numpy, CPU workers fall back to pure Python integer/hash loops and RAM workers to plain bytearray copies. That works, but is lighter.

### Profiles

| Profile | CPU workers | RAM workers | Page-fault | Pipe pairs | Syscall/fork | Disk I/O | Extras |
|---|---|---|---|---|---|---|---|
| `standard` | 1x cores | cores/2 (max 16) | 0 | 0 | 0 | 0 | |
| `heavy` (default) | 2x cores | same | 2 | cores/2 | cores/4 | 0 | |
| `max` | 4x cores | same | 4 | cores | cores/2 | up to 8 | Worker priority -10, OOM-protected RAM workers (Linux, root), auto-escalation |

Pipe pairs are two processes each, so the real process count is higher than the table suggests.

### Auto-escalation (`max` by default)

During the hold phase, every `--escalate-every` seconds (default 8), if the last 3 samples all showed stalls under 300 ms, it adds a batch: one CPU worker per core, plus 1 page-fault worker, 1 pipe pair and 1 syscall/fork worker. It continues until the OS starts stalling or the process cap `--max-procs` (default `cores x 20`, minimum 64) is reached.

### About `--duration`

`--duration` is the time held at **full load**, counted *after* memory acquisition finishes (or `--alloc-timeout` passes). Acquiring tens of GB takes a while, and the system is already heavily loaded during that ramp. Total runtime is ramp + duration; both are shown in the report.

## Options

| Option | Default | Description |
|---|---|---|
| `--duration N` | 120 | Seconds at full load |
| `--profile {standard,heavy,max}` | heavy | Load level |
| `--ram-percent N` | 90 | Percent of (available RAM + free swap/zram) to acquire, 1 to 200 |
| `--no-swap` | off | Don't count swap/zram (or macOS dynamic swap) in the target |
| `--temp-limit C` | 95 | Abort at this CPU temperature; `0` disables. Only works where a sensor is readable |
| `--workers N` | auto | Override CPU worker count |
| `--mem-workers N` | auto | Override RAM worker count |
| `--matrix-size N` | 1024 | Matrix size per CPU worker (numpy) |
| `--io-mb N` | 512 | Max file size per disk worker; also limited to half of free disk across workers |
| `--max-procs N` | cores x 20 (min 64) | Process cap for escalation |
| `--escalate` / `--no-escalate` | on for max | Add load while the OS stays responsive |
| `--escalate-every N` | 8 | Seconds between escalation batches |
| `--worker-nice N` | -10 for max, else 0 | Worker priority (negative needs root/admin on Linux/macOS) |
| `--oom-protect` / `--no-oom-protect` | on for max | Hide RAM workers from the Linux OOM killer (needs root) |
| `--monitor-high-priority` | off | Run the logger at high priority. Default is normal priority, so stall numbers reflect what ordinary apps experience |
| `--no-ram` | off | Skip RAM stress |
| `--no-io` | off | Skip disk stress |
| `--alloc-timeout N` | 180 | Max seconds to wait for memory acquisition |
| `--countdown N` | 5 | Seconds before starting (Ctrl+C to cancel) |
| `--start-method` | OS default | `fork`, `spawn` or `forkserver` |
| `--log FILE` | stress_log.csv | Per-second CSV log |
| `--report FILE` | stress_report.txt | Final report file |

## Output

### Live line

```
[hold  42s] CPU 100.0%  Temp 78 C  RAM 97.3%  Swap 61.0%  Got 52.1 GB  Stall   310ms  Procs 214/214
```

`Stall` is the longest late wake-up of a 50 ms timer in the last second. `Procs alive/total` drops if workers are killed.

### CSV columns

`phase` (ramp/hold), `elapsed_s`, `cpu_percent`, `cpu_temp_c`, `cpu_freq_mhz`, `ram_percent`, `ram_available_mb`, `swap_percent`, `swap_used_mb`, `zram_used_mb`, `load_1m`, `max_stall_ms`, `alive_workers`, `total_workers`, `mem_acquired_mb`

### Final report

- **Verdict**, based on the longest stall of the timer thread:

  | Longest stall | Verdict |
  |---|---|
  | under 250 ms | Stayed responsive |
  | 250 ms to 2 s | Laggy |
  | 2 s to 10 s | Severe stalls |
  | 10 s or more | OS froze |

- Stop reason, ramp and hold times
- Machine summary (OS, CPU, cores, RAM, swap, zram)
- Load applied: profile, process count, how many died, escalations
- Memory: target vs acquired, peak RAM %, lowest available, swap peak, zram usage and compression ratio, swapped in/out, major page faults, kernel OOM kills
- CPU: average/peak usage, peak temperature, frequency, load average, context switches, interrupts
- Disk: bytes read and written
- Responsiveness: stall counts (250 ms, 1 s, 5 s, 10 s) and the longest stall with its timestamp

### Reading a freeze from the CSV

If the machine hard-froze, open `stress_log.csv`: the last row is the last second the OS was alive. Large `max_stall_ms` values just before it show the slowdown building up, and `alive_workers` dropping shows processes being killed.

## Platform support

| Feature | Linux | macOS | Windows |
|---|---|---|---|
| CPU/RAM/swap detection and memory target | yes | yes (dynamic swap estimated from free disk) | yes (current pagefile size) |
| zram detection | yes | n/a | n/a |
| Page-fault, pipe, disk, syscall stress | yes | yes | yes |
| Fork churn | yes | yes | no (syscalls only) |
| Temperature and `--temp-limit` | if the kernel exposes sensors | no | no |
| OOM-protect and OOM-kill counter | yes (root) | no | no |
| Worker priority boost | yes (root) | yes (root) | yes |
| Swap-in/out and page-fault counters | yes | partial | partial |

Notes:

- Windows and macOS use `spawn`, so every worker is a fresh Python start-up and ramp-up is slower with many processes. Linux defaults to `fork`.
- Where there is no temperature sensor (macOS, Windows), watch temperatures with an external tool (HWiNFO or Core Temp on Windows, iStat Menus or Macs Fan Control on macOS). `--temp-limit` cannot trigger there.
- Windows and macOS have no Linux-style OOM killer. When memory runs out they typically slow to a crawl or freeze.
- Tested on Linux, including with the `spawn` start method (the Windows/macOS process model). Not tested on real Windows or macOS machines.

## Troubleshooting

| Problem | Fix |
|---|---|
| `ModuleNotFoundError: psutil` | `pip install psutil` |
| CPU load is lower than expected | Install numpy: `pip install numpy` |
| "process limit reached" message | Raise the OS process limit (`ulimit -u` on Linux/macOS) or use `--workers` / `--max-procs` |
| Priority/OOM tuning has no effect | Run as root/administrator. Without it these steps are skipped silently |
| Temp shows `n/a` | No sensor available to psutil on this OS (see Platform support) |
| Memory acquired is well below target | Allocation failed or workers were killed. Check `Got` vs target and the report's OOM kill count |
| Report never appeared | The OS froze or was power-cycled. Read the last rows of the CSV |
| Disk stress writes nothing | Not enough free disk. It uses at most half of the free space and is skipped below 8 MB per worker |

## Limitations

- It can't guarantee a freeze. If the OS is robust enough, the verdict will say it stayed responsive. Try `--profile max`, a higher `--ram-percent` (up to 200), more `--workers`, or `--max-procs`.
- Responsiveness is measured by a timer thread in the stress test's own Python process, so it reflects scheduler and memory-manager stalls as seen by an ordinary process.
- For deeper native testing on Linux, tools like `stress-ng` cover many more stressors.
