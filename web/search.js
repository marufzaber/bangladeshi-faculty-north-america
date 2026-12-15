(() => {
  const B = window.BASE || "";
  const $ = (id) => document.getElementById(id);
  const q = $("q"), fField = $("f-field"), fUg = $("f-ug"), fState = $("f-state"), fTitle = $("f-title");
  const tbody = document.querySelector("#res tbody"), count = $("count"), more = $("more");
  const SHORT = {buet:"bangladesh university of engineering and technology", kuet:"khulna university of engineering",
    ruet:"rajshahi university of engineering", cuet:"chittagong university of engineering", duet:"dhaka university of engineering",
    sust:"shahjalal university", iut:"islamic university of technology", bau:"bangladesh agricultural university",
    nsu:"north south university", bracu:"brac university", du:"university of dhaka", ju:"jahangirnagar",
    ru:"university of rajshahi", cu:"university of chittagong", mist:"military institute of science", aust:"ahsanullah",
    aiub:"american international university", ewu:"east west university", iub:"independent university",
    ml:"machine learning", ai:"artificial intelligence", ece:"electrical", eee:"electrical", cse:"computer",
    cs:"computer", me:"mechanical", ce:"civil"};
  let rows = [], hay = [], shown = 0, hits = [];
  const esc = (s) => String(s || "").replace(/[&<>"']/g, (c) => ({"&":"&amp;","<":"&lt;",">":"&gt;",'"':"&quot;","'":"&#39;"}[c]));
  const slug = (s) => s.toLowerCase().replace(/&/g, "and").replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "");
  const titleOk = (t, k) => { t = t.toLowerCase();
    if (k === "assistant") return t.includes("assistant prof");
    if (k === "associate") return t.includes("associate prof");
    if (k === "full") return /(^|[^a-z])professor/.test(t) && !/assistant|associate|adjunct|visiting|emerit/.test(t);
    return true; };
  function run() {
    const terms = q.value.toLowerCase().split(/\s+/).filter(Boolean).map((t) => SHORT[t] || t);
    const F = fField.value, U = fUg.value, S = fState.value, T = fTitle.value;
    hits = [];
    for (let i = 0; i < rows.length; i++) {
      const r = rows[i];
      if (F && r[7] !== F) continue;
      if (U && r[4] !== U) continue;
      if (S === "__CA" ? r[5] !== "CA" : S && r[6] !== S) continue;
      if (T && !titleOk(r[3], T)) continue;
      if (terms.length && !terms.every((t) => hay[i].includes(t))) continue;
      hits.push(r);
    }
    tbody.innerHTML = ""; shown = 0; render();
    count.textContent = `${hits.length.toLocaleString()} of ${rows.length.toLocaleString()} professors`;
    const p = new URLSearchParams();
    if (q.value) p.set("q", q.value); if (F) p.set("field", F); if (U) p.set("ug", U); if (S) p.set("state", S); if (T) p.set("title", T);
    history.replaceState(null, "", (p.toString() ? "?" + p : location.pathname) + "#search");
  }
  function render() {
    const html = hits.slice(shown, shown + 50).map((r) =>
      `<tr><td>${r[8] ? `<a href="${esc(r[8])}" target="_blank" rel="nofollow noopener">${esc(r[0])}</a>` : esc(r[0])}</td>` +
      `<td><a href="${B}/university/${r[9]}/">${esc(r[1])}</a></td><td>${esc(r[2])}</td><td>${esc(r[3])}</td>` +
      `<td>${r[4] ? `<a href="${B}/from/${slug(r[4])}/">${esc(r[4])}</a>` : ""}</td></tr>`).join("");
    tbody.insertAdjacentHTML("beforeend", html);
    shown += 50; more.hidden = shown >= hits.length;
  }
  fetch(`${B}/faculty.json`).then((r) => r.json()).then((d) => {
    rows = d; hay = d.map((r) => [r[0], r[1], r[2], r[3], r[4], r[6], r[7], r[5] === "CA" ? "canada" : "usa"].join(" ").toLowerCase());
    const p = new URLSearchParams(location.search);
    q.value = p.get("q") || ""; fField.value = p.get("field") || ""; fUg.value = p.get("ug") || "";
    fState.value = p.get("state") || ""; fTitle.value = p.get("title") || "";
    run();
  });
  let t; q.addEventListener("input", () => { clearTimeout(t); t = setTimeout(run, 120); });
  [fField, fUg, fState, fTitle].forEach((e) => e.addEventListener("change", run));
  more.addEventListener("click", render);
})();
