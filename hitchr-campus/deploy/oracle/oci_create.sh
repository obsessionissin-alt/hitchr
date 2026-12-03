#!/usr/bin/env bash
# Creates Hitchr's free Oracle Cloud server. Run it in Oracle Cloud Shell (the >_ icon at the top right of
# the Oracle console), which is already signed in, so no keys or passwords are needed here.
#
#   bash oci_create.sh "ssh-ed25519 AAAA... hitchr-oracle"
#
# Creates only Always Free resources, all named hitchr-*, in the root compartment:
#   network hitchr-vcn (+ internet gateway, public subnet; ports 22, 80, 443 open)
#   server  hitchr: Ubuntu 24.04, Ampere VM.Standard.A1.Flex, 2 OCPUs, 12 GB
# Deletes nothing. Safe to run again: whatever already exists is reused.
# If Oracle has no free ARM capacity right now, it keeps trying every availability domain once a minute.
set -euo pipefail

# A pasted key often carries a trailing newline (CRLF from Windows): strip it, or the JSON below breaks.
PUBKEY=$(printf '%s' "${1:-}" | tr -d '\r\n')
SHAPE=VM.Standard.A1.Flex
OCPUS=2
MEM_GB=12
ATTEMPTS=40      # capacity retries, one minute apart
ERR=/tmp/hitchr-oci.err

say() { echo; echo "==> $*"; }
die() { echo; echo "STOPPED: $*"; exit 1; }
first_id() { jq -r '.data[0].id // empty'; }  # oci prints nothing (not JSON) when a list is empty

[[ "$PUBKEY" == ssh-* ]] || die 'usage: bash oci_create.sh "ssh-ed25519 AAAA... hitchr-oracle"'
command -v oci >/dev/null || die "run this in Oracle Cloud Shell (the >_ icon at the top of the Oracle console)."
command -v jq >/dev/null || die "jq is missing (Cloud Shell normally has it)."

C="${OCI_TENANCY:-}"
if [[ -z "$C" ]]; then
    C=$(oci os ns get-metadata 2>/dev/null | jq -r '.data."default-s3-compartment-id" // empty' || true)
fi
[[ "$C" == ocid1.tenancy.* ]] || die "could not find the tenancy id (OCI_TENANCY is empty)."
echo "Region: ${OCI_REGION:-home region}"

# ------------------------------------------------------------------------------------------ network
say "1/5 Network (hitchr-vcn)"
VCN=$(oci network vcn list -c "$C" --all --display-name hitchr-vcn --lifecycle-state AVAILABLE | first_id)
if [[ -z "$VCN" ]]; then
    VCN=$(oci network vcn create -c "$C" --cidr-block 10.0.0.0/16 --display-name hitchr-vcn --dns-label hitchr \
        --wait-for-state AVAILABLE 2>"$ERR" | jq -r .data.id) || { cat "$ERR"; die "could not create the network"; }
fi
echo "ok: $VCN"

say "2/5 Internet access (hitchr-igw)"
IGW=$(oci network internet-gateway list -c "$C" --vcn-id "$VCN" --all | first_id)
if [[ -z "$IGW" ]]; then
    IGW=$(oci network internet-gateway create -c "$C" --vcn-id "$VCN" --is-enabled true --display-name hitchr-igw \
        --wait-for-state AVAILABLE 2>"$ERR" | jq -r .data.id) || { cat "$ERR"; die "could not create the internet gateway"; }
fi
VCN_JSON=$(oci network vcn get --vcn-id "$VCN")
RT=$(echo "$VCN_JSON" | jq -r '.data."default-route-table-id"')
SL=$(echo "$VCN_JSON" | jq -r '.data."default-security-list-id"')
oci network route-table update --rt-id "$RT" --force \
    --route-rules "[{\"destination\":\"0.0.0.0/0\",\"destinationType\":\"CIDR_BLOCK\",\"networkEntityId\":\"$IGW\"}]" \
    >/dev/null 2>"$ERR" || { cat "$ERR"; die "could not set the route to the internet"; }
echo "ok: $IGW"

say "3/5 Open ports 22 (SSH), 80 and 443 (HTTPS)"
INGRESS='[
  {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":22,"max":22}}},
  {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":80,"max":80}}},
  {"source":"0.0.0.0/0","protocol":"6","isStateless":false,"tcpOptions":{"destinationPortRange":{"min":443,"max":443}}},
  {"source":"0.0.0.0/0","protocol":"1","isStateless":false,"icmpOptions":{"type":3,"code":4}},
  {"source":"10.0.0.0/16","protocol":"1","isStateless":false,"icmpOptions":{"type":3}}
]'
EGRESS='[{"destination":"0.0.0.0/0","protocol":"all","isStateless":false}]'
oci network security-list update --security-list-id "$SL" --force \
    --ingress-security-rules "$INGRESS" --egress-security-rules "$EGRESS" \
    >/dev/null 2>"$ERR" || { cat "$ERR"; die "could not open the ports"; }
echo "ok: $SL"

say "4/5 Public subnet (hitchr-subnet)"
SUBNET=$(oci network subnet list -c "$C" --vcn-id "$VCN" --all --display-name hitchr-subnet --lifecycle-state AVAILABLE | first_id)
if [[ -z "$SUBNET" ]]; then
    SUBNET=$(oci network subnet create -c "$C" --vcn-id "$VCN" --cidr-block 10.0.0.0/24 --display-name hitchr-subnet \
        --dns-label pub --route-table-id "$RT" --security-list-ids "[\"$SL\"]" \
        --wait-for-state AVAILABLE 2>"$ERR" | jq -r .data.id) || { cat "$ERR"; die "could not create the subnet"; }
fi
echo "ok: $SUBNET"

# ------------------------------------------------------------------------------------------ server
say "5/5 Server (hitchr: Ubuntu 24.04, $SHAPE, $OCPUS OCPUs, $MEM_GB GB)"
INST=$(oci compute instance list -c "$C" --all --display-name hitchr |
    jq -r '[.data[]? | select(."lifecycle-state" != "TERMINATED" and ."lifecycle-state" != "TERMINATING")][0].id // empty')
if [[ -n "$INST" ]]; then
    echo "A server named hitchr already exists: reusing it."
    oci compute instance get --instance-id "$INST" | jq -r '"state: " + .data."lifecycle-state"'
    # It may have been made in the console, in another network: open 22/80/443 on its own subnet too.
    ISUB=$(oci compute instance list-vnics --instance-id "$INST" 2>/dev/null | jq -r '.data[0]."subnet-id" // empty' || true)
    if [[ -n "$ISUB" && "$ISUB" != "$SUBNET" ]]; then
        for S in $(oci network subnet get --subnet-id "$ISUB" | jq -r '.data."security-list-ids"[]'); do
            oci network security-list update --security-list-id "$S" --force \
                --ingress-security-rules "$INGRESS" --egress-security-rules "$EGRESS" \
                >/dev/null 2>"$ERR" || { cat "$ERR"; die "could not open the ports on the existing server's network"; }
        done
        echo "ok: ports 22, 80, 443 opened on the existing server's network"
    fi
else
    IMG=$(oci compute image list -c "$C" --all --operating-system "Canonical Ubuntu" --operating-system-version "24.04" \
        --shape "$SHAPE" --sort-by TIMECREATED --sort-order DESC |
        jq -r '[.data[]? | select(."display-name" | test("Minimal") | not)][0].id // empty')
    [[ -n "$IMG" ]] || die "no Ubuntu 24.04 image for $SHAPE found in this region."
    ADS=$(oci iam availability-domain list -c "$C" | jq -r '.data[].name')
    META=$(jq -nc --arg k "$PUBKEY" '{ssh_authorized_keys: $k}')
    for attempt in $(seq 1 $ATTEMPTS); do
        for AD in $ADS; do
            echo "Trying $AD ..."
            if OUT=$(oci compute instance launch -c "$C" --availability-domain "$AD" --display-name hitchr \
                    --shape "$SHAPE" --shape-config "{\"ocpus\":$OCPUS,\"memoryInGBs\":$MEM_GB}" \
                    --image-id "$IMG" --subnet-id "$SUBNET" --assign-public-ip true \
                    --metadata "$META" \
                    --wait-for-state RUNNING 2>"$ERR"); then
                INST=$(echo "$OUT" | jq -r .data.id)
                break 2
            fi
            if grep -qiE "capacity|LimitExceeded.*A1|TooManyRequests" "$ERR"; then
                echo "  $(grep -oiE 'out of (host )?capacity|LimitExceeded|TooManyRequests' "$ERR" | head -1): trying the next one"
            else
                cat "$ERR"; die "Oracle refused to create the server (message above). Send this message to Claude."
            fi
        done
        [[ $attempt -lt $ATTEMPTS ]] || die "no free ARM capacity after $ATTEMPTS minutes. Run the same command again later (early morning works best)."
        echo "No free ARM capacity right now. Trying again in 60 s (attempt $attempt of $ATTEMPTS) ..."
        sleep 60
    done
fi

IP=""
for _ in $(seq 1 30); do
    IP=$(oci compute instance list-vnics --instance-id "$INST" 2>/dev/null | jq -r '.data[0]."public-ip" // empty' || true)
    [[ -n "$IP" ]] && break
    sleep 5
done
[[ -n "$IP" ]] || die "the server exists but has no public IP yet. Run the same command again in a minute."

echo
echo "=================================================================="
echo "  Hitchr server is RUNNING."
echo
echo "  PUBLIC IP:   $IP"
echo
echo "  Send this IP to Claude. Nothing else is needed from this window."
echo "=================================================================="
