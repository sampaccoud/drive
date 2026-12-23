# Loaded after `common` by bin/nix-dev (docs/nix.md): the services run on
# localhost instead of the compose containers. Personal settings go in
# common.nix.local, which git ignores.
DJANGO_CONFIGURATION=Development
PYTHONPATH=
DJANGO_EMAIL_HOST=localhost
AWS_S3_ENDPOINT_URL=http://localhost:9000
REDIS_URL=redis://localhost:6379/0
CELERY_BROKER_URL=redis://localhost:6379/0
OIDC_OP_JWKS_ENDPOINT=http://localhost:8083/realms/drive/protocol/openid-connect/certs
OIDC_OP_TOKEN_ENDPOINT=http://localhost:8083/realms/drive/protocol/openid-connect/token
OIDC_OP_USER_ENDPOINT=http://localhost:8083/realms/drive/protocol/openid-connect/userinfo
OIDC_OP_INTROSPECTION_ENDPOINT=http://localhost:8083/realms/drive/protocol/openid-connect/token/introspect
WOPI_SRC_BASE_URL=http://localhost:8071
# No office editor runs with Nix yet.
WOPI_CLIENTS=
