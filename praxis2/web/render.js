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
    wrapper.title = "图表无法渲染，保留源代码";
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
      image.alt = "轨迹中的图像";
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
    body.append(element("div", "result-label", "结果"));
    appendContent(body, resultContent ?? "尚无结果", failed ? "" : name === "fetch" ? "markdown" : language);
  }, opened);
  if (failed) group.querySelector("summary").classList.add("error");
  return group;
}

const eventLabels = {
  input: "用户", memory: "工作记忆", ring: "唤醒", process: "进程输出", tool_image: "图像", agent_paused: "暂停提醒",
  interrupted_tools: "工具复核", work_confirmation_invalid: "收尾确认取消",
  task_assignment: "工单", task_delivery: "交付", agent_message: "消息", memory_timer: "提醒", work_control: "控制指令",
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
      const reason = entry.content === "The confirmation reply was superseded by new input" ? "收尾期间收到新信息"
        : entry.content === "Tool execution superseded by stop" ? "收到停止请求" : entry.content;
      const {prompt_tokens: input, completion_tokens: output} = entry.usage || {};
      const counts = [input, output].every(Number.isInteger)
        ? `输入 ${input.toLocaleString()} · 输出 ${output.toLocaleString()} tokens` : "";
      summary = [entry.time && displayTimestamp(new Date(entry.time)), reason, counts].filter(Boolean).join(" · ");
    }
    return fold("rejected:" + index, discarded ? "已作废的回复" : "未完成的回复", summary, (body) => {
      const reply = entry.model_reply;
      if (reply.reasoning_content) body.append(pre(reply.reasoning_content));
      appendContent(body, reply.content, "markdown");
      const result = discarded ? {content: "本次回复已作废，工具未执行。"} : null;
      for (const call of reply.tool_calls || []) body.append(renderTool(call, result, opened));
    }, opened);
  }
  if (entry.role === "_meta" || hiddenKinds.has(entry.kind)) return null;
  const item = element("article", "event");
  if (entry.role === "tool") item.dataset.toolResultId = entry.tool_call_id;
  const head = element("div", "event-head");
  let name = eventLabels[entry.kind] || ({ assistant: "助理", compact: "压缩", tool: entry.name })[entry.role] ||
    entry.source_relative || entry.role;
  if (entry.kind === "input" && entry.source === "supervisor") name = "监督";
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
    item.append(fold("think:" + index, "思考", "", (body) =>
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
