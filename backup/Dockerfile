# Backup sidecar — see docs/BACKUPS.md §5.
#
# Built FROM the same postgres version the server runs so the pg_dump client
# version matches the server by construction. A host-installed client drifts
# out of version on a long-lived Pi; this cannot.
#
# The Alpine variant, unlike the server's: postgres:15.2 is Debian bullseye, whose
# PostgreSQL and security package servers no longer serve it, so an uncached build
# of it cannot install anything. deploy.yml builds this image on every deploy.
FROM postgres:15.2-alpine

# A pinned binary, not the distribution's: restic before 0.14 has no native
# compression, the whole reason we dump with -Z0 (see backup.sh). Bump to upgrade.
ARG RESTIC_VERSION=0.17.3

RUN set -eux; \
    apk add --no-cache bash ca-certificates curl jq; \
    arch="$(apk --print-arch)"; \
    case "$arch" in \
        x86_64) restic_arch='amd64' ;; \
        aarch64) restic_arch='arm64' ;; \
        armhf|armv7) restic_arch='arm' ;; \
        *) echo "unsupported architecture: $arch" >&2; exit 1 ;; \
    esac; \
    curl -fsSL -o /tmp/restic.bz2 \
        "https://github.com/restic/restic/releases/download/v${RESTIC_VERSION}/restic_${RESTIC_VERSION}_linux_${restic_arch}.bz2"; \
    bunzip2 -c /tmp/restic.bz2 > /usr/local/bin/restic; \
    chmod +x /usr/local/bin/restic; \
    rm -f /tmp/restic.bz2; \
    restic version

COPY backup.sh /usr/local/bin/backup.sh
RUN chmod +x /usr/local/bin/backup.sh

ENTRYPOINT ["/usr/local/bin/backup.sh"]
