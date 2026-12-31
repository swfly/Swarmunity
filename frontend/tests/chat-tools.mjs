// From frontend after npm ci and npm install --no-save playwright-core:
// CHROME_PATH=/path/to/chrome node tests/chat-tools.mjs
import assert from "node:assert/strict";
import { createRequire } from "node:module";
import { build } from "esbuild";
const { chromium } = createRequire(import.meta.url)("playwright-core");

// Bundle real timelines and composers without starting the app, SSE or a server.
const { outputFiles } = await build({
  bundle: true, write: false, outdir: "out", define: { "import.meta.env": "{}" },
  loader: { ".woff": "empty", ".woff2": "empty", ".ttf": "empty" },
  stdin: { loader: "jsx", resolveDir: process.cwd(), contents: `
    import React from "react";
    import { createRoot } from "react-dom/client";
    import "./src/styles.css";
    import { DesktopSessionComposer } from "./src/components/DesktopApp";
    import { MobileSessionComposer } from "./src/components/MobileApp";
    import { MessageList } from "./src/components/MessageList";
    import { AssistantChatTimeline, AssistantChatComposer } from "./src/components/AssistantChatBody";
    const root = createRoot(document.getElementById("root"));
    window.sent = [];
    window.renderChat = (mobile, assistant, id, busy) => {
      const text = window.tableText || "**" + id + "**\\n\\n~~~js\\nfirst\\nsecond\\n~~~".replaceAll("~~~", String.fromCharCode(96).repeat(3));
      const messages = [{role:"assistant", id, content:text, text, ask_questions:window.questions}];
      const Composer = mobile ? MobileSessionComposer : DesktopSessionComposer;
      const item = {work_id:id, title:id, state:busy ? "running" : "waiting_input", memory:{ideas:window.ideas || []}};
      root.render(assistant ? <>
        <div data-chat-scope="assistant"><AssistantChatTimeline messages={messages}/></div>
        <AssistantChatComposer key={id} mobile={mobile} chatBusy={busy} draftRef={{current:{atts:[{name:"file.txt",kind:"file"}]}}}
          onSendChat={(text, files) => sent.push(["assistant",text,files])}/>
      </> : <>
        <MessageList workId={id} messages={messages}/>
        <Composer key={id} selectedItem={item} snapshot={{}} sessionMessages={messages} composerVisible={!window.hiddenComposer}
          onForceVisibleChange={visible => {
            if (visible && window.hiddenComposer) {
              window.hiddenComposer = false;
              window.renderChat(mobile, assistant, id, busy);
            }
          }}
          predictionsState={window.predictions}
          onQueuePrompt={(work,text) => sent.push(["queue",text])}
          onSendPrompt={(work,payload) => sent.push(["send",payload.prompt])}
          onSteerQueuedIdea={(work,id) => sent.push(["steer",id])}/>
      </>);
    };
  ` },
});
const browser = await chromium.launch({ executablePath: process.env.CHROME_PATH });
try {
  for (const mobile of [false, true]) for (const assistant of [false, true]) {
    const page = await browser.newPage({ hasTouch: mobile, viewport: { width: mobile ? 375 : 1100, height: 750 } });
    page.setDefaultTimeout(3500);
    page.on("pageerror", err => { throw err; });
    const requests = [];
    let received;
    const delayed = new Promise(resolve => { received = resolve; });
    await page.route("**/*", route => {
      const url = new URL(route.request().url());
      if (url.pathname === "/zl/") return route.fulfill({ contentType:"text/html", body:'<meta charset="utf-8"><div id="root"></div>' });
      if (url.pathname !== "/zl/api/chat/side") return route.abort();
      const body = route.request().postDataJSON();
      requests.push(body);
      if (body.question === "slow") {
        received(route);
        return;
      }
      if (body.question === "retry" && requests.filter(r => r.question === "retry").length === 1) {
        return route.fulfill({status:503,json:{detail:"unavailable"}});
      }
      if (body.question === "format") return route.fulfill({json:{
        reply:'**Bold** `code` ![x](https://fixture.invalid/image) <img src="image"> [file](file:///example)',
      }});
      return route.fulfill({ json: { reply: "answer " + body.question } });
    });
    await page.goto("http://fixture.invalid/zl/");
    for (const file of outputFiles) {
      if (file.path.endsWith(".css")) await page.addStyleTag({content:file.text});
      else await page.addScriptTag({content:file.text});
    }
    const render = (id, busy) => page.evaluate(args => window.renderChat(...args), [mobile,assistant,id,busy]);
    await render("alpha",true);
    const input = page.locator("#root textarea").last();
    const submit = () => page.locator(assistant ? "button[type=submit]" : mobile ? ".m-send-btn.btn-primary" : ".composer-btns .btn-primary").click();
    const select = (target = "[data-chat-body] pre code") => page.locator(target).first().evaluate(el => {
      const range = document.createRange();
      range.selectNodeContents(el);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
    });
    const buttons = page.locator(".quote-tools button");
    const toggle = page.locator(".side-toggle");
    const side = page.locator(".side-chat");
    await input.fill("AB");
    await toggle.click();
    await side.locator("textarea").fill("draft");
    await side.locator("textarea").dispatchEvent("keydown", {key:"Enter",isComposing:true});
    await toggle.click();
    await toggle.click();
    assert.equal(await side.locator("textarea").inputValue(),"draft");
    await side.locator("header button").first().click();
    await toggle.click();
    assert.equal(await input.inputValue(),"AB");
    assert.equal(requests.length,0);
    await input.focus();
    await input.evaluate(el => el.setSelectionRange(2,2));
    await page.keyboard.press("ArrowLeft");
    await select();
    await buttons.first().waitFor();
    await page.keyboard.press("Escape");
    await buttons.first().waitFor({state:"hidden"});
    await select();
    await buttons.first().waitFor();
    await page.evaluate(() => window.dispatchEvent(new Event("scroll")));
    await buttons.first().waitFor({state:"hidden"});
    await select();
    if (mobile) await buttons.first().tap();
    else await buttons.first().click();
    const quoted = "A\n> first\n> second\n\nB";
    assert.equal(await input.inputValue(),quoted);
    assert.equal(await input.evaluate(el => el.selectionStart),quoted.length-1);
    assert.equal(await page.evaluate(() => sent.length),0);
    await submit();
    const sent = await page.evaluate(() => window.sent[0]);
    assert.deepEqual(sent.slice(0,2), [assistant ? "assistant" : "queue",quoted]);
    if (assistant) assert.equal(sent[2][0].name,"file.txt");
    else {
      await page.evaluate(text => { window.ideas = [{id:"queued", text, status:"ready"}]; },quoted);
      await render("alpha",true);
      await page.locator(".queue-row-btns .btn-primary").first().click();
      assert.deepEqual(await page.evaluate(() => window.sent.at(-1)),["steer","queued"]);
    }
    await select(".md-code-bar");
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(resolve)));
    assert.equal(await buttons.count(),0);
    await select("[data-chat-body]");
    await buttons.last().click();
    assert.equal(requests.length,0);
    assert.match(await side.locator("blockquote").innerText(),/first\nsecond/);
    await side.locator("textarea").fill("why");
    await side.locator("footer button").click();
    await side.getByText("answer why").waitFor();
    assert.match(requests[0].selection,/alpha\s+first\nsecond/);
    assert.doesNotMatch(requests[0].selection,/js|复制|Copy/);
    assert.doesNotMatch(requests[0].recent[0].text,/js|复制|Copy/);
    assert.match(requests[0].recent[0].text,/alpha/);
    await side.locator("header button").last().click();
    await input.fill("/side next");
    await submit();
    await side.getByText("answer next").waitFor();
    assert.equal(requests[1].history[1].text,"answer why");
    await side.locator(".side-log button").last().click();
    assert.equal(await input.inputValue(),"> answer next\n\n");
    await input.fill("/side");
    await submit();
    await side.getByText("answer next").waitFor();
    assert.equal(requests.length,2);
    assert.equal(await page.evaluate(() => window.sent.length),assistant ? 1 : 2);
    await side.locator("textarea").fill("slow");
    await side.locator("footer button").click();
    const pending = await delayed;
    if (!assistant) await render("beta",false);
    else await side.locator("header button").first().click();
    await side.getByText("answer next").waitFor({state:"hidden"});
    await page.keyboard.press("Escape");
    await input.fill("/side retry");
    await submit();
    await side.getByRole("alert").waitFor();
    assert.equal(await side.locator("textarea").inputValue(),"retry");
    assert.deepEqual(requests.at(-1).history,[]);
    assert.equal(requests.at(-1).selection,"");
    if (!assistant) assert.match(requests.at(-1).recent[0].text,/beta/);
    await side.locator("footer button").click();
    await side.getByText("answer retry").waitFor();
    await pending.fulfill({json:{reply:"stale"}});
    await page.evaluate(() => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve))));
    assert.doesNotMatch(await side.innerText(),/stale/);
    if (assistant) {
      await render("fresh",false);
      await side.waitFor({state:"hidden"});
      await input.fill("/side");
      await submit();
      await side.waitFor();
      assert.doesNotMatch(await side.innerText(),/answer retry/);
    }
    await page.keyboard.press("Escape");
    await input.fill("/side format");
    await submit();
    await side.locator(".side-log strong").waitFor();
    assert.equal(await side.locator(".side-log code").innerText(),"code");
    assert.equal(await side.locator("img,a").count(),0);
    await page.keyboard.press("Escape");
    if (!assistant) {
      await page.evaluate(() => { window.predictions = {predictions:{beta:{status:"ready",suggestions:[{text:"/side suggestion"}]}}}; });
      await render("beta",false);
      await input.fill("keep this draft");
      await page.locator(".pred-cta .btn-primary").click();
      assert.equal(await input.inputValue(),"keep this draft");
      assert.equal(await side.count(),0);
      assert.equal(requests.at(-1).question,"format");
      await page.evaluate(() => { window.predictions = null; });
      await render("beta",false);
    }
    await input.fill("/other question");
    await submit();
    assert.equal(await page.evaluate(() => window.sent.at(-1)[1]),"/other question");
    if (mobile && !assistant) {
      await page.evaluate(() => { window.hiddenComposer = true; });
      await render("beta",false);
      await page.locator(".m-composer.is-hidden").waitFor();
      await select();
      await buttons.first().waitFor();
      const box = await page.locator(".quote-tools").boundingBox();
      assert.ok(box.x >= 0 && box.y >= 0 && box.x + box.width <= 375 && box.y + box.height <= 750);
      await buttons.first().tap();
      await page.locator(".m-composer.is-open").waitFor();
      assert.equal(await input.inputValue(),"> first\n> second\n\n");
      assert.ok(await input.evaluate(el => document.activeElement === el));
    }
    await page.locator("[data-chat-body] pre code").first().evaluate(el => {
      el.textContent = "a".repeat(3999) + "😀end";
    });
    await select();
    await buttons.last().click();
    assert.equal(await side.locator("blockquote").evaluate(el => el.firstChild.data), "a".repeat(3999) + "😀");
    await page.evaluate(() => window.renderChat(false,true,"tab",false));
    await side.waitFor({state:"hidden"});
    await toggle.click();
    await side.waitFor();
    assert.equal(await side.locator("blockquote").count(),0);
    assert.equal(await side.locator(".side-log button").count(),0);
    if (mobile && !assistant) {
      await page.evaluate(() => { window.questions = [{id:"q", question:"Which command?"}]; });
      await render("card", false);
      await page.locator(".askq-custom-input").waitFor();
      await input.fill("keep this draft");
      const count = requests.length;
      for (const answer of ["/side", "/side literal answer"]) {
        const before = await page.evaluate(() => window.sent.length);
        await page.locator(".askq-custom-input").fill(answer);
        await page.locator(".askq-card button[type=submit]").click();
        assert.deepEqual(await page.evaluate(n => window.sent.slice(n), before), [["send", answer]]);
        assert.equal(await input.inputValue(), "keep this draft");
        assert.equal(await side.count(), 0);
        assert.equal(requests.length, count);
      }
    }
    await page.evaluate(() => {
      window.questions = undefined;
      window.tableText = "| CPU | RAM | Disk |\n| --- | --- | --- |\n| 1 | 2 | 3 |\n| 4 | | 6 |";
    });
    await render("table", false);
    const table = "[data-chat-body] table";
    const expected = "CPU\tRAM\tDisk\n1\t2\t3\n4\t\t6";
    await select(table);
    await buttons.first().click();
    assert.equal(await input.inputValue(), expected.split("\n").map(row => "> " + row).join("\n") + "\n\n");
    await page.locator(table).evaluate(el => {
      const range = document.createRange();
      range.setStart(el.rows[0].cells[0].firstChild, 1);
      range.setEnd(el.rows[0].cells[1].firstChild, 2);
      window.getSelection().removeAllRanges();
      window.getSelection().addRange(range);
    });
    await buttons.last().click();
    await side.locator("textarea").fill("compare");
    await side.locator("footer button").click();
    await side.getByText("answer compare").waitFor();
    assert.equal(requests.at(-1).selection, "PU\tRA");
    assert.equal(requests.at(-1).recent.at(-1).text, expected);
    console.log(mobile ? "mobile" : "desktop", assistant ? "assistant" : "managed", "passed");
    await page.close();
  }
} finally {
  await browser.close();
}
