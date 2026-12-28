import assert from "node:assert/strict";
import { chromium } from "playwright";
import { build } from "vite";

const { output } = await build({ logLevel: "error", build: { write: false } });
const assets = new Map(output.map((file) => ["/" + file.fileName, file.code ?? file.source]));
const command = "train " + "x".repeat(500);
const flight = {
  flight: 118,
  project: "example-project",
  title: command,
  command,
  status: "complete",
  recorded: true,
  started: 1,
  seconds: 120,
};
const events = Array.from({ length: 32 }, (_, id) => ({
  id,
  command_id: String(id),
  started: 1,
  kind: "command",
  action: command,
  source: "Browser",
  exit_code: 0,
}));
const query = {
  catalog: [{ name: "moments", question: "Where did time go?" }],
  columns: ["label", "ms"],
  meanings: [],
  rows: [[command, 12]],
  started: 1,
};
const browser = await chromium.launch();
try {
  const page = await browser.newPage();
  page.setDefaultTimeout(10000);
  const errors = new Set();
  page.on("pageerror", (error) => errors.add(error.message));
  let holdRefresh;
  let failRefresh = false;
  await page.route("**/*", async (route) => {
    const { pathname } = new URL(route.request().url());
    if (pathname === "/test")
      return route.fulfill({
        contentType: "text/html",
        body: '<iframe style="border:0;height:800px"></iframe>',
      });
    if (pathname === "/activity" && holdRefresh) await holdRefresh;
    if (pathname === "/activity" && failRefresh)
      return route.fulfill({ status: 503, body: "Unavailable " + "x".repeat(150) });
    const json = {
      "/flights": [flight],
      "/activity": events,
      "/118/summary": flight,
      "/118/query": query,
    }[pathname];
    if (json) return route.fulfill({ json });
    const asset = assets.get(pathname);
    return route.fulfill({
      contentType: !asset ? "text/html" : pathname.endsWith(".js") ? "text/javascript" : "text/css",
      body: asset ?? assets.get("/index.html"),
    });
  });
  await page.goto("http://layout.test/test");
  const frame = page.frames()[1];
  for (const path of ["/", "/history", "/118?view=moments"]) {
    await frame.goto("http://layout.test" + path);
    await frame.waitForSelector("td");
    const issues = await frame.evaluate(() => {
      const failures = new Map();
      const element = window.frameElement;
      const listing = document.querySelector(".listing");
      const tabs = document.querySelector(".tabs");
      const current = tabs?.querySelector("a[aria-current]");
      const next = tabs?.querySelector('a[href="?view=health"]');
      const positions = () => Array.from(tabs.children, (a) => [a.offsetLeft, a.offsetTop]).join();
      for (let width = 320; width <= 1920; width++) {
        element.style.width = width + "px";
        function check(condition, reason) {
          if (!condition && !failures.has(reason)) failures.set(reason, width);
        }
        check(document.documentElement.scrollWidth <= innerWidth, "page overflow");
        if (listing) {
          check(document.documentElement.scrollHeight <= innerHeight, "nested vertical scroll");
          if (width >= 1280)
            check(listing.scrollWidth <= listing.clientWidth, "unnecessary table overflow");
        }
        if (tabs) {
          const before = positions(),
            height = tabs.offsetHeight;
          current.removeAttribute("aria-current");
          next.setAttribute("aria-current", "page");
          check(before === positions(), "selection moved links");
          check(height === tabs.offsetHeight, "selection wrapped toolbar");
          next.removeAttribute("aria-current");
          current.setAttribute("aria-current", "page");
        }
      }
      return Array.from(failures, ([reason, width]) => reason + " at " + width + "px");
    });
    for (const issue of issues) errors.add(path + " " + issue);
    if (path === "/history") {
      await page.locator("iframe").evaluate((el) => (el.style.width = "740px"));
      const positions = () =>
        frame
          .locator("header input,header button,.listing")
          .evaluateAll((nodes) =>
            nodes.map((n) => [n.offsetLeft, n.offsetTop, n.offsetWidth]).join(),
          );
      const before = await positions();
      let release;
      holdRefresh = new Promise((resolve) => (release = resolve));
      const refresh = frame.getByRole("button", { name: "Refresh" });
      await refresh.hover();
      if (before !== (await positions())) errors.add("hover moved controls");
      await refresh.focus();
      if (before !== (await positions())) errors.add("focus moved controls");
      await refresh.click();
      await frame.waitForSelector('[aria-busy="true"]');
      if (before !== (await positions())) errors.add("refresh moved controls at 740px");
      release();
      await frame.waitForSelector('[aria-busy="false"]');
      if (before !== (await positions())) errors.add("refresh changed layout");
      await frame.getByRole("searchbox").fill("missing");
      await frame.waitForSelector(".empty");
      failRefresh = true;
      await refresh.click();
      await frame.waitForSelector('[role="alert"]');
      if (
        await frame.evaluate(
          () =>
            document.documentElement.scrollWidth > innerWidth ||
            document.documentElement.scrollHeight > innerHeight,
        )
      )
        errors.add("error overflow");
      failRefresh = false;
    }
  }
  assert.deepEqual([...errors], []);
} finally {
  await browser.close();
}
