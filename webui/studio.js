const el = id => document.getElementById(id);
const fields = ["cloning_mode", "style", "cfg_value", "inference_timesteps", "denoise",
  "normalize", "keep_wav", "postprocess_speed", "bitrate_kbps", "device", "temperature",
  "sway_sampling_coef", "min_len", "max_len", "retry_badcase_ratio_threshold", "seed",
  "max_retries", "use_cfg_zero_star", "streaming", "retry_badcase"];
const numberFields = new Set(["cfg_value", "inference_timesteps", "postprocess_speed", "bitrate_kbps",
  "temperature", "sway_sampling_coef", "min_len", "max_len", "retry_badcase_ratio_threshold",
  "seed", "max_retries"]);
const stateNames = {queued: "等待生成", running: "处理中", pending: "待生成", generating: "生成中",
  passed: "质检通过", failed: "质检未通过", needs_review: "片段待检查", interrupted: "已中断",
  error: "生成失败", complete: "已导出"};
let config, voices = [], selectedVoice, currentJob, historyJob, activeTab = "compose";
let currentTitle, historyTitle, sourceIsMarkdown = true;
let selectedScript = "long", scripts = {long: "", test: ""}, renderedJob = "";
const markdownByTab = {long: true, test: true};
let jobsRequest = 0;
let loadingVoice = false;

const publicStatus = text => String(text || "");

function note(text, error = false) {
  const box = el("notice");
  box.textContent = publicStatus(text);
  box.hidden = !text;
  box.classList.toggle("error", error);
}

async function api(path, method = "GET", value) {
  const options = {method, headers: {"x-voice-studio": "1"}};
  if (value instanceof FormData) options.body = value;
  else if (value !== undefined) {
    options.headers["Content-Type"] = "application/json";
    options.body = JSON.stringify(value);
  }
  const response = await fetch("/api" + path, options);
  if (!response.ok) {
    const result = await response.json().catch(() => ({}));
    throw new Error(typeof result.detail === "string" ? result.detail : `请求失败（${response.status}）`);
  }
  return response.json();
}

function on(id, handler, event = "click") {
  const control = el(id);
  control.addEventListener(event, async e => {
    try {
      if (event === "click" && control.tagName === "BUTTON") control.disabled = true;
      await handler(e);
    } catch (error) {
      note(error.message, true);
    } finally {
      if (event === "click" && control.tagName === "BUTTON") control.disabled = false;
    }
  });
}

function button(text, action, detail) {
  const item = document.createElement("button");
  item.type = "button";
  item.textContent = text;
  if (detail) {
    const sub = document.createElement("small");
    sub.textContent = detail;
    item.append(sub);
  }
  item.addEventListener("click", async () => {
    try { await action(); } catch (error) { note(error.message, true); }
  });
  return item;
}

function show(tab) {
  activeTab = tab;
  document.querySelectorAll("nav button").forEach(item => {
    item.classList.toggle("selected", item.dataset.tab === tab);
  });
  document.querySelectorAll(".view").forEach(view => { view.hidden = view.id !== tab; });
}

function displaySettings() {
  for (const key of ["cfg_value", "inference_timesteps"]) el(key + "-display").value = el(key).value;
  el("style-field").hidden = el("cloning_mode").value !== "controllable";
  el("max_retries").disabled = !el("retry_badcase").checked;
}

function fillSettings(data) {
  for (const key of fields) {
    const element = el(key);
    const value = Object.hasOwn(data, key) ? data[key] : config[key];
    if (element.type === "checkbox") element.checked = value;
    else element.value = value ?? "";
  }
  el("voice-select").value = data.voice_id || el("voice-select").value;
  displaySettings();
}

function values() {
  const result = {};
  for (const key of fields) {
    const input = el(key);
    if (numberFields.has(key) && input.type === "number") {
      const value = input.valueAsNumber;
      const optional = key === "seed" && input.value === "" && !input.validity.badInput;
      if (!optional && (!Number.isFinite(value) || input.validity.rangeUnderflow ||
          input.validity.rangeOverflow || (input.step === "1" && !Number.isInteger(value)))) {
        const label = input.labels[0]?.textContent.trim() || key;
        throw new Error(`${label}须填写 ${input.min} 至 ${input.max} 之间的数值。`);
      }
    }
    result[key] = input.type === "checkbox" ? input.checked :
      numberFields.has(key) ? (input.value === "" ? null : Number(input.value)) :
      key === "style" ? input.value : input.value.trim() || null;
  }
  if (result.min_len >= result.max_len) throw new Error("最少生成帧数必须小于最多生成帧数。");
  return result;
}

async function refreshVoices() {
  const previous = el("voice-select").value;
  voices = await api("/voices");
  el("voice-select").replaceChildren(new Option("请选择参考录音", ""), ...voices.map(v => new Option(v.name, v.id)));
  el("voice-select").value = voices.some(v => v.id === previous) ? previous :
    config.voice_id || "";
  renderVoices();
}

function renderVoices() {
  el("voice-list").replaceChildren(...voices.map(voice => {
    const row = button(voice.name, () => showVoice(voice),
      voice.id === config.voice_id ? "默认参考录音" : "");
    row.classList.toggle("selected", selectedVoice?.id === voice.id);
    return row;
  }));
  if (!voices.length) el("voice-list").textContent = "声音库暂无录音。";
}

function showVoice(voice) {
  selectedVoice = voice;
  el("voice-detail").hidden = false;
  el("voice-name").textContent = voice.name;
  el("voice-new-name").value = voice.name;
  const quality = voice.quality;
  const box = el("reference-quality");
  box.replaceChildren();
  if (quality?.seconds !== undefined) {
    const measurements = document.createElement("p");
    measurements.textContent = `${quality.seconds} 秒 · 峰值 ${quality.peak_dbfs} dBFS · 平均电平 ${quality.rms_dbfs} dBFS`;
    box.append(measurements);
    for (const warning of quality.warnings) {
      const line = document.createElement("p");
      line.className = "issues";
      line.textContent = warning;
      box.append(line);
    }
  }
  el("voice-player").src = `/api/voices/${voice.id}/audio`;
  el("transcript").value = voice.transcript;
  renderVoices();
}

function activeVoice() {
  if (loadingVoice) throw new Error("正在读取所选档案的参数，请稍候。");
  const id = el("voice-select").value;
  if (!id) throw new Error("请先导入并选择已授权的声音档案。");
  return id;
}

function presetsPath() { return `/voices/${activeVoice()}/presets`; }

async function refreshPresets() {
  const presets = el("voice-select").value ? await api(presetsPath()) : [];
  el("presets").replaceChildren(new Option("选择预设", ""), ...presets.map(p => new Option(p.name, p.id)));
}

function audio(url) {
  const player = document.createElement("audio");
  player.controls = true;
  player.preload = "metadata";
  player.src = url;
  return player;
}

function renderOutput(element, job, showRecovery = false) {
  const file = job.state === "complete" ? job.output : null;
  const needsReview = job.state === "needs_review";
  const stopped = ["error", "interrupted"].includes(job.state);
  const recovering = needsReview || stopped;
  const canMerge = job.done === job.total;
  const message = needsReview ? `还有 ${job.total - job.done} 段待检查。重新生成这些片段后会自动合并。` :
    stopped && canMerge ? "分段已齐备。续跑任务即可再次合并。" :
    stopped ? "续跑并通过剩余片段质检后会自动合并。" :
    canMerge ? "正在按文案顺序合并…" : "全部片段通过质检后会自动合并。";
  const key = JSON.stringify([job.id, file, file ? job.total : message]);
  if (element.dataset.output === key) return;
  element.dataset.output = key;
  element.replaceChildren();
  const label = document.createElement("strong");
  label.textContent = file && job.total > 1 ? `AI 合成音频 · 已合并 ${job.total} 段` : "AI 合成音频";
  element.append(label);
  if (!file) {
    const status = document.createElement("p");
    status.className = "hint";
    status.textContent = message;
    element.append(status);
    if (recovering && showRecovery) {
      const actions = document.createElement("div");
      actions.className = "output-actions";
      actions.append(button("查看任务与质检", () => selectJob(job.id)));
      element.append(actions);
    }
    return;
  }
  const url = `/api/jobs/${job.id}/audio`;
  const player = audio(url);
  player.setAttribute("aria-label", "整篇音频");
  const download = document.createElement("a");
  download.href = url + "?download=true";
  download.className = "download";
  download.textContent = "下载整篇 MP3";
  element.append(player, download);
}

function renderCurrent(job) {
  currentTitle = job.title;
  el("current").hidden = false;
  el("job-stage").textContent = publicStatus(job.error || job.stage);
  el("job-progress-text").textContent = `${job.done} / ${job.total} 段`;
  el("job-progress").max = job.total;
  el("job-progress").value = job.done;
  renderOutput(el("current-output"), job, true);
}

function renderDetails(job) {
  historyTitle = job.title;
  el("job-detail").hidden = false;
  el("history-title").textContent = job.title;
  el("history-stage").textContent = `${publicStatus(job.error || job.stage)} · ${job.done} / ${job.total} 段`;
  el("resume-job").hidden = job.active_in_ui || job.state === "complete";
  el("resume-job").textContent = job.done === job.total ? "重新合并" : "续跑任务";
  renderOutput(el("history-output"), job);
  const key = JSON.stringify([job.id, job.parts, job.active_in_ui]);
  if (key === renderedJob) return;
  renderedJob = key;
  const opened = new Set([...el("segments").querySelectorAll("details[open]")].map(x => x.dataset.number));
  el("segments").replaceChildren(...job.parts.map(part => {
    const group = document.createElement("details");
    group.className = "segment";
    group.dataset.number = part.number;
    group.open = opened.has(String(part.number));
    const summary = document.createElement("summary");
    summary.textContent = `第 ${part.number} 段 · ${stateNames[part.state] || part.state}`;
    const text = document.createElement("p");
    text.textContent = part.text;
    group.append(summary, text);
    const quality = part.quality;
    if (quality) {
      for (const message of [...(quality.issues || []), ...(quality.review || [])]) {
        const line = document.createElement("p");
        line.className = "issues";
        line.textContent = message;
        group.append(line);
      }
      if (quality.transcript) {
        const transcript = document.createElement("p");
        transcript.className = "hint";
        transcript.textContent = "本地转写 · " + quality.transcript;
        group.append(transcript);
      }
    }
    if (part.has_audio) group.append(audio(`/api/jobs/${job.id}/segment/${part.number}`));
    if (!job.active_in_ui) group.append(button("重新生成此段", async () => {
      await api(`/jobs/${job.id}/resume`, "POST", {segment: part.number});
      await refreshJobs();
    }));
    return group;
  }));
}

async function selectJob(id) {
  historyJob = id;
  show("history");
  await refreshJobs();
}

async function refreshJobs() {
  const request = ++jobsRequest;
  const jobs = await api("/jobs");
  if (request !== jobsRequest) return;
  const active = jobs.find(job => job.state === "running" && job.active_in_ui) ||
    jobs.find(job => job.active_in_ui) || jobs.find(job => job.state === "running");
  el("model-state").textContent = publicStatus(active?.stage || "待命 · 生成时加载模型");
  if (activeTab === "history") {
    el("history-list").replaceChildren(...jobs.map(job => {
      const row = button(job.title, () => selectJob(job.id), `${job.created_at.replace("T", " ")} · ${stateNames[job.state] || job.state}`);
      row.classList.toggle("selected", job.id === historyJob);
      return row;
    }));
    if (!jobs.length) el("history-list").textContent = "暂无生成记录。";
    if (historyJob && jobs.some(job => job.id === historyJob)) {
      const detail = await api("/jobs/" + historyJob);
      if (request === jobsRequest && detail.id === historyJob) renderDetails(detail);
    } else {
      el("job-detail").hidden = true;
    }
  }
  const job = jobs.find(item => item.id === currentJob);
  if (job) renderCurrent(job);
  else if (currentJob) el("current").hidden = true;
}

async function refreshGpu() {
  const {gpu, ram_mib, disk_free_gib, notices} = await api("/status");
  el("machine-notes").textContent = `内存 ${ram_mib ? (ram_mib / 1024).toFixed(1) + " GiB" : "未知"} · 磁盘空闲 ${disk_free_gib} GiB` + (notices.length ? "\n" + notices.join("\n") : "");
  el("gpu-name").textContent = gpu?.name || "未检测到 NVIDIA GPU";
  el("gpu-meter").hidden = !gpu;
  if (!gpu) el("gpu-memory").textContent = "";
  if (gpu) {
    el("gpu-meter").value = gpu.used / gpu.total * 100;
    el("gpu-memory").textContent = `${(gpu.used / 1024).toFixed(1)} / ${(gpu.total / 1024).toFixed(1)} GB 显存`;
  }
}

document.querySelectorAll("nav button").forEach(item => item.addEventListener("click", () => {
  show(item.dataset.tab);
  refreshJobs().catch(e => note(e.message, true));
}));
for (const key of ["cfg_value", "inference_timesteps", "cloning_mode", "retry_badcase"]) {
  on(key, displaySettings, "input");
}
function count() { el("count").textContent = `${el("script").value.trim().length} 字`; }
on("script", count, "input");
for (const tab of ["long", "test"]) on(tab + "-tab", () => {
  scripts[selectedScript] = el("script").value;
  markdownByTab[selectedScript] = sourceIsMarkdown;
  selectedScript = tab;
  sourceIsMarkdown = markdownByTab[tab];
  el("script").value = scripts[tab];
  el("long-tab").classList.toggle("selected", tab === "long");
  el("test-tab").classList.toggle("selected", tab === "test");
  el("script").placeholder = tab === "test" ? "输入一小段文字，试听当前参数…" : "粘贴完整口播文案…";
  count();
});
on("script-file", async ({target}) => {
  const file = target.files[0];
  if (!file) return;
  el("script").value = (await file.text()).replace(/^\uFEFF/, "");
  sourceIsMarkdown = !file.name.toLowerCase().endsWith(".txt");
  el("title").value = file.name.replace(/\.[^.]+$/, "");
  target.value = "";
  count();
}, "change");
on("save-defaults", async () => {
  config = await api("/config", "PUT", {voice_id: activeVoice(), params: values()});
  renderVoices();
  note("已保存此档案的参数，并设为默认档案。");
});
on("generate", async () => {
  const result = await api("/jobs", "POST", {title: el("title").value || (selectedScript === "test" ? "试听" : ""),
    text: el("script").value, markdown: sourceIsMarkdown, voice_id: activeVoice(), config: values()});
  currentJob = result.id;
  note("");
  await refreshJobs();
});
on("preset-save", async () => {
  await api(presetsPath(), "POST", {name: el("preset-name").value, config: values()});
  await refreshPresets();
  note("声音预设已保存。");
});
on("preset-load", async () => {
  if (!el("presets").value) return;
  fillSettings((await api(presetsPath() + "/" + el("presets").value)).config);
  note("预设已应用到工作台。");
});
on("preset-delete", async () => {
  const select = el("presets");
  if (!select.value || !window.confirm(`删除预设「${select.selectedOptions[0].text}」？`)) return;
  await api(presetsPath() + "/" + select.value, "DELETE");
  await refreshPresets();
});
on("voice-file", async ({target}) => {
  const file = target.files[0];
  target.value = "";
  if (!file) return;
  if (!el("consent").checked) throw new Error("上传前请先确认声音素材使用授权。");
  const form = new FormData();
  form.append("audio", file);
  form.append("name", file.name.replace(/\.[^.]+$/, "").slice(0, 100));
  form.append("consent", "true");
  note("正在导入并检测参考录音…");
  const voice = await api("/voices", "POST", form);
  el("consent").checked = false;
  await refreshVoices();
  showVoice(voice);
  note("录音已导入。");
}, "change");
on("transcribe", async () => {
  const id = selectedVoice.id;
  note("正在本地识别参考录音…");
  const result = await api(`/voices/${id}/transcribe`, "POST", {});
  if (selectedVoice?.id === id) el("transcript").value = result.transcript;
  note("识别完成。核对后可保存原文。");
});
on("save-transcript", async () => {
  const result = await api(`/voices/${selectedVoice.id}/transcript`, "PUT", {transcript: el("transcript").value});
  await refreshVoices();
  showVoice(result);
  note("参考原文已保存。");
});
on("set-default-voice", async () => {
  config = await api("/config", "PUT", {voice_id: selectedVoice.id});
  fillSettings(config);
  await refreshPresets();
  renderVoices();
  note("默认参考录音已保存。");
});
on("voice-select", async () => {
  const id = el("voice-select").value;
  loadingVoice = true;
  try {
    const settings = id ? await api(`/voices/${id}/settings`) : config;
    if (id !== el("voice-select").value) return;
    if (id) fillSettings(settings);
  } finally {
    if (id === el("voice-select").value) loadingVoice = false;
  }
  if (id === el("voice-select").value) await refreshPresets();
}, "change");
on("rename-voice", async () => {
  const voice = await api(`/voices/${selectedVoice.id}`, "PUT", {name: el("voice-new-name").value});
  await refreshVoices();
  showVoice(voice);
  note("档案名称已保存。");
});
on("delete-voice", async () => {
  if (!window.confirm("删除此声音档案、声音预设及工作台内关联任务？已下载和已导出的音频需单独删除。")) return;
  el("voice-player").removeAttribute("src");
  el("voice-player").load();
  await api(`/voices/${selectedVoice.id}`, "DELETE");
  selectedVoice = undefined;
  el("voice-detail").hidden = true;
  config = await api("/config");
  await refreshVoices();
  fillSettings(config);
  await refreshPresets();
  await refreshJobs();
  note("声音档案已删除。");
});

function paintBrand(brand) {
  document.title = brand.name;
  el("brand-short").textContent = brand.headline;
  el("brand-title").textContent = brand.name;
  el("brand-footer").textContent = brand.info;
  el("brand-footer").hidden = !brand.info;
  el("mode-label").textContent = brand.remote ? "登录访问 · 当前算力实例" : "设备本地运行";
  document.documentElement.style.setProperty("--accent", brand.accent);
  for (const key of ["name", "headline", "info", "accent"]) el("brand-" + key).value = brand[key];
  el("brand-mark").hidden = brand.logo;
  for (const id of ["brand-logo", "logo-preview"]) {
    const picture = el(id);
    picture.hidden = !brand.logo;
    if (brand.logo) picture.src = "/api/brand/logo?" + Date.now();
    else picture.removeAttribute("src");
  }
  el("logo-delete").disabled = !brand.logo;
}
on("brand-save", async () => {
  const values = Object.fromEntries(["name", "headline", "info", "accent"].map(k => [k, el("brand-" + k).value]));
  paintBrand(await api("/brand", "PUT", values));
  note("品牌设置已保存。");
});
on("logo-file", async ({target}) => {
  const file = target.files[0];
  target.value = "";
  if (!file) return;
  const form = new FormData();
  form.append("logo", file);
  paintBrand(await api("/brand/logo", "POST", form));
}, "change");
on("logo-delete", async () => paintBrand(await api("/brand/logo", "DELETE")));

on("resume-job", async () => {
  await api(`/jobs/${historyJob}/resume`, "POST", {});
  await refreshJobs();
});

async function deleteTask(id, title) {
  if (!id || !window.confirm(`删除「${title}」？运行中的生成会停止，已导出的 MP3 会保留。`)) return;
  await api("/jobs/" + id, "DELETE");
  if (currentJob === id) {
    currentJob = undefined;
    el("current-output").replaceChildren();
    el("current-output").dataset.output = "";
    el("current").hidden = true;
  }
  if (historyJob === id) {
    historyJob = undefined;
    renderedJob = "";
    el("history-output").replaceChildren();
    el("history-output").dataset.output = "";
    el("segments").replaceChildren();
    el("job-detail").hidden = true;
  }
  note("任务已删除。");
  await refreshJobs();
}
on("delete-current", () => deleteTask(currentJob, currentTitle));
on("delete-history", () => deleteTask(historyJob, historyTitle));

async function poll(action, delay) {
  try { await action(); } catch (error) { note(error.message, true); }
  finally { setTimeout(() => poll(action, delay), delay); }
}
async function initialize() {
  paintBrand(await api("/brand"));
  config = await api("/config");
  await refreshVoices();
  fillSettings(config);
  if (voices.length) showVoice(voices.find(voice => voice.id === config.voice_id) || voices[0]);
  await refreshPresets();
  const jobs = await api("/jobs");
  const latest = jobs.find(job => job.state === "running" && job.active_in_ui) ||
    jobs.find(job => job.active_in_ui) || jobs[0];
  if (latest) currentJob = latest.id;
  poll(refreshJobs, 1800);
  poll(refreshGpu, 5000);
}
initialize().catch(error => note(error.message, true));
