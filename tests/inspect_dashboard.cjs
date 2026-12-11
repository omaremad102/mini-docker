// Use the same TMPDIR as the running dashboard and manager.
const assert = require("node:assert/strict");
const { execFileSync } = require("node:child_process");
const { mkdtempSync, rmSync, writeFileSync } = require("node:fs");
const { tmpdir } = require("node:os");
const { join, resolve } = require("node:path");
const { chromium } = require("playwright");

const sections = [
  "PROCESS STATE", "PROCESS NUMBER", "PROGRAM COUNTER", "CPU REGISTERS",
  "MEMORY INFORMATION", "LIST OF OPEN FILES", "ADDITIONAL PROCESS INFORMATION",
];

function cli(...args) {
  return execFileSync(resolve(__dirname, "../build/minidocker"), args, { encoding: "utf8", timeout: 5000 });
}

function stopIfPresent(name, pid) {
  if (!pid) return;
  try {
    cli("stop", name, pid);
  } catch (error) {
    if (!error.stderr?.includes("no running process named")) throw error;
  }
}

async function checkLayout(page, inspector) {
  for (const width of [360, 768, 1440]) {
    await page.setViewportSize({ width, height: 900 });
    const fitted = await inspector.evaluate((panel) => {
      const boxes = [...panel.querySelectorAll(".pcb-section")].map((section) => ({
        ...section.getBoundingClientRect().toJSON(),
        fits: section.scrollWidth <= section.clientWidth + 1,
      }));
      return panel.scrollWidth <= panel.clientWidth + 1
        && document.documentElement.scrollWidth <= window.innerWidth
        && boxes.every(({ top, left, right, fits }, index) =>
          fits && left === boxes[0].left && right === boxes[0].right &&
          (index === 0 || top >= boxes[index - 1].bottom));
    });
    assert(fitted, `PCB did not fit or stack at ${width}px`);
  }
}

async function main() {
  const url = process.argv[2] ?? "http://127.0.0.1:5173";
  const name = `pcb-ui-${process.pid}-${Date.now()}`;
  const other = `${name}-other`;
  const folder = mkdtempSync(join(tmpdir(), "mini-pcb-ui-"));
  const file = join(folder, "<strong>literal " + "x".repeat(190));
  let browser;
  let pid;
  let otherPid;
  try {
    writeFileSync(file, "descriptor target");
    browser = await chromium.launch();
    const page = await browser.newPage({ baseURL: url });
    page.setDefaultTimeout(7000);
    const requests = [];
    const stops = [];
    page.on("request", (request) => {
      const target = new URL(request.url());
      if (target.pathname === "/api/processes/inspect") requests.push(target.searchParams.get("name"));
      if (target.pathname === "/api/processes/stop") stops.push(request.postDataJSON());
    });

    cli("run", "--name", name, "--cpu", "50", "--memory", "128", "--cpu-priority", "low",
      "--", "/usr/bin/python3", "-c",
      "import sys, time; files = [open(sys.argv[1]) for _ in range(40)]; time.sleep(60)", file);
    pid = cli("inspect", name).match(/^pid\t(\d+)$/m)[1];
    cli("run", "--name", other, "--", "/bin/sleep", "60");
    otherPid = cli("inspect", other).match(/^pid\t(\d+)$/m)[1];

    await page.goto("/");
    const inspector = page.getByRole("region", { name: "Process Inspector" });
    const row = (workload) => page.getByRole("row")
      .filter({ has: page.getByRole("rowheader", { name: workload, exact: true }) });
    const inspect = (workload) => row(workload).getByRole("button", { name: `Inspect ${workload}`, exact: true });
    const numbers = inspector.getByRole("region", { name: "PROCESS NUMBER" });
    const openFiles = inspector.getByRole("region", { name: "LIST OF OPEN FILES" });

    await inspect(name).click();
    await numbers.getByText(pid, { exact: true }).waitFor();
    assert.equal(await row(name).getByRole("cell").first().textContent(), pid);
    assert.deepEqual(await inspector.getByRole("heading", { level: 3 }).allTextContents(), sections);
    await inspector.getByText("Not exposed by standard /proc inspection.", { exact: true }).waitFor();
    await inspector.getByText("Requires debugging access.", { exact: true }).waitFor();
    await inspector.locator("summary").first().click();
    await inspector.getByText("The program counter is a CPU register", { exact: false }).waitFor();
    await openFiles.getByText(file, { exact: true }).first().waitFor();
    assert.equal(await openFiles.locator("dd strong").count(), 0);
    await openFiles.getByText("Showing 32 descriptors. More are open.").waitFor();
    await inspector.getByText("Configured cgroup limits").waitFor();
    await inspector.getByText("50% of one logical CPU", { exact: true }).waitFor();
    await inspector.getByText("128 MiB", { exact: true }).waitFor();
    await inspector.getByText("Linux scheduler priority", { exact: true }).waitFor();
    await inspector.getByText("Linux nice value", { exact: true }).waitFor();
    const cgroupPriority = inspector.getByText("Cgroup CPU priority", { exact: true });
    const cpuWeight = inspector.getByText("Actual cpu.weight", { exact: true });
    assert.equal(await cgroupPriority.locator("xpath=following-sibling::dd").textContent(), "Low");
    assert.equal(await cpuWeight.locator("xpath=following-sibling::dd").textContent(), "50");
    await checkLayout(page, inspector);

    await row(name).getByRole("button", { name: `Pause ${name}`, exact: true }).click();
    await inspector.getByText("T · Stopped", { exact: true }).waitFor();
    await row(name).getByRole("button", { name: `Resume ${name}`, exact: true }).click();
    await inspector.getByText("S · Interruptible sleep", { exact: true }).waitFor();
    await numbers.getByText(pid, { exact: true }).waitFor();
    assert.equal(await cpuWeight.locator("xpath=following-sibling::dd").textContent(), "50");

    await inspect(other).click();
    await numbers.getByText(otherPid, { exact: true }).waitFor();
    assert.equal(await numbers.getByText(pid, { exact: true }).count(), 0);
    const switched = requests.length;
    await page.waitForRequest((request) => request.url().includes(`/inspect?name=${other}&`));
    assert(requests.slice(switched).every((workload) => workload === other));
    await inspector.getByRole("button", { name: "Close" }).click();
    await inspector.waitFor({ state: "detached" });
    const closed = requests.length;
    await new Promise((done) => setTimeout(done, 1300));
    assert.equal(requests.length, closed, "closed inspector kept polling");
    assert.deepEqual(stops, [], "opening, switching or closing the inspector sent a Stop request");

    await inspect(other).click();
    await numbers.getByText(otherPid, { exact: true }).waitFor();
    await row(other).getByRole("button", { name: `Stop ${other}`, exact: true }).click();
    await inspector.getByRole("alert").waitFor();
    assert.equal(await numbers.count(), 0, "exited workload details were still visible");
    assert.deepEqual(stops, [{ name: other, pid: Number(otherPid) }]);
    otherPid = undefined;
    console.log("PASS Chromium: seven PCB sections, responsive 360/768/1440px layouts, escaped real targets, live states, switching, closing, and exit");
  } finally {
    await browser?.close();
    stopIfPresent(other, otherPid);
    stopIfPresent(name, pid);
    rmSync(folder, { recursive: true, force: true });
  }
}

main().catch((error) => {
  console.error(error);
  process.exitCode = 1;
});
