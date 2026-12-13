#!/usr/bin/env node
"use strict";

const fs = require("node:fs");
const path = require("node:path");
const readline = require("node:readline");
const acorn = require("acorn");
const babel = require("@babel/parser");

function isNode(value) {
  return value && typeof value === "object" && typeof value.type === "string";
}

function walk(node, visit) {
  if (!isNode(node)) return;
  visit(node);
  for (const key of Object.keys(node)) {
    if (key === "loc" || key === "start" || key === "end" || key === "extra") continue;
    const value = node[key];
    if (Array.isArray(value)) {
      for (const child of value) if (isNode(child)) walk(child, visit);
    } else if (isNode(value)) {
      walk(value, visit);
    }
  }
}

function parseSource(source, filePath) {
  const ext = path.extname(filePath).toLowerCase();
  if (ext === ".ts" || ext === ".tsx") {
    const ast = babel.parse(source, {
      sourceType: "unambiguous",
      sourceFilename: filePath,
      plugins: ["typescript", "jsx", "decorators-legacy"],
      attachComment: true,
    });
    return { ast, comments: ast.comments || [], parser: "babel-typescript" };
  }

  const comments = [];
  const options = {
    ecmaVersion: "latest",
    allowHashBang: true,
    allowAwaitOutsideFunction: true,
    allowReturnOutsideFunction: true,
    locations: true,
    onComment: comments,
  };
  let ast;
  try {
    ast = acorn.parse(source, { ...options, sourceType: "module" });
  } catch (moduleError) {
    comments.length = 0;
    try {
      ast = acorn.parse(source, { ...options, sourceType: "script" });
    } catch {
      throw moduleError;
    }
  }
  return { ast, comments, parser: "acorn" };
}

function propName(node) {
  if (!node) return null;
  if (!node.computed && node.property && node.property.name) return String(node.property.name);
  if (node.property && (node.property.type === "Literal" || node.property.type === "StringLiteral")) {
    return String(node.property.value);
  }
  return null;
}

function literalValue(node) {
  if (!node) return null;
  if (node.type === "Literal" || node.type === "StringLiteral" || node.type === "NumericLiteral") return node.value;
  return null;
}

function propertyName(node) {
  if (!node) return null;
  const literal = literalValue(node.key || node.property);
  if (literal !== null && literal !== undefined) return String(literal);
  const named = (node.key || node.property) && (node.key || node.property).name;
  return named === undefined ? null : String(named);
}

function staticText(node, constants, depth = 0) {
  if (!node || depth > 8) return null;
  const literal = literalValue(node);
  if (typeof literal === "string") return literal;
  if (node.type === "Identifier" && constants.has(node.name)) return constants.get(node.name);
  if (node.type === "BinaryExpression" && node.operator === "+") {
    const left = staticText(node.left, constants, depth + 1);
    const right = staticText(node.right, constants, depth + 1);
    if (left !== null && right !== null) return left + right;
  }
  if (node.type === "TemplateLiteral") {
    let result = "";
    for (let index = 0; index < node.quasis.length; index += 1) {
      result += node.quasis[index].value.raw;
      if (index < node.expressions.length) {
        const expression = staticText(node.expressions[index], constants, depth + 1);
        result += expression === null ? "${}" : expression;
      }
    }
    return result;
  }
  return null;
}

function collectStaticConstants(ast) {
  const constants = new Map();
  for (let pass = 0; pass < 5; pass += 1) {
    walk(ast, (node) => {
      if (node.type !== "VariableDeclaration") return;
      for (const declaration of node.declarations || []) {
        if (!declaration.id || declaration.id.type !== "Identifier") continue;
        const value = staticText(declaration.init, constants);
        if (value !== null) constants.set(declaration.id.name, value);
      }
    });
  }
  return constants;
}

function objectProperties(node) {
  if (!node || node.type !== "ObjectExpression") return [];
  return (node.properties || []).filter((property) => property.type === "Property" || property.type === "ObjectProperty");
}

function objectProperty(node, names) {
  const wanted = new Set(names.map((name) => name.toLowerCase()));
  return objectProperties(node).find((property) => {
    const name = propertyName(property);
    return name && wanted.has(name.toLowerCase());
  }) || null;
}

function fieldNames(node, constants, depth = 0) {
  if (!node || depth > 5) return [];
  if (node.type === "ObjectExpression") {
    return objectProperties(node).map((property) => propertyName(property)).filter(Boolean);
  }
  if (node.type === "CallExpression" && node.callee && node.callee.type === "MemberExpression" &&
      propertyName(node.callee) === "stringify") {
    return fieldNames(node.arguments[0], constants, depth + 1);
  }
  if (node.type === "Identifier" && constants.has(`__object_fields__${node.name}`)) {
    return constants.get(`__object_fields__${node.name}`);
  }
  return [];
}

function staticObjectFields(ast, constants) {
  walk(ast, (node) => {
    if (node.type !== "VariableDeclaration") return;
    for (const declaration of node.declarations || []) {
      if (!declaration.id || declaration.id.type !== "Identifier") continue;
      const fields = fieldNames(declaration.init, constants);
      if (fields.length) constants.set(`__object_fields__${declaration.id.name}`, fields);
      const init = declaration.init;
      if (init && init.type === "CallExpression" && propertyName(init.callee) === "create") {
        const baseProperty = objectProperty(init.arguments[0], ["baseURL", "baseUrl", "origin"]);
        const base = baseProperty && staticText(baseProperty.value, constants);
        if (base) constants.set(`__http_base__${declaration.id.name}`, base);
      }
    }
  });
}

function endpointParts(rawUrl, rawBase) {
  if (!rawUrl && !rawBase) return { url: "", path: "", host: "", base_url: "" };
  let url = String(rawUrl || "");
  const base = String(rawBase || "");
  if (base && url && !/^https?:\/\//i.test(url)) {
    url = `${base.replace(/\/$/, "")}/${url.replace(/^\//, "")}`;
  } else if (!url && base) {
    url = base;
  }
  let pathName = url;
  let host = "";
  try {
    const parsed = new URL(url, "http://local.invalid");
    pathName = `${parsed.pathname || "/"}${parsed.search || ""}`;
    if (url.includes("${}")) pathName = pathName.replace(/\$%7B%7D/gi, "${}");
    host = parsed.hostname === "local.invalid" ? "" : parsed.host;
  } catch (_) {
    pathName = url;
  }
  if (pathName && !pathName.startsWith("/") && !pathName.startsWith("${}")) pathName = `/${pathName}`;
  return { url, path: pathName, host, base_url: base };
}

function pathLike(value) {
  return typeof value === "string" && (
    value.startsWith("/") || value.startsWith("http://") || value.startsWith("https://") ||
    value.includes("/") || value.includes("${}") || /\b(api|graphql|rpc|v\d+)\b/i.test(value)
  );
}

function apiCandidateFromCall(call, constants, source) {
  if (!call || call.type !== "CallExpression") return null;
  let method = "";
  let kind = "call";
  let rawUrl = "";
  let baseUrl = "";
  let config = null;
  const callee = call.callee;
  if (callee && callee.type === "MemberExpression" && callee.object.type === "Identifier") {
    baseUrl = constants.get(`__http_base__${callee.object.name}`) || "";
  }
  if (callee && callee.type === "MemberExpression") {
    const member = propertyName(callee);
    if (member && ["push", "replace", "go"].includes(member.toLowerCase())) return null;
    const verbs = new Set(["get", "post", "put", "patch", "delete", "head", "options"]);
    if (member && member.toLowerCase() === "create") return null;
    if (member && verbs.has(member.toLowerCase())) {
      method = member.toUpperCase();
      kind = "http-client";
      rawUrl = staticText(call.arguments[0], constants) || "";
      config = call.arguments[1] && call.arguments[1].type === "ObjectExpression" ? call.arguments[1] : null;
      if (config &&
          !objectProperty(config, ["params", "query", "queryParams", "data", "body", "payload", "json", "headers", "timeout", "signal", "baseURL", "baseUrl"])) config = null;
    } else if (member && member.toLowerCase() === "request") {
      kind = "http-request";
      config = call.arguments[0] && call.arguments[0].type === "ObjectExpression" ? call.arguments[0] : null;
      if (!config) rawUrl = staticText(call.arguments[0], constants) || "";
    }
  } else if (callee && callee.type === "Identifier") {
    const name = callee.name.toLowerCase();
    if (name === "fetch" || name === "ajax" || name === "request" || name === "httprequest" || name === "apirequest") {
      kind = name === "fetch" ? "fetch" : "request-function";
      rawUrl = staticText(call.arguments[0], constants) || "";
      config = call.arguments.find((argument) => argument && argument.type === "ObjectExpression") || null;
    }
  }
  if (!config && call.arguments[0] && call.arguments[0].type === "ObjectExpression") config = call.arguments[0];
  if (config) {
    const urlProperty = objectProperty(config, ["url", "uri", "endpoint", "path"]);
    const methodProperty = objectProperty(config, ["method", "httpMethod", "type"]);
    const baseProperty = objectProperty(config, ["baseURL", "baseUrl", "origin"]);
    if (!rawUrl && urlProperty) rawUrl = staticText(urlProperty.value, constants) || "";
    if (!method && methodProperty) method = (staticText(methodProperty.value, constants) || "").toUpperCase();
    if (baseProperty) baseUrl = staticText(baseProperty.value, constants) || "";
  }
  if (config && !rawUrl && (!method || !objectProperty(config, ["url", "uri", "endpoint", "path"]))) return null;
  const endpoint = endpointParts(rawUrl, baseUrl);
  if (!endpoint.path || !pathLike(endpoint.url || endpoint.path)) return null;
  const paramsProperty = config && objectProperty(config, ["params", "query", "queryParams"]);
  const bodyProperty = config && objectProperty(config, ["data", "body", "payload", "json"]);
  const directParams = !paramsProperty && kind === "http-client" && method === "GET" ? call.arguments[1] : null;
  const params = paramsProperty ? fieldNames(paramsProperty.value, constants) :
    (directParams ? fieldNames(directParams, constants) : []);
  const directBody = !config && kind === "http-client" && method !== "GET" ? call.arguments[1] : null;
  const bodyFields = bodyProperty ? fieldNames(bodyProperty.value, constants) :
    (directBody ? fieldNames(directBody, constants) : []);
  const evidence = source.slice(call.start, Math.min(call.end, call.start + 2400));
  const confidence = (method ? 0.35 : 0.15) + (endpoint.path ? 0.35 : 0) +
    (params.length || bodyFields.length ? 0.15 : 0) + (kind !== "call" ? 0.1 : 0);
  return {
    method,
    url: endpoint.url,
    path: endpoint.path,
    host: endpoint.host,
    base_url: endpoint.base_url,
    kind,
    params: [...new Set(params)],
    body_fields: [...new Set(bodyFields)],
    response_fields: [],
    confidence: Math.min(confidence, 0.99),
    start_offset_utf16: call.start,
    end_offset_utf16: call.end,
    evidence,
  };
}

function apiCandidatesFromUrlMaps(node, constants, source) {
  const candidates = [];
  walk(node, (item) => {
    if (item.type !== "ObjectExpression") return;
    const entries = [];
    for (const property of item.properties || []) {
      if (property.type !== "Property" && property.type !== "ObjectProperty") continue;
      const key = propertyName(property);
      const value = staticText(property.value, constants);
      if (!key || typeof value !== "string") continue;
      if (!(value.startsWith("/") || /^https?:\/\//i.test(value))) continue;
      entries.push({ key, value, property });
    }
    // 只收"批量键→路径"的映射表; 单属性对象噪音太大
    if (entries.length < 2) return;
    for (const entry of entries) {
      const endpoint = endpointParts(entry.value, "");
      if (!endpoint.path) continue;
      candidates.push({
        method: "",
        url: endpoint.url,
        path: endpoint.path,
        host: endpoint.host,
        base_url: "",
        kind: "url_map",
        params: [],
        body_fields: [],
        response_fields: [],
        confidence: 0.5,
        start_offset_utf16: entry.property.start,
        end_offset_utf16: entry.property.end,
        evidence: source.slice(Math.max(0, entry.property.start - 80), Math.min(source.length, entry.property.end + 80)),
      });
    }
  });
  return candidates;
}

function apiCandidates(node, constants, source) {
  const candidates = [];
  walk(node, (item) => {
    const candidate = apiCandidateFromCall(item, constants, source);
    if (candidate) candidates.push(candidate);
  });
  for (const candidate of apiCandidatesFromUrlMaps(node, constants, source)) {
    candidates.push(candidate);
  }
  return candidates;
}

function memberModuleIds(node) {
  if (!node || node.type !== "ArrayExpression") return [];
  return node.elements.map(literalValue).filter((value) => value !== null).map(String);
}

function webpackFactories(call) {
  if (!call.arguments || !call.arguments.length) return [];
  const payload = call.arguments[0];
  if (!payload || payload.type !== "ArrayExpression" || payload.elements.length < 2) return [];

  const chunkIds = memberModuleIds(payload.elements[0]);
  const table = payload.elements[1];
  const modules = [];

  if (table && table.type === "ObjectExpression") {
    for (const property of table.properties) {
      if (property.type !== "ObjectProperty" && property.type !== "Property") continue;
      const key = literalValue(property.key) ?? property.key.name;
      if (key === undefined || key === null) continue;
      modules.push({ id: String(key), factory: property.value });
    }
  } else if (table && table.type === "ArrayExpression") {
    table.elements.forEach((factory, index) => {
      if (factory) modules.push({ id: String(index), factory });
    });
  } else if (table && table.type === "CallExpression") {
    const callee = table.callee;
    const isConcat = callee && callee.type === "MemberExpression" && propName(callee) === "concat";
    const baseCall = isConcat ? callee.object : null;
    const base = baseCall && baseCall.type === "CallExpression" &&
      baseCall.callee && baseCall.callee.name === "Array"
      ? Number(literalValue(baseCall.arguments[0])) : 0;
    const arrayArg = isConcat ? table.arguments.find((arg) => arg.type === "ArrayExpression") : null;
    if (arrayArg) {
      arrayArg.elements.forEach((factory, index) => {
        if (factory) modules.push({ id: String(base + index), factory });
      });
    }
  }

  return modules.map((module) => ({ ...module, chunkIds }));
}

function moduleRefs(factory) {
  if (!factory || !factory.params || factory.params.length < 3) return [];
  const requireName = factory.params[2].name;
  if (!requireName) return [];
  const refs = new Set();
  walk(factory.body || factory, (node) => {
    if (node.type !== "CallExpression" || !node.callee || node.callee.type !== "Identifier" ||
        node.callee.name !== requireName || node.arguments.length !== 1) return;
    const value = literalValue(node.arguments[0]);
    if (typeof value === "number" || typeof value === "string") refs.add(String(value));
  });
  return [...refs].sort((a, b) => a.localeCompare(b, undefined, { numeric: true }));
}

function exportedNames(node) {
  const names = new Set();
  const exportsName = node.params && node.params[1] && node.params[1].name;
  const statements = (node.body && node.body.body) || [];
  for (const statement of statements) {
    if ((statement.type === "FunctionDeclaration" || statement.type === "ClassDeclaration") && statement.id) {
      names.add(statement.id.name);
    }
  }
  walk(node, (item) => {
    if (item.type === "AssignmentExpression" && item.left && item.left.type === "MemberExpression") {
      const key = propName(item.left);
      const object = item.left.object;
      if (object && object.type === "Identifier" && (object.name === "exports" || object.name === exportsName) && key) names.add(key);
      if (object && object.type === "MemberExpression" && object.object && object.object.name === "module" &&
          propName(object) === "exports" && key) names.add(key);
    }
    if (item.type === "CallExpression" && propName(item.callee) === "d" && item.arguments[1] &&
        item.arguments[1].type === "ObjectExpression") {
      for (const property of item.arguments[1].properties) {
        const key = literalValue(property.key) ?? property.key.name;
        if (key !== undefined && key !== null) names.add(String(key));
      }
    }
  });
  return [...names].sort();
}

function nearestComment(comments, nodeStart, source) {
  let previous = null;
  for (const comment of comments) {
    const end = comment.end;
    if (end > nodeStart) break;
    if (!source.slice(end, nodeStart).trim()) previous = comment;
  }
  if (!previous) return "";
  return previous.value || previous.text || "";
}

function makeChunk({ source, node, pathName, kind, symbol, moduleId, chunkIds, refs, apis, comments, parser }) {
  const code = source.slice(node.start, node.end);
  const line = (node.loc && node.loc.start && node.loc.start.line) || 1;
  const endLine = (node.loc && node.loc.end && node.loc.end.line) || line;
  const doc = nearestComment(comments, node.start, source).slice(0, 12000);
  const displayName = symbol || (moduleId !== undefined ? `module ${moduleId}` : kind);
  const searchText = [pathName, kind, displayName, moduleId, (chunkIds || []).join(" "), doc, code].filter(Boolean).join("\n");
  return {
    path: pathName,
    kind,
    symbol: symbol || "",
    module_id: moduleId === undefined ? "" : String(moduleId),
    chunk_ids: chunkIds || [],
    start_line: line,
    end_line: endLine,
    start_offset_utf16: node.start,
    end_offset_utf16: node.end,
    parser,
    doc,
    refs: refs || [],
    apis: apis || [],
    code,
    search_text: searchText,
  };
}

function topLevelChunks(ast, options) {
  const { source, pathName, comments, parser, constants } = options;
  const chunks = [];
  for (const statement of (ast.program || ast).body || []) {
    let node = statement;
    if ((node.type === "ExportNamedDeclaration" || node.type === "ExportDefaultDeclaration") && node.declaration) {
      node = node.declaration;
    }
    if (node.type === "FunctionDeclaration" || node.type === "FunctionExpression" ||
        node.type === "ArrowFunctionExpression" || node.type === "ClassDeclaration" || node.type === "ClassExpression") {
      const symbol = node.id ? node.id.name : "default";
      chunks.push(makeChunk({ source, node: statement, pathName, kind: node.type.startsWith("Class") ? "class" : "function", symbol,
        apis: apiCandidates(statement, constants, source), comments, parser }));
      continue;
    }
    if (node.type === "VariableDeclaration") {
      const names = node.declarations.map((decl) => decl.id && (decl.id.name || (decl.id.type === "ObjectPattern" ? "destructured" : "pattern"))).filter(Boolean);
      const kinds = node.declarations.map((decl) => {
        const init = decl.init;
        if (!init) return "constant";
        if (init.type === "ArrowFunctionExpression" || init.type === "FunctionExpression") return "function";
        if (init.type === "ClassExpression") return "class";
        if (init.type === "ObjectExpression") return "object";
        return "constant";
      });
      chunks.push(makeChunk({ source, node: statement, pathName, kind: [...new Set(kinds)].join("+"), symbol: names.join(","),
        apis: apiCandidates(statement, constants, source), comments, parser }));
      continue;
    }
    if (node.type === "TSInterfaceDeclaration" || node.type === "TSTypeAliasDeclaration" || node.type === "EnumDeclaration") {
      chunks.push(makeChunk({ source, node, pathName, kind: "type", symbol: node.id && node.id.name,
        apis: apiCandidates(node, constants, source), comments, parser }));
      continue;
    }
    if (node.type !== "EmptyStatement") {
      // 顶层其余语句(IIFE/表达式/控制流)整条兜底: 页面脚本主体都在这, 漏发即 grep 盲区
      chunks.push(makeChunk({ source, node: statement, pathName, kind: "statement", symbol: "",
        apis: apiCandidates(statement, constants, source), comments, parser }));
    }
  }
  return chunks;
}

function extractFile(filePath) {
  const source = fs.readFileSync(filePath, "utf8");
  const pathName = path.resolve(filePath);
  let parsed;
  try {
    parsed = parseSource(source, filePath);
  } catch (error) {
    return { path: pathName, parser: path.extname(filePath).toLowerCase() === ".ts" ? "babel-typescript" : "acorn", parse_error: `${error.name}: ${error.message}`, chunks: [] };
  }
  const constants = collectStaticConstants(parsed.ast);
  staticObjectFields(parsed.ast, constants);

  const moduleCalls = [];
  walk(parsed.ast, (node) => {
    if (node.type !== "CallExpression" || !node.callee || node.callee.type !== "MemberExpression" || propName(node.callee) !== "push") return;
    const modules = webpackFactories(node);
    if (modules.length) moduleCalls.push(...modules);
  });

  let chunks = moduleCalls.map((module) => {
    const factory = module.factory;
    return makeChunk({
      source,
      node: factory,
      pathName,
      kind: "webpack-module",
      symbol: exportedNames(factory).join(","),
      moduleId: module.id,
      chunkIds: module.chunkIds,
      refs: moduleRefs(factory),
      apis: apiCandidates(factory, constants, source),
      comments: parsed.comments,
      parser: parsed.parser,
    });
  });
  if (!chunks.length) chunks = topLevelChunks(parsed.ast, { source, pathName, comments: parsed.comments, parser: parsed.parser, constants });
  if (!chunks.length && source.trim()) {
    const node = parsed.ast.program || parsed.ast;
    chunks = [makeChunk({ source, node, pathName, kind: "file", symbol: path.basename(filePath),
      apis: apiCandidates(node, constants, source), comments: parsed.comments, parser: parsed.parser })];
  }
  return { path: pathName, parser: parsed.parser, parse_error: "", chunks };
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  let request = {};
  try {
    request = JSON.parse(line);
    const result = extractFile(request.path);
    result.request_id = request.request_id;
    process.stdout.write(JSON.stringify(result) + "\n");
  } catch (error) {
    process.stdout.write(JSON.stringify({ request_id: request.request_id ?? null, path: request.path || "", parser: "unknown", parse_error: `${error.name}: ${error.message}`, chunks: [] }) + "\n");
  }
});
