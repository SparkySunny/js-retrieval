#!/usr/bin/env node
// js-format 行 JSON worker: {request_id, cmd:"fmt"|"equiv"|"ping", ...} → 一行 JSON 应答。
// fmt=切分单元语法格式化(prettier); equiv=AST 等价判定(值级规范比较, 忽略位置/注释/raw)。
"use strict";
const readline = require("readline");
const babel = require("@babel/parser");
const prettier = require("prettier");

// 全开插件让两侧同解析器吃一切方言; 等价判定只要求对称, 不要求与索引器同形状
const BABEL_OPTS = {
  sourceType: "module",
  allowReturnOutsideFunction: true,
  allowAwaitOutsideFunction: true,
  allowSuperOutsideMethod: true,
  allowUndeclaredExports: true,
  plugins: ["jsx", "typescript"],
};

function parseUnit(code) {
  // 整程序优先; 匿名工厂等单表达式失败再 parseExpression 并断言全量消费
  try {
    return { mode: "program", ast: babel.parse(code, BABEL_OPTS) };
  } catch (e1) {
    let expr;
    try {
      expr = babel.parseExpression(code, BABEL_OPTS);
    } catch (e2) {
      throw new Error(`parse failed: ${e1.message} | ${e2.message}`);
    }
    const rest = code.slice(expr.end).trim();
    if (rest && rest !== ";") throw new Error(`trailing input after expression: ${rest.slice(0, 60)}`);
    return { mode: "expression", ast: expr };
  }
}

// 单表达式 Program 解包: 原文 fn() 与格式化文件 (fn); 才会同构; babel.parse 返回 File 须先剥
function normalize(node) {
  if (node.type === "File") node = node.program;
  if (node.type === "Program" && node.body.length === 1 && node.body[0].type === "ExpressionStatement") {
    return node.body[0].expression;
  }
  return node;
}

// 位置/注释/文本形态键全部跳过 — 只比语义结构; raw 跳过即引号风格/数字写法/转义差异豁免
const SKIP_KEYS = new Set([
  "start", "end", "loc", "range", "raw", "extra", "comments",
  "leadingComments", "trailingComments", "innerComments",
  "parenthesized", "parenStart", "startLine", "endLine", "line", "column", "filename", "errors",
]);

function show(value) {
  try { return JSON.stringify(value); } catch { return String(value); }
}

// 逻辑链展平: 压缩器右结合带括号 vs prettier 左结合扁平链 — &&/||/|/&/^ 可证明恒等
// (每个操作数恰求值一次、顺序不变、结果不变); +/* 浮点与拼接有真语义风险, 不在集合内
const CHAIN_OPS = new Set(["&&", "||", "|", "&", "^"]);

function canon(node) {
  if (Array.isArray(node)) return node.map(canon);
  if (!node || typeof node !== "object") return node;
  const type = node.type === "LogicalExpression" ? "logical" :
    (node.type === "BinaryExpression" && CHAIN_OPS.has(node.operator)) ? "binary" : null;
  if (type) {
    const parts = [];
    const collect = (n) => {
      const same = n && typeof n === "object" &&
        ((n.type === "LogicalExpression" && node.type === "LogicalExpression") ||
         (n.type === "BinaryExpression" && node.type === "BinaryExpression")) &&
        n.operator === node.operator;
      if (same) { collect(n.left); collect(n.right); } else { parts.push(canon(n)); }
    };
    collect(node.left); collect(node.right);
    return { type: "Chain", operator: node.operator, parts };
  }
  const out = {};
  for (const k of Object.keys(node)) out[k] = canon(node[k]);
  return out;
}

function diff(a, b, at) {
  if (a === b) return null;
  const ta = a === null ? "null" : typeof a;
  const tb = b === null ? "null" : typeof b;
  if (ta !== "object" || tb !== "object") return `${at}: ${show(a)} !== ${show(b)}`;
  if (Array.isArray(a) || Array.isArray(b)) {
    if (!Array.isArray(a) || !Array.isArray(b)) return `${at}: array kind differs`;
    if (a.length !== b.length) return `${at}: array length ${a.length} !== ${b.length}`;
    for (let i = 0; i < a.length; i++) {
      const d = diff(a[i], b[i], `${at}[${i}]`);
      if (d) return d;
    }
    return null;
  }
  // 正则字面量 value 是 RegExp 对象无结构身份, 只比 pattern/flags
  if (a.type === "RegExpLiteral" || b.type === "RegExpLiteral" || a.regex || b.regex) {
    const ra = a.regex || { pattern: a.pattern, flags: a.flags };
    const rb = b.regex || { pattern: b.pattern, flags: b.flags };
    if (a.type !== b.type || ra.pattern !== rb.pattern || ra.flags !== rb.flags) {
      return `${at}: regex /${ra.pattern}/${ra.flags} !== /${rb.pattern}/${rb.flags}`;
    }
    return null;
  }
  const ka = Object.keys(a).filter((k) => !SKIP_KEYS.has(k)).sort();
  const kb = Object.keys(b).filter((k) => !SKIP_KEYS.has(k)).sort();
  if (ka.join(",") !== kb.join(",")) return `${at}: keys [${ka}] !== [${kb}]`;
  for (const k of ka) {
    const d = diff(a[k], b[k], `${at}.${k}`);
    if (d) return d;
  }
  return null;
}

async function formatUnit(code, parserName) {
  const opts = { parser: parserName, printWidth: 100, tabWidth: 2, endOfLine: "lf" };
  try {
    const text = await prettier.format(code, opts);
    return { mode: "program", text: text.replace(/\s+$/, "\n") };
  } catch (e1) {
    // 匿名函数表达式不是合法 Program: 括号包裹格式化, 再按表达式区间还原成 "(expr);"
    const wrapped = "(" + code + ")";
    let text;
    try {
      text = await prettier.format(wrapped, opts);
    } catch (e2) {
      throw new Error(`prettier: ${e2.message || e1.message}`);
    }
    const ast = babel.parse(text, BABEL_OPTS);
    const body = ast.program.body;
    if (body.length !== 1 || body[0].type !== "ExpressionStatement") {
      throw new Error("wrapped output is not a single expression statement");
    }
    const expr = body[0].expression;
    return { mode: "expression", text: "(" + text.slice(expr.start, expr.end) + ");\n" };
  }
}

async function handle(request) {
  if (request.cmd === "ping") return { ok: true, worker: "js-format", node: process.version };
  if (request.cmd === "fmt") {
    const r = await formatUnit(request.code, request.parser || "babel");
    // 格式化即自检等价, 省一次协议往返; verify 阶段仍从落盘文件独立重判
    try {
      const da = parseUnit(request.code), db = parseUnit(r.text);
      const reason = diff(canon(normalize(da.ast)), canon(normalize(db.ast)), "$");
      return { ok: true, ...r, equiv_ok: reason === null, reason };
    } catch (error) {
      return { ok: true, ...r, equiv_ok: false, reason: `selfcheck: ${error.message}` };
    }
  }
  if (request.cmd === "equiv") {
    const da = parseUnit(request.a);
    const db = parseUnit(request.b);
    const reason = diff(canon(normalize(da.ast)), canon(normalize(db.ast)), "$");
    return { ok: true, equal: reason === null, reason };
  }
  return { ok: false, error: `unknown cmd: ${request.cmd}` };
}

const rl = readline.createInterface({ input: process.stdin, crlfDelay: Infinity });
rl.on("line", (line) => {
  // 解析失败也必须回一行应答, 否则 Python 侧按序配对会永久挂起
  let request = {};
  let job;
  try {
    request = JSON.parse(line.replace(/^﻿/, ""));
    job = handle(request);
  } catch (error) {
    job = Promise.resolve({ ok: false, error: `${error.name}: ${error.message}` });
  }
  // handle 是 async: 拒绝态不接 catch 就一行都不回, Python 侧按序配对会挂到看门狗。
  // 回 ok:false 让 fmt_cli 走 verbatim 兜底(那边本来就实现了这条分支)。
  job.then((r) => {
    process.stdout.write(JSON.stringify({ ...r, request_id: request.request_id ?? null }) + "\n");
  }).catch((error) => {
    process.stdout.write(JSON.stringify({
      ok: false, error: `${error.name}: ${error.message}`,
      request_id: request.request_id ?? null,
    }) + "\n");
  });
});
