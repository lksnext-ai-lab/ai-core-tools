// aimock as a library: labs with fixed answers live in labs/*/fixtures.json, labs with dynamic ones in labs/*/model.mjs.
import { existsSync, readdirSync } from "node:fs";
import { LLMock, MCPMock } from "/app/dist/index.js";

const LABS = "/labs/labs";
const DEFAULT_LAB = "echo";
const mock = new LLMock({ host: "0.0.0.0", port: 4010 });

// The first match wins, so the default lab, which matches any model, goes last.
const labs = readdirSync(LABS).filter((lab) => lab !== DEFAULT_LAB);
for (const lab of [...labs, DEFAULT_LAB]) {
  if (existsSync(`${LABS}/${lab}/fixtures.json`)) mock.loadFixtureFile(`${LABS}/${lab}/fixtures.json`);
  if (existsSync(`${LABS}/${lab}/model.mjs`)) (await import(`${LABS}/${lab}/model.mjs`)).default(mock);
}

const mcp = new MCPMock({ serverInfo: { name: "agent-labs", version: "1.0.0" } });
mcp.addTool({
  name: "refund",
  description: "Refunds an order",
  inputSchema: { type: "object", properties: { order: { type: "string" } }, required: ["order"] },
});
mcp.onToolCall("refund", ({ order }) => `REFUND-OK order ${order}`);
mock.mount("/mcp", mcp);

await mock.start();
console.log("Agent labs listening on port 4010");
