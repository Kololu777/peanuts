/**
 * CodeDiffPlugin — disposable, standalone card plugin for `peanuts canban`.
 *
 * Self-contained: delete this file + `CodeDiffPlugin.css` and drop the single
 * registration line in `registry.ts` to remove it with zero side effects.
 * Dependencies: `react`, `lucide-react` only. All CSS classes are `cdp-*`.
 */
import { useEffect, useMemo, useRef, useState } from "react";
import type { CSSProperties, ReactNode } from "react";
import { Check, Columns2, Copy, Eye, FileCode2, Pencil, Rows2 } from "lucide-react";
import type { CardDetailProps, CardPlugin, CardPreviewProps } from "../registry";
import "./CodeDiffPlugin.css";

interface CodeDiffPayload {
  file_path?: string;
  language?: string;
  code_theme?: string;
  code?: string;
  diff?: string;
  notes?: string;
}

/* ════════════════════════════════════════════════════════════════════════
 * Themes
 * (token colors live in CodeDiffPlugin.css under [data-cdp-theme="…"];
 *  only the two swatch colors are mirrored here for the header picker)
 * ════════════════════════════════════════════════════════════════════════ */

type ThemeId = "tokyo-night" | "catppuccin-mocha" | "github-dark" | "paper-light";

const THEMES: readonly { id: ThemeId; label: string; bg: string; accent: string }[] = [
  { id: "tokyo-night", label: "Tokyo Night", bg: "#1a1b26", accent: "#7aa2f7" },
  { id: "catppuccin-mocha", label: "Catppuccin Mocha", bg: "#1e1e2e", accent: "#cba6f7" },
  { id: "github-dark", label: "GitHub Dark", bg: "#0d1117", accent: "#ff7b72" },
  { id: "paper-light", label: "Paper Light", bg: "#faf8f3", accent: "#2a5db0" },
];

const DEFAULT_THEME: ThemeId = "github-dark";

function asThemeId(value: unknown): ThemeId | null {
  return THEMES.find((t) => t.id === value)?.id ?? null;
}

/* ════════════════════════════════════════════════════════════════════════
 * Languages
 * ════════════════════════════════════════════════════════════════════════ */

type LangId = "python" | "typescript" | "javascript" | "rust" | "go" | "json" | "sql" | "bash" | "css" | "text";

interface LangSpec {
  id: LangId;
  label: string;
  /** Language dot color (GitHub-linguist flavoured). */
  dot: string;
  keywords: ReadonlySet<string>;
  types: ReadonlySet<string>;
  literals: ReadonlySet<string>;
  /** Keywords whose following identifier is a function definition. */
  defFn: ReadonlySet<string>;
  /** Keywords whose following identifier is a type / class / table name. */
  defType: ReadonlySet<string>;
  lineComments: readonly string[];
  blockComment: readonly [string, string] | null;
  ident: RegExp;
  caseInsensitive: boolean;
  /** Treat PascalCase identifiers as types and ALL_CAPS as constants. */
  caseHints: boolean;
}

const words = (list: string): ReadonlySet<string> => new Set(list.split(/\s+/).filter(Boolean));
const NONE: ReadonlySet<string> = new Set<string>();
const IDENT = /[A-Za-z_$][\w$]*/y;

const JS_KEYWORDS = words(
  "abstract as async await break case catch class const continue debugger declare default delete do else enum " +
    "export extends finally for from function if implements import in infer instanceof interface keyof let " +
    "namespace new of override private protected public readonly return satisfies static super switch this " +
    "throw try type typeof var void while with yield",
);
const JS_TYPES = words("string number boolean any unknown never object symbol bigint");
const JS_LITERALS = words("true false null undefined NaN Infinity");

const C_LIKE = { lineComments: ["//"], blockComment: ["/*", "*/"] as const, ident: IDENT, caseInsensitive: false };

const LANGS: Record<LangId, LangSpec> = {
  python: {
    id: "python",
    label: "Python",
    dot: "#4b8bbe",
    keywords: words(
      "and as assert async await break case class continue def del elif else except finally for from global if " +
        "import in is lambda match nonlocal not or pass raise return try while with yield",
    ),
    types: words(
      "int float str bool bytes bytearray list dict set tuple frozenset object type complex Any Optional Union " +
        "Callable Iterable Iterator Sequence Mapping",
    ),
    literals: words("True False None NotImplemented Ellipsis"),
    defFn: words("def"),
    defType: words("class"),
    lineComments: ["#"],
    blockComment: null,
    ident: IDENT,
    caseInsensitive: false,
    caseHints: true,
  },
  typescript: {
    id: "typescript",
    label: "TypeScript",
    dot: "#3178c6",
    keywords: JS_KEYWORDS,
    types: JS_TYPES,
    literals: JS_LITERALS,
    defFn: words("function"),
    defType: words("class interface type enum namespace extends implements"),
    ...C_LIKE,
    caseHints: true,
  },
  javascript: {
    id: "javascript",
    label: "JavaScript",
    dot: "#e8d44d",
    keywords: JS_KEYWORDS,
    types: NONE,
    literals: JS_LITERALS,
    defFn: words("function"),
    defType: words("class extends"),
    ...C_LIKE,
    caseHints: true,
  },
  rust: {
    id: "rust",
    label: "Rust",
    dot: "#dea584",
    keywords: words(
      "as async await break const continue crate dyn else enum extern fn for if impl in let loop match mod move " +
        "mut pub ref return self static struct super trait type union unsafe use where while",
    ),
    types: words(
      "i8 i16 i32 i64 i128 isize u8 u16 u32 u64 u128 usize f32 f64 bool char str Self String Vec Option Result " +
        "Box Some None Ok Err",
    ),
    literals: words("true false"),
    defFn: words("fn"),
    defType: words("struct enum trait type union mod"),
    ...C_LIKE,
    caseHints: true,
  },
  go: {
    id: "go",
    label: "Go",
    dot: "#00add8",
    keywords: words(
      "break case chan const continue default defer else fallthrough for func go goto if import interface map " +
        "package range return select struct switch type var",
    ),
    types: words(
      "bool byte complex64 complex128 error float32 float64 int int8 int16 int32 int64 rune string uint uint8 " +
        "uint16 uint32 uint64 uintptr any",
    ),
    literals: words("true false nil iota"),
    defFn: words("func"),
    defType: words("type"),
    ...C_LIKE,
    caseHints: true,
  },
  json: {
    id: "json",
    label: "JSON",
    dot: "#cbcb41",
    keywords: NONE,
    types: NONE,
    literals: words("true false null"),
    defFn: NONE,
    defType: NONE,
    ...C_LIKE,
    caseHints: false,
  },
  sql: {
    id: "sql",
    label: "SQL",
    dot: "#e38c00",
    keywords: words(
      "select from where insert into values update set delete create alter drop table index view database schema " +
        "primary key foreign references not unique default check constraint join inner left right full outer " +
        "cross on as and or in is like ilike between exists union all distinct group by order having limit " +
        "offset asc desc case when then else end begin commit rollback transaction if replace returning with " +
        "recursive add column cascade grant revoke to trigger function procedure returns language declare using " +
        "over partition window explain analyze truncate temporary temp",
    ),
    types: words(
      "int integer bigint smallint serial bigserial text varchar char boolean bool date time timestamp " +
        "timestamptz interval numeric decimal real float double precision json jsonb uuid bytea blob",
    ),
    literals: words("true false null"),
    defFn: NONE,
    defType: words("table from join into update view index database schema"),
    lineComments: ["--"],
    blockComment: ["/*", "*/"],
    ident: IDENT,
    caseInsensitive: true,
    caseHints: false,
  },
  bash: {
    id: "bash",
    label: "Bash",
    dot: "#89e051",
    keywords: words(
      "if then else elif fi for while until do done case esac in function select time return exit export local " +
        "readonly declare typeset source alias unset set shift eval exec trap break continue",
    ),
    types: NONE,
    literals: NONE,
    defFn: words("function"),
    defType: NONE,
    lineComments: ["#"],
    blockComment: null,
    ident: /[A-Za-z_][\w.-]*/y,
    caseInsensitive: false,
    caseHints: false,
  },
  css: {
    id: "css",
    label: "CSS",
    dot: "#a074e0",
    keywords: NONE,
    types: NONE,
    literals: NONE,
    defFn: NONE,
    defType: NONE,
    lineComments: [],
    blockComment: ["/*", "*/"],
    ident: /-{0,2}[A-Za-z_][\w-]*/y,
    caseInsensitive: false,
    caseHints: false,
  },
  text: {
    id: "text",
    label: "Plain Text",
    dot: "#8b949e",
    keywords: NONE,
    types: NONE,
    literals: NONE,
    defFn: NONE,
    defType: NONE,
    lineComments: [],
    blockComment: null,
    ident: IDENT,
    caseInsensitive: false,
    caseHints: false,
  },
};

const SELECTABLE_LANGS: readonly LangId[] = [
  "typescript",
  "javascript",
  "python",
  "rust",
  "go",
  "json",
  "sql",
  "bash",
  "css",
  "text",
];

const LANG_ALIASES: Record<string, LangId> = {
  python: "python",
  python3: "python",
  py: "python",
  typescript: "typescript",
  ts: "typescript",
  tsx: "typescript",
  javascript: "javascript",
  js: "javascript",
  jsx: "javascript",
  node: "javascript",
  rust: "rust",
  rs: "rust",
  go: "go",
  golang: "go",
  json: "json",
  jsonc: "json",
  sql: "sql",
  postgres: "sql",
  postgresql: "sql",
  mysql: "sql",
  sqlite: "sql",
  bash: "bash",
  sh: "bash",
  shell: "bash",
  zsh: "bash",
  css: "css",
  scss: "css",
  text: "text",
  plain: "text",
  plaintext: "text",
  txt: "text",
};

const EXTENSIONS: Record<string, LangId> = {
  py: "python",
  pyi: "python",
  ts: "typescript",
  tsx: "typescript",
  mts: "typescript",
  cts: "typescript",
  js: "javascript",
  jsx: "javascript",
  mjs: "javascript",
  cjs: "javascript",
  rs: "rust",
  go: "go",
  json: "json",
  jsonc: "json",
  json5: "json",
  sql: "sql",
  sh: "bash",
  bash: "bash",
  zsh: "bash",
  bashrc: "bash",
  zshrc: "bash",
  css: "css",
  scss: "css",
  less: "css",
};

function langFromName(language: string): LangId | null {
  return LANG_ALIASES[language.trim().toLowerCase()] ?? null;
}

function langFromPath(path: string): LangId | null {
  const base = path.trim().split(/[\\/]/).pop() ?? "";
  const dot = base.lastIndexOf(".");
  if (dot < 0) return null;
  return EXTENSIONS[base.slice(dot + 1).toLowerCase()] ?? null;
}

/** Best-effort target path from `+++ b/…` / `diff --git a/… b/…` headers. */
function pathFromDiff(diff: string): string {
  const m = /^\+\+\+ (?:b\/)?(\S+)/m.exec(diff) ?? /^diff --git a\/\S+ b\/(\S+)/m.exec(diff);
  return m && m[1] !== "/dev/null" ? m[1] : "";
}

/** Explicit (recognized) `language` wins; otherwise detect from the file extension. */
function detectLang(filePath: string, diff: string): LangId {
  return langFromPath(filePath) ?? langFromPath(pathFromDiff(diff)) ?? "text";
}

/* ════════════════════════════════════════════════════════════════════════
 * Tokenizer — one linear pass per line, with a carry for multi-line
 * strings / block comments so state flows across lines.
 * ════════════════════════════════════════════════════════════════════════ */

type TokKind = "plain" | "kw" | "type" | "str" | "com" | "num" | "fn" | "attr" | "lit" | "op" | "var" | "punct";

interface Tok {
  k: TokKind;
  s: string;
}

/** Open multi-line construct carried over to the next line. */
type Carry = { k: TokKind; end: string; esc: boolean } | null;

interface StrOpen {
  open: number;
  end: string;
  esc: boolean;
  multi: boolean;
}

const NUM = /(?:0[xX][\da-fA-F_]+|0[bB][01_]+|0[oO][0-7_]+|(?:\d[\d_]*)?\.?\d[\d_]*(?:[eE][+-]?\d+)?)[A-Za-z]*/y;
const NUM_CSS = /(?:\d*\.)?\d+(?:[eE][+-]?\d+)?(?:%|[A-Za-z]+)?/y;
const PY_STR = /[rRbBfFuU]{0,2}("""|'''|"|')/y;
const RUST_RAW_STR = /b?r#*"/y;
const RUST_LIFETIME = /'[A-Za-z_]\w*\b(?!')/y;
const CHAR_LIT = /'(?:\\(?:u\{[0-9a-fA-F]+\}|x[0-9a-fA-F]{2}|.)|[^\\'])'/y;
const RUST_ATTR = /#!?\[/y;
const DECORATOR = /@[A-Za-z_$][\w$.]*/y;
const JS_REGEX = /\/(?![/*])(?:\\.|\[(?:\\.|[^\]\\])*\]|[^/\\[])+\/[dgimsuvy]*/y;
const SHELL_VAR = /\$(?:\{[^}]*\}|[A-Za-z_]\w*|[0-9@#?*!$-])/y;
const SHELL_FLAG = /-{1,2}[A-Za-z][\w-]*/y;
const CSS_VAR = /[$@][A-Za-z_-][\w-]*/y;
const CSS_SELECTOR = /[.#]-?[A-Za-z_][\w-]*/y;
const CSS_HEX = /#[0-9a-fA-F]{3,8}\b/y;
const CSS_BANG = /![a-z]+/y;
const PASCAL = /^[A-Z][A-Za-z0-9]*[a-z][A-Za-z0-9]*$/;
const CONSTANT = /^[A-Z][A-Z0-9_]+$/;
const OP_CHARS = "+-*/%=<>!&|^~?";
const REGEX_PRECEDING_KEYWORDS = words("return typeof case in of delete void throw new else do await yield");
const BASH_ARG_KEYWORDS = words("for select case function in export local readonly declare typeset alias unset");
const SQL_DEF_FILLERS = words("if not exists only");
const BASH_DECLARE = words("export local readonly declare typeset alias");

function matchAt(re: RegExp, s: string, at: number): string | null {
  re.lastIndex = at;
  const m = re.exec(s);
  return m ? m[0] : null;
}

/** Index just past `end` (searching from `from`), or -1 if the line ends first. */
function findEnd(line: string, from: number, end: string, esc: boolean): number {
  let j = from;
  while (j < line.length) {
    if (esc && line[j] === "\\") {
      j += 2;
      continue;
    }
    if (line.startsWith(end, j)) return j + end.length;
    j += 1;
  }
  return -1;
}

function stringOpen(id: LangId, line: string, i: number): StrOpen | null {
  const ch = line[i];
  switch (id) {
    case "python": {
      const m = matchAt(PY_STR, line, i);
      if (!m) return null;
      const quote = m.replace(/^[A-Za-z]+/, "");
      return { open: m.length, end: quote, esc: true, multi: quote.length === 3 };
    }
    case "typescript":
    case "javascript":
      if (ch === '"' || ch === "'") return { open: 1, end: ch, esc: true, multi: false };
      if (ch === "`") return { open: 1, end: "`", esc: true, multi: true };
      return null;
    case "rust": {
      const raw = matchAt(RUST_RAW_STR, line, i);
      if (raw) {
        const hashes = raw.length - raw.indexOf("r") - 2;
        return { open: raw.length, end: `"${"#".repeat(hashes)}`, esc: false, multi: true };
      }
      if (ch === '"') return { open: 1, end: '"', esc: true, multi: true };
      if (ch === "b" && line[i + 1] === '"') return { open: 2, end: '"', esc: true, multi: true };
      return null;
    }
    case "go":
      if (ch === '"') return { open: 1, end: '"', esc: true, multi: false };
      if (ch === "`") return { open: 1, end: "`", esc: false, multi: true };
      return null;
    case "json":
      return ch === '"' ? { open: 1, end: '"', esc: true, multi: false } : null;
    case "sql":
      if (ch === "'") return { open: 1, end: "'", esc: false, multi: true };
      if (ch === '"' || ch === "`") return { open: 1, end: ch, esc: false, multi: false };
      return null;
    case "bash":
      if (ch === '"') return { open: 1, end: '"', esc: true, multi: true };
      if (ch === "'") return { open: 1, end: "'", esc: false, multi: true };
      return null;
    case "css":
      return ch === '"' || ch === "'" ? { open: 1, end: ch, esc: true, multi: false } : null;
    default:
      return null;
  }
}

function tokenizeLine(line: string, spec: LangSpec, carryIn: Carry): { toks: Tok[]; carry: Carry } {
  const toks: Tok[] = [];
  const push = (k: TokKind, s: string): void => {
    if (!s) return;
    const last = toks[toks.length - 1];
    if (last && last.k === k) last.s += s;
    else toks.push({ k, s });
  };

  if (spec.id === "text") {
    push("plain", line);
    return { toks, carry: null };
  }

  const n = line.length;
  const id = spec.id;
  const isJs = id === "typescript" || id === "javascript";
  let carry: Carry = carryIn;
  let i = 0;

  // Resume an open multi-line string / block comment.
  if (carry) {
    const close = findEnd(line, 0, carry.end, carry.esc);
    if (close < 0) {
      push(carry.k, line);
      return { toks, carry };
    }
    push(carry.k, line.slice(0, close));
    i = close;
    carry = null;
  }

  /** Was the previous significant token a value (so `/` means divide)? */
  let prevValue = false;
  /** Previous identifier (normalized), cleared by any other token. */
  let prevWord = "";
  /** bash: are we at a command position? */
  let cmdPos = true;
  /** css: line-level context. */
  const cssSelectorLine = id === "css" && (line.includes("{") || /^\S.*,\s*$/.test(line));
  let cssInValue = id === "css" && !cssSelectorLine && !/^\s*(?:[\w-]+\s*:|[@}])/.test(line);
  let cssPropPending = false;

  while (i < n) {
    const ch = line[i];

    // ── whitespace ────────────────────────────────────────────────────
    if (ch === " " || ch === "\t") {
      let j = i + 1;
      while (j < n && (line[j] === " " || line[j] === "\t")) j += 1;
      push("plain", line.slice(i, j));
      i = j;
      continue;
    }

    // ── comments ──────────────────────────────────────────────────────
    if (spec.blockComment && line.startsWith(spec.blockComment[0], i)) {
      const [open, end] = spec.blockComment;
      const close = findEnd(line, i + open.length, end, false);
      if (close < 0) {
        push("com", line.slice(i));
        carry = { k: "com", end, esc: false };
        break;
      }
      push("com", line.slice(i, close));
      i = close;
      continue;
    }
    if (
      spec.lineComments.some((c) => line.startsWith(c, i)) &&
      (id !== "bash" || i === 0 || /\s/.test(line[i - 1]))
    ) {
      push("com", line.slice(i));
      break;
    }

    // ── attributes / decorators ───────────────────────────────────────
    if (id === "rust" && ch === "#" && matchAt(RUST_ATTR, line, i)) {
      let depth = 0;
      let j = i;
      for (; j < n; j += 1) {
        if (line[j] === "[") depth += 1;
        else if (line[j] === "]") {
          depth -= 1;
          if (depth === 0) {
            j += 1;
            break;
          }
        }
      }
      push("attr", line.slice(i, j));
      i = j;
      prevValue = false;
      prevWord = "";
      continue;
    }
    if (ch === "@" && (isJs || id === "python")) {
      const m = matchAt(DECORATOR, line, i);
      if (m) {
        push("attr", m);
        i += m.length;
        prevValue = true;
        prevWord = "";
        continue;
      }
    }

    // ── strings ───────────────────────────────────────────────────────
    const so = stringOpen(id, line, i);
    if (so) {
      const close = findEnd(line, i + so.open, so.end, so.esc);
      if (close < 0) {
        push("str", line.slice(i));
        if (so.multi) carry = { k: "str", end: so.end, esc: so.esc };
        break;
      }
      const isJsonKey = id === "json" && /^\s*:/.test(line.slice(close));
      push(isJsonKey ? "attr" : "str", line.slice(i, close));
      i = close;
      prevValue = true;
      prevWord = "";
      cmdPos = false;
      continue;
    }
    if (ch === "'" && (id === "rust" || id === "go")) {
      const lifetime = id === "rust" ? matchAt(RUST_LIFETIME, line, i) : null;
      const m = lifetime ?? matchAt(CHAR_LIT, line, i);
      if (m) {
        push(lifetime ? "attr" : "str", m);
        i += m.length;
        prevValue = true;
        prevWord = "";
        continue;
      }
    }
    if (isJs && ch === "/" && !prevValue && line[i - 1] !== "<") {
      const m = matchAt(JS_REGEX, line, i);
      if (m) {
        push("str", m);
        i += m.length;
        prevValue = true;
        prevWord = "";
        continue;
      }
    }

    // ── shell / css sigils ────────────────────────────────────────────
    if (id === "bash") {
      if (ch === "$") {
        const m = matchAt(SHELL_VAR, line, i);
        if (m) {
          push("var", m);
          i += m.length;
          cmdPos = false;
          prevWord = "";
          continue;
        }
      }
      if (ch === "-" && (i === 0 || /\s/.test(line[i - 1]))) {
        const m = matchAt(SHELL_FLAG, line, i);
        if (m) {
          push("attr", m);
          i += m.length;
          cmdPos = false;
          prevWord = "";
          continue;
        }
      }
    }
    if (id === "sql" && (ch === "@" || ch === ":") && /[A-Za-z_]/.test(line[i + 1] ?? "") && line[i - 1] !== ":") {
      const m = matchAt(IDENT, line, i + 1) ?? "";
      push("var", ch + m);
      i += 1 + m.length;
      prevWord = "";
      continue;
    }
    if (id === "css") {
      let m: string | null = null;
      let k: TokKind = "plain";
      if (ch === "#" && cssInValue) {
        m = matchAt(CSS_HEX, line, i);
        k = "num";
      }
      if (!m && (ch === "." || ch === "#") && !cssInValue) {
        m = matchAt(CSS_SELECTOR, line, i);
        k = "type";
      }
      if (!m && (ch === "@" || ch === "$")) {
        m = matchAt(CSS_VAR, line, i);
        k = ch === "@" ? "kw" : "var";
      }
      if (!m && ch === "!") {
        m = matchAt(CSS_BANG, line, i);
        k = "kw";
      }
      if (m) {
        push(k, m);
        i += m.length;
        continue;
      }
    }

    // ── numbers ───────────────────────────────────────────────────────
    if ((ch >= "0" && ch <= "9") || (ch === "." && /\d/.test(line[i + 1] ?? "") && !prevValue)) {
      const m = matchAt(id === "css" ? NUM_CSS : NUM, line, i);
      if (m) {
        push("num", m);
        i += m.length;
        prevValue = true;
        prevWord = "";
        cmdPos = false;
        continue;
      }
    }

    // ── identifiers ───────────────────────────────────────────────────
    const ident = matchAt(spec.ident, line, i);
    if (ident) {
      let word = ident;
      let j = i + word.length;
      const key = spec.caseInsensitive ? word.toLowerCase() : word;
      const isMember = line[i - 1] === "." && line[i - 2] !== ".";
      let after = j;
      while (after < n && line[after] === " ") after += 1;
      const isCall = line[after] === "(";
      let k: TokKind = "plain";

      if (id === "bash") {
        const isName = /^[A-Za-z_]\w*$/.test(word);
        if (prevWord === "function") k = "fn";
        else if (isName && line[j] === "=" && (cmdPos || BASH_DECLARE.has(prevWord))) k = "var";
        else if (spec.keywords.has(word) && (cmdPos || word === "in" || word === "do" || word === "then")) k = "kw";
        else if (cmdPos) k = "fn";
        // Keywords like `then` / `do` keep the command position; `for x` / `export X` do not.
        cmdPos = k === "kw" && !BASH_ARG_KEYWORDS.has(word);
      } else if (id === "css") {
        const afterColon = /^\s*:/.test(line.slice(j)) ? line.slice(line.indexOf(":", j) + 1) : null;
        if (word.startsWith("--")) k = "var";
        else if (line[j] === "(") k = "fn";
        else if (!cssInValue && afterColon !== null && (line[i - 1] === "(" || !afterColon.includes("{"))) k = "attr";
        else if (!cssInValue && cssSelectorLine) k = line[i - 1] === ":" ? "attr" : "kw";
        if (!cssInValue && afterColon !== null && !afterColon.includes("{")) cssPropPending = true;
      } else {
        const isKeyword = !isMember && spec.keywords.has(key);
        if (isKeyword) k = "kw";
        else if (spec.defFn.has(prevWord)) k = "fn";
        else if (spec.defType.has(prevWord)) k = "type";
        else if (!isMember && spec.literals.has(key)) k = "lit";
        else if (!isMember && spec.types.has(key)) k = "type";
        else if (id === "rust" && line[j] === "!" && line[j + 1] !== "=") {
          word += "!";
          j += 1;
          k = "fn";
        } else if (isCall) k = spec.caseHints && PASCAL.test(word) && id !== "go" ? "type" : "fn";
        else if (spec.caseHints && PASCAL.test(word)) k = "type";
        else if (spec.caseHints && CONSTANT.test(word)) k = "lit";
        else if (id === "python" && (word === "self" || word === "cls")) k = "var";
      }

      push(k, word);
      i = j;
      prevValue = !(k === "kw" && REGEX_PRECEDING_KEYWORDS.has(key));
      // `CREATE TABLE IF NOT EXISTS name` — keep the pending definition keyword alive.
      if (!(id === "sql" && SQL_DEF_FILLERS.has(key) && spec.defType.has(prevWord))) prevWord = key;
      continue;
    }

    // ── operators ─────────────────────────────────────────────────────
    if (OP_CHARS.includes(ch)) {
      let j = i + 1;
      while (
        j < n &&
        OP_CHARS.includes(line[j]) &&
        line[j] !== "/" &&
        !spec.lineComments.some((c) => line.startsWith(c, j))
      ) {
        j += 1;
      }
      const op = line.slice(i, j);
      push("op", op);
      i = j;
      prevValue = false;
      prevWord = "";
      cmdPos = id === "bash" && (op === "|" || op === "||" || op === "&&" || op === "!");
      continue;
    }

    // ── punctuation ───────────────────────────────────────────────────
    push("punct", ch);
    i += 1;
    prevValue = ch === ")" || ch === "]" || ch === "}";
    prevWord = "";
    if (id === "bash") cmdPos = ch === ";" || ch === "(" || ch === "{" || ch === "`";
    if (id === "css") {
      if (ch === ":" && cssPropPending) {
        cssInValue = true;
        cssPropPending = false;
      } else if (ch === ";" || ch === "{" || ch === "}") {
        cssInValue = false;
      }
    }
  }

  return { toks, carry };
}

function tokenizeCode(code: string, spec: LangSpec): Tok[][] {
  let carry: Carry = null;
  return code.split("\n").map((line) => {
    const out = tokenizeLine(line, spec, carry);
    carry = out.carry;
    return out.toks;
  });
}

/* ════════════════════════════════════════════════════════════════════════
 * Diff model
 * ════════════════════════════════════════════════════════════════════════ */

interface MetaRow {
  kind: "meta";
  text: string;
}
interface HunkRow {
  kind: "hunk";
  range: string;
  context: string;
}
interface LineRow {
  kind: "ctx" | "add" | "del";
  text: string;
  oldNo: number | null;
  newNo: number | null;
}
type DiffRow = MetaRow | HunkRow | LineRow;

interface ParsedDiff {
  rows: DiffRow[];
  added: number;
  removed: number;
  maxLineNo: number;
}

const HUNK_RE = /^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@ ?(.*)$/;
const META_RE =
  /^(?:diff |index [0-9a-f]+|--- |\+\+\+ |---$|\+\+\+$|(?:new|deleted) file mode|(?:old|new) mode|similarity index|dissimilarity index|rename (?:from|to)|copy (?:from|to)|Binary files |GIT binary patch)/;

function parseDiff(diff: string): ParsedDiff {
  const lines = diff.replace(/\r\n?/g, "\n").split("\n");
  if (lines[lines.length - 1] === "") lines.pop();

  const rows: DiffRow[] = [];
  let added = 0;
  let removed = 0;
  let oldNo = 1;
  let newNo = 1;
  // Remaining line budget of the current `@@` hunk. While it is positive every
  // line is content — so a removed SQL comment (`--- foo`) is never mistaken for a header.
  let oldLeft = 0;
  let newLeft = 0;

  for (const line of lines) {
    if (oldLeft <= 0 && newLeft <= 0) {
      const m = HUNK_RE.exec(line);
      if (m) {
        oldNo = Number(m[1]);
        newNo = Number(m[3]);
        oldLeft = m[2] === undefined ? 1 : Number(m[2]);
        newLeft = m[4] === undefined ? 1 : Number(m[4]);
        rows.push({ kind: "hunk", range: line.slice(0, line.indexOf("@@", 2) + 2), context: m[5] });
        continue;
      }
      if (line.startsWith("@@")) {
        rows.push({ kind: "hunk", range: line, context: "" });
        continue;
      }
      if (META_RE.test(line)) {
        rows.push({ kind: "meta", text: line });
        continue;
      }
    }
    if (line.startsWith("\\")) {
      rows.push({ kind: "meta", text: line });
      continue;
    }
    if (line.startsWith("+")) {
      rows.push({ kind: "add", text: line.slice(1), oldNo: null, newNo });
      newNo += 1;
      newLeft -= 1;
      added += 1;
    } else if (line.startsWith("-")) {
      rows.push({ kind: "del", text: line.slice(1), oldNo, newNo: null });
      oldNo += 1;
      oldLeft -= 1;
      removed += 1;
    } else {
      rows.push({ kind: "ctx", text: line.startsWith(" ") ? line.slice(1) : line, oldNo, newNo });
      oldNo += 1;
      newNo += 1;
      oldLeft -= 1;
      newLeft -= 1;
    }
  }

  return { rows, added, removed, maxLineNo: Math.max(oldNo, newNo) - 1 };
}

/** Syntax tokens per diff row; old / new sides keep independent multi-line state per hunk. */
function highlightDiff(rows: readonly DiffRow[], spec: LangSpec): (Tok[] | null)[] {
  let oldCarry: Carry = null;
  let newCarry: Carry = null;
  return rows.map((row) => {
    if (row.kind === "meta") return null;
    if (row.kind === "hunk") {
      oldCarry = null;
      newCarry = null;
      return row.context ? tokenizeLine(row.context, spec, null).toks : null;
    }
    if (row.kind === "del") {
      const out = tokenizeLine(row.text, spec, oldCarry);
      oldCarry = out.carry;
      return out.toks;
    }
    const out = tokenizeLine(row.text, spec, newCarry);
    newCarry = out.carry;
    if (row.kind === "ctx") oldCarry = tokenizeLine(row.text, spec, oldCarry).carry;
    return out.toks;
  });
}

/* ── intra-line emphasis ─────────────────────────────────────────────── */

/** Half-open `[start, end)` character range. */
type Range = readonly [number, number];

const WORD_SPLIT = /[A-Za-z0-9_$]+|\s+|[^A-Za-z0-9_$\s]/g;
const LCS_CELL_BUDGET = 40_000;

function rangesOf(parts: readonly string[], keep: readonly boolean[]): Range[] {
  const out: [number, number][] = [];
  let pos = 0;
  for (let idx = 0; idx < parts.length; idx += 1) {
    const end = pos + parts[idx].length;
    if (!keep[idx]) {
      const last = out[out.length - 1];
      if (last && last[1] === pos) last[1] = end;
      else out.push([pos, end]);
    }
    pos = end;
  }
  return out;
}

/** Join changed ranges separated only by whitespace so emphasis reads as one phrase. */
function bridgeWhitespace(text: string, ranges: Range[]): Range[] {
  const out: [number, number][] = [];
  for (const [start, end] of ranges) {
    const last = out[out.length - 1];
    if (last && /^\s*$/.test(text.slice(last[1], start))) last[1] = end;
    else out.push([start, end]);
  }
  return out;
}

/**
 * Word-level LCS between a removed line and its paired added line.
 * Returns the changed ranges on each side, or `null` when the lines are too
 * dissimilar for emphasis to carry any signal.
 */
function intraLine(a: string, b: string): { del: Range[]; add: Range[] } | null {
  if (a === b || !a.trim() || !b.trim()) return null;
  const pa = a.match(WORD_SPLIT) ?? [];
  const pb = b.match(WORD_SPLIT) ?? [];
  const keepA = Array.from<boolean>({ length: pa.length }).fill(false);
  const keepB = Array.from<boolean>({ length: pb.length }).fill(false);

  let head = 0;
  while (head < pa.length && head < pb.length && pa[head] === pb[head]) {
    keepA[head] = true;
    keepB[head] = true;
    head += 1;
  }
  let tailA = pa.length;
  let tailB = pb.length;
  while (tailA > head && tailB > head && pa[tailA - 1] === pb[tailB - 1]) {
    tailA -= 1;
    tailB -= 1;
    keepA[tailA] = true;
    keepB[tailB] = true;
  }

  const m = tailA - head;
  const n = tailB - head;
  if (m > 0 && n > 0 && m * n <= LCS_CELL_BUDGET) {
    const width = n + 1;
    const table = new Uint16Array((m + 1) * width);
    for (let x = m - 1; x >= 0; x -= 1) {
      for (let y = n - 1; y >= 0; y -= 1) {
        table[x * width + y] =
          pa[head + x] === pb[head + y]
            ? table[(x + 1) * width + y + 1] + 1
            : Math.max(table[(x + 1) * width + y], table[x * width + y + 1]);
      }
    }
    let x = 0;
    let y = 0;
    while (x < m && y < n) {
      if (pa[head + x] === pb[head + y]) {
        keepA[head + x] = true;
        keepB[head + y] = true;
        x += 1;
        y += 1;
      } else if (table[(x + 1) * width + y] >= table[x * width + y + 1]) x += 1;
      else y += 1;
    }
  }

  let common = 0;
  for (let idx = 0; idx < pa.length; idx += 1) if (keepA[idx] && pa[idx].trim()) common += pa[idx].length;
  const longest = Math.max(a.replace(/\s/g, "").length, b.replace(/\s/g, "").length);
  if (longest === 0 || common / longest < 0.3) return null;

  return { del: bridgeWhitespace(a, rangesOf(pa, keepA)), add: bridgeWhitespace(b, rangesOf(pb, keepB)) };
}

/** Pair each `-` run with the `+` run that follows it and compute emphasis per row index. */
function computeEmphasis(rows: readonly DiffRow[]): Map<number, Range[]> {
  const out = new Map<number, Range[]>();
  let i = 0;
  while (i < rows.length) {
    if (rows[i].kind !== "del") {
      i += 1;
      continue;
    }
    const delStart = i;
    while (i < rows.length && rows[i].kind === "del") i += 1;
    const addStart = i;
    while (i < rows.length && rows[i].kind === "add") i += 1;
    const pairs = Math.min(addStart - delStart, i - addStart);
    for (let k = 0; k < pairs; k += 1) {
      const del = rows[delStart + k];
      const add = rows[addStart + k];
      if (del.kind !== "del" || add.kind !== "add") continue;
      const em = intraLine(del.text, add.text);
      if (em) {
        if (em.del.length > 0) out.set(delStart + k, em.del);
        if (em.add.length > 0) out.set(addStart + k, em.add);
      }
    }
  }
  return out;
}

/* ── split layout ────────────────────────────────────────────────────── */

type SplitRow = { kind: "full"; index: number } | { kind: "pair"; left: number | null; right: number | null };

function buildSplitRows(rows: readonly DiffRow[]): SplitRow[] {
  const out: SplitRow[] = [];
  let i = 0;
  while (i < rows.length) {
    const kind = rows[i].kind;
    if (kind === "meta" || kind === "hunk") {
      out.push({ kind: "full", index: i });
      i += 1;
    } else if (kind === "ctx") {
      out.push({ kind: "pair", left: i, right: i });
      i += 1;
    } else {
      const delStart = i;
      while (i < rows.length && rows[i].kind === "del") i += 1;
      const addStart = i;
      while (i < rows.length && rows[i].kind === "add") i += 1;
      const dels = addStart - delStart;
      const adds = i - addStart;
      for (let k = 0; k < Math.max(dels, adds); k += 1) {
        out.push({ kind: "pair", left: k < dels ? delStart + k : null, right: k < adds ? addStart + k : null });
      }
    }
  }
  return out;
}

/* ════════════════════════════════════════════════════════════════════════
 * Rendering helpers
 * ════════════════════════════════════════════════════════════════════════ */

function tokenNode(k: TokKind, s: string, key: number): ReactNode {
  return k === "plain" ? (
    s
  ) : (
    <span key={key} className={`cdp-t-${k}`}>
      {s}
    </span>
  );
}

/** Syntax tokens, optionally overlaid with intra-line emphasis ranges. */
function renderTokens(toks: readonly Tok[], emphasis?: readonly Range[]): ReactNode {
  if (!emphasis || emphasis.length === 0) return toks.map((t, idx) => tokenNode(t.k, t.s, idx));

  const nodes: ReactNode[] = [];
  let marked: ReactNode[] = [];
  let key = 0;
  const flush = (): void => {
    if (marked.length === 0) return;
    nodes.push(
      <mark key={`m${key}`} className="cdp-em">
        {marked}
      </mark>,
    );
    key += 1;
    marked = [];
  };

  let pos = 0;
  let r = 0;
  for (const tok of toks) {
    let offset = 0;
    while (offset < tok.s.length) {
      const at = pos + offset;
      while (r < emphasis.length && emphasis[r][1] <= at) r += 1;
      const range = r < emphasis.length ? emphasis[r] : null;
      const inside = range !== null && range[0] <= at;
      const boundary = range === null ? Infinity : inside ? range[1] : range[0];
      const end = Math.min(tok.s.length, boundary - pos);
      const piece = tok.s.slice(offset, end);
      if (inside) marked.push(tokenNode(tok.k, piece, key));
      else {
        flush();
        nodes.push(tokenNode(tok.k, piece, key));
      }
      key += 1;
      offset = end;
    }
    pos += tok.s.length;
  }
  flush();
  return nodes;
}

function lineNumberWidth(maxLineNo: number): CSSProperties {
  return { "--cdp-ln-w": `${Math.max(2, String(Math.max(1, maxLineNo)).length)}ch` } as CSSProperties;
}

async function copyToClipboard(text: string): Promise<boolean> {
  try {
    if (navigator.clipboard && window.isSecureContext) {
      await navigator.clipboard.writeText(text);
      return true;
    }
  } catch {
    // fall through to the legacy path
  }
  try {
    const el = document.createElement("textarea");
    el.value = text;
    el.setAttribute("readonly", "");
    el.style.position = "fixed";
    el.style.opacity = "0";
    document.body.appendChild(el);
    el.select();
    const ok = document.execCommand("copy");
    el.remove();
    return ok;
  } catch {
    return false;
  }
}

/* ════════════════════════════════════════════════════════════════════════
 * Small UI atoms
 * ════════════════════════════════════════════════════════════════════════ */

interface SegOption<T extends string> {
  value: T;
  label: string;
  icon?: ReactNode;
  title?: string;
}

function Seg<T extends string>({
  label,
  value,
  options,
  onChange,
}: {
  label: string;
  value: T;
  options: readonly SegOption<T>[];
  onChange: (value: T) => void;
}) {
  return (
    <div className="cdp-seg" role="group" aria-label={label}>
      {options.map((o) => (
        <button
          key={o.value}
          type="button"
          className={o.value === value ? "cdp-seg-btn cdp-is-active" : "cdp-seg-btn"}
          aria-pressed={o.value === value}
          title={o.title ?? o.label}
          onClick={() => onChange(o.value)}
        >
          {o.icon}
          <span>{o.label}</span>
        </button>
      ))}
    </div>
  );
}

function DiffStats({ added, removed }: { added: number; removed: number }) {
  const total = added + removed;
  // GitHub-style five-block proportion bar.
  let plus = total === 0 ? 0 : Math.round((added / total) * 5);
  if (added > 0 && plus === 0) plus = 1;
  if (removed > 0 && plus === 5) plus = 4;
  const minus = total === 0 ? 0 : 5 - plus;
  return (
    <span className="cdp-stats" title={`${added} 行追加 / ${removed} 行削除`}>
      <span className="cdp-stats-add">+{added}</span>
      <span className="cdp-stats-del">&minus;{removed}</span>
      <span className="cdp-stats-bar" aria-hidden="true">
        {Array.from({ length: 5 }, (_, idx) => (
          <i key={idx} className={idx < plus ? "cdp-bar-add" : idx < plus + minus ? "cdp-bar-del" : undefined} />
        ))}
      </span>
    </span>
  );
}

/* ════════════════════════════════════════════════════════════════════════
 * Code / diff panes
 * ════════════════════════════════════════════════════════════════════════ */

function LineNo({ n }: { n: number | null }) {
  // Rendered through CSS `attr()` so line numbers never end up in a text selection.
  return <span className="cdp-ln" data-n={n ?? ""} />;
}

function CodePane({ code, spec }: { code: string; spec: LangSpec }) {
  const lines = useMemo(() => tokenizeCode(code.replace(/\r\n?/g, "\n").replace(/\n$/, ""), spec), [code, spec]);
  return (
    <div className="cdp-scroll" style={lineNumberWidth(lines.length)}>
      <div className="cdp-lines">
        {lines.map((toks, idx) => (
          <div key={idx} className="cdp-row">
            <span className="cdp-gutter">
              <LineNo n={idx + 1} />
            </span>
            <span className="cdp-code">{renderTokens(toks)}</span>
          </div>
        ))}
      </div>
    </div>
  );
}

interface DiffView {
  parsed: ParsedDiff;
  tokens: (Tok[] | null)[];
  emphasis: Map<number, Range[]>;
}

function HunkContent({ row, toks }: { row: HunkRow; toks: Tok[] | null }) {
  return (
    <span className="cdp-code">
      <span className="cdp-hunk-range">{row.range}</span>
      {row.context && <span className="cdp-hunk-ctx">{toks ? renderTokens(toks) : row.context}</span>}
    </span>
  );
}

function UnifiedDiff({ view }: { view: DiffView }) {
  const { parsed, tokens, emphasis } = view;
  return (
    <div className="cdp-scroll" style={lineNumberWidth(parsed.maxLineNo)}>
      <div className="cdp-lines">
        {parsed.rows.map((row, idx) => {
          if (row.kind === "meta") {
            return (
              <div key={idx} className="cdp-row cdp-meta">
                <span className="cdp-gutter cdp-gutter-2" />
                <span className="cdp-code">{row.text}</span>
              </div>
            );
          }
          if (row.kind === "hunk") {
            return (
              <div key={idx} className="cdp-row cdp-hunk">
                <span className="cdp-gutter cdp-gutter-2" />
                <HunkContent row={row} toks={tokens[idx]} />
              </div>
            );
          }
          return (
            <div key={idx} className={`cdp-row cdp-${row.kind}`}>
              <span className="cdp-gutter cdp-gutter-2">
                <LineNo n={row.oldNo} />
                <LineNo n={row.newNo} />
              </span>
              <span className="cdp-sign" />
              <span className="cdp-code">{renderTokens(tokens[idx] ?? [], emphasis.get(idx))}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

function SplitHalf({ view, index, side }: { view: DiffView; index: number | null; side: "old" | "new" }) {
  const row = index === null ? null : view.parsed.rows[index];
  if (index === null || !row || row.kind === "meta" || row.kind === "hunk") {
    return <div className="cdp-half cdp-void" />;
  }
  return (
    <div className={`cdp-half cdp-${row.kind}`}>
      <span className="cdp-gutter">
        <LineNo n={side === "old" ? row.oldNo : row.newNo} />
      </span>
      <span className="cdp-sign" />
      <span className="cdp-code">{renderTokens(view.tokens[index] ?? [], view.emphasis.get(index))}</span>
    </div>
  );
}

function SplitDiff({ view }: { view: DiffView }) {
  const { parsed, tokens } = view;
  const splitRows = useMemo(() => buildSplitRows(parsed.rows), [parsed]);
  return (
    <div className="cdp-scroll cdp-split" style={lineNumberWidth(parsed.maxLineNo)}>
      <div className="cdp-lines">
        {splitRows.map((sr, idx) => {
          if (sr.kind === "pair") {
            return (
              <div key={idx} className="cdp-row">
                <SplitHalf view={view} index={sr.left} side="old" />
                <SplitHalf view={view} index={sr.right} side="new" />
              </div>
            );
          }
          const row = parsed.rows[sr.index];
          if (row.kind === "hunk") {
            return (
              <div key={idx} className="cdp-row cdp-hunk">
                <span className="cdp-gutter" />
                <HunkContent row={row} toks={tokens[sr.index]} />
              </div>
            );
          }
          return (
            <div key={idx} className="cdp-row cdp-meta">
              <span className="cdp-gutter" />
              <span className="cdp-code">{row.kind === "meta" ? row.text : ""}</span>
            </div>
          );
        })}
      </div>
    </div>
  );
}

/* ════════════════════════════════════════════════════════════════════════
 * Board preview
 * ════════════════════════════════════════════════════════════════════════ */

function str(value: unknown): string {
  return typeof value === "string" ? value : "";
}

function resolveLang(payload: CodeDiffPayload): { explicit: LangId | null; detected: LangId; active: LangId } {
  const explicit = langFromName(str(payload.language));
  const detected = detectLang(str(payload.file_path), str(payload.diff));
  return { explicit, detected, active: explicit ?? detected };
}

function CodeDiffPreview({ payload }: CardPreviewProps<CodeDiffPayload>) {
  const diff = str(payload.diff);
  const code = str(payload.code);
  const filePath = str(payload.file_path).trim() || pathFromDiff(diff);
  const stats = useMemo(() => (diff.trim() ? parseDiff(diff) : null), [diff]);
  const hasStats = stats !== null && stats.added + stats.removed > 0;

  if (!filePath && !hasStats && !code.trim()) return null;

  const lang = LANGS[resolveLang(payload).active];
  const cut = filePath.lastIndexOf("/") + 1;
  const codeLines = code.trim() ? code.replace(/\n$/, "").split("\n").length : 0;

  return (
    <div className="cdp-preview">
      <span className="cdp-preview-file" title={filePath || lang.label}>
        <span className="cdp-dot" style={{ background: lang.dot }} aria-label={lang.label} role="img" />
        {filePath ? (
          <>
            {cut > 0 && <span className="cdp-preview-dir">{filePath.slice(0, cut)}</span>}
            <span className="cdp-preview-base">{filePath.slice(cut)}</span>
          </>
        ) : (
          <span className="cdp-preview-base">{lang.label}</span>
        )}
      </span>
      {hasStats ? (
        <DiffStats added={stats.added} removed={stats.removed} />
      ) : (
        codeLines > 0 && <span className="cdp-preview-lines">{codeLines} lines</span>
      )}
    </div>
  );
}

/* ════════════════════════════════════════════════════════════════════════
 * Detail view
 * ════════════════════════════════════════════════════════════════════════ */

type Pane = "diff" | "code";
type DiffMode = "split" | "unified";
type Mode = "view" | "edit";

const PANE_OPTIONS: readonly SegOption<Pane>[] = [
  { value: "diff", label: "Diff" },
  { value: "code", label: "Code" },
];
const DIFF_MODE_OPTIONS: readonly SegOption<DiffMode>[] = [
  { value: "split", label: "Split", icon: <Columns2 size={13} />, title: "Split diff (左右比較)" },
  { value: "unified", label: "Unified", icon: <Rows2 size={13} />, title: "Unified diff (インライン)" },
];
const MODE_OPTIONS: readonly SegOption<Mode>[] = [
  { value: "view", label: "View", icon: <Eye size={13} />, title: "ビュー表示" },
  { value: "edit", label: "Edit", icon: <Pencil size={13} />, title: "ソース編集" },
];

function CodeDiffDetail({ payload, uiConfig, updatePayload }: CardDetailProps<CodeDiffPayload>) {
  const filePath = str(payload.file_path);
  const code = str(payload.code);
  const diff = str(payload.diff);
  const notes = str(payload.notes);
  const hasCode = code.trim().length > 0;
  const hasDiff = diff.trim().length > 0;

  const themeId = asThemeId(payload.code_theme) ?? asThemeId(uiConfig.code_theme) ?? DEFAULT_THEME;
  const lang = resolveLang(payload);
  const spec = LANGS[lang.active];

  const [diffMode, setDiffMode] = useState<DiffMode>(uiConfig.diff_mode === "unified" ? "unified" : "split");
  const [mode, setMode] = useState<Mode>(hasCode || hasDiff ? "view" : "edit");
  const [paneChoice, setPaneChoice] = useState<Pane | null>(null);
  const pane: Pane = hasCode && hasDiff ? (paneChoice ?? "diff") : hasDiff ? "diff" : "code";

  const diffView = useMemo<DiffView | null>(() => {
    if (!hasDiff) return null;
    const parsed = parseDiff(diff);
    return { parsed, tokens: highlightDiff(parsed.rows, spec), emphasis: computeEmphasis(parsed.rows) };
  }, [diff, hasDiff, spec]);

  const [copied, setCopied] = useState(false);
  const copyTimer = useRef<number | null>(null);
  useEffect(
    () => () => {
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
    },
    [],
  );
  const copyTarget = pane === "code" ? code : diff;
  const handleCopy = (): void => {
    void copyToClipboard(copyTarget).then((ok) => {
      if (!ok) return;
      setCopied(true);
      if (copyTimer.current !== null) window.clearTimeout(copyTimer.current);
      copyTimer.current = window.setTimeout(() => setCopied(false), 1600);
    });
  };

  return (
    <div className="cdp-root" data-cdp-theme={themeId}>
      <div className="cdp-frame">
        {/* ── file bar ─────────────────────────────────────────────── */}
        <div className="cdp-filebar">
          <label className="cdp-lang" title="シンタックスハイライトの言語">
            <span className="cdp-dot" style={{ background: spec.dot }} />
            <select
              aria-label="言語"
              value={lang.explicit ?? ""}
              onChange={(e) => {
                const val = e.target.value;
                updatePayload((prev) => ({ ...prev, language: val }));
              }}
            >
              <option value="">Auto · {LANGS[lang.detected].label}</option>
              {SELECTABLE_LANGS.map((id) => (
                <option key={id} value={id}>
                  {LANGS[id].label}
                </option>
              ))}
            </select>
          </label>
          <input
            type="text"
            className="cdp-path"
            aria-label="ファイルパス"
            placeholder="path/to/file.ts"
            spellCheck={false}
            autoComplete="off"
            value={filePath}
            onChange={(e) => {
              const val = e.target.value;
              updatePayload((prev) => ({ ...prev, file_path: val }));
            }}
          />
          {diffView && <DiffStats added={diffView.parsed.added} removed={diffView.parsed.removed} />}
          <button
            type="button"
            className={copied ? "cdp-btn cdp-is-copied" : "cdp-btn"}
            onClick={handleCopy}
            disabled={!copyTarget}
            title={pane === "code" ? "コードをコピー" : "diff をコピー"}
          >
            {copied ? <Check size={13} /> : <Copy size={13} />}
            <span aria-live="polite">{copied ? "Copied!" : pane === "code" ? "Copy code" : "Copy diff"}</span>
          </button>
          <Seg label="表示モード" value={mode} options={MODE_OPTIONS} onChange={setMode} />
        </div>

        {/* ── view bar ─────────────────────────────────────────────── */}
        <div className="cdp-viewbar">
          {hasCode && hasDiff ? (
            <Seg label="表示するソース" value={pane} options={PANE_OPTIONS} onChange={setPaneChoice} />
          ) : (
            <span className="cdp-viewbar-title">{mode === "edit" ? "Source" : pane === "diff" ? "Diff" : "Code"}</span>
          )}
          <span className="cdp-spacer" />
          <div className="cdp-themes" role="group" aria-label="コード配色テーマ">
            {THEMES.map((t) => (
              <button
                key={t.id}
                type="button"
                className={t.id === themeId ? "cdp-swatch cdp-is-active" : "cdp-swatch"}
                style={{ background: `linear-gradient(135deg, ${t.bg} 50%, ${t.accent} 50%)` }}
                aria-label={t.label}
                aria-pressed={t.id === themeId}
                title={t.label}
                onClick={() => updatePayload((prev) => ({ ...prev, code_theme: t.id }))}
              />
            ))}
          </div>
          {mode === "view" && pane === "diff" && hasDiff && (
            <Seg label="Diff レイアウト" value={diffMode} options={DIFF_MODE_OPTIONS} onChange={setDiffMode} />
          )}
        </div>

        {/* ── body ─────────────────────────────────────────────────── */}
        {mode === "edit" ? (
          <div className="cdp-editors">
            <label className="cdp-field">
              <span className="cdp-field-label">Code</span>
              <textarea
                className="cdp-textarea"
                rows={10}
                spellCheck={false}
                placeholder="コードを貼り付け…"
                value={code}
                onChange={(e) => {
                  const val = e.target.value;
                  updatePayload((prev) => ({ ...prev, code: val }));
                }}
              />
            </label>
            <label className="cdp-field">
              <span className="cdp-field-label">Unified diff</span>
              <textarea
                className="cdp-textarea"
                rows={10}
                spellCheck={false}
                placeholder={"@@ -1,3 +1,3 @@\n context\n-oldLine()\n+newLine()"}
                value={diff}
                onChange={(e) => {
                  const val = e.target.value;
                  updatePayload((prev) => ({ ...prev, diff: val }));
                }}
              />
            </label>
          </div>
        ) : pane === "diff" && diffView ? (
          diffMode === "split" ? (
            <SplitDiff view={diffView} />
          ) : (
            <UnifiedDiff view={diffView} />
          )
        ) : hasCode ? (
          <CodePane code={code} spec={spec} />
        ) : (
          <div className="cdp-empty">
            <FileCode2 size={22} />
            <p>コードも diff もまだありません</p>
            <button type="button" className="cdp-btn" onClick={() => setMode("edit")}>
              <Pencil size={13} />
              <span>ソースを貼り付ける</span>
            </button>
          </div>
        )}
      </div>

      <label className="cdp-field cdp-notes">
        <span className="cdp-field-label">レビューメモ</span>
        <textarea
          className="cdp-textarea cdp-textarea-prose"
          rows={4}
          placeholder="変更意図やレビュー観点…"
          value={notes}
          onChange={(e) => {
            const val = e.target.value;
            updatePayload((prev) => ({ ...prev, notes: val }));
          }}
        />
      </label>
    </div>
  );
}

export const CodeDiffPlugin: CardPlugin<CodeDiffPayload> = {
  type: "code-diff",
  label: "Code & Diff",
  description: "シンタックスハイライト付きコードビューア + Split / Unified Diff (4 テーマ)",
  defaultPayload: () => ({
    file_path: "",
    language: "",
    code: "",
    diff: "",
    notes: "",
  }),
  BoardPreview: CodeDiffPreview,
  DetailView: CodeDiffDetail,
};
