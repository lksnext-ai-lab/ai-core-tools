// Starts aimock with the files of one lab, all optional:
// - aimock.json: the fake services (MCP tools, A2A agents...), in aimock's own format.
// - model.mjs: the few answers that JSON cannot express. They go before the fixtures: the first match wins.
// - fixtures/: the answers of the model.
import { existsSync } from "node:fs";
import { loadConfig, startFromConfig } from "/app/dist/index.js";

const services = existsSync("/lab/aimock.json") ? loadConfig("/lab/aimock.json") : {};
const { llmock } = await startFromConfig({ ...services, host: "0.0.0.0", port: 4010 });
// The agent card must carry the name that Mattin uses, not the address that aimock listens on.
llmock.mounts.find(({ path }) => path === "/a2a")?.handler.setBaseUrl(`http://lab-${process.env.LAB}:4010/a2a`);

if (existsSync("/lab/model.mjs")) (await import("/lab/model.mjs")).default(llmock);
if (existsSync("/lab/fixtures")) llmock.loadFixtureDir("/lab/fixtures");
console.log(`Lab "${process.env.LAB}" listening on port 4010`);
