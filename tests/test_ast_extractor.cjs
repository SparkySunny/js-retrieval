"use strict";

const assert = require("node:assert/strict");
const fs = require("node:fs");
const os = require("node:os");
const { spawnSync } = require("node:child_process");
const path = require("node:path");

const extractor = path.resolve(__dirname, "../extractor/ast_extract.cjs");
const fixtureDir = fs.mkdtempSync(path.join(os.tmpdir(), "js-retrieval-"));

function extract(file, source) {
  const filePath = path.join(fixtureDir, file);
  fs.writeFileSync(filePath, source);
  const result = spawnSync("node", [extractor], {
    input: JSON.stringify({ request_id: 1, path: filePath }) + "\n",
    encoding: "utf8",
  });
  assert.equal(result.status, 0, result.stderr);
  return JSON.parse(result.stdout.trim());
}

const unicodeWebpack = "(self.webpackChunk=self.webpackChunk||[]).push([[57,56],{835:function(t,e,n){n.d(e,{constToken:()=>r});var r=function(){return '设备指纹'},x=n(42)}}]);";
const first = extract("fixture.js", unicodeWebpack);
assert.equal(first.parse_error, "");
assert.equal(first.chunks.length, 1);
assert.equal(first.chunks[0].module_id, "835");
assert.equal(first.chunks[0].symbol, "constToken");
assert.deepEqual(first.chunks[0].chunk_ids, ["57", "56"]);
assert.deepEqual(first.chunks[0].refs, ["42"]);
assert.equal(unicodeWebpack.slice(first.chunks[0].start_offset_utf16, first.chunks[0].end_offset_utf16), first.chunks[0].code);


const apiSource = "const apiBase='https://api.example.test/v1'; const client=axios.create({baseURL:apiBase}); " +
  "const getOrders=()=>client.get('/orders',{params:{page:1,status:'open'}}); " +
  "const saveOrder=()=>client.post('/orders',{skuId:1,quantity:2}); " +
  "const submitOrder=()=>fetch('/orders',{method:'POST',body:JSON.stringify({skuId:1,quantity:2})});";
const apiFile = extract("api.js", apiSource);
const apis = apiFile.chunks.flatMap((chunk) => chunk.apis);
assert.equal(apiFile.parse_error, "");
assert.equal(apis.length, 3);
assert.equal(apis[0].url, "https://api.example.test/v1/orders");
assert.deepEqual(apis[0].params, ["page", "status"]);
assert.equal(apis[1].method, "POST");
assert.deepEqual(apis[1].body_fields, ["skuId", "quantity"]);
assert.deepEqual(apis[2].body_fields, ["skuId", "quantity"]);
const dynamicApi = extract("dynamic.js", "const getUser=(id)=>axios.get(`/users/${id}`);");
const dynamicCandidate = dynamicApi.chunks.flatMap((chunk) => chunk.apis)[0];
assert.equal(dynamicApi.parse_error, "");
assert.equal(dynamicCandidate.path, "/users/${}");
const sparse = extract("sparse.js", "(self.webpackChunk=self.webpackChunk||[]).push([[1],Array(10).concat([,function(a,b,r){r(7)}])]);");
assert.equal(sparse.parse_error, "");
assert.deepEqual(sparse.chunks.map((chunk) => chunk.module_id), ["11"]);

const typed = extract("source.ts", "export function sessionKey(user: string): string { return user + '会话'; }\n");
assert.equal(typed.parse_error, "");
assert.equal(typed.chunks[0].parser, "babel-typescript");
assert.match(typed.chunks[0].code, /function sessionKey/);

process.stdout.write("AST extractor tests passed\n");
fs.rmSync(fixtureDir, { recursive: true, force: true });
