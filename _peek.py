import paramiko

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
          timeout=25, allow_agent=False, look_for_keys=False)
cmd = r"""
echo "=== /opt ==="; ls -la /opt
echo "=== clone log ==="; tail -6 /tmp/cp_clone_1.log 2>/dev/null
echo "=== git procs ==="; pgrep -fc "git clone" || echo none
echo "=== lt files ==="; ls -la /tmp/lt.* 2>/dev/null || echo NONE
echo "=== lt.log ==="; cat /tmp/lt.log 2>/dev/null || echo empty
echo "=== lt.out ==="; cat /tmp/lt.out 2>/dev/null || echo empty
"""
_, o, e = c.exec_command(cmd)
print((o.read() + e.read()).decode("utf-8", "replace"))
c.close()
