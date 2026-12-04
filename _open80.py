import paramiko

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
          timeout=25, allow_agent=False, look_for_keys=False)
_, o, e = c.exec_command(
    "ufw allow 80/tcp comment 'direct IP access' >/dev/null 2>&1; "
    "ufw allow 443/tcp comment 'direct IP access' >/dev/null 2>&1; "
    "ufw reload >/dev/null 2>&1; ufw status | head -8")
print((o.read() + e.read()).decode("utf-8", "replace"))
c.close()
