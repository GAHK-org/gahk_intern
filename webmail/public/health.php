<?php
# /healthz for webmail.gahk.dk: liveness only, for the Docker HEALTHCHECK that Coolify reads (the
# same as the wiki's, wiki-deploy/health.php). It says Apache and PHP are serving; it does not log in
# anywhere, and loads no Roundcube, so a probe never makes a session.
header('Cache-Control: no-store');
header('Content-Type: text/plain');
echo 'ok';
