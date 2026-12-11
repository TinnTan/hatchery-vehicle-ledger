const get = id => document.getElementById(id);
const jobs = get("jobs");
const frame = get("frame");
const canvas = get("gate");
const ctx = canvas.getContext("2d");
const labels = {ready: "待识别", queued: "排队中", running: "正在识别", done: "已完成", failed: "待重试"};
const activeStatuses = ["queued", "running"];
let current = null;
let points = [];
let filter = "all";
let loading = false;
let poll = 0;
let version = 0;

async function request(path, options) {
  const response = await fetch(path, options);
  const data = await response.json().catch(() => null);
  if (!response.ok) throw new Error(data?.error || "请求失败，请重试。");
  return data;
}

function json(method, data) {
  return {method, headers: {"Content-Type": "application/json"}, body: JSON.stringify(data)};
}

function message(text = "") {
  const element = get("message");
  element.textContent = text;
  element.hidden = !text;
}

function offset(seconds) {
  const time = Math.floor(seconds);
  const pad = number => String(number).padStart(2, "0");
  if (time >= 3600) return pad(Math.floor(time / 3600)) + ":" + pad(Math.floor(time / 60) % 60) + ":" + pad(time % 60);
  return pad(Math.floor(time / 60)) + ":" + pad(time % 60);
}

function picture(job, filename) {
  return "/api/jobs/" + job.id + "/photo/" + filename;
}

function canMark() {
  return current && ["ready", "failed"].includes(current.status) && !loading;
}

function drawGate() {
  if (frame.hidden || !frame.naturalWidth) return;
  const {width, height} = frame.getBoundingClientRect();
  if (!width || !height) return;
  const ratio = window.devicePixelRatio || 1;
  canvas.width = Math.round(width * ratio);
  canvas.height = Math.round(height * ratio);
  ctx.setTransform(ratio, 0, 0, ratio, 0, 0);
  const coords = points.map(([x, y]) => [x * width, y * height]);
  if (coords.length >= 2) {
    ctx.beginPath();
    ctx.moveTo(...coords[0]);
    ctx.lineTo(...coords[1]);
    ctx.lineWidth = 6;
    ctx.strokeStyle = "#17362c";
    ctx.stroke();
    ctx.lineWidth = 3;
    ctx.strokeStyle = "#f4d378";
    ctx.stroke();
  }
  coords.forEach(([x, y], i) => {
    ctx.beginPath();
    ctx.arc(x, y, i === 2 ? 8 : 5, 0, Math.PI * 2);
    ctx.fillStyle = i === 2 ? "#89ebba" : "#f4d378";
    ctx.fill();
    ctx.lineWidth = 2;
    ctx.strokeStyle = "#17362c";
    ctx.stroke();
    if (i === 2) {
      ctx.font = "700 13px system-ui, sans-serif";
      ctx.textBaseline = "middle";
      const textX = x > width - 55 ? x - 40 : x + 12;
      ctx.lineWidth = 4;
      ctx.strokeText("场内", textX, y);
      ctx.fillStyle = "#89ebba";
      ctx.fillText("场内", textX, y);
    }
  });
}

function updateControls() {
  const editable = canMark();
  const running = current && activeStatuses.includes(current.status);
  get("setup-controls").hidden = !current || (!editable && !loading);
  get("reset-gate").disabled = !editable || points.length === 0;
  get("start-time").disabled = !editable;
  get("analyze").disabled = !editable || points.length !== 3;
  canvas.classList.toggle("locked", !editable);
  const prompts = ["先点入口线的一端。", "再点入口线的另一端。", "点一下入口线靠场内的一侧。", "入口线和场内方向已标好。"];
  get("gate-help").textContent = current
    ? prompts[points.length]
    : "上传录像后，在首帧上标记入口。";
  get("run-progress").hidden = !running;
  if (running) {
    get("progress").value = current.progress;
    get("progress-label").textContent = current.status === "queued"
      ? "等待处理"
      : "正在识别 " + current.progress + "% · 已发现 " + (current.detected || 0) + " 条车辆记录";
  }
  drawGate();
}

function showTime(target, seconds, actual) {
  const time = target.querySelector("time");
  time.textContent = actual ? actual.slice(11, 19) : (Number.isFinite(seconds) ? offset(seconds) : "未记录");
  time.toggleAttribute("data-missing", !Number.isFinite(seconds));
  target.querySelector(".record-date").textContent = actual ? actual.slice(0, 10) : "";
}

function arrivalSeconds(record) {
  return Object.hasOwn(record, "arrival_seconds") ? record.arrival_seconds : record.seconds;
}

function showRecords() {
  const list = get("records");
  const records = current?.records || [];
  const done = current?.status === "done";
  get("arrivals").textContent = done ? records.filter(item => Number.isFinite(arrivalSeconds(item))).length : "—";
  get("departures").textContent = done ? records.filter(item => Number.isFinite(item.departure_seconds)).length : "—";
  get("trucks").textContent = done ? records.filter(item => item.kind === "truck").length : "—";
  get("cars").textContent = done ? records.filter(item => item.kind === "car").length : "—";
  get("time-mode").textContent = current?.start_time ? "北京时间" : "录像时间";

  const visible = records.filter(record => filter === "all" || filter === record.kind);
  const fragment = document.createDocumentFragment();
  for (const record of visible) {
    const row = get("record-template").content.cloneNode(true);
    const photo = row.querySelector(".photo-button");
    const img = photo.querySelector("img");
    photo.disabled = !record.photo;
    if (record.photo) {
      img.src = picture(current, record.photo);
      photo.setAttribute("aria-label", "查看 " + offset(record.seconds) + " 的车辆照片");
      photo.addEventListener("click", () => {
        const dialog = get("photo-dialog");
        dialog.querySelector("img").src = img.src;
        dialog.showModal();
      });
    } else {
      img.remove();
      photo.textContent = "无照片";
    }
    showTime(row.querySelector(".arrival-time"), arrivalSeconds(record), record.arrival);
    showTime(row.querySelector(".departure-time"), record.departure_seconds, record.departure);
    const select = row.querySelector("select");
    select.value = record.kind;
    const jobId = current.id;
    select.addEventListener("change", async () => {
      select.disabled = true;
      try {
        const changed = await request("/api/jobs/" + jobId + "/records/" + record.id, json("PATCH", {kind: select.value}));
        if (current?.id === jobId) { current = changed; showRecords(); }
      } catch (error) {
        select.value = record.kind;
        select.disabled = false;
        message(error.message);
      }
    });
    fragment.append(row);
  }
  if (!visible.length) {
    const empty = document.createElement("p");
    empty.className = "empty-records";
    empty.textContent = done
      ? (records.length ? "此车型暂无记录。" : "这个入口没有检测到车辆进出。")
      : "识别完成后，到场记录会显示在这里。";
    fragment.append(empty);
  }
  list.replaceChildren(fragment);
}

function selectFilter(kind) {
  filter = kind;
  get("filters").querySelectorAll("button").forEach(button => {
    button.setAttribute("aria-pressed", String(button.dataset.kind === kind));
  });
  showRecords();
}

function openJob(job) {
  clearTimeout(poll);
  const isNew = current?.id !== job?.id;
  current = job;
  get("job-status").textContent = job ? labels[job.status] : "待上传";
  if (isNew && job) {
    points = job.points.map(point => [...point]);
    get("start-time").value = job.start_time || "";
    frame.src = picture(job, "preview.jpg");
  }
  const credit = get("credit");
  credit.replaceChildren();
  if (job?.credit) {
    const link = document.createElement("a");
    link.href = job.credit.url;
    link.textContent = job.credit.name;
    link.target = "_blank";
    link.rel = "noopener";
    credit.append("样片 ", link, " · " + job.credit.license + " · 页面展示抓拍裁图");
  }
  credit.hidden = !job?.credit;
  frame.hidden = canvas.hidden = get("image-tag").hidden = !job;
  get("view-empty").hidden = !!job;
  if (job?.status === "failed") message(job.error);
  if (isNew) selectFilter("all"); else showRecords();
  updateControls();
  if (job && activeStatuses.includes(job.status)) {
    const expected = job.id;
    poll = setTimeout(async () => {
      if (current?.id !== expected) return;
      try {
        const updated = await request("/api/jobs/" + expected);
        if (current?.id === expected) openJob(updated);
      } catch (error) {
        if (current?.id === expected) {
          message("识别进度暂时不可用，页面会重试。");
          openJob(current);
        }
      }
    }, 850);
  }
}

async function refresh(preferred, expectedVersion = version) {
  const list = await request("/api/jobs");
  if (expectedVersion !== version) return;
  jobs.replaceChildren(new Option("选择录像", ""));
  for (const job of list) {
    const duration = Number.isFinite(job.duration) ? " · " + offset(job.duration) : "";
    jobs.add(new Option(job.name + duration, job.id));
  }
  const selected = list.find(job => job.id === preferred) || (preferred === "" ? null : list[0]);
  jobs.value = selected?.id || "";
  openJob(selected || null);
}

async function addSource(path, options) {
  if (loading) return;
  loading = true;
  const requested = ++version;
  message(path === "/api/demo" ? "正在准备样片" : "正在上传录像");
  get("demo").disabled = get("upload").disabled = true;
  updateControls();
  try {
    const job = await request(path, options);
    if (requested === version) message();
    await refresh(job.id, requested);
  } catch (error) {
    message(error.message);
  } finally {
    loading = false;
    get("demo").disabled = get("upload").disabled = false;
    updateControls();
  }
}

jobs.addEventListener("change", () => {
  const selected = jobs.value;
  message();
  refresh(selected, ++version).catch(error => message(error.message));
});
get("demo").addEventListener("click", () => addSource("/api/demo", {method: "POST"}));
get("upload").addEventListener("change", event => {
  const file = event.target.files[0];
  if (!file) return;
  const form = new FormData();
  form.set("video", file);
  event.target.value = "";
  addSource("/api/jobs", {method: "POST", body: form});
});
get("reset-gate").addEventListener("click", () => {
  points = [];
  message();
  updateControls();
});
canvas.addEventListener("click", event => {
  if (!canMark()) return;
  const rect = canvas.getBoundingClientRect();
  if (points.length === 3) points = [];
  points.push([(event.clientX - rect.left) / rect.width, (event.clientY - rect.top) / rect.height]);
  message();
  updateControls();
});
get("analyze").addEventListener("click", async () => {
  if (!canMark()) return;
  const jobId = current.id;
  get("analyze").disabled = true;
  message();
  try {
    const changed = await request("/api/jobs/" + jobId + "/analyze", json("POST", {
      points, start_time: get("start-time").value,
    }));
    if (current?.id === jobId) openJob(changed);
  } catch (error) {
    message(error.message);
    updateControls();
  }
});
get("filters").addEventListener("click", event => {
  if (event.target.dataset.kind) selectFilter(event.target.dataset.kind);
});
frame.addEventListener("load", drawGate);
new ResizeObserver(drawGate).observe(frame);
refresh().catch(error => message(error.message));
