
# OS stress test: 
CPU + RAM + page-fault + scheduler + disk I/O, with logging.

Install:  pip install psutil numpy        (numpy optional but much heavier)

Profiles:
  standard : 1 CPU worker per core, parallel RAM bandwidth/random-access workers
  heavy    : standard + 2x CPU oversubscription + page-fault storm + pipe ping-pong
  max      : 4x CPU oversubscription + page-fault storm + lots of pipe ping-pong
             + disk I/O. Intended to make the OS struggle or freeze.

## Examples:
  python stress_test_max.py --duration 100 --ram-percent 100 --temp-limit 1000 --profile max
  python stress_test_max.py --profile heavy --duration 300

RUN THIS IN A VM (or on a machine with a snapshot / nothing unsaved).
The CSV is flushed + fsync'd every second, so after a hard freeze the last
row shows how long the OS survived. loop_jitter_ms shows how badly the
scheduler was starved (a 1 s sleep that took 9 s -> jitter 8000 ms).

