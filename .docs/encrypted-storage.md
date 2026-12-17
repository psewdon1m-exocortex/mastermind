# Encrypted Mastermind storage

The encrypted storage profile uses LUKS2 and ext4 on the Linux Docker host. On this
profile, the browser Access Key unlocks the host volume and creates the normal
Mastermind session in the same request. While the volume is closed, host Nginx
serves the unlock form over the normal HTTPS origin. Core, Runtime, Worker and
backup jobs that need the Vault become available after unlock.

The encrypted filesystem backs all four Mastermind data volumes. Core indexes,
temporary snapshot contents, Obsidian`s profile and Worker files therefore share
the Vault`s storage protection. Core and Runtime continue to use the same Vault
paths. A copy of the closed volume protects its contents when the Access Key is
kept off the host. An administrator of the live host can read the mounted
filesystem.

## Provision a clean deployment

Prepare the signed Mastermind bundle and configure the canonical HTTPS origin
and service credentials in `.env` as documented in [Deployment](deployment.md).
Leave both owner Access Key inputs empty. Install the Linux `cryptsetup`,
`e2fsprogs` and `util-linux` tools on the host.

From the installation directory, run the commands below as the host operator.
Choose a volume capacity suitable for the Vault, retained state and temporary
backup/restore copies. The image reserves the specified storage immediately.
The provisioning command prompts for the new Access Key and its confirmation.
It refuses an existing set of Mastermind Docker volumes.

```sh
sudo python3 packaging/vault_unlock.py provision --size-gib 128
sudo python3 packaging/vault_unlock.py unlock
```

Install `packaging/systemd/mastermind-unlock.service` in
`/etc/systemd/system/`. Write `/etc/exocortex/mastermind-unlock.env` with
`MASTERMIND_PUBLIC_URL` set to the same exact HTTPS origin as Mastermind and
`MASTERMIND_NGINX_GROUP` set to the existing Nginx worker group, such as
`www-data`. Then enable and start the unit and run the normal Mastermind installer.

```sh
sudo systemctl daemon-reload
sudo systemctl enable --now mastermind-unlock.service
sudo mastermind-install install
```

In the existing rendered Mastermind Nginx server block, apply three changes.

1. In the exact `/api/auth/login` location, replace the `mastermind-proxy.conf`
   include with `/opt/exocortex/mastermind/packaging/nginx/mastermind-unlock-proxy.conf`.
   Keep the login limit and body bound from the standard template.
2. Include `/opt/exocortex/mastermind/packaging/nginx/mastermind-locked.conf`
   before the combined public page/API regex location.
3. In the exact `/` location, add the
   `/opt/exocortex/mastermind/packaging/nginx/mastermind-locked-fallback.conf` include
   after the standard proxy include.

Run `nginx -t` before reloading. Check that the origin serves the unlock form
when the volume is closed and that the browser opens the Vault with a single
Access Key submission. For a planned lock, finish in-flight operations, stop
the unlock unit while running `sudo python3 packaging/vault_unlock.py lock`,
then start the unlock unit so it can serve the next login. A restart of the
unlock unit by itself does not close a mounted volume.

## Access Key and backups

On this profile the host LUKS key slots authorize the Access Key. Settings
changes the key through the private host socket. Core keeps the recovery
verifier inside encrypted state so the backup can also be restored on a regular
installation. Restoring a full archive into the encrypted profile preserves its
current Access Key. The installation does not write that key into the host
bootstrap credentials or Compose environment. Keep an offline copy of the Access
Key and a tested recovery archive with its own recovery keys.

**Download Vault ZIP** encrypts each file using the current owner Access Key.
The full Saturn archive uses an age-encrypted payload. Mastermind encrypts mirror
exports before Servitor reads them. Servitor sends the extracted tree to Saturn
over HTTPS, where the files remain available individually. Servitor Backup
manages its own temporary mirror files outside the four Mastermind volumes.

For an existing plain deployment, use a verified full recovery archive and a
clean target installation on the encrypted profile. Validate Vault and recovery
on the new target before decommissioning the original. The provisioner leaves
existing volumes in place and cannot convert them in place.
