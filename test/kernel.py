#!/usr/bin/env python3
# SPDX-License-Identifier: MIT
"""The per-app counters against a real kernel: do they count what was sent, received and woken, and are they gone afterwards?
Needs root, so test/all doesn't run it. Usage: sudo python3 -I test/kernel.py [omamobile-battery] [HOST:PORT]
HOST:PORT: a server that sends 3000000 bytes to whoever connects; without it only sending is tested (to 192.0.2.1, an address
kept free for documentation: 1 MB leaves the machine and arrives nowhere)."""
import importlib.machinery
import importlib.util
import os
import signal
import struct
import subprocess
import sys
import time
import warnings

HERE = os.path.dirname(os.path.abspath(__file__))
sys.dont_write_bytecode = True
ld = importlib.machinery.SourceFileLoader("omb", sys.argv[1] if len(sys.argv) > 1 else os.path.join(HERE, "../bin/omamobile-battery"))
omb = importlib.util.module_from_spec(importlib.util.spec_from_loader("omb", ld))
ld.exec_module(omb)
SERVER = sys.argv[2].split(":") if len(sys.argv) > 2 else None
fails = 0


def ok(cond, what):
    global fails
    print(("ok - " if cond else "not ok - ") + what, flush=True)
    fails += not cond


class Service:
    """A Python program in a cgroup of its own, as systemd would start it."""

    def __init__(self, name, code):
        self.dir = "/sys/fs/cgroup/omb-test-" + name
        os.makedirs(self.dir, exist_ok=True)
        self.id = os.stat(self.dir).st_ino
        join = "open(%r,'w').write('0')\n" % (self.dir + "/cgroup.procs")
        self.p = subprocess.Popen([sys.executable, "-c", join + code])

    def end(self):
        self.p.wait(120)
        time.sleep(0.5)
        return self

    def remove(self):
        os.rmdir(self.dir)


def programs():
    """How many eBPF programs with our names the kernel has."""
    b, i, n = omb.Bpf(), 0, 0
    while True:
        attr = omb.ctypes.create_string_buffer(struct.pack("<II", i, 0), 128)
        if b.libc.syscall(omb.ctypes.c_long(b.nr), omb.ctypes.c_long(11), attr, omb.ctypes.c_ulong(128)) < 0:
            return n
        i = struct.unpack("<II", attr.raw[:8])[1]
        fd = b.call(13, struct.pack("<II", i, 0))
        info = omb.ctypes.create_string_buffer(256)
        b.call(15, struct.pack("<IIQ", fd, 256, omb.ctypes.addressof(info)))
        os.close(fd)
        n += info.raw[64:80].startswith(b"omb_")


def used(counter, service, before):
    return {k: v - before.get(k, 0) for k, v in counter.counts().items() if k[0] == service.id and v > before.get(k, 0)}


start = programs()
net, wake = omb.AppNet(), omb.AppWakes()
ok(programs() == start + 3, "three programs are in the kernel (%d before, %d now)" % (start, programs()))

SEND = "import socket,time\ns=socket.socket(socket.AF_INET,socket.SOCK_DGRAM)\nfor _ in range(1000):\n s.sendto(b'x'*1000,('192.0.2.1',9)); time.sleep(0.001)\n"
before = net.counts()
x = Service("send", SEND).end()
got = used(net, x, before)
sent = sum(v for k, v in got.items() if k[2] == 1)
ok(1000000 <= sent <= 1060000, "a service that sent 1000 x 1000 bytes: %d counted, with the headers %s" % (sent, got))
x.remove()

if SERVER:
    GET = "import socket\ns=socket.create_connection((%r,%d))\nn=0\nwhile True:\n b=s.recv(65536)\n n+=len(b)\n if not b: break\nassert n==3000000,n\n" % (
        SERVER[0], int(SERVER[1]))
    before = net.counts()
    x = Service("get", GET).end()
    got = used(net, x, before)
    n = [sum(v for k, v in got.items() if k[2] == d) for d in (0, 1)]
    ok(3000000 <= n[0] <= 3250000 and n[1] < 300000, "a service that fetched 3000000 bytes: %d in, %d out" % tuple(n))
    x.remove()

LO = "import socket\na=socket.socket(socket.AF_INET,socket.SOCK_DGRAM); a.bind(('127.0.0.1',0))\nfor _ in range(500): a.sendto(b'x'*1000,a.getsockname())\n"
before = net.counts()
x = Service("lo", LO).end()
ok(not used(net, x, before), "what stays inside the phone isn't counted")
x.remove()

before = wake.counts()
xs = [Service("wake", "import time\nfor _ in range(800): time.sleep(0.01)\n"),
      Service("busy", "import time\nt=time.monotonic()\nwhile time.monotonic()-t<8: pass\n")]
w = [sum(used(wake, x.end(), before).values()) for x in xs]
ok(w[0] >= 400 and w[1] < w[0] / 2, "wake-ups: %d for one that sleeps 800 times, %d for one that works without a pause" % tuple(w))
for x in xs:
    x.remove()

gone = [k for k in net.counts() if not any(k[0] == os.stat(d).st_ino for d, _s, _f in os.walk("/sys/fs/cgroup"))]
for k in gone:
    net.forget(k)
ok(gone and not [k for k in net.counts() if k in gone], "counts of services that are gone can be removed (%d)" % len(gone))

STATS = "/proc/sys/kernel/bpf_stats_enabled"
with open(STATS, "w") as f:
    f.write("1")
t = time.monotonic()
time.sleep(10)
t = time.monotonic() - t
for name, x in (("network", net), ("wake-ups", wake)):
    c = x.cost()
    print("# cost of %s: %.0f runs a second, %.0f ns each = %.4f %% of one core" % (
        name, c["runs"] / t, c["ns"] / max(1, c["runs"]), c["ns"] / t / 1e7))
with open(STATS, "w") as f:
    f.write("0")


def cpu_ms(f, n=10):
    a = os.times()
    for _ in range(n):
        f()
    b = os.times()
    return "%.2f ms (%.2f in the kernel)" % ((b[0] + b[1] - a[0] - a[1]) / n * 1000, (b[1] - a[1]) / n * 1000)


src = omb.Sources(omb.conf())
print("# processor time, reading both counters: %s, %d and %d entries; a whole sample of the recorder without them: %s, %d processes" % (
    cpu_ms(lambda: (net.counts(), wake.counts())), len(net.counts()), len(wake.counts()), cpu_ms(lambda: omb.snapshot(src)),
    len(omb.snapshot(src)["procs"])))
net.close()
wake.close()
time.sleep(1)
ok(programs() == start, "closed: they are gone")

warnings.simplefilter("ignore")
pid = os.fork()
if not pid:
    omb.AppNet(), omb.AppWakes()
    time.sleep(60)
    os._exit(0)
time.sleep(4)
there = programs()
os.kill(pid, signal.SIGKILL)
os.waitpid(pid, 0)
time.sleep(1)
ok(there == start + 3 and programs() == start, "a recorder that is killed leaves nothing in the kernel (%d, then %d)" % (there - start, programs() - start))
print("%d failed" % fails)
sys.exit(1 if fails else 0)
