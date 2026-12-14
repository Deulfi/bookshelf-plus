# lncrawl + FlareSolverr on Proxmox

An optional helper, not needed for Bookshelf. `lncrawl-flaresolverr.sh` runs on a Proxmox host
and lets a [lightnovel-crawler](https://github.com/lncrawl/lightnovel-crawler) OCI-image container
use a FlareSolverr-compatible service for Cloudflare-protected sources. It re-installs itself
after image updates.

```bash
./lncrawl-flaresolverr.sh install --vmid 120 --url http://192.168.1.20:8191
./lncrawl-flaresolverr.sh hook-on --vmid 120
```

How it works, the settings and its limits: see the
[wiki](https://github.com/Deulfi/bookshelf-plus/wiki/lncrawl-and-FlareSolverr).
