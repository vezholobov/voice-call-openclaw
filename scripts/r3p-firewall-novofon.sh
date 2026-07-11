#!/bin/sh
# Source-restricted DNAT for Asterisk on a home network behind CGNAT.
# Adapted from openwrt-router-admin + voice-telephony-stack pitfalls.
#
# Usage:
#   1. Edit IPS to match your provider's current edge set.
#   2. Run as root on the router (or via SSH). The host of the
#      Asterisk container is the value of $DST.
#   3. After this, `/etc/init.d/firewall restart` and verify with:
#         nft list chain inet fw4 dstnat_wan | grep <provider-IP>
#
# Why one redirect per IP instead of a list: fw4's `redirect.src_ip`
# silently skips when given a space-separated list and the rule is
# never added to the chain (`option 'src_ip' must not be a list`).
set -eu

IPS='__PROVIDER_IPS__'
DST='__AST_HOST__'

# Optional: replace existing broad `SIP`/`RTP` DNATs.
# uci delete firewall.asterisk-sip
# uci delete firewall.asterisk-rtp

for ip in $IPS; do
  for tuple in "sip-signaling udp 5060 5060" "sip-tcp tcp 5060 5060" "rtp udp 10000-20000 10000-20000"; do
    set -- $tuple
    name="asterisk-$1-$ip"
    proto=$2
    dp=$3
    tdp=$4
    uci -q delete "firewall.$name" 2>/dev/null || true
    uci add firewall redirect
    uci set "firewall.@redirect[-1].name=$name"
    uci set firewall.@redirect[-1].src=wan
    uci set firewall.@redirect[-1].dest=lan
    uci set firewall.@redirect[-1].proto="$proto"
    uci set firewall.@redirect[-1].src_ip="$ip"
    uci set firewall.@redirect[-1].src_dport="$dp"
    uci set firewall.@redirect[-1].dest_ip="$DST"
    uci set firewall.@redirect[-1].dest_port="$tdp"
    uci set firewall.@redirect[-1].target=DNAT
    uci set firewall.@redirect[-1].enabled=1
  done
done

uci commit firewall
/etc/init.d/firewall restart
echo "done; verify with: nft list chain inet fw4 dstnat_wan | grep -E 'sip|rtp'"
