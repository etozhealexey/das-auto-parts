import subprocess as sp
import sys
import time
from pathlib import Path


def run(*a):
    return sp.check_output(a, timeout=140, text=True).strip()


domain = "dasautopartseu.ru"
folder = Path("/etc/daseu")
ng = Path("/etc/nginx/sites-enabled") / domain


def ready():
    for name in (domain, "www." + domain):
        for ns in ("1.1.1.1", "8.8.8.8"):

            def ips(t, ns=ns, name=name):
                return [
                    line
                    for line in run(
                        "dig", "+short", "+time=3", "+tries=1", "@" + ns, name, t
                    ).splitlines()
                    if not line.endswith(".")
                ]

            if ips("A") != ["89.125.68.34"] or ips("AAAA"):
                return False
    return True


def activate():
    run(
        "certbot",
        "certonly",
        "--webroot",
        "-w",
        "/var/www/letsencrypt",
        "--non-interactive",
        "--keep-until-expiring",
        "--cert-name",
        domain,
        "-d",
        domain,
        "-d",
        "www." + domain,
    )
    before = ng.read_bytes()
    try:
        ng.write_bytes((folder / "http.conf").read_bytes() + (folder / "https.conf").read_bytes())
        run("nginx", "-t")
        run("systemctl", "reload", "nginx")
        time.sleep(2)
        run("curl", "--resolve", domain + ":443:127.0.0.1", "-fsS", "https://" + domain + "/")
    except BaseException:
        ng.write_bytes(before)
        run("systemctl", "reload", "nginx")
        raise
    print("HTTPS ACTIVE", flush=True)


for attempt in range(288 if "--wait" in sys.argv else 1):
    try:
        ok = ready()
    except sp.SubprocessError:
        ok = False
    if ok:
        activate()
        break
    if "--wait" not in sys.argv:
        sys.exit(3)
    time.sleep(300)
else:
    sys.exit(3)
