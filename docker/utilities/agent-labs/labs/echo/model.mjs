// Model "lab-echo", the default one: it also answers any model name that no other lab handles.
// - Any message: a reply with the message, the size of the system prompt and the tools offered.
// - A line "/tool_name {json args}": calls that tool, then replies with its result.
// - Structured output: sample data generated from the JSON schema.
const MAX_ECHO = 500;
const CHUNK_DELAY_MS = 20;

const textOf = (content) =>
  Array.isArray(content) ? content.map((p) => p.text ?? `[${p.type}]`).join("\n") : (content ?? "");

/** Smallest reasonable value for a JSON schema. */
function sample(schema, root, depth = 0) {
  if (depth > 8) return null;
  if (schema.$ref) {
    const target = schema.$ref.replace(/^#\//, "").split("/").reduce((node, key) => node?.[key], root);
    return sample(target ?? {}, root, depth + 1);
  }
  if ("const" in schema) return schema.const;
  if ("default" in schema) return schema.default;
  if (schema.enum?.length) return schema.enum[0];
  const options = schema.anyOf ?? schema.oneOf ?? schema.allOf;
  if (options) return sample(options.find((o) => o.type !== "null") ?? options[0], root, depth + 1);
  const type = Array.isArray(schema.type) ? schema.type.find((t) => t !== "null") : schema.type;
  if (type === "object" || schema.properties)
    return Object.fromEntries(Object.entries(schema.properties ?? {}).map(([k, v]) => [k, sample(v, root, depth + 1)]));
  if (type === "array") return [sample(schema.items ?? {}, root, depth + 1)];
  if (type === "integer" || type === "number") return schema.minimum ?? 1;
  if (type === "boolean") return true;
  return type === "null" ? null : "echo";
}

function answer(req) {
  const lastUser = req.messages.findLastIndex((m) => m.role === "user");
  const said = textOf(req.messages[lastUser]?.content);
  const results = req.messages.slice(lastUser + 1).filter((m) => m.role === "tool").map((m) => textOf(m.content));
  const tools = new Map((req.tools ?? []).map((t) => [t.function.name, t.function]));

  if (!results.length) {
    const toolCalls = [];
    for (const [, name, args = "{}"] of said.matchAll(/^\/(\S+)[ \t]*(\{.*\})?[ \t]*$/gm)) {
      if (!tools.has(name)) continue;
      try {
        toolCalls.push({ name, arguments: JSON.stringify(JSON.parse(args)) });
      } catch (error) {
        return { content: `[echo] Invalid JSON for /${name}: ${error.message}` };
      }
    }
    if (toolCalls.length) return { toolCalls };
  }

  const choice = req.tool_choice;
  // "required": LangChain appends the structured-output tool last
  const forced = choice?.function ? tools.get(choice.function.name)
    : ["required", "any"].includes(choice) ? [...tools.values()].at(-1) : undefined;
  if (forced) {
    const schema = forced.parameters ?? {};
    return { toolCalls: [{ name: forced.name, arguments: JSON.stringify(sample(schema, schema)) }] };
  }
  if (req.response_format?.type === "json_schema") {
    const schema = req.response_format.json_schema.schema ?? {};
    return { content: JSON.stringify(sample(schema, schema)) };
  }
  if (req.response_format?.type === "json_object") return { content: '{"echo": true}' };

  if (results.length)
    return { content: `[echo] Tool results:\n${results.map((r) => `- ${r.slice(0, MAX_ECHO)}`).join("\n")}` };
  const system = req.messages.filter((m) => ["system", "developer"].includes(m.role))
    .reduce((total, m) => total + textOf(m.content).length, 0);
  return {
    content: `[echo] You said: ${said.slice(0, MAX_ECHO)}\n\n` +
      `System prompt: ${system} characters. Messages received: ${req.messages.length}. ` +
      `Tools offered: ${[...tools.keys()].join(", ") || "none"}.`,
  };
}

/** Rough token counts (4 characters each), so that usage metrics are not empty. */
function withUsage(req) {
  const response = answer(req);
  const tokens = (value) => Math.floor(JSON.stringify(value).length / 4);
  const prompt_tokens = tokens([req.messages, req.tools ?? []]);
  const completion_tokens = tokens(response);
  return { ...response, usage: { prompt_tokens, completion_tokens, total_tokens: prompt_tokens + completion_tokens } };
}

export default (mock) => mock.on({ endpoint: "chat" }, withUsage, { latency: CHUNK_DELAY_MS });
