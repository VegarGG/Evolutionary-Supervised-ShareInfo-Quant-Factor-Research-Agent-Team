// Submit the frozen prompt once through the normal native DSH web client.
const fs = require("node:fs");
const path = require("node:path");
const { chromium } = require("playwright");
const assert = require("node:assert/strict");
const [logPath, output, promptFile, model] = process.argv.slice(2);
async function main() {
  const url = fs.readFileSync(logPath, "utf8").match(/http:\/\/127\.0\.0\.1:\d+\/\?token=[^\s]+/)[0];
  const browser = await chromium.launch({ channel: "chrome", headless: true });
  try {
    const page = await browser.newPage({ viewport: {width: 1440, height: 1000} });
    await page.goto(url);
    await page.waitForLoadState("networkidle");
    const proceed = page.getByRole("button", {name: "Continue", exact: true});
    async function dismissNotice() {
      if (await proceed.isVisible() && await proceed.isEnabled()) {
        try {
          await proceed.click({timeout: 1500});
        } catch (error) {
          if (await proceed.isVisible() && await proceed.isEnabled()) throw error;
        }
      }
    }
    await dismissNotice();
    const label = model.replace("glm-", "GLM ").replace("-flash", " Flash") + " · Coding Plan Pro";
    await page.getByText(label, {exact: false}).first().waitFor();
    await page.getByText("Max", {exact: true}).last().waitFor();
    const editor = page.getByRole("textbox", {
      name: "Describe what you want to build, / commands, @ files or sessions", exact: true
    });
    assert.equal((await editor.innerText()).trim(), "");
    const prompt = fs.readFileSync(promptFile, "utf8");
    let ready = false;
    for (let i = 0; i < 20 && !ready; i++) {
      await dismissNotice();
      if (await proceed.isVisible()) {
        await page.waitForTimeout(500);
        continue;
      }
      await editor.fill(prompt);
      await page.waitForTimeout(500);
      ready = (await editor.innerText()).includes(prompt.trim()) && !(await proceed.isVisible());
    }
    assert(ready, "Unsent prompt did not stabilize");
    fs.writeFileSync(path.join(output, "SUBMIT_INTENT.json"), JSON.stringify({
      at: new Date().toISOString(), model, effort: "max"
    }), {flag: "wx", mode: 0o600});
    await page.getByRole("button", {name: "Send message", exact: true}).click();
    const result = page.getByRole("button", {name: /Completed in|^Failed$/}).last();
    await result.waitFor({timeout: 0});
    fs.writeFileSync(path.join(output, "UI_TERMINAL.json"), JSON.stringify({
      at: new Date().toISOString(), result: await result.innerText()
    }), {flag: "wx", mode: 0o600});
    await page.screenshot({path:path.join(output, "terminal.png")});
  } finally {
    await browser.close();
  }
}
main().catch(error => {
  // Playwright errors can contain an authenticated loopback URL.
  console.error(String(error).replace(/\?token=[^\s]+/g, "?token=[redacted]"));
  process.exitCode = 1;
});
