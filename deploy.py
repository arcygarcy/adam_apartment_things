import os
import sys
import getpass
import paramiko

# Ensure UTF-8 stdout encoding on Windows
if hasattr(sys.stdout, 'reconfigure'):
    sys.stdout.reconfigure(encoding='utf-8')

# Target Raspberry Pi settings (can be provided via environment variables or CLI arguments)
hostname = sys.argv[1] if len(sys.argv) > 1 else os.environ.get('PI_HOST', 'raspberrypi.local')
username = 'pi'
password = sys.argv[2] if len(sys.argv) > 2 else os.environ.get('PI_PASSWORD')

if not password:
    try:
        password = getpass.getpass(prompt=f"Enter SSH password for {username}@{hostname}: ")
    except Exception:
        print(f"Error: SSH password required. Pass as 2nd argument or set PI_PASSWORD environment variable.")
        sys.exit(1)

print(f"==========================================")
print(f" Deploying Adam Apartment Hub to {username}@{hostname}")
print(f"==========================================")

try:
    ssh = paramiko.SSHClient()
    ssh.set_missing_host_key_policy(paramiko.AutoAddPolicy())
    ssh.connect(hostname, port=22, username=username, password=password, timeout=10)
    print("✓ SSH connection established!")
except Exception as e:
    print(f"✗ Failed to connect to Raspberry Pi at {hostname}: {e}")
    sys.exit(1)

sftp = ssh.open_sftp()
local_base = os.path.dirname(os.path.abspath(__file__))
remote_dir = "/home/pi/code/adam_apartment_things"

def ensure_remote_dir(path_dir):
    try:
        sftp.stat(path_dir)
    except FileNotFoundError:
        print(f"Creating remote directory: {path_dir}")
        sftp.mkdir(path_dir)

ensure_remote_dir(remote_dir)
ensure_remote_dir(f"{remote_dir}/printer")
ensure_remote_dir(f"{remote_dir}/lights")
ensure_remote_dir(f"{remote_dir}/lights/listener")
ensure_remote_dir(f"{remote_dir}/litter")
ensure_remote_dir(f"{remote_dir}/litter/listener")

files_to_upload = [
    ("server.js", f"{remote_dir}/server.js"),
    ("package.json", f"{remote_dir}/package.json"),
    ("index.html", f"{remote_dir}/index.html"),
    ("manifest.json", f"{remote_dir}/manifest.json"),
    ("sw.js", f"{remote_dir}/sw.js"),
    ("favicon.png", f"{remote_dir}/favicon.png"),
    ("apple-touch-icon.png", f"{remote_dir}/apple-touch-icon.png"),
    ("icon-192.png", f"{remote_dir}/icon-192.png"),
    ("icon-512.png", f"{remote_dir}/icon-512.png"),
    ("CNAME", f"{remote_dir}/CNAME"),
    (os.path.join("printer", "index.html"), f"{remote_dir}/printer/index.html"),
    (os.path.join("printer", "script.js"), f"{remote_dir}/printer/script.js"),
    (os.path.join("printer", "style.css"), f"{remote_dir}/printer/style.css"),
    (os.path.join("printer", "favicon.png"), f"{remote_dir}/printer/favicon.png"),
    (os.path.join("printer", "apple-touch-icon.png"), f"{remote_dir}/printer/apple-touch-icon.png"),
    (os.path.join("printer", "firebase-config.example.js"), f"{remote_dir}/printer/firebase-config.example.js"),
    (os.path.join("printer", "firebase-config.js"), f"{remote_dir}/printer/firebase-config.js"),
    (os.path.join("lights", "index.html"), f"{remote_dir}/lights/index.html"),
    (os.path.join("lights", "favicon.png"), f"{remote_dir}/lights/favicon.png"),
    (os.path.join("lights", "apple-touch-icon.png"), f"{remote_dir}/lights/apple-touch-icon.png"),
    (os.path.join("lights", "start_listener.sh"), f"{remote_dir}/lights/start_listener.sh"),
    (os.path.join("lights", "listener", "listener.py"), f"{remote_dir}/lights/listener/listener.py"),
    (os.path.join("lights", "listener", "requirements.txt"), f"{remote_dir}/lights/listener/requirements.txt"),
    (os.path.join("lights", "listener", "config.example.json"), f"{remote_dir}/lights/listener/config.example.json"),
    (os.path.join("litter", "index.html"), f"{remote_dir}/litter/index.html"),
    (os.path.join("litter", "favicon.png"), f"{remote_dir}/litter/favicon.png"),
    (os.path.join("litter", "apple-touch-icon.png"), f"{remote_dir}/litter/apple-touch-icon.png"),
    (os.path.join("litter", "icon-192.png"), f"{remote_dir}/litter/icon-192.png"),
    (os.path.join("litter", "start_listener.sh"), f"{remote_dir}/litter/start_listener.sh"),
    (os.path.join("litter", "listener", "listener.py"), f"{remote_dir}/litter/listener/listener.py"),
    (os.path.join("litter", "listener", "requirements.txt"), f"{remote_dir}/litter/listener/requirements.txt"),
    (os.path.join("litter", "listener", "config.example.json"), f"{remote_dir}/litter/listener/config.example.json"),
]

# Upload private litter/listener/config.json if present locally (gitignored)
local_litter_cfg = os.path.join(local_base, "litter", "listener", "config.json")
if os.path.exists(local_litter_cfg):
    files_to_upload.append((os.path.join("litter", "listener", "config.json"), f"{remote_dir}/litter/listener/config.json"))

for local_rel, remote_path in files_to_upload:
    local_path = os.path.join(local_base, local_rel)
    if os.path.exists(local_path):
        print(f"  Uploading: {local_rel} -> {remote_path}")
        sftp.put(local_path, remote_path)
    else:
        print(f"  ⚠ Skipping missing file: {local_path}")

print("✓ All files successfully uploaded!")

# Configure 4:00 AM daily reboot, hardware watchdog, and restart PM2 services on Raspberry Pi
print("\nConfiguring daily 4:00 AM reboot, hardware watchdog, and restarting PM2 services...")
cmd = (
    "export PATH=$PATH:/home/pi/.nvm/versions/node/$(ls /home/pi/.nvm/versions/node 2>/dev/null | tail -n 1)/bin; "
    "cd /home/pi/code/adam_apartment_things && "
    "sed -i 's/\\r$//' lights/start_listener.sh litter/start_listener.sh && "
    "chmod +x lights/start_listener.sh litter/start_listener.sh && "
    "([ -f litter/listener/config.json ] || cp litter/listener/config.example.json litter/listener/config.json) && "
    "sudo systemctl disable --now light-listener.service 2>/dev/null || true && "
    "echo '0 4 * * * root /sbin/shutdown -r now' | sudo tee /etc/cron.d/daily-pi-reboot >/dev/null && "
    "sudo chmod 644 /etc/cron.d/daily-pi-reboot && "
    "printf 'net.ipv4.conf.all.arp_ignore=1\\nnet.ipv4.conf.all.arp_announce=2\\nnet.ipv4.conf.all.rp_filter=2\\n' | sudo tee /etc/sysctl.d/99-dual-nic-arp.conf >/dev/null && "
    "sudo sysctl --system >/dev/null 2>&1 || true && "
    "sudo sed -i 's/^#*RuntimeWatchdogSec=.*/RuntimeWatchdogSec=15/' /etc/systemd/system.conf && "
    "([ -d node_modules/firebase ] || npm install firebase --save) && "
    "(pm2 delete printer 2>/dev/null || true) && "
    "pm2 start server.js --name printer --max-memory-restart 200M --node-args='--max-old-space-size=192' && "
    "pm2 restart lights && "
    "(pm2 delete litter 2>/dev/null || true) && "
    "pm2 start litter/start_listener.sh --name litter --max-memory-restart 180M && "
    "pm2 save"
)
stdin, stdout, stderr = ssh.exec_command(cmd, timeout=180)

out_text = stdout.read().decode('utf-8', errors='replace')
err_text = stderr.read().decode('utf-8', errors='replace')
print("Service restart output:\n", out_text)
if err_text.strip():
    print("Stderr:\n", err_text)

sftp.close()
ssh.close()
print("==========================================")
print(" 🎉 Deployment completed successfully!")
print("==========================================")
