"""Find out where a reverse lookup of 127.0.0.1 waits on this machine.

    ci_diag_dns.py OUT_DIR

Each probe runs in a new process right after the resolver caches were flushed
(cold) and again right after that (warm). A probe that is still running after
5 seconds is sampled once (macOS), to show the function it waits in. During the
first cold probe the logs of mDNSResponder and opendirectoryd are recorded.
"""
import os
import shutil
import subprocess
import sys
import time

OUT = sys.argv[1] if len(sys.argv) > 1 else "diag-out"
os.makedirs(OUT, exist_ok=True)
MAC = sys.platform == "darwin"

PY_PROBES = [
    ("HTTPServer(('127.0.0.1', 0))",
     "import http.server; s = http.server.HTTPServer(('127.0.0.1', 0),"
     " http.server.BaseHTTPRequestHandler); print(s.server_name)"),
    ("gethostbyaddr('127.0.0.1')",
     "import socket; print(socket.gethostbyaddr('127.0.0.1'))"),
    ("getnameinfo(('127.0.0.1', 0), 0)",
     "import socket; print(socket.getnameinfo(('127.0.0.1', 0), 0))"),
    ("getnameinfo(('127.0.0.1', 0), NI_NAMEREQD)",
     "import socket; print(socket.getnameinfo(('127.0.0.1', 0),"
     " socket.NI_NAMEREQD))"),
    ("gethostbyaddr('::1')",
     "import socket; print(socket.gethostbyaddr('::1'))"),
    ("getaddrinfo('localhost')",
     "import socket; print(sorted({a[4][0] for a in"
     " socket.getaddrinfo('localhost', None)}))"),
    ("gethostbyname('localhost')",
     "import socket; print(socket.gethostbyname('localhost'))"),
    ("gethostbyaddr('localhost')",
     "import socket; print(socket.gethostbyaddr('localhost'))"),
    ("gethostname(), getfqdn('')",
     "import socket; print(socket.gethostname(), socket.getfqdn(''))"),
]
CMD_PROBES = [
    ("dscacheutil -q host -a ip_address 127.0.0.1",
     ["dscacheutil", "-q", "host", "-a", "ip_address", "127.0.0.1"], 60),
    ("dig -x 127.0.0.1 (the DNS servers directly)",
     ["dig", "+time=5", "+tries=1", "-x", "127.0.0.1"], 60),
    # dns-sd prints answers as they come and never exits
    ("dns-sd -q 1.0.0.127.in-addr.arpa PTR (mDNSResponder)",
     ["dns-sd", "-q", "1.0.0.127.in-addr.arpa", "PTR"], 40),
]
SAMPLE_KEYS = ("si_", "search_", "mdns", "_ds_", "ds_", "libinfo", "mach_msg",
               "getaddrinfo", "gethostbyaddr", "getnameinfo", "DNSService",
               "od", "xpc", "_gai", "dispatch_", "semaphore", "kevent")
SUMMARY = []


def say(text=""):
    print(text, flush=True)


def section(title):
    say()
    say("=" * 78)
    say(title)
    say("=" * 78)


def run_info(argv):
    if not shutil.which(argv[0]):
        say("$ %s: not available" % " ".join(argv))
        return
    say("$ " + " ".join(argv))
    try:
        out = subprocess.run(argv, capture_output=True, text=True, timeout=30)
        say((out.stdout + out.stderr).rstrip())
    except subprocess.TimeoutExpired:
        say("(timed out)")


flush_warned = []


def flush():
    """Flush the Directory Services cache and mDNSResponder's cache."""
    if not MAC:
        return
    for argv in (["sudo", "-n", "dscacheutil", "-flushcache"],
                 ["sudo", "-n", "killall", "-HUP", "mDNSResponder"]):
        rc = subprocess.run(argv, capture_output=True).returncode
        if rc and not flush_warned:
            flush_warned.append(1)
            say("WARNING: %s exited with %d, caches may not be cold"
                % (" ".join(argv), rc))
    time.sleep(2)


def condensed_sample(path):
    lines = []
    try:
        with open(path, errors="replace") as f:
            in_graph = False
            for line in f:
                if line.startswith("Call graph:"):
                    in_graph = True
                    continue
                if in_graph and line.startswith("Total number in stack"):
                    break
                if in_graph and any(k in line for k in SAMPLE_KEYS):
                    lines.append(line.rstrip()[:150])
    except OSError:
        pass
    return lines[:45]


def run(name, argv, timeout, sample=False):
    tag = "".join(c if c.isalnum() else "_" for c in name)[:50]
    out_path = os.path.join(OUT, "probe-%s.txt" % tag)
    started = time.monotonic()
    with open(out_path, "w") as out:
        proc = subprocess.Popen(argv, stdout=out, stderr=subprocess.STDOUT)
        sampled = None
        while proc.poll() is None:
            elapsed = time.monotonic() - started
            if sample and sampled is None and elapsed > 5 and MAC \
                    and shutil.which("sample"):
                sampled = os.path.join(OUT, "sample-%s.txt" % tag)
                subprocess.run(["sample", str(proc.pid), "3", "-file",
                                sampled], capture_output=True)
            if elapsed > timeout:
                proc.kill()
                proc.wait()
                break
            time.sleep(0.05)
    seconds = time.monotonic() - started
    timed_out = proc.returncode is not None and seconds > timeout
    with open(out_path, errors="replace") as f:
        output = f.read().strip()
    return seconds, proc.returncode, output, timed_out, sampled


def probe(name, argv, timeout, log_stream=False):
    flush()
    logger = None
    if log_stream and MAC:
        log_path = os.path.join(OUT, "log-stream-cold-probe.txt")
        log_file = open(log_path, "w")
        logger = subprocess.Popen(
            ["log", "stream", "--style", "compact", "--level", "debug",
             "--predicate",
             'process == "mDNSResponder" OR process == "opendirectoryd"'],
            stdout=log_file, stderr=subprocess.STDOUT)
        time.sleep(2)
    cold = run(name + " cold", argv, timeout, sample=True)
    if logger:
        time.sleep(1)
        logger.terminate()
        logger.wait()
        log_file.close()
    warm = run(name + " warm", argv, timeout)
    say()
    say("--- %s" % name)
    for label, (seconds, rc, output, timed_out, sampled) in (
            ("cold", cold), ("warm", warm)):
        say("  %s: %6.2f s  rc=%s%s" % (label, seconds, rc,
                                        "  (stopped at the time limit)"
                                        if timed_out else ""))
        for line in output.splitlines()[:12]:
            say("        " + line[:160])
        if sampled:
            say("        sample of the waiting process (filtered call graph,"
                " full file uploaded):")
            for line in condensed_sample(sampled):
                say("          " + line)
    SUMMARY.append((name, cold[0], warm[0],
                    (cold[2].splitlines() or [""])[0][:70]))
    if logger:
        say("        log lines recorded during the cold probe: %d"
            % sum(1 for _ in open(log_path, errors="replace")))
        keys = ("127", "in-addr", "localhost", "PTR", "imeout", "Query",
                "query", "DNS", "Cache")
        shown = 0
        for line in open(log_path, errors="replace"):
            if any(k in line for k in keys) and shown < 40:
                say("          " + line.rstrip()[:180])
                shown += 1


def main():
    section("Machine")
    for argv in (["sw_vers"], ["uname", "-a"], ["hostname"],
                 ["scutil", "--get", "HostName"],
                 ["scutil", "--get", "LocalHostName"],
                 ["scutil", "--get", "ComputerName"],
                 ["cat", "/etc/hosts"], ["cat", "/etc/resolv.conf"],
                 ["ifconfig", "lo0"],
                 ["networksetup", "-listallnetworkservices"]):
        run_info(argv)
    if shutil.which("scutil"):
        say("$ scutil --dns")
        out = subprocess.run(["scutil", "--dns"], capture_output=True,
                             text=True).stdout
        say("\n".join(out.splitlines()[:80]))

    section("Python probes (each in a new process: cold, then warm)")
    for i, (name, code) in enumerate(PY_PROBES):
        probe(name, [sys.executable, "-I", "-c", code], 90,
              log_stream=(i == 0))

    section("Command probes (cold, then warm)")
    for name, argv, timeout in CMD_PROBES:
        if not shutil.which(argv[0]):
            say("--- %s: not available" % name)
            continue
        probe(name, argv, timeout)

    section("Summary")
    lines = ["| probe | cold s | warm s | first line of output |",
             "| --- | --- | --- | --- |"]
    for name, cold, warm, first in SUMMARY:
        lines.append("| %s | %.2f | %.2f | %s |" % (
            name, cold, warm, first.replace("|", "/")))
    text = "\n".join(lines)
    say(text)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a") as f:
            f.write(text + "\n")


if __name__ == "__main__":
    main()
