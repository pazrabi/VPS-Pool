import json
import os
import subprocess
from pathlib import Path


def interfaces():
    devices = set()
    for family in ('-4', '-6'):
        routes = subprocess.check_output(['/usr/sbin/ip', '-j', family, 'route', 'show', 'default'])
        devices.update(route['dev'] for route in json.loads(routes) if 'dev' in route)
    return devices


def main():
    memory = {}
    for line in Path('/proc/meminfo').read_text().splitlines():
        name, _, value = line.partition(':')
        if name in ('MemTotal', 'MemAvailable'):
            memory[name] = int(value.split()[0]) * 1024
    disk = os.statvfs('/')
    network = {}
    devices = interfaces()
    for line in Path('/proc/net/dev').read_text().splitlines()[2:]:
        device, _, counters = line.partition(':')
        if device.strip() in devices:
            fields = counters.split()
            network[device.strip()] = [int(fields[0]), int(fields[8])]
    print(json.dumps({
        'boot': Path('/proc/sys/kernel/random/boot_id').read_text().strip(),
        'memory': [memory['MemTotal'] - memory['MemAvailable'], memory['MemTotal']],
        'disk': [(disk.f_blocks - disk.f_bfree) * disk.f_frsize, disk.f_blocks * disk.f_frsize],
        'network': network,
    }))


if __name__ == '__main__':
    main()
