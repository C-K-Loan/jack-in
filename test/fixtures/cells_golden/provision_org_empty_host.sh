rc 0
--- stderr
cct: note: no shared image builder on this host, so every new cell builds its own image; deploy cct-imgbuild (docs/ISOLATION.md) to share builds.
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/14: install the container tools'
sudo apt-get install -y podman uidmap crun passt aardvark-dns acl

echo '== 2/14: create the org user (no login shell, own home, own subuid range 200000)'
id -u cct-org-acme-lab >/dev/null 2>&1 || sudo useradd --create-home --shell /usr/sbin/nologin --comment "cct org acme-lab" -K SUB_UID_COUNT=0 -K SUB_GID_COUNT=0 -u 60000 cct-org-acme-lab

echo '== 3/14: give it a private subuid/subgid range'
grep -q '^cct-org-acme-lab:' /etc/subuid || sudo usermod --add-subuids 200000-265535 --add-subgids 200000-265535 cct-org-acme-lab

echo '== 4/14: let its containers outlive logins'
sudo loginctl enable-linger cct-org-acme-lab

echo '== 5/14: delegate cgroup controllers to user managers (limits for rootless containers)'
sudo mkdir -p /etc/systemd/system/user@.service.d && printf '[Service]\nDelegate=cpu cpuset io memory pids\n' | sudo tee /etc/systemd/system/user@.service.d/cct-delegate.conf >/dev/null && sudo systemctl daemon-reload

echo '== 6/14: let cct-org-acme-lab walk down to its folder (traverse only, no read/list) through /home'
sudo setfacl -m u:cct-org-acme-lab:x /home

echo '== 7/14: let the org user work in its folder, and operator read its home'
sudo setfacl -R -m u:cct-org-acme-lab:rwX -m d:u:cct-org-acme-lab:rwX -m u:operator:rwX -m d:u:operator:rwX /home/user/Agent/acme-lab && sudo setfacl -m u:operator:rX /home/cct-org-acme-lab

echo '== 8/14: deny cct-org-acme-lab the wide-open data roots /mnt and /media (explicit ACL, no access)'
[ ! -d /mnt ] || sudo setfacl -m u:cct-org-acme-lab:--- /mnt || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /mnt >&2; exit 1; }
[ ! -d /media ] || sudo setfacl -m u:cct-org-acme-lab:--- /media || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /media >&2; exit 1; }

echo '== 9/14: mask the audio services for cct-org-acme-lab (pipewire, pipewire-pulse, wireplumber)'
sudo -u cct-org-acme-lab mkdir -p /home/cct-org-acme-lab/.config/systemd/user && for u in pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service; do sudo -u cct-org-acme-lab ln -sfn /dev/null /home/cct-org-acme-lab/.config/systemd/user/$u; done
sudo -u cct-org-acme-lab env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) systemctl --user daemon-reload && sudo -u cct-org-acme-lab env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) systemctl --user stop pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service || true

echo '== 10/14: install the root-owned hop script /usr/local/bin/cct-enter + the devices-lockdown helper /usr/local/bin/cct-devices-lockdown'
sudo install -o root -g root -m 0755 <REPO>/plugins/devices/lockdown.py /usr/local/bin/cct-devices-lockdown && sudo install -o root -g root -m 0755 /dev/stdin /usr/local/bin/cct-enter <<'EOF'
<ENTER_SCRIPT sha256=1c0c68c2913d088e1ec420803490ee2864b172428c2a8b53606be1e109d0b2d8>
EOF

echo '== 11/14: allow operator one hop DOWN to cct-org-acme-lab, only to cct-enter (never to root)'
sd=$(sudo mktemp -d /etc/.cct-sudoers.XXXXXX)
if printf '%s\n' 'operator ALL=(cct-org-acme-lab) NOPASSWD: /usr/local/bin/cct-enter' | sudo tee "$sd/new" >/dev/null \
  && sudo chmod 0440 "$sd/new" && sudo visudo -cf "$sd/new" \
  && sudo mv -T "$sd/new" /etc/sudoers.d/cct-org-acme-lab; then
  sudo rm -rf "$sd"
else
  sudo rm -rf "$sd"
  echo 'cct: the sudoers line was refused; /etc/sudoers.d/cct-org-acme-lab is unchanged' >&2
  exit 1
fi

echo '== 12/14: make the egress socket directory (ours, outside the org folder) and let cct-org-acme-lab walk to it: traverse only, nothing else'
mkdir -p -m 700 <HOME>/.cct/egress-sock/acme-lab && setfacl -m u:cct-org-acme-lab:x <HOME>/.cct/egress-sock/acme-lab

echo '== 13/14: store the provider key as a podman secret of cct-org-acme-lab (the value never prints)'
sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) podman secret rm mistral_key 2>/dev/null || true; fake-secret get provider_key | sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) podman secret create mistral_key -

echo '== 14/14: build the org image as cct-org-acme-lab (opencode + node; reuse the verified archive for key <KEY> if one is published; re-run after a cct upgrade or a tools= change)'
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
uimg() { sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) "$@"; }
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
  sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) podman build --label cct.tools=none -t cct-org-agent -f $d/Containerfile $d || rc=$?
fi
rm -rf $d
[ $rc = 0 ] || exit $rc  # its own line: `set -e` ignores a failure inside an `&&` list
mkdir -p <HOME>/.cct/egress
printf '%s\n' '' > <HOME>/.cct/egress/acme-lab.image

echo '== done: probing'
cct org provision-runner acme-lab --probe
