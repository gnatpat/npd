#!/bin/bash
# Sets up a server for npd, or upgrades npd on one. Safe to run again. `npd
# setup-server` copies it here and runs it, and it can also be run by hand.
#
#   sudo ./setup.sh --allow github.com/me --site https://example.com \
#     --laptop-key laptop.pub --deploy-key npd_deploy.pub
#
# Later runs need no options: they keep the settings and keys that are there.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
umask 022 # whatever root's is: every app's user must be able to read npd and its Pythons

source=git+https://github.com/gnatpat/npd
allow='' site='' laptop_key='' deploy_key='' pythons='3.12 3.13 3.14'
token_file='' token_expires='' new_site='' https='' https_email='' replace_deploy_key=''
usage() {
  sed -n '2,8s/^# \{0,1\}//p' "$0"
  cat <<'OPTIONS'
  --source <npd to install>        --pythons '3.12 3.13 3.14'
  --github-token-file <file>       --github-token-expires <2028-01-31 or never>
  --nginx-site <domain>            --https <domain>
  --https-email <address or none>  for the certificate; --https agrees to Let's Encrypt's terms
  --replace-deploy-key yes
OPTIONS
  exit 2
}
while [ $# -gt 0 ]; do
  [ $# -ge 2 ] || usage
  case $1 in
    --allow) allow=$2 ;; --site) site=$2 ;; --source) source=$2 ;; --pythons) pythons=$2 ;;
    --laptop-key) laptop_key=$(cat "$2") ;; --deploy-key) deploy_key=$(cat "$2") ;;
    --github-token-file) token_file=$2 ;; --github-token-expires) token_expires=$2 ;;
    --nginx-site) new_site=$2 ;; --https) https=$2 ;; --https-email) https_email=$2 ;; --replace-deploy-key) replace_deploy_key=$2 ;;
    *) usage ;;
  esac
  shift 2
done
fail() { echo "setup.sh: $*" >&2; exit 2; }

if [ ! -e /srv/npd/config.toml ] && { [ -z "$allow" ] || [ -z "$site" ]; }; then
  fail "the first run needs --allow and --site"
fi
# These end up in files that are read as settings and as keys.
for value in "$allow" "$site"; do
  [[ $value =~ ^[A-Za-z0-9:/._-]*$ ]] || fail "unexpected characters in $value"
done
for domain in "$new_site" "$https"; do
  [[ -z $domain || $domain =~ ^[A-Za-z0-9][A-Za-z0-9.-]*$ ]] || fail "not a domain: $domain"
done
if [ -n "$https" ]; then
  [[ $https_email =~ ^(none|[^@[:space:]-][^@[:space:]]*@[^@[:space:]]+)$ ]] ||
    fail "--https-email must be an email address, or none"
fi
for key in "$laptop_key" "$deploy_key"; do
  [[ -z $key || $key =~ ^(ssh-|ecdsa-|sk-)[^$'\n']*$ ]] ||
    fail "a key file must be one public key (.pub)"
done
if [ -n "$token_file" ]; then
  [[ $token_expires =~ ^(never|[0-9]{4}-[0-9]{2}-[0-9]{2})$ ]] || fail "--github-token-expires must be a date or never"
  token=$(cat "$token_file")
  rm -f -- "$token_file" # so that it isn't left behind if this is stopped
  # Not quoted in the message: what is in there is a secret.
  [[ $token =~ ^[A-Za-z0-9_]+$ ]] || fail "$token_file must hold a GitHub token and nothing else"
fi
[ "$(id -u)" = 0 ] || { echo "setup.sh: run it with sudo" >&2; exit 1; }

keys=/srv/npd/home/.ssh/authorized_keys
if [ -n "$deploy_key" ] && [ "$replace_deploy_key" != yes ] && [ -e "$keys" ]; then
  # Checked first, so that refusing it changes nothing.
  current=$(grep -F 'command="/usr/local/bin/npd-deploy"' "$keys" || true)
  if [[ -n $current && $current != *"$(cut -d' ' -f1,2 <<<"$deploy_key")"* ]]; then
    fail "this server has another deploy key, which your apps' repositories on GitHub hold. Use" \
      "that one (~/.ssh/npd_deploy on the laptop it was made on), or add --replace-deploy-key" \
      "and then give each repository the new one"
  fi
fi

log=/var/log/npd-setup.log
install -m 0600 /dev/null "$log"
step() { printf '  %s\n' "$*"; printf '\n== %s\n' "$*" >> "$log"; }
# What a program prints goes in the log, and on the screen only if it fails.
quietly() {
  "$@" >> "$log" 2>&1 && return
  printf '\nsetup.sh: this failed: %s\n' "$*" >&2
  tail -n 30 "$log" >&2
  echo "The whole log is in $log" >&2
  exit 1
}
install_packages() {
  quietly apt-get update -q
  quietly env DEBIAN_FRONTEND=noninteractive apt-get install -y -q "$@"
}

missing=()
for package in ca-certificates curl git nginx restic; do
  dpkg -s "$package" >/dev/null 2>&1 || missing+=("$package")
done
if [ ${#missing[@]} -gt 0 ]; then
  step "Installing ${missing[*]}"
  install_packages "${missing[@]}"
fi
if [ ! -x /usr/local/bin/uv ]; then
  step "Installing uv"
  quietly bash -o pipefail -c 'curl -LsSf https://astral.sh/uv/install.sh |
    env UV_INSTALL_DIR=/usr/local/bin UV_NO_MODIFY_PATH=1 sh'
fi

# So that npd isn't replaced under a deploy. Only read, as npd owns what is in there.
if [ -e /srv/npd/state/lock ]; then
  exec 9</srv/npd/state/lock
  flock -n 9 || { step "Waiting for another npd command to finish"; flock 9; }
fi

step "Installing npd, and Python ${pythons// /, }"
# Root's, so that nothing that takes over the npd user can change npd itself.
install -d /opt/npd /opt/npd/python
quietly uv venv --clear --python /usr/bin/python3 /opt/npd/venv.new
quietly uv pip install --python /opt/npd/venv.new/bin/python "$source"
root_files=$(/opt/npd/venv.new/bin/python -I -c 'import npd, pathlib; print(pathlib.Path(npd.__file__).parent / "root")')
# A Python environment keeps its own path, so it is made again in place once it is known to install.
quietly uv venv --clear --python /usr/bin/python3 /opt/npd/venv
quietly uv pip install --python /opt/npd/venv/bin/python "$source"
rm -rf /opt/npd/venv.new
root_files=${root_files/venv.new/venv}
ln -sfn /opt/npd/venv/bin/npd-server /usr/local/bin/npd-server
ln -sfn /opt/npd/venv/bin/npd-deploy /usr/local/bin/npd-deploy
# shellcheck disable=SC2086
[ -z "$pythons" ] || quietly env UV_PYTHON_INSTALL_DIR=/opt/npd/python uv python install --no-bin $pythons

step "Making npd's user and folders"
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

step "Adding the SSH keys"
touch "$keys"
add_key() { # the lines it replaces, the command it is locked to, other options, the key
  grep -vF -- "$1" "$keys" > "$keys.new" || true
  echo "restrict,$3command=\"$2\" $4" >> "$keys.new"
  mv "$keys.new" "$keys"
}
# Beside those of other laptops. GitHub has only one.
[ -z "$laptop_key" ] ||
  add_key "$(cut -d' ' -f1,2 <<<"$laptop_key")" /usr/local/bin/npd-server pty, "$laptop_key"
[ -z "$deploy_key" ] ||
  add_key 'command="/usr/local/bin/npd-deploy"' /usr/local/bin/npd-deploy '' "$deploy_key"
chown root:npd "$keys"; chmod 0640 "$keys"

[ -z "$token_file" ] || step "Saving the GitHub token"
# npd can read this file and not change it.
credentials=/srv/npd/home/git-credentials
[ -e "$credentials" ] || install -m 0640 -g npd /dev/null "$credentials"
cat > /srv/npd/home/.gitconfig <<'GIT'
[credential "https://github.com"]
	helper = "!f() { test \"$1\" = get && cat /srv/npd/home/git-credentials; }; f"
GIT
if [ -n "$token_file" ]; then
  printf 'username=x-access-token\npassword=%s\n' "$token" > "$credentials"
  sed -i -e '/^github_token_expires *=/d' -e '$a\' /srv/npd/config.toml # and ends its last line
  printf 'github_token_expires = "%s"\n' "$token_expires" >> /srv/npd/config.toml
fi

step "Installing npd's services"
install -m 0755 "$root_files/npd-root" "$root_files/npd-make-users" /usr/local/sbin/
install -m 0644 "$root_files"/units/* /etc/systemd/system/
quietly visudo -cf "$root_files/sudoers"
install -m 0440 "$root_files/sudoers" /etc/sudoers.d/npd
systemctl daemon-reload

if [ -n "$new_site" ]; then
  step "Making an nginx site for $new_site, in /etc/nginx/sites-available"
  site_file=/etc/nginx/sites-available/$new_site link=/etc/nginx/sites-enabled/$new_site
  if [ -e "$site_file" ] || [ -e "$link" ]; then
    step "It is already there, so it was left alone"
  else
    cat > "$site_file" <<NGINX
# Made by npd's setup, and yours to change from now on.
server {
	listen 80;
	listen [::]:80;
	server_name $new_site;

	# Each app's part, which npd writes.
	include /etc/nginx/npd.d/*.conf;
}
NGINX
    ln -s "$site_file" "$link"
    if ! nginx -t -q; then
      rm "$link" "$site_file"
      echo "setup.sh: nginx refused the new site, so it was taken away again" >&2
      exit 1
    fi
    systemctl reload nginx
  fi
fi

if [ -n "$https" ]; then
  step "Installing certbot"
  missing=()
  for package in certbot python3-certbot-nginx; do
    dpkg -s "$package" >/dev/null 2>&1 || missing+=("$package")
  done
  [ ${#missing[@]} = 0 ] || install_packages "${missing[@]}"
  step "Getting an https certificate for $https, which certbot also renews"
  contact=(--register-unsafely-without-email)
  [ "$https_email" = none ] || contact=(-m "$https_email" --no-eff-email)
  quietly certbot --nginx --non-interactive --agree-tos --redirect --keep-until-expiring "${contact[@]}" -d "$https"
fi

runuser -u npd -- /usr/local/bin/npd-server list >/dev/null
# -R, as the sites there are links.
grep -Rqs 'npd\.d/\*\.conf' /etc/nginx/sites-enabled /etc/nginx/conf.d ||
  step "Your nginx site still needs this line, inside its server { } block: include /etc/nginx/npd.d/*.conf;"
