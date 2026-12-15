# FTP Traffic Charts

A one-page dashboard for FTP server traffic: files received per hour, day and week, a weekday-by-hour heatmap, busiest times, accounts, and failed uploads and logins. It reads standard **xferlog** files (vsftpd, ProFTPD, Pure-FTPd) and **vsftpd.log**, including rotated `.gz` files.

It works in two ways:

- **Offline:** open `index.html` in a browser and drop your log files onto it. Nothing is uploaded; everything stays in the browser.
- **Live:** run `ftpstream.py` on the FTP server. It serves the page, loads the logs already on disk, and adds each new transfer within about a second.

## Live view

Requires Python 3.7+ and nothing else.

```sh
# on the FTP server, in this folder
sudo python3 ftpstream.py                                 # finds logs in the usual places
sudo python3 ftpstream.py /var/log/xferlog /var/log/vsftpd.log   # or name them
```

It only reads the logs. By default it listens on `127.0.0.1:8470` only, so you reach it through an SSH tunnel from your own machine:

```sh
ssh -L 8470:localhost:8470 you@ftp-server
# then open http://localhost:8470
```

### On a headless server, opened from other machines

Listen on the network and set a sign-in, so the page isn't open to anyone who can reach the port:

```sh
sudo FTPSTREAM_AUTH='admin:pick-a-password' python3 ftpstream.py --host 0.0.0.0
# then open http://<server-ip>:8470 from any machine and sign in
```

If a firewall is running, open the port too, for example `sudo ufw allow 8470/tcp`. The sign-in is HTTP Basic auth over plain HTTP, which is fine on a trusted LAN. For anything reachable from the internet, put it behind a reverse proxy with HTTPS (nginx, Caddy) or keep using the SSH tunnel.

Options: `--port 8470`, `--host 127.0.0.1` (`0.0.0.0` for every interface), `--auth user:password` (or the `FTPSTREAM_AUTH` variable, which other users can't see in `ps`), `--page path/to/index.html`.

Log rotation (rename or copytruncate) is handled, and a browser that loses its connection catches up on what it missed when it reconnects.

### Keep it running (systemd)

```ini
# /etc/systemd/system/ftpstream.service
[Unit]
Description=FTP traffic charts (live)
After=network.target

[Service]
ExecStart=/usr/bin/python3 /opt/ftp-traffic-charts/ftpstream.py --host 0.0.0.0
EnvironmentFile=/etc/ftpstream.env
Restart=on-failure

[Install]
WantedBy=multi-user.target
```

```sh
echo "FTPSTREAM_AUTH=admin:pick-a-password" | sudo tee /etc/ftpstream.env
sudo chmod 600 /etc/ftpstream.env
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
