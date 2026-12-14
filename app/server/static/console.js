"use strict";
const $ = (id) => document.getElementById(id);
function el(tag, text, cls) {
  const node = document.createElement(tag);
  if (text != null) node.textContent = text;
  if (cls) node.className = cls;
  return node;
}
function icon(name) {
  const ns = "http://www.w3.org/2000/svg";
  const svg = document.createElementNS(ns, "svg"),
    use = document.createElementNS(ns, "use");
  use.setAttribute("href", "#" + name);
  svg.append(use);
  return svg;
}
let auth = "",
  state,
  dirty = false,
  timer,
  mode,
  revision = 0;
function notice(text, bad = false) {
  clearTimeout(timer);
  $("toast").hidden = false;
  $("toast").textContent = text;
  $("toast").className = bad ? "bad" : "";
  timer = setTimeout(() => ($("toast").hidden = true), 4800);
}
function logout() {
  revision++;
  auth = "";
  state = null;
  dirty = false;
  document.querySelectorAll("dialog[open]").forEach((d) => d.close());
  $("console").hidden = true;
  $("login").hidden = false;
  $("password").value = "";
  $("password").focus();
  for (const id of ["discovered", "rows", "models", "tokens", "stats", "usage"])
    $(id).replaceChildren();
}
async function api(path, method = "GET", data) {
  const session = auth;
  const binary = data instanceof Blob;
  const response = await fetch("/admin/api/" + path, {
    method,
    cache: "no-store",
    credentials: "omit",
    redirect: "error",
    headers: {
      Authorization: "Bearer " + session,
      "Content-Type": binary ? "application/octet-stream" : "application/json",
    },
    body: binary ? data : data ? JSON.stringify(data) : undefined,
  });
  if (session !== auth) throw Error("已退出登录");
  const content = await response.json();
  if (!response.ok) {
    if (response.status === 401) logout();
    throw Error(content.error?.message || "请求失败");
  }
  return content;
}
async function run(task, button) {
  if (button) button.disabled = true;
  try {
    await task();
  } catch (e) {
    if ($("entry").open) $("guide").textContent = e.message;
    else if ($("login").hidden) notice(e.message, true);
    else $("error").textContent = e.message;
  } finally {
    if (button) button.disabled = false;
  }
}
function button(label, fn, cls) {
  let node = el("button", label, cls);
  node.onclick = () => run(fn, node);
  return node;
}
function select(name) {
  document.querySelectorAll("nav button").forEach((b) => {
    const on = b.dataset.page === name;
    b.classList.toggle("on", on);
    if (on) $("title").textContent = b.textContent;
    $(b.dataset.page).hidden = !on;
  });
}
function empty(glyph, title, subtitle) {
  const box = el("div", null, "empty");
  box.append(icon(glyph), el("b", title), el("span", subtitle));
  return box;
}
function stat(label, value, hint, glyph) {
  const box = el("div", null, "stat"),
    num = el("strong", value),
    caption = el("div", label);
  caption.append(icon(glyph));
  num.append(el("small", " " + hint));
  box.append(caption, num);
  return box;
}
function meter(label, n, total) {
  const box = el("div", null, "meter"),
    bar = el("progress");
  const size = (x) =>
    x >= 1073741824
      ? (x / 1073741824).toFixed(1) + " GiB"
      : (x / 1048576).toFixed(2) + " MiB";
  bar.max = total;
  bar.value = n;
  bar.setAttribute("aria-label", label);
  box.append(el("b", label), el("small", size(n) + " / " + size(total)), bar);
  return box;
}
const statusText = {
  missing: "等待凭证",
  invalid: "文件格式或权限错误",
  checking: "检查中",
  failed: "连接失败",
  offline: "离线",
  waiting: "等待空闲",
  ready: "待重连",
};
function rowFor(account) {
  const { id, healthy, enabled, managed, busy, status, source } = account;
  const row = el("div", null, "row"),
    info = el("div"),
    actions = el("div", null, "actions");
  info.append(
    el("b", id),
    el(
      "small",
      managed
        ? "accounts/" + id + ".cookie"
        : source === "guest"
          ? "访客"
          : "服务端配置",
    ),
  );
  const badge = el(
    "span",
    !enabled ? "已停用" : healthy ? "已连接" : statusText[status] || "未连接",
    "pill " + (!enabled ? "" : healthy ? "ok" : "warn"),
  );
  async function act(action) {
    if (
      action === "remove" &&
      !confirm(
        "移除账号 " + id + "？凭证文件将保留，关联的远端清理任务可能无法完成。",
      )
    )
      return;
    const result = await api(
      "accounts/" + encodeURIComponent(id) + "/" + action,
      "POST",
    );
    await refresh();
    notice(
      statusText[result.status] && result.status !== "ready"
        ? statusText[result.status]
        : "账号已更新",
    );
  }
  if (enabled && managed) {
    const missing = status === "missing";
    const upload = button(
      missing ? "导入凭证" : "更新凭证",
      () => openCredential(id, !missing),
      missing ? "primary" : "",
    );
    upload.disabled = !!busy || status === "checking";
    actions.append(upload);
  }
  if (enabled) actions.append(button("重新检查", () => act("check")));
  actions.append(
    button(enabled ? "停用" : "启用", () =>
      act(enabled ? "disable" : "enable"),
    ),
  );
  if (managed && !enabled)
    actions.append(button("移除", () => act("remove"), "danger"));
  row.append(info, badge, el("small", busy + " 个请求"), actions);
  return row;
}
function fill() {
  for (const [key, value] of Object.entries(state.settings)) {
    const input = $("preferences").elements.namedItem(key);
    if (input.type === "checkbox") input.checked = value;
    else input.value = value;
  }
  dirty = false;
}
function render() {
  const { accounts, models, keys, traffic, settings, storage } = state;
  $("upload-info").textContent =
    "独立上传的文件按调用密钥隔离，保留 " +
    state.upload_ttl_hours +
    " 小时。文件库总容量 " +
    state.upload_store_bytes / 1e9 +
    " GB。JSON 请求体上限为 " +
    (state.json_body_bytes
      ? state.json_body_bytes / 1048576 + " MiB"
      : "无限制") +
    "，其中包含 Base64 编码开销。";
  $("stats").replaceChildren(
    stat(
      "在线账号",
      accounts.filter((a) => a.healthy).length,
      "/ " + accounts.length,
      "people",
    ),
    stat("处理中", traffic.active, "/ " + settings.max_concurrent, "pulse"),
    stat("已接收请求", traffic.accepted, "次", "tune"),
    stat("触发限流", traffic.rejected, "次", "key"),
  );
  $("auto").textContent =
    "凭证文件每 30 秒同步一次 · 会话自动续期" +
    (state.auto_refresh ? "已开启" : "已关闭");
  $("discovered").replaceChildren();
  for (const name of state.available_files) {
    const box = el("div", null, "row");
    box.append(
      el("b", "发现凭证文件 · " + name + ".cookie"),
      button("加载并验证", async () => {
        await api("accounts", "POST", { name });
        await refresh();
      }),
    );
    $("discovered").append(box);
  }
  $("rows").replaceChildren(...accounts.map(rowFor));
  if (!accounts.length && !state.available_files.length)
    $("rows").append(
      empty(
        "people",
        "尚未添加账号",
        "添加账号后，粘贴已有的 Cookie 值或选择凭证文件即可验证连接。",
      ),
    );
  $("models").replaceChildren(...models.map((name) => el("code", name)));
  if (!models.length) $("models").append(el("small", "暂无可用模型"));
  $("tokens").replaceChildren();
  for (const name of keys) {
    const row = el("div", null, "row");
    row.append(
      el("b", name),
      button(
        "撤销",
        async () => {
          if (!confirm("撤销 " + name + " 的调用权限？此操作无法撤回。"))
            return;
          await api("keys/" + encodeURIComponent(name), "DELETE");
          await refresh();
          notice("已撤销密钥");
        },
        "danger",
      ),
    );
    $("tokens").append(row);
  }
  if (!keys.length)
    $("tokens").append(
      empty("key", "尚未签发独立密钥", "主密钥不会在此显示。"),
    );
  $("usage").replaceChildren(
    meter("会话数据库", storage.used_bytes || 0, storage.max_bytes || 1),
    meter("生成媒体", state.media_bytes, state.media_max),
  );
  if (storage.write_failed || !storage.max_bytes || storage.used_percent >= 95)
    $("usage").append(
      el("p", "会话库异常或接近容量上限，请检查磁盘与数据库配置。"),
    );
  $("queue").textContent =
    "待处理 " +
    state.pending +
    " 项，失败 " +
    (storage.failed_deletions || 0) +
    " 项。数据库累计写入失败 " +
    (storage.failures || 0) +
    " 次。";
  $("retry").disabled = !storage.failed_deletions;
  if (!dirty) fill();
  $("updated").textContent =
    "更新于 " + new Date().toLocaleTimeString("zh-CN") + " · 本次启动以来";
}
async function refresh() {
  const id = ++revision;
  const result = await api("state");
  if (revision !== id || !auth) return;
  state = result;
  render();
}
$("signin").onsubmit = (e) => {
  e.preventDefault();
  $("error").textContent = "";
  if (!window.isSecureContext) {
    $("error").textContent = "请通过 HTTPS 或本机回环地址访问";
    return;
  }
  auth = $("password").value.trim();
  $("password").value = "";
  run(async () => {
    await refresh();
    if (!state) return;
    $("login").hidden = true;
    $("console").hidden = false;
    select("accounts");
  }, e.submitter);
};
$("host").textContent = location.host;
$("endpoint").value = location.origin + "/v1";
$("reload").onclick = () => run(refresh, $("reload"));
$("logout").onclick = logout;
document
  .querySelectorAll("nav button")
  .forEach((b) => (b.onclick = () => select(b.dataset.page)));
function openEntry(kind) {
  mode = kind;
  const key = kind === "keys";
  $("name").value = "";
  $("name").placeholder = key ? "例如 dev" : "例如 work 或 user@example.com";
  $("prompt").textContent = key ? "签发调用密钥" : "添加账号";
  $("label").textContent = key ? "密钥名称" : "账号 ID 或邮箱";
  guide();
  $("entry").showModal();
}
function guide() {
  const input = $("name");
  const name = input.value.trim();
  const key = mode === "keys";
  const pattern = new RegExp(key ? state.key_pattern : state.account_pattern);
  const short = "1–48 位英文字母、数字、短横线或下划线";
  let error = "";
  if (!name) error = key ? "请输入密钥名称" : "请输入账号 ID 或邮箱";
  else if (!key && name.length > state.account_max_length)
    error = "邮箱最多可用 " + state.account_max_length + " 个字符";
  else if (!pattern.test(name))
    error = key
      ? "密钥名称限用 " + short
      : "请输入常用邮箱格式（如 user@example.com），或使用短名（" +
        short +
        "）。";
  input.setCustomValidity(error);
  $("guide").textContent =
    input.value && error
      ? error
      : key
        ? "名称限用 " + short + "。密钥仅在创建成功后显示一次。"
        : "短名或邮箱仅用于标识账号。登记后可直接粘贴 Cookie 或选择文件。已有同名凭证的账号会自动验证。";
}
$("name").oninput = guide;
$("add").onclick = () => openEntry("accounts");
$("issue").onclick = () => openEntry("keys");
document
  .querySelectorAll("[data-close]")
  .forEach((b) => (b.onclick = () => b.closest("dialog").close()));
$("issued").onclose = () => ($("once").value = "");
$("copy").onclick = () =>
  run(async () => {
    await navigator.clipboard.writeText($("once").value);
    $("copy").textContent = "已复制";
  });
$("create").onsubmit = (e) => {
  e.preventDefault();
  run(async () => {
    const name = $("name").value.trim();
    const result = await api(mode, "POST", { name });
    $("entry").close();
    if (result.key) {
      $("once").value = result.key;
      $("copy").textContent = "复制";
      $("issued").showModal();
    } else if (result.status === "missing") {
      openCredential(name, false);
    } else
      notice(
        "已登记账号 · " +
          (result.status === "ready" ? "已连接" : statusText[result.status]),
      );
    await refresh();
  }, e.submitter);
};
const credential = $("credential");
const credentialForm = $("import");
const pasted = $("credential-value");
const selected = $("credential-file");
function selectMethod(file) {
  credentialForm.reset();
  $("credential-error").hidden = true;
  $("paste-method").setAttribute("aria-pressed", String(!file));
  $("file-method").setAttribute("aria-pressed", String(file));
  $("paste-panel").hidden = file;
  $("file-panel").hidden = !file;
  pasted.disabled = file;
  selected.disabled = !file;
  (file ? selected : pasted).focus();
}
function openCredential(id, replace) {
  $("credential-title").textContent = replace ? "更新凭证" : "导入凭证";
  $("credential-account").textContent = id;
  $("credential-note").textContent =
    "仅使用该账号已授权的凭证，最多 64 KiB。验证成功后，" +
    (replace ? "将替换服务器上的原凭证。" : "将自动保存到服务器的私有目录。");
  credentialForm.onsubmit = (event) => {
    event.preventDefault();
    submitCredential(id, replace);
  };
  credential.showModal();
  selectMethod(false);
}
$("paste-method").onclick = () => selectMethod(false);
$("file-method").onclick = () => selectMethod(true);
credential.onclose = () => {
  credentialForm.reset();
  credentialForm.onsubmit = null;
  $("credential-account").textContent = "";
};
credential.oncancel = (event) => {
  if ($("save-credential").disabled) event.preventDefault();
};
async function submitCredential(id, replace) {
  const submit = $("save-credential");
  if (submit.disabled) return;
  const file = !selected.disabled;
  const data = file ? selected.files[0] : new Blob([pasted.value.trim()]);
  const error = $("credential-error");
  error.hidden = true;
  if (!data?.size || data.size > state.credential_max_bytes) {
    error.textContent = !data?.size
      ? file
        ? "请选择非空的凭证文件"
        : "请粘贴 Cookie 值"
      : "凭证不能超过 64 KiB";
    error.hidden = false;
    return;
  }
  const controls = credentialForm.querySelectorAll("button, input");
  controls.forEach((node) => (node.disabled = true));
  submit.textContent = "正在验证…";
  credentialForm.reset();
  try {
    await api(
      "accounts/" +
        encodeURIComponent(id) +
        "/credential" +
        (replace ? "?replace=true" : ""),
      "PUT",
      data,
    );
    credential.close();
    notice("凭证已保存，账号已连接");
  } catch (e) {
    error.textContent = e.message;
    error.hidden = false;
  } finally {
    submit.textContent = "验证并保存";
    controls.forEach((node) => (node.disabled = false));
    selected.disabled = !file;
    pasted.disabled = file;
  }
  if (auth) await run(refresh);
}
$("preferences").oninput = () => (dirty = true);
$("reset").onclick = fill;
$("preferences").onsubmit = (e) => {
  e.preventDefault();
  const data = {};
  for (const key of Object.keys(state.settings)) {
    const input = e.target.elements.namedItem(key);
    data[key] =
      input.type === "checkbox"
        ? input.checked
        : input.type === "number"
          ? input.valueAsNumber
          : input.value;
  }
  if (
    (data.chat_mode !== state.settings.chat_mode ||
      data.auto_delete_ttl !== state.settings.auto_delete_ttl ||
      data.retention_days !== state.settings.retention_days) &&
    !confirm("确认更改保留策略？已过期的记录和媒体可能在下次清理时被删除。")
  )
    return;
  run(async () => {
    await api("settings", "PUT", data);
    dirty = false;
    await refresh();
    notice("设置已保存并生效");
  }, e.submitter);
};
$("retry").onclick = () =>
  run(async () => {
    if (confirm("重新尝试从 Google 账号删除这些已过期的会话？")) {
      await api("retry", "POST");
      await refresh();
      notice("已提交重试");
    }
  });
setInterval(() => {
  if (
    auth &&
    state &&
    !document.hidden &&
    !document.querySelector("dialog[open]")
  )
    run(refresh);
}, 15000);
