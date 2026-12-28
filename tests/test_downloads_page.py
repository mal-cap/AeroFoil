import re
import shutil
import subprocess
import unittest
from pathlib import Path


TEMPLATE = Path(__file__).resolve().parents[1] / "app/templates/downloads.html"


@unittest.skipUnless(shutil.which("node"), "Node.js is required for browser logic tests")
class DownloadsQueueRenderTests(unittest.TestCase):
    def run_script(self, assertions):
        script = re.search(r"<script>\n(.*?)</script>", TEMPLATE.read_text(encoding="utf-8"), re.S).group(1)
        script = re.sub(r"\{\{.*?\}\}", "{}", script)
        harness = r"""
const assert = require('node:assert/strict');
const elements = {}, requests = [];
function element(selector) {
    const state = {text: '', rows: 0, length: 1};
    const proxy = new Proxy(state, {get: (target, name) => name in target && name !== 'text' ? target[name] : (...args) => {
        if (name === 'text') { if (!args.length) return target.text; target.text = args[0]; }
        if (name === 'empty') target.rows = 0;
        if (name === 'append') target.rows += 1;
        return proxy;
    }});
    return proxy;
}
const $ = selector => typeof selector === 'string' && selector.startsWith('#')
    ? (elements[selector] ||= element(selector)) : element(selector);
$.getJSON = (url, done) => { const request = {url, done, fail: cb => { request.failed = cb; }}; requests.push(request); return request; };
const window = {}, document = {};
""" + script + assertions
        subprocess.run(["node", "-e", harness], check=True)

    def test_duplicates_are_listed_when_nothing_is_pending(self):
        self.run_script("""
loadQueueState();
requests[0].done({success: true, state: {pending: [], duplicates: [{id: 'dup', label: 'Example Release'}]}});
assert.equal(elements['#downloadsDuplicatesBody'].rows, 1);
""")

    def test_failed_queue_request_is_reported(self):
        self.run_script("""
loadQueueState();
requests[0].failed();
assert.match(elements['#downloadsQueueStatus'].text(), /Failed/);
""")


if __name__ == "__main__":
    unittest.main()
