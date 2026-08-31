# -*- coding: utf-8 -*-
"""
auto_exam_ai.py —— 自动答题脚本【AI 判题型版】（单文件，零第三方依赖，仅需 playwright）

流程：
  1. 打开登录页（默认无头关闭，方便你手动登录）
  2. 你在浏览器里手动登录并进入考试页后，回到终端按【回车】
  3. 脚本自动识别题目（单选 / 多选 / 判断），通过联网搜索匹配答案并自动勾选
  4. 默认只勾选不提交，提交动作交给你自己（可用 --submit 开启自动提交）

用法：
  python auto_exam.py                         # 用内置默认登录地址，手动登录后回车
  python auto_exam.py --url "https://xxx/login"   # 指定登录地址
  python auto_exam.py --headless              # 无头模式（不需要肉眼登录时用，比如调试）
  python auto_exam.py --skip-wait             # 跳过“按回车”等待（调试 / 本地 mock 用）
  python auto_exam.py --no-search             # 只识别题目并打印，不联网、不勾选
  python auto_exam.py --review                # 每题勾选前暂停，让你确认
  python auto_exam.py --submit                # 答完后尝试自动点击“提交/交卷”按钮
  python auto_exam.py --diagnose              # 仅诊断页面结构并保存 HTML（识别失败时排查用）

说明：
  - 选择器是“自动识别”的：脚本按 input[name] 分组，同一 name 的一组即为一道题，
    radio -> 单选/判断，checkbox -> 多选。题目文本与每个选项标签自动从 DOM 中提取。
  - 联网搜索默认开启（Bing 优先，失败回退 DuckDuckGo）。搜索结果仅用于启发式打分，
    命中率受题目表述与搜索引擎影响，正式考试前请务必人工核对。
"""

import argparse
import json
import os
import re
import sys
import time
import urllib.parse
import urllib.request

from playwright.sync_api import sync_playwright

# ========================= 配置区 =========================
# 把这里改成你实际考试的登录地址（或用 --url 覆盖）
DEFAULT_LOGIN_URL = "https://example.com/login"

# 下一页 / 提交按钮 的常见文案（按需自行补充）
NEXT_KEYWORDS = ["下一页", "下一道", "next", "下一题"]
SUBMIT_KEYWORDS = ["提交", "交卷", "submit", "保存并交卷", "结束考试"]
# =========================================================


# ------------------------- 题目识别（在页面内执行） -------------------------
DETECT_JS = r"""
() => {
  function getLabel(inp) {
    if (inp.id) {
      const l = document.querySelector('label[for="' + inp.id + '"]');
      if (l) return l.innerText.trim();
    }
    let p = inp.parentElement;
    while (p) {
      if (p.tagName === 'LABEL') return p.innerText.trim();
      p = p.parentElement;
    }
    // 兄弟文本节点
    let t = '';
    if (inp.nextSibling) t = inp.nextSibling.textContent || '';
    return t.trim();
  }
  function closestCommonAncestor(nodes) {
    // 从第一个节点向上走，第一个“包含整组”的祖先即题目容器（最小公共祖先）
    let el = nodes[0].parentElement;
    while (el) {
      if (nodes.every(n => el.contains(n))) return el;
      el = el.parentElement;
    }
    return nodes[0].parentElement || document.body;
  }

  const inputs = Array.from(document.querySelectorAll('input[type=radio], input[type=checkbox]'));
  const byName = {};
  for (const inp of inputs) {
    if (!inp.name) continue;
    (byName[inp.name] = byName[inp.name] || []).push(inp);
  }
  const questions = [];
  for (const name in byName) {
    const group = byName[name];
    const type = group[0].type;            // radio | checkbox
    const block = closestCommonAncestor(group);
    const blockText = (block.innerText || '').replace(/\s+/g, ' ').trim();
    const options = group.map(inp => ({
      value: inp.value,
      label: getLabel(inp)
    }));
    questions.push({
      name: name,
      type: type,
      blockText: blockText,
      options: options
    });
  }

  // ---- 分支2：Vue/自定义 div 选项（如 新生安全教育、超星等平台）----
  // 结构：<div class="quest-options"> 内含若干 <div class="quest-option-item">
  //       每项含 <div class="quest-option-top"><span class="order">A</span> 选项文字</div>
  function uniqueSel(el) {
    if (el.id) return '#' + el.id;
    const parts = [];
    let e = el;
    while (e && e.nodeType === 1 && parts.length < 6) {
      let sel = e.tagName.toLowerCase();
      if (e.id) { parts.unshift('#' + e.id); break; }
      const parent = e.parentElement;
      if (parent) {
        const same = Array.from(parent.children).filter(c => c.tagName === e.tagName);
        sel += ':nth-of-type(' + (same.indexOf(e) + 1) + ')';
      }
      parts.unshift(sel);
      e = e.parentElement;
    }
    return parts.join(' > ');
  }

  const items = Array.from(document.querySelectorAll('.quest-option-item'));
  if (items.length) {
    // 按所属题目容器分组：每项向上找最近的 .quest-options（每题唯一），避免用 DOM 元素作键被字符串化撞键
    const groups = [];
    const seen = new Map();
    for (const it of items) {
      const opts = it.closest('.quest-options') || it.parentElement;
      if (!seen.has(opts)) { seen.set(opts, []); groups.push(seen.get(opts)); }
      seen.get(opts).push(it);
    }
    for (const gItems of groups) {
      const opts = gItems.map(it => {
        const top = it.querySelector('.quest-option-top') || it;
        const orderEl = it.querySelector('.order');
        const order = orderEl ? orderEl.innerText.trim() : '';
        const full = (top.innerText || '').replace(/\s+/g, ' ').trim();
        return {
          value: order || full,
          label: full,                 // 含字母序号，供 clean_stem 去除；显示时再 strip
          order: order,
          selector: uniqueSel(it),
          kind: 'clickable'
        };
      });
      const wrap = gItems[0].closest('.quest-options').parentElement;
      // 题型判断：向上收敛到“仅包含本题选项”的最小祖先卡片，避免误扫到兄弟题的题型标签
      // （如整页 body 含另一道的“多选题”导致误判）。兼容题型标签在卡片内/外、或用 class 标记。
      let card = wrap;
      while (card.parentElement &&
             card.parentElement.querySelectorAll('.quest-option-item').length ===
             card.querySelectorAll('.quest-option-item').length) {
        card = card.parentElement;
      }
      let typeText = (card.innerText || '');
      let type = 'radio';
      if (/多选|不定项|多项选择题|多选题|多\s*选/i.test(typeText)) type = 'checkbox';
      if (type === 'radio') {
        let e = card;
        for (let i = 0; i < 6 && e; i++) {
          const cls = (e.className || '').toString().toLowerCase();
          if (/multi|multiple|checkbox|many/.test(cls)) { type = 'checkbox'; break; }
          e = e.parentElement;
        }
      }
      const blockText = (wrap.innerText || '').replace(/\s+/g, ' ').trim();
      questions.push({
        name: '',                       // 稍后在 Python 端用题干填充，避免跨页重名
        type: type,
        blockText: blockText,
        options: opts,
        kind: 'clickable'
      });
    }
  }

  return questions;
}
"""


def clean_stem(block_text, options):
    """从题目块文本中去除选项标签，得到题干。"""
    stem = block_text
    # 按长度从长到短删，避免短标签误删长标签子串
    labels = sorted({o["label"] for o in options if o["label"]}, key=len, reverse=True)
    for lab in labels:
        stem = stem.replace(lab, " ")
    stem = re.sub(r"\s+", " ", stem).strip()
    return stem


def strip_opt_label(label):
    """去掉选项前的 A. / A、/ （A）等字母序号，保留内容。"""
    if not label:
        return ""
    s = re.sub(r"^[\s\(（]*[A-Za-z\d][\.、\)）]\s*", "", label).strip()
    return s


# ------------------------- 联网搜索（纯标准库 + 已启动的 Chromium，无第三方依赖） -------------------------
def _bing_snippets(page, query):
    out = []
    try:
        page.goto("https://www.bing.com/search?q=" + urllib.parse.quote(query),
                  wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(1200)
        out = page.evaluate(
            "() => Array.from(document.querySelectorAll('li.b_algo'))"
            ".map(e => e.innerText).filter(t => t && t.trim())")
    except Exception:
        pass
    return out


def _ddg_snippets(page, query):
    out = []
    try:
        page.goto("https://html.duckduckgo.com/html/?q=" + urllib.parse.quote(query),
                  wait_until="domcontentloaded", timeout=15000)
        page.wait_for_timeout(1200)
        out = page.evaluate(
            "() => Array.from(document.querySelectorAll('.result__snippet'))"
            ".map(e => e.innerText).filter(t => t && t.trim())")
    except Exception:
        pass
    return out


def web_search(sp, query, n=8):
    """联网搜索，返回若干条结果文本。Bing 优先，失败回退 DuckDuckGo。sp=搜索专用 page。"""
    snips = _bing_snippets(sp, query)
    if not snips:
        snips = _ddg_snippets(sp, query)
    return snips[:n]


# ------------------------- 可选：LLM 判卷（联网搜索 + 大模型，标准库 urllib 实现） -------------------------
def llm_choose(question, snippets, retries=1):
    """
    把题干+选项+搜索摘要交给大模型，让它【自行判断题型】并给出答案。
    返回 (type, chosen)：
      - type   ∈ {"radio","checkbox"}：AI 从题目内容判断的题型
      - chosen : 应选中的选项列表
    无 Key 或调用失败时返回 (None, None)，由调用方走启发式兜底。
    关键点：不再把脚本猜的题型写死给 AI，避免“脚本说单选、AI 认为是多选”而纠结超时。
    成功判定写得很松：只要拿到能匹配到选项的答案即视为成功，type 缺失/非法不强求。
    retries 默认仅 1，只在网络/接口级错误时才重试，避免因纠结而白白耗时。
    """
    key = os.environ.get("EXAM_LLM_KEY")
    if not key:
        return None, None
    base = os.environ.get("EXAM_LLM_BASE", "https://api.openai.com/v1").rstrip("/")
    model = os.environ.get("EXAM_LLM_MODEL", "gpt-4o-mini")

    opt_lines = "\n".join(
        f'{i+1}. {o["label"]}' for i, o in enumerate(question["options"]))
    ctx = "\n".join(f"- {s[:300]}" for s in snippets[:8]) or "（无搜索结果）"
    prompt = (
        "你是一名答题助手。根据题目本身和联网搜索到的资料，先判断题型再选答案。\n"
        "题型规则：若题意要求选【多个】正确项则为多选；否则（单选/判断/只有一个答案）为单选。\n"
        f"题目：{question['stem']}\n"
        f"选项：\n{opt_lines}\n\n"
        f"搜索资料：\n{ctx}\n\n"
        "只输出一个 JSON，格式：{\"type\": \"radio 或 checkbox\", "
        "\"answer\": [\"选项原文1\", \"选项原文2\"]}。\n"
        "单选 type=radio 时 answer 只放一个元素；多选 type=checkbox 时 answer 放多个。"
        "拿不准也要给出你认为的最佳答案，不要犹豫、不要解释；严禁输出 JSON 以外的任何内容。"
    )
    payload = json.dumps({"model": model, "messages": [
        {"role": "user", "content": prompt}], "temperature": 0}).encode("utf-8")
    headers = {"Authorization": f"Bearer {key}",
               "Content-Type": "application/json",
               "User-Agent": "auto-exam/1.0"}

    last_err = None
    for attempt in range(1, retries + 1):
        req = urllib.request.Request(
            f"{base}/chat/completions", data=payload, headers=headers, method="POST")
        try:
            with urllib.request.urlopen(req, timeout=60) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            text = data["choices"][0]["message"]["content"]

            # 解析 JSON：type + answer
            try:
                obj = json.loads(re.search(r"\{.*\}", text, re.S).group())
                a_type = (obj.get("type") or "").lower()
                ans = obj.get("answer", [])
                if isinstance(ans, str):
                    ans = [ans]
            except Exception:
                a_type, ans = "", re.findall(r"\"([^\"]+)\"", text)

            chosen = []
            for a in ans:
                a = a.strip()
                if not a:
                    continue
                for o in question["options"]:
                    lab = o["label"].strip()
                    if a == lab or a in lab or lab in a or a == o["value"]:
                        if o not in chosen:
                            chosen.append(o)
                        break
            if chosen:
                # AI 判断的题型：checkbox=多选；其余按脚本原始判断兜底
                if "checkbox" in a_type:
                    typ = "checkbox"
                elif "radio" in a_type:
                    typ = "radio"
                else:
                    typ = None   # AI 没给 type，交给调用方
                return typ, chosen
            last_err = f"模型返回但无法匹配选项：{text[:80]}"
        except Exception as e:
            last_err = e
        if attempt < retries:
            wait = 2 ** attempt
            print(f"      [!] LLM 第{attempt}次调用失败（{last_err}），{wait}s 后重试……")
            time.sleep(wait)
    print(f"      [!] LLM 重试{retries}次仍失败，回退启发式：{last_err}")
    return None, None


# ------------------------- 答案打分 -------------------------
def score_options(stem, options, snippets):
    """启发式：统计每个选项内容在搜索结果中的出现次数。"""
    text = "\n".join(snippets).lower()
    scored = []
    for opt in options:
        content = strip_opt_label(opt["label"])
        key = content.lower().strip()
        score = 0
        if key:
            # 整词/短语出现次数
            score = text.count(key)
            # 对短内容做加权保护
            if len(key) <= 2:
                score = score * 0.5
        scored.append((score, opt, content))
    return scored


def decide(question, snippets):
    """根据题型返回应选中的选项列表。"""
    stem = question["stem"]
    options = question["options"]
    scored = score_options(stem, options, snippets)

    if question["type"] == "radio":
        # 单选 / 判断：取最高分；都 0 分则不猜
        best = max(scored, key=lambda x: x[0])
        if best[0] <= 0:
            return [], scored
        return [best[1]], scored
    else:
        # 多选：取所有 >0 的；若全 0 则不猜
        positive = [opt for s, opt, _ in scored if s > 0]
        return positive, scored


# ------------------------- 勾选动作 -------------------------
def css_selector(name, value):
    n = str(name).replace('"', '\\"')
    v = str(value).replace('"', '\\"')
    return f'input[name="{n}"][value="{v}"]'


def select_options(frame, question, chosen):
    for opt in question["options"]:
        is_chosen = opt in chosen
        try:
            if opt.get("kind") == "clickable":
                loc = frame.locator(opt["selector"]).first
            else:
                sel = css_selector(question["name"], opt["value"])
                loc = frame.locator(sel).first
            cls = ""
            try:
                cls = loc.get_attribute("class") or ""
            except Exception:
                pass
            selected = "selected" in cls or "active" in cls
            if is_chosen and not selected:
                loc.scroll_into_view_if_needed()
                loc.click()
                time.sleep(0.2)
            elif (not is_chosen) and selected and question["type"] == "checkbox":
                # 多选题：若错误项被预选中，点掉它
                loc.scroll_into_view_if_needed()
                loc.click()
                time.sleep(0.2)
        except Exception as e:
            print(f"    [!] 勾选失败 name={question.get('name')} value={opt.get('value')}: {e}")


def detect_all(page):
    """跨所有框架（主框架 + iframe）检测题目，并标记每题所属框架。"""
    questions = []
    for f in page.frames:
        try:
            raw = f.evaluate(DETECT_JS)
        except Exception:
            raw = []
        for q in raw:
            q["_frame"] = f
            questions.append(q)
    return questions


def diagnose(page):
    """无题时自动诊断：打印各框架元素统计 + 精简结构片段，并把完整 HTML 存到脚本所在目录。"""
    out_dir = os.path.dirname(os.path.abspath(__file__))
    print("\n===== 页面诊断 =====")
    print(f"当前主框架 URL: {page.url}")
    print(f"诊断文件将保存到目录：{out_dir}")
    for fi, f in enumerate(page.frames):
        try:
            info = f.evaluate("""() => {
                const ins = document.querySelectorAll('input');
                const radios = document.querySelectorAll('input[type=radio]');
                const checks = document.querySelectorAll('input[type=checkbox]');
                const named = Array.from(ins).filter(i => i.name).length;
                const opts = document.querySelectorAll(
                    '[class*=option i], [class*=choice i], [class*=answer i], [class*=q-item i]').length;
                const iframes = document.querySelectorAll('iframe').length;
                return {total: ins.length, radios: radios.length,
                        checks: checks.length, named, opts, iframes, title: document.title};
            }""")
        except Exception as e:
            info = {"error": str(e)}
        print(f"\n  框架[{fi}] {f.url or '(无 url)'}")
        print(f"    标题={info.get('title')}  输入框={info.get('total')}  "
              f"radio={info.get('radios')}  checkbox={info.get('checks')}  "
              f"有name的={info.get('named')}  选项类块={info.get('opts')}  "
              f"内嵌iframe={info.get('iframes')}")

        # 打印「看起来像选项」的元素精简结构，便于直接贴给我写选择器
        try:
            snippet = f.evaluate("""() => {
                const cand = Array.from(document.querySelectorAll(
                    'input[type=radio], input[type=checkbox], [class*=option i], [class*=choice i], [class*=answer i], li, [role=radio], [role=checkbox]'));
                const pick = cand.slice(0, 20).map(e => {
                    let h = e.outerHTML || '';
                    return h.length > 240 ? h.slice(0, 240) + '…' : h;
                });
                return pick.join('\\n');
            }""")
            if snippet.strip():
                print("    —— 选项相关元素片段（可直接复制发我）——")
                print("    " + snippet.strip().replace("\\n", "\\n    "))
        except Exception:
            pass

        try:
            html = f.content()
            path = os.path.join(out_dir, f"_diagnose_frame{fi}.html")
            with open(path, "w", encoding="utf-8") as fh:
                fh.write(html)
            print(f"    完整 HTML 已保存：{path}")
        except Exception:
            pass
    print("\n  >>> 把上面任一段「统计 + 选项片段」复制发我即可；"
          "若片段不够，再用保存的 _diagnose_frame*.html 全文发我。")


# ------------------------- 主流程 -------------------------
def run(args):
    with sync_playwright() as p:
        browser = p.chromium.launch(headless=args.headless)
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        page = context.new_page()

        print(f"[*] 打开登录页：{args.url}")
        page.goto(args.url, wait_until="domcontentloaded", timeout=30000)

        if not args.skip_wait:
            input("\n>>> 请在浏览器中手动登录并进入【考试/答题】页面，"
                  "完成后回到这里按【回车】开始自动答题：")

        if args.diagnose:
            print("[*] 诊断模式：仅分析页面结构，不答题。")
            diagnose(page)
            try:
                sp.close()
            except Exception:
                pass
            browser.close()
            return

        answered = set()      # 已答过的 name，防止翻页重复
        page_no = 0
        total_answered = 0
        sp = context.new_page()   # 联网搜索专用标签页（复用已启动的 Chromium）

        while True:
            page_no += 1
            print(f"\n===== 第 {page_no} 页 =====")
            # 进入页面后稍等渲染，并尽量等到出现题目元素
            page.wait_for_timeout(1500)
            try:
                page.wait_for_selector(
                    "input[type=radio], input[type=checkbox], [class*=option i], [class*=choice i]",
                    timeout=5000)
            except Exception:
                pass

            all_q = detect_all(page)
            for q in all_q:
                q["stem"] = clean_stem(q["blockText"], q["options"])
                # 自定义 div 选项没有 input name，用题干作为稳定去重键（避免跨页重名）
                if q.get("kind") == "clickable":
                    q["name"] = q["stem"]

            questions = [q for q in all_q if q["name"] not in answered
                         and q["stem"] and q["options"]]
            if not questions:
                print("    本页未识别到新题目。")
                if page_no == 1:
                    print("    [排查] 常见原因：")
                    print("      1) 按回车时还停在登录页 / 试卷仍在加载")
                    print("      2) 试卷在 iframe 中（已自动跨框架搜索；若被跨域隔离则无能为力）")
                    print("      3) 选项是用 div/li 模拟的自定义组件（非标准 input）")
                    diagnose(page)
                # 人工确认：是“异常导致没识别到”（我修好→继续），还是“已答完交卷”（→退出）
                act = human_check("本页未识别到新题目。若已交卷请输入 q 退出；若只是异常，"
                                  "请修复后输入 c 继续", allow_redo=False)
                if act == "quit":
                    break
                else:
                    continue   # ok / c 都继续答题

            print(f"    识别到 {len(questions)} 道题。"
                  f"（自动识别：标准 input 或 自定义 div 选项，"
                  f"单选/多选/判断均支持）")

            for idx, q in enumerate(questions, 1):
                kind = {"radio": "单选/判断", "checkbox": "多选"}.get(q["type"], q["type"])
                print(f"\n  [{idx}/{len(questions)}] ({kind}) {q['stem'][:80]}")

                if args.no_search:
                    for o in q["options"]:
                        print(f"      选项: {o['label'][:60]}  (value={o['value']})")
                    answered.add(q["name"])
                    continue

                snippets = web_search(sp, q["stem"])

                # 优先 LLM 判卷（需配置 EXAM_LLM_KEY），否则走启发式
                time.sleep(args.llm_delay)   # 题间停顿，避免免费接口限流
                a_type, chosen = llm_choose(q, snippets)
                if chosen:
                    # 用 AI 判断的题型覆盖脚本猜测（若 AI 给了 type）
                    if a_type:
                        if q["type"] != a_type:
                            print(f"      [!] 题型修正：脚本判为"
                                  f"{'多选' if q['type']=='checkbox' else '单选/判断'}，"
                                  f"AI 判为{'多选' if a_type=='checkbox' else '单选/判断'}。")
                        q["type"] = a_type
                    print("      [AI] 大模型判卷结果：")
                    scored = [(1, o, strip_opt_label(o["label"])) for o in q["options"]]
                else:
                    chosen, scored = decide(q, snippets)

                # 题干直搜无命中 -> 对每个选项单独联网检索，用结果条数兜底
                if not chosen:
                    print("      [·] 题干直搜无命中，改为选项级二次搜索……")
                    stem_kw = re.sub(r"[?？!！。.，,；;：:、\s]+", " ",
                                     q["stem"]).strip()[:40]
                    ranked = []
                    for opt in q["options"]:
                        content = strip_opt_label(opt["label"])
                        snips = web_search(sp, f"{content} {stem_kw}")
                        key = content.lower().strip()
                        hits = sum(t.lower().count(key) for t in snips) if key else 0
                        # 结果条数(最多10) + 摘要内命中次数，拉开区分度
                        score = len(snips) + hits
                        ranked.append((score, opt, content))
                    maxc = max((c for c, _, _ in ranked), default=0)
                    if q["type"] == "radio":
                        best = max(ranked, key=lambda x: x[0])
                        chosen = [best[1]] if best[0] > 0 else []
                    else:
                        avg = (sum(c for c, _, _ in ranked) / len(ranked)) if ranked else 0
                        chosen = [opt for c, opt, _ in ranked if c > avg and c > 0]
                    scored = ranked

                for s, opt, content in scored:
                    mark = "✓" if opt in chosen else " "
                    print(f"      [{mark}] 命中{s:>4}  {content[:50]}")

                if not chosen:
                    print("      [!] 搜索/判卷无明确命中，本道跳过（请手动作答）。")
                    answered.add(q["name"])
                    continue

                if args.review:
                    ok = input("      回车确认勾选，输入 skip 跳过：").strip().lower()
                    if ok in ("skip", "s"):
                        answered.add(q["name"])
                        continue

                select_options(q["_frame"], q, chosen)
                answered.add(q["name"])
                total_answered += 1
                time.sleep(0.2)

            # 找“下一页”，点过去继续，直到没有下一页
            nxt = find_button(page, NEXT_KEYWORDS)
            if nxt:
                print("\n    找到“下一页”，点过去继续……")
                try:
                    nxt.click()
                    page.wait_for_timeout(1200)
                    continue
                except Exception as e:
                    print(f"    [!] 翻页失败：{e}")
            break

        print(f"\n[*] 共自动勾选 {total_answered} 道题。")

        if args.submit:
            sub = find_button(page, SUBMIT_KEYWORDS)
            if sub:
                print("[*] 尝试点击提交按钮……（如需取消请现在 Ctrl+C）")
                time.sleep(2)
                try:
                    sub.click()
                    print("[*] 已点击提交。")
                except Exception as e:
                    print(f"    [!] 提交失败：{e}")
            else:
                print("[!] 未找到提交按钮，请手动提交。")
        else:
            print("[*] 未开启自动提交（--submit），请人工核对后自行交卷。")

        if not args.headless:
            input("\n>>> 按回车关闭浏览器并退出：")
        try:
            sp.close()
        except Exception:
            pass
        browser.close()


def find_button(page, keywords):
    """跨所有框架找包含指定关键词的按钮/链接。"""
    for f in page.frames:
        try:
            candidates = f.locator("button, a, input[type=submit], input[type=button]")
            count = candidates.count()
        except Exception:
            continue
        for i in range(count):
            try:
                txt = candidates.nth(i).inner_text().strip()
            except Exception:
                txt = ""
            if any(k.lower() in txt.lower() for k in keywords):
                return candidates.nth(i)
    return None


# 人工确认辅助：返回 "ok"(正常继续) / "redo"(重做本题) / "quit"(交卷退出)
def human_check(prompt, allow_redo=True):
    """
    在关键节点暂停，让你掌控流程，防止“异常导致没识别到题却被当成答题结束”。
    输入规则：
      回车(直接按 Enter) → "ok"：正常继续
      c / continue        → "redo"：本题/本页需重做（你已手动修复后）
      q / quit / exit / 交卷 / 结束 → "quit"：结束答题、退出脚本
    """
    hint = "回车=继续 / c=重做 / q=交卷退出"
    while True:
        try:
            raw = input(f"    ? {prompt}  [{hint}]：").strip().lower()
        except (EOFError, KeyboardInterrupt):
            return "ok"
        if raw == "":
            return "ok"
        if raw in ("c", "continue", "继续", "redo", "重做"):
            return "redo" if allow_redo else "ok"
        if raw in ("q", "quit", "exit", "退出", "结束", "交卷", "done", "over"):
            return "quit"
        print("      （请输入 回车 / c / q）")


def main():
    ap = argparse.ArgumentParser(description="Playwright 自动答题脚本")
    ap.add_argument("--url", default=DEFAULT_LOGIN_URL, help="登录页地址")
    ap.add_argument("--headless", action="store_true", help="无头模式（调试用）")
    ap.add_argument("--skip-wait", action="store_true", help="跳过手动登录等待")
    ap.add_argument("--no-search", action="store_true", help="只识别题目，不联网不勾选")
    ap.add_argument("--review", action="store_true", help="每题勾选前暂停确认")
    ap.add_argument("--submit", action="store_true", help="答完后尝试自动提交")
    ap.add_argument("--llm-delay", type=float, default=2.0,
                   help="每题调用大模型前的停顿秒数，避免免费接口限流（默认 2.0）")
    ap.add_argument("--diagnose", action="store_true",
                   help="仅做页面诊断并保存 HTML，不答题（识别失败时排查用）")
    args = ap.parse_args()
    run(args)


if __name__ == "__main__":
    main()
