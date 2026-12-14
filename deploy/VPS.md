# VPS sizing & hardening

## Sizing (measured on the XFCE image)

- Idle desktop: ~300–500 MB RAM.
- Light active use (browser + terminal): ~1 GB.
- Rule of thumb: a 32 GB host fits ~15–25 active users — more if most
  sessions are idle. The single biggest margin lever is the idle sweeper:
  it pauses desktops idle for `IDLE_MINUTES` (no CPU, RAM kept) and stops
  them after `STOP_IDLE_MINUTES` (RAM freed; the next visit is a cold start
  of a few seconds). A fresh desktop with no app open uses ~140 MB; a
  browser with a few tabs adds several hundred.

Start small (8 GB VPS for the first users), watch `docker stats`, and grow
the host before adding orchestration.

## Host hardening basics

- SSH keys only, no password auth; automatic security updates on.
- Firewall: allow 22 (your IP), 80/443 only if something other than the
  tunnel needs them — with the prod overlay, inbound app traffic is unnecessary.
- `cloudflared` runs as a container; the tunnel token lives in the host
  `.env` with `chmod 600`.
- Drop the cloud metadata endpoint for desktops (see SECURITY.md) and bind
  host services to 127.0.0.1.
- Backups: set R2, the backup passphrase and automatic snapshots (admin
  Settings screen, or `R2_*`, `BACKUP_PASSPHRASE` and `AUTO_SNAPSHOT_HOURS`
  in `.env`): snapshots and the control database then live in R2 too.
  *Test R2* and *Back up now* on the Settings screen check the whole path.
  Keep the passphrase and the R2 keys outside the host (a password
  manager): recovering on a new host needs them. Rehearse the recovery
  below once before you need it.
  (`deploy/r2-backup.sh` is for the legacy single-user volume.)

## Disk quotas (XFS project quotas)

`USER_DISK_QUOTA_MB` is a hard limit only when Docker's volumes live on
XFS mounted with `pquota`: control then creates every home volume with a
`size` and the kernel refuses writes past it. On ext4 (most VPS images) the
quota is only measured, and a user can fill the disk from inside the
desktop. The admin console shows the mode ("hard"/"soft"); the control log
says so at the first desktop it creates.

With a spare block volume (`/dev/sdb` here), before creating any user:

```bash
systemctl stop docker docker.socket
mkfs.xfs /dev/sdb
mount /dev/sdb /mnt && rsync -aHAX /var/lib/docker/ /mnt/ && umount /mnt
echo "UUID=$(blkid -s UUID -o value /dev/sdb) /var/lib/docker xfs defaults,pquota 0 0" >> /etc/fstab
mount /var/lib/docker
systemctl start docker
docker volume create --opt size=10M quota-probe && docker volume rm quota-probe   # must succeed
```

No spare disk: the same with a file (`fallocate -l 200G /srv/docker.xfs`,
`mkfs.xfs` on it, fstab entry `/srv/docker.xfs /var/lib/docker xfs
loop,pquota 0 0`). Homes created before quotas were on keep no limit;
snapshot, factory-reset and restore one to move it under the quota.

## Losing the host (recovery from R2)

On the new host, with the same `.env`. Put `R2_*` and `BACKUP_PASSPHRASE`
in it even if they were set on the Settings screen: the database holding
them is what is being recovered. Use the current passphrase and bucket
(the ones the Settings screen last saved: the copy in R2 is redone with
them on the sweeper's next pass, `SWEEP_SEC` after saving):

```bash
docker compose -f docker-compose.yml -f docker-compose.prod.yml build
docker compose -f docker-compose.yml -f docker-compose.prod.yml run --rm --no-deps \
  control python3 /app/server.py recover-db
docker compose -f docker-compose.yml -f docker-compose.prod.yml up -d
```

`recover-db` downloads `control/control.db.enc` (accounts, 2FA secrets,
settings, snapshot index), checks it and installs it; it refuses to overwrite a
database that already has accounts (`--force`). Each user's home then
comes back from their newest snapshot in R2 on their first visit (a few
seconds per GB). Anything written after that snapshot is lost: pick
`AUTO_SNAPSHOT_HOURS` accordingly.

## Multi-user note

The control plane runs one container + one volume + one network per
account (`yourdaas-u-<name>`), with memory/CPU/process/disk/bandwidth
limits. Per-user subdomains are still on the roadmap (`docs/ROADMAP.md`).
Do not fake isolation by sharing one container between users.
