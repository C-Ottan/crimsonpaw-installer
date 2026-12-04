import sys
sys.path.insert(0, ".")
import crimsonpaw_setup as cs

ssh = cs.SSH("162.35.19.70", 22, "root", "ThatHungryCaracas4402",
             lambda m: print(m, flush=True), platform="vps")
ssh.connect()
try:
    print("URL:", cs.Installer(ssh, "", lambda n: None,
                               brand="CRIMSON PAW", theme="crimson",
                               logo="assets/logo.png").run())
finally:
    ssh.close()
