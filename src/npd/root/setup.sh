#!/bin/bash
# Sets up a server for npd, or upgrades npd on one. Safe to run again.
#
#   sudo ./setup.sh --allow github.com/me --site https://example.com \
#     --laptop-key laptop.pub --deploy-key npd_deploy.pub
#
# Later runs need no options: they keep the settings and keys that are there.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin

source=git+https://github.com/gnatpat/npd
allow='' site='' laptop_key='' deploy_key='' pythons='3.12 3.13 3.14'
usage() { sed -n '2,7s/^# \{0,1\}//p' "$0"; echo "  --source <npd to install>  --pythons '3.12 3.13 3.14'"; exit 2; }
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case $1 in
    --allow) allow=$2 ;; --site) site=$2 ;; --source) source=$2 ;; --pythons) pythons=$2 ;;
    --laptop-key) laptop_key=$(cat "$2") ;; --deploy-key) deploy_key=$(cat "$2") ;;
    *) usage ;;
  esac
  shift 2
done
[ "$(id -u)" = 0 ] || { echo "setup.sh: run it with sudo" >&2; exit 1; }
if [ ! -e /srv/npd/config.toml ] && { [ -z "$allow" ] || [ -z "$site" ]; }; then
  echo "setup.sh: the first run needs --allow and --site" >&2; exit 2
fi
# These end up in files that are read as settings and as keys.
for value in "$allow" "$site"; do
  [[ $value =~ ^[A-Za-z0-9:/._-]*$ ]] || { echo "setup.sh: unexpected characters in $value" >&2; exit 2; }
done
for key in "$laptop_key" "$deploy_key"; do
  [[ -z $key || $key =~ ^(ssh-|ecdsa-|sk-)[^$'\n']*$ ]] ||
    { echo "setup.sh: a key file must be one public key (.pub)" >&2; exit 2; }
done

step() { printf '\n== %s\n' "$*"; }

step "Packages"
missing=()
for package in ca-certificates curl git nginx restic; do
  dpkg -s "$package" >/dev/null 2>&1 || missing+=("$package")
done
if [ ${#missing[@]} -gt 0 ]; then
  apt-get update -q
  DEBIAN_FRONTEND=noninteractive apt-get install -y -q "${missing[@]}"
fi
if [ ! -x /usr/local/bin/uv ]; then
  curl -LsSf https://astral.sh/uv/install.sh |
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh
fi

step "npd"
# Root's, so that nothing that takes over the npd user can change npd itself.
install -d /opt/npd /opt/npd/python
uv venv -q --clear --python /usr/bin/python3 /opt/npd/venv.new
uv pip install -q --python /opt/npd/venv.new/bin/python "$source"
root_files=$(/opt/npd/venv.new/bin/python -I -c 'import npd, pathlib; print(pathlib.Path(npd.__file__).parent / "root")')
# A Python environment keeps its own path, so it is made again in place once it is known to install.
uv venv -q --clear --python /usr/bin/python3 /opt/npd/venv
uv pip install -q --python /opt/npd/venv/bin/python "$source"
rm -rf /opt/npd/venv.new
root_files=${root_files/venv.new/venv}
ln -sfn /opt/npd/venv/bin/npd-server /usr/local/bin/npd-server
ln -sfn /opt/npd/venv/bin/npd-deploy /usr/local/bin/npd-deploy
# shellcheck disable=SC2086
[ -z "$pythons" ] || UV_PYTHON_INSTALL_DIR=/opt/npd/python uv python install -q --no-bin $pythons

step "Users and folders"
getent group npd-apps >/dev/null || groupadd --system npd-apps
# It needs a shell, as sshd uses one to run the command its keys are locked to.
id -u npd >/dev/null 2>&1 ||
  useradd --system --user-group --no-create-home --home-dir /srv/npd/home --shell /bin/sh npd
usermod -aG systemd-journal npd # to show an app's log
# Root's, so npd can neither add a key for itself nor put a link where an app's folder goes.
install -d -m 0755 /srv/npd /srv/npd/apps /srv/npd/data /srv/npd/cache /srv/npd/work
install -d -m 0750 -g npd /srv/npd/home /srv/npd/home/.ssh
install -d -m 0700 -o npd -g npd /srv/npd/state /srv/npd/repos
install -d -m 0755 -o npd -g npd /etc/nginx/npd.d
if [ ! -e /srv/npd/config.toml ]; then
  printf 'allowed_repos = ["%s"]\nsite_url = "%s"\n' "$allow" "$site" > /srv/npd/config.toml
fi

step "SSH keys"
keys=/srv/npd/home/.ssh/authorized_keys
touch "$keys"
lock_key() { # the command it is locked to, other options, the key
  [ -n "$3" ] || return 0
  grep -vF "command=\"$1\"" "$keys" > "$keys.new" || true
  echo "restrict,$2command=\"$1\" $3" >> "$keys.new"
  mv "$keys.new" "$keys"
}
lock_key /usr/local/bin/npd-server pty, "$laptop_key"
lock_key /usr/local/bin/npd-deploy '' "$deploy_key"
chown root:npd "$keys"; chmod 0640 "$keys"

step "Access to private repositories"
# npd can read this file and not change it.
credentials=/srv/npd/home/git-credentials
[ -e "$credentials" ] || install -m 0640 -g npd /dev/null "$credentials"
cat > /srv/npd/home/.gitconfig <<'GIT'
[credential "https://github.com"]
	helper = "!f() { test \"$1\" = get && cat /srv/npd/home/git-credentials; }; f"
GIT
[ -s "$credentials" ] || echo "None yet: see \"Private repositories\" in npd's docs/server.md"

step "Root's part"
install -m 0755 "$root_files/npd-root" "$root_files/npd-make-users" /usr/local/sbin/
install -m 0644 "$root_files"/units/* /etc/systemd/system/
visudo -cqf "$root_files/sudoers"
install -m 0440 "$root_files/sudoers" /etc/sudoers.d/npd
systemctl daemon-reload

step "Done"
runuser -u npd -- /usr/local/bin/npd-server list
grep -rqs 'npd\.d/\*\.conf' /etc/nginx/sites-enabled /etc/nginx/conf.d ||
  echo "Add this inside your site's server { } block, then reload nginx:
  include /etc/nginx/npd.d/*.conf;"
