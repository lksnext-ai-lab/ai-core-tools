# Configuración del bot de Mattin en Microsoft Teams

> Part of [Mattin AI Documentation](../index.md)

Guía rápida para dejar operativo un agente de Mattin accesible desde Microsoft Teams. Está pensada para explicarla a los implicados; los detalles técnicos y la tabla completa de errores están en [Teams Bot Channel](teams-bot-channel.md).

## Resumen

Un usuario escribe al bot en Teams. Azure Bot Service reenvía el mensaje al webhook público de Mattin, Mattin ejecuta el agente configurado y la respuesta vuelve a Teams.

## Quién hace qué

| Actor | Responsabilidad |
|---|---|
| **Infraestructura** | Publica Mattin en https y configura las variables de entorno. |
| **Administrador de Azure** | Crea el Azure Bot y sus credenciales. |
| **Administrador de Mattin** (rol ADMINISTRATOR o superior) | Crea el canal de entrada en la App y prueba la conexión. |
| **Administrador de Microsoft 365 / Teams** | Permite subir apps personalizadas o publica la app en la organización. |
| **Usuarios finales** | Escriben al bot en chat personal, o lo mencionan con @ en grupos y canales. |

## Requisitos previos

- Mattin accesible por **https público** desde internet.
- `INPUT_CHANNELS_ENABLED=true` y `INPUT_CHANNELS_PUBLIC_BASE_URL` (o `FRONTEND_URL`) con esa dirección pública.
- DBOS activo en el backend. Sin él, el canal no procesa mensajes.
- Un agente creado y funcionando en la App.
- Permisos en Azure para crear un Azure Bot y un registro de aplicación.

## Pasos

### 1. Infraestructura: publicar Mattin en https

Exponer el backend mediante un proxy o balanceador que termine TLS, y configurar las variables de entorno indicadas arriba. Después, reiniciar con `docker compose up -d backend`.

> `INPUT_CHANNELS_ENABLED` solo se aplica con `up -d`, no con `restart`.

### 2. Administrador de Azure: crear el Azure Bot

1. Crear un recurso **Azure Bot** con tipo de cuenta **Single Tenant**.
2. Anotar el **Microsoft App ID** y el **Directory (tenant) ID**.
3. En el registro de aplicación asociado, crear un **client secret** y guardar su valor de inmediato. No se vuelve a mostrar.

### 3. Administrador de Mattin: crear el canal

1. En la App, ir a **Settings > Input Channels > Add channel**.
2. Elegir el proveedor **Microsoft Teams (Azure Bot)** y rellenar:
   - Nombre, agente que responde e idioma de respuesta (`en`, `es` o `eu`).
   - Microsoft App ID, tenant ID, client secret y tenants permitidos.
3. Guardar. Mattin valida las credenciales antes de crear el canal.
4. Copiar la **messaging endpoint URL** que muestra el canal.

### 4. Administrador de Azure: conectar el bot con Mattin

1. En el Azure Bot, en **Configuration > Messaging endpoint**, pegar la URL del paso anterior.
2. En **Channels**, activar **Microsoft Teams**.

### 5. Administrador de Teams: crear y subir la app

1. Crear la app en el **Teams Developer Portal** (dev.teams.microsoft.com), usando el Microsoft App ID como bot, y descargar el paquete `.zip`.
2. En Teams, ir a **Apps > Manage your apps > Upload a custom app**. Si la opción no aparece, un administrador de Microsoft 365 debe habilitarla o publicar la app en el catálogo de la organización.

> El paquete debe contener `manifest.json` y los iconos en la raíz del zip, no dentro de una carpeta. El formato completo del manifiesto está en [Teams Bot Channel](teams-bot-channel.md).

### 6. Usuarios: probar

- **Chat personal:** abrir la app y escribir un mensaje.
- **Grupo o canal:** añadir la app y mencionarla con @. Los mensajes sin mención se ignoran.

## Comprobar que funciona

- En Mattin, el canal debe mostrarse como activo y la prueba de conexión debe pasar.
- Si el bot no responde, revisar el último error del canal en Mattin.

## Errores frecuentes

| Síntoma | Causa probable | Solución |
|---|---|---|
| Azure no puede contactar el endpoint | URL incorrecta o sin https | Revisar la URL y el proxy https |
| Respuesta 503 / "processing not available" | DBOS no está activo | Revisar DBOS en el backend |
| `AUTH_REJECTED` | App ID o tenant incorrectos, o reloj desincronizado | Revisar credenciales y hora del servidor |
| `ACCESS_DENIED` | El tenant del usuario no está en los tenants permitidos | Añadir el tenant o revisar la configuración |
| `CREDENTIALS_REJECTED` | Client secret caducado o incorrecto | Crear un secret nuevo y actualizar el canal |
| El bot no aparece en Teams | La app no está subida o instalada | Revisar el paso 5 |

## See Also

- [Teams Bot Channel](teams-bot-channel.md): referencia completa, manifiesto, privacidad y troubleshooting
- [Input Channels](../ai/input-channels.md): arquitectura técnica y operación
- [Environment Variables](../reference/environment-variables.md#input-channels): variables `INPUT_CHANNELS_*`
