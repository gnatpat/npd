# A new server

This document takes a new server from a provider's root password to running npd, with a login of
your own, key-only SSH and a firewall. It is written for Ubuntu 26.04. In the commands, replace:

- `<server-ip>` with the server's address
- `<domain>` with your domain, such as `example.com`
- `<username>` with the name you want to log in as

Most of this is about the whole server, so npd leaves it to you. Do it in order: each step keeps
a way in until the next one is checked.

## Before you start

- Choose a server with at least 2 GB of memory, and find the provider's web console. It still
  works if you lock yourself out of SSH
- Point your domain at the server's address. Certificates need it, and it can take a while
- Have an SSH key on your computer. `ssh-keygen -t ed25519` makes one

## Updates

On your computer:

```bash
# Log in to the server as root
ssh root@<server-ip>
```

On the server, as root:

```bash
# Fetch the list of available updates, then install them all
apt update && apt full-upgrade

# Restart, so that everything runs the new versions. This also logs you out
reboot
```

If it asks about a changed configuration file, keep the version that is installed. Ubuntu installs
security updates by itself after this, but some need a restart: `/var/run/reboot-required` exists
when one does.

## Your own user

On your computer, once the server is back:

```bash
ssh root@<server-ip>
```

On the server, as root:

```bash
# Make the user. It asks for a password, which sudo will ask for later,
# and for a name and phone number, which can be left empty
adduser <username>

# Let the user run commands as root with sudo
usermod -aG sudo <username>

# Go back to your computer
exit
```

On your computer:

```bash
# Add your public key to the new user. It asks for the password you just chose
ssh-copy-id -i ~/.ssh/id_ed25519.pub <username>@<server-ip>

# Log in as the new user. This shouldn't ask for the server's password
ssh <username>@<server-ip>
```

On the server, as your user:

```bash
# Check that sudo works. It asks for your password, then prints "root"
sudo whoami
```

Stay logged in for the next step.

### If `ssh-copy-id` says "Permission denied"

Skip this if it worked. `ssh-copy-id` logs in with your password to add your key, and some
providers only allow logging in with a key. Root already has your key on those servers, so you can
copy it from root to your new user instead.

On your computer, log in with `ssh root@<server-ip>`. Then on the server, as root:

```bash
# Make the folder for the user's keys, which only they can open
install -d -m 700 -o <username> -g <username> /home/<username>/.ssh

# Copy root's list of allowed keys into it, and make the copy the user's
install -m 600 -o <username> -g <username> /root/.ssh/authorized_keys /home/<username>/.ssh/authorized_keys
```

Then log in with `ssh <username>@<server-ip>`, and check `sudo` as above.

## SSH

Turn off logging in as root, and with a password. Bots try both on every public server. Keep this
session open until the checks at the end have passed.

On the server, as your user:

```bash
# Write a settings file for SSH: no root logins, and no passwords in either of the
# two ways that SSH can ask for one
sudo tee /etc/ssh/sshd_config.d/00-login.conf <<'EOF'
PermitRootLogin no
PasswordAuthentication no
KbdInteractiveAuthentication no
EOF

# Check the settings for mistakes, and only if there are none, start using them.
# Sessions that are already open stay open
sudo sshd -t && sudo systemctl reload ssh

# Show the settings that SSH ended up with. All three should say "no"
sudo sshd -T | grep -E '^(permitrootlogin|passwordauthentication|kbdinteractiveauthentication)'
```

SSH uses the first value it finds, reading these files in order of name, and providers often add
their own. If the last command shows a `yes`, a file that sorts before `00-login.conf` has set it:
rename yours to come first, and reload again.

On your computer, in a second terminal:

```bash
# Your key should still get in, so this prints "ok"
ssh <username>@<server-ip> echo ok

# Root should be refused, with "Permission denied (publickey)"
ssh root@<server-ip>

# So should logging in without your key
ssh -o PubkeyAuthentication=no <username>@<server-ip>
```

## Firewall

Only SSH and nginx need to be reachable. Apps listen on `127.0.0.1`, so the firewall is for
anything that opens a port by mistake.

On the server, as your user:

```bash
# Allow SSH. Do this before turning the firewall on, or it locks you out
sudo ufw allow OpenSSH

# Allow http and https, for nginx
sudo ufw allow 80,443/tcp

# Turn the firewall on, now and after every restart. Everything else is blocked
sudo ufw enable

# Show the rules: "deny (incoming)", and the ports above
sudo ufw status verbose
```

Keep port 80 open when you use https, as renewing the certificate needs it. If your provider has a
firewall too, it has to allow the same ports.

## Swap and time zone

Swap is disk space that the server uses when memory runs out. Without it, one large build can get
other programs killed.

On the server, as your user:

```bash
# Show the swap there is. If this prints anything, skip the rest of this block
swapon --show

# Set aside 2 GB of disk
sudo fallocate -l 2G /swapfile

# Let only root read it, as it holds whatever was in memory
sudo chmod 600 /swapfile

# Prepare the file for use as swap, then start using it
sudo mkswap /swapfile
sudo swapon /swapfile

# Use it after every restart too
echo '/swapfile none swap sw 0 0' | sudo tee -a /etc/fstab
```

The time zone decides when nightly backups run and what an app thinks "today" is:

```bash
# `timedatectl list-timezones` lists the names
sudo timedatectl set-timezone Europe/London
```

## npd

On your computer:

```bash
# Install npd
uv tool install git+https://github.com/gnatpat/npd

# Set up the server, with a certificate for https
npd setup-server <username>@<server-ip> --site https://<domain> --https
```

[The server page](server.md#setup) explains what it asks and what it installs. Use the same login
to upgrade npd later, as root can't log in any more.

On the server, as your user, install what your builds need that npd doesn't, such as Node.js:

```bash
sudo apt install nodejs npm
```

## Checks

- `npd list` answers
- `https://<domain>` loads without a warning, and `http://` leads to it
- `sudo certbot renew --dry-run` succeeds
- After `sudo reboot`, all of these still work, `sudo ufw status` says `active`, and
  `swapon --show` lists the swap file

Write down what you did and when, somewhere that isn't the server.
