# GAHK webmail — Roundcube on the official image, with our plugin and configuration. Residents open
# the group mailboxes (indstillingen@, regnskab@, …) here from intern's /mail/, and never see their
# passwords: intern posts a sealed single-use token, and plugins/gahk_token logs in with it.
#
#     docker build -t gahk-webmail webmail/
#
# Its own Coolify app built from this repository, base directory webmail/, watch paths webmail/**
# (DEPLOY.md §6a). Pinned to the patch release so a rebuild never changes Roundcube silently;
# Dependabot bumps it (.github/dependabot.yml).

FROM roundcube/roundcubemail:1.7.7-apache

# The plugin goes into the image's copy of Roundcube, which the entrypoint copies to the docroot.
COPY plugins/gahk_token/ /usr/src/roundcubemail/plugins/gahk_token/

# Included by the entrypoint after its own generated settings, so ours win.
COPY config/gahk.inc.php /var/roundcube/config/gahk.inc.php

# Key pair and des_key, made in the volume on first start (the image runs /entrypoint-tasks/pre-setup/*
# before it configures Roundcube). Not a RUN here: the volume is mounted only at start.
COPY --chmod=0755 setup/10-gahk-secrets.sh /entrypoint-tasks/pre-setup/10-gahk-secrets.sh

# /healthz and /.well-known/gahk-webmail-key, outside the docroot Roundcube is copied into.
COPY public/ /var/www/gahk/
COPY plugins/gahk_token/gahk_token_crypto.php /var/www/gahk/gahk_token_crypto.php
COPY apache-gahk.conf /etc/apache2/conf-available/gahk-webmail.conf
RUN a2enconf gahk-webmail

# Memory (DEPLOY.md §4g): the box has 4 GB. With Apache at six workers (apache-gahk.conf), 128 MB
# per request is well inside the container's 256 MB limit. Attachments up to 20 MB: sending one
# encodes it in memory, which has to fit in the 128 MB.
RUN set -eux; \
    printf '%s\n' \
      'memory_limit = 128M' \
      'upload_max_filesize = 20M' \
      'post_max_size = 25M' \
      > /usr/local/etc/php/conf.d/zz-gahk.ini; \
    php -i | grep -qx 'memory_limit => 128M => 128M' || { echo 'FATAL: PHP did not pick up zz-gahk.ini'; exit 1; }; \
    php -m | grep -qx 'sodium' || { echo 'FATAL: sodium missing (gahk_token needs it)'; exit 1; }; \
    php -m | grep -qx 'pdo_sqlite' || { echo 'FATAL: pdo_sqlite missing'; exit 1; }

# The smoke test CI runs inside this image (.github/workflows/ci-webmail.yml). Small, and harmless.
COPY tests/ /opt/gahk-tests/

# Roundcube's SQLite database and our secrets. Must be a mounted volume, or every redeploy logs
# everyone out, forgets settings, signatures and contacts, and makes a new key pair.
VOLUME /var/roundcube/db

HEALTHCHECK --interval=30s --timeout=5s --retries=3 --start-period=30s \
    CMD curl -fsS -o /dev/null http://127.0.0.1/healthz || exit 1
