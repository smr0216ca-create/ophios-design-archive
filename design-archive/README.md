# Ophios 设计档案（对应用户规则：每次回复都要写进 html）

线上地址：https://ophios.top/designs.html
结构：每轮 = 上框「指令 · 我发给豆包」+ 下框「回复 · 豆包产出」，两个框各自可一键复制、可折叠；顶部支持搜索。

## 每轮更新流程
1. 把新指令原文存为 `instruction_rN.txt`，把回复稿存为 `../Ophios情绪系统_第N轮修订稿_20270101.txt`。
2. 在 `rounds.json` 追加一项：
   `{"no": N, "label": "第N轮", "date": "2027-01-01", "theme": "…", "instruction": "…", "reply": "…"}`
   （只增不改，不覆盖已有轮次。）
3. `python3 build.py` → 生成 `site/index.html`（单文件，数据内嵌）。
4. 部署（单条 ssh，避免连续连接被限流）：
   `ssh -i ~/.ssh/doubao-deploy-2026 doubao-deploy@162.14.99.112 'cat > ~/inbox/designs.html && sudo -n /usr/local/bin/ophios-deploy 2>&1 | tail -2' < site/index.html`
5. 用 playwright（executable_path=/usr/local/bin/chromium）打开 `#rN` 验证：线上数据==本地、复制==原文、折叠正常。

## 外部写入接口（2027-01-02 增加，只收「指令」提案）
- 服务端：`server.py` 的 GET/POST 分发元组加了 `/api/designs`；`extras.py` 新增 `designs_list/designs_add/designs_archive`，数据存 `/opt/ophios/designs_inbox.json`，令牌存 `/opt/ophios/designs_token.txt`（本地副本 `designs_token.txt`）。
- `GET /api/designs` 返回待收录提案；`POST /api/designs` `{action:"add",title,text}` 需头 `X-Designs-Token`；`action:"archive",id` 归档已并入轮次的提案。只追加、不删改已有轮次，不收回复。
- 页面：`designs.html` 顶部动态显示「待收录的指令提案」；手动提交页 `designs-write.html`；OpenAPI 描述 `designs-openapi.txt`（给 GPT Action 用）。
- 每轮流程补充：GPT 提交指令 → 豆包读 `GET /api/designs` 取原文 → 追加 rounds.json 写回复并部署 → `action:"archive"` 归档该提案。

## 注意
- 页面是 ophios.top 的静态文件（/opt/ophios/designs.html），不动 server.py、不碰情绪系统代码。
- 部署会重启 ophios.service 几秒。
- 目录若用子目录会因权限（root 建目录）导致 404，故固定放顶级 designs.html。
