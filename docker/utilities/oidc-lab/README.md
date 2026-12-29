# Laboratorio OIDC

Proveedores de identidad locales para probar el login de Mattin AI: floci-az (emula Microsoft Entra ID) y Keycloak (OIDC genérico).

**Solo para desarrollo:** contraseñas públicas, HTTP y puertos publicados únicamente en `127.0.0.1`.

> Mattin todavía no admite esta configuración: falta implementar el proveedor OIDC genérico. De momento, el laboratorio sirve para obtener y examinar tokens.

## Uso

```bash
cd docker/utilities/oidc-lab
docker compose up -d            # los dos; añade "floci-az" o "keycloak" para uno solo
docker compose down
```

- floci-az: `http://localhost:4577`
- Keycloak: `http://localhost:8180` (administración: `admin` / `admin`)

Obtener tokens (la respuesta contiene `id_token` y `access_token`):

```bash
# Keycloak
curl -s http://localhost:8180/realms/mattin/protocol/openid-connect/token \
  -d grant_type=password -d client_id=mattin-web -d scope="openid profile email" \
  -d username=user@keycloak.test -d password=lab

# floci-az (Entra)
curl -s http://localhost:4577/00000000-0000-0000-0000-000000000002/oauth2/v2.0/token \
  -d grant_type=password -d client_id=11111111-1111-1111-1111-111111111111 \
  -d scope="openid profile email" -d username=reader@entra.test -d password=any
```

La configuración de Mattin está en `entra.env.example` y `keycloak.env.example`.

## Mattin en Docker

Arranca antes Mattin, que crea la red `<proyecto>_mattin-network`:

```bash
MATTIN_NETWORK=mattin-dev_mattin-network \
  docker compose -f docker-compose.yaml -f docker-compose.mattin.yaml up -d
```

En el entorno de Mattin, cambia estos valores:

- `OIDC_DISCOVERY_URL`: `http://floci-az:4577/00000000-0000-0000-0000-000000000002/v2.0/.well-known/openid-configuration` o `http://keycloak:8180/realms/mattin/.well-known/openid-configuration`
- `OIDC_ALLOW_INSECURE_HTTP=true`

Keycloak admite Mattin en los puertos 80 y 8080 a 8082. Para otro, añade sus direcciones a `redirectUris`, `webOrigins` y `post.logout.redirect.uris` en `keycloak/mattin-realm.json`.

## Usuarios

| Proveedor | Usuario | Contraseña | Caso |
|---|---|---|---|
| floci-az | `dev-user@floci-az.local` | ninguna | Login en el navegador, directo y sin formulario |
| floci-az | `reader@entra.test` | cualquiera | Solo por script |
| floci-az | `no-mail@entra.test` | cualquiera | Sin email: debe rechazarse |
| Keycloak | `admin@keycloak.test` | `lab` | Email verificado |
| Keycloak | `user@keycloak.test` | `lab` | Email verificado |
| Keycloak | `unverified@keycloak.test` | `lab` | Email sin verificar: debe rechazarse |

floci-az no implementa el logout: el navegador acaba en una página 404.
