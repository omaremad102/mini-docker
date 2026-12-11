// Run with Playwright against a running dashboard with CPU delegation and per-task perf.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

async function main() {
  const name = `schedule-ui-${process.pid}-${Date.now()}`;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ baseURL: process.argv[2] ?? "http://127.0.0.1:5173" });
    page.setDefaultTimeout(8000);
    await page.goto("/");
    const row = page.getByRole("row").filter({ has: page.getByRole("rowheader", { name, exact: true }) });
    const monitor = page.getByRole("link", { name: "CPU Scheduling Monitor" });
    const manager = page.getByRole("link", { name: "Process manager" });
    const select = page.getByLabel("Managed process", { exact: true });
    const timeline = page.getByRole("region", { name: "Execution timeline" });
    let pid;
    async function view() {
      await monitor.click();
      await select.selectOption(`${pid}:${name}`);
    }
    async function field(label) {
      return page.getByText(label, { exact: true }).locator("xpath=following-sibling::dd").textContent();
    }
    try {
      await page.getByLabel("Application name").fill(name);
      await page.getByLabel("Workload", { exact: true }).selectOption("cpu");
      await page.getByLabel("CPU limit", { exact: true }).selectOption("50");
      await page.getByLabel("CPU Priority", { exact: true }).selectOption("high");
      await page.getByRole("button", { name: "Start application" }).click();
      pid = Number(await row.getByRole("cell").first().textContent());
      await view();
      await page.getByRole("heading", { name: "CPU Scheduling Monitor" }).waitFor();
      await page.getByRole("img", { name: /Recent CPU usage samples/ }).waitFor();
      assert.equal(await field("Linux PID"), String(pid));
      assert.equal(await field("CPU weight (cpu.weight)"), "200");
      assert.match(await field("Scheduling policy"), /SCHED_OTHER/);
      await timeline.getByRole("button", { name: "Start recording" }).click();
      await timeline.getByRole("img", { name: /Recorded main-thread CPU intervals/ }).waitFor();
      await timeline.getByRole("button", { name: "Stop recording" }).click();
      await timeline.getByText(/Recording ended/).waitFor();
      await timeline.getByText("Recorded CPU intervals", { exact: true }).click();
      const interval = timeline.getByRole("row").nth(1).getByRole("cell");
      assert.match(await interval.nth(0).textContent(), /^\d+$/);
      assert(parseFloat(await interval.nth(2).textContent()) > parseFloat(await interval.nth(1).textContent()));
      await page.setViewportSize({ width: 360, height: 800 });
      const layout = await page.evaluate(() => {
        const overflow = [...document.body.querySelectorAll("*")].filter((element) => {
          const parentScroll = element.closest(".table-scroll");
          return (!parentScroll || element === parentScroll) &&
            element.getBoundingClientRect().right > window.innerWidth;
        }).map((element) => element.className || element.tagName);
        return { width: window.innerWidth, scrollWidth: document.documentElement.scrollWidth, overflow };
      });
      assert(layout.scrollWidth <= layout.width, `monitor page overflow: ${JSON.stringify(layout)}`);
      await page.setViewportSize({ width: 1280, height: 800 });

      await manager.click();
      await row.getByRole("button", { name: `Pause ${name}`, exact: true }).click();
      await row.getByRole("button", { name: `Resume ${name}`, exact: true }).waitFor();
      await view();
      await page.getByText("T · Stopped", { exact: true }).waitFor();
      await manager.click();
      await row.getByRole("button", { name: `Resume ${name}`, exact: true }).click();
      await row.getByRole("button", { name: `Pause ${name}`, exact: true }).waitFor();
      await row.getByRole("button", { name: `Stop ${name}`, exact: true }).click();
      await row.waitFor({ state: "detached" });
      await monitor.click();
      assert.equal(await select.locator(`option[value="${pid}:${name}"]`).count(), 0);
      console.log("PASS Chromium: scheduling page, selection, real timeline, pause/resume, exit and mobile layout");
    } finally {
      if (pid) {
        await page.request.post("/api/processes/stop", { data: { name, pid }, timeout: 5000 });
      }
    }
  } finally {
    await browser.close();
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
