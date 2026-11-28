# SPDX-License-Identifier: Apache-2.0
"""TypeScript analysis for Atlas dynamic workflows.

The model writes TypeScript; this module recovers the rigor the runtime needs
from it:

* **sites** — every facade call, with an id derived from the script file name and
  the call's byte offset. The id is stable across runs and independent of the
  order in which other calls appear; an instance is ``siteId@ordinal``.
* **schemas** — every ``ask<T>`` result type is synthesized into a JSON Schema
  by walking the compiler's structural type view. Simple shapes (string, number,
  boolean, arrays, plain objects, literal unions) are expressible; anything else
  fails closed with ``unsupported_type`` so a subagent is never asked for a
  shape Atlas cannot validate.
* **diagnostics** — the compiler's own diagnostics, mapped back to the authored
  script's line and column (the script is compiled inside an async function, so
  line numbers shift by one).

The analyzer itself is a Node script run in a temporary directory. It loads the
TypeScript compiler API from the checkout's own ``node_modules`` through
``createRequire``; nothing is downloaded, and the child never touches the
workspace. The Python side only reads its JSON output, with the same wall-clock
and output caps as the compiler process.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from .ts_facade import (
    DEFAULT_COMPILE_TIMEOUT_S,
    MAX_SCRIPT_BYTES,
    MAX_TSC_OUTPUT_BYTES,
    PRELUDE,
    TsToolchain,
    TsUnavailable,
    _hardened_env,
    find_toolchain,
    run_capped_process,
    supports_compiler_api,
    write_check_project,
)

__all__ = [
    "TsAnalysis",
    "analyze_typescript",
    "looks_like_typescript",
    "strip_typescript_markers",
]

#: Node analyzer source. Kept as one string so the bundled/desktop build has no
#: hidden asset to ship; the contract with the Python side is the request object
#: and the one JSON line it prints.
_ANALYZER_JS = r'''
"use strict";
const fs = require("node:fs");
const path = require("node:path");
const { createRequire } = require("node:module");

function write(payload) {
  process.stdout.write(JSON.stringify(payload) + "\n");
}

function fail(code, message) {
  write({
    ok: false,
    sites: [],
    schemas: {},
    diagnostics: [],
    errors: [{ code: code, message: String(message || code) }],
    phases: [],
    logs: [],
  });
  process.exit(0);
}

class SchemaRejection extends Error {
  constructor(reason, where) {
    super(reason);
    this.where = where || "$";
  }
}

function lineColumn(text, position) {
  const bounded = Math.max(0, Math.min(Number(position) || 0, text.length));
  let line = 1;
  let last = 0;
  for (let index = 0; index < bounded; index += 1) {
    if (text.charCodeAt(index) === 10) {
      line += 1;
      last = index + 1;
    }
  }
  return { line: line, column: bounded - last + 1 };
}

function main() {
  const request = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
  const moduleRoot = request.moduleRoot;
  const sourceText = String(request.sourceText || "");
  const preludeChars = Number(request.preludeChars || 0);
  const preludeLines = Number(request.preludeLines || 1);
  const facadePath = path.resolve(String(request.facadePath)).replace(/\\/g, "/").toLowerCase();
  const sourceFile = String(request.sourceFile);
  const tsconfig = String(request.tsconfig);

  let sync;
  let ast;
  try {
    const req = createRequire(path.join(moduleRoot, "package.json"));
    sync = req("typescript/unstable/sync");
    ast = req("typescript/unstable/ast");
  } catch (error) {
    fail(
      "typescript_api_unavailable",
      "the installed TypeScript does not expose the compiler API at " +
        "typescript/unstable/sync: " + String((error && error.message) || error)
    );
  }
  if (!sync || typeof sync.API !== "function") {
    fail("typescript_api_unavailable", "the installed TypeScript has no API class");
  }

  const SyntaxKind = ast.SyntaxKind;
  const TypeFlags = sync.TypeFlags;
  const SymbolFlags = sync.SymbolFlags;
  const api = new sync.API();
  let snapshot;
  let project;
  let program;
  let sf;
  let checker;

  try {
    snapshot = api.updateSnapshot({ openProjects: [tsconfig] });
    project = snapshot.getProject(tsconfig) || snapshot.getDefaultProjectForFile(sourceFile);
    if (!project) {
      fail("project_unavailable", "TypeScript did not return the workflow project");
    }
    program = project.program;
    sf = program.getSourceFile(sourceFile);
    if (!sf) {
      fail("source_unavailable", "TypeScript did not load the workflow source");
    }
    checker = project.checker;
  } catch (error) {
    fail(
      "typescript_api_failed",
      String((error && error.stack) || (error && error.message) || error)
    );
  }

  const sourceEnd = preludeChars + sourceText.length;
  const sourceLineCount = Math.max(1, sourceText.split("\n").length);

  function inSource(node) {
    if (!node) return false;
    try {
      const start = node.getStart(sf);
      return start >= preludeChars && node.end <= sourceEnd;
    } catch (error) {
      return false;
    }
  }

  function originalPosition(node) {
    const start = node.getStart(sf);
    return {
      offset: Math.max(0, start - preludeChars),
      end: Math.max(0, node.end - preludeChars),
    };
  }

  function diagnosticToJson(diagnostic) {
    const fileName = String(diagnostic.fileName || "");
    const base = path.basename(fileName).toLowerCase();
    let mapped;
    if (base === "workflow.ts") {
      if (diagnostic.pos < preludeChars) {
        mapped = { line: 1, column: 1 };
      } else if (diagnostic.pos > sourceEnd) {
        mapped = lineColumn(sourceText, sourceText.length);
        mapped.line = Math.min(sourceLineCount, mapped.line);
      } else {
        mapped = lineColumn(sourceText, diagnostic.pos - preludeChars);
      }
    } else {
      const wrapped = sf.text || "";
      mapped = lineColumn(wrapped, diagnostic.pos);
      if (base === "tsconfig.json") {
        mapped.line = Math.max(1, Number(diagnostic.pos) || 1);
      }
    }
    return {
      severity: diagnostic.category === 0 ? "warning" : "error",
      code: Number(diagnostic.code),
      line: mapped.line,
      column: mapped.column,
      message: String(diagnostic.text || ""),
      file: path.basename(fileName) || "workflow.ts",
    };
  }

  function collectDiagnostics() {
    const rows = [];
    for (const getter of ["getSyntacticDiagnostics", "getBindDiagnostics", "getSemanticDiagnostics"]) {
      try {
        const diagnostics = program[getter](sourceFile) || [];
        for (const diagnostic of diagnostics) rows.push(diagnosticToJson(diagnostic));
      } catch (error) {
        // The compiler API treats some requests as fatal (e.g. an invalid
        // snapshot). Surface it rather than silently passing the script.
        rows.push({
          severity: "error",
          code: "analyzer",
          line: 1,
          column: 1,
          message: getter + " failed: " + String((error && error.message) || error),
          file: "workflow.ts",
        });
      }
    }
    const seen = new Set();
    return rows.filter((row) => {
      const key = [row.code, row.line, row.column, row.message].join("\u0000");
      if (seen.has(key)) return false;
      seen.add(key);
      return true;
    });
  }

  function isFacadeSymbol(symbol) {
    if (!symbol || !symbol.declarations) return false;
    return symbol.declarations.some((handle) => {
      try {
        const declared = String(handle.path || "").replace(/\\/g, "/").toLowerCase();
        return declared === facadePath;
      } catch (error) {
        return false;
      }
    });
  }

  function symbolAt(node) {
    try {
      return checker.getSymbolAtLocation(node);
    } catch (error) {
      return undefined;
    }
  }

  function memberPath(expression) {
    const parts = [];
    let current = expression;
    while (current && current.kind === SyntaxKind.PropertyAccessExpression) {
      parts.unshift(current.name.text);
      current = current.expression;
    }
    if (current && current.kind === SyntaxKind.Identifier) {
      parts.unshift(current.text);
      return parts;
    }
    return null;
  }

  function literalString(node) {
    if (!node) return null;
    if (node.kind === SyntaxKind.StringLiteral || node.kind === SyntaxKind.NoSubstitutionTemplateLiteral) {
      return String(node.text);
    }
    return null;
  }

  function typeText(node) {
    if (!node) return null;
    try {
      return sf.text.slice(node.getStart(sf), node.end).trim();
    } catch (error) {
      return null;
    }
  }

  function primitiveBase(type) {
    if (!type) return null;
    const flags = type.flags;
    if (flags & TypeFlags.String || flags & TypeFlags.StringLiteral) return "string";
    if (flags & TypeFlags.Number || flags & TypeFlags.NumberLiteral) return "number";
    if (flags & TypeFlags.Boolean || flags & TypeFlags.BooleanLiteral) return "boolean";
    return null;
  }

  function isFunctionType(type) {
    if (!type) return true;
    const rendered = checker.typeToString(type);
    if (rendered.indexOf("=>") >= 0) {
      const properties = type.isObjectType() ? checker.getPropertiesOfType(type) : [];
      if (!properties || properties.length === 0) return true;
    }
    return false;
  }

  function emitUnion(type, where, options) {
    let constituents = type.getTypes().slice();
    if (options && options.ignoreUndefined) {
      constituents = constituents.filter((item) => !(item.flags & TypeFlags.Undefined));
    }
    if (constituents.length === 0) {
      throw new SchemaRejection("union has no concrete member", where);
    }
    if (constituents.length === 1) {
      return emitSchema(constituents[0], where, options);
    }
    if (constituents.some((item) => item.flags & TypeFlags.Null || item.flags & TypeFlags.Undefined)) {
      throw new SchemaRejection("null/undefined in a union", where);
    }
    const strings = constituents.filter((item) => item.flags & TypeFlags.StringLiteral);
    if (strings.length === constituents.length) {
      return { type: "string", enum: strings.map((item) => item.value) };
    }
    const numbers = constituents.filter((item) => item.flags & TypeFlags.NumberLiteral);
    if (numbers.length === constituents.length) {
      for (const item of numbers) {
        if (!Number.isFinite(item.value)) {
          throw new SchemaRejection("non-finite numeric literal", where);
        }
      }
      return { type: "number", enum: numbers.map((item) => item.value) };
    }
    const booleans = constituents.filter((item) => item.flags & TypeFlags.BooleanLiteral);
    if (booleans.length === constituents.length) {
      return { type: "boolean" };
    }
    const base = primitiveBase(constituents[0]);
    if (base && constituents.every((item) => primitiveBase(item) === base)) {
      return { type: base };
    }
    throw new SchemaRejection("union of " + checker.typeToString(type), where);
  }

  function emitObject(type, where) {
    let indexInfos = [];
    try {
      indexInfos = checker.getIndexInfosOfType(type) || [];
    } catch (error) {
      throw new SchemaRejection("unreadable object type", where);
    }
    if (indexInfos.length > 0) {
      throw new SchemaRejection("index signatures / Record types", where);
    }
    if (type.isClassOrInterface && type.isClassOrInterface() && type.objectFlags & sync.ObjectFlags.Class) {
      throw new SchemaRejection("class instance", where);
    }
    const properties = checker.getPropertiesOfType(type) || [];
    if (properties.length === 0) {
      return { type: "object", additionalProperties: false };
    }
    const schema = { type: "object", properties: {}, required: [], additionalProperties: false };
    for (const property of properties) {
      const name = String(property.name || "");
      if (!name) {
        throw new SchemaRejection("empty property name", where);
      }
      if (name.indexOf("__@") === 0) {
        throw new SchemaRejection("symbol-keyed property", where);
      }
      const optional = Boolean(property.flags & SymbolFlags.Optional);
      let propertyType;
      try {
        propertyType = checker.getTypeOfSymbol(property);
      } catch (error) {
        throw new SchemaRejection("unreadable property " + name, where);
      }
      if (isFunctionType(propertyType)) {
        throw new SchemaRejection("function-valued property " + name, where + "." + name);
      }
      schema.properties[name] = emitSchema(
        propertyType,
        where + "." + name,
        optional ? { ignoreUndefined: true } : undefined
      );
      if (!optional) schema.required.push(name);
    }
    if (schema.required.length === 0) delete schema.required;
    return schema;
  }

  function emitSchema(type, where, options) {
    if (!type) throw new SchemaRejection("type is not available", where);
    if (type.isErrorType && type.isErrorType()) {
      throw new SchemaRejection("unresolved type", where);
    }
    if (type.isUnionType && type.isUnionType()) {
      return emitUnion(type, where, options);
    }
    if (type.isIntersectionType && type.isIntersectionType()) {
      throw new SchemaRejection("intersection type", where);
    }
    if (type.isTypeParameter && type.isTypeParameter()) {
      throw new SchemaRejection("type parameter", where);
    }
    const flags = type.flags;
    if (flags & TypeFlags.StringLiteral) {
      return { type: "string", enum: [type.value] };
    }
    if (flags & TypeFlags.NumberLiteral) {
      if (!Number.isFinite(type.value)) throw new SchemaRejection("non-finite numeric literal", where);
      return { type: "number", enum: [type.value] };
    }
    if (flags & TypeFlags.BooleanLiteral) {
      return { type: "boolean", enum: [type.value] };
    }
    if (flags & TypeFlags.String) return { type: "string" };
    if (flags & TypeFlags.Number) return { type: "number" };
    if (flags & TypeFlags.Boolean) return { type: "boolean" };
    if (flags & (TypeFlags.Any | TypeFlags.Unknown)) {
      throw new SchemaRejection("any/unknown", where);
    }
    if (flags & (TypeFlags.Null | TypeFlags.Undefined | TypeFlags.Void | TypeFlags.Never)) {
      throw new SchemaRejection("null/undefined/void/never", where);
    }
    if (flags & (TypeFlags.BigInt | TypeFlags.ESSymbol)) {
      throw new SchemaRejection("bigint/symbol", where);
    }
    if (isFunctionType(type)) {
      throw new SchemaRejection("function type", where);
    }
    let tuple = false;
    try {
      tuple = checker.isTupleType(type);
    } catch (error) {
      tuple = false;
    }
    if (tuple) throw new SchemaRejection("tuple type", where);
    let array = false;
    try {
      array = checker.isArrayType(type);
    } catch (error) {
      array = false;
    }
    if (array) {
      let args = [];
      try {
        args = checker.getTypeArguments(type);
      } catch (error) {
        throw new SchemaRejection("unreadable array element type", where);
      }
      if (!args || args.length !== 1) {
        throw new SchemaRejection("array without one element type", where);
      }
      return { type: "array", items: emitSchema(args[0], where + "[]", options) };
    }
    if (type.isObjectType && type.isObjectType()) {
      return emitObject(type, where);
    }
    throw new SchemaRejection("unsupported " + checker.typeToString(type), where);
  }

  const diagnostics = collectDiagnostics();
  const errors = [];
  const sites = [];
  const phases = [];
  const logs = [];
  const seenErrors = new Set();

  function addError(code, message, offset) {
    const location = lineColumn(sourceText, offset);
    const key = [code, location.line, location.column, message].join("\u0000");
    if (seenErrors.has(key)) return;
    seenErrors.add(key);
    errors.push({
      code: code,
      message: message,
      line: location.line,
      column: location.column,
      siteId: null,
    });
  }

  function classifyCall(node) {
    const expression = node.expression;
    if (!expression) return null;
    const start = node.getStart(sf);
    if (start < preludeChars || node.end > sourceEnd) return null;

    if (expression.kind === SyntaxKind.Identifier) {
      const symbol = symbolAt(expression);
      if (!isFacadeSymbol(symbol)) return null;
      const name = String(expression.text);
      if (name === "agent") return { kind: "actor", name: name, path: [name] };
      if (name === "report" || name === "phase" || name === "log") {
        return { kind: name, name: name, path: [name] };
      }
      return null;
    }

    if (expression.kind === SyntaxKind.PropertyAccessExpression) {
      const finalName = String(expression.name.text);
      const symbol = symbolAt(expression.name);
      if (!isFacadeSymbol(symbol)) return null;
      const parts = memberPath(expression);
      if (!parts || parts.length < 2) return null;
      if (finalName === "ask") return { kind: "ask", name: "ask", path: parts };
      if (parts[0] === "files" && parts.length === 2) {
        if (parts[1] === "write") return { kind: "world-write", name: "files.write", path: parts };
        return { kind: "world-read", name: "files." + parts[1], path: parts };
      }
      if (parts[0] === "git" && parts.length === 2) {
        return { kind: "world-read", name: "git." + parts[1], path: parts };
      }
      if (parts[0] === "world" && parts[1] === "run") {
        return { kind: "world-read", name: "world.run", path: parts };
      }
      if (parts[0] === "artifact" && parts.length === 2) {
        return { kind: "artifact", name: "artifact." + parts[1], path: parts };
      }
      return null;
    }
    return null;
  }

  function visit(node) {
    if (!node || typeof node.kind !== "number") return;
    if (inSource(node)) {
      const offset = node.getStart(sf) - preludeChars;
      if (node.kind === SyntaxKind.ImportDeclaration ||
          node.kind === SyntaxKind.ExportDeclaration ||
          node.kind === SyntaxKind.ImportEqualsDeclaration ||
          node.kind === SyntaxKind.ExportAssignment) {
        addError(
          "illegal_capability",
          "imports and exports are not allowed in a workflow script; a script is one standalone program",
          offset
        );
      }
      if (node.kind === SyntaxKind.Identifier) {
        const name = String(node.text || "");
        if (name.indexOf("__atlas_") === 0) {
          addError("reserved_name", "the __atlas_ prefix is reserved by the workflow runtime", offset);
        } else if (name === "require") {
          const parent = node.parent;
          const isPropertyName = Boolean(parent) && (
            (parent.kind === SyntaxKind.PropertyAssignment && parent.name === node) ||
            (parent.kind === SyntaxKind.PropertyAccessExpression && parent.name === node) ||
            (parent.kind === SyntaxKind.PropertyDeclaration && parent.name === node) ||
            (parent.kind === SyntaxKind.MethodDeclaration && parent.name === node)
          );
          if (!isPropertyName) {
            addError(
              "illegal_capability",
              "require() is not available in a workflow script; the runtime exposes only the facade",
              offset
            );
          }
        } else if (name === "eval" || name === "Function") {
          const parent = node.parent;
          if (parent && (parent.kind === SyntaxKind.CallExpression || parent.kind === SyntaxKind.NewExpression) &&
              parent.expression && parent.expression.kind === SyntaxKind.Identifier &&
              parent.expression.text === name) {
            addError(
              "illegal_capability",
              name + "() is not available in a workflow script; code generation is disabled",
              offset
            );
          }
        }
      }
    }

    if (node.kind === SyntaxKind.CallExpression) {
      const classified = classifyCall(node);
      if (classified) {
        const position = originalPosition(node);
        const site = {
          id: "workflow.ts:" + position.offset,
          kind: classified.kind,
          name: classified.name,
          start: position.offset,
          end: position.end,
          line: lineColumn(sourceText, position.offset).line,
          column: lineColumn(sourceText, position.offset).column,
          ordinal: 0,
        };
        const firstArgument = node.arguments && node.arguments.length > 0 ? node.arguments[0] : null;
        const literal = literalString(firstArgument);
        if (classified.kind === "actor") {
          site.agentName = literal;
          site.label = literal ? "agent " + literal : "agent";
        } else if (classified.kind === "ask") {
          site.prompt = literal;
          site.label = literal ? "ask " + literal.slice(0, 80) : "ask";
          site.typeText = null;
          site.schema = null;
          if (node.typeArguments && node.typeArguments.length > 0) {
            const typeNode = node.typeArguments[0];
            site.typeText = typeText(typeNode);
            let resultType = null;
            try {
              resultType = checker.getTypeFromTypeNode(typeNode);
            } catch (error) {
              resultType = null;
            }
            try {
              site.schema = emitSchema(resultType, "$");
            } catch (error) {
              if (!(error instanceof SchemaRejection)) throw error;
              const location = lineColumn(sourceText, position.offset);
              site.schema = null;
              errors.push({
                code: "unsupported_type",
                message:
                  "unsupported ask result type: " + error.message +
                  (error.where !== "$" ? " (at " + error.where + ")" : ""),
                line: location.line,
                column: location.column,
                siteId: site.id,
                type: site.typeText,
              });
            }
          }
        } else if (classified.kind === "phase") {
          site.label = "phase";
          if (literal) phases.push(literal);
        } else if (classified.kind === "log") {
          site.label = "log";
          if (literal) logs.push(literal);
        } else if (classified.kind === "report") {
          site.label = "report";
        } else {
          site.label = classified.name;
        }
        sites.push(site);
      }
    }
    node.forEachChild(visit);
  }

  try {
    visit(sf);
  } catch (error) {
    fail("analyzer_failed", String((error && error.stack) || (error && error.message) || error));
  }

  sites.sort((left, right) => left.start - right.start);
  const counters = Object.create(null);
  for (const site of sites) {
    counters[site.kind] = (counters[site.kind] || 0) + 1;
    site.ordinal = counters[site.kind];
  }
  const schemas = {};
  for (const site of sites) {
    if (site.kind === "ask" && site.schema) schemas[site.id] = site.schema;
  }
  const fatal = diagnostics.some((item) => item.severity === "error") || errors.length > 0;
  write({
    ok: !fatal,
    sites: sites,
    schemas: schemas,
    diagnostics: diagnostics,
    errors: errors,
    phases: phases,
    logs: logs,
    scriptBytes: sourceText.length,
  });

  try {
    if (snapshot && typeof snapshot.dispose === "function") snapshot.dispose();
  } catch (error) {
    // A disposal failure cannot change the already-written result.
  }
  try {
    if (api && typeof api.close === "function") api.close();
  } catch (error) {
    // Same: the child is exiting.
  }
  process.exit(0);
}

try {
  main();
} catch (error) {
  fail("analyzer_failed", String((error && error.stack) || (error && error.message) || error));
}
'''


@dataclass
class TsAnalysis:
    """Structured analysis of one authored TypeScript script."""

    ok: bool
    sites: list[dict[str, Any]] = field(default_factory=list)
    schemas: dict[str, dict[str, Any]] = field(default_factory=dict)
    diagnostics: list[dict[str, Any]] = field(default_factory=list)
    errors: list[dict[str, Any]] = field(default_factory=list)
    phases: list[str] = field(default_factory=list)
    logs: list[str] = field(default_factory=list)
    duration_ms: int = 0
    error: str | None = None
    error_code: str | None = None

    def rendered(self, *, limit: int = 8) -> str:
        """Line/column rendered diagnostics, in ZCode's ``L{line}:C{column}`` form."""
        rows = [*self.errors, *self.diagnostics]
        parts: list[str] = []
        for row in rows[:limit]:
            line = row.get("line")
            column = row.get("column")
            message = str(row.get("message") or "")
            if isinstance(line, int):
                parts.append(f"L{line}:C{column} {message}" if isinstance(column, int) else f"L{line} {message}")
            else:
                parts.append(message)
        if len(rows) > limit:
            parts.append(f"... {len(rows) - limit} more")
        return "; ".join(parts)

    def site_map(self) -> dict[str, dict[str, Any]]:
        return {str(site["id"]): site for site in self.sites if site.get("id")}

    def ask_schemas(self) -> dict[str, dict[str, Any]]:
        return dict(self.schemas)


def _normalize_site(raw: Any) -> dict[str, Any] | None:
    if not isinstance(raw, dict):
        return None
    site_id = raw.get("id")
    kind = raw.get("kind")
    start = raw.get("start")
    end = raw.get("end")
    if not isinstance(site_id, str) or not isinstance(kind, str):
        return None
    if not isinstance(start, int) or not isinstance(end, int) or not (0 <= start < end):
        return None
    normalized = {
        "id": site_id,
        "kind": kind,
        "name": str(raw.get("name") or kind),
        "start": start,
        "end": end,
        "line": int(raw.get("line") or 1),
        "column": int(raw.get("column") or 1),
        "ordinal": int(raw.get("ordinal") or 0),
    }
    for key in ("agentName", "prompt", "typeText", "label"):
        if raw.get(key) is not None:
            normalized[key] = raw[key]
    schema = raw.get("schema")
    if isinstance(schema, dict):
        normalized["schema"] = schema
    return normalized


def analyze_typescript(
    source: str,
    *,
    timeout_s: float = DEFAULT_COMPILE_TIMEOUT_S,
    toolchain: TsToolchain | None = None,
) -> TsAnalysis:
    """Compile and analyze one script, returning sites, schemas and diagnostics.

    Raises :class:`TsUnavailable` when no usable toolchain exists. Every other
    failure is returned as ``ok=False`` with a named ``error_code`` so the model
    receives a clear rejection instead of a traceback.
    """
    started = _monotonic_ms()
    if not isinstance(source, str) or not source.strip():
        return TsAnalysis(
            ok=False,
            error="script is empty",
            error_code="invalid_source",
            duration_ms=_monotonic_ms() - started,
        )
    if len(source.encode("utf-8")) > MAX_SCRIPT_BYTES:
        return TsAnalysis(
            ok=False,
            error=f"script is over the {MAX_SCRIPT_BYTES}-byte limit",
            error_code="source_too_large",
            duration_ms=_monotonic_ms() - started,
        )

    toolchain = toolchain or find_toolchain()
    if toolchain is None:
        raise TsUnavailable(
            "Node and TypeScript are required to analyze a TypeScript workflow"
        )
    if not supports_compiler_api(toolchain):
        raise TsUnavailable(
            "the installed TypeScript does not expose the compiler API at "
            "typescript/unstable/sync"
        )

    root = Path(tempfile.mkdtemp(prefix="atlas-ts-analysis-"))
    try:
        project = root / "project"
        files = write_check_project(project, source)
        analyzer_path = root / "analyze.cjs"
        analyzer_path.write_text(_ANALYZER_JS, encoding="utf-8", newline="\n")
        request = {
            "moduleRoot": toolchain.module_root,
            "typescriptRoot": toolchain.typescript_root,
            "projectDir": str(project),
            "facadePath": files["facade"],
            "sourceFile": files["script"],
            "tsconfig": files["tsconfig"],
            "sourceText": source,
            "preludeChars": len(PRELUDE),
            "preludeLines": PRELUDE.count("\n"),
        }
        request_path = root / "request.json"
        request_path.write_text(
            json.dumps(request, ensure_ascii=False), encoding="utf-8", newline="\n"
        )
        outcome = asyncio.run(
            run_capped_process(
                [toolchain.node, str(analyzer_path), str(request_path)],
                cwd=root,
                env=_hardened_env(root),
                timeout_s=timeout_s,
                max_output_bytes=MAX_TSC_OUTPUT_BYTES,
            )
        )
        duration = _monotonic_ms() - started
        if outcome.timed_out:
            return TsAnalysis(
                ok=False,
                duration_ms=duration,
                error=f"TypeScript analysis timed out after {timeout_s:.1f}s",
                error_code="timeout",
            )
        if outcome.overflow:
            return TsAnalysis(
                ok=False,
                duration_ms=duration,
                error="TypeScript analysis output exceeded the capture limit",
                error_code="output_limit_exceeded",
            )
        stdout = outcome.stdout.decode("utf-8", "replace").strip()
        payload: Any = None
        for line in reversed(stdout.splitlines()):
            try:
                candidate = json.loads(line)
            except ValueError:
                continue
            if isinstance(candidate, dict):
                payload = candidate
                break
        if payload is None:
            stderr = outcome.stderr.decode("utf-8", "replace").strip()
            detail = stderr[:2000] or stdout[:2000] or "no output"
            return TsAnalysis(
                ok=False,
                duration_ms=duration,
                error=f"TypeScript analyzer produced no result: {detail}",
                error_code="analyzer_failed",
            )

        sites = [
            site
            for site in (_normalize_site(item) for item in payload.get("sites") or [])
            if site is not None
        ]
        schemas = {
            str(key): value
            for key, value in (payload.get("schemas") or {}).items()
            if isinstance(value, dict)
        }
        diagnostics = [
            item for item in payload.get("diagnostics") or [] if isinstance(item, dict)
        ]
        errors = [item for item in payload.get("errors") or [] if isinstance(item, dict)]
        phases = [str(item) for item in payload.get("phases") or [] if isinstance(item, str)]
        logs = [str(item) for item in payload.get("logs") or [] if isinstance(item, str)]
        return TsAnalysis(
            ok=bool(payload.get("ok")) and not errors and not any(
                item.get("severity") == "error" for item in diagnostics
            ),
            sites=sites,
            schemas=schemas,
            diagnostics=diagnostics,
            errors=errors,
            phases=phases,
            logs=logs,
            duration_ms=duration,
        )
    finally:
        import shutil

        shutil.rmtree(root, ignore_errors=True)


# ---------------------------------------------------------------------------
# Lightweight detection for the tool surface (no compiler involved)
# ---------------------------------------------------------------------------

_STRING_LITERAL_RE = re.compile(
    r"\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'|`(?:\\.|[^`\\])*`",
    re.DOTALL,
)
_TS_MARKERS = re.compile(
    r"|".join(
        [
            r"=>",
            r"\binterface\s+[A-Za-z_$]",
            r"\btype\s+[A-Za-z_$][\w$]*\s*=",
            r"\bconst\s+[A-Za-z_$]",
            r"\blet\s+[A-Za-z_$]",
            r"\bawait\s",
            r"\bPromise\s*[.<]",
            r"\bPromise\.all\b",
            r"\?\.", r"\?\?",
            r"\bfor\s*\(",
            r"\bwhile\s*\(",
            r"\breturn\b",
            r":\s*(?:string|number|boolean|unknown|any|void|[A-Z][A-Za-z0-9_$]*)\b",
        ]
    )
)


def strip_typescript_markers(source: str) -> str:
    """Remove string and template literal bodies before detection."""
    return _STRING_LITERAL_RE.sub('""', source)


def looks_like_typescript(source: str) -> bool:
    """Best-effort inline detection; explicit ``script_language`` always wins.

    The detector only answers "this is not the Atlas DSL": every marker is a
    construct the DSL grammar cannot parse, so a compact DSL script is never
    silently re-routed to the TypeScript compiler.
    """
    if not isinstance(source, str) or not source.strip():
        return False
    stripped = strip_typescript_markers(source)
    if _TS_MARKERS.search(stripped) is not None:
        return True
    # Semicolon-terminated multi-line code is TypeScript in practice; the DSL
    # never requires or accepts semicolons.
    if "\n" in source and re.search(r";\s*$", stripped, re.MULTILINE):
        return True
    return False


def _monotonic_ms() -> int:
    import time

    return int(time.monotonic() * 1000)