rc 0
--- stderr
cct: note: no shared image builder on this host, so every new cell builds its own image; deploy cct-imgbuild (docs/ISOLATION.md) to share builds.
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --fleet kiln --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/20: install the container tools'
sudo apt-get install -y podman uidmap crun passt aardvark-dns acl

echo '== 2/20: create the org user (no login shell, own home, own subuid range 200000)'
id -u cct-org-acme-lab--kiln >/dev/null 2>&1 || sudo useradd --create-home --shell /usr/sbin/nologin --comment "cct org acme-lab--kiln" -K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 -u 60000 cct-org-acme-lab--kiln

echo '== 3/20: give it a private subuid/subgid range'
grep -q '^cct-org-acme-lab--kiln:' /etc/subuid || sudo usermod --add-subuids 200000-265535 --add-subgids 200000-265535 cct-org-acme-lab--kiln

echo '== 4/20: let its containers outlive logins'
sudo loginctl enable-linger cct-org-acme-lab--kiln

echo '== 5/20: delegate cgroup controllers to user managers (limits for rootless containers)'
sudo mkdir -p /etc/systemd/system/user@.service.d && printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/cct-delegate.conf >/dev/null && sudo systemctl daemon-reload

echo '== 6/20: make the cell root <CELLS>/acme-lab--kiln OUTSIDE /home (owned by operator); cct-org-acme-lab--kiln may only walk through it and its socket directory'
sudo install -d -m 0755 -o root -g root <CELLS> && sudo install -d -m 0700 -o operator -g "$(id -gn)" <CELLS>/acme-lab--kiln <CELLS>/acme-lab--kiln/project <CELLS>/acme-lab--kiln/sock && sudo setfacl -m u:cct-org-acme-lab--kiln:x <CELLS>/acme-lab--kiln <CELLS>/acme-lab--kiln/sock

echo '== 7/20: write the cell'"'"'s seccomp profile as a root-owned file (cct-enter requires it)'
s=$(PYTHONPATH=<REPO> <PYTHON> -c 'from cct.containerrunner import seccomp_text; print(seccomp_text(), end='"'"''"'"')')
printf '%s\n' "$s" | sudo install -m 0644 -o root -g root /dev/stdin <CELLS>/acme-lab--kiln/seccomp.json

echo '== 8/20: let cct-org-acme-lab--kiln work in the project folder (and only there), and operator read its home'
sudo setfacl -R -m u:cct-org-acme-lab--kiln:rwX -m d:u:cct-org-acme-lab--kiln:rwX -m u:operator:rwX -m d:u:operator:rwX <CELLS>/acme-lab--kiln/project && sudo setfacl -m u:operator:rX /home/cct-org-acme-lab--kiln

echo '== 9/20: link /home/user/Agent/acme-lab/kiln to the project folder (never over a real folder)'
if [ -L /home/user/Agent/acme-lab/kiln ]; then [ "$(readlink /home/user/Agent/acme-lab/kiln)" = <CELLS>/acme-lab--kiln/project ] || { echo 'cct: /home/user/Agent/acme-lab/kiln is a symlink to somewhere else; refusing' >&2; exit 1; }; elif [ -e /home/user/Agent/acme-lab/kiln ]; then echo 'cct: /home/user/Agent/acme-lab/kiln is a real folder: move its contents to <CELLS>/acme-lab--kiln/project first (see the migration note), then re-run' >&2; exit 1; else ln -s <CELLS>/acme-lab--kiln/project /home/user/Agent/acme-lab/kiln; fi

echo '== 10/20: deny cct-org-acme-lab--kiln the wide-open data roots /mnt and /media (explicit ACL, no access)'
[ ! -d /mnt ] || sudo setfacl -m u:cct-org-acme-lab--kiln:--- /mnt || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /mnt >&2; exit 1; }
[ ! -d /media ] || sudo setfacl -m u:cct-org-acme-lab--kiln:--- /media || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /media >&2; exit 1; }

echo '== 11/20: mask the audio services for cct-org-acme-lab--kiln (pipewire, pipewire-pulse, wireplumber)'
sudo -u cct-org-acme-lab--kiln mkdir -p /home/cct-org-acme-lab--kiln/.config/systemd/user && for u in pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service; do sudo -u cct-org-acme-lab--kiln ln -sfn /dev/null /home/cct-org-acme-lab--kiln/.config/systemd/user/$u; done
sudo -u cct-org-acme-lab--kiln env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) systemctl --user daemon-reload && sudo -u cct-org-acme-lab--kiln env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) systemctl --user stop pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service || true

echo '== 12/20: install the root-owned hop script /usr/local/bin/cct-enter + the devices-lockdown helper /usr/local/bin/cct-devices-lockdown'
sudo install -o root -g root -m 0755 <REPO>/plugins/devices/lockdown.py /usr/local/bin/cct-devices-lockdown && sudo install -o root -g root -m 0755 /dev/stdin /usr/local/bin/cct-enter <<'EOF'
<ENTER_SCRIPT sha256=1c0c68c2913d088e1ec420803490ee2864b172428c2a8b53606be1e109d0b2d8>
EOF

echo '== 13/20: allow operator one hop DOWN to cct-org-acme-lab--kiln, only to cct-enter (never to root)'
sd=$(sudo mktemp -d /etc/.cct-sudoers.XXXXXX)
if printf '%s\n' 'operator ALL=(cct-org-acme-lab--kiln) NOPASSWD: /usr/local/bin/cct-enter' | sudo tee "$sd/new" >/dev/null \
  && sudo chmod 0440 "$sd/new" && sudo visudo -cf "$sd/new" \
  && sudo mv -T "$sd/new" /etc/sudoers.d/cct-org-acme-lab--kiln; then
  sudo rm -rf "$sd"
else
  sudo rm -rf "$sd"
  echo 'cct: the sudoers line was refused; /etc/sudoers.d/cct-org-acme-lab--kiln is unchanged' >&2
  exit 1
fi

echo '== 14/20: build the org image as cct-org-acme-lab--kiln (opencode + node + tools sqlite; reuse the verified archive for key <KEY> if one is published; re-run after a cct upgrade or a tools= change)'
d=$(mktemp -d) && for p in <REPO>/etc/org-agent/*; do
  case "$p" in */__pycache__) continue;; esac  # bytecode litter: never build input
  [ -f "$p" ] && [ ! -L "$p" ] || {  # the key's own rule: plain files only, no more
    echo "cct: refusing to copy $p into the image context: etc/org-agent must hold " \
      "only plain files; fix the tree and re-run" >&2
    rm -rf $d
    exit 1
  }
  cp "$p" "$d"
done && chmod -R a+rX $d
key=<KEY>
imgd=/srv/cct-org-images/cct-org-agent-$key
uimg() { sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) "$@"; }
cct_img_load() {
  for e in "/srv/cct-org-images" "$imgd"; do
    [ -d "$e" ] && [ ! -L "$e" ] || return 1
    [ "$(stat -c %u "$e" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$e" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  for f in "$imgd/image.oci" "$imgd/image.meta"; do
    [ -f "$f" ] && [ ! -L "$f" ] || return 1
    [ "$(stat -c %u "$f" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$f" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  tar_sha=$(sed -n 's/^tar=\([0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_digest=$(sed -n 's/^digest=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_id=$(sed -n 's/^id=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  [ -n "$tar_sha" ] && [ -n "$img_digest" ] && [ -n "$img_id" ] || return 1
  echo "$tar_sha  $imgd/image.oci" | sha256sum -c --status 2>/dev/null || return 1
  uimg podman load -i "$imgd/image.oci" || return 1
  # verify BY THE RECORDED IMAGE ID, never by a tag: the archive is saved by ID, so it loads
  # UNTAGGED — a tag the archive does not carry (or a tag still on an older local build)
  # would refuse a perfectly good image and rmis the wrong one
  got=$(uimg podman image inspect --format '{{.Digest}}' "$img_id" 2>/dev/null) || got=
  [ "$got" = "$img_digest" ] || {
    uimg podman rmi -f "$img_id" >/dev/null 2>&1 || true
    return 1
  }
  uimg podman tag "$img_id" cct-org-agent || return 1  # the runner's reference, after the check
  return 0
}
ok=0
cct_img_load && ok=1
rc=0
if [ "$ok" != 1 ]; then  # no verified shared image: this cell builds its own
  sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman build --build-arg CCT_APT=sqlite3 --label cct.tools=0cd8666848bf -t cct-org-agent -f $d/Containerfile $d || rc=$?
fi
rm -rf $d
[ $rc = 0 ] || exit $rc  # its own line: `set -e` ignores a failure inside an `&&` list
mkdir -p <HOME>/.cct/egress
printf '%s\n' sqlite > <HOME>/.cct/egress/acme-lab--kiln.image

echo '== 15/20: mark the cell as root=on for cct-enter (a root-owned file)'
sudo install -m 0644 -o root -g root /dev/null <CELLS>/acme-lab--kiln/root

echo '== 16/20: store the sandbox secret openrouter_key for cct-org-acme-lab--kiln (the value never prints)'
v=$(fake-secret get openrouter_key | tr -d '\r\n'); [ -n "$v" ] || { echo "cct: secret openrouter_key not configured: set CCT_SECRET_CMD or CCT_SECRET_OPENROUTER_KEY: not storing an empty openrouter_key" >&2; exit 1; }; sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm openrouter_key 2>/dev/null || true; printf %s "$v" | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create openrouter_key -; unset v

echo '== 17/20: store the sandbox secret torrent_token for cct-org-acme-lab--kiln (the value never prints)'
v=$(fake-secret get invented_fetch_key | tr -d '\r\n'); [ -n "$v" ] || { echo "cct: secret invented_fetch_key not configured: set CCT_SECRET_CMD or CCT_SECRET_INVENTED_FETCH_KEY: not storing an empty torrent_token" >&2; exit 1; }; sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm torrent_token 2>/dev/null || true; printf %s "$v" | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create torrent_token -; unset v

echo '== 18/20: store the proxy address fetch_addr for cct-org-acme-lab--kiln (NOT run here: check the address, then run it by hand)'
# 198.51.100.7:9000 comes from CCT_SANDBOX_FETCH_ADDR, a setting any agent can edit
# sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm fetch_addr 2>/dev/null || true; printf %s 198.51.100.7:9000 | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create fetch_addr -

echo '== 19/20: the supervised egress broker of acme-lab --fleet kiln: review, then install by hand (not run here)'
# cct org egress-unit acme-lab --fleet kiln print
# cct org egress-unit acme-lab --fleet kiln install
# cct org egress-unit acme-lab --fleet kiln enable

echo '== 20/20: the egress allowlist of acme-lab --fleet kiln: exactly the sandbox model and the torrent proxy (NOT run here: check the addresses, then run it by hand)'
# 198.51.100.7:9000 comes from CCT_SANDBOX_FETCH_ADDR, a setting any agent can edit
# cct org set-net acme-lab --fleet kiln allowlist allow=openrouter.ai:443,198.51.100.7:9000

echo '== done: probing'
cct org provision-runner acme-lab --fleet kiln --probe
rc 0
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --fleet kiln --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/13: make the cell root <CELLS>/acme-lab--kiln OUTSIDE /home (owned by operator); cct-org-acme-lab--kiln may only walk through it and its socket directory'
sudo install -d -m 0755 -o root -g root <CELLS> && sudo install -d -m 0700 -o operator -g "$(id -gn)" <CELLS>/acme-lab--kiln <CELLS>/acme-lab--kiln/project <CELLS>/acme-lab--kiln/sock && sudo setfacl -m u:cct-org-acme-lab--kiln:x <CELLS>/acme-lab--kiln <CELLS>/acme-lab--kiln/sock

echo '== 2/13: write the cell'"'"'s seccomp profile as a root-owned file (cct-enter requires it)'
s=$(PYTHONPATH=<REPO> <PYTHON> -c 'from cct.containerrunner import seccomp_text; print(seccomp_text(), end='"'"''"'"')')
printf '%s\n' "$s" | sudo install -m 0644 -o root -g root /dev/stdin <CELLS>/acme-lab--kiln/seccomp.json

echo '== 3/13: let cct-org-acme-lab--kiln work in the project folder (and only there), and operator read its home'
sudo setfacl -R -m u:cct-org-acme-lab--kiln:rwX -m d:u:cct-org-acme-lab--kiln:rwX -m u:operator:rwX -m d:u:operator:rwX <CELLS>/acme-lab--kiln/project && sudo setfacl -m u:operator:rX /home/cct-org-acme-lab--kiln

echo '== 4/13: link /home/user/Agent/acme-lab/kiln to the project folder (never over a real folder)'
if [ -L /home/user/Agent/acme-lab/kiln ]; then [ "$(readlink /home/user/Agent/acme-lab/kiln)" = <CELLS>/acme-lab--kiln/project ] || { echo 'cct: /home/user/Agent/acme-lab/kiln is a symlink to somewhere else; refusing' >&2; exit 1; }; elif [ -e /home/user/Agent/acme-lab/kiln ]; then echo 'cct: /home/user/Agent/acme-lab/kiln is a real folder: move its contents to <CELLS>/acme-lab--kiln/project first (see the migration note), then re-run' >&2; exit 1; else ln -s <CELLS>/acme-lab--kiln/project /home/user/Agent/acme-lab/kiln; fi

echo '== 5/13: deny cct-org-acme-lab--kiln the wide-open data roots /mnt and /media (explicit ACL, no access)'
[ ! -d /mnt ] || sudo setfacl -m u:cct-org-acme-lab--kiln:--- /mnt || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /mnt >&2; exit 1; }
[ ! -d /media ] || sudo setfacl -m u:cct-org-acme-lab--kiln:--- /media || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /media >&2; exit 1; }

echo '== 6/13: mask the audio services for cct-org-acme-lab--kiln (pipewire, pipewire-pulse, wireplumber)'
sudo -u cct-org-acme-lab--kiln mkdir -p /home/cct-org-acme-lab--kiln/.config/systemd/user && for u in pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service; do sudo -u cct-org-acme-lab--kiln ln -sfn /dev/null /home/cct-org-acme-lab--kiln/.config/systemd/user/$u; done
sudo -u cct-org-acme-lab--kiln env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) systemctl --user daemon-reload && sudo -u cct-org-acme-lab--kiln env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) systemctl --user stop pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service || true

echo '== 7/13: build the org image as cct-org-acme-lab--kiln (opencode + node + tools sqlite; reuse the verified archive for key <KEY> if one is published, or build and publish it once as cct-imgbuild; re-run after a cct upgrade or a tools= change)'
d=$(mktemp -d) && for p in <REPO>/etc/org-agent/*; do
  case "$p" in */__pycache__) continue;; esac  # bytecode litter: never build input
  [ -f "$p" ] && [ ! -L "$p" ] || {  # the key's own rule: plain files only, no more
    echo "cct: refusing to copy $p into the image context: etc/org-agent must hold " \
      "only plain files; fix the tree and re-run" >&2
    rm -rf $d
    exit 1
  }
  cp "$p" "$d"
done && chmod -R a+rX $d
key=<KEY>
imgd=/srv/cct-org-images/cct-org-agent-$key
uimg() { sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) "$@"; }
cct_img_load() {
  for e in "/srv/cct-org-images" "$imgd"; do
    [ -d "$e" ] && [ ! -L "$e" ] || return 1
    [ "$(stat -c %u "$e" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$e" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  for f in "$imgd/image.oci" "$imgd/image.meta"; do
    [ -f "$f" ] && [ ! -L "$f" ] || return 1
    [ "$(stat -c %u "$f" 2>/dev/null)" = 0 ] || return 1
    case $(stat -c %A "$f" 2>/dev/null) in ?????w*|????????w*|"") return 1;; esac
  done
  tar_sha=$(sed -n 's/^tar=\([0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_digest=$(sed -n 's/^digest=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  img_id=$(sed -n 's/^id=\(sha256:[0-9a-f]\{64\}\)$/\1/p' "$imgd/image.meta" | head -n 1)
  [ -n "$tar_sha" ] && [ -n "$img_digest" ] && [ -n "$img_id" ] || return 1
  echo "$tar_sha  $imgd/image.oci" | sha256sum -c --status 2>/dev/null || return 1
  uimg podman load -i "$imgd/image.oci" || return 1
  # verify BY THE RECORDED IMAGE ID, never by a tag: the archive is saved by ID, so it loads
  # UNTAGGED — a tag the archive does not carry (or a tag still on an older local build)
  # would refuse a perfectly good image and rmis the wrong one
  got=$(uimg podman image inspect --format '{{.Digest}}' "$img_id" 2>/dev/null) || got=
  [ "$got" = "$img_digest" ] || {
    uimg podman rmi -f "$img_id" >/dev/null 2>&1 || true
    return 1
  }
  uimg podman tag "$img_id" cct-org-agent || return 1  # the runner's reference, after the check
  return 0
}
ok=0
cct_img_load && ok=1
if [ "$ok" != 1 ]; then
  # the builder-uid commands are exactly the sudoers shapes (publish + the two cat reads)
  bd=$(getent passwd cct-imgbuild | cut -d: -f 6)
  w=$bd/.cct-img-publish/$key
  s=/var/lib/cct-imgbuild/publish/$key
  printf '%s' 'CCT_APT=sqlite3
CCT_PIP=
CCT_NPM=
CCT_TOOLS_LABEL=0cd8666848bf
' > $d/cct-image-args
  if sudo install -d -o root -g root -m 0755 /var/lib/cct-imgbuild/publish \
     && sudo rm -rf "$s" \
     && sudo install -d -o root -g root -m 0755 "$s" \
     && sudo install -o root -g root -m 0644 -- $d/* "$s"/ \
     && sudo -u cct-imgbuild /usr/local/libexec/cct-image-publish "$key"; then
    # a sanity pre-check of the builder-owned output (plain, not a symlink, builder-owned);
    # the race-free guarantee is the builder-side read below, not this check
    bu=$(id -u cct-imgbuild)
    pd=$bd/.cct-img-publish
    if [ "$(sudo stat -c %u "$bd" 2>/dev/null)" = "$bu" ] && sudo test -d "$bd" \
       && sudo test ! -L "$bd" \
       && [ "$(sudo stat -c %u "$pd" 2>/dev/null)" = "$bu" ] && sudo test -d "$pd" \
       && sudo test ! -L "$pd" \
       && [ "$(sudo stat -c %u "$w" 2>/dev/null)" = "$bu" ] && sudo test -d "$w" \
       && sudo test ! -L "$w" \
       && [ "$(sudo stat -c %u "$w/image.oci" 2>/dev/null)" = "$bu" ] \
       && sudo test -f "$w/image.oci" && sudo test ! -L "$w/image.oci" \
       && [ "$(sudo stat -c %u "$w/image.meta" 2>/dev/null)" = "$bu" ] \
       && sudo test -f "$w/image.meta" && sudo test ! -L "$w/image.meta"; then
      t="/srv/cct-org-images/.stage-$key.$$"
      sudo rm -rf "$t"
      if sudo install -d -o root -g root -m 0755 /srv/cct-org-images \
         && sudo install -d -o root -g root -m 0755 "$t" \
         && sudo -u cct-imgbuild /usr/bin/cat "$w/image.oci" \
            | sudo install -o root -g root -m 0644 /dev/stdin "$t/image.oci" \
         && sudo -u cct-imgbuild /usr/bin/cat "$w/image.meta" \
            | sudo install -o root -g root -m 0644 /dev/stdin "$t/image.meta" \
         && { sudo rm -rf "$imgd"; sudo mv -T "$t" "$imgd"; }; then
        cct_img_load && ok=1
      else
        sudo rm -rf "$t" 2>/dev/null || true
        echo 'cct: publishing the shared image failed; this cell builds its own' >&2
      fi
    else
      echo 'cct: the builder output failed the root checks; this cell builds its own' >&2
    fi
  else
    echo 'cct: the shared image builder failed; this cell builds its own' >&2
  fi
  sudo rm -rf "$s" "$w" 2>/dev/null || true
fi
rc=0
if [ "$ok" != 1 ]; then  # no verified shared image: this cell builds its own
  sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman build --build-arg CCT_APT=sqlite3 --label cct.tools=0cd8666848bf -t cct-org-agent -f $d/Containerfile $d || rc=$?
fi
rm -rf $d
[ $rc = 0 ] || exit $rc  # its own line: `set -e` ignores a failure inside an `&&` list
mkdir -p <HOME>/.cct/egress
printf '%s\n' sqlite > <HOME>/.cct/egress/acme-lab--kiln.image

echo '== 8/13: mark the cell as root=on for cct-enter (a root-owned file)'
sudo install -m 0644 -o root -g root /dev/null <CELLS>/acme-lab--kiln/root

echo '== 9/13: store the sandbox secret openrouter_key for cct-org-acme-lab--kiln (the value never prints)'
v=$(fake-secret get openrouter_key | tr -d '\r\n'); [ -n "$v" ] || { echo "cct: secret openrouter_key not configured: set CCT_SECRET_CMD or CCT_SECRET_OPENROUTER_KEY: not storing an empty openrouter_key" >&2; exit 1; }; sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm openrouter_key 2>/dev/null || true; printf %s "$v" | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create openrouter_key -; unset v

echo '== 10/13: store the sandbox secret torrent_token for cct-org-acme-lab--kiln (the value never prints)'
v=$(fake-secret get invented_fetch_key | tr -d '\r\n'); [ -n "$v" ] || { echo "cct: secret invented_fetch_key not configured: set CCT_SECRET_CMD or CCT_SECRET_INVENTED_FETCH_KEY: not storing an empty torrent_token" >&2; exit 1; }; sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm torrent_token 2>/dev/null || true; printf %s "$v" | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create torrent_token -; unset v

echo '== 11/13: store the proxy address fetch_addr for cct-org-acme-lab--kiln (NOT run here: check the address, then run it by hand)'
# 198.51.100.7:9000 comes from CCT_SANDBOX_FETCH_ADDR, a setting any agent can edit
# sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret rm fetch_addr 2>/dev/null || true; printf %s 198.51.100.7:9000 | sudo -u cct-org-acme-lab--kiln env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman secret create fetch_addr -

echo '== 12/13: the supervised egress broker of acme-lab --fleet kiln: review, then install by hand (not run here)'
# cct org egress-unit acme-lab --fleet kiln print
# cct org egress-unit acme-lab --fleet kiln install
# cct org egress-unit acme-lab --fleet kiln enable

echo '== 13/13: the egress allowlist of acme-lab --fleet kiln: exactly the sandbox model and the torrent proxy (NOT run here: check the addresses, then run it by hand)'
# 198.51.100.7:9000 comes from CCT_SANDBOX_FETCH_ADDR, a setting any agent can edit
# cct org set-net acme-lab --fleet kiln allowlist allow=openrouter.ai:443,198.51.100.7:9000

echo '== done: probing'
cct org provision-runner acme-lab --fleet kiln --probe
