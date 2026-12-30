# Labs de agentes

Agentes de prueba con un LLM guionizado, sin proveedor de IA ni claves. [aimock](https://github.com/CopilotKit/aimock) hace de modelo y de servidor MCP con una tool falsa, `refund`.

**Solo para desarrollo:** `lab.sh up` no instala las Apps si `AICT_LOGIN` no es `LOCAL`.

## Uso

Con Mattin arrancado en Docker:

```bash
./docker/utilities/agent-labs/lab.sh up
```

Arranca aimock e instala el lab por defecto, **echo**: una App de ejemplo y el servicio de IA de plataforma **Lab Echo (local dev)**, que se puede elegir en los agentes de todas las Apps. Se puede repetir sin duplicar nada; hazlo si borras la base de datos.

| Comando | Qué hace |
|---|---|
| `up [lab]` | Arranca aimock e instala el lab |
| `check [lab]` | Ejecuta las comprobaciones del lab por la API pública |
| `remove [lab] [--yes]` | Borra la App del lab con sus conversaciones y, con `echo`, el servicio de IA de plataforma: los agentes que lo usen se quedan sin servicio; si lo usa un middleware, no se borra. Pide confirmación salvo con `--yes`. Al borrar el último lab, para aimock |
| `status` | Muestra aimock, los labs y los agentes que usan el servicio de IA de plataforma |
| `test [mensaje]` | Envía un mensaje al eco a través del backend y muestra la respuesta |
| `down` | Para aimock; todo sigue registrado y sus agentes fallan hasta el siguiente `up` |
| `restart` | Reinicia aimock, por ejemplo tras editar un lab |
| `logs` | Sigue el log de aimock |

`[lab]` es `echo` (por defecto), `approval` o `all`.

Las Apps son del primer usuario de `AICT_OMNIADMINS` que exista. No las renombres: el script las reconoce por el nombre.

## Labs

| Lab | Agente | Qué escribir | Qué hace |
|---|---|---|---|
| `echo` | Agente eco | Cualquier mensaje | Responde con el mensaje, el tamaño del system prompt y las tools ofrecidas |
| `echo` | Agente eco | `/refund {"order": "99"}` | Llama a la tool y muestra el resultado. Admite varias, una por línea |
| `echo` | Agente eco con parser | Cualquier mensaje | Devuelve datos de ejemplo generados del output parser |
| `approval` | Agente de reembolsos | `Quiero un reembolso` | Pide aprobación antes de llamar a `refund` |

El eco no razona ni decide usar tools por su cuenta. También responde a cualquier nombre de modelo que no sea de otro lab.

## Ficheros

| Fichero | Qué define |
|---|---|
| `labs/<lab>/app-export.json` | La App que se importa |
| `labs/<lab>/fixtures.json` | Respuestas fijas del modelo. Gana la primera regla que encaja |
| `labs/<lab>/model.mjs` | Respuestas dinámicas, calculadas a partir de la petición |
| `server.mjs` | Carga los labs y define la tool `refund` |
| `lab.py` | Instalación y comprobaciones; se ejecuta dentro del backend |

Tras editar un lab o `server.mjs`, ejecuta `lab.sh restart`. Los cambios en `app-export.json` solo se aplican a una App nueva: hay que hacer `remove` y `up`, y se pierden las conversaciones.

## Límites

- En el lab de aprobación las respuestas son fijas: si editas el pedido, la tool recibe el nuevo, pero el modelo sigue diciendo «pedido 42».
- Prueba la plataforma, no la calidad de un prompt ni las decisiones de un modelo real.
