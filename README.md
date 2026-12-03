# Crimson Paw — Deployer

Standalone Windows GUI that deploys Crimson Paw to a VPS or a Railway container
over SSH. This folder is self-contained and does not need the Crimson Paw repo.

## Run from source

```
pip install -r requirements.txt
python crimsonpaw_setup.py
```

## Build a standalone EXE

```
pip install pyinstaller
python build_exe.py
```

Output: `dist/CrimsonPawDeployer.exe`

## Deploying

1. Pick a platform (VPS or Railway).
2. Enter host, SSH port, login and password.
3. Optionally set a domain, brand name, theme and logo.
4. Press **Deploy**.

The domain is optional — leave it blank and attach it later.
