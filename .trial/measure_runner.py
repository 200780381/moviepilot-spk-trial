"""Sample the whole ephemeral runner, including Docker; not process-only RSS."""
import json
import pathlib
import signal
import subprocess
import sys
import time


def memory():
    rows = pathlib.Path('/proc/meminfo').read_text().splitlines()
    values = {row.split(':', 1)[0]: int(row.split()[1]) * 1024 for row in rows}
    return values['MemTotal'], values['MemTotal'] - values['MemAvailable']


def cpu():
    values = list(map(int, pathlib.Path('/proc/stat').read_text().splitlines()[0].split()[1:9]))
    return sum(values), values[3] + values[4]


def sample(root):
    alive = True

    def stop(*_):
        nonlocal alive
        alive = False

    signal.signal(signal.SIGTERM, stop)
    previous_total, previous_idle = cpu()
    with (root / 'runner-samples.jsonl').open('a', buffering=1) as stream:
        while alive:
            total, used = memory()
            current_total, current_idle = cpu()
            delta = current_total - previous_total
            busy = 100 * (1 - (current_idle - previous_idle) / delta) if delta else None
            previous_total, previous_idle = current_total, current_idle
            item = {'unix_time': time.time(), 'memory_total_bytes': total,
                    'memory_used_bytes': used, 'cpu_busy_percent': busy}
            try:
                result = subprocess.run(['docker', 'stats', '--no-stream', '--format', '{{json .}}'],
                                        capture_output=True, text=True, timeout=4)
                item['containers'] = [json.loads(line) for line in result.stdout.splitlines() if line]
            except (OSError, ValueError, subprocess.TimeoutExpired) as exc:
                item['docker_stats_error'] = type(exc).__name__
            stream.write(json.dumps(item) + '\n')
            for _ in range(10):
                if not alive:
                    break
                time.sleep(0.5)


def summary(root):
    source = root / 'runner-samples.jsonl'
    rows = [json.loads(line) for line in source.read_text().splitlines()] if source.exists() else []
    out = {'scope': 'whole GitHub runner, including OS and Docker; sampled, not exact process peak',
           'sample_count': len(rows)}
    if rows:
        out.update(memory_total_bytes=rows[0]['memory_total_bytes'],
                   baseline_used_bytes=rows[0]['memory_used_bytes'],
                   sampled_peak_used_bytes=max(row['memory_used_bytes'] for row in rows),
                   sampled_peak_cpu_percent=max(row['cpu_busy_percent'] or 0 for row in rows),
                   sampled_seconds=rows[-1]['unix_time'] - rows[0]['unix_time'])
    (root / 'runner-summary.json').write_text(json.dumps(out, indent=2) + '\n')
    print(json.dumps(out))


if __name__ == '__main__':
    mode, target = sys.argv[1:]
    destination = pathlib.Path(target)
    destination.mkdir(parents=True, exist_ok=True)
    {'sample': sample, 'summary': summary}[mode](destination)
