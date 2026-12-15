# Additive reverse-proxy route — DO NOT overwrite the existing Caddyfile.

Inspect the live proxy config first (`caddy validate`, read the file), back it
up, then append ONLY this site block. All existing subdomains/routes stay.

```caddy
advanced-arbitrage.akpterminal.tech {
    @ws path /ws/*
    handle @ws {
        reverse_proxy 127.0.0.1:18102
    }
    handle {
        reverse_proxy 127.0.0.1:18102
    }
    log {
        output file /var/log/caddy/advanced-arbitrage.access.log
    }
}
```

Notes:
- Caddy obtains/renews the certificate automatically once DNS A record points
  at the VPS and ports 80/443 reach it (HTTPS redirect is Caddy's default).
- Alternatively route straight to `127.0.0.1:18101` for the API; the frontend
  container's nginx already proxies `/api` and `/ws` to `aat-backend`.
- Rollback: remove this block, `systemctl reload caddy` (never restart other
  services), confirm existing subdomains still respond.
