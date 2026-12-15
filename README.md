# FTP Traffic Charts

A one-page dashboard for FTP server traffic: files received per hour, day and week, a weekday-by-hour heatmap, busiest times, accounts, and failed uploads and logins. It reads standard **xferlog** files (vsftpd, ProFTPD, Pure-FTPd) and **vsftpd.log**, including rotated `.gz` files.

It works in two ways:

- **Offline:** open `index.html` in a browser and drop your log files onto it. Nothing is uploaded; everything stays in the browser.
- **Live:** run `ftpstream.py` on the FTP server. It serves the page, loads the logs already on disk, and adds each new transfer within about a second.

The page has three tabs:

- **Overview** (`#overview`): files per hour, day and week, time of day, a weekday-by-hour heatmap, quiet spells (stretches with no files for over 1, 2, 3, 6, 12 or 24 hours), accounts and failures, for the range you pick.
- **Live** (`#live`): files today and in the last hour, time since the last file, uploads still arriving, and the newest files received.
- **Set up** (`#setup`): these instructions, step by step, with copy buttons.
- **Splunk** (`#splunk`): how to get the same views in Splunk, with a ready-made Splunk app to download. The app's files are also in [`splunk/ftp_traffic`](splunk/ftp_traffic).

## Live view

Requires Python 3.7+ and nothing else.

It doesn't need root. Give it its own user that can read the logs (on most systems the `adm` group can) and list the upload folder if you use `--watch`:

```sh
sudo useradd --system --user-group --no-create-home --groups adm ftpstream

# on the FTP server, in this folder
sudo -u ftpstream python3 ftpstream.py                                 # finds logs in the usual places
sudo -u ftpstream python3 ftpstream.py /var/log/xferlog /var/log/vsftpd.log   # or name them
```

It only reads the logs. By default it listens on `127.0.0.1:8470` only, so you reach it through an SSH tunnel from your own machine:

```sh
ssh -L 8470:localhost:8470 you@ftp-server
# then open http://localhost:8470
```

### On a headless server, opened from other machines

Listen on the network and set a sign-in, so the page isn't open to anyone who can reach the port:

```sh
sudo -u ftpstream FTPSTREAM_AUTH='admin:pick-a-password' python3 ftpstream.py --host 0.0.0.0
# then open http://<server-ip>:8470 from any machine and sign in
```

If a firewall is running, open the port too, for example `sudo ufw allow 8470/tcp`. The sign-in is HTTP Basic auth over plain HTTP, which is fine on a trusted LAN. For anything reachable from the internet, use HTTPS: see the next section, or put it behind a reverse proxy (nginx, Caddy), or keep using the SSH tunnel.

Options: `--tls-cert cert.pem --tls-key key.pem` (HTTPS), `--port 8470`, `--host 127.0.0.1` (`0.0.0.0` for every interface), `--auth user:password` (or the `FTPSTREAM_AUTH` variable, which other users can't see in `ps`), `--page path/to/index.html`.

### Open it by the server's public IP

Use HTTPS, a password and a firewall that lets only you in. Make a self-signed certificate for the IP once:

```sh
IP=203.0.113.10                     # the server's public IP
sudo mkdir -p /etc/ftpstream
sudo openssl req -x509 -newkey rsa:2048 -nodes -days 825 \
  -keyout /etc/ftpstream/key.pem -out /etc/ftpstream/cert.pem \
  -subj "/CN=$IP" -addext "subjectAltName=IP:$IP"
sudo chown root:ftpstream /etc/ftpstream/key.pem /etc/ftpstream/cert.pem
sudo chmod 640 /etc/ftpstream/key.pem
```

Then run it with the certificate, and allow only your own address through the firewall (and the cloud provider's firewall, if there is one):

```sh
sudo -u ftpstream FTPSTREAM_AUTH='admin:pick-a-long-password' python3 ftpstream.py \
  --host 0.0.0.0 --tls-cert /etc/ftpstream/cert.pem --tls-key /etc/ftpstream/key.pem
sudo ufw allow from 198.51.100.25 to any port 8470 proto tcp     # your address
# then open https://203.0.113.10:8470 and sign in
```

The browser warns once that it doesn't know the certificate, because you made it; the connection is still encrypted. For no warning, give the server a domain name and put it behind a proxy that gets a free certificate (Caddy does it by itself).

### Uploads in progress

The logs only record an upload once it has finished. If your uploads arrive in a known folder under a temporary name that starts with a dot (`.report.csv`) and are renamed when done, name that folder and the page also shows what is uploading right now: file, size so far, speed, and uploads that have stopped growing.

```sh
sudo -u ftpstream python3 ftpstream.py --watch /srv/ftp/inbound                     # repeat --watch for more folders
sudo -u ftpstream python3 ftpstream.py --watch /srv/ftp --watch-recursive --stall 600  # include subfolders; stalled after 10 min (default 5)
```

Files such as `.ftpquota` and `.htaccess` are ignored. It only lists the folder about once a second and reads each file's size and time; it never opens the files, so it can't get in the way of an upload. The `ftpstream` user needs permission to list the folder.

Log rotation (rename or copytruncate) is handled, and a browser that loses its connection catches up on what it missed when it reconnects.

### Keep it running (systemd)

```ini
# /etc/systemd/system/ftpstream.service
[Unit]
Description=FTP traffic charts (live)
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/ftp-traffic-charts/ftpstream.py --host 0.0.0.0 \
  --tls-cert /etc/ftpstream/cert.pem --tls-key /etc/ftpstream/key.pem
User=ftpstream
Group=ftpstream
SupplementaryGroups=adm
EnvironmentFile=/etc/ftpstream.env
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```sh
echo "FTPSTREAM_AUTH=admin:pick-a-password" | sudo tee /etc/ftpstream.env
sudo chmod 600 /etc/ftpstream.env    # systemd reads it before switching to the ftpstream user
sudo systemctl enable --now ftpstream
```

## Where the logs live

| Server | Log | Setting |
|---|---|---|
| vsftpd | `/var/log/xferlog` | `xferlog_enable=YES`, `xferlog_std_format=YES` |
| vsftpd | `/var/log/vsftpd.log` | `dual_log_enable=YES` (or `xferlog_std_format=NO`) |
| ProFTPD | `/var/log/proftpd/xferlog` | default |
| Pure-FTPd | `/var/log/pureftpd.log` | `AltLog xferlog:/var/log/pureftpd.log` |

## What gets counted

A file counts as **received** when xferlog records a completed incoming transfer (`i` … `c`). If only vsftpd.log is present, its `OK UPLOAD` lines are counted instead, so nothing is counted twice. Incomplete transfers and `FAIL UPLOAD` lines are failed uploads, and `FAIL LOGIN` lines are failed logins. Times are the server's local time as written in the log.

## Privacy

The page shows FTP account names, client IP addresses and file names. Don't open `ftpstream.py` to the network without setting `FTPSTREAM_AUTH`, and don't expose it to the internet without HTTPS in front of it.
