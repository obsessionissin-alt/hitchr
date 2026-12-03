# Hitchr on a free Oracle Cloud server

The free server runs Hitchr all the time at a fixed link, so your laptop doesn't have to be on. It runs the same app as `field_test.ps1`:
- the API and matcher;
- the `/field` page;
- routing anywhere in Delhi NCR and Dehradun (GraphHopper and the road tiles);
- Mappls search;
- MongoDB.

The link looks like `https://140-238-1-2.sslip.io/field`. It is built from the server's IP address, gets HTTPS automatically, and doesn't change.

**Cost: ₹0** if you create only what this guide lists. Every item is marked *Always Free* in Oracle's console.

---

## 1. Sign up (about 15 min, once)

1. Go to **cloud.oracle.com** and choose **Sign up** (Free Tier).
2. **Home region:** choose **India South (Hyderabad)** or **India West (Mumbai)**.
   - You can't change it later.
   - Choosing an Indian region keeps trip and GPS data in India.
3. Oracle asks for a card to verify you. It may place a small temporary hold, which is refunded. Always Free resources are never charged.
4. **Safety net (recommended):** go to *Billing & Cost Management → Budgets → Create budget*. Set 1 USD for the whole account and an email alert at 1%. If anything ever starts costing money, you hear about it the same day.

## 2. Make an SSH key on the laptop (1 min, once)

In PowerShell:

```powershell
ssh-keygen -t ed25519 -f $HOME\.ssh\hitchr_oracle
```

Press Enter twice to skip the passphrase. Then copy the public half to the clipboard:

```powershell
Get-Content $HOME\.ssh\hitchr_oracle.pub | Set-Clipboard
```

The private half (`hitchr_oracle`, without `.pub`) never leaves the laptop. Don't share it.

## 3. Create the server (5 min)

Go to *Compute → Instances → Create instance*.

| Field | Choose |
|---|---|
| Name | `hitchr` |
| Image | **Canonical Ubuntu 24.04** (the normal one, not "Minimal") |
| Shape | *Change shape → Ampere → **VM.Standard.A1.Flex***, **2 OCPUs, 12 GB memory** |
| Networking | *Create new virtual cloud network*, *public subnet*, **Assign a public IPv4 address: Yes** |
| Add SSH keys | *Paste public keys*, then paste the clipboard from step 2 |
| Boot volume | leave the default |

Then click **Create**. After a minute or two the instance shows **Running**. Copy its **Public IP address**.

> **"Out of capacity for shape VM.Standard.A1.Flex"** is common. Free ARM servers are popular. Try another *Availability domain* in the Placement section, or try again a few hours later. Early morning usually works.

## 4. Open the web ports (2 min)

Go to *Instance → Primary VNIC → Subnet → Security → Default security list → Add Ingress Rules*. Add two rules:

| Source CIDR | IP protocol | Destination port |
|---|---|---|
| `0.0.0.0/0` | TCP | `80` |
| `0.0.0.0/0` | TCP | `443` |

Port 22 (SSH) is already open. MongoDB and the router are never reachable from outside: they listen only inside the server.

## 5. Put Hitchr on it (one command, 15–25 min the first time)

On the laptop, from the repo folder (`hitchr`):

```powershell
powershell -ExecutionPolicy Bypass -File hitchr-campus\deploy\oracle\deploy.ps1 -Ip <public-ip>
```

- The first time, SSH asks *"Are you sure you want to continue connecting"*. Type `yes`.
- The script uploads the road data (60 MB) and your Mappls keys, then sets up the server and builds the routing graph. Don't click inside the window while it runs.
- At the end, the **link is in your clipboard** and **Notepad opens with the link and the access key**. Both are also saved in `C:\Users\dell\.hitchr-dev\server-link.txt`.

Open the link on any phone in Chrome and sign in with a phone number and the access key, as in the field tests. Your laptop can now be off.

## Updating after code changes

The server runs whatever is on GitHub `main`. Push first, then run:

```powershell
powershell -ExecutionPolicy Bypass -File hitchr-campus\deploy\oracle\deploy.ps1 -Ip <public-ip> -SkipData
```

This takes about 1 minute. Leave out `-SkipData` only after rebuilding the road data on the laptop.

- **New access key** (signs every phone out, for example if the key reached the wrong person): add `-Rotate`.
- The server's database is separate from the laptop's. Accounts and trips made on one don't appear on the other.

## Looking after it

Connect with `ssh -i $HOME\.ssh\hitchr_oracle ubuntu@<public-ip>`, then:

| What | Command |
|---|---|
| Is everything running? | `systemctl status hitchr-api hitchr-router mongod caddy --no-pager` |
| API log (live) | `sudo journalctl -u hitchr-api -f` |
| Restart the app | `sudo systemctl restart hitchr-api` |
| Memory in use | `free -m` |
| Backups (daily, 14 days kept) | `sudo ls -lh /var/backups/hitchr` |

Everything restarts by itself after a crash or a server reboot.

To copy the latest backup to the laptop:

```powershell
ssh -i $HOME\.ssh\hitchr_oracle ubuntu@<public-ip> "sudo sh -c 'cat \$(ls -t /var/backups/hitchr/*.gz | head -1)'" > hitchr-backup.archive.gz
```

## Things to know

- **Idle reclaim:** Oracle may reclaim a free server it thinks is idle. That means CPU, network *and* memory all below 20% for 7 days. The router deliberately holds 3 GB of the 12 GB, so memory stays above 20% and the server doesn't count as idle. Backups mean nothing is lost even if Oracle reclaims it. Upgrading the account to *Pay As You Go* removes the reclaim rule completely. Free resources stay free, but anything beyond them would then be charged, so the budget alert from step 1 matters more.
- **Security:**
  - SSH works only with your key; there are no passwords.
  - Only HTTPS (443) and the certificate check (80) are open.
  - Secrets live in `/etc/hitchr/hitchr.env` (readable by root only) and are never in GitHub.
  - Ubuntu installs security updates by itself.
  - The access key still guards sign-in: anyone with the link *and* the key can sign in.
- **sslip.io** is a free public service that turns the IP into a name, so HTTPS works without buying a domain. If you buy a domain later (for example hitchr.in), point it at the server's IP and change the hostname in `/etc/caddy/Caddyfile`.
- **Stopping:** *Instance → Stop* pauses it and keeps everything. *Terminate* deletes it. Both are in the Oracle console.
- **Map data:** © OpenStreetMap contributors (ODbL). Search: © Mappls.
