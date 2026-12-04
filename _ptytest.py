import time
import paramiko

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
          timeout=25, allow_agent=False, look_for_keys=False)

variants = {
    "A_pty": ("setsid nohup bash -c 'echo A > /tmp/A.out' > /tmp/A.log 2>&1 < /dev/null &", True),
    "B_nopty": ("setsid nohup bash -c 'echo B > /tmp/B.out' > /tmp/B.log 2>&1 < /dev/null &", False),
    "C_pty_disown": ("(setsid nohup bash -c 'echo C > /tmp/C.out' > /tmp/C.log 2>&1 < /dev/null &) ; disown", True),
}
for name, (cmd, pty) in variants.items():
    try:
        _, o, e = c.exec_command(cmd, timeout=20, get_pty=pty)
        o.read()
    except Exception as ex:
        print(name, "exec err", ex)
time.sleep(4)
for f in ("A", "B", "C"):
    _, o, _ = c.exec_command(f"cat /tmp/{f}.out 2>/dev/null || echo MISSING")
    print(f, "->", o.read().decode().strip())
c.close()
