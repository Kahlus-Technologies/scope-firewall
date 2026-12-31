#!/bin/sh
# The only way an agent may post a review request. Install it so the agent can run it
# but not change it, and so it runs as a separate user that owns the job file, the record
# file and the sender's credentials:
#
#   sudo useradd --system postgate
#   sudo install -o root -g root -m 755 post-gate-wrapper.sh /usr/local/bin/acme-request-review
#   sudo install -o postgate -g postgate -m 600 acme.toml /etc/scope-firewall/acme.toml   # folder: root, 755
#   sudo install -d -o postgate -g postgate -m 700 /var/lib/scope-firewall                # ledger lives here
#   # the sender's token: readable by postgate only (chmod 600), never by the agent's user
#
# sudoers (sudo visudo -f /etc/sudoers.d/acme-post-gate). The trailing "" means no arguments:
#
#   agent ALL=(postgate) NOPASSWD: /usr/local/bin/acme-request-review ""
#
# The agent sends the reviewer on the first line, optionally followed by the change link
# when this is a details reply, then the text:
#
#   { echo "sam"; cat post.md; } | sudo -u postgate /usr/local/bin/acme-request-review
#   { echo "sam https://git.example.com/acme/app/-/merge_requests/12"; cat details.md; } | sudo -u postgate ...
set -eu
[ "$#" -eq 0 ] || { echo "acme-request-review takes no arguments; send the reviewer and text on stdin" >&2; exit 2; }
CONFIG=/etc/scope-firewall/acme.toml
IFS=' ' read -r reviewer reply_to || { echo "first line must be the reviewer" >&2; exit 2; }
case "$reviewer" in ''|*[!A-Za-z0-9._-]*) echo "bad reviewer name" >&2; exit 2;; esac
tmp=$(mktemp)
trap 'rm -f "$tmp"' EXIT
cat > "$tmp"
if [ -n "${reply_to:-}" ]; then
  exec scope-firewall post send --config "$CONFIG" --reviewer "$reviewer" --text "$tmp" --reply-to "$reply_to"
fi
exec scope-firewall post send --config "$CONFIG" --reviewer "$reviewer" --text "$tmp"
