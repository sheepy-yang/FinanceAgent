"""用隔离的无头Chromium运行表单集成测试；不操作用户的浏览器或真实大模型。"""
import html
import json
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
PORT = 18761


def serve():
    import web_app as web
    from test_single_assess import SingleAssessTests
    SingleAssessTests.setUpClass()

    @web.app.route("/_test_single")
    def page():
        return web.render_template("index.html").replace(
            "</body>", '<script src="/_test_script"></script></body>')

    @web.app.route("/_test_script")
    def script():
        return (ROOT / "tests/browser_single_assess.js").read_text(encoding="utf-8"), 200, {"Content-Type": "text/javascript"}

    @web.app.route("/_test_batch_reference",methods=["POST"])
    def batch_reference():
        from test_batch_adaptation import BatchAdaptationTests
        fixture=SimpleNamespace(records=SingleAssessTests.records)
        rows=[BatchAdaptationTests.fields(fixture,i) for i in range(200)]
        cfg=SimpleNamespace(name="browser-batch-model",model="browser-mock",display="浏览器测试模型",ready=True,llm_batch_workers=1)
        def score(records,**kwargs):
            return [{"交易ID":r["交易ID"],"模型风险分":.9,"大模型参考风险等级":"高",
                     "大模型参考结论":"电诈风险","依据":"浏览器集成测试参考意见"} for r in records],"ok"
        with patch.object(web,"get_llm_config",return_value=cfg),patch.object(web,"llm_assess",side_effect=score):
            return web.jsonify(web.run_llm_assess(rows))

    engine = SimpleNamespace(name=web.ENGINE_MODEL, model="", display="原始规则引擎", ready=False)
    with patch.object(web, "get_llm_config", return_value=engine):
        web.app.run(host="127.0.0.1", port=PORT, threaded=False)


def run():
    browser = Path(r"C:\Program Files\Google\Chrome\Application\chrome.exe")
    if not browser.exists():
        browser = Path(r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe")
    with (ROOT / ".runtime-tmp/browser-test-server.log").open("w", encoding="utf-8") as log:
        server = subprocess.Popen([sys.executable, __file__, "--serve"], cwd=ROOT,
                                  stdout=log, stderr=log, creationflags=subprocess.CREATE_NO_WINDOW)
        try:
            for _ in range(100):
                try:
                    urllib.request.urlopen(f"http://127.0.0.1:{PORT}/api/samples", timeout=1).close()
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                raise RuntimeError("测试服务器启动失败，请查看.runtime-tmp/browser-test-server.log")
            with tempfile.TemporaryDirectory(dir=ROOT / ".runtime-tmp") as profile:
                result = subprocess.run([
                    str(browser), "--headless=new", "--disable-gpu", "--no-first-run",
                    "--disable-extensions", "--no-default-browser-check", "--disable-background-networking",
                    "--user-data-dir=" + profile, "--virtual-time-budget=20000", "--dump-dom",
                    f"http://127.0.0.1:{PORT}/_test_single",
                ], capture_output=True, timeout=55, creationflags=subprocess.CREATE_NO_WINDOW)
                dom = result.stdout.decode("utf-8", errors="replace")
                (ROOT / ".runtime-tmp/browser-test-dom.html").write_text(dom, encoding="utf-8")
                match = re.search(r'<pre id="browser-test-results">(.*?)</pre>', dom, re.S)
                if not match:
                    raise AssertionError("浏览器未输出测试结果：" + result.stderr.decode("utf-8", errors="replace")[-1000:])
                report = json.loads(html.unescape(match.group(1)))
                (ROOT / ".runtime-tmp/browser-test-results.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
                print(json.dumps(report, ensure_ascii=True, indent=2))
                if not report["ok"]:
                    raise AssertionError(report.get("error"))
        finally:
            server.terminate()
            server.wait(timeout=10)


if __name__ == "__main__":
    serve() if "--serve" in sys.argv else run()
