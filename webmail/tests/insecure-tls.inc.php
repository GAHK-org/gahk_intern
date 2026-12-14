<?php
/*
 * TEST ONLY: accept the self-signed certificate of a local test mail server (GreenMail), for CI's
 * login test and for trying webmail locally. Mounted into /var/roundcube/config/ by those, never
 * part of the image's configuration: in production the provider's certificates are always checked.
 */
$gahk_insecure = ['ssl' => ['verify_peer' => false, 'verify_peer_name' => false, 'allow_self_signed' => true]];
$config['imap_conn_options'] = $gahk_insecure;
$config['smtp_conn_options'] = $gahk_insecure;
