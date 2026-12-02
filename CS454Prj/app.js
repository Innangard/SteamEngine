//"" = the same server that serves this page. Otherwise e.g. "http://localhost:8000"
const API = "";
const $ = id => document.getElementById(id);
const esc = s => String(s ?? "").replace(/[&<>"']/g, c => `&#${c.charCodeAt(0)};`);
const fmt = n => n.toLocaleString();
const pct = x => Math.round(x * 100) + "%";
const cssVar = name => getComputedStyle(document.documentElement).getPropertyValue(name).trim();
let page = 1;
let selectedTags = [];
let allTags = [];
let searchWords = [];
let searchId = 0, chartId = 0; //ignore stale responses
let chart, chartData = null;
//darker line colours for light mode
const LINE_COLORS = {
  dark:  { main: "#F5B544", extra: "#4CD3C2", complete: "#C77DFF" },   //amber, teal, purple
  light: { main: "#B7791F", extra: "#0F8A80", complete: "#8B3FD9" },
};
LINE_COLORS.dim = LINE_COLORS.dark;

function setTheme(t) {
  document.documentElement.dataset.theme = t;
  document.querySelectorAll("#theme button").forEach(b => b.setAttribute("aria-pressed", b.dataset.t === t));
  try { localStorage.setItem("theme", t); } catch {}
  if (chart) chart.dispose();
  chart = echarts.init($("chart"), t === "light" ? null : "dark");
  if (chartData) drawChart(chartData);
}
//search box + classic fields as one query, parts joined with AND
function buildQuery(adv) {
  const main = $("q").value.trim();
  if (!adv) return main;
  const words = id => $(id).value.trim().split(/\s+/).filter(Boolean);
  const phrase = $("phrase").value.replace(/"/g, "").trim();
  const all = words("allw"), any = words("anyw");
  const parts = [all.length > 1 ? `(${all.join(" AND ")})` : all[0],
                 phrase && `"${phrase}"`,
                 any.length > 1 ? `(${any.join(" OR ")})` : any[0]].filter(Boolean);
  const none = words("nonew").map(w => "-" + w.replace(/^-/, ""));
  if (main && parts.length) parts.unshift(`(${main})`); else if (main) parts.unshift(main);
  return [parts.join(" AND "), ...none].filter(Boolean).join(" ");
}

async function search(keepPage = false) {
  if (!keepPage) page = 1;
  const adv = $("adv").open;
  const q = buildQuery(adv);
  if (adv && !q) $("boost").checked = true;
  $("boost").disabled = adv && !q;
  $("rank").disabled = !q; //BM25 needs search words
  $("rank").title = q ? "" : "Type a search to rank by BM25. With no search, games are ranked by PageRank.";
  $("wv").textContent = $("w").value + "%";
  $("tv").textContent = $("t").value + "%";
  $("sv").textContent = "+" + $("s").value + "%";

  const params = new URLSearchParams({
    q, page, per_page: $("per_page").value,
    boost: $("boost").checked ? 1 : 0, case: $("case").checked ? 1 : 0, rank: $("rank").value,
    t: $("t").value / 100, s: $("s").value / 100,
  });
  if (adv) {
    params.set("w", $("w").value / 100);
    params.set("tags", selectedTags.join(","));
    params.set("company", $("company").value.trim());
    for (const id of ["match", "fields", "sort", "min_reviews", "min_pct", "min_engage"]) params.set(id, $(id).value);
  }
  searchWords = q.toLowerCase().match(/(?<![\w-])\w[\w'+-]*/g)?.filter(w => !["and", "or", "not"].includes(w)) || [];

  const id = ++searchId;
  const d = await (await fetch(`${API}/api/search?${params}`)).json();
  if (id !== searchId) return;
  if (d.error) return void ($("count").textContent = "Search error: " + d.error);
  page = d.page;
  const from = (d.page - 1) * d.per_page + 1, to = Math.min(d.page * d.per_page, d.total);
  $("count").textContent = d.total
    ? `Showing ${fmt(from)}–${fmt(to)} of ${fmt(d.total)} game${d.total === 1 ? "" : "s"}, ranked by ${RANK_NAMES[d.rank]} · ${(d.took_ms / 1000).toFixed(3)} s`
    : "No games match. Try fewer words or filters.";
  //same scale for every mini graph on the page
  const gaps = d.results.flatMap(g => g.bars.map((v, i) => v == null || d.spark.average[i] == null ? 0 : Math.abs(v - d.spark.average[i])));
  const scale = Math.max(0.01, ...gaps);
  $("results").innerHTML = d.results.map(g => gameRow(g, d.spark, scale)).join("");
  renderPager(d.page, d.pages);
}

const RANK_NAMES = { pagerank: "PageRank", bm25: "BM25", both: "PageRank + BM25" };

function gameRow(g, spark, scale) {
  return `
    <div class="game" data-id="${g.id}">
      <div>
        <strong>${esc(g.title)}</strong> ${g.boosted ? "⬆" : ""}
        ${tagChips(g.tags)}
        <div class="muted">${fmt(g.total)} reviews ·
          <span class="meter" title="${pct(g.pct)} positive"><i style="width:${pct(g.pct)}"></i></span> ${pct(g.pct)} positive ·
          ${pct(g.engage)} played 10h+${g.median ? ` · median ${esc(g.median)}` : ""}</div>
      </div>
      ${sparkline(g.bars, spark, scale)}
      <div class="muted scores">search ${g.text.toFixed(2)}<br>pagerank ${g.pagerank.toFixed(2)}<br>quality ${g.quality.toFixed(2)}<br>
        <strong style="color:var(--text)">score ${g.score.toFixed(2)}</strong></div>
    </div>`;
}

//show 5 tags, matching ones first
function tagChips(tags) {
  const picked = new Set(selectedTags.map(t => t.toLowerCase()));
  const matches = t => picked.has(t.toLowerCase()) || searchWords.some(w => t.toLowerCase().startsWith(w));
  const ordered = [...tags.filter(matches), ...tags.filter(t => !matches(t))];
  const chips = ordered.map((t, i) =>
    `<button class="chip${matches(t) ? " match" : ""}${i >= 5 ? " extra" : ""}" data-tag="${esc(t)}" title="Filter by this tag">${esc(t)}</button>`);
  if (ordered.length > 5) chips.push(`<button class="chip more" data-more="+${ordered.length - 5} more">+${ordered.length - 5} more</button>`);
  return `<div class="tags">${chips.join("")}</div>`;
}

//mini graph centred on the average (dashed line)
function sparkline(bars, spark, scale) {
  const W = 170, H = 44, mid = H / 2, bw = W / (spark.average.length || 1);
  const quality = spark.mode === "quality";
  const rects = spark.average.map((avg, i) => {
    const v = bars[i];
    if (v == null || avg == null) return "";
    const gap = v - avg, h = Math.max(Math.abs(gap) / scale * (mid - 1), 0.5);
    const tip = quality ? `${spark.labels[i]}: ${pct(v)} positive (matching games average ${pct(avg)})`
                        : `${spark.labels[i]}: ${pct(v)} of its reviews (average game ${pct(avg)})`;
    return `<rect x="${i * bw + 0.5}" y="${gap > 0 ? mid - h : mid}" width="${bw - 1}" height="${h}"><title>${esc(tip)}</title></rect>`;
  }).join("");
  const what = quality ? "% positive by hours played vs. the average of matching games"
                       : "Reviews by hours played vs. the average game";
  const first = (spark.labels[0] || "0h").replace(/-.*/, "h"), last = spark.labels.at(-1) || "";
  return `<div class="spark-box">
    <svg class="spark" viewBox="0 0 ${W} ${H}"><title>${what} (dashed line = average)</title>
      ${rects}<line x1="0" x2="${W}" y1="${mid}" y2="${mid}"/></svg>
    <div class="spark-x"><span>${esc(first)}</span><span>hours played</span><span>${esc(last)}</span></div>
    <div>${quality ? "▲ higher / ▼ lower % positive<br>than other matches" : "▲ more / ▼ fewer reviews<br>than the average game"}</div>
  </div>`;
}

//« Prev 1 … 4 5 [6] 7 8 … 31 Next »
function renderPager(cur, last) {
  const nums = [...new Set([1, cur - 2, cur - 1, cur, cur + 1, cur + 2, last])]
    .filter(p => p >= 1 && p <= last).sort((a, b) => a - b);
  const btn = (p, label, off) => `<button data-p="${p}" ${off ? "disabled" : ""} ${p === cur && !label ? 'aria-current="page"' : ""}>${label || p}</button>`;
  $("pager").innerHTML = last <= 1 ? "" :
    btn(cur - 1, "« Prev", cur === 1) +
    nums.map((p, i) => (i && p - nums[i - 1] > 1 ? "<span>…</span>" : "") + btn(p)).join("") +
    btn(cur + 1, "Next »", cur === last);
}
function renderTags() {
  $("tagbox").innerHTML = selectedTags.map(t => `<button class="chip on" data-tag="${esc(t)}" title="Remove">${esc(t)} ×</button>`).join("");
  const picked = new Set(selectedTags.map(t => t.toLowerCase()));
  $("tagadd").innerHTML = `<option value="">${selectedTags.length ? "+ and…" : "+ Add tag…"}</option>` +
    allTags.filter(([t]) => !picked.has(t.toLowerCase()))
           .map(([t, n]) => `<option value="${esc(t)}">${esc(t)} (${fmt(n)})</option>`).join("");
}

function setTags(tags) {
  selectedTags = tags;
  renderTags();
  if ($("adv").open) search();
  else $("adv").open = true;
}
async function showChart(id) {
  //scroll right away, the data can take a second
  const myId = ++chartId;
  $("chart").hidden = false;
  chart.resize();
  chart.showLoading({ text: "Loading…", maskColor: "rgba(0,0,0,0)", textColor: cssVar("--muted") });
  window.scrollTo({ top: 0, behavior: "smooth" });
  const data = await (await fetch(`${API}/api/histogram/${id}`)).json();
  if (myId !== chartId) return;
  chartData = { ...data, id };
  chart.hideLoading();
  drawChart(chartData);
}

function drawChart(d) {
  const COLORS = LINE_COLORS[document.documentElement.dataset.theme];
  const NAMES = { main: "Main Story", extra: "Extras", complete: "Completionist" };
  const SHORT = { main: "Main", extra: "Extras", complete: "Complete" };
  const steam = `https://store.steampowered.com/app/${d.id}/`;

  //lines at the same spot share a label and alternate dash colours
  const keys = Object.keys(d.marks || {});
  const xs = keys.map(k => d.marks[k]).sort((a, b) => a - b);
  const close = xs.some((x, i) => i && x - xs[i - 1] < 0.8);
  const groups = [];
  keys.forEach(k => { const g = groups.find(g => Math.abs(d.marks[g[0]] - d.marks[k]) < 0.01); g ? g.push(k) : groups.push([k]); });
  const dashes = k => {
    const g = groups.find(g => g.includes(k)), n = g.length, i = g.indexOf(k);
    return n > 1 ? { type: [6, 6 * (n - 1)], dashOffset: ((n - i) % n) * 6 } : { type: "dashed" };
  };
  const stacked = groups.map(g => g.map(k => `{${k}|${NAMES[k]}}`).join(" / ") + `{${g[0]}| ≈ ${d.times[g[0]]}h}`).join("\n");
  const label = (k, i) => close
    ? { show: i === 0, color: cssVar("--muted"), lineHeight: 16, formatter: stacked,
        rich: Object.fromEntries(keys.map(j => [j, { color: COLORS[j], lineHeight: 16 }])) }
    : { color: COLORS[k], formatter: `${SHORT[k]} ${d.times[k]}h` };

  //sqrt scale so small counts stay visible
  const sqrt = Math.sqrt, max = sqrt(Math.max(...d.pos, ...d.neg)) || 1;
  chart.setOption({
    backgroundColor: "transparent",
    grid: { top: close ? 100 : 70, bottom: 85 },
    title: [
      { text: "Bi-histogram: " + d.title, left: "center", link: steam, target: "blank" },
      { text: "View on Steam ↗", left: "center", bottom: 8, link: steam, target: "blank",
        textStyle: { fontSize: 16, fontWeight: "bold", color: COLORS.main } },
    ],
    legend: { data: ["Recommended", "Not recommended"], orient: "vertical", right: 20, top: 40 },
    tooltip: { trigger: "axis", formatter: ps => ps[0].axisValue + "<br>" + ps.filter(p => p.seriesIndex < 2)
      .map(p => `${p.marker}${p.seriesName}: ${fmt((p.seriesIndex ? d.neg : d.pos)[p.dataIndex])}`).join("<br>") },
    xAxis: [
      { type: "category", data: d.labels, name: "Hours played", nameLocation: "middle", nameGap: 30 },
      { type: "value", min: -0.5, max: d.labels.length - 0.5, show: false },
    ],
    yAxis: { type: "value", min: -max, max, name: "Reviews (√ scale)", axisLine: { onZero: false },
             axisLabel: { formatter: v => fmt(Number((v * v).toPrecision(2))) } },
    series: [
      { name: "Recommended", type: "bar", stack: "x", barCategoryGap: "0%", data: d.pos.map(sqrt),
        itemStyle: { color: "rgba(90,140,255,0.7)", borderColor: "#2F5FBF" } },
      { name: "Not recommended", type: "bar", stack: "x", data: d.neg.map(v => -sqrt(v)),
        itemStyle: { color: "rgba(255,90,90,0.7)", borderColor: "#B03030" } },
      ...(keys.length ? [{ type: "line", xAxisIndex: 1, data: [[xs[0], 0]], symbolSize: 0,
        markLine: { symbol: "none", data: keys.map((k, i) => ({ xAxis: d.marks[k], label: label(k, i),
          lineStyle: { color: COLORS[k], width: 2, ...dashes(k) } })) } }] : []),
    ],
  }, true);
}
//tag chip = filter, +N more = expand, row = chart
$("results").addEventListener("click", e => {
  const more = e.target.closest(".more"), tag = e.target.closest("[data-tag]"), row = e.target.closest(".game");
  if (more) {
    const open = more.parentElement.classList.toggle("open");
    more.textContent = open ? "show fewer" : more.dataset.more;
  } else if (tag) {
    if (!selectedTags.some(t => t.toLowerCase() === tag.dataset.tag.toLowerCase())) setTags([...selectedTags, tag.dataset.tag]);
  } else if (row) {
    showChart(row.dataset.id);
  }
});
$("tagbox").addEventListener("click", e => {
  const tag = e.target.closest("[data-tag]");
  if (tag) setTags(selectedTags.filter(t => t !== tag.dataset.tag));
});
$("tagadd").addEventListener("change", e => e.target.value && setTags([...selectedTags, e.target.value]));
$("pager").addEventListener("click", e => {
  const b = e.target.closest("button[data-p]");
  if (!b || b.disabled) return;
  page = +b.dataset.p;
  search(true).then(() => window.scrollTo({ top: $("stats").offsetTop - 8, behavior: "smooth" }));
});
document.querySelectorAll("#theme button").forEach(b => b.addEventListener("click", () => setTheme(b.dataset.t)));

const leaveHome = () => document.body.classList.remove("home");
$("q").addEventListener("input", () => $("q").value.trim() && leaveHome());
$("examples").addEventListener("click", e => {
  const ex = e.target.closest("[data-q]");
  if (!ex) return;
  $("q").value = ex.dataset.q;
  $("fields").value = ex.dataset.fields || "all";
  leaveHome();
  if (ex.dataset.fields && !$("adv").open) $("adv").open = true;
  else search();
});
$("brand").addEventListener("click", e => {
  e.preventDefault();
  $("q").value = "";
  $("chart").hidden = true;
  chartData = null;
  document.body.classList.add("home");
  if ($("adv").open) $("adv").open = false;
  else search();
});

//front page chart of every review by hours played
async function drawSkyline() {
  const o = await (await fetch(`${API}/api/overview`)).json();
  if (!o.labels.length) return;
  const W = 700, base = 104, up = 100, down = 44, n = o.labels.length, slot = W / n;
  const max = Math.sqrt(Math.max(1, ...o.pos, ...o.neg)), h = v => Math.sqrt(v) / max;
  $("skyline").querySelector("svg").innerHTML = o.labels.map((label, i) => {
    const x = i * slot + 14, w = slot - 28, hp = h(o.pos[i]) * up, hn = h(o.neg[i]) * down, delay = `style="animation-delay:${i * 60}ms"`;
    return `<rect class="up" x="${x}" y="${base - hp}" width="${w}" height="${hp}" rx="2" ${delay}><title>${esc(label)}: ${fmt(o.pos[i])} recommended</title></rect>
            <rect class="down" x="${x}" y="${base}" width="${w}" height="${hn}" rx="2" ${delay}><title>${esc(label)}: ${fmt(o.neg[i])} not recommended</title></rect>
            <text x="${x + w / 2}" y="${base + down + 20}" text-anchor="middle">${esc(label)}</text>`;
  }).join("") + `<line class="axis" x1="0" x2="${W}" y1="${base}" y2="${base}"/>`;
  const total = o.pos.reduce((a, b) => a + b, 0) + o.neg.reduce((a, b) => a + b, 0);
  $("skyline-cap").textContent = `${fmt(total)} reviews from ${fmt(o.games)} games, by hours played. Blue recommended, red not.`;
  $("skyline").hidden = false;
}
drawSkyline();

//typing waits 150 ms before searching
let typingTimer;
for (const id of ["q", "allw", "phrase", "anyw", "nonew", "company"])
  $(id).addEventListener("input", () => { clearTimeout(typingTimer); typingTimer = setTimeout(search, 150); });
for (const id of ["boost", "case", "w", "t", "s"]) $(id).addEventListener("input", () => search());
for (const id of ["rank", "match", "fields", "sort", "min_reviews", "min_pct", "min_engage", "per_page"]) $(id).addEventListener("change", () => search());
$("adv").addEventListener("toggle", () => search());

let savedTheme = null;
try { savedTheme = localStorage.getItem("theme"); } catch {}
setTheme(LINE_COLORS[savedTheme] ? savedTheme : "dark");
fetch(`${API}/api/tags`).then(r => r.json()).then(tags => {
  allTags = tags;
  $("tagwrap").hidden = !tags.length;
  renderTags();
});
search();