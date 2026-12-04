import sys
sys.path.insert(0, ".")
import crimsonpaw_setup as cs

ssh = cs.SSH("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
             lambda m: print(m, flush=True), platform="vps")
ssh.connect()
try:
    code = ssh.run_long("echo hi > /tmp/lt.out; sleep 3", "/tmp/lt.log", timeout=60)
    print("rc =", code)
    print(ssh.run("cat /tmp/lt.out 2>/dev/null || echo NO-OUT")[1])
finally:
    ssh.close()
