# shellcheck shell=bash
# SPDX-FileCopyrightText: 2022-2026 TII (SSRC) and the Ghaf contributors
# SPDX-License-Identifier: Apache-2.0

readonly ROOT=/persist/runtime-appvm
readonly config=/etc/ghaf/runtime-appvm/config.json
umask 077
if ! mountpoint -q /persist; then
  echo "Persistent storage is unavailable" >&2
  exit 1
fi

if [[ $# == 1 && $1 == issuer ]]; then
  install -d -m 0755 "$ROOT" "$ROOT/trust"
  install -d -m 0700 "$ROOT/issuer" "$ROOT/enabled"
  if [[ ! -s "$ROOT/issuer/ca-key.pem" ]]; then
    openssl genpkey -algorithm EC -pkeyopt ec_paramgen_curve:prime256v1 -out "$ROOT/issuer/new-key.pem"
    mv "$ROOT/issuer/new-key.pem" "$ROOT/issuer/ca-key.pem"
  fi
  if [[ ! -s "$ROOT/trust/ca-cert.pem" ]]; then
    openssl req -new -x509 -sha256 -days 3650 -key "$ROOT/issuer/ca-key.pem" \
      -subj '/CN=Ghaf runtime AppVM issuer' \
      -addext 'basicConstraints=critical,CA:TRUE,pathlen:1' \
      -addext 'keyUsage=critical,keyCertSign' -out "$ROOT/trust/new-cert.pem"
    chmod 0444 "$ROOT/trust/new-cert.pem"
    mv "$ROOT/trust/new-cert.pem" "$ROOT/trust/ca-cert.pem"
  fi
  exit
fi

if [[ $# != 2 ]]; then
  echo "Usage: ghaf-runtime-slot {start|stop|destroy} SLOT" >&2
  exit 2
fi
slot="$2"
ip=$(jq -r --arg slot "$slot" '.slotAddresses[$slot] // empty' "$config")
if [[ -z $ip ]] && ! [[ $1 == destroy && $slot =~ ^rtapp-[1-9][0-9]?-vm$ ]]; then
  echo "Unknown slot: $slot" >&2
  exit 2
fi
image="/persist/storagevm/givc/$slot.img"
unit="microvm@$slot.service"
exec 9>"/run/lock/ghaf-runtime-$slot.lock"
flock 9

stop_slot() {
  rm -f -- "$ROOT/enabled/$slot"
  systemctl stop "$unit" "vsockproxy-$slot.service" "microvm-virtiofsd@$slot.service" "microvm-tap-interfaces@$slot.service" \
    "$(systemd-escape --path --suffix=mount "$ROOT/responses/$slot")"
}

prepare_share() {
  local shares=/persist/storagevm/shared/shares
  local share="$shares/Unsafe $slot share" owner="$ROOT/share-owners/$slot"
  local request="$ROOT/requests/$slot/request.json" app=_unassigned previous=''
  if [[ -f $request ]]; then
    app=$(jq -er 'select(.action == "install" or .action == "check" or .action == "ready") | .app.id' "$request")
  fi
  if [[ -f $owner ]]; then
    previous=$(<"$owner")
    [[ $app != "$previous" ]] || return 0
  fi
  # A running virtiofsd would retain the old directory even after the rename.
  stop_slot
  if [[ -e $share || -L $share ]] && ! rmdir -- "$share" 2>/dev/null; then
    mv -T -- "$share" "$shares/Archived ${previous:-unassigned} ($slot) $(cat /proc/sys/kernel/random/uuid)"
  fi
  install -d -m 0770 -o "$(stat -c %u "$shares")" -g users -- "$share"
  [[ -d $share && ! -L $share ]] || return 1
  sync -f "$shares"
  install -d -m 0700 "$ROOT/share-owners"
  printf '%s\n' "$app" >"$owner.new"
  mv -T "$owner.new" "$owner"
  sync -f "$ROOT"
}

create_disk() {
  local disk=$1 size=$2
  if [[ ! -e $disk ]]; then
    truncate -s "${size}M" "$disk.new"
    mkfs.ext4 -q -F "$disk.new"
    chown microvm:kvm "$disk.new"
    chmod 0600 "$disk.new"
    sync -f "$disk.new"
    mv "$disk.new" "$disk"
  fi
}

credential_matches() {
  local trust="$ROOT/trust/$slot" status=0
  [[ -f $image && -s $trust/leaf.der && -s $trust/issuer.pem ]] || return 1
  # Read the complete PEM chain before decoding its first certificate. A read
  # error must fail the start without revoking a potentially valid identity.
  if ! debugfs -R 'cat /cert.pem' "$image" >"$tmp/disk.pem" 2>/dev/null ||
    ! openssl x509 -in "$tmp/disk.pem" -outform DER -out "$tmp/disk.der"; then
    echo "Could not read the certificate from $image" >&2
    exit 1
  fi
  cmp -s "$tmp/disk.der" "$trust/leaf.der" || status=$?
  if ((status > 1)); then exit "$status"; fi
  ((status == 0)) &&
    openssl verify -verify_ip "$ip" -CAfile "$ROOT/trust/ca-cert.pem" -untrusted "$trust/issuer.pem" "$tmp/disk.pem" >/dev/null
}

case "$1" in
start)
  systemctl start ghaf-runtime-issuer.service
  if [[ -e $ROOT/release-usb-$slot ]]; then
    /run/current-system/sw/bin/ghaf-device -t unix usb release --vm "$slot"
    rm -- "$ROOT/release-usb-$slot"
  fi
  prepare_share
  install -d -m 0755 "$ROOT/requests/$slot"
  ca="$ROOT/requests/$slot/ca-cert.pem"
  if ! cmp -s /etc/givc/ca-cert.pem "$ca"; then
    # The guest bind-mounts this inode through virtiofs for its TLS clients.
    stop_slot
    install -m 0444 /etc/givc/ca-cert.pem "$ca.new"
    mv -T "$ca.new" "$ca"
  fi
  install -d -m 0700 "$ROOT/responses/$slot"
  create_disk "/persist/storagevm/img/$slot.img" "$(jq -er .homeSizeMiB "$config")"
  create_disk "/persist/storagevm/img/$slot-store.img" "$(jq -er '.guestCapacityBytes / 1048576' "$config")"
  tmp=$(mktemp -d)
  trap 'rm -rf -- "$tmp"' EXIT
  if ! credential_matches; then
    if [[ -e $image ]]; then
      rm -f -- "$ROOT/trust/$slot/leaf.der" "$ROOT/trust/$slot/issuer.pem"
      sync -f "$ROOT"
      stop_slot
    fi
    mkdir "$tmp/creds" "$tmp/pins"
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
      -keyout "$tmp/issuer.key" -subj "/CN=$slot issuer" -out "$tmp/issuer.csr"
    printf '%s\n' 'basicConstraints=critical,CA:TRUE,pathlen:0' 'keyUsage=critical,keyCertSign' >"$tmp/ca-extensions"
    openssl x509 -req -in "$tmp/issuer.csr" -CA "$ROOT/trust/ca-cert.pem" \
      -CAkey "$ROOT/issuer/ca-key.pem" -set_serial "0x$(openssl rand -hex 16)" \
      -extfile "$tmp/ca-extensions" -days 3650 -out "$tmp/pins/issuer.pem"
    openssl req -new -newkey ec -pkeyopt ec_paramgen_curve:prime256v1 -nodes \
      -keyout "$tmp/creds/key.pem" -subj "/CN=$slot" -out "$tmp/request.pem"
    printf '%s\n' "subjectAltName=DNS:$slot,IP:$ip" "extendedKeyUsage=clientAuth,serverAuth" \
      "keyUsage=critical,digitalSignature" "basicConstraints=critical,CA:FALSE" >"$tmp/extensions"
    openssl x509 -req -in "$tmp/request.pem" -CA "$tmp/pins/issuer.pem" \
      -CAkey "$tmp/issuer.key" -set_serial "0x$(openssl rand -hex 16)" \
      -extfile "$tmp/extensions" -days 3650 -out "$tmp/creds/cert.pem"
    openssl x509 -in "$tmp/creds/cert.pem" -outform DER -out "$tmp/pins/leaf.der"
    cat "$tmp/pins/issuer.pem" >>"$tmp/creds/cert.pem"
    cp /etc/givc/ca-cert.pem "$tmp/creds/ca-cert.pem"
    truncate -s 2M "$image.new"
    mkfs.ext4 -q -F -d "$tmp/creds" -L "givc-$slot" "$image.new"
    chown microvm:kvm "$image.new"
    chmod 0400 "$image.new"
    install -d -m 0755 "$ROOT/trust/$slot"
    mv "$image.new" "$image"
    sync -f "$image"
    # Publish the active leaf only after its matching disk and issuer are durable.
    for pin in issuer.pem leaf.der; do
      install -m 0444 "$tmp/pins/$pin" "$ROOT/trust/$slot/$pin.new"
      mv -T "$ROOT/trust/$slot/$pin.new" "$ROOT/trust/$slot/$pin"
      sync -f "$ROOT"
    done
  fi
  touch "$ROOT/enabled/$slot"
  systemctl start "$unit"
  systemctl is-active --quiet "$unit"
  ;;
stop) stop_slot ;;
destroy)
  rm -f -- "$ROOT/trust/$slot/leaf.der" "$ROOT/trust/$slot/issuer.pem"
  sync -f "$ROOT"
  if [[ -n $ip ]]; then
    stop_slot
    /run/current-system/sw/bin/ghaf-device -t unix usb release --vm "$slot"
  else
    # Device Manager only accepts configured VMs. Clear old selections before reuse.
    touch "$ROOT/release-usb-$slot"
    rm -f -- "$ROOT/enabled/$slot"
  fi
  rm -rf -- "$ROOT/trust/$slot"
  rm -f -- "$image" "$image.new" "/persist/storagevm/img/$slot.img" \
    "/persist/storagevm/img/$slot.img.new" "/persist/storagevm/img/$slot-store.img" \
    "/persist/storagevm/img/$slot-store.img.new" "/persist/storagevm/homes/$slot-home.img"
  rm -rf -- "$ROOT/requests/$slot" "$ROOT/responses/$slot"
  sync -f /persist
  ;;
*)
  echo "Unknown operation: $1" >&2
  exit 2
  ;;
esac
