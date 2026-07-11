#!/bin/sh
set -eu
export PATH="/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
mkdir -p /var/log/asterisk /var/run/asterisk /var/spool/asterisk /var/lib/asterisk
chown -R asterisk:asterisk /var/log/asterisk /var/run/asterisk /var/spool/asterisk /var/lib/asterisk 2>/dev/null || true
exec "$@"
