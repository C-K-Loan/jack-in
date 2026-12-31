rc 0
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/2: remove every ACL entry cct-org-acme-lab and operator were given for this cell'
[ ! -e /home ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab /home
[ ! -e /home/user/Agent/acme-lab ] || sudo setfacl -R -x u:cct-org-acme-lab,d:u:cct-org-acme-lab,u:operator,d:u:operator /home/user/Agent/acme-lab
[ ! -e <HOME>/.cct/egress-sock/acme-lab ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab <HOME>/.cct/egress-sock/acme-lab
[ ! -e /home/cct-org-acme-lab ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab,u:operator,d:u:operator /home/cct-org-acme-lab
[ ! -e /mnt ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab /mnt
[ ! -e /media ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab /media

echo '== 2/2: stop cct-org-acme-lab'"'"'s session and remove the user (its home stays)'
sudo loginctl disable-linger cct-org-acme-lab || true; sudo loginctl terminate-user cct-org-acme-lab || true; sudo rm -f /etc/sudoers.d/cct-org-acme-lab; sudo userdel cct-org-acme-lab
rc 0
#!/bin/sh
# container runner for org 'acme-lab', from `cct org provision-runner acme-lab --fleet kiln --script`.
# Run ONCE as the operator (it uses sudo); safe to re-run. cct itself never runs sudo.
set -eu
cd /  # sudo -u keeps this cwd and the cell user cannot enter your home

echo '== 1/4: give files cct-org-acme-lab--kiln made foreign inside the project back to cct-org-acme-lab--kiln'
[ ! -d <CELLS>/acme-lab--kiln/project ] || sudo -u cct-org-acme-lab--kiln env -C / XDG_RUNTIME_DIR=/run/user/$(id -u cct-org-acme-lab--kiln) podman unshare chown -R 0:0 <CELLS>/acme-lab--kiln/project || true

echo '== 2/4: clear the root=on marker (root=off)'
sudo rm -f <CELLS>/acme-lab--kiln/root

echo '== 3/4: remove every ACL entry cct-org-acme-lab--kiln and operator were given for this cell'
[ ! -e <CELLS>/acme-lab--kiln ] || sudo setfacl -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln <CELLS>/acme-lab--kiln
[ ! -e <CELLS>/acme-lab--kiln/sock ] || sudo setfacl -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln <CELLS>/acme-lab--kiln/sock
[ ! -e <CELLS>/acme-lab--kiln/project ] || sudo setfacl -R -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln,u:operator,d:u:operator <CELLS>/acme-lab--kiln/project
[ ! -e /home/cct-org-acme-lab--kiln ] || sudo setfacl -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln,u:operator,d:u:operator /home/cct-org-acme-lab--kiln
[ ! -e /mnt ] || sudo setfacl -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln /mnt
[ ! -e /media ] || sudo setfacl -x u:cct-org-acme-lab--kiln,d:u:cct-org-acme-lab--kiln /media

echo '== 4/4: stop cct-org-acme-lab--kiln'"'"'s session and remove the user (its home stays)'
sudo loginctl disable-linger cct-org-acme-lab--kiln || true; sudo loginctl terminate-user cct-org-acme-lab--kiln || true; sudo rm -f /etc/sudoers.d/cct-org-acme-lab--kiln; sudo userdel cct-org-acme-lab--kiln
### remove every ACL entry cct-org-acme-lab and operator were given for this cell
[ ! -e /mnt/data/acme-lab ] || sudo setfacl -R -x u:cct-org-acme-lab,d:u:cct-org-acme-lab,u:operator,d:u:operator /mnt/data/acme-lab
[ ! -e /home/cct-org-acme-lab ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab,u:operator,d:u:operator /home/cct-org-acme-lab
[ ! -e /media ] || sudo setfacl -x u:cct-org-acme-lab,d:u:cct-org-acme-lab /media
### stop cct-org-acme-lab's session and remove the user (its home stays)
sudo loginctl disable-linger cct-org-acme-lab || true; sudo loginctl terminate-user cct-org-acme-lab || true; sudo rm -f /etc/sudoers.d/cct-org-acme-lab; sudo userdel cct-org-acme-lab
