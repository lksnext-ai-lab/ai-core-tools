# Laboratorio OIDC

Proveedores de identidad locales para probar el login de Mattin AI: floci-az (emula Microsoft Entra ID) y Keycloak (OIDC genérico).

**Solo para desarrollo:** contraseñas públicas, HTTP y puertos publicados únicamente en `127.0.0.1`.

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

## Mattin en el host

Con el backend en el puerto 8000 y Vite en el 5173, elige **uno** de los dos ficheros:

1. Copia las variables sin prefijo `VITE_` a `backend/.env`.
2. Copia las variables `VITE_*` a `frontend/.env`.
3. Quita de `backend/.env` los ajustes del otro proveedor: con `OIDC_ISSUER` y `ENTRA_TENANT_ID` a la vez el backend no arranca. Al pasar de floci-az a Keycloak, quita también `OIDC_DISCOVERY_URL`.
4. Reinicia el backend y Vite.

Deja `VITE_OIDC_AUDIENCE` vacía con floci-az: si el navegador pide una audiencia, el emulador añade `scp` al token de ID y Mattin lo rechaza (`token_type`).

El backend escribe al arrancar una línea `OIDC provider: ...` con los ajustes en uso. Los motivos de rechazo se explican en la [guía de autenticación](../../../docs/guides/authentication.md#troubleshooting).

## Mattin en Docker

Arranca antes Mattin, que crea la red `<proyecto>_mattin-network`:

```bash
MATTIN_NETWORK=mattin-dev_mattin-network \
  docker compose -f docker-compose.yaml -f docker-compose.mattin.yaml up -d
```

Todas las variables del ejemplo van en el `.env` de Mattin (`docker/.env` o el de `docker/envs/`). El navegador sigue usando `localhost`. Cambia o añade estos valores para que el backend llegue al proveedor:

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
