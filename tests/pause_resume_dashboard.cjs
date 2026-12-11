// Run with Playwright and Chromium against a dashboard with a delegated manager.
const assert = require("node:assert/strict");
const { chromium } = require("playwright");

async function main() {
  const url = process.argv[2] ?? "http://127.0.0.1:5173";
  const name = `pause-ui-${process.pid}-${Date.now()}`;
  const browser = await chromium.launch();
  try {
    const page = await browser.newPage({ baseURL: url });
    page.setDefaultTimeout(7000);
    await page.goto(url);
    const row = page.getByRole("row").filter({ has: page.getByRole("rowheader", { name }) });
    const pause = row.getByRole("button", { name: `Pause ${name}` });
    const resume = row.getByRole("button", { name: `Resume ${name}` });
    const stop = row.getByRole("button", { name: `Stop ${name}` });
    const cells = row.getByRole("cell");

    async function checkState(status, available, hidden) {
      await row.getByText(status, { exact: true }).waitFor();
      assert(await available.isVisible());
      assert(await stop.isVisible());
      assert.equal(await hidden.count(), 0);
    }

    async function clickAction(button, action, pid) {
      const [response] = await Promise.all([
        page.waitForResponse((reply) => reply.url().endsWith(`/api/processes/${action}`)),
        button.click(),
      ]);
      assert.equal(response.status(), 200, JSON.stringify(await response.json()));
      assert.deepEqual(response.request().postDataJSON(), { name, pid });
    }

    try {
      await page.getByLabel("Application name").fill(name);
      await page.getByLabel("Workload", { exact: true }).selectOption("cpu");
      await page.getByLabel("CPU limit", { exact: true }).selectOption("50");
      await page.getByLabel("RAM limit", { exact: true }).selectOption("128");
      const priority = page.getByLabel("CPU Priority", { exact: true });
      assert.equal(await priority.inputValue(), "normal");
      await priority.selectOption("high");
      const [launch] = await Promise.all([
        page.waitForResponse((reply) => reply.request().method() === "POST" &&
          reply.url().endsWith("/api/processes")),
        page.getByRole("button", { name: "Start application" }).click(),
      ]);
      assert.equal(launch.status(), 201, JSON.stringify(await launch.json()));
      assert.equal(launch.request().postDataJSON().cpuPriority, "high");
      await checkState("Running", pause, resume);
      const pid = Number(await cells.first().textContent());
      const limits = cells.nth(4);
      assert.match(await limits.textContent(), /CPU 50%.*RAM 128 MiB/);
      assert.match(await limits.textContent(), /Priority High.*CPU weight 200/);

      await clickAction(pause, "pause", pid);
      await checkState("Paused", resume, pause);
      assert.equal(Number(await cells.first().textContent()), pid);
      await row.getByText("0.0%", { exact: true }).waitFor();
      assert.match(await cells.nth(3).textContent(), /\d+\.\d MB/);
      assert.match(await limits.textContent(), /CPU 50%.*RAM 128 MiB/);
      assert.match(await limits.textContent(), /Priority High.*CPU weight 200/);

      await clickAction(resume, "resume", pid);
      await checkState("Running", pause, resume);
      assert.equal(Number(await cells.first().textContent()), pid);
      assert.match(await limits.textContent(), /CPU 50%.*RAM 128 MiB/);
      assert.match(await limits.textContent(), /Priority High.*CPU weight 200/);

      await clickAction(pause, "pause", pid);
      await checkState("Paused", resume, pause);
      await clickAction(stop, "stop", pid);
      await row.waitFor({ state: "detached" });
      console.log("PASS Chromium: priority selector defaults to Normal, launches High, and preserves weight through Pause and Resume");
    } finally {
      const response = await page.request.get("/api/processes", { timeout: 5000 });
      if (response.ok()) {
        const { processes } = await response.json();
        const workload = processes.find((process) => process.name === name);
        if (workload) {
          await page.request.post("/api/processes/stop", {
            data: { name, pid: workload.pid },
            timeout: 5000,
          });
        }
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
