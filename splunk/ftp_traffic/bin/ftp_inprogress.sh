#!/bin/sh
# Lists uploads still arriving: files whose names start with a dot.
# Change the folder; add more find lines for more folders.
find /srv/ftp/inbound -maxdepth 1 -type f -name '.*' \
  ! -name .ftpquota ! -name .htaccess ! -name .message \
  -printf 'path="%p" size=%s mtime=%T@\n'
