# Guía: Cómo exponer un MCP Server en Java (Spring Boot) para conectarlo a Mattin AI

Esta guía explica paso a paso cómo añadir un **MCP Server** (*Model Context Protocol*) a una aplicación Java con **Spring Boot** para que un agente de **Mattin AI** pueda invocar métodos de tu aplicación como herramientas (*tools*).

---

## 1. Cómo encajan las piezas

En esta integración:
* **Mattin AI** actúa como **MCP Client**: descubre las herramientas disponibles y decide cuándo llamarlas durante la ejecución de un agente.
* **Tu aplicación Java** actúa como **MCP Server**: expone uno o varios métodos anotados (`@McpTool`) a través de un endpoint HTTP (`/mcp`) usando el protocolo **Streamable HTTP**.

```text
[Agente en Mattin AI] ──(MCP sobre Streamable HTTP: POST /mcp)──▶ [Tu App Java (Spring Boot)]
                                                                       └─ @McpTool(...)
```

---

## 2. Dependencias en Java (`pom.xml`)

La forma más sencilla en Java es usar **Spring AI** sobre **Spring Boot (Spring WebMVC)**.

> **Versiones de referencia probadas:** Java 21, Spring Boot `4.0.1` y Spring AI `2.1.0`.

Añade el BOM de Spring AI y el starter del servidor MCP para WebMVC en tu `pom.xml`:

```xml
<properties>
    <java.version>21</java.version>
    <spring-ai.version>2.1.0</spring-ai.version>
</properties>

<dependencyManagement>
    <dependencies>
        <dependency>
            <groupId>org.springframework.ai</groupId>
            <artifactId>spring-ai-bom</artifactId>
            <version>${spring-ai.version}</version>
            <type>pom</type>
            <scope>import</scope>
        </dependency>
    </dependencies>
</dependencyManagement>

<dependencies>
    <!-- Starter MCP Server sobre Spring WebMVC (incluye soporte HTTP / Streamable) -->
    <dependency>
        <groupId>org.springframework.ai</groupId>
        <artifactId>spring-ai-starter-mcp-server-webmvc</artifactId>
    </dependency>
</dependencies>
```

---

## 3. Configuración en Spring Boot (`application.yml` o `application.properties`)

Configura el servidor MCP en `src/main/resources/application.yml` (o en `application.properties`, **evita tener ambos a la vez** porque `.properties` sobrescribe a `.yml` y puede provocar configuraciones confusas):

```yaml
server:
  port: 8081 # El puerto de tu aplicación

spring:
  application:
    name: mi-app-mcp

  ai:
    mcp:
      server:
        enabled: true
        name: mi-app-mcp
        version: 1.0.0
        type: SYNC           # Recomendado si tus herramientas llaman a BBDD/JPA/servicios bloqueantes
        protocol: STREAMABLE # Transporte moderno recomendado (Streamable HTTP)
        streamable-http:
          mcp-endpoint: /mcp # Ruta donde escuchará el servidor MCP
```

> **Nota sobre STDIO vs HTTP:** Para integrar una aplicación Java de negocio con Mattin AI, usa siempre **`STREAMABLE`** (HTTP). El modo `STDIO` solo se usa para procesos locales lanzados por consola y cualquier `System.out.println` rompería el protocolo JSON-RPC.

---

## 4. Cómo exponer herramientas (`@McpTool`)

Solo tienes que crear un bean de Spring (`@Component` o `@Service`) y anotar los métodos que quieras ofrecer al agente con `@McpTool` y `@McpToolParam`.

Spring AI se encarga automáticamente de publicar la lista de herramientas y generar el JSON Schema de entrada a partir de los tipos Java.

### Ejemplo básico con un DTO tipado

Es muy recomendable usar **`record`s o POJOs tipados** (en lugar de `Map<String, Object>` genéricos) para que el modelo de lenguaje entienda exactamente qué campos debe enviar:

```java
package com.miempresa.miapp.mcp;

import com.fasterxml.jackson.annotation.JsonPropertyDescription;
import org.springframework.ai.mcp.annotation.McpTool;
import org.springframework.ai.mcp.annotation.McpToolParam;
import org.springframework.stereotype.Component;

import java.math.BigDecimal;
import java.util.List;

@Component
public class PedidoMcpTools {

    public record LineaPedido(
        @JsonPropertyDescription("Código del artículo") String codigo,
        @JsonPropertyDescription("Cantidad entera") Integer cantidad,
        @JsonPropertyDescription("Precio unitario con punto decimal; null si no aplica") BigDecimal precio
    ) {}

    public record PedidoInput(
        @JsonPropertyDescription("Nombre del proveedor") String proveedor,
        @JsonPropertyDescription("Fecha en formato AAAA-MM-DD") String fecha,
        @JsonPropertyDescription("Código de moneda ISO, ej. EUR") String moneda,
        @JsonPropertyDescription("Lista de líneas del pedido") List<LineaPedido> lineas
    ) {}

    @McpTool(
        name = "guardar_pedido",
        description = "Valida y guarda un pedido/tarifa en el sistema. Devuelve el ID generado o un mensaje de error."
    )
    public String guardarPedido(
        @McpToolParam(description = "Datos completos del pedido extraídos del documento", required = true)
        PedidoInput pedido
    ) {
        // 1. Validaciones de negocio
        if (pedido.lineas() == null || pedido.lineas().isEmpty()) {
            throw new IllegalArgumentException("El pedido debe incluir al menos una línea.");
        }

        // 2. Tu lógica de negocio / persistencia en BBDD
        // Long id = pedidoService.guardar(pedido);

        // 3. Devuelve un mensaje claro al agente
        return "Pedido guardado correctamente para " + pedido.proveedor()
            + " con " + pedido.lineas().size() + " líneas.";
    }
}
```

### Buenas prácticas al diseñar `@McpTool` para Mattin AI

1. **Descripciones claras**: El LLM decide cuándo y cómo llamar a la herramienta leyendo `description` de `@McpTool`, `@McpToolParam` y `@JsonPropertyDescription`. Cuanto más claras sean (incluyendo formatos como `AAAA-MM-DD` o valores `null` permitidos), menos errores habrá.
2. **DTOs tipados y nulabilidad explícita**: Indica en las descripciones qué campos pueden venir a `null` y valida en Java con mensajes descriptivos. En Mattin AI, si una tool MCP devuelve un error controlado, el error se reenvía al modelo para que pueda **corregir los argumentos y reintentar** sin abortar toda la conversación.
3. **Cuidado con payloads gigantes**: Si un documento puede generar cientos o miles de líneas, es mejor diseñar operaciones incrementales (por ejemplo, `crear_cabecera` → `agregar_lote_lineas` en bloques de 25–50 → `finalizar_carga`) que una única llamada con 2.000 registros en el argumento JSON.
4. **Servicios stateless / thread-safe**: Mattin AI abre sesiones por ejecución de agente, así que tus herramientas MCP no deben guardar estado de sesión en memoria entre llamadas.
5. **Nota sobre Spring Boot 4 (Jackson 3)**: Si necesitas usar `ObjectMapper` manualmente en Spring Boot 4.x, el paquete cambió a `tools.jackson.databind.ObjectMapper`, aunque las anotaciones (`@JsonProperty`, `@JsonPropertyDescription`, etc.) siguen en `com.fasterxml.jackson.annotation.*`.

---

## 5. Seguridad y autenticación

Si tu aplicación Java tiene **Spring Security** (o un API Gateway delante) protegiendo el endpoint `/mcp`, ten en cuenta cómo envía Mattin AI las cabeceras HTTP:

* **Cabeceras estáticas en el `MCPConfig`**: Puedes configurar un API Key o Bearer token fijo en el campo `"headers"` del `MCPConfig` de Mattin AI (por ejemplo `X-API-KEY` o `Authorization`).
* **Token del usuario final**: Al ejecutar un agente en un chat, Mattin AI inyecta automáticamente `Authorization: Bearer <token_usuario>` y `X-User-Token: <token_usuario>`, **salvo que** ya hayas configurado una cabecera `Authorization` propia en el `MCPConfig` (en cuyo caso Mattin AI respeta la tuya y no la sobrescribe).
* **Importante sobre "Test Connection"**: El botón de prueba de conexión en Mattin AI **no** lleva contexto de usuario, por lo que solo envía las cabeceras fijas declaradas en `"headers"` dentro del `MCPConfig`. Si tu servidor requiere autenticación para listar tools (`tools/list`), usar una cabecera fija en `headers` (como `X-API-KEY` o un token de servicio) garantiza que tanto el test como la ejecución funcionen.

---

## 6. Cómo configurarlo en Mattin AI

### Paso 1: Crear el `MCP Config`
1. Entra en tu **App** dentro de Mattin AI.
2. Ve a **App Settings** → **MCP Configs** → **New MCP Config**. **No confudir con MCP Servers**
3. Dale un nombre (por ejemplo, `mi-app-java`) y pega el JSON de configuración:

```json
{
  "mi-app-mcp": {
    "url": "https://tu-servidor-java.ejemplo.com/mcp",
    "transport": "streamable_http",
    "headers": {
      "X-API-KEY": "tu-clave-si-aplica"
    }
  }
}
```

> **¡Muy importante!**
> * La clave **`"transport": "streamable_http"` es obligatoria** (aunque en los ejemplos de la interfaz solo aparezcan `stdio` y `sse`). Si la omites o pones `"sse"` contra un servidor configurado con `protocol: STREAMABLE`, la conexión fallará.
> * Si no necesitas cabeceras de autenticación (por ejemplo, en desarrollo local sin Spring Security), omite el bloque `"headers"`.
> * **Según dónde corra cada servicio en pruebas locales**:
>   * Mattin AI en local (`uvicorn`) y Java en local: `http://localhost:8081/mcp`
>   * Mattin AI en Docker (`docker compose`) y Java en el host local: `http://host.docker.internal:8081/mcp`
> * Si usas HTTPS con certificado autofirmado en pruebas, desmarca **Verify SSL** en el formulario del `MCP Config`.

4. Pulsa **Test Connection**. Debería responder con éxito y mostrar la lista de tus `@McpTool` (p. ej. `guardar_pedido`).
5. Pulsa **Save**.

### Paso 2: Asociarlo al agente y ajustar el prompt
1. Abre la configuración de tu **Agente** en Mattin AI.
2. En la sección **Advanced**, selecciona el `MCP Config` que acabas de crear y guarda.
3. En el **System Prompt** del agente, indica explícitamente cuándo debe usar la herramienta (por ejemplo: *"Una vez validado el JSON de salida, llama a la herramienta `guardar_pedido` con los datos extraídos"*).

---

## 7. (Opcional) Llamar al agente de Mattin AI desde tu app Java

Si además quieres que sea tu propia aplicación Java quien dispare la ejecución del agente en Mattin AI (por ejemplo, enviándole un PDF para que el agente lo procese y devuelva el resultado por MCP), puedes usar la API pública de Mattin AI:

* **Endpoint:** `POST {MATTIN_BASE_URL}/public/v1/app/{app_id}/chat/{agent_id}/call`
* **Autenticación:** Cabecera `X-API-KEY: <api-key-de-tu-app>` (creada en **API Keys** dentro de la App en Mattin AI)
* **Body (`multipart/form-data`):**
  * `message`: instrucción para el agente (texto).
  * `files`: uno o varios ficheros adjuntos (PDF, imágenes, texto…).
  * `user_token` *(opcional)*: token Bearer del usuario final si quieres propagarlo en las llamadas MCP.

Ejemplo mínimo con `RestClient` de Spring:

```java
MultiValueMap<String, Object> body = new LinkedMultiValueMap<>();
body.add("message", "Procesa este documento y llama a guardar_pedido por MCP.");
body.add("files", new ByteArrayResource(pdfBytes) {
    @Override
    public String getFilename() {
        return "documento.pdf";
    }
});

String respuesta = RestClient.create(MATTIN_BASE_URL)
    .post()
    .uri("/public/v1/app/{appId}/chat/{agentId}/call", appId, agentId)
    .header("X-API-KEY", apiKey)
    .contentType(MediaType.MULTIPART_FORM_DATA)
    .body(body)
    .retrieve()
    .body(String.class);
```

---

## 8. Resolución rápida de errores frecuentes

| Error o síntoma | Causa habitual | Solución |
|---|---|---|
| `Missing 'transport' key in server configuration` | Falta `"transport"` en el JSON de `MCP Config` | Añade `"transport": "streamable_http"`. |
| `HTTP 404` o `MCP session terminated immediately` | La URL no acaba en `/mcp` o el protocolo no coincide | Comprueba que la URL termina en `/mcp` y Java tiene `protocol: STREAMABLE`. |
| `Unable to reach MCP server` desde Docker | Usar `localhost` cuando Mattin AI corre en contenedor | Cambia `localhost` por `host.docker.internal` o por la IP/dominio accesible desde Docker. |
| `HTTP 401` / `403` al conectar | Spring Security bloquea `/mcp` | Permite la validación con la cabecera declarada en `"headers"` del `MCP Config`. |
| Timeout al cargar tools | El servidor Java tarda > 10s en responder al arranque del agente | Revisa que `tools/list` no ejecute lógica pesada ni bloqueos al inicializar. |
| La configuración YAML no surte efecto | Existen a la vez `application.properties` y `application.yml` | Deja solo uno de los dos archivos en `src/main/resources`. |
