rc 0
--- stderr
cct: note: no shared image builder on this host, so every new cell builds its own image; deploy cct-imgbuild (docs/ISOLATION.md) to share builds.
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/7: let cct-org-acme-lab walk down to its folder (traverse only, no read/list) through /home'
sudo setfacl -m u:cct-org-acme-lab:x /home

echo '== 2/7: let the org user work in its folder, and operator read its home'
sudo setfacl -R -m u:cct-org-acme-lab:rwX -m d:u:cct-org-acme-lab:rwX -m u:operator:rwX -m d:u:operator:rwX /home/user/Agent/acme-lab && sudo setfacl -m u:operator:rX /home/cct-org-acme-lab

echo '== 3/7: deny cct-org-acme-lab the wide-open data roots /mnt and /media (explicit ACL, no access)'
[ ! -d /mnt ] || sudo setfacl -m u:cct-org-acme-lab:--- /mnt || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /mnt >&2; exit 1; }
[ ! -d /media ] || sudo setfacl -m u:cct-org-acme-lab:--- /media || { printf 'cannot deny %s to the cell user: does this disk support ACLs? Nothing after this ran.\n' /media >&2; exit 1; }

echo '== 4/7: mask the audio services for cct-org-acme-lab (pipewire, pipewire-pulse, wireplumber)'
sudo -u cct-org-acme-lab mkdir -p /home/cct-org-acme-lab/.config/systemd/user && for u in pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service; do sudo -u cct-org-acme-lab ln -sfn /dev/null /home/cct-org-acme-lab/.config/systemd/user/$u; done
sudo -u cct-org-acme-lab env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) systemctl --user daemon-reload && sudo -u cct-org-acme-lab env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) systemctl --user stop pipewire.socket pipewire.service pipewire-pulse.socket pipewire-pulse.service wireplumber.service || true

echo '== 5/7: make the egress socket directory (ours, outside the org folder) and let cct-org-acme-lab walk to it: traverse only, nothing else'
mkdir -p -m 700 <HOME>/.cct/egress-sock/acme-lab && setfacl -m u:cct-org-acme-lab:x <HOME>/.cct/egress-sock/acme-lab

echo '== 6/7: store the provider key as a podman secret of cct-org-acme-lab (the value never prints)'
sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) podman secret rm mistral_key 2>/dev/null || true; fake-secret get provider_key | sudo -u cct-org-acme-lab env XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab) podman secret create mistral_key -

echo '== 7/7: build the org image as cct-org-acme-lab (opencode + node; reuse the verified archive for key <KEY> if one is published; re-run after a cct upgrade or a tools= change)'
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
