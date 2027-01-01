#!/usr/bin/env python3
# 读取同目录 rounds.json（每轮：instruction 指令 + reply 豆包回复）
# 生成：
#   site/index.html  静态渲染：所有轮次与全文直接写在 HTML DOM 里，不依赖 JS 即可被阅读器抓取
#   site/designs.txt 纯文本合集（给只认文本的阅读器/复制用）
import json, os, html

HERE = os.path.dirname(os.path.abspath(__file__))
ROUNDS = os.path.join(HERE, "rounds.json")
SITE = os.path.join(HERE, "site")
rounds = json.load(open(ROUNDS, encoding="utf-8"))
rounds.sort(key=lambda r: r["no"])

E = html.escape

def block(r, kind, text):
    if not text:
        return ""
    if kind == "i":
        tag = '<span class="tag i">指令 · 我发给豆包</span>'
        title = "指令原文"
    else:
        tag = '<span class="tag r">回复 · 豆包产出</span>'
        title = "豆包回复 · 设计修订稿全文"
    n = len(text)
    return f'''<details class="block" data-no="{r['no']}" data-kind="{kind}" open>
<summary class="b-head">{tag}<span class="b-title"><span class="bt1">{title}</span><span class="bt2">{n:,} 字</span></span><button class="btn copy" type="button" data-no="{r['no']}" data-kind="{kind}">一键复制</button><span class="btn tog">收起 / 展开</span></summary>
<pre>{E(text)}</pre>
</details>'''

secs = []
navs = []
for r in rounds:
    navs.append(f'<a class="item" href="#r{r["no"]}" data-no="{r["no"]}"><span class="r">{E(r["label"])} · {E(r["date"])}</span><span class="t">{E(r.get("theme",""))}</span></a>')
    secs.append(f'''<section class="round" id="r{r['no']}" data-no="{r['no']}">
<div class="round-head"><div class="k">{E(r["label"])} · {E(r["date"])}</div><div class="s">{E(r.get("theme",""))}</div></div>
{block(r, "i", r.get("instruction",""))}
{block(r, "r", r.get("reply",""))}
</section>''')

# 纯文本合集
plain = []
for r in rounds:
    plain.append("=" * 70)
    plain.append(f'{r["label"]} · {r["date"]}　{r.get("theme","")}')
    plain.append("=" * 70)
    plain.append("【指令 · 我发给豆包】")
    plain.append(r.get("instruction", ""))
    plain.append("")
    plain.append("【回复 · 豆包产出】")
    plain.append(r.get("reply", ""))
    plain.append("")

first_section = f'r{rounds[-1]["no"]}' if rounds else ''

PAGE = f'''<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1, viewport-fit=cover">
<meta name="robots" content="noindex,nofollow">
<link rel="icon" href="data:,">
<title>Ophios（玄逸）· 系统设计档案</title>
<style>
:root{{--bg:#f7f6f2;--card:#fff;--ink:#22201c;--muted:#7c776d;--line:#e6e2d8;--accent:#6b5b8e;--accent-soft:#efe9f7;--green:#3f7a5a;--green-soft:#e7f2ea;--shadow:0 1px 2px rgba(0,0,0,.04),0 6px 18px rgba(0,0,0,.04);}}
@media (prefers-color-scheme: dark){{:root{{--bg:#14131a;--card:#1d1c25;--ink:#ece9f1;--muted:#9a95a8;--line:#2d2b38;--accent:#b4a2e0;--accent-soft:#2a2538;--green:#8fcfae;--green-soft:#1f2e27;--shadow:none;}}}}
*{{box-sizing:border-box}} html,body{{margin:0;padding:0}}
body{{background:var(--bg);color:var(--ink);font:15px/1.7 -apple-system,BlinkMacSystemFont,"Segoe UI","PingFang SC","Hiragino Sans GB","Microsoft YaHei",sans-serif;-webkit-text-size-adjust:100%}}
header.top{{position:sticky;top:0;z-index:10;background:var(--bg);background:color-mix(in srgb,var(--bg) 90%,transparent);backdrop-filter:blur(10px);-webkit-backdrop-filter:blur(10px);border-bottom:1px solid var(--line);padding:10px 16px}}
.hd{{max-width:1080px;margin:0 auto;display:flex;flex-direction:column;gap:8px;min-width:0}}
.brand{{display:flex;align-items:baseline;gap:10px;flex-wrap:wrap}}
.brand h1{{font-size:17px;margin:0;font-weight:650}}
.brand span{{color:var(--muted);font-size:12px}}
.brand a{{font-size:12px;color:var(--accent)}}
.search input{{width:100%;padding:9px 12px;border:1px solid var(--line);border-radius:10px;background:var(--card);color:var(--ink);font-size:15px;outline:none}}
.search input:focus{{border-color:var(--accent)}}
main{{max-width:1080px;margin:0 auto;padding:16px;display:grid;grid-template-columns:270px minmax(0,1fr);gap:16px;align-items:start}}
nav{{position:sticky;top:112px;max-height:calc(100vh - 128px);overflow:auto;display:flex;flex-direction:column;gap:8px}}
.count{{font-size:12px;color:var(--muted);padding:0 2px}}
.item{{display:block;width:100%;text-align:left;border:1px solid var(--line);background:var(--card);border-radius:12px;padding:10px 12px;color:var(--ink);text-decoration:none;box-shadow:var(--shadow)}}
.item:hover,.item.active{{border-color:var(--accent);background:var(--accent-soft)}}
.item .r{{display:block;font-weight:650;font-size:14px}}
.item .t{{display:block;font-size:12px;color:var(--muted);margin-top:3px;line-height:1.5}}
.inbox-head{{display:flex;flex-direction:column;gap:2px;margin:0 0 10px;padding:10px 12px;border:1px dashed var(--accent);border-radius:12px;background:var(--accent-soft);font-size:13px}}
.inbox-head span{{font-size:12px;color:var(--muted)}}
.inbox-item{{border-style:dashed}}
.round-head{{padding:2px 4px 10px}}
.round-head .k{{font-weight:650;font-size:16px}}
.round-head .s{{font-size:12px;color:var(--muted);margin-top:2px}}
.right{{min-width:0;display:flex;flex-direction:column;gap:10px}}
.pager{{display:flex;align-items:center;gap:8px;flex-wrap:wrap}}
.pager .ind{{margin-right:auto;font-size:13px;color:var(--muted)}}
.navbtn{{border:1px solid var(--line);background:var(--card);color:var(--ink);border-radius:9px;padding:6px 12px;font-size:13px;cursor:pointer;white-space:nowrap}}
.navbtn:hover{{border-color:var(--accent);color:var(--accent)}}
.navbtn:disabled{{opacity:.4;cursor:default}}
#content{{display:flex;overflow-x:auto;scroll-snap-type:x mandatory;scroll-behavior:smooth;gap:14px;scrollbar-width:none;-webkit-overflow-scrolling:touch}}
#content::-webkit-scrollbar{{display:none}}
.round{{flex:0 0 100%;min-width:0;width:100%;scroll-snap-align:start;scroll-snap-stop:always;height:calc(100vh - 232px);min-height:360px;overflow-y:auto;overflow-x:hidden;padding:2px 4px 24px 2px;overscroll-behavior:contain}}
.block{{background:var(--card);border:1px solid var(--line);border-radius:14px;box-shadow:var(--shadow);margin-bottom:14px;overflow:hidden}}
.b-head{{display:flex;align-items:center;gap:10px;padding:10px 12px 10px 14px;cursor:pointer;list-style:none;user-select:none}}
.b-head::-webkit-details-marker{{display:none}}
.b-head:hover{{background:color-mix(in srgb,var(--accent-soft) 45%,transparent)}}
.tag{{flex:none;font-size:12px;font-weight:650;padding:3px 9px;border-radius:999px;white-space:nowrap}}
.tag.i{{background:var(--accent-soft);color:var(--accent)}}
.tag.r{{background:var(--green-soft);color:var(--green)}}
.b-title{{flex:1;min-width:0;display:flex;flex-direction:column}}
.b-title .bt1{{font-size:14px;font-weight:600}}
.b-title .bt2{{font-size:12px;color:var(--muted)}}
.btn{{flex:none;border:1px solid var(--accent);color:var(--accent);background:var(--card);border-radius:9px;padding:6px 10px;font-size:12.5px;cursor:pointer;white-space:nowrap}}
.btn:active{{transform:scale(.97)}}
.btn.done{{background:var(--accent);color:#fff}}
.btn.tog{{border-color:var(--line);color:var(--muted);cursor:pointer}}
.block pre{{margin:0;padding:12px 16px 22px;border-top:1px solid var(--line);white-space:pre-wrap;word-break:break-word;overflow-wrap:anywhere;max-width:100%;min-width:0;overflow-x:hidden;font:14px/1.75 ui-monospace,SFMono-Regular,Menlo,Consolas,"PingFang SC","Microsoft YaHei",monospace}}
.toast{{position:fixed;left:50%;bottom:calc(24px + env(safe-area-inset-bottom));transform:translateX(-50%) translateY(20px);background:#222;color:#fff;padding:9px 16px;border-radius:999px;font-size:13px;opacity:0;transition:.2s;pointer-events:none;z-index:50;max-width:86vw;text-align:center}}
.toast.show{{opacity:.95;transform:translateX(-50%) translateY(0)}}
.hid{{display:none}}
@media(max-width:760px){{
  main{{grid-template-columns:minmax(0,1fr);padding:12px;gap:12px}}
  nav{{position:static;max-height:none;flex-direction:row;overflow-x:auto;gap:8px;padding-bottom:4px}}
  .count{{display:none}}
  .item{{min-width:150px;max-width:180px;flex:none}}
  .item .t{{display:none}}
  .b-head{{padding:9px 10px 9px 12px;gap:7px}}
  .btn{{padding:6px 8px;font-size:12px}}
  .block pre{{padding:10px 12px 18px;font-size:13.5px}}
  .b-title .bt2{{display:none}}
  .round{{height:calc(100vh - 300px);min-height:320px}}
}}
</style>
</head>
<body>
<header class="top"><div class="hd">
  <div class="brand"><h1>Ophios（玄逸）· 系统设计档案</h1><span>共 {len(rounds)} 轮 · 原样保留，只增不改</span><a href="designs.txt">纯文本合集</a></div>
  <div class="search"><input id="q" type="search" placeholder="搜索：轮次、主题、指令或回复里的关键词……（无需 JS，全文直接在本页）" autocomplete="off"></div>
</div></header>
<main>
  <nav id="list"><div class="count">共 {len(rounds)} 轮</div>
{chr(10).join(navs)}
  </nav>
  <div class="right">
  <div id="inbox" class="hid"></div>
  <div class="pager">
    <div class="ind" id="ind"></div>
    <button class="navbtn" id="prev" type="button" aria-label="上一轮">‹ 上一轮</button>
    <button class="navbtn" id="next" type="button" aria-label="下一轮">下一轮 ›</button>
  </div>
  <div id="content">
{chr(10).join(secs)}
  </div>
  </div>
</main>
<div class="toast" id="toast"></div>
<script>
(function(){{
  var q = document.getElementById('q'), toastEl = document.getElementById('toast');
  var rounds = [].slice.call(document.querySelectorAll('.round'));
  var links = [].slice.call(document.querySelectorAll('nav .item'));
  var content = document.getElementById('content');
  var ind = document.getElementById('ind');
  var prevBtn = document.getElementById('prev'), nextBtn = document.getElementById('next');

  function visibleRounds(){{ return rounds.filter(function(x){{ return !x.classList.contains('hid'); }}); }}
  function gapPx(){{ var g = getComputedStyle(content).columnGap || getComputedStyle(content).gap || '0'; return parseFloat(g) || 0; }}
  function curIndex(){{
    var vis = visibleRounds(); if(!vis.length) return -1;
    var best = 0, bd = 1e9;
    for(var i=0;i<vis.length;i++){{
      var d = Math.abs(vis[i].offsetLeft - content.offsetLeft - content.scrollLeft);
      if(d < bd){{ bd = d; best = i; }}
    }}
    return best;
  }}
  function updateInd(){{
    var vis = visibleRounds(), i = curIndex();
    if(i < 0){{ ind.textContent = '没有匹配的轮次'; prevBtn.disabled = nextBtn.disabled = true; return; }}
    var sec = vis[i], no = sec.dataset.no;
    ind.textContent = '第 ' + (i + 1) + ' / ' + vis.length + ' 轮 · ' + sec.querySelector('.round-head .k').textContent;
    prevBtn.disabled = i <= 0; nextBtn.disabled = i >= vis.length - 1;
    links.forEach(function(a){{ a.classList.toggle('active', a.dataset.no === no); }});
    // 把当前轮次对应的目录项滚到可见
    var act = document.querySelector('nav .item.active');
    if(act && act.scrollIntoView){{ try{{ act.scrollIntoView({{block:'nearest',inline:'nearest'}}); }}catch(e){{}} }}
  }}
  function goTo(i){{
    var vis = visibleRounds(); if(i < 0 || i >= vis.length) return;
    var sec = vis[i];
    content.scrollTo({{left: sec.offsetLeft - content.offsetLeft, behavior:'smooth'}});
    try{{ history.replaceState(null, '', '#r' + sec.dataset.no); }}catch(e){{}}
  }}
  prevBtn.addEventListener('click', function(){{ goTo(curIndex() - 1); }});
  nextBtn.addEventListener('click', function(){{ goTo(curIndex() + 1); }});
  var st; content.addEventListener('scroll', function(){{ clearTimeout(st); st = setTimeout(updateInd, 80); }}, {{passive:true}});
  document.addEventListener('keydown', function(ev){{
    if(ev.target && /INPUT|TEXTAREA|SELECT/.test(ev.target.tagName)) return;
    if(ev.key === 'ArrowLeft') goTo(curIndex() - 1);
    if(ev.key === 'ArrowRight') goTo(curIndex() + 1);
  }});
  links.forEach(function(a){{ a.addEventListener('click', function(ev){{ var sec = document.getElementById('r' + a.dataset.no); if(!sec) return; ev.preventDefault(); goTo(visibleRounds().indexOf(sec)); }}); }});
  // 定位：带 #rN 打开时直接翻到那一轮
  function jumpHash(){{
    var m = (location.hash || '').match(/^#r(\\d+)$/); if(!m) return;
    var sec = document.getElementById('r' + m[1]); if(!sec) return;
    var i = visibleRounds().indexOf(sec); if(i >= 0) goTo(i);
  }}
  function esc(s){{return s.replace(/[&<>]/g,'')}}
  function toast(t){{ toastEl.textContent=t; toastEl.classList.add('show'); clearTimeout(toastEl._t); toastEl._t=setTimeout(function(){{toastEl.classList.remove('show')}},1800); }}
  function fmt(n){{ return n.toString().replace(/\\B(?=(\\d{{3}})+(?!\\d))/g, ','); }}

  // 外部写入的「指令提案」：由 /api/designs 提供，只读展示，不混入正式轮次
  var inbox = document.getElementById('inbox');
  function renderInbox(items){{
    if(!items || !items.length){{ inbox.innerHTML=''; inbox.classList.add('hid'); return; }}
    var html='<div class="inbox-head"><b>待收录的指令提案 · 由写入接口提交</b><span>（GPT 只能提交「指令」，回复仍由豆包撰写；每条需豆包核对后才并入下方正式轮次）</span></div>';
    items.forEach(function(it){{
      html += '<details class="block inbox-item" open><summary class="b-head"><span class="tag i">提案 · 指令</span><span class="b-title"><span class="bt1">'+(it.title||'未命名指令')+'</span><span class="bt2">'+(it.ts||'')+' · '+fmt(it.chars||0)+' 字</span></span><button class="btn copy" type="button">一键复制</button><span class="btn tog">收起 / 展开</span></summary><pre></pre></details>';
    }});
    inbox.innerHTML=html;
    var pres = inbox.querySelectorAll('pre');
    items.forEach(function(it,i){{ if(pres[i]) pres[i].textContent = it.text || ''; }});
    inbox.classList.remove('hid');
  }}
  fetch('/api/designs', {{cache:'no-store'}}).then(function(r){{return r.json();}}).then(function(d){{ renderInbox(d && d.items); }}).catch(function(){{}});

  // 搜索：过滤整轮（只认含关键词的轮次）；空关键字显示全部
  q.addEventListener('input', function(){{
    var kw = q.value.trim().toLowerCase();
    rounds.forEach(function(sec){{
      var hit = !kw || sec.textContent.toLowerCase().indexOf(kw) >= 0;
      sec.classList.toggle('hid', !hit);
    }});
    links.forEach(function(a){{
      var sec = document.getElementById('r' + a.dataset.no);
      a.classList.toggle('hid', sec ? sec.classList.contains('hid') : false);
    }});
    content.scrollLeft = 0;
    updateInd();
  }});

  // 一键复制：只复制对应框的原文（取 pre.textContent，逐字一致）
  document.addEventListener('click', function(ev){{
    var btn = ev.target.closest('button.copy');
    if(!btn) return;
    ev.preventDefault(); ev.stopPropagation();
    var det = btn.closest('details'); var pre = det.querySelector('pre');
    var txt = pre ? pre.textContent : '';
    var no = btn.dataset.no, kind = btn.dataset.kind === 'i' ? '指令' : '豆包回复';
    function ok(){{
      btn.classList.add('done'); var old = btn.textContent; btn.textContent='已复制 ✓';
      toast('已复制 · 第 ' + no + ' 轮' + kind + '（' + fmt(txt.length) + ' 字）');
      setTimeout(function(){{ btn.classList.remove('done'); btn.textContent = old; }}, 1600);
    }}
    if(navigator.clipboard && window.isSecureContext){{ navigator.clipboard.writeText(txt).then(ok, fallback); }} else fallback();
    function fallback(){{
      var ta=document.createElement('textarea'); ta.value=txt; ta.style.position='fixed'; ta.style.opacity='0';
      document.body.appendChild(ta); ta.focus(); ta.select();
      try{{ document.execCommand('copy'); ok(); }}catch(e){{ toast('复制失败，请长按选择文本'); }}
      document.body.removeChild(ta);
    }}
  }});

  updateInd();
  jumpHash();
  window.addEventListener('hashchange', jumpHash);
}})();
</script>
</body>
</html>
'''

os.makedirs(SITE, exist_ok=True)
open(os.path.join(SITE, "index.html"), "w", encoding="utf-8").write(PAGE)
open(os.path.join(SITE, "designs.txt"), "w", encoding="utf-8").write("\n".join(plain))
print("built index.html", os.path.getsize(os.path.join(SITE, "index.html")), "designs.txt", os.path.getsize(os.path.join(SITE, "designs.txt")))
