// The admin's writes in a browser (tests/test_admin_browser.py, test_admin_actions_in_a_browser, starts the servers,
// a fake Cloud Run with its control port, and a local Postgres): every job state, Catalog decisions with Undo and a
// group, a draft, Publish, Roll back and Discard, and the refusals and failures, at 390 px and 1,280 px, light and
// dark, with axe on each. Every check runs even if an earlier one failed; the matrix is printed and saved.
// Usage: node admin_actions.js <config.json>
"use strict";
const fs = require("fs");
const assert = require("assert/strict");
const { chromium } = require("playwright");

const cfg = JSON.parse(fs.readFileSync(process.argv[2], "utf8"));
const out = cfg.out;
const AXE = fs.readFileSync(require.resolve("axe-core/axe.min.js"), "utf8");
const matrix = [];
const problems = [];
const [, , w3] = cfg.weeks;

async function check(name, fn) {
  try {
    await fn();
    matrix.push({ check: name, result: "pass" });
  } catch (e) {
    matrix.push({ check: name, result: "FAIL", detail: String(e && e.message ? e.message : e).slice(0, 700) });
  }
}

async function axe(page, name) {
  await page.evaluate(AXE);
  const found = await page.evaluate(async () => {
    const r = await window.axe.run(document, { resultTypes: ["violations"] });
    return r.violations.map((v) => ({ id: v.id, impact: v.impact, nodes: v.nodes.map((n) => n.target.join(" ")) }));
  });
  const bad = found.filter((v) => v.impact === "serious" || v.impact === "critical");
  for (const v of bad) problems.push(`${name}: ${v.id} (${v.impact}) ${v.nodes.slice(0, 3).join(", ")}`);
  return bad;
}

// 390 px and 1,280 px, light and dark: axe, no sideways scroll at 390, a screenshot. `keep`: a dialog is open (no
// blur, no scroll), so the shot shows it.
async function shoot(page, name, keep = false) {
  if (!keep) await page.evaluate(() => { document.activeElement?.blur(); scrollTo(0, 0); });
  for (const [w, h, tag] of [[390, 844, "390"], [1280, 900, "desktop"]]) {
    await page.setViewportSize({ width: w, height: h });
    for (const scheme of ["light", "dark"]) {
      await page.emulateMedia({ colorScheme: scheme });
      await page.waitForTimeout(120);
      await axe(page, `${name} ${tag} ${scheme}`);
      if (w === 390) {
        const [over, by] = await page.evaluate(() => {
          const wide = [...document.querySelectorAll("main *")].filter((e) => e.scrollWidth > innerWidth && !e.closest(".frame, nav"));
          return [document.documentElement.scrollWidth - innerWidth, wide.slice(-3).map((e) => e.outerHTML.slice(0, 120)).join(" | ")];
        });
        if (over > 0) problems.push(`${name} 390: the page scrolls sideways by ${over}px: ${by}`);
      }
      await page.screenshot({ path: `${out}/${name}-${tag}-${scheme}.png`, fullPage: !keep });
    }
  }
  await page.setViewportSize({ width: 1280, height: 900 });
  await page.emulateMedia({ colorScheme: "light" });
}

// Jobs on a phone (390 px): every run's status, and the menu at its row's end (with Cancel, while it runs), are on
// screen with no sideways scroll, in the page or in the table's frame, and one landmark is named "Runs".
async function runsOnAPhone(page, name, { running = 0 } = {}) {
  await page.setViewportSize({ width: 390, height: 844 });
  try {
    await page.evaluate(() => scrollTo(0, 0));
    const found = await page.evaluate((want) => {
      const out = [];
      const inside = (el) => { const r = el.getBoundingClientRect(); return r.width > 0 && r.left >= 0 && r.right <= innerWidth; };
      const frame = document.querySelector("[data-runs] .frame");
      if (!frame) return ["no runs table"];
      if (frame.scrollWidth > frame.clientWidth) out.push(`the runs table scrolls sideways by ${frame.scrollWidth - frame.clientWidth}px`);
      const rows = [...document.querySelectorAll("[data-runs] tbody tr")];
      rows.forEach((tr, i) => {
        const st = tr.querySelector(".st");
        if (!st || !inside(st)) out.push(`row ${i}: the status is off screen`);
      });
      const live = rows.filter((tr) => /\b(running|pending)\b/.test(tr.querySelector(".st")?.textContent || ""));
      if (live.length !== want) out.push(`${live.length} running rows, expected ${want}`);
      for (const tr of live) {
        const act = tr.querySelector("td.act summary");
        if (!act || !inside(act)) out.push("a running row's menu (with Cancel) is off screen");
      }
      return out;
    }, running);
    assert.deepEqual(found, [], `${name} at 390 px`);
    if (running) { // Cancel is in the run's menu: open it on the phone, and it is on screen too
      const row = page.locator("[data-runs] tbody tr", { has: page.locator("form[data-write$='/cancel']") }).first();
      await row.locator("summary").click();
      const box = await row.locator("form[data-write$='/cancel'] button").boundingBox();
      assert.ok(box && box.x >= 0 && box.x + box.width <= 390, `${name}: Cancel in the open menu is off screen at 390 px`);
      assert.ok(await row.locator("form[data-write$='/cancel'] button").isVisible());
      await page.keyboard.press("Escape");
      if (await row.locator("details[open]").count()) await row.locator("summary").click();
    }
    await page.evaluate(AXE);
    const twice = await page.evaluate(async () => (await window.axe.run(document, { runOnly: ["landmark-unique"] })).violations.length);
    assert.equal(twice, 0, `${name}: two landmarks share a name (axe landmark-unique)`);
  } finally {
    await page.setViewportSize({ width: 1280, height: 900 });
  }
}

async function settled(page) {
  await page.waitForSelector("section[data-part][aria-busy='false']", { timeout: 40000 });
}

async function ctl(path) {
  const r = await fetch(`${cfg.control}${path}`);
  assert.equal(r.status, 200);
}

// The outcome line: waits until it says what `re` expects (an earlier outcome may still be showing).
async function toast(page, re) {
  await page.waitForSelector("[data-result]:not([hidden])", { timeout: 15000 });
  try {
    await page.waitForFunction((src) => new RegExp(src).test(document.querySelector("[data-result-text]").textContent), re.source, { timeout: 15000 });
  } catch {
    assert.match(await page.textContent("[data-result-text]"), re);
  }
  return page.textContent("[data-result-text]");
}

async function open(browser, server, path, viewport = { width: 1280, height: 900 }) {
  const ctx = await browser.newContext({ viewport });
  await ctx.addCookies([{ name: "admin_session", value: cfg.cookies[server], url: cfg[server] }]);
  const page = await ctx.newPage();
  page.on("pageerror", (e) => errors.push(`${server}: ${e}`));
  await page.goto(`${cfg[server]}${path}`);
  await settled(page);
  return { ctx, page };
}

// Run a job (the button beside the title): pick the job, fill its fields, press Run…, and wait for the confirm's plan.
async function openRun(page, action, fill = {}) {
  await page.click("[data-title-actions] button:text-is('Run a job')");
  await page.waitForSelector("dialog#run-job[open]");
  await page.selectOption("dialog#run-job [data-job]", action);
  for (const [k, v] of Object.entries(fill)) {
    const el = page.locator(`dialog#run-job [name=${k}]`);
    if ((await el.evaluate((e) => e.tagName)) === "SELECT") await el.selectOption(v);
    else await el.fill(v);
  }
}

async function startForm(page, action, fill = {}) {
  await page.goto(`${cfg.act}/jobs`);
  await settled(page);
  await openRun(page, action, fill);
  await page.click("dialog#run-job button[type=submit]");
  await page.waitForSelector("dialog#confirm[open] .steps, dialog#confirm[open] .refused", { timeout: 15000 });
}

const errors = [];

(async () => {
  const browser = await chromium.launch();
  const { page } = await open(browser, "act", "/jobs");
  let roaster = null;
  let servedBefore = null;

  try {
    await check("Jobs: nothing started yet (empty); one Run a job button and a ? help beside the title", async () => {
      assert.match(await page.textContent("[data-answer]"), /0 running · 0 started from here/);
      await shoot(page, "jobs-empty");
      await page.click("[data-title-actions] button.help");
      await page.waitForSelector("dialog#help-jobs[open]");
      const help = await page.textContent("dialog#help-jobs");
      for (const label of ["Crawl", "Crawl one roaster", "Shopify retry", "Fetch health", "Merge", "Enrich", "Classify", "Build", "Site"]) {
        assert.match(help, new RegExp(label), label);
      }
      await shoot(page, "jobs-help", true);
      await page.keyboard.press("Escape");
      await openRun(page, "crawl", { connectors: "shopify" });
      assert.ok(await page.isHidden("dialog#run-job [data-field=roaster]"), "only the chosen job's fields");
      assert.match(await page.textContent("dialog#run-job [data-job-hint]"), /Every store on one platform/);
      await shoot(page, "jobs-run-sheet", true);
      await page.selectOption("dialog#run-job [data-job]", "site");
      assert.ok(await page.isVisible("dialog#run-job [data-site] a"), "Site is a link to GitHub");
      await page.keyboard.press("Escape");
    });

    await check("Catalog: exclude one coffee (confirm with a reason), then Undo from the outcome", async () => {
      await page.goto(`${cfg.act}/catalog?q=onyx`);
      await settled(page);
      const first = page.locator("input[data-pick] >> nth=0");
      roaster = JSON.parse(await first.getAttribute("data-pick")).roaster_id;
      await first.check(); // one ticked row: the bulk bar acts on it
      await page.click("[data-bulk] form[data-picks] button >> nth=0");
      await page.waitForSelector("dialog#confirm[open] [data-ask-reason]:not([hidden])");
      assert.match(await page.textContent("dialog#confirm [data-confirm-title]"), /Exclude this product\?/);
      // Each Apply to radio sits on its label's first line, before it (review M6).
      for (const w of [390, 1280]) {
        await page.setViewportSize({ width: w, height: w === 390 ? 844 : 900 });
        const off = await page.$$eval("dialog#confirm [data-ask-kind] label", (ls) => ls.map((l) => {
          const i = l.querySelector("input").getBoundingClientRect(), t = l.querySelector("span").getBoundingClientRect();
          return Math.abs(i.top - t.top) <= 6 && i.right <= t.left ? null : `${l.textContent.trim().slice(0, 20)}: radio ${i.top},${i.left} text ${t.top},${t.left}`;
        }).filter(Boolean));
        assert.deepEqual(off, [], `at ${w}px`);
      }
      await page.setViewportSize({ width: 1280, height: 900 });
      await shoot(page, "catalog-decide-dialog", true);
      await page.click("[data-confirm-go]");
      await page.waitForFunction(() => /reason/i.test(document.querySelector("[data-confirm-hint]").textContent)); // a reason is required
      await page.fill("#confirm-reason", "a drink mix, not coffee");
      await page.click("[data-confirm-go]");
      await toast(page, /Recorded 1 decision/);
      await settled(page);
      assert.ok(await page.locator("table form[data-write$='/undo']").count());
      // While the outcome line shows, the page keeps room under it, so a focused row isn't hidden (review M5).
      assert.equal(await page.evaluate(() => getComputedStyle(document.documentElement).scrollPaddingBottom), "120px");
      await shoot(page, "catalog-decided");
      await page.click("[data-result] [data-undo]");
      await toast(page, /Undone \(1\)/);
      await page.waitForFunction(() => !document.querySelector("table form[data-write$='/undo']"));
      await shoot(page, "catalog-undone");
    });

    await check("Catalog on a phone, writes on: the checkbox column stays 44 px and the product is pinned beside it", async () => {
      const { ctx, page: p } = await open(browser, "act", "/catalog", { width: 390, height: 844 });
      const measure = () => p.evaluate(() => {
        const frame = document.querySelector(".frame[aria-label=Products]");
        const pick = frame.querySelector("tbody td.pick"), name = frame.querySelector("tbody td.pick + th");
        const a = pick.getBoundingClientRect(), b = name.getBoundingClientRect();
        return { pick: a.width, gap: Math.round(b.left - a.right), name: b.width, frame: frame.clientWidth };
      });
      const flat = await measure();
      assert.ok(flat.pick <= 48, `the checkbox column is ${flat.pick}px`);
      assert.ok(Math.abs(flat.gap) <= 1, `the product sits ${flat.gap}px from the checkbox`);
      assert.ok(flat.pick + flat.name <= 0.7 * flat.frame, `the pinned columns take ${flat.pick + flat.name}px of ${flat.frame}px`);
      for (const scheme of ["light", "dark"]) {
        await p.emulateMedia({ colorScheme: scheme });
        await p.waitForTimeout(100);
        await axe(p, `catalog-on 390 ${scheme}`);
        await p.screenshot({ path: `${out}/catalog-on-390-${scheme}.png` });
      }
      await p.evaluate(() => { document.querySelector(".frame[aria-label=Products]").scrollLeft = 300; });
      const scrolled = await measure();
      assert.ok(Math.abs(scrolled.gap) <= 1, `scrolled, the product sits ${scrolled.gap}px from the checkbox`);
      for (const scheme of ["light", "dark"]) {
        await p.emulateMedia({ colorScheme: scheme });
        await p.waitForTimeout(100);
        await p.screenshot({ path: `${out}/catalog-on-scrolled-390-${scheme}.png` });
      }
      await ctx.close();
    });

    await check("Catalog: choose a group, exclude it by version hash, then undo one of it from its row", async () => {
      await page.check("input[data-pick] >> nth=0");
      await page.check("input[data-pick] >> nth=1");
      assert.match(await page.textContent("[data-bulk-count]"), /2 chosen/);
      await shoot(page, "catalog-chosen");
      await page.click("[data-bulk] form[data-picks] button >> nth=0");
      await page.waitForSelector("dialog#confirm[open] [data-ask-kind]:not([hidden])");
      assert.match(await page.textContent("dialog#confirm [data-confirm-title]"), /Exclude 2 products/);
      await page.check("dialog#confirm input[name=confirm-kind][value=input_hash]");
      await page.fill("#confirm-reason", "the same pasted sample-pack text");
      await page.click("[data-confirm-go]");
      await toast(page, /Recorded 2 decisions/);
      await settled(page);
      assert.equal(await page.locator("text=(group)").count(), 2);
      await shoot(page, "catalog-group");
    });

    await check("Release: decisions not in the served release; build a draft (confirm), then it is building", async () => {
      await page.goto(`${cfg.act}/release`);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /2 decision changes not in it/);
      await page.click("form[data-write='/api/drafts'] button");
      await page.waitForSelector("dialog#confirm[open]");
      assert.match(await page.textContent("[data-confirm-body]"), /--draft/);
      await shoot(page, "release-draft-confirm", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Started build/);
      await settled(page);
      assert.match(await page.textContent("main"), /building/);
      await shoot(page, "release-building");
    });

    await check("Release: the draft built; Publish is off until the live check, and says why", async () => {
      await ctl("/finish?job=build");
      await page.reload();
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /built/);
      assert.match(await page.textContent(".checks"), /no answered test crawl/);
      const pub = page.locator("button:text('Publish…')");
      assert.equal(await pub.getAttribute("aria-disabled"), "true");
      assert.match(await page.textContent("main"), /decision:exclude/); // the draft's changes, with their reason
      await shoot(page, "release-not-ready");
    });

    await check("Jobs: a live check (crawl one roaster, test mode): the confirm shows the exact arguments, then it runs", async () => {
      await startForm(page, "crawl-one", { connector: "shopify", roaster });
      const steps = await page.textContent("dialog#confirm .steps");
      assert.match(steps, new RegExp(`Cloud Run job crawl-shopify\\s*crawl --connector shopify --only ${roaster.replace(/\./g, "\\.")} --test t-`));
      assert.match(await page.textContent("dialog#confirm [data-confirm-title]"), /Start Crawl one roaster\?/);
      await shoot(page, "jobs-confirm", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Started crawl-shopify/);
      await settled(page);
      assert.ok(await page.isVisible("[data-poll]"));
      assert.match(await page.textContent("[data-answer]"), /1 running/);
      assert.ok(await page.isVisible("a.ev:text('logs')"));
      await runsOnAPhone(page, "jobs-running", { running: 1 });
      await shoot(page, "jobs-running");
    });

    await check("Jobs: the same roaster again is refused (once a day), with Confirm off and the reason shown", async () => {
      await startForm(page, "crawl-one", { connector: "shopify", roaster });
      assert.match(await page.textContent("dialog#confirm"), /in the last day/);
      assert.equal(await page.getAttribute("[data-confirm-go]", "aria-disabled"), "true");
      await shoot(page, "jobs-refused", true);
      await page.click("dialog#confirm [data-close]");
    });

    await check("Jobs: a running job can't start twice (no overlap)", async () => {
      await startForm(page, "crawl", { connectors: "shopify" });
      assert.match(await page.textContent("dialog#confirm"), /crawl-shopify is already running/);
      await page.click("dialog#confirm [data-close]");
    });

    await check("Jobs: success, polled in place; the test crawl says the store answered", async () => {
      await page.goto(`${cfg.act}/jobs`);
      await settled(page);
      await ctl("/finish?job=crawl-shopify");
      await page.waitForFunction(() => !document.querySelector("[data-runs]")?.textContent.includes("running"), null, { timeout: 15000 });
      assert.match(await page.textContent("[data-runs] tbody tr >> nth=0"), /succeeded[\s\S]*store: answered/);
      await runsOnAPhone(page, "jobs-success");
      await shoot(page, "jobs-success");
    });

    await check("Jobs: a double click on Confirm starts one run", async () => {
      await startForm(page, "fetch-health");
      await page.dblclick("[data-confirm-go]");
      await toast(page, /Started fetch-health/);
      await settled(page);
      assert.equal(await page.locator("[data-runs] tbody tr", { hasText: "Fetch health" }).count(), 1);
    });

    await check("Jobs: failure, with Cloud Run's message", async () => {
      await ctl("/finish?job=fetch-health&status=failed&message=Task%20failed%3A%20exit%201");
      await page.reload();
      await settled(page);
      assert.match(await page.textContent("[data-runs] tbody tr >> nth=0"), /failed[\s\S]*Task failed: exit 1/);
      await runsOnAPhone(page, "jobs-failed");
      await shoot(page, "jobs-failed");
    });

    await check("Jobs: cancel a running job (a destructive confirm)", async () => {
      await startForm(page, "merge", { week: w3 });
      await page.click("[data-confirm-go]");
      await toast(page, /Started merge/);
      await settled(page);
      await page.click("[data-runs] tbody tr >> nth=0 >> summary"); // Cancel is in the run's ⋯
      await page.click("[data-runs] form[data-write$='/cancel'] button");
      await page.waitForSelector("dialog#confirm[open]");
      assert.ok(await page.locator("[data-confirm-go].danger").count());
      await shoot(page, "jobs-cancel-confirm", true);
      await page.click("[data-confirm-go]");
      await page.waitForFunction(() => document.querySelector("[data-runs]")?.textContent.includes("cancelled"), null, { timeout: 15000 });
      await runsOnAPhone(page, "jobs-cancelled");
      await shoot(page, "jobs-cancelled");
    });

    await check("Jobs: Cloud Run refuses a start: nothing is pretended, the outcome says so", async () => {
      await ctl("/refuse?job=enrich-week");
      await startForm(page, "enrich-week", { week: w3 });
      await page.click("[data-confirm-go]");
      await toast(page, /Nothing started\. Not started: enrich-week: Cloud Run refused \(403\)/);
      await ctl("/refuse");
    });

    await check("Release: the live check holds, Publish (confirm), publishing, then published", async () => {
      await page.goto(`${cfg.act}/release`);
      await settled(page);
      assert.doesNotMatch(await page.textContent(".checks"), /no answered test crawl/);
      servedBefore = await page.getAttribute("[data-answer] span[title]", "title"); // the page shows a short id
      await page.click("button:text('Publish…')");
      await page.waitForSelector("dialog#confirm[open]");
      await shoot(page, "release-publish-confirm", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Started publish/);
      await settled(page);
      assert.match(await page.textContent("main"), /publishing/i);
      await shoot(page, "release-publishing");
      await ctl("/finish?job=publish");
      await page.reload();
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /published/);
      assert.match(await page.textContent("main"), /Served now/);
      await shoot(page, "release-published");
    });

    await check("Release: roll back to the release served before (a destructive confirm with a reason)", async () => {
      await page.goto(`${cfg.act}/release?build=${servedBefore}`);
      await settled(page);
      await page.click("form[data-write$='/rollback'] button");
      await page.waitForSelector("dialog#confirm[open] [data-ask-reason]:not([hidden])");
      await page.fill("#confirm-reason", "the publish removed the wrong coffee");
      await page.click("[data-confirm-go]");
      await toast(page, /Started publish/);
      await ctl("/finish?job=publish");
      await page.reload();
      await settled(page);
      assert.match(await page.textContent("main"), /Served now/);
      await shoot(page, "release-rolled-back");
    });

    await check("Release: a draft whose build fails, then Discard", async () => {
      await page.goto(`${cfg.act}/release`);
      await settled(page);
      await page.click("form[data-write='/api/drafts'] button");
      await page.click("[data-confirm-go]");
      await toast(page, /Started build/);
      await ctl("/finish?job=build&status=failed&message=dbt%20test%20failed");
      await page.reload();
      await settled(page);
      assert.match(await page.textContent("table[aria-label], .frame[aria-label=Drafts]"), /failed/);
      await page.click(".frame[aria-label=Drafts] form[data-write$='/discard'] button >> nth=0");
      await page.click("[data-confirm-go]");
      await settled(page);
      await page.waitForFunction(() => document.querySelector(".frame[aria-label=Drafts]")?.textContent.includes("discarded"));
      await shoot(page, "release-discarded");
    });

    await check("Log: every write, filterable, with the decisions download", async () => {
      await page.goto(`${cfg.act}/log`);
      await settled(page);
      const all = await page.textContent("[data-answer]");
      assert.match(all, /\d+ writes recorded/);
      for (const a of ["job start", "job cancel", "decide", "undo", "discard"]) assert.match(await page.textContent("table"), new RegExp(a));
      // A failed write is marked, with its outcome's word and mark (review M2).
      assert.ok(await page.locator("tbody tr.bad .st-bad", { hasText: "failed" }).count() > 0, "a failed write is marked");
      assert.equal(await page.evaluate(() => getComputedStyle(document.querySelector("tbody tr.bad > th")).boxShadow.includes("inset")), true);
      await shoot(page, "log");
      await page.selectOption("#action", "decide");
      await page.waitForURL(/action=decide/);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /2 decides recorded/);
      const r = await page.request.get(`${cfg.act}/api/decisions/export`);
      assert.equal(r.status(), 200);
      assert.equal((await r.json()).version, 1);
    });

    await check("Queue: open flags by product, the evidence group first, one line each", async () => {
      await page.goto(`${cfg.act}/queue`);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /3 products with open flags · 2 ready to remove/);
      assert.match(await page.textContent("tr.grp"), /2 products of [^ ]+ with the same evidence: non_coffee_type, verdict_flip · 2 supports · ready/);
      assert.match(await page.textContent("main"), /1 doubt · 1 restore/);
      await shoot(page, "queue");
    });

    await check("Queue: a case shows each flag's polarity and evidence, the listing, the fetches and the store", async () => {
      await page.click("table.flagged tbody tr:not(.grp) th a >> nth=2");
      await settled(page);
      const text = await page.textContent("main");
      for (const re of [/shared_body/, /doubts/, /restore/, /this sample pack includes three bags/, /Crawl flag/, /Live check/, /fetches, the last/]) assert.match(text, re);
      await shoot(page, "case");
    });

    await check("Case: turn the store's crawl flag off (a confirm with a reason)", async () => {
      await page.click("form[data-write$='/crawl'] button[type=submit]");
      await page.waitForSelector("dialog#confirm[open] #confirm-reason");
      assert.match(await page.textContent("dialog#confirm"), /Turn the crawl flag off/);
      await page.fill("#confirm-reason", "sells no coffee: drink mixes only");
      await page.click("[data-confirm-go]");
      await toast(page, /Crawl flag off/);
      await settled(page);
      assert.match(await page.textContent("main"), /sells no coffee: drink mixes only/);
    });

    await check("Queue: exclude the evidence group in one decision; its rows then say next draft", async () => {
      await page.goto(`${cfg.act}/queue`);
      await settled(page);
      await page.click("tr.grp button[type=submit]");
      await page.waitForSelector("dialog#confirm[open] #confirm-reason");
      assert.match(await page.textContent("dialog#confirm [data-confirm-title]"), /Exclude 2 products/);
      await shoot(page, "queue-group-confirm", true);
      await page.fill("#confirm-reason", "drink mixes: two families agree");
      await page.click("[data-confirm-go]");
      await toast(page, /Recorded 2 decisions/);
      await settled(page);
      assert.equal(await page.locator("text=excluded · next draft").count(), 2);
    });

    // The keyword filters: their own page, as Jobs is: one line, the list, Add filter opens a sheet with the form.
    async function addFilter(phrase) {
      await page.click("[data-title-actions] button:text-is('Add filter')");
      await page.waitForSelector("dialog#add-filter[open]");
      await page.fill("#kf-phrase", phrase);
      await page.check("form.kf-add input[name=field][value=title]");
      await page.fill("#kf-reason", "never coffee");
      await page.click("form.kf-add button[type=submit]");
      await page.waitForFunction(() => /the catalog|the served release/.test(document.querySelector("dialog#confirm[open] [data-confirm-body]")?.textContent || ""), null, { timeout: 30000 });
    }

    await check("Filters: the Add form says what to fix under each field", async () => {
      await page.goto(`${cfg.act}/filters`);
      await settled(page);
      await page.click("[data-title-actions] button:text-is('Add filter')");
      await page.waitForSelector("dialog#add-filter[open]");
      await page.click("form.kf-add button[type=submit]");
      await page.waitForFunction(() => document.querySelector("#kf-phrase-error")?.textContent === "Enter a word or phrase, 3 to 60 characters.");
      assert.equal(await page.getAttribute("#kf-phrase", "aria-invalid"), "true");
      assert.equal(await page.evaluate(() => document.activeElement.id), "kf-phrase");
      await shoot(page, "kf-add-errors", true);
      await page.keyboard.press("Escape");
    });

    await check("Filters: its own page, empty at first, the explanation behind ?", async () => {
      await page.goto(`${cfg.act}/filters`);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /^0 filters/);
      assert.match(await page.textContent("main"), /No keyword filters yet/);
      assert.equal(await page.isVisible("text=isn’t sent to Claude"), false, "the prose is behind ?");
      await shoot(page, "kf-empty");
      await page.click("[data-title-actions] button:text-is('Add filter')");
      await page.waitForSelector("dialog#add-filter[open]");
      await shoot(page, "kf-add-sheet", true);
      await page.keyboard.press("Escape");
    });

    await check("Filters: Add filter previews in plain words, with the details folded, before it saves", async () => {
      await addFilter("tea towel");
      const body = await page.textContent("dialog#confirm [data-confirm-body]");
      assert.doesNotMatch(body.split("Details")[0], /CLAUDE\.md|20\d{6}T/, "jargon is under Details");
      await shoot(page, "kf-preview", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Added the filter “tea towel”/);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /^1 filter \(1 in draft\) · /); // not published yet
      assert.match(await page.textContent("table.kf-list"), /tea towel/);
      await shoot(page, "kf-list");
    });

    await check("Filters: undo from Recent changes, through the same preview, then add it again", async () => {
      assert.equal(await page.isVisible("[data-result] [data-undo]"), false, "no undo without its preview");
      await page.click("details.settings summary:text-is('Recent changes')");
      await page.click("button:text-is('Undo…')");
      await page.waitForFunction(() => /the catalog/.test(document.querySelector("dialog#confirm[open] [data-confirm-body]")?.textContent || ""), null, { timeout: 30000 });
      await shoot(page, "kf-undo-preview", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Undone/);
      await settled(page);
      assert.match(await page.textContent("main"), /No keyword filters yet/);
      await addFilter("tea towel");
      await page.click("[data-confirm-go]");
      await toast(page, /Added the filter/);
      await settled(page);
    });

    await check("Queue: no keyword filters or JSON editor left on it", async () => {
      await page.goto(`${cfg.act}/queue`);
      await settled(page);
      assert.equal(await page.locator("#settings-doc, #kf-phrase").count(), 0);
    });

    await check("Queue: a rule's params are plain controls, checked first and saved", async () => {
      await page.click("details.settings summary.section");
      await page.fill("#p-shared_body-min_products", "4");
      await page.click("form.settings-form button[type=submit]");
      await page.waitForFunction(() => /Shared body: min products/.test(document.querySelector("dialog#confirm[open] [data-confirm-body]")?.textContent || ""));
      await shoot(page, "settings-check", true);
      await page.fill("#confirm-reason", "pasted text needs four products");
      await page.click("[data-confirm-go]");
      await toast(page, /Saved rule settings/);
      await settled(page);
      assert.match(await page.textContent("details.settings summary.section"), /version/);
    });

    await check("Sources: search first, one Filter / Sort panel, compact rows with a quiet status and a ⋯ menu", async () => {
      await page.goto(`${cfg.act}/sources`);
      await settled(page);
      const main = await page.textContent("main");
      assert.match(main, /unmarked of .* places/);
      assert.match(main, /roasters from the registry · 0 flagged as roasters/);
      assert.match(main, /Unreviewed/);
      assert.equal(await page.locator("table.sources tbody form[data-now]:visible").count(), 0, "no action button on a row");
      assert.ok(await page.evaluate(() => document.querySelector("form.search").compareDocumentPosition(document.querySelector("[data-answer]")) & Node.DOCUMENT_POSITION_FOLLOWING), "the search comes first");
      await shoot(page, "sources");
      await page.setViewportSize({ width: 390, height: 844 });
      for (const sel of ["[data-panel]", ".tabs a.on", "table.sources tbody summary >> nth=0"]) { // on screen at 390, 44 px targets
        const box = await page.locator(sel).first().boundingBox();
        assert.ok(box && box.x >= 0 && box.x + box.width <= 390 && box.height >= 44, `${sel} at ${JSON.stringify(box)}`);
      }
      await page.setViewportSize({ width: 320, height: 640 }); // reflow at 320 px (WCAG 1.4.10): no sideways scroll
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), 0);
      await page.setViewportSize({ width: 1280, height: 900 });
      await page.click("[data-panel]");
      await page.waitForSelector("dialog#filters[open]");
      await shoot(page, "sources-panel", true);
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.querySelector("dialog#filters").open);
      await page.click("[data-panel]");
      assert.ok(await page.isHidden("dialog#filters fieldset.sorts"), "a desktop sorts by the table's headers");
      await page.selectOption("dialog#filters select[name=tag]", "coffee_shop");
      await page.click("dialog#filters button[type=submit]");
      await settled(page);
      assert.match(await page.textContent("[data-panel]"), /Filter \/ Sort \(1\)/);
      assert.match(await page.textContent("[data-answer-matching]"), / of .* places match/);
    });

    await check("Sources: Needs review lists each unclear place with its site and the evidence; an answer shows, can be undone and changed", async () => {
      await page.goto(`${cfg.act}/sources`);
      await settled(page);
      assert.match(await page.textContent("[data-needs-review]"), /couldn’t settle 2 places/);
      await page.click("[data-needs-review] a");
      await page.waitForURL(/view=review/);
      await settled(page);
      const answer = async () => (await page.textContent("[data-answer]")).trim();
      const row = page.locator("[data-review='pine-street.example']");
      assert.equal(await answer(), "2 of 2 left to review");
      assert.equal(await row.locator("a.ev").getAttribute("href"), "https://pine-street.example/");
      assert.match(await row.textContent(), /doesn’t say who roasts/);
      await shoot(page, "sources-review");
      await page.setViewportSize({ width: 390, height: 844 });
      for (const b of await page.locator("[data-review] .btn").all()) {
        const box = await b.boundingBox();
        assert.ok(box && box.x >= 0 && box.x + box.width <= 390 && box.height >= 44, `an answer at ${JSON.stringify(box)}`);
      }
      await page.setViewportSize({ width: 320, height: 640 });
      assert.equal(await page.evaluate(() => document.documentElement.scrollWidth - window.innerWidth), 0);
      await page.setViewportSize({ width: 1280, height: 900 });
      await row.getByRole("button", { name: "Roaster: Pine Street Cafe", exact: true }).click();
      await toast(page, /^Marked Pine Street Cafe as a roaster\./);
      await page.waitForFunction(() => /^1 of 2 left/.test(document.querySelector("[data-answer]")?.textContent.trim()));
      assert.match(await row.textContent(), /Roaster/);
      await page.waitForFunction(() => document.activeElement?.closest("[data-review]")?.dataset.review === "pine-street.example"); // focus stays with the place
      await shoot(page, "sources-review-one");
      await page.click("[data-result] [data-undo]");
      await page.waitForFunction(() => /^2 of 2 left/.test(document.querySelector("[data-answer]")?.textContent.trim()));
      for (const id of ["pine-street", "north-harbor-coffee-and-provisions"]) {
        await page.locator(`[data-review='${id}.example']`).getByRole("button", { name: /^Not a roaster/ }).click();
        await page.waitForFunction((x) => /Not a roaster/.test(document.querySelector(`[data-review='${x}.example'] .mark`)?.textContent || ""), id);
      }
      assert.equal(await answer(), "All 2 reviewed");
      assert.match(await page.textContent("main"), /next draft you publish on Release/);
      await shoot(page, "sources-review-done");
      await row.getByRole("button", { name: "Clear answer: Pine Street Cafe" }).click();
      await page.waitForFunction(() => /^1 of 2 left/.test(document.querySelector("[data-answer]")?.textContent.trim()));
    });

    await check("Sources: Needs review with a slow admin, one that fails, and another tab's answer", async () => {
      const part = "**/part/sources?view=review";
      await page.route(part, async (r) => { await new Promise((ok) => setTimeout(ok, 1500)); await r.continue(); });
      await page.goto(`${cfg.act}/sources?view=review`);
      assert.ok(await page.isVisible("[data-loading]"));
      await settled(page);
      assert.ok(await page.isVisible("table.places"));
      await page.unroute(part);
      await page.route(part, (r) => r.abort());
      await page.goto(`${cfg.act}/sources?view=review`);
      await page.waitForSelector("[data-retry]");
      await shoot(page, "sources-review-unreachable");
      await page.unroute(part);
      await page.click("[data-retry]");
      await page.waitForSelector("table.places");
      const row = page.locator("[data-review='pine-street.example']");
      const stale = await page.evaluate(() => JSON.parse(document.querySelector("[data-review='pine-street.example'] input[name=items]").value));
      await page.evaluate((items) => fetch("/api/sources/flags", { method: "POST", credentials: "same-origin", headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" },
        body: JSON.stringify({ key: "other-tab-review", flag: "not_roaster", items }) }), stale);
      await row.getByRole("button", { name: "Roaster: Pine Street Cafe", exact: true }).click();
      await toast(page, /^Not saved: already answered in another tab/);
      await page.waitForFunction(() => /Not a roaster/.test(document.querySelector("[data-review='pine-street.example'] .mark")?.textContent || "")); // the page caught up
      await shoot(page, "sources-review-conflict", true);
      await page.reload(); // clear both answers, so the checks after this one count only their own flags
      await settled(page);
      for (const left of [1, 2]) {
        await page.getByRole("button", { name: /^Clear answer:/ }).first().click();
        await page.waitForFunction((n) => new RegExp(`^${n} of 2 left`).test(document.querySelector("[data-answer]")?.textContent.trim()), left);
      }
      for (const down of ["off", "down"]) { // read-only, or no control plane: the places, no answers, no buttons
        const { ctx, page: p } = await open(browser, down, "/sources?view=review");
        assert.equal(await p.locator("[data-review]").count(), 2);
        assert.equal(await p.locator("[data-review] .btn").count(), 0);
        assert.match(await p.textContent("[data-answer]"), /flags can’t be read now/);
        assert.match(await p.textContent("main"), /You can’t answer right now/);
        await shoot(p, `sources-review-${down}`);
        await ctx.close();
      }
    });

    await check("Sources (desktop): a data table; a header sorts by its column, both ways, and says so (aria-sort)", async () => {
      await page.goto(`${cfg.act}/sources`);
      await settled(page);
      const heads = await page.$$eval("table.sources thead th", (ths) => ths.filter((t) => t.offsetParent && !t.querySelector(".vh")).map((t) => t.textContent.replace(/[↑↓]/g, "").trim()));
      assert.deepEqual(heads.filter(Boolean), ["Name", "Domain", "City", "State", "Tag", "Hints", "Status", "First seen"]);
      const row = await page.locator("table.sources tbody tr >> nth=0").boundingBox();
      assert.ok(row.height >= 44 && row.height < 56, `a dense row, ${row.height}px`);
      await page.click("table.sources thead a.sort:has-text('First seen')");
      await settled(page);
      assert.equal(await page.getAttribute("table.sources thead th[aria-sort]", "aria-sort"), "ascending");
      await page.click("table.sources thead a.sort:has-text('First seen')");
      await settled(page);
      assert.equal(await page.getAttribute("table.sources thead th[aria-sort]", "aria-sort"), "descending");
      assert.match(await page.textContent("table.sources thead th[aria-sort]"), /First seen↓/);
      await shoot(page, "sources-sorted");
      await page.evaluate(() => scrollTo(0, 2000)); // the header stays in view
      const top = await page.locator("table.sources thead th >> nth=1").boundingBox();
      assert.ok(top.y >= -1 && top.y < 60, `sticky header at ${top.y}`);
    });

    await check("Sources: a row's ⋯ menu flags one place Roaster (keyboard too), then Undo from the outcome", async () => {
      await page.goto(`${cfg.act}/sources?q=${encodeURIComponent("https://www.ember-roastworks.example/shop")}`); // a pasted address finds its domain
      await settled(page);
      assert.match(await page.textContent("[data-answer-matching]"), /^1 of /);
      assert.match(await page.textContent("table.sources"), /roast in the name/);
      await page.focus("table.sources summary");
      await page.keyboard.press("Enter");
      await page.waitForSelector("details[data-rowmenu][open]");
      await page.keyboard.press("Escape");
      await page.waitForFunction(() => !document.querySelector("details[data-rowmenu][open]"));
      assert.ok(await page.evaluate(() => document.activeElement.matches("details[data-rowmenu] summary")), "focus back on ⋯");
      await page.click("table.sources summary");
      await shoot(page, "sources-menu", true);
      await page.click("details[data-rowmenu][open] button:text-is('Roaster')");
      await toast(page, /Marked 1 place as a roaster\./);
      await settled(page);
      assert.match(await page.textContent("table.sources"), /Roaster/);
      await page.click("[data-result] [data-undo]");
      await toast(page, /Undone \(1\)/);
      await settled(page);
      assert.match(await page.textContent("table.sources"), /Unreviewed/);
      await page.click("table.sources summary");
      await page.click("details[data-rowmenu][open] button:text-is('Roaster')");
      await toast(page, /^Marked 1 place as a roaster\.$/);
      await page.waitForFunction(() => /Roaster/.test(document.querySelector("table.sources td.c-status")?.textContent || "") && !/Unreviewed/.test(document.querySelector("table.sources td.c-status").textContent));
    });

    await check("Sources: Pull now from a row's ⋯ menu: the Jobs confirm in plain words, one job (probe, then a counted crawl)", async () => {
      await page.click("table.sources summary");
      await page.click("details[data-rowmenu][open] button:text-is('Pull now')");
      await page.waitForSelector("dialog#confirm[open] .plan-details");
      assert.ok(await page.isHidden("[data-result]"), "the outcome line steps aside for the confirm");
      assert.match(await page.textContent("dialog#confirm [data-confirm-title]"), /^Probe and crawl 1 place\?$/);
      assert.match(await page.textContent("dialog#confirm [data-confirm-body]"), /^ember-roastworks\.example\. One job probes it, then crawls/);
      assert.ok(!(await page.isVisible("dialog#confirm .steps")), "the command waits behind Details");
      await shoot(page, "sources-pull-confirm", true);
      await page.click("dialog#confirm .plan-details summary");
      assert.match(await page.textContent("dialog#confirm .steps"), /coffeedata pull --only ember-roastworks\.example --run-date/);
      await page.click("[data-confirm-go]");
      await toast(page, /Started pull/);
      await ctl("/finish?job=pull");
    });

    await check("Sources: select two places (tap a row, tick a box), then Not a roaster from the action bar", async () => {
      await page.goto(`${cfg.act}/sources?status=unreviewed`);
      await settled(page);
      await page.click("table.sources tbody tr >> nth=0 >> .pname"); // a tap on the row selects it
      await page.check("input[data-pick] >> nth=1");
      assert.match(await page.textContent("[data-bulk-count]"), /2 selected/);
      await shoot(page, "sources-selected", true);
      await page.click("[data-bulk] button:text-is('Not a roaster')");
      await toast(page, /Marked 2 places as not roasters\./);
      await settled(page);
      assert.match(await page.textContent("[data-counts]"), /1 flagged as a roaster · 2 flagged as not roasters/);
    });

    // A made-up roaster (tests/test_admin_browser.py adds it to the served registry): a hand-flag example must never
    // read as a decision about a real one.
    await check("Sources: a registry roaster's ⋯ menu marks it a chain; the reason wraps, a refusal stays in the sheet", async () => {
      await page.goto(`${cfg.act}/sources?q=example-roasters.test`);
      await settled(page);
      const row = page.locator("table.sources tbody tr", { hasText: "example-roasters.test" });
      await row.locator("details[data-rowmenu] > summary").click();
      assert.match(await row.locator(".menu").textContent(), /Not a chain\. \d+ stores? counted: 20 or fewer\./);
      // the chain flag is its own group, under the roaster flag
      assert.ok(await row.locator(".menu .menugroup[role=group][aria-label=Chain] button:text-is('Mark as a chain…')").count());
      await shoot(page, "sources-chain-menu", true);
      await row.locator("button:text-is('Mark as a chain…')").click();
      await page.waitForSelector("dialog#confirm[open] #confirm-reason");
      assert.match(await page.textContent("#confirm-h"), /^Mark Example Roasters as a chain\?$/);
      await page.fill("#confirm-reason", "x");
      await page.click("[data-confirm-go]");
      await page.waitForFunction(() => /reason/.test(document.querySelector("[data-confirm-hint]").textContent));
      await shoot(page, "sources-chain-refused", true);
      const long = "It runs far more than 20 cafés, which Overture doesn't tag as roasteries, so its store count reads low: checked on its store locator";
      await page.fill("#confirm-reason", long);
      const box = await page.$eval("#confirm-reason", (t) => ({ sh: t.scrollHeight, ch: t.clientHeight }));
      assert.ok(box.sh <= box.ch + 2, `the reason is cut off: ${JSON.stringify(box)}`); // it wraps and grows: all of it shows
      await page.press("#confirm-reason", "Enter"); // one line: Enter adds no break and confirms nothing
      assert.equal(await page.inputValue("#confirm-reason"), long);
      assert.ok(await page.$("dialog#confirm[open]"), "Enter in the reason closed the confirm");
      await shoot(page, "sources-chain-confirm", true);
      await page.click("[data-confirm-go]");
      await toast(page, /Marked example-roasters\.test as a chain\. It takes effect when a draft of it is published\./);
      await settled(page);
      assert.match(await page.textContent("table.sources tbody tr"), /Chain \(pending\)/); // pending until published
      await page.goto(`${cfg.act}/sources?chain=to_chain`);
      await settled(page);
      assert.match(await page.textContent("table.sources"), /example-roasters\.test/);
      await shoot(page, "sources-chain-filtered");
    });

    await check("Release: the draft carries the rule settings, the crawl flag, the keyword filter and the chain flag", async () => {
      await page.goto(`${cfg.act}/release`);
      await settled(page);
      assert.match(await page.textContent("[data-answer]"), /rule settings, 1 crawl flag, 1 source flag, 1 keyword filter, 1 chain flag not in it/);
      assert.match(await page.textContent("[data-part]"), /example-roasters\.test becomes a chain/);
    });

    await check("The Monday window: refused, then started with a recorded reason", async () => {
      const { ctx, page: p } = await open(browser, "window", "/jobs");
      await openRun(p, "merge");
      await p.click("dialog#run-job button[type=submit]");
      await p.waitForSelector("dialog#confirm[open] .notice");
      assert.match(await p.textContent("dialog#confirm"), /Monday crawl window/);
      await p.click("[data-confirm-go]");
      await p.waitForFunction(() => document.querySelector("[data-confirm-hint]").textContent.includes("override"));
      await shoot(p, "jobs-window", true);
      await p.fill("#confirm-override", "re-run the merge after a 429 storm");
      await p.click("[data-confirm-go]");
      await toast(p, /Started merge/);
      await settled(p);
      assert.match(await p.textContent("[data-runs]"), /window overridden/);
      await ctx.close();
    });

    await check("A slow Cloud Run: the Confirm button shows it is working, then the outcome", async () => {
      const { ctx, page: p } = await open(browser, "slow", "/jobs", { width: 390, height: 844 });
      await openRun(p, "fetch-health");
      await p.click("dialog#run-job button[type=submit]");
      await p.waitForSelector("dialog#confirm[open] .steps");
      await p.click("[data-confirm-go]");
      await p.waitForSelector("[data-confirm-go][aria-disabled=true] .cup");
      await p.screenshot({ path: `${out}/jobs-slow-390-light.png` });
      await axe(p, "jobs-slow 390 light");
      await toast(p, /Started fetch-health/);
      await ctx.close();
    });

    await check("Writes off: the pages read, the actions say why", async () => {
      const { ctx, page: p } = await open(browser, "off", "/catalog");
      const main = await p.textContent("main");
      assert.match(main, /Actions are off: the control plane, Cloud Run and the snapshot store aren’t set up/);
      assert.doesNotMatch(main, /ADMIN_|GOOGLE_CLOUD/); // the settings are in the runbook, not on the page (review M9)
      assert.match(await p.getAttribute(".notice a.ev", "href"), /runbook\/troubleshooting\.md/);
      assert.equal(await p.locator("[data-bulk], input[data-pick]").count(), 0);
      await shoot(p, "writes-off");
      // Without a control plane, Jobs and Log don't know their counts, and say so; Jobs points to no hidden button.
      await p.goto(`${cfg.off}/jobs`);
      await p.waitForSelector("section[data-part][aria-busy='false']");
      assert.match(await p.textContent("[data-answer]"), /Running: unknown/);
      assert.doesNotMatch(await p.textContent("main"), /\b0 running|Run a job starts one/);
      await shoot(p, "off-jobs");
      await p.goto(`${cfg.off}/log`);
      await p.waitForSelector("section[data-part][aria-busy='false']");
      assert.match(await p.textContent("[data-answer]"), /Writes recorded: unknown/);
      assert.equal(await p.locator("a[href='/api/decisions/export']").count(), 0);
      await shoot(p, "off-log");
      await ctx.close();
    });

    await check("The control plane is down: the page degrades (no actions, says why), and a write is refused with nothing started", async () => {
      const { ctx, page: p } = await open(browser, "down", "/jobs");
      assert.match(await p.textContent("main"), /control plane can.t be read right now/); // degraded, not blank
      assert.match(await p.textContent("[data-answer]"), /Running: unknown/); // not "0 running" (review M3)
      assert.equal(await p.locator("form[data-write]").count(), 0);
      await shoot(p, "control-plane-down");
      const r = await p.evaluate(async () => (await fetch("/api/jobs/merge/runs", { method: "POST", headers: { "Content-Type": "application/json", "X-Requested-With": "fetch" }, body: JSON.stringify({ key: "k" }) })).status);
      assert.equal(r, 503);
      await ctx.close();
    });

    await check("Log: a refused write has the warn mark, not the failure's", async () => {
      // the Monday window's refusal, above, is in the window service's log
      const { ctx, page: p } = await open(browser, "window", "/log?action=job_start");
      const refused = p.locator("tbody tr", { has: p.locator(".st-warn", { hasText: "refused" }) });
      assert.ok(await refused.count() > 0, "a refused start is in the log");
      assert.equal(await p.locator("tbody tr.bad .st-warn").count(), 0, "a refusal isn't marked as a failure");
      await shoot(p, "log-refused");
      await ctx.close();
    });

    await check("CSRF: a write without the same-origin markers is refused", async () => {
      const r = await page.evaluate(async () => (await fetch("/api/decisions", { method: "POST", headers: { "Content-Type": "application/json" }, body: JSON.stringify({ key: "k" }) })).status);
      assert.equal(r, 403);
    });

    await check("Signed out: a write sends you to sign in, saying the session ended", async () => {
      await page.goto(`${cfg.act}/catalog`);
      await settled(page);
      await page.context().clearCookies();
      await page.check("input[data-pick] >> nth=0");
      await page.click("[data-bulk] form[data-picks] button >> nth=0");
      await page.fill("#confirm-reason", "this will not be recorded");
      const ended = page.waitForRequest((r) => r.url().includes("/signin?ended=1"));
      await page.click("[data-confirm-go]");
      await ended; // (this test service has no passkey, so sign-in then forwards to enrollment)
    });

    await check("no script errors on any page", async () => assert.deepEqual(errors, []));
    await check("axe: no serious or critical issues, and no sideways scroll at 390 px", async () =>
      assert.deepEqual(problems, [], problems.join("\n")));
  } finally {
    await browser.close();
    fs.writeFileSync(`${out}/matrix.json`, JSON.stringify(matrix, null, 1));
    for (const m of matrix) console.log(`${m.result.padEnd(4)}  ${m.check}${m.detail ? `\n      ${m.detail}` : ""}`);
  }
  process.exit(matrix.some((m) => m.result !== "pass") ? 1 : 0);
})().catch((e) => {
  console.error(e);
  process.exit(1);
});
