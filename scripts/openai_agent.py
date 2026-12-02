#!/usr/bin/env python3
# Standalone mobile tester: OpenAI-compatible API directly, no Claude Code.
import os, re, json, time, base64, subprocess, urllib.request
from pathlib import Path
BASE = os.environ.get("LLM_BASE_URL", "https://6000-63f72aee4488d4fd.monkeycode-ai.online/v1").rstrip("/")
KEY = os.environ.get("LLM_API_KEY", "")
MODEL = os.environ.get("MODEL", "wb-cn/glm-5.3-flash")
PERSONA = os.environ.get("PERSONA", "tester")
APP_ID = os.environ.get("APP_ID", "cn.campuslink.app")
OUT = Path(os.environ.get("OUT_DIR", "results")) / PERSONA
MAX_STEPS = int(os.environ.get("MAX_STEPS", "120"))
MAX_TOKENS = int(os.environ.get("MAX_TOKENS", "2048"))
OUT.mkdir(parents=True, exist_ok=True)
BRIEF = os.environ.get("BRIEF", "AGENT_BRIEF.md")
brief_text = ""
try:
    brief_text = Path(BRIEF).read_text(encoding="utf-8", errors="replace")[:8000]
except Exception:
    pass
pdata = {}
try:
    personas = json.loads(Path("personas.json").read_text(encoding="utf-8"))
    pdata = next((p for p in personas if p.get("id") == PERSONA), {})
except Exception:
    pass
SYSTEM = "You are a senior mobile QA tester. Return ONLY valid JSON. Actions: tap(x,y,why), type(text), key(BACK|ENTER), swipe(x1,y1,x2,y2), finish(summary,findings). Use REAL pixel coordinates from the UI tree. Find real bugs; avoid destructive actions."
def adb(*args, timeout=60):
    r = subprocess.run(["adb", *args], capture_output=True, timeout=timeout)
    return r.stdout.decode("utf-8", "replace")
def screenshot(n):
    r = subprocess.run(["adb", "exec-out", "screencap", "-p"], capture_output=True, timeout=60)
    png = r.stdout
    i = png.find(b"\x89PNG")
    if i > 0: png = png[i:]
    (OUT / ("%02d.png" % n)).write_bytes(png)
    adb("shell", "uiautomator", "dump", "/data/local/tmp/ui.xml")
    xml = adb("exec-out", "cat", "/data/local/tmp/ui.xml")
    j = xml.find("<")
    if j >= 0: xml = xml[j:]
    (OUT / ("%02d.xml" % n)).write_text(xml, encoding="utf-8")
    return png, xml
def ui_lines(xml):
    import xml.etree.ElementTree as ET
    out = []
    try: root = ET.fromstring(xml)
    except Exception: return ["<no tree>"]
    for node in root.iter("node"):
        text = " ".join((node.get("text") or "").split())
        desc = " ".join((node.get("content-desc") or "").split())
        edit = (node.get("class") or "").endswith("EditText")
        nums = re.findall(r"-?\d+", node.get("bounds", ""))
        if not (text or desc or edit) or len(nums) != 4: continue
        x1,y1,x2,y2 = map(int, nums)
        if x2<=x1 or y2<=y1: continue
        cx,cy = (x1+x2)//2, (y1+y2)//2
        kind = "field" if edit else ("button" if node.get("clickable")=="true" else "text")
        out.append("- %s \"%s\" centre=(%d,%d)" % (kind, (text or desc)[:80], cx, cy))
    return out[:160]
def ask(messages):
    data = json.dumps({"model": MODEL, "messages": messages, "max_tokens": MAX_TOKENS, "temperature": 0.1}, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(BASE + "/chat/completions", data=data, headers={"Content-Type":"application/json", "Authorization":"Bearer " + KEY}, method="POST")
    with urllib.request.urlopen(req, timeout=600) as r: obj = json.loads(r.read().decode("utf-8", "replace"))
    return obj["choices"][0]["message"]["content"] or ""
def parse_json(text):
    text = text.strip()
    text = re.sub(r"^```(?:json)?\s*", "", text)
    text = re.sub(r"\s*```$", "", text)
    m = re.search(r"\{.*\}", text, re.S)
    if not m: raise ValueError("no json")
    return json.loads(m.group(0))
def run_action(a):
    act = a.get("action")
    if act == "tap":
        adb("shell", "input", "tap", str(int(a["x"])), str(int(a["y"])))
    elif act == "type":
        t = re.sub(r"[^A-Za-z0-9 @._-]", "", str(a.get("text","")))[:120]
        adb("shell", "input", "keyevent", "KEYCODE_MOVE_END")
        adb("shell", "input", "keyevent", *(["67"]*40))
        adb("shell", "input", "text", t.replace(" ", "%s"))
    elif act == "key":
        k = str(a.get("key","")).upper()
        code = "4" if k in ("BACK","KEYCODE_BACK") else "66" if k in ("ENTER","KEYCODE_ENTER") else None
        if code: adb("shell", "input", "keyevent", code)
    elif act == "swipe":
        adb("shell", "input", "swipe", str(int(a["x1"])), str(int(a["y1"])), str(int(a["x2"])), str(int(a["y2"])), "300")
    else: return False
    return True
def main():
    adb("shell", "am", "force-stop", APP_ID)
    adb("shell", "pm", "clear", APP_ID)
    adb("shell", "monkey", "-p", APP_ID, "-c", "android.intent.category.LAUNCHER", "1")
    time.sleep(6)
    hist = []
    final = None
    step = 0
    for step in range(1, MAX_STEPS+1):
        png, xml = screenshot(step)
        image = "data:image/png;base64," + base64.b64encode(png).decode("ascii")
        ui = "\n".join(ui_lines(xml))
        user = {"role":"user", "content":[
            {"type":"text","text":("Step %d/%d. Persona=%s. App=%s. Brief:\n%s\nProfile:\n%s\nUI tree (REAL coordinates):\n%s\nReturn one JSON action." % (step, MAX_STEPS, PERSONA, APP_ID, brief_text[:4000], json.dumps(pdata,ensure_ascii=False)[:2000], ui))},
            {"type":"image_url","image_url":{"url":image}}
        ]}
        messages = [{"role":"system","content":SYSTEM}] + hist[-8:] + [user]
        raw = ask(messages)
        try: action = parse_json(raw)
        except Exception: action = {"action":"finish","summary":"model returned non-JSON","findings":[],"raw":raw[:1000]}
        hist.append({"role":"assistant","content":json.dumps(action,ensure_ascii=False)})
        hist.append({"role":"user","content":"Action executed: %s. Next screenshot follows." % action.get("action")})
        if action.get("action") == "finish":
            final = action
            break
        run_action(action)
        time.sleep(2)
    if final is None: final = {"action":"finish","summary":"max steps reached","findings":[]}
    fs = final.get("findings",[])
    report = {"persona":PERSONA,"app_id":APP_ID,"model":MODEL,"steps":step,"findings":fs,"summary":final.get("summary",""),"screens":["%02d.png" % i for i in range(1,step+1)]}
    (OUT/"findings.json").write_text(json.dumps(report,ensure_ascii=False,indent=2),encoding="utf-8")
    md = ["# Mobile QA report","", "- App: `%s`" % APP_ID, "- Persona: %s" % PERSONA, "- Model: `%s`" % MODEL, "- Steps: %d" % step, "", "## Summary", final.get("summary",""), "", "## Findings"]
    if not fs: md.append("No findings recorded.")
    for i,f in enumerate(fs,1):
        md += ["### %d. %s" % (i, f.get("title","Issue")), "- Severity: %s" % f.get("severity","medium"), "- Steps: %s" % f.get("steps",""), "- Screens: %s" % ", ".join(f.get("screens",[])), ""]
    (OUT/"report.md").write_text("\n".join(md),encoding="utf-8")
    print(json.dumps({"ok":True,"steps":step,"findings":len(fs),"out":str(OUT)},ensure_ascii=False))
if __name__ == "__main__":
    if not KEY: raise SystemExit("LLM_API_KEY missing")
    main()