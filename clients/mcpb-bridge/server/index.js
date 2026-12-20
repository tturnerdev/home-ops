// Entry point of the Claude Desktop extension: connects Desktop's stdio to one
// MCP server behind the home MCP gateway (kubernetes/apps/mcp), by running the
// mcp-remote proxy vendored in this bundle in this same process.
//
// The manifest sets two variables:
//   MCP_SERVER_URL   the server's Streamable HTTP endpoint, set at build time
//   MCP_GATEWAY_KEY  this device's gateway key, from the extension's settings
//
// The key reaches mcp-remote through the environment only: its --header
// argument names a variable (mcp-remote expands ${...} from the environment),
// so the key is never on a command line.

import { readFileSync } from "node:fs";
import { dirname, join } from "node:path";
import { fileURLToPath, pathToFileURL } from "node:url";

const URL_ENV = "MCP_SERVER_URL";
const KEY_ENV = "MCP_GATEWAY_KEY";
const HEADER_ENV = "MCP_GATEWAY_AUTHORIZATION";

function fail(message) {
  process.stderr.write(`mcpb-bridge: ${message}\n`);
  process.exit(1);
}

// Claude Desktop leaves "${user_config.<key>}" in place when a setting has no value
function setting(name) {
  const value = (process.env[name] ?? "").trim();
  return value === "" || /^\$\{[^}]*\}$/.test(value) ? undefined : value;
}

const url = setting(URL_ENV);
if (url === undefined) {
  fail(`${URL_ENV} is not set; rebuild this extension with 'task mcp:mcpb'`);
}
let parsed;
try {
  parsed = new URL(url);
} catch {
  fail(`${URL_ENV} is not a URL; rebuild this extension with 'task mcp:mcpb'`);
}
if (parsed.protocol !== "https:") {
  fail(`${URL_ENV} must be an https:// URL; rebuild this extension with 'task mcp:mcpb'`);
}

const key = setting(KEY_ENV);
if (key === undefined) {
  fail("no gateway key: enter this device's key in Claude Desktop, under Settings > Extensions > this extension > Configure");
}
if (/[\s\p{Cc}]/u.test(key)) {
  fail("the gateway key contains spaces or control characters; paste it again under Settings > Extensions > this extension > Configure");
}
process.env[HEADER_ENV] = `Bearer ${key}`;
delete process.env[KEY_ENV];

// mcp-remote's command is its package's "bin" entry, an ES module that reads
// process.argv when it loads
const packageDir = join(dirname(fileURLToPath(import.meta.url)), "..", "node_modules", "mcp-remote");
let proxy;
try {
  const { bin } = JSON.parse(readFileSync(join(packageDir, "package.json"), "utf8"));
  proxy = join(packageDir, typeof bin === "string" ? bin : bin["mcp-remote"]);
} catch (error) {
  fail(`mcp-remote is missing from this extension (${error.message}); rebuild it with 'task mcp:mcpb'`);
}

process.argv = [
  process.argv[0],
  proxy,
  url,
  "--transport",
  "http-only",
  "--no-oauth",
  "--header",
  "Authorization:${" + HEADER_ENV + "}",
];
await import(pathToFileURL(proxy).href);
