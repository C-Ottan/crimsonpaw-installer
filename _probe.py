import paramiko

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
          timeout=25, allow_agent=False, look_for_keys=False)
cmd = r"""
echo "=== /opt ==="; ls -la /opt
echo "=== ports ==="; (ss -ltn 2>/dev/null || netstat -ltn) | grep -E ':(80|443|5000) ' || echo ports-free
echo "=== tools ==="; for t in nginx systemctl ufw python3 git curl; do printf '%s: ' $t; command -v $t || echo MISSING; done
echo "=== mem ==="; free -m | head -2
echo "=== os ==="; grep -E '^(ID|VERSION_ID)=' /etc/os-release
"""
_, o, e = c.exec_command(cmd)
print((o.read() + e.read()).decode("utf-8", "replace"))
c.close()
