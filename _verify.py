import paramiko

c = paramiko.SSHClient()
c.set_missing_host_key_policy(paramiko.AutoAddPolicy())
c.connect("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
          timeout=25, allow_agent=False, look_for_keys=False)
cmd = r"""
echo "=== services ==="
systemctl is-active crimsonpaw nginx fail2ban
systemctl is-enabled crimsonpaw nginx fail2ban
echo "=== ufw ==="
ufw status | head -6
echo "=== ufw rule count ==="
ufw status | grep -c "80,443"
echo "=== nginx test ==="
nginx -t 2>&1 | tail -1
echo "=== local http ==="
curl -s -o /dev/null -w "%{http_code}\n" http://127.0.0.1/login
echo "=== direct-ip shield (should be 444) ==="
curl -s -o /dev/null -w "%{http_code}\n" -H "Host: 162.35.19.70" http://127.0.0.1/
echo "=== settings ==="
cat /opt/crimsonpaw/settings.json | head -4
echo "=== logo ==="
ls -la /opt/crimsonpaw/static/img/custom_logo.png 2>/dev/null || echo MISSING
echo "=== cron ==="
crontab -l | grep backup_to_telegram
echo "=== db ==="
ls -la /opt/crimsonpaw/icebadger.db
echo "=== errors ==="
journalctl -u crimsonpaw -n 120 --no-pager | grep -iE "traceback|exception" | tail -6
echo "=== last lines ==="
journalctl -u crimsonpaw -n 4 --no-pager | tail -4
echo "=== unit ==="
systemctl cat crimsonpaw | head -3
"""
_, o, e = c.exec_command(cmd)
print((o.read() + e.read()).decode("utf-8", "replace"))
c.close()
