# Modelo dummy

Un modelo de chat falso, compatible con OpenAI, para crear y probar agentes en local sin proveedor de IA ni claves.

**Solo para desarrollo:** `dummy-llm.sh up` no registra el servicio si `AICT_LOGIN` no es `LOCAL`.

## Uso

Con Mattin arrancado en Docker:

```bash
./docker/utilities/dummy-llm/dummy-llm.sh up
```

Arranca el contenedor en la red de Mattin y registra el servicio de IA de plataforma **Dummy LLM (local dev)**, que se puede elegir en los agentes de todas las Apps. Se puede repetir sin duplicar nada; hazlo si borras la base de datos.

## Qué responde

| Entrada | Respuesta |
|---|---|
| Cualquier mensaje | El mensaje recibido, el tamaño del system prompt y las tools ofrecidas |
| `/nombre_tool {"arg": "valor"}` | Llama a esa tool (si el agente la tiene) y muestra el resultado |
| Agente con output parser | Datos de ejemplo generados a partir del esquema JSON |

No razona ni decide usar tools por su cuenta. No ofrece embeddings, transcripción ni visión: un silo sigue necesitando un servicio de embeddings real.

## Comandos

| Comando | Qué hace |
|---|---|
| `up` | Arranca el modelo y registra el servicio de IA |
| `down` | Para el modelo; el servicio de IA sigue registrado y sus agentes fallan hasta el siguiente `up` |
| `restart` | Reinicia el modelo, por ejemplo tras editar `server.py` |
| `status` | Muestra el contenedor, el servicio de IA y los agentes que lo usan |
| `test [mensaje]` | Envía un mensaje a través del backend y muestra la respuesta |
| `logs` | Sigue el log del modelo |
| `remove [--yes]` | Borra el servicio de IA y para el modelo. Pide confirmación salvo con `--yes`. Los agentes que lo usen se quedan sin servicio de IA; si lo usa un middleware, no se borra |
