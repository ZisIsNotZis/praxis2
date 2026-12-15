"use strict";

function element(tag, className, value) {
  const node = document.createElement(tag);
  if (className) node.className = className;
  if (value !== undefined) node.textContent = value;
  return node;
}

const dark = matchMedia("(prefers-color-scheme: dark)");
const extensions = {
  bash: "bash", sh: "bash", zsh: "bash", ps1: "powershell", bat: "dos", cmd: "dos",
  js: "javascript", mjs: "javascript", cjs: "javascript", jsx: "javascript", ts: "typescript",
  tsx: "typescript", py: "python", rs: "rust", go: "go", java: "java", kt: "kotlin", rb: "ruby",
  c: "c", h: "c", cpp: "cpp", hpp: "cpp", cs: "csharp", lua: "lua", sql: "sql",
  css: "css", html: "xml", htm: "xml", xml: "xml", svg: "xml", vue: "xml",
  json: "json", jsonl: "json", yaml: "yaml", yml: "yaml", toml: "ini", ini: "ini",
  md: "markdown", markdown: "markdown", diff: "diff", patch: "diff",
};

function languageFor(file) {
  if (typeof file !== "string") return "";
  const extension = /\.([a-zA-Z0-9]+)$/.exec(file)?.[1]?.toLowerCase();
  return Object.hasOwn(extensions, extension) ? extensions[extension] : "";
}

function highlight(node, text, language) {
  if (language && window.hljs?.getLanguage(language)) {
    node.innerHTML = hljs.highlight(text, { language, ignoreIllegals: true }).value;
    node.classList.add("hljs");
  } else {
    node.textContent = text;
  }
}

function pre(text, language) {
  const node = element("pre", "plain");
  if (language) {
    const code = element("code");
    highlight(code, text, language);
    node.append(code);
  } else {
    node.textContent = text;
  }
  return node;
}

let diagramLibrary;
let rowDiagram = 0;
let diagramQueue = Promise.resolve();

function mermaidLibrary() {
  if (!diagramLibrary) {
    diagramLibrary = new Promise((resolve, reject) => {
      const script = element("script");
      script.src = "/vendor/mermaid.js";
      script.onload = () => resolve(window.mermaid);
      script.onerror = reject;
      document.head.append(script);
    });
  }
  return diagramLibrary;
}

function drawDiagram(code) {
  const wrapper = code.parentNode;
  const source = code.textContent.replace(/^\s*---\s*\n[\s\S]*?\n---[ \t]*(?:\n|$)/, "")
    .replace(/%%\{[\s\S]*?\}%%/g, "");
  const id = "diagram-" + ++rowDiagram;
  wrapper.classList.add("diagram");
  diagramQueue = diagramQueue.then(async () => {
    if (!wrapper.isConnected) return;
    const mermaid = await mermaidLibrary();
    mermaid.initialize({ startOnLoad: false, securityLevel: "strict", theme: dark.matches ? "dark" : "default",
      htmlLabels: false, suppressErrorRendering: true, maxTextSize: 18000 });
    const { svg } = await mermaid.render(id, source);
    const figure = element("div", "diagram");
    figure.innerHTML = DOMPurify.sanitize(svg, {
      USE_PROFILES: { svg: true, svgFilters: true },
      FORBID_TAGS: ["foreignObject", "image", "a"],
    });
    if (figure.querySelector("svg")) {
      const follow = atBottom();
      wrapper.replaceWith(figure);
      if (follow) toBottom();
    }
  }).catch(() => {
    wrapper.title = "Diagram could not render; source retained";
  });
}

function markdown(text) {
  const body = element("div", "markdown");
  if (!window.marked || !window.DOMPurify) {
    body.classList.add("plain");
    body.textContent = text;
    return body;
  }
  body.innerHTML = DOMPurify.sanitize(marked.parse(text, { gfm: true }), {
    USE_PROFILES: { html: true },
    FORBID_TAGS: ["style", "form", "button", "textarea", "iframe", "object", "embed"],
    FORBID_ATTR: ["style", "autofocus"],
  });
  for (const link of body.querySelectorAll("a[href]")) {
    link.target = "_blank";
    link.rel = "noopener noreferrer";
  }
  for (const image of body.querySelectorAll("img")) image.loading = "lazy";
  for (const code of body.querySelectorAll("pre > code")) {
    const language = [...code.classList].find((name) => name.startsWith("language-"))?.slice(9);
    if (language === "mermaid") drawDiagram(code);
    else highlight(code, code.textContent, language);
  }
  return body;
}

function appendContent(parent, value, format) {
  if (typeof value === "string" && value) {
    parent.append(format === "markdown" ? markdown(value) : pre(value, format));
  }
  if (!Array.isArray(value)) return;
  for (const part of value) {
    if (part.type === "text") appendContent(parent, part.text, format);
    if (/^data:image\/(png|jpeg|gif|webp);base64,/.test(part.image_url?.url || "")) {
      const image = element("img");
      image.loading = "lazy";
      image.src = part.image_url.url;
      image.alt = "Image from the trajectory";
      parent.append(image);
    }
  }
}

function fold(key, title, summary, body, opened) {
  const details = element("details", "fold");
  details.dataset.key = key;
  const line = element("summary");
  line.append(element("span", "fold-title", title));
  if (summary) {
    const text = element("span", "fold-preview", summary);
    text.title = summary;
    line.append(text);
  }
  details.append(line);
  function populate() {
    if (details.open && details.childElementCount === 1) {
      const content = element("div", "fold-body");
      body(content);
      details.append(content);
    }
  }
  details.addEventListener("toggle", populate);
  if (opened.has(key)) {
    details.open = true;
    populate();
  }
  return details;
}

function toolLanguage(name, args, result) {
  if (name === "git_diff") return "diff";
  if (["read", "write", "edit"].includes(name)) return languageFor(args.file ?? args.path);
  if (name !== "grep") return "";
  const formats = new Set((Array.isArray(args.globs) ? args.globs : []).map(languageFor).filter(Boolean));
  if (formats.size === 1) return formats.values().next().value;
  const file = /^(.+?):\d+:/.exec(typeof result === "string" ? result : "")?.[1];
  return languageFor(file);
}

function toolArguments(raw, args) {
  if (!args || typeof args !== "object" || Array.isArray(args) || !Object.keys(args).length) return raw;
  return Object.entries(args).map(([name, value]) => `${JSON.stringify(name)}: ${JSON.stringify(value)}`).join("\n");
}

function renderTool(call, result, opened) {
  const { name, arguments: raw } = call.function;
  let args = {};
  try { args = JSON.parse(raw) || {}; } catch { /* preserve the raw arguments */ }
  const resultContent = result?.content;
  const failed = typeof resultContent === "string" && resultContent.startsWith("error:");
  const summary = (raw || "").replace(/\s+/g, " ");
  const group = fold("tool:" + call.id, name, summary, (body) => {
    if (raw) body.append(pre(toolArguments(raw, args), "json"));
    const language = toolLanguage(name, args, resultContent);
    if (language && name === "write" && Array.isArray(args.ranges)) {
      args.ranges.forEach((range) => appendContent(body, range.text, language));
    }
    if (language && name === "edit" && Array.isArray(args.replacements)) {
      args.replacements.forEach((edit) => appendContent(body, edit.replacement, language));
    }
    body.append(element("div", "result-label", "Result"));
    appendContent(body, resultContent ?? "No result yet", failed ? "" : name === "fetch" ? "markdown" : language);
  }, opened);
  if (failed) group.querySelector("summary").classList.add("error");
  return group;
}

const eventLabels = {
  outcome: "Result", progress: "Update", input: "User", memory: "Working memory", ring: "Wake", process: "Process output", tool_image: "Image", agent_paused: "Pause notice",
  interrupted_tools: "Tool review", work_confirmation_invalid: "Completion confirmation canceled",
  task_assignment: "Goal", task_delivery: "Result", agent_message: "Update", memory_timer: "Reminder", work_control: "Control",
  task_withdrawn: "Withdrawal", work_withdrawn: "Withdrawal",
};
const hiddenKinds = new Set(["initial_context", "context_binding", "agent_status", "process_status"]);

function displayTimestamp(time) {
  const pad = (value, size = 2) => String(value).padStart(size, "0");
  return `${time.getFullYear()}-${pad(time.getMonth() + 1)}-${pad(time.getDate())} ${pad(time.getHours())}:${pad(time.getMinutes())}:${pad(time.getSeconds())}.${pad(time.getMilliseconds(), 3)}`;
}

function renderEntry(entry, index, toolRows, opened) {
  const discarded = entry.kind === "usage" && entry.model_reply;
  if (discarded || (entry.kind === "error" && entry.model_reply)) {
    let summary = entry.content;
    if (discarded) {
      const reason = entry.content === "The confirmation reply was superseded by new input" ? "New input arrived during confirmation"
        : entry.content === "Tool execution superseded by stop" ? "Stop requested" : entry.content;
      const {prompt_tokens: input, completion_tokens: output} = entry.usage || {};
      const counts = [input, output].every(Number.isInteger)
        ? `Input ${input.toLocaleString()} · Output ${output.toLocaleString()} tokens` : "";
      summary = [entry.time && displayTimestamp(new Date(entry.time)), reason, counts].filter(Boolean).join(" · ");
    }
    return fold("rejected:" + index, discarded ? "Discarded reply" : "Incomplete reply", summary, (body) => {
      const reply = entry.model_reply;
      if (reply.reasoning_content) body.append(pre(reply.reasoning_content));
      appendContent(body, reply.content, "markdown");
      const result = discarded ? {content: "This reply was discarded before any tools ran."} : null;
      for (const call of reply.tool_calls || []) body.append(renderTool(call, result, opened));
    }, opened);
  }
  if (entry.role === "_meta" || hiddenKinds.has(entry.kind)) return null;
  const item = element("article", "event");
  if (entry.role === "tool") item.dataset.toolResultId = entry.tool_call_id;
  const head = element("div", "event-head");
  let name = eventLabels[entry.kind] || ({ assistant: "Assistant", compact: "Compaction", tool: entry.name })[entry.role] ||
    entry.source_relative || entry.role;
  if (entry.kind === "input" && entry.source === "supervisor") name = "Supervisor";
  if (entry.source_relative && entry.role !== "compact" && entry.source_relative !== name) {
    name += " · " + entry.source_relative;
  }
  const time = entry.time ? new Date(entry.time) : null;
  const clock = element("time", "", time ? displayTimestamp(time) : "");
  if (time) {
    clock.dateTime = entry.time;
    clock.title = displayTimestamp(time);
  }
  head.append(clock, element("strong", "role role-" + (entry.kind || entry.role), name));
  item.append(head);
  if (entry.reasoning_content) {
    item.append(fold("think:" + index, "Reasoning", "", (body) =>
      body.append(pre(entry.reasoning_content)), opened));
  }
  if (entry.role === "compact" || entry.kind === "memory") {
    item.replaceChildren(fold("row:" + index, clock.textContent, name, (body) =>
      appendContent(body, entry.content, "markdown"), opened));
  } else if (entry.kind === "process" && typeof entry.content === "string") {
    item.replaceChildren(fold("row:" + index, clock.textContent, entry.content.split("\n", 1)[0], (body) =>
      appendContent(body, entry.content, ""), opened));
  } else if (entry.kind === "ring") {
    const inline = element("span", "event-inline", entry.content);
    inline.title = entry.content;
    head.append(inline);
  } else if (entry.kind === "task_delivery" && typeof entry.content === "string") {
    let result = entry.content;
    if (entry.source_relative) {
      const prefix = `\n\n${entry.source_relative}'s `;
      const markerStart = entry.content.indexOf(prefix);
      const markerEnd = markerStart < 0 ? -1 : entry.content.indexOf("working memory:\n", markerStart);
      if (markerEnd >= 0) result = entry.content.slice(markerEnd + "working memory:\n".length);
    }
    item.append(markdown(result));
    const source = {
      kind: entry.kind,
      source: entry.source,
      source_relative: entry.source_relative,
      task_ids: entry.task_ids,
      task_status: entry.task_status,
      raw_content: entry.content,
    };
    item.append(fold("source:" + index, "Source record", "Raw receipt and identifiers", (body) => {
      body.append(pre(JSON.stringify(source, null, 2), "json"));
    }, opened));
  } else {
    const formatted = entry.role === "assistant" || entry.kind === "input";
    appendContent(item, entry.content, formatted ? "markdown" : "");
  }
  for (const call of entry.tool_calls || []) item.append(renderTool(call, toolRows.get(call.id), opened));
  return item;
}

function renderRows(entries, start, opened = new Set(), nextResults = []) {
  const paired = new Map(nextResults.map((entry) => [entry.tool_call_id, entry]));
  const called = new Set();
  for (const entry of entries) {
    if (entry.role === "tool") paired.set(entry.tool_call_id, entry);
    for (const call of entry.tool_calls || []) called.add(call.id);
  }
  const fragment = document.createDocumentFragment();
  entries.forEach((entry, index) => {
    if (entry.role === "tool" && called.has(entry.tool_call_id)) return;
    const node = renderEntry(entry, start + index, paired, opened);
    if (node) fragment.append(node);
  });
  return fragment;
}
