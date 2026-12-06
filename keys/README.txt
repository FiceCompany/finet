Fi.Net manifest signing key
===========================

File:        %USERPROFILE%\.finet\manifest_signing.key
             (Ed25519 private key, PEM PKCS8, no passphrase)
Public key:  b9b87b52f4c6614065a90b0d2106c39f6271238c6dc07e0016b7193b4fdd7708
Fingerprint: 77b12ce595169ed3108a7a5c0c55fa07c9a1020bb5b0edb2b3d4fd22a8974514

The private key signs FiNet.manifest for every WSS build. It must never
be copied into a release, a repository, or any online service.

WHERE IT LIVES NOW
------------------
The key used to sit in this folder (keys\manifest_signing.key) inside the
working tree. The tree gets zipped and handed to other machines, so the key
was in the blast radius of every copy. It now lives outside the project, in
the per-user folder above.

Both build scripts look for it in this order:
  1. %FINET_MANIFEST_KEY%            (an explicit path, wins over everything)
  2. %USERPROFILE%\.finet\manifest_signing.key
  3. keys\manifest_signing.key       (legacy fallback, keep it empty)
tools\sign_release.py resolves the same three in the same order.

Back it up offline (two independent copies). If the key is lost, a new
key must be generated and the executable rebuilt with the new public key.
If the key leaks, anyone can sign a forged manifest: regenerate the key
and rebuild immediately.

Generate / inspect:
  python tools/sign_release.py --generate-key "%USERPROFILE%\.finet\manifest_signing.key"
Sign a built dist:
  python tools/sign_release.py dist_wss_1.3.1\main.dist
Verify a built dist:
  python tools/verify_release.py dist_wss_1.3.1\main.dist
